# SPDX-FileCopyrightText: 2026 John Harkness
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

"""Bounded parsing and exact matching for local Claude session discovery."""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass, replace
from typing import Any

from .protocol import LocalDiagnostics

MAX_AGENT_VIEW_BYTES = 1_048_576
MAX_AGENT_VIEW_SESSIONS = 512
MAX_LIST_AGENTS_CHARS = 262_144
MAX_LIST_AGENTS_PEERS = 512
LOCAL_SESSION_KINDS = frozenset(
    {"background", "headless", "interactive", "non-interactive", "print"}
)
# Claude Code 2.1.29x lists background sessions as "bg" in ListAgents while
# `claude agents --json` still reports "background"; compare canonical kinds.
SESSION_KIND_ALIASES = {"bg": "background"}
ADDRESSABLE_SESSION_STATES = frozenset({"busy", "idle", "running", "waiting"})
NONLOCAL_MARKERS = ("cloud", "remote control", "other machine")
PEER_NAME_PATTERN = re.compile(r"^(?P<name>.+?) \[(?P<ref>[0-9a-fA-F]{6})\]$")
AGENT_VIEW_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}$")
# Claude Code 2.1.353 inserts a temporary field directly before the kind.
# Recognize malformed notes for redaction only. Only the exact form can shift
# the columns by one, and the previous name can never select a peer.
_RENAME_PREFIX = re.compile(r"says\s+it\s+was\b", re.IGNORECASE)
_RENAME_NOTE = re.compile(r"says it was \S(?:.{0,254}\S)? until [0-9]+[sm] ago")
_RENAME_CLOSING_WORD = re.compile(r"\buntil\b", re.IGNORECASE)
_UNPARSED_RENAME = "unrecognized_rename_note"


def canonical_session_kind(kind: str) -> str:
    """Return the lowercase session kind with known product aliases resolved."""

    lowered = kind.lower()
    return SESSION_KIND_ALIASES.get(lowered, lowered)


class RoutingError(ValueError):
    """A bounded discovery or route-selection failure."""

    def __init__(
        self, code: str, detail: str, *, diagnostics: LocalDiagnostics | None = None
    ) -> None:
        self.code = code[:80]
        self.detail = detail[:500]
        self.diagnostics = diagnostics
        super().__init__(self.detail)


@dataclass(frozen=True, slots=True)
class AgentViewSession:
    """One allowlisted row from ``claude agents --json``."""

    session_id: str
    agent_view_id: str | None
    product_name: str
    cwd: str
    kind: str
    state: str
    started_at_ms: int
    process_id: int | None = None

    @property
    def process_backed(self) -> bool:
        """Return whether Agent View observed a live process for this row."""

        return self.process_id is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "agent_view_id": self.agent_view_id,
            "product_name": self.product_name,
            "cwd": self.cwd,
            "kind": self.kind,
            "state": self.state,
            "started_at_ms": self.started_at_ms,
            "process_backed": self.process_backed,
        }


@dataclass(frozen=True, slots=True)
class Peer:
    """One bounded row returned by Claude Code's MCP ``ListAgents`` tool."""

    name: str
    ref: str
    kind: str
    state: str
    details: tuple[str, ...]
    local: bool
    addressable: bool
    rename_note: bool = False

    @property
    def qualified_address(self) -> str:
        return f"{self.name} [{self.ref}]"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ref": self.ref,
            "kind": self.kind,
            "state": self.state,
            "details": list(self.details),
            "local": self.local,
            "addressable": self.addressable,
        }


@dataclass(frozen=True, slots=True)
class ClaudeRoute:
    """A fresh, exact Agent View-to-ListAgents mapping."""

    session: AgentViewSession
    peer: Peer

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session.session_id,
            "agent_view_id": self.session.agent_view_id,
            "product_name": self.session.product_name,
            "list_agents_name": self.peer.name,
            "list_agents_ref": self.peer.ref,
            "qualified_address": self.peer.qualified_address,
            "kind": self.peer.kind,
            "state": self.peer.state,
            "fresh": True,
        }


