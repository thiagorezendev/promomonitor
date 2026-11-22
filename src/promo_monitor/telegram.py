"""Cliente Telethon com trava de somente leitura.

Toda requisição feita pelo cliente de usuário passa por ``_call``. Aqui ela é
verificada contra uma lista de permissões: só leitura (Get*/Search*/Resolve*/
Check*), download de arquivos e o mínimo para login/logout. Qualquer outra coisa
(enviar, encaminhar, reagir, marcar como lido, entrar/sair de grupo, apagar...)
gera ``ReadOnlyViolation`` antes de sair da máquina.
"""

from __future__ import annotations

import logging
from pathlib import Path

from telethon import TelegramClient, functions, utils
from telethon.tl import types
from telethon.tl.tlobject import TLRequest

from . import __version__
from .grupos import Dialogo
from .settings import Settings, secure_dir, secure_file

log = logging.getLogger(__name__)


class ReadOnlyViolation(RuntimeError):
    """Tentativa de requisição que altera algo no Telegram."""


# auth.*: só o necessário para entrar/sair e baixar mídia de outros DCs.
# (Fica de fora, por exemplo, auth.ResetAuthorizations, que derruba outras sessões.)
_AUTH_PERMITIDOS = {
    "SendCode",
    "ResendCode",
    "CancelCode",
    "SignIn",
    "CheckPassword",
    "ExportAuthorization",
    "ImportAuthorization",
    "LogOut",
}
_PREFIXOS_LEITURA = ("Get", "Search", "Resolve", "Check")
# "Get*" que na verdade têm efeito colateral.
_NEGADOS = {
    ("messages", "GetBotCallbackAnswer"),  # aperta botão inline
    ("messages", "GetMessagesViews"),  # pode incrementar visualizações
    ("contacts", "GetLocated"),  # pode publicar localização
}


def _namespace_e_nome(req: TLRequest) -> tuple[str, str]:
    mod = type(req).__module__  # ex.: telethon.tl.functions.messages
    prefixo = "telethon.tl.functions"
    ns = mod[len(prefixo) + 1 :] if mod.startswith(prefixo + ".") else ""
    nome = type(req).__name__
    if nome.endswith("Request"):
        nome = nome[: -len("Request")]
    return ns, nome


def checar_somente_leitura(req: TLRequest) -> None:
    """Lança ReadOnlyViolation se a requisição não for de leitura."""
    ns, nome = _namespace_e_nome(req)

    if ns == "":
        # Namespace raiz: protocolo (ping, initConnection, invokeWithLayer...).
        # Wrappers carregam a requisição real em .query: verificar a de dentro.
        inner = getattr(req, "query", None)
        if isinstance(inner, TLRequest):
            checar_somente_leitura(inner)
        return

    if (ns, nome) in _NEGADOS:
        raise ReadOnlyViolation(f"requisição bloqueada (somente leitura): {ns}.{nome}")
    if ns == "auth" and nome in _AUTH_PERMITIDOS:
        return
    if ns == "upload" and nome in ("GetFile", "GetFileHashes", "GetCdnFile", "GetCdnFileHashes"):
        return
    if ns != "upload" and nome.startswith(_PREFIXOS_LEITURA):
        return
    raise ReadOnlyViolation(f"requisição bloqueada (somente leitura): {ns}.{nome}")


class ReadOnlyTelegramClient(TelegramClient):
    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        reqs = request if utils.is_list_like(request) else [request]
        for r in reqs:
            if isinstance(r, TLRequest):
                checar_somente_leitura(r)
        return await super()._call(
            sender, request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold
        )


def build_client(settings: Settings, *, receive_updates: bool = False) -> ReadOnlyTelegramClient:
    secure_dir(settings.data_dir)
    secure_dir(settings.sessions_dir)
    client = ReadOnlyTelegramClient(
        str(settings.session_path),
        settings.api_id,
        settings.api_hash,
        # Aparece em Configurações > Dispositivos: facilita encerrar esta sessão.
        device_model="promo-monitor",
        system_version="Docker",
        app_version=__version__,
        receive_updates=receive_updates,
    )
    return client


def session_file(settings: Settings) -> Path:
    return settings.session_path.with_name(settings.session_path.name + ".session")


def proteger_sessao(settings: Settings) -> None:
    secure_file(session_file(settings))
    secure_file(session_file(settings).with_name(session_file(settings).name + "-journal"))


def _username(ent) -> str | None:
    if getattr(ent, "username", None):
        return ent.username
    for u in getattr(ent, "usernames", None) or []:
        if getattr(u, "active", False):
            return u.username
    return None


async def listar_dialogos(client: TelegramClient) -> list[Dialogo]:
    """Grupos, supergrupos e canais em que a conta participa (inclui arquivados)."""
    out: list[Dialogo] = []
    async for d in client.iter_dialogs():
        ent = d.entity
        if isinstance(ent, types.Channel):
            tipo = "canal" if ent.broadcast else "supergrupo"
        elif isinstance(ent, types.Chat):
            if getattr(ent, "migrated_to", None) or getattr(ent, "deactivated", False):
                continue  # grupo antigo que virou supergrupo
            tipo = "grupo"
        else:
            continue
        out.append(
            Dialogo(
                peer_id=d.id,
                titulo=d.name or "",
                username=_username(ent),
                tipo=tipo,
                forum=bool(getattr(ent, "forum", False)),
            )
        )
    return out


async def listar_topicos(client: TelegramClient, peer_id: int) -> list[tuple[int, str]]:
    """(id, título) dos tópicos de um supergrupo em modo fórum."""
    peer = await client.get_input_entity(peer_id)
    out: dict[int, str] = {}
    offset_date, offset_id, offset_topic = None, 0, 0
    while True:
        res = await client(
            functions.messages.GetForumTopicsRequest(
                peer=peer,
                offset_date=offset_date,
                offset_id=offset_id,
                offset_topic=offset_topic,
                limit=100,
            )
        )
        novos = [t for t in res.topics if isinstance(t, types.ForumTopic) and t.id not in out]
        for t in novos:
            out[t.id] = t.title
        if not novos or len(out) >= res.count:
            break
        ultimo = novos[-1]
        offset_topic = ultimo.id
        offset_id = ultimo.top_message
        msgs = {m.id: m for m in res.messages}
        if ultimo.top_message in msgs:
            offset_date = msgs[ultimo.top_message].date
    return sorted(out.items())
