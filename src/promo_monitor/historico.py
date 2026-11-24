"""Índice de ofertas (tabela ``ocorrencias``) para o "menor preço em 90 dias" do alerta.

Rodar as regras em centenas de milhares de mensagens a cada alerta seria lento
na VM de 1/8 de CPU. Então o resultado fica numa tabela pequena: reconstruída
quando os produtos/regras mudam e atualizada a cada mensagem nova pelo monitor.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass

from .config import AppConfig
from .ia import hash_texto, ler_cache
from .regras import Ocorrencia, mesma_oferta

log = logging.getLogger(__name__)

REGRAS_VERSAO = "3"  # mude quando regras.py mudar de um jeito que altere resultados

SCHEMA_HISTORICO = """
CREATE TABLE IF NOT EXISTS ocorrencias (
    produto         TEXT NOT NULL,
    chat_id         INTEGER NOT NULL,
    msg_id          INTEGER NOT NULL,
    data            INTEGER NOT NULL,
    preco_avista    REAL,
    parcelas        INTEGER,
    valor_parcela   REAL,
    parcelado_total REAL,
    sem_juros       INTEGER,
    PRIMARY KEY (produto, chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS ocorrencias_produto_data ON ocorrencias (produto, data);

CREATE TABLE IF NOT EXISTS alertas (
    produto         TEXT NOT NULL,
    chat_id         INTEGER NOT NULL,
    msg_id          INTEGER NOT NULL,
    enviado_em      INTEGER NOT NULL,
    preco_avista    REAL,
    parcelado_total REAL,
    texto_hash      TEXT NOT NULL,
    PRIMARY KEY (produto, chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS alertas_produto_data ON alertas (produto, enviado_em);

CREATE TABLE IF NOT EXISTS meta (
    chave TEXT PRIMARY KEY,
    valor TEXT NOT NULL
);
"""

JANELA_DEDUP = 3600  # padrão; o monitor usa notificacao.repetir_apos_minutos


def assinatura_regras(cfg: AppConfig) -> str:
    base = json.dumps(
        [REGRAS_VERSAO, [(p.nome, p.incluir, p.excluir, p.preco_min, p.exigir) for p in cfg.produtos], cfg.exclusoes_globais],
        ensure_ascii=False, default=list,
    )
    return hashlib.sha256(base.encode()).hexdigest()[:16]


def _sj(v: bool | None) -> int | None:
    return None if v is None else int(v)


def registrar(conn: sqlite3.Connection, chat_id: int, msg_id: int, data: int, oc: Ocorrencia) -> None:
    if oc.preco_avista is None and oc.preco_parcelado_total is None:
        return
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO ocorrencias VALUES (?,?,?,?,?,?,?,?,?)",
            (oc.produto, chat_id, msg_id, data, oc.preco_avista, oc.parcelas, oc.valor_parcela,
             oc.preco_parcelado_total, _sj(oc.sem_juros)),
        )


def reconstruir_se_preciso(conn: sqlite3.Connection, cfg: AppConfig, grupos: list, dias: int = 90) -> bool:
    """Refaz a tabela quando produtos/regras mudaram. Usa o resultado da IA já guardado."""
    from .relatorio import candidatos, com_ia  # evita import circular

    sig = assinatura_regras(cfg)
    atual = conn.execute("SELECT valor FROM meta WHERE chave = 'ocorrencias_sig'").fetchone()
    if atual and atual[0] == sig:
        return False
    t0 = time.monotonic()
    log.info("Montando o histórico de preços (produtos ou regras mudaram)...")
    produtos = {p.nome: p for p in cfg.produtos}
    caches = {p.nome: ler_cache(conn, p) for p in cfg.produtos}
    _n, cands = candidatos(conn, cfg, grupos, dias)
    linhas = []
    for row, oc in cands:
        c = caches[oc.produto].get(hash_texto(row["texto"]))
        if c:
            if not c[1].e_o_produto:
                continue
            oc = com_ia(produtos[oc.produto], oc, c[1])
        if oc.preco_avista is None and oc.preco_parcelado_total is None:
            continue
        linhas.append((oc.produto, row["chat_id"], row["msg_id"], row["data"], oc.preco_avista, oc.parcelas,
                       oc.valor_parcela, oc.preco_parcelado_total, _sj(oc.sem_juros)))
    with conn:
        conn.execute("DELETE FROM ocorrencias")
        conn.executemany("INSERT OR REPLACE INTO ocorrencias VALUES (?,?,?,?,?,?,?,?,?)", linhas)
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('ocorrencias_sig', ?)", (sig,))
    log.info("Histórico de preços pronto: %d ofertas em %.0fs.", len(linhas), time.monotonic() - t0)
    return True


@dataclass
class Menor:
    valor: float
    data: int
    titulo: str
    parcelas: int | None = None
    sem_juros: bool | None = None


def menores(conn: sqlite3.Connection, produto: str, dias: int = 90, *, sem: tuple[int, int] | None = None):
    """(menor à vista, menor parcelado preferindo sem juros) nos últimos ``dias``.

    ``sem`` = (chat_id, msg_id) da mensagem atual, que não entra na comparação.
    """
    desde = int(time.time()) - dias * 86400
    excl = sem or (0, 0)
    base = (
        "SELECT o.*, COALESCE(c.titulo, '?') AS titulo FROM ocorrencias o LEFT JOIN chats c USING (chat_id) "
        "WHERE o.produto = ? AND o.data >= ? AND NOT (o.chat_id = ? AND o.msg_id = ?) "
    )
    r = conn.execute(base + "AND preco_avista IS NOT NULL ORDER BY preco_avista, data LIMIT 1",
                     (produto, desde, *excl)).fetchone()
    avista = Menor(r["preco_avista"], r["data"], r["titulo"]) if r else None
    r = conn.execute(
        base + "AND parcelado_total IS NOT NULL ORDER BY (sem_juros IS 0), parcelado_total, data LIMIT 1",
        (produto, desde, *excl),
    ).fetchone()
    parc = Menor(r["parcelado_total"], r["data"], r["titulo"], r["parcelas"],
                 None if r["sem_juros"] is None else bool(r["sem_juros"])) if r else None
    return avista, parc


def ja_alertado(conn: sqlite3.Connection, produto: str, oc: Ocorrencia, texto_hash: str, agora: int | None = None,
                janela: int = JANELA_DEDUP) -> bool:
    """Mesma oferta já alertada dentro da ``janela`` (s): mesmo texto ou algum preço igual (``regras.mesma_oferta``)."""
    agora = agora or int(time.time())
    for r in conn.execute(
        "SELECT preco_avista, parcelado_total, texto_hash FROM alertas WHERE produto = ? AND enviado_em >= ?",
        (produto, agora - janela),
    ):
        if r["texto_hash"] == texto_hash:
            return True
        if mesma_oferta(oc, Ocorrencia(produto, preco_avista=r["preco_avista"], preco_parcelado_total=r["parcelado_total"])):
            return True
    return False


def gravar_alerta(conn, produto: str, chat_id: int, msg_id: int, oc: Ocorrencia, texto_hash: str) -> None:
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO alertas VALUES (?,?,?,?,?,?,?)",
            (produto, chat_id, msg_id, int(time.time()), oc.preco_avista, oc.preco_parcelado_total, texto_hash),
        )
