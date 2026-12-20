# SPDX-FileCopyrightText: 2026 John Harkness
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

"""Operator-confirmed receipt recovery; never dispatch or invent lifecycle state."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from . import inbound, journal, onboarding, participants, project, state
from .protocol import CamUsageError, parse_exact_bytes
from .validation import _uuid_values_equal

MAX_RECEIPT_BYTES = 8192
_SHA256 = re.compile(r"[0-9a-f]{64}")


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    path = project.REPOSITORY_ROOT / "schemas" / "cam-acceptance-recovery-1.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _require(condition: bool, code: str, detail: str) -> None:
    if not condition:
        raise CamUsageError(f"recovery.{code}", detail)


def _uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _matches_record(pointer: Any, record: dict[str, Any], *extra: str) -> bool:
    """Compare the emitter's exact summary, including the JSON integer type."""
    return (
        isinstance(pointer, dict)
        and type(pointer.get("sequence")) is int
        and pointer == {key: record[key] for key in ("record_id", "sequence", *extra)}
    )


def _endpoint(participant: participants.Participant, wire: Any) -> bool:
    endpoint = _object(wire)
    return (
        participant.status == participants.ParticipantStatus.BOUND
        and participant.binding is not None
        and endpoint.get("vendor") == participant.vendor
        and endpoint.get("agent_name") == participant.common_name
        and _uuid_values_equal(
            endpoint.get("session_id"), participant.binding.session_id
        )
    )


def _historical_route(recipient: participants.Participant, address: Any) -> bool:
    """Check the recorded address without resolving or using a live route."""
    if recipient.binding is None or not isinstance(address, str) or len(address) > 512:
        return False
    if recipient.vendor == "codex":
        return _uuid_values_equal(address, recipient.binding.session_id)
    return (
        recipient.vendor == "claude-code"
        and participants.CLAUDE_ROUTE_PATTERN.fullmatch(address) is not None
    )


def _matches_acceptance(attributes: dict[str, Any], expected: dict[str, Any]) -> bool:
    # Use UUID equality for the wire ID. Journal readers link intent IDs by
    # their exact spelling, so a noncanonical link can only block recovery.
    if not _uuid_values_equal(attributes.get("message_id"), expected["message_id"]):
        return False
    return attributes.get("lifecycle_state_committed") is True and all(
        attributes.get(key) == value
        for key, value in expected.items()
        if key != "message_id"
    )


@contextmanager
def _recovery_transaction(
    binding: project.ProjectBinding, intent_record_id: str
) -> Iterator[tuple[project.ProjectTransaction, dict[str, Any]]]:
    """Keep the append result even if the enclosing lock fails to release."""
    mutation: dict[str, Any] = {}
    try:
        with project.project_transaction(binding) as transaction:
            yield transaction, mutation
    except (project.ProjectError, OSError) as error:
        if not mutation:
            raise
        if mutation["mutation_state"] == "committed":
            failure = CamUsageError(
                "recovery.cleanup_failed",
                "receipt committed but transaction cleanup failed. Verify the record and never resend",
            )
        else:
            failure = CamUsageError(
                "recovery.append_unconfirmed",
                "receipt append did not confirm. Verify the journal before explicit reconciliation again. Never resend",
            )
        failure.audit = {"intent_record_id": intent_record_id, **mutation}
        raise failure from error


