import unittest
from pathlib import Path

import yaml

from promo_monitor.config import parse_config
from promo_monitor.settings import ConfigError

EXEMPLO = Path(__file__).resolve().parent.parent / "config.example.yaml"


class TestConfig(unittest.TestCase):
    def test_exemplo_valido(self):
        cfg = parse_config(yaml.safe_load(EXEMPLO.read_text(encoding="utf-8")))
        self.assertEqual(len(cfg.produtos), 3)
        self.assertEqual(cfg.produtos[1].exigir, (("7735hs", "8840hs"), ("16gb",)))
        self.assertEqual(cfg.produtos[0].preco_max, 3500)
        self.assertEqual(cfg.produtos[0].preco_max_parcelado, 3900)
        self.assertIn(-1001234567890, [g.ref for g in cfg.grupos])
        self.assertEqual(cfg.notificacao.repetir_apos_minutos, 60)

    def test_topicos(self):
        cfg = parse_config({"grupos": ["@a_grupo", {"grupo": -100123, "topicos": [245, 1, 1]}]})
        self.assertIsNone(cfg.grupos[0].topicos)
        self.assertEqual(cfg.grupos[1].ref, -100123)
        self.assertEqual(cfg.grupos[1].topicos, (1, 245))
        self.assertIsNone(parse_config({"grupos": [{"grupo": -1}]}).grupos[0].topicos)

    def erro(self, data):
        with self.assertRaises(ConfigError):
            parse_config(data)

    def test_erros(self):
        self.erro(None)
        self.erro({"grupos": "x"})
        self.erro({"grupos": [True]})
        self.erro({"produtos": [{"nome": "x", "incluir": [], "preco_max": 1}]})
        self.erro({"produtos": [{"nome": "x", "incluir": ["a"]}]})  # sem preço máximo
        self.erro({"produtos": [{"nome": "x", "incluir": ["a"], "preco_max": 10, "preco_min": 20}]})
        self.erro({"produtos": [{"nome": "x", "incluir": ["a"], "preco_max": "10"}]})
        self.erro({"ia": {"limite_diario": 50, "reserva_tempo_real": 60}})
        self.erro({"notificacao": {"destino": "email"}})
        self.erro({"grupos": [{"grupo": -100123, "topicos": []}]})
        self.erro({"grupos": [{"grupo": -100123, "topicos": ["celulares"]}]})
        self.erro({"grupos": [{"grupo": -100123, "topico": [1]}]})
        self.erro({"grupos": [{"topicos": [1]}]})


if __name__ == "__main__":
    unittest.main()


class TestLogFlood(unittest.TestCase):
    def test_flood_aparece_e_resto_some(self):
        import logging

        from promo_monitor.logs import setup_logging

        setup_logging(None)
        lg = logging.getLogger("telethon.client.users")
        with self.assertLogs("telethon.client.users", level="INFO") as cm:
            lg.info("Sleeping%s for %ds (%s) on %s flood wait", "", 30, "0:00:30", "GetHistoryRequest")
            lg.info("Phone migrated to %d", 2)
        self.assertEqual(len(cm.records), 1)
        self.assertEqual(cm.records[0].levelname, "WARNING")
        self.assertIn("FloodWait", cm.records[0].getMessage())
