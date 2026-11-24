"""Notificador: bot próprio (Bot API), que só fala com o ``chat_id`` do dono.

Não há método que receba outro destinatário, e o app não lê mensagens enviadas ao
bot (sem getUpdates): ninguém além do dono consegue interagir com ele.
O token nunca aparece em log nem em mensagem de erro.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

LIMITE_TEXTO = 4096
LIMITE_LEGENDA = 1024


class BotErro(Exception):
    pass


def _multipart(campos: dict[str, str], arquivo: tuple[str, str, bytes]) -> tuple[bytes, str]:
    fronteira = "----promo" + secrets.token_hex(12)
    partes = []
    for k, v in campos.items():
        partes.append(
            f'--{fronteira}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        )
    nome, tipo, dados = arquivo
    partes.append(
        f'--{fronteira}\r\nContent-Disposition: form-data; name="{nome}"; filename="{nome}.jpg"\r\n'
        f"Content-Type: {tipo}\r\n\r\n".encode() + dados + b"\r\n"
    )
    partes.append(f"--{fronteira}--\r\n".encode())
    return b"".join(partes), f"multipart/form-data; boundary={fronteira}"


class Bot:
    def __init__(self, token: str, chat_id: int, timeout: float = 30):
        if not token or ":" not in token:
            raise BotErro("TG_BOT_TOKEN vazio ou inválido.")
        self._token = token
        self.chat_id = chat_id
        self.timeout = timeout

    def __repr__(self) -> str:  # nunca mostra o token
        return f"Bot(chat_id={self.chat_id})"

    # ---------------------------------------------------------------- baixo nível
    def _chamar_sync(self, metodo: str, dados: bytes, tipo: str, timeout: float | None = None) -> dict:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{metodo}",
            data=dados, headers={"Content-Type": tipo}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read()[:4000])
            except json.JSONDecodeError:
                return {"ok": False, "error_code": e.code, "description": f"HTTP {e.code}"}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise BotErro(f"rede: {type(e).__name__}") from None

    async def _chamar(self, metodo: str, *, json_corpo: dict | None = None, foto: bytes | None = None) -> dict:
        for tentativa in range(4):
            if foto is not None:
                campos = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in json_corpo.items()}
                dados, tipo = _multipart(campos, ("photo", "image/jpeg", foto))
            else:
                dados, tipo = json.dumps(json_corpo).encode(), "application/json"
            try:
                r = await asyncio.to_thread(self._chamar_sync, metodo, dados, tipo)
            except BotErro:
                if tentativa == 3:
                    raise
                await asyncio.sleep(5 * (tentativa + 1))
                continue
            if r.get("ok"):
                return r["result"]
            espera = (r.get("parameters") or {}).get("retry_after")
            if r.get("error_code") == 429 and espera and tentativa < 3:
                await asyncio.sleep(min(int(espera), 60) + 1)
                continue
            if r.get("error_code", 0) >= 500 and tentativa < 3:
                await asyncio.sleep(5 * (tentativa + 1))
                continue
            raise BotErro(f"{metodo}: {r.get('error_code')} {str(r.get('description', ''))[:200]}")
        raise BotErro(f"{metodo}: sem resposta")

    # ---------------------------------------------------------------- alto nível
    async def verificar(self) -> str:
        me = await self._chamar("getMe", json_corpo={})
        return me.get("username", "?")

    async def receber(self, offset: int | None, espera: int = 50) -> list[dict]:
        """Mensagens novas enviadas ao bot (long polling). Quem chama filtra o remetente."""
        corpo = {"timeout": espera, "allowed_updates": ["message"]}
        if offset is not None:
            corpo["offset"] = offset
        r = await asyncio.to_thread(
            self._chamar_sync, "getUpdates", json.dumps(corpo).encode(), "application/json", espera + 15
        )
        if not r.get("ok"):
            raise BotErro(f"getUpdates: {r.get('error_code')} {str(r.get('description', ''))[:200]}")
        return r.get("result") or []

    async def responder(self, texto: str) -> None:
        """Resposta a um comando do dono: texto puro, sem formatação."""
        for i in range(0, max(len(texto), 1), LIMITE_TEXTO):
            await self._chamar("sendMessage", json_corpo={
                "chat_id": self.chat_id, "text": texto[i : i + LIMITE_TEXTO],
                "link_preview_options": {"is_disabled": True},
            })

    async def texto(self, html: str, *, botao: tuple[str, str] | None = None, plano: str | None = None) -> None:
        """Envia HTML; se o Telegram recusar a formatação, reenvia ``plano`` sem formatação."""
        corpo = {"chat_id": self.chat_id, "text": html[:LIMITE_TEXTO], "parse_mode": "HTML",
                 "link_preview_options": {"is_disabled": True}}
        if botao:
            corpo["reply_markup"] = {"inline_keyboard": [[{"text": botao[0], "url": botao[1]}]]}
        try:
            await self._chamar("sendMessage", json_corpo=corpo)
        except BotErro as e:
            if plano is None or "400" not in str(e):
                raise
            log.warning("Formatação recusada pelo Telegram (%s); enviando sem formatação.", e)
            corpo.pop("parse_mode")
            corpo["text"] = plano[:LIMITE_TEXTO]
            await self._chamar("sendMessage", json_corpo=corpo)

    async def foto(self, dados: bytes, legenda_html: str, *, botao: tuple[str, str] | None = None,
                   plano: str | None = None) -> None:
        corpo = {"chat_id": str(self.chat_id), "caption": legenda_html[:LIMITE_LEGENDA], "parse_mode": "HTML"}
        if botao:
            corpo["reply_markup"] = {"inline_keyboard": [[{"text": botao[0], "url": botao[1]}]]}
        try:
            await self._chamar("sendPhoto", json_corpo=corpo, foto=dados)
        except BotErro as e:
            if plano is None or "400" not in str(e):
                raise
            corpo.pop("parse_mode")
            corpo["caption"] = plano[:LIMITE_LEGENDA]
            await self._chamar("sendPhoto", json_corpo=corpo, foto=dados)
