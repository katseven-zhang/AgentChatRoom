from __future__ import annotations

import os
import ipaddress
import sys
import threading
import tomllib
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .contracts import KNOWLEDGE_DEFAULT_KINDS, KNOWLEDGE_KIND_PATTERN
from .errors import DomainError
from .service_lifetime import exclusive_file_lock


CONFIG_FILE_SCHEMA: dict[str, dict[str, tuple[type, ...]]] = {
    "application": {
        "schema_version": (int,),
        "deployment_profile": (str,),
    },
    "server": {
        "host": (str,),
        "port": (int,),
        "mcp_http_enabled": (bool,),
        "mcp_local_port": (int,),
        "mcp_http_path": (str,),
        "mcp_http_stateless": (bool,),
        "mcp_http_json_response": (bool,),
        "mcp_http_session_idle_timeout_seconds": (int, float),
        "mcp_http_session_adoption": (bool,),
        "mcp_http_tombstone_limit": (int,),
        "mcp_http_tombstone_ttl_seconds": (int, float),
        "mcp_bridge_command": (str,),
        "mcp_bridge_args": (list, str),
        "external_base_url": (str,),
        "trusted_proxy_headers": (bool,),
        "trusted_proxy_ips": (str,),
    },
    "remote": {
        "enabled": (bool,),
        "host": (str,),
        "port": (int,),
        "public_base_url": (str,),
        "authorization_ttl_seconds": (int,),
        "access_ttl_seconds": (int,),
        "refresh_ttl_seconds": (int,),
        "max_clients": (int,),
        "max_pending": (int,),
    },
    "database": {
        "backend": (str,),
        "url_env": (str,),
        "pool_min_size": (int,),
        "pool_max_size": (int,),
        "connect_timeout_seconds": (int, float),
    },
    "knowledge": {
        "kinds": (list,),
        "require_verified_task": (bool,),
    },
    "coordination": {
        "repository_scan_max_depth": (int,),
        "repository_scan_max_directories": (int,),
        "repository_scan_timeout_seconds": (int, float),
        "repository_scan_excludes": (list,),
        "repository_evidence_max_file_bytes": (int,),
        "mcp_roots_timeout_seconds": (int, float),
        "git_scope_recheck_ttl_seconds": (int, float),
        "heartbeat_timeout_seconds": (int,),
        "presence_keepalive_enabled": (bool,),
        "presence_keepalive_interval_seconds": (int, float),
        "session_token_ttl_seconds": (int,),
        "default_lease_ttl_seconds": (int,),
        "max_lease_ttl_seconds": (int,),
        "sse_poll_interval_seconds": (int, float),
        "presence_refresh_interval_seconds": (int, float),
        "max_sse_clients_per_project": (int,),
        "sse_per_ip_limit": (int,),
        "audit_window_size": (int,),
        "token_touch_interval_seconds": (int, float),
        "token_touch_min_calls": (int,),
        "mcp_message_limit": (int,),
        "message_max_body_length": (int,),
        "task_text_max_length": (int,),
        "mcp_message_context_limit": (int,),
        "list_input_max_count": (int,),
        "test_entry_notes_max_length": (int,),
        "project_document_max_bytes": (int,),
        "snapshot_recent_limit": (int,),
        "snapshot_session_limit": (int,),
        "snapshot_lease_limit": (int,),
        "lease_list_limit": (int,),
        "export_event_limit": (int,),
        "idempotency_retention_days": (int,),
        "retention_sweep_interval_seconds": (int, float),
    },
    "security": {
        "agent_token_ttl_seconds": (int,),
        "max_agent_token_ttl_seconds": (int,),
        "min_agent_token_ttl_seconds": (int,),
        "mcp_http_auth_required": (bool,),
        "management_auth_required": (bool,),
        "management_token_env": (str,),
        "management_session_ttl_seconds": (int,),
        "management_cookie_name": (str,),
        "management_login_max_failures": (int,),
        "management_login_window_seconds": (int, float),
        "management_login_lockout_seconds": (int, float),
    },
    "backup": {
        "auto_backup_enabled": (bool,),
        "auto_backup_interval_seconds": (int,),
        "auto_backup_max_kept": (int,),
    },
    "documents": {
        "inject_max_chars": (int,),
    },
    "interface": {"product_name": (str,), "default_theme": (str,)},
}


def _find_repository_root(start: Path) -> Path | None:
    """Return the nearest source checkout containing this application."""
    resolved = start.expanduser().resolve()
    if resolved.is_file():
        resolved = resolved.parent
    for candidate in (resolved, *resolved.parents):
        if (
            (candidate / "pyproject.toml").is_file()
            and (candidate / "src" / "agentchatroom").is_dir()
        ):
            return candidate
    return None


