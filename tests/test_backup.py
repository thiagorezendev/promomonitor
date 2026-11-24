import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from promo_monitor.backup import TZ, existentes, fazer_backup, precisa_hoje
from promo_monitor.db import conectar


class TestBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        conn = conectar(self.dir)
        conn.execute("INSERT INTO mensagens VALUES (1, 1, 0, NULL, 'S25 R$ 3.000', NULL, 0)")
        conn.commit()
        self.conn = conn  # aberto, em WAL, como no monitor

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_copia_consistente_permissao_e_rotacao(self):
        base = datetime(2026, 11, 1, 5, tzinfo=TZ)
        for i in range(9):
            fazer_backup(self.dir, agora=base + timedelta(days=i))
        nomes = [f.name for f in existentes(self.dir)]
        self.assertEqual(len(nomes), 7)
        self.assertEqual(nomes[0], "promo-20261103.db")
        self.assertEqual(nomes[-1], "promo-20261109.db")
        ult = existentes(self.dir)[-1]
        self.assertEqual(ult.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.dir / "backups").stat().st_mode & 0o777, 0o700)
        c = sqlite3.connect(ult)
        self.assertEqual(c.execute("SELECT texto FROM mensagens").fetchone()[0], "S25 R$ 3.000")
        c.close()
        self.assertFalse(any(f.name.endswith(".parcial") for f in (self.dir / "backups").iterdir()))

    def test_precisa_hoje(self):
        cedo = datetime(2026, 11, 1, 3, tzinfo=TZ)
        depois = datetime(2026, 11, 1, 4, 30, tzinfo=TZ)
        self.assertFalse(precisa_hoje(self.dir, cedo))
        self.assertTrue(precisa_hoje(self.dir, depois))
        fazer_backup(self.dir, agora=depois)
        self.assertFalse(precisa_hoje(self.dir, depois))
        self.assertTrue(precisa_hoje(self.dir, depois + timedelta(days=1)))


if __name__ == "__main__":
    unittest.main()
