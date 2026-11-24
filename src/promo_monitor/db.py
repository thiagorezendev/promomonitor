"""SQLite em data/ (stdlib, sem ORM)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .historico import SCHEMA_HISTORICO
from .ia import SCHEMA_IA
from .produtos_bot import SCHEMA_PRODUTOS_BOT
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

"""

# Progresso do importador (retomável), por grupo e tópico.
# topico = 0: grupo varrido inteiro (com filtro de tópicos opcional em `filtro`).
SCHEMA_IMPORTACAO = """
CREATE TABLE IF NOT EXISTS importacao (
    chat_id       INTEGER NOT NULL,
    topico        INTEGER NOT NULL,
    filtro        TEXT NOT NULL,         -- tópicos guardados na varredura inteira; mudou → relê
    dias          INTEGER NOT NULL,
    max_id        INTEGER NOT NULL DEFAULT 0,
    min_id        INTEGER NOT NULL DEFAULT 0,
    completo      INTEGER NOT NULL DEFAULT 0,
    atualizado_em INTEGER NOT NULL,
    PRIMARY KEY (chat_id, topico)
);
"""


def _migrar_importacao(conn: sqlite3.Connection) -> None:
    """v1 (um registro por grupo) → v2 (por grupo e tópico), sem perder o progresso.

    Uma varredura inteira já cobriu todos os tópicos no mesmo intervalo de IDs,
    então o progresso vale também para cada tópico que estava no filtro.
    """
    cols = [r[1] for r in conn.execute("PRAGMA table_info(importacao)")]
    if not cols or "topico" in cols:
        return
    with conn:
        conn.execute("ALTER TABLE importacao RENAME TO importacao_v1")
        conn.execute(SCHEMA_IMPORTACAO)
        for r in conn.execute("SELECT * FROM importacao_v1").fetchall():
            topicos = json.loads(r["filtro"]) or []
            estado = (r["dias"], r["max_id"], r["min_id"], r["completo"], r["atualizado_em"])
            filtro = json.dumps(sorted(topicos)) if topicos else ""
            conn.execute(
                "INSERT INTO importacao VALUES (?,?,?,?,?,?,?,?)", (r["chat_id"], 0, filtro, *estado)
            )
            for t in topicos:
                conn.execute(
                    "INSERT INTO importacao VALUES (?,?,?,?,?,?,?,?)", (r["chat_id"], t, "", *estado)
                )
        conn.execute("DROP TABLE importacao_v1")


def conectar(data_dir: Path) -> sqlite3.Connection:
    path = data_dir / "promo.db"
    # check_same_thread=False: a IA roda em asyncio.to_thread (uma thread por vez usa a conexão)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    _migrar_importacao(conn)
    conn.execute(SCHEMA_IMPORTACAO)
    conn.executescript(SCHEMA_IA)
    conn.executescript(SCHEMA_HISTORICO)
    conn.executescript(SCHEMA_PRODUTOS_BOT)
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        secure_file(p)
    return conn
