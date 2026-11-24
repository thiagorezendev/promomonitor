"""Comandos do dono pelo bot (/produtos, /novo, /preco, /remover, /menor).

Segurança: só é atendida mensagem em chat privado cujo remetente E chat sejam o
``chat_id`` da config. Qualquer outra pessoa é ignorada em silêncio (nem fica
sabendo que o bot existe). Mensagens antigas (bot desligado há mais de 1 dia)
são descartadas. Os comandos só mexem em produtos.
"""

from __future__ import annotations

import asyncio
import logging
import time

from .bot import BotErro
from .historico import menores, reconstruir_se_preciso
from .produtos_bot import AJUDA, ErroComando, achar, efetivos, origem, parse_novo, parse_preco, remover, salvar
from .relatorio import brl

log = logging.getLogger(__name__)

IDADE_MAX = 24 * 3600
MAX_TEXTO = 2000


def _descrever(p, fonte: str) -> str:
    limites = []
    if p.preco_max is not None:
        limites.append(f"à vista ≤ {brl(p.preco_max)}")
    if p.preco_max_parcelado is not None:
        limites.append(f"parcelado ≤ {brl(p.preco_max_parcelado)}")
    fora = f"\n  fora: {', '.join(p.excluir)}" if p.excluir else ""
    if p.exigir:
        fora += "\n  exige: " + " e ".join("(" + " ou ".join(g) + ")" if len(g) > 1 else g[0] for g in p.exigir)
    return (f"• {p.nome}  [{fonte}]\n  termos: {', '.join(p.incluir)}{fora}\n"
            f"  {' · '.join(limites)} · mín. {brl(p.preco_min)}")


