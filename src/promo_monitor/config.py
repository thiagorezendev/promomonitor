"""Carrega e valida o config.yaml (grupos, notificação, IA, produtos)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .settings import ConfigError


@dataclass(frozen=True)
class Produto:
    nome: str
    incluir: tuple[str, ...]
    excluir: tuple[str, ...] = ()
    preco_max: float | None = None
    preco_max_parcelado: float | None = None
    preco_min: float = 0.0
    # Condições extras (E): cada grupo é uma lista de alternativas (OU); todas precisam aparecer.
    # Ex.: (("7735hs", "8840hs"), ("16gb",)) = (7735hs OU 8840hs) E 16gb
    exigir: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class GrupoConfig:
    """Grupo da config. ``topicos`` = None lê o grupo inteiro."""

    ref: str | int
    topicos: tuple[int, ...] | None = None


@dataclass(frozen=True)
class Notificacao:
    destino: str = "bot"
    chat_id: int | None = None
    repetir_apos_minutos: int = 60  # mesma oferta só alerta de novo depois disso


@dataclass(frozen=True)
class IAConfig:
    habilitada: bool = False
    modelos: tuple[str, ...] = ()
    mensagens_por_lote: int = 20
    limite_diario: int = 50
    reserva_tempo_real: int = 20


@dataclass(frozen=True)
class AppConfig:
    grupos: tuple[GrupoConfig, ...]
    notificacao: Notificacao = field(default_factory=Notificacao)
    ia: IAConfig = field(default_factory=IAConfig)
    produtos: tuple[Produto, ...] = ()
    exclusoes_globais: tuple[str, ...] = ()


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"{where}: deve ser uma lista de textos não vazios.")
    return tuple(v.strip() for v in value)


def _number(value: Any, where: str, *, optional: bool = True) -> float | None:
    if value is None:
        if optional:
            return None
        raise ConfigError(f"{where}: obrigatório.")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{where}: deve ser um número >= 0.")
    return float(value)


def _int(value: Any, where: str, default: int, minimum: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{where}: deve ser um inteiro >= {minimum}.")
    return value


def _mapping(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: deve ser um bloco chave: valor.")
    return value


def _ref(g: Any, where: str) -> str | int:
    if isinstance(g, bool) or not isinstance(g, (str, int)) or (isinstance(g, str) and not g.strip()):
        raise ConfigError(f"{where}: use @username, link t.me ou ID numérico.")
    return g.strip() if isinstance(g, str) else g


def _grupo(g: Any, where: str) -> GrupoConfig:
    if not isinstance(g, dict):
        return GrupoConfig(_ref(g, where))
    desconhecidas = set(g) - {"grupo", "topicos"}
    if desconhecidas:
        raise ConfigError(f"{where}: chave desconhecida {sorted(desconhecidas)} (use grupo e topicos).")
    ref = _ref(g.get("grupo"), f"{where}.grupo")
    topicos = g.get("topicos")
    if topicos is None:
        return GrupoConfig(ref)
    if (
        not isinstance(topicos, list)
        or not topicos
        or not all(isinstance(t, int) and not isinstance(t, bool) and t > 0 for t in topicos)
    ):
        raise ConfigError(
            f"{where}.topicos: lista de IDs numéricos de tópico (veja o comando 'grupos')."
        )
    return GrupoConfig(ref, tuple(sorted(set(topicos))))


def parse_produto(p: Any, where: str = "produto") -> Produto:
    """Valida um produto (da config ou cadastrado pelo bot) com as mesmas regras."""
    p = _mapping(p, where)
    nome = p.get("nome")
    if not isinstance(nome, str) or not nome.strip():
        raise ConfigError(f"{where}.nome: obrigatório.")
    if len(nome) > 80:
        raise ConfigError(f"{where}.nome: no máximo 80 caracteres.")
    where = f'produto "{nome}"'
    incluir = _str_list(p.get("incluir"), f"{where}.incluir")
    if not incluir:
        raise ConfigError(f"{where}.incluir: informe pelo menos um termo.")
    preco_min = _number(p.get("preco_min"), f"{where}.preco_min") or 0.0
    preco_max = _number(p.get("preco_max"), f"{where}.preco_max")
    preco_max_parc = _number(p.get("preco_max_parcelado"), f"{where}.preco_max_parcelado")
    if preco_max is None and preco_max_parc is None:
        raise ConfigError(f"{where}: informe preco_max e/ou preco_max_parcelado.")
    for limite_nome, valor in (("preco_max", preco_max), ("preco_max_parcelado", preco_max_parc)):
        if valor is not None and valor < preco_min:
            raise ConfigError(f"{where}: {limite_nome} menor que preco_min.")
    exigir = []
    for grupo in _str_list(p.get("exigir"), f"{where}.exigir"):
        alternativas = tuple(a.strip() for a in re.split(r"\s*\|\s*|\s+ou\s+", grupo) if a.strip())
        if alternativas:
            exigir.append(alternativas)
    return Produto(
        nome=nome.strip(),
        incluir=incluir,
        excluir=_str_list(p.get("excluir"), f"{where}.excluir"),
        exigir=tuple(exigir),
        preco_max=preco_max,
        preco_max_parcelado=preco_max_parc,
        preco_min=preco_min,
    )


def parse_config(data: Any) -> AppConfig:
    if not isinstance(data, dict):
        raise ConfigError("config.yaml vazio ou mal formatado.")

    grupos_raw = data.get("grupos") or []
    if not isinstance(grupos_raw, list):
        raise ConfigError("grupos: deve ser uma lista.")
    grupos = [_grupo(g, f"grupos[{i}]") for i, g in enumerate(grupos_raw)]

    n = _mapping(data.get("notificacao"), "notificacao")
    destino = n.get("destino", "bot")
    if destino != "bot":
        raise ConfigError('notificacao.destino: só "bot" é suportado.')
    chat_id = n.get("chat_id")
    if chat_id is not None and (isinstance(chat_id, bool) or not isinstance(chat_id, int)):
        raise ConfigError("notificacao.chat_id: deve ser o seu ID numérico de usuário.")
    notificacao = Notificacao(
        destino=destino,
        chat_id=chat_id,
        repetir_apos_minutos=_int(n.get("repetir_apos_minutos"), "notificacao.repetir_apos_minutos", 60, 1),
    )

    ia_raw = _mapping(data.get("ia"), "ia")
    habilitada = ia_raw.get("habilitada", False)
    if not isinstance(habilitada, bool):
        raise ConfigError("ia.habilitada: use true ou false.")
    limite = _int(ia_raw.get("limite_diario"), "ia.limite_diario", 50)
    reserva = _int(ia_raw.get("reserva_tempo_real"), "ia.reserva_tempo_real", min(20, limite))
    if reserva > limite:
        raise ConfigError("ia.reserva_tempo_real não pode ser maior que ia.limite_diario.")
    ia = IAConfig(
        habilitada=habilitada,
        modelos=_str_list(ia_raw.get("modelos"), "ia.modelos"),
        mensagens_por_lote=_int(ia_raw.get("mensagens_por_lote"), "ia.mensagens_por_lote", 20, 1),
        limite_diario=limite,
        reserva_tempo_real=reserva,
    )

    produtos_raw = data.get("produtos") or []
    if not isinstance(produtos_raw, list):
        raise ConfigError("produtos: deve ser uma lista.")
    produtos = []
    nomes: set[str] = set()
    for i, p in enumerate(produtos_raw):
        produto = parse_produto(p, f"produtos[{i}]")
        if produto.nome in nomes:
            raise ConfigError(f'produto "{produto.nome}": nome repetido.')
        nomes.add(produto.nome)
        produtos.append(produto)

    return AppConfig(
        grupos=tuple(grupos),
        notificacao=notificacao,
        ia=ia,
        produtos=tuple(produtos),
        exclusoes_globais=_str_list(data.get("exclusoes_globais"), "exclusoes_globais"),
    )


def load_config(path: Path) -> AppConfig:
    if not path.is_file():
        raise ConfigError(
            f"Arquivo de configuração não encontrado: {path.name}. "
            "Copie config.example.yaml para config.yaml e edite."
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"config.yaml com erro de sintaxe: {e}") from None
    return parse_config(data)
