# audit-allow-file:windows_absolute_path,unix_user_home
from __future__ import annotations

import subprocess
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from agentchatroom.errors import DomainError
from agentchatroom.services import parse_time, patterns_overlap, utc_now


def test_project_identity_is_idempotent(service, project_dir):
    first = service.create_project(root_path=str(project_dir), name="One")
    second = service.create_project(root_path=str(project_dir), name="Two")
    assert first["id"] == second["id"]
    assert len(service.list_projects()) == 1


def test_request_id_replays_write_without_duplicate_event(
    service, project, joined_agents
):
    executor, _reviewer = joined_agents
    first = service.post_message(
        project["id"],
        body="Reliable message",
        session_id=executor["agent"]["id"],
        token=executor["token"],
        model_display_name="Model A",
        request_id="request-message-1",
    )
    replay = service.post_message(
        project["id"],
        body="Reliable message",
        session_id=executor["agent"]["id"],
        token=executor["token"],
        model_display_name="Model A",
        request_id="request-message-1",
    )

    assert first["event_id"] == replay["event_id"]
    assert first["idempotent_replay"] is False
    assert replay["idempotent_replay"] is True
    assert len(
        [
            event
            for event in service.list_events(project["id"])["events"]
            if event["event_type"] == "message.message"
        ]
    ) == 1

    with pytest.raises(DomainError) as failure:
        service.post_message(
            project["id"],
            body="Different message",
            session_id=executor["agent"]["id"],
            token=executor["token"],
            model_display_name="Model A",
            request_id="request-message-1",
        )
    assert failure.value.code == "idempotency_conflict"


def test_session_leave_releases_leases_and_closes_token(
    service, project, joined_agents
):
    executor, _reviewer = joined_agents
    lease = service.acquire_lease(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        path_pattern="src/**",
    )["lease"]

    left = service.leave_session(
        project["id"],
        executor["agent"]["id"],
        executor["token"],
        request_id="request-leave-1",
    )
    replay = service.leave_session(
        project["id"],
        executor["agent"]["id"],
        executor["token"],
        request_id="request-leave-1",
    )

    assert left["agent"]["status"] == "offline"
    assert left["agent"]["left_at"] is not None
    assert left["released_lease_ids"] == [lease["id"]]
    assert replay["event_id"] == left["event_id"]
    assert replay["idempotent_replay"] is True
    historical = next(
        item
        for item in service.list_leases(project["id"], include_inactive=True)
        if item["id"] == lease["id"]
    )
    assert historical["released_at"] is not None

    with pytest.raises(DomainError) as failure:
        service.post_message(
            project["id"],
            body="Should be rejected",
            session_id=executor["agent"]["id"],
            token=executor["token"],
            model_display_name="Model A",
        )
    assert failure.value.code == "session_closed"


def test_software_identity_supports_parallel_sessions(service, project):
    first = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex Coordinator",
        client="codex",
        model="unknown",
        role="coordinator",
    )
    second = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex Coordinator",
        client="codex",
        model="codex-ui-model",
        role="coordinator",
    )

    snapshot = service.snapshot(project["id"])
    assert len(snapshot["agents"]) == 2
    assert len(snapshot["agent_identities"]) == 1
    identity = snapshot["agent_identities"][0]
    assert identity["agent_key"] == second["agent"]["member_id"]
    assert first["agent"]["member_id"] == second["agent"]["member_id"]
    assert identity["session_count"] == 2
    assert identity["active_session_count"] == 2
    assert identity["connection_status"] == "connected"
    assert identity["status"] == "online"
    assert identity["models"] == ["codex-ui-model", "unknown"]
    first_session = next(
        item for item in snapshot["agents"] if item["id"] == first["agent"]["id"]
    )
    assert first_session["left_at"] is None

    service.leave_session(
        project["id"], second["agent"]["id"], second["token"]
    )
    still_connected = service.snapshot(project["id"])["agent_identities"][0]
    assert still_connected["active_session_count"] == 1
    assert still_connected["connection_status"] == "connected"

    service.leave_session(project["id"], first["agent"]["id"], first["token"])
    disconnected = service.snapshot(project["id"])["agent_identities"][0]
    assert disconnected["active_session_count"] == 0
    assert disconnected["connection_status"] == "disconnected"


def test_revoked_member_is_kept_in_history_but_removed_from_current_roster(
    service, project
):
    online = service.join_room(
        project["id"],
        agent_key="online-main",
        name="Online Agent",
        client="codex",
        model="unknown",
    )
    offline = service.join_room(
        project["id"],
        agent_key="offline-main",
        name="Offline Agent",
        client="trae",
        model="unknown",
    )
    revoked = service.join_room(
        project["id"],
        agent_key="revoked-main",
        name="Revoked Agent",
        client="qoder",
        model="unknown",
    )
    service.leave_session(project["id"], offline["agent"]["id"], offline["token"])
    service.leave_session(project["id"], revoked["agent"]["id"], revoked["token"])
    service.revoke_project_member(
        project["id"], revoked["agent"]["member_id"], management_authorized=True
    )

    snapshot = service.snapshot(project["id"])
    identities = {item["member_id"]: item for item in snapshot["agent_identities"]}
    assert len(snapshot["agents"]) == 3
    assert set(identities) == {
        online["agent"]["member_id"],
        offline["agent"]["member_id"],
    }
    assert identities[online["agent"]["member_id"]]["connection_status"] == "connected"
    assert identities[offline["agent"]["member_id"]]["connection_status"] == "disconnected"
    assert all(item["member_status"] != "revoked" for item in identities.values())

    members = service.list_project_members(project["id"])
    revoked_member = next(
        item for item in members if item["id"] == revoked["agent"]["member_id"]
    )
    assert revoked_member["status"] == "revoked"
    assert revoked_member["session_count"] == 1
    targets = service.list_task_intake_targets(project["id"])
    # Both members remain joined. Sort by name, independent of transport state.
    assert all(item["membership_status"] == "joined" for item in targets)
    assert [item["member_id"] for item in targets] == [
        offline["agent"]["member_id"],
        online["agent"]["member_id"],
    ]
    service.leave_session(project["id"], online["agent"]["id"], online["token"])
    assert [item["member_id"] for item in service.list_task_intake_targets(project["id"])] == [
        item["member_id"] for item in targets
    ]


def test_same_name_with_different_software_key_is_rejected(service, project):
    """#139: a joining agent may not mint a second same-name active member."""
    service.join_room(
        project["id"],
        agent_key="opencode-main",
        name="OpenCode",
        client="opencode",
        model="unknown",
    )
    with pytest.raises(DomainError) as conflict:
        service.join_room(
            project["id"],
            agent_key="stray-install",
            software_key="opencode-1a78f00cc743",
            name="OpenCode",
            client="opencode",
            model="unknown",
        )
    assert conflict.value.code == "software_identity_name_conflict"

    # Same identity (same key) keeps supporting parallel sessions.
    parallel = service.join_room(
        project["id"],
        agent_key="opencode-parallel",
        software_key="opencode",
        name="OpenCode",
        client="opencode",
        model="codex-ui-model",
    )
    members = service.list_project_members(project["id"])
    opencode_members = [item for item in members if item["name"] == "OpenCode"]
    assert len(opencode_members) == 1
    assert parallel["agent"]["member_id"] == opencode_members[0]["id"]

    # Name matching is case/whitespace insensitive on the server side too.
    with pytest.raises(DomainError) as spaced:
        service.join_room(
            project["id"],
            agent_key="spaced-alias",
            software_key="another-key",
            name="  opencode ",
            client="opencode",
            model="unknown",
        )
    assert spaced.value.code == "software_identity_name_conflict"


def test_same_name_join_is_allowed_after_old_member_is_revoked(service, project):
    """A revoked member's name no longer blocks a new software identity (#139)."""
    first = service.join_room(
        project["id"],
        agent_key="legacy-install",
        name="OpenCode",
        client="opencode",
        model="unknown",
    )
    service.revoke_project_member(
        project["id"], first["agent"]["member_id"], management_authorized=True
    )
    replacement = service.join_room(
        project["id"],
        agent_key="fresh-install",
        software_key="opencode-v2",
        name="OpenCode",
        client="opencode",
        model="unknown",
    )
    members = service.list_project_members(project["id"])
    statuses = {item["id"]: item["status"] for item in members}
    assert statuses[first["agent"]["member_id"]] == "revoked"
    assert statuses[replacement["agent"]["member_id"]] == "active"
    assert len(members) == 2


def test_startup_purge_removes_stale_credentials(service, project):
    """#147：启动维护清理已过期与已吊销的失效 Token，保留有效凭据。"""
    kept = service.issue_agent_token(
        project["id"],
        name="kept",
        permissions=["room:join"],
        expires_in_seconds=3600,
    )
    revoked = service.issue_agent_token(
        project["id"],
        name="revoked",
        permissions=["room:join"],
        expires_in_seconds=3600,
    )
    service.revoke_agent_token(project["id"], revoked["credential"]["id"])
    expired = service.issue_agent_token(
        project["id"],
        name="expired",
        permissions=["room:join"],
        expires_in_seconds=3600,
    )
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_credentials SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (expired["credential"]["id"],),
        )

    service._purge_stale_credentials()

    names = {item["name"] for item in service.list_agent_tokens(project["id"])}
    assert names == {"kept"}


def test_issue_agent_token_ttl_validates_zero_negative_and_bounds(service, project):
    for invalid in (0, -1):
        with pytest.raises(DomainError) as failure:
            service.issue_agent_token(
                project["id"],
                name=f"invalid-{invalid}",
                permissions=["room:read"],
                expires_in_seconds=invalid,
            )
        assert failure.value.code == "invalid_agent_token_ttl"
        assert failure.value.status_code == 400

    issued_min = service.issue_agent_token(
        project["id"],
        name="ttl-min",
        permissions=["room:read"],
        expires_in_seconds=300,
    )
    assert issued_min["credential"]["id"]

    maximum = service.settings.max_agent_token_ttl_seconds
    issued_max = service.issue_agent_token(
        project["id"],
        name="ttl-max",
        permissions=["room:read"],
        expires_in_seconds=maximum,
    )
    assert issued_max["credential"]["id"]

    with pytest.raises(DomainError) as over_max:
        service.issue_agent_token(
            project["id"],
            name="ttl-over-max",
            permissions=["room:read"],
            expires_in_seconds=maximum + 1,
        )
    assert over_max.value.code == "invalid_agent_token_ttl"


def test_rotate_agent_token_ttl_validates_zero_negative_and_bounds(service, project):
    issued = service.issue_agent_token(
        project["id"],
        name="rotate-ttl-base",
        permissions=["room:read"],
        expires_in_seconds=3600,
    )
    credential_id = issued["credential"]["id"]

    for invalid in (0, -1):
        with pytest.raises(DomainError) as failure:
            service.rotate_agent_token(
                project["id"],
                credential_id,
                expires_in_seconds=invalid,
            )
        assert failure.value.code == "invalid_agent_token_ttl"
        assert failure.value.status_code == 400

    rotated_min = service.rotate_agent_token(
        project["id"],
        credential_id,
        expires_in_seconds=300,
    )
    credential_id = rotated_min["credential"]["id"]

    maximum = service.settings.max_agent_token_ttl_seconds
    rotated_max = service.rotate_agent_token(
        project["id"],
        credential_id,
        expires_in_seconds=maximum,
    )
    credential_id = rotated_max["credential"]["id"]

    with pytest.raises(DomainError) as over_max:
        service.rotate_agent_token(
            project["id"],
            credential_id,
            expires_in_seconds=maximum + 1,
        )
    assert over_max.value.code == "invalid_agent_token_ttl"


def test_agent_key_aliases_cannot_create_another_software_identity(service, project):
    first = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
        role="executor",
    )
    second = service.join_room(
        project["id"],
        agent_key="codex-review-main",
        name="Codex Review",
        client="codex",
        model="unknown",
        role="reviewer",
    )

    identities = service.snapshot(project["id"])["agent_identities"]
    assert len(identities) == 1
    assert first["agent"]["member_id"] == second["agent"]["member_id"]
    assert identities[0]["name"] == "Codex"
    assert identities[0]["active_session_count"] == 2


def test_parallel_same_identity_session_does_not_transfer_task_or_lease(service, project):
    first = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )
    task = service.create_task(
        project["id"],
        title="Continue after reconnect",
        acceptance_criteria=["Ownership and lease survive reconnect"],
        actor_session_id=first["agent"]["id"],
        token=first["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], first["agent"]["id"], first["token"]
    )
    lease = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        task_id=task["id"],
        path_pattern="src/identity.py",
    )["lease"]

    second = service.join_room(
        project["id"],
        agent_key="codex-runtime-check",
        name="Codex Runtime Check",
        client="codex",
        model="unknown",
        role="reviewer",
    )

    assert "replaced" not in second
    snapshot = service.snapshot(project["id"])
    stored_task = next(item for item in snapshot["tasks"] if item["id"] == task["id"])
    stored_lease = next(item for item in snapshot["leases"] if item["id"] == lease["id"])
    assert stored_task["owner_session_id"] == first["agent"]["id"]
    assert stored_lease["session_id"] == first["agent"]["id"]

    with pytest.raises(DomainError) as connected:
        service.claim_task(
            project["id"], task["id"], second["agent"]["id"], second["token"],
            reclaim=True,
        )
    assert connected.value.code == "task_owner_session_connected"


def test_explicit_reclaim_recovers_unfinished_task_from_closed_identity_session(
    service, project
):
    first = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )
    task = service.create_task(
        project["id"],
        title="Resume after explicit disconnect",
        acceptance_criteria=["The software identity keeps unfinished work"],
        actor_session_id=first["agent"]["id"],
        token=first["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], first["agent"]["id"], first["token"]
    )
    service.update_task(
        project["id"],
        task["id"],
        status="in_progress",
        session_id=first["agent"]["id"],
        token=first["token"],
    )
    service.leave_session(project["id"], first["agent"]["id"], first["token"])

    second = service.join_room(
        project["id"],
        agent_key="runtime-check-main",
        name="Runtime Check",
        client="codex",
        model="unknown",
        role="reviewer",
    )

    assert "replaced" not in second
    reclaimed = service.claim_task(
        project["id"], task["id"], second["agent"]["id"], second["token"],
        reclaim=True,
    )
    assert reclaimed["event_id"] is not None
    stored_task = next(
        item for item in service.snapshot(project["id"])["tasks"] if item["id"] == task["id"]
    )
    assert stored_task["owner_session_id"] == second["agent"]["id"]


def test_blocked_task_same_identity_reclaim_after_disconnect(service, project):
    """#173: blocked tasks are reclaimable like claimed/in_progress when owner is gone."""
    first = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )
    task = service.create_task(
        project["id"],
        title="Blocked then reclaimed",
        acceptance_criteria=["Blocked is unfinished execution work"],
        actor_session_id=first["agent"]["id"],
        token=first["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], first["agent"]["id"], first["token"]
    )
    service.update_task(
        project["id"],
        task["id"],
        status="blocked",
        blocker_reason="Waiting on upstream",
        session_id=first["agent"]["id"],
        token=first["token"],
    )
    lease = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        task_id=task["id"],
        path_pattern="src/blocked.py",
    )["lease"]

    second = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex recovery",
        client="codex",
        model="unknown",
    )
    foreign = service.join_room(
        project["id"],
        agent_key="other-main",
        name="Other",
        client="qoder",
        model="unknown",
    )

    # Owner still connected: ordinary reclaim rejects and points to explicit
    # same-identity takeover instead of implying an indefinitely bounded wait.
    with pytest.raises(DomainError) as connected:
        service.claim_task(
            project["id"],
            task["id"],
            second["agent"]["id"],
            second["token"],
            reclaim=True,
        )
    assert connected.value.code == "task_owner_session_connected"
    assert connected.value.details["retry_after_seconds"] >= 1
    assert (
        connected.value.details["required_action"]
        == "restore_owner_or_explicit_takeover"
    )
    assert connected.value.details["explicit_takeover"] == "task_claim(takeover=true)"

    # Different software identity: always forbidden.
    with pytest.raises(DomainError) as foreign_denied:
        service.claim_task(
            project["id"],
            task["id"],
            foreign["agent"]["id"],
            foreign["token"],
            reclaim=True,
        )
    assert foreign_denied.value.code == "task_reclaim_forbidden"

    # Owner transport gone: same identity reclaims blocked task + lease + event.
    service.transport_liveness_check = lambda project_id, session_id: (
        "gone" if session_id == first["agent"]["id"] else "unknown"
    )
    reclaimed = service.claim_task(
        project["id"],
        task["id"],
        second["agent"]["id"],
        second["token"],
        reclaim=True,
    )
    assert reclaimed["task"]["owner_session_id"] == second["agent"]["id"]
    assert reclaimed["task"]["execution_status"] == "blocked"
    assert reclaimed["event_id"] is not None

    events = service.list_events(project["id"], after=0)["events"]
    reclaim_events = [
        e for e in events if e["event_type"] == "task.reclaimed"
    ]
    assert len(reclaim_events) == 1
    assert reclaim_events[0]["payload"]["execution_status"] == "blocked"
    assert lease["id"] in reclaim_events[0]["payload"]["transferred_lease_ids"]

    stored_lease = next(
        item
        for item in service.snapshot(project["id"])["leases"]
        if item["id"] == lease["id"]
    )
    assert stored_lease["session_id"] == second["agent"]["id"]


