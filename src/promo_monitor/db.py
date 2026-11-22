"""SQLite em data/ (stdlib, sem ORM)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .settings import secure_file

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id   INTEGER PRIMARY KEY,
    titulo    TEXT NOT NULL,
    username  TEXT,
    forum     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS mensagens (
    chat_id   INTEGER NOT NULL,
    msg_id    INTEGER NOT NULL,
    data      INTEGER NOT NULL,          -- epoch UTC
    topico    INTEGER,                   -- só em fóruns
    texto     TEXT NOT NULL,
    riscados  TEXT,                      -- JSON: trechos com formatação riscada
    midia     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, msg_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mensagens_data ON mensagens (data);

-- progresso do importador (retomável)
CREATE TABLE IF NOT EXISTS importacao (
    chat_id       INTEGER PRIMARY KEY,
    filtro        TEXT NOT NULL,         -- tópicos usados (JSON); mudou → reimporta
    dias          INTEGER NOT NULL,
    max_id        INTEGER NOT NULL DEFAULT 0,
    min_id        INTEGER NOT NULL DEFAULT 0,
    completo      INTEGER NOT NULL DEFAULT 0,
    atualizado_em INTEGER NOT NULL
);
"""


def conectar(data_dir: Path) -> sqlite3.Connection:
    path = data_dir / "promo.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        secure_file(p)
    return conn
