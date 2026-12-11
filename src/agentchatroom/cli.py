from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import socket

import uvicorn

from .api import create_app
from .backup import (
    BackupError,
    backup_postgresql,
    backup_sqlite,
    restore_postgresql,
    restore_sqlite,
)
from .config import build_service_base_url, load_settings
from .integrations import MCP_CLIENT_PROFILES, build_mcp_integration
from .runtime_log import running_url_from_log, tail_text_lines


MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# The retired `--format` spellings, kept so existing scripts keep working.
# `--client` is generated from MCP_CLIENT_PROFILES and does not need an entry
# here, so adding a client no longer means editing the CLI.
LEGACY_FORMAT_PROFILE_IDS = {
    "workbuddy-json": "workbuddy",
    "grok-toml": "grok_build",
    "codex-toml": "codex",
}
_WINDOWS = os.name == "nt"


def request_json(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    request_id: str | None = None,
    authorization: str | None = None,
) -> Any:
    normalized_method = method.upper()
    effective_request_id = request_id
    headers = {"Content-Type": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    if normalized_method in MUTATING_HTTP_METHODS:
        effective_request_id = request_id or f"cli_{uuid.uuid4().hex}"
        headers["Idempotency-Key"] = effective_request_id
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        data=data,
        method=normalized_method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8")
        try:
            detail = json.loads(body)
        except json.JSONDecodeError:
            detail = {"error": {"code": "http_error", "message": body}}
        raise SystemExit(json.dumps(detail, ensure_ascii=False, indent=2)) from error
    except urllib.error.URLError as error:
        request_suffix = (
            f" (request_id={effective_request_id})" if effective_request_id else ""
        )
        raise SystemExit(
            f"AgentChatRoom service is unavailable: {error.reason}{request_suffix}"
        ) from error


def print_result(value: Any, compact: bool) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=None if compact else 2))


def service_url(host: str, port: int) -> str:
    """Build the service base URL through the shared policy.

    The construction lives in ``config.build_service_base_url`` so the CLI,
    REST, MCP config and GUI cannot disagree about wildcard hosts or IPv6
    brackets; this name is kept because it is the CLI's public spelling.
    """
    return build_service_base_url(host, port)


def configured_service_url(settings) -> str:
    """Derive the service URL from validated settings.

    ``external_base_url`` wins. Otherwise map a wildcard bind address to the
    loopback address a client on this machine can open, using the configured
    port. There is no separate ``url`` setting and no ``AGENTCHATROOM_URL``.
    """
    external = str(getattr(settings, "external_base_url", "") or "").strip()
    if external:
        return external.rstrip("/")
    return service_url(str(settings.host), int(settings.port))


def print_server_log(settings, *, lines: int = 80, follow: bool = False) -> None:
    log_path = settings.data_dir / "server.log"
    pid_path = settings.data_dir / "server.pid"
    if not log_path.exists():
        raise SystemExit(f"AgentChatRoom log does not exist yet: {log_path}")
    tail, truncated = tail_text_lines(log_path, lines)
    for line in tail:
        print(line)
    if truncated:
        print("[older log lines were not scanned: the tail byte budget was reached]")
    if not follow:
        return
    with log_path.open("r", encoding="utf-8", errors="replace") as handle:
        handle.seek(0, os.SEEK_END)
        while True:
            line = handle.readline()
            if line:
                print(line, end="", flush=True)
            elif not pid_path.exists():
                return
            else:
                time.sleep(0.2)


def _leave_session(
    base_url: str,
    project_id: str,
    session_id: str,
    token: str,
    *,
    quiet: bool = False,
    authorization: str | None = None,
) -> bool:
    """Close a Session this command opened.

    On the cleanup path the original failure matters more than the leave, so a
    failed leave is reported on stderr instead of replacing that exit status.
    """
    try:
        request_json(
            base_url,
            "POST",
            f"/api/v1/projects/{project_id}/agents/{session_id}/leave",
            {"token": token},
            authorization=authorization,
        )
        return True
    except BaseException as error:
        if not quiet:
            raise
        print(
            f"warning: session {session_id} may still be joined: {error}",
            file=sys.stderr,
        )
        return False