def test_different_software_clients_have_distinct_identities(service, project):
    codex = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )
    trae = service.join_room(
        project["id"],
        agent_key="trae-main",
        name="Trae",
        client="trae",
        model="unknown",
    )
    identities = service.snapshot(project["id"])["agent_identities"]
    assert len(identities) == 2
    assert codex["agent"]["member_id"] != trae["agent"]["member_id"]


def test_unbound_legacy_sessions_remain_in_audit_but_not_the_software_roster(
    service, project
):
    joined = service.join_room(
        project["id"],
        agent_key="legacy-main",
        name="Legacy",
        client="legacy-client",
        model="unknown",
    )
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_sessions SET member_id = NULL, agent_key = '' WHERE id = ?",
            (joined["agent"]["id"],),
        )

    snapshot = service.snapshot(project["id"])
    assert len(snapshot["agents"]) == 1
    assert snapshot["agent_identities"] == []


@pytest.mark.parametrize(
    ("model", "error_code"),
    [
        ("", "invalid_agent_model"),
    ],
)
def test_join_room_requires_model_code(service, project, model, error_code):
    with pytest.raises(DomainError) as failure:
        service.join_room(
            project["id"],
            agent_key="",
            name="Agent",
            client="generic",
            model=model,
        )

    assert failure.value.code == error_code


def test_agent_token_host_workspace_and_remote_session_flow(service, project):
    issued = service.issue_agent_token(
        project["id"],
        name="Remote coding agents",
        permissions=["room:join", "room:read", "task:write"],
        expires_in_seconds=3600,
    )
    credential = issued["credential"]
    token = issued["token"]
    assert token.startswith(f"acr.{credential['id']}.")
    assert "token_hash" not in credential
    assert credential["active"] is True

    first_workspace = service.register_workspace(
        project["id"],
        host_key="host-fingerprint-1",
        host_name="Developer PC",
        local_path="D:/work/project",
        branch="main",
    )
    repeated_workspace = service.register_workspace(
        project["id"],
        host_key="host-fingerprint-1",
        host_name="Developer PC",
        local_path="D:/work/project",
        branch="feature",
    )
    assert repeated_workspace["host"]["id"] == first_workspace["host"]["id"]
    assert (
        repeated_workspace["workspace"]["id"]
        == first_workspace["workspace"]["id"]
    )
    assert repeated_workspace["workspace"]["branch"] == "feature"

    joined = service.join_remote_room(
        project["id"],
        agent_token=token,
        host_key="host-fingerprint-1",
        host_name="Developer PC",
        workspace_path="D:/work/project",
        agent_key="remote-codex-main",
        name="Remote Codex",
        client="codex",
        model="test-model",
        branch="feature",
        capabilities={"mcp": True},
    )
    assert joined["agent"]["credential_id"] == credential["id"]
    assert joined["agent"]["host_id"] == first_workspace["host"]["id"]
    assert joined["agent"]["workspace_id"] == first_workspace["workspace"]["id"]
    assert joined["workspace"]["display_path"] == "D:/work/project"

    listed_tokens = service.list_agent_tokens(project["id"])
    assert listed_tokens[0]["id"] == credential["id"]
    assert "token" not in listed_tokens[0]
    assert "token_hash" not in listed_tokens[0]
    serialized_events = str(service.list_events(project["id"], after=0)["events"])
    assert token not in serialized_events

    audit = service.query_audit(project["id"], event_type="credential.issued")
    assert len(audit["events"]) == 1
    assert audit["events"][0]["payload"]["credential_id"] == credential["id"]

    previous_expires_at = credential["expires_at"]
    permissions_updated = service.update_agent_token_permissions(
        project["id"], credential["id"], permissions=["room:join", "room:read"]
    )
    assert permissions_updated["credential"]["id"] == credential["id"]
    assert permissions_updated["credential"]["permissions"] == [
        "room:join",
        "room:read",
    ]
    assert (
        service.authenticate_agent_token(token, required_permission="room:read")["id"]
        == credential["id"]
    )
    with pytest.raises(DomainError) as removed_permission:
        service.authenticate_agent_token(token, required_permission="task:write")
    assert removed_permission.value.code == "agent_token_permission_forbidden"

    extended = service.extend_agent_token(
        project["id"], credential["id"], extend_by_seconds=3600
    )
    assert extended["credential"]["id"] == credential["id"]
    assert extended["token_changed"] is False
    assert parse_time(extended["credential"]["expires_at"]) > parse_time(
        previous_expires_at
    )
    assert service.authenticate_agent_token(token)["id"] == credential["id"]
    assert len(
        service.query_audit(
            project["id"], event_type="credential.permissions_updated"
        )["events"]
    ) == 1
    assert len(
        service.query_audit(project["id"], event_type="credential.extended")[
            "events"
        ]
    ) == 1

    rotated = service.rotate_agent_token(
        project["id"], credential["id"], expires_in_seconds=3600
    )
    with pytest.raises(DomainError) as old_rejected:
        service.authenticate_agent_token(token)
    assert old_rejected.value.code == "agent_token_revoked"
    credential = rotated["credential"]
    token = rotated["token"]
    assert service.authenticate_agent_token(token)["id"] == credential["id"]

    revoked = service.revoke_agent_token(project["id"], credential["id"])
    assert revoked["credential"]["active"] is False
    with pytest.raises(DomainError) as revoked_extension:
        service.extend_agent_token(
            project["id"], credential["id"], extend_by_seconds=3600
        )
    assert revoked_extension.value.code == "agent_token_revoked"
    with pytest.raises(DomainError) as rejected:
        service.authenticate_agent_token(token)
    assert rejected.value.code == "agent_token_revoked"


def test_extend_agent_token_rejects_expired_token(service, project):
    issued = service.issue_agent_token(
        project["id"],
        name="short-lived-token",
        permissions=["room:read"],
        expires_in_seconds=300,
    )
    cred_id = issued["credential"]["id"]
    with service.database.connect(write=True) as conn:
        conn.execute(
            "UPDATE agent_credentials SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (cred_id,),
        )
    with pytest.raises(DomainError) as error:
        service.extend_agent_token(project["id"], cred_id, extend_by_seconds=3600)
    assert error.value.code == "agent_token_expired"
    assert error.value.status_code == 409



def test_project_members_are_versioned_audited_and_linked_to_tokens(
    service, project
):
    created = service.create_project_member(
        project["id"],
        member_key="grok-build",
        name="Grok Build",
        kind="agent",
        role="executor",
        metadata={"vendor": "Tencent-compatible"},
    )
    member = created["member"]
    assert member["schema_version"] == 1
    assert member["status"] == "active"
    assert member["metadata"]["vendor"] == "Tencent-compatible"

    token = service.issue_agent_token(
        project["id"],
        name="Grok short token",
        member_id=member["id"],
        permissions=["room:join", "room:read", "member:read"],
    )
    assert token["credential"]["member_id"] == member["id"]
    joined = service.join_remote_room(
        project["id"],
        agent_token=token["token"],
        host_key="member-host",
        host_name="Member Host",
        workspace_path="D:/member-project",
        agent_key="grok-main",
        name="Grok Session",
        client="grok-build",
        model="unknown",
    )
    assert joined["agent"]["member_id"] == member["id"]

    updated = service.update_project_member(
        project["id"],
        member["id"],
        status="suspended",
        role="reviewer",
        management_authorized=True,
    )
    assert updated["member"]["status"] == "suspended"
    assert updated["member"]["role"] == "reviewer"
    with pytest.raises(DomainError) as blocked:
        service.issue_agent_token(
            project["id"],
            name="Blocked token",
            member_id=member["id"],
        )
    assert blocked.value.code == "project_member_inactive"

    revoked = service.revoke_project_member(project["id"], member["id"], management_authorized=True)
    assert revoked["member"]["status"] == "revoked"
    with pytest.raises(DomainError) as reactivated:
        service.update_project_member(
            project["id"], member["id"], status="active", management_authorized=True
        )
    assert reactivated.value.code == "project_member_revoked"

    listed = service.list_project_members(project["id"])
    assert listed[0]["credential_count"] == 1
    assert listed[0]["session_count"] == 1
    events = service.list_events(project["id"])["events"]
    assert [event["event_type"] for event in events if event["event_type"].startswith("member.")] == [
        "member.created",
        "member.updated",
        "member.revoked",
    ]


def test_agent_token_enforces_project_and_permission_scope(
    service, project, tmp_path
):
    other_path = tmp_path / "other-project"
    other_path.mkdir()
    other_project = service.create_project(root_path=str(other_path))
    scoped = service.issue_agent_token(
        project["id"],
        name="Read only",
        permissions=["room:read"],
    )

    with pytest.raises(DomainError) as missing_permission:
        service.join_remote_room(
            project["id"],
            agent_token=scoped["token"],
            host_key="host-1",
            host_name="Host",
            workspace_path="D:/project",
            agent_key="generic-main",
            name="Agent",
            client="generic",
            model="unknown",
        )
    assert missing_permission.value.code == "agent_token_permission_forbidden"

    with pytest.raises(DomainError) as wrong_project:
        service.authenticate_agent_token(
            scoped["token"],
            project_id=other_project["id"],
            required_permission="room:read",
        )
    assert wrong_project.value.code == "agent_token_project_forbidden"


def test_room_message_and_incremental_sync(service, project, joined_agents):
    executor, _ = joined_agents
    initial_cursor = executor["cursor"]
    posted = service.post_message(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        body="Starting authentication work",
        kind="message",
        model_display_name="Model A",
    )

    result = service.room_sync(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        after=initial_cursor,
    )

    assert result["cursor"] == posted["cursor"]
    assert result["events"][-1]["payload"]["body"] == "Starting authentication work"
    assert result["events"][-1]["payload"]["model_display_name"] == "Model A"
    assert len(result["snapshot"]["agents"]) == 2


def test_agent_message_model_is_required_and_preserved_per_event(
    service, project, joined_agents
):
    sender, _receiver = joined_agents
    session_id = sender["agent"]["id"]
    token = sender["token"]

    with pytest.raises(DomainError) as missing:
        service.post_message(
            project["id"],
            session_id=session_id,
            token=token,
            body="Missing model",
        )
    assert missing.value.code == "message_model_required"

    first = service.post_message(
        project["id"],
        session_id=session_id,
        token=token,
        body="Before switching models",
        model_display_name="Hy3",
    )
    second = service.post_message(
        project["id"],
        session_id=session_id,
        token=token,
        body="After switching models",
        model_display_name="MiniMax-M3",
    )

    events = {
        event["project_seq"]: event
        for event in service.list_events(project["id"], after=0)["events"]
    }
    assert events[first["event_id"]]["payload"]["model_display_name"] == "Hy3"
    assert events[second["event_id"]]["payload"]["model_display_name"] == "MiniMax-M3"


def test_human_message_cannot_claim_an_agent_model(service, project):
    posted = service.post_message(project["id"], body="Manager note")
    event = next(
        event
        for event in service.list_events(project["id"], after=0)["events"]
        if event["project_seq"] == posted["event_id"]
    )
    assert event["actor_session_id"] is None
    assert event["payload"]["model_display_name"] is None

    with pytest.raises(DomainError) as invalid:
        service.post_message(
            project["id"],
            body="Manager note with a fabricated model",
            model_display_name="Not allowed",
        )
    assert invalid.value.code == "message_model_requires_session"


def test_task_claim_is_atomic(service, project, joined_agents):
    first, second = joined_agents
    task = service.create_task(
        project["id"],
        title="Implement authentication",
        acceptance_criteria=["Login works"],
        actor_session_id=first["agent"]["id"],
        token=first["token"],
    )["task"]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def claim(joined):
        barrier.wait()
        try:
            service.claim_task(
                project["id"], task["id"], joined["agent"]["id"], joined["token"]
            )
            outcomes.append("claimed")
        except DomainError as error:
            outcomes.append(error.code)

    threads = [threading.Thread(target=claim, args=(joined,)) for joined in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == ["claimed", "task_already_claimed"]


def test_task_contract_exposes_versioned_state(service, project):
    author = service.join_room(
        project["id"], name="Author", client="codex", model="unknown"
    )
    task = service.create_task(
        project["id"],
        title="Versioned task state",
        acceptance_criteria=["State contract is exposed"],
        actor_session_id=author["agent"]["id"],
        token=author["token"],
    )["task"]

    assert task["schema_version"] == 7
    assert task["execution_status"] == "todo"
    assert task["verification_status"] == "not_required"
    assert task["integration_status"] == "pending"
    assert task["phase"] == "todo"
    assert task["state"] == {
        "schema_version": 7,
        "execution_status": "todo",
        "verification_status": "not_required",
        "integration_status": "pending",
        "legacy_status": "todo",
        "phase": "todo",
        "completed": False,
        "verified": False,
        "integrated": False,
    }
    assert task["state_view"] == {
        "schema_version": 2,
        "phase": "todo",
        "group": "claimable",
        "needs_attention": False,
        "primary_badge": "todo",
        "auxiliary_badges": [],
        "execution_status": "todo",
        "verification_status": "not_required",
        "integration_status": "pending",
    }
    assert task["assignments"] == []
    assert task["handoffs"] == []
    assert task["integrations"] == []


def test_get_task_returns_one_complete_task(service, project):
    author = service.join_room(
        project["id"], name="Author", client="codex", model="unknown"
    )
    created = service.create_task(
        project["id"],
        title="Read one task",
        description="Avoid expanding a large project board",
        acceptance_criteria=["The exact task is returned"],
        actor_session_id=author["agent"]["id"],
        token=author["token"],
    )["task"]

    fetched = service.get_task(project["id"], created["id"])

    assert fetched["id"] == created["id"]
    assert fetched["title"] == "Read one task"
    assert fetched["acceptance_criteria"] == ["The exact task is returned"]
    assert fetched["state"]["schema_version"] == 7
    assert fetched["assignments"] == []
    assert fetched["handoffs"] == []
    assert fetched["integrations"] == []


def test_task_assignment_acceptance_is_targeted_and_idempotent(
    service, project, joined_agents
):
    assigner, wrong_agent = joined_agents
    worker = service.join_room(
        project["id"],
        agent_key="python-worker-main",
        name="Python Worker",
        client="grok-build",
        model="test-model",
        role="executor",
        capabilities={"python": True},
    )
    task = service.create_task(
        project["id"],
        title="Implement Python adapter",
        acceptance_criteria=["Adapter tests pass"],
        actor_session_id=assigner["agent"]["id"],
        token=assigner["token"],
    )["task"]
    assigned = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=assigner["agent"]["id"],
        token=assigner["token"],
        assigned_to_session_id=worker["agent"]["id"],
        required_capability="python",
        note="Please implement the adapter",
    )

    with pytest.raises(DomainError) as wrong_target:
        service.acknowledge_task_assignment(
            project["id"],
            task["id"],
            assigned["assignment"]["id"],
            session_id=wrong_agent["agent"]["id"],
            token=wrong_agent["token"],
            response="accepted",
        )
    assert wrong_target.value.code == "assignment_not_for_agent"

    accepted = service.acknowledge_task_assignment(
        project["id"],
        task["id"],
        assigned["assignment"]["id"],
        session_id=worker["agent"]["id"],
        token=worker["token"],
        response="accepted",
        note="Acknowledged",
    )
    assert accepted["assignment"]["status"] == "accepted"
    assert accepted["task"]["owner_session_id"] == worker["agent"]["id"]
    assert accepted["task"]["execution_status"] == "claimed"

    repeated = service.acknowledge_task_assignment(
        project["id"],
        task["id"],
        assigned["assignment"]["id"],
        session_id=worker["agent"]["id"],
        token=worker["token"],
        response="accepted",
        note="Acknowledged",
    )
    assert repeated["event_id"] is None
    assert repeated["assignment"]["status"] == "accepted"

    with pytest.raises(DomainError) as changed_response:
        service.acknowledge_task_assignment(
            project["id"],
            task["id"],
            assigned["assignment"]["id"],
            session_id=worker["agent"]["id"],
            token=worker["token"],
            response="declined",
        )
    assert changed_response.value.code == "assignment_already_acknowledged"


