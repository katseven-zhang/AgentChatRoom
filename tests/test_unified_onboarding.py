from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from agentchatroom.api import create_app
from agentchatroom.errors import DomainError
from agentchatroom.integrations import build_issued_credential_prompt, build_mcp_integration


def joined(service, project_id, key="worker", credential_id=None):
    return service.join_room(
        project_id, software_key=key, name=key.title(), client="test",
        model="unknown", credential_id=credential_id,
    )


def obsolete_task(service, pid, actor):
    return service.create_task(
        pid, title="Obsolete", acceptance_criteria=["unused"],
        actor_session_id=actor["agent"]["id"], token=actor["token"],
    )["task"]


def test_history_roster_deduplicates_and_issuance_reuses_identity(service, project_dir, tmp_path):
    first = service.create_project(root_path=str(project_dir))
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = service.create_project(root_path=str(other_dir))
    agent = joined(service, first["id"])
    candidates = service.list_onboarding_members(other["id"])
    assert len(candidates) == 1
    assert candidates[0]["in_project"] is False
    assert "token" not in str(candidates)
    issued = service.issue_agent_token(
        other["id"], name="Worker", source_member_id=candidates[0]["id"],
    )
    assert issued["credential"]["member_id"] != agent["agent"]["member_id"]
    members = service.list_onboarding_members(other["id"])
    assert len(members) == 1 and members[0]["in_project"] is True
    assert members[0]["metadata"]["software_key"] == candidates[0]["metadata"]["software_key"]
    assert service.list_agent_tokens(first["id"]) == []
    joined(service, other["id"], credential_id=issued["credential"]["id"])
    assert len(service.list_onboarding_members(first["id"])) == 1


def test_history_cannot_revive_a_revoked_local_member(service, project_dir, tmp_path):
    first = service.create_project(root_path=str(project_dir))
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = service.create_project(root_path=str(other_dir))
    a = joined(service, first["id"])
    b = joined(service, other["id"])
    service.revoke_project_member(
        other["id"], b["agent"]["member_id"], management_authorized=True,
    )
    assert service.list_onboarding_members(other["id"]) == []
    with pytest.raises(DomainError, match="not active"):
        service.issue_agent_token(
            other["id"], name="Worker", source_member_id=a["agent"]["member_id"],
        )
    assert service.list_agent_tokens(other["id"]) == []


@pytest.mark.parametrize("owned", [False, True])
def test_cancel_with_task_permission_preserves_author_and_reason(service, project_dir, owned):
    project = service.create_project(root_path=str(project_dir))
    pid = project["id"]
    owner = joined(service, pid, "owner")
    credential = service.issue_agent_token(pid, name="Cleaner", permissions=["room:join", "task:write"])
    cleaner = joined(service, pid, "cleaner", credential["credential"]["id"])
    task = obsolete_task(service, pid, owner)
    if owned:
        service.claim_task(pid, task["id"], owner["agent"]["id"], owner["token"])
        service.acquire_lease(
            pid, session_id=owner["agent"]["id"], token=owner["token"],
            path_pattern="obsolete.py", task_id=task["id"],
        )
    result = service.cancel_task(
        pid, task["id"], session_id=cleaner["agent"]["id"], token=cleaner["token"],
        reason="Superseded by a replacement",
    )
    assert result["task"]["status"] == "cancelled"
    assert result["task"]["owner_session_id"] is None
    events = service.query_audit(pid, task_id=task["id"])["events"]
    cancellation = [event for event in events if event["event_type"] == "task.cancelled"]
    assert len(cancellation) == 1
    assert cancellation[0]["actor_session_id"] == cleaner["agent"]["id"]
    assert cancellation[0]["payload"]["cancellation"]["reason"] == "Superseded by a replacement"
    service.cancel_task(
        pid, task["id"], session_id=cleaner["agent"]["id"], token=cleaner["token"],
        reason="Repeated request",
    )
    assert len(service.query_audit(pid, task_id=task["id"])["events"]) == len(events)
    assert not service.list_leases(pid)