class SubmitError(Exception):
    """A structured, machine-readable failure of the one-shot submit command."""

    def __init__(
        self,
        code: str,
        message: str,
        required_action: str = "",
        detail: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.required_action = required_action
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.required_action:
            error["required_action"] = self.required_action
        return {"ok": False, "error": error}


def _decode_submit_bundle(value: str) -> list[dict[str, str]]:
    """Decode an acrb.v1 bundle literal or file into its project entries."""
    text = value.strip()
    path = Path(text)
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
    if not text.startswith("acrb.v1."):
        raise SubmitError(
            "submit_bundle_invalid",
            "The --bundle value must be an acrb.v1 bundle literal or a file "
            "containing one",
        )
    raw = text[len("acrb.v1.") :]
    try:
        decoded = json.loads(
            base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        )
    except (ValueError, UnicodeDecodeError) as error:
        raise SubmitError(
            "submit_bundle_invalid", "The acrb.v1 bundle is not decodable"
        ) from error
    entries: list[dict[str, str]] = []
    for item in decoded.get("projects") or []:
        name = str(item.get("name") or "").strip()
        token = str(item.get("token") or "").strip()
        if name and token:
            entries.append({"name": name, "token": token})
    if not entries:
        raise SubmitError("submit_bundle_invalid", "The bundle carries no projects")
    return entries


def _parse_test_specs(specs: list[str]) -> list[dict[str, Any]]:
    """Validate --test entries up front: 'command::exit_code' with an integer
    exit code. Malformed entries must fail before any server interaction
    instead of being silently rewritten to exit code 0."""
    parsed: list[dict[str, Any]] = []
    for spec in specs:
        command, separator, exit_code_text = str(spec).rpartition("::")
        if (
            not separator
            or not command.strip()
            or not exit_code_text.lstrip("-").isdigit()
        ):
            raise SubmitError(
                "submit_test_evidence_invalid",
                f"Invalid --test entry {spec!r}: expected the format "
                "'command::exit_code' with an integer exit code",
            )
        parsed.append({"command": command, "exit_code": int(exit_code_text)})
    return parsed


_SUBMIT_CREDENTIAL_CODES = frozenset({
    "invalid_agent_token",
    "agent_token_revoked",
    "agent_token_expired",
    "agent_token_not_found",
    "agent_token_project_forbidden",
})


def _submit_error_from_http(error: SystemExit) -> SubmitError | None:
    """Map a service error into a submit failure when the code is one we own."""
    try:
        detail = json.loads(str(error))
    except json.JSONDecodeError:
        return None
    error_body = detail.get("error") or {}
    code = str(error_body.get("code") or "")
    message = str(error_body.get("message") or code)
    details = error_body.get("details") or {}
    required_action = str(details.get("required_action") or "")
    if code in _SUBMIT_CREDENTIAL_CODES:
        return SubmitError(
            "submit_credential_invalid",
            message or "The presented project credential is unknown, revoked, or expired",
            required_action or "issue_new_project_token_and_update_bundle",
        )
    if code == "management_auth_required":
        return SubmitError(
            "management_auth_required",
            message or "Management authentication is required for this endpoint",
            required_action or "provide_management_token",
        )
    return None


def _submit_request(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    authorization: str | None = None,
) -> Any:
    try:
        return request_json(
            base_url,
            method,
            path,
            payload,
            authorization=authorization,
        )
    except SystemExit as error:
        mapped = _submit_error_from_http(error)
        if mapped is not None:
            raise mapped from error
        raise


def run_submit(args: argparse.Namespace, base_url: str) -> dict[str, Any]:
    """One-shot REST submission fallback for when the MCP transport is down.

    Joins exactly once with a project credential (auto-registering the
    workspace first, mirroring ``room_bootstrap``), optionally posts one room
    message and/or one work report, then leaves. Everything happens over the
    REST API of the running service, so a dead MCP transport cannot block the
    evidence submission loop.
    """
    has_message = bool(str(args.message or "").strip())
    has_report = bool(str(args.report_task or "").strip())
    if not has_message and not has_report:
        raise SubmitError(
            "submit_noop", "Provide --message and/or --report-task with its evidence"
        )
    if has_report and not str(args.summary or "").strip():
        raise SubmitError(
            "submit_report_evidence_required", "Work report needs --summary"
        )
    if has_report and not (args.file or args.test or str(args.no_code_change or "").strip()):
        raise SubmitError(
            "submit_report_evidence_required",
            "Work report needs --file, --test, or --no-code-change evidence",
        )
    parsed_tests = _parse_test_specs(args.test)

    management_token = str(getattr(args, "management_token", "") or "").strip()
    authorization = f"Bearer {management_token}" if management_token else None

    projects = _submit_request(
        base_url, "GET", "/api/v1/projects", authorization=authorization
    )["projects"]
    wanted = str(args.project).strip()
    # Names stay non-unique. A duplicate display name must fail closed here
    # instead of adding a UNIQUE constraint that existing Rooms may already
    # violate, and instead of silently taking the first row.
    matches = [
        item
        for item in projects
        if item.get("id") == wanted
        or str(item.get("name") or "").strip().casefold() == wanted.casefold()
    ]
    if not matches:
        known = ", ".join(sorted(str(item.get("name") or "") for item in projects))
        raise SubmitError(
            "submit_project_not_found",
            f"Project {wanted!r} was not found on the service (known: {known})",
        )
    if len(matches) > 1:
        listed = "; ".join(
            f"{item.get('id')} root_path={item.get('root_path')}" for item in matches
        )
        raise SubmitError(
            "submit_project_ambiguous",
            f"Project {wanted!r} matches more than one Project; pass --project <id>. {listed}",
            "pass_project_id",
        )
    project = matches[0]
    project_id = str(project["id"])
    project_name = str(project.get("name") or "")

    if args.token:
        token = str(args.token).strip()
    else:
        entries = _decode_submit_bundle(str(args.bundle))
        entry = next(
            (
                item
                for item in entries
                if item["name"].casefold() == project_name.casefold()
            ),
            None,
        )
        if entry is None:
            raise SubmitError(
                "submit_project_not_in_bundle",
                "The bundle carries no credential for "
                f"{project_name!r} (known: {', '.join(sorted(item['name'] for item in entries))})",
                "issue_new_project_token_and_update_bundle",
            )
        token = entry["token"]

    if not token.startswith("acr."):
        raise SubmitError("submit_token_invalid", "The project credential is malformed")

    local_path = str(Path(args.cwd or os.getcwd()).resolve())
    registered = _submit_request(
        base_url,
        "POST",
        f"/api/v1/projects/{project_id}/workspaces",
        {
            "host_key": f"submit-{platform.node()}",
            "host_name": platform.node(),
            "local_path": local_path,
        },
        authorization=authorization,
    )
    workspace_id = str(registered.get("workspace", {}).get("id") or "")
    host_id = str(registered.get("host", {}).get("id") or "")

    # Display labels only. The server derives member_id and credential_id
    # from the presented secret, so this command cannot name another member.
    name = str(args.name or "CLI submit").strip()
    client = str(args.client or "cli-submit").strip()

    joined = _submit_request(
        base_url,
        "POST",
        f"/api/v1/projects/{project_id}/agents/join",
        {
            "name": name,
            "client": client,
            "model": str(args.model or "unknown"),
            "token": token,
            "workspace_id": workspace_id,
            "host_id": host_id,
        },
        authorization=authorization,
    )
    session_id = str(joined["agent"]["id"])
    session_token = str(joined.get("token") or joined.get("session_token") or "")
    member_id = str((joined.get("identity") or {}).get("id") or "")
    result: dict[str, Any] = {
        "ok": True,
        "project": {"id": project_id, "name": project_name},
        "session": {"id": session_id, "member_id": member_id},
        "workspace_id": workspace_id,
    }

    try:
        if has_message:
            posted = _submit_request(
                base_url,
                "POST",
                f"/api/v1/projects/{project_id}/messages",
                {
                    "body": str(args.message).strip(),
                    "session_id": session_id,
                    "token": session_token,
                    "model_display_name": str(
                        args.model_display_name or args.model or "unknown"
                    ),
                },
                authorization=authorization,
            )
            result["message_event_id"] = posted.get("event", {}).get("id") or posted.get(
                "event_id"
            )

        if has_report:
            task_ref = str(args.report_task).strip()
            if task_ref.isdigit():
                try:
                    task = _submit_request(
                        base_url,
                        "GET",
                        f"/api/v1/projects/{project_id}/tasks/by-number/{task_ref}",
                        authorization=authorization,
                    )
                except SystemExit as error:
                    # A missing task number (404) or any other server error must
                    # surface to the caller: silently falling back to treating the
                    # number as a task UUID would only produce a more confusing
                    # failure later (task_not_found on claim/report).
                    raise SubmitError(
                        "submit_task_not_resolved",
                        f"Could not resolve task number {task_ref!r} via "
                        "tasks/by-number; do not pass it on as a task id",
                        detail=str(error),
                    )
                task_id = str(task.get("task", {}).get("id") or task.get("id") or "")
            else:
                task_id = task_ref
            # A dead transport usually means the task was claimed by the previous
            # session of this same identity: reclaim it explicitly instead of
            # failing the report with not_task_owner.
            try:
                _submit_request(
                    base_url,
                    "POST",
                    f"/api/v1/projects/{project_id}/tasks/{task_id}/claim",
                    {
                        "session_id": session_id,
                        "token": session_token,
                        "reclaim": True,
                        "takeover": bool(args.takeover),
                    },
                    authorization=authorization,
                )
                result["task_reclaimed"] = True
            except SystemExit:
                result["task_reclaimed"] = False
            tests: list[dict[str, Any]] = parsed_tests
            report = _submit_request(
                base_url,
                "POST",
                f"/api/v1/projects/{project_id}/tasks/{task_id}/reports",
                {
                    "session_id": session_id,
                    "token": session_token,
                    "summary": str(args.summary).strip(),
                    "files": list(args.file),
                    "tests": tests,
                    "commit_hash": str(args.commit or ""),
                    "no_code_change_reason": str(args.no_code_change or ""),
                    "delivery_mode": str(
                        getattr(args, "delivery_mode", "git") or "git"
                    ),
                    "commit_repo": str(getattr(args, "commit_repo", "") or ""),
                },
                authorization=authorization,
            )
            result["report"] = {
                "task_id": task_id,
                "report_id": report.get("report", {}).get("id") or report.get("report_id"),
                "task_status": report.get("task_status"),
            }
    except BaseException:
        # A report that died half-way must not leave this identity joined:
        # the Session would keep Presence and any task it just reclaimed.
        if args.keep_session:
            print(
                f"note: session {session_id} was kept because --keep-session was given",
                file=sys.stderr,
            )
        elif _leave_session(
            base_url,
            project_id,
            session_id,
            session_token,
            quiet=True,
            authorization=authorization,
        ):
            print(
                f"note: session {session_id} was closed after the failure",
                file=sys.stderr,
            )
        raise
    if not args.keep_session:
        _leave_session(
            base_url,
            project_id,
            session_id,
            session_token,
            authorization=authorization,
        )
        result["left"] = True
    else:
        result["left"] = False
    return result


def validate_runtime_settings(settings) -> dict[str, Any]:
    """Validate deployment-only prerequisites without opening the database."""
    checks: dict[str, str] = {
        "configuration": "valid",
        "database": settings.database_backend,
        "management_authentication": (
            "required" if settings.management_auth_required else "optional"
        ),
    }
    if settings.database_backend == "postgresql":
        if not os.getenv(settings.database_url_env, "").strip():
            raise SystemExit(
                f"{settings.database_url_env} must be set for PostgreSQL deployment"
            )
        checks["database_url"] = "configured"
    else:
        checks["database_url"] = "not_required_for_sqlite"

    if settings.management_auth_required:
        if len(os.getenv(settings.management_token_env, "")) < 24:
            raise SystemExit(
                f"{settings.management_token_env} must contain at least 24 characters "
                "when management authentication is required"
            )
        checks["management_secret"] = "configured"
    else:
        checks["management_secret"] = "not_required_for_current_profile"
    return {"valid": True, "settings": settings.public_dict(), "checks": checks}


def parse_review_criteria(values: list[str]) -> list[dict[str, Any]]:
    """Parse --criterion entries as TEXT[::STATUS[::EVIDENCE]].

    STATUS 默认 passed 且只能是 passed/failed，evidence 可选；标准文本
    本身可以包含双冒号，解析从右侧进行。
    """
    criteria = []
    for value in values:
        if not value.strip():
            raise SystemExit("Criterion text must not be empty")
        remainder, separator, evidence = value.rpartition("::")
        if not separator:
            criteria.append({"criterion": value.strip(), "status": "passed"})
            continue
        text, inner_separator, status = remainder.rpartition("::")
        if inner_separator:
            if status not in ("passed", "failed"):
                raise SystemExit(
                    "Criterion status must be passed or failed: TEXT[::passed|failed[::EVIDENCE]]"
                )
            entry = {"criterion": text.strip(), "status": status}
            if evidence.strip():
                entry["evidence"] = evidence.strip()
            criteria.append(entry)
            continue
        # 只有一个分隔符：它是 TEXT::STATUS。
        if evidence not in ("passed", "failed"):
            raise SystemExit(
                "Criterion status must be passed or failed: TEXT[::passed|failed[::EVIDENCE]]"
            )
        criteria.append({"criterion": remainder.strip(), "status": evidence})
    return criteria


def parse_test_evidence(values: list[str]) -> list[dict[str, Any]]:
    evidence = []
    for value in values:
        command, separator, exit_code = value.rpartition("::")
        if not separator or not command.strip():
            raise SystemExit("Each --test must use COMMAND::EXIT_CODE, for example pytest::0")
        try:
            parsed_exit_code = int(exit_code)
        except ValueError as error:
            raise SystemExit("Test exit code must be an integer") from error
        evidence.append({"command": command.strip(), "exit_code": parsed_exit_code})
    return evidence


def parse_knowledge_criteria(values: list[str]) -> list[dict[str, Any]]:
    criteria = []
    for value in values:
        criterion, separator, status = value.rpartition("::")
        if separator and status in ("passed", "failed"):
            criterion = criterion.strip()
        else:
            criterion, status = value.strip(), "passed"
        if not criterion:
            raise SystemExit(
                "Each --criterion must be a non-empty description, optionally "
                "suffixed with ::passed or ::failed"
            )
        criteria.append({"criterion": criterion, "status": status})
    return criteria


def parse_json_object(value: str, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise SystemExit(f"{label} must be valid JSON: {error.msg}") from error
    if not isinstance(parsed, dict):
        raise SystemExit(f"{label} must be a JSON object")
    return parsed


def _linux_process_state(pid: int) -> str | None:
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii")
    except OSError:
        return None
    command_end = stat.rfind(")")
    if command_end < 0:
        return None
    fields = stat[command_end + 1 :].strip().split(maxsplit=1)
    return fields[0] if fields else None


def _posix_process_is_running(pid: int) -> bool:
    if sys.platform.startswith("linux") and _linux_process_state(pid) == "Z":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    return _posix_process_is_running(pid)


def ensure_service_stopped(settings) -> None:
    pid_path = settings.data_dir / "server.pid"
    if not pid_path.exists():
        return
    try:
        pid = int(pid_path.read_text(encoding="ascii").strip())
    except ValueError:
        pid_path.unlink(missing_ok=True)
        return
    if process_is_running(pid):
        raise SystemExit(
            "The AgentChatRoom service is running; stop it before restoring a database"
        )
    pid_path.unlink(missing_ok=True)


def access_log_enabled() -> bool:
    """Foreground `serve` prints request logs unless explicitly disabled.

    Browser presence polling emits roughly one access-log line per second, which
    buries startup and error output in a resident console window. The
    AGENTCHATROOM_ACCESS_LOG environment variable lets launchers turn only the
    request noise off while keeping uvicorn startup and error logs visible.
    """
    return os.getenv("AGENTCHATROOM_ACCESS_LOG", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _lock_start_registry(handle, *, release: bool = False) -> None:
    """Blocking exclusive lock serializing concurrent serve --detach starts."""
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(
            handle.fileno(),
            msvcrt.LK_UNLCK if release else msvcrt.LK_LOCK,
            1,
        )
        return
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_UN if release else fcntl.LOCK_EX)


@contextmanager
def _serialize_detached_start(settings):
    """Serialize check-then-write on server.pid across processes/threads.

    Two concurrent ``serve --detach`` launches must not both spawn: the loser
    either reuses the winner's live pid or fails cleanly without overwriting
    the registration (R2 race: orphaned listener + stop targeting the wrong pid).
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = settings.data_dir / "server.start.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "r+b") as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b"1")
            handle.flush()
        _lock_start_registry(handle)
        try:
            yield
        finally:
            _lock_start_registry(handle, release=True)


def _claim_pid_file(pid_path: Path, pid: int) -> None:
    """Create server.pid exclusively so a second writer cannot overwrite it."""
    try:
        descriptor = os.open(pid_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError as error:
        raise SystemExit(
            "AgentChatRoom refused to overwrite an existing server.pid registration"
        ) from error
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(str(pid))


def start_detached_server(
    settings,
    host: str,
    port: int,
    config_path: str | None = None,
) -> dict[str, Any]:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with _serialize_detached_start(settings):
        return _start_detached_server_locked(
            settings, host, port, config_path=config_path
        )


def _start_detached_server_locked(
    settings,
    host: str,
    port: int,
    config_path: str | None = None,
) -> dict[str, Any]:
    pid_path = settings.data_dir / "server.pid"
    log_path = settings.data_dir / "server.log"
    if pid_path.exists():
        try:
            existing_pid = int(pid_path.read_text(encoding="ascii").strip())
        except ValueError:
            pid_path.unlink(missing_ok=True)
        else:
            if process_is_running(existing_pid):
                # The requested host/port is only what the caller asked for.
                # The process that is actually running may have bound a
                # different address, and echoing the request back as
                # "already running at ..." sent the GUI to the wrong port and
                # wrote that wrong address into config.toml.
                return {
                    "started": False,
                    "already_running": True,
                    "pid": existing_pid,
                    "url": running_url_from_log(log_path)
                    or service_url(host, port),
                    "requested_url": service_url(host, port),
                    "log_path": str(log_path),
                }
            pid_path.unlink(missing_ok=True)

    environment = os.environ.copy()
    environment["AGENTCHATROOM_DATA_DIR"] = str(settings.data_dir)
    if getattr(sys, "frozen", False):
        exe_name = "agentchatroom.exe" if os.name == "nt" else "agentchatroom"
        console_exe = Path(sys.executable).with_name(exe_name)
        target_executable = str(console_exe) if console_exe.exists() else sys.executable
        command = [
            target_executable,
            "serve",
            "--host",
            host,
            "--port",
            str(port),
        ]
    else:
        command = [
            sys.executable,
            "-m",
            "agentchatroom",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
        ]
    if config_path:
        command.extend(["--config", config_path])
    creationflags = 0
    popen_options: dict[str, Any] = {"start_new_session": True}
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        popen_options = {"creationflags": creationflags}
    with log_path.open("ab", buffering=0) as log:
        process = subprocess.Popen(
            command,
            cwd=os.getcwd(),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            **popen_options,
        )
    try:
        _claim_pid_file(pid_path, process.pid)
    except SystemExit:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
        raise
    display_url = service_url(host, port)
    health_url = f"{display_url}/health"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pid_path.unlink(missing_ok=True)
            raise SystemExit(f"AgentChatRoom failed to start; inspect {log_path}")
        try:
            request_json(health_url, "GET", "")
            return {
                "started": True,
                "pid": process.pid,
                "url": display_url,
                "log_path": str(log_path),
            }
        except SystemExit:
            time.sleep(0.1)
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
    pid_path.unlink(missing_ok=True)
    raise SystemExit(f"AgentChatRoom did not become healthy; inspect {log_path}")


def stop_detached_server(settings) -> dict[str, Any]:
    pid_path = settings.data_dir / "server.pid"
    if not pid_path.exists():
        return {"stopped": False, "reason": "not_running"}
    try:
        pid = int(pid_path.read_text(encoding="ascii").strip())
    except ValueError as error:
        pid_path.unlink(missing_ok=True)
        return {"stopped": False, "reason": str(error)}
    if not process_is_running(pid):
        pid_path.unlink(missing_ok=True)
        return {"stopped": False, "reason": "not_running", "pid": pid}
    try:
        _terminate_server_process(pid)
    except OSError as error:
        if not process_is_running(pid):
            pid_path.unlink(missing_ok=True)
            return {"stopped": True, "pid": pid}
        return {"stopped": False, "reason": str(error)}
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not process_is_running(pid):
            break
        time.sleep(0.1)
    if process_is_running(pid):
        return {"stopped": False, "reason": "timeout", "pid": pid}
    pid_path.unlink(missing_ok=True)
    return {"stopped": True, "pid": pid}


def _terminate_server_process(pid: int) -> None:
    if not _WINDOWS:
        os.kill(pid, signal.SIGTERM)
        return
    result = subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode == 0 or not process_is_running(pid):
        return
    # taskkill can be rejected by sandbox policy or fail on the process tree
    # while the direct child itself is still terminable; fall back to
    # TerminateProcess on the serve process before reporting failure.
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if process_is_running(pid):
        raise OSError(f"taskkill failed with exit code {result.returncode}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentchatroom")
    parser.add_argument(
        "--url",
        default=None,
        help=(
            "Explicit AgentChatRoom service URL. When omitted, the URL is "
            "derived from the configured host, port, and external_base_url."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Print compact JSON")
    parser.add_argument(
        "--request-id",
        help=(
            "Stable idempotency key for a retried write. Place this option before "
            "the command name."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="Run the local service")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--config")
    serve.add_argument("--detach", action="store_true", help="Run in the background")
    serve.add_argument(
        "--open-browser", action="store_true", help="Open the Web interface after startup"
    )

    config_check = commands.add_parser(
        "config-check", help="Validate effective deployment configuration"
    )
    config_check.add_argument("--config")

    stop = commands.add_parser("stop", help="Stop a detached local service")
    stop.add_argument("--config")

    gui = commands.add_parser("gui", help="Open the local GUI controller")
    gui.add_argument("--config")
    gui.add_argument("--autostart", action="store_true", help="Launched at Windows login")

    logs = commands.add_parser("logs", help="Show the detached service log")
    logs.add_argument("--config")
    logs.add_argument("--lines", type=int, default=80)
    logs.add_argument("--follow", action="store_true")

    mcp_config = commands.add_parser("mcp-config", help="Print an MCP client configuration")
    mcp_config.add_argument("--config")
    mcp_config.add_argument(
        "--data-dir",
        help="Runtime data directory to embed in local stdio MCP configuration",
    )
    mcp_config.add_argument(
        "--client",
        choices=sorted(MCP_CLIENT_PROFILES),
        help=(
            "Print this client's own preset. The list comes from the same "
            "MCP_CLIENT_PROFILES the service publishes, so a new client needs "
            "no CLI change. Its software identity is a real value, not a "
            "placeholder."
        ),
    )
    mcp_config.add_argument(
        "--format",
        choices=["generic-json", "workbuddy-json", "grok-toml", "codex-toml"],
        default="generic-json",
        help=(
            "Legacy format alias. Retained so existing scripts keep working; "
            "prefer --client, whose list is generated rather than restated."
        ),
    )
    mcp_config.add_argument(
        "--transport",
        choices=["local-stdio", "streamable-http", "remote-bridge"],
        default="local-stdio",
    )
    mcp_config.add_argument(
        "--list-clients",
        action="store_true",
        help="List the client profiles this build can print and exit",
    )

    project = commands.add_parser("project-add", help="Add a project")
    project.add_argument("root_path")
    project.add_argument("--name")
    project.add_argument("--repository-path", help="Explicit workspace-relative repository; empty keeps a local directory")

    repository_inspect = commands.add_parser("repository-inspect", help="Inspect repository candidates in a workspace")
    repository_inspect.add_argument("root_path")
    repository_select = commands.add_parser("repository-select", help="Associate an existing Room with a selected repository")
    repository_select.add_argument("project_id")
    repository_select.add_argument("repository_path")

    commands.add_parser("project-list", help="List projects")

    project_update = commands.add_parser("project-update", help="Update project settings")
    project_update.add_argument("project_id")
    project_update.add_argument("--name")
    project_update.add_argument("--settings-json")

    project_export = commands.add_parser("project-export", help="Export project room data")
    project_export.add_argument("project_id")
    project_export.add_argument("--output")

    member_list = commands.add_parser(
        "member-list", help="List Project members"
    )
    member_list.add_argument("project_id")
    member_list.add_argument(
        "--active-only", action="store_true", help="Hide revoked members"
    )

    member_create = commands.add_parser(
        "member-create", help="Create a Project member"
    )
    member_create.add_argument("project_id")
    member_create.add_argument("member_key")
    member_create.add_argument("name")
    member_create.add_argument("--kind", default="agent")
    member_create.add_argument("--role", default="")
    member_create.add_argument(
        "--status",
        choices=["invited", "active", "suspended", "revoked"],
        default="active",
    )
    member_create.add_argument("--metadata-json")

    member_update = commands.add_parser(
        "member-update", help="Update a Project member"
    )
    member_update.add_argument("project_id")
    member_update.add_argument("member_id")
    member_update.add_argument("--name")
    member_update.add_argument("--kind")
    member_update.add_argument("--role")
    member_update.add_argument(
        "--status", choices=["invited", "active", "suspended", "revoked"]
    )
    member_update.add_argument("--metadata-json")

    member_revoke = commands.add_parser(
        "member-revoke", help="Revoke a Project member"
    )
    member_revoke.add_argument("project_id")
    member_revoke.add_argument("member_id")

    backup = commands.add_parser(
        "backup", help="Create a consistent SQLite or PostgreSQL database backup"
    )
    backup.add_argument("--config")
    backup.add_argument("--output", required=True)

    restore = commands.add_parser(
        "restore", help="Restore a SQLite or PostgreSQL database backup"
    )
    restore.add_argument("--config")
    restore.add_argument("--input", required=True)
    restore.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm replacing the configured database",
    )

    project_archive = commands.add_parser("project-archive", help="Archive a project")
    project_archive.add_argument("project_id")

    project_delete = commands.add_parser(
        "project-delete", help="Permanently delete a project and all room data"
    )
    project_delete.add_argument("project_id")
    project_delete.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm irreversible deletion",
    )

    bootstrap = commands.add_parser(
        "room-bootstrap",
        help="Restore the current checkout Room without printing a Session Token",
    )
    bootstrap.add_argument("--cwd", default="", help="Checkout directory to resolve")
    bootstrap.add_argument("--model", default="unknown")
    bootstrap.add_argument("--config")

    join = commands.add_parser("room-join", help="Join a project room")
    join.add_argument("project_id")
    join.add_argument("--agent-key", default="", help=argparse.SUPPRESS)
    join.add_argument(
        "--software-key",
        default="",
        help="Stable installed software code; defaults to --client",
    )
    join.add_argument("--name", required=True)
    join.add_argument("--client", required=True)
    join.add_argument("--model", required=True)
    join.add_argument("--role", default="executor")
    join.add_argument("--branch", default="")
    join.add_argument("--worktree", default="")

    sync = commands.add_parser("room-sync", help="Read room state and events")
    sync.add_argument("project_id")
    sync.add_argument(
        "--after",
        type=int,
        default=0,
        help="project_seq cursor (Agent-visible event number), not global id",
    )
    sync.add_argument("--session-id")
    sync.add_argument("--token")

    doc_list = commands.add_parser("doc-list", help="List project documents")
    doc_list.add_argument("project_id")
    doc_list.add_argument("--include-archived", action="store_true")

    doc_get = commands.add_parser("doc-get", help="Read one project document")
    doc_get.add_argument("project_id")
    doc_get.add_argument("doc_key")
    doc_get.add_argument("--version", type=int, default=None)

    audit = commands.add_parser("audit", help="Query project audit events")
    audit.add_argument("project_id")
    audit.add_argument(
        "--after",
        type=int,
        default=0,
        help="project_seq lower bound (exclusive)",
    )
    audit.add_argument(
        "--before",
        type=int,
        default=0,
        help="project_seq upper bound (exclusive)",
    )
    audit.add_argument("--limit", type=int, default=200)
    audit.add_argument("--event-type")
    audit.add_argument("--actor-session")
    audit.add_argument("--task-id")

    leave = commands.add_parser("room-leave", help="Close an Agent session")
    leave.add_argument("project_id")
    leave.add_argument("--session-id", required=True)
    leave.add_argument("--token", required=True)

    submit = commands.add_parser(
        "submit",
        help=(
            "One-shot submission fallback over REST when the MCP transport is "
            "unavailable"
        ),
        description=(
            "Join once with a project credential (auto-registering the workspace "
            "first, mirroring room_bootstrap), optionally post one room message "
            "and/or one work report over REST, then leave. Use this when every "
            "MCP tool call fails (reaped transport session, dead connector): the "
            "same project credential is accepted by the running service's REST "
            "API, so evidence submission is never blocked."
        ),
    )
    submit.add_argument("--project", required=True, help="Target Project name or id")
    submit.add_argument(
        "--bundle",
        default="",
        help="acrb.v1 bundle: a file path or the literal value; omit with --token",
    )
    submit.add_argument("--token", default="", help="Single project credential (acr.*)")
    submit.add_argument(
        "--management-token",
        default="",
        help=(
            "Management bearer used when the server requires management "
            "authentication. Omit it and the command fails with "
            "management_auth_required instead of a bare 401."
        ),
    )
    submit.add_argument("--message", default="", help="Room message body to post")
    submit.add_argument(
        "--report-task", default="", help="Task id or number for the work report"
    )
    submit.add_argument(
        "--takeover",
        action="store_true",
        help=(
            "Explicitly take over a live same-identity owner and its leases "
            "before submitting a work report"
        ),
    )
    submit.add_argument("--summary", default="", help="Work report summary")
    submit.add_argument(
        "--file", action="append", default=[], help="Changed file pattern; repeatable"
    )
    submit.add_argument(
        "--test",
        action="append",
        default=[],
        help="Test evidence as 'command::exit_code'; repeatable",
    )
    submit.add_argument(
        "--commit", default="", help="Commit hash to reference in the report"
    )
    submit.add_argument(
        "--delivery-mode",
        choices=["git", "local"],
        default="git",
        help="git delivery requires --commit; local records per-file SHA256 without a commit",
    )
    submit.add_argument(
        "--commit-repo",
        default="",
        help="Project-relative repository whose commit proves the changed files",
    )
    submit.add_argument(
        "--no-code-change", default="", help="Reason when the task changed no code"
    )
    submit.add_argument(
        "--name", default="", help="Session name; defaults to the linked member name"
    )
    submit.add_argument(
        "--client",
        default="",
        help="Client code; defaults to the linked member's software key",
    )
    submit.add_argument(
        "--model", default="unknown", help="Model code for the session"
    )
    submit.add_argument(
        "--model-display-name",
        default="",
        help="Model label for messages; defaults to --model",
    )
    submit.add_argument(
        "--cwd",
        default="",
        help="Workspace path to register; defaults to the current directory",
    )
    submit.add_argument(
        "--keep-session",
        action="store_true",
        help="Do not leave the session after submitting",
    )
    submit.add_argument("--json", action="store_true")

    message = commands.add_parser("message-post", help="Post a room message")
    message.add_argument("project_id")
    message.add_argument("body")
    message.add_argument("--kind", default="message")
    message.add_argument("--session-id")
    message.add_argument("--token")
    message.add_argument(
        "--model-display-name",
        help="Model name shown in the Agent client UI; required with --session-id",
    )
    message.add_argument("--task-id")
    message.add_argument("--mention", action="append", default=[])
    message.add_argument("--file", action="append", default=[])
    message.add_argument("--requires-ack", action="store_true")
    message.add_argument("--priority", type=int, default=2)
    message.add_argument(
        "--channel",
        choices=["public", "task", "review", "system"],
        default="public",
    )

    task = commands.add_parser("task-create", help="Create a task")
    task.add_argument("project_id")
    task.add_argument("title")
    task.add_argument("--description", default="")
    task.add_argument("--accept", action="append", default=[])
    task.add_argument("--depends-on", action="append", default=[])
    task.add_argument("--priority", type=int, default=None)

    tasks = commands.add_parser("task-list", help="List tasks")
    tasks.add_argument("project_id")
    tasks.add_argument("--status")
    tasks.add_argument(
        "--phase",
        help="Filter by shared task view phase code, or 'attention' for the "
        "deduplicated needs-attention inbox",
    )

    task_get = commands.add_parser("task-get", help="Get one task")
    task_get.add_argument("project_id")
    task_get.add_argument("task_id")

    task_history = commands.add_parser(
        "task-history", help="List the paginated evidence chain for one task"
    )
    task_history.add_argument("project_id")
    task_history.add_argument("task_id")
    task_history.add_argument(
        "--after",
        type=int,
        default=0,
        help="project_seq lower bound (exclusive)",
    )
    task_history.add_argument(
        "--before",
        type=int,
        default=0,
        help="project_seq upper bound (exclusive)",
    )
    task_history.add_argument(
        "--cursor",
        type=int,
        default=0,
        help="forward-pagination alias of --after (project_seq)",
    )
    task_history.add_argument("--limit", type=int, default=50)
    task_history.add_argument("--event-type", default="")

    task_number = commands.add_parser("task-get-by-number", help="Get a task by number")
    task_number.add_argument("project_id")
    task_number.add_argument("task_number", type=int)

    intake_targets = commands.add_parser("task-intake-targets", help="List intake targets")
    intake_targets.add_argument("project_id")

    intake_submit = commands.add_parser("task-intake-submit", help="Submit raw task intent")
    intake_submit.add_argument("project_id")
    intake_submit.add_argument("raw_description")
    intake_submit.add_argument("--target-member-id", required=True)
    intake_submit.add_argument("--target-session-id")
    intake_submit.add_argument("--created-by-session-id")
    intake_submit.add_argument("--token")

    intake_list = commands.add_parser("task-intake-list", help="List task intakes")
    intake_list.add_argument("project_id")
    intake_list.add_argument("--status")

    intake_get = commands.add_parser("task-intake-get", help="Get one task intake")
    intake_get.add_argument("project_id")
    intake_get.add_argument("intake_id")

    intake_ack = commands.add_parser("task-intake-acknowledge", help="Acknowledge a task intake")
    intake_ack.add_argument("project_id")
    intake_ack.add_argument("intake_id")
    intake_ack.add_argument("--session-id", required=True)
    intake_ack.add_argument("--token", required=True)
    intake_ack.add_argument("--response", choices=["accepted", "declined", "blocked"], default="accepted")
    intake_ack.add_argument("--note", default="")

    intake_reassign = commands.add_parser("task-intake-reassign", help="Reassign a task intake")
    intake_reassign.add_argument("project_id")
    intake_reassign.add_argument("intake_id")
    intake_reassign.add_argument("--target-member-id", required=True)
    intake_reassign.add_argument("--target-session-id")
    intake_reassign.add_argument("--note", default="")

    intake_define = commands.add_parser("task-define-from-intake", help="Define a formal task from intake")
    intake_define.add_argument("project_id")
    intake_define.add_argument("intake_id")
    intake_define.add_argument("title")
    intake_define.add_argument("--session-id", required=True)
    intake_define.add_argument("--token", required=True)
    intake_define.add_argument("--description", default="")
    intake_define.add_argument("--accept", action="append", required=True)
    intake_define.add_argument("--depends-on", action="append", default=[])
    intake_define.add_argument("--priority", type=int, default=2)
    intake_define.add_argument("--note", default="")

    claim = commands.add_parser("task-claim", help="Claim a task")
    claim.add_argument("project_id")
    claim.add_argument("task_id")
    claim.add_argument("--session-id", required=True)
    claim.add_argument("--token", required=True)
    claim.add_argument(
        "--reclaim",
        action="store_true",
        help=(
            "Reclaim an unfinished task from a disconnected Session of the "
            "same software identity; rejected while the owner is connected "
            "or belongs to another identity"
        ),
    )
    claim.add_argument(
        "--takeover",
        action="store_true",
        help=(
            "Explicitly transfer an unfinished task and its leases from another "
            "Session of the same software identity, even when that Session is online"
        ),
    )

    task_release = commands.add_parser(
        "task-release", help="Release an owned task back to the claimable pool"
    )
    task_release.add_argument("project_id")
    task_release.add_argument("task_id")
    task_release.add_argument(
        "--reason-code",
        choices=[
            "quota_exhausted",
            "agent_unavailable",
            "user_requested",
            "reassignment_needed",
            "other",
        ],
        default="other",
    )
    task_release.add_argument("--reason", default="")
    task_release.add_argument("--session-id")
    task_release.add_argument("--token")

    task_cancel = commands.add_parser("task-cancel", help="Cancel an obsolete task and retain history")
    task_cancel.add_argument("project_id")
    task_cancel.add_argument("task_id")
    task_cancel.add_argument("--reason", required=True)
    task_cancel.add_argument("--session-id")
    task_cancel.add_argument("--token")

    task_update = commands.add_parser("task-update", help="Update a task")
    task_update.add_argument("project_id")
    task_update.add_argument("task_id")
    task_update.add_argument("--status")
    task_update.add_argument("--title")
    task_update.add_argument("--description")
    task_update.add_argument("--accept", action="append")
    task_update.add_argument("--depends-on", action="append")
    task_update.add_argument("--priority", type=int)
    task_update.add_argument("--progress", type=int)
    task_update.add_argument("--current-step")
    task_update.add_argument("--blocker-reason")
    task_update.add_argument("--next-step")
    task_update.add_argument("--session-id")
    task_update.add_argument("--token")

    handoff = commands.add_parser("task-handoff", help="Hand off an owned task")
    handoff.add_argument("project_id")
    handoff.add_argument("task_id")
    handoff.add_argument("summary")
    handoff.add_argument("--from-session-id", required=True)
    handoff.add_argument("--token", required=True)
    handoff.add_argument("--to-session-id", required=True)
    handoff.add_argument("--completed", action="append", default=[])
    handoff.add_argument("--pending", action="append", default=[])
    handoff.add_argument("--file", action="append", default=[])
    handoff.add_argument("--risk", action="append", default=[])
    handoff.add_argument("--next-step", required=True)

    handoff_ack = commands.add_parser(
        "task-handoff-ack", help="Acknowledge a pending task handoff"
    )
    handoff_ack.add_argument("project_id")
    handoff_ack.add_argument("task_id")
    handoff_ack.add_argument("handoff_id")
    handoff_ack.add_argument("--session-id", required=True)
    handoff_ack.add_argument("--token", required=True)
    handoff_ack.add_argument(
        "--response", choices=["accepted", "declined", "blocked"], required=True
    )
    handoff_ack.add_argument("--note", default="")

    lease = commands.add_parser("lease-acquire", help="Acquire a file lease")
    lease.add_argument("project_id")
    lease.add_argument("path_pattern")
    lease.add_argument("--session-id", required=True)
    lease.add_argument("--token", required=True)
    lease.add_argument("--task-id")
    lease.add_argument(
        "--mode", choices=["readonly", "shared", "exclusive"], default="exclusive"
    )
    lease.add_argument("--ttl", type=int)
    lease.add_argument("--reason", default="")
    lease.add_argument(
        "--takeover",
        action="store_true",
        help="Preempt a lease a live Session of the same identity still holds",
    )

    release = commands.add_parser("lease-release", help="Release a file lease")
    release.add_argument("project_id")
    release.add_argument("lease_id")
    release.add_argument("--session-id", required=True)
    release.add_argument("--token", required=True)

    lease_check = commands.add_parser(
        "lease-check", help="Check staged paths against active exclusive leases"
    )
    lease_check.add_argument("project_id")
    lease_check.add_argument("--path", action="append", required=True)
    lease_check.add_argument("--session-id")
    lease_check.add_argument("--token")

    report = commands.add_parser("work-report", help="Submit work evidence")
    report.add_argument("project_id")
    report.add_argument("task_id")
    report.add_argument("summary")
    report.add_argument("--session-id", required=True)
    report.add_argument("--token", required=True)
    report.add_argument("--file", action="append", default=[])
    report.add_argument("--no-code-change-reason", default="")
    report.add_argument("--test", action="append", required=True, help="COMMAND::EXIT_CODE")
    report.add_argument("--commit", default="")
    report.add_argument(
        "--delivery-mode", choices=["git", "local"], default="git",
        help="local records per-file SHA256 without requiring a commit",
    )
    report.add_argument(
        "--commit-repo", default="",
        help="Project-relative repository whose commit proves the changed files",
    )

    review = commands.add_parser("review-submit", help="Submit independent review")
    review.add_argument("project_id")
    review.add_argument("task_id")
    review.add_argument("--session-id", required=True)
    review.add_argument("--token", required=True)
    review.add_argument("--verdict", choices=["approved", "changes_requested"], required=True)
    review.add_argument(
        "--criterion",
        action="append",
        required=True,
        help="TEXT[::passed|failed[::EVIDENCE]]；默认 passed，可带证据文本",
    )
    review.add_argument("--notes", default="")

    integration = commands.add_parser(
        "integration-submit", help="Submit final integration evidence"
    )
    integration.add_argument("project_id")
    integration.add_argument("task_id")
    integration.add_argument("summary")
    integration.add_argument("--session-id", required=True)
    integration.add_argument("--token", required=True)
    integration.add_argument("--result", choices=["done", "failed"], required=True)
    integration.add_argument("--file", action="append", default=[])
    integration.add_argument("--test", action="append", required=True, help="COMMAND::EXIT_CODE")
    integration.add_argument("--commit", default="")

    knowledge_submit = commands.add_parser(
        "knowledge-submit", help="Submit a Knowledge Asset candidate version"
    )
    knowledge_submit.add_argument("project_id")
    knowledge_submit.add_argument("title")
    knowledge_submit.add_argument("body")
    knowledge_submit.add_argument("--kind", required=True)
    knowledge_submit.add_argument("--session-id", required=True)
    knowledge_submit.add_argument("--token", required=True)
    knowledge_submit.add_argument("--summary", default="")
    knowledge_submit.add_argument("--tag", action="append", default=[])
    knowledge_submit.add_argument("--source-type", default="manual")
    knowledge_submit.add_argument("--source-task-id", default="")
    knowledge_submit.add_argument("--source-report-id", default="")
    knowledge_submit.add_argument("--source-review-id", default="")
    knowledge_submit.add_argument("--source-integration-id", default="")
    knowledge_submit.add_argument("--source-event", action="append", type=int, default=[])
    knowledge_submit.add_argument("--asset-id", default="")

    knowledge_list = commands.add_parser(
        "knowledge-list", help="List Knowledge Assets"
    )
    knowledge_list.add_argument("project_id")
    knowledge_list.add_argument("--status")
    knowledge_list.add_argument("--kind")
    knowledge_list.add_argument("--source-task-id")

    knowledge_get = commands.add_parser(
        "knowledge-get", help="Read one Knowledge Asset with its history"
    )
    knowledge_get.add_argument("project_id")
    knowledge_get.add_argument("asset_id")
    knowledge_get.add_argument("--version-id", default="")

    knowledge_review = commands.add_parser(
        "knowledge-review", help="Review a candidate Knowledge Asset version"
    )
    knowledge_review.add_argument("project_id")
    knowledge_review.add_argument("asset_id")
    knowledge_review.add_argument("--session-id", required=True)
    knowledge_review.add_argument("--token", required=True)
    knowledge_review.add_argument(
        "--verdict", choices=["approved", "changes_requested"], required=True
    )
    knowledge_review.add_argument(
        "--criterion",
        action="append",
        required=True,
        help="CRITERION::passed or CRITERION::failed (defaults to passed)",
    )
    knowledge_review.add_argument("--notes", default="")
    knowledge_review.add_argument(
        "--expected-version-id",
        default="",
        help=(
            "Version id from knowledge-get. Required for --verdict approved "
            "so the review stays pinned to the version that was read."
        ),
    )

    knowledge_supersede = commands.add_parser(
        "knowledge-supersede", help="Supersede an approved Knowledge Asset"
    )
    knowledge_supersede.add_argument("project_id")
    knowledge_supersede.add_argument("asset_id")
    knowledge_supersede.add_argument("--session-id", required=True)
    knowledge_supersede.add_argument("--token", required=True)
    knowledge_supersede.add_argument("--reason", default="")

    knowledge_archive = commands.add_parser(
        "knowledge-archive", help="Archive a Knowledge Asset"
    )
    knowledge_archive.add_argument("project_id")
    knowledge_archive.add_argument("asset_id")
    knowledge_archive.add_argument("--session-id", required=True)
    knowledge_archive.add_argument("--token", required=True)
    knowledge_archive.add_argument("--reason", default="")
    return parser


def _read_event_cursor(settings) -> int | None:
    """Best-effort latest event id, or None when it cannot be read.

    Stamping the manifest is what lets a later restore prove the snapshot is
    current. A backup that genuinely cannot read the cursor must report that,
    rather than write a manifest that looks complete.
    """
    try:
        from .database import create_database

        backend = create_database(settings)
        try:
            with backend.connect() as connection:
                row = connection.execute(
                    "SELECT COALESCE(MAX(id), 0) AS cursor FROM events"
                ).fetchone()
            return int(row["cursor"])
        finally:
            backend.close()
    except Exception:
        return None


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "config-check":
        settings = load_settings(args.config)
        print_result(validate_runtime_settings(settings), args.json)
        return
    if args.command == "serve":
        settings = load_settings(args.config)
        host = args.host or settings.host
        port = args.port or settings.port
        effective_settings = replace(settings, host=host, port=port)
        validate_runtime_settings(effective_settings)
        if args.detach:
            result = start_detached_server(effective_settings, host, port, args.config)
            if args.open_browser:
                webbrowser.open(result["url"])
            print_result(result, args.json)
            return
        if args.open_browser:
            timer = threading.Timer(0.8, webbrowser.open, args=(service_url(host, port),))
            timer.daemon = True
            timer.start()
        if host not in {"127.0.0.1", "localhost", "::1"} and not effective_settings.management_auth_required:
            raise SystemExit(
                "Non-loopback server binding requires management authentication"
            )
        app = create_app(effective_settings)
        server_options = dict(
            host=host,
            port=port,
            proxy_headers=effective_settings.trusted_proxy_headers,
            forwarded_allow_ips=effective_settings.trusted_proxy_ips,
            access_log=access_log_enabled(),
        )
        if effective_settings.mcp_local_port:
            config = uvicorn.Config(app, **server_options)
            with socket.create_server(("127.0.0.1", effective_settings.mcp_local_port)) as local_socket:
                with config.bind_socket() as main_socket:
                    uvicorn.Server(config).run(sockets=[main_socket, local_socket])
        else:
            uvicorn.run(app, **server_options)
        return
    if args.command == "stop":
        result = stop_detached_server(load_settings(args.config))
        print_result(result, args.json)
        # not_running is a successful no-op. A live process that did not
        # stop, or a terminate error, must not look like success to scripts.
        if result.get("stopped") is not True and result.get("reason") != "not_running":
            raise SystemExit(1)
        return
    if args.command == "gui":
        from .gui import run_gui

        if args.autostart:
            run_gui(args.config, autostart=True)
        else:
            run_gui(args.config)
        return
    if args.command == "logs":
        if args.lines < 1:
            raise SystemExit("--lines must be at least 1")
        print_server_log(
            load_settings(args.config), lines=args.lines, follow=args.follow
        )
        return
    if args.command == "mcp-config":
        if args.list_clients:
            print_result(
                {
                    "clients": [
                        {
                            "id": profile_id,
                            "label": profile.get("label", profile_id),
                            "vendor": profile.get("vendor", ""),
                            "format": profile.get("format", ""),
                            "managed_local_config": isinstance(
                                profile.get("local_config"), dict
                            ),
                        }
                        for profile_id, profile in sorted(MCP_CLIENT_PROFILES.items())
                    ]
                },
                args.json,
            )
            return
        settings = load_settings(args.config, data_dir=args.data_dir)
        integration = build_mcp_integration(settings)
        # A named client prints that profile's own config text for the chosen
        # transport, whose software identity is a real value rather than the
        # `<...>` placeholders on the top-level aliases. `generic` stays the
        # fill-in template.
        text_keys = {
            "local-stdio": "local_config_text",
            "remote-bridge": "remote_bridge_config_text",
            "streamable-http": "streamable_http_config_text",
        }
        generic_keys = {
            "local-stdio": "generic_json",
            "remote-bridge": "remote_bridge_json",
            "streamable-http": "streamable_http_json",
        }
        profile_id = args.client or LEGACY_FORMAT_PROFILE_IDS.get(args.format)
        if profile_id is None:
            print_result(integration[generic_keys[args.transport]], args.json)
            return
        profile = integration["profiles"][profile_id]
        output = profile[text_keys[args.transport]]
        if profile.get("format") == "json":
            print_result(json.loads(output), args.json)
        else:
            print(output, end="")
        return

    if args.command in {"backup", "restore"}:
        settings = load_settings(args.config)
        try:
            if args.command == "backup":
                output = Path(args.output).expanduser().resolve()
                # The CLI backs the database up directly, bypassing the service
                # wrapper that normally stamps the manifest. Without the cursor
                # the in-app restore cannot prove the snapshot is current and
                # refuses it as backup_cursor_unknown (#295).
                cursor = _read_event_cursor(settings)
                if settings.database_backend == "sqlite":
                    result = backup_sqlite(
                        settings.database_path, output, latest_event_id=cursor
                    )
                else:
                    database_url = os.getenv(settings.database_url_env, "").strip()
                    result = backup_postgresql(
                        database_url, output, latest_event_id=cursor
                    )
            else:
                if not args.confirm:
                    raise SystemExit("restore requires --confirm")
                ensure_service_stopped(settings)
                source = Path(args.input).expanduser().resolve()
                if settings.database_backend == "sqlite":
                    result = restore_sqlite(
                        source,
                        settings.database_path,
                        overwrite=True,
                    )
                else:
                    database_url = os.getenv(settings.database_url_env, "").strip()
                    result = restore_postgresql(database_url, source)
        except BackupError as error:
            raise SystemExit(str(error)) from error
        print_result(result, args.json)
        return

    if args.url:
        base = str(args.url).rstrip("/")
    else:
        base = configured_service_url(load_settings(getattr(args, "config", None)))

    def call_api(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        return request_json(
            base,
            method,
            path,
            payload,
            request_id=args.request_id,
        )

    if args.command == "project-add":
        result = call_api(
            "POST",
            "/api/v1/projects",
            {"root_path": args.root_path, "name": args.name, "repository_path": args.repository_path},
        )
    elif args.command == "repository-inspect":
        result = call_api("POST", "/api/v1/local/repositories/inspect", {"root_path": args.root_path})
    elif args.command == "repository-select":
        result = call_api("PUT", f"/api/v1/projects/{args.project_id}/repository",
                          {"repository_path": args.repository_path})
    elif args.command == "project-list":
        result = call_api("GET", "/api/v1/projects")
    elif args.command == "project-update":
        result = call_api(
            "PATCH",
            f"/api/v1/projects/{args.project_id}",
            {
                "name": args.name,
                "settings": (
                    parse_json_object(args.settings_json, "--settings-json")
                    if args.settings_json is not None
                    else None
                ),
            },
        )
    elif args.command == "project-export":
        result = call_api(
            "GET", f"/api/v1/projects/{args.project_id}/export"
        )
        if args.output:
            output_path = Path(args.output).expanduser().resolve()
            output_path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            result = {"exported": True, "output": str(output_path)}
    elif args.command == "member-list":
        member_path = f"/api/v1/projects/{args.project_id}/members"
        if args.active_only:
            member_path += "?include_revoked=false"
        result = call_api(
            "GET",
            member_path,
            None,
        )
    elif args.command == "member-create":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/members",
            {
                "member_key": args.member_key,
                "name": args.name,
                "kind": args.kind,
                "role": args.role,
                "status": args.status,
                "metadata": (
                    parse_json_object(args.metadata_json, "--metadata-json")
                    if args.metadata_json is not None
                    else {}
                ),
            },
        )
    elif args.command == "member-update":
        result = call_api(
            "PATCH",
            f"/api/v1/projects/{args.project_id}/members/{args.member_id}",
            {
                "name": args.name,
                "kind": args.kind,
                "role": args.role,
                "status": args.status,
                "metadata": (
                    parse_json_object(args.metadata_json, "--metadata-json")
                    if args.metadata_json is not None
                    else None
                ),
            },
        )
    elif args.command == "member-revoke":
        result = call_api(
            "DELETE",
            f"/api/v1/projects/{args.project_id}/members/{args.member_id}",
        )
    elif args.command == "project-archive":
        result = call_api(
            "DELETE",
            f"/api/v1/projects/{args.project_id}",
        )
    elif args.command == "project-delete":
        if not args.confirm:
            raise SystemExit("project-delete requires --confirm")
        result = call_api(
            "DELETE",
            f"/api/v1/projects/{args.project_id}?permanent=true",
        )
    elif args.command == "room-bootstrap":
        from .bootstrap import bootstrap_local_room, configured_software_identity
        from .errors import DomainError
        from .service_lifetime import require_running_service

        identity = configured_software_identity()
        if identity is None:
            from .bootstrap import bootstrap_status_payload

            result = bootstrap_status_payload("identity_not_configured")
        else:
            from .bootstrap import PROJECT_PATH_ENV
            from .database import create_database
            from .services import AgentChatRoomService

            settings = load_settings(args.config)
            # Deployment checks and the live service lock both happen before
            # any database or checkout write. A stopped service must not open
            # a second writer or report itself as connected.
            validate_runtime_settings(settings)
            try:
                generation = require_running_service(settings)
            except DomainError as error:
                required_action = str((error.details or {}).get("required_action") or "")
                print_result(
                    {
                        "ok": False,
                        "status": error.code,
                        "required_action": required_action,
                        "connection": {
                            "software_configured": True,
                            "process_connected": False,
                            "room_session": "absent",
                            "conversation_synced": False,
                        },
                        "error": {
                            "code": error.code,
                            "message": error.message,
                            "required_action": required_action,
                        },
                    },
                    args.json,
                )
                raise SystemExit(1) from error
            room_service = AgentChatRoomService(create_database(settings), settings)
            room_service.initialize()
            outcome = bootstrap_local_room(
                room_service,
                software_key=identity[0],
                software_name=identity[1],
                client=identity[2],
                model=args.model,
                cwd=args.cwd or os.getcwd(),
                explicit_project_path=os.getenv(PROJECT_PATH_ENV, "").strip() or None,
                process_connected=bool(generation),
            )
            result = outcome.public
            connection = result.get("connection")
            if isinstance(connection, dict):
                connection["process_connected"] = bool(generation)
                connection["service_generation"] = generation
            if outcome.binding is not None and outcome.binding.token in json.dumps(
                result, ensure_ascii=False, default=str
            ):
                raise SystemExit("room-bootstrap refused to print a Session Token")
    elif args.command == "room-join":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/agents/join",
            {
                "agent_key": args.agent_key,
                "software_key": args.software_key,
                "name": args.name,
                "client": args.client,
                "model": args.model,
                "role": args.role,
                "branch": args.branch,
                "worktree": args.worktree,
            },
        )
    elif args.command == "room-sync":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/sync",
            {
                "after": args.after,
                "session_id": args.session_id,
                "token": args.token,
            },
        )
    elif args.command == "submit":
        try:
            result = run_submit(args, base)
        except SubmitError as error:
            print(json.dumps(error.payload(), ensure_ascii=False, indent=2))
            sys.exit(2)
    elif args.command == "room-leave":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/agents/{args.session_id}/leave",
            {"token": args.token},
        )
    elif args.command == "message-post":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/messages",
            {
                "body": args.body,
                "kind": args.kind,
                "session_id": args.session_id,
                "token": args.token,
                "model_display_name": args.model_display_name,
                "task_id": args.task_id,
                "mentions": args.mention,
                "files": args.file,
                "requires_ack": args.requires_ack,
                "priority": args.priority,
                "channel": args.channel,
            },
        )
    elif args.command == "task-create":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks",
            {
                "title": args.title,
                "description": args.description,
                "acceptance_criteria": args.accept,
                "depends_on": args.depends_on,
                "priority": args.priority,
            },
        )
    elif args.command == "task-list":
        query = urllib.parse.urlencode(
            {key: value for key, value in (("status", args.status), ("phase", getattr(args, "phase", None))) if value}
        )
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/tasks{('?' + query) if query else ''}",
        )
    elif args.command == "task-get":
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}",
        )
    elif args.command == "doc-list":
        query = "?include_archived=true" if args.include_archived else ""
        result = call_api(
            "GET", f"/api/v1/projects/{args.project_id}/documents{query}"
        )
    elif args.command == "doc-get":
        suffix = f"?version={args.version}" if args.version else ""
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/documents/{args.doc_key}{suffix}",
        )
    elif args.command == "audit":
        query = urllib.parse.urlencode(
            {
                "after": args.after,
                "before": args.before,
                "limit": args.limit,
                **({"event_type": args.event_type} if args.event_type else {}),
                **({"actor_session_id": args.actor_session} if args.actor_session else {}),
                **({"task_id": args.task_id} if args.task_id else {}),
            }
        )
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/audit?{query}",
        )
    elif args.command == "task-history":
        query = urllib.parse.urlencode(
            {
                "after": args.after,
                "before": args.before,
                "cursor": args.cursor,
                "limit": args.limit,
                **({"event_type": args.event_type} if args.event_type else {}),
            }
        )
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/history?{query}",
        )
    elif args.command == "task-get-by-number":
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/tasks/by-number/{args.task_number}",
        )
    elif args.command == "task-intake-targets":
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/task-intakes/targets",
        )
    elif args.command == "task-intake-submit":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/task-intakes",
            {
                "raw_description": args.raw_description,
                "target_member_id": args.target_member_id,
                "target_session_id": args.target_session_id,
                "created_by_session_id": args.created_by_session_id,
                "token": args.token,
            },
        )
    elif args.command == "task-intake-list":
        query = f"?{urllib.parse.urlencode({'status': args.status})}" if args.status else ""
        result = call_api("GET", f"/api/v1/projects/{args.project_id}/task-intakes{query}")
    elif args.command == "task-intake-get":
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/task-intakes/{args.intake_id}",
        )
    elif args.command == "task-intake-acknowledge":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/task-intakes/{args.intake_id}/acknowledge",
            {
                "session_id": args.session_id,
                "token": args.token,
                "response": args.response,
                "note": args.note,
            },
        )
    elif args.command == "task-intake-reassign":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/task-intakes/{args.intake_id}/reassign",
            {
                "target_member_id": args.target_member_id,
                "target_session_id": args.target_session_id,
                "note": args.note,
            },
        )
    elif args.command == "task-define-from-intake":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/task-intakes/{args.intake_id}/define",
            {
                "session_id": args.session_id,
                "token": args.token,
                "title": args.title,
                "description": args.description,
                "acceptance_criteria": args.accept,
                "depends_on": args.depends_on,
                "priority": args.priority,
                "note": args.note,
            },
        )
    elif args.command == "task-claim":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/claim",
            {
                "session_id": args.session_id,
                "token": args.token,
                "reclaim": args.reclaim,
                "takeover": args.takeover,
            },
        )
    elif args.command == "task-release":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/release",
            {
                "reason_code": args.reason_code,
                "reason": args.reason,
                "session_id": args.session_id,
                "token": args.token,
            },
        )
    elif args.command == "task-cancel":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/cancel",
            {
                "reason": args.reason,
                "session_id": args.session_id or "",
                "token": args.token or "",
            },
        )
    elif args.command == "task-update":
        result = call_api(
            "PATCH",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}",
            {
                "status": args.status,
                "title": args.title,
                "description": args.description,
                "acceptance_criteria": args.accept,
                "depends_on": args.depends_on,
                "priority": args.priority,
                "progress_percent": args.progress,
                "current_step": args.current_step,
                "blocker_reason": args.blocker_reason,
                "next_step": args.next_step,
                "session_id": args.session_id,
                "token": args.token,
            },
        )
    elif args.command == "task-handoff":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/handoffs",
            {
                "from_session_id": args.from_session_id,
                "token": args.token,
                "to_session_id": args.to_session_id,
                "summary": args.summary,
                "completed_items": args.completed,
                "pending_items": args.pending,
                "files": args.file,
                "risks": args.risk,
                "next_step": args.next_step,
            },
        )
    elif args.command == "task-handoff-ack":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/handoffs/"
            f"{args.handoff_id}/acknowledge",
            {
                "session_id": args.session_id,
                "token": args.token,
                "response": args.response,
                "note": args.note,
            },
        )
    elif args.command == "lease-acquire":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/leases",
            {
                "session_id": args.session_id,
                "token": args.token,
                "path_pattern": args.path_pattern,
                "mode": args.mode,
                "task_id": args.task_id,
                "ttl_seconds": args.ttl,
                "reason": args.reason,
                "takeover": args.takeover,
            },
        )
    elif args.command == "lease-release":
        result = call_api(
            "DELETE",
            f"/api/v1/projects/{args.project_id}/leases/{args.lease_id}",
            {"session_id": args.session_id, "token": args.token},
        )
    elif args.command == "lease-check":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/leases/check",
            {
                "paths": args.path,
                "session_id": args.session_id,
                "token": args.token,
            },
        )
    elif args.command == "work-report":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/reports",
            {
                "session_id": args.session_id,
                "token": args.token,
                "summary": args.summary,
                "files": args.file,
                "tests": parse_test_evidence(args.test),
                "commit_hash": args.commit,
                "no_code_change_reason": args.no_code_change_reason,
                "delivery_mode": args.delivery_mode,
                "commit_repo": args.commit_repo,
            },
        )
    elif args.command == "review-submit":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/reviews",
            {
                "reviewer_session_id": args.session_id,
                "token": args.token,
                "verdict": args.verdict,
                "criteria": parse_review_criteria(args.criterion),
                "notes": args.notes,
            },
        )
    elif args.command == "integration-submit":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/tasks/{args.task_id}/integrations",
            {
                "integrator_session_id": args.session_id,
                "token": args.token,
                "result": args.result,
                "summary": args.summary,
                "files": args.file,
                "tests": parse_test_evidence(args.test),
                "commit_hash": args.commit,
            },
        )
    elif args.command == "knowledge-submit":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/knowledge/assets",
            {
                "session_id": args.session_id,
                "token": args.token,
                "title": args.title,
                "body": args.body,
                "kind": args.kind,
                "summary": args.summary,
                "tags": args.tag,
                "source_type": args.source_type,
                "source_task_id": args.source_task_id,
                "source_report_id": args.source_report_id,
                "source_review_id": args.source_review_id,
                "source_integration_id": args.source_integration_id,
                "source_event_ids": args.source_event,
                "asset_id": args.asset_id,
            },
        )
    elif args.command == "knowledge-list":
        query = urllib.parse.urlencode(
            {
                key: value
                for key, value in {
                    "status": args.status,
                    "kind": args.kind,
                    "source_task_id": args.source_task_id,
                }.items()
                if value
            }
        )
        suffix = f"?{query}" if query else ""
        result = call_api(
            "GET", f"/api/v1/projects/{args.project_id}/knowledge/assets{suffix}"
        )
    elif args.command == "knowledge-get":
        query = (
            f"?{urllib.parse.urlencode({'version_id': args.version_id})}"
            if args.version_id
            else ""
        )
        result = call_api(
            "GET",
            f"/api/v1/projects/{args.project_id}/knowledge/assets/"
            f"{args.asset_id}{query}",
        )
    elif args.command == "knowledge-review":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/knowledge/assets/"
            f"{args.asset_id}/reviews",
            {
                "reviewer_session_id": args.session_id,
                "token": args.token,
                "verdict": args.verdict,
                "criteria": parse_knowledge_criteria(args.criterion),
                "notes": args.notes,
                "expected_version_id": args.expected_version_id,
            },
        )
    elif args.command == "knowledge-supersede":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/knowledge/assets/"
            f"{args.asset_id}/supersede",
            {"session_id": args.session_id, "token": args.token, "reason": args.reason},
        )
    elif args.command == "knowledge-archive":
        result = call_api(
            "POST",
            f"/api/v1/projects/{args.project_id}/knowledge/assets/"
            f"{args.asset_id}/archive",
            {"session_id": args.session_id, "token": args.token, "reason": args.reason},
        )
    else:
        parser.error("Unsupported command")
        return
    print_result(result, args.json)


if __name__ == "__main__":
    main(sys.argv[1:])
