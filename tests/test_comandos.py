import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from promo_monitor.comandos import Comandos
from promo_monitor.config import parse_config
from promo_monitor.db import conectar
from promo_monitor.grupos import Dialogo
from promo_monitor.monitor import Monitor
from promo_monitor.produtos_bot import ErroComando, efetivos, numero

DONO = 42
CANAL = Dialogo(-1001, "Canal", "canal", "canal")


class FakeBot:
    chat_id = DONO

    def __init__(self, updates=()):
        self.updates = list(updates)
        self.respostas, self.alertas = [], []

    async def receber(self, offset):
        if self.updates:
            u, self.updates = self.updates, []
            return u
        raise asyncio.CancelledError

    async def responder(self, t):
        self.respostas.append(t)

    async def texto(self, html, **kw):
        self.alertas.append(html)


def upd(texto, *, de=DONO, chat=DONO, tipo="private", idade=0, uid=1):
    return {"update_id": uid, "message": {
        "text": texto, "date": int(time.time() - idade),
        "from": {"id": de, "is_bot": False}, "chat": {"id": chat, "type": tipo}}}


class TestComandos(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = conectar(Path(self.tmp.name))
        self.cfg = parse_config({
            "grupos": [CANAL.peer_id], "notificacao": {"chat_id": DONO},
            "produtos": [{"nome": "Galaxy S25 (base)", "incluir": ["s25"], "excluir": ["ultra"],
                          "preco_max": 3500, "preco_max_parcelado": 3500, "preco_min": 1500}],
        })
        self.conn.execute("INSERT INTO chats VALUES (?,?,?,?)", (CANAL.peer_id, CANAL.titulo, CANAL.username, 0))
        self.conn.commit()
        self.bot = FakeBot()
        self.mon = Monitor(None, self.conn, self.cfg, [(self.cfg.grupos[0], CANAL)], self.bot)
        self.cmd = Comandos(self.mon, None)  # sem data_dir: não reconstrói histórico em segundo plano

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def t(self, texto):
        try:
            return asyncio.run(self.cmd.tratar(texto))
        except ErroComando as e:
            return f"❌ {e}"

    def test_so_o_dono(self):
        self.assertIsNotNone(self.cmd.do_dono(upd("/produtos")))
        self.assertIsNone(self.cmd.do_dono(upd("/produtos", de=7, chat=7)))       # outra pessoa
        self.assertIsNone(self.cmd.do_dono(upd("/produtos", chat=-100, tipo="group")))  # dono, mas em grupo
        self.assertIsNone(self.cmd.do_dono(upd("/produtos", idade=3 * 86400)))    # velho
        u = upd("/x"); u["message"]["from"]["is_bot"] = True
        self.assertIsNone(self.cmd.do_dono(u))
        self.assertIsNone(self.cmd.do_dono({"update_id": 1, "edited_message": {}}))

    def test_ouvir_ignora_estranho_e_responde_dono(self):
        self.bot.updates = [upd("/produtos", de=7, chat=7, uid=1), upd("/produtos", uid=2)]
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(self.cmd.ouvir())
        self.assertEqual(len(self.bot.respostas), 1)
        self.assertIn("Galaxy S25 (base)", self.bot.respostas[0])

    def test_novo_preco_remover_e_alerta(self):
        r = self.t("/novo Galaxy S25 Ultra\nincluir: s25 ultra, s25u\nmax: 5.500\nparcelado: R$ 5.800,00")
        self.assertIn("Cadastrado", r)
        self.assertIn("mín. R$ 2.750,00", r)  # padrão: metade do limite
        self.assertIn("Galaxy S25 Ultra", self.mon.produtos)
        # alerta funciona na hora, sem reiniciar
        m = SimpleNamespace(id=9, date=datetime.now(timezone.utc), message="Galaxy S25 Ultra 512GB R$ 5.199 no pix",
                            entities=None, reply_to=None, media=None)
        asyncio.run(self.mon.processar(CANAL.peer_id, m))
        self.assertEqual(len(self.bot.alertas), 1)
        self.assertIn("Galaxy S25 Ultra", self.bot.alertas[0])

        r = self.t("/preco galaxy s25 (base) 3300")
        self.assertIn("à vista ≤ R$ 3.300,00 · parcelado ≤ R$ 3.300,00", r)
        r = self.t("/preco Galaxy S25 (base) 3300 parcelado 3600")
        self.assertIn("parcelado ≤ R$ 3.600,00", r)
        self.assertEqual(self.mon.produtos["Galaxy S25 (base)"].preco_max, 3300)

        r = self.t("/remover galaxy s25 (base)")
        self.assertIn("não é mais monitorado", r)
        self.assertNotIn("Galaxy S25 (base)", self.mon.produtos)
        # persiste: ao religar, a lista efetiva continua sem ele
        self.assertEqual([p.nome for p in efetivos(self.conn, self.cfg).produtos], ["Galaxy S25 Ultra"])
        self.assertIn("[bot]", self.t("/produtos"))

    def test_novo_com_exigir(self):
        r = self.t("/novo IdeaPad Slim 3 Ryzen 7 16GB\nincluir: slim 3\nexigir: 7735hs ou 8840hs, 16gb\nmax: 10000\nmin: 1500")
        self.assertIn("exige: (7735hs ou 8840hs) e 16gb", r)
        p = self.mon.produtos["IdeaPad Slim 3 Ryzen 7 16GB"]
        self.assertEqual(p.exigir, (("7735hs", "8840hs"), ("16gb",)))
        self.assertEqual(efetivos(self.conn, self.cfg).produtos[-1].exigir, p.exigir)  # persistiu igual

    def test_erros(self):
        self.assertIn("❌", self.t("/novo Produto X\nmax: abc"))
        self.assertIn("❌", self.t("/novo Produto X\ncor: azul\nmax: 100"))
        self.assertIn("❌", self.t("/novo Produto X\nincluir: x"))  # sem preço
        self.assertIn("❌", self.t("/novo Produto X\nmax: 100\nmin: 200"))
        self.assertIn("❌", self.t("/remover nada disso"))
        self.assertIn("❌", self.t("/preco Galaxy S25 (base)"))
        self.assertIn("desconhecido", self.t("/apagar_tudo"))
        self.assertIn("/ajuda", self.t("oi"))
        self.assertEqual(len(self.mon.produtos), 1)

    def test_numero(self):
        for txt, v in [("3500", 3500), ("3.500", 3500), ("R$ 3.299,90", 3299.9), ("3299.90", 3299.9), ("3299,9", 3299.9)]:
            self.assertEqual(numero(txt), v)
        for txt in ("", "abc", "3.50.0", "0"):
            with self.assertRaises(ErroComando):
                numero(txt)


if __name__ == "__main__":
    unittest.main()
