"""Interpretação das referências de grupo da config e casamento com os diálogos da conta.

Os grupos são resolvidos **apenas** contra a lista de diálogos em que a conta já
participa: o app nunca entra em grupos nem resolve convites.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class GrupoRef:
    """Referência normalizada: por ID marcado (-100...) ou por username."""

    original: str | int
    peer_id: int | None = None
    username: str | None = None


@dataclass(frozen=True)
class Dialogo:
    peer_id: int  # ID "marcado" do Telethon (-100... para canais/supergrupos)
    titulo: str
    username: str | None
    tipo: str  # "canal", "supergrupo", "grupo"
    forum: bool = False  # supergrupo dividido em tópicos

    def link_mensagem(self, msg_id: int) -> str:
        """Link direto para uma mensagem (público ou t.me/c/ para membros)."""
        if self.username:
            return f"https://t.me/{self.username}/{msg_id}"
        interno = str(self.peer_id)
        interno = interno[4:] if interno.startswith("-100") else interno.lstrip("-")
        return f"https://t.me/c/{interno}/{msg_id}"


_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_LINK_RE = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(.+)$", re.IGNORECASE)


def parse_ref(value: str | int) -> GrupoRef:
    """Converte uma entrada da config em GrupoRef. Lança ValueError se não suportada."""
    if isinstance(value, int):
        return GrupoRef(value, peer_id=value)

    s = value.strip()
    if re.fullmatch(r"-?\d+", s):
        return GrupoRef(value, peer_id=int(s))

    m = _LINK_RE.match(s)
    if m:
        path = m.group(1).split("?", 1)[0].strip("/")
        partes = path.split("/")
        if partes[0] == "c" and len(partes) >= 2 and partes[1].isdigit():
            return GrupoRef(value, peer_id=int(f"-100{partes[1]}"))
        if partes[0].startswith("+") or partes[0] == "joinchat":
            raise ValueError(
                "links de convite não são suportados (o app nunca entra em grupos); "
                "use o ID numérico mostrado pelo comando 'grupos'"
            )
        if partes[0] == "s" and len(partes) >= 2:  # t.me/s/<username>
            partes = partes[1:]
        s = partes[0]

    s = s.lstrip("@")
    if _USERNAME_RE.match(s):
        return GrupoRef(value, username=s.lower())
    raise ValueError("formato não reconhecido; use @username, link t.me ou ID numérico")


def casar(ref: GrupoRef, dialogos: list[Dialogo]) -> Dialogo | None:
    for d in dialogos:
        if ref.peer_id is not None and d.peer_id == ref.peer_id:
            return d
        if ref.username and d.username and d.username.lower() == ref.username:
            return d
    return None


TOPICO_GERAL = 1


def topico_da_mensagem(reply_to) -> int:
    """ID do tópico de uma mensagem de fórum, a partir de ``message.reply_to``.

    - Mensagem "solta" no tópico X: reply_to.forum_topic=True, reply_to_msg_id=X.
    - Resposta dentro do tópico X: forum_topic=True, reply_to_top_id=X.
    - Sem forum_topic: tópico Geral (ID 1).
    """
    if reply_to is None or not getattr(reply_to, "forum_topic", False):
        return TOPICO_GERAL
    return getattr(reply_to, "reply_to_top_id", None) or reply_to.reply_to_msg_id or TOPICO_GERAL


def resolver_grupos(grupos_cfg, dialogos: list[Dialogo]):
    """Casa os grupos da config com os diálogos.

    Retorna (lista de (GrupoConfig, Dialogo), lista de (GrupoConfig, motivo do erro)).
    Entradas repetidas são ignoradas na primeira lista.
    """
    ok, erros, vistos = [], [], set()
    for g in grupos_cfg:
        try:
            ref = parse_ref(g.ref)
        except ValueError as e:
            erros.append((g, str(e)))
            continue
        d = casar(ref, dialogos)
        if d is None:
            erros.append((g, "a conta não participa desse grupo/canal (ou o ID está errado)"))
        elif g.topicos and not d.forum:
            erros.append((g, f"'{d.titulo}' não tem tópicos; remova 'topicos'"))
        elif d.peer_id not in vistos:
            vistos.add(d.peer_id)
            ok.append((g, d))
    return ok, erros
