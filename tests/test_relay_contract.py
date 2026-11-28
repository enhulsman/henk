"""Known-answer and receipt checks for relay contract v1."""

import hashlib
import hmac
import json
import logging
import re
from datetime import date
from pathlib import Path
from uuid import UUID

import pytest


FIXTURE = Path(__file__).parent / "fixtures" / "relay_vector_v1.json"
VECTOR = json.loads(FIXTURE.read_text(encoding="utf-8"))
KEY = bytes.fromhex(VECTOR["key_hex"])
TEXT, ACK, REACTION = VECTOR["vectors"]
INBOX, OUTBOX = "pam-inbox", "pam-outbox"
NOW = TEXT["envelope"]["ts"]
MAX_AGE_MS = 72 * 60 * 60 * 1000
MAX_FUTURE_MS = 300 * 1000
CANARY = "private relay text ☕"


def _relay():
    # Import during each test so the pre-implementation run exercises every case.
    from henk.relay import envelope

    return envelope


def _wire(vector=TEXT, **fields):
    return {**vector["envelope"], "mac": vector["mac"], **fields}


def _body(wire):
    return json.dumps(wire, ensure_ascii=False, separators=(",", ":"))


def _signed_body(vector=TEXT, *, topic=None, **changes):
    """Sign a wire fixture independently, including cases the builder must refuse."""
    topic = vector["topic"] if topic is None else topic
    wire = _wire(vector, **changes)
    signed = (
        "{v}|{topic}|{id}|{ts}|{kind}|{ref}|{part[0]},{part[1]}|{text}"
        .format(topic=topic, **wire)
        .encode("utf-8")
    )
    wire["mac"] = hmac.new(KEY, signed, "sha256").hexdigest()
    return _body(wire)


def _discard(relay, body, cause, *, topic=OUTBOX, now_ms=NOW):
    with pytest.raises(relay.EnvelopeError) as caught:
        relay.parse_envelope(topic, KEY, body, now_ms=now_ms)
    assert caught.value.cause == cause
    assert str(caught.value) == cause


@pytest.mark.parametrize("vector", VECTOR["vectors"], ids=["text", "ack", "reaction"])
def test_shared_known_answer_vector(vector):
    relay = _relay()
    topic = vector["topic"]
    fields = vector["envelope"]
    envelope = relay.build_envelope(
        topic, relay.parse_key(VECTOR["key_hex"]), message_id=fields["id"],
        ts=fields["ts"], kind=fields["kind"], text=fields["text"], ref=fields["ref"],
        part=tuple(fields["part"]),
    )

    assert relay.canonical_string(topic, envelope) == vector["canonical"]
    assert envelope.mac == vector["mac"]
    body = relay.serialize_envelope(envelope)
    assert json.loads(body) == _wire(vector)
    assert fields["text"] in body
    assert relay.parse_envelope(topic, KEY, body.encode("utf-8"), now_ms=NOW) == envelope


def test_fixture_hash_matches_the_contract():
    contract = FIXTURE.parents[2] / "docs" / "relay-contract.md"
    published = re.search(
        r"(?m)^Fixture SHA-256: `([0-9a-f]{64})`$", contract.read_text(encoding="utf-8"),
    )
    assert published is not None
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == published[1]


def test_supplied_key_signs_and_verifies_the_envelope():
    relay = _relay()
    fields = TEXT["envelope"]
    canonical = TEXT["canonical"].encode("utf-8")
    key_b = b"\x5a" * 32

    def sign(key):
        return relay.build_envelope(
            OUTBOX, key, message_id=fields["id"], ts=fields["ts"], kind=fields["kind"],
            text=fields["text"], ref=fields["ref"], part=tuple(fields["part"]),
        )

    first, second = sign(KEY), sign(key_b)
    assert first.mac != second.mac
    for key, envelope in ((KEY, first), (key_b, second)):
        assert envelope.mac == hmac.new(key, canonical, "sha256").hexdigest()
        assert relay.parse_envelope(
            OUTBOX, key, relay.serialize_envelope(envelope), now_ms=NOW,
        ) == envelope

    with pytest.raises(relay.EnvelopeError) as error:
        relay.parse_envelope(OUTBOX, key_b, relay.serialize_envelope(first), now_ms=NOW)
    assert error.value.cause == "bad MAC"


