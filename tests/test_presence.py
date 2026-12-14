from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta

from agentchatroom import services

from agentchatroom.presence import LocalPresenceManager


def test_old_transport_check_cannot_remove_adopted_registration(service):
    def check(key):
        assert key == "old"
        manager.ensure_registered("p", "s", "token", transport_key="new")
        return False

    manager = LocalPresenceManager(service, enabled=True, interval_seconds=60, transport_check=check)
    manager.register("p", "s", "token", agent_key="worker", transport_key="old")
    manager.heartbeat_once()
    assert manager._sessions["s"].transport_key == "new"


def test_roster_survives_leave_and_session_page_eviction(service, project):
    pid = project["id"]
    first = service.join_room(pid, name="A", client="worker-a", model="one", agent_key="a")
    service.leave_session(pid, first["agent"]["id"], first["token"])
    for _ in range(2):
        service.join_room(pid, name="B", client="worker-b", model="two", agent_key="b")
    service.settings = replace(service.settings, snapshot_session_limit=1)
    snapshot = service.snapshot(pid)
    assert len(snapshot["agents"]) == 1
    assert [(m["name"], m["membership_status"], m["session_count"])
            for m in snapshot["agent_identities"]] == [("A", "joined", 1), ("B", "joined", 2)]
    assert snapshot["agent_identities"][0]["current_model"] == "one"


def test_local_maintenance_renews_only_live_leases_without_touching_activity(service, project, monkeypatch):
    pid = project["id"]
    joined = service.join_room(pid, name="A", client="worker", model="test", persistent_session=True)
    sid, token = joined["agent"]["id"], joined["token"]
    manager = LocalPresenceManager(service, enabled=True, interval_seconds=60)
    manager.register(pid, sid, token, agent_key="worker", lease_only=True)
    before = service.snapshot(pid)["agents"][0]["last_heartbeat"]
    manager.heartbeat_once()
    assert service.snapshot(pid)["agents"][0]["last_heartbeat"] == before
    service.acquire_lease(pid, session_id=sid, token=token, path_pattern="work.txt")
    snapshot = service.snapshot(pid)
    later = services.utc_now() + timedelta(seconds=service.settings.heartbeat_timeout_seconds + 1)
    monkeypatch.setattr(services, "utc_now", lambda: later)
    manager.heartbeat_once()
    refreshed = service.snapshot(pid)
    assert refreshed["leases"][0]["expires_at"] > snapshot["leases"][0]["expires_at"]
    assert refreshed["agents"][0]["last_heartbeat"] == before
    assert refreshed["agent_identities"][0]["last_activity_at"] == snapshot["agent_identities"][0]["last_activity_at"]
    service.transport_liveness_check = lambda *_: "alive"
    with service.database.connect() as db:
        assert service._owner_liveness(db, pid, sid)["connected"]
        service.transport_liveness_check = lambda *_: "gone"
        assert not service._owner_liveness(db, pid, sid)["connected"]


def test_same_identity_sessions_are_kept_alive_independently(service, project):
    first = service.join_room(
        project["id"],
        agent_key="trae-main",
        name="Trae",
        client="trae",
        model="unknown",
    )
    second = service.join_room(
        project["id"],
        agent_key="trae-main",
        name="Trae",
        client="trae",
        model="unknown",
    )
    manager = LocalPresenceManager(service, enabled=True, interval_seconds=60)

    manager.register(
        project["id"],
        first["agent"]["id"],
        first["token"],
        agent_key="trae-main",
    )
    manager.register(
        project["id"],
        second["agent"]["id"],
        second["token"],
        agent_key="trae-main",
    )

    agents = {agent["id"]: agent for agent in service.snapshot(project["id"])["agents"]}
    assert agents[first["agent"]["id"]]["status"] == "online"
    assert agents[second["agent"]["id"]]["status"] == "online"

    manager.stop()
    agents = {agent["id"]: agent for agent in service.snapshot(project["id"])["agents"]}
    assert agents[first["agent"]["id"]]["status"] == "offline"
    assert agents[second["agent"]["id"]]["status"] == "offline"


def test_recovered_and_new_same_identity_sessions_remain_independent(service, project):
    first = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )
    second = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )
    manager = LocalPresenceManager(service, enabled=True, interval_seconds=60)

    assert manager.ensure_registered(
        project["id"], first["agent"]["id"], first["token"]
    )
    manager.register(
        project["id"],
        second["agent"]["id"],
        second["token"],
        agent_key="codex-main",
    )

    agents = {agent["id"]: agent for agent in service.snapshot(project["id"])["agents"]}
    assert agents[first["agent"]["id"]]["status"] == "online"
    assert agents[second["agent"]["id"]]["status"] == "online"

    manager.stop()


