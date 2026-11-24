"""Monitor em tempo real: lê as mensagens novas dos grupos da config e alerta pelo bot.

Fluxo de cada mensagem: guarda no histórico → regras → (dentro do limite e não
repetida na última hora, configurável) → alerta com o conteúdo original, a foto e o botão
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
from .ia import Cota, CotaEsgotada, IAErro, classificar, gravar_cache, hash_texto, ler_cache_um
from .importador import _linha, importar, trechos_riscados
from .regras import Ocorrencia, analisar
from .relatorio import brl, com_ia

log = logging.getLogger(__name__)
TZ = ZoneInfo("America/Sao_Paulo")

RECUPERAR_ALERTA_ATE = 3 * 3600  # ao religar, alerta o que chegou há no máximo 3h
FOTO_MAX = 8 * 1024 * 1024
PRAZO_IA = 12  # s: a promoção não pode esperar; depois disso, vale a regra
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


def cabecalho(produto: Produto, oc: Ocorrencia, grupo: str, menor_avista, menor_parc, *, teste: bool = False,
              ia_ok: str | None = None, ia_falha: str | None = None) -> list[str]:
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
    if ia_ok is not None:
        L.append("🤖 Confirmado pela IA" + (f": {ia_ok}" if ia_ok else ""))
    elif oc.duvidas:
        extra = f" · IA indisponível ({ia_falha})" if ia_falha else ""
        L.append(f"⚠ Não confirmado: {', '.join(oc.duvidas)}{extra}")
    return L


def html_original(msg) -> str:
    ents = [e for e in (msg.entities or []) if isinstance(e, _ENTIDADES_OK)]
    return tg_html.unparse(msg.message or "", ents)


def montar(produto, oc, dialogo: Dialogo, msg, menor_avista, menor_parc, *, teste=False, **ia):
    """(html, texto_puro, cabeçalho puro) do alerta: cabeçalho + mensagem original."""
    cab = cabecalho(produto, oc, dialogo.titulo, menor_avista, menor_parc, teste=teste, **ia)
    sep = "─" * 16
    h = "\n".join(f"<b>{html.escape(cab[0])}</b>" if i == 0 else html.escape(x) for i, x in enumerate(cab))
    return (f"{h}\n{sep}\n{html_original(msg)}", "\n".join(cab) + f"\n{sep}\n{msg.message or ''}", "\n".join(cab))


async def enviar_alerta(bot: Bot, client, produto, oc, dialogo, msg, menor_avista, menor_parc, *, teste=False, **ia):
    rico, plano, so_cab = montar(produto, oc, dialogo, msg, menor_avista, menor_parc, teste=teste, **ia)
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
    def __init__(self, client, conn: sqlite3.Connection, cfg: AppConfig, grupos: list, bot: Bot,
                 chave_ia: str = "", data_dir=None, ouvir_comandos: bool = False):
        self.client, self.conn, self.cfg, self.bot = client, conn, cfg, bot
        self.cfg_base = cfg
        self.janela = cfg.notificacao.repetir_apos_minutos * 60  # config.yaml puro; produtos do bot vão por cima (produtos_bot.efetivos)
        self.data_dir = data_dir
        self.ouvir_comandos = ouvir_comandos
        self.chave_ia = chave_ia
        self.ia_ligada = bool(cfg.ia.habilitada and chave_ia and cfg.ia.modelos)
        self.cota = Cota(conn, cfg.ia)
        self._trava_ia = asyncio.Lock()
        self.por_chat = {d.peer_id: (g, d) for g, d in grupos}
        self.produtos = {p.nome: p for p in cfg.produtos}
        self.grupos = grupos
        self._em_andamento: set[tuple[str, int, int]] = set()
        self.stats = {"mensagens": 0, "alertas": 0, "repetidos": 0, "erros_envio": 0,
                      "ia_consultas": 0, "ia_descartes": 0, "ia_falhas": 0}

    def atualizar_produtos(self, cfg: AppConfig) -> None:
        """Troca a lista de produtos sem reiniciar (comandos do bot)."""
        self.cfg = cfg
        self.produtos = {p.nome: p for p in cfg.produtos}
        log.info("Produtos monitorados agora: %s", ", ".join(self.produtos) or "(nenhum)")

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
            chave = (p.nome, chat_id, msg.id)
            if not (alertar and oc.dentro_do_limite):
                registrar(self.conn, chat_id, msg.id, ts, oc)
                continue
            if chave in self._em_andamento or self.conn.execute(
                "SELECT 1 FROM alertas WHERE produto = ? AND chat_id = ? AND msg_id = ?", chave
            ).fetchone():
                continue
            # repetida pelas regras: nem gasta IA
            if ja_alertado(self.conn, p.nome, oc, th, janela=self.janela):
                registrar(self.conn, chat_id, msg.id, ts, oc)
                self._repetida(p, oc, d)
                continue
            self._em_andamento.add(chave)
            try:
                await self._decidir_e_alertar(p, oc, d, msg, chat_id, ts, th)
            finally:
                self._em_andamento.discard(chave)

    def _repetida(self, p: Produto, oc: Ocorrencia, d: Dialogo) -> None:
        self.stats["repetidos"] += 1
        log.info("Repetida (já alertada há menos de %d min), sem alerta: %s %s em %s", self.janela // 60, p.nome,
                 brl(oc.preco_avista or oc.preco_parcelado_total), d.titulo)

    async def _decidir_e_alertar(self, p: Produto, oc: Ocorrencia, d: Dialogo, msg, chat_id, ts, th) -> None:
        ia = {}
        if not oc.certeza_alta and self.ia_ligada:
            c, falha = await self._consultar_ia(p, msg.message, th)
            if c is not None and not c.e_o_produto:
                self.stats["ia_descartes"] += 1
                log.info("IA descartou (%s): %s %s em %s", c.motivo, p.nome,
                         brl(oc.preco_avista or oc.preco_parcelado_total), d.titulo)
                return
            if c is not None:
                oc = com_ia(p, oc, c)  # preço da IA; sem preço dela, fica o das regras
                ia["ia_ok"] = c.motivo
            else:
                ia["ia_falha"] = falha
        registrar(self.conn, chat_id, msg.id, ts, oc)
        if not oc.dentro_do_limite:
            log.info("IA corrigiu o preço para acima do limite: %s %s em %s", p.nome,
                     brl(oc.preco_avista or oc.preco_parcelado_total), d.titulo)
            return
        if ia.get("ia_ok") is not None and ja_alertado(self.conn, p.nome, oc, th, janela=self.janela):
            self._repetida(p, oc, d)
            return
        m_av, m_pa = menores(self.conn, p.nome, sem=(chat_id, msg.id))
        try:
            await enviar_alerta(self.bot, self.client, p, oc, d, msg, m_av, m_pa, **ia)
            gravar_alerta(self.conn, p.nome, chat_id, msg.id, oc, th)
            self.stats["alertas"] += 1
            log.info("ALERTA%s: %s · à vista %s · parcelado %s · %s",
                     " (IA ✓)" if "ia_ok" in ia else " (sem IA)" if "ia_falha" in ia else "",
                     p.nome, brl(oc.preco_avista), brl(oc.preco_parcelado_total), d.titulo)
        except BotErro as e:
            self.stats["erros_envio"] += 1
            log.error("Falha ao enviar alerta pelo bot: %s", e)

    async def _consultar_ia(self, p: Produto, texto: str, th: str):
        """(Classificacao, None) ou (None, motivo da falha). Nunca levanta: falha = vale a regra."""
        c = ler_cache_um(self.conn, p, th)
        if c is not None:
            return c, None
        try:
            async with self._trava_ia:
                self.stats["ia_consultas"] += 1
                modelo, out = await asyncio.wait_for(
                    asyncio.to_thread(classificar, self.chave_ia, self.cfg.ia.modelos, p, {1: texto}, self.cota,
                                      timeout=PRAZO_IA, historico=False, prazo=PRAZO_IA),
                    PRAZO_IA + 5,
                )
        except CotaEsgotada:
            self.stats["ia_falhas"] += 1
            return None, "cota do dia esgotada"
        except (IAErro, asyncio.TimeoutError) as e:
            self.stats["ia_falhas"] += 1
            log.warning("IA não respondeu a tempo (%s); alerta pelas regras.", e or "timeout")
            return None, "não respondeu a tempo"
        c = out.get(1)
        if c is None:
            self.stats["ia_falhas"] += 1
            return None, "resposta inválida"
        gravar_cache(self.conn, p, modelo, {th: c})
        return c, None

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
                     "%(erros_envio)d falhas de envio · IA: %(ia_consultas)d consultas, %(ia_descartes)d descartes, "
                     "%(ia_falhas)d falhas", self.stats)
            for k in self.stats:
                self.stats[k] = 0

    async def backup_diario(self) -> None:
        """Uma cópia do banco por dia (a partir das 4h), mantendo as últimas 7."""
        from .backup import fazer_backup, precisa_hoje

        falhou_hoje = None
        while True:
            hoje = datetime.now(TZ).date()
            if precisa_hoje(self.data_dir) and falhou_hoje != hoje:
                try:
                    await asyncio.to_thread(fazer_backup, self.data_dir)
                except Exception as e:  # noqa: BLE001 — backup nunca derruba o monitor
                    falhou_hoje = hoje
                    log.exception("Backup diário falhou.")
                    try:
                        await self.bot.texto(f"⚠ O backup diário do banco falhou: {type(e).__name__}. Veja o log.")
                    except BotErro:
                        pass
            await asyncio.sleep(600)

    async def rodar(self) -> None:
        @self.client.on(events.NewMessage(chats=list(self.por_chat)))
        async def _nova(ev):
            try:
                await self.processar(ev.chat_id, ev.message)
            except Exception:  # noqa: BLE001 — uma mensagem ruim não derruba o monitor
                log.exception("Erro ao processar mensagem %s/%s", ev.chat_id, ev.message.id)

        tarefas = [asyncio.create_task(self.relatorio_periodico())]
        if self.data_dir is not None:
            tarefas.append(asyncio.create_task(self.backup_diario()))
        if self.ouvir_comandos:
            from .comandos import Comandos

            tarefas.append(asyncio.create_task(Comandos(self, self.data_dir).ouvir()))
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
