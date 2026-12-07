"""Fail-closed environment configuration. Production authentication is not invented."""

import os
import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
RELEASE = "0.8.0"
BLOCKED = ("New revenue queries are unavailable. Your request is saved. "
           "Start a new request after service is available; "
           "this request will not run automatically.")


def environment_values(env_file=ROOT / ".env", *, environ=None):
    """One source policy: process environment wins; local .env is development-only."""
    process = dict(os.environ if environ is None else environ)
    local = {}
    if process.get("REVENUE_ENVIRONMENT", "development") == "development":
        local = dotenv_values(env_file, interpolate=False) if Path(env_file).is_file() else {}
        if local.get("REVENUE_ENVIRONMENT", "development") != "development":
            raise ValueError("Set REVENUE_ENVIRONMENT outside .env for UAT/production")
    return {**local, **process}


def integer(values, name, default):
    try:
        return int(values.get(name, default))
    except (ValueError, TypeError):
        raise ValueError(f"Invalid {name}") from None


def flag(values, name):
    value = values.get(name, "0")
    if value not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1")
    return value == "1"


@dataclass(frozen=True)
class GatewaySettings:
    gateway_url: str
    model_alias: str
    mcp_server_id: str
    model_key: str = field(repr=False)
    mcp_key: str = field(repr=False)
    max_output_tokens: int
    reasoning_effort: str | None = None
    max_input_tokens: int = 0
    max_input_bytes: int = 0
    model_url: str = ""

    def __post_init__(self):
        url = urlsplit(self.gateway_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
                or url.path not in ("", "/") or url.query or url.fragment
                or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))):
            raise ValueError("A trusted HTTPS gateway or development loopback URL is required")
        if self.model_url:
            model = urlsplit(self.model_url)
            if (model.scheme not in ("http", "https") or not model.hostname or model.username or model.password
                    or model.query or model.fragment or model.path.rstrip("/") and not model.path.rstrip("/").endswith("/v1")
                    or model.scheme == "http" and model.hostname not in ("localhost", "127.0.0.1", "::1")):
                raise ValueError("Model URL requires trusted HTTPS (or development loopback) and an API base ending /v1 or a root URL")
        if (not self.model_alias or len(self.model_alias) > 200 or any(c.isspace() for c in self.model_alias)
                or not self.mcp_server_id or len(self.mcp_server_id) > 200
                or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-." for c in self.mcp_server_id)):
            raise ValueError("Configured model alias and MCP server identity required")
        if (self.model_key == self.mcp_key or any(not isinstance(key, str) or len(key) < 20
                or any(c.isspace() for c in key) for key in (self.model_key, self.mcp_key))):
            raise ValueError("Separate scoped model and MCP credentials required")
        if type(self.max_output_tokens) is not int or not 1 <= self.max_output_tokens <= 1_000_000:
            raise ValueError("Invalid REVENUE_MODEL_MAX_OUTPUT_TOKENS")
        if self.reasoning_effort not in (None, "none", "minimal", "low", "medium", "high", "xhigh"):
            raise ValueError("Invalid REVENUE_MODEL_REASONING_EFFORT")
        if (type(self.max_input_tokens) is not int or type(self.max_input_bytes) is not int
                or not 0 <= self.max_input_tokens <= 10_000_000 or not 0 <= self.max_input_bytes <= 4_000_000
                or bool(self.max_input_tokens) != bool(self.max_input_bytes)):
            raise ValueError("Invalid qualified model input limits")

    @property
    def model_base_url(self):
        base = (self.model_url or self.gateway_url).rstrip("/")
        return base if base.endswith("/v1") else base + "/v1"

    def connection(self):
        # Deliberate private runtime input; never log or return this mapping through HTTP.
        return {"gateway_url": self.gateway_url, "model_alias": self.model_alias,
                "mcp_server_id": self.mcp_server_id, "model_key": self.model_key, "mcp_key": self.mcp_key,
                "max_output_tokens": self.max_output_tokens, "reasoning_effort": self.reasoning_effort,
                "max_input_tokens": self.max_input_tokens, "max_input_bytes": self.max_input_bytes,
                "model_url": self.model_url}


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    environment: str = "development"
    dev_identity: bool = False
    dev_subject: str = "developer"
    dev_login_key: str = field(default="", repr=False)
    dev_proxy_ip: str = ""
    internal_hosts: tuple[str, ...] = ()
    origin: str = "http://127.0.0.1:8080"
    session_seconds: int = 3600
    turn_timeout_seconds: int = 120
    gateway: GatewaySettings | None = field(default=None, repr=False)
    content_admins: tuple[str, ...] = ()
    content_path: Path | None = None
    identity_issuer: str = ""
    identity_audience: str = ""
    identity_jwks_path: Path | None = None
    identity_header: str = "authorization"
    allowed_subjects: tuple[str, ...] = ()
    diagnostic_users: tuple[str, ...] = ()
    otlp_endpoint: str = ""
    metrics_key: str = field(default="", repr=False)
    otlp_auth: str = field(default="", repr=False)
    ca_bundle: Path | None = None

    def __post_init__(self):
        if self.environment not in ("development", "uat", "production"):
            raise ValueError("Invalid REVENUE_ENVIRONMENT")
        if (not isinstance(self.content_admins, tuple) or len(self.content_admins) > 20
                or any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in self.content_admins)):
            raise ValueError("Invalid REVENUE_CONTENT_ADMINS")
        parsed = urlsplit(self.origin)
        if parsed.path or parsed.query or parsed.fragment or parsed.username or not parsed.hostname:
            raise ValueError("Origin must contain only scheme, host and optional port")
        if (not isinstance(self.internal_hosts, tuple) or len(self.internal_hosts) > 10 or any(
                not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?", host)
                for host in self.internal_hosts)):
            raise ValueError("Internal hosts must be explicit DNS names or IPv4 addresses; wildcards are not allowed")
        if not self.database_url.startswith("postgresql+psycopg://"):
            raise ValueError("PostgreSQL URL required")
        if self.environment != "development":
            from sqlalchemy.engine import make_url
            if make_url(self.database_url).query.get("sslmode") != "verify-full":
                raise ValueError("Internal PostgreSQL requires verify-full TLS")
        if not 300 <= self.session_seconds <= 86400:
            raise ValueError("Invalid session lifetime")
        if type(self.turn_timeout_seconds) is not int or not 1 <= self.turn_timeout_seconds <= 120:
            raise ValueError("Interactive turns must remain within the approved two-minute cap")
        if self.dev_identity:
            if (self.environment != "development" or parsed.scheme != "http"
                    or parsed.hostname not in ("localhost", "127.0.0.1", "::1")
                    or len(self.dev_login_key) < 32 or not self.dev_subject.strip()
                    or len(self.dev_subject) > 200):
                raise ValueError("Development identity requires loopback and a server-held login key")
        elif parsed.scheme != "https":
            raise ValueError("Non-development identity requires HTTPS")
        if self.dev_proxy_ip:
            try:
                peer = ipaddress.ip_address(self.dev_proxy_ip)
            except ValueError:
                raise ValueError("Invalid local Docker proxy address") from None
            if not self.dev_identity or not peer.is_private or peer.is_unspecified or peer.is_multicast:
                raise ValueError("A development Docker proxy must be a private IP and cannot enable internal identity")
        if any((self.identity_issuer, self.identity_audience, self.identity_jwks_path)):
            issuer = urlsplit(self.identity_issuer)
            if (issuer.scheme != "https" or not issuer.hostname or issuer.username or issuer.password or issuer.query or issuer.fragment
                    or not self.identity_audience or self.identity_jwks_path is None or self.dev_identity
                    or self.identity_header not in ("authorization", "x-auth-request-access-token")):
                raise ValueError("Complete verified JWT identity configuration required")
        for values in (self.allowed_subjects, self.diagnostic_users):
            if not isinstance(values, tuple) or len(values) > 20 or any(not isinstance(v,str) or not v.strip() or len(v)>200 for v in values):
                raise ValueError("Invalid identity allowlist")
        if self.metrics_key and len(self.metrics_key) < 32:
            raise ValueError("Metrics credential must have at least32 characters")
        if self.otlp_endpoint:
            endpoint = urlsplit(self.otlp_endpoint)
            if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
                    or endpoint.query or endpoint.fragment):
                raise ValueError("Trusted HTTPS OTLP endpoint required")
        if self.otlp_auth and (len(self.otlp_auth) > 4096 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", self.otlp_auth)):
            raise ValueError("Invalid REVENUE_OTLP_AUTH bearer token")

    @property
    def organization_identity(self):
        return bool(self.identity_issuer and self.identity_audience and self.identity_jwks_path and self.allowed_subjects)

    def http_verify(self):
        if self.ca_bundle is None:
            return True
        import ssl
        return ssl.create_default_context(cafile=str(self.ca_bundle))

    @classmethod
    def from_env(cls, env_file=ROOT / ".env", *, environ=None):
        values = environment_values(env_file, environ=environ)
        gateway = None
        if flag(values, "REVENUE_ENABLE_CONVERSATION"):
            gateway = GatewaySettings(
                gateway_url=values.get("REVENUE_GATEWAY_URL", ""),
                model_alias=values.get("REVENUE_MODEL_ALIAS", ""),
                mcp_server_id=values.get("REVENUE_MCP_SERVER_ID", ""),
                model_key=values.get("REVENUE_MODEL_KEY", ""), mcp_key=values.get("REVENUE_MCP_KEY", ""),
                max_output_tokens=integer(values, "REVENUE_MODEL_MAX_OUTPUT_TOKENS", "0"),
                reasoning_effort=values.get("REVENUE_MODEL_REASONING_EFFORT") or None,
                max_input_tokens=integer(values,"REVENUE_MODEL_MAX_INPUT_TOKENS","0"),
                max_input_bytes=integer(values,"REVENUE_MODEL_MAX_INPUT_BYTES","0"),
                model_url=values.get("REVENUE_MODEL_URL", ""),
            )
        return cls(
            database_url=values.get("REVENUE_DATABASE_URL", ""),
            environment=values.get("REVENUE_ENVIRONMENT", "development"),
            dev_identity=flag(values, "REVENUE_DEV_IDENTITY"),
            dev_subject=values.get("REVENUE_DEV_SUBJECT", "developer"),
            dev_login_key=values.get("REVENUE_DEV_LOGIN_KEY", ""),
            dev_proxy_ip=values.get("REVENUE_DEV_PROXY_IP", ""),
            internal_hosts=tuple(v.strip() for v in values.get("REVENUE_INTERNAL_HOSTS", "").split(",") if v.strip()),
            origin=values.get("REVENUE_ORIGIN", "http://127.0.0.1:8080"),
            session_seconds=integer(values, "REVENUE_SESSION_SECONDS", "3600"),
            turn_timeout_seconds=integer(values, "REVENUE_TURN_TIMEOUT_SECONDS", "120"), gateway=gateway,
            content_admins=tuple(v.strip() for v in values.get("REVENUE_CONTENT_ADMINS", "").split(",") if v.strip()),
            content_path=Path(values["REVENUE_CONTENT_PATH"]) if values.get("REVENUE_CONTENT_PATH") else None,
            identity_issuer=values.get("REVENUE_IDENTITY_ISSUER", ""), identity_audience=values.get("REVENUE_IDENTITY_AUDIENCE", ""),
            identity_jwks_path=Path(values["REVENUE_IDENTITY_JWKS_PATH"]) if values.get("REVENUE_IDENTITY_JWKS_PATH") else None,
            identity_header=values.get("REVENUE_IDENTITY_HEADER","authorization").lower(),
            allowed_subjects=tuple(v.strip() for v in values.get("REVENUE_ALLOWED_SUBJECTS", "").split(",") if v.strip()),
            diagnostic_users=tuple(v.strip() for v in values.get("REVENUE_DIAGNOSTIC_USERS", "").split(",") if v.strip()),
            otlp_endpoint=values.get("REVENUE_OTLP_ENDPOINT", ""), metrics_key=values.get("REVENUE_METRICS_KEY", ""),
            otlp_auth=values.get("REVENUE_OTLP_AUTH", ""),
            ca_bundle=Path(values["REVENUE_CA_BUNDLE"]) if values.get("REVENUE_CA_BUNDLE") else None,
        )
