from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from agentchatroom import mcp_bridge, mcp_server
from agentchatroom.api import create_app
from agentchatroom.config import Settings
from agentchatroom.database import Database
from agentchatroom.errors import DomainError
from agentchatroom.mcp_bridge import (
    BridgeSettings,
    ReconnectingUpstream,
    prepare_tool_arguments,
)
from agentchatroom.mcp_compat import coerce_schema_value, normalize_mcp_arguments
from agentchatroom.project_registration import register_checkout_project


def _configure_local_software(
    monkeypatch,
    *,
    key: str,
    name: str,
    client: str,
) -> None:
    monkeypatch.setenv(mcp_server.SOFTWARE_KEY_ENV, key)
    monkeypatch.setenv(mcp_server.SOFTWARE_NAME_ENV, name)
    monkeypatch.setenv(mcp_server.SOFTWARE_CLIENT_ENV, client)


def test_mcp_exposes_standard_tool_set():
    names = {tool.name for tool in mcp_server.mcp._tool_manager.list_tools()}
    assert names == {
        "room_bootstrap",
        "room_join",
        "room_sync",
        "session_heartbeat",
        "session_leave",
        "message_post",
        "message_acknowledge",
        "task_list",
        "task_get",
        "project_document_list",
        "project_document_get",
        "project_document_upsert",
        "task_history",
        "task_get_by_number",
        "task_intake_targets",
        "task_intake_submit",
        "task_intake_list",
        "task_intake_get",
        "task_intake_acknowledge",
        "task_intake_reassign",
        "task_intake_cancel",
        "task_define_from_intake",
        "audit_query",
        "member_list",
        "member_create",
        "member_update",
        "member_revoke",
        "task_create",
        "task_claim",
        "task_release",
        "task_assign",
        "task_acknowledge",
        "task_handoff",
        "task_handoff_acknowledge",
        "task_update",
        "task_cancel",
        "lease_acquire",
        "lease_release",
        "work_report",
        "review_submit",
        "integration_submit",
        "knowledge_candidate_submit",
        "knowledge_review",
        "knowledge_supersede",
        "knowledge_archive",
        "knowledge_get",
        "knowledge_list",
    }


def test_mcp_task_claim_passes_explicit_takeover(monkeypatch):
    captured = {}

    class Service:
        def claim_task(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return {"task": {"id": "task-example"}}

    monkeypatch.setattr(mcp_server, "get_service", lambda: Service())
    monkeypatch.setattr(mcp_server, "_authorize_remote", lambda *_: None)

    result = mcp_server.task_claim(
        "project-example", "task-example", "session-example", "credential-example",
        takeover=True,
    )

    assert result["ok"] is True
    assert captured["args"] == (
        "project-example", "task-example", "session-example", "credential-example",
    )
    assert captured["kwargs"]["reclaim"] is False
    assert captured["kwargs"]["takeover"] is True


def test_mcp_claim_description_explains_server_checked_identity_and_reclaim():
    description = next(
        tool.description for tool in mcp_server.mcp._tool_manager.list_tools()
        if tool.name == "task_claim"
    )
    description = " ".join(description.split())
    assert "authenticated member identities" in description
    assert "never Agent display names" in description
    assert "reclaim=true" in description
    assert "disconnected Session" in description
    assert "task_owner_session_connected" in description
    assert "task_reclaim_forbidden" in description
    assert "without changing ownership" in description
    assert "takeover=true" in description


def test_bridge_adds_request_id_only_to_retryable_cached_writes():
    original = {"project_id": "project_1", "body": "hello"}
    forwarded = prepare_tool_arguments("message_post", original)

    assert original == {"project_id": "project_1", "body": "hello"}
    assert forwarded["request_id"].startswith("bridge:")
    assert ":request_" in forwarded["request_id"]
    assert prepare_tool_arguments("message_post", forwarded) == forwarded
    assert prepare_tool_arguments("room_sync", original) == original
    assert prepare_tool_arguments("session_heartbeat", original) == original
    explicit_heartbeat = {**original, "request_id": "heartbeat-retry-1"}
    assert (
        prepare_tool_arguments("session_heartbeat", explicit_heartbeat)
        == explicit_heartbeat
    )


def test_mcp_compatibility_unwraps_single_item_array_wrapper():
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "exit_code": {"type": "integer"},
            },
        },
    }

    assert coerce_schema_value(
        {"item": {"command": "pytest", "exit_code": "0"}},
        schema,
        field="tests",
    ) == [{"command": "pytest", "exit_code": 0}]


def test_mcp_evidence_tools_publish_nested_scalar_schema():
    work_report = mcp_server.mcp._tool_manager.get_tool("work_report")
    integration = mcp_server.mcp._tool_manager.get_tool("integration_submit")

    work_item = work_report.parameters["$defs"]["TestEvidence"]
    integration_item = integration.parameters["$defs"]["TestEvidence"]
    assert work_item["properties"]["exit_code"]["type"] == "integer"
    assert integration_item["properties"]["exit_code"]["type"] == "integer"
    assert {"delivery_mode", "commit_repo"} <= set(
        work_report.parameters["properties"]
    )


@pytest.mark.parametrize("tool_name", ["work_report", "integration_submit"])
def test_mcp_nullable_evidence_array_normalizes_nested_integer(tool_name):
    tool = mcp_server.mcp._tool_manager.get_tool(tool_name)
    for exit_code in (0, "0", "-1"):
        normalized = normalize_mcp_arguments(
            {"tests": [{"command": "pytest", "exit_code": exit_code}]},
            tool.parameters,
        )
        code = normalized["tests"][0]["exit_code"]
        assert type(code) is int
        assert code == int(exit_code)

    for invalid in ("0.0", "1e0", "true", "not-a-number"):
        with pytest.raises(ToolError):
            normalize_mcp_arguments(
                {"tests": [{"command": "pytest", "exit_code": invalid}]},
                tool.parameters,
            )


def test_mcp_message_post_requires_message_level_model_provenance():
    message_post = mcp_server.mcp._tool_manager.get_tool("message_post")

    assert "model_display_name" in message_post.parameters["properties"]
    assert message_post.parameters["properties"]["model_display_name"]["type"] == "string"


def test_mcp_room_join_requires_project_path_and_model_only():
    room_join = mcp_server.mcp._tool_manager.get_tool("room_join")

    assert "project_path" in room_join.parameters["required"]
    assert "model" in room_join.parameters["required"]
    assert "agent_key" not in room_join.parameters["required"]
    assert "Call room_bootstrap once" in mcp_server.MCP_INSTRUCTIONS
    assert "holds the Session Token in memory" in mcp_server.MCP_INSTRUCTIONS
    bootstrap = mcp_server.mcp._tool_manager.get_tool("room_bootstrap")
    assert bootstrap.parameters.get("required", []) == []
    assert "project_path" not in bootstrap.parameters.get("properties", {})
    assert "project_id" not in bootstrap.parameters.get("properties", {})
    assert "token" not in bootstrap.parameters.get("properties", {})
    assert "agent_key" not in bootstrap.parameters.get("properties", {})


def test_mcp_room_join_exposes_no_identity_parameters():
    """#267: identity is configuration, never a tool argument.

    A join schema that accepts a member or software identity would let any
    Agent mint a Session as another software identity, which breaks the
    independent-verification baseline that reviewer_not_independent enforces.
    """
    room_join = mcp_server.mcp._tool_manager.get_tool("room_join")

    properties = room_join.parameters.get("properties", {})
    for forbidden in ("member_id", "agent_key", "agent_name", "client", "software_key"):
        assert forbidden not in properties, forbidden
        assert forbidden not in room_join.parameters.get("required", [])


