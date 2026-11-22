import unittest

from telethon.tl.types import MessageReplyHeader

from promo_monitor.grupos import Dialogo, casar, parse_ref, topico_da_mensagem

DIALOGOS = [
    Dialogo(-1001234567890, "Promo Pública", "PromoPublica", "canal"),
    Dialogo(-1009876543210, "Promo Privada", None, "supergrupo"),
    Dialogo(-4567, "Grupo antigo", None, "grupo"),
]


class TestParseRef(unittest.TestCase):
    def test_formatos(self):
        casos = {
            -1001234567890: -1001234567890,
            "-1001234567890": -1001234567890,
            "@PromoPublica": "promopublica",
            "PromoPublica": "promopublica",
            "https://t.me/PromoPublica": "promopublica",
            "t.me/PromoPublica/123": "promopublica",
            "https://t.me/s/PromoPublica": "promopublica",
            "https://t.me/c/9876543210/55": -1009876543210,
        }
        for entrada, esperado in casos.items():
            ref = parse_ref(entrada)
            obtido = ref.peer_id if isinstance(esperado, int) else ref.username
            self.assertEqual(obtido, esperado, entrada)

    def test_convite_rejeitado(self):
        for link in ("https://t.me/+AbCdEf123", "t.me/joinchat/AbCdEf"):
            with self.assertRaises(ValueError):
                parse_ref(link)

    def test_invalido(self):
        for v in ("", "@ab", "isso não é grupo"):
            with self.assertRaises(ValueError):
                parse_ref(v)


class TestCasar(unittest.TestCase):
    def test_casa_por_id_e_username(self):
        self.assertEqual(casar(parse_ref("@promopublica"), DIALOGOS).titulo, "Promo Pública")
        self.assertEqual(casar(parse_ref("t.me/c/9876543210/1"), DIALOGOS).titulo, "Promo Privada")
        self.assertEqual(casar(parse_ref(-4567), DIALOGOS).titulo, "Grupo antigo")
        self.assertIsNone(casar(parse_ref("@outro_grupo"), DIALOGOS))

    def test_link_mensagem(self):
        self.assertEqual(DIALOGOS[0].link_mensagem(10), "https://t.me/PromoPublica/10")
        self.assertEqual(DIALOGOS[1].link_mensagem(10), "https://t.me/c/9876543210/10")


class TestTopico(unittest.TestCase):
    def test_topico(self):
        self.assertEqual(topico_da_mensagem(None), 1)
        self.assertEqual(topico_da_mensagem(MessageReplyHeader(reply_to_msg_id=50)), 1)
        self.assertEqual(topico_da_mensagem(MessageReplyHeader(forum_topic=True, reply_to_msg_id=245)), 245)
        self.assertEqual(
            topico_da_mensagem(MessageReplyHeader(forum_topic=True, reply_to_msg_id=900, reply_to_top_id=245)),
            245,
        )


if __name__ == "__main__":
    unittest.main()
