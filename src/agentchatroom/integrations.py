from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Mapping

from .config import Settings, build_service_base_url
from .credential_bundle import encode_project_credential_bundle
from .errors import DomainError
from .http_identity import encode_http_identity_value


MCP_SERVER_NAME = "agentchatroom"
MCP_MODULE = "agentchatroom.mcp_server"
MCP_BRIDGE_MODULE = "agentchatroom.mcp_bridge"
# Subcommand the packaged exe dispatches to the Bridge, mirroring how it
# already dispatches `mcp` for the local stdio server.
MCP_BRIDGE_SUBCOMMAND = "mcp-bridge"

AGENT_TOKEN_PLACEHOLDER = "<paste-issued-project-credential-bundle>"
AGENT_TOKEN_ENV_VAR = "AGENTCHATROOM_AGENT_TOKEN"
SOFTWARE_KEY_ENV_VAR = "AGENTCHATROOM_SOFTWARE_KEY"
SOFTWARE_NAME_ENV_VAR = "AGENTCHATROOM_SOFTWARE_NAME"
SOFTWARE_CLIENT_ENV_VAR = "AGENTCHATROOM_SOFTWARE_CLIENT"
PROJECT_PATH_ENV_VAR = "AGENTCHATROOM_PROJECT_PATH"
SOFTWARE_KEY_HEADER = "X-AgentChatRoom-Software-Key"
SOFTWARE_NAME_HEADER = "X-AgentChatRoom-Software-Name"
SOFTWARE_CLIENT_HEADER = "X-AgentChatRoom-Software-Client"


def resolve_bridge_launcher(
    settings: Settings, *, frozen: bool | None = None
) -> tuple[str, list[str]]:
    """Return the (command, args) a client should use to start the Bridge.

    A packaged build ships one exe and no interpreter, so the only launcher
    that can work is the exe itself plus a subcommand; a configured
    `mcp_bridge_command` still wins, because an operator who set it knows where
    a real interpreter or bridge launcher lives. In source mode the configured
    command with `mcp_bridge_args` is used verbatim, which defaults to
    `python -m agentchatroom.mcp_bridge` -- there `-m` is consumed by the
    interpreter, so it never reaches the Bridge's own strict argparse.
    """
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    configured_command = str(settings.mcp_bridge_command or "").strip()
    configured_args = [str(item) for item in (settings.mcp_bridge_args or [])]
    if is_frozen and configured_command == "python":
        # The default only makes sense next to an interpreter.
        return str(Path(sys.executable).resolve()), [MCP_BRIDGE_SUBCOMMAND]
    if not configured_args:
        return configured_command, ["-m", MCP_BRIDGE_MODULE]
    return configured_command, configured_args


# Client-specific details live at the integration boundary. The MCP server and
# its domain model remain vendor-neutral; adding a client only adds a profile.
# The "generic" profile covers every additional client that speaks the standard
# MCP JSON shape (`mcpServers` with command/args/env), so new clients need no
# core-domain branch to onboard.
MCP_CLIENT_PROFILES: dict[str, dict[str, Any]] = {
    "workbuddy": {
        "label": "WorkBuddy",
        "vendor": "Tencent",
        "format": "json",
        "config_path_hint": "~/.workbuddy/mcp.json",
        "project_instruction_path_hint": ".workbuddy/memory/MEMORY.md",
        "local_config": {
            "candidates": [
                {
                    "root": "home",
                    "parts": [".workbuddy", "mcp.json"],
                    "label": "WorkBuddy",
                }
            ],
            "reload_instruction": (
                "配置写入后重启 WorkBuddy 或新开会话；配置内容变化时，连接器可能需要重新审批。"
            ),
        },
    },
    "grok_build": {
        "label": "Grok Build",
        "vendor": "xAI",
        "format": "toml",
        "config_path_hint": "~/.grok/config.toml 或项目 .grok/config.toml",
    },
    "codex": {
        "label": "Codex",
        "vendor": "OpenAI",
        "format": "toml",
        "config_path_hint": "~/.codex/config.toml 或项目 .codex/config.toml",
    },
    "trae": {
        "label": "Trae",
        "vendor": "ByteDance",
        "format": "json",
        "config_path_hint": (
            "%APPDATA%/TRAE SOLO CN/User/mcp.json；仅在实际文件存在时检测其他 Trae 配置"
        ),
        "local_config": {
            "candidates": [
                {
                    "root": "appdata",
                    "parts": ["TRAE SOLO CN", "User", "mcp.json"],
                    "label": "TRAE SOLO CN",
                },
                {
                    "root": "appdata",
                    "parts": ["Trae CN", "User", "mcp.json"],
                    "label": "Trae CN",
                },
            ],
            "reload_instruction": (
                "配置写入后重启 Trae 或重新加载 MCP，并新开会话等待当前 Room 出现连接 Presence。"
            ),
        },
    },
    "generic": {
        "label": "通用（标准 MCP）",
        "vendor": "Standard MCP",
        "format": "json",
        "config_path_hint": "当前 Agent 客户端的 MCP 设置（由 Agent 确认实际位置与格式）",
    },
}


def build_project_coordination_instructions(project: Mapping[str, Any]) -> str:
    """Build stable project-scoped rules without persisting live session state."""
    project_name = str(project.get("name", "Project")).strip() or "Project"
    safe_name = (
        project_name.replace("`", "'").replace("\r", "\\r").replace("\n", "\\n")
    )
    bootstrap_name = json.dumps(project_name, ensure_ascii=False)
    return f"""## AgentChatRoom project coordination

- enabled: true
- Project name: `{safe_name}`. Treat this exact name as the Room identity for this workspace; do not select a similarly named Project.
- The backend owns the opaque Project key and keeps the checkout registration in ignored `.agentchatroom/project.json`. Agents must not edit it, supply a key, infer identity from it, or invent another key.
- Select one mode before project work:
  - `OFF`: the request is unrelated to this workspace; do not call AgentChatRoom.
  - `OBSERVE`: read-only inspection; bootstrap and sync, but do not claim tasks, acknowledge assignments, acquire leases, or write Room state.
  - `COORDINATE`: repository changes or delegated/review work; follow the workflow below and keep Room state current.
- Before project work, separate three facts and compare them: the workspace this Agent conversation is actually running in, the target project the user asked you to work on, and the Room Project this Session is bound to. A matching Room binding never substitutes for a matching conversation workspace; the user may have started or continued this conversation in the wrong project workspace.
- A user-authorized target inside the current workspace is allowed, including an ordinary subdirectory containing an independent Git repository and a .git-file worktree. Workspace root, Git repository root, and Room Project scope are distinct boundaries; different directory names or Git roots alone do not mean a different conversation workspace. Resolve the actual paths and verify containment and Room ownership before work. An explicit repository selection controls Git evidence; never silently choose the first nested repository.
- If the requested target project belongs to a different workspace than this conversation, stop and do not execute that work in this conversation: do not claim or acknowledge its tasks, do not acquire leases, and do not read or modify its files. Tell the user plainly which workspace this conversation is in and which project was requested, then ask them to switch to the correct project workspace in the Agent client and continue or start a new conversation there. When the requested target is unclear, ask for clarification first; never guess a project identity.
- Never resolve a workspace/project mismatch by rebinding the Room Session, switching the Room Project, changing the working directory, or operating on another directory. Rebinding the Room cannot change the workspace this conversation already loaded, and being bound to the Room Project of the current workspace is not authorization to work on a different requested project.
- The preceding stop rule applies to targets outside the current workspace or owned by another Room. Working in an authorized contained subdirectory is allowed after boundary checks; a symlink/junction escaping the workspace is outside it. If a contained repository has its own Room, use that Room's registered scope without bypassing the current Session binding; report a binding conflict instead of inventing a Project key.
- At the start of every new Agent conversation in this workspace, call `room_bootstrap(project_name={bootstrap_name})` once. Verify the returned Project name is exactly `{safe_name}` and the returned workspace/root matches this checkout. Do not begin project work while disconnected. If bootstrap fails or selects another Project, stop all Room writes and follow only its `required_action`.
- After bootstrap, call `room_sync` to read recent messages and current coordination state. Inspect targeted messages, assigned tasks, handoffs, and tasks awaiting independent review before starting uncoordinated work. Use `room_sync` again after a disconnection or when fresh Room state is required; do not poll it as a timer.
- For an assigned task, inspect it with `task_get` or `task_get_by_number`, then use `task_acknowledge`. Use `task_claim` for an unowned eligible task. To resume unfinished work from a disconnected Session of the same software identity, call `task_claim(reclaim=true)` explicitly; reclaim is rejected while the owner is connected. If the old Session cannot be restored but is still considered connected, and the user has asked this conversation to continue that specific task, call `task_claim(takeover=true)` explicitly; it transfers owner and associated leases atomically and revokes the old Session's task/lease write authority. Neither form is automatic or available across software identities. Before editing shared files, acquire an appropriate `lease_acquire` path lease; release it with `lease_release` when the work or handoff ends.
- After this conversation is summarised, compacted, or restarted, call `room_bootstrap` again and read `connection.room_session`: `restored` means the same Room Session and unchanged task ownership, while `created` means a new Session that inherits no task. Never fabricate the previous binding — an explicit `project_id`, `session_id`, or `token` that differs from the current runtime binding is rejected (`runtime_context_mismatch`), and bootstrap itself is not proof that task ownership was recovered.
- Resuming work is explicit: prefer `room_bootstrap` restoration of the original Session. With a newly created Session, `task_claim(reclaim=true)` succeeds after the same-identity owner is treated as disconnected; if it is still connected, `task_owner_session_connected` points to `task_claim(takeover=true)` as an explicit, audited alternative, including for ghost heartbeats. Only use live takeover when the user has directed this conversation to continue that task: it preempts a genuinely active parallel Session too. A different software identity or Project is always rejected (`task_reclaim_forbidden`). Never bypass ownership with `task_update(status=todo)`, fabricated IDs, or another Session's token.
- Ordinary task edits, releases and reassignments require the owner's own credentials or an authenticated management request, apart from the separately authorized `task_claim(takeover=true)` path. A missing Session credential is not management authority: `task_update` / `task_release` / `task_assign` without owner credentials and without management authorization are rejected (`management_auth_required`). Never copy another Session's token, guess an identity, or use a management-only entry point to take over work.
- To retire obsolete work, use `task_cancel(task_id=..., reason=...)` with task-management permission (`task:write` locally, `task:publish` over remote OAuth). This explicit cancellation can retire unowned or another member's unfinished task without claiming it; it records the actor and reason, releases task leases and preserves history. Ordinary `task_update` ownership checks remain unchanged.
- Post concise progress, decisions, and blockers with `message_post`; acknowledge targeted requests with `message_acknowledge` when appropriate. Every Agent-authored message must include `model_display_name` using the exact model label shown by the client, or `unknown` when the client exposes none.
- Keep task state accurate with `task_update`. When implementation is ready, submit `work_report` with changed files, checks, and concrete evidence. A Work Report requests verification; it does not complete independent review.
- When accepting a review task, first confirm the implementation was produced by a different software identity. Read the task contract and Work Report, inspect the actual diff/artifacts, run independent checks, then call `review_submit` with `approved` or `changes_requested` and criterion-level evidence. The implementing identity may not approve its own work. Use `integration_submit` only after required verification and integration are actually complete.
- Use the MCP tool schemas and structured error `required_action` as the protocol contract. Do not inspect AgentChatRoom source code or guess IDs/arguments to discover how the Room works. If a required tool is unavailable, stop and report that connection/tooling problem.
- One installed Agent application is one durable software identity in this Project. The MCP configuration injects that identity; Agents must not supply, rename, or invent an `agent_key` for a task, review, or runtime check.
- A software identity may keep multiple active Sessions in the same or different Projects, including parallel conversations. Each Session keeps its own task and lease ownership; joining a new Session never closes another Session or silently transfers work.
- Optional `room_bootstrap.model` is initial Session metadata, not the authoritative model for later messages. Use the exact client model code when available; otherwise explicitly use `unknown`. Never guess or pin a model name in project rules.
- MCP connection Presence and task progress are different facts. `session_heartbeat` only refreshes connection liveness; Task events record claimed, in-progress, blocked, reported, reviewed, and completed work. Do not use heartbeats to represent task progress.
- Treat `project_id`, `session_id`, Session Token, cursor, online state, tasks, and leases as live MCP data. Never persist those values here as current facts.
- Completion and independent verification are separate. A reviewer must return `approved` or `changes_requested` with evidence.
"""


def _build_toml(server: dict[str, Any], environment: dict[str, str]) -> str:
    lines = [
        f"[mcp_servers.{MCP_SERVER_NAME}]",
        "enabled = true",
        f"command = {json.dumps(server['command'])}",
        f"args = {json.dumps(server['args'])}",
        "",
        f"[mcp_servers.{MCP_SERVER_NAME}.env]",
        *(f"{key} = {json.dumps(value)}" for key, value in environment.items()),
    ]
    return "\n".join(lines) + "\n"


def _streamable_http_identity_headers(identity_env: Mapping[str, str]) -> dict[str, str]:
    return {
        SOFTWARE_KEY_HEADER: encode_http_identity_value(
            str(identity_env.get(SOFTWARE_KEY_ENV_VAR) or "<stable-software-key>")
        ),
        SOFTWARE_NAME_HEADER: encode_http_identity_value(
            str(identity_env.get(SOFTWARE_NAME_ENV_VAR) or "<Software name>")
        ),
        SOFTWARE_CLIENT_HEADER: encode_http_identity_value(
            str(
                identity_env.get(SOFTWARE_CLIENT_ENV_VAR)
                or "<software-client-code>"
            )
        ),
    }


def _build_streamable_http_toml(
    url: str,
    *,
    client: str,
    identity_env: Mapping[str, str] | None = None,
    server_name: str = MCP_SERVER_NAME,
    auth_required: bool = True,
) -> str:
    """Build a native HTTP MCP profile without embedding an Agent Token.

    Grok expands environment references in headers, while Codex has a native
    bearer-token environment setting. Both are kept at this adapter boundary;
    the center and domain services remain unaware of client config syntax.
    """
    identity_headers = _streamable_http_identity_headers(identity_env or {})
    lines = [
        f"[mcp_servers.{server_name}]",
        "enabled = true",
        f"url = {json.dumps(url)}",
    ]
    if client == "codex" and auth_required:
        lines.append(f"bearer_token_env_var = {json.dumps(AGENT_TOKEN_ENV_VAR)}")
    headers_table = "http_headers" if client == "codex" else "headers"
    lines.extend(["", f"[mcp_servers.{server_name}.{headers_table}]"])
    if client != "codex" and auth_required:
        lines.append(f'Authorization = "Bearer ${{{AGENT_TOKEN_ENV_VAR}}}"')
    lines.extend(f"{key} = {json.dumps(value)}" for key, value in identity_headers.items())
    return "\n".join(lines) + "\n"


# Placeholder values written into a client config for the three software
# identity fields. They are recognizable by name, which is what lets the
# onboarding prompt tell an identity placeholder apart from the credential
# placeholder: the two need different replacements, and guessing wrong writes
# an unusable config.
SOFTWARE_IDENTITY_PLACEHOLDERS = (
    "<stable-software-key>",
    "<Software name>",
    "<software-client-code>",
)


def _identity_placeholders(config_text: str) -> list[str]:
    """Which software-identity placeholders this config still carries."""
    return [
        placeholder
        for placeholder in SOFTWARE_IDENTITY_PLACEHOLDERS
        if placeholder in config_text
    ]


def resolve_config_path_hint(profile: Mapping[str, Any]) -> str:
    """A config location an Agent can act on, not a pattern to interpret.

    A hint like `%APPDATA%/TRAE SOLO CN/User/mcp.json` is written for a human
    reading a README; an Agent handed it has to guess what `%APPDATA%` expands
    to on the machine it is running on, and a wrong guess produces a config
    the client never reads. The same resolution the local config assistant
    already performs (root + parts) is applied here, and the unresolvable
    fallback keeps the original text rather than inventing a path.
    """
    hint = str(profile.get("config_path_hint") or "").strip()
    local_config = profile.get("local_config")
    candidates = (
        local_config.get("candidates")
        if isinstance(local_config, Mapping)
        else None
    )
    if isinstance(candidates, list) and candidates:
        first = candidates[0]
        if isinstance(first, Mapping):
            parts = [str(item) for item in (first.get("parts") or []) if item]
            if parts:
                root = _config_hint_root(str(first.get("root") or ""))
                if root is not None:
                    return str(root.joinpath(*parts))
    return hint or "客户端 MCP 设置"


def _config_hint_root(root_name: str) -> Path | None:
    if root_name == "home":
        return Path.home()
    if root_name == "appdata":
        appdata = os.getenv("APPDATA", "").strip()
        return Path(appdata) if appdata else None
    return None


def build_onboarding_prompt(
    *,
    profile_id: str,
    profile: Mapping[str, Any],
    transport: str,
    config_text: str,
    project: Mapping[str, Any] | None = None,
    mode: str = "first_setup",
) -> str:
    """Build the minimal 3-step handoff: write config -> reload MCP -> bootstrap.

    #143：接入提示词只保留行动必需信息（配置块、服务器名、目标 Project、
    bootstrap 调用与凭据安全底线）；生命周期原理、会话过期说教与绑定
    边界细则由项目规则（AGENTS.md）与服务端 required_action 承担。
    """
    if mode not in {"first_setup", "add_project", "reconnect", "migrate_http"}:
        raise ValueError("Unknown onboarding mode")
    client_label = str(profile.get("label", profile_id)).strip() or profile_id
    transport_label = {
        "local": "本机 stdio",
        "http": "直接 HTTP MCP",
        "remote": "远程 Bridge",
    }[transport]
    project_name = str((project or {}).get("name") or "").strip()
    root_path = str((project or {}).get("root_path") or "").strip()
    bootstrap_call = (
        f"`room_bootstrap(project_name={json.dumps(project_name, ensure_ascii=False)})`"
        if transport == "http"
        else "`room_bootstrap`（零参数）"
    )
    verify_step = (
        f"3. 调用 {bootstrap_call}，核对返回的 Project 名称与 root_path 与当前工作区一致；"
        "核对通过后才执行消息、任务、文件占用等写操作。"
        if project
        else f"3. 调用 {bootstrap_call} 完成连接核对。"
    )
    reload_step = "2. 配置写入后，重启或重新加载客户端 MCP，使新配置生效。"
    security_line = "不要把 Token 发布到 Room、日志或仓库；失败时停止并报告原因，不循环重试。"
    unavailable_line = (
        "AgentChatRoom 服务由用户显式启动；未启动时调用会返回 service_unavailable，"
        "此时停止并报告，不要自动启动服务或搜索 EXE。"
    )

    if mode == "reconnect":
        return (
            f"恢复 {client_label} 与当前 Project 的连接（{transport_label}），"
            "不重新签发或改写 MCP 配置。\n\n"
            f"目标 Project：{project_name}\n\n"
            "1. 确认 AgentChatRoom 服务已由用户启动且可用。\n"
            f"2. 直接调用 {bootstrap_call} 核对返回的 Project 名称与 root_path。\n"
            "3. 连接恢复后再继续原任务；失败时停止并按 required_action 处理。\n\n"
            f"{security_line}"
        )

    if mode == "add_project":
        target_project_line = (
            f"目标 Project：{project_name}（本地工作区根目录 root_path: {root_path}）"
            if root_path
            else f"目标 Project：{project_name}"
        )
        step3_call = (
            f"3. 在目标 Project 本地工作区（{root_path}）中调用 {bootstrap_call}，核对返回的 Project 名称与 root_path 与当前工作区一致。"
            if root_path
            else f"3. 调用 {bootstrap_call}，核对返回的 Project 名称与 root_path 与当前工作区一致。"
        )
        merge_steps = (
            "1. 在客户端本地现有 `agentchatroom` HTTP 配置中，保留原 url、软件身份三字段与"
            "全部旧 Project 凭据，仅把本次签发的 `project_name_N` / `project_token_N` 追加或"
            "替换进 Authorization 凭据包（`acrb.v1.*`），写回同一个 agentchatroom 条目；"
            "不新建第二个 agentchatroom 连接器。\n"
            "2. 保存后重启或重新加载客户端 MCP。\n"
            f"{step3_call}"
        )
        return (
            f"{client_label} 已配置过 agentchatroom HTTP MCP：把本次签发的新 Project 凭据"
            f"增量合并进现有配置（{transport_label}）。\n\n"
            f"{target_project_line}\n\n"
            f"{merge_steps}\n\n"
            "无法读取本地配置时停止并向用户报告，不要凭空重建配置。\n"
            f"{security_line}"
        )

    if mode == "migrate_http":
        config_hint = resolve_config_path_hint(profile)
        return (
            f"把 {client_label} 的 agentchatroom 连接器从本机 stdio 切换为直接 HTTP MCP。\n\n"
            f"1. 用下面的 HTTP 配置替换客户端中名为 `{MCP_SERVER_NAME}` 的旧条目"
            f"（配置位置：{config_hint}），删除 `command`、`args`、`cwd`、`env` 等 stdio 字段：\n\n"
            f"{config_text.rstrip()}\n\n"
            f"{reload_step}\n"
            f"3. 调用 {bootstrap_call}，核对返回的 Project 名称与 root_path 与目标工作区一致；"
            "HTTP 稳定后再移除旧 stdio 备份，稳定软件身份保持不变。\n\n"
            f"{unavailable_line}\n{security_line}"
        )

    placeholder_note = ""
    identity_placeholders = _identity_placeholders(config_text)
    credential_placeholders = AGENT_TOKEN_PLACEHOLDER in config_text
    if identity_placeholders or credential_placeholders:
        # The two placeholder kinds need different instructions. Telling an
        # agent to replace the bearer slot with a display name (the only
        # angle-bracket string in an HTTP config is the credential bundle)
        # produces `Bearer WorkBuddy`, which is an unreadable 401 loop:
        # bootstrap only rejects an identity value that *starts* with `<`, so
        # the request is made and fails at the server instead of being caught.
        parts = []
        if identity_placeholders:
            parts.append(
                "配置中的软件身份占位符（"
                + "、".join(identity_placeholders)
                + "）必须替换为用户确认的实际接入端显示名称"
                "（如 Hermes、Grok）；接入格式标签与占位符原文都不能充当名称。"
            )
        if credential_placeholders:
            parts.append(
                "配置中的凭据占位符 "
                f"`{AGENT_TOKEN_PLACEHOLDER}` 必须替换为本次签发的完整凭据包"
                "（`acrb.v1.*`，含各 Project 的 name/token 映射），"
                "不能替换为显示名称、Agent 名或任何短字符串。"
            )
        placeholder_note = "".join(parts) + "\n"
    pin_note = ""
    if transport == "local" and PROJECT_PATH_ENV_VAR in config_text:
        pin_note = (
            f"若把该配置放进多工作区共用的用户级客户端配置，删除 "
            f"`{PROJECT_PATH_ENV_VAR}` 行，让每个工作区按自身 checkout 解析。\n"
        )
    return (
        f"请为 {client_label} 接入 AgentChatRoom MCP Server `{MCP_SERVER_NAME}`（{transport_label}）。\n\n"
        f"{placeholder_note}"
        "1. 将以下配置写入客户端（首次配置只应用一次）：\n\n"
        f"{config_text.rstrip()}\n\n"
        f"{reload_step}\n"
        f"{verify_step}\n"
        f"{pin_note}"
        f"{unavailable_line}\n{security_line}"
    )
