import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from telethon.tl.types import MessageEntityBold, MessageEntityCustomEmoji, MessageEntityTextUrl, MessageReplyHeader

from promo_monitor import bot as bot_mod
from promo_monitor.bot import Bot, BotErro
from promo_monitor.config import parse_config
from promo_monitor.db import conectar
from promo_monitor.grupos import Dialogo
from promo_monitor.historico import menores, reconstruir_se_preciso
from promo_monitor.monitor import Monitor, html_original, montar
from promo_monitor.regras import Ocorrencia

AGORA = datetime.now(timezone.utc)
CANAL = Dialogo(-1001, "Canal <Promo>", "canalpromo", "canal")
FORUM = Dialogo(-1001234567890, "Fórum", None, "supergrupo", forum=True)


def msg(id, texto, *, minutos=0, topico=None, entities=None):
    reply = MessageReplyHeader(forum_topic=True, reply_to_msg_id=topico) if topico else None
    return SimpleNamespace(id=id, date=AGORA - timedelta(minutes=minutos), message=texto,
                           entities=entities, reply_to=reply, media=None)


class FakeBot:
    def __init__(self, falhar=False):
        self.enviados = []
        self.falhar = falhar

    async def texto(self, html, *, botao=None, plano=None):
        if self.falhar:
            raise BotErro("rede")
        self.enviados.append((html, botao))

    async def foto(self, *a, **k):
        raise AssertionError("sem foto nos testes")


def cfg():
    return parse_config({
        "grupos": [CANAL.peer_id, {"grupo": FORUM.peer_id, "topicos": [7]}],
        "notificacao": {"chat_id": 42},
        "produtos": [{"nome": "Galaxy S25 (base)", "incluir": ["s25"], "excluir": ["ultra", "fe"],
                      "preco_max": 3500, "preco_min": 1500}],
        "exclusoes_globais": ["capa"],
    })