def test_transport_cleanup_stops_keepalive_without_closing_the_room_session(
    service, project
):
    """#117: 传输回收只停止保活；Room Session 保持可提交，显式离开才关闭它。"""
    first = service.join_room(
        project["id"], name="Codex", client="codex", model="unknown"
    )
    second = service.join_room(
        project["id"], name="Codex", client="codex", model="unknown"
    )
    live = {"transport-a", "transport-b"}
    manager = LocalPresenceManager(
        service,
        enabled=True,
        interval_seconds=60,
        transport_check=lambda key: key in live,
    )
    manager.register(
        project["id"], first["agent"]["id"], first["token"],
        agent_key=first["agent"]["agent_key"], transport_key="transport-a",
    )
    manager.register(
        project["id"], second["agent"]["id"], second["token"],
        agent_key=second["agent"]["agent_key"], transport_key="transport-b",
    )

    live.remove("transport-a")
    manager.heartbeat_once()
    agents = {agent["id"]: agent for agent in service.snapshot(project["id"])["agents"]}

    # Reaping a transport no longer closes the Room Session: the client that
    # comes back on the same credential is adopted and must still submit.
    assert agents[first["agent"]["id"]]["status"] == "online"
    assert agents[first["agent"]["id"]]["left_at"] is None
    assert agents[second["agent"]["id"]]["status"] == "online"
    posted = service.post_message(
        project["id"],
        body="#117 keepalive stopped but the session stays open",
        session_id=first["agent"]["id"],
        token=first["token"],
        model_display_name="test",
    )
    assert posted["event_id"]

    # An explicit stop (session_leave / server shutdown) remains the only path
    # that closes sessions, and it only closes the ones still kept alive.
    manager.stop()
    agents = {agent["id"]: agent for agent in service.snapshot(project["id"])["agents"]}
    assert agents[first["agent"]["id"]]["left_at"] is None
    assert agents[second["agent"]["id"]]["status"] == "offline"


def test_adopted_transport_keeps_the_keepalive_beating(service, project):
    """#292: 透明采纳换的是 transport，不是 Session；保活不得把活客户端当死的。"""
    joined = service.join_room(
        project["id"], name="Codex", client="codex", model="unknown",
    )
    session_id = joined["agent"]["id"]
    live = {"transport-old"}
    manager = LocalPresenceManager(
        service,
        enabled=True,
        interval_seconds=60,
        transport_check=lambda key: key in live,
    )
    manager.register(
        project["id"], session_id, joined["token"],
        agent_key=joined["agent"]["agent_key"], transport_key="transport-old",
    )

    # The old transport is reaped and the same Session is adopted onto a new one
    # without a fresh bootstrap, so the only signal that the client is still
    # alive is the transport key on the next tool call.
    live.clear()
    live.add("transport-new")
    assert (
        manager.ensure_registered(
            project["id"], session_id, joined["token"], transport_key="transport-new"
        )
        is False
    )

    before = next(
        agent["last_heartbeat"]
        for agent in service.snapshot(project["id"])["agents"]
        if agent["id"] == session_id
    )
    manager.heartbeat_once()

    assert session_id in manager._sessions
    assert manager._sessions[session_id].transport_key == "transport-new"
    after = next(
        agent["last_heartbeat"]
        for agent in service.snapshot(project["id"])["agents"]
        if agent["id"] == session_id
    )
    # The keepalive statement is the one that also slides the token and renews
    # the task leases, so a moved last_heartbeat is the proof it was not skipped.
    assert after > before


def test_missing_transport_signal_keeps_the_live_transport_key(service, project):
    joined = service.join_room(
        project["id"], name="Codex", client="codex", model="unknown",
    )
    session_id = joined["agent"]["id"]
    manager = LocalPresenceManager(
        service,
        enabled=True,
        interval_seconds=60,
        transport_check=lambda key: key == "transport-a",
    )
    manager.register(
        project["id"], session_id, joined["token"],
        agent_key=joined["agent"]["agent_key"], transport_key="transport-a",
    )

    assert (
        manager.ensure_registered(project["id"], session_id, joined["token"]) is False
    )

    assert manager._sessions[session_id].transport_key == "transport-a"
    manager.heartbeat_once()
    assert session_id in manager._sessions


def test_heartbeat_is_connection_liveness_not_manual_activity(service, project):
    joined = service.join_room(
        project["id"],
        agent_key="codex-main",
        name="Codex",
        client="codex",
        model="unknown",
    )

    heartbeat = service.heartbeat(
        project["id"],
        joined["agent"]["id"],
        joined["token"],
    )
    identity = service.snapshot(project["id"])["agent_identities"][0]

    assert heartbeat["status"] == "online"
    assert identity["connection_status"] == "connected"
    assert identity["activity_status"] is None
    assert identity["status"] == "online"


def test_explicit_leave_racing_with_heartbeat_does_not_log_failure(
    service, project, caplog,
):
    joined = service.join_room(
        project["id"], name="Test Agent", client="test", model="unknown",
    )
    session_id = joined["agent"]["id"]
    manager = LocalPresenceManager(service, enabled=True, interval_seconds=60)
    manager.register(
        project["id"], session_id, joined["token"],
        agent_key=joined["agent"]["agent_key"],
    )

    # The heartbeat may have copied the registration just before the explicit
    # leave removed it. A closed session is expected, not an operator error.
    service.leave_session(project["id"], session_id, joined["token"])
    with caplog.at_level(logging.WARNING, logger="agentchatroom.presence"):
        manager.heartbeat_once()

    assert session_id not in manager._sessions
    assert not any(
        "Presence heartbeat failed" in record.getMessage()
        for record in caplog.records
    )
