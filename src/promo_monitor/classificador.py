"""IA sobre o histórico: classifica, em lotes, as mensagens que as regras acharam.

Retomável: o resultado fica em ``ia_cache`` (por produto e texto normalizado),
então repostagens iguais gastam uma consulta só e o que já foi classificado não
é reenviado. Se a cota do dia acabar, rode de novo no dia seguinte.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass

from .config import AppConfig, Produto
from .ia import (
    PAUSA_ENTRE,
    Classificacao,
    Cota,
    CotaEsgotada,
    IAErro,
    classificar,
    gravar_cache,
    hash_texto,
    ler_cache,
    uso_remoto,
)
from .regras import Ocorrencia
from .relatorio import candidatos

log = logging.getLogger(__name__)


class _Parar(Exception):
    pass


@dataclass
class Pendente:
    produto: Produto
    texto_hash: str
    texto: str
    ts: int
    regras: Ocorrencia


def pendentes(conn: sqlite3.Connection, cfg: AppConfig, grupos: list, dias: int) -> tuple[int, list[Pendente]]:
    """(total de textos distintos, os que ainda não têm resposta da IA).

    Ordem: primeiro os que as regras dariam como alerta (onde falso positivo
    incomoda), depois os demais; dentro de cada grupo, os mais recentes.
    """
    produtos = {p.nome: p for p in cfg.produtos}
    caches = {p.nome: ler_cache(conn, p) for p in cfg.produtos}
    vistos: dict[tuple[str, str], Pendente] = {}
    for row, oc in candidatos(conn, cfg, grupos, dias)[1]:
        p = produtos[oc.produto]
        chave = (p.nome, hash_texto(row["texto"]))
        if chave not in vistos or row["data"] > vistos[chave].ts:
            vistos[chave] = Pendente(p, chave[1], row["texto"], row["data"], oc)
    falta = [v for (nome, h), v in vistos.items() if h not in caches[nome]]
    falta.sort(key=lambda v: (not v.regras.dentro_do_limite, -v.ts))
    return len(vistos), falta


def classificar_historico(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    grupos: list,
    dias: int,
    chave: str,
    max_requisicoes: int | None = None,
) -> dict:
    cota = Cota(conn, cfg.ia)
    cota.ajustar(uso_remoto(chave))
    total, falta = pendentes(conn, cfg, grupos, dias)
    res = {"total": total, "ja_tinha": total - len(falta), "classificadas": 0, "requisicoes": 0,
           "falhas": 0, "restantes": len(falta), "cota_livre": cota.livre_historico(), "parou": ""}
    lote = cfg.ia.mensagens_por_lote
    inicio_uso = cota.usadas()

    por_produto: dict[str, list[Pendente]] = {}
    for v in falta:
        por_produto.setdefault(v.produto.nome, []).append(v)

    try:
        for itens in por_produto.values():
            for i in range(0, len(itens), lote):
                if max_requisicoes is not None and cota.usadas() - inicio_uso >= max_requisicoes:
                    res["parou"] = "limite de requisições pedido"
                    raise _Parar
                bloco = itens[i : i + lote]
                textos = {n: v.texto for n, v in enumerate(bloco, 1)}
                try:
                    modelo, out = classificar(chave, cfg.ia.modelos, bloco[0].produto, textos, cota)
                except CotaEsgotada:
                    raise
                except IAErro as e:
                    log.warning("Lote falhou (%s); segue para o próximo.", e)
                    res["falhas"] += 1
                    continue
                gravar_cache(conn, bloco[0].produto, modelo, {bloco[n - 1].texto_hash: c for n, c in out.items()})
                res["classificadas"] += len(out)
                res["restantes"] -= len(out)
                log.info("Lote %d/%d: %d classificadas · cota livre p/ histórico hoje: %d",
                         i // lote + 1, -(-len(itens) // lote), len(out), cota.livre_historico())
                time.sleep(PAUSA_ENTRE)
    except CotaEsgotada as e:
        res["parou"] = str(e)
    except _Parar:
        pass
    res["requisicoes"] = cota.usadas() - inicio_uso
    res["cota_livre"] = cota.livre_historico()
    return res


def resumo_classificacao(c: Classificacao) -> str:
    if not c.e_o_produto:
        return "✗ não é"
    partes = []
    if c.preco_avista is not None:
        partes.append(f"{c.preco_avista:,.2f}".replace(",", "_").replace(".", ",").replace("_", "."))
    if c.preco_parcelado_total is not None:
        partes.append(f"{c.parcelas}x={c.preco_parcelado_total:,.0f}".replace(",", "."))
    return "✓ " + (" | ".join(partes) or "sem preço")
