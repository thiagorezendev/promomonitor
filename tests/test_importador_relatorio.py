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
from promo_monitor import importador
from promo_monitor.importador import importar_chat, trechos_riscados

importador.PAUSA = 0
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
        self.lidas = 0  # quantas mensagens o "Telegram" entregou

    async def get_input_entity(self, peer):
        return peer

    def _no_topico(self, m, topico):
        r = m.reply_to
        return bool(r and r.forum_topic and topico in (r.reply_to_top_id, r.reply_to_msg_id))

    async def __call__(self, req):
        """GetReplies, imitando o Telegram: além das 100 pedidas, a página às vezes
        traz mensagens MAIS NOVAS que o offset_id (o que fazia o Telethon parar)."""
        assert type(req).__name__ == "GetRepliesRequest", req
        do_topico = [m for m in self.msgs if self._no_topico(m, req.msg_id) and m.id > req.min_id]
        abaixo = [m for m in do_topico if not req.offset_id or m.id < req.offset_id][: req.limit]
        acima = [m for m in do_topico if req.offset_id and m.id >= req.offset_id][-3:]
        self.lidas += len(abaixo)
        return SimpleNamespace(messages=acima + abaixo)

    async def iter_messages(self, entity, min_id=0, offset_id=0, wait_time=None, reply_to=None):
        n = 0
        for m in self.msgs:
            if min_id and m.id <= min_id:
                break
            if offset_id and m.id >= offset_id:
                continue
            if reply_to is not None:  # GetReplies: só as mensagens do tópico
                r = m.reply_to
                if not (r and r.forum_topic and reply_to in (r.reply_to_top_id, r.reply_to_msg_id)):
                    continue
            if self.falhar_apos is not None and n >= self.falhar_apos:
                raise ConnectionError("queda simulada")
            n += 1
            self.lidas += 1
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
        st = self.conn.execute("SELECT * FROM importacao WHERE topico = 0").fetchone()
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

    def test_topico_grande_pagina_ate_o_corte(self):
        # 350 mensagens no tópico (4 páginas), as 50 mais antigas fora dos 90 dias
        msgs = [msg(i, 120.1 - i * 0.3, f"cel {i}", topico=245) for i in range(1, 351)]
        msgs += [msg(i, 1, "geral") for i in range(1000, 1100)]
        fake = FakeClient(msgs)
        asyncio.run(importar_chat(fake, self.conn, GrupoConfig(FORUM.peer_id, (245,)), FORUM, 90))
        ids = self.ids(FORUM.peer_id)
        self.assertEqual(ids[-1], 350)
        self.assertEqual(len(ids), len([m for m in msgs if m.id < 1000 and m.date >= AGORA - timedelta(days=90)]))
        st = self.conn.execute("SELECT completo FROM importacao WHERE topico = 245").fetchone()
        self.assertEqual(st["completo"], 1)

    def test_topicos_lidos_sem_varrer_o_grupo(self):
        msgs = [msg(i, 5, f"geral {i}") for i in range(1, 501)]
        msgs += [msg(1000, 4, "cel", topico=245), msg(1001, 3, "info", topico=300)]
        fake = FakeClient(msgs)
        n = asyncio.run(importar_chat(fake, self.conn, GrupoConfig(FORUM.peer_id, (245,)), FORUM, 90))
        self.assertEqual((n, self.ids(FORUM.peer_id)), (1, [1000]))
        self.assertEqual(fake.lidas, 1)  # não leu as 500 do Geral
        # novas mensagens no tópico: leitura incremental só do tópico
        msgs.append(msg(1002, 0, "cel nova", topico=245))
        fake = FakeClient(msgs)
        asyncio.run(importar_chat(fake, self.conn, GrupoConfig(FORUM.peer_id, (245,)), FORUM, 90))
        self.assertEqual(self.ids(FORUM.peer_id), [1000, 1002])
        self.assertEqual(fake.lidas, 1)

    def test_migracao_do_progresso_antigo(self):
        tmp = tempfile.TemporaryDirectory()
        velho = sqlite3.connect(Path(tmp.name) / "promo.db")
        velho.executescript("""
            CREATE TABLE importacao (chat_id INTEGER PRIMARY KEY, filtro TEXT NOT NULL,
                dias INTEGER NOT NULL, max_id INTEGER NOT NULL DEFAULT 0,
                min_id INTEGER NOT NULL DEFAULT 0, completo INTEGER NOT NULL DEFAULT 0,
                atualizado_em INTEGER NOT NULL);
            INSERT INTO importacao VALUES (-1001, 'null', 90, 500, 10, 1, 1);
            INSERT INTO importacao VALUES (-1002, '[149, 194132]', 90, 900, 20, 1, 1);
        """)
        velho.commit()
        velho.close()
        conn = conectar(Path(tmp.name))
        linhas = sorted(tuple(r)[:7] for r in conn.execute("SELECT * FROM importacao"))
        conn.close()
        tmp.cleanup()
        self.assertEqual(linhas, [
            (-1002, 0, "[149, 194132]", 90, 900, 20, 1),
            (-1002, 149, "", 90, 900, 20, 1),
            (-1002, 194132, "", 90, 900, 20, 1),
            (-1001, 0, "", 90, 500, 10, 1),
        ])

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
        self.assertIn("(também em: Outro Canal)", txt)
        self.assertIn("https://t.me/canalpromo/1", txt)
        self.assertIn("ACIMA DO LIMITE: 1", txt)
        self.assertIn("SEM PREÇO IDENTIFICADO: 1", txt)
        self.assertNotIn("1.999", txt)
        self.assertIn("Menor à vista no período:   R$ 3.100,00", txt)


if __name__ == "__main__":
    unittest.main()
