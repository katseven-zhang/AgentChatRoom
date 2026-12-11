from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import unquote, urlparse

from .errors import DomainError
from .project_registration import (
    PROJECT_REGISTRATION_RELATIVE_PATH,
    checkout_scope,
    load_checkout_registration,
    register_checkout_project,
    resolve_checkout_project_key,
    stored_project_scope,
    write_project_coordination_instructions,
)
from .services import AgentChatRoomService


BOOTSTRAP_SCHEMA_VERSION = 1
SOFTWARE_KEY_ENV = "AGENTCHATROOM_SOFTWARE_KEY"
SOFTWARE_NAME_ENV = "AGENTCHATROOM_SOFTWARE_NAME"
SOFTWARE_CLIENT_ENV = "AGENTCHATROOM_SOFTWARE_CLIENT"
PROJECT_PATH_ENV = "AGENTCHATROOM_PROJECT_PATH"

BOOTSTRAP_STATES = (
    "ready",
    "identity_not_configured",
    "mcp_restart_required",
    "project_not_registered",
    "registration_invalid",
    "ambiguous_workspace",
    "project_workspace_mismatch",
    "identity_mismatch",
    "credential_conflict",
    "room_unavailable",
    "session_expired",
)

REQUIRED_ACTIONS = {
    "identity_not_configured": "open_local_mcp_config_assistant",
    "mcp_restart_required": "restart_mcp_client_session",
    "project_not_registered": "create_or_open_project_in_web",
    "registration_invalid": "recreate_checkout_registration_via_web",
    "ambiguous_workspace": "open_one_workspace_folder",
    "project_workspace_mismatch": "open_matching_workspace_or_select_matching_project",
    "identity_mismatch": "restore_linked_software_identity_or_issue_unlinked_token",
    "credential_conflict": "use_the_member_this_credential_is_linked_to_or_issue_a_new_credential",
    "room_unavailable": "restore_or_wait_for_room",
    "session_expired": "call_room_bootstrap",
}

_IDENTITY_ERROR_CODES = {"software_identity_mismatch"}
_CREDENTIAL_ERROR_CODES = {"credential_already_linked"}


@dataclass(frozen=True, slots=True)
class RuntimeBinding:
    project_id: str
    session_id: str
    token: str
    cursor: int
    software_key: str
    agent_key: str
    conversation_synced: bool
    # Kept so an existing runtime can restore its Session without a new join.
    role: str = ""
    model: str = "unknown"
    local_http: bool = False


@dataclass(frozen=True, slots=True)
class BootstrapOutcome:
    public: dict[str, Any]
    binding: RuntimeBinding | None = None


def configured_software_identity() -> tuple[str, str, str] | None:
    software_key = os.getenv(SOFTWARE_KEY_ENV, "").strip()
    software_name = os.getenv(SOFTWARE_NAME_ENV, "").strip()
    client = os.getenv(SOFTWARE_CLIENT_ENV, "").strip()
    values = (software_key, software_name, client)
    if not all(values) or any(value.startswith("<") for value in values):
        return None
    return software_key, software_name, client