def _profile_identity_environment(
    profile_id: str, profile: Mapping[str, Any]
) -> dict[str, str]:
    if profile_id == "generic":
        return {
            SOFTWARE_KEY_ENV_VAR: SOFTWARE_IDENTITY_PLACEHOLDERS[0],
            SOFTWARE_NAME_ENV_VAR: SOFTWARE_IDENTITY_PLACEHOLDERS[1],
            SOFTWARE_CLIENT_ENV_VAR: SOFTWARE_IDENTITY_PLACEHOLDERS[2],
        }
    return {
        SOFTWARE_KEY_ENV_VAR: profile_id.replace("_", "-"),
        SOFTWARE_NAME_ENV_VAR: str(profile.get("label") or profile_id),
        SOFTWARE_CLIENT_ENV_VAR: profile_id.replace("_", "-"),
    }


def build_mcp_integration(
    settings: Settings,
    *,
    python_executable: str | Path | None = None,
    project: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build standard MCP configuration and client-specific onboarding profiles."""
    if getattr(sys, "frozen", False):
        # The packaged single exe dispatches the stdio MCP server through its
        # `mcp` subcommand; there is no Python interpreter to invoke with -m.
        command = str(Path(sys.executable).resolve())
        server_args = ["mcp"]
    else:
        command = str(Path(python_executable or sys.executable).resolve())
        server_args = ["-m", MCP_MODULE]
    bridge_command, bridge_args = resolve_bridge_launcher(
        settings, frozen=bool(getattr(sys, "frozen", False))
    )
    environment = {
        "AGENTCHATROOM_DATA_DIR": str(settings.data_dir),
        "AGENTCHATROOM_PRESENCE_KEEPALIVE_ENABLED": str(
            settings.presence_keepalive_enabled
        ).lower(),
        "AGENTCHATROOM_PRESENCE_KEEPALIVE_INTERVAL_SECONDS": str(
            settings.presence_keepalive_interval_seconds
        ),
    }
    if settings.config_path is not None:
        environment["AGENTCHATROOM_CONFIG"] = str(settings.config_path)
    if project and str(project.get("root_path", "")).strip():
        environment[PROJECT_PATH_ENV_VAR] = str(project["root_path"])

    environment.update(
        _profile_identity_environment("generic", MCP_CLIENT_PROFILES["generic"])
    )

    server = {
        "command": command,
        "args": server_args,
        "env": environment,
    }
    generic_json = {"mcpServers": {MCP_SERVER_NAME: server}}
    generic_json_text = json.dumps(generic_json, ensure_ascii=False, indent=2) + "\n"
    toml_text = _build_toml(server, environment)
    base_url = settings.external_base_url or build_service_base_url(
        settings.host, settings.port
    )
    remote_url = f"{base_url}{settings.mcp_http_path}"
    local_http_url = (
        f"{build_service_base_url('127.0.0.1', settings.mcp_local_port)}{settings.mcp_http_path}"
        if settings.mcp_local_port
        else None
    )
    local_http_name = f"{MCP_SERVER_NAME}-local"
    bridge_environment = {
        "AGENTCHATROOM_SERVER_URL": remote_url,
        "AGENTCHATROOM_AGENT_TOKEN": AGENT_TOKEN_PLACEHOLDER,
        "AGENTCHATROOM_PRESENCE_KEEPALIVE_ENABLED": str(
            settings.presence_keepalive_enabled
        ).lower(),
        "AGENTCHATROOM_PRESENCE_KEEPALIVE_INTERVAL_SECONDS": str(
            settings.presence_keepalive_interval_seconds
        ),
    }
    bridge_environment.update(
        _profile_identity_environment("generic", MCP_CLIENT_PROFILES["generic"])
    )
    bridge_server = {
        # The remote Bridge runs on the Agent computer, not on the center.
        # Keep its launcher independently configurable instead of leaking the
        # center's Python absolute path into a client configuration.
        #
        # Frozen builds ship one exe and no interpreter, so the launcher becomes
        # the exe itself plus a subcommand. The local stdio branch above
        # already does this for `mcp`; the Bridge needs the same treatment or a
        # packaged center hands every remote client a config that can never
        # start. `-m <module>` is only correct when a Python interpreter is
        # actually the command -- there it is consumed by the interpreter and
        # never reaches the Bridge's own argparse.
        "command": bridge_command,
        "args": list(bridge_args),
        "env": bridge_environment,
    }
    remote_bridge_json = {"mcpServers": {MCP_SERVER_NAME: bridge_server}}
    remote_bridge_json_text = (
        json.dumps(remote_bridge_json, ensure_ascii=False, indent=2) + "\n"
    )
    remote_bridge_toml = _build_toml(bridge_server, bridge_environment)
    generic_identity = _profile_identity_environment(
        "generic", MCP_CLIENT_PROFILES["generic"]
    )
    streamable_http_json = {
        "mcpServers": {
            MCP_SERVER_NAME: {
                "url": remote_url,
                "headers": {
                    "Authorization": f"Bearer {AGENT_TOKEN_PLACEHOLDER}",
                    **_streamable_http_identity_headers(generic_identity),
                },
            }
        }
    }
    streamable_http_json_text = (
        json.dumps(streamable_http_json, ensure_ascii=False, indent=2) + "\n"
    )
    grok_streamable_http_toml = _build_streamable_http_toml(
        remote_url,
        client="grok_build",
        identity_env=_profile_identity_environment(
            "grok_build", MCP_CLIENT_PROFILES["grok_build"]
        ),
    )
    codex_streamable_http_toml = _build_streamable_http_toml(
        remote_url,
        client="codex",
        identity_env=_profile_identity_environment(
            "codex", MCP_CLIENT_PROFILES["codex"]
        ),
    )
    project_instructions_text = (
        build_project_coordination_instructions(project) if project else ""
    )
    profiles: dict[str, dict[str, Any]] = {}
    for profile_id, profile in MCP_CLIENT_PROFILES.items():
        local_environment = {
            key: value
            for key, value in environment.items()
            if key
            not in {
                SOFTWARE_KEY_ENV_VAR,
                SOFTWARE_NAME_ENV_VAR,
                SOFTWARE_CLIENT_ENV_VAR,
            }
        }
        local_environment.update(_profile_identity_environment(profile_id, profile))
        local_server = {
            "command": command,
            "args": server_args,
            "env": local_environment,
        }
        local_json = {"mcpServers": {MCP_SERVER_NAME: local_server}}
        config_text = (
            json.dumps(local_json, ensure_ascii=False, indent=2) + "\n"
            if profile["format"] == "json"
            else _build_toml(local_server, local_environment)
        )

        profile_bridge_environment = {
            key: value
            for key, value in bridge_environment.items()
            if key
            not in {
                SOFTWARE_KEY_ENV_VAR,
                SOFTWARE_NAME_ENV_VAR,
                SOFTWARE_CLIENT_ENV_VAR,
            }
        }
        profile_bridge_environment.update(
            _profile_identity_environment(profile_id, profile)
        )
        profile_bridge_server = {
            "command": bridge_command,
            "args": list(bridge_args),
            "env": profile_bridge_environment,
        }
        profile_bridge_json = {
            "mcpServers": {MCP_SERVER_NAME: profile_bridge_server}
        }
        remote_config_text = (
            json.dumps(profile_bridge_json, ensure_ascii=False, indent=2) + "\n"
            if profile["format"] == "json"
            else _build_toml(profile_bridge_server, profile_bridge_environment)
        )
        identity_env = _profile_identity_environment(profile_id, profile)
        if profile["format"] == "json":
            profile_http_json = {
                "mcpServers": {
                    MCP_SERVER_NAME: {
                        "url": remote_url,
                        "headers": {
                            "Authorization": f"Bearer {AGENT_TOKEN_PLACEHOLDER}",
                            **_streamable_http_identity_headers(identity_env),
                        },
                    }
                }
            }
            http_config_text = (
                json.dumps(profile_http_json, ensure_ascii=False, indent=2) + "\n"
            )
        elif profile_id == "codex":
            http_config_text = _build_streamable_http_toml(
                remote_url, client="codex", identity_env=identity_env
            )
        else:
            http_config_text = _build_streamable_http_toml(
                remote_url, client="grok_build", identity_env=identity_env
            )
        profiles[profile_id] = {
            **profile,
            "software_key": identity_env.get(SOFTWARE_KEY_ENV_VAR, ""),
            "software_name": identity_env.get(SOFTWARE_NAME_ENV_VAR, ""),
            "software_client": identity_env.get(SOFTWARE_CLIENT_ENV_VAR, ""),
            "server_name": MCP_SERVER_NAME,
            "config": local_json if profile["format"] == "json" else config_text,
            "config_text": config_text,
            # The resolved location, so a client never has to interpret a
            # `%APPDATA%`-style pattern on the machine it runs on.
            "resolved_config_path": resolve_config_path_hint(profile),
            "local_config_text": config_text,
            "remote_bridge_config_text": remote_config_text,
            "streamable_http_config_text": http_config_text,
            "project_instructions_text": project_instructions_text,
        }
        if local_http_url:
            if profile["format"] == "json":
                local_http_config = json.dumps(
                    {"mcpServers": {local_http_name: {
                        "url": local_http_url,
                        "headers": _streamable_http_identity_headers(identity_env),
                    }}},
                    ensure_ascii=False,
                    indent=2,
                ) + "\n"
            else:
                local_http_config = _build_streamable_http_toml(
                    local_http_url,
                    client=profile_id,
                    identity_env=identity_env,
                    server_name=local_http_name,
                    auth_required=False,
                )
            profiles[profile_id]["local_http_config_text"] = local_http_config
        if project:
            profiles[profile_id]["onboarding_prompts"] = {
                "local": build_onboarding_prompt(
                    profile_id=profile_id,
                    profile=profile,
                    transport="local",
                    config_text=config_text,
                    project=project,
                ),
                "http": build_onboarding_prompt(
                    profile_id=profile_id,
                    profile=profile,
                    transport="http",
                    config_text=http_config_text,
                    project=project,
                ),
                "remote": build_onboarding_prompt(
                    profile_id=profile_id,
                    profile=profile,
                    transport="remote",
                    config_text=remote_config_text,
                    project=project,
                ),
            }
        if project:
            profiles[profile_id]["onboarding_modes"] = {
                "first_setup": profiles[profile_id]["onboarding_prompts"],
                **{
                    mode: {
                        transport: build_onboarding_prompt(
                            profile_id=profile_id, profile=profile, transport=transport,
                            config_text="", project=project, mode=mode,
                        )
                        for transport in ("local", "http", "remote")
                    }
                    for mode in ("add_project", "reconnect")
                },
                "migrate_http": {
                    "http": build_onboarding_prompt(
                        profile_id=profile_id,
                        profile=profile,
                        transport="http",
                        config_text=http_config_text,
                        project=project,
                        mode="migrate_http",
                    )
                },
            }
        if profile_id == "workbuddy":
            profiles[profile_id]["project_memory_text"] = project_instructions_text
    return {
        "schema_version": 5,
        "transport": "stdio",
        "server_name": MCP_SERVER_NAME,
        "command": command,
        "args": server["args"],
        "env": environment,
        "generic_json": generic_json,
        "generic_json_text": generic_json_text,
        # The generic TOML template. `codex_toml` and `grok_toml` below are
        # retained compatibility aliases for exactly this string: they used to
        # be distinct per-client artifacts in name only, and a client that
        # needs its own format should read profiles[*] instead.
        "generic_toml_text": toml_text,
        "codex_toml": toml_text,
        "grok_toml": toml_text,
        "onboarding_prompt": (
            profiles["generic"]["onboarding_prompts"]["local"] if project else ""
        ),
        "profiles": profiles,
        "project": (
            {
                "name": str(project.get("name", "")),
            }
            if project
            else None
        ),
        "project_instructions_text": project_instructions_text,
        "transports": {
            "local_http": {
                "enabled": local_http_url is not None,
                "url": local_http_url,
                "server_name": local_http_name,
            },
            "local_stdio": {
                "enabled": True,
                "server": server,
            },
            "streamable_http": {
                "enabled": settings.mcp_http_enabled,
                "url": remote_url,
                "auth_required": settings.mcp_http_auth_required,
            },
            "remote_stdio_bridge": {
                "enabled": settings.mcp_http_enabled,
                "server": bridge_server,
                "owns_business_database": False,
            },
        },
        "remote_bridge_json": remote_bridge_json,
        "remote_bridge_json_text": remote_bridge_json_text,
        "remote_bridge_toml": remote_bridge_toml,
        "streamable_http_json": streamable_http_json,
        "streamable_http_json_text": streamable_http_json_text,
        "grok_streamable_http_toml": grok_streamable_http_toml,
        "codex_streamable_http_toml": codex_streamable_http_toml,
        "runtime": {
            "data_dir": str(settings.data_dir),
            "log_path": str(settings.data_dir / "server.log"),
            "mcp_http_url": remote_url,
        },
    }


# The three facts a handoff prompt must carry whatever produced it: the service
# is started by a human, the credential slot takes a bundle rather than a name,
# and a secret never goes to the Room. Kept as constants so the onboarding
# prompt and the issued-credential prompt cannot drift apart on them.
SERVICE_UNAVAILABLE_LINE = (
    "使用用户已启动的 AgentChatRoom 服务；连接异常时按返回的 required_action 处理。"
)
SECRET_HANDLING_LINE = "凭据保存到客户端 MCP 设置；完成后仅反馈连接结果。"


def issued_http_config_text(
    profile: Mapping[str, Any],
    *,
    project_credentials: list[Mapping[str, Any]],
    software_identity: Mapping[str, str],
) -> str:
    """The HTTP config for a specific client with real credentials in it.

    Same operation the browser used to perform by hand: substitute the encoded
    credential bundle for the placeholder and write the caller's confirmed
    software identity. Doing it here means the bytes an Agent is told to write
    are the bytes this service will actually accept.
    """
    bundle = encode_project_credential_bundle(project_credentials)
    key = encode_http_identity_value(str(software_identity.get("software_key") or ""))
    name = encode_http_identity_value(str(software_identity.get("software_name") or ""))
    client = encode_http_identity_value(
        str(software_identity.get("software_client") or "")
    )
    authorization = f"Bearer {bundle}"
    template = str(profile.get("streamable_http_config_text") or "")
    if str(profile.get("format")) == "json":
        parsed = json.loads(template)
        for server in (parsed.get("mcpServers") or {}).values():
            headers = server.setdefault("headers", {})
            headers["Authorization"] = authorization
            headers[SOFTWARE_KEY_HEADER] = key
            headers[SOFTWARE_NAME_HEADER] = name
            headers[SOFTWARE_CLIENT_HEADER] = client
        return json.dumps(parsed, ensure_ascii=False, indent=2) + "\n"

    def set_or_insert(text: str, header: str, value: str) -> str:
        line = f"{header} = {json.dumps(value)}"
        existing = re.compile(rf"^{re.escape(header)} = .*$", re.MULTILINE)
        if existing.search(text):
            return existing.sub(lambda _: line, text)
        # Neither shape carries the header yet, so add it to whichever
        # table the template used.
        return re.sub(
            r"(\[mcp_servers\.[^\]\n]+\.(?:http_headers|headers)\])",
            lambda match: f"{match.group(1)}\n{line}",
            text,
            count=1,
        )

    # Both TOML shapes point at the environment variable; the one-time result
    # has no environment to point at, so the token is written literally and the
    # indirection is dropped.
    text = re.sub(r"^bearer_token_env_var = .*$\n?", "", template, flags=re.MULTILINE)
    text = set_or_insert(text, "Authorization", authorization)
    for header, value in (
        (SOFTWARE_KEY_HEADER, key),
        (SOFTWARE_NAME_HEADER, name),
        (SOFTWARE_CLIENT_HEADER, client),
    ):
        text = set_or_insert(text, header, value)
    return text


def build_issued_credential_prompt(
    profile_id: str,
    profile: Mapping[str, Any],
    *,
    mode: str,
    project_name: str,
    root_path: str = "",
    project_credentials: list[Mapping[str, Any]],
    software_identity: Mapping[str, str] | None,
    linked_member_name: str = "",
) -> dict[str, Any]:
    """The single generator for every prompt handed out after a token is issued.

    The browser used to keep its own copy of this text. Two copies meant the
    `service_unavailable` constraint existed in one and not the other, and the
    credential slot was described by name replacement in one and by bundle
    substitution in the other -- the mistake that produces `Bearer WorkBuddy`
    and an unreadable 401 loop, because bootstrap only rejects an identity value
    that starts with `<`.
    """
    if mode not in {"first_setup", "add_project"}:
        raise ValueError("issued-credential prompts cover first_setup and add_project")
    identity_complete = bool(software_identity) and all(
        str(software_identity.get(field) or "").strip()
        for field in ("software_key", "software_name", "software_client")
    )
    if (software_identity and not identity_complete) or (
        not identity_complete and (mode == "first_setup" or linked_member_name)
    ):
        raise DomainError(
            "software_identity_required",
            "Prompt software identity requires Key, Name and Client together",
            status_code=422,
        )
    client_label = str(profile.get("label", profile_id)).strip() or profile_id
    config_hint = resolve_config_path_hint(profile)
    # The existing client owns its identity and configuration. Incremental
    # onboarding must never manufacture blank identity headers or a connector.
    encode_project_credential_bundle(project_credentials)
    config_text = (
        issued_http_config_text(
            profile,
            project_credentials=project_credentials,
            software_identity=software_identity,
        )
        if software_identity else ""
    )
    target_line = (
        f"目标 Project：{project_name}（本地工作区根目录 root_path: {root_path}）"
        if root_path
        else f"目标 Project：{project_name}"
    )
    bootstrap_call = f"room_bootstrap(project_name={json.dumps(project_name, ensure_ascii=False)})"
    verify_step = (
        f"3. 在目标 Project 本地工作区（{root_path}）中调用 {bootstrap_call}，"
        "核对返回的 Project 名称与 root_path 与当前工作区一致，再执行写操作。"
        if root_path
        else f"3. 调用 {bootstrap_call}，核对返回的 Project 名称与 root_path "
        "与当前工作区一致，再执行写操作。"
    )
    reload_step = "2. 写入后重启或重新加载客户端 MCP，使配置生效。"

    if mode == "add_project":
        credential = project_credentials[0]
        linked_identity_line = (
            f"本次 Token 已关联成员 {json.dumps(linked_member_name, ensure_ascii=False)}："
            "现有配置的软件身份 Header 若存在，三字段必须与 "
            f"Key={json.dumps(str(software_identity.get('software_key') or ''), ensure_ascii=False)} "
            "的身份一致。"
            if linked_member_name
            else "本次 Token 未关联成员：原样保留客户端现有的软件身份三字段。"
        )
        entry = json.dumps(
            {"name": credential["name"], "token": credential["token"]},
            ensure_ascii=False,
        )
        return {
            "config_text": config_text,
            "prompt": "\n".join(
                [
                    "请将本项目接入当前 Agent 客户端，更新现有 agentchatroom HTTP MCP 条目。",
                    "",
                    target_line,
                    "",
                    "本次签发凭据：",
                    f"project_name_1={json.dumps(credential['name'], ensure_ascii=False)}",
                    f"project_token_1={json.dumps(credential['token'], ensure_ascii=False)}",
                    f"合并条目：{entry}",
                    "",
                    linked_identity_line,
                    "",
                    f"1. 打开客户端现有 agentchatroom 条目（配置位置：{config_hint}），"
                    "保留原 URL、软件身份和其他项目凭据，按项目名称合并本次凭据后写回同一条目。"
                    "凭据包格式为 acrb.v1. + base64url(UTF-8 紧凑 JSON "
                    '{\"projects\":[{\"name\":\"项目名\",\"token\":\"acr.…\"}]}'
                    ")，base64url 去掉末尾 =；Authorization 为 Bearer <完整凭据包>。"
                    "按当前客户端实际语法保存 JSON 或 TOML 配置。",
                    reload_step,
                    verify_step,
                    "",
                    SERVICE_UNAVAILABLE_LINE,
                    SECRET_HANDLING_LINE,
                ]
            ),
        }

    mapping = "\n".join(
        line
        for index, item in enumerate(project_credentials, start=1)
        for line in (
            f"project_name_{index}={json.dumps(item['name'], ensure_ascii=False)}",
            f"project_token_{index}={json.dumps(item['token'], ensure_ascii=False)}",
        )
    )
    mode_label = "已配置软件，加入本项目" if mode == "add_project" else "首次配置软件"
    return {
        "config_text": config_text,
        "prompt": "\n".join(
            [
                f"请完成 AgentChatRoom HTTP MCP 接入（{mode_label}）。{target_line}。",
                "",
                "Project 与 Token 对应关系：",
                mapping,
                "",
                "1. 检查当前客户端的 MCP 设置，按实际格式（JSON、TOML 等）写入下面的通用连接参数。"
                "服务器名为 agentchatroom，URL、Authorization 与软件身份字段保持所给值；"
                "已有同名 HTTP 条目时保留其原软件身份和其他项目凭据，合并本次 Project 凭据。",
                "",
                config_text.rstrip(),
                "",
                reload_step,
                verify_step,
                "",
                SERVICE_UNAVAILABLE_LINE,
                SECRET_HANDLING_LINE,
            ]
        ),
    }