def default_application_root(explicit: str | Path | None = None) -> Path:
    """Resolve the local application root without relying on a user path."""
    explicit = explicit or os.getenv("AGENTCHATROOM_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()

    # A login startup entry has no dependable working directory. Preserve the
    # established checkout runtime when an EXE lives under its source tree;
    # standalone onedir releases keep data next to the executable instead.
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        return _find_repository_root(executable) or executable.parent

    for start in (Path.cwd(), Path(__file__)):
        repository_root = _find_repository_root(start)
        if repository_root is not None:
            return repository_root
    return Path.cwd().resolve()


def default_data_dir(explicit: str | Path | None = None) -> Path:
    """Resolve one ignored runtime directory inside the current checkout."""
    explicit = explicit or os.getenv("AGENTCHATROOM_DATA_DIR")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (default_application_root() / ".agentchatroom" / "runtime").resolve()


def normalize_knowledge_kinds(values: Any) -> tuple[str, ...]:
    """Validate and normalize configured Knowledge kinds from any adapter."""
    if values is None:
        return tuple(KNOWLEDGE_DEFAULT_KINDS)
    if isinstance(values, str):
        values = [item for item in values.split(",")]
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("knowledge kinds must be a non-empty list")
    normalized: list[str] = []
    for value in values:
        kind = str(value).strip()
        if not KNOWLEDGE_KIND_PATTERN.fullmatch(kind):
            raise ValueError(
                "every knowledge kind must match ^[a-z][a-z0-9_-]{0,63}$"
            )
        normalized.append(kind)
    unique = tuple(dict.fromkeys(normalized))
    if not unique:
        raise ValueError("knowledge kinds must contain at least one kind")
    return unique


WILDCARD_BIND_HOSTS = frozenset({"0.0.0.0", "::"})


def format_host_for_url(host: str) -> str:
    """Return ``host`` as it must appear inside a URL authority.

    An IPv6 literal has to be bracketed: ``http://::1:8765`` is not a URL, and
    the port ends up looking like part of the address. The rule is structural -
    any host containing a colon is an IPv6 literal - so it does not depend on
    enumerating the addresses a platform may hand out.
    """
    text = str(host).strip()
    if ":" in text and not text.startswith("["):
        return f"[{text}]"
    return text


DEFAULT_MCP_BRIDGE_ARGS = ["-m", "agentchatroom.mcp_bridge"]


def _resolve_bridge_args(
    environment_value: str | None, file_value: Any
) -> list[str]:
    """Normalize the Bridge argument vector from TOML or the environment.

    An argv vector is a list, and a shell string would have to be re-split with
    quoting rules that differ per platform. The environment override therefore
    uses JSON, the one encoding both TOML and every shell agree on, and falls
    back to the TOML list. The default keeps the source-mode
    ``python -m agentchatroom.mcp_bridge`` launch, where ``-m`` is consumed by
    the interpreter and never reaches the Bridge's own argparse.
    """
    import json

    raw_environment = str(environment_value or "").strip()
    if raw_environment:
        try:
            parsed = json.loads(raw_environment)
        except ValueError as error:
            raise ValueError(
                "AGENTCHATROOM_MCP_BRIDGE_ARGS must be a JSON array of strings, "
                'for example ["mcp-bridge"]'
            ) from error
        if not isinstance(parsed, list):
            raise ValueError(
                "AGENTCHATROOM_MCP_BRIDGE_ARGS must be a JSON array of strings"
            )
        return [str(item) for item in parsed]
    if isinstance(file_value, str):
        raw_file = file_value.strip()
        if not raw_file:
            raise ValueError("MCP Bridge args must not be empty")
        return json.loads(raw_file)
    if isinstance(file_value, list):
        return [str(item) for item in file_value]
    return list(DEFAULT_MCP_BRIDGE_ARGS)


def parse_service_url(url: str) -> tuple[str, int | None]:
    """Split a service base URL back into ``(host, port)``.

    The inverse of ``build_service_base_url``: a caller that learns the
    address at runtime needs the host and port back to record it, and the
    host is unbracketed again so it can be stored as a listen address.
    """
    text = str(url or "").strip()
    if not text:
        return "", None
    parsed = urlparse(text)
    if not parsed.netloc:
        return "", None
    try:
        return parsed.hostname or "", parsed.port
    except ValueError:
        return "", None


def build_service_base_url(host: str, port: int) -> str:
    """Build the ``http://host:port`` base URL a client on this machine opens.

    A wildcard bind address is not connectable, so it becomes the IPv4
    loopback. Every adapter (REST, MCP config, CLI, GUI) formats the service
    address through here: four private copies of this rule meant a fix reached
    only some of them, and the copies disagreed about IPv6.
    """
    browser_host = "127.0.0.1" if str(host).strip() in WILDCARD_BIND_HOSTS else host
    return f"http://{format_host_for_url(browser_host)}:{int(port)}"


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    config_path: Path | None = None
    config_schema_version: int = 1
    deployment_profile: str = "local"
    host: str = "127.0.0.1"
    port: int = 8765
    mcp_http_enabled: bool = True
    mcp_local_port: int = 0
    mcp_http_path: str = "/mcp"
    mcp_http_stateless: bool = False
    mcp_http_json_response: bool = True
    # MCP SDK guidance for stateful HTTP sessions: 1800s (30 minutes) suits most
    # deployments. A shorter default reaped healthy clients during ordinary long
    # local builds/tests (8-15 minutes) and left them replaying a stale session.
    mcp_http_session_idle_timeout_seconds: float = 1800.0
    # Tolerant adoption: a request that presents an unknown or reaped
    # mcp-session-id but valid credentials rebuilds the transport binding on the
    # spot instead of failing every subsequent tool call. Client bookmarks that
    # are no longer recognised are not credentials; identity still comes only
    # from the credential and identity headers. Strict mode keeps the #116
    # 404 + mcp_session_expired contract for spec-only clients.
    mcp_http_session_adoption: bool = True
    # Bounded tombstone table: transport session id -> Room Session binding, kept
    # so an adopted session can resume the same Room Session after reaping.
    mcp_http_tombstone_limit: int = 256
    mcp_http_tombstone_ttl_seconds: float = 86400.0
    mcp_bridge_command: str = "python"
    # Argument vector for the remote Bridge launcher. A list is required for the
    # packaged exe, where the Bridge is the exe itself plus a subcommand; the
    # default keeps the source-mode `python -m agentchatroom.mcp_bridge` form.
    mcp_bridge_args: list[str] = field(
        default_factory=lambda: ["-m", "agentchatroom.mcp_bridge"]
    )
    external_base_url: str = ""
    trusted_proxy_headers: bool = True
    trusted_proxy_ips: str = "127.0.0.1"
    remote_mcp_enabled: bool = False
    remote_mcp_host: str = "127.0.0.1"
    remote_mcp_port: int = 8766
    remote_mcp_public_base_url: str = ""
    remote_oauth_authorization_ttl_seconds: int = 600
    remote_oauth_access_ttl_seconds: int = 3600
    remote_oauth_refresh_ttl_seconds: int = 2592000
    remote_oauth_max_clients: int = 100
    remote_oauth_max_pending: int = 100
    database_backend: str = "sqlite"
    database_url_env: str = "AGENTCHATROOM_DATABASE_URL"
    database_pool_min_size: int = 1
    database_pool_max_size: int = 10
    database_connect_timeout_seconds: float = 10.0
    agent_token_ttl_seconds: int = 2592000
    max_agent_token_ttl_seconds: int = 31536000
    min_agent_token_ttl_seconds: int = 300
    mcp_http_auth_required: bool = True
    management_auth_required: bool = False
    management_token_env: str = "AGENTCHATROOM_ADMIN_TOKEN"
    management_session_ttl_seconds: int = 43200
    management_cookie_name: str = "agentchatroom_admin"
    # Failed management login attempts allowed per key (IP + global) before lockout.
    management_login_max_failures: int = 5
    management_login_window_seconds: float = 60.0
    management_login_lockout_seconds: float = 60.0
    heartbeat_timeout_seconds: int = 45
    presence_keepalive_enabled: bool = True
    presence_keepalive_interval_seconds: float = 15.0
    mcp_roots_timeout_seconds: float = 5.0
    git_scope_recheck_ttl_seconds: float = 30.0
    session_token_ttl_seconds: int = 43200
    default_lease_ttl_seconds: int = 1800
    max_lease_ttl_seconds: int = 86400
    sse_poll_interval_seconds: float = 0.5
    presence_refresh_interval_seconds: float = 5.0
    max_sse_clients_per_project: int = 64
    sse_per_ip_limit: int = 16
    audit_window_size: int = 100
    token_touch_interval_seconds: float = 60.0
    token_touch_min_calls: int = 32
    auto_backup_enabled: bool = False
    auto_backup_interval_seconds: int = 3600
    auto_backup_max_kept: int = 10
    project_doc_inject_max_chars: int = 12000
    knowledge_kinds: tuple[str, ...] = tuple(KNOWLEDGE_DEFAULT_KINDS)
    knowledge_require_verified_task: bool = True
    product_name: str = "AgentChatRoom"
    default_theme: str = "system"
    mcp_message_limit: int = 5
    # Room submissions are size-bounded so an oversized payload cannot bloat
    # the append-only event store or every client's next sync.
    message_max_body_length: int = 65536
    task_text_max_length: int = 32768
    # Bounded collection inputs (acceptance criteria, depends_on, mentions,
    # files, tests, tags, review criteria, source_event_ids) and document
    # payloads so a single authenticated request cannot grow DB/snapshot size
    # without limit. snapshot_recent_limit bounds room_sync projections.
    # idempotency_retention_days: 0 keeps records forever (audit-style).
    list_input_max_count: int = 100
    test_entry_notes_max_length: int = 4000
    project_document_max_bytes: int = 262144
    snapshot_recent_limit: int = 200
    # The snapshot's "what is true right now" lists are bounded too: a Project
    # accumulates one Session per agent process and one lease row per release
    # forever, so an unbounded read of either only ever grew.
    snapshot_session_limit: int = 200
    snapshot_lease_limit: int = 200
    # Standalone lease listing (REST/MCP) bound for the same reason; the export
    # deliberately ignores it because an archive must include released leases.
    lease_list_limit: int = 500
    # export_project returns at most this many events and declares the window it
    # actually returned under `window.events`.
    export_event_limit: int = 5000
    idempotency_retention_days: int = 30
    retention_sweep_interval_seconds: float = 3600.0
    repository_scan_max_depth: int = 3
    repository_scan_max_directories: int = 256
    repository_scan_timeout_seconds: float = 5.0
    repository_scan_excludes: tuple[str, ...] = (
        ".git", ".agentchatroom", ".venv", "node_modules", "build", "dist",
    )
    repository_evidence_max_file_bytes: int = 8388608

    @property
    def mcp_message_context_limit(self) -> int:
        return self.mcp_message_limit

    @property
    def database_path(self) -> Path:
        return self.data_dir / "agentchatroom.db"

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["data_dir"] = str(self.data_dir)
        data["database_path"] = (
            str(self.database_path) if self.database_backend == "sqlite" else None
        )
        data["database_target"] = (
            str(self.database_path)
            if self.database_backend == "sqlite"
            else f"env:{self.database_url_env}"
        )
        data["config_path"] = str(self.config_path) if self.config_path else None
        return data


def _merge_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    unknown_sections = sorted(set(raw) - set(CONFIG_FILE_SCHEMA))
    if unknown_sections:
        raise ValueError(f"Unknown configuration sections: {', '.join(unknown_sections)}")
    for section, values in raw.items():
        if not isinstance(values, dict):
            raise ValueError(f"Configuration section [{section}] must be a table")
        unknown_keys = sorted(set(values) - set(CONFIG_FILE_SCHEMA[section]))
        if unknown_keys:
            raise ValueError(
                f"Unknown keys in [{section}]: {', '.join(unknown_keys)}"
            )
        for key, value in values.items():
            expected = CONFIG_FILE_SCHEMA[section][key]
            accepts_bool = bool in expected
            invalid = (
                not isinstance(value, bool)
                if accepts_bool
                else isinstance(value, bool) or not isinstance(value, expected)
            )
            if invalid:
                names = " or ".join(item.__name__ for item in expected)
                raise ValueError(f"[{section}].{key} must be {names}")
        if section == "knowledge" and "kinds" in values:
            values["kinds"] = list(normalize_knowledge_kinds(values["kinds"]))
    return {
        "config_schema_version": raw.get("application", {}).get("schema_version"),
        "deployment_profile": raw.get("application", {}).get("deployment_profile"),
        "host": raw.get("server", {}).get("host"),
        "port": raw.get("server", {}).get("port"),
        "mcp_http_enabled": raw.get("server", {}).get("mcp_http_enabled"),
        "mcp_local_port": raw.get("server", {}).get("mcp_local_port"),
        "mcp_http_path": raw.get("server", {}).get("mcp_http_path"),
        "mcp_http_stateless": raw.get("server", {}).get("mcp_http_stateless"),
        "mcp_http_json_response": raw.get("server", {}).get(
            "mcp_http_json_response"
        ),
        "mcp_http_session_idle_timeout_seconds": raw.get("server", {}).get(
            "mcp_http_session_idle_timeout_seconds"
        ),
        "mcp_http_session_adoption": raw.get("server", {}).get(
            "mcp_http_session_adoption"
        ),
        "mcp_http_tombstone_limit": raw.get("server", {}).get(
            "mcp_http_tombstone_limit"
        ),
        "mcp_http_tombstone_ttl_seconds": raw.get("server", {}).get(
            "mcp_http_tombstone_ttl_seconds"
        ),
        "mcp_bridge_command": raw.get("server", {}).get("mcp_bridge_command"),
        "mcp_bridge_args": raw.get("server", {}).get("mcp_bridge_args"),
        "external_base_url": raw.get("server", {}).get("external_base_url"),
        "trusted_proxy_headers": raw.get("server", {}).get(
            "trusted_proxy_headers"
        ),
        "trusted_proxy_ips": raw.get("server", {}).get("trusted_proxy_ips"),
        "database_backend": raw.get("database", {}).get("backend"),
        "database_url_env": raw.get("database", {}).get("url_env"),
        "database_pool_min_size": raw.get("database", {}).get("pool_min_size"),
        "database_pool_max_size": raw.get("database", {}).get("pool_max_size"),
        "database_connect_timeout_seconds": raw.get("database", {}).get(
            "connect_timeout_seconds"
        ),
        "knowledge_kinds": raw.get("knowledge", {}).get("kinds"),
        "knowledge_require_verified_task": raw.get("knowledge", {}).get(
            "require_verified_task"
        ),
        "repository_scan_max_depth": raw.get("coordination", {}).get("repository_scan_max_depth"),
        "repository_scan_max_directories": raw.get("coordination", {}).get("repository_scan_max_directories"),
        "repository_scan_timeout_seconds": raw.get("coordination", {}).get("repository_scan_timeout_seconds"),
        "repository_scan_excludes": raw.get("coordination", {}).get("repository_scan_excludes"),
        "repository_evidence_max_file_bytes": raw.get("coordination", {}).get("repository_evidence_max_file_bytes"),
        "mcp_roots_timeout_seconds": raw.get("coordination", {}).get("mcp_roots_timeout_seconds"),
        "git_scope_recheck_ttl_seconds": raw.get("coordination", {}).get(
            "git_scope_recheck_ttl_seconds"
        ),
        "heartbeat_timeout_seconds": raw.get("coordination", {}).get(
            "heartbeat_timeout_seconds"
        ),
        "presence_keepalive_enabled": raw.get("coordination", {}).get(
            "presence_keepalive_enabled"
        ),
        "presence_keepalive_interval_seconds": raw.get("coordination", {}).get(
            "presence_keepalive_interval_seconds"
        ),
        "session_token_ttl_seconds": raw.get("coordination", {}).get(
            "session_token_ttl_seconds"
        ),
        "default_lease_ttl_seconds": raw.get("coordination", {}).get(
            "default_lease_ttl_seconds"
        ),
        "max_lease_ttl_seconds": raw.get("coordination", {}).get(
            "max_lease_ttl_seconds"
        ),
        "sse_poll_interval_seconds": raw.get("coordination", {}).get(
            "sse_poll_interval_seconds"
        ),
        "presence_refresh_interval_seconds": raw.get("coordination", {}).get(
            "presence_refresh_interval_seconds"
        ),
        "max_sse_clients_per_project": raw.get("coordination", {}).get(
            "max_sse_clients_per_project"
        ),
        "sse_per_ip_limit": raw.get("coordination", {}).get("sse_per_ip_limit"),
        "audit_window_size": raw.get("coordination", {}).get("audit_window_size"),
        "token_touch_interval_seconds": raw.get("coordination", {}).get(
            "token_touch_interval_seconds"
        ),
        "token_touch_min_calls": raw.get("coordination", {}).get(
            "token_touch_min_calls"
        ),
        "message_max_body_length": raw.get("coordination", {}).get(
            "message_max_body_length"
        ),
        "task_text_max_length": raw.get("coordination", {}).get(
            "task_text_max_length"
        ),
        "list_input_max_count": raw.get("coordination", {}).get(
            "list_input_max_count"
        ),
        "test_entry_notes_max_length": raw.get("coordination", {}).get(
            "test_entry_notes_max_length"
        ),
        "project_document_max_bytes": raw.get("coordination", {}).get(
            "project_document_max_bytes"
        ),
        "snapshot_recent_limit": raw.get("coordination", {}).get(
            "snapshot_recent_limit"
        ),
        "snapshot_session_limit": raw.get("coordination", {}).get(
            "snapshot_session_limit"
        ),
        "snapshot_lease_limit": raw.get("coordination", {}).get(
            "snapshot_lease_limit"
        ),
        "lease_list_limit": raw.get("coordination", {}).get("lease_list_limit"),
        "export_event_limit": raw.get("coordination", {}).get("export_event_limit"),
        "idempotency_retention_days": raw.get("coordination", {}).get(
            "idempotency_retention_days"
        ),
        "retention_sweep_interval_seconds": raw.get("coordination", {}).get(
            "retention_sweep_interval_seconds"
        ),
        "mcp_message_limit": (
            raw.get("coordination", {}).get("mcp_message_limit")
            if raw.get("coordination", {}).get("mcp_message_limit") is not None
            else raw.get("coordination", {}).get("mcp_message_context_limit")
        ),
        "auto_backup_enabled": raw.get("backup", {}).get("auto_backup_enabled"),
        "auto_backup_interval_seconds": raw.get("backup", {}).get(
            "auto_backup_interval_seconds"
        ),
        "auto_backup_max_kept": raw.get("backup", {}).get("auto_backup_max_kept"),
        "project_doc_inject_max_chars": raw.get("documents", {}).get("inject_max_chars"),
        "agent_token_ttl_seconds": raw.get("security", {}).get(
            "agent_token_ttl_seconds"
        ),
        "max_agent_token_ttl_seconds": raw.get("security", {}).get(
            "max_agent_token_ttl_seconds"
        ),
        "min_agent_token_ttl_seconds": raw.get("security", {}).get(
            "min_agent_token_ttl_seconds"
        ),
        "mcp_http_auth_required": raw.get("security", {}).get(
            "mcp_http_auth_required"
        ),
        "management_auth_required": raw.get("security", {}).get(
            "management_auth_required"
        ),
        "management_token_env": raw.get("security", {}).get(
            "management_token_env"
        ),
        "management_session_ttl_seconds": raw.get("security", {}).get(
            "management_session_ttl_seconds"
        ),
        "management_cookie_name": raw.get("security", {}).get(
            "management_cookie_name"
        ),
        "management_login_max_failures": raw.get("security", {}).get(
            "management_login_max_failures"
        ),
        "management_login_window_seconds": raw.get("security", {}).get(
            "management_login_window_seconds"
        ),
        "management_login_lockout_seconds": raw.get("security", {}).get(
            "management_login_lockout_seconds"
        ),
        "product_name": raw.get("interface", {}).get("product_name"),
        "default_theme": raw.get("interface", {}).get("default_theme"),
        **{
            key: raw.get("remote", {}).get(file_key)
            for file_key, key in {
                "enabled": "remote_mcp_enabled", "host": "remote_mcp_host",
                "port": "remote_mcp_port", "public_base_url": "remote_mcp_public_base_url",
                "authorization_ttl_seconds": "remote_oauth_authorization_ttl_seconds",
                "access_ttl_seconds": "remote_oauth_access_ttl_seconds",
                "refresh_ttl_seconds": "remote_oauth_refresh_ttl_seconds",
                "max_clients": "remote_oauth_max_clients", "max_pending": "remote_oauth_max_pending",
            }.items()
        },
    }


def load_settings(
    config_path: str | Path | None = None,
    *,
    data_dir: str | Path | None = None,
) -> Settings:
    """Load validated settings with an explicit data directory taking precedence."""
    resolved_data_dir = default_data_dir(data_dir)
    explicit_config = config_path or os.getenv("AGENTCHATROOM_CONFIG")
    path = Path(
        explicit_config or resolved_data_dir / "config.toml"
    ).expanduser()
    file_values = {key: value for key, value in _merge_toml(path).items() if value is not None}

    def environment_bool(name: str, default: bool) -> bool:
        raw = os.getenv(name)
        if raw is None:
            return default
        normalized = raw.strip().lower()
        if normalized not in {"true", "false"}:
            raise ValueError(f"{name} must be true or false")
        return normalized == "true"

    values: dict[str, Any] = {
        "data_dir": resolved_data_dir,
        "config_path": path.resolve() if explicit_config else None,
        "config_schema_version": int(
            os.getenv(
                "AGENTCHATROOM_CONFIG_SCHEMA_VERSION",
                file_values.get("config_schema_version", 1),
            )
        ),
        "deployment_profile": os.getenv(
            "AGENTCHATROOM_DEPLOYMENT_PROFILE",
            file_values.get("deployment_profile", "local"),
        ).strip().lower(),
        "host": os.getenv("AGENTCHATROOM_HOST", file_values.get("host", "127.0.0.1")),
        "port": int(os.getenv("AGENTCHATROOM_PORT", file_values.get("port", 8765))),
        "mcp_http_enabled": environment_bool(
            "AGENTCHATROOM_MCP_HTTP_ENABLED",
            file_values.get("mcp_http_enabled", True),
        ),
        "mcp_local_port": int(
            os.getenv("AGENTCHATROOM_MCP_LOCAL_PORT", file_values.get("mcp_local_port", 0))
        ),
        "mcp_http_path": os.getenv(
            "AGENTCHATROOM_MCP_HTTP_PATH",
            file_values.get("mcp_http_path", "/mcp"),
        ),
        "mcp_http_stateless": environment_bool(
            "AGENTCHATROOM_MCP_HTTP_STATELESS",
            file_values.get("mcp_http_stateless", False),
        ),
        "mcp_http_json_response": environment_bool(
            "AGENTCHATROOM_MCP_HTTP_JSON_RESPONSE",
            file_values.get("mcp_http_json_response", True),
        ),
        "mcp_http_session_idle_timeout_seconds": float(
            os.getenv(
                "AGENTCHATROOM_MCP_HTTP_SESSION_IDLE_TIMEOUT_SECONDS",
                file_values.get("mcp_http_session_idle_timeout_seconds", 1800.0),
            )
        ),
        "mcp_http_session_adoption": environment_bool(
            "AGENTCHATROOM_MCP_HTTP_SESSION_ADOPTION",
            file_values.get("mcp_http_session_adoption", True),
        ),
        "mcp_http_tombstone_limit": int(
            os.getenv(
                "AGENTCHATROOM_MCP_HTTP_TOMBSTONE_LIMIT",
                file_values.get("mcp_http_tombstone_limit", 256),
            )
        ),
        "mcp_http_tombstone_ttl_seconds": float(
            os.getenv(
                "AGENTCHATROOM_MCP_HTTP_TOMBSTONE_TTL_SECONDS",
                file_values.get("mcp_http_tombstone_ttl_seconds", 86400.0),
            )
        ),
        "mcp_bridge_command": os.getenv(
            "AGENTCHATROOM_MCP_BRIDGE_COMMAND",
            file_values.get("mcp_bridge_command", "python"),
        ).strip(),
        "mcp_bridge_args": _resolve_bridge_args(
            os.getenv("AGENTCHATROOM_MCP_BRIDGE_ARGS"),
            file_values.get("mcp_bridge_args"),
        ),
        "external_base_url": os.getenv(
            "AGENTCHATROOM_EXTERNAL_BASE_URL",
            file_values.get("external_base_url", ""),
        ).rstrip("/"),
        "trusted_proxy_headers": environment_bool(
            "AGENTCHATROOM_TRUSTED_PROXY_HEADERS",
            file_values.get("trusted_proxy_headers", True),
        ),
        "trusted_proxy_ips": os.getenv(
            "AGENTCHATROOM_TRUSTED_PROXY_IPS",
            file_values.get("trusted_proxy_ips", "127.0.0.1"),
        ).strip(),
        "database_backend": os.getenv(
            "AGENTCHATROOM_DATABASE_BACKEND",
            file_values.get("database_backend", "sqlite"),
        ).strip().lower(),
        "database_url_env": os.getenv(
            "AGENTCHATROOM_DATABASE_URL_ENV",
            file_values.get("database_url_env", "AGENTCHATROOM_DATABASE_URL"),
        ).strip(),
        "database_pool_min_size": int(
            os.getenv(
                "AGENTCHATROOM_DATABASE_POOL_MIN_SIZE",
                file_values.get("database_pool_min_size", 1),
            )
        ),
        "database_pool_max_size": int(
            os.getenv(
                "AGENTCHATROOM_DATABASE_POOL_MAX_SIZE",
                file_values.get("database_pool_max_size", 10),
            )
        ),
        "database_connect_timeout_seconds": float(
            os.getenv(
                "AGENTCHATROOM_DATABASE_CONNECT_TIMEOUT_SECONDS",
                file_values.get("database_connect_timeout_seconds", 10.0),
            )
        ),
        "agent_token_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_AGENT_TOKEN_TTL_SECONDS",
                file_values.get("agent_token_ttl_seconds", 2592000),
            )
        ),
        "max_agent_token_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_MAX_AGENT_TOKEN_TTL_SECONDS",
                file_values.get("max_agent_token_ttl_seconds", 31536000),
            )
        ),
        "min_agent_token_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_MIN_AGENT_TOKEN_TTL_SECONDS",
                file_values.get("min_agent_token_ttl_seconds", 300),
            )
        ),
        "mcp_http_auth_required": environment_bool(
            "AGENTCHATROOM_MCP_HTTP_AUTH_REQUIRED",
            file_values.get("mcp_http_auth_required", True),
        ),
        "management_auth_required": environment_bool(
            "AGENTCHATROOM_MANAGEMENT_AUTH_REQUIRED",
            file_values.get("management_auth_required", False),
        ),
        "management_token_env": os.getenv(
            "AGENTCHATROOM_MANAGEMENT_TOKEN_ENV",
            file_values.get("management_token_env", "AGENTCHATROOM_ADMIN_TOKEN"),
        ),
        "management_session_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_MANAGEMENT_SESSION_TTL_SECONDS",
                file_values.get("management_session_ttl_seconds", 43200),
            )
        ),
        "management_cookie_name": os.getenv(
            "AGENTCHATROOM_MANAGEMENT_COOKIE_NAME",
            file_values.get("management_cookie_name", "agentchatroom_admin"),
        ),
        "management_login_max_failures": int(
            os.getenv(
                "AGENTCHATROOM_MANAGEMENT_LOGIN_MAX_FAILURES",
                file_values.get("management_login_max_failures", 5),
            )
        ),
        "management_login_window_seconds": float(
            os.getenv(
                "AGENTCHATROOM_MANAGEMENT_LOGIN_WINDOW_SECONDS",
                file_values.get("management_login_window_seconds", 60.0),
            )
        ),
        "management_login_lockout_seconds": float(
            os.getenv(
                "AGENTCHATROOM_MANAGEMENT_LOGIN_LOCKOUT_SECONDS",
                file_values.get("management_login_lockout_seconds", 60.0),
            )
        ),
        "heartbeat_timeout_seconds": int(
            os.getenv(
                "AGENTCHATROOM_HEARTBEAT_TIMEOUT_SECONDS",
                file_values.get("heartbeat_timeout_seconds", 45),
            )
        ),
        "presence_keepalive_enabled": environment_bool(
            "AGENTCHATROOM_PRESENCE_KEEPALIVE_ENABLED",
            file_values.get("presence_keepalive_enabled", True),
        ),
        "mcp_roots_timeout_seconds": float(os.getenv("AGENTCHATROOM_MCP_ROOTS_TIMEOUT_SECONDS", file_values.get("mcp_roots_timeout_seconds", 5.0))),
        "git_scope_recheck_ttl_seconds": float(
            os.getenv(
                "AGENTCHATROOM_GIT_SCOPE_RECHECK_TTL_SECONDS",
                file_values.get("git_scope_recheck_ttl_seconds", 30.0),
            )
        ),
        "presence_keepalive_interval_seconds": float(
            os.getenv(
                "AGENTCHATROOM_PRESENCE_KEEPALIVE_INTERVAL_SECONDS",
                file_values.get("presence_keepalive_interval_seconds", 15.0),
            )
        ),
        "session_token_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_SESSION_TOKEN_TTL_SECONDS",
                file_values.get("session_token_ttl_seconds", 43200),
            )
        ),
        "default_lease_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_DEFAULT_LEASE_TTL_SECONDS",
                file_values.get("default_lease_ttl_seconds", 1800),
            )
        ),
        "max_lease_ttl_seconds": int(
            os.getenv(
                "AGENTCHATROOM_MAX_LEASE_TTL_SECONDS",
                file_values.get("max_lease_ttl_seconds", 86400),
            )
        ),
        "sse_poll_interval_seconds": float(
            os.getenv(
                "AGENTCHATROOM_SSE_POLL_INTERVAL_SECONDS",
                file_values.get("sse_poll_interval_seconds", 0.5),
            )
        ),
        "presence_refresh_interval_seconds": float(
            os.getenv(
                "AGENTCHATROOM_PRESENCE_REFRESH_INTERVAL_SECONDS",
                file_values.get("presence_refresh_interval_seconds", 5.0),
            )
        ),
        "max_sse_clients_per_project": int(
            os.getenv(
                "AGENTCHATROOM_MAX_SSE_CLIENTS_PER_PROJECT",
                file_values.get("max_sse_clients_per_project", 64),
            )
        ),
        "sse_per_ip_limit": int(
            os.getenv(
                "AGENTCHATROOM_SSE_PER_IP_LIMIT",
                file_values.get("sse_per_ip_limit", 16),
            )
        ),
        "audit_window_size": int(
            os.getenv(
                "AGENTCHATROOM_AUDIT_WINDOW_SIZE",
                file_values.get("audit_window_size", 100),
            )
        ),
        "token_touch_interval_seconds": float(
            os.getenv(
                "AGENTCHATROOM_TOKEN_TOUCH_INTERVAL_SECONDS",
                file_values.get("token_touch_interval_seconds", 60.0),
            )
        ),
        "token_touch_min_calls": int(
            os.getenv(
                "AGENTCHATROOM_TOKEN_TOUCH_MIN_CALLS",
                file_values.get("token_touch_min_calls", 32),
            )
        ),
        "auto_backup_enabled": environment_bool(
            "AGENTCHATROOM_AUTO_BACKUP_ENABLED",
            file_values.get("auto_backup_enabled", False),
        ),
        "auto_backup_interval_seconds": int(
            os.getenv(
                "AGENTCHATROOM_AUTO_BACKUP_INTERVAL_SECONDS",
                file_values.get("auto_backup_interval_seconds", 3600),
            )
        ),
        "auto_backup_max_kept": int(
            os.getenv(
                "AGENTCHATROOM_AUTO_BACKUP_MAX_KEPT",
                file_values.get("auto_backup_max_kept", 10),
            )
        ),
        "project_doc_inject_max_chars": int(
            os.getenv(
                "AGENTCHATROOM_PROJECT_DOC_INJECT_MAX_CHARS",
                file_values.get("project_doc_inject_max_chars", 12000),
            )
        ),
        "knowledge_kinds": normalize_knowledge_kinds(
            os.getenv("AGENTCHATROOM_KNOWLEDGE_KINDS")
            if os.getenv("AGENTCHATROOM_KNOWLEDGE_KINDS") is not None
            else file_values.get("knowledge_kinds")
        ),
        "knowledge_require_verified_task": environment_bool(
            "AGENTCHATROOM_KNOWLEDGE_REQUIRE_VERIFIED_TASK",
            file_values.get("knowledge_require_verified_task", True),
        ),
        "product_name": os.getenv(
            "AGENTCHATROOM_PRODUCT_NAME", file_values.get("product_name", "AgentChatRoom")
        ),
        "default_theme": os.getenv(
            "AGENTCHATROOM_DEFAULT_THEME", file_values.get("default_theme", "system")
        ),
        "mcp_message_limit": int(
            os.getenv(
                "AGENTCHATROOM_MCP_MESSAGE_LIMIT",
                os.getenv(
                    "AGENTCHATROOM_MCP_MESSAGE_CONTEXT_LIMIT",
                    file_values.get("mcp_message_limit", 5),
                ),
            )
        ),
        "message_max_body_length": int(
            os.getenv(
                "AGENTCHATROOM_MESSAGE_MAX_BODY_LENGTH",
                file_values.get("message_max_body_length", 65536),
            )
        ),
        "task_text_max_length": int(
            os.getenv(
                "AGENTCHATROOM_TASK_TEXT_MAX_LENGTH",
                file_values.get("task_text_max_length", 32768),
            )
        ),
        "list_input_max_count": int(
            os.getenv(
                "AGENTCHATROOM_LIST_INPUT_MAX_COUNT",
                file_values.get("list_input_max_count", 100),
            )
        ),
        "test_entry_notes_max_length": int(
            os.getenv(
                "AGENTCHATROOM_TEST_ENTRY_NOTES_MAX_LENGTH",
                file_values.get("test_entry_notes_max_length", 4000),
            )
        ),
        "project_document_max_bytes": int(
            os.getenv(
                "AGENTCHATROOM_PROJECT_DOCUMENT_MAX_BYTES",
                file_values.get("project_document_max_bytes", 262144),
            )
        ),
        "snapshot_recent_limit": int(
            os.getenv(
                "AGENTCHATROOM_SNAPSHOT_RECENT_LIMIT",
                file_values.get("snapshot_recent_limit", 200),
            )
        ),
        "snapshot_session_limit": int(
            os.getenv(
                "AGENTCHATROOM_SNAPSHOT_SESSION_LIMIT",
                file_values.get("snapshot_session_limit", 200),
            )
        ),
        "snapshot_lease_limit": int(
            os.getenv(
                "AGENTCHATROOM_SNAPSHOT_LEASE_LIMIT",
                file_values.get("snapshot_lease_limit", 200),
            )
        ),
        "lease_list_limit": int(
            os.getenv(
                "AGENTCHATROOM_LEASE_LIST_LIMIT",
                file_values.get("lease_list_limit", 500),
            )
        ),
        "export_event_limit": int(
            os.getenv(
                "AGENTCHATROOM_EXPORT_EVENT_LIMIT",
                file_values.get("export_event_limit", 5000),
            )
        ),
        "idempotency_retention_days": int(
            os.getenv(
                "AGENTCHATROOM_IDEMPOTENCY_RETENTION_DAYS",
                file_values.get("idempotency_retention_days", 30),
            )
        ),
        "retention_sweep_interval_seconds": float(
            os.getenv(
                "AGENTCHATROOM_RETENTION_SWEEP_INTERVAL_SECONDS",
                file_values.get("retention_sweep_interval_seconds", 3600.0),
            )
        ),
    }
    for key, default in (
        ("repository_scan_max_depth", 3),
        ("repository_scan_max_directories", 256),
        ("repository_evidence_max_file_bytes", 8388608),
    ):
        values[key] = int(os.getenv(f"AGENTCHATROOM_{key.upper()}", file_values.get(key, default)))
        if values[key] <= 0:
            raise ValueError(f"{key} must be positive")
    values["repository_scan_timeout_seconds"] = float(os.getenv(
        "AGENTCHATROOM_REPOSITORY_SCAN_TIMEOUT_SECONDS",
        file_values.get("repository_scan_timeout_seconds", 5.0),
    ))
    if not 0 < values["repository_scan_timeout_seconds"] <= 60:
        raise ValueError("repository_scan_timeout_seconds must be between 0 and 60")
    excludes = os.getenv("AGENTCHATROOM_REPOSITORY_SCAN_EXCLUDES")
    excludes = excludes.split(",") if excludes is not None else file_values.get(
        "repository_scan_excludes", [".git", ".agentchatroom", ".venv", "node_modules", "build", "dist"]
    )
    if not isinstance(excludes, list) or any(
        not isinstance(value, str) or not value.strip() or "/" in value or "\\" in value
        for value in excludes
    ):
        raise ValueError("repository_scan_excludes must contain directory names")
    values["repository_scan_excludes"] = tuple(value.strip() for value in excludes)
    if values["message_max_body_length"] <= 0:
        raise ValueError("message_max_body_length must be positive")
    if values["task_text_max_length"] <= 0:
        raise ValueError("task_text_max_length must be positive")
    if values["list_input_max_count"] <= 0:
        raise ValueError("list_input_max_count must be positive")
    if values["test_entry_notes_max_length"] <= 0:
        raise ValueError("test_entry_notes_max_length must be positive")
    if values["project_document_max_bytes"] <= 0:
        raise ValueError("project_document_max_bytes must be positive")
    if values["snapshot_recent_limit"] <= 0:
        raise ValueError("snapshot_recent_limit must be positive")
    for bounded_lease_read in (
        "snapshot_session_limit",
        "snapshot_lease_limit",
        "lease_list_limit",
        "export_event_limit",
    ):
        if values[bounded_lease_read] <= 0:
            raise ValueError(f"{bounded_lease_read} must be positive")
    if values["idempotency_retention_days"] < 0:
        raise ValueError("idempotency_retention_days must be >= 0")
    if values["retention_sweep_interval_seconds"] < 1:
        raise ValueError("retention sweep interval must be at least 1 second")
    if not 1 <= values["port"] <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if not 0 <= values["mcp_local_port"] <= 65535:
        raise ValueError("MCP local port must be between 0 and 65535")
    if values["mcp_local_port"] and values["mcp_local_port"] == values["port"]:
        raise ValueError("MCP local port must differ from the main server port")
    if not str(values["host"]).strip():
        raise ValueError("host must not be empty")
    if (
        not str(values["mcp_http_path"]).startswith("/")
        or str(values["mcp_http_path"]) == "/"
        or str(values["mcp_http_path"]).endswith("/")
    ):
        raise ValueError("MCP HTTP path must start with / and have no trailing /")
    if not str(values["mcp_bridge_command"]).strip():
        raise ValueError("MCP Bridge command must not be empty")
    if not isinstance(values["mcp_bridge_args"], list) or not all(
        isinstance(item, str) for item in values["mcp_bridge_args"]
    ):
        raise ValueError("MCP Bridge args must be a list of strings")
    if not values["mcp_bridge_args"]:
        raise ValueError(
            "MCP Bridge args must not be empty: the Bridge is launched as "
            "<command> <args...>, and an empty vector cannot reach the module"
        )
    if values["mcp_http_session_idle_timeout_seconds"] <= 0:
        raise ValueError("MCP HTTP session idle timeout must be positive")
    if values["mcp_http_tombstone_limit"] <= 0:
        raise ValueError("MCP HTTP tombstone limit must be positive")
    if values["mcp_http_tombstone_ttl_seconds"] <= 0:
        raise ValueError("MCP HTTP tombstone TTL must be positive")
    external_base_url = str(values["external_base_url"])
    if external_base_url and not external_base_url.startswith(("http://", "https://")):
        raise ValueError("external base URL must start with http:// or https://")
    parsed_external_url = urlparse(external_base_url) if external_base_url else None
    if external_base_url and (
        parsed_external_url is None
        or not parsed_external_url.netloc
        or not parsed_external_url.hostname
    ):
        raise ValueError("external base URL must include a valid host")
    if values["trusted_proxy_headers"] and not str(values["trusted_proxy_ips"]).strip():
        raise ValueError(
            "trusted proxy IP list must not be empty when proxy headers are enabled"
        )
    if values["database_backend"] not in {"sqlite", "postgresql"}:
        raise ValueError("database backend must be sqlite or postgresql")
    if not values["database_url_env"]:
        raise ValueError("database URL environment variable name must not be empty")
    if values["database_pool_min_size"] < 1:
        raise ValueError("database pool minimum size must be at least 1")
    if values["database_pool_max_size"] < values["database_pool_min_size"]:
        raise ValueError("database pool maximum size must not be less than minimum size")
    if values["database_connect_timeout_seconds"] <= 0:
        raise ValueError("database connect timeout must be positive")
    if values["config_schema_version"] != 1:
        raise ValueError("unsupported config schema version")
    if values["deployment_profile"] not in {"local", "lan", "server"}:
        raise ValueError("deployment profile must be local, lan, or server")
    if values["heartbeat_timeout_seconds"] < 5:
        raise ValueError("heartbeat timeout must be at least 5 seconds")
    if not 0 < values["mcp_roots_timeout_seconds"] <= 60:
        raise ValueError("mcp roots timeout must be between 0 and 60 seconds")
    if not 0 < values["git_scope_recheck_ttl_seconds"] <= 3600:
        raise ValueError(
            "git scope recheck ttl must be between 0 and 3600 seconds"
        )
    if values["presence_keepalive_interval_seconds"] <= 0:
        raise ValueError("presence keepalive interval must be positive")
    if (
        values["presence_keepalive_enabled"]
        and values["presence_keepalive_interval_seconds"]
        >= values["heartbeat_timeout_seconds"]
    ):
        raise ValueError(
            "presence keepalive interval must be less than heartbeat timeout"
        )
    if values["session_token_ttl_seconds"] < values["heartbeat_timeout_seconds"]:
        raise ValueError("session token TTL must not be less than heartbeat timeout")
    if values["min_agent_token_ttl_seconds"] < 1:
        raise ValueError("minimum Agent token TTL must be at least 1 second")
    if values["agent_token_ttl_seconds"] < values["min_agent_token_ttl_seconds"]:
        raise ValueError(
            "Agent token TTL must not be less than min_agent_token_ttl_seconds"
        )
    if values["max_agent_token_ttl_seconds"] < values["agent_token_ttl_seconds"]:
        raise ValueError("max Agent token TTL must not be less than the default")
    if values["management_session_ttl_seconds"] < 300:
        raise ValueError("management session TTL must be at least 300 seconds")
    if not str(values["management_token_env"]).strip():
        raise ValueError("management token environment variable name must not be empty")
    if not str(values["management_cookie_name"]).strip():
        raise ValueError("management cookie name must not be empty")
    if values["management_login_max_failures"] < 1:
        raise ValueError("management login max failures must be at least 1")
    if values["management_login_window_seconds"] <= 0:
        raise ValueError("management login window must be positive")
    if values["management_login_lockout_seconds"] <= 0:
        raise ValueError("management login lockout must be positive")
    if values["host"] not in {"127.0.0.1", "localhost", "::1"} and not values[
        "management_auth_required"
    ]:
        raise ValueError("non-loopback server binding requires management authentication")
    if values["deployment_profile"] in {"lan", "server"}:
        if not values["management_auth_required"]:
            raise ValueError(
                f"{values['deployment_profile']} deployment profile requires management authentication"
            )
        if not values["mcp_http_auth_required"]:
            raise ValueError(
                f"{values['deployment_profile']} deployment profile requires MCP authentication"
            )
        if not external_base_url:
            raise ValueError(
                f"{values['deployment_profile']} deployment profile requires an external base URL"
            )
        if parsed_external_url and parsed_external_url.hostname.lower() in {
            "127.0.0.1",
            "localhost",
            "::1",
            "0.0.0.0",
            "::",
        }:
            raise ValueError(
                f"{values['deployment_profile']} deployment profile cannot use a loopback or wildcard external base URL"
            )
    if values["deployment_profile"] == "server":
        if values["database_backend"] != "postgresql":
            raise ValueError("server deployment profile requires PostgreSQL")
        if not external_base_url.startswith("https://"):
            raise ValueError(
                "server deployment profile requires an https external base URL"
            )
    if values["default_lease_ttl_seconds"] < 1:
        raise ValueError("default lease TTL must be positive")
    if values["max_lease_ttl_seconds"] < values["default_lease_ttl_seconds"]:
        raise ValueError("max lease TTL must not be less than default lease TTL")
    if values["sse_poll_interval_seconds"] <= 0:
        raise ValueError("SSE poll interval must be positive")
    if not 0.25 <= values["presence_refresh_interval_seconds"] <= 10:
        raise ValueError("presence refresh interval must be between 0.25 and 10 seconds")
    if values["max_sse_clients_per_project"] < 1:
        raise ValueError("max SSE clients per project must be at least 1")
    if values["sse_per_ip_limit"] < 1:
        raise ValueError("SSE per-IP limit must be at least 1")
    if values["audit_window_size"] < 1:
        raise ValueError("audit window size must be at least 1")
    if values["auto_backup_interval_seconds"] < 60:
        raise ValueError("auto backup interval must be at least 60 seconds")
    if values["auto_backup_max_kept"] < 1:
        raise ValueError("auto backup max kept must be at least 1")
    if values["project_doc_inject_max_chars"] < 200:
        raise ValueError("project doc inject max chars must be at least 200")
    if values["token_touch_interval_seconds"] < 1:
        raise ValueError("token touch interval must be at least 1 second")
    if values["token_touch_min_calls"] < 1:
        raise ValueError("token touch minimum call count must be at least 1")
    if not str(values["product_name"]).strip():
        raise ValueError("product name must not be empty")
    if values["default_theme"] not in {"system", "light", "dark"}:
        raise ValueError("default theme must be system, light, or dark")
    if not 1 <= values["mcp_message_limit"] <= 10:
        raise ValueError("mcp_message_limit must be between 1 and 10")
    remote_fields = {
        "enabled": ("remote_mcp_enabled", bool, False),
        "host": ("remote_mcp_host", str, "127.0.0.1"),
        "port": ("remote_mcp_port", int, 8766),
        "public_base_url": ("remote_mcp_public_base_url", str, ""),
        "authorization_ttl_seconds": ("remote_oauth_authorization_ttl_seconds", int, 600),
        "access_ttl_seconds": ("remote_oauth_access_ttl_seconds", int, 3600),
        "refresh_ttl_seconds": ("remote_oauth_refresh_ttl_seconds", int, 2592000),
        "max_clients": ("remote_oauth_max_clients", int, 100),
        "max_pending": ("remote_oauth_max_pending", int, 100),
    }
    for file_key, (key, kind, default) in remote_fields.items():
        env_key = f"AGENTCHATROOM_{key.upper()}"
        file_value = file_values.get(key, default)
        values[key] = (
            environment_bool(env_key, file_value)
            if kind is bool else kind(os.getenv(env_key, file_value))
        )
    settings = Settings(**values)
    validate_remote_settings(settings)
    return settings


