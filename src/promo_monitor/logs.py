"""Logging com rotação (o servidor tem 1 GB de RAM e pouco disco)."""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

from .settings import secure_dir


def setup_logging(logs_dir: Path | None, level: int = logging.INFO) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    stderr = logging.StreamHandler()
    stderr.setFormatter(fmt)
    root.addHandler(stderr)

    if logs_dir is not None:
        try:
            secure_dir(logs_dir)
            fh = logging.handlers.RotatingFileHandler(
                logs_dir / "app.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
            )
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError as e:
            root.warning("Sem log em arquivo (%s); usando só a saída padrão.", e.strerror)

    # Telethon é verboso; só avisos e erros.
    logging.getLogger("telethon").setLevel(logging.WARNING)
    # ...mas mostra quando o Telegram manda esperar (FloodWait), para não parecer travado.
    users = logging.getLogger("telethon.client.users")
    users.setLevel(logging.INFO)
    users.filters.clear()
    users.addFilter(_FloodVisivel())


class _FloodVisivel(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        if "flood" in record.getMessage().lower():
            record.levelno, record.levelname = logging.WARNING, "WARNING"
            record.msg = "Telegram pediu para esperar (FloodWait): " + record.getMessage()
            record.args = ()
            return True
        return False  # outros INFO do Telethon continuam escondidos