def test_verifier_uses_compare_digest(monkeypatch):
    calls = []
    compare_digest = hmac.compare_digest

    def compare(received, expected):
        calls.append((received, expected))
        return compare_digest(received, expected)

    monkeypatch.setattr(hmac, "compare_digest", compare)
    relay = _relay()
    relay.parse_envelope(OUTBOX, KEY, _body(_wire()), now_ms=NOW)
    assert calls == [(TEXT["mac"], TEXT["mac"])]


@pytest.mark.parametrize(
    ("mac", "comparison"),
    [
        pytest.param("0" * 64, True, id="wrong-mac-accepted"),
        pytest.param(TEXT["mac"], False, id="right-mac-rejected"),
    ],
)
def test_compare_digest_result_decides_mac_acceptance(monkeypatch, mac, comparison):
    calls = []

    def compare(received, expected):
        calls.append((received, expected))
        return comparison

    monkeypatch.setattr(hmac, "compare_digest", compare)
    relay = _relay()
    body = _body(_wire(mac=mac))
    if comparison:
        assert relay.parse_envelope(OUTBOX, KEY, body, now_ms=NOW).mac == mac
    else:
        _discard(relay, body, "bad MAC")
    assert calls == [(mac, TEXT["mac"])]


def test_relay_envelope_repr_omits_text_and_mac():
    relay = _relay()
    envelope = relay.parse_envelope(OUTBOX, KEY, _body(_wire()), now_ms=NOW)
    assert envelope.text not in repr(envelope)
    assert envelope.mac not in repr(envelope)


def test_builder_mints_a_fresh_canonical_uuid_and_keeps_utf8():
    relay = _relay()
    text = "👍" * 450
    first = relay.build_envelope(INBOX, KEY, ts=NOW, kind="text", text=text)
    second = relay.build_envelope(INBOX, KEY, ts=NOW, kind="text", text=text)
    for envelope in (first, second):
        parsed_id = UUID(envelope.id)
        assert parsed_id.version == 4
        assert str(parsed_id) == envelope.id
        body = relay.serialize_envelope(envelope)
        assert text in body
        assert len(body.encode("utf-8")) <= 3000
        assert relay.parse_envelope(INBOX, KEY, body, now_ms=NOW) == envelope
    assert first.id != second.id


def test_builder_refuses_an_oversized_serialized_body():
    relay = _relay()
    with pytest.raises(relay.EnvelopeError, match="^malformed$"):
        relay.build_envelope(INBOX, KEY, ts=NOW, kind="text", text='"' * 1800)


@pytest.mark.parametrize(
    ("text", "fits"),
    [
        pytest.param('"' * 1800, False, id="quotes"),
        pytest.param("a" * 1800, True, id="text-cap"),
        pytest.param("a" * 1801, False, id="over-text-cap"),
        pytest.param("🐑" * 425, True, id="1700-utf8-bytes"),
        pytest.param("", False, id="empty"),
        pytest.param("\x00" * 467 + "abc", True, id="body-cap"),
        pytest.param("\x00" * 467 + "abcd", False, id="over-body-cap"),
    ],
)
def test_inbox_text_fit_matches_built_and_serialized_envelope(text, fits):
    relay = _relay()
    assert relay.inbox_text_fits(text) is fits
    # Budget for the longest decimal Signal timestamp as well as the UUID and MAC.
    if fits:
        built = relay.build_envelope(INBOX, KEY, ts=2**63 - 1, kind="text", text=text)
        body = relay.serialize_envelope(built)
        assert len(body.encode("utf-8")) <= 3000
        assert json.loads(body)["text"] == text
    else:
        with pytest.raises(relay.EnvelopeError, match="^malformed$"):
            relay.build_envelope(INBOX, KEY, ts=2**63 - 1, kind="text", text=text)