def validate_remote_settings(settings: Settings) -> None:
    try:
        loopback = ipaddress.ip_address(settings.remote_mcp_host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError("remote.host must be a loopback IP; publish through an HTTPS proxy")
    if not 1 <= settings.remote_mcp_port <= 65535:
        raise ValueError("remote.port must be between 1 and 65535")
    if settings.remote_mcp_enabled and settings.remote_mcp_port in (
        settings.port, settings.mcp_local_port
    ):
        raise ValueError("remote.port must differ from the management and local MCP ports")
    for key in (
        "remote_oauth_authorization_ttl_seconds", "remote_oauth_access_ttl_seconds",
        "remote_oauth_refresh_ttl_seconds", "remote_oauth_max_clients", "remote_oauth_max_pending",
    ):
        if getattr(settings, key) <= 0:
            raise ValueError(f"{key} must be positive")
    url = urlparse(settings.remote_mcp_public_base_url)
    if settings.remote_mcp_public_base_url and (
        url.scheme != "https" or not url.hostname or url.username or url.password
        or url.path not in ("", "/") or url.query or url.fragment
    ):
        raise ValueError("remote.public_base_url must be an HTTPS origin without credentials or a path")
    if settings.remote_mcp_enabled and not settings.remote_mcp_public_base_url:
        raise ValueError("remote.public_base_url is required when remote.enabled=true")


_THREAD_CONFIG_LOCKS: dict[str, threading.Lock] = {}
_THREAD_CONFIG_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path: Path) -> threading.Lock:
    key = str(Path(path).resolve(strict=False))
    with _THREAD_CONFIG_LOCKS_GUARD:
        return _THREAD_CONFIG_LOCKS.setdefault(key, threading.Lock())


def atomic_write_text(path: Path, text: str) -> None:
    """Replace a file in one step so an interrupt cannot leave half of it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def rewrite_config_text(path: Path, build: Callable[[str], str]) -> str:
    """Read-modify-write a configuration file without a torn or lost update.

    ``build`` receives the current text and returns the replacement, which is
    parsed back before it may replace the real file: a generator bug or a
    hand-corrupted config can then never persist a file the service cannot
    start from.
    """
    path = Path(path)
    with _thread_lock_for(path), exclusive_file_lock(path):
        current = path.read_text(encoding="utf-8") if path.is_file() else ""
        updated = build(current)
        try:
            tomllib.loads(updated)
        except tomllib.TOMLDecodeError as error:
            raise DomainError(
                "config_file_unparsable",
                "Refusing to save a configuration file that cannot be read back",
                status_code=409,
                details={
                    "required_action": "fix_the_config_generator_or_restore_a_backup",
                    "config_path": str(path),
                    "toml_error": str(error),
                },
            ) from error
        atomic_write_text(path, updated)
    return updated
