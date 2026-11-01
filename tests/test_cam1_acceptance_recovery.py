# SPDX-FileCopyrightText: 2026 John Harkness
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from unittest import mock

from tools import cam1, cam1_project, cam1_transport_native
from tools.cam1lib import acceptance_recovery, inbound, journal, state, transport_audit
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
        self.trusted.return_value.as_dict.return_value = {"synthetic": True}
        self.addCleanup(self.trust.stop)

    def fixture(self, *, proof="valid", intent_change=None):
        self.root = cam1.build_request(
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
        self.store.lifecycle_root(self.root)
        self.raw = cam1.build_ack(
            self.root,
            sender_vendor="claude-code",
            sender_name="reviewer",
            sender_session=CLAUDE_SESSION,
            reply_transport="claude_send_message",
            reply_address=CLAUDE_SESSION,
            status_value="accepted",
        )
        message = json.loads(self.raw)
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
            code, result = inbound.ingest_message(
                self.binding,
                message_path=None,
                as_participant="coordinator",
                renewal_of=None,
                exact_message=self.raw,
            )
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
        self.evidence = {
            "ok": False,
            "error": {"code": error.code, "detail": error.detail},
            "audit": error.audit,
        }
        self.evidence_path = self.base / "receipt.json"
        self.kwargs = {
            "as_participant": "reviewer",
            "intent_record_id": self.intent["record_id"],
            "expected_intent_sha256": self.intent["record_sha256"],
            "receipt_file": str(self.evidence_path),
            "confirm_project_id": self.binding.project_id,
            "operator_reference": "Operator approved this synthetic repair",
        }
        self.write_evidence()

    def write_evidence(self, raw=None):
        raw = json.dumps(self.evidence).encode() if raw is None else raw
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
        next_raw = cam1.build_result(
            self.root,
            sender_vendor="claude-code",
            sender_name="reviewer",
            sender_session=CLAUDE_SESSION,
            reply_transport="claude_send_message",
            reply_address=CLAUDE_SESSION,
            body="Synthetic review complete.",
        )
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
        ):
            with self.subTest(change=change):
                self.refuses_unchanged("recovery." + code, **change)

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
        self.fixture(intent_change={"recipient_session_id": CLAUDE_SESSION})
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
