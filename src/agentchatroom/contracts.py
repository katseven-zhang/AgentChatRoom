from __future__ import annotations

import re
from typing import Any
from typing_extensions import NotRequired, TypedDict


DOMAIN_SCHEMA_VERSION = 7
PROJECT_MEMBER_SCHEMA_VERSION = 1
KNOWLEDGE_SCHEMA_VERSION = 1
# Inclusive priority bounds. Declared once because the same 0..4 range was
# re-typed at five separate guards and in the adapter request models; a
# published range lets a client render the filter without counting to four.
TASK_PRIORITY_MIN = 0
TASK_PRIORITY_MAX = 4
TASK_PRIORITY_RANGE = tuple(range(TASK_PRIORITY_MIN, TASK_PRIORITY_MAX + 1))
MODEL_DISPLAY_NAME_MAX_LENGTH = 160
MCP_CONTEXT_EVENT_TYPES = ("message.message", "message.decision", "message.blocker")

PROJECT_MEMBER_STATUSES = {"invited", "active", "suspended", "revoked"}

LEGACY_TASK_STATUSES = {
    "todo",
    "claimed",
    "in_progress",
    "blocked",
    "awaiting_review",
    "verified",
    "done",
    "cancelled",
}

LEGACY_TASK_TRANSITIONS = {
    "todo": {"todo", "cancelled"},
    "claimed": {"claimed", "in_progress", "blocked", "todo", "cancelled"},
    "in_progress": {"in_progress", "blocked", "todo", "cancelled"},
    "blocked": {"blocked", "in_progress", "todo", "cancelled"},
    "awaiting_review": {"awaiting_review", "cancelled"},
    "verified": {"verified", "done", "cancelled"},
    "done": {"done"},
    # Cancelled is terminal: no edge back to todo. Reopening used to be a
    # silent todo <-> cancelled hop with no owner and no dedicated event.
    "cancelled": {"cancelled"},
}

TASK_EXECUTION_STATUSES = {
    "todo",
    "claimed",
    "in_progress",
    "blocked",
    "completed",
    "cancelled",
}
TASK_VERIFICATION_STATUSES = {
    "not_required",
    "pending",
    "changes_requested",
    "approved",
}
TASK_INTEGRATION_STATUSES = {"pending", "done", "failed"}

# ---------------------------------------------------------------------------
# Versioned task view projection (Plan D, event #2788 + #2795 corrections).
#
# L2 projection layer: a pure, deterministic function of the three canonical
# state faces (execution x verification x integration). It emits stable
# semantic codes only — no localized text, colors, icons, or themes live in
# the domain layer. Presentation metadata is served as versioned config by
# the REST adapter and consumed by REST / MCP / CLI / Web alike.
# ---------------------------------------------------------------------------
TASK_VIEW_SCHEMA_VERSION = 2

# The 11 valid phases of the Plan D phase table. P7 (completed, approved,
# pending) and P11 (completed, not_required, pending) share the
# "pending_integration" phase code and the integration navigation group.
TASK_VIEW_PHASES = (
    "todo",
    "claimed",
    "in_progress",
    "blocked",
    "awaiting_review",
    "changes_requested",
    "pending_integration",
    "integration_failed",
    "done",
    "cancelled",
)
TASK_VIEW_UNCLASSIFIED_PHASE = "unclassified"
TASK_VIEW_ALL_PHASES = (*TASK_VIEW_PHASES, TASK_VIEW_UNCLASSIFIED_PHASE)

# Navigation groups (vertical slices); attention is a query, never a state.
TASK_VIEW_GROUPS = {
    "todo": "claimable",
    "claimed": "active",
    "in_progress": "active",
    "blocked": "active",
    "changes_requested": "active",
    "awaiting_review": "review",
    "pending_integration": "integration",
    "integration_failed": "integration",
    "done": "done",
    "cancelled": "cancelled",
    "unclassified": "unclassified",
}
TASK_VIEW_GROUP_CODES = (
    "claimable",
    "active",
    "review",
    "integration",
    "done",
    "cancelled",
    "unclassified",
)

# Inbox semantics: exactly the three anomaly phases ("something is wrong").
# todo stays out because 待认领 already has its own navigation entry.
TASK_VIEW_ATTENTION_PHASES = {"changes_requested", "blocked", "integration_failed"}
# Severity order inside the inbox. A set has no order, so the ranking the
# service decided is declared here once instead of being re-guessed per client.
TASK_VIEW_ATTENTION_PHASE_ORDER = (
    "integration_failed",
    "changes_requested",
    "blocked",
)

