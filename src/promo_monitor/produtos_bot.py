"""Produtos cadastrados pelo bot (tabela ``produtos_bot``) e os comandos do dono.

O ``config.yaml`` é somente leitura no container, então o que o dono cadastra
pelo Telegram fica no banco. Lista efetiva = produtos do config.yaml, com os do
bot por cima (mesmo nome = substitui; marcado como removido = some).

Os comandos só mexem em produtos: grupos, IA, exclusões e o destino dos alertas
continuam só no config.yaml. Todo produto passa pela mesma validação da config.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
import time
import unicodedata

from .config import AppConfig, Produto, parse_produto
from .settings import ConfigError

SCHEMA_PRODUTOS_BOT = """
CREATE TABLE IF NOT EXISTS produtos_bot (
    chave         TEXT PRIMARY KEY,      -- nome normalizado
    dados         TEXT,                  -- JSON do produto; NULL = removido
    atualizado_em INTEGER NOT NULL
);
"""

MAX_PRODUTOS = 30


def chave(nome: str) -> str:
    t = unicodedata.normalize("NFKD", nome)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"\s+", " ", t).strip()


def _para_dict(p: Produto) -> dict:
    return {
        "nome": p.nome, "incluir": list(p.incluir), "excluir": list(p.excluir),
        "exigir": [" | ".join(g) for g in p.exigir],
        "preco_max": p.preco_max, "preco_max_parcelado": p.preco_max_parcelado, "preco_min": p.preco_min,
    }


def efetivos(conn: sqlite3.Connection, cfg: AppConfig) -> AppConfig:
    """config.yaml + alterações feitas pelo bot."""
    lista: dict[str, Produto] = {chave(p.nome): p for p in cfg.produtos}
    for r in conn.execute("SELECT chave, dados FROM produtos_bot ORDER BY atualizado_em"):
        if r[1] is None:
            lista.pop(r[0], None)
            continue
        try:
            lista[r[0]] = parse_produto(json.loads(r[1]))
        except (ConfigError, ValueError, TypeError):
            continue  # registro inválido não derruba o monitor
    return dataclasses.replace(cfg, produtos=tuple(lista.values()))


def origem(conn: sqlite3.Connection, nome: str) -> str:
    r = conn.execute("SELECT 1 FROM produtos_bot WHERE chave = ? AND dados IS NOT NULL", (chave(nome),)).fetchone()
    return "bot" if r else "config.yaml"


def salvar(conn: sqlite3.Connection, p: Produto) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO produtos_bot VALUES (?, ?, ?)",
                     (chave(p.nome), json.dumps(_para_dict(p), ensure_ascii=False), int(time.time())))


def remover(conn: sqlite3.Connection, nome: str) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO produtos_bot VALUES (?, NULL, ?)", (chave(nome), int(time.time())))


# ------------------------------------------------------------------ comandos
class ErroComando(Exception):
    """Mensagem de erro para mostrar ao dono, já em português."""


def numero(txt: str) -> float:
    """'3.500', '3500', 'R$ 3.299,90', '3299.90' → float."""
    t = txt.strip().lower().replace("r$", "").replace(" ", "")
    if not re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?", t):
        raise ErroComando(f"Não entendi o valor \"{txt.strip()}\". Use, por exemplo, 3500 ou 3.500,00.")
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", t):
        t = t.replace(".", "").replace(",", ".")
    else:
        t = t.replace(",", ".")
    v = float(t)
    if not 0 < v < 1_000_000:
        raise ErroComando("Valor fora da faixa.")
    return v


def _termos(txt: str) -> list[str]:
    return [t.strip() for t in txt.split(",") if t.strip()]


CAMPOS = {
    "incluir": "incluir", "termos": "incluir",
    "excluir": "excluir", "variantes": "excluir",
    "exigir": "exigir", "precisa": "exigir", "precisa ter": "exigir",
    "max": "preco_max", "avista": "preco_max", "a vista": "preco_max", "preco": "preco_max",
    "parcelado": "preco_max_parcelado",
    "min": "preco_min", "minimo": "preco_min",
}


def parse_novo(texto: str, existentes: tuple[Produto, ...]) -> tuple[Produto, list[str]]:
    """Corpo do /novo (nome na 1ª linha, depois 'campo: valor'). Retorna (produto, avisos)."""
    linhas = [ln.strip() for ln in texto.strip().split("\n") if ln.strip()]
    if not linhas:
        raise ErroComando("Falta o nome do produto. Veja /ajuda.")
    dados: dict = {"nome": linhas[0]}
    for ln in linhas[1:]:
        if ":" not in ln:
            raise ErroComando(f"Linha sem \"campo: valor\": {ln[:60]}")
        campo, valor = ln.split(":", 1)
        k = CAMPOS.get(chave(campo))
        if k is None:
            raise ErroComando(f"Campo desconhecido: {campo.strip()[:30]}. Use incluir, excluir, exigir, max, parcelado ou min.")
        if k in ("incluir", "excluir", "exigir"):
            dados[k] = _termos(valor)
        elif valor.strip():
            dados[k] = numero(valor)
    avisos = []
    if "incluir" not in dados:
        dados["incluir"] = [dados["nome"]]
        avisos.append(f"sem 'incluir': vou procurar pelo nome (\"{dados['nome']}\").")
    if "preco_min" not in dados:
        base = dados.get("preco_max") or dados.get("preco_max_parcelado")
        if base:
            dados["preco_min"] = round(base * 0.5)
            avisos.append(f"sem 'min': ofertas abaixo de R$ {dados['preco_min']:.0f} (metade do limite) "
                          "serão tratadas como acessório/erro.")
    try:
        p = parse_produto(dados)
    except ConfigError as e:
        raise ErroComando(str(e)) from None
    if chave(p.nome) not in {chave(x.nome) for x in existentes} and len(existentes) >= MAX_PRODUTOS:
        raise ErroComando(f"Limite de {MAX_PRODUTOS} produtos atingido.")
    return p, avisos


def achar(nome: str, produtos: tuple[Produto, ...]) -> Produto:
    k = chave(nome)
    for p in produtos:
        if chave(p.nome) == k:
            return p
    parecidos = [p.nome for p in produtos if k and k in chave(p.nome)]
    if len(parecidos) == 1:
        return next(p for p in produtos if p.nome == parecidos[0])
    dica = f" Você quis dizer: {', '.join(parecidos)}?" if parecidos else " Veja /produtos."
    raise ErroComando(f"Produto \"{nome.strip()[:60]}\" não encontrado.{dica}")


_PRECO_RE = re.compile(
    r"^(?P<nome>.+?)\s+(?P<v>(?:r\$\s*)?\d[\d.,]*)(?:\s+parcelado\s+(?P<p>(?:r\$\s*)?\d[\d.,]*))?\s*$", re.I
)


def parse_preco(args: str, produtos: tuple[Produto, ...]) -> Produto:
    """'/preco <nome> <valor> [parcelado <valor>]' → produto com o(s) limite(s) novo(s)."""
    m = _PRECO_RE.match(args.strip())
    if not m:
        raise ErroComando("Use: /preco <nome> <valor>  ou  /preco <nome> <valor> parcelado <valor>")
    p = achar(m["nome"], produtos)
    novo = {"preco_max": numero(m["v"])}
    if m["p"]:
        novo["preco_max_parcelado"] = numero(m["p"])
    elif p.preco_max_parcelado is not None:
        novo["preco_max_parcelado"] = numero(m["v"])  # mantém os dois iguais, como no começo
    d = {**_para_dict(p), **novo}
    try:
        return parse_produto(d)
    except ConfigError as e:
        raise ErroComando(str(e)) from None


AJUDA = """Comandos (só você pode usar este bot):

/produtos — lista os produtos monitorados
/menor <nome> — menor preço dos últimos 90 dias
/preco <nome> <valor> — muda o limite (à vista e parcelado)
/preco <nome> <valor> parcelado <valor> — limites separados
/remover <nome> — para de monitorar
/novo — cadastra (ou substitui) um produto. Exemplo:

/novo Galaxy S25 Ultra
incluir: s25 ultra, s25u
excluir: capa
max: 5500
parcelado: 5800
min: 3000

• incluir: termos que identificam o produto (sem acento/maiúscula)
• excluir: variantes que NÃO servem (ex.: plus, ultra, fe)
• exigir: o que TAMBÉM precisa aparecer no anúncio. Vírgula = "e"; "ou" = alternativas.
  Ex.: exigir: 7735hs ou 8840hs, 16gb
• max: limite à vista (PIX/boleto) · parcelado: limite do total parcelado
• min: abaixo disso é acessório/erro (padrão: metade do limite)

Grupos, IA e exclusões globais continuam no config.yaml."""