class TestMonitor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = conectar(Path(self.tmp.name))
        self.cfg = cfg()
        self.grupos = [(self.cfg.grupos[0], CANAL), (self.cfg.grupos[1], FORUM)]
        for d in (CANAL, FORUM):
            self.conn.execute("INSERT INTO chats VALUES (?,?,?,?)", (d.peer_id, d.titulo, d.username, int(d.forum)))
        self.conn.commit()
        self.bot = FakeBot()
        self.mon = Monitor(None, self.conn, self.cfg, self.grupos, self.bot)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def run_(self, coro):
        return asyncio.run(coro)

    def test_alerta_e_dedup(self):
        self.run_(self.mon.processar(CANAL.peer_id, msg(1, "Galaxy S25 256GB R$ 3.299 no pix")))
        self.assertEqual(len(self.bot.enviados), 1)
        html, botao = self.bot.enviados[0]
        self.assertIn("R$ 3.299,00", html)
        self.assertIn("Canal &lt;Promo&gt;", html)  # título escapado
        self.assertEqual(botao, ("Abrir no grupo", "https://t.me/canalpromo/1"))
        # guardou no histórico
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM mensagens").fetchone()[0], 1)
        # repostagem (mesmo preço, outro texto) e mesma mensagem de novo: sem alerta
        self.run_(self.mon.processar(CANAL.peer_id, msg(2, "🔥 S25 256GB por R$ 3.299 no PIX!")))
        self.run_(self.mon.processar(CANAL.peer_id, msg(1, "Galaxy S25 256GB R$ 3.299 no pix")))
        self.assertEqual(len(self.bot.enviados), 1)
        # mesmo valor como parcelado em outro grupo, ou centavos de diferença: mesma oferta
        self.run_(self.mon.processar(CANAL.peer_id, msg(4, "Galaxy S25 R$ 3.299,50 em 10x sem juros")))
        self.assertEqual(len(self.bot.enviados), 1)
        # a mesma oferta reaparecendo depois da janela (1 h): alerta de novo
        self.conn.execute("UPDATE alertas SET enviado_em = enviado_em - 2 * 3600")
        self.conn.commit()
        self.run_(self.mon.processar(CANAL.peer_id, msg(5, "🔥 S25 256GB por R$ 3.299 no PIX!")))
        self.assertEqual(len(self.bot.enviados), 2)
        self.bot.enviados.pop()
        # preço diferente: alerta, e o cabeçalho compara com o menor anterior
        self.run_(self.mon.processar(CANAL.peer_id, msg(3, "Galaxy S25 R$ 3.199 no pix")))
        self.assertEqual(len(self.bot.enviados), 2)
        self.assertIn("Menor em 90 dias: à vista R$ 3.299,00", self.bot.enviados[1][0])

    def test_fora_do_limite_variante_e_topico(self):
        self.run_(self.mon.processar(CANAL.peer_id, msg(1, "Galaxy S25 R$ 3.999")))
        self.run_(self.mon.processar(CANAL.peer_id, msg(2, "Galaxy S25 Ultra R$ 3.000")))
        self.run_(self.mon.processar(FORUM.peer_id, msg(3, "Galaxy S25 R$ 3.100", topico=99)))
        self.run_(self.mon.processar(-999, msg(4, "Galaxy S25 R$ 3.100")))
        self.assertEqual(self.bot.enviados, [])
        self.run_(self.mon.processar(FORUM.peer_id, msg(5, "Galaxy S25 R$ 3.100", topico=7)))
        self.assertEqual(len(self.bot.enviados), 1)
        self.assertIn("/c/1234567890/5", self.bot.enviados[0][1][1])

    def test_falha_no_bot_nao_marca_como_enviado(self):
        self.mon.bot = FakeBot(falhar=True)
        self.run_(self.mon.processar(CANAL.peer_id, msg(1, "Galaxy S25 R$ 3.299 no pix")))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM alertas").fetchone()[0], 0)
        self.mon.bot = self.bot
        self.run_(self.mon.processar(CANAL.peer_id, msg(1, "Galaxy S25 R$ 3.299 no pix")))
        self.assertEqual(len(self.bot.enviados), 1)

    def test_recuperar_so_alerta_recentes(self):
        async def falso_importar(_c, _conn, _g, _d, ao_ler_novo):
            await ao_ler_novo(msg(1, "Galaxy S25 R$ 3.100 no pix", minutos=600), CANAL)
            await ao_ler_novo(msg(2, "Galaxy S25 R$ 3.200 no pix", minutos=30), CANAL)

        with mock.patch("promo_monitor.monitor.importar", falso_importar):
            self.run_(self.mon.recuperar())
        self.assertEqual(len(self.bot.enviados), 1)
        self.assertIn("3.200", self.bot.enviados[0][0])
        # a antiga entrou no histórico de preços
        av, _ = menores(self.conn, "Galaxy S25 (base)")
        self.assertEqual(av.valor, 3100)

    def test_reconstruir_historico(self):
        ts = int(time.time())
        self.conn.executemany("INSERT INTO mensagens VALUES (?,?,?,?,?,?,?)", [
            (CANAL.peer_id, 10, ts - 86400, None, "Galaxy S25 R$ 3.150 no pix", None, 0),
            (CANAL.peer_id, 11, ts - 3600, None, "Galaxy S25 10x de R$ 330 sem juros", None, 0),
            (CANAL.peer_id, 12, ts - 100 * 86400, None, "Galaxy S25 R$ 2.000", None, 0),
        ])
        self.assertTrue(reconstruir_se_preciso(self.conn, self.cfg, self.grupos))
        self.assertFalse(reconstruir_se_preciso(self.conn, self.cfg, self.grupos))
        av, pa = menores(self.conn, "Galaxy S25 (base)")
        self.assertEqual((av.valor, av.titulo), (3150, "Canal <Promo>"))
        self.assertEqual((pa.valor, pa.parcelas, pa.sem_juros), (3300, 10, True))


class TestFormato(unittest.TestCase):
    def test_html_original_mantem_links_e_tira_emoji_custom(self):
        m = msg(1, "S25 aqui <barato>", entities=[
            MessageEntityBold(0, 3), MessageEntityTextUrl(4, 4, "https://x.y/z"),
            MessageEntityCustomEmoji(9, 1, 123),
        ])
        h = html_original(m)
        self.assertIn("<strong>S25</strong>", h)
        self.assertIn('<a href="https://x.y/z">aqui</a>', h)
        self.assertIn("&lt;barato&gt;", h)
        self.assertNotIn("emoji", h)

    def test_montar(self):
        oc = Ocorrencia("S25", 3193.0, 10, 319.37, 3193.7, True, True, ["preço sem R$"])
        rico, plano, _ = montar(cfg().produtos[0], oc, CANAL, msg(1, "texto"), None, None)
        self.assertIn("10x R$ 319,37 sem juros = R$ 3.193,70", plano)
        self.assertIn("⚠ Não confirmado: preço sem R$", plano)
        self.assertIn("sem registro", rico)