def test_join_room_refuses_another_members_identity(monkeypatch, service, project_dir):
    """#267: naming a member is not proof of being that member.

    A local MCP process configured as one software identity must not be able to
    open a Session that belongs to a different one, even when it knows the id.
    """
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch, key="intruder", name="Intruder", client="intruder"
    )
    project = service.create_project(root_path=str(project_dir))
    victim = service.join_room(
        project["id"],
        software_key="victim",
        name="Victim",
        client="victim-client",
        model="unknown",
    )
    victim_member_id = victim["agent"]["member_id"]

    with pytest.raises(DomainError) as forged:
        service.join_room(
            project["id"],
            software_key="intruder",
            name="Intruder",
            client="intruder-client",
            model="unknown",
            member_id=victim_member_id,
        )

    assert forged.value.code == "software_identity_mismatch"
    assert forged.value.status_code == 403
    assert forged.value.details["required_action"] == (
        "restore_configured_software_identity_or_use_management_credential"
    )
    # The forged attempt must not have produced a Session for the victim.
    sessions = service.snapshot(project["id"])["agents"]
    assert [item["id"] for item in sessions] == [victim["agent"]["id"]]
    assert sessions[0]["client"] == "victim-client"
    identities = service.snapshot(project["id"])["agent_identities"]
    assert {item["id"] for item in identities} == {victim_member_id}


def test_unlinked_credential_cannot_adopt_another_member(service, project_dir):
    """#267 review: an unlinked credential does not prove a named member.

    Presenting credential_id used to skip the identity proof whenever the
    credential row existed. A credential whose member_id is still NULL then
    adopted the caller's member_id and linked itself to that victim.
    """
    project = service.create_project(root_path=str(project_dir))
    victim = service.join_room(
        project["id"],
        software_key="victim",
        name="Victim",
        client="victim-client",
        model="unknown",
    )
    victim_member_id = victim["agent"]["member_id"]
    issued = service.issue_agent_token(project["id"], name="Unlinked")
    credential_id = issued["credential"]["id"]
    assert not issued["credential"]["member_id"]

    with pytest.raises(DomainError) as forged:
        service.join_room(
            project["id"],
            software_key="intruder",
            name="Intruder",
            client="intruder-client",
            model="unknown",
            member_id=victim_member_id,
            credential_id=credential_id,
            manage_member_reference=True,
        )

    assert forged.value.code == "software_identity_mismatch"
    assert forged.value.status_code == 403
    assert forged.value.details["required_action"] == (
        "restore_configured_software_identity_or_use_management_credential"
    )
    credential = next(
        item
        for item in service.list_agent_tokens(project["id"])
        if item["id"] == credential_id
    )
    assert not credential["member_id"]
    sessions = service.snapshot(project["id"])["agents"]
    assert [item["id"] for item in sessions] == [victim["agent"]["id"]]
    assert sessions[0]["client"] == "victim-client"
    identities = service.snapshot(project["id"])["agent_identities"]
    assert {item["id"] for item in identities} == {victim_member_id}

    linked = service.issue_agent_token(
        project["id"], name="Linked to victim", member_id=victim_member_id
    )
    proved = service.join_room(
        project["id"],
        name="Victim again",
        client="victim-client",
        model="unknown",
        member_id=victim_member_id,
        credential_id=linked["credential"]["id"],
    )
    assert proved["agent"]["member_id"] == victim_member_id


def test_join_room_accepts_the_same_software_identity(monkeypatch, service, project_dir):
    """#267: proving the same software key still allows a second conversation."""
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch, key="builder", name="Builder", client="codex"
    )
    project = service.create_project(root_path=str(project_dir))

    first = mcp_server.room_join(
        project_path=str(project_dir), model="unknown", role="executor"
    )["result"]
    second = service.join_room(
        project["id"],
        software_key="builder",
        name="Builder",
        client="codex",
        model="unknown",
        member_id=first["agent"]["member_id"],
    )

    assert second["agent"]["member_id"] == first["agent"]["member_id"]


def test_join_room_allows_management_to_reference_an_managed_member(
    service, project_dir
):
    """#267: management may address a member that has no software identity."""
    project = service.create_project(root_path=str(project_dir))
    managed = service.create_project_member(
        project["id"], member_key="offline-worker", name="Offline Worker"
    )["member"]

    with pytest.raises(DomainError) as refused:
        service.join_room(
            project["id"],
            name="Offline Worker",
            client="generic",
            model="unknown",
            member_id=managed["id"],
        )
    assert refused.value.code == "software_identity_mismatch"

    joined = service.join_room(
        project["id"],
        name="Offline Worker",
        client="generic",
        model="unknown",
        member_id=managed["id"],
        manage_member_reference=True,
    )
    assert joined["agent"]["member_id"] == managed["id"]


def test_api_agent_join_refuses_a_software_key_in_the_body(
    settings, project_dir
):
    """#267: REST cannot be used to name a durable software identity."""
    from fastapi.testclient import TestClient

    from agentchatroom.api import create_app

    with TestClient(create_app(settings)) as client:
        project = client.post(
            "/api/v1/projects",
            json={"root_path": str(project_dir), "name": "Join surface"},
        ).json()
        response = client.post(
            f"/api/v1/projects/{project['id']}/agents/join",
            json={
                "name": "Impostor",
                "client": "codex",
                "model": "unknown",
                "software_key": "victim",
            },
        )

    assert response.status_code == 422


def test_mcp_project_member_tools_share_the_domain_service(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch,
        key="member-admin",
        name="Member Admin",
        client="codex",
    )
    service.create_project(root_path=str(project_dir))
    joined = mcp_server.room_join(
        project_path=str(project_dir),
        model="unknown",
        role="coordinator",
    )["result"]
    project_id = joined["project"]["id"]
    created = mcp_server.member_create(
        project_id,
        "codex-main",
        "Codex Main",
        role="coordinator",
        actor_session_id=joined["agent"]["id"],
        token=joined["token"],
    )
    assert created["ok"] is True
    member_id = created["result"]["member"]["id"]
    listed = mcp_server.member_list(project_id)
    assert listed["ok"] is True
    assert any(item["id"] == member_id for item in listed["result"])
    # #268: member:write is a coarse default capability and is not a licence to
    # rewrite or revoke somebody else's durable identity. The MCP tools delegate
    # to the shared domain service, which now refuses the cross-member write.
    updated = mcp_server.member_update(
        project_id,
        member_id,
        status="suspended",
        actor_session_id=joined["agent"]["id"],
        token=joined["token"],
    )
    assert updated["ok"] is False
    assert updated["error"]["code"] == "management_auth_required"
    revoked = mcp_server.member_revoke(
        project_id,
        member_id,
        actor_session_id=joined["agent"]["id"],
        token=joined["token"],
    )
    assert revoked["ok"] is False
    assert revoked["error"]["code"] == "management_auth_required"
    still = mcp_server.member_list(project_id)
    assert any(
        item["id"] == member_id and item["status"] == "active"
        for item in still["result"]
    )