def test_key_accepts_uppercase_and_surrounding_whitespace():
    relay = _relay()
    assert relay.parse_key("  " + VECTOR["key_hex"].upper() + "\n") == KEY


@pytest.mark.parametrize("key", ["", "a" * 63, "b" * 65, "z" * 64, "a " + "a" * 62])
def test_bad_key_is_refused_without_echoing_it(key):
    relay = _relay()
    with pytest.raises(ValueError) as caught:
        relay.parse_key(key)
    assert str(caught.value) == "invalid relay key"


@pytest.mark.parametrize("vector", [ACK, REACTION], ids=["ack", "reaction"])
def test_moving_authentic_inbox_envelope_to_outbox_fails_mac(vector):
    relay = _relay()
    _discard(relay, _body(_wire(vector)), "bad MAC")


@pytest.mark.parametrize(
    "fields",
    [
        {"v": True}, {"v": 1.0}, {"v": "1"},
        {"ts": True}, {"ts": float(NOW)}, {"ts": str(NOW)},
        {"part": [True, 2]}, {"part": [1.0, 2]}, {"part": ["1", 2]},
        {"part": [1, True]}, {"part": [1, 2.0]}, {"part": [1, "2"]},
    ],
)
def test_integer_fields_reject_bool_float_and_string(fields):
    relay = _relay()
    _discard(relay, _body(_wire(**fields)), "malformed")


@pytest.mark.parametrize("field", tuple(_wire()))
def test_missing_required_field_is_malformed(field):
    relay = _relay()
    wire = _wire()
    del wire[field]
    _discard(relay, _body(wire), "malformed")


@pytest.mark.parametrize(
    "fields",
    [
        {"v": 2}, {"ts": -1}, {"id": 1}, {"id": "not-a-uuid"},
        {"id": "00000000-0000-4000-8000-00000000000A"},
        {"id": "00000000-0000-1000-8000-000000000001"},
        {"kind": "unknown"}, {"kind": []}, {"text": None}, {"ref": {}},
        {"part": [1]}, {"part": "1,2"}, {"mac": 123},
    ],
)
def test_invalid_field_shapes_are_malformed(fields):
    relay = _relay()
    _discard(relay, _body(_wire(**fields)), "malformed")


@pytest.mark.parametrize("body", [b"\xff", "[]", "null", '{"text":'])
def test_invalid_utf8_json_or_root_is_malformed(body):
    relay = _relay()
    _discard(relay, body, "malformed")


@pytest.mark.parametrize(
    ("topic", "changes"),
    [
        (OUTBOX, {"part": [5, 5]}),
        (OUTBOX, {"part": [2, 1]}),
        (OUTBOX, {"part": [0, 1]}),
        (OUTBOX, {"text": "é" * 900 + "!"}),
        (INBOX, {"text": "é" * 900 + "!", "part": [1, 1]}),
        (OUTBOX, {"text": ""}),
        (OUTBOX, {"ref": TEXT["envelope"]["id"]}),
        (INBOX, {"part": [1, 2]}),
    ],
)
def test_authenticated_text_must_fit_its_topic_and_part_rules(topic, changes):
    relay = _relay()
    _discard(relay, _signed_body(topic=topic, **changes), "malformed", topic=topic)


@pytest.mark.parametrize(
    ("vector", "topic", "changes"),
    [
        (ACK, INBOX, {"text": "nonempty"}),
        (ACK, OUTBOX, {"ref": ""}),
        (ACK, INBOX, {"part": [1, 2]}),
        (REACTION, OUTBOX, {}),
        (REACTION, INBOX, {"text": ""}),
        (REACTION, INBOX, {"text": "👍🏽" * 9}),
        (REACTION, INBOX, {"ref": "not-a-uuid"}),
        (REACTION, INBOX, {"part": [2, 2]}),
    ],
    ids=[
        "ack-text", "ack-ref", "ack-part", "outbox-reaction",
        "empty-reaction", "long-reaction", "reaction-ref", "reaction-part",
    ],
)
def test_ack_and_reaction_rules_apply_to_authenticated_envelopes(vector, topic, changes):
    relay = _relay()
    _discard(relay, _signed_body(vector, topic=topic, **changes), "malformed", topic=topic)


