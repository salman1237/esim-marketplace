"""The support-chat AI assistant's connection, editable from the admin console.

Same pattern as gateway_config_svc (ShurjoPay): one private PlatformSetting
saved by a Super Admin, the API key encrypted with secret_box. With nothing
saved, the server's AZURE_OPENAI_* environment settings are used exactly as
before.

The saved setting holds two independent things:
- `enabled`: the master switch. Off means no AI reply on any ticket,
  whichever connection is configured.
- a custom connection (endpoint + deployment + key), or none, meaning the
  server's settings.

Unlike ShurjoPay's two fixed hosts, the endpoint here is free text, so one
rule protects the saved key: it is only ever sent to the endpoint it was
saved with. Changing the endpoint needs the key typed again, so nobody can
point a stored key at a different server without already having it.

Resolved on every reply (one primary-key read), so a change applies to the
next customer message with no cache to invalidate.
"""
import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.secret_box import decrypt_secret, encrypt_secret
from app.models.settings import PlatformSetting

AI_CONFIG_KEY = "ai_assistant_config"
DEPLOYMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_ENDPOINT_LEN = 300
MAX_KEY_LEN = 512


@dataclass
class AIConfig:
    endpoint: str
    api_key: str
    deployment: str
    enabled: bool
    source: str  # where the connection comes from: "admin" or "environment"

    @property
    def configured(self) -> bool:
        """True when a reply can actually be attempted."""
        return bool(self.enabled and self.endpoint and self.api_key and self.deployment)


def _last4(key: str) -> Optional[str]:
    return key[-4:] if key and len(key) >= 8 else None


def normalize_endpoint(raw: str) -> str:
    """The Azure OpenAI resource URL, e.g. https://<name>.openai.azure.com.
    Only https, a real host name and no credentials, query or fragment: the
    key travels to this address, so it must be one an admin can read and
    recognise, not an internal one."""
    value = (raw or "").strip().rstrip("/")
    if not value or len(value) > MAX_ENDPOINT_LEN:
        raise ValueError("Enter the endpoint URL, e.g. https://your-resource.openai.azure.com")
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ValueError("The endpoint must start with https://")
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Enter just the endpoint URL, e.g. https://your-resource.openai.azure.com")
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise ValueError("The endpoint must be a host name, not an IP address")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal") or "." not in host:
        raise ValueError("The endpoint must be a public host name")
    return f"https://{parts.netloc.lower()}{parts.path}"


def validate_deployment(raw: str) -> str:
    value = (raw or "").strip()
    if not DEPLOYMENT_RE.match(value):
        raise ValueError("The model (deployment name) must be 1-64 letters, digits, dots, dashes or underscores")
    return value


def environment_config(enabled: bool = True) -> AIConfig:
    return AIConfig(
        endpoint=(settings.AZURE_OPENAI_ENDPOINT or "").strip().rstrip("/"),
        api_key=settings.AZURE_OPENAI_API_KEY or "",
        deployment=settings.AZURE_OPENAI_CHAT_DEPLOYMENT or "",
        enabled=enabled,
        source="environment",
    )


async def _row(db: AsyncSession) -> Optional[PlatformSetting]:
    return (await db.execute(select(PlatformSetting).where(PlatformSetting.key == AI_CONFIG_KEY))).scalar_one_or_none()


def _value(row: Optional[PlatformSetting]) -> Optional[dict]:
    return row.value if row and isinstance(row.value, dict) else None


def _saved_connection(value: Optional[dict], enabled: bool) -> Optional[AIConfig]:
    if not value or not value.get("endpoint"):
        return None
    key = decrypt_secret(value.get("api_key_encrypted"))
    if not key or not value.get("deployment"):
        return None
    return AIConfig(value["endpoint"], key, value["deployment"], enabled, "admin")


def _resolve(value: Optional[dict]) -> AIConfig:
    enabled = bool(value.get("enabled", True)) if value else True
    return _saved_connection(value, enabled) or environment_config(enabled)


async def get_ai_config(db: AsyncSession) -> AIConfig:
    return _resolve(_value(await _row(db)))


async def describe_ai_config(db: AsyncSession) -> dict:
    """What the admin console shows - never the key itself."""
    value = _value(await _row(db))
    active = _resolve(value)
    env = environment_config()
    return {
        "enabled": active.enabled,
        "active": active.configured,
        "source": active.source,
        "endpoint": active.endpoint or None,
        "deployment": active.deployment or None,
        "api_key_set": bool(active.api_key),
        "api_key_last4": _last4(active.api_key),
        # Saved here but no longer decryptable (SECRET_KEY changed) - the
        # server settings are in use until the key is entered again.
        "saved_key_unreadable": bool(
            value and value.get("api_key_encrypted") and not decrypt_secret(value["api_key_encrypted"])
        ),
        "updated_at": value.get("updated_at") if value else None,
        "environment": {
            "endpoint": env.endpoint or None,
            "deployment": env.deployment or None,
            "api_key_set": bool(env.api_key),
            "api_key_last4": _last4(env.api_key),
        },
    }


async def candidate_config(
    db: AsyncSession, *, enabled: bool, use_custom: bool,
    endpoint: Optional[str], deployment: Optional[str], api_key: Optional[str],
) -> AIConfig:
    """The config a form describes. A blank key means "keep the saved one",
    allowed only when the endpoint is the one that key was saved with."""
    if not use_custom:
        return environment_config(enabled)
    url = normalize_endpoint(endpoint or "")
    model = validate_deployment(deployment or "")
    key = (api_key or "").strip()
    if len(key) > MAX_KEY_LEN:
        raise ValueError("That API key is too long")
    if not key:
        saved = _saved_connection(_value(await _row(db)), enabled)
        if not saved:
            raise ValueError("Enter the API key")
        if saved.endpoint != url:
            raise ValueError("Enter the API key again: a saved key is only ever sent to the endpoint it was saved with")
        key = saved.api_key
    return AIConfig(url, key, model, enabled, "admin")


async def save_ai_config(db: AsyncSession, config: AIConfig, admin_id: str) -> dict:
    """Returns the audit-safe before/after (no key). Caller commits."""
    row = await _row(db)
    old = _value(row)
    previous = _resolve(old)
    value = {"enabled": config.enabled, "updated_at": datetime.now(timezone.utc).isoformat()}
    if config.source == "admin":
        value.update({
            "endpoint": config.endpoint,
            "deployment": config.deployment,
            "api_key_encrypted": encrypt_secret(config.api_key),
        })
    if row:
        row.value = value
        row.is_public = False
        row.updated_by_id = admin_id
    else:
        db.add(PlatformSetting(key=AI_CONFIG_KEY, value=value, is_public=False, updated_by_id=admin_id))

    def safe(v: Optional[dict]) -> Optional[dict]:
        return {k: x for k, x in v.items() if k != "api_key_encrypted"} if v else None

    after = safe(value)
    after["api_key_changed"] = previous.api_key != config.api_key
    return {"before": safe(old), "after": after}


async def clear_ai_config(db: AsyncSession) -> bool:
    row = await _row(db)
    if row:
        await db.delete(row)
    return row is not None
