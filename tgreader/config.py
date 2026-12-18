"""Configuration loading for the Telegram channel reader.

Reads a .env file from the project root (no external dependency) and exposes
typed accessors. Missing credentials are NOT an error at import time -- Phase 0
login runs before any of them exist, and the probe reports what's absent rather
than crashing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_env_file(path: Path) -> dict[str, str]:
    """Minimal .env parser: KEY=VALUE, '#' comments, optional quotes.

    Deliberately hand-rolled to keep the dependency surface small; a 40M venv
    is already a lot on a box with 1.7GiB free.
    """
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


@dataclass(frozen=True)
class Config:
    api_id: int | None
    api_hash: str | None
    phone: str | None
    database_url: str | None
    session_path: Path
    test_channels: list[str] = field(default_factory=list)
    bind: str = "127.0.0.1"
    port: int = 8120
    # Classification model (opencode-go, OpenAI-compatible chat completions).
    # With no key the classifier falls
    # back to the vocabulary rules.
    llm_api_key: str | None = None
    llm_model: str = "deepseek-v4.1-flash"
    llm_url: str = "https://opencode.ai/inference/go/openai/v1/chat/completions"
    # Optional second provider for the digest, picked on /digest/settings.
    # Only the key lives in .env; the model is chosen in the UI.
    openrouter_api_key: str | None = None
    # Daily digest (web-first: generated and read in the app, no push).
    # `digest_hour` is the UTC hour the day's digest is generated at; the
    # digest covers the 24h ending at that hour, anchored so a regenerate
    # produces the same window.
    digest_enabled: bool = True
    digest_hour: int = 16
    digest_keywords: list[str] = field(default_factory=list)

    @property
    def has_api_credentials(self) -> bool:
        return bool(self.api_id and self.api_hash)

    def missing(self) -> list[str]:
        """Names of credentials still needed, for the preflight report."""
        gaps = []
        if not self.api_id:
            gaps.append("TELEGRAM_API_ID")
        if not self.api_hash:
            gaps.append("TELEGRAM_API_HASH")
        if not self.phone:
            gaps.append("TELEGRAM_PHONE")
        if not self.database_url:
            gaps.append("DATABASE_URL")
        return gaps


def load_config(env_path: Path | None = None) -> Config:
    env_path = env_path or PROJECT_ROOT / ".env"
    values = _parse_env_file(env_path)

    # Real environment wins over the file, so cron can inject secrets and
    # so tests can point the app at a loopback port. READER_* was missing from
    # this filter, which silently ignored READER_BIND/READER_PORT overrides.
    values.update({
        k: v
        for k, v in os.environ.items()
        if k.startswith(("TELEGRAM_", "READER_", "LLM_", "DIGEST_")) or k in ("DATABASE_URL", "OPENCODE_GO_API_KEY", "OPENROUTER_API_KEY")
    })

    api_id_raw = values.get("TELEGRAM_API_ID", "").strip()
    api_id: int | None = None
    if api_id_raw.isdigit():
        api_id = int(api_id_raw)

    channels_raw = values.get("TGREADER_TEST_CHANNELS", "").strip()
    test_channels = [
        c.strip().lstrip("@") for c in channels_raw.split(",") if c.strip().lstrip("@")
    ]

    hour_raw = values.get("DIGEST_HOUR", "").strip()
    digest_hour = int(hour_raw) if hour_raw.isdigit() and 0 <= int(hour_raw) <= 23 else 16
    # "0"/"false"/"off" disable the scheduler; anything else (including unset)
    # leaves it on. The digest page and its Generate button work regardless.
    digest_enabled = values.get("DIGEST_ENABLED", "1").strip().lower() not in ("0", "false", "off")
    digest_keywords = [
        k.strip() for k in values.get("DIGEST_KEYWORDS", "").split(",") if k.strip()
    ]

    port_raw = values.get("READER_PORT", "8120").strip()
    return Config(
        api_id=api_id,
        api_hash=values.get("TELEGRAM_API_HASH", "").strip() or None,
        phone=values.get("TELEGRAM_PHONE", "").strip() or None,
        database_url=values.get("DATABASE_URL", "").strip() or None,
        session_path=PROJECT_ROOT / "reader.session",
        test_channels=test_channels,
        bind=values.get("READER_BIND", "127.0.0.1").strip(),
        port=int(port_raw) if port_raw.isdigit() else 8120,
        llm_api_key=values.get("OPENCODE_GO_API_KEY", "").strip() or None,
        llm_model=values.get("LLM_MODEL", "").strip() or Config.llm_model,
        llm_url=values.get("LLM_URL", "").strip() or Config.llm_url,
        openrouter_api_key=values.get("OPENROUTER_API_KEY", "").strip() or None,
        digest_enabled=digest_enabled,
        digest_hour=digest_hour,
        digest_keywords=digest_keywords,
    )


def harden_session_file(path: Path) -> None:
    """Session file == full account takeover. Owner-only, always."""
    if path.exists():
        os.chmod(path, 0o600)