def _bounded_text(value: Any, *, label: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise RoutingError(
            "claude.agents_format",
            f"{label} must be a bounded nonempty single-line string",
        )
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise RoutingError(
            "claude.agents_format",
            f"{label} must be valid Unicode without surrogate code points",
        ) from None
    if (
        not value
        or len(value) > maximum
        or "\n" in value
        or "\r" in value
        or "\x00" in value
    ):
        raise RoutingError(
            "claude.agents_format",
            f"{label} must be a bounded nonempty single-line string",
        )
    return value


def _canonical_session_id(value: Any) -> str:
    if not isinstance(value, str):
        raise RoutingError(
            "claude.agents_format", "sessionId must be a canonical UUID string"
        )
    try:
        canonical = str(uuid.UUID(value))
    except ValueError:
        canonical = ""
    if value != canonical:
        raise RoutingError(
            "claude.agents_format", "sessionId must be a canonical UUID string"
        )
    return canonical


def _object_without_duplicate_keys(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RoutingError(
                "claude.agents_format",
                "claude agents JSON must not contain duplicate object keys",
            )
        result[key] = value
    return result


def _reject_nonfinite_constant(_value: str) -> None:
    raise RoutingError(
        "claude.agents_format",
        "claude agents JSON must not contain non-finite numbers",
    )


def _optional_bounded_text(value: Any, *, label: str, maximum: int) -> str | None:
    if value is None:
        return None
    return _bounded_text(value, label=label, maximum=maximum)


def _agent_view_id(row: dict[str, Any], session_id: str) -> str | None:
    value = _optional_bounded_text(row.get("id"), label="id", maximum=8)
    if value is None:
        return None
    value = value.lower()
    if AGENT_VIEW_ID_PATTERN.fullmatch(value) is None:
        raise RoutingError(
            "claude.agents_format",
            "id must be the eight-hexadecimal Agent View identifier",
        )
    if value != session_id.split("-", 1)[0]:
        raise RoutingError(
            "claude.agent_id_mismatch",
            "Agent View id does not match the full sessionId prefix",
        )
    return value


def _agent_view_activity(row: dict[str, Any]) -> tuple[str, int | None]:
    background_state = _optional_bounded_text(
        row.get("state"), label="state", maximum=64
    )
    process_status = _optional_bounded_text(
        row.get("status"), label="status", maximum=64
    )
    has_process_id = "pid" in row
    if has_process_id != ("status" in row):
        raise RoutingError(
            "claude.agents_format",
            "pid and status must either both be present or both be absent",
        )
    process_id: int | None = None
    if has_process_id:
        if process_status is None:
            raise RoutingError(
                "claude.agents_format",
                "a process-backed Agent View row requires a nonempty status",
            )
        process_id = row.get("pid")
        if type(process_id) is not int or process_id <= 0 or process_id > 2**31 - 1:
            raise RoutingError(
                "claude.agents_format",
                "pid must be a bounded positive integer",
            )
    activity = process_status if process_status is not None else background_state
    if activity is None:
        raise RoutingError(
            "claude.agents_format",
            "each Agent View row must contain state or a pid/status pair",
        )
    return activity, process_id


def _agent_view_started_at(row: dict[str, Any]) -> int:
    value = row.get("startedAt")
    if type(value) is not int or value < 0 or value > 10**16:
        raise RoutingError(
            "claude.agents_format",
            "startedAt must be a bounded non-negative integer",
        )
    return value


def _parse_agent_view_row(row: Any) -> AgentViewSession:
    if not isinstance(row, dict):
        raise RoutingError(
            "claude.agents_format", "claude agents rows must be JSON objects"
        )
    session_id = _canonical_session_id(row.get("sessionId"))
    state, process_id = _agent_view_activity(row)
    return AgentViewSession(
        session_id=session_id,
        agent_view_id=_agent_view_id(row, session_id),
        product_name=_bounded_text(row.get("name"), label="name", maximum=256),
        cwd=_bounded_text(row.get("cwd"), label="cwd", maximum=4_096),
        kind=_bounded_text(row.get("kind"), label="kind", maximum=64),
        state=state,
        started_at_ms=_agent_view_started_at(row),
        process_id=process_id,
    )


def parse_agent_view_sessions(raw: bytes) -> dict[str, tuple[AgentViewSession, ...]]:
    """Parse heterogeneous Agent View rows grouped by full session UUID."""

    if len(raw) > MAX_AGENT_VIEW_BYTES:
        raise RoutingError(
            "claude.agents_size",
            f"claude agents output exceeds {MAX_AGENT_VIEW_BYTES} bytes",
        )
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_object_without_duplicate_keys,
            parse_constant=_reject_nonfinite_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise RoutingError(
            "claude.agents_format", "claude agents returned invalid UTF-8 JSON"
        ) from None
    if not isinstance(value, list) or len(value) > MAX_AGENT_VIEW_SESSIONS:
        raise RoutingError(
            "claude.agents_format",
            "claude agents must return a bounded JSON array",
        )

    grouped: dict[str, list[AgentViewSession]] = {}
    for row in value:
        session = _parse_agent_view_row(row)
        grouped.setdefault(session.session_id, []).append(session)
    return {session_id: tuple(rows) for session_id, rows in grouped.items()}


def _require_listing_columns(columns: tuple[str, ...]) -> None:
    if len(columns) < 2 or not columns[0] or not columns[1]:
        raise RoutingError(
            "claude.list_format", "Claude ListAgents row lacks kind or state"
        )


def _listing_columns(metadata: tuple[str, ...]) -> tuple[tuple[str, ...], bool]:
    """Return routing columns and whether a rename note was present."""

    if metadata and _RENAME_PREFIX.match(metadata[0]):
        first, rest = metadata[0], metadata[1:]
        # A split name can contain a complete-looking note, fake routing
        # columns or empty fragments. Veto a later closing word even for
        # unknown ages, before interpreting any fragment as a column.
        if (
            not first.isprintable()
            or not _RENAME_NOTE.fullmatch(first)
            or any(_RENAME_CLOSING_WORD.search(field) for field in rest)
            or any(_RENAME_PREFIX.match(field) for field in rest)
        ):
            return (_UNPARSED_RENAME, "unknown"), True
        _require_listing_columns(rest)
        return rest, True

    _require_listing_columns(metadata)
    if any(_RENAME_PREFIX.match(field) for field in metadata[1:]):
        return (_UNPARSED_RENAME, "unknown"), True
    return metadata, False


def parse_list_agents_peers(listing: str) -> tuple[Peer, ...]:
    """Parse bounded human-readable MCP ``ListAgents`` rows, failing closed."""

    if not isinstance(listing, str) or len(listing) > MAX_LIST_AGENTS_CHARS:
        raise RoutingError(
            "claude.list_size",
            f"Claude ListAgents output exceeds {MAX_LIST_AGENTS_CHARS} characters",
        )
    peers: list[Peer] = []
    qualified_addresses: set[str] = set()
    check_rename_tail = False
    for raw_line in listing.splitlines():
        parts = tuple(part.strip() for part in raw_line.strip().split("·"))
        matched = PEER_NAME_PATTERN.fullmatch(parts[0])
        if matched is None:
            # A line break can hide a split note's tail on a non-row line.
            # Keep the name/ref in the ambiguity check, discard its metadata.
            if check_rename_tail and (
                len(parts) > 1 or _RENAME_CLOSING_WORD.search(raw_line)
            ):
                peers[-1] = replace(
                    peers[-1],
                    kind=_UNPARSED_RENAME,
                    state="unknown",
                    details=(),
                    local=False,
                    addressable=False,
                )
                check_rename_tail = False
            continue
        metadata = parts[1:]
        if any(len(part) > 512 for part in metadata):
            raise RoutingError(
                "claude.list_format", "Claude ListAgents metadata is too long"
            )
        columns, rename_note = _listing_columns(metadata)
        kind, state = columns[:2]
        # Retain the complete original metadata for the locality veto.
        metadata_text = " ".join(metadata).lower()
        local = canonical_session_kind(kind) in LOCAL_SESSION_KINDS and not any(
            marker in metadata_text for marker in NONLOCAL_MARKERS
        )
        addressable = local and state.lower() in ADDRESSABLE_SESSION_STATES
        peer = Peer(
            name=_bounded_text(
                matched.group("name"), label="ListAgents name", maximum=256
            ),
            ref=matched.group("ref").lower(),
            kind=kind,
            state=state,
            details=columns[2:],
            local=local,
            addressable=addressable,
            rename_note=rename_note,
        )
        if peer.qualified_address in qualified_addresses:
            raise RoutingError(
                "claude.target_ambiguous",
                "Claude ListAgents returned the same qualified address more than once",
            )
        qualified_addresses.add(peer.qualified_address)
        peers.append(peer)
        check_rename_tail = rename_note
        if len(peers) > MAX_LIST_AGENTS_PEERS:
            raise RoutingError(
                "claude.list_size",
                f"Claude ListAgents returned more than {MAX_LIST_AGENTS_PEERS} peers",
            )
    return tuple(peers)


def _current_agent_view_rows(
    representations: tuple[AgentViewSession, ...],
) -> tuple[AgentViewSession, ...]:
    process_backed = tuple(row for row in representations if row.process_backed)
    if process_backed:
        return process_backed
    return tuple(row for row in representations if row.agent_view_id is not None)


def diagnostic_label(value: str) -> str:
    """Render at most 64 source characters without terminal control or bidi."""

    return "".join(
        json.dumps(char, ensure_ascii=True)[1:-1]
        if unicodedata.category(char).startswith("C")
        else char
        for char in value[:64]
    )


def _kind_state(kind: str, state: str) -> dict[str, Any]:
    return {
        "kind": diagnostic_label(kind),
        "state": diagnostic_label(state),
        "kind_truncated": len(kind) > 64,
        "state_truncated": len(state) > 64,
    }


def agent_view_diagnostics(
    sessions: dict[str, tuple[AgentViewSession, ...]], session_id: str
) -> LocalDiagnostics:
    """Describe the selected UUID's observed rows, never its routing identity."""

    representations = sessions.get(session_id, ())
    candidates = _current_agent_view_rows(representations)
    has_process = any(row.process_backed for row in representations)
    summaries = []
    for row in representations[:8]:
        if has_process and not row.process_backed:
            reason = "shadowed_by_process_row"
        elif not row.process_backed and row.agent_view_id is None:
            reason = "idless_nonprocess_row"
        elif canonical_session_kind(row.kind) not in LOCAL_SESSION_KINDS:
            reason = "kind_not_local"
        elif row.state.lower() not in ADDRESSABLE_SESSION_STATES:
            reason = "state_not_addressable"
        else:
            reason = "eligible_candidate"
        summaries.append(
            {
                **_kind_state(row.kind, row.state),
                "process_backed": row.process_backed,
                "agent_view_id_present": row.agent_view_id is not None,
                "selection_reason": reason,
            }
        )
    return LocalDiagnostics(
        {
            "phase": "agent_view_selection",
            "agent_view": {
                "observation": "parsed",
                "row_count": sum(len(rows) for rows in sessions.values()),
                "distinct_session_count": len(sessions),
                "selected_uuid_present": session_id in sessions,
                "representation_count": len(representations),
                "candidate_count": len(candidates),
                "rows": summaries,
                "rows_omitted": max(0, len(representations) - len(summaries)),
            },
            "list_agents": {"observation": "not_observed"},
        }
    )


def _list_agents_row(peer: Peer) -> dict[str, Any]:
    """Do not echo arbitrary text in place of a session kind or shifted state."""

    summary = {"local": peer.local, "addressable": peer.addressable}
    if peer.rename_note:
        summary["rename_note"] = True
    if (
        canonical_session_kind(peer.kind) not in LOCAL_SESSION_KINDS
        and peer.kind.lower() not in NONLOCAL_MARKERS
    ):
        row = {
            **summary,
            **_kind_state("unrecognized", "unknown"),
            "selection_reason": "kind_unrecognized",
        }
        if peer.rename_note:
            row["hint"] = "A recent rename can add a temporary listing note."
        return row
    if not peer.local:
        reason = "nonlocal"
    elif not peer.addressable:
        reason = "state_or_kind_not_addressable"
    else:
        reason = "eligible_candidate"
    return {
        **summary,
        **_kind_state(peer.kind, peer.state),
        "selection_reason": reason,
    }


def list_agents_diagnostics(
    session: AgentViewSession, peers: tuple[Peer, ...]
) -> LocalDiagnostics:
    matches = [peer for peer in peers if peer.name == session.product_name]
    return LocalDiagnostics(
        {
            "phase": "list_agents_correlation",
            "agent_view": {"observation": "selected", "selected_uuid_present": True},
            "list_agents": {
                "observation": "parsed",
                "row_count": len(peers),
                "local_count": sum(peer.local for peer in peers),
                "local_addressable_count": sum(
                    peer.local and peer.addressable for peer in peers
                ),
                "excluded_count": sum(
                    not (peer.local and peer.addressable) for peer in peers
                ),
                "match_basis": "mutable_name_only_not_uuid_identity",
                "name_match_count": len(matches),
                "rename_note_match_count": sum(peer.rename_note for peer in matches),
                "rows": [_list_agents_row(peer) for peer in matches[:8]],
                "rows_omitted": max(0, len(matches) - 8),
            },
        }
    )


def agent_view_failure_diagnostics(
    *,
    returncode: int | None = None,
    error: BaseException | None = None,
    stderr: bytes | str | None = None,
    stderr_captured: bool = True,
) -> LocalDiagnostics:
    """Report subprocess facts without stdout, stderr text, paths or arguments."""

    stderr_facts: dict[str, Any] = {
        "observation": "not_captured" if not stderr_captured else "unavailable"
    }
    if stderr_captured and isinstance(stderr, (bytes, str)):
        size = len(stderr if isinstance(stderr, bytes) else stderr.encode("utf-8"))
        stderr_facts = {
            "observation": "captured",
            "present": size > 0,
            "byte_length": size,
        }
    return LocalDiagnostics(
        {
            "phase": "agent_view_probe",
            "agent_view": {"observation": "not_parsed"},
            "list_agents": {"observation": "not_observed"},
            "exit_code": returncode,
            "error_class": diagnostic_label(type(error).__name__) if error else None,
            "stderr": stderr_facts,
        }
    )


def select_agent_view_session(
    sessions: dict[str, tuple[AgentViewSession, ...]], session_id: str
) -> AgentViewSession:
    """Select one routable UUID and require its mutable name to be unique."""

    selected = select_agent_view_identity_session(sessions, session_id)
    same_name_session_ids = {
        row.session_id
        for rows in sessions.values()
        for row in _current_agent_view_rows(rows)
        if row.product_name == selected.product_name
        and canonical_session_kind(row.kind) in LOCAL_SESSION_KINDS
        and row.state.lower() in ADDRESSABLE_SESSION_STATES
    }
    if same_name_session_ids != {selected.session_id}:
        raise RoutingError(
            "claude.agent_name_ambiguous",
            "multiple active Claude sessions share the selected mutable product name",
            diagnostics=agent_view_diagnostics(
                sessions, selected.session_id
            ).with_fields(same_name_eligible_session_count=len(same_name_session_ids)),
        )
    return selected


def select_agent_view_identity_session(
    sessions: dict[str, tuple[AgentViewSession, ...]], session_id: str
) -> AgentViewSession:
    """Select one live local identity by full UUID, independent of route name."""

    canonical = _canonical_session_id(session_id)
    representations = sessions.get(canonical)
    if representations is None:
        raise RoutingError(
            "claude.session_not_found",
            "full sessionId was not present in fresh claude agents output",
            diagnostics=agent_view_diagnostics(sessions, canonical),
        )
    process_backed = tuple(row for row in representations if row.process_backed)
    if len(process_backed) > 1:
        raise RoutingError(
            "claude.session_ambiguous",
            "selected sessionId has more than one live process-backed representation",
            diagnostics=agent_view_diagnostics(sessions, canonical),
        )
    candidates = _current_agent_view_rows(representations)
    eligible = tuple(
        row
        for row in candidates
        if canonical_session_kind(row.kind) in LOCAL_SESSION_KINDS
        and row.state.lower() in ADDRESSABLE_SESSION_STATES
    )
    if len(eligible) != 1:
        raise RoutingError(
            "claude.session_not_local" if not eligible else "claude.session_ambiguous",
            "selected sessionId does not have one eligible live local representation",
            diagnostics=agent_view_diagnostics(sessions, canonical),
        )
    selected = eligible[0]
    return selected


def resolve_list_agents_target(target: str, peers: tuple[Peer, ...]) -> Peer:
    """Resolve one exact fresh qualified address without retargeting by name."""

    if not target or "\n" in target or "\r" in target or len(target) > 300:
        raise RoutingError(
            "argument.target", "target must be a bounded single-line ListAgents address"
        )
    qualified = [peer for peer in peers if peer.qualified_address == target]
    if len(qualified) > 1:
        raise RoutingError(
            "claude.target_ambiguous",
            "fresh ListAgents output contains the target address more than once",
        )
    if len(qualified) == 1:
        return qualified[0]
    if any(peer.name == target for peer in peers):
        raise RoutingError(
            "claude.target_unqualified",
            "target must include the exact fresh name and ref from claude-list",
        )
    raise RoutingError(
        "claude.target_not_local",
        "target was not found among freshly discovered local Claude sessions",
    )


def correlate_route(
    session: AgentViewSession,
    local_peers: tuple[Peer, ...],
    *,
    requested_target: str | None = None,
    observed_peers: tuple[Peer, ...] | None = None,
) -> ClaudeRoute:
    """Correlate unique mutable name to one fresh ListAgents address."""

    matching = [peer for peer in local_peers if peer.name == session.product_name]
    # A filtered-out rename row may itself belong to the selected UUID.
    # Never substitute a different same-name address in either direction.
    observed = local_peers if observed_peers is None else observed_peers
    same_name = [peer for peer in observed if peer.name == session.product_name]
    ambiguous_rename = len(same_name) > 1 and any(p.rename_note for p in same_name)
    if len(matching) != 1 or ambiguous_rename:
        code = "claude.route_not_found" if not matching else "claude.route_ambiguous"
        raise RoutingError(
            code,
            "selected full sessionId does not map to one unique fresh ListAgents name/ref",
            diagnostics=list_agents_diagnostics(session, observed),
        )
    peer = matching[0]
    if canonical_session_kind(peer.kind) != canonical_session_kind(session.kind):
        raise RoutingError(
            "claude.route_kind_mismatch",
            "Agent View and ListAgents disagree on the selected session kind",
            diagnostics=list_agents_diagnostics(session, observed),
        )
    if requested_target is not None and peer.qualified_address != requested_target:
        raise RoutingError(
            "claude.target_session_mismatch",
            "requested target does not equal the fresh route for the selected sessionId",
            diagnostics=list_agents_diagnostics(session, observed),
        )
    return ClaudeRoute(session=session, peer=peer)