def reconcile_accepted(
    binding: project.ProjectBinding,
    *,
    as_participant: str,
    intent_record_id: str,
    expected_intent_sha256: str,
    receipt_file: str,
    expected_receipt_sha256: str,
    confirm_project_id: str,
    operator_reference: str,
) -> dict[str, Any]:
    """Append only the missing outcome, given receipt AND receiver-side proof.

    This deliberately excludes unknown delivery, an uncommitted lifecycle,
    competing attempts, and any contradictory recorded outcome. The evidence
    is the original CLI error JSON, not a newly reconstructed receipt object.
    """

    live_profile = onboarding.require_trusted_source()
    _require(confirm_project_id == binding.project_id, "project", "wrong project")
    _require(_uuid(intent_record_id), "intent", "intent record ID must be a UUID")
    for digest in (expected_intent_sha256, expected_receipt_sha256):
        _require(
            isinstance(digest, str) and _SHA256.fullmatch(digest) is not None,
            "digest",
            "supply complete lowercase SHA-256 guards",
        )
    try:
        operator_reference = journal.recovery_operator_reference(operator_reference)
    except journal.JournalError as error:
        raise CamUsageError("recovery.operator_reference", error.detail) from error
    evidence_raw = project.read_private_bytes(
        Path(receipt_file), max_bytes=MAX_RECEIPT_BYTES
    )
    _require(
        hashlib.sha256(evidence_raw).hexdigest() == expected_receipt_sha256,
        "receipt_digest",
        "receipt evidence differs from the independently supplied digest",
    )
    evidence = parse_exact_bytes(evidence_raw)
    audit = _object(evidence.get("audit"))
    receipt = audit.get("transport_receipt_id")
    _require(
        evidence.get("ok") is False
        and _object(evidence.get("error")).get("code")
        == "transport.acceptance_unjournaled"
        and audit.get("delivery_state") == "accepted"
        and _uuid(receipt),
        "receipt",
        "require the original known-accepted, unjournaled CLI receipt",
    )
    validator = _validator()
    with _recovery_transaction(binding, intent_record_id) as (transaction, mutation):
        # Replay validates the full chain and historical lifecycle, not caches.
        snapshot = state.StateStore(binding).snapshot(transaction=transaction)
        records = journal.replay_records(binding)
        by_id = {record["record_id"]: record for record in records}
        intent = by_id.get(intent_record_id)
        _require(
            intent is not None
            and intent["event_type"] == "message.outbound.intent"
            and intent["record_sha256"] == expected_intent_sha256,
            "intent",
            "the guarded outbound intent is not in this verified journal",
        )
        assert intent is not None
        _require(
            _matches_record(
                audit.get("intent_record"), intent, "event_type", "record_sha256"
            ),
            "receipt_intent",
            "receipt evidence does not identify this exact intent record",
        )
        raw = journal.decode_exact_message(intent)
        _require(raw is not None, "intent", "intent has no exact envelope")
        assert raw is not None
        envelope = parse_exact_bytes(raw)
        values = intent["attributes"]
        sender = snapshot.roster.select(as_participant)
        recipient_id = values.get("recipient_participant_id")
        _require(
            _uuid(recipient_id),
            "endpoints",
            "intent requires a recipient participant UUID",
        )
        recipient = snapshot.roster.participants.get(recipient_id)
        _require(
            sender.participant_id == values.get("sender_participant_id")
            and recipient is not None
            and recipient.participant_id == values.get("participant_id")
            and _endpoint(sender, envelope.get("claimed_sender"))
            and _endpoint(recipient, envelope.get("recipient"))
            and recipient.binding is not None
            and values.get("recipient_session_id") == recipient.binding.session_id
            and _uuid_values_equal(values.get("message_id"), envelope.get("message_id"))
            and values.get("message_type") == envelope.get("type")
            and values.get("transport")
            == participants.VENDOR_ROUTE_TRANSPORT[recipient.vendor]
            and _historical_route(recipient, values.get("route_address")),
            "endpoints",
            "intent and envelope must match the selected bound participants",
        )
        message_id = envelope["message_id"]
        attempts = [
            record
            for record in records
            if record["event_type"] == "message.outbound.intent"
            and (
                _uuid_values_equal(record["attributes"].get("message_id"), message_id)
                or journal.decode_exact_message(record) == raw
            )
        ]
        _require(
            len(attempts) == 1,
            "attempt_ambiguous",
            "multiple attempts for this message require separate investigation",
        )
        committed = [
            record
            for record in records
            if record["event_type"]
            in {state.LIFECYCLE_ROOT_REGISTERED, state.LIFECYCLE_REPLY_APPLIED}
            and journal.decode_exact_message(record) == raw
        ]
        _require(
            len(committed) == 1 and committed[0]["sequence"] > intent["sequence"],
            "lifecycle_missing",
            "the exact message must already have one valid committed lifecycle event",
        )
        # A lost post-send lock reports neither field. A failed outcome write
        # after lifecycle commit reports true and may also name that event.
        if "lifecycle_state_committed" in audit or "lifecycle_record" in audit:
            _require(
                audit.get("lifecycle_state_committed") is True
                and (
                    "lifecycle_record" not in audit
                    or _matches_record(audit["lifecycle_record"], committed[0])
                ),
                "receipt_lifecycle",
                "receipt evidence conflicts with the committed lifecycle event",
            )
        validations = []
        for record in records:
            if record["event_type"] != "message.inbound.validated":
                continue
            attrs = record["attributes"]
            observed_id = attrs.get("observed_record_id")
            observation = (
                by_id.get(observed_id) if isinstance(observed_id, str) else None
            )
            if (
                _uuid_values_equal(attrs.get("message_id"), message_id)
                and attrs.get("sender_participant_id") == sender.participant_id
                and attrs.get("recipient_participant_id") == recipient.participant_id
                and attrs.get("assessment") == "validated"
                and attrs.get("lifecycle_committed") is True
                and observation is not None
                and observation["event_type"] == "message.inbound.observed"
                and intent["sequence"] < observation["sequence"] < record["sequence"]
                and committed[0]["sequence"] < record["sequence"]
                and journal.decode_exact_message(observation) == raw
            ):
                validations.append(record)
        _require(
            bool(validations),
            "recipient_proof_missing",
            "require recipient-specific validated exact bytes and committed lifecycle",
        )
        outcomes = [
            record
            for record in records
            if record["event_type"] in {"transport.accepted", "transport.not_accepted"}
            and _uuid_values_equal(
                record["attributes"].get("intent_record_id"), intent_record_id
            )
        ]
        _require(
            not any(
                record["event_type"] == "transport.accepted"
                and _uuid_values_equal(
                    record["attributes"].get("transport_receipt_id"), receipt
                )
                and record["attributes"].get("intent_record_id") != intent_record_id
                for record in records
            ),
            "receipt_reused",
            "this receipt is already attached to another intent",
        )
        expected = {
            "intent_record_id": intent_record_id,
            "participant_id": recipient.participant_id,
            "message_id": message_id,
            "transport": values["transport"],
            "route_address": values["route_address"],
            "transport_receipt_id": receipt,
            "lifecycle_state_committed": True,
        }
        if outcomes:
            _require(
                len(outcomes) == 1
                and outcomes[0]["event_type"] == "transport.accepted"
                and outcomes[0]["sequence"] > intent["sequence"]
                and _matches_acceptance(outcomes[0]["attributes"], expected),
                "outcome_conflict",
                "an existing or conflicting outcome cannot be replaced by recovery",
            )
            return {
                "ok": True,
                "status": "already_recorded",
                "record": inbound.record_summary(outcomes[0]),
            }
        now = dt.datetime.now(dt.UTC)
        attributes = {
            **expected,
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "reconciliation": {
                "format": "CAM-ACCEPTANCE-RECOVERY/1",
                "operator_reference": operator_reference,
                "as_participant_id": sender.participant_id,
                "intent_record_sha256": expected_intent_sha256,
                "receipt_evidence_sha256": expected_receipt_sha256,
                "receipt_evidence_utf8": evidence_raw.decode("utf-8"),
                "recipient_validation": inbound.record_summary(validations[-1]),
                "lifecycle_record": inbound.record_summary(committed[0]),
                "validation_profile": live_profile.as_dict(),
                "dispatch_attempted": False,
            },
        }
        _require(
            validator.is_valid(attributes["reconciliation"]),
            "audit_format",
            "reconciliation evidence failed its journal schema",
        )
        mutation["mutation_state"] = "unknown"
        record = journal.append_record(
            binding,
            event_type="transport.accepted",
            attributes=attributes,
            now=now,
            transaction=transaction,
        )
        mutation.update(
            mutation_state="committed",
            record_id=record["record_id"],
            sequence=record["sequence"],
            record_sha256=record["record_sha256"],
        )
        return {
            "ok": True,
            "status": "reconciled",
            "record": inbound.record_summary(record),
        }
