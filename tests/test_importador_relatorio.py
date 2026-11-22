import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon.tl.types import MessageEntityStrike, MessageReplyHeader

from promo_monitor.config import GrupoConfig, parse_config
from promo_monitor.db import conectar
from promo_monitor.grupos import Dialogo
from promo_monitor.importador import importar_chat, trechos_riscados
from promo_monitor.relatorio import gerar

AGORA = datetime.now(timezone.utc)


def msg(id, dias_atras, texto, topico=None, entities=None):
    reply = MessageReplyHeader(forum_topic=True, reply_to_msg_id=topico) if topico else None
    return SimpleNamespace(
        id=id, date=AGORA - timedelta(days=dias_atras), message=texto,
        reply_to=reply, entities=entities, media=None,
    )


class FakeClient:
    """Imita iter_messages do Telethon (mais nova → mais antiga)."""

    def __init__(self, msgs, falhar_apos=None):
        self.msgs = sorted(msgs, key=lambda m: -m.id)
        self.falhar_apos = falhar_apos

    async def get_input_entity(self, peer):
        return peer

    async def iter_messages(self, entity, min_id=0, offset_id=0, wait_time=None):
        n = 0
        for m in self.msgs:
            if min_id and m.id <= min_id:
                break
            if offset_id and m.id >= offset_id:
                continue
            if self.falhar_apos is not None and n >= self.falhar_apos:
                raise ConnectionError("queda simulada")
            n += 1
            yield m


CANAL = Dialogo(-1001, "Canal Promo", "canalpromo", "canal")
FORUM = Dialogo(-1002, "Fórum", None, "supergrupo", forum=True)


class TestImportador(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = conectar(Path(self.tmp.name))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def ids(self, chat):
        return [r[0] for r in self.conn.execute(
            "SELECT msg_id FROM mensagens WHERE chat_id=? ORDER BY msg_id", (chat,))]

    def test_corte_retomada_e_novas(self):
        msgs = [msg(i, 100 - i, f"oferta {i}") for i in range(1, 101)]  # id 1 = 99 dias atrás
        g = GrupoConfig(CANAL.peer_id)
        # cai no meio da importação
        with self.assertRaises(ConnectionError):
            asyncio.run(importar_chat(FakeClient(msgs, falhar_apos=50), self.conn, g, CANAL, 90))
        # retoma e termina: só dentro de 90 dias (ids 11..100)
        asyncio.run(importar_chat(FakeClient(msgs), self.conn, g, CANAL, 90))
        self.assertEqual(self.ids(CANAL.peer_id), list(range(11, 101)))
        st = self.conn.execute("SELECT * FROM importacao").fetchone()
        self.assertEqual((st["completo"], st["max_id"], st["min_id"]), (1, 100, 11))
        # chegam mensagens novas
        msgs += [msg(101, 0, "nova"), msg(102, 0, "")]  # sem texto não é salva
        n = asyncio.run(importar_chat(FakeClient(msgs), self.conn, g, CANAL, 90))
        self.assertEqual(n, 1)
        self.assertEqual(self.ids(CANAL.peer_id)[-1], 101)

    def test_filtro_de_topicos(self):
        msgs = [msg(1, 5, "geral"), msg(2, 4, "cel", topico=245), msg(3, 3, "info", topico=300)]
        asyncio.run(importar_chat(FakeClient(msgs), self.conn, GrupoConfig(FORUM.peer_id, (1, 245)), FORUM, 90))
        self.assertEqual(self.ids(FORUM.peer_id), [1, 2])
        # mudou o filtro → reimporta
        asyncio.run(importar_chat(FakeClient(msgs), self.conn, GrupoConfig(FORUM.peer_id, (300,)), FORUM, 90))
        self.assertEqual(self.ids(FORUM.peer_id), [1, 2, 3])

    def test_riscados_utf16(self):
        texto = "🔥 Galaxy S25\nR$ 4.999\nR$ 3.299"
        # emoji conta 2 unidades UTF-16: "R$ 4.999" começa no offset 14
        m = msg(1, 0, texto, entities=[MessageEntityStrike(offset=14, length=8)])
        self.assertEqual(trechos_riscados(m), ["R$ 4.999"])


class TestRelatorio(unittest.TestCase):
    def test_relatorio(self):
        tmp = tempfile.TemporaryDirectory()
        conn = conectar(Path(tmp.name))
        cfg = parse_config({
            "grupos": [CANAL.peer_id, -1003],
            "produtos": [{"nome": "Galaxy S25 (base)", "incluir": ["s25"],
                          "excluir": ["plus", "ultra", "edge", "fe"],
                          "preco_max": 3500, "preco_max_parcelado": 3500, "preco_min": 1500}],
            "exclusoes_globais": ["capa"],
        })
        outro = Dialogo(-1003, "Outro Canal", None, "canal")
        ts = int(AGORA.timestamp())
        linhas = [
            (CANAL.peer_id, 1, ts - 3600, None, "Galaxy S25 256GB R$ 3.299 no pix", None, 0),
            (-1003, 7, ts - 3000, None, "Galaxy S25 256GB R$ 3.299 no pix!!", None, 0),  # repost
            (CANAL.peer_id, 2, ts - 7200, None, "Galaxy S25 Ultra R$ 4.999", None, 0),
            (CANAL.peer_id, 3, ts - 8000, None, "Galaxy S25 R$ 3.999", None, 0),
            (CANAL.peer_id, 4, ts - 9000, None, "Galaxy S25 chegou no Brasil", None, 0),
            (CANAL.peer_id, 5, ts - 100 * 86400, None, "Galaxy S25 R$ 1.999", None, 0),  # fora do período
            # ofertas separadas por mais de 24h não podem sumir (inclusive mesmo preço)
            (CANAL.peer_id, 8, ts - 30 * 86400, None, "Galaxy S25 R$ 3.100", None, 0),
            (CANAL.peer_id, 9, ts - 10 * 86400, None, "Galaxy S25 R$ 3.100", None, 0),
        ]
        conn.executemany("INSERT INTO mensagens VALUES (?,?,?,?,?,?,?)", linhas)
        txt = gerar(conn, cfg, [(cfg.grupos[0], CANAL), (cfg.grupos[1], outro)], 90)
        conn.close()
        tmp.cleanup()
        self.assertIn("DENTRO DO LIMITE (teriam gerado alerta): 3", txt)
        self.assertIn("https://t.me/canalpromo/8", txt)
        self.assertIn("https://t.me/canalpromo/9", txt)
        self.assertIn("(+1 grupos)", txt)
        self.assertIn("https://t.me/canalpromo/1", txt)
        self.assertIn("ACIMA DO LIMITE: 1", txt)
        self.assertIn("SEM PREÇO IDENTIFICADO: 1", txt)
        self.assertNotIn("1.999", txt)
        self.assertIn("Menor à vista no período:   R$ 3.100,00", txt)


if __name__ == "__main__":
    unittest.main()