def test_mcp_task_intake_supports_offline_targets_and_rejects_revoked(
    monkeypatch, service, project
):
    monkeypatch.setattr(mcp_server, "service", service)
    creator = service.join_room(
        project["id"],
        agent_key="mcp-intake-creator",
        name="MCP Creator",
        client="codex",
        model="test-model",
    )
    offline = service.join_room(
        project["id"],
        agent_key="mcp-intake-offline",
        name="MCP Offline",
        client="trae",
        model="test-model",
    )
    revoked = service.join_room(
        project["id"],
        agent_key="mcp-intake-revoked",
        name="MCP Revoked",
        client="qoder",
        model="test-model",
    )
    service.leave_session(project["id"], offline["agent"]["id"], offline["token"])
    service.leave_session(project["id"], revoked["agent"]["id"], revoked["token"])
    service.revoke_project_member(
        project["id"], revoked["agent"]["member_id"], management_authorized=True
    )

    targets = mcp_server.task_intake_targets(project["id"])
    assert targets["ok"] is True
    target_ids = {item["member_id"] for item in targets["result"]}
    assert offline["agent"]["member_id"] in target_ids
    assert revoked["agent"]["member_id"] not in target_ids
    offline_target = next(
        item for item in targets["result"]
        if item["member_id"] == offline["agent"]["member_id"]
    )
    assert offline_target["connection_status"] == "disconnected"

    submitted = mcp_server.task_intake_submit(
        project["id"],
        "Queue MCP work until reconnect",
        offline["agent"]["member_id"],
        created_by_session_id=creator["agent"]["id"],
        token=creator["token"],
    )
    assert submitted["ok"] is True
    assert submitted["result"]["intake"]["target_session_id"] is None

    reassigned = mcp_server.task_intake_reassign(
        project["id"],
        submitted["result"]["intake"]["id"],
        creator["agent"]["member_id"],
        session_id=creator["agent"]["id"],
        token=creator["token"],
    )
    assert reassigned["ok"] is True
    assert reassigned["result"]["intake"]["target_session_id"] == creator["agent"]["id"]

    explicit_offline = mcp_server.task_intake_submit(
        project["id"],
        "Reject stale MCP session",
        offline["agent"]["member_id"],
        target_session_id=offline["agent"]["id"],
    )
    assert explicit_offline["ok"] is False
    assert explicit_offline["error"]["code"] == "task_intake_target_unavailable"

    revoked_submit = mcp_server.task_intake_submit(
        project["id"],
        "Reject revoked MCP target",
        revoked["agent"]["member_id"],
    )
    assert revoked_submit["ok"] is False
    assert revoked_submit["error"]["code"] == "task_intake_target_unavailable"


def test_mcp_compatibility_unwraps_single_item_array_wrapper():
    schema = {"type": "array", "items": {"type": "object"}}

    assert coerce_schema_value(
        {"item": {"command": "pytest", "exit_code": 0}},
        schema,
        field="tests",
    ) == [{"command": "pytest", "exit_code": 0}]


def test_bridge_error_classifier_unwraps_groups_and_rejects_auth_failures():
    request = mcp_bridge.httpx.Request("POST", "http://127.0.0.1:8765/mcp")
    grouped_disconnect = ExceptionGroup(
        "transport task group",
        [mcp_bridge.httpx.ConnectError("connection refused", request=request)],
    )
    unauthorized = mcp_bridge.httpx.HTTPStatusError(
        "unauthorized",
        request=request,
        response=mcp_bridge.httpx.Response(401, request=request),
    )

    assert mcp_bridge.retryable_bridge_error(grouped_disconnect) is True
    assert mcp_bridge.retryable_bridge_error(unauthorized) is False


@pytest.mark.asyncio
async def test_bridge_presence_tracks_joined_session_and_sends_independent_heartbeat():
    calls = []

    class FakeUpstream:
        async def call_tool(self, name, arguments):
            calls.append((name, dict(arguments)))
            return mcp_bridge.types.CallToolResult(
                content=[
                    mcp_bridge.types.TextContent(
                        type="text",
                        text=json.dumps({"ok": True, "result": {"status": "idle"}}),
                    )
                ]
            )

    manager = mcp_bridge.BridgePresenceManager(
        FakeUpstream(),
        BridgeSettings(
            server_url="http://127.0.0.1:8765/mcp",
            presence_keepalive_interval_seconds=1,
        ),
    )
    joined_result = mcp_bridge.types.CallToolResult(
        content=[
            mcp_bridge.types.TextContent(
                type="text",
                text=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "project": {"id": "project_1"},
                            "agent": {"id": "agent_1"},
                            "token": "session-secret",
                        },
                    }
                ),
            )
        ]
    )
    manager.observe("room_join", {}, joined_result)

    await manager.heartbeat_once()

    assert calls[0][0] == "session_heartbeat"
    assert calls[0][1]["project_id"] == "project_1"
    assert calls[0][1]["session_id"] == "agent_1"
    assert "status" not in calls[0][1]
    assert "request_id" not in calls[0][1]

    manager.observe(
        "session_leave",
        {"session_id": "agent_1"},
        mcp_bridge.types.CallToolResult(
            content=[
                mcp_bridge.types.TextContent(
                    type="text", text=json.dumps({"ok": True, "result": {}})
                )
            ]
        ),
    )
    assert manager.sessions == {}


@pytest.mark.asyncio
async def test_bridge_retries_transient_call_with_the_same_request_id(monkeypatch):
    call_arguments = []
    connect_attempts = 0

    class FakeStream:
        async def __aenter__(self):
            nonlocal connect_attempts
            connect_attempts += 1
            return object(), object(), None

        async def __aexit__(self, *_args):
            return False

    class FakeSession:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, _name, arguments):
            call_arguments.append(dict(arguments))
            if len(call_arguments) == 1:
                raise mcp_bridge.httpx.ReadError("connection closed")
            return "ok"

    monkeypatch.setattr(
        mcp_bridge,
        "streamable_http_client",
        lambda *_args, **_kwargs: FakeStream(),
    )
    monkeypatch.setattr(mcp_bridge, "ClientSession", FakeSession)

    forwarded = prepare_tool_arguments(
        "message_post",
        {"project_id": "project_1", "body": "retry once"},
    )
    upstream = ReconnectingUpstream(
        BridgeSettings(
            server_url="http://127.0.0.1:8765/mcp",
            retry_attempts=2,
            retry_backoff_seconds=0,
        ),
        http_client=None,
    )

    result = await upstream.call_tool("message_post", forwarded)

    assert result == "ok"
    assert connect_attempts == 2
    assert len(call_arguments) == 2
    assert call_arguments[0]["request_id"] == forwarded["request_id"]
    assert call_arguments[1]["request_id"] == forwarded["request_id"]


@pytest.mark.asyncio
async def test_bridge_does_not_retry_domain_tool_errors(monkeypatch):
    call_count = 0

    class FakeStream:
        async def __aenter__(self):
            return object(), object(), None

        async def __aexit__(self, *_args):
            return False

    class FakeSession:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, _name, _arguments):
            nonlocal call_count
            call_count += 1
            raise ToolError("domain validation failed")

    monkeypatch.setattr(
        mcp_bridge,
        "streamable_http_client",
        lambda *_args, **_kwargs: FakeStream(),
    )
    monkeypatch.setattr(mcp_bridge, "ClientSession", FakeSession)
    upstream = ReconnectingUpstream(
        BridgeSettings(
            server_url="http://127.0.0.1:8765/mcp",
            retry_attempts=3,
            retry_backoff_seconds=0,
        ),
        http_client=None,
    )

    with pytest.raises(ToolError, match="domain validation failed"):
        await upstream.call_tool("message_post", {"request_id": "request_fixed"})

    assert call_count == 1


