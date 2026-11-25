"""Account profile loader and local secret resolver.

Connection profiles map a non-secret profile_id to environment variable names.
Secrets are loaded only in memory for browser execution and are never persisted
to workflow JSON, LangGraph checkpoints, run records, or logs.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .paths import DEFAULT_ENV_PATH, PROFILES_DIR
from .schemas import AccountProfileSpec, ProfilesFile


@dataclass(frozen=True)
class ResolvedCredentials:
    """In-memory credentials for a single run. Never serialize or log."""

    profile_id: str
    portal_url: str | None
    username: str
    password: str

    def __repr__(self) -> str:
        return f"ResolvedCredentials(profile_id={self.profile_id!r}, portal_url={self.portal_url!r}, username='***', password='***')"


def load_local_env(env_path: Path | None = None) -> Path | None:
    """Load local .env if present, preserving existing process env vars."""
    target = env_path or DEFAULT_ENV_PATH
    if target.exists():
        load_dotenv(dotenv_path=target, override=False)
        return target
    return None


def load_profiles(profiles_dir: Path | None = None) -> dict[str, AccountProfileSpec]:
    """Load non-secret connection profiles from profiles.example.json and optional profiles.local.json."""
    base_dir = profiles_dir or PROFILES_DIR
    merged: dict[str, AccountProfileSpec] = {}

    for filename in ("profiles.example.json", "profiles.local.json"):
        path = base_dir / filename
        if not path.exists():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        parsed = ProfilesFile.model_validate(raw)
        merged.update(parsed.profiles)

    return merged


def resolve_account_profile(
    profile_id: str,
    bot_id: str | None = None,
    *,
    profiles_dir: Path | None = None,
    env_path: Path | None = None,
    env_override: dict[str, str] | None = None,
) -> ResolvedCredentials:
    """Resolve credentials for a profile_id from local environment variables."""
    if env_override is None:
        load_local_env(env_path)

    profiles = load_profiles(profiles_dir)
    if profile_id not in profiles:
        available = ", ".join(sorted(profiles)) or "(none)"
        raise RuntimeError(
            f"Unknown account profile '{profile_id}'. Available profiles: {available}."
        )

    spec = profiles[profile_id]
    if bot_id and spec.allowed_bots and bot_id not in spec.allowed_bots:
        raise RuntimeError(
            f"Account profile '{profile_id}' is not authorized for bot '{bot_id}' "
            f"(allowed bots: {', '.join(spec.allowed_bots)})."
        )

    def get_var(name: str | None) -> str:
        if not name:
            return ""
        if env_override is not None:
            return (env_override.get(name) or "").strip()
        return (os.getenv(name) or "").strip()

    username = get_var(spec.username_env)
    password = get_var(spec.password_env)

    missing: list[str] = []
    if not username:
        missing.append(spec.username_env)
    if not password:
        missing.append(spec.password_env)
    if missing:
        raise RuntimeError(
            f"Account profile '{profile_id}' is missing required environment variable(s): "
            f"{', '.join(missing)}. Set them in code/.env or your shell environment."
        )

    portal_url = get_var(spec.portal_url_env) or spec.default_portal_url
    return ResolvedCredentials(
        profile_id=profile_id,
        portal_url=portal_url,
        username=username,
        password=password,
    )


def sanitize_error_text(text: str, credentials: ResolvedCredentials | None = None) -> str:
    """Scrub credentials and API keys from error messages before logging or checkpointing."""
    sanitized = text
    secrets_to_scrub: list[str] = []
    if credentials is not None:
        if credentials.password:
            secrets_to_scrub.append(credentials.password)
        if credentials.username:
            secrets_to_scrub.append(credentials.username)

    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if api_key:
        secrets_to_scrub.append(api_key)

    for secret in secrets_to_scrub:
        if len(secret) >= 3:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized
