"""Relatório de validação: o que o sistema teria encontrado no histórico."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import AppConfig, Produto
from .grupos import Dialogo
from .importador import progresso_esperado
from .regras import Ocorrencia, analisar, normalizar, termo_regex

TZ = ZoneInfo("America/Sao_Paulo")
JANELA_DEDUP = 24 * 3600


def brl(v: float | None) -> str:
    if v is None:
        return "-"
    return "R$ " + f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _data(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d/%m %H:%M")


@dataclass
class Achado:
    ts: int
    dialogo: Dialogo
    msg_id: int
    oc: Ocorrencia
    trecho: str
    outros_grupos: list[str] = field(default_factory=list)

    @property
    def chave(self):
        return (self.oc.preco_avista, self.oc.preco_parcelado_total)


def _trecho(texto: str, produto: Produto) -> str:
    rxs = [termo_regex(t) for t in produto.incluir]
    linhas = texto.split("\n")
    for orig, norm in zip(linhas, normalizar(texto).split("\n")):
        if any(rx.search(norm) for rx in rxs):
            t = orig.strip()
            return t if len(t) <= 110 else t[:107] + "..."
    return linhas[0][:110]


def _parcelado(oc: Ocorrencia) -> str:
    if oc.preco_parcelado_total is None:
        return "-"
    juros = {True: " s/juros", False: " c/juros", None: ""}[oc.sem_juros]
    return f"{oc.parcelas}x {brl(oc.valor_parcela)}{juros} = {brl(oc.preco_parcelado_total)}"


def _dedup(achados: list[Achado]) -> list[Achado]:
    """Mesma oferta (mesmos preços) em vários grupos dentro de 24h vira uma linha."""
    out: list[Achado] = []
    for a in sorted(achados, key=lambda a: a.ts):
        igual = None
        for b in reversed(out):
            if a.ts - b.ts > JANELA_DEDUP:
                break  # nada mais antigo pode ser repostagem
            if b.chave == a.chave:
                igual = b
                break
        if igual is None:
            out.append(a)
        elif igual.dialogo.peer_id != a.dialogo.peer_id and a.dialogo.titulo not in igual.outros_grupos:
            igual.outros_grupos.append(a.dialogo.titulo)
    return out


def _linha_achado(a: Achado) -> list[str]:
    grupos = a.dialogo.titulo + (f" (+{len(a.outros_grupos)} grupos)" if a.outros_grupos else "")
    duv = f"  ⚠ {', '.join(a.oc.duvidas)}" if a.oc.duvidas else ""
    return [
        f"  {_data(a.ts)}  à vista {brl(a.oc.preco_avista):>12}  |  parcelado {_parcelado(a.oc)}{duv}",
        f"      {a.trecho}",
        f"      {grupos} · {a.dialogo.link_mensagem(a.msg_id)}",
    ]


def gerar(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    grupos: list,  # [(GrupoConfig, Dialogo)]
    dias: int,
    todos: bool = False,
) -> str:
    agora = int(time.time())
    corte = agora - dias * 86400
    por_chat = {d.peer_id: (g, d) for g, d in grupos}
    achados: dict[str, list[Achado]] = {p.nome: [] for p in cfg.produtos}
    produtos = {p.nome: p for p in cfg.produtos}
    analisadas = 0

    ids = list(por_chat)
    marcadores = ",".join("?" * len(ids)) or "NULL"
    cur = conn.execute(
        f"SELECT chat_id, msg_id, data, topico, texto, riscados FROM mensagens "
        f"WHERE data >= ? AND chat_id IN ({marcadores})",
        (corte, *ids),
    )
    for row in cur:
        g, d = por_chat[row["chat_id"]]
        if g.topicos and row["topico"] not in g.topicos:
            continue
        analisadas += 1
        riscados = json.loads(row["riscados"]) if row["riscados"] else None
        for oc in analisar(row["texto"], cfg.produtos, cfg.exclusoes_globais, riscados):
            achados[oc.produto].append(
                Achado(row["data"], d, row["msg_id"], oc, _trecho(row["texto"], produtos[oc.produto]))
            )

    pend = sem_import = 0
    for g, d in grupos:
        estados = [
            conn.execute(
                "SELECT completo FROM importacao WHERE chat_id = ? AND topico = ? AND filtro = ?", chave
            ).fetchone()
            for chave in progresso_esperado(g, d)
        ]
        if all(e is None for e in estados):
            sem_import += 1
        elif not all(e is not None and e["completo"] for e in estados):
            pend += 1

    inicio = datetime.fromtimestamp(corte, TZ).strftime("%d/%m/%Y")
    fim = datetime.fromtimestamp(agora, TZ).strftime("%d/%m/%Y %H:%M")
    L = [
        "RELATÓRIO DE VALIDAÇÃO — somente regras (sem IA)",
        f"Período: {inicio} a {fim} ({dias} dias) · {len(grupos)} grupos · "
        f"{analisadas:,} mensagens analisadas".replace(",", "."),
    ]
    if pend or sem_import:
        L.append(f"⚠ Importação incompleta: {pend} grupo(s) pela metade, {sem_import} não importado(s). "
                 "Rode 'importar' de novo.")
    L.append("Repostagens da mesma oferta (mesmo preço, 24h) aparecem uma vez só.")

    for p in cfg.produtos:
        lista = achados[p.nome]
        dentro = _dedup([a for a in lista if a.oc.dentro_do_limite])
        acima = [a for a in lista if not a.oc.dentro_do_limite and "sem preço identificado" not in a.oc.duvidas]
        sem_preco = _dedup([a for a in lista if "sem preço identificado" in a.oc.duvidas])
        acima_d = _dedup(acima)

        limites = []
        if p.preco_max is not None:
            limites.append(f"à vista ≤ {brl(p.preco_max)}")
        if p.preco_max_parcelado is not None:
            limites.append(f"parcelado ≤ {brl(p.preco_max_parcelado)}")
        L += ["", "=" * 100, f"{p.nome}  ({' · '.join(limites)}; abaixo de {brl(p.preco_min)} é ignorado)", "=" * 100]

        com_avista = [a for a in lista if a.oc.preco_avista is not None]
        com_parc = [a for a in lista if a.oc.preco_parcelado_total is not None]
        if com_avista:
            m = min(com_avista, key=lambda a: (a.oc.preco_avista, a.ts))
            L.append(f"Menor à vista no período:   {brl(m.oc.preco_avista)} em {_data(m.ts)} — {m.dialogo.titulo}")
        if com_parc:
            sj = [a for a in com_parc if a.oc.sem_juros is not False] or com_parc
            m = min(sj, key=lambda a: (a.oc.preco_parcelado_total, a.ts))
            L.append(f"Menor parcelado no período: {_parcelado(m.oc)} em {_data(m.ts)} — {m.dialogo.titulo}")
        L.append(
            f"Mensagens que citam o produto: {len(lista)} → ofertas distintas: dentro do limite "
            f"{len(dentro)} · acima {len(acima_d)} · sem preço {len(sem_preco)}"
        )

        L += ["", f"--- DENTRO DO LIMITE (teriam gerado alerta): {len(dentro)} ---"]
        for a in dentro:
            L += _linha_achado(a)

        L += ["", f"--- ACIMA DO LIMITE: {len(acima_d)} ofertas ---"]
        mostrar = acima_d if todos else sorted(acima_d, key=lambda a: min(
            x for x in (a.oc.preco_avista, a.oc.preco_parcelado_total) if x is not None))[:10]
        if not todos and len(acima_d) > 10:
            L.append("  (as 10 mais baratas; use --todos para ver todas)")
        for a in mostrar:
            L += _linha_achado(a)

        L += ["", f"--- MENCIONAM O PRODUTO MAS SEM PREÇO IDENTIFICADO: {len(sem_preco)} ---"]
        for a in (sem_preco if todos else sem_preco[-15:]):
            L += _linha_achado(a)
        if not todos and len(sem_preco) > 15:
            L.append("  (as 15 mais recentes; use --todos para ver todas)")

    return "\n".join(L) + "\n"