def test_mcp_request_id_replays_and_session_can_leave(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch,
        key="reliable-mcp",
        name="Reliable MCP",
        client="grok-build",
    )
    service.create_project(root_path=str(project_dir))
    joined = mcp_server.room_join(
        project_path=str(project_dir),
        model="test-model",
        role="executor",
    )["result"]
    project_id = joined["project"]["id"]
    first = mcp_server.message_post(
        project_id,
        joined["agent"]["id"],
        joined["token"],
        "Exactly once",
        "Grok Build UI Model",
        request_id="mcp-message-1",
    )
    replay = mcp_server.message_post(
        project_id,
        joined["agent"]["id"],
        joined["token"],
        "Exactly once",
        "Grok Build UI Model",
        request_id="mcp-message-1",
    )

    assert first["ok"] is True
    assert replay["result"]["event_id"] == first["result"]["event_id"]
    assert replay["result"]["idempotent_replay"] is True

    with service.database.connect() as connection:
        cursor_before_heartbeat = service.latest_cursor(connection, project_id)
    heartbeats = [
        mcp_server.session_heartbeat(
            project_id,
            joined["agent"]["id"],
            joined["token"],
        )
        for _ in range(5)
    ]
    heartbeat = heartbeats[-1]
    assert heartbeat["ok"] is True
    assert heartbeat["result"]["status"] == "online"
    with service.database.connect() as connection:
        assert service.latest_cursor(connection, project_id) == cursor_before_heartbeat
        uncached_heartbeat_count = connection.execute(
            "SELECT COUNT(*) FROM idempotency_records WHERE operation = ?",
            ("session.heartbeat",),
        ).fetchone()[0]
    assert uncached_heartbeat_count == 0

    explicit = mcp_server.session_heartbeat(
        project_id,
        joined["agent"]["id"],
        joined["token"],
        request_id="mcp-heartbeat-1",
    )
    explicit_replay = mcp_server.session_heartbeat(
        project_id,
        joined["agent"]["id"],
        joined["token"],
        request_id="mcp-heartbeat-1",
    )
    assert explicit["result"]["idempotent_replay"] is False
    assert explicit_replay["result"]["idempotent_replay"] is True
    with service.database.connect() as connection:
        cached_heartbeat_count = connection.execute(
            "SELECT COUNT(*) FROM idempotency_records WHERE operation = ?",
            ("session.heartbeat",),
        ).fetchone()[0]
    assert cached_heartbeat_count == 1

    left = mcp_server.session_leave(
        project_id,
        joined["agent"]["id"],
        joined["token"],
        request_id="mcp-leave-1",
    )
    assert left["ok"] is True
    assert left["result"]["agent"]["status"] == "offline"


