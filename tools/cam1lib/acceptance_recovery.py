# SPDX-FileCopyrightText: 2026 John Harkness
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

"""Operator-confirmed receipt recovery; never dispatch or invent lifecycle state."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from pathlib import Path
from typing import Any

from . import inbound, journal, onboarding, participants, project, state
from .protocol import CamUsageError, parse_exact_bytes

MAX_RECEIPT_BYTES = 8192
_SHA256 = re.compile(r"[0-9a-f]{64}")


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


def _endpoint(participant: participants.Participant, wire: Any) -> bool:
    endpoint = _object(wire)
    return (
        participant.status == participants.ParticipantStatus.BOUND
        and participant.binding is not None
        and endpoint.get("vendor") == participant.vendor
        and endpoint.get("agent_name") == participant.common_name
        and endpoint.get("session_id") == participant.binding.session_id
    )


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
    _require(
        isinstance(operator_reference, str)
        and bool(operator_reference.strip())
        and len(operator_reference) <= 1000
        and not any(c in operator_reference for c in "\x00\r\n"),
        "operator_reference",
        "record the direct operator confirmation on one nonempty line",
    )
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
    with project.project_transaction(binding) as transaction:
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
            audit.get("intent_record")
            == {
                key: intent[key]
                for key in ("record_id", "sequence", "event_type", "record_sha256")
            },
            "receipt_intent",
            "receipt evidence does not identify this exact intent record",
        )
        raw = journal.decode_exact_message(intent)
        _require(raw is not None, "intent", "intent has no exact envelope")
        assert raw is not None
        envelope = parse_exact_bytes(raw)
        values = intent["attributes"]
        sender = snapshot.roster.select(as_participant)
        recipient = snapshot.roster.select(values.get("recipient_participant_id"))
        _require(
            sender.participant_id == values.get("sender_participant_id")
            and recipient.participant_id == values.get("participant_id")
            and _endpoint(sender, envelope.get("claimed_sender"))
            and _endpoint(recipient, envelope.get("recipient"))
            and recipient.binding is not None
            and values.get("recipient_session_id") == recipient.binding.session_id
            and values.get("message_id") == envelope.get("message_id")
            and values.get("message_type") == envelope.get("type")
            and values.get("transport")
            == participants.VENDOR_ROUTE_TRANSPORT[recipient.vendor]
            and isinstance(values.get("route_address"), str)
            and bool(values["route_address"]),
            "endpoints",
            "intent and envelope must match the selected bound participants",
        )
        message_id = envelope["message_id"]
        attempts = [
            record
            for record in records
            if record["event_type"] == "message.outbound.intent"
            and (
                record["attributes"].get("message_id") == message_id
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
                attrs.get("message_id") == message_id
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
            and record["attributes"].get("intent_record_id") == intent_record_id
        ]
        _require(
            not any(
                record["event_type"] == "transport.accepted"
                and record["attributes"].get("transport_receipt_id") == receipt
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
                and all(
                    outcomes[0]["attributes"].get(k) == v for k, v in expected.items()
                )
                and outcomes[0]["attributes"].get("lifecycle_state_committed") is True,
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
        try:
            record = journal.append_record(
                binding,
                event_type="transport.accepted",
                attributes=attributes,
                now=now,
                transaction=transaction,
            )
        except (project.ProjectError, OSError) as error:
            failure = CamUsageError(
                "recovery.append_unconfirmed",
                "receipt append did not confirm; verify the journal before explicit reconciliation again; never resend",
            )
            failure.audit = {
                "mutation_state": "unknown",
                "intent_record_id": intent_record_id,
            }
            raise failure from error
        return {
            "ok": True,
            "status": "reconciled",
            "record": inbound.record_summary(record),
        }
