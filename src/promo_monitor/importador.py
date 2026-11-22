"""Importador de histórico: últimos N dias de cada grupo da config, retomável."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, errors, helpers
from telethon.tl import types

from .config import GrupoConfig
from .grupos import Dialogo, topico_da_mensagem

log = logging.getLogger(__name__)

LOTE = 200  # mensagens por commit


def trechos_riscados(msg) -> list[str]:
    """Trechos com formatação riscada (preço "de"). Offsets do Telegram são UTF-16."""
    ents = [e for e in (msg.entities or []) if isinstance(e, types.MessageEntityStrike)]
    if not ents or not msg.message:
        return []
    sur = helpers.add_surrogate(msg.message)
    return [helpers.del_surrogate(sur[e.offset : e.offset + e.length]) for e in ents]


def _linha(msg, dialogo: Dialogo) -> tuple | None:
    texto = getattr(msg, "message", None)
    if not texto:
        return None
    riscados = trechos_riscados(msg)
    return (
        dialogo.peer_id,
        msg.id,
        int(msg.date.timestamp()),
        topico_da_mensagem(msg.reply_to) if dialogo.forum else None,
        texto,
        json.dumps(riscados, ensure_ascii=False) if riscados else None,
        1 if msg.media else 0,
    )


def _salvar(conn: sqlite3.Connection, linhas: list[tuple], chat_id: int, **estado) -> None:
    with conn:
        conn.executemany("INSERT OR IGNORE INTO mensagens VALUES (?,?,?,?,?,?,?)", linhas)
        sets = ", ".join(f"{k} = ?" for k in estado)
        conn.execute(
            f"UPDATE importacao SET {sets}, atualizado_em = ? WHERE chat_id = ?",
            (*estado.values(), int(time.time()), chat_id),
        )
    linhas.clear()


async def importar_chat(
    client: TelegramClient,
    conn: sqlite3.Connection,
    grupo: GrupoConfig,
    dialogo: Dialogo,
    dias: int,
) -> int:
    chat_id = dialogo.peer_id
    corte = datetime.now(timezone.utc) - timedelta(days=dias)
    filtro = json.dumps(list(grupo.topicos) if grupo.topicos else None)
    aceita = (lambda t: t in grupo.topicos) if grupo.topicos else (lambda t: True)

    with conn:
        conn.execute(
            "INSERT INTO chats VALUES (?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET "
            "titulo=excluded.titulo, username=excluded.username, forum=excluded.forum",
            (chat_id, dialogo.titulo, dialogo.username, int(dialogo.forum)),
        )
        st = conn.execute("SELECT * FROM importacao WHERE chat_id = ?", (chat_id,)).fetchone()
        if st is None or st["filtro"] != filtro:
            if st is not None:
                log.info("%s: tópicos mudaram, reimportando.", dialogo.titulo)
            conn.execute(
                "INSERT OR REPLACE INTO importacao VALUES (?,?,?,0,0,0,?)",
                (chat_id, filtro, dias, int(time.time())),
            )
        elif st["dias"] < dias:
            conn.execute(
                "UPDATE importacao SET dias = ?, completo = 0 WHERE chat_id = ?", (dias, chat_id)
            )
        st = conn.execute("SELECT * FROM importacao WHERE chat_id = ?", (chat_id,)).fetchone()

    entity = await client.get_input_entity(chat_id)
    max_id, min_id = st["max_id"], st["min_id"]
    novas = 0
    pend: list[tuple] = []

    # 1) mensagens novas desde a última importação
    if max_id:
        novo_max = max_id
        async for m in client.iter_messages(entity, min_id=max_id, wait_time=1):
            novo_max = max(novo_max, m.id)
            row = _linha(m, dialogo)
            if row and (row[3] is None or aceita(row[3])):
                pend.append(row)
                novas += 1
            if len(pend) >= LOTE:
                _salvar(conn, pend, chat_id)
        _salvar(conn, pend, chat_id, max_id=novo_max)
        max_id = novo_max

    # 2) histórico para trás até o corte
    if not st["completo"]:
        completo = 1
        vistas = 0
        async for m in client.iter_messages(entity, offset_id=min_id, wait_time=1):
            if m.date < corte:
                break
            if not max_id:
                max_id = m.id
            min_id = m.id
            vistas += 1
            row = _linha(m, dialogo)
            if row and (row[3] is None or aceita(row[3])):
                pend.append(row)
                novas += 1
            if len(pend) >= LOTE:
                _salvar(conn, pend, chat_id, max_id=max_id, min_id=min_id)
            if vistas % 2000 == 0:
                log.info("  %s: %d mensagens lidas (até %s)", dialogo.titulo, vistas, m.date.date())
        _salvar(conn, pend, chat_id, max_id=max_id, min_id=min_id, completo=completo)

    return novas


async def importar(client: TelegramClient, conn: sqlite3.Connection, grupos, dias: int) -> None:
    client.flood_sleep_threshold = 15 * 60  # Telethon dorme sozinho até 15 min
    total = 0
    for i, (grupo, dialogo) in enumerate(grupos, 1):
        log.info("[%d/%d] %s", i, len(grupos), dialogo.titulo)
        while True:
            try:
                n = await importar_chat(client, conn, grupo, dialogo, dias)
                break
            except errors.FloodWaitError as e:
                log.warning("Telegram pediu para esperar %d s (FloodWait). Aguardando...", e.seconds)
                await asyncio.sleep(e.seconds + 1)
            except (errors.ChannelPrivateError, errors.ChatAdminRequiredError) as e:
                log.error("  sem acesso a %s (%s); pulando.", dialogo.titulo, type(e).__name__)
                n = 0
                break
        total += n
        log.info("  %d mensagens com texto salvas.", n)
    log.info("Importação concluída: %d mensagens novas.", total)