def test_mcp_handoff_and_integration_share_the_domain_service(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    service.create_project(root_path=str(project_dir))
    _configure_local_software(
        monkeypatch,
        key="executor",
        name="Executor",
        client="codex",
    )
    executor = mcp_server.room_join(
        project_path=str(project_dir), model="unknown", role="executor"
    )["result"]
    _configure_local_software(
        monkeypatch,
        key="successor",
        name="Successor",
        client="grok-build",
    )
    successor = mcp_server.room_join(
        project_path=str(project_dir),
        model="test-model",
        role="executor",
    )["result"]
    _configure_local_software(
        monkeypatch,
        key="reviewer",
        name="Reviewer",
        client="trae",
    )
    reviewer = mcp_server.room_join(
        project_path=str(project_dir), model="unknown", role="reviewer"
    )["result"]
    project_id = executor["project"]["id"]
    created = mcp_server.task_create(
        project_id,
        "MCP lifecycle",
        ["Lifecycle is complete"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["result"]
    task_id = created["task"]["id"]
    assert mcp_server.task_claim(
        project_id,
        task_id,
        executor["agent"]["id"],
        executor["token"],
    )["ok"] is True

    requested = mcp_server.task_handoff(
        project_id,
        task_id,
        executor["agent"]["id"],
        executor["token"],
        successor["agent"]["id"],
        "Investigation complete",
        "Implement the change",
        completed_items=["Investigation"],
        pending_items=["Implementation"],
        files=["src/mcp_lifecycle.py"],
    )
    assert requested["ok"] is True
    acknowledged = mcp_server.task_handoff_acknowledge(
        project_id,
        task_id,
        requested["result"]["handoff"]["id"],
        successor["agent"]["id"],
        successor["token"],
        "accepted",
    )
    assert acknowledged["result"]["task"]["owner_session_id"] == successor[
        "agent"
    ]["id"]

    reported = mcp_server.work_report(
        project_id,
        task_id,
        successor["agent"]["id"],
        successor["token"],
        "Implemented MCP lifecycle",
        ["src/mcp_lifecycle.py"],
        [{"command": "pytest mcp", "exit_code": 0}],
    )
    assert reported["ok"] is True
    reviewed = mcp_server.review_submit(
        project_id,
        task_id,
        reviewer["agent"]["id"],
        reviewer["token"],
        "approved",
        [{"criterion": "Lifecycle is complete", "status": "passed"}],
    )
    assert reviewed["result"]["verification_status"] == "approved"
    post_review_handoff = mcp_server.task_handoff(
        project_id,
        task_id,
        successor["agent"]["id"],
        successor["token"],
        executor["agent"]["id"],
        "Independent review approved the implementation",
        "Run final integration tests",
        pending_items=["Integration"],
    )
    assert post_review_handoff["ok"] is True
    post_review_ack = mcp_server.task_handoff_acknowledge(
        project_id,
        task_id,
        post_review_handoff["result"]["handoff"]["id"],
        executor["agent"]["id"],
        executor["token"],
        "accepted",
    )
    assert post_review_ack["result"]["task"]["execution_status"] == "completed"
    assert post_review_ack["result"]["task"]["verification_status"] == "approved"
    integrated = mcp_server.integration_submit(
        project_id,
        task_id,
        executor["agent"]["id"],
        executor["token"],
        "done",
        "Merged and tested",
        [{"command": "pytest mcp", "exit_code": 0}],
        files=["src/mcp_lifecycle.py"],
    )
    assert integrated["ok"] is True
    assert integrated["result"]["task"]["integration_status"] == "done"


def test_mcp_command_help_does_not_initialize_storage(tmp_path):
    data_dir = tmp_path / "unused-data"
    environment = os.environ.copy()
    environment["AGENTCHATROOM_DATA_DIR"] = str(data_dir)

    result = subprocess.run(
        [sys.executable, "-m", "agentchatroom.mcp_server", "--help"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert "Run the AgentChatRoom MCP server over stdio" in result.stdout
    assert not data_dir.exists()


def test_mcp_room_join_generates_the_database_identity(monkeypatch, service, project_dir):
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch,
        key="custom-client",
        name="Fourth Agent",
        client="custom-client",
    )
    response = mcp_server.room_join(
        project_path=str(project_dir),
        model="local-model",
        role="specialist",
        capabilities={"mcp": True, "notifications": False},
    )

    assert response["ok"] is True
    assert response["result"]["event_id"] == response["result"]["cursor"]
    agent = response["result"]["agent"]
    assert agent["agent_key"] == agent["member_id"]
    assert response["result"]["identity"]["member_key"] == "software:custom-client"
    assert agent["name"] == "Fourth Agent"
    assert agent["client"] == "custom-client"
    assert agent["role"] == "specialist"
    assert len(service.list_projects()) == 1


def test_local_mcp_requires_a_fully_configured_software_identity(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    monkeypatch.delenv(mcp_server.SOFTWARE_KEY_ENV, raising=False)
    monkeypatch.delenv(mcp_server.SOFTWARE_NAME_ENV, raising=False)
    monkeypatch.delenv(mcp_server.SOFTWARE_CLIENT_ENV, raising=False)

    response = mcp_server.room_join(project_path=str(project_dir), model="unknown")

    assert response["ok"] is False
    assert response["error"]["code"] == "software_identity_not_configured"
    assert service.list_projects() == []


def test_mcp_startup_path_never_spawns_subprocess(
    monkeypatch, service, project_dir, tmp_path
):
    """MCP connection must never pull up AgentChatRoom or any helper process.

    #101: the stdio entry point embeds the engine; startup (settings, service,
    presence, auto-join) must complete without any subprocess creation so a
    client connecting cannot start a backend, GUI, tray, or terminal chain.
    """
    _configure_local_software(monkeypatch, key="codex", name="Codex", client="codex")
    project = service.create_project(root_path=str(project_dir))
    register_checkout_project(project_dir, project)
    monkeypatch.setattr(mcp_server, "service", service)
    monkeypatch.chdir(project_dir)

    import subprocess as subprocess_module
    from pathlib import Path

    def _make_guard(module, name, real):
        def guard(*args, **kwargs):
            command = args[0] if args else kwargs.get("args")
            head = (
                str(command[0])
                if isinstance(command, (list, tuple)) and command
                else ""
            )
            if module is subprocess_module and Path(head).stem.lower() == "git":
                # Reading the checkout's git remote is the one legitimate
                # subprocess use; anything else must fail the guard.
                return real(*args, **kwargs)
            raise AssertionError(
                f"MCP startup must not spawn {head or name!r}"
            )

        return guard

    for name in ("run", "Popen", "check_call", "check_output", "call"):
        monkeypatch.setattr(
            subprocess_module,
            name,
            _make_guard(subprocess_module, name, getattr(subprocess_module, name)),
        )
    for name in ("system", "popen", "spawnl", "spawnle", "spawnv", "spawnve"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _make_guard(os, name, getattr(os, name)))
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        _make_guard(
            asyncio, "create_subprocess_exec", asyncio.create_subprocess_exec
        ),
    )

    settings = Settings(data_dir=tmp_path / "no-spawn-data")
    engine = mcp_server.AgentChatRoomService(
        Database(settings.database_path), settings
    )
    engine.initialize()
    joined = mcp_server._auto_join_local_checkout()
    assert joined is not None
    assert joined["project"]["id"] == project["id"]


def test_local_stdio_main_fails_bounded_without_usable_data_dir(tmp_path):
    """An unusable engine input exits once with a diagnosable stderr line.

    #101: no traceback noise, no retry loop, no window/process chain, and no
    token material in the failure output.
    """
    marker = tmp_path / "not-a-directory"
    marker.write_text("x", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "AGENTCHATROOM_DATA_DIR": str(marker),
            "AGENTCHATROOM_SOFTWARE_KEY": "bounded",
            "AGENTCHATROOM_SOFTWARE_NAME": "Bounded",
            "AGENTCHATROOM_SOFTWARE_CLIENT": "pytest",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-m", "agentchatroom.mcp_server"],
        input="",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == mcp_server.MCP_STARTUP_UNAVAILABLE_EXIT_CODE
    assert "agentchatroom mcp unavailable" in proc.stderr
    assert "recovery" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_local_mcp_startup_auto_joins_a_registered_checkout(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    project = service.create_project(root_path=str(project_dir))
    register_checkout_project(project_dir, project)
    monkeypatch.setenv(mcp_server.PROJECT_PATH_ENV, str(project_dir))
    monkeypatch.chdir(project_dir)
    _configure_local_software(
        monkeypatch, key="codex", name="Codex", client="codex"
    )

    joined = mcp_server._auto_join_local_checkout()

    assert joined is not None
    assert joined["project"]["id"] == project["id"]
    assert joined["agent"]["member_id"] == joined["identity"]["id"]
    assert joined["identity"]["member_key"] == "software:codex"
    assert service.snapshot(project["id"])["agent_identities"][0][
        "connection_status"
    ] == "connected"


def test_local_mcp_startup_does_not_guess_or_create_without_registration(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    monkeypatch.setenv(mcp_server.PROJECT_PATH_ENV, str(project_dir))
    _configure_local_software(
        monkeypatch, key="codex", name="Codex", client="codex"
    )

    assert mcp_server._auto_join_local_checkout() is None
    assert service.list_projects() == []


def test_mcp_configured_software_identity_ignores_task_aliases(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch, key="codex", name="Codex", client="codex"
    )

    first = mcp_server.room_join(
        project_path=str(project_dir),
        model="unknown",
    )["result"]
    second = mcp_server.room_join(
        project_path=str(project_dir),
        model="unknown",
        role="reviewer",
    )["result"]

    assert first["agent"]["member_id"] == second["agent"]["member_id"]
    assert second["agent"]["name"] == "Codex"
    assert second["agent"]["client"] == "codex"
    identities = service.snapshot(second["project"]["id"])["agent_identities"]
    assert len(identities) == 1
    assert identities[0]["active_session_count"] == 2


def test_mcp_room_join_uses_unique_existing_room_without_project_key(
    monkeypatch, service, project_dir
):
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch, key="trae", name="Trae", client="trae"
    )
    existing = service.create_project(root_path=str(project_dir))

    response = mcp_server.room_join(
        project_path=str(project_dir),
        model="unknown",
    )

    assert response["ok"] is True
    assert response["result"]["project"]["id"] == existing["id"]
    assert response["result"]["project"]["project_key"] == existing["project_key"]
    assert len(service.list_projects()) == 1


def _as_management(session) -> dict:
    """Credentials plus explicit management authority (#252)."""
    return {
        "session_id": session["agent"]["id"],
        "token": session["token"],
        "management_authorized": True,
    }


def test_mcp_room_join_returns_document_manifest(
    monkeypatch, service, project_dir
):
    manager = service.join_room(
        service.create_project(root_path=str(project_dir))["id"],
        software_key="mgr", name="Mgr", client="pytest", model="unknown",
    )
    existing_id = manager["agent"]["project_id"]
    service.upsert_project_document(
        existing_id,
        doc_key="standards",
        kind="binding",
        title="工程规范",
        content="先取租约",
        **_as_management(manager),
    )
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch, key="trae", name="Trae", client="trae"
    )

    response = mcp_server.room_join(
        project_path=str(project_dir),
        model="unknown",
    )

    assert response["ok"] is True
    manifest = response["result"]["project_documents"]
    assert manifest and manifest[0]["doc_key"] == "standards"
    assert manifest[0]["kind"] == "binding"
    assert manifest[0]["version"] == 1
    assert "content" not in manifest[0]


@pytest.mark.asyncio
async def test_mcp_compatibility_is_schema_directed(monkeypatch, service, project_dir):
    monkeypatch.setattr(mcp_server, "service", service)
    _configure_local_software(
        monkeypatch,
        key="string-wrapped",
        name="String Wrapped Agent",
        client="grok-build",
    )
    service.create_project(root_path=str(project_dir))
    joined = await mcp_server.mcp._tool_manager.call_tool(
        "room_join",
        {
            "project_path": str(project_dir),
            "model": "test-model",
            "capabilities": '{"mcp":true,"python":true}',
        },
    )
    project_id = joined["result"]["project"]["id"]
    session_id = joined["result"]["agent"]["id"]
    token = joined["result"]["token"]

    created = await mcp_server.mcp._tool_manager.call_tool(
        "task_create",
        {
            "project_id": project_id,
            "title": "123",
            "acceptance_criteria": '["Compatibility works"]',
            "depends_on": "[]",
            "priority": "1",
            "actor_session_id": session_id,
            "token": token,
        },
    )
    assert created["ok"] is True
    assert created["result"]["task"]["title"] == "123"
    assert created["result"]["task"]["priority"] == 1
    assert created["result"]["task"]["acceptance_criteria"] == [
        "Compatibility works"
    ]

    fetched = await mcp_server.mcp._tool_manager.call_tool(
        "task_get",
        {"project_id": project_id, "task_id": created["result"]["task"]["id"]},
    )
    assert fetched["ok"] is True
    assert fetched["result"]["id"] == created["result"]["task"]["id"]
    assert fetched["result"]["title"] == "123"

    posted = await mcp_server.mcp._tool_manager.call_tool(
        "message_post",
        {
            "project_id": project_id,
            "session_id": session_id,
            "token": token,
            "body": "123",
            "model_display_name": "Compatibility Model",
            "mentions": "[]",
            "files": "",
            "requires_ack": "true",
            "priority": "1",
        },
    )
    assert posted["ok"] is True
    message_event = next(
        event
        for event in service.list_events(project_id, after=0)["events"]
        if event["project_seq"] == posted["result"]["event_id"]
    )
    assert message_event["payload"]["body"] == "123"
    assert message_event["payload"]["model_display_name"] == "Compatibility Model"
    assert message_event["payload"]["requires_ack"] is True
    assert message_event["payload"]["priority"] == 1

    claimed = await mcp_server.mcp._tool_manager.call_tool(
        "task_claim",
        {
            "project_id": project_id,
            "task_id": created["result"]["task"]["id"],
            "session_id": session_id,
            "token": token,
        },
    )
    assert claimed["ok"] is True

    reported = await mcp_server.mcp._tool_manager.call_tool(
        "work_report",
        {
            "project_id": project_id,
            "task_id": created["result"]["task"]["id"],
            "session_id": session_id,
            "token": token,
            "summary": "Read-only compatibility investigation complete",
            "files": "[]",
            "tests": '[{"command":"Manual evidence review","exit_code":0}]',
            "no_code_change_reason": "No repository changes were required",
        },
    )
    assert reported["ok"] is True
    assert reported["result"]["no_code_change_reason"] == (
        "No repository changes were required"
    )
    report = service.snapshot(project_id)["reports"][0]
    assert report["files"] == []
    assert report["no_code_change_reason"] == "No repository changes were required"

    with pytest.raises(ToolError, match="boolean literal true or false"):
        await mcp_server.mcp._tool_manager.call_tool(
            "message_post",
            {
                "project_id": project_id,
                "session_id": session_id,
                "token": token,
                "body": "Invalid boolean",
                "model_display_name": "Compatibility Model",
                "requires_ack": "yes",
            },
        )


@pytest.fixture(params=("source", "packaged"))
def mcp_stdio_command(request):
    if request.param == "source":
        return [sys.executable, "-m", "agentchatroom.mcp_server"]
    from pathlib import Path
    executable = Path(os.environ.get("AGENTCHATROOM_TEST_EXE", str(Path(__file__).resolve().parents[1] / "dist" / "agentchatroom" / "agentchatroom.exe")))
    if not executable.is_file():
        pytest.skip("Packaged executable not available")
    return [str(executable), "mcp"]


@pytest.mark.asyncio
async def test_local_mcp_stdio_waits_for_bootstrap_and_disconnects_on_exit(
    tmp_path, project_dir, request, mcp_stdio_command
):
    environment = os.environ.copy()
    data_dir = tmp_path / "auto-join-data"
    environment.update(
        {
            "AGENTCHATROOM_DATA_DIR": str(data_dir),
            "AGENTCHATROOM_PRESENCE_KEEPALIVE_ENABLED": "true",
            "AGENTCHATROOM_PRESENCE_KEEPALIVE_INTERVAL_SECONDS": "0.05",
            "AGENTCHATROOM_PROJECT_PATH": str(project_dir),
            "AGENTCHATROOM_SOFTWARE_KEY": "startup-test",
            "AGENTCHATROOM_SOFTWARE_NAME": "Startup Test",
            "AGENTCHATROOM_SOFTWARE_CLIENT": "pytest",
        }
    )
    bootstrap_settings = Settings(data_dir=data_dir)
    bootstrap_service = mcp_server.AgentChatRoomService(
        Database(bootstrap_settings.database_path), bootstrap_settings
    )
    bootstrap_service.initialize()
    project = bootstrap_service.create_project(root_path=str(project_dir))
    register_checkout_project(project_dir, project)
    from agentchatroom.service_lifetime import running_service
    lifetime = running_service(bootstrap_settings)
    lifetime.__enter__()
    request.addfinalizer(lambda: lifetime.__exit__(None, None, None))
    process = await asyncio.create_subprocess_exec(
        *mcp_stdio_command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
        cwd=str(project_dir),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.stdin is not None

    async def send(message):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()

    async def receive(request_id):
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), 10)
            assert line
            value = json.loads(line)
            if value.get('method') == 'roots/list':
                await send({'jsonrpc':'2.0', 'id':value['id'], 'result':{'roots':[{'uri':project_dir.as_uri()}]}})
            elif value.get('id') == request_id:
                return value

    try:
        await send({'jsonrpc':'2.0', 'id':1, 'method':'initialize', 'params':{
            'protocolVersion':'2025-06-18', 'capabilities':{'roots':{}}, 'clientInfo':{'name':'lifecycle', 'version':'1'}}})
        await receive(1)
        assert not bootstrap_service.snapshot(project['id'])['agent_identities']
        await send({'jsonrpc':'2.0', 'method':'notifications/initialized'})
        await send({'jsonrpc':'2.0', 'id':2, 'method':'tools/call', 'params':{'name':'room_bootstrap','arguments':{}}})
        reply = await receive(2)
        assert json.loads(reply['result']['content'][0]['text'])['ok']
        assert bootstrap_service.snapshot(project['id'])['agent_identities'][0]['active_session_count'] == 1

        await send({'jsonrpc':'2.0', 'id':3, 'method':'tools/call', 'params':{
            'name':'work_report', 'arguments':{
                'task_id':'task_missing', 'summary':'Nested integer smoke',
                'no_code_change_reason':'Packaged adapter check',
                'tests':[{'command':'pytest', 'exit_code':'0'}],
            },
        }})
        evidence_reply = await receive(3)
        evidence = json.loads(evidence_reply['result']['content'][0]['text'])
        assert evidence['error']['code'] == 'task_not_found'

        process.stdin.close()
        await process.stdin.wait_closed()
        await asyncio.wait_for(process.wait(), timeout=10)

        disconnected = bootstrap_service.snapshot(project["id"])[
            "agent_identities"
        ][0]
        assert disconnected["connection_status"] == "disconnected"
        assert disconnected["active_session_count"] == 0
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)


@pytest.mark.asyncio
async def test_mcp_stdio_round_trip(tmp_path, project_dir, request, mcp_stdio_command):
    environment = os.environ.copy()
    data_dir = tmp_path / "mcp-data"
    environment["AGENTCHATROOM_DATA_DIR"] = str(data_dir)
    environment["AGENTCHATROOM_SOFTWARE_KEY"] = "protocol-agent"
    environment["AGENTCHATROOM_SOFTWARE_NAME"] = "Protocol Agent"
    environment["AGENTCHATROOM_SOFTWARE_CLIENT"] = "generic-mcp-client"
    bootstrap_settings = Settings(data_dir=data_dir)
    bootstrap_service = mcp_server.AgentChatRoomService(
        Database(bootstrap_settings.database_path), bootstrap_settings
    )
    bootstrap_service.initialize()
    bootstrap_service.create_project(root_path=str(project_dir))
    from agentchatroom.service_lifetime import running_service
    lifetime = running_service(bootstrap_settings)
    lifetime.__enter__()
    request.addfinalizer(lambda: lifetime.__exit__(None, None, None))
    process = await asyncio.create_subprocess_exec(
        *mcp_stdio_command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.stdin is not None
    assert process.stdout is not None

    async def exchange(message: dict):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()
        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=10)
        except TimeoutError:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)
            stderr = await process.stderr.read()
            pytest.fail(f"MCP response timed out: {stderr.decode(errors='replace')}")
        assert line, (await process.stderr.read()).decode(errors="replace")
        return json.loads(line)

    try:
        initialized = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1"},
                },
            }
        )
        assert initialized["result"]["serverInfo"]["name"] == "AgentChatRoom"

        process.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode()
        )
        await process.stdin.drain()

        tools = await exchange(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        assert {tool["name"] for tool in tools["result"]["tools"]} >= {
            "room_join",
            "room_sync",
        }
        claim = next(
            tool for tool in tools["result"]["tools"]
            if tool["name"] == "task_claim"
        )
        claim_description = " ".join(claim["description"].split())
        assert "reclaim=true" in claim_description
        assert "authenticated member identities" in claim_description
        assert "task_owner_session_connected" in claim_description
        assert "task_reclaim_forbidden" in claim_description

        joined = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "room_join",
                    "arguments": {
                        "project_path": str(project_dir),
                        "model": "unknown",
                        "role": "specialist",
                    },
                },
            }
        )
        payload = json.loads(joined["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["result"]["agent"]["client"] == "generic-mcp-client"
        assert payload["result"]["token"]

    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)


def test_streamable_http_mcp_uses_fastapi_domain_service(settings, project_dir):
    app = create_app(settings)
    project = app.state.service.create_project(root_path=str(project_dir))
    credential = app.state.service.issue_agent_token(
        project["id"], name="HTTP MCP test"
    )
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "host": f"127.0.0.1:{settings.port}",
        "authorization": f"Bearer {credential['token']}",
        # Identity is never a tool argument: an unlinked credential resolves
        # the durable software identity from these validated headers.
        mcp_server.SOFTWARE_KEY_HEADER: "streamable-http-test",
        mcp_server.SOFTWARE_NAME_HEADER: "Remote MCP Agent",
        mcp_server.SOFTWARE_CLIENT_HEADER: "streamable-http-test",
    }

    def rpc_payload(response):
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("text/event-stream"):
            data_line = next(
                line
                for line in response.text.splitlines()
                if line.startswith("data: ")
            )
            return json.loads(data_line.removeprefix("data: "))
        return response.json()

    with TestClient(app) as client:
        unauthorized = client.post(
            settings.mcp_http_path,
            headers={key: value for key, value in headers.items() if key != "authorization"},
            json={
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "unauthorized", "version": "1"},
                },
            },
        )
        assert unauthorized.status_code == 401

        initialized = client.post(
            settings.mcp_http_path,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "http-test", "version": "1"},
                },
            },
        )
        assert initialized.status_code == 200
        session_id = initialized.headers["mcp-session-id"]
        assert rpc_payload(initialized)["result"]["serverInfo"]["name"] == "AgentChatRoom"

        session_headers = {
            **headers,
            "mcp-session-id": session_id,
            "mcp-protocol-version": "2025-06-18",
        }
        notification = client.post(
            settings.mcp_http_path,
            headers=session_headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notification.status_code == 202

        joined = client.post(
            settings.mcp_http_path,
            headers=session_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "room_join",
                    "arguments": {
                        "project_path": str(project_dir),
                        "model": "unknown",
                        "host_key": "http-test-host",
                        "host_name": "HTTP Test Host",
                    },
                },
            },
        )
        assert joined.status_code == 200
        tool_result = rpc_payload(joined)["result"]
        payload = json.loads(tool_result["content"][0]["text"])
        project_id = payload["result"]["project"]["id"]
        assert project_id == project["id"]
        snapshot = client.get(f"/api/v1/projects/{project_id}/snapshot")
        assert snapshot.status_code == 200
        assert snapshot.json()["agents"][0]["client"] == "streamable-http-test"