# "修改中" also covers released-after-review tasks returning to the pool as
# (todo, changes_requested, pending) — contract of task #43.
_TASK_VIEW_REOPEN_EXECUTION_STATUSES = {"todo", "claimed", "in_progress", "blocked"}
_TASK_VIEW_CLOSED_VERIFICATION = {"approved", "not_required"}


def task_view(
    *,
    execution_status: str,
    verification_status: str,
    integration_status: str,
) -> dict[str, Any]:
    """Project the three state faces onto stable view codes.

    Deterministic pure function: input is exactly the (E, V, I) triple, output
    carries phase / group / needs_attention / badge codes only. Unknown or
    illegal combinations fall through to the explicit "unclassified" phase so
    that new states or legacy residue are surfaced instead of being silently
    disguised as a normal phase.
    """
    execution = str(execution_status)
    verification = str(verification_status)
    integration = str(integration_status)
    if execution == "cancelled":
        # Terminal-state guard: a cancelled task stays cancelled whatever the
        # other two faces hold, so integration or review residue carried over
        # from an earlier phase can never mask the cancellation or drop the task
        # out of the cancelled navigation group. The guard is unconditional on
        # purpose: an unknown or legacy verification value must not reintroduce
        # the masking this branch exists to prevent.
        phase = "cancelled"
    elif (
        execution == "completed"
        and verification in _TASK_VIEW_CLOSED_VERIFICATION
        and integration == "done"
    ):
        phase = "done"
    elif (
        execution == "completed"
        and verification in _TASK_VIEW_CLOSED_VERIFICATION
        and integration == "failed"
    ):
        phase = "integration_failed"
    elif (
        verification == "changes_requested"
        and execution in _TASK_VIEW_REOPEN_EXECUTION_STATUSES
        and integration == "pending"
    ):
        phase = "changes_requested"
    elif (
        execution == "completed"
        and verification == "pending"
        and integration == "pending"
    ):
        phase = "awaiting_review"
    elif (
        execution == "completed"
        and verification in _TASK_VIEW_CLOSED_VERIFICATION
        and integration == "pending"
    ):
        phase = "pending_integration"
    elif (
        execution in _TASK_VIEW_REOPEN_EXECUTION_STATUSES
        and verification == "not_required"
        and integration == "pending"
    ):
        phase = execution
    else:
        phase = TASK_VIEW_UNCLASSIFIED_PHASE
    auxiliary = []
    if phase == "changes_requested" and execution == "blocked":
        auxiliary.append("blocked")
    return {
        "schema_version": TASK_VIEW_SCHEMA_VERSION,
        "phase": phase,
        "group": TASK_VIEW_GROUPS[phase],
        "needs_attention": phase in TASK_VIEW_ATTENTION_PHASES,
        "primary_badge": phase,
        "auxiliary_badges": auxiliary,
        "execution_status": execution,
        "verification_status": verification,
        "integration_status": integration,
    }


def task_view_contract(
    *,
    execution_status: str,
    verification_status: str,
    integration_status: str,
) -> dict[str, Any]:
    """Alias kept for the contract name used in the Plan D spec (event #2788)."""
    return task_view(
        execution_status=execution_status,
        verification_status=verification_status,
        integration_status=integration_status,
    )

TASK_PHASES = TASK_VIEW_ALL_PHASES
TASK_PHASE_FILTERS = TASK_PHASES
TASK_PHASE_COMMANDS = {
    "todo": "create or define a task; it stays unclaimed until task_claim; task_release returns an owned task here",
    "claimed": "task_claim",
    "in_progress": "task_update status=in_progress",
    "blocked": "task_update status=blocked",
    "awaiting_review": "work_report",
    "changes_requested": "review_submit verdict=changes_requested",
    "pending_integration": "review_submit verdict=approved",
    "integration_failed": "integration_submit result=failed",
    "done": "integration_submit result=done",
    "cancelled": "task_cancel with reason (task:write); task_update status=cancelled for the owner",
    "unclassified": "not reachable through state machine commands; surfaced for legacy or invalid data",
}
TASK_INTAKE_STATUSES = {
    "pending",
    "accepted",
    # Transaction-local claim state: define_task_from_intake moves
    # accepted -> defining -> defined inside one write transaction so a second
    # concurrent define loses the race instead of minting a second formal task.
    # No reader outside that transaction can observe it.
    "defining",
    "defined",
    "declined",
    "blocked",
    "cancelled",
}
TASK_INTAKE_TRANSITIONS = {
    # Reassignment puts an intake back up for a new target. An accepted intake
    # may be reassigned before its task is defined, which is why "pending" is a
    # declared destination of "accepted" rather than an undeclared side effect.
    "pending": {"pending", "accepted", "declined", "blocked", "cancelled"},
    "accepted": {"accepted", "pending", "defining", "blocked", "cancelled"},
    "defining": {"defining", "defined"},
    "defined": {"defined"},
    "declined": {"declined", "pending", "cancelled"},
    "blocked": {"blocked", "pending", "cancelled"},
    "cancelled": {"cancelled"},
}