class TestBot(unittest.TestCase):
    def test_token_nao_aparece(self):
        b = Bot("123:SEGREDO", 42)
        self.assertNotIn("SEGREDO", repr(b))
        self.assertNotIn("SEGREDO", str(vars(b).get("chat_id")))

    def test_fallback_sem_formatacao(self):
        b = Bot("123:abc", 42)
        chamadas = []

        def falso(metodo, dados, tipo):
            chamadas.append(dados)
            if len(chamadas) == 1:
                return {"ok": False, "error_code": 400, "description": "can't parse entities"}
            return {"ok": True, "result": {}}

        with mock.patch.object(b, "_chamar_sync", falso):
            asyncio.run(b.texto("<b>x", plano="x"))
        self.assertEqual(len(chamadas), 2)
        self.assertNotIn(b"parse_mode", chamadas[1])

    def test_so_envia_para_o_dono(self):
        b = Bot("123:abc", 42)
        enviados = []
        with mock.patch.object(b, "_chamar_sync", lambda m, d, t: enviados.append(d) or {"ok": True, "result": {}}):
            asyncio.run(b.texto("oi"))
        self.assertIn(b'"chat_id": 42', enviados[0])

    def test_token_invalido(self):
        with self.assertRaises(BotErro):
            Bot("", 42)


if __name__ == "__main__":
    unittest.main()


class TestMonitorIA(unittest.TestCase):
    """Etapa 4: IA só nos casos duvidosos; falha da IA nunca impede o alerta."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = conectar(Path(self.tmp.name))
        base = {
            "grupos": [CANAL.peer_id],
            "notificacao": {"chat_id": 42},
            "ia": {"habilitada": True, "modelos": ["m:free"]},
            "produtos": [{"nome": "Galaxy S25 (base)", "incluir": ["s25"], "excluir": ["ultra", "fe"],
                          "preco_max": 3500, "preco_min": 1500}],
        }
        self.cfg = parse_config(base)
        self.conn.execute("INSERT INTO chats VALUES (?,?,?,?)", (CANAL.peer_id, CANAL.titulo, CANAL.username, 0))
        self.conn.commit()
        self.bot = FakeBot()
        self.mon = Monitor(None, self.conn, self.cfg, [(self.cfg.grupos[0], CANAL)], self.bot, "chave")
        self.chamadas = []

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _ia(self, resultado):
        def falso(_k, _m, _p, textos, _cota, **kw):
            self.chamadas.append((textos[1], kw))
            if isinstance(resultado, Exception):
                raise resultado
            return "m:free", {1: resultado}
        return mock.patch("promo_monitor.monitor.classificar", falso)

    def proc(self, id, texto):
        asyncio.run(self.mon.processar(CANAL.peer_id, msg(id, texto)))

    def test_certeza_alta_nao_usa_ia(self):
        with self._ia(AssertionError("não devia chamar")):
            self.proc(1, "Galaxy S25 256GB R$ 3.299 no pix")
        self.assertEqual(len(self.bot.enviados), 1)
        self.assertNotIn("IA", self.bot.enviados[0][0])

    def test_duvidosa_confirmada_usa_preco_da_ia(self):
        from promo_monitor.ia import Classificacao

        with self._ia(Classificacao(True, 3100.0, None, None, None, None, "S25 base, com cupom")):
            self.proc(1, "Galaxy S25 256GB por 3.299 (com cupom fica menos)")  # preço sem R$ → dúvida
        self.assertEqual(len(self.chamadas), 1)
        self.assertTrue(self.chamadas[0][1]["prazo"] <= 15 and not self.chamadas[0][1]["historico"])
        html = self.bot.enviados[0][0]
        self.assertIn("R$ 3.100,00", html)
        self.assertIn("🤖 Confirmado pela IA: S25 base, com cupom", html)
        # repostagem igual: cache, sem nova consulta e sem novo alerta
        with self._ia(AssertionError("não devia chamar")):
            self.proc(2, "Galaxy S25 256GB por 3.299 (com cupom fica menos)")
        self.assertEqual(len(self.bot.enviados), 1)

    def test_ia_descarta(self):
        from promo_monitor.ia import Classificacao

        with self._ia(Classificacao(False, None, None, None, None, None, "é o S25 FE")):
            self.proc(1, "PRECINHO NO S25!! 3.199")
        self.assertEqual(self.bot.enviados, [])

    def test_falha_da_ia_alerta_pelas_regras(self):
        from promo_monitor.ia import CotaEsgotada, IAErro

        with self._ia(IAErro("timeout")):
            self.proc(1, "Galaxy S25 256GB por 3.299")
        with self._ia(CotaEsgotada("x")):
            self.proc(2, "Galaxy S25 128GB por 3.111")
        self.assertEqual(len(self.bot.enviados), 2)
        self.assertIn("IA indisponível (não respondeu a tempo)", self.bot.enviados[0][0])
        self.assertIn("IA indisponível (cota do dia esgotada)", self.bot.enviados[1][0])

    def test_ia_desligada(self):
        self.mon.ia_ligada = False
        with self._ia(AssertionError("não devia chamar")):
            self.proc(1, "Galaxy S25 256GB por 3.299")
        self.assertIn("⚠ Não confirmado", self.bot.enviados[0][0])