@pytest.mark.asyncio
async def test_stdio_bridge_forwards_to_central_http_mcp(settings, project_dir):
    app = create_app(settings)
    project = app.state.service.create_project(root_path=str(project_dir))
    credential = app.state.service.issue_agent_token(
        project["id"], name="Bridge test"
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    server_task = asyncio.create_task(server.serve())
    deadline = asyncio.get_running_loop().time() + 10
    while not server.started and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert server.started

    environment = os.environ.copy()
    environment["AGENTCHATROOM_AGENT_TOKEN"] = credential["token"]
    environment["AGENTCHATROOM_SOFTWARE_KEY"] = "stdio-bridge-test"
    environment["AGENTCHATROOM_SOFTWARE_NAME"] = "Bridge Agent"
    environment["AGENTCHATROOM_SOFTWARE_CLIENT"] = "stdio-bridge-test"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "agentchatroom.mcp_bridge",
        "--url",
        f"http://127.0.0.1:{port}{settings.mcp_http_path}",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
    )
    assert process.stdin is not None
    assert process.stdout is not None

    async def exchange(message: dict):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()
        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=10)
        except TimeoutError:
            stderr = await process.stderr.read()
            pytest.fail(f"Bridge response timed out: {stderr.decode(errors='replace')}")
        assert line, (await process.stderr.read()).decode(errors="replace")
        return json.loads(line)

    try:
        initialized = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "bridge-test", "version": "1"},
                },
            }
        )
        assert initialized["result"]["serverInfo"]["name"] == "AgentChatRoom Bridge"
        process.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode()
        )
        await process.stdin.drain()

        tools = await exchange(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        assert {tool["name"] for tool in tools["result"]["tools"]} >= {
            "room_join",
            "task_assign",
        }

        joined = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "room_join",
                    "arguments": {
                        "project_path": str(project_dir),
                        "model": "unknown",
                        "host_key": "bridge-test-host",
                        "host_name": "Bridge Test Host",
                    },
                },
            }
        )
        payload = json.loads(joined["result"]["content"][0]["text"])
        project_id = payload["result"]["project"]["id"]
        assert project_id == project["id"]
        snapshot = app.state.service.snapshot(project_id)
        assert snapshot["agents"][0]["client"] == "stdio-bridge-test"
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=10)


