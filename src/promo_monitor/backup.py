"""Backup diário do SQLite: ``data/backups/promo-AAAAMMDD.db``, mantendo os últimos 7.

Usa ``VACUUM INTO``: cópia consistente mesmo com o monitor escrevendo (WAL), já
compactada, numa conexão própria (pode rodar numa thread). A sessão do Telegram
**não** entra no backup de propósito: quem tiver o backup não controla a conta.
Perdeu a sessão? É só fazer ``login`` de novo.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .settings import secure_dir, secure_file

log = logging.getLogger(__name__)

TZ = ZoneInfo("America/Sao_Paulo")
MANTER = 7
HORA = 4  # faz o backup do dia a partir das 4h (horário de Brasília)
_NOME_RE = re.compile(r"^promo-(\d{8})\.db$")


def pasta(data_dir: Path) -> Path:
    return data_dir / "backups"


def existentes(data_dir: Path) -> list[Path]:
    p = pasta(data_dir)
    if not p.is_dir():
        return []
    return sorted(f for f in p.iterdir() if _NOME_RE.match(f.name))


def fazer_backup(data_dir: Path, manter: int = MANTER, agora: datetime | None = None) -> Path:
    agora = agora or datetime.now(TZ)
    destino_dir = pasta(data_dir)
    secure_dir(destino_dir)
    destino = destino_dir / f"promo-{agora:%Y%m%d}.db"
    parcial = destino_dir / f".promo-{agora:%Y%m%d}.parcial"
    parcial.unlink(missing_ok=True)

    t0 = time.monotonic()
    conn = sqlite3.connect(data_dir / "promo.db")
    try:
        conn.execute("VACUUM INTO ?", (str(parcial),))
    finally:
        conn.close()
    secure_file(parcial)
    # confere antes de trocar: um backup corrompido não pode apagar um bom
    chk = sqlite3.connect(f"file:{parcial}?mode=ro", uri=True)
    try:
        ok = chk.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        chk.close()
    if ok != "ok":
        parcial.unlink(missing_ok=True)
        raise RuntimeError(f"backup não passou na verificação ({ok})")
    os.replace(parcial, destino)

    for velho in existentes(data_dir)[:-manter] if manter > 0 else []:
        velho.unlink(missing_ok=True)
    log.info("Backup salvo: backups/%s (%.0f MB, %.0fs).", destino.name,
             destino.stat().st_size / 1e6, time.monotonic() - t0)
    return destino


def precisa_hoje(data_dir: Path, agora: datetime | None = None) -> bool:
    agora = agora or datetime.now(TZ)
    if agora.hour < HORA:
        return False
    return not (pasta(data_dir) / f"promo-{agora:%Y%m%d}.db").exists()
