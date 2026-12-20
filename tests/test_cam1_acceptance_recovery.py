# SPDX-FileCopyrightText: 2026 John Harkness
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import uuid
from contextlib import contextmanager, nullcontext
from unittest import mock

from tools import cam1, cam1_project, cam1_transport_native
from tools.cam1lib import (
    acceptance_recovery,
    inbound,
    journal,
    project,
    state,
    state_store,
    transport_audit,
)
from tools.cam1lib.protocol import CamUsageError, CamValidationError

if __package__:
    from .test_cam1_project import (
        CLAUDE_PARTICIPANT,
        CLAUDE_SESSION,
        CODEX_PARTICIPANT,
        CODEX_SESSION,
        ProjectTestCase,
    )
else:
    from test_cam1_project import (
        CLAUDE_PARTICIPANT,
        CLAUDE_SESSION,
        CODEX_PARTICIPANT,
        CODEX_SESSION,
        ProjectTestCase,
    )


class AcceptanceRecoveryTests(ProjectTestCase):
    def setUp(self):
        super().setUp()
        self.binding = self.initialize()
        self.store = state.StateStore(self.binding)
        now = dt.datetime.now(dt.UTC)
        for pid, name, vendor, session in (
            (CODEX_PARTICIPANT, "coordinator", "codex", CODEX_SESSION),
            (CLAUDE_PARTICIPANT, "reviewer", "claude-code", CLAUDE_SESSION),
        ):
            self.store.participant_add(
                participant_id=pid,
                common_name=name,
                display_name=name,
                role=None,
                vendor=vendor,
                now=now,
            )
            self.store.participant_bind(
                name,
                session_id=session,
                session_label=name,
                session_kind="interactive",
                operator_reference="synthetic operator confirmation",
                bound_at=now.isoformat().replace("+00:00", "Z"),
                now=now,
            )
        # Unit tests are disposable; live CLI recovery requires a clean commit.
        self.trust = mock.patch.object(
            acceptance_recovery.onboarding, "require_trusted_source"
        )
        self.trusted = self.trust.start()
        self.trusted.return_value.as_dict.return_value = {
            "format": "CAM-VALIDATION-PROFILE/1",
            "validation_profile_sha256": "a" * 64,
            "component_count": 1,
            "source_control": {"kind": "git", "git_head": "b" * 40, "dirty": False},
            "runtime": {"python_implementation": "synthetic"},
        }
        self.addCleanup(self.trust.stop)

    def request(self):
        return cam1.build_request(
            sender_vendor="codex",
            sender_name="coordinator",
            sender_session=CODEX_SESSION,
            recipient_vendor="claude-code",
            recipient_name="reviewer",
            recipient_session=CLAUDE_SESSION,
            reply_transport="codex_queue",
            reply_address=CODEX_SESSION,
            risk_class="informational",
            operation="review",
            intent="Synthetic review",
            body="Review only.",
            authorization_basis="none",
        )

    def ack(self):
        return cam1.build_ack(
            self.root,
            sender_vendor="claude-code",
            sender_name="reviewer",
            sender_session=CLAUDE_SESSION,
            reply_transport="claude_send_message",
            reply_address=CLAUDE_SESSION,
            status_value="accepted",
            expires_in=3600,
        )

    def result(self):
        return cam1.build_result(
            self.root,
            sender_vendor="claude-code",
            sender_name="reviewer",
            sender_session=CLAUDE_SESSION,
            reply_transport="claude_send_message",
            reply_address=CLAUDE_SESSION,
            body="Synthetic review complete.",
        )

    def ingest(self):
        return inbound.ingest_message(
            self.binding,
            message_path=None,
            as_participant=json.loads(self.raw)["recipient"]["agent_name"],
            renewal_of=None,
            exact_message=self.raw,
        )

    def fixture(self, *, proof="valid", intent_change=None, message_id=None):
        self.root = self.request()
        self.store.lifecycle_root(self.root)
        self.raw = self.ack()
        message = json.loads(self.raw)
        if message_id is not None:
            message["message_id"] = message_id
            self.raw = cam1.serialize_envelope(message)
        values = {
            "participant_id": CODEX_PARTICIPANT,
            "sender_participant_id": CLAUDE_PARTICIPANT,
            "recipient_participant_id": CODEX_PARTICIPANT,
            "recipient_session_id": CODEX_SESSION,
            "message_id": message["message_id"],
            "message_type": message["type"],
            "transport": "codex_queue",
            "route_address": CODEX_SESSION,
        }
        values.update(intent_change or {})
        self.intent = journal.append_record(
            self.binding,
            event_type="message.outbound.intent",
            exact_message=self.raw,
            attributes=values,
        )
        if proof == "valid":
            code, result = self.ingest()
            self.assertEqual(code, 0, result)
        elif proof != "none":
            if proof != "no_lifecycle":
                self.store.lifecycle_reply(self.raw)
            observation = journal.append_record(
                self.binding,
                event_type="message.inbound.observed",
                exact_message=self.raw + (b"\n" if proof == "changed_bytes" else b""),
            )
            journal.append_record(
                self.binding,
                event_type="message.inbound.validated",
                attributes={
                    "observed_record_id": observation["record_id"],
                    "message_id": message["message_id"],
                    "sender_participant_id": CLAUDE_PARTICIPANT,
                    "recipient_participant_id": CLAUDE_PARTICIPANT
                    if proof == "wrong_recipient"
                    else CODEX_PARTICIPANT,
                    "assessment": "held" if proof == "held" else "validated",
                    "lifecycle_committed": False if proof == "uncommitted" else True,
                },
            )
        attempt = transport_audit._SendAttempt(
            CODEX_PARTICIPANT, "codex_queue", CODEX_SESSION, intent_record=self.intent
        )
        self.receipt = str(uuid.uuid4())
        error = transport_audit._post_attempt_lock_failure(
            attempt,
            accepted=True,
            result={"transport_receipt": {"queue_id": self.receipt}},
        )
        self.preserve_error(error)

    def failed_outcome(
        self, kind="ack", *, projection_failure=False, claude_route="reviewer [a1b2c3]"
    ):
        """Use the adapter's real intent, lifecycle and receipt paths, without I/O to a product."""
        self.root = self.request()
        self.receipt = str(uuid.uuid4())
        if kind == "request":
            self.raw = self.root
            original = None
            attempt = transport_audit._SendAttempt(
                CLAUDE_PARTICIPANT, "claude_send_message", claude_route
            )
            receipt = {"transport_message_id": self.receipt}
        else:
            self.store.lifecycle_root(self.root)
            self.raw = self.ack()
            if kind == "result":
                self.store.lifecycle_reply(self.raw)
                self.raw = self.result()
            original = self.root
            attempt = transport_audit._SendAttempt(
                CODEX_PARTICIPANT, "codex_queue", CODEX_SESSION
            )
            receipt = {"transport_receipt": {"queue_id": self.receipt}}
        envelope = transport_audit.ValidatedEnvelope(
            self.raw,
            json.loads(self.raw),
            json.loads(original) if original else None,
            original,
        )
        projection = (
            mock.patch.object(
                state_store,
                "_write_projections",
                side_effect=project.ProjectError(
                    "synthetic.cache", "cache unavailable"
                ),
            )
            if projection_failure
            else nullcontext()
        )
        write = journal._write_all

        def fail_acceptance(descriptor, data):
            if json.loads(data)["event_type"] == "transport.accepted":
                raise OSError("synthetic receipt write failure")
            write(descriptor, data)

        with projection:
            with project.project_transaction(self.binding) as txn:
                recipient = self.store.snapshot(transaction=txn).roster.select(
                    attempt.participant_id
                )
                transport_audit._prepare_and_journal_intent(
                    self.binding,
                    self.store,
                    txn,
                    envelope,
                    attempt,
                    recipient_participant=recipient,
                    renewal_of=None,
                    retry_after_intent=None,
                    validation_profile={"synthetic": True},
                    dirty_validator_override=False,
                )
            self.intent = attempt.intent_record
            with (
                project.project_transaction(self.binding) as txn,
                mock.patch.object(journal, "_write_all", side_effect=fail_acceptance),
                self.assertRaises(transport_audit.TransportError) as caught,
            ):
                transport_audit._finalize_accepted_attempt(
                    self.binding,
                    self.store,
                    txn,
                    attempt,
                    {"message_id": attempt.message_id, **receipt},
                )
        self.preserve_error(caught.exception)
        audit = self.evidence["audit"]
        self.assertIs(audit["lifecycle_state_committed"], True)
        self.assertEqual("lifecycle_record" in audit, projection_failure)

    def preserve_error(self, error):
        self.assertEqual(error.code, "transport.acceptance_unjournaled")
        self.evidence = cam1_transport_native._with_validation_profile(
            {
                "ok": False,
                "error": {"code": error.code, "detail": error.detail},
                "audit": error.audit,
            },
            validation_profile=self.trusted.return_value.as_dict(),
        )
        self.evidence_path = self.base / "receipt.json"
        self.kwargs = {
            "as_participant": json.loads(self.raw)["claimed_sender"]["agent_name"],
            "intent_record_id": self.intent["record_id"],
            "expected_intent_sha256": self.intent["record_sha256"],
            "receipt_file": str(self.evidence_path),
            "confirm_project_id": self.binding.project_id,
            "operator_reference": "Operator approved this synthetic repair",
        }
        self.write_evidence()

    def write_evidence(self, raw=None):
        if raw is None:
            output = io.StringIO()
            cam1_transport_native._emit(self.evidence, stream=output)
            raw = output.getvalue().encode("utf-8")
        self.evidence_path.write_bytes(raw)
        self.evidence_path.chmod(0o600)
        self.kwargs["expected_receipt_sha256"] = hashlib.sha256(raw).hexdigest()

    def recover(self, **changes):
        return acceptance_recovery.reconcile_accepted(
            self.binding, **{**self.kwargs, **changes}
        )

    def refuses_unchanged(self, code=None, **changes):
        before = self.binding.journal_path.read_bytes()
        with self.assertRaises((CamUsageError, CamValidationError)) as caught:
            self.recover(**changes)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.binding.journal_path.read_bytes(), before)

    def test_reconciles_once_preserves_bytes_state_and_releases_reply_slot(self):
        self.fixture()
        before = self.binding.journal_path.read_bytes()
        original_state = self.store.snapshot().lifecycle.as_dict()
        next_raw = self.result()
        validated = cam1_transport_native.ValidatedEnvelope(
            next_raw, json.loads(next_raw), json.loads(self.root), self.root
        )
        with self.assertRaises(cam1_transport_native.TransportError):
            transport_audit._require_reply_slot_available(self.binding, validated)
        with mock.patch.object(
            cam1_transport_native.subprocess,
            "run",
            wraps=cam1_transport_native.subprocess.run,
        ) as calls:
            result = self.recover()
        self.assertEqual(result["status"], "reconciled")
        # Only local git provenance, never a product or a transport command.
        self.assertTrue(
            all("git" in str(call.args[0][0]) for call in calls.call_args_list)
        )
        after = self.binding.journal_path.read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual(len(after.splitlines()), len(before.splitlines()) + 1)
        self.assertEqual(self.store.snapshot().lifecycle.as_dict(), original_state)
        outcome = journal.replay_records(self.binding)[-1]
        self.assertEqual(outcome["attributes"]["transport_receipt_id"], self.receipt)
        provenance = outcome["attributes"]["reconciliation"]
        self.assertEqual(
            provenance["receipt_evidence_utf8"].encode(),
            self.evidence_path.read_bytes(),
        )
        self.assertFalse(provenance["dispatch_attempted"])
        self.assertEqual(provenance["format"], "CAM-ACCEPTANCE-RECOVERY/1")
        self.assertEqual(
            provenance["receipt_evidence_sha256"],
            self.kwargs["expected_receipt_sha256"],
        )
        self.assertEqual(
            provenance["intent_record_sha256"], self.intent["record_sha256"]
        )
        self.assertEqual(provenance["as_participant_id"], CLAUDE_PARTICIPANT)
        self.assertEqual(
            provenance["operator_reference"], self.kwargs["operator_reference"]
        )
        self.assertNotIn(self.receipt, json.dumps(result))
        self.assertNotIn(self.kwargs["operator_reference"], json.dumps(result))
        transport_audit._require_reply_slot_available(self.binding, validated)
        self.assertEqual(self.recover()["status"], "already_recorded")
        self.assertEqual(self.binding.journal_path.read_bytes(), after)

    def test_guards_project_sender_and_both_digests(self):
        self.fixture()
        for change, code in (
            ({"confirm_project_id": str(uuid.uuid4())}, "project"),
            ({"as_participant": "coordinator"}, "endpoints"),
            ({"expected_intent_sha256": "0" * 64}, "intent"),
            ({"expected_receipt_sha256": "0" * 64}, "receipt_digest"),
            ({"operator_reference": ""}, "operator_reference"),
            ({"operator_reference": "DIRECT_OPERATOR_REFERENCE"}, "operator_reference"),
            (
                {"operator_reference": " DIRECT_OPERATOR_REFERENCE "},
                "operator_reference",
            ),
            ({"operator_reference": "line\nbreak"}, "operator_reference"),
            ({"operator_reference": "x" * 1001}, "operator_reference"),
        ):
            with self.subTest(change=change):
                self.refuses_unchanged("recovery." + code, **change)

    def test_sender_commit_before_real_ingest_for_request_ack_and_result(self):
        for kind in ("request", "ack", "result"):
            with self.subTest(kind=kind):
                self.failed_outcome(kind, projection_failure=kind == "ack")
                self.refuses_unchanged("recovery.recipient_proof_missing")
                code, response = self.ingest()
                self.assertEqual(code, 0, response)
                self.assertEqual(response["status"], "validated")
                self.assertFalse(response["duplicate"])
                before = self.store.snapshot().lifecycle.as_dict()
                self.assertEqual(self.recover()["status"], "reconciled")
                records = journal.replay_records(self.binding)
                self.assertEqual(
                    [record["event_type"] for record in records[-5:]],
                    [
                        "message.outbound.intent",
                        state.LIFECYCLE_ROOT_REGISTERED
                        if kind == "request"
                        else state.LIFECYCLE_REPLY_APPLIED,
                        "message.inbound.observed",
                        "message.inbound.validated",
                        "transport.accepted",
                    ],
                )
                attrs = records[-1]["attributes"]
                self.assertEqual(attrs["transport_receipt_id"], self.receipt)
                proof = attrs["reconciliation"]
                self.assertEqual(
                    proof["lifecycle_record"], inbound.record_summary(records[-4])
                )
                self.assertEqual(
                    proof["recipient_validation"], inbound.record_summary(records[-2])
                )
                self.assertEqual(self.store.snapshot().lifecycle.as_dict(), before)
                self.assertEqual(self.recover()["status"], "already_recorded")
                self.assertEqual(
                    journal.verify_journal(self.binding).record_count, len(records)
                )

    def test_late_first_ack_without_recorded_acceptance_cannot_supply_proof(self):
        self.failed_outcome()
        expires = json.loads(self.root)["expires_at"]
        at = dt.datetime.fromisoformat(expires)
        self.assertLess(
            at, dt.datetime.fromisoformat(json.loads(self.raw)["expires_at"])
        )
        with mock.patch.object(inbound, "_utc_now", return_value=(at, expires)):
            code, response = self.ingest()
        self.assertEqual(code, 2)
        self.assertEqual(
            response["error"]["code"], "lifecycle.root_expired_before_reply"
        )
        self.refuses_unchanged("recovery.recipient_proof_missing")

    def rebind(self, name, session):
        return self.store.participant_bind(
            name,
            session_id=session,
            session_label="new label",
            session_kind="interactive",
            operator_reference="Synthetic rebind",
            bound_at=dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
        )

    def test_replaced_sender_blocks_reconciliation(self):
        self.fixture()
        self.rebind("reviewer", str(uuid.uuid4()))
        self.refuses_unchanged("recovery.endpoints")

    def test_replaced_recipient_blocks_reconciliation(self):
        self.fixture()
        self.rebind("coordinator", str(uuid.uuid4()))
        self.refuses_unchanged("recovery.endpoints")

    def test_label_only_rebind_preserves_eligibility(self):
        self.fixture()
        participant = self.rebind("reviewer", CLAUDE_SESSION)
        self.assertEqual(participant.binding.generation, 2)
        self.assertEqual(self.recover()["status"], "reconciled")

    def test_contradictory_receipt_lifecycle_evidence_cannot_be_ignored(self):
        self.failed_outcome(projection_failure=True)
        self.assertEqual(self.ingest()[0], 0)
        audit = self.evidence["audit"]
        pointer = audit["lifecycle_record"]
        for change in (
            {"lifecycle_state_committed": False},
            {"lifecycle_state_committed": 1},
            {"lifecycle_state_committed": None},
            {"lifecycle_record": None},
            {"lifecycle_record": {}},
            {"lifecycle_record": {**pointer, "record_id": str(uuid.uuid4())}},
            {"lifecycle_record": {**pointer, "sequence": pointer["sequence"] + 1}},
            {"lifecycle_record": {**pointer, "sequence": float(pointer["sequence"])}},
        ):
            with self.subTest(change=change):
                self.evidence["audit"] = {**audit, **change}
                self.write_evidence()
                self.refuses_unchanged("recovery.receipt_lifecycle")
        self.evidence["audit"] = dict(audit)
        del self.evidence["audit"]["lifecycle_state_committed"]
        self.write_evidence()
        self.refuses_unchanged("recovery.receipt_lifecycle")

    def test_original_receipt_must_identify_this_exact_accepted_intent(self):
        self.fixture()
        original = json.loads(json.dumps(self.evidence))
        for where, key, value, code in (
            ("audit", "delivery_state", "unknown", "receipt"),
            ("audit", "transport_receipt_id", None, "receipt"),
            ("audit", "intent_record", {}, "receipt_intent"),
            ("error", "code", "transport.outcome_unjournaled", "receipt"),
        ):
            with self.subTest(key=key):
                self.evidence = json.loads(json.dumps(original))
                self.evidence[where][key] = value
                self.write_evidence()
                self.refuses_unchanged("recovery." + code)

    def test_ambiguous_json_is_not_receipt_evidence(self):
        self.fixture()
        self.write_evidence(b'{"ok":false,"ok":true}')
        self.refuses_unchanged()

    def test_private_receipt_and_byte_limit_are_required_before_append(self):
        self.fixture()
        before = self.binding.journal_path.read_bytes()
        self.evidence_path.chmod(0o644)
        with self.assertRaises(project.ProjectError) as caught:
            self.recover()
        self.assertEqual(caught.exception.code, "state.file.mode")
        raw = self.evidence_path.read_bytes()
        self.write_evidence(raw.ljust(acceptance_recovery.MAX_RECEIPT_BYTES + 1))
        with self.assertRaises(project.ProjectError) as caught:
            self.recover()
        self.assertEqual(caught.exception.code, "state.size_limit")
        self.assertEqual(self.binding.journal_path.read_bytes(), before)
        # Whitespace (including a final LF) is part of the guarded bytes.
        exact = raw.ljust(acceptance_recovery.MAX_RECEIPT_BYTES - 1) + b"\n"
        self.write_evidence(exact)
        self.assertEqual(self.recover()["status"], "reconciled")
        audit = journal.replay_records(self.binding)[-1]["attributes"]["reconciliation"]
        self.assertEqual(audit["receipt_evidence_utf8"].encode(), exact)

    def test_receipt_intent_sequence_must_be_an_integer(self):
        self.fixture()
        pointer = self.evidence["audit"]["intent_record"]
        pointer["sequence"] = float(pointer["sequence"])
        self.write_evidence()
        self.refuses_unchanged("recovery.receipt_intent")

    def test_recipient_validation_and_lifecycle_are_both_required(self):
        for proof in (
            "none",
            "no_lifecycle",
            "changed_bytes",
            "wrong_recipient",
            "held",
            "uncommitted",
        ):
            with self.subTest(proof=proof):
                self.fixture(proof=proof)
                self.refuses_unchanged(
                    "recovery."
                    + (
                        "lifecycle_missing"
                        if proof in ("none", "no_lifecycle")
                        else "recipient_proof_missing"
                    )
                )

    def test_intent_endpoints_cannot_borrow_another_participants_validation(self):
        for change in (
            {"recipient_session_id": CLAUDE_SESSION},
            {"recipient_participant_id": "coordinator"},
            {"recipient_participant_id": []},
            {"route_address": CLAUDE_SESSION},
        ):
            with self.subTest(change=change):
                self.fixture(intent_change=change)
                self.refuses_unchanged("recovery.endpoints")

    def test_claude_intent_requires_a_qualified_historical_route(self):
        self.failed_outcome("request", claude_route="reviewer")
        self.assertEqual(self.ingest()[0], 0)
        self.refuses_unchanged("recovery.endpoints")

    def test_schema_checks_new_audit_before_any_append(self):
        self.fixture()
        original = inbound.record_summary

        def unredacted(record):
            summary = original(record)
            summary["attributes"] = {"unexpected": "synthetic"}
            return summary

        with mock.patch.object(inbound, "record_summary", side_effect=unredacted):
            self.refuses_unchanged("recovery.audit_format")

    def test_stale_and_retired_endpoints_do_not_inherit_repair_rights(self):
        self.fixture()
        self.store.participant_invalidate("reviewer", reason="synthetic stale session")
        self.refuses_unchanged("recovery.endpoints")
        self.rebind("reviewer", CLAUDE_SESSION)
        self.store.participant_retire("coordinator", reason="synthetic retirement")
        self.refuses_unchanged("recovery.endpoints")

    def test_competing_attempt_is_not_reconciled(self):
        self.fixture()
        journal.append_record(
            self.binding,
            event_type="message.outbound.intent",
            exact_message=self.raw,
            attributes=self.intent["attributes"],
        )
        self.refuses_unchanged("recovery.attempt_ambiguous")

    def test_wire_uuid_spelling_survives_canonical_recipient_validation(self):
        message_id = "ABCDEF00-0000-4000-8000-000000000001"
        self.fixture(message_id=message_id)
        self.assertEqual(self.recover()["status"], "reconciled")
        outcome = journal.replay_records(self.binding)[-1]
        self.assertEqual(outcome["attributes"]["message_id"], message_id)
        self.assertEqual(journal.decode_exact_message(self.intent), self.raw)

    def test_competing_intent_cannot_hide_behind_different_uuid_case(self):
        self.fixture(message_id="abcdef00-0000-4000-8000-000000000002")
        other = json.loads(self.raw)
        other["message_id"] = other["message_id"].upper()
        journal.append_record(
            self.binding,
            event_type="message.outbound.intent",
            exact_message=cam1.serialize_envelope(other),
            attributes={**self.intent["attributes"], "message_id": other["message_id"]},
        )
        self.refuses_unchanged("recovery.attempt_ambiguous")

    def test_existing_outcomes_are_never_overridden(self):
        for event, attrs in (
            ("transport.not_accepted", {"delivery_state": "not_attempted"}),
            ("transport.not_accepted", {"delivery_state": "unknown"}),
            ("transport.accepted", {"transport_receipt_id": str(uuid.uuid4())}),
        ):
            with self.subTest(event=event, attrs=attrs):
                self.fixture()
                journal.append_record(
                    self.binding,
                    event_type=event,
                    attributes={"intent_record_id": self.intent["record_id"], **attrs},
                )
                self.refuses_unchanged("recovery.outcome_conflict")

    def test_existing_ordinary_acceptance_is_a_no_op(self):
        self.fixture()
        attempt = transport_audit._SendAttempt(
            CODEX_PARTICIPANT, "codex_queue", CODEX_SESSION
        )
        attributes = transport_audit._acceptance_attributes(
            attempt,
            self.intent,
            json.loads(self.raw),
            self.receipt,
            lifecycle_state_committed=True,
            observed_at=self.intent["recorded_at"],
        )
        original = journal.append_record(
            self.binding, event_type="transport.accepted", attributes=attributes
        )
        before = self.binding.journal_path.read_bytes()
        result = self.recover()
        self.assertEqual(result["status"], "already_recorded")
        self.assertEqual(result["record"], inbound.record_summary(original))
        self.assertEqual(self.binding.journal_path.read_bytes(), before)

    def test_conflicting_outcome_cannot_hide_behind_different_intent_id_case(self):
        self.fixture()
        journal.append_record(
            self.binding,
            event_type="transport.not_accepted",
            attributes={
                "intent_record_id": self.intent["record_id"].upper(),
                "delivery_state": "unknown",
            },
        )
        self.refuses_unchanged("recovery.outcome_conflict")

    def test_receipt_already_used_by_another_intent_is_refused(self):
        self.fixture()
        journal.append_record(
            self.binding,
            event_type="transport.accepted",
            attributes={
                "intent_record_id": str(uuid.uuid4()),
                "transport_receipt_id": self.receipt,
            },
        )
        self.refuses_unchanged("recovery.receipt_reused")

    def test_post_append_failure_cannot_make_a_second_outcome(self):
        self.fixture()
        original = journal.append_record

        def failed(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("synthetic failure after durable append")

        with mock.patch.object(journal, "append_record", side_effect=failed):
            with self.assertRaises(CamUsageError) as caught:
                self.recover()
        self.assertEqual(caught.exception.code, "recovery.append_unconfirmed")
        self.assertEqual(caught.exception.audit["mutation_state"], "unknown")
        before = self.binding.journal_path.read_bytes()
        self.assertEqual(self.recover()["status"], "already_recorded")
        self.assertEqual(self.binding.journal_path.read_bytes(), before)

    def test_cleanup_error_after_confirmed_append_keeps_committed_evidence(self):
        self.fixture()
        original = project.project_transaction

        @contextmanager
        def fail_cleanup(binding):
            with original(binding) as transaction:
                yield transaction
            raise OSError("synthetic unlock failure")

        with (
            mock.patch.object(project, "project_transaction", fail_cleanup),
            self.assertRaises(CamUsageError) as caught,
        ):
            self.recover()
        self.assertEqual(caught.exception.code, "recovery.cleanup_failed")
        audit = caught.exception.audit
        self.assertEqual(audit["mutation_state"], "committed")
        self.assertEqual(audit["intent_record_id"], self.intent["record_id"])
        recorded = journal.replay_records(self.binding)[-1]
        self.assertEqual(audit["record_id"], recorded["record_id"])
        self.assertEqual(audit["record_sha256"], recorded["record_sha256"])
        self.assertNotIn(self.receipt, json.dumps(audit))
        before = self.binding.journal_path.read_bytes()
        self.assertEqual(self.recover()["status"], "already_recorded")
        self.assertEqual(self.binding.journal_path.read_bytes(), before)

    def test_cli_routes_recovery_and_keeps_source_gate(self):
        self.fixture()
        arguments = [
            "--project-root",
            str(self.repo),
            "--state-root",
            str(self.state_root),
            "journal",
            "reconcile-accepted",
        ]
        for key, value in self.kwargs.items():
            arguments.extend(["--" + key.replace("_", "-"), value])
        with mock.patch.object(cam1_project, "_emit") as output:
            self.assertEqual(cam1_project.main(arguments), 0)
        self.assertEqual(output.call_args.args[0]["status"], "reconciled")
        self.trusted.side_effect = CamUsageError(
            "validation_profile.dirty", "synthetic dirty source"
        )
        self.refuses_unchanged("validation_profile.dirty")
