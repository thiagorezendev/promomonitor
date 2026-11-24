"""Importador de histórico: últimos N dias de cada grupo da config, retomável.

Guarda **todas** as mensagens com texto (não só as dos produtos atuais), para que
um produto novo na config possa ser consultado no histórico sem reimportar.

Supergrupo com tópicos escolhidos: cada tópico é lido separadamente
(``messages.GetReplies``), sem varrer o grupo inteiro. Exceção: o tópico
"Geral" (ID 1) não pode ser lido assim; se ele estiver na lista, o grupo é
varrido inteiro e só os tópicos escolhidos são guardados.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, errors, functions, helpers
from telethon.tl import types

from .config import GrupoConfig
from .grupos import TOPICO_GERAL, Dialogo, topico_da_mensagem

log = logging.getLogger(__name__)

LOTE = 200  # mensagens por commit
GRUPO_INTEIRO = 0  # chave de progresso quando o grupo é varrido inteiro
PAUSA = 1.0  # segundos entre páginas de 100 (evita FloodWait)


def trechos_riscados(msg) -> list[str]:
    """Trechos com formatação riscada (preço "de"). Offsets do Telegram são UTF-16."""
    ents = [e for e in (msg.entities or []) if isinstance(e, types.MessageEntityStrike)]
    if not ents or not msg.message:
        return []
    sur = helpers.add_surrogate(msg.message)
    return [helpers.del_surrogate(sur[e.offset : e.offset + e.length]) for e in ents]


def _linha(msg, dialogo: Dialogo, topico_fixo: int | None = None) -> tuple | None:
    texto = getattr(msg, "message", None)
    if not texto:
        return None
    riscados = trechos_riscados(msg)
    if topico_fixo is not None:
        topico = topico_fixo
    else:
        topico = topico_da_mensagem(msg.reply_to) if dialogo.forum else None
    return (
        dialogo.peer_id,
        msg.id,
        int(msg.date.timestamp()),
        topico,
        texto,
        json.dumps(riscados, ensure_ascii=False) if riscados else None,
        1 if msg.media else 0,
    )


async def _iter_topico(client, entity, topico: int, *, offset_id: int = 0, min_id: int = 0):
    """Mensagens de um tópico, da mais nova para a mais antiga.

    Paginação própria com ``messages.GetReplies``: o iterador do Telethon para cedo
    em tópicos porque o Telegram às vezes devolve, numa página, mensagens mais
    novas que o ``offset_id`` pedido. Aqui elas são descartadas e a leitura segue.
    """
    offset = offset_id
    while True:
        res = await client(
            functions.messages.GetRepliesRequest(
                peer=entity, msg_id=topico, offset_id=offset, offset_date=None,
                add_offset=0, limit=100, max_id=0, min_id=min_id, hash=0,
            )
        )
        msgs = sorted(
            (m for m in res.messages if (not offset or m.id < offset) and m.id > min_id),
            key=lambda m: -m.id,
        )
        if not msgs:
            return
        for m in msgs:
            yield m
        offset = msgs[-1].id
        await asyncio.sleep(PAUSA)


def _salvar(conn: sqlite3.Connection, linhas: list[tuple], chave: tuple[int, int], **estado) -> int:
    """Grava o lote e o progresso na mesma transação. Retorna quantas mensagens eram novas."""
    with conn:
        cur = conn.executemany("INSERT OR IGNORE INTO mensagens VALUES (?,?,?,?,?,?,?)", linhas)
        inseridas = max(cur.rowcount, 0)
        if estado:
            sets = ", ".join(f"{k} = ?" for k in estado)
            conn.execute(
                f"UPDATE importacao SET {sets}, atualizado_em = ? WHERE chat_id = ? AND topico = ?",
                (*estado.values(), int(time.time()), *chave),
            )
    linhas.clear()
    return inseridas


def _estado(conn, chave: tuple[int, int], filtro: str, dias: int, rotulo: str) -> sqlite3.Row:
    with conn:
        st = conn.execute(
            "SELECT * FROM importacao WHERE chat_id = ? AND topico = ?", chave
        ).fetchone()
        if st is None or st["filtro"] != filtro:
            if st is not None:
                log.info("  %s: tópicos mudaram, relendo.", rotulo)
            conn.execute(
                "INSERT OR REPLACE INTO importacao VALUES (?,?,?,?,0,0,0,?)",
                (*chave, filtro, dias, int(time.time())),
            )
        elif st["dias"] < dias:
            conn.execute(
                "UPDATE importacao SET dias = ?, completo = 0 WHERE chat_id = ? AND topico = ?",
                (dias, *chave),
            )
        return conn.execute(
            "SELECT * FROM importacao WHERE chat_id = ? AND topico = ?", chave
        ).fetchone()


async def _ler(
    client: TelegramClient,
    conn: sqlite3.Connection,
    entity,
    dialogo: Dialogo,
    dias: int,
    *,
    topico: int | None,  # None = grupo inteiro
    aceita=lambda t: True,
    ao_ler=None,  # async (msg, dialogo): chamado para cada mensagem lida (usado pelo monitor)
) -> int:
    """Lê um fluxo (grupo inteiro ou um tópico), retomando do progresso salvo."""
    chave = (dialogo.peer_id, GRUPO_INTEIRO if topico is None else topico)
    rotulo = dialogo.titulo if topico is None else f"{dialogo.titulo} / tópico {topico}"
    filtro = getattr(aceita, "filtro", "")
    st = _estado(conn, chave, filtro, dias, rotulo)
    corte = datetime.now(timezone.utc) - timedelta(days=dias)
    extra = {} if topico is None else {"reply_to": topico}

    max_id, min_id = st["max_id"], st["min_id"]
    novas = 0
    pend: list[tuple] = []

    def mensagens(**kw):
        if topico is None:
            return client.iter_messages(entity, wait_time=PAUSA, **kw)
        return _iter_topico(client, entity, topico, **kw)

    async def guardar(m) -> None:
        row = _linha(m, dialogo, topico)
        if row and (row[3] is None or aceita(row[3])):
            pend.append(row)
            if ao_ler is not None:
                await ao_ler(m, dialogo)

    # 1) mensagens novas desde a última leitura
    if max_id:
        novo_max = max_id
        async for m in mensagens(min_id=max_id):
            novo_max = max(novo_max, m.id)
            await guardar(m)
            if len(pend) >= LOTE:
                novas += _salvar(conn, pend, chave)
        novas += _salvar(conn, pend, chave, max_id=novo_max)
        max_id = novo_max

    # 2) histórico para trás até o corte
    if not st["completo"]:
        vistas = 0
        async for m in mensagens(offset_id=min_id):
            if m.date < corte:
                break
            if not max_id:
                max_id = m.id
            min_id = m.id
            vistas += 1
            await guardar(m)
            if len(pend) >= LOTE:
                novas += _salvar(conn, pend, chave, max_id=max_id, min_id=min_id)
            if vistas % 2000 == 0:
                log.info("  %s: %d mensagens lidas (até %s)", rotulo, vistas, m.date.date())
        novas += _salvar(conn, pend, chave, max_id=max_id, min_id=min_id, completo=1)

    return novas


class _Filtro:
    """Aceita só os tópicos escolhidos (usado na varredura do grupo inteiro)."""

    def __init__(self, topicos):
        self.topicos = set(topicos) if topicos else None
        self.filtro = json.dumps(sorted(self.topicos)) if self.topicos else ""

    def __call__(self, t) -> bool:
        return self.topicos is None or t in self.topicos


def _por_topico(grupo: GrupoConfig, dialogo: Dialogo) -> bool:
    return bool(dialogo.forum and grupo.topicos and TOPICO_GERAL not in grupo.topicos)


def progresso_esperado(grupo: GrupoConfig, dialogo: Dialogo) -> list[tuple[int, int, str]]:
    """Chaves (chat_id, topico, filtro) que precisam estar completas para este grupo."""
    if _por_topico(grupo, dialogo):
        return [(dialogo.peer_id, t, "") for t in grupo.topicos]
    return [(dialogo.peer_id, GRUPO_INTEIRO, _Filtro(grupo.topicos).filtro)]


async def importar_chat(
    client: TelegramClient,
    conn: sqlite3.Connection,
    grupo: GrupoConfig,
    dialogo: Dialogo,
    dias: int,
    ao_ler=None,
) -> int:
    with conn:
        conn.execute(
            "INSERT INTO chats VALUES (?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET "
            "titulo=excluded.titulo, username=excluded.username, forum=excluded.forum",
            (dialogo.peer_id, dialogo.titulo, dialogo.username, int(dialogo.forum)),
        )
    entity = await client.get_input_entity(dialogo.peer_id)

    if _por_topico(grupo, dialogo):
        total = 0
        for t in grupo.topicos:
            total += await _ler(client, conn, entity, dialogo, dias, topico=t, ao_ler=ao_ler)
        return total
    return await _ler(client, conn, entity, dialogo, dias, topico=None, aceita=_Filtro(grupo.topicos), ao_ler=ao_ler)


async def importar(client: TelegramClient, conn: sqlite3.Connection, grupos, dias: int, ao_ler_novo=None) -> None:
    client.flood_sleep_threshold = 15 * 60  # Telethon dorme sozinho até 15 min
    total = 0
    for i, (grupo, dialogo) in enumerate(grupos, 1):
        log.info("[%d/%d] %s", i, len(grupos), dialogo.titulo)
        while True:
            try:
                n = await importar_chat(client, conn, grupo, dialogo, dias, ao_ler_novo)
                break
            except errors.FloodWaitError as e:
                log.warning("Telegram pediu para esperar %d s (FloodWait). Aguardando...", e.seconds)
                await asyncio.sleep(e.seconds + 1)
            except (errors.ChannelPrivateError, errors.ChatAdminRequiredError) as e:
                log.error("  sem acesso a %s (%s); pulando.", dialogo.titulo, type(e).__name__)
                n = 0
                break
        total += n
        log.info("  %d mensagens novas salvas.", n)
    log.info("Importação concluída: %d mensagens novas.", total)
