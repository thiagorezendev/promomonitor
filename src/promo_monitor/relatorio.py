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
from .ia import Classificacao, hash_texto, ler_cache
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
    texto_hash: str = ""
    regras: Ocorrencia | None = None  # o que as regras acharam, quando a IA mudou algo
    ia: Classificacao | None = None
    outros_grupos: list[str] = field(default_factory=list)

    def mesma_oferta(self, b: "Achado") -> bool:
        """Mesmo preço à vista; sem à vista, mesmo total parcelado.

        (Uma repostagem às vezes traz o parcelamento e a outra não: continua a mesma oferta.)
        """
        x, y = self.oc, b.oc
        if x.preco_avista is not None or y.preco_avista is not None:
            return x.preco_avista == y.preco_avista
        return x.preco_parcelado_total == y.preco_parcelado_total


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
            if b.mesma_oferta(a):
                igual = b
                break
        if igual is None:
            out.append(a)
        elif igual.dialogo.peer_id != a.dialogo.peer_id and a.dialogo.titulo not in igual.outros_grupos:
            igual.outros_grupos.append(a.dialogo.titulo)
    return out


def _grupos_txt(a: Achado) -> str:
    if not a.outros_grupos:
        return a.dialogo.titulo
    extra = ", ".join(a.outros_grupos[:6]) + (f" e mais {len(a.outros_grupos) - 6}" if len(a.outros_grupos) > 6 else "")
    return f"{a.dialogo.titulo} (também em: {extra})"


def _linha_achado(a: Achado, com_ia: bool = False) -> list[str]:
    duv = f"  ⚠ {', '.join(a.oc.duvidas)}" if a.oc.duvidas else ""
    marca = ""
    if com_ia:
        marca = "[IA ✓] " if a.ia and a.ia.e_o_produto else "[IA ✗] " if a.ia else "[regras] "
    out = [
        f"  {_data(a.ts)}  {marca}à vista {brl(a.oc.preco_avista):>12}  |  parcelado {_parcelado(a.oc)}{duv}",
        f"      {a.trecho}",
    ]
    if a.regras is not None:
        out.append(f"      regras diziam: à vista {brl(a.regras.preco_avista)} | parcelado {_parcelado(a.regras)}")
    if a.ia is not None and a.ia.motivo:
        out.append(f"      IA: {a.ia.motivo}")
    out.append(f"      {_grupos_txt(a)} · {a.dialogo.link_mensagem(a.msg_id)}")
    return out


def candidatos(conn: sqlite3.Connection, cfg: AppConfig, grupos: list, dias: int):
    """Mensagens do período em que as regras acharam algum produto.

    Retorna (mensagens analisadas, [(row, Ocorrencia)]); row tem chat_id, msg_id, data, texto.
    """
    corte = int(time.time()) - dias * 86400
    por_chat = {d.peer_id: g for g, d in grupos}
    ids = list(por_chat)
    marcadores = ",".join("?" * len(ids)) or "NULL"
    cur = conn.execute(
        f"SELECT chat_id, msg_id, data, topico, texto, riscados FROM mensagens "
        f"WHERE data >= ? AND chat_id IN ({marcadores})",
        (corte, *ids),
    )
    analisadas = 0
    out = []
    for row in cur:
        g = por_chat[row["chat_id"]]
        if g.topicos and row["topico"] not in g.topicos:
            continue
        analisadas += 1
        riscados = json.loads(row["riscados"]) if row["riscados"] else None
        for oc in analisar(row["texto"], cfg.produtos, cfg.exclusoes_globais, riscados):
            out.append((row, oc))
    return analisadas, out


def com_ia(produto: Produto, regras: Ocorrencia, c: Classificacao) -> Ocorrencia:
    """Ocorrência com os preços da IA (quando ela confirma o produto)."""
    oc = Ocorrencia(
        produto.nome,
        preco_avista=c.preco_avista if c.preco_avista and c.preco_avista >= produto.preco_min else None,
        parcelas=c.parcelas,
        valor_parcela=c.valor_parcela,
        preco_parcelado_total=c.preco_parcelado_total,
        sem_juros=c.sem_juros,
    )
    if oc.preco_parcelado_total is not None and oc.preco_parcelado_total < produto.preco_min:
        oc.parcelas = oc.valor_parcela = oc.preco_parcelado_total = oc.sem_juros = None
    if oc.preco_avista is None and oc.preco_parcelado_total is None:
        # IA confirmou o produto mas não achou preço: vale o preço das regras
        return regras
    oc.dentro_do_limite = bool(
        (oc.preco_avista is not None and produto.preco_max is not None and oc.preco_avista <= produto.preco_max)
        or (
            oc.preco_parcelado_total is not None
            and produto.preco_max_parcelado is not None
            and oc.preco_parcelado_total <= produto.preco_max_parcelado
        )
    )
    return oc


