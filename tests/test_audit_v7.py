"""Audit v7 contract at the receipt writer and JSON Schema boundaries."""

from __future__ import annotations

import json
import logging
from datetime import date

import jsonschema
import pytest

import henk.audit as audit
from henk.events.pipeline import EventPipeline, PipelineConfig
from henk.relay.envelope import OUTBOX, EnvelopeReceiver, build_envelope, serialize_envelope

ENVELOPE_ID = "00000000-0000-4000-8000-000000000001"
OUTBOX_ID = "00000000-0000-4000-8000-000000000002"
GROUP_ID = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
INBOUND_TEXT = "canary-7f3a"
INBOUND_TS = 1_700_000_000_111
PAM_TS = 1_700_000_001_222
AT = 1_700_000_002.0
OUTCOMES = (
    "published", "lost", "not_relayed", "paused", "sent",
    "partial", "failed", "duplicate", "stale", "late",
)


def _v7_schema():
    # Resolve lazily so a missing v7 path fails its tests individually.
    path = audit.AUDIT_SCHEMA_PATH.with_name("audit-record.v7.schema.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _receipt_log(tmp_path):
    path = tmp_path / "audit.jsonl"
    return audit.RelayReceipts(audit.AuditLog(path, clock=lambda: AT)), path


def _write_out(receipts, **overrides):
    metadata = {
        "envelope_id": OUTBOX_ID,
        "ts": PAM_TS,
        "parts_sent": 2,
        "parts_total": 2,
        "byte_length": 7,
        "ack_published": True,
        "outcome": "sent",
    }
    return receipts.outbound(**(metadata | overrides))


def _only_record(path, schema):
    [line] = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(line)
    jsonschema.validate(record, schema)
    return record


def test_current_document_pins_version_seven():
    v7_schema = _v7_schema()
    assert audit.SCHEMA_VERSION == 7
    assert audit.AUDIT_SCHEMA_PATH == audit.AUDIT_SCHEMA_V7_PATH
    assert audit.AUDIT_SCHEMA_PATH.name == "audit-record.v7.schema.json"
    jsonschema.Draft7Validator.check_schema(v7_schema)
    assert v7_schema["properties"]["schema_version"]["const"] == 7


def _legacy_builders():
    return (
        audit.session_record(trigger="owner-message"),
        audit.suppression_record(identity_key="gatus:svc/example-a", reason="cooldown"),
        audit.authorization_record(
            tool="calendar_create_event", outcome="approved",
            tier="per-instance", reference="ref-example-1", turn_type="owner",
        ),
        audit.reminder_record(reminder_id=1, due_at=1.0, transition="scheduled"),
        audit.calendar_record(
            event_id="event-example", start="2026-11-07T19:00:00Z",
            end="2026-11-07T20:00:00Z", reference="ref-example-1",
        ),
        audit.hold_record(
            identity_key="gatus:svc/example-a", state="firing", event_id="event-example",
            window_id="window-example", window_end=2.0, published_at=1.0,
        ),
        audit.hold_release_record(window_id="window-example", held=2, recovered=1, forwarded=1),
    )


def test_new_records_declare_the_new_version_and_validate():
    v7_schema = _v7_schema()
    for record in _legacy_builders():
        assert record["schema_version"] == 7
        jsonschema.validate(record, v7_schema)


def test_v6_records_remain_valid_against_the_committed_v6_document():
    v7_schema = _v7_schema()
    v6 = json.loads(audit.AUDIT_SCHEMA_V6_PATH.read_text(encoding="utf-8"))
    for current in _legacy_builders():
        record = current | {"schema_version": 6}
        jsonschema.validate(record, v6)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(record, v7_schema)


def test_v7_adds_only_relay_to_the_v6_contract():
    v7_schema = _v7_schema()
    v6 = json.loads(audit.AUDIT_SCHEMA_V6_PATH.read_text(encoding="utf-8"))
    properties = v7_schema["properties"]
    assert properties["record_type"]["enum"] == v6["properties"]["record_type"]["enum"] + ["relay"]
    for name in v6["properties"].keys() - {"record_type", "schema_version"}:
        assert properties[name] == v6["properties"][name], name
    assert v7_schema["allOf"][:-1] == v6["allOf"]
    assert v7_schema["allOf"][-1]["if"]["properties"]["record_type"] == {"const": "relay"}
    for name in ("type", "required", "additionalProperties"):
        assert v7_schema.get(name) == v6.get(name)


def test_relayed_text_is_receipted_without_content(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert receipts.inbound(
        outcome="published", envelope_id=ENVELOPE_ID, kind="text",
        byte_length=len(INBOUND_TEXT.encode("utf-8")),
    ) is True
    assert _only_record(path, v7_schema) == {
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": AT,
        "direction": "in", "outcome": "published", "envelope_id": ENVELOPE_ID,
        "kind": "text", "byte_length": 11,
    }
    for canary in (INBOUND_TEXT, GROUP_ID, str(INBOUND_TS)):
        assert canary not in path.read_text(encoding="utf-8")


def test_inbound_text_counts_utf8_bytes_before_an_envelope_exists(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert receipts.inbound(outcome="lost", kind="text", byte_length=len("é".encode("utf-8")))
    record = _only_record(path, v7_schema)
    assert record["byte_length"] == 2
    assert "envelope_id" not in record


def test_relayed_reaction_is_receipted_without_emoji_or_signal_reference(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert receipts.inbound(
        outcome="published", envelope_id=ENVELOPE_ID, kind="reaction", ref=OUTBOX_ID,
    ) is True
    assert _only_record(path, v7_schema) == {
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": AT,
        "direction": "in", "outcome": "published", "envelope_id": ENVELOPE_ID,
        "kind": "reaction", "ref": OUTBOX_ID,
    }
    for canary in ("👍", GROUP_ID, str(INBOUND_TS)):
        assert canary not in path.read_text(encoding="utf-8")


def test_not_relayed_item_carries_no_kind(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert receipts.inbound(outcome="not_relayed") is True
    assert _only_record(path, v7_schema) == {
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": AT,
        "direction": "in", "outcome": "not_relayed",
    }


def test_outbound_text_is_receipted_at_its_send_outcome(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert _write_out(receipts) is True
    assert _only_record(path, v7_schema) == {
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": AT,
        "direction": "out", "outcome": "sent", "envelope_id": OUTBOX_ID,
        "ts": PAM_TS, "parts_sent": 2, "parts_total": 2, "byte_length": 7,
        "ack_published": True,
    }


@pytest.mark.parametrize("line", ["not_answering", "not_passed", "lost"])
@pytest.mark.parametrize("outcome", ["sent", "failed"])
def test_fixed_line_is_receipted(tmp_path, line, outcome):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert receipts.notice(line=line, outcome=outcome) is True
    assert _only_record(path, v7_schema) == {
        "schema_version": 7, "record_type": "relay", "relay": "pam", "at": AT,
        "direction": "notice", "outcome": outcome, "line": line,
    }


async def test_forged_envelope_leaves_no_record_at_the_receiver_boundary(
    tmp_path, caplog,
):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    key = b"\0" * 32
    wire = serialize_envelope(build_envelope(
        OUTBOX, key, ts=PAM_TS, kind="text", text="original", message_id=OUTBOX_ID,
    ))
    forged = json.loads(wire) | {"text": INBOUND_TEXT}

    async def notify(_line):
        pass

    receiver = EnvelopeReceiver(key, notify)
    caplog.set_level(logging.INFO, logger="henk.relay.envelope")
    assert await receiver.receive(
        OUTBOX, json.dumps(forged), now_ms=PAM_TS, day=date(2026, 1, 1),
    ) is None
    assert caplog.messages.count("Pam relay discard (bad MAC)") == 1
    assert INBOUND_TEXT not in caplog.text
    assert not path.exists()

    # Positive control at the same boundary. Relay dispatch will own this handoff.
    verified = await receiver.receive(OUTBOX, wire, now_ms=PAM_TS, day=date(2026, 1, 1))
    assert verified is not None
    assert _write_out(
        receipts, envelope_id=verified.id, ts=verified.ts, parts_sent=1,
        parts_total=verified.part[1], byte_length=len(verified.text.encode("utf-8")),
    ) is True
    assert _only_record(path, v7_schema)["envelope_id"] == OUTBOX_ID


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_inbound_and_outbound_outcome_vocabulary(tmp_path, outcome):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    inbound = {} if outcome == "not_relayed" else {"kind": "text", "byte_length": 7}
    assert receipts.inbound(outcome=outcome, **inbound) is True
    assert _write_out(
        receipts, outcome=outcome, parts_sent=2 if outcome == "sent" else 0,
        ack_published=False,
    )
    records = audit.read_audit_records(path)
    assert [(r["direction"], r["outcome"]) for r in records] == [
        ("in", outcome), ("out", outcome),
    ]
    for record in records:
        jsonschema.validate(record, v7_schema)


def test_schema_closes_relay_shapes_and_types(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    receipts.inbound(outcome="published", kind="text", byte_length=11, envelope_id=ENVELOPE_ID)
    receipts.inbound(outcome="published", kind="reaction", ref=OUTBOX_ID)
    receipts.inbound(outcome="not_relayed")
    _write_out(receipts)
    receipts.notice(line="not_passed", outcome="sent")
    text, reaction, refused, outbound, notice = audit.read_audit_records(path)

    for record in (text, reaction, refused, outbound, notice):
        jsonschema.validate(record, v7_schema)
        for field in ("schema_version", "record_type", "at", "relay", "direction", "outcome"):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate({k: v for k, v in record.items() if k != field}, v7_schema)
        for forbidden in (
            {"text": INBOUND_TEXT}, {"emoji": "👍"}, {"group_id": GROUP_ID},
            {"signal_timestamp": INBOUND_TS}, {"signal_reference": INBOUND_TS},
            {"detail": INBOUND_TEXT}, {"relay": GROUP_ID}, {"at": None},
            {"outcome": INBOUND_TEXT}, {"direction": "other"},
        ):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(record | forbidden, v7_schema)

    for record, forbidden in (
        (text, {"ts": INBOUND_TS}), (text, {"ref": OUTBOX_ID}),
        (text, {"envelope_id": INBOUND_TEXT}), (text, {"kind": "file"}),
        (text, {"byte_length": -1}), (text, {"byte_length": "11"}),
        (reaction, {"ref": "👍"}), (reaction, {"byte_length": 4}),
        (reaction, {"ts": INBOUND_TS}), (refused, {"kind": "text", "byte_length": 11}),
        (outbound, {"kind": "text"}), (outbound, {"ts": str(PAM_TS)}),
        (outbound, {"parts_total": 5}), (outbound, {"parts_sent": 5}),
        (outbound, {"ack_published": 1}), (notice, {"line": INBOUND_TEXT}),
        (notice, {"outcome": "published"}), (notice, {"envelope_id": ENVELOPE_ID}),
        (notice, {"byte_length": 11}), (notice, {"ts": PAM_TS}),
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(record | forbidden, v7_schema)
    for record, fields in (
        (text, ("kind", "byte_length")),
        (reaction, ("ref",)),
        (outbound, ("ts", "parts_sent", "parts_total", "byte_length", "ack_published")),
        (notice, ("line",)),
    ):
        for field in fields:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate({k: v for k, v in record.items() if k != field}, v7_schema)


def test_writer_refuses_content_slots_and_non_metadata_values(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    for forbidden in (
        {"text": INBOUND_TEXT}, {"emoji": "👍"}, {"group_id": GROUP_ID},
        {"ts": INBOUND_TS}, {"signal_reference": INBOUND_TS},
    ):
        with pytest.raises(TypeError):
            receipts.inbound(outcome="published", kind="text", byte_length=11, **forbidden)
    for invalid in (
        {"envelope_id": INBOUND_TEXT}, {"envelope_id": GROUP_ID},
        {"outcome": INBOUND_TEXT}, {"byte_length": True},
    ):
        fields = {"outcome": "published", "kind": "text", "byte_length": 11} | invalid
        with pytest.raises(ValueError):
            receipts.inbound(**fields)
    with pytest.raises(ValueError):
        receipts.inbound(outcome="published", kind="reaction", ref="👍")
    with pytest.raises(ValueError):
        _write_out(receipts, ts=INBOUND_TEXT)
    with pytest.raises(ValueError):
        _write_out(receipts, parts_sent=3, parts_total=2)
    with pytest.raises(ValueError):
        receipts.notice(line=INBOUND_TEXT, outcome="sent")
    assert not path.exists()


def test_a_failed_relay_write_is_loud_and_non_blocking(tmp_path, caplog):
    blocked = tmp_path / "file-not-dir"
    blocked.write_text("", encoding="utf-8")
    receipts = audit.RelayReceipts(audit.AuditLog(blocked / "audit.jsonl"))
    assert receipts.notice(line="lost", outcome="sent") is False
    assert "audit write failed" in caplog.text


def test_read_audit_records_returns_relay_records(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    v7_schema = _v7_schema()
    assert receipts.notice(line="lost", outcome="sent") is True
    assert audit.read_audit_records(path) == [_only_record(path, v7_schema)]


def test_relay_records_do_not_disturb_rehydration(tmp_path):
    receipts, path = _receipt_log(tmp_path)
    log = audit.AuditLog(path)
    for index, (announceable, handoff) in enumerate(((True, "hf-example"), (False, None))):
        assert log.write(audit.session_record(
            trigger="event", event=[{"identity_key": f"gatus:svc/example-{index}"}],
            handoff_message_id=handoff, announceable=announceable, at=AT - 60 + index,
        ) | {"schema_version": 6 + index})
        assert receipts.notice(line="lost", outcome="sent") is True
    mixed = audit.read_audit_records(path)
    assert [record["record_type"] for record in mixed] == ["session", "relay"] * 2
    triages = [record for record in mixed if record["record_type"] != "relay"]

    config = PipelineConfig(
        debounce_seconds=120.0, cooldown_seconds=6 * 3600,
        recurrence_window_seconds=24 * 3600, cap_per_24h=3, cooldown_overrides=[],
    )
    states = []
    for records in (mixed, triages):
        pipeline = EventPipeline(config)
        pipeline.rehydrate(records, now=AT + 60)
        states.append((
            pipeline._last_triaged, pipeline._last_handoff_ref,
            pipeline._announce_times, pipeline._cap_suppressed_since_announce,
        ))
    assert states[0] == states[1]
    cooldown, recurrence, cap_times, cap_suppressed = states[0]
    assert cooldown == {"gatus:svc/example-0": AT - 60, "gatus:svc/example-1": AT - 59}
    assert recurrence == {"gatus:svc/example-0": "hf-example"}
    assert list(cap_times) == [AT - 60]
    assert cap_suppressed == 1