def test_reaction_mac_covers_unmodified_emoji():
    relay = _relay()
    _discard(relay, _body(_wire(REACTION, text="👍")), "bad MAC", topic=INBOX)


def test_body_limit_is_inclusive_and_counts_unknown_fields_in_utf8_bytes():
    relay = _relay()
    wire = _wire(padding="")
    wire["padding"] = "é" * ((3000 - len(_body(wire).encode("utf-8"))) // 2)
    wire["padding"] += "x" * (3000 - len(_body(wire).encode("utf-8")))
    at_limit = _body(wire)
    assert len(at_limit.encode("utf-8")) == 3000
    assert relay.parse_envelope(OUTBOX, KEY, at_limit, now_ms=NOW).mac == TEXT["mac"]

    wire["padding"] += "!"
    _discard(relay, _body(wire), "malformed")


def test_unknown_fields_are_ignored_and_unsigned():
    relay = _relay()
    expected = relay.parse_envelope(OUTBOX, KEY, _body(_wire()), now_ms=NOW)
    for extra_topic in (INBOX, OUTBOX):
        body = _body(_wire(topic=extra_topic, extra={"text": CANARY}))
        parsed = relay.parse_envelope(OUTBOX, KEY, body, now_ms=NOW)
        assert parsed == expected
        assert json.loads(relay.serialize_envelope(parsed)) == _wire()


@pytest.mark.parametrize(
    ("mac", "now_ms"),
    [
        pytest.param(TEXT["mac"].upper(), NOW, id="otherwise-valid-uppercase"),
        pytest.param("0" * 64, NOW, id="wrong"),
        pytest.param("0" * 63, NOW, id="short"),
        pytest.param("ø" * 64, NOW, id="non-hex"),
        pytest.param(TEXT["mac"].upper(), NOW + MAX_AGE_MS + 1, id="uppercase-before-clock"),
    ],
)
def test_bad_mac_is_classified_separately(mac, now_ms):
    relay = _relay()
    _discard(relay, _body(_wire(mac=mac)), "bad MAC", now_ms=now_ms)


def test_tampered_text_fails_mac_without_echoing_text(caplog):
    relay = _relay()
    _discard(relay, _body(_wire(text=CANARY)), "bad MAC")
    assert CANARY not in caplog.text


@pytest.mark.parametrize("delta", [-MAX_AGE_MS - 1, MAX_FUTURE_MS + 1])
def test_authenticated_timestamp_beyond_window_is_clock(delta):
    relay = _relay()
    _discard(relay, _signed_body(ts=NOW + delta), "clock")


@pytest.mark.parametrize("delta", [-MAX_AGE_MS, MAX_FUTURE_MS])
def test_clock_window_includes_endpoints(delta):
    relay = _relay()
    result = relay.parse_envelope(OUTBOX, KEY, _signed_body(ts=NOW + delta), now_ms=NOW)
    assert result.ts == NOW + delta


def test_discard_precedence_applies_mac_then_clock_then_topic_rules():
    relay = _relay()
    stale_now = NOW + MAX_AGE_MS + 1
    _discard(relay, _body(_wire(REACTION, v=True)), "malformed", now_ms=stale_now)
    _discard(relay, _body(_wire(REACTION)), "bad MAC", now_ms=stale_now)
    _discard(relay, _signed_body(REACTION, topic=OUTBOX), "clock", now_ms=stale_now)


@pytest.mark.parametrize(
    ("topic", "body", "now", "cause"),
    [
        pytest.param(
            OUTBOX, _body(_wire(part=[5, 5], mac="0" * 64)), NOW, "malformed",
            id="malformed-before-mac",
        ),
        pytest.param(
            INBOX, _body(_wire(REACTION, text="👍🏽" * 9, mac="0" * 64)), NOW, "bad MAC",
            id="mac-before-reaction-size",
        ),
        pytest.param(
            OUTBOX, _signed_body(REACTION, topic=OUTBOX), NOW + MAX_AGE_MS + 1, "clock",
            id="clock-before-direction",
        ),
        pytest.param(
            OUTBOX, '{"v":true,' + _body(_wire(mac="0" * 64))[1:], NOW, "malformed",
            id="repeated-version-before-mac",
        ),
    ],
)
def test_first_failed_receipt_check_sets_the_cause(topic, body, now, cause):
    _discard(_relay(), body, cause, topic=topic, now_ms=now)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('{"v":true,' + _body(_wire())[1:], id="root"),
        pytest.param(_body(_wire())[:-1] + ',"extra":{"x":1,"x":2}}', id="extra-object"),
        pytest.param(
            _body(_wire())[:-1] + r',"extra":[{"nested":{"\u0078":1,"x":2}}]}',
            id="nested-in-array",
        ),
    ],
)
def test_repeated_json_member_names_are_malformed_even_with_correct_mac(body):
    _discard(_relay(), body, "malformed")


