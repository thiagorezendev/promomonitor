"""Leitura de segredos e caminhos a partir de variáveis de ambiente / .env.

Os segredos ficam só em memória e nunca aparecem em repr/log.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    """Erro de configuração com mensagem amigável (nunca contém segredos)."""


def _load_dotenv(path: Path) -> None:
    """Carrega um .env simples (CHAVE=valor) sem sobrescrever o ambiente.

    Usado só fora do Docker; no Docker o compose já injeta o .env.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # remove comentário no fim da linha quando o valor não está entre aspas
        if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str = field(repr=False)
    session_name: str
    data_dir: Path
    config_path: Path
    bot_token: str = field(default="", repr=False)
    openrouter_api_key: str = field(default="", repr=False)

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def session_path(self) -> Path:
        # Telethon acrescenta ".session" sozinho
        return self.sessions_dir / self.session_name

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"


_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def load_settings(require_telegram: bool = True) -> Settings:
    _load_dotenv(Path(os.environ.get("PROMO_ENV_FILE", ".env")))

    data_dir = Path(os.environ.get("PROMO_DATA_DIR", "data")).resolve()
    config_path = Path(os.environ.get("PROMO_CONFIG", "config.yaml")).resolve()

    raw_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if require_telegram:
        if not raw_id or not api_hash:
            raise ConfigError(
                "TG_API_ID e TG_API_HASH são obrigatórios no .env "
                "(obtenha em https://my.telegram.org > API development tools)."
            )
        if not raw_id.isdigit():
            raise ConfigError("TG_API_ID deve ser um número.")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise ConfigError("TG_API_HASH deve ter 32 caracteres hexadecimais.")

    session_name = os.environ.get("TG_SESSION_NAME", "").strip() or "promo-monitor"
    if not _SESSION_NAME_RE.match(session_name):
        raise ConfigError("TG_SESSION_NAME só pode ter letras, números, '.', '_' e '-'.")

    return Settings(
        api_id=int(raw_id) if raw_id.isdigit() else 0,
        api_hash=api_hash,
        session_name=session_name,
        data_dir=data_dir,
        config_path=config_path,
        bot_token=os.environ.get("TG_BOT_TOKEN", "").strip(),
        openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", "").strip(),
    )


def secure_dir(path: Path) -> None:
    """Cria o diretório com permissão 700 (ou corrige, se já existir)."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except PermissionError:
        pass


def secure_file(path: Path) -> None:
    """Garante permissão 600 em um arquivo existente."""
    if path.exists():
        try:
            path.chmod(0o600)
        except PermissionError:
            pass