def _mesmos_precos(a: Ocorrencia, b: Ocorrencia) -> bool:
    return (a.preco_avista, a.preco_parcelado_total) == (b.preco_avista, b.preco_parcelado_total)


def gerar(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    grupos: list,  # [(GrupoConfig, Dialogo)]
    dias: int,
    todos: bool = False,
) -> str:
    agora = int(time.time())
    corte = agora - dias * 86400
    produtos = {p.nome: p for p in cfg.produtos}
    achados: dict[str, list[Achado]] = {p.nome: [] for p in cfg.produtos}
    descartados: dict[str, list[Achado]] = {p.nome: [] for p in cfg.produtos}
    caches = {p.nome: ler_cache(conn, p) for p in cfg.produtos}
    dialogos = {d.peer_id: d for _g, d in grupos}
    modelos_usados: set[str] = set()
    n_ia = 0

    analisadas, cands = candidatos(conn, cfg, grupos, dias)
    for row, oc in cands:
        p = produtos[oc.produto]
        h = hash_texto(row["texto"])
        a = Achado(row["data"], dialogos[row["chat_id"]], row["msg_id"], oc, _trecho(row["texto"], p), h)
        cache = caches[p.nome].get(h)
        if cache:
            n_ia += 1
            modelos_usados.add(cache[0])
            a.ia = cache[1]
            if not a.ia.e_o_produto:
                descartados[p.nome].append(a)
                continue
            novo = com_ia(p, oc, a.ia)
            if not _mesmos_precos(novo, oc):
                a.regras, a.oc = oc, novo
        achados[p.nome].append(a)
    usa_ia = n_ia > 0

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
    if usa_ia:
        L[0] = "RELATÓRIO DE VALIDAÇÃO — regras + IA"
        L.append(
            f"IA: {n_ia} de {len(cands)} menções classificadas ({', '.join(sorted(modelos_usados))}). "
            "[IA ✓] confirmado · [IA ✗] descartado · [regras] ainda sem IA (vale a regra)."
        )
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
        desc = _dedup(descartados[p.nome])
        L.append(
            f"Mensagens que citam o produto: {len(lista) + len(descartados[p.nome])} → ofertas distintas: "
            f"dentro do limite {len(dentro)} · acima {len(acima_d)} · sem preço {len(sem_preco)}"
            + (f" · descartadas pela IA {len(desc)}" if usa_ia else "")
        )

        L += ["", f"--- DENTRO DO LIMITE (teriam gerado alerta): {len(dentro)} ---"]
        for a in dentro:
            L += _linha_achado(a, usa_ia)

        L += ["", f"--- ACIMA DO LIMITE: {len(acima_d)} ofertas ---"]
        mostrar = acima_d if todos else sorted(acima_d, key=lambda a: min(
            x for x in (a.oc.preco_avista, a.oc.preco_parcelado_total) if x is not None))[:10]
        if not todos and len(acima_d) > 10:
            L.append("  (as 10 mais baratas; use --todos para ver todas)")
        for a in mostrar:
            L += _linha_achado(a, usa_ia)

        L += ["", f"--- MENCIONAM O PRODUTO MAS SEM PREÇO IDENTIFICADO: {len(sem_preco)} ---"]
        for a in (sem_preco if todos else sem_preco[-15:]):
            L += _linha_achado(a, usa_ia)
        if not todos and len(sem_preco) > 15:
            L.append("  (as 15 mais recentes; use --todos para ver todas)")

        if usa_ia:
            L += ["", f"--- DESCARTADAS PELA IA (as regras tinham achado): {len(desc)} ---"]
            for a in desc:
                L += _linha_achado(a, usa_ia)

    return "\n".join(L) + "\n"