def test_valid_outbox_ack_is_accepted():
    relay = _relay()
    body = _signed_body(ACK, topic=OUTBOX)
    accepted = relay.parse_envelope(OUTBOX, KEY, body, now_ms=NOW)
    assert json.loads(relay.serialize_envelope(accepted)) == json.loads(body)


@pytest.mark.parametrize(
    ("vector", "payload"), [(TEXT, CANARY), (REACTION, "🪿🏽")], ids=["text", "emoji"],
)
@pytest.mark.parametrize("cause", ["bad MAC", "clock", "malformed"])
async def test_discarded_body_is_absent_from_all_log_records(caplog, vector, payload, cause):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="henk.relay.envelope")

    async def notify(_line):
        pass

    topic = vector["topic"]
    if cause == "clock":
        body = _signed_body(vector, text=payload, ts=NOW - MAX_AGE_MS - 1)
    else:
        wire = _wire(vector, text=payload)
        if cause == "malformed":
            wire["v"] = True
        body = _body(wire)
    receiver = _relay().EnvelopeReceiver(KEY, notify)
    received = await receiver.receive(topic, body, now_ms=NOW, day=date(2026, 1, 1))
    assert received is None
    assert any(cause in record.getMessage() for record in caplog.records)
    for value in (payload, json.loads(body)["mac"], json.dumps(payload, ensure_ascii=True)[1:-1]):
        assert value not in caplog.text
        assert all(value not in repr(vars(record)) for record in caplog.records)


async def test_first_discard_of_each_cause_per_day_notifies_and_all_are_logged(
    caplog, monkeypatch, tmp_path,
):
    relay = _relay()
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.INFO, logger="henk.relay.envelope")
    lines = []

    async def notify(line):
        lines.append(line)

    receiver = relay.EnvelopeReceiver(KEY, notify)
    bodies = [
        _body(_wire(text=CANARY)),
        _signed_body(text=CANARY, ts=NOW - MAX_AGE_MS - 1),
        _body(_wire(text=CANARY, v=True)),
    ]
    expected = [
        "Henk discarded a Pam relay message: the two keys differ or a message was altered.",
        "Henk discarded a Pam relay message: it was dated in the future or too old; "
        "check the clocks on rp5 and the workstation.",
        "Henk discarded a Pam relay message: it was not in the relay format.",
    ]
    first_day = date(2026, 1, 1)
    next_day = date(2026, 1, 2)
    for day, expected_line_count in [(first_day, 3), (first_day, 3), (next_day, 6)]:
        for body in bodies:
            assert await receiver.receive(OUTBOX, body, now_ms=NOW, day=day) is None
        assert len(lines) == expected_line_count

    assert lines == expected * 2
    logs = [r.getMessage() for r in caplog.records if r.name == "henk.relay.envelope"]
    assert len(logs) == 9
    for cause in ("bad MAC", "clock", "malformed"):
        assert sum(cause in message for message in logs) == 3
    assert CANARY not in caplog.text
    assert list(tmp_path.iterdir()) == []

    received = await receiver.receive(OUTBOX, _body(_wire()), now_ms=NOW, day=next_day)
    assert received.text == TEXT["envelope"]["text"]
    assert lines == expected * 2