@pytest.mark.parametrize("response", ["declined", "blocked"])
def test_task_assignment_can_be_declined_or_blocked(
    service, project, joined_agents, response
):
    assigner, worker = joined_agents
    task = service.create_task(
        project["id"],
        title=f"Assignment response {response}",
        acceptance_criteria=["Response is recorded"],
        actor_session_id=assigner["agent"]["id"],
        token=assigner["token"],
    )["task"]
    assigned = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=assigner["agent"]["id"],
        token=assigner["token"],
        assigned_to_session_id=worker["agent"]["id"],
    )

    acknowledged = service.acknowledge_task_assignment(
        project["id"],
        task["id"],
        assigned["assignment"]["id"],
        session_id=worker["agent"]["id"],
        token=worker["token"],
        response=response,
        note="Cannot take this now",
    )

    assert acknowledged["assignment"]["status"] == response
    assert acknowledged["assignment"]["responded_by_session_id"] == worker["agent"]["id"]
    assert acknowledged["task"]["owner_session_id"] is None
    assert acknowledged["task"]["execution_status"] == "todo"


def test_offline_member_assignment_targets_persistent_identity_and_survives_rejoin(
    service, project, joined_agents
):
    assigner, worker = joined_agents
    service.leave_session(project["id"], worker["agent"]["id"], worker["token"])
    task = service.create_task(
        project["id"],
        title="Delayed offline assignment",
        acceptance_criteria=["Done after reconnect"],
        actor_session_id=assigner["agent"]["id"],
        token=assigner["token"],
    )["task"]
    member_id = worker["agent"]["member_id"]

    assigned = service.assign_task(
        project["id"],
        task["id"],
        assigned_to_member_id=member_id,
        note="Handle this when you are back online",
        management_authorized=True,
    )

    # The delayed assignment resolves the persistent identity to its latest
    # session and stays pending; it is neither claimed nor in progress.
    assert assigned["assignment"]["status"] == "pending"
    assert assigned["assignment"]["assigned_to_session_id"] == worker["agent"]["id"]
    assert assigned["task"]["owner_session_id"] is None
    assert assigned["task"]["execution_status"] == "todo"

    # A later Session of the same persistent identity may acknowledge the
    # member-targeted assignment without rewriting its original target Session.
    rejoined = service.join_room(
        project["id"],
        agent_key="reviewer-main",
        name="Reviewer",
        client="qoder",
        model="test-model",
        role="reviewer",
    )
    assert rejoined["agent"]["id"] != worker["agent"]["id"]

    accepted = service.acknowledge_task_assignment(
        project["id"],
        task["id"],
        assigned["assignment"]["id"],
        session_id=rejoined["agent"]["id"],
        token=rejoined["token"],
        response="accepted",
    )
    assert accepted["assignment"]["status"] == "accepted"
    assert accepted["assignment"]["responded_by_session_id"] == rejoined["agent"]["id"]
    assert accepted["task"]["owner_session_id"] == rejoined["agent"]["id"]
    assert accepted["task"]["execution_status"] == "claimed"


def test_member_assignment_rejects_revoked_unknown_or_never_joined_targets(
    service, project, joined_agents
):
    _, worker = joined_agents
    task = service.create_task(
        project["id"],
        title="Guarded offline assignment",
        acceptance_criteria=["Reject invalid targets"],
        actor_session_id=worker["agent"]["id"],
        token=worker["token"],
    )["task"]

    with pytest.raises(DomainError) as unknown:
        service.assign_task(
            project["id"], task["id"], assigned_to_member_id="member_missing",
            management_authorized=True,
        )
    assert unknown.value.code == "assignment_target_not_found"

    service.update_project_member(
        project["id"],
        worker["agent"]["member_id"],
        status="revoked",
        management_authorized=True,
    )
    with pytest.raises(DomainError) as revoked:
        service.assign_task(
            project["id"], task["id"], assigned_to_member_id=worker["agent"]["member_id"],
            management_authorized=True,
        )
    assert revoked.value.code == "assignment_target_revoked"

    # A reserved-namespace row that never joined. #344 closed create_project_member
    # to that prefix, so the legacy shape can only arrive through the database.
    with service.database.connect(write=True) as connection:
        connection.execute(
            """
            INSERT INTO project_members(
                id, project_id, member_key, name, kind, role, status,
                metadata_json, created_at, updated_at, revoked_at
            ) VALUES (?, ?, 'software:ghost', 'Ghost', 'agent', '', 'active',
                      '{}', ?, ?, NULL)
            """,
            (
                "member_ghost_never_joined",
                project["id"],
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
            ),
        )
    ghost_member_id = "member_ghost_never_joined"
    with pytest.raises(DomainError) as no_session:
        service.assign_task(
            project["id"], task["id"], assigned_to_member_id=ghost_member_id,
            management_authorized=True,
        )
    assert no_session.value.code == "assignment_target_not_found"


def test_assign_task_rejects_session_and_member_targets_together(
    service, project, joined_agents
):
    _, worker = joined_agents
    task = service.create_task(
        project["id"],
        title="Conflicting targets",
        acceptance_criteria=["Reject ambiguous targets"],
        actor_session_id=worker["agent"]["id"],
        token=worker["token"],
    )["task"]
    with pytest.raises(DomainError) as conflict:
        service.assign_task(
            project["id"],
            task["id"],
            assigned_to_session_id=worker["agent"]["id"],
            assigned_to_member_id=worker["agent"]["member_id"],
            management_authorized=True,
        )
    assert conflict.value.code == "invalid_assignment_target"


def test_manager_can_assign_without_impersonating_an_agent(
    service, project, joined_agents
):
    _, worker = joined_agents
    task = service.create_task(
        project["id"],
        title="Manager assignment",
        acceptance_criteria=["Worker acknowledges"],
        actor_session_id=worker["agent"]["id"],
        token=worker["token"],
    )["task"]

    assigned = service.assign_task(
        project["id"],
        task["id"],
        assigned_to_session_id=worker["agent"]["id"],
        note="Assigned from the management console",
        management_authorized=True,
    )

    assert assigned["assignment"]["assigned_by_session_id"] is None
    event = next(
        item
        for item in service.list_events(project["id"], after=0)["events"]
        if item["project_seq"] == assigned["event_id"]
    )
    assert event["actor_session_id"] is None
    assert event["payload"]["assigned_by"] == "manager"


