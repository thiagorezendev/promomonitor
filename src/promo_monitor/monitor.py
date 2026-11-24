"""Monitor em tempo real: lê as mensagens novas dos grupos da config e alerta pelo bot.

Fluxo de cada mensagem: guarda no histórico → regras → (dentro do limite e não
repetida nas últimas 24h) → alerta com o conteúdo original, a foto e o botão
"Abrir no grupo". Ao ligar, recupera o que chegou enquanto estava desligado
(importador incremental) e alerta o que for recente.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from telethon import events
from telethon.extensions import html as tg_html
from telethon.tl import types

from .bot import Bot, BotErro
from .config import AppConfig, Produto
from .grupos import Dialogo, topico_da_mensagem
from .historico import gravar_alerta, ja_alertado, menores, registrar
from .ia import hash_texto
from .importador import _linha, importar, trechos_riscados
from .regras import Ocorrencia, analisar
from .relatorio import brl

log = logging.getLogger(__name__)
TZ = ZoneInfo("America/Sao_Paulo")

RECUPERAR_ALERTA_ATE = 3 * 3600  # ao religar, alerta o que chegou há no máximo 3h
FOTO_MAX = 8 * 1024 * 1024
_ENTIDADES_OK = (
    types.MessageEntityBold, types.MessageEntityItalic, types.MessageEntityUnderline,
    types.MessageEntityStrike, types.MessageEntityCode, types.MessageEntityPre,
    types.MessageEntityTextUrl, types.MessageEntityUrl, types.MessageEntitySpoiler,
    types.MessageEntityBlockquote,
)


# ------------------------------------------------------------------ formatação
def _data(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d/%m")


def _parcelado(oc_parcelas, valor_parcela, total, sem_juros) -> str:
    juros = {True: " sem juros", False: " com juros", None: ""}[sem_juros]
    if valor_parcela:
        return f"{oc_parcelas}x {brl(valor_parcela)}{juros} = {brl(total)}"
    return f"{brl(total)} em {oc_parcelas}x{juros}"


def cabecalho(produto: Produto, oc: Ocorrencia, grupo: str, menor_avista, menor_parc, *, teste: bool = False) -> list[str]:
    """Linhas do cabeçalho do alerta, em texto puro (escapar antes de usar em HTML)."""
    L = [("[TESTE] " if teste else "") + f"🔔 {produto.nome}"]
    if oc.preco_avista is not None:
        L.append(f"💰 À vista: {brl(oc.preco_avista)}")
    if oc.preco_parcelado_total is not None:
        L.append(f"💳 Parcelado: {_parcelado(oc.parcelas, oc.valor_parcela, oc.preco_parcelado_total, oc.sem_juros)}")
    L.append(f"📍 {grupo}")
    comp = []
    if menor_avista:
        comp.append(f"à vista {brl(menor_avista.valor)} ({_data(menor_avista.data)}, {menor_avista.titulo})")
    if menor_parc:
        comp.append(f"parcelado {brl(menor_parc.valor)} ({_data(menor_parc.data)}, {menor_parc.titulo})")
    L.append("📉 Menor em 90 dias: " + (" · ".join(comp) if comp else "sem registro"))
    if oc.duvidas:
        L.append(f"⚠ Não confirmado: {', '.join(oc.duvidas)}")
    return L


def html_original(msg) -> str:
    ents = [e for e in (msg.entities or []) if isinstance(e, _ENTIDADES_OK)]
    return tg_html.unparse(msg.message or "", ents)


def montar(produto, oc, dialogo: Dialogo, msg, menor_avista, menor_parc, *, teste=False):
    """(html, texto_puro) do alerta completo: cabeçalho + mensagem original."""
    cab = cabecalho(produto, oc, dialogo.titulo, menor_avista, menor_parc, teste=teste)
    sep = "─" * 16
    h = "\n".join(f"<b>{html.escape(cab[0])}</b>" if i == 0 else html.escape(x) for i, x in enumerate(cab))
    return (f"{h}\n{sep}\n{html_original(msg)}", "\n".join(cab) + f"\n{sep}\n{msg.message or ''}", "\n".join(cab))


async def enviar_alerta(bot: Bot, client, produto, oc, dialogo, msg, menor_avista, menor_parc, *, teste=False):
    rico, plano, so_cab = montar(produto, oc, dialogo, msg, menor_avista, menor_parc, teste=teste)
    botao = ("Abrir no grupo", dialogo.link_mensagem(msg.id))
    foto = None
    if isinstance(getattr(msg, "media", None), types.MessageMediaPhoto):
        try:
            foto = await client.download_media(msg, file=bytes)
            if foto and len(foto) > FOTO_MAX:
                foto = None
        except Exception as e:  # noqa: BLE001 — sem foto, o alerta sai mesmo assim
            log.warning("Não consegui baixar a foto (%s); alerta sem foto.", type(e).__name__)
            foto = None
    if foto:
        from .bot import LIMITE_LEGENDA
        if len(rico) <= LIMITE_LEGENDA and len(plano) <= LIMITE_LEGENDA:
            await bot.foto(foto, rico, botao=botao, plano=plano)
            return
        cab_html = "\n".join(html.escape(x) for x in so_cab.split("\n"))
        await bot.foto(foto, cab_html, plano=so_cab)
    await bot.texto(rico, botao=botao, plano=plano)


# ------------------------------------------------------------------- monitor
class Monitor:
    def __init__(self, client, conn: sqlite3.Connection, cfg: AppConfig, grupos: list, bot: Bot):
        self.client, self.conn, self.cfg, self.bot = client, conn, cfg, bot
        self.por_chat = {d.peer_id: (g, d) for g, d in grupos}
        self.produtos = {p.nome: p for p in cfg.produtos}
        self.grupos = grupos
        self._em_andamento: set[tuple[str, int, int]] = set()
        self.stats = {"mensagens": 0, "alertas": 0, "repetidos": 0, "erros_envio": 0}

    def _aceita(self, chat_id: int, msg) -> tuple | None:
        par = self.por_chat.get(chat_id)
        if not par:
            return None
        g, d = par
        if g.topicos:
            t = topico_da_mensagem(msg.reply_to) if d.forum else None
            if t not in g.topicos:
                return None
        return g, d

    async def processar(self, chat_id: int, msg, *, alertar: bool = True, guardar: bool = True) -> None:
        par = self._aceita(chat_id, msg)
        if not par or not getattr(msg, "message", None):
            return
        _g, d = par
        self.stats["mensagens"] += 1
        if guardar:
            with self.conn:
                self.conn.execute("INSERT OR IGNORE INTO mensagens VALUES (?,?,?,?,?,?,?)", _linha(msg, d))
        riscados = trechos_riscados(msg) or None
        ts = int(msg.date.timestamp())
        th = hash_texto(msg.message)
        for oc in analisar(msg.message, self.cfg.produtos, self.cfg.exclusoes_globais, riscados):
            p = self.produtos[oc.produto]
            m_av, m_pa = menores(self.conn, p.nome, sem=(chat_id, msg.id))
            registrar(self.conn, chat_id, msg.id, ts, oc)
            if not (alertar and oc.dentro_do_limite):
                continue
            chave = (p.nome, chat_id, msg.id)
            if chave in self._em_andamento or self.conn.execute(
                "SELECT 1 FROM alertas WHERE produto = ? AND chat_id = ? AND msg_id = ?", chave
            ).fetchone():
                continue
            if ja_alertado(self.conn, p.nome, oc, th):
                self.stats["repetidos"] += 1
                log.info("Repetida (24h), sem alerta: %s %s em %s", p.nome, brl(oc.preco_avista or oc.preco_parcelado_total), d.titulo)
                continue
            self._em_andamento.add(chave)
            try:
                await enviar_alerta(self.bot, self.client, p, oc, d, msg, m_av, m_pa)
                gravar_alerta(self.conn, p.nome, chat_id, msg.id, oc, th)
                self.stats["alertas"] += 1
                log.info("ALERTA: %s · à vista %s · parcelado %s · %s", p.nome, brl(oc.preco_avista),
                         brl(oc.preco_parcelado_total), d.titulo)
            except BotErro as e:
                self.stats["erros_envio"] += 1
                log.error("Falha ao enviar alerta pelo bot: %s", e)
            finally:
                self._em_andamento.discard(chave)

    async def recuperar(self) -> None:
        """Busca o que chegou enquanto o monitor estava desligado (e completa importações pela metade)."""
        limite = time.time() - RECUPERAR_ALERTA_ATE

        async def nova(m, dialogo: Dialogo):
            # o importador já guardou a mensagem; aqui só regras/alerta
            await self.processar(dialogo.peer_id, m, alertar=m.date.timestamp() >= limite, guardar=False)

        await importar(self.client, self.conn, self.grupos, 90, ao_ler_novo=nova)

    async def relatorio_periodico(self) -> None:
        while True:
            await asyncio.sleep(3600)
            log.info("Última hora: %(mensagens)d mensagens · %(alertas)d alertas · %(repetidos)d repetidas · "
                     "%(erros_envio)d falhas de envio", self.stats)
            for k in self.stats:
                self.stats[k] = 0

    async def rodar(self) -> None:
        @self.client.on(events.NewMessage(chats=list(self.por_chat)))
        async def _nova(ev):
            try:
                await self.processar(ev.chat_id, ev.message)
            except Exception:  # noqa: BLE001 — uma mensagem ruim não derruba o monitor
                log.exception("Erro ao processar mensagem %s/%s", ev.chat_id, ev.message.id)

        tarefas = [asyncio.create_task(self.relatorio_periodico())]
        try:
            await self.recuperar()
        except Exception:  # noqa: BLE001
            log.exception("Falha ao recuperar mensagens atrasadas; seguindo só com as novas.")
        log.info("Monitorando %d grupos em tempo real.", len(self.por_chat))
        try:
            await self.client.run_until_disconnected()
        finally:
            for t in tarefas:
                t.cancel()