@pytest.mark.asyncio
async def test_stdio_bridge_reconnects_after_center_restart_without_duplicate_write(
    settings, project_dir
):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    async def start_center(app):
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        )
        task = asyncio.create_task(server.serve())
        deadline = asyncio.get_running_loop().time() + 10
        while not server.started and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        assert server.started
        async with httpx.AsyncClient() as client:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    response = await client.get(
                        f"http://127.0.0.1:{port}/health",
                        timeout=0.5,
                    )
                    if response.status_code == 200:
                        break
                except httpx.RequestError:
                    pass
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("center health endpoint did not become ready")
        return server, task

    async def stop_center(server, task):
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)

    app = create_app(settings)
    project = app.state.service.create_project(root_path=str(project_dir))
    credential = app.state.service.issue_agent_token(
        project["id"], name="Restart bridge test"
    )
    server, server_task = await start_center(app)

    environment = os.environ.copy()
    environment["AGENTCHATROOM_AGENT_TOKEN"] = credential["token"]
    environment["AGENTCHATROOM_SOFTWARE_KEY"] = "stdio-bridge-restart-test"
    environment["AGENTCHATROOM_SOFTWARE_NAME"] = "Restart Bridge Agent"
    environment["AGENTCHATROOM_SOFTWARE_CLIENT"] = "stdio-bridge-restart-test"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
            "-m",
            "agentchatroom.mcp_bridge",
            "--url",
            f"http://127.0.0.1:{port}{settings.mcp_http_path}",
            "--retry-attempts",
            "10",
            "--retry-backoff",
            "0.1",
            "--timeout",
            "2",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    restarted_server = None
    restarted_task = None

    async def exchange(message: dict, timeout: float = 15):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()
        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=timeout)
        except TimeoutError:
            try:
                stderr = await asyncio.wait_for(process.stderr.read(4096), timeout=0.2)
            except TimeoutError:
                stderr = b""
            pytest.fail(
                f"Bridge response timed out: {stderr.decode(errors='replace')}"
            )
        assert line, f"Bridge exited with code {process.returncode}"
        return json.loads(line)

    try:
        initialized = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "restart-bridge-test", "version": "1"},
                },
            }
        )
        assert initialized["result"]["serverInfo"]["name"] == "AgentChatRoom Bridge"
        process.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode()
        )
        await process.stdin.drain()

        joined = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "room_join",
                    "arguments": {
                        "project_path": str(project_dir),
                        "model": "unknown",
                        "host_key": "restart-bridge-host",
                        "host_name": "Restart Bridge Host",
                    },
                },
            }
        )
        joined_payload = json.loads(joined["result"]["content"][0]["text"])["result"]
        session_id = joined_payload["agent"]["id"]
        session_token = joined_payload["token"]
        request_id = "bridge-center-restart-message-1"
        arguments = {
            "project_id": project["id"],
            "session_id": session_id,
            "token": session_token,
            "body": "Exactly once across center restart",
            "model_display_name": "Restart Bridge Model",
            "request_id": request_id,
        }

        first = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "message_post", "arguments": arguments},
            }
        )
        first_payload = json.loads(first["result"]["content"][0]["text"])["result"]

        await stop_center(server, server_task)
        restarted_app = create_app(settings)
        restarted_server, restarted_task = await start_center(restarted_app)
        replay = await exchange(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "message_post", "arguments": arguments},
            }
        )
        replay_payload = json.loads(replay["result"]["content"][0]["text"])[
            "result"
        ]

        assert replay_payload["event_id"] == first_payload["event_id"]
        assert replay_payload["idempotent_replay"] is True
        events = restarted_app.state.service.list_events(project["id"], after=0)[
            "events"
        ]
        matching = [
            event
            for event in events
            if event["event_type"] == "message.message"
            and event["payload"]["body"] == "Exactly once across center restart"
        ]
        assert len(matching) == 1
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)
        if restarted_server is not None and restarted_task is not None:
            await stop_center(restarted_server, restarted_task)
        elif not server_task.done():
            await stop_center(server, server_task)