def bootstrap_status_payload(
    status: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status not in BOOTSTRAP_STATES:
        raise ValueError(f"Unsupported bootstrap status: {status}")
    payload = {
        "schema_version": BOOTSTRAP_SCHEMA_VERSION,
        "status": status,
        "conversation_synced": False,
        "connection": {
            "software_configured": status not in {"identity_not_configured"},
            "process_connected": status not in {
                "identity_not_configured",
                "mcp_restart_required",
            },
            "room_session": "absent",
            "conversation_synced": False,
        },
    }
    if status != "ready":
        payload["required_action"] = REQUIRED_ACTIONS[status]
    if details:
        payload["details"] = redact_runtime_value(details)
    return payload


def workspace_path_from_file_uri(uri: str) -> Path | None:
    raw = str(uri or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme and scheme != "file":
        return None
    path = unquote(parsed.path or "")
    netloc = unquote(parsed.netloc or "")
    if netloc and netloc.lower() not in {"", "localhost", "127.0.0.1"}:
        if os.name != "nt":
            return None
        path = f"//{netloc}{path}"
    if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    if not path:
        return None
    try:
        return Path(path).expanduser().resolve()
    except OSError:
        return None


def find_registered_checkout(start: str | Path) -> Path | None:
    current = Path(start).expanduser().resolve()
    if current.is_file():
        current = current.parent
    if not current.exists():
        return None
    for candidate in (current, *current.parents):
        if (candidate / PROJECT_REGISTRATION_RELATIVE_PATH).is_file():
            return candidate
    return None


def normalized_workspace_key(value: str | Path) -> str:
    """One comparable key for a path that may not exist on this host.

    Separators and case are folded. The value is not resolved, so a Windows
    client path is not joined onto a POSIX server's working directory.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower().startswith("file:"):
        parsed = urlparse(text)
        if (parsed.scheme or "").lower() == "file":
            path = unquote(parsed.path or "")
            if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
                path = path[1:]
            text = path or text
    text = text.replace("\\", "/").rstrip("/")
    return text.casefold()


def _visible_directory(value: str | Path) -> Path | None:
    try:
        candidate = Path(value).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _domain_bootstrap_failure(error: DomainError) -> BootstrapOutcome:
    """Keep identity and credential failures out of the room-unavailable bucket."""
    if error.code in _IDENTITY_ERROR_CODES:
        status = "identity_mismatch"
    elif error.code in _CREDENTIAL_ERROR_CODES:
        status = "credential_conflict"
    elif error.code in {"session_token_expired", "session_closed", "invalid_session_token"}:
        status = "session_expired"
    else:
        status = "room_unavailable"
    details = {
        "code": error.code,
        "message": error.message,
        "status_code": error.status_code,
    }
    for key, value in (error.details or {}).items():
        details.setdefault(key, value)
    return BootstrapOutcome(bootstrap_status_payload(status, details=details))


def _with_extra_notices(
    outcome: BootstrapOutcome, extra: list[dict[str, Any]]
) -> BootstrapOutcome:
    if not extra:
        return outcome
    public = dict(outcome.public)
    public["notices"] = [*(public.get("notices") or []), *extra]
    return BootstrapOutcome(public, outcome.binding)


def match_registered_projects(
    service: AgentChatRoomService,
    roots: Iterable[str | Path],
) -> list[tuple[dict[str, Any], Path]]:
    """Match client workspace roots to projects already stored in the database.

    Path existence on this host is not required. Matching order per root:
    stored ``root_path``, registered workspace ``local_path``, then git
    remote + logical_path scope when the path exists locally.
    """
    projects = service.list_projects()
    if not projects:
        return []
    indexed: list[tuple[dict[str, Any], set[str]]] = []
    for project in projects:
        keys = {normalized_workspace_key(project.get("root_path", ""))}
        try:
            for workspace in service.list_workspaces(str(project["id"])):
                keys.add(normalized_workspace_key(workspace.get("local_path", "")))
        except DomainError:
            pass
        indexed.append((project, {key for key in keys if key}))

    matched: list[tuple[dict[str, Any], Path]] = []
    seen_ids: set[str] = set()
    for root in roots:
        raw = str(root or "").strip()
        if not raw:
            continue
        visible = _visible_directory(raw)
        client_key = normalized_workspace_key(raw)
        found: list[dict[str, Any]] = []
        for project, keys in indexed:
            same_scope = False
            if visible is not None:
                try:
                    same_scope = stored_project_scope(project) == checkout_scope(visible)
                except (DomainError, OSError):
                    same_scope = False
                if not same_scope and client_key not in keys:
                    same_scope = service.matches_contained_project_worktree(project, visible)
            if same_scope or (client_key and client_key in keys):
                found.append(project)
        for project in found:
            # Keep every matching project: the caller must reject ambiguity,
            # rather than selecting by database iteration order. A root this
            # server cannot see stays the database row's path; it is not
            # resolved against the server working directory.
            if str(project["id"]) not in seen_ids:
                seen_ids.add(str(project["id"]))
                if visible is not None:
                    checkout = visible
                else:
                    checkout = Path(str(project.get("root_path") or raw))
                matched.append((project, checkout))
    return matched


def discover_workspace_candidates(
    *,
    workspace_roots: Iterable[str | Path] | None = None,
    cwd: str | Path | None = None,
) -> list[Path]:
    ordered: list[Path] = []
    seen: set[str] = set()

    def add(path: Path | None) -> None:
        if path is None:
            return
        key = os.path.normcase(str(path.resolve()))
        if key in seen:
            return
        seen.add(key)
        ordered.append(path.resolve())

    roots = list(workspace_roots or ())
    for root in roots:
        add(find_registered_checkout(root))
    if not roots and cwd is not None and str(cwd).strip():
        add(find_registered_checkout(cwd))
    return ordered


def resolve_configured_checkout(
    explicit_project_path: str | Path | None,
) -> Path | None:
    """Resolve the configured project path as a registered checkout fallback."""
    if explicit_project_path and str(explicit_project_path).strip():
        return find_registered_checkout(explicit_project_path)
    return None


def redact_runtime_value(value: Any, *, key: str = "") -> Any:
    # The redaction policy lives in agentchatroom.redaction so that every
    # surface — API log filter, GUI tail, task history, runtime binding dumps
    # and the request-field guard — shares one key set, one marker and one
    # walker. This used to be a near-copy of the task_history variant.
    from .redaction import redact_value

    return redact_value(value, key=key)


def contains_secret(value: Any, secret: str) -> bool:
    if not secret:
        return False
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    return secret in encoded


def compact_room_snapshot(snapshot: Mapping[str, Any], *, cursor: int) -> dict[str, Any]:
    project = snapshot.get("project") or {}
    identities = snapshot.get("agent_identities") or []
    tasks = snapshot.get("tasks") or []
    return redact_runtime_value(
        {
            "project": {
                "id": project.get("id"),
                "name": project.get("name"),
                "root_path": project.get("root_path"),
            },
            "cursor": cursor,
            "connected_agent_count": sum(
                1
                for identity in identities
                if identity.get("connection_status") == "connected"
            ),
            "agent_count": len(identities),
            "documents": [
                {
                    "doc_key": doc.get("doc_key"),
                    "kind": doc.get("kind"),
                    "title": doc.get("title"),
                    "version": doc.get("version"),
                    "size": doc.get("size"),
                    "archived_at": doc.get("archived_at"),
                }
                for doc in (snapshot.get("documents") or [])
            ],
            "open_task_count": sum(
                1
                for task in tasks
                if task.get("execution_status") not in {"completed", "cancelled"}
                or (
                    task.get("execution_status") == "completed"
                    and task.get("integration_status") != "done"
                )
            ),
        }
    )


def _configured_path_ignored_notice(
    workspace_candidates: list[Path],
    configured_checkout: Path | None,
    selected_checkout: Path,
    project: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Notice when the configured path points to a different registered Project.

    Workspace roots/cwd always win; the configured path is only a fallback. A
    conflicting pin must never be followed silently, so the ready payload
    reports the ignored pin with a single recovery action.
    """
    if not workspace_candidates or configured_checkout is None:
        return None
    if os.path.normcase(str(configured_checkout)) == os.path.normcase(
        str(selected_checkout)
    ):
        return None
    try:
        configured_key, present = resolve_checkout_project_key(configured_checkout)
    except DomainError:
        return None
    if not present or not configured_key:
        return None
    if configured_key == str(project.get("project_key", "")):
        return None
    return {
        "code": "configured_project_path_ignored",
        "message": (
            "AGENTCHATROOM_PROJECT_PATH registers a different Project; "
            "workspace roots/cwd took precedence"
        ),
        "configured_project_key": configured_key,
        "required_action": "align_or_remove_agentchatroom_project_path_env",
    }


def _ready_outcome(
    *,
    project: Mapping[str, Any],
    session_id: str,
    token: str,
    role: str | None,
    model: str | None,
    software_key: str,
    software_name: str,
    client: str,
    agent_key: str,
    synced: Mapping[str, Any],
    cursor: int,
    notices: list[dict[str, Any]],
    room_session: str,
    process_connected: bool = True,
    local_http: bool = False,
) -> BootstrapOutcome:
    """Build the ready payload plus the in-memory binding for one Session.

    ``room_session`` distinguishes creating a new Room Session from restoring
    the Session this runtime already held (``created`` / ``restored``); callers
    must not treat bootstrap itself as proof that task ownership was recovered.
    """
    public = bootstrap_status_payload("ready")
    if notices:
        public["notices"] = notices
    public["conversation_synced"] = True
    public["connection"] = {
        "software_configured": True,
        "process_connected": process_connected,
        "room_session": room_session,
        "conversation_synced": True,
    }
    snapshot = compact_room_snapshot(synced.get("snapshot") or {}, cursor=cursor)
    public["project"] = snapshot["project"]
    public["session"] = {"id": session_id, "role": role, "model": model}
    public["identity"] = {
        "name": software_name,
        "software_key": software_key,
        "client": client,
    }
    public["cursor"] = cursor
    public["snapshot"] = snapshot
    public["unread_count"] = synced.get("unread_count")
    public["messages"] = synced.get("messages", [])
    public["events"] = synced.get("events", [])
    public = redact_runtime_value(public)
    if contains_secret(public, token):
        raise DomainError(
            "runtime_secret_leaked",
            "Bootstrap result must not include a live Session Token",
            status_code=500,
        )
    return BootstrapOutcome(
        public,
        RuntimeBinding(
            project_id=str(project["id"]),
            session_id=session_id,
            token=token,
            cursor=cursor,
            software_key=software_key,
            agent_key=agent_key,
            conversation_synced=True,
            role=role or "",
            model=model or "unknown",
            local_http=local_http,
        ),
    )


def restore_runtime_binding(
    service: AgentChatRoomService,
    binding: RuntimeBinding,
    *,
    project: Mapping[str, Any],
    software_key: str,
    software_name: str,
    client: str,
    process_connected: bool = True,
) -> BootstrapOutcome | None:
    """Reuse the Session this runtime already holds instead of creating a new one.

    A new Agent conversation (or a cleared model context) in the same live
    runtime must not abandon its Room Session: the abandoned Session keeps its
    task ownership and stays connected, so the new Session could neither release
    nor reclaim that work. Restore only when the binding belongs to the same
    Project and software identity and the Session credential still authenticates;
    otherwise return ``None`` so the caller creates a new Session.
    """
    if binding.project_id != str(project["id"]):
        return None
    if binding.software_key and software_key and binding.software_key != software_key:
        return None
    try:
        synced = service.room_sync(
            str(project["id"]),
            session_id=binding.session_id,
            token=binding.token,
            after=0,
            mcp_context=True,
            initial_inject=True,
        )
    except DomainError:
        return None
    cursor = int(synced.get("cursor") or binding.cursor or 0)
    return _ready_outcome(
        project=project,
        session_id=binding.session_id,
        token=binding.token,
        role=binding.role,
        model=binding.model,
        software_key=software_key,
        software_name=software_name,
        client=client,
        agent_key=binding.agent_key,
        synced=synced,
        cursor=cursor,
        notices=[
            {
                "code": "runtime_session_restored",
                "message": (
                    "This runtime already held a live Room Session for this "
                    "Project; the existing Session was restored instead of "
                    "creating a new one. Task ownership is unchanged."
                ),
            }
        ],
        room_session="restored",
        process_connected=process_connected,
        local_http=binding.local_http,
    )


def bootstrap_local_room(
    service: AgentChatRoomService,
    *,
    software_key: str,
    software_name: str,
    client: str,
    model: str = "unknown",
    role: str = "executor",
    workspace_roots: Iterable[str | Path] | None = None,
    cwd: str | Path | None = None,
    explicit_project_path: str | Path | None = None,
    loaded_identity: tuple[str, str, str] | None = None,
    authorize_project: Callable[[str], Any] | None = None,
    database_first: bool = False,
    selected_project_id: str | None = None,
    credential_id: str | None = None,
    restore_binding: RuntimeBinding | None = None,
    process_connected: bool = True,
    local_http: bool = False,
) -> BootstrapOutcome:
    current_identity = (software_key, software_name, client)
    if loaded_identity is not None and loaded_identity != current_identity:
        return BootstrapOutcome(bootstrap_status_payload("mcp_restart_required"))

    roots = list(workspace_roots or ())
    used_selected_project_root = False
    if selected_project_id:
        try:
            project = service.get_project(selected_project_id)
        except DomainError as error:
            return _domain_bootstrap_failure(error)
        workspace_candidates: list[Path] = []
        db_matches = match_registered_projects(service, roots) if roots else []
        if roots:
            if len(roots) > 1 and any(
                not match_registered_projects(service, [root]) for root in roots
            ):
                return BootstrapOutcome(
                    bootstrap_status_payload("ambiguous_workspace")
                )
            if len(db_matches) != 1:
                return BootstrapOutcome(
                    bootstrap_status_payload(
                        "project_workspace_mismatch",
                        details={
                            "selected_project": str(project.get("name") or ""),
                            "matched_project_count": len(db_matches),
                        },
                    )
                )
            matched_project, checkout = db_matches[0]
            if str(matched_project["id"]) != str(project["id"]):
                return BootstrapOutcome(
                    bootstrap_status_payload(
                        "project_workspace_mismatch",
                        details={
                            "selected_project": str(project.get("name") or ""),
                            "workspace_matches_selected_project": False,
                        },
                    )
                )
            workspace_candidates = [checkout]
        else:
            stored_root_value = str(project.get("root_path") or "").strip()
            if not stored_root_value:
                return BootstrapOutcome(
                    bootstrap_status_payload(
                        "project_workspace_mismatch",
                        details={
                            "selected_project": str(project.get("name") or ""),
                            "server_project_root_available": False,
                        },
                    )
                )
            stored_root = Path(stored_root_value).expanduser()
            try:
                checkout = stored_root.resolve()
            except OSError:
                checkout = stored_root
            if not checkout.is_dir():
                return BootstrapOutcome(
                    bootstrap_status_payload(
                        "project_workspace_mismatch",
                        details={
                            "selected_project": str(project.get("name") or ""),
                            "server_project_root_available": False,
                        },
                    )
                )
            workspace_candidates = [checkout]
            used_selected_project_root = True
    else:
        db_matches = match_registered_projects(service, roots) if roots and database_first else []
    if db_matches and len(roots) > 1:
        # An unresolved root must not be silently discarded beside a known
        # Project: it may represent a second checkout or a missing registration.
        if any(not match_registered_projects(service, [root]) for root in roots):
            return BootstrapOutcome(bootstrap_status_payload("ambiguous_workspace"))
    if len(db_matches) > 1:
        return BootstrapOutcome(
            bootstrap_status_payload(
                "ambiguous_workspace",
                details={"candidate_count": len(db_matches)},
            )
        )
    configured_checkout = resolve_configured_checkout(explicit_project_path)
    if selected_project_id:
        pass
    elif db_matches:
        project, checkout = db_matches[0]
        workspace_candidates = [checkout]
    else:
        workspace_candidates = discover_workspace_candidates(
            workspace_roots=roots,
            cwd=cwd,
        )
        if workspace_candidates:
            candidates: list[Path] = workspace_candidates
        elif configured_checkout is not None and not roots and not (cwd and str(cwd).strip()):
            candidates = [configured_checkout]
        else:
            return BootstrapOutcome(bootstrap_status_payload("project_not_registered"))
        unique_keys: dict[str, Path] = {}
        invalid: Path | None = None
        for candidate in candidates:
            try:
                project_key, present = resolve_checkout_project_key(candidate)
            except DomainError as error:
                if error.code.startswith("project_registration"):
                    invalid = candidate
                    continue
                return BootstrapOutcome(
                    bootstrap_status_payload(
                        "registration_invalid",
                        details={"code": error.code},
                    )
                )
            if not present or not project_key:
                continue
            unique_keys.setdefault(project_key, candidate)
        if invalid is not None:
            return BootstrapOutcome(bootstrap_status_payload("registration_invalid"))
        if len(unique_keys) > 1:
            return BootstrapOutcome(
                bootstrap_status_payload(
                    "ambiguous_workspace",
                    details={"candidate_count": len(unique_keys)},
                )
            )
        if not unique_keys:
            # A multi-repository workspace may be opened at one of its sibling
            # repositories, which has no checkout registration of its own. Only
            # a unique registered multi-repository Project that contains this
            # root may resume here; anything else keeps the explicit error.
            fallback = [
                (candidate, matched_checkout)
                for candidate, matched_checkout in (
                    match_registered_projects(service, roots) if roots else []
                )
                if service.workspace_spans_repositories(candidate)
            ]
            if len(fallback) > 1:
                return BootstrapOutcome(
                    bootstrap_status_payload(
                        "ambiguous_workspace",
                        details={"candidate_count": len(fallback)},
                    )
                )
            if not fallback:
                return BootstrapOutcome(
                    bootstrap_status_payload("project_not_registered")
                )
            project, checkout = fallback[0]
        else:
            project_key, checkout = next(iter(unique_keys.items()))
            try:
                project = service.resolve_project_for_join(
                    root_path=str(checkout),
                    registered_project_key=project_key,
                )
            except DomainError as error:
                if error.code.startswith("project_registration"):
                    return BootstrapOutcome(bootstrap_status_payload("registration_invalid"))
                return _domain_bootstrap_failure(error)

    # Local stdio resolves the parent checkout registration first. Keep its
    # Project identity, but inspect the actual advertised linked worktree.
    if not selected_project_id and not db_matches and len(roots) == 1:
        visible = _visible_directory(roots[0])
        if (visible is not None and visible != checkout and
                service.matches_contained_project_worktree(project, visible)):
            checkout = visible
            workspace_candidates = [visible]

    file_notices: list[dict[str, Any]] = []
    logical_path = str(project.get("logical_path") or "")
    if checkout is not None and _visible_directory(checkout) is not None:
        # 老项目的 checkout 可能登记于本能力上线之前：绑定即确保托管协作块
        # 存在并与最新规则一致（幂等，内容未变时不写盘）。服务端看不见的
        # 客户端根目录不在这里 resolve，也不做文件自愈。
        try:
            instructions = write_project_coordination_instructions(checkout, project)
            action = instructions.get("action")
            if action and action != "unchanged":
                file_notices.append(
                    {
                        "code": f"project_instructions_{action}",
                        "message": (
                            "Project AGENTS.md AgentChatRoom coordination block was "
                            f"{action} for this checkout"
                        ),
                    }
                )
        except DomainError:
            pass
        try:
            reg = load_checkout_registration(checkout, logical_path=logical_path)
            expected_scope = checkout_scope(checkout, logical_path=logical_path)
            if reg is None or reg.get("scope") != expected_scope:
                register_checkout_project(checkout, project, replace_existing=True)
                file_notices.append(
                    {
                        "code": "project_registration_refreshed",
                        "message": (
                            "Checkout project.json was rewritten to match the current Project scope"
                        ),
                    }
                )
        except DomainError:
            pass

    workspace_path = str(checkout) if checkout is not None else ""
    try:
        if authorize_project is not None:
            authorize_project(project["id"])
        # A conversation that lost its model context (or was restarted inside
        # the same live runtime) must not abandon the Session it already holds:
        # the abandoned Session would keep its task ownership and stay
        # connected, leaving the new Session unable to release or reclaim it.
        if restore_binding is not None:
            restored_outcome = restore_runtime_binding(
                service,
                restore_binding,
                project=project,
                software_key=software_key,
                software_name=software_name,
                client=client,
                process_connected=process_connected,
            )
            if restored_outcome is not None:
                if credential_id and restored_outcome.binding is not None:
                    agent = service.verify_session(
                        str(project["id"]),
                        restored_outcome.binding.session_id,
                        restored_outcome.binding.token,
                    )
                    member_id = str(agent.get("member_id") or "")
                    if member_id:
                        # A credential already pinned to another member is a
                        # real identity mismatch, not a recoverable naming
                        # failure.  Never return a restored binding under it.
                        service.link_credential_member(
                            project["id"], credential_id, member_id
                        )
                ignored_on_restore = (
                    _configured_path_ignored_notice(
                        workspace_candidates, configured_checkout, checkout, project
                    )
                    if checkout is not None
                    else None
                )
                extra = list(file_notices)
                if ignored_on_restore is not None:
                    extra.append(ignored_on_restore)
                return _with_extra_notices(restored_outcome, extra)
        registered = (
            service.register_workspace(
                project["id"],
                host_key=f"host:{software_key}",
                host_name=software_name,
                local_path=workspace_path,
                worktree=workspace_path,
            )
            if workspace_path
            else None
        )
        pinned_member_id = None
        if credential_id:
            credential = next(
                (
                    item
                    for item in service.list_agent_tokens(project["id"])
                    if item.get("id") == credential_id
                ),
                None,
            )
            if credential is not None and credential.get("member_id"):
                pinned = next(
                    (
                        item
                        for item in service.list_project_members(project["id"])
                        if item.get("id") == credential["member_id"]
                    ),
                    None,
                )
                if pinned is not None:
                    pinned_key = str(
                        (pinned.get("metadata") or {}).get("software_key")
                        or pinned.get("member_key")
                        or ""
                    ).strip()
                    if pinned_key.startswith("software:"):
                        pinned_key = pinned_key[len("software:") :]
                    requested_key = str(software_key or client or "").strip()
                    if pinned_key and pinned_key.casefold() != requested_key.casefold():
                        raise DomainError(
                            "software_identity_mismatch",
                            "This credential is pinned to a different software "
                            "identity; restore the original identity headers or "
                            "issue a new credential",
                            status_code=403,
                        )
                    pinned_member_id = pinned["id"]
        joined = service.join_room(
            project["id"],
            software_key=software_key,
            name=software_name,
            client=client,
            model=model.strip() or "unknown",
            role=role,
            worktree=workspace_path,
            capabilities={"mcp": True},
            member_id=pinned_member_id,
            host_id=registered["host"]["id"] if registered else None,
            workspace_id=registered["workspace"]["id"] if registered else None,
            credential_id=credential_id,
            persistent_session=local_http,
        )
        if credential_id:
            member_id = str(
                joined.get("agent", {}).get("member_id")
                or joined.get("identity", {}).get("id")
                or ""
            )
            if member_id:
                service.link_credential_member(
                    project["id"], credential_id, member_id
                )
        synced = service.room_sync(
            project["id"],
            session_id=joined["agent"]["id"],
            token=joined["token"],
            after=0,
            mcp_context=True,
            initial_inject=True,
        )
    except DomainError as error:
        return _domain_bootstrap_failure(error)

    token = str(joined["token"])
    cursor = int(synced.get("cursor") or joined.get("cursor") or 0)
    ignored_notice = (
        _configured_path_ignored_notice(
            workspace_candidates, configured_checkout, checkout, project
        )
        if checkout is not None
        else None
    )
    notices = [ignored_notice] if ignored_notice is not None else []
    # The root-registration notice stays ahead of the file-housekeeping ones, as
    # it was before those existed. It is the one that says which workspace this
    # Session bound to, and a caller reads the notices in order.
    if used_selected_project_root:
        notices.append(
            {
                "code": "server_project_root_registered",
                "message": (
                    "The client did not advertise workspace roots; the selected "
                    "Project's existing server-local root was registered as this Session's Workspace"
                ),
            }
        )
    notices.extend(file_notices)
    return _ready_outcome(
        project=project,
        session_id=str(joined["agent"]["id"]),
        token=token,
        role=joined["agent"].get("role"),
        model=joined["agent"].get("model"),
        software_key=software_key,
        software_name=software_name,
        client=client,
        agent_key=str(joined["agent"].get("agent_key") or joined["agent"]["id"]),
        synced=synced,
        cursor=cursor,
        notices=notices,
        room_session="created",
        process_connected=process_connected,
        local_http=local_http,
    )


def bind_runtime_arguments(
    parameters: Iterable[str],
    arguments: Mapping[str, Any],
    binding: RuntimeBinding | None,
) -> dict[str, Any]:
    forwarded = dict(arguments)
    names = set(parameters)
    session_aliases = {
        "session_id",
        "assigned_by_session_id",
        "from_session_id",
        "reviewer_session_id",
        "integrator_session_id",
        "created_by_session_id",
    } & names
    # actor_session_id doubles as a read-only audit filter on tools that
    # authenticate nothing (audit_query carries no token parameter); treat it
    # as a write actor only on tools that validate a session token, so the
    # Room session that owns this transport is always the recorded operator.
    if "token" in names and "actor_session_id" in names:
        session_aliases.add("actor_session_id")

    def empty(key: str) -> bool:
        value = forwarded.get(key, "")
        return value is None or str(value).strip() == ""

    needs_session = bool(session_aliases) or "token" in names
    if binding is None:
        missing = False
        if needs_session:
            if "token" in names and empty("token"):
                missing = True
            if session_aliases and all(empty(alias) for alias in session_aliases):
                missing = True
        if "project_id" in names and empty("project_id"):
            missing = True
        if missing:
            raise DomainError(
                "session_expired",
                "Call room_bootstrap to restore the current Room session",
                status_code=401,
                details={"required_action": REQUIRED_ACTIONS["session_expired"]},
            )
        return forwarded

    if "project_id" in names:
        supplied_project = str(forwarded.get("project_id") or "").strip()
        if supplied_project and supplied_project != binding.project_id:
            raise DomainError(
                "runtime_context_mismatch",
                "Explicit project_id does not match the current Room binding",
                status_code=409,
            )
        if empty("project_id"):
            forwarded["project_id"] = binding.project_id
    if "token" in names:
        supplied_token = str(forwarded.get("token") or "").strip()
        if supplied_token and supplied_token != binding.token:
            raise DomainError(
                "runtime_context_mismatch",
                "Explicit session token does not match the current Room binding",
                status_code=409,
            )
        if empty("token"):
            forwarded["token"] = binding.token
    for alias in session_aliases:
        supplied_session = str(forwarded.get(alias) or "").strip()
        if supplied_session and supplied_session != binding.session_id:
            raise DomainError(
                "runtime_context_mismatch",
                "Explicit session_id does not match the current Room binding",
                status_code=409,
            )
        if empty(alias):
            forwarded[alias] = binding.session_id
    return forwarded