TASK_RELEASE_REASON_CODES = {
    "quota_exhausted",
    "agent_unavailable",
    "user_requested",
    "reassignment_needed",
    "other",
}
TASK_RELEASE_EXECUTION_STATUSES = {"claimed", "in_progress", "blocked"}
TASK_RELEASE_COMPAT_REASON_CODE = "other"

# Action vocabulary an adapter may offer on a task. The codes are the contract;
# the localized button wording is published as versioned config by the REST
# adapter. Which actions a task actually accepts is projected from the same
# domain state the write path enforces, so a client can never render an action
# the service is going to refuse.
TASK_ACTION_CODES = ("assign", "cancel", "release")
# assign_task refuses a task whose execution face is closed, independently of
# the phase projection: a completed-but-unintegrated task still reads as
# "pending_integration" yet already rejects a new assignment.
_TASK_ASSIGN_BLOCKED_EXECUTION_STATUSES = {"completed", "cancelled"}
# Cancellation is refused for the two closed phases: "done" is the only
# finished state and "cancelled" is terminal (task_update rejects a reopen).
_TASK_CANCEL_BLOCKED_PHASES = {"done", "cancelled"}


def task_available_actions(
    *,
    execution_status: str,
    verification_status: str,
    integration_status: str,
) -> list[str]:
    """Project the action codes a task currently accepts.

    A pure function of the same three state faces `task_view` consumes, kept
    beside it so the two projections cannot drift. Every rule mirrors one
    write-path guard in the service layer: an action is offered if and only if
    the corresponding command would not be refused for state reasons.
    """
    execution = str(execution_status)
    actions = []
    if execution not in _TASK_ASSIGN_BLOCKED_EXECUTION_STATUSES:
        actions.append("assign")
    if task_view(
        execution_status=execution,
        verification_status=verification_status,
        integration_status=integration_status,
    )["phase"] not in _TASK_CANCEL_BLOCKED_PHASES:
        actions.append("cancel")
    if execution in TASK_RELEASE_EXECUTION_STATUSES:
        actions.append("release")
    return actions


ASSIGNMENT_STATUSES = {"pending", "accepted", "declined", "blocked", "cancelled"}
ASSIGNMENT_RESPONSES = {"accepted", "declined", "blocked"}
HANDOFF_STATUSES = {"pending", "accepted", "declined", "blocked", "cancelled"}
HANDOFF_RESPONSES = {"accepted", "declined", "blocked"}
INTEGRATION_RESULTS = {"done", "failed"}

KNOWLEDGE_ASSET_STATUSES = {
    "candidate",
    "approved",
    "rejected",
    "superseded",
    "archived",
}
KNOWLEDGE_ASSET_TRANSITIONS = {
    "candidate": {"approved", "rejected", "archived"},
    "approved": {"superseded", "archived"},
    "rejected": {"candidate", "archived"},
    "superseded": {"candidate", "archived"},
    "archived": set(),
}
KNOWLEDGE_DEFAULT_KINDS = (
    "decision",
    "procedure",
    "pitfall",
    "verification",
    "preference",
    "reference",
)
KNOWLEDGE_KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
KNOWLEDGE_OWNER_KINDS = {"agent_key", "member"}
KNOWLEDGE_SOURCE_TYPES = {"manual", "task_result", "import", "extractor"}
KNOWLEDGE_REVIEW_VERDICTS = {"approved", "changes_requested"}

# Error codes that prove a Session is gone, so keepalive must stop refreshing it
# instead of re-trying every cycle. Server-side presence and the client-side
# Bridge share one definition: `session_closed` matters because an explicit
# session_leave closes the Session, and a lapsed token cannot be slid forward by
# a heartbeat either -- only a fresh join can.
PRESENCE_DROP_ERROR_CODES = frozenset(
    {
        "session_not_found",
        "invalid_session_token",
        "session_closed",
        "session_token_expired",
    }
)