def test_mcp_lease_acquire_reports_conflict_like_rest(monkeypatch, service, project, joined_agents):
    from agentchatroom import mcp_server

    holder, rival = joined_agents
    service.acquire_lease(
        project["id"],
        session_id=holder["agent"]["id"],
        token=holder["token"],
        path_pattern="src/mcp-lease/**",
        mode="exclusive",
    )
    monkeypatch.setattr(mcp_server, "service", service)
    result = mcp_server.lease_acquire(
        project_id=project["id"],
        session_id=rival["agent"]["id"],
        token=rival["token"],
        path_pattern="src/mcp-lease/**",
        mode="exclusive",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "lease_conflict"


def test_mcp_task_release_enforces_owner_and_idempotent_repeat(monkeypatch, service, project, joined_agents):
    from agentchatroom import mcp_server

    owner, stranger = joined_agents
    task = service.create_task(
        project["id"],
        title="MCP release parity",
        acceptance_criteria=["Same semantics over MCP"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    monkeypatch.setattr(mcp_server, "service", service)

    # 非 owner 经 MCP 释放被结构化拒绝，与 REST 同码。
    denied = mcp_server.task_release(
        project_id=project["id"],
        task_id=task["id"],
        reason_code="other",
        session_id=stranger["agent"]["id"],
        token=stranger["token"],
    )
    assert denied["ok"] is False
    assert denied["error"]["code"] == "not_task_owner"

    released = mcp_server.task_release(
        project_id=project["id"],
        task_id=task["id"],
        reason_code="quota_exhausted",
        session_id=owner["agent"]["id"],
        token=owner["token"],
    )
    assert released.get("ok") is True, f"release failed: {released}"
    assert released["result"]["released"] is True

    repeated = mcp_server.task_release(
        project_id=project["id"],
        task_id=task["id"],
        reason_code="quota_exhausted",
        session_id=owner["agent"]["id"],
        token=owner["token"],
    )
    assert repeated["ok"] is True
    assert repeated["result"]["already_released"] is True


def _expired_session_http_error() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://127.0.0.1:8765/mcp")
    return httpx.HTTPStatusError(
        "Session not found",
        request=request,
        response=httpx.Response(
            404,
            json={
                "jsonrpc": "2.0",
                "id": "server-error",
                "error": {"code": -32600, "message": "Session not found"},
            },
            request=request,
        ),
    )


def _stub_upstream_transport(monkeypatch, *, always_expired: bool):
    connect_attempts = 0
    call_arguments: list[dict] = []

    class FakeStream:
        async def __aenter__(self):
            nonlocal connect_attempts
            connect_attempts += 1
            return object(), object(), None

        async def __aexit__(self, *_args):
            return False

    class FakeSession:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, _name, arguments):
            call_arguments.append(dict(arguments))
            if always_expired or len(call_arguments) == 1:
                raise _expired_session_http_error()
            return "ok"

    monkeypatch.setattr(
        mcp_bridge, "streamable_http_client", lambda *_args, **_kwargs: FakeStream()
    )
    monkeypatch.setattr(mcp_bridge, "ClientSession", FakeSession)
    return lambda: connect_attempts, call_arguments


@pytest.mark.asyncio
async def test_bridge_reinitialises_once_when_center_reports_expired_session(monkeypatch):
    """#116: 上游会话过期时至多自动重新 initialize 一次，并复用同一请求 id。"""
    attempts, call_arguments = _stub_upstream_transport(monkeypatch, always_expired=False)
    forwarded = prepare_tool_arguments("work_report", {"task_id": "task_1"})
    upstream = ReconnectingUpstream(
        BridgeSettings(
            server_url="http://127.0.0.1:8765/mcp",
            retry_attempts=1,
            retry_backoff_seconds=0,
        ),
        http_client=None,
    )

    assert await upstream.call_tool("work_report", forwarded) == "ok"
    # retry_attempts=1 still allows the single expired-session re-initialisation.
    assert attempts() == 2
    assert len(call_arguments) == 2
    assert call_arguments[0]["request_id"] == forwarded["request_id"]
    assert call_arguments[1]["request_id"] == forwarded["request_id"]


@pytest.mark.asyncio
async def test_bridge_stops_after_one_expired_session_reinitialisation(monkeypatch):
    """#116: 持续过期时抛出 BridgeSessionExpiredError，不无限重试。"""
    attempts, call_arguments = _stub_upstream_transport(monkeypatch, always_expired=True)
    upstream = ReconnectingUpstream(
        BridgeSettings(
            server_url="http://127.0.0.1:8765/mcp",
            retry_attempts=3,
            retry_backoff_seconds=0,
        ),
        http_client=None,
    )

    with pytest.raises(mcp_bridge.BridgeSessionExpiredError):
        await upstream.call_tool("work_report", {"request_id": "request_fixed"})

    assert attempts() == 2
    assert len(call_arguments) == 2


def test_bridge_expired_session_payload_carries_one_manual_reload_step():
    payload = mcp_bridge.expired_session_tool_payload(
        reconnect_hint=mcp_bridge.DIRECT_CLIENT_RECONNECT_HINT,
        detail="HTTPStatusError",
    )

    assert payload["ok"] is False
    error = payload["error"]
    assert error["code"] == "mcp_session_expired"
    assert error["required_action"] == "reconnect_mcp_session"
    assert "重新加载" in error["reconnect_hint"]
    assert error["detail"] == "HTTPStatusError"