def test_cancel_rechecks_permissions_and_normal_update_keeps_ownership(service, project_dir):
    project = service.create_project(root_path=str(project_dir))
    pid = project["id"]
    owner = joined(service, pid, "owner")
    credential = service.issue_agent_token(pid, name="Cleaner", permissions=["room:join", "task:write"])
    cleaner = joined(service, pid, "cleaner", credential["credential"]["id"])
    task = obsolete_task(service, pid, owner)
    service.claim_task(pid, task["id"], owner["agent"]["id"], owner["token"])
    with pytest.raises(DomainError) as denied:
        service.update_task(pid, task["id"], session_id=cleaner["agent"]["id"], token=cleaner["token"], title="Changed")
    assert denied.value.code == "not_task_owner"
    service.update_agent_token_permissions(pid, credential["credential"]["id"], permissions=["room:join"])
    with pytest.raises(DomainError) as denied:
        service.cancel_task(pid, task["id"], session_id=cleaner["agent"]["id"], token=cleaner["token"], reason="obsolete")
    assert denied.value.code == "agent_token_permission_forbidden"
    assert service.get_task(pid, task["id"])["status"] == "claimed"


def test_generic_prompt_is_actionable_without_defensive_boilerplate(service, project_dir):
    project = service.create_project(root_path=str(project_dir))
    profile = build_mcp_integration(service.settings, project=project)["profiles"]["generic"]
    assert "task_cancel(task_id=..., reason=...)" in profile["project_instructions_text"]
    for mode, identity in (
        ("first_setup", {"software_key": "sample", "software_name": "Sample", "software_client": "standard-mcp"}),
        ("add_project", None),
    ):
        result = build_issued_credential_prompt(
            "generic", profile, mode=mode, project_name=project["name"],
            project_credentials=[{"name": project["name"], "token": "acr.example.secret"}],
            software_identity=identity,
        )
        assert "JSON" in result["prompt"] and "TOML" in result["prompt"]
        assert "acr.example.secret" in result["prompt"]
        assert "room_bootstrap" in result["prompt"]
        for warning in ("不要", "不得", "停止并", "不循环重试"):
            assert warning not in result["prompt"]


def test_management_roster_route_and_cancel_route(service, project_dir):
    project = service.create_project(root_path=str(project_dir))
    pid = project["id"]
    agent = joined(service, pid)
    task = obsolete_task(service, pid, agent)
    with TestClient(create_app(service.settings)) as client:
        assert client.get(f"/api/v1/projects/{pid}/onboarding-members").status_code == 200
        response = client.post(f"/api/v1/projects/{pid}/tasks/{task['id']}/cancel", json={
            "session_id": agent["agent"]["id"], "token": agent["token"], "reason": "obsolete",
        })
        assert response.status_code == 200, response.text
        assert response.json()["task"]["status"] == "cancelled"


def test_history_and_credential_issuance_are_management_only(service, project_dir, monkeypatch):
    project = service.create_project(root_path=str(project_dir))
    settings = replace(service.settings, management_auth_required=True)
    monkeypatch.setenv(settings.management_token_env, "t" * 32)
    with TestClient(create_app(settings)) as client:
        assert client.get(f"/api/v1/projects/{project['id']}/onboarding-members").status_code == 401
        assert client.post(
            f"/api/v1/projects/{project['id']}/agent-tokens",
            json={"name": "Unauthorized", "source_member_id": "missing"},
        ).status_code == 401


@pytest.mark.parametrize("failure", ["revoked", "expired"])
def test_cancel_rechecks_credential_liveness(service, project_dir, failure):
    project = service.create_project(root_path=str(project_dir))
    pid = project["id"]
    credential = service.issue_agent_token(pid, name="Worker", permissions=["room:join", "task:write"])
    agent = joined(service, pid, credential_id=credential["credential"]["id"])
    task = obsolete_task(service, pid, agent)
    if failure == "revoked":
        service.revoke_agent_token(pid, credential["credential"]["id"])
    else:
        with service.database.connect(write=True) as connection:
            connection.execute(
                "UPDATE agent_credentials SET expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00Z", credential["credential"]["id"]),
            )
    with pytest.raises(DomainError):
        service.cancel_task(pid, task["id"], session_id=agent["agent"]["id"], token=agent["token"], reason="obsolete")
    assert service.get_task(pid, task["id"])["status"] == "todo"


def test_mcp_cancel_tool_uses_the_shared_service(service, project_dir, monkeypatch):
    from agentchatroom import mcp_server

    project = service.create_project(root_path=str(project_dir))
    agent = joined(service, project["id"])
    task = obsolete_task(service, project["id"], agent)
    monkeypatch.setattr(mcp_server, "get_service", lambda: service)
    result = mcp_server.task_cancel(
        project["id"], task["id"], session_id=agent["agent"]["id"],
        token=agent["token"], reason="Superseded", request_id="cancel-once",
    )
    assert result["ok"], result
    assert result["result"]["task"]["status"] == "cancelled"