class Comandos:
    def __init__(self, monitor, data_dir):
        self.mon = monitor
        self.data_dir = data_dir
        self._reconstrucao: asyncio.Task | None = None

    @property
    def conn(self):
        return self.mon.conn

    # ------------------------------------------------------------- recepção
    def do_dono(self, upd: dict) -> dict | None:
        m = upd.get("message")
        if not isinstance(m, dict):
            return None
        dono = self.mon.bot.chat_id
        chat, de = m.get("chat") or {}, m.get("from") or {}
        if chat.get("type") != "private" or chat.get("id") != dono or de.get("id") != dono or de.get("is_bot"):
            return None
        if not isinstance(m.get("text"), str) or time.time() - m.get("date", 0) > IDADE_MAX:
            return None
        return m

    async def ouvir(self) -> None:
        offset = None
        avisou_conflito = False
        while True:
            try:
                updates = await self.mon.bot.receber(offset)
            except BotErro as e:
                if "409" in str(e):
                    if not avisou_conflito:
                        log.error("Outro programa está lendo este bot (409). Comandos pausados; "
                                  "confira se não há outro monitor ligado com o mesmo token.")
                        avisou_conflito = True
                    await asyncio.sleep(60)
                else:
                    log.warning("Falha ao buscar comandos do bot (%s); tentando de novo.", e)
                    await asyncio.sleep(10)
                continue
            avisou_conflito = False
            for upd in updates:
                offset = max(offset or 0, upd.get("update_id", 0) + 1)
                m = self.do_dono(upd)
                if m is None:
                    continue
                try:
                    resposta = await self.tratar(m["text"][:MAX_TEXTO])
                except ErroComando as e:
                    resposta = f"❌ {e}"
                except Exception:  # noqa: BLE001 — comando ruim não derruba o monitor
                    log.exception("Erro ao tratar comando do bot")
                    resposta = "❌ Erro inesperado (veja o log)."
                if resposta:
                    try:
                        await self.mon.bot.responder(resposta)
                    except BotErro as e:
                        log.error("Não consegui responder ao comando: %s", e)

    # ------------------------------------------------------------- comandos
    async def tratar(self, texto: str) -> str:
        texto = texto.strip()
        if not texto.startswith("/"):
            return "Não entendi. Mande /ajuda para ver os comandos."
        cmd, _, args = texto.partition("\n") if " " not in texto.split("\n", 1)[0] else texto.partition(" ")
        cmd = cmd.split("@", 1)[0].lower()
        produtos = self.mon.cfg.produtos

        if cmd in ("/start", "/ajuda", "/help"):
            return AJUDA
        if cmd == "/produtos":
            if not produtos:
                return "Nenhum produto monitorado. Cadastre com /novo (veja /ajuda)."
            return f"📋 Produtos monitorados ({len(produtos)}):\n\n" + "\n\n".join(
                _descrever(p, origem(self.conn, p.nome)) for p in produtos)
        if cmd == "/menor":
            if not args.strip():
                raise ErroComando("Use: /menor <nome do produto>")
            p = achar(args, produtos)
            return self._menores_txt(p.nome)
        if cmd == "/novo":
            if not args.strip():
                return "Para cadastrar, mande o nome e os campos. Exemplo:\n\n" + AJUDA.split("Exemplo:\n\n", 1)[1]
            p, avisos = parse_novo(args, produtos)
            existia = any(x.nome.lower() == p.nome.lower() for x in produtos)
            salvar(self.conn, p)
            self._aplicar()
            txt = ("✅ Atualizado:\n" if existia else "✅ Cadastrado:\n") + _descrever(p, "bot")
            if avisos:
                txt += "\n\nObs.: " + "\n".join(avisos)
            return txt + self._agendar_historico(p.nome)
        if cmd == "/preco":
            p = parse_preco(args, produtos)
            salvar(self.conn, p)
            self._aplicar()
            return "✅ Limite atualizado:\n" + _descrever(p, "bot")
        if cmd == "/remover":
            if not args.strip():
                raise ErroComando("Use: /remover <nome do produto>")
            p = achar(args, produtos)
            remover(self.conn, p.nome)
            self._aplicar()
            return f"🗑 \"{p.nome}\" não é mais monitorado. (Para voltar, use /novo.)"
        return "Comando desconhecido. Mande /ajuda para ver os comandos."

    def _aplicar(self) -> None:
        self.mon.atualizar_produtos(efetivos(self.conn, self.mon.cfg_base))

    def _menores_txt(self, nome: str) -> str:
        av, pa = menores(self.conn, nome)
        if not av and not pa:
            return f"📉 {nome}: nenhuma oferta nos últimos 90 dias."
        L = [f"📉 {nome} — menor preço em 90 dias:"]
        if av:
            L.append(f"à vista {brl(av.valor)} em {time.strftime('%d/%m', time.localtime(av.data))} — {av.titulo}")
        if pa:
            sj = " sem juros" if pa.sem_juros else ""
            L.append(f"parcelado {brl(pa.valor)} ({pa.parcelas}x{sj}) em "
                     f"{time.strftime('%d/%m', time.localtime(pa.data))} — {pa.titulo}")
        return "\n".join(L)

    def _agendar_historico(self, nome: str) -> str:
        """Refaz o histórico de preços em segundo plano (conexão própria) e avisa o resultado."""
        if self.data_dir is None:
            return ""

        async def tarefa():
            from .db import conectar

            def refazer():
                conn = conectar(self.data_dir)
                try:
                    reconstruir_se_preciso(conn, self.mon.cfg, self.mon.grupos)
                finally:
                    conn.close()

            try:
                await asyncio.to_thread(refazer)
                await self.mon.bot.responder(self._menores_txt(nome))
            except Exception:  # noqa: BLE001
                log.exception("Falha ao montar o histórico do produto novo")

        anterior = self._reconstrucao

        async def em_fila():
            if anterior and not anterior.done():  # uma reconstrução por vez
                await asyncio.gather(anterior, return_exceptions=True)
            await tarefa()

        self._reconstrucao = asyncio.create_task(em_fila())
        return "\n\n⏳ Buscando o menor preço nos últimos 90 dias (pode levar alguns minutos)..."