class TestEvidence(TypedDict, total=False):
    """Structured command evidence shared by work reports and integrations."""

    command: str
    exit_code: int
    notes: NotRequired[str]


class ReviewCriterion(TypedDict, total=False):
    """One acceptance criterion assessed by an independent reviewer."""

    criterion: str
    status: str
    evidence: NotRequired[str]


REMOTE_COORDINATOR_SCOPES = (
    "room:read", "message:write", "task:publish", "task:assign", "review:github",
)


class RepositoryReviewEvidence(TypedDict):
    """Repository evidence pinned to the latest report, without filesystem access."""

    work_report_id: str
    commit_hash: NotRequired[str]
    repository_url: str
    evidence_urls: NotRequired[list[str]]


class KnowledgeProvenance(TypedDict, total=False):
    """Where a Knowledge Asset version came from, kept append-only."""

    source_type: str
    source_task_id: str
    source_report_id: str
    source_review_id: str
    source_integration_id: str
    source_event_ids: list[int]
    created_by_session_id: str
    created_by_agent_key: str


class KnowledgeVersionSummary(TypedDict, total=False):
    """The current projection of one Knowledge Asset version."""

    version_id: str
    version: int
    title: str
    summary: str
    tags: list[str]
    content_hash: str
    supersedes_version_id: str


def knowledge_contract(
    *,
    kinds: tuple[str, ...] | list[str],
) -> dict[str, Any]:
    """Project the versioned Knowledge contract for adapters and clients."""
    return {
        "schema_version": KNOWLEDGE_SCHEMA_VERSION,
        "asset_statuses": sorted(KNOWLEDGE_ASSET_STATUSES),
        "asset_transitions": {
            status: sorted(next_states)
            for status, next_states in KNOWLEDGE_ASSET_TRANSITIONS.items()
        },
        "kinds": list(kinds),
        "owner_kinds": sorted(KNOWLEDGE_OWNER_KINDS),
        "source_types": sorted(KNOWLEDGE_SOURCE_TYPES),
        "review_verdicts": sorted(KNOWLEDGE_REVIEW_VERDICTS),
    }


def task_phase(
    *,
    execution_status: str,
    verification_status: str,
    integration_status: str,
    status: str = "",
) -> str:
    """Legacy phase accessor, kept as a read-only compatible output.

    Delegates to the versioned task_view projection so every consumer sees
    the same phase code; the previous hand-rolled mapping (which masked
    pending_integration and integration_failed as verified/awaiting_review)
    is retired by this delegation.
    """
    del status  # legacy_status must not drive the projection
    return task_view(
        execution_status=execution_status,
        verification_status=verification_status,
        integration_status=integration_status,
    )["phase"]


def task_state_for_legacy_status(
    status: str,
    *,
    previous_verification: str = "not_required",
    previous_integration: str = "pending",
) -> tuple[str, str, str]:
    # An integration verdict is a fact about the last integration attempt, not a
    # by-product of the execution status: a field edit (next_step, priority) must
    # not wash `failed` back to `pending` and delete the reason the task is stuck.
    # Only a new integration_submit replaces it, or a status that carries its own
    # integration verdict (done below).
    preserved_integration = (
        previous_integration if previous_integration == "failed" else "pending"
    )
    if status == "awaiting_review":
        return "completed", "pending", preserved_integration
    if status == "verified":
        return "completed", "approved", preserved_integration
    if status == "done":
        return "completed", "approved", "done"
    if status == "cancelled":
        return "cancelled", "not_required", "pending"
    verification = (
        previous_verification
        if previous_verification in {"changes_requested", "approved"}
        else "not_required"
    )
    return status, verification, preserved_integration


def task_contract(
    *,
    execution_status: str,
    verification_status: str,
    integration_status: str,
    legacy_status: str,
) -> dict[str, Any]:
    phase = task_phase(
        execution_status=execution_status,
        verification_status=verification_status,
        integration_status=integration_status,
        status=legacy_status,
    )
    return {
        "schema_version": DOMAIN_SCHEMA_VERSION,
        "execution_status": execution_status,
        "verification_status": verification_status,
        "integration_status": integration_status,
        "legacy_status": legacy_status,
        "phase": phase,
        "completed": execution_status == "completed",
        "verified": execution_status == "completed"
        and verification_status in {"not_required", "approved"},
        "integrated": integration_status == "done",
    }