def test_task_handoff_transfers_owner_and_releases_task_leases(
    service, project, joined_agents
):
    executor, successor = joined_agents
    task = service.create_task(
        project["id"],
        title="Continue an implementation",
        acceptance_criteria=["New owner can continue"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.update_task(
        project["id"],
        task["id"],
        status="in_progress",
        session_id=executor["agent"]["id"],
        token=executor["token"],
    )
    lease = service.acquire_lease(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        task_id=task["id"],
        path_pattern="src/handoff/**",
    )["lease"]

    requested = service.handoff_task(
        project["id"],
        task["id"],
        from_session_id=executor["agent"]["id"],
        token=executor["token"],
        to_session_id=successor["agent"]["id"],
        summary="Core behavior is implemented",
        completed_items=["Service layer"],
        pending_items=["Adapter tests"],
        files=["src/handoff/service.py"],
        risks=["Compatibility needs verification"],
        next_step="Run adapter tests",
    )
    assert requested["handoff"]["status"] == "pending"
    assert requested["handoff"]["pending_items"] == ["Adapter tests"]
    assert requested["task"]["owner_session_id"] == executor["agent"]["id"]

    repeated_request = service.handoff_task(
        project["id"],
        task["id"],
        from_session_id=executor["agent"]["id"],
        token=executor["token"],
        to_session_id=successor["agent"]["id"],
        summary="Core behavior is implemented",
        next_step="Run adapter tests",
    )
    assert repeated_request["event_id"] is None

    accepted = service.acknowledge_task_handoff(
        project["id"],
        task["id"],
        requested["handoff"]["id"],
        session_id=successor["agent"]["id"],
        token=successor["token"],
        response="accepted",
        note="Context received",
    )
    assert accepted["handoff"]["status"] == "accepted"
    assert accepted["task"]["owner_session_id"] == successor["agent"]["id"]
    assert accepted["task"]["execution_status"] == "in_progress"
    assert accepted["task"]["current_step"] == "Run adapter tests"
    assert accepted["handoff"]["files"] == ["src/handoff/service.py"]
    historical_lease = next(
        item
        for item in service.list_leases(project["id"], include_inactive=True)
        if item["id"] == lease["id"]
    )
    assert historical_lease["active"] is False
    assert historical_lease["released_at"] is not None

    repeated_ack = service.acknowledge_task_handoff(
        project["id"],
        task["id"],
        requested["handoff"]["id"],
        session_id=successor["agent"]["id"],
        token=successor["token"],
        response="accepted",
    )
    assert repeated_ack["event_id"] is None


def test_manager_can_request_handoff_without_impersonating_owner(
    service, project, joined_agents
):
    owner, successor = joined_agents
    task = service.create_task(
        project["id"],
        title="Manager-requested handoff",
        acceptance_criteria=["Handoff is acknowledged"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )

    # An uncredentialed call is not owner authority either: a handoff has to be
    # declared as a management request (#334).
    with pytest.raises(DomainError) as anonymous:
        service.handoff_task(
            project["id"],
            task["id"],
            to_session_id=successor["agent"]["id"],
            summary="Manager is coordinating a shift change",
            next_step="Review the current branch",
        )
    assert anonymous.value.code == "management_auth_required"

    requested = service.handoff_task(
        project["id"],
        task["id"],
        to_session_id=successor["agent"]["id"],
        summary="Manager is coordinating a shift change",
        next_step="Review the current branch",
        management_authorized=True,
    )

    assert requested["handoff"]["from_session_id"] == owner["agent"]["id"]
    assert requested["handoff"]["requested_by_session_id"] is None
    event = next(
        item
        for item in service.list_events(project["id"], after=0)["events"]
        if item["project_seq"] == requested["event_id"]
    )
    assert event["actor_session_id"] is None
    assert event["payload"]["requested_by"] == "manager"


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("src/auth/**", "src/auth/login.py", True),
        ("src/**", "src/api/**", True),
        ("frontend/**", "backend/**", False),
        ("README.md", "README.md", True),
    ],
)
def test_path_overlap(left, right, expected):
    assert patterns_overlap(left, right) is expected


def test_conflicting_exclusive_lease_is_rejected(service, project, joined_agents):
    first, second = joined_agents
    acquired = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/auth/**",
    )
    assert acquired["lease"]["active"] is True

    with pytest.raises(DomainError) as failure:
        service.acquire_lease(
            project["id"],
            session_id=second["agent"]["id"],
            token=second["token"],
            path_pattern="src/auth/login.py",
        )

    assert failure.value.code == "lease_conflict"
    assert failure.value.details["conflicts"][0]["agent_name"] == "Builder"
    events = service.list_events(project["id"], after=0)["events"]
    assert any(event["event_type"] == "lease.conflict" for event in events)


def test_acquire_lease_ttl_validates_zero_negative_and_bounds(
    service, project, joined_agents
):
    executor, _ = joined_agents
    for invalid in (0, -1):
        with pytest.raises(DomainError) as failure:
            service.acquire_lease(
                project["id"],
                session_id=executor["agent"]["id"],
                token=executor["token"],
                path_pattern=f"src/ttl-invalid-{invalid}/**",
                ttl_seconds=invalid,
            )
        assert failure.value.code == "invalid_lease_ttl"
        assert failure.value.status_code == 400

    leased_min = service.acquire_lease(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        path_pattern="src/ttl-min/**",
        ttl_seconds=1,
    )["lease"]
    assert leased_min["id"]

    maximum = service.settings.max_lease_ttl_seconds
    leased_max = service.acquire_lease(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        path_pattern="src/ttl-max/**",
        ttl_seconds=maximum,
    )["lease"]
    assert leased_max["id"]

    with pytest.raises(DomainError) as over_max:
        service.acquire_lease(
            project["id"],
            session_id=executor["agent"]["id"],
            token=executor["token"],
            path_pattern="src/ttl-over-max/**",
            ttl_seconds=maximum + 1,
        )
    assert over_max.value.code == "invalid_lease_ttl"


def test_work_report_releases_task_leases(service, project, joined_agents):
    executor, _reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Release task leases",
        acceptance_criteria=["Lease is released with the work report"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    lease = service.acquire_lease(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        task_id=task["id"],
        path_pattern="src/agentchatroom/services.py",
    )["lease"]

    report = service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Lease lifecycle completed",
        files=["src/agentchatroom/services.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )

    event = next(
        event
        for event in service.list_events(project["id"])["events"]
        if event["event_type"] == "work.reported"
    )
    historical = next(
        item
        for item in service.list_leases(project["id"], include_inactive=True)
        if item["id"] == lease["id"]
    )
    assert event["payload"]["released_lease_ids"] == [lease["id"]]
    assert historical["released_at"] is not None
    assert report["task_status"] == "awaiting_review"


def test_work_must_be_independently_reviewed(service, project, joined_agents):
    executor, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Implement authentication",
        acceptance_criteria=["Login works", "Tests pass"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.update_task(
        project["id"],
        task["id"],
        status="in_progress",
        session_id=executor["agent"]["id"],
        token=executor["token"],
    )
    report = service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Implemented login",
        files=["src/auth/login.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    assert report["task_status"] == "awaiting_review"
    assert report["execution_status"] == "completed"
    assert report["verification_status"] == "pending"
    events_before_review = service.list_events(project["id"], after=0)["events"]
    completion_event = next(
        event for event in events_before_review if event["event_type"] == "task.completed"
    )
    assert completion_event["project_seq"] == report["event_id"]

    with pytest.raises(DomainError) as failure:
        service.submit_review(
            project["id"],
            task["id"],
            reviewer_session_id=executor["agent"]["id"],
            token=executor["token"],
            verdict="approved",
            criteria=[{"criterion": "Login works", "status": "passed"}],
        )
    assert failure.value.code == "reviewer_not_independent"

    with pytest.raises(DomainError) as incomplete_review:
        service.submit_review(
            project["id"],
            task["id"],
            reviewer_session_id=reviewer["agent"]["id"],
            token=reviewer["token"],
            verdict="approved",
            criteria=[{"criterion": "Login works", "status": "passed"}],
        )
    assert incomplete_review.value.code == "acceptance_criteria_not_satisfied"

    approved = service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="approved",
        criteria=[
            {"criterion": "Login works", "status": "passed"},
            {"criterion": "Tests pass", "status": "passed"},
        ],
    )
    assert approved["task_status"] == "verified"
    assert approved["execution_status"] == "completed"
    assert approved["verification_status"] == "approved"

    events_after_review = service.list_events(project["id"], after=0)["events"]
    review_event = next(
        event for event in events_after_review if event["event_type"] == "review.submitted"
    )
    assert completion_event["project_seq"] < review_event["project_seq"]

    with pytest.raises(DomainError) as direct_done:
        service.update_task(project["id"], task["id"], status="done",
            management_authorized=True,
        )
    assert direct_done.value.code == "structured_transition_required"

    with pytest.raises(DomainError) as failed_tests:
        service.submit_integration(
            project["id"],
            task["id"],
            integrator_session_id=reviewer["agent"]["id"],
            token=reviewer["token"],
            result="done",
            summary="Integrated authentication",
            files=["src/auth/login.py"],
            tests=[{"command": "pytest", "exit_code": 1}],
        )
    assert failed_tests.value.code == "integration_tests_failed"

    done = service.submit_integration(
        project["id"],
        task["id"],
        integrator_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        result="done",
        summary="Integrated authentication",
        files=["src/auth/login.py"],
        commit_hash="def456",
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    assert done["task"]["status"] == "done"
    assert done["task"]["integration_status"] == "done"
    assert done["integration"]["commit_hash"] == "def456"
    integration_event = next(
        event
        for event in service.list_events(project["id"], after=0)["events"]
        if event["event_type"] == "task.integration_completed"
    )
    assert review_event["project_seq"] < integration_event["project_seq"]


def test_reviewer_independence_survives_the_owner_changing_or_disappearing(
    service, project, joined_agents
):
    """Independence is judged on who wrote the task, not on who owns it now.

    Ownership is not authorship. The old check compared the reviewer only with
    ``tasks.owner_session_id``, so any transition that cleared or moved that one
    column - a release, a reassignment, a Session that ended - silently made the
    executing identity an acceptable reviewer of its own code. Each case below
    ends with the owner in a state where that one comparison has nothing to
    reject on, and each must still refuse: the durable record of authorship is
    the set of Sessions in ``work_reports``.
    """
    author, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Implement payments",
        acceptance_criteria=["Charges run"],
        actor_session_id=author["agent"]["id"],
        token=author["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], author["agent"]["id"], author["token"]
    )
    service.update_task(
        project["id"], task["id"], status="in_progress",
        session_id=author["agent"]["id"], token=author["token"],
    )
    service.submit_work_report(
        project["id"], task["id"],
        session_id=author["agent"]["id"], token=author["token"],
        summary="Implemented charges",
        files=["src/payments.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    # Sanity: with the owner intact the author is refused, which is the
    # behaviour that already worked. Everything below is the case that did not.
    with pytest.raises(DomainError) as intact:
        service.submit_review(
            project["id"], task["id"],
            reviewer_session_id=author["agent"]["id"], token=author["token"],
            verdict="approved", criteria=[{"criterion": "Charges run", "status": "passed"}],
        )
    assert intact.value.code == "reviewer_not_independent"

    # The owner goes away; the author remains the only party who wrote the task.
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE tasks SET owner_session_id = NULL WHERE id = ?", (task["id"],)
        )
    with pytest.raises(DomainError) as after_release:
        service.submit_review(
            project["id"], task["id"],
            reviewer_session_id=author["agent"]["id"], token=author["token"],
            verdict="approved", criteria=[{"criterion": "Charges run", "status": "passed"}],
        )
    # Not "independent because there is nothing to compare" - refused as the
    # author it is.
    assert after_release.value.code == "reviewer_not_independent"
    assert author["agent"]["id"] in (
        after_release.value.details["contributing_session_ids"]
    )
    # And the refusal left the task awaiting review rather than verified.
    with service.database.connect() as connection:
        row = connection.execute(
            "SELECT verification_status FROM tasks WHERE id = ?", (task["id"],)
        ).fetchone()
    assert row["verification_status"] == "pending"

    # A reviewer who genuinely did not write the task is still accepted, so the
    # rule rejects authorship and not reviews.
    approved = service.submit_review(
        project["id"], task["id"],
        reviewer_session_id=reviewer["agent"]["id"], token=reviewer["token"],
        verdict="approved", criteria=[{"criterion": "Charges run", "status": "passed"}],
    )
    assert approved["verification_status"] == "approved"


def test_review_is_refused_when_no_work_report_records_the_author(
    service, project, joined_agents
):
    """No authorship record means independence cannot be shown, so refuse.

    Defaulting to "independent" whenever the comparison has nothing to compare
    is what let a cleared owner pass review. With the record absent there is no
    second party to demonstrate, so the honest answer is to refuse and say what
    is missing.
    """
    author, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Implement refunds",
        acceptance_criteria=["Refunds run"],
        actor_session_id=author["agent"]["id"],
        token=author["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], author["agent"]["id"], author["token"]
    )
    service.update_task(
        project["id"], task["id"], status="in_progress",
        session_id=author["agent"]["id"], token=author["token"],
    )
    service.submit_work_report(
        project["id"], task["id"],
        session_id=author["agent"]["id"], token=author["token"],
        summary="Implemented refunds",
        files=["src/refunds.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    with service.database.connect(write=True) as connection:
        connection.execute(
            "DELETE FROM work_reports WHERE task_id = ?", (task["id"],)
        )
        connection.execute(
            "UPDATE tasks SET owner_session_id = NULL WHERE id = ?", (task["id"],)
        )

    # Even a reviewer who did not write the task is refused: nothing here can
    # establish who did, so approving would record an independence that was
    # never demonstrated.
    with pytest.raises(DomainError) as unprovable:
        service.submit_review(
            project["id"], task["id"],
            reviewer_session_id=reviewer["agent"]["id"], token=reviewer["token"],
            verdict="approved", criteria=[{"criterion": "Refunds run", "status": "passed"}],
        )
    assert unprovable.value.code == "reviewer_independence_unprovable"
    assert unprovable.value.details["required_action"] == "restore_work_report"


def test_review_is_refused_when_a_reporting_session_carries_no_identity(
    service, project, joined_agents
):
    """A contributing Session that cannot be named blocks the review too.

    ``agent_sessions.member_id`` is nullable and ``agent_key`` defaults to
    empty, so a Session row can exist while naming no software identity at all.
    An identity that cannot be named also cannot be excluded from the review -
    and that is precisely the identity a reviewer might turn out to be.
    Refusing is the only answer that does not record an independence nobody
    actually checked.
    """
    author, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Implement webhooks",
        acceptance_criteria=["Webhooks fire"],
        actor_session_id=author["agent"]["id"],
        token=author["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], author["agent"]["id"], author["token"]
    )
    service.update_task(
        project["id"], task["id"], status="in_progress",
        session_id=author["agent"]["id"], token=author["token"],
    )
    service.submit_work_report(
        project["id"], task["id"],
        session_id=author["agent"]["id"], token=author["token"],
        summary="Implemented webhooks",
        files=["src/webhooks.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    # The reporting Session exists but names no identity: the row survived some
    # cleanup while its link to a durable member did not.
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_sessions SET member_id = NULL, agent_key = '' WHERE id = ?",
            (author["agent"]["id"],),
        )

    with pytest.raises(DomainError) as unresolvable:
        service.submit_review(
            project["id"], task["id"],
            reviewer_session_id=reviewer["agent"]["id"], token=reviewer["token"],
            verdict="approved", criteria=[{"criterion": "Webhooks fire", "status": "passed"}],
        )
    assert unresolvable.value.code == "reviewer_independence_unprovable"
    assert author["agent"]["id"] in (
        unresolvable.value.details["unresolvable_report_sessions"]
    )
    assert unresolvable.value.details["required_action"] == (
        "restore_session_or_reassign_task"
    )


def test_same_software_cannot_become_an_independent_reviewer_by_reconnecting(
    service, project
):
    registered = service.register_workspace(
        project["id"],
        host_key="test-host",
        host_name="Test Host",
        local_path=project["root_path"],
    )
    executor = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
        role="executor",
        worktree=project["root_path"],
        host_id=registered["host"]["id"],
        workspace_id=registered["workspace"]["id"],
    )
    task = service.create_task(
        project["id"],
        title="Identity-aware review",
        acceptance_criteria=["Review comes from another software identity"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Implemented",
        files=["src/identity.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    reviewer_alias = service.join_room(
        project["id"],
        agent_key="codex-review-main",
        name="Codex Review",
        client="codex",
        model="unknown",
        role="reviewer",
    )

    with pytest.raises(DomainError) as failure:
        service.submit_review(
            project["id"],
            task["id"],
            reviewer_session_id=reviewer_alias["agent"]["id"],
            token=reviewer_alias["token"],
            verdict="approved",
            criteria=[
                {
                    "criterion": "Review comes from another software identity",
                    "status": "passed",
                }
            ],
        )
    assert failure.value.code == "reviewer_not_independent"


def test_approved_completed_task_can_handoff_to_integrator(
    service, project, joined_agents
):
    executor, reviewer = joined_agents
    integrator = service.join_room(
        project["id"],
        agent_key="integrator-main",
        name="Integrator",
        client="trae",
        model="unknown",
        role="integrator",
    )
    task = service.create_task(
        project["id"],
        title="Handoff after independent approval",
        acceptance_criteria=["Implementation is verified"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Implementation is complete",
        files=["src/verified.py"],
        tests=[{"command": "pytest tests/test_verified.py", "exit_code": 0}],
    )

    with pytest.raises(DomainError) as before_review:
        service.handoff_task(
            project["id"],
            task["id"],
            from_session_id=executor["agent"]["id"],
            token=executor["token"],
            to_session_id=integrator["agent"]["id"],
            summary="Not independently approved yet",
            next_step="Integrate the verified change",
        )
    assert before_review.value.code == "task_not_handoffable"

    service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="approved",
        criteria=[{"criterion": "Implementation is verified", "status": "passed"}],
    )
    requested = service.handoff_task(
        project["id"],
        task["id"],
        from_session_id=executor["agent"]["id"],
        token=executor["token"],
        to_session_id=integrator["agent"]["id"],
        summary="Implementation passed independent review",
        completed_items=["Implementation", "Independent review"],
        pending_items=["Integration"],
        files=["src/verified.py"],
        next_step="Run integration tests and record the result",
    )
    accepted = service.acknowledge_task_handoff(
        project["id"],
        task["id"],
        requested["handoff"]["id"],
        session_id=integrator["agent"]["id"],
        token=integrator["token"],
        response="accepted",
    )
    assert accepted["task"]["owner_session_id"] == integrator["agent"]["id"]
    assert accepted["task"]["execution_status"] == "completed"
    assert accepted["task"]["verification_status"] == "approved"
    assert accepted["task"]["integration_status"] == "pending"

    integrated = service.submit_integration(
        project["id"],
        task["id"],
        integrator_session_id=integrator["agent"]["id"],
        token=integrator["token"],
        result="done",
        summary="Integration tests passed",
        files=["src/verified.py"],
        tests=[{"command": "pytest tests/test_verified.py", "exit_code": 0}],
    )
    assert integrated["task"]["status"] == "done"
    assert integrated["task"]["integration_status"] == "done"


def test_changes_requested_preserves_completion_history_and_allows_resubmission(
    service, project, joined_agents
):
    executor, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Correctable implementation",
        acceptance_criteria=["Behavior is correct"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    first_report = service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Initial implementation",
        files=["src/implementation.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    rejected = service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="changes_requested",
        criteria=[{"criterion": "Behavior is correct", "status": "failed"}],
        notes="Missing an edge case",
    )

    assert rejected["task_status"] == "in_progress"
    assert rejected["execution_status"] == "in_progress"
    assert rejected["verification_status"] == "changes_requested"
    history_after_rejection = service.list_events(project["id"], after=0)["events"]
    assert any(
        event["project_seq"] == first_report["event_id"]
        and event["event_type"] == "task.completed"
        for event in history_after_rejection
    )

    second_report = service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Corrected implementation",
        files=["src/implementation.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    approved = service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="approved",
        criteria=[{"criterion": "Behavior is correct", "status": "passed"}],
    )

    assert second_report["event_id"] > first_report["event_id"]
    assert approved["verification_status"] == "approved"
    completion_events = [
        event
        for event in service.list_events(project["id"], after=0)["events"]
        if event["event_type"] == "task.completed"
    ]
    assert [event["project_seq"] for event in completion_events] == [
        first_report["event_id"],
        second_report["event_id"],
    ]


def test_changes_requested_task_can_be_reassigned_after_owner_leaves(
    service, project, joined_agents
):
    executor, reviewer = joined_agents
    registered = service.register_workspace(
        project["id"],
        host_key="test-host",
        host_name="Test Host",
        local_path=project["root_path"],
    )
    replacement = service.join_room(
        project["id"],
        agent_key="revision-worker-main",
        name="Revision Worker",
        client="grok-build",
        model="MiniMax-M3",
        role="executor",
        capabilities={"mcp": True},
        worktree=project["root_path"],
        host_id=registered["host"]["id"],
        workspace_id=registered["workspace"]["id"],
    )
    task = service.create_task(
        project["id"],
        title="Reassign a rejected task",
        acceptance_criteria=["The revised report is accepted"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]

    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Initial report",
        files=[],
        tests=[{"command": "mcp lifecycle", "exit_code": 0}],
        no_code_change_reason="Initial protocol pass",
    )
    service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="changes_requested",
        criteria=[{"criterion": "The revised report is accepted", "status": "failed"}],
        notes="The original owner must provide a revised report.",
    )
    service.leave_session(
        project["id"], executor["agent"]["id"], executor["token"]
    )
    # A different software identity cannot take over unfinished execution work by
    # accepting an assignment (#233): management releases it first, and the new
    # owner claims it from the claimable pool.
    service.release_task(
        project["id"],
        task["id"],
        reason_code="agent_unavailable",
        reason="Original owner left the Room.",
        management_authorized=True,
    )

    assigned = service.assign_task(
        project["id"],
        task["id"],
        assigned_to_session_id=replacement["agent"]["id"],
        note="Continue the revision after the original session left.",
        management_authorized=True,
    )
    accepted = service.acknowledge_task_assignment(
        project["id"],
        task["id"],
        assigned["assignment"]["id"],
        session_id=replacement["agent"]["id"],
        token=replacement["token"],
        response="accepted",
    )

    assert accepted["assignment"]["status"] == "accepted"
    assert accepted["task"]["owner_session_id"] == replacement["agent"]["id"]
    assert accepted["task"]["execution_status"] == "claimed"
    assert accepted["task"]["verification_status"] == "changes_requested"
    assignment_event = next(
        event
        for event in service.list_events(project["id"], after=0)["events"]
        if event["project_seq"] == accepted["event_id"]
    )
    assert assignment_event["event_type"] == "task.assignment_acknowledged"
    assert assignment_event["payload"]["reclaimed_from_session_id"] is None

    revised = service.submit_work_report(
        project["id"],
        task["id"],
        session_id=replacement["agent"]["id"],
        token=replacement["token"],
        summary="Revised report",
        files=[],
        tests=[{"command": "mcp lifecycle", "exit_code": 0}],
        no_code_change_reason="Revision added the missing acceptance evidence.",
    )
    assert revised["task_status"] == "awaiting_review"


def test_work_report_requires_evidence(service, project, joined_agents):
    executor, _ = joined_agents
    task = service.create_task(
        project["id"], title="Small change", acceptance_criteria=["Change is complete"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    with pytest.raises(DomainError) as failure:
        service.submit_work_report(
            project["id"],
            task["id"],
            session_id=executor["agent"]["id"],
            token=executor["token"],
            summary="Done",
            files=[],
            tests=[],
        )
    assert failure.value.code == "insufficient_work_evidence"


def test_work_report_non_owner_forged_commit_is_403_with_zero_events(
    service, project, joined_agents
):
    owner, stranger = joined_agents
    task = service.create_task(
        project["id"],
        title="Ownership protected report",
        acceptance_criteria=["Only the owner reports work"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    events_before = service.list_events(project["id"], after=0)["events"]
    with pytest.raises(DomainError) as denied:
        service.submit_work_report(
            project["id"],
            task["id"],
            session_id=stranger["agent"]["id"],
            token=stranger["token"],
            summary="Forged report with a bad commit",
            files=["src/forge.py"],
            tests=[{"command": "pytest", "exit_code": 0}],
            commit_hash="0000000000000000000000000000000000000000",
        )
    assert denied.value.code == "not_task_owner"
    assert denied.value.status_code == 403
    events_after = service.list_events(project["id"], after=0)["events"]
    assert events_after == events_before
    assert not any(
        event["event_type"] == "work.commit_unverified"
        for event in events_after
    )
    assert not any(
        event["event_type"] == "work_report.commit_unverified"
        for event in events_after
    )


def test_work_report_accepts_and_exports_structured_no_code_reason(
    service, project, joined_agents
):
    executor, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Investigate current architecture",
        acceptance_criteria=["Findings cite the current implementation"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )

    result = service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Inspected the implementation and documented the findings",
        files=[],
        tests=[{"command": "Read-only source inspection", "exit_code": 0}],
        no_code_change_reason="The assigned task was an evidence-only investigation",
    )

    assert result["no_code_change_reason"] == (
        "The assigned task was an evidence-only investigation"
    )
    snapshot = service.snapshot(project["id"])
    assert snapshot["reports"][0]["files"] == []
    assert snapshot["reports"][0]["no_code_change_reason"] == (
        "The assigned task was an evidence-only investigation"
    )
    events = service.list_events(project["id"], after=0)["events"]
    work_event = next(event for event in events if event["event_type"] == "work.reported")
    completion_event = next(
        event for event in events if event["event_type"] == "task.completed"
    )
    assert work_event["payload"]["no_code_change_reason"] == (
        "The assigned task was an evidence-only investigation"
    )
    assert completion_event["payload"]["no_code_change_reason"] == (
        "The assigned task was an evidence-only investigation"
    )
    exported = service.export_project(project["id"])
    assert exported["reports"][0]["no_code_change_reason"] == (
        "The assigned task was an evidence-only investigation"
    )


def test_work_report_rejects_unstructured_test_evidence(service, project, joined_agents):
    executor, _ = joined_agents
    task = service.create_task(
        project["id"], title="Evidence change", acceptance_criteria=["Evidence is valid"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    with pytest.raises(DomainError) as failure:
        service.submit_work_report(
            project["id"],
            task["id"],
            session_id=executor["agent"]["id"],
            token=executor["token"],
            summary="Done",
            files=["src/example.py"],
            tests=[{"command": "pytest", "status": "reported"}],
        )
    assert failure.value.code == "invalid_test_evidence"


def test_task_dependencies_block_claim_until_verified(service, project, joined_agents):
    executor, reviewer = joined_agents
    prerequisite = service.create_task(
        project["id"],
        title="Foundation",
        acceptance_criteria=["Foundation works"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    dependent = service.create_task(
        project["id"],
        title="Dependent",
        acceptance_criteria=["Dependent works"],
        depends_on=[prerequisite["id"]],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]

    with pytest.raises(DomainError) as blocked:
        service.claim_task(
            project["id"], dependent["id"], executor["agent"]["id"], executor["token"]
        )
    assert blocked.value.code == "task_dependencies_incomplete"

    service.claim_task(
        project["id"], prerequisite["id"], executor["agent"]["id"], executor["token"]
    )
    service.submit_work_report(
        project["id"],
        prerequisite["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Foundation ready",
        files=["src/foundation.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    service.submit_review(
        project["id"],
        prerequisite["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="approved",
        criteria=[{"criterion": "Foundation works", "status": "passed"}],
    )
    # Approved but not yet integrated still blocks downstream claims.
    with pytest.raises(DomainError) as pending_integration:
        service.claim_task(
            project["id"], dependent["id"], reviewer["agent"]["id"], reviewer["token"]
        )
    assert pending_integration.value.code == "task_dependencies_incomplete"

    service.submit_integration(
        project["id"],
        prerequisite["id"],
        integrator_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        result="done",
        summary="Foundation integrated",
        files=["src/foundation.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    claimed = service.claim_task(
        project["id"], dependent["id"], reviewer["agent"]["id"], reviewer["token"]
    )
    assert claimed["task"]["status"] == "claimed"


def test_required_message_can_be_acknowledged(service, project, joined_agents):
    sender, receiver = joined_agents
    message = service.post_message(
        project["id"],
        session_id=sender["agent"]["id"],
        token=sender["token"],
        body="Please confirm the API contract",
        model_display_name="Model A",
        requires_ack=True,
    )
    acknowledged = service.acknowledge_event(
        project["id"],
        message["event_id"],
        receiver["agent"]["id"],
        receiver["token"],
    )
    assert acknowledged["acknowledged"] is True
    assert acknowledged["acknowledged_event_id"] == message["event_id"]
    assert acknowledged["event_id"] == acknowledged["cursor"]
    assert acknowledged["event_id"] > message["event_id"]
    assert service.snapshot(project["id"])["acknowledgements"][0]["event_id"] == message["event_id"]


def test_repeated_acknowledge_does_not_duplicate_message_acknowledged_event(
    service, project, joined_agents
):
    """#174: duplicate acknowledge is idempotent and does not spam the event stream."""
    sender, receiver = joined_agents
    message = service.post_message(
        project["id"],
        session_id=sender["agent"]["id"],
        token=sender["token"],
        body="Confirm once, not forever",
        model_display_name="Model A",
        requires_ack=True,
    )
    first = service.acknowledge_event(
        project["id"],
        message["event_id"],
        receiver["agent"]["id"],
        receiver["token"],
        request_id="ack-request-1",
    )
    assert first["acknowledged"] is True
    assert first.get("already_acknowledged") is not True
    assert first["event_id"] is not None

    replay = service.acknowledge_event(
        project["id"],
        message["event_id"],
        receiver["agent"]["id"],
        receiver["token"],
        request_id="ack-request-1",
    )
    assert replay["idempotent_replay"] is True
    assert replay["event_id"] == first["event_id"]

    # Different request_id: must not append a second message.acknowledged.
    repeated = service.acknowledge_event(
        project["id"],
        message["event_id"],
        receiver["agent"]["id"],
        receiver["token"],
        request_id="ack-request-2",
    )
    assert repeated["acknowledged"] is True
    assert repeated["already_acknowledged"] is True
    assert repeated["acknowledged_event_id"] == message["event_id"]
    assert repeated["event_id"] is None
    assert repeated["cursor"] == first["cursor"]

    events = [
        event
        for event in service.list_events(project["id"])["events"]
        if event["event_type"] == "message.acknowledged"
        and event["payload"].get("event_id") == message["event_id"]
    ]
    assert len(events) == 1


def test_archived_project_is_hidden_and_can_be_restored(service, project_dir):
    project = service.create_project(root_path=str(project_dir), name="Archivable")
    archived = service.archive_project(project["id"])
    repeated = service.archive_project(project["id"])
    assert archived["event_id"] == archived["cursor"]
    assert repeated["event_id"] is None
    assert repeated["cursor"] == archived["cursor"]
    assert service.list_projects() == []

    restored = service.create_project(root_path=str(project_dir))
    assert restored["id"] == project["id"]
    assert restored["archived_at"] is None


def test_agent_join_resolution_does_not_restore_archived_project(
    service, project_dir
):
    project = service.create_project(root_path=str(project_dir))
    service.archive_project(project["id"])

    with pytest.raises(DomainError) as archived:
        service.resolve_project_for_join(
            root_path=str(project_dir),
            registered_project_key=project["project_key"],
        )

    assert archived.value.code == "project_archived"
    assert service.list_projects() == []


def test_agent_join_resolution_and_explicit_create_reuse_repository_scope(
    service, project_dir
):
    project = service.create_project(root_path=str(project_dir))
    resolved = service.resolve_project_for_join(root_path=str(project_dir))
    assert resolved["id"] == project["id"]
    repeated = service.create_project(root_path=str(project_dir))
    assert repeated["id"] == project["id"]
    assert len(service.list_projects()) == 1


@pytest.mark.parametrize(
    "logical_path",
    [r"D:\\claw\\agentchatroom", "/srv/agentchatroom", "../agentchatroom"],
)
def test_project_scope_rejects_non_relative_logical_paths(
    service, project_dir, logical_path
):
    with pytest.raises(DomainError) as invalid_create:
        service.create_project(
            root_path=str(project_dir), logical_path=logical_path
        )
    assert invalid_create.value.code == "invalid_logical_path"

    with pytest.raises(DomainError) as invalid_join:
        service.resolve_project_for_join(
            root_path=str(project_dir), logical_path=logical_path
        )
    assert invalid_join.value.code == "invalid_logical_path"


def test_project_scope_rejects_relative_path_that_does_not_match_project_directory(
    service, tmp_path
):
    repository = tmp_path / "repository"
    api_dir = repository / "packages" / "api"
    api_dir.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repository), "init"], check=True, capture_output=True)

    with pytest.raises(DomainError) as mismatch:
        service.create_project(
            root_path=str(api_dir), logical_path="packages/web"
        )
    assert mismatch.value.code == "invalid_logical_path"


def test_archived_repository_scope_must_be_restored_instead_of_duplicated(
    service, project_dir
):
    project = service.create_project(root_path=str(project_dir))
    service.archive_project(project["id"])

    restored = service.create_project(root_path=str(project_dir))
    assert restored["id"] == project["id"]
    assert restored["archived_at"] is None


def test_deleted_project_can_be_recreated_by_first_agent_join(
    service, project_dir
):
    project = service.create_project(root_path=str(project_dir))
    service.delete_project(project["id"])

    with pytest.raises(DomainError) as orphaned:
        service.resolve_project_for_join(
            root_path=str(project_dir),
            registered_project_key=project["project_key"],
        )
    assert orphaned.value.code == "project_registration_orphaned"

    recreated = service.resolve_project_for_join(root_path=str(project_dir))
    assert recreated["id"] != project["id"]
    assert recreated["project_key"] != project["project_key"]


def test_project_can_be_permanently_deleted(service, project, joined_agents):
    service.post_message(project["id"], body="Delete this room")
    deleted = service.delete_project(project["id"])

    assert deleted == {
        "deleted": True,
        "project_id": project["id"],
        "project_name": project["name"],
    }
    assert service.list_projects() == []
    with pytest.raises(DomainError) as missing:
        service.snapshot(project["id"])
    assert missing.value.code == "project_not_found"


def test_project_settings_are_validated_updated_and_exported(
    service, project, joined_agents
):
    executor, _ = joined_agents
    updated = service.update_project(
        project["id"],
        name="Configured Room",
        settings={
            "lease_conflict_policy": "pre_commit_block",
            "roles": ["implementer", "auditor"],
            "extensions": {"example.vendor/theme": "contrast"},
        },
    )
    assert updated["project"]["name"] == "Configured Room"
    assert updated["project"]["settings"]["roles"] == ["implementer", "auditor"]

    lease = service.acquire_lease(
        project["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        path_pattern="src/export.py",
    )["lease"]
    service.release_lease(
        project["id"], lease["id"], executor["agent"]["id"], executor["token"]
    )
    exported = service.export_project(project["id"])
    assert exported["export_schema_version"] == 3
    assert exported["counts"]["reports"] == len(exported["reports"])
    assert exported["cursor"] == exported["events"][-1]["id"]
    assert exported["leases"][0]["active"] is False
    assert all("token_hash" not in agent for agent in exported["agents"])

    with pytest.raises(DomainError) as invalid:
        service.update_project(project["id"], settings={"vendor": "hardcoded"})
    assert invalid.value.code == "invalid_project_settings"


def test_room_sync_tracks_each_agent_cursor_and_unread_count(
    service, project, joined_agents
):
    first, second = joined_agents
    posted = service.post_message(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        body="Review the contract",
        model_display_name="Model A",
        priority=0,
        channel="review",
    )
    before = {agent["id"]: agent for agent in service.snapshot(project["id"])["agents"]}
    assert before[first["agent"]["id"]]["unread_count"] >= 1
    assert before[second["agent"]["id"]]["unread_count"] == 1

    synced = service.room_sync(
        project["id"],
        session_id=second["agent"]["id"],
        token=second["token"],
        after=second["cursor"],
    )
    assert synced["cursor"] == posted["cursor"]
    assert synced["unread_count"] == 0
    assert synced["events"][-1]["channel"] == "review"
    assert synced["events"][-1]["payload"]["priority"] == 0
    agents = {agent["id"]: agent for agent in synced["snapshot"]["agents"]}
    assert agents[second["agent"]["id"]]["last_read_cursor"] == posted["cursor"]
    assert agents[second["agent"]["id"]]["unread_count"] == 0
    assert agents[first["agent"]["id"]]["unread_count"] >= 1


def test_identity_unread_count_reflects_freshest_session(service, project):
    """Identity unread uses the most current session, not the stalest."""
    joined = service.join_room(
        project["id"],
        agent_key="unread-main",
        name="Unread Agent",
        client="generic",
        model="unknown",
    )
    service.post_message(
        project["id"],
        session_id=joined["agent"]["id"],
        token=joined["token"],
        body="first",
        model_display_name="Model A",
    )
    # A second session of the same identity syncs to the latest cursor.
    freshest = service.join_room(
        project["id"],
        agent_key="unread-main",
        name="Unread Agent",
        client="generic",
        model="unknown",
    )
    service.room_sync(
        project["id"],
        session_id=freshest["agent"]["id"],
        token=freshest["token"],
        after=0,
    )
    snapshot = service.snapshot(project["id"])
    identity = next(
        item
        for item in snapshot["agent_identities"]
        if item["member_id"] == freshest["agent"]["member_id"]
    )
    assert identity["session_count"] == 2
    # The stale session still has unread events, but the identity badge must
    # reflect the freshest session's knowledge (min, not max).
    stale = next(
        agent
        for agent in snapshot["agents"]
        if agent["id"] == joined["agent"]["id"]
    )
    assert stale["unread_count"] >= 1
    assert identity["unread_count"] == 0


def test_task_can_be_edited_released_and_cannot_form_dependency_cycle(
    service, project, joined_agents
):
    executor, _ = joined_agents
    first = service.create_task(
        project["id"], title="First", acceptance_criteria=["First passes"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    second = service.create_task(
        project["id"],
        title="Second",
        acceptance_criteria=["Second passes"],
        depends_on=[first["id"]],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    edited = service.update_task(
        project["id"],
        first["id"],
        title="First edited",
        description="Explicit scope",
        acceptance_criteria=["Edited criterion"],
        progress_percent=10,
        current_step="Inspecting",
        next_step="Implement",
        management_authorized=True,
    )["task"]
    assert edited["title"] == "First edited"
    assert edited["progress_percent"] == 10

    with pytest.raises(DomainError) as cycle:
        service.update_task(project["id"], first["id"], depends_on=[second["id"]],
            management_authorized=True,
        )
    assert cycle.value.code == "task_dependency_cycle"

    service.claim_task(
        project["id"], first["id"], executor["agent"]["id"], executor["token"]
    )
    blocked = service.update_task(
        project["id"],
        first["id"],
        status="blocked",
        blocker_reason="Waiting for a local service",
        session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    assert blocked["blocker_reason"] == "Waiting for a local service"
    released = service.update_task(
        project["id"],
        first["id"],
        status="todo",
        session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    assert released["owner_session_id"] is None
    assert released["blocker_reason"] == ""
    event_types = [
        event["event_type"]
        for event in service.list_events(project["id"], after=0)["events"]
    ]
    assert "task.blocked" in event_types
    assert "task.released" in event_types


def test_release_task_owner_self_release_keeps_progress_and_allows_reclaim(
    service, project, joined_agents
):
    first, second = joined_agents
    task = service.create_task(
        project["id"],
        title="Release me",
        acceptance_criteria=["Released, not cancelled"],
        actor_session_id=first["agent"]["id"],
        token=first["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], first["agent"]["id"], first["token"]
    )
    service.update_task(
        project["id"],
        task["id"],
        progress_percent=42,
        current_step="Halfway",
        next_step="Finish",
        session_id=first["agent"]["id"],
        token=first["token"],
    )

    released = service.release_task(
        project["id"],
        task["id"],
        reason_code="quota_exhausted",
        reason="Out of budget for today",
        session_id=first["agent"]["id"],
        token=first["token"],
    )

    assert released["released"] is True
    assert released["task"]["owner_session_id"] is None
    assert released["task"]["status"] == "todo"
    assert released["task"]["execution_status"] == "todo"
    assert released["task"]["progress_percent"] == 42
    assert released["task"]["current_step"] == "Halfway"
    assert released["task"]["next_step"] == "Finish"

    # The task returns to the claimable pool for a different Agent.
    reclaimed = service.claim_task(
        project["id"], task["id"], second["agent"]["id"], second["token"]
    )
    assert reclaimed["task"]["owner_session_id"] == second["agent"]["id"]


def test_release_task_management_releases_for_offline_owner_with_full_event(
    service, project, joined_agents
):
    owner, assigner = joined_agents
    task = service.create_task(
        project["id"],
        title="Management release",
        acceptance_criteria=["Event carries the whole trail"],
        actor_session_id=assigner["agent"]["id"],
        token=assigner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    assignment = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=assigner["agent"]["id"],
        token=assigner["token"],
        assigned_to_session_id=owner["agent"]["id"],
        note="will be invalidated",
    )
    service.leave_session(
        project["id"], owner["agent"]["id"], owner["token"]
    )

    released = service.release_task(
        project["id"],
        task["id"],
        reason_code="agent_unavailable",
        reason="Owner lost connection",
        management_authorized=True,
    )
    assert released["released"] is True
    assert released["invalidated_assignment_ids"] == [assignment["assignment"]["id"]]

    events = service.list_events(project["id"], after=0)["events"]
    release_event = next(
        event for event in events if event["event_type"] == "task.released"
    )
    payload = release_event["payload"]
    assert payload["initiator"] == "management"
    assert payload["previous_owner_session_id"] == owner["agent"]["id"]
    assert payload["reason_code"] == "agent_unavailable"
    assert payload["reason"] == "Owner lost connection"
    assert payload["from_execution_status"] == "claimed"
    assert payload["execution_status"] == "todo"
    assert payload["invalidated_assignment_ids"] == [assignment["assignment"]["id"]]
    assert payload["task_number"] == task["task_number"]

    # The cancelled assignment stays in history with a release provenance.
    event_types = [
        event["event_type"]
        for event in service.list_events(project["id"], after=0)["events"]
    ]
    assert "task.assignment_cancelled" in event_types


def test_release_task_rejects_non_owner_and_keeps_ownership(
    service, project, joined_agents
):
    owner, stranger = joined_agents
    task = service.create_task(
        project["id"],
        title="Not yours",
        acceptance_criteria=["Ownership protected"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    with pytest.raises(DomainError) as denied:
        service.release_task(
            project["id"],
            task["id"],
            reason_code="other",
            session_id=stranger["agent"]["id"],
            token=stranger["token"],
        )
    assert denied.value.code == "not_task_owner"
    still_owned = service.get_task(project["id"], task["id"])
    assert still_owned["owner_session_id"] == owner["agent"]["id"]
    assert still_owned["execution_status"] == "claimed"


def test_release_task_after_changes_requested_preserves_verification_state(
    service, project, joined_agents
):
    owner, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Returned work",
        acceptance_criteria=["Fix and resubmit"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        summary="First attempt",
        files=["src/fix.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="changes_requested",
        criteria=[
            {
                "criterion": "Fix and resubmit",
                "status": "failed",
                "evidence": "Needs another pass",
            },
        ],
        notes="Needs another pass",
    )
    reviewed = service.get_task(project["id"], task["id"])
    assert reviewed["verification_status"] == "changes_requested"
    assert reviewed["execution_status"] == "in_progress"

    released = service.release_task(
        project["id"],
        task["id"],
        reason_code="reassignment_needed",
        reason="Hand the fixes to someone else",
        management_authorized=True,
    )
    assert released["task"]["status"] == "todo"
    assert released["task"]["verification_status"] == "changes_requested"
    assert released["task"]["integration_status"] == "pending"


def test_release_task_is_idempotent_for_todo_and_rejects_terminal_phases(
    service, project, joined_agents
):
    owner, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Idempotent release",
        acceptance_criteria=["No duplicate events"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]

    first_release = service.release_task(
        project["id"], task["id"], reason_code="other",
        management_authorized=True,
    )
    assert first_release["released"] is False
    assert first_release["already_released"] is True
    second_release = service.release_task(
        project["id"], task["id"], reason_code="other",
        management_authorized=True,
    )
    assert second_release["released"] is False
    assert second_release["already_released"] is True

    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        summary="Awaiting verification",
        files=["src/idempotent.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    awaiting = service.get_task(project["id"], task["id"])
    assert awaiting["execution_status"] == "completed"
    with pytest.raises(DomainError) as terminal:
        service.release_task(
            project["id"], task["id"], reason_code="other",
            management_authorized=True,
        )
    assert terminal.value.code == "task_not_releasable"

    with pytest.raises(DomainError) as bad_reason:
        service.release_task(
            project["id"],
            service.create_task(
                project["id"],
                title="Another task",
                acceptance_criteria=["c"],
                actor_session_id=owner["agent"]["id"],
                token=owner["token"],
            )["task"]["id"],
            reason_code="because",
            management_authorized=True,
        )
    assert bad_reason.value.code == "invalid_release_reason_code"


def test_readonly_lease_does_not_conflict_and_heartbeat_preserves_ttl(
    service, project, joined_agents
):
    first, second = joined_agents
    exclusive = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/auth/**",
        ttl_seconds=600,
    )["lease"]
    readonly = service.acquire_lease(
        project["id"],
        session_id=second["agent"]["id"],
        token=second["token"],
        path_pattern="src/auth/login.py",
        mode="readonly",
    )["lease"]
    assert readonly["active"] is True

    service.heartbeat(project["id"], first["agent"]["id"], first["token"])
    renewed = next(
        lease
        for lease in service.list_leases(project["id"])
        if lease["id"] == exclusive["id"]
    )
    seconds_remaining = (parse_time(renewed["expires_at"]) - utc_now()).total_seconds()
    assert renewed["ttl_seconds"] == 600
    assert 590 <= seconds_remaining <= 600


def test_pre_commit_policy_blocks_files_held_by_another_agent(
    service, project, joined_agents
):
    first, second = joined_agents
    service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/security/**",
        mode="exclusive",
    )
    advisory = service.check_leases(
        project["id"],
        paths=["src/security/login.py"],
        session_id=second["agent"]["id"],
        token=second["token"],
    )
    assert advisory["policy"] == "advisory"
    assert advisory["blocked"] is False
    assert len(advisory["conflicts"]) == 1

    service.update_project(
        project["id"],
        settings={
            "lease_conflict_policy": "pre_commit_block",
            "roles": [],
            "extensions": {},
        },
    )
    with pytest.raises(DomainError) as blocked:
        service.check_leases(
            project["id"],
            paths=["src/security/login.py"],
            session_id=second["agent"]["id"],
            token=second["token"],
        )
    assert blocked.value.code == "pre_commit_blocked"
    assert blocked.value.details["blocked"] is True
    assert any(
        event["event_type"] == "lease.pre_commit_blocked"
        for event in service.list_events(project["id"], after=0)["events"]
    )


def test_agent_is_derived_offline_after_heartbeat_timeout(
    service, project, joined_agents
):
    agent, _ = joined_agents
    stale = (utc_now() - timedelta(seconds=service.settings.heartbeat_timeout_seconds + 1)).isoformat().replace("+00:00", "Z")
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_sessions SET last_heartbeat = ? WHERE id = ?",
            (stale, agent["agent"]["id"]),
        )
        connection.execute(
            "UPDATE events SET created_at = ? WHERE actor_session_id = ?",
            (stale, agent["agent"]["id"]),
        )

    current = next(
        item
        for item in service.snapshot(project["id"])["agents"]
        if item["id"] == agent["agent"]["id"]
    )
    assert current["status"] == "offline"


def test_agent_stays_online_with_recent_activity_despite_stale_heartbeat(
    service, project, joined_agents
):
    agent, _ = joined_agents
    stale = (utc_now() - timedelta(seconds=service.settings.heartbeat_timeout_seconds + 1)).isoformat().replace("+00:00", "Z")
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_sessions SET last_heartbeat = ? WHERE id = ?",
            (stale, agent["agent"]["id"]),
        )

    # The agent keeps acting after its background heartbeat went stale.
    service.post_message(
        project["id"],
        body="Still alive",
        session_id=agent["agent"]["id"],
        token=agent["token"],
        model_display_name="Model A",
    )

    current = next(
        item
        for item in service.snapshot(project["id"])["agents"]
        if item["id"] == agent["agent"]["id"]
    )
    assert current["status"] != "offline"


def test_live_owner_lease_is_not_silently_taken_over_by_the_same_identity(
    service, project, joined_agents
):
    """A live Session of the same identity keeps its lease until it says so.

    Joining the room is not consent to lose work: ``join_room`` explicitly
    promises it never closes another Session nor moves its work. A successor
    that wants the scope must therefore say ``takeover=True`` (or wait for the
    predecessor to release). Only the very last assertion below - a Session the
    liveness evidence proves gone - is allowed to transfer silently.
    """
    first, second = joined_agents
    lease = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/reclaimable/**",
    )["lease"]

    # Presence is display-only, so a stale heartbeat alone does not invalidate
    # the lease: the predecessor is still the owner and still connected.
    stale = (
        utc_now() - timedelta(seconds=service.settings.heartbeat_timeout_seconds + 1)
    ).isoformat().replace("+00:00", "Z")
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_sessions SET last_heartbeat = ? WHERE id = ?",
            (stale, first["agent"]["id"]),
        )

    history = service.list_leases(project["id"], include_inactive=True)
    stale_lease = next(item for item in history if item["id"] == lease["id"])
    assert stale_lease["active"] is True
    assert "reclaimable" not in stale_lease
    # 静默 owner 的租约仍然挡住他成员的同范围申请。
    with pytest.raises(DomainError) as excinfo:
        service.acquire_lease(
            project["id"],
            session_id=second["agent"]["id"],
            token=second["token"],
            path_pattern="src/reclaimable/file.py",
        )
    assert excinfo.value.code == "lease_conflict"

    successor = service.join_room(
        project["id"],
        name="Builder successor",
        client="codex",
        model="test-model",
        role="executor",
    )
    # Same identity, live predecessor, no explicit intent: refused, and the
    # predecessor's lease survives the refusal untouched.
    with pytest.raises(DomainError) as live_owner:
        service.acquire_lease(
            project["id"],
            session_id=successor["agent"]["id"],
            token=successor["token"],
            path_pattern="src/reclaimable/**",
        )
    assert live_owner.value.code == "lease_owner_session_connected"
    assert live_owner.value.details["owner_session_id"] == first["agent"]["id"]
    assert (
        live_owner.value.details["required_action"]
        == "release_lease_or_takeover_true"
    )
    still_held = next(
        item
        for item in service.list_leases(project["id"], include_inactive=True)
        if item["id"] == lease["id"]
    )
    assert still_held["released_at"] is None
    assert not any(
        (event.get("payload") or {}).get("reason", "").startswith("same_member_takeover")
        for event in service.list_events(project["id"], after=0)["events"]
        if event["event_type"] == "lease.released"
    )

    # The explicit, audited path: takeover=True preempts the live owner and
    # records which predecessor it displaced and why.
    acquired = service.acquire_lease(
        project["id"],
        session_id=successor["agent"]["id"],
        token=successor["token"],
        # Acquiring a narrower scope must NOT retire the identity's broader
        # lease (#235); that direction is covered in tests/test_lease_scope.py.
        path_pattern="src/reclaimable/**",
        takeover=True,
    )
    assert acquired["lease"]["active"] is True

    history = service.list_leases(project["id"], include_inactive=True)
    released = next(item for item in history if item["id"] == lease["id"])
    assert released["released_at"] is not None
    takeover_event = next(
        event
        for event in service.list_events(project["id"], after=0)["events"]
        if event["event_type"] == "lease.released"
        and (event.get("payload") or {}).get("lease_id") == lease["id"]
    )
    assert takeover_event["actor_session_id"] == successor["agent"]["id"]
    payload = takeover_event["payload"]
    assert payload["reason"] == "same_member_takeover_explicit"
    # Attributable: the log names the displaced Session, so an operator can
    # tell which conversation lost the scope rather than only that it did.
    assert payload["predecessor_session_id"] == first["agent"]["id"]
    assert payload["predecessor_proven_gone"] is False


def test_lease_of_a_session_with_a_reaped_transport_transfers_without_a_takeover_flag(
    service, project, joined_agents
):
    """A predecessor whose transport is reaped needs no takeover flag.

    This is the one silent case that stays. A dead transport cannot release
    anything, so requiring an explicit flag from the successor would strand the
    scope until the TTL lapsed - the takeover flag would be unobtainable in
    exactly the case it exists for. It is still recorded, and recorded
    differently from the deliberate takeover above, so reading the log tells the
    two apart. Note the predecessor never leaves the room here: it crashed.
    """
    first, _ = joined_agents
    lease = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/recoverable/**",
    )["lease"]

    # A crashed Session: still inside the heartbeat window, so silence alone
    # proves nothing, but the transport probe positively reports it gone.
    service.transport_liveness_check = lambda project_id, session_id: "gone"

    successor = service.join_room(
        project["id"],
        name="Builder successor",
        client="codex",
        model="test-model",
        role="executor",
    )
    acquired = service.acquire_lease(
        project["id"],
        session_id=successor["agent"]["id"],
        token=successor["token"],
        path_pattern="src/recoverable/**",
    )
    assert acquired["lease"]["active"] is True

    takeover_event = next(
        event
        for event in service.list_events(project["id"], after=0)["events"]
        if event["event_type"] == "lease.released"
        and (event.get("payload") or {}).get("lease_id") == lease["id"]
    )
    assert takeover_event["actor_session_id"] == successor["agent"]["id"]
    assert takeover_event["payload"]["reason"] == "same_member_takeover"
    assert takeover_event["payload"]["predecessor_session_id"] == first["agent"]["id"]
    assert takeover_event["payload"]["predecessor_proven_gone"] is True
    assert takeover_event["payload"]["predecessor_transport_state"] == "gone"


def test_a_silent_predecessor_is_not_treated_as_proven_gone(
    service, project, joined_agents
):
    """Silence plus no transport probe is absence of evidence, not evidence.

    This is the negative case that keeps the exemption honest: with the probe
    reporting nothing, a predecessor that merely went quiet must still block a
    same-identity successor, otherwise the exemption above would quietly become
    "any timeout transfers the lease" and AC1 would be unmet in practice.
    """
    first, _ = joined_agents
    lease = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/quiet/**",
    )["lease"]
    stale = (
        utc_now() - timedelta(seconds=service.settings.heartbeat_timeout_seconds + 1)
    ).isoformat().replace("+00:00", "Z")
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE agent_sessions SET last_heartbeat = ? WHERE id = ?",
            (stale, first["agent"]["id"]),
        )

    successor = service.join_room(
        project["id"],
        name="Builder successor",
        client="codex",
        model="test-model",
        role="executor",
    )
    with pytest.raises(DomainError) as quiet_owner:
        service.acquire_lease(
            project["id"],
            session_id=successor["agent"]["id"],
            token=successor["token"],
            path_pattern="src/quiet/**",
        )
    assert quiet_owner.value.code == "lease_owner_session_connected"
    assert quiet_owner.value.details["owner_transport_state"] in {
        "unavailable",
        "not_checked",
    }
    still_held = next(
        item
        for item in service.list_leases(project["id"], include_inactive=True)
        if item["id"] == lease["id"]
    )
    assert still_held["released_at"] is None


def test_git_worktrees_share_room_and_logical_projects_remain_distinct(
    service, tmp_path
):
    repository = tmp_path / "repository"
    worktree = tmp_path / "worktree"
    repository.mkdir()

    def git(*arguments: str) -> None:
        subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )

    git("init", "-b", "main")
    git("config", "user.email", "mvp@example.invalid")
    git("config", "user.name", "MVP Test")
    git("remote", "add", "origin", "https://example.invalid/team/project.git")
    (repository / "README.md").write_text("test\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-m", "initial")
    git("worktree", "add", "-b", "feature", str(worktree))

    primary = service.create_project(root_path=str(repository))
    alternate = service.create_project(root_path=str(worktree))
    assert primary["id"] == alternate["id"]
    first = service.join_room(
        primary["id"],
        agent_key="first-worktree-main",
        name="First Worktree",
        client="client-one",
        model="unknown",
        worktree=str(repository),
    )
    second = service.join_room(
        alternate["id"],
        agent_key="second-worktree-main",
        name="Second Worktree",
        client="client-two",
        model="unknown",
        worktree=str(worktree),
    )
    assert first["agent"]["project_id"] == second["agent"]["project_id"]

    api_dir = repository / "packages" / "api"
    web_dir = repository / "packages" / "web"
    api_dir.mkdir(parents=True)
    web_dir.mkdir(parents=True)
    api_project = service.create_project(root_path=str(api_dir))
    web_project = service.create_project(root_path=str(web_dir))
    assert api_project["id"] != web_project["id"]


def test_acquire_lease_is_idempotent_for_same_owner_and_scope(
    service, project, joined_agents
):
    owner, _ = joined_agents
    first = service.acquire_lease(
        project["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/app/**",
        mode="exclusive",
        reason="editing",
    )
    assert first.get("already_held") is not True

    repeated = service.acquire_lease(
        project["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/app/**",
        mode="exclusive",
        reason="editing",
    )
    assert repeated["already_held"] is True
    assert repeated["lease"]["id"] == first["lease"]["id"]
    assert repeated["event_id"] is None

    rows = service.list_leases(project["id"])
    matching = [r for r in rows if r["path_pattern"] == "src/app/**"]
    assert len(matching) == 1


def test_release_lease_is_idempotent_and_owner_gated(
    service, project, joined_agents
):
    owner, stranger = joined_agents
    lease = service.acquire_lease(
        project["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/once/**",
    )
    lease_id = lease["lease"]["id"]

    with pytest.raises(DomainError) as denied:
        service.release_lease(
            project["id"],
            lease_id,
            stranger["agent"]["id"],
            stranger["token"],
        )
    assert denied.value.code == "not_lease_owner"

    released = service.release_lease(
        project["id"], lease_id, owner["agent"]["id"], owner["token"]
    )
    assert released["released"] is True

    repeated = service.release_lease(
        project["id"], lease_id, owner["agent"]["id"], owner["token"]
    )
    assert repeated["released"] is False
    assert repeated["already_released"] is True
    assert repeated["event_id"] is None

    event_types = [
        event["event_type"]
        for event in service.list_events(project["id"], after=0)["events"]
    ]
    assert event_types.count("lease.released") == 1


def test_expired_lease_is_lazily_reclaimed_and_reassignable(
    service, project, joined_agents
):
    from agentchatroom.database import Database

    first, second = joined_agents
    lease = service.acquire_lease(
        project["id"],
        session_id=first["agent"]["id"],
        token=first["token"],
        path_pattern="src/gone/**",
        mode="exclusive",
        ttl_seconds=1,
    )
    lease_id = lease["lease"]["id"]
    # Simulate wall-clock expiry without sleeping: push expires_at into the past.
    with service.database.connect(write=True) as connection:
        connection.execute(
            "UPDATE file_leases SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00Z", lease_id),
        )

    # The expired lease no longer blocks the same scope for another agent.
    reacquired = service.acquire_lease(
        project["id"],
        session_id=second["agent"]["id"],
        token=second["token"],
        path_pattern="src/gone/**",
        mode="exclusive",
    )
    assert reacquired["lease"]["path_pattern"] == "src/gone/**"

    snapshot = service.snapshot(project["id"])
    active_ids = {item["id"] for item in snapshot["leases"]}
    assert lease_id not in active_ids


def test_concurrent_conflicting_acquires_have_single_winner(
    service, project, joined_agents
):
    import threading

    first, second = joined_agents
    results: dict[str, dict] = {}
    errors: dict[str, object] = {}

    def attempt(name, agent):
        try:
            results[name] = service.acquire_lease(
                project["id"],
                session_id=agent["agent"]["id"],
                token=agent["token"],
                path_pattern="src/race/**",
                mode="exclusive",
            )
        except DomainError as error:
            errors[name] = error

    threads = [
        threading.Thread(target=attempt, args=("first", first)),
        threading.Thread(target=attempt, args=("second", second)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 1
    winner_error = errors[next(iter(errors))]
    assert winner_error.code == "lease_conflict"


def test_invalid_lease_conflict_policy_is_rejected(service, project):
    with pytest.raises(DomainError) as rejected:
        service.update_project(
            project["id"],
            settings={"lease_conflict_policy": "oops"},
        )
    assert rejected.value.code == "invalid_project_settings"
    unchanged = service.get_project(project["id"])
    assert unchanged["settings"]["lease_conflict_policy"] == "advisory"


def test_task_release_payload_reports_released_lease_ids(
    service, project, joined_agents
):
    owner, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Release with lease",
        acceptance_criteria=["Lease cleanup visible"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    lease = service.acquire_lease(
        project["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/tied-to-task/**",
        task_id=task["id"],
    )
    lease_id = lease["lease"]["id"]

    released = service.release_task(
        project["id"],
        task["id"],
        reason_code="other",
        reason="lease cleanup check",
        management_authorized=True,
    )
    assert lease_id in released["released_lease_ids"]

    events = service.list_events(project["id"], after=0)["events"]
    release_event = next(
        event for event in events if event["event_type"] == "task.released"
    )
    assert release_event["payload"]["released_lease_ids"] == [lease_id]


def test_duplicate_review_and_integration_are_rejected_structurally(
    service, project, joined_agents
):
    executor, reviewer = joined_agents
    task = service.create_task(
        project["id"],
        title="Single review only",
        acceptance_criteria=["Works"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Ready",
        files=["src/done.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    service.submit_review(
        project["id"],
        task["id"],
        reviewer_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        verdict="approved",
        criteria=[{"criterion": "Works", "status": "passed", "evidence": "ok"}],
    )

    with pytest.raises(DomainError) as duplicate_review:
        service.submit_review(
            project["id"],
            task["id"],
            reviewer_session_id=reviewer["agent"]["id"],
            token=reviewer["token"],
            verdict="approved",
            criteria=[{"criterion": "Works", "status": "passed"}],
        )
    assert duplicate_review.value.code == "invalid_transition"

    service.submit_integration(
        project["id"],
        task["id"],
        integrator_session_id=reviewer["agent"]["id"],
        token=reviewer["token"],
        result="done",
        summary="Integrated",
        files=["src/done.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )
    with pytest.raises(DomainError) as duplicate_integration:
        service.submit_integration(
            project["id"],
            task["id"],
            integrator_session_id=reviewer["agent"]["id"],
            token=reviewer["token"],
            result="done",
            summary="Integrated again",
            files=["src/done.py"],
            tests=[{"command": "pytest", "exit_code": 0}],
        )
    assert duplicate_integration.value.code == "task_already_integrated"


def test_concurrent_reviews_have_single_winner(service, project, joined_agents):
    import threading

    executor, first_reviewer = joined_agents
    # client 决定持久软件身份：不同 reviewer 必须用不同 client，
    # 否则同一身份的重入会替换上一个 Session（session_closed）。
    second_reviewer = service.join_room(
        project["id"],
        agent_key="second-reviewer-main",
        name="Second Reviewer",
        client="grok-build",
        model="test-model",
        role="reviewer",
    )
    task = service.create_task(
        project["id"],
        title="Race review",
        acceptance_criteria=["Works"],
        actor_session_id=executor["agent"]["id"],
        token=executor["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], executor["agent"]["id"], executor["token"]
    )
    service.submit_work_report(
        project["id"],
        task["id"],
        session_id=executor["agent"]["id"],
        token=executor["token"],
        summary="Ready",
        files=["src/race.py"],
        tests=[{"command": "pytest", "exit_code": 0}],
    )

    results: list[str] = []
    errors: list[str] = []

    def attempt(name, agent):
        try:
            service.submit_review(
                project["id"],
                task["id"],
                reviewer_session_id=agent["agent"]["id"],
                token=agent["token"],
                verdict="approved",
                criteria=[{"criterion": "Works", "status": "passed"}],
            )
            results.append(name)
        except DomainError as error:
            errors.append(error.code)

    threads = [
        threading.Thread(target=attempt, args=("first", first_reviewer)),
        threading.Thread(target=attempt, args=("second", second_reviewer)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # 恰好一个 reviewer 胜出（不限定是哪一个），另一个得到结构化拒绝。
    assert len(results) == 1
    assert errors == ["invalid_transition"]


def test_concurrent_release_has_single_winner_and_idempotent_loser(
    service, project, joined_agents
):
    import threading

    owner, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Concurrent release",
        acceptance_criteria=["One release wins"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )

    outcomes: list[dict] = []

    def attempt():
        outcomes.append(
            service.release_task(
                project["id"], task["id"], reason_code="other",
                management_authorized=True,
            )
        )

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(outcomes) == 2
    # 管理端代释放是幂等的：两线程串行进入写事务后，恰好一个真实释放，
    # 另一个看到 todo 幂等返回，事件只写一条。
    assert sum(1 for item in outcomes if item.get("released") is True) == 1
    events = service.list_events(project["id"], after=0)["events"]
    assert len([e for e in events if e["event_type"] == "task.released"]) == 1


def test_idempotent_request_id_does_not_duplicate_events(
    service, project, joined_agents
):
    owner, _ = joined_agents
    kwargs = dict(
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/idem/**",
        mode="exclusive",
    )
    first = service.acquire_lease(project["id"], request_id="req-lease-1", **kwargs)
    replay = service.acquire_lease(project["id"], request_id="req-lease-1", **kwargs)

    assert replay["lease"]["id"] == first["lease"]["id"]
    assert replay["event_id"] == first["event_id"]
    events = service.list_events(project["id"], after=0)["events"]
    assert len([e for e in events if e["event_type"] == "lease.acquired"]) == 1


def test_project_roles_setting_is_a_deduplicated_readonly_convention(
    service, project
):
    """Regression for task #55: the roles list is a collaboration
    convention — normalization dedupes and drops blanks, and no code path
    derives permissions from it."""
    # 空白项被结构化拒绝，而不是静默吞掉。
    with pytest.raises(DomainError) as blank:
        service.update_project(
            project["id"],
            settings={"roles": ["reviewer", ""]},
        )
    assert blank.value.code == "invalid_project_settings"

    # 合法输入保序去重（含前后空格归一）。
    updated = service.update_project(
        project["id"],
        settings={"roles": ["reviewer", " reviewer ", "reviewer", "executor"]},
    )
    assert updated["project"]["settings"]["roles"] == ["reviewer", "executor"]

    # The setting is storage/projection only: nothing in the services
    # module reads roles to gate an operation.
    from agentchatroom import services

    source = open(services.__file__, encoding="utf-8").read()
    authenticate_body = source[source.index("def _authenticate"):source.index("def _credential_dict")]
    assert "roles" not in authenticate_body


def test_release_task_supports_blocked_tasks_and_clears_blocker_reason(
    service, project, joined_agents
):
    owner, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Blocked then released",
        acceptance_criteria=["Blocker cleared on release"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    blocked = service.update_task(
        project["id"],
        task["id"],
        status="blocked",
        blocker_reason="Waiting for credentials",
        session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    assert blocked["status"] == "blocked"

    released = service.release_task(
        project["id"],
        task["id"],
        reason_code="agent_unavailable",
        reason="Cannot proceed while blocked",
        management_authorized=True,
    )
    assert released["released"] is True
    assert released["task"]["status"] == "todo"
    assert released["task"]["blocker_reason"] == ""

    events = service.list_events(project["id"], after=0)["events"]
    payload = next(
        e["payload"] for e in events if e["event_type"] == "task.released"
    )
    assert payload["cleared_blocker_reason"] == "Waiting for credentials"
    assert payload["reason"] == "Cannot proceed while blocked"


def test_release_request_id_replay_does_not_duplicate_release_event(
    service, project, joined_agents
):
    owner, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Release replay",
        acceptance_criteria=["Replay is idempotent"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    first = service.release_task(
        project["id"],
        task["id"],
        reason_code="user_requested",
        reason="replay check",
        request_id="req-release-replay",
        management_authorized=True,
    )
    assert first["released"] is True
    replay = service.release_task(
        project["id"],
        task["id"],
        reason_code="user_requested",
        reason="replay check",
        request_id="req-release-replay",
        management_authorized=True,
    )
    assert replay["event_id"] == first["event_id"]
    events = service.list_events(project["id"], after=0)["events"]
    assert len([e for e in events if e["event_type"] == "task.released"]) == 1


def test_release_invalidates_pending_handoff_and_keeps_history(
    service, project, joined_agents
):
    owner, successor = joined_agents
    task = service.create_task(
        project["id"],
        title="Handoff then release",
        acceptance_criteria=["Handoff invalidated by release"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    handoff = service.handoff_task(
        project["id"],
        task["id"],
        from_session_id=owner["agent"]["id"],
        token=owner["token"],
        to_session_id=successor["agent"]["id"],
        summary="Take over please",
        completed_items=["claim", "context"],
        next_step="Continue the work",
    )
    handoff_id = handoff["handoff"]["id"]

    released = service.release_task(
        project["id"],
        task["id"],
        reason_code="reassignment_needed",
        reason="Release invalidates the pending handoff",
        management_authorized=True,
    )
    assert released["invalidated_handoff_ids"] == [handoff_id]
    events = service.list_events(project["id"], after=0)["events"]
    payload = next(
        e["payload"] for e in events if e["event_type"] == "task.released"
    )
    assert payload["invalidated_handoff_ids"] == [handoff_id]


def test_release_keeps_other_task_leases_of_the_same_session(
    service, project, joined_agents
):
    owner, _ = joined_agents
    released_task = service.create_task(
        project["id"],
        title="Release one",
        acceptance_criteria=["Only tied leases released"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    untouched_task = service.create_task(
        project["id"],
        title="Keep one",
        acceptance_criteria=["Untouched lease survives"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], released_task["id"], owner["agent"]["id"], owner["token"]
    )
    service.claim_task(
        project["id"], untouched_task["id"], owner["agent"]["id"], owner["token"]
    )
    tied = service.acquire_lease(
        project["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/tied/**",
        task_id=released_task["id"],
    )
    other = service.acquire_lease(
        project["id"],
        session_id=owner["agent"]["id"],
        token=owner["token"],
        path_pattern="src/other-task/**",
        task_id=untouched_task["id"],
    )

    service.release_task(
        project["id"], released_task["id"], reason_code="other",
        management_authorized=True,
    )
    # 同 Session 为其他任务持有的租约必须存活。
    leases = service.list_leases(project["id"])
    still_active = {
        item["id"] for item in leases if item.get("released_at") is None
    }
    assert other["lease"]["id"] in still_active
    assert tied["lease"]["id"] not in still_active


def test_cancelled_tasks_reject_release(service, project, joined_agents):
    owner, _ = joined_agents
    task = service.create_task(
        project["id"],
        title="Cancelled stays cancelled",
        acceptance_criteria=["Terminal stays terminal"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )
    service.update_task(
        project["id"],
        task["id"],
        status="cancelled",
        session_id=owner["agent"]["id"],
        token=owner["token"],
    )
    with pytest.raises(DomainError) as terminal:
        service.release_task(project["id"], task["id"], reason_code="other",
            management_authorized=True,
        )
    assert terminal.value.code == "task_not_releasable"


def test_release_and_claim_race_admits_exactly_one_successor(
    service, project, joined_agents
):
    import threading

    owner, first_successor = joined_agents
    second_successor = service.join_room(
        project["id"],
        agent_key="race-successor-main",
        name="Race Successor",
        client="grok-build",
        model="test-model",
        role="executor",
    )
    task = service.create_task(
        project["id"],
        title="Release/claim race",
        acceptance_criteria=["Exactly one successor"],
        actor_session_id=owner["agent"]["id"],
        token=owner["token"],
    )["task"]
    service.claim_task(
        project["id"], task["id"], owner["agent"]["id"], owner["token"]
    )

    gate = threading.Barrier(3)
    outcomes: list[str] = []
    errors: list[str] = []

    def do_release():
        gate.wait()
        try:
            result = service.release_task(
                project["id"], task["id"], reason_code="other",
                management_authorized=True,
            )
            outcomes.append("released" if result["released"] else "already")
        except DomainError as error:
            errors.append(error.code)

    def do_claim(agent):
        gate.wait()
        try:
            service.claim_task(
                project["id"], task["id"], agent["agent"]["id"], agent["token"]
            )
            outcomes.append("claimed")
        except DomainError as error:
            errors.append(error.code)

    threads = [
        threading.Thread(target=do_release),
        threading.Thread(target=do_claim, args=(first_successor,)),
        threading.Thread(target=do_claim, args=(second_successor,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # The concurrent interleaving is nondeterministic, but every legal
    # schedule must end in a coherent state: release recorded exactly once,
    # no ghost ownership, and any claim error is a structured rejection.
    assert "released" in outcomes or "already" in outcomes
    assert len(outcomes) + len(errors) == 3
    assert not [e for e in errors if e == "session_closed"]
    events = service.list_events(project["id"], after=0)["events"]
    released_events = [e for e in events if e["event_type"] == "task.released"]
    assert len(released_events) == 1
    final = service.get_task(project["id"], task["id"])
    assert final["status"] in {"todo", "claimed"}
    if final["status"] == "todo":
        assert final["owner_session_id"] is None
    else:
        assert final["owner_session_id"] in {
            first_successor["agent"]["id"],
            second_successor["agent"]["id"],
        }


def test_reassignment_supersedes_stale_pending_assignment_atomically(
    service, project, joined_agents
):
    """Regression for task #56: re-assigning a task supersedes the stale
    pending assignment in the same write transaction, leaving exactly one
    pending assignment for the new target and a structured rejection (not
    a silent takeover) if the stale target still tries to acknowledge."""
    manager_a, first_target = joined_agents
    second_target = service.join_room(
        project["id"],
        agent_key="reassign-target-main",
        name="Reassign Target",
        client="trae",
        model="test-model",
        role="executor",
    )
    task = service.create_task(
        project["id"],
        title="Atomic reassignment",
        acceptance_criteria=["One pending assignment at a time"],
        actor_session_id=first_target["agent"]["id"],
        token=first_target["token"],
    )["task"]

    first = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=manager_a["agent"]["id"],
        token=manager_a["token"],
        assigned_to_session_id=first_target["agent"]["id"],
        note="please handle",
    )
    assert first["assignment"]["status"] == "pending"

    second = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=manager_a["agent"]["id"],
        token=manager_a["token"],
        assigned_to_member_id=first_target["agent"]["member_id"],
        note="reassigned to the same scope via identity",
    )
    # 同目标重复指派幂等，不产生第二条 pending。
    assert second["assignment"]["id"] == first["assignment"]["id"]

    third = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=manager_a["agent"]["id"],
        token=manager_a["token"],
        assigned_to_session_id=second_target["agent"]["id"],
        note="switching targets",
    )
    assert third["assignment"]["status"] == "pending"

    assignments = [
        row
        for row in service.list_events(project["id"], after=0)["events"]
        if row["event_type"] == "task.assignment_cancelled"
    ]
    superseded = next(
        event
        for event in assignments
        if event["payload"].get("by") == "reassign"
    )
    assert superseded["payload"]["assignment_id"] == first["assignment"]["id"]

    # 旧目标失效后再确认被结构化拒绝，不能重新夺回任务。
    with pytest.raises(DomainError) as stale_ack:
        service.acknowledge_task_assignment(
            project["id"],
            task["id"],
            first["assignment"]["id"],
            session_id=first_target["agent"]["id"],
            token=first_target["token"],
            response="accepted",
        )
    assert stale_ack.value.code == "assignment_already_acknowledged"

    accepted = service.acknowledge_task_assignment(
        project["id"],
        task["id"],
        third["assignment"]["id"],
        session_id=second_target["agent"]["id"],
        token=second_target["token"],
        response="accepted",
    )
    assert accepted["assignment"]["status"] == "accepted"
    assert accepted["task"]["owner_session_id"] == second_target["agent"]["id"]


def test_query_audit_supports_backward_paging_with_filters(service, project):
    for number in range(6):
        service.post_message(project["id"], body=f"audit paging {number}")

    latest = service.query_audit(project["id"], limit=1)["latest_cursor"]
    forward = service.query_audit(project["id"], limit=2)
    assert forward["has_newer"] is True
    assert forward["has_older"] is False
    assert len(forward["events"]) == 2

    tail = service.query_audit(project["id"], before=latest + 1, limit=3)
    assert [event["project_seq"] for event in tail["events"]] == sorted(
        event["project_seq"] for event in tail["events"]
    )
    assert tail["events"][-1]["project_seq"] == latest
    assert tail["has_newer"] is False
    assert tail["has_older"] is True

    earlier = service.query_audit(
        project["id"], before=tail["events"][0]["project_seq"], limit=3
    )
    assert earlier["events"] and earlier["events"][-1]["project_seq"] < tail["events"][0]["project_seq"]
    assert earlier["has_newer"] is True

    window = service.query_audit(
        project["id"],
        after=earlier["events"][-1]["project_seq"],
        before=latest + 1,
        limit=100,
    )
    merged = [event["project_seq"] for event in window["events"]]
    assert merged == sorted(set(merged))
    assert window["events"][0]["project_seq"] == earlier["events"][-1]["project_seq"] + 1

    with pytest.raises(DomainError) as conflicted:
        service.query_audit(project["id"], after=5, before=5)
    assert conflicted.value.code == "conflicting_audit_window"

    typed = service.query_audit(
        project["id"], before=latest + 1, limit=10, event_type="message.message"
    )
    assert typed["events"]
    assert all(event["event_type"] == "message.message" for event in typed["events"])


def test_snapshot_agents_projection_is_slimmed_for_frontend(service, project, tmp_path):
    """Task #94: historical sessions stay in the database, but the snapshot
    only carries the fields the frontend renders (name lookups, presence,
    leave semantics) — heavy operational fields stay out of the payload."""
    joined = service.join_room(
        project["id"],
        name="Slim Agent",
        client="slim",
        model="m1",
        role="executor",
        branch="feature-x",
        worktree=str(tmp_path),
        capabilities={"mcp": True},
        metadata={"team": "core"},
    )
    session_id = joined["agent"]["id"]
    service.leave_session(project["id"], session_id, joined["token"])

    agents = service.snapshot(project["id"])["agents"]
    assert len(agents) == 1
    agent = agents[0]
    assert agent["id"] == session_id
    assert agent["name"] == "Slim Agent"
    assert agent["left_at"] is not None
    for heavy_field in (
        "token_expires_at",
        "branch",
        "worktree",
        "capabilities",
        "metadata",
        "member_id",
        "agent_key",
    ):
        assert heavy_field not in agent, heavy_field


def test_register_workspace_rejects_control_characters_and_relative_paths(
    service, project, tmp_path
):
    bell_path = "D:\claw\x07gentchatroom"
    with pytest.raises(DomainError) as control_error:
        service.register_workspace(
            project["id"], host_key="h1", host_name="H1", local_path=bell_path
        )
    assert control_error.value.code == "invalid_workspace"
    assert "control characters" in control_error.value.message

    with pytest.raises(DomainError) as relative_error:
        service.register_workspace(
            project["id"], host_key="h2", host_name="H2", local_path="relative/path"
        )
    assert relative_error.value.code == "invalid_workspace"
    assert "absolute path" in relative_error.value.message

    with pytest.raises(DomainError) as worktree_error:
        service.register_workspace(
            project["id"],
            host_key="h3",
            host_name="H3",
            local_path=str(tmp_path),
            worktree="bad\x1fpath",
        )
    assert worktree_error.value.code == "invalid_workspace"

    registered = service.register_workspace(
        project["id"],
        host_key="h4",
        host_name="H4",
        local_path=str(tmp_path),
        worktree=str(tmp_path),
    )
    assert registered["workspace"]["display_path"] == str(tmp_path)


def test_register_workspace_accepts_cross_platform_absolute_paths(
    service, project
):
    windows_path = r"C:\workspace\project"
    reg_win = service.register_workspace(
        project["id"], host_key="win_host", host_name="WinHost", local_path=windows_path
    )
    # local_path is the identity, so it is canonicalised; the text the caller
    # typed stays readable in display_path (#255).
    from agentchatroom.services import canonical_workspace_key

    assert reg_win["workspace"]["local_path"] == canonical_workspace_key(windows_path)
    assert reg_win["workspace"]["display_path"] == windows_path

    posix_path = "/home/agent/workspace"
    reg_posix = service.register_workspace(
        project["id"], host_key="posix_host", host_name="PosixHost", local_path=posix_path
    )
    assert reg_posix["workspace"]["display_path"] == posix_path


def test_update_task_optimistic_lock_rejects_concurrent_changes(service, project):
    from contextlib import contextmanager

    agent = service.join_room(
        project["id"], name="Agent 1", role="executor", client="test", model="unknown"
    )
    task = service.create_task(
        project["id"],
        title="Concurrent task",
        acceptance_criteria=["Criterion 1"],
        actor_session_id=agent["agent"]["id"],
        token=agent["token"],
    )["task"]
    service.claim_task(project["id"], task["id"], agent["agent"]["id"], agent["token"])

    real_connect = service.database.connect

    class InterceptingConnection:
        def __init__(self, conn):
            self._conn = conn
            self._interrupted = False

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, params=()):
            if "UPDATE tasks SET status =" in str(sql) and not self._interrupted:
                self._interrupted = True
                with real_connect(write=True) as other_conn:
                    other_conn.execute(
                        "UPDATE tasks SET status = 'blocked', blocker_reason = 'race' WHERE id = ?",
                        (task["id"],),
                    )
            return self._conn.execute(sql, params)

    @contextmanager
    def mock_connect(write=False):
        with real_connect(write=write) as conn:
            yield InterceptingConnection(conn)

    service.database.connect = mock_connect
    try:
        with pytest.raises(DomainError) as err:
            service.update_task(
                project["id"],
                task["id"],
                session_id=agent["agent"]["id"],
                token=agent["token"],
                current_step="Step 1",
            )
        assert err.value.code == "task_modified_concurrently"
        assert err.value.status_code == 409
    finally:
        service.database.connect = real_connect


def test_acknowledge_assignment_optimistic_lock_rejects_concurrent_ack(
    service, project, joined_agents
):
    from contextlib import contextmanager

    assigner, worker = joined_agents
    task = service.create_task(
        project["id"],
        title="Assignment race",
        acceptance_criteria=["Criterion 1"],
        actor_session_id=assigner["agent"]["id"],
        token=assigner["token"],
    )["task"]
    assigned = service.assign_task(
        project["id"],
        task["id"],
        assigned_by_session_id=assigner["agent"]["id"],
        token=assigner["token"],
        assigned_to_session_id=worker["agent"]["id"],
    )
    assignment_id = assigned["assignment"]["id"]

    real_connect = service.database.connect

    class InterceptingConnection:
        def __init__(self, conn):
            self._conn = conn
            self._interrupted = False

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, params=()):
            if "UPDATE task_assignments" in str(sql) and not self._interrupted:
                self._interrupted = True
                with real_connect(write=True) as other_conn:
                    other_conn.execute(
                        "UPDATE task_assignments SET status = 'declined' WHERE id = ?",
                        (assignment_id,),
                    )
            return self._conn.execute(sql, params)

    @contextmanager
    def mock_connect(write=False):
        with real_connect(write=write) as conn:
            yield InterceptingConnection(conn)

    service.database.connect = mock_connect
    try:
        with pytest.raises(DomainError) as err:
            service.acknowledge_task_assignment(
                project["id"],
                task["id"],
                assignment_id,
                session_id=worker["agent"]["id"],
                token=worker["token"],
                response="accepted",
            )
        assert err.value.code == "assignment_already_acknowledged"
        assert err.value.status_code == 409
    finally:
        service.database.connect = real_connect


def test_create_task_without_operator_is_rejected(service, project):
    """#168：无法确定操作者的正式任务创建必须显式拒绝，不再静默写 NULL actor。"""
    with pytest.raises(DomainError) as error:
        service.create_task(
            project["id"],
            title="Unattributed task",
            acceptance_criteria=["Creation without operator is rejected"],
        )
    assert error.value.code == "missing_actor_session"
    assert service.list_tasks(project["id"]) == []
    with service.database.connect() as connection:
        created_events = connection.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = 'task.created'"
        ).fetchone()["n"]
    assert created_events == 0


def test_three_spellings_of_one_checkout_register_one_workspace(service, project):
    """#255: a registered path is a key, not a display string.

    Storing the raw text made ``D://claw//repo``, ``d:/claw/repo`` and
    ``D://claw//repo//`` three workspaces for one checkout. Sessions bound to
    different rows, and the git evidence had no consistent anchor.
    """
    from agentchatroom.services import canonical_workspace_key

    base = canonical_workspace_key(str(Path(project["root_path"])))
    spellings = [
        base,
        base.replace("/", "\\"),
        base.upper() if base.islower() else base.lower(),
        base + "/",
    ]

    first = service.register_workspace(
        project["id"], host_key="dup", host_name="Dup", local_path=spellings[0]
    )
    for spelling in spellings[1:]:
        again = service.register_workspace(
            project["id"], host_key="dup", host_name="Dup", local_path=spelling
        )
        assert again["workspace"]["id"] == first["workspace"]["id"], (
            f"{spelling!r} registered a second workspace"
        )

    rows = [
        row
        for row in service.list_workspaces(project["id"])
        if row["host_key"] == "dup"
    ]
    assert len(rows) == 1, rows


def test_a_session_binds_to_the_same_workspace_across_spellings(service, project):
    """The duplicate row was the real damage: bindings disagreed."""
    from agentchatroom.services import canonical_workspace_key

    token = service.issue_agent_token(project["id"], name="ws-agent")
    credential_id = token["credential"]["id"]
    base = canonical_workspace_key(str(Path(project["root_path"])))

    service.register_workspace(
        project["id"], host_key="dup", host_name="Dup", local_path=base
    )
    service.join_room(
        project["id"],
        software_key="wsclient",
        name="WS",
        client="pytest",
        model="unknown",
        credential_id=credential_id,
        worktree=base.replace("/", "\\"),
    )
    # The join bound to the one row every spelling resolves to, and the worktree
    # it reported is still spelled the way the Agent spelled it.
    bound = [
        row
        for row in service.list_workspaces(project["id"])
        if row["host_key"] == "dup"
    ]
    assert len(bound) == 1
    assert bound[0]["local_path"] == base
