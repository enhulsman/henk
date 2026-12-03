"""Pam relay configuration, runtime key removal and transport logging."""

from __future__ import annotations

import logging
import os
import re
import traceback

import pytest
import yaml

from henk import __main__ as entrypoint
from henk.config import Config, ConfigError
from henk.relay import envelope
from henk.runtime import build_runtime
from tests.test_config import SAMPLE, _minimal_raw

OWNER = "+31600000000"
OTHER_MEMBER = "+31611111111"
GROUP_ID = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
KEY_ENV = "PAM_RELAY_HMAC_KEY"
KEY_HEX = "ab" * 32  # Throwaway key, never deployed.
TIMING_DEFAULTS = {
    "ack_timeout_seconds": 60,
    "silence_minutes": 7,
    "guard_max_envelopes": 30,
    "guard_window_minutes": 10,
}


def _relay(**settings):
    return {"name": "pam", "group_id": GROUP_ID, **settings}


def _raw_with_relays(relays):
    raw = _minimal_raw(OWNER)
    raw["signal"]["relays"] = relays
    if relays:
        raw["endpoints"]["ntfy"]["base_url"] = "http://vps:2586"
    return raw


def _load_raw(tmp_path, raw, *, env):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Config.load(path, env=env)


def _relay_topic_error(key, topic):
    return (
        f"{key} ({topic}) is a Pam relay topic — nothing else may "
        "subscribe to pam-inbox or pam-outbox while signal.relays is set"
    )


RELAY_NTFY_ERROR = (
    "endpoints.ntfy.base_url must be http://vps:2586 while signal.relays is set "
    "— relay text stays on the tailnet"
)


@pytest.mark.parametrize(
    "key", ["events.events_topic", "events.handoffs_topic", "sessions.topic"]
)
@pytest.mark.parametrize(
    ("value", "relay_topic"),
    [
        ("pam-outbox", "pam-outbox"),
        ("pam-inbox", "pam-inbox"),
        (" pam-outbox ", "pam-outbox"),
        ("henk-events,pam-outbox", "pam-outbox"),
        ("pam-outbox-archive", None),
    ],
)
@pytest.mark.parametrize("enabled", [True, False], ids=["relay", "no-relay"])
def test_relay_topics_are_reserved_for_the_relay(tmp_path, key, value, relay_topic, enabled):
    raw = _raw_with_relays([_relay()] if enabled else [])
    section, field = key.split(".")
    raw[section] = {field: value}

    if enabled and relay_topic is not None:
        with pytest.raises(ConfigError) as caught:
            _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
        assert str(caught.value) == _relay_topic_error(key, relay_topic)
    elif section == "sessions" and "," in value:
        # Sessions already refuses every comma-separated list in relay-off mode.
        with pytest.raises(
            ConfigError, match=r"sessions\.topic must be a SINGLE ntfy topic name"
        ):
            _load_raw(tmp_path, raw, env={})
    else:
        config = _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX} if enabled else {})
        expected = value.strip() if section == "sessions" else value
        assert getattr(getattr(config, section), field) == expected


@pytest.mark.parametrize("budget", [3, 1799])
def test_relay_signal_budget_must_fit_one_part(tmp_path, budget):
    raw = _raw_with_relays([_relay()])
    raw["signal"]["safe_length"] = budget

    with pytest.raises(ConfigError) as caught:
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})

    assert str(caught.value) == (
        f"signal.safe_length ({budget}) must be at least 1800 bytes while "
        "signal.relays is set — one relay part must fit in one Signal message"
    )


@pytest.mark.parametrize(
    ("enabled", "budget", "expected"),
    [(True, 1800, 1800), (True, None, 2000), (False, 1799, 1799)],
    ids=["relay-floor", "relay-default", "no-relay"],
)
def test_valid_signal_budgets_load(tmp_path, enabled, budget, expected):
    raw = _raw_with_relays([_relay()] if enabled else [])
    if budget is not None:
        raw["signal"]["safe_length"] = budget

    config = _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX} if enabled else {})

    assert config.signal.safe_length == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://ntfy.hulsman.dev",
        "https://vps:2586",
        "http://vps:2587",
        "http://vps:2586/x",
        "http://user@vps:2586",
        "http://VPS-TS-IP:2586",
        "http://vps:2586/?x=1",
        "http://vps:2586/#fragment",
        "http://vps:2586//",
    ],
)
@pytest.mark.parametrize("enabled", [True, False], ids=["relay", "no-relay"])
def test_other_ntfy_urls_are_refused_only_with_a_relay(tmp_path, url, enabled):
    raw = _raw_with_relays([_relay()] if enabled else [])
    raw["endpoints"]["ntfy"]["base_url"] = url

    if enabled:
        with pytest.raises(ConfigError) as caught:
            _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
        assert str(caught.value) == RELAY_NTFY_ERROR
        assert url not in str(caught.value)
    else:
        assert _load_raw(tmp_path, raw, env={}).ntfy.base_url == url


@pytest.mark.parametrize("url", ["http://vps:2586", "http://vps:2586/"])
def test_tailnet_ntfy_base_url_loads_with_a_relay(tmp_path, url):
    raw = _raw_with_relays([_relay()])
    raw["endpoints"]["ntfy"]["base_url"] = url

    assert _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX}).ntfy.base_url == url


@pytest.mark.parametrize(
    "bad_origin", [True, False], ids=["origin-first", "topic-before-budget"]
)
def test_relay_refusals_report_one_error_in_order(tmp_path, bad_origin):
    raw = _raw_with_relays([_relay()])
    raw["sessions"] = {"topic": "henk-events,pam-outbox"}
    raw["signal"]["safe_length"] = 1799
    if bad_origin:
        raw["endpoints"]["ntfy"]["base_url"] = "http://n"

    with pytest.raises(ConfigError) as caught:
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})

    expected = (
        RELAY_NTFY_ERROR if bad_origin else _relay_topic_error("sessions.topic", "pam-outbox")
    )
    assert str(caught.value) == expected


def test_sample_config_loads_with_a_placeholder_relay(tmp_path):
    raw = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    raw["signal"]["relays"] = [_relay()]

    config = _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})

    (relay,) = config.signal.relays
    assert relay.group_id == GROUP_ID


@pytest.mark.parametrize("explicit_empty", [False, True], ids=["absent", "empty"])
def test_unset_relay_loads_without_a_key(explicit_empty):
    raw = _raw_with_relays([]) if explicit_empty else _minimal_raw(OWNER)
    config = Config.from_dict(raw, env={})
    assert config.signal.relays == ()
    assert config.secrets.pam_relay_hmac_key is None


@pytest.mark.parametrize(
    ("relays", "reason"),
    [
        pytest.param([_relay(), _relay(members=[OWNER])], "at most one", id="two"),
        pytest.param([_relay(name="other-relay")], "name", id="wrong-name"),
        pytest.param([{"name": "pam", "members": [OWNER]}], "group_id", id="no-group"),
        pytest.param([_relay(group_id="  ")], "group_id", id="blank-group"),
        pytest.param(
            [_relay(**{"unknown-field": OTHER_MEMBER})], "unknown", id="extra-key"
        ),
        pytest.param(_relay(), "list", id="mapping-instead-of-list"),
        pytest.param([GROUP_ID], "entry", id="entry-is-not-a-mapping"),
    ],
)
def test_invalid_relay_entries_refuse_startup_without_echoing_identifiers(relays, reason):
    with pytest.raises(ConfigError, match=r"signal\.relays") as exc:
        Config.from_dict(_raw_with_relays(relays), env={KEY_ENV: KEY_HEX})
    error = str(exc.value)
    assert reason in error
    for identifier in (GROUP_ID, OWNER, OTHER_MEMBER, "other-relay", "unknown-field"):
        assert identifier not in error


@pytest.mark.parametrize(
    "group_value",
    [
        pytest.param(f"!!int {GROUP_ID}", id="tagged-int"),
        pytest.param(f"!!bool {GROUP_ID}", id="tagged-bool"),
        pytest.param(f"!!timestamp 2026-13-01 # {GROUP_ID}", id="invalid-timestamp"),
    ],
)
def test_yaml_construction_error_has_no_relay_identifiers(tmp_path, group_value):
    raw = _raw_with_relays([_relay(members=[OWNER])])
    source = yaml.safe_dump(raw).replace(f"group_id: {GROUP_ID}", f"group_id: {group_value}")
    path = tmp_path / "config.yaml"
    path.write_text(source, encoding="utf-8")

    with pytest.raises(ConfigError, match="invalid configuration YAML") as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = (str(error), repr(error), "".join(traceback.format_exception(error)))
    for identifier in (GROUP_ID, OWNER):
        assert all(identifier not in output for output in rendered)


def test_invalid_utf8_config_error_has_no_relay_identifiers(tmp_path):
    raw = _raw_with_relays([_relay(members=[OWNER])])
    path = tmp_path / "config.yaml"
    path.write_bytes(yaml.safe_dump(raw).encode("utf-8") + b"# \xff\n")

    with pytest.raises(ConfigError, match="UTF-8") as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = (str(error), repr(error), "".join(traceback.format_exception(error)))
    for identifier in (GROUP_ID, OWNER):
        assert all(identifier not in output for output in rendered)


def test_missing_config_file_still_raises_file_not_found(tmp_path):
    path = tmp_path / "missing.yaml"
    with pytest.raises(FileNotFoundError) as caught:
        Config.load(path, env={})
    assert caught.value.filename == str(path)


def test_yaml_syntax_error_reports_only_numeric_location(tmp_path):
    source_line = f"    - {{group_id: {GROUP_ID}, members: [{OWNER}]]}}"
    path = tmp_path / "config.yaml"
    path.write_text(f"signal:\n  relays:\n{source_line}\n", encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    error = caught.value
    column = source_line.rindex("]") + 1
    assert str(error) == f"invalid configuration YAML (line 3, column {column})"
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = (str(error), repr(error), "".join(traceback.format_exception(error)))
    for private in (source_line.strip(), GROUP_ID, OWNER):
        assert all(private not in output for output in rendered)


@pytest.mark.parametrize(
    "bad_value",
    [pytest.param(GROUP_ID, id="group"), pytest.param("member-placeholder", id="member")],
)
def test_load_error_redacts_relay_identifiers_reused_as_invalid_settings(tmp_path, bad_value):
    member = "member-placeholder"
    raw = _raw_with_relays([_relay(members=[OWNER, member])])
    raw["signal"]["send_timeout_seconds"] = bad_value
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = (str(error), repr(error), "".join(traceback.format_exception(error)))
    for identifier in (GROUP_ID, OWNER, member):
        assert all(identifier not in output for output in rendered)


@pytest.mark.parametrize("shape", ["entry-mapping", "named-mapping", "nested-member-mapping", "escaped-member"])
def test_load_error_redacts_relay_identifiers_from_raw_yaml_shapes(tmp_path, shape):
    member = 'member canary\n"quoted"' if shape == "escaped-member" else "member-placeholder"
    entry = _relay(members=[OWNER, member])
    if shape == "entry-mapping":
        raw = _raw_with_relays(entry)
    elif shape == "named-mapping":
        raw = _raw_with_relays({"pam": entry})
    elif shape == "nested-member-mapping":
        raw = _raw_with_relays({"pam": [_relay(members={"first": member})]})
    else:
        raw = _raw_with_relays([entry])

    if shape == "escaped-member":
        raw["signal"]["send_timeout_seconds"] = member
    else:
        invalid = member if shape == "nested-member-mapping" else GROUP_ID
        raw["events"] = {"debounce_seconds": invalid}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = (str(error), repr(error), "".join(traceback.format_exception(error)))
    for identifier in (GROUP_ID, OWNER, member):
        for spelling in (identifier, repr(identifier)[1:-1], ascii(identifier)[1:-1]):
            assert all(spelling not in output for output in rendered)


@pytest.mark.parametrize("shape", ["nested-list", "yaml-set", "mapping-keys", "deeper"])
def test_load_error_redacts_members_nested_below_the_members_key(tmp_path, shape):
    member = "member-canary"
    members = {
        "nested-list": {"team": [member]},
        "yaml-set": {member},
        "mapping-keys": {member: None},
        "deeper": [{"people": {"first": [member]}}],
    }[shape]
    raw = _raw_with_relays([_relay(members=members)])
    raw["events"] = {"debounce_seconds": member}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered = (str(error), repr(error), "".join(traceback.format_exception(error)))
    assert all(member not in output for output in rendered)


@pytest.mark.parametrize(
    "member", [OTHER_MEMBER, "ValueError", ","], ids=["ordinary-member", "type-name", "comma"]
)
def test_load_preserves_an_unrelated_conversion_error_with_relay_configured(tmp_path, member):
    raw = _raw_with_relays([_relay(members=[OWNER, member])])
    raw["signal"]["send_timeout_seconds"] = "bad-timeout"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ValueError) as caught:
        Config.load(path, env={KEY_ENV: KEY_HEX})

    assert type(caught.value) is ValueError
    assert str(caught.value) == "could not convert string to float: 'bad-timeout'"


@pytest.mark.parametrize("relay_enabled", [True, False], ids=["enabled", "disabled"])
def test_owner_and_signal_account_must_differ_only_with_a_relay(tmp_path, relay_enabled):
    raw = _raw_with_relays([_relay()]) if relay_enabled else _minimal_raw(OWNER)
    raw["signal"]["account"] = OWNER
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    if relay_enabled:
        with pytest.raises(ConfigError, match=r"owner\.id.*signal\.account") as caught:
            Config.load(path, env={KEY_ENV: KEY_HEX})
        assert OWNER not in str(caught.value)
        assert GROUP_ID not in str(caught.value)
    else:
        config = Config.load(path, env={})
        assert config.owner.id == config.signal.account == OWNER
        assert config.signal.relays == ()


def test_relay_entry_defaults_to_the_owner_and_the_specified_timings():
    config = Config.from_dict(_raw_with_relays([_relay()]), env={KEY_ENV: KEY_HEX})
    (relay,) = config.signal.relays
    assert relay.name == "pam"
    assert relay.group_id == GROUP_ID
    assert relay.members == (OWNER,)
    for name, value in TIMING_DEFAULTS.items():
        assert getattr(relay, name) == value, name


def test_relay_entry_loads_explicit_members_and_timings():
    supplied = {name: value + 1 for name, value in TIMING_DEFAULTS.items()}
    supplied.update(guard_max_envelopes=20, guard_window_minutes=15)
    entry = _relay(members=[OTHER_MEMBER, OWNER], **supplied)
    config = Config.from_dict(_raw_with_relays([entry]), env={KEY_ENV: KEY_HEX})
    (relay,) = config.signal.relays
    assert relay.members == (OTHER_MEMBER, OWNER)
    for name, value in supplied.items():
        assert getattr(relay, name) == value, name


def test_relay_config_repr_omits_group_and_members():
    raw = _raw_with_relays([_relay(members=[OWNER, OTHER_MEMBER])])
    (relay,) = Config.from_dict(raw, env={KEY_ENV: KEY_HEX}).signal.relays
    for identifier in (GROUP_ID, OWNER, OTHER_MEMBER):
        assert identifier not in repr(relay)


def test_members_without_the_owner_refuse_startup_without_echoing_identities():
    raw = _raw_with_relays([_relay(members=[OTHER_MEMBER])])
    with pytest.raises(ConfigError, match=r"members.*owner") as exc:
        Config.from_dict(raw, env={KEY_ENV: KEY_HEX})
    for identifier in (GROUP_ID, OWNER, OTHER_MEMBER):
        assert identifier not in str(exc.value)


@pytest.mark.parametrize(
    "value",
    [
        None,
        KEY_HEX[:-1],
        KEY_HEX + "a",
        "g" + KEY_HEX[1:],
        KEY_HEX[:32] + "  " + KEY_HEX[34:],
    ],
    ids=["missing", "63-chars", "65-chars", "non-hex", "embedded-whitespace"],
)
def test_missing_or_malformed_hmac_key_refuses_startup_without_echoing_value(value):
    env = {} if value is None else {KEY_ENV: value}
    with pytest.raises(ConfigError, match=KEY_ENV) as exc:
        Config.from_dict(_raw_with_relays([_relay()]), env=env)
    assert GROUP_ID not in str(exc.value)
    if value is not None:
        assert value not in str(exc.value)


def test_uppercase_hmac_key_with_a_trailing_newline_decodes_to_the_same_bytes():
    raw = _raw_with_relays([_relay()])
    lower = Config.from_dict(raw, env={KEY_ENV: KEY_HEX})
    upper = Config.from_dict(raw, env={KEY_ENV: KEY_HEX.upper() + "\n"})
    expected = bytes.fromhex(KEY_HEX)
    assert lower.secrets.pam_relay_hmac_key == upper.secrets.pam_relay_hmac_key == expected
    assert repr(expected) not in repr(upper)
    assert KEY_HEX not in repr(upper).lower()


def test_config_uses_the_envelope_key_parser(monkeypatch):
    calls = []
    decoded = bytes.fromhex(KEY_HEX)

    def parse_key(value):
        calls.append(value)
        return decoded

    monkeypatch.setattr(envelope, "parse_key", parse_key)
    configured = f" {KEY_HEX.upper()}\n"
    config = Config.from_dict(_raw_with_relays([_relay()]), env={KEY_ENV: configured})
    assert calls == [configured]
    assert config.secrets.pam_relay_hmac_key == decoded


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
async def test_build_runtime_removes_the_hmac_key_from_the_environment(
    monkeypatch, tmp_path, enabled
):
    monkeypatch.setenv(KEY_ENV, KEY_HEX)
    raw = _raw_with_relays([_relay()] if enabled else [])
    raw["audit"] = {"path": str(tmp_path / "audit.jsonl")}
    raw["store"] = {"path": str(tmp_path / "store.db")}
    config = Config.from_dict(raw, env=os.environ)
    _, client = build_runtime(config)
    try:
        key_removed = KEY_ENV not in os.environ
        assert key_removed, f"{KEY_ENV} remained in the process environment"
        expected = bytes.fromhex(KEY_HEX) if enabled else None
        assert config.secrets.pam_relay_hmac_key == expected
    finally:
        await client.aclose()


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
async def test_build_runtime_scrubs_relay_key_before_sdk_factory(monkeypatch, tmp_path, enabled):
    from henk.runtime import SdkSessionFactory

    seen = []
    original_init = SdkSessionFactory.__init__

    def init(self, *args, **kwargs):
        seen.append(KEY_ENV in os.environ)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(SdkSessionFactory, "__init__", init)
    monkeypatch.setenv(KEY_ENV, KEY_HEX)
    raw = _raw_with_relays([_relay()] if enabled else [])
    raw["audit"] = {"path": str(tmp_path / "audit.jsonl")}
    raw["store"] = {"path": str(tmp_path / "store.db")}
    config = Config.from_dict(raw, env=os.environ)
    _, client = build_runtime(config)
    try:
        assert seen and not seen[0], f"{KEY_ENV} was present at the first SDK factory"
    finally:
        await client.aclose()


def test_sample_config_leaves_the_relay_off_and_ships_only_the_placeholder_group():
    source = SAMPLE.read_text()
    assert yaml.safe_load(source)["signal"]["relays"] == []
    group_ids = re.findall(r"(?m)^[ \t]*(?:#[ \t]*)?group_id:[ \t]*(.*)$", source)
    assert [yaml.safe_load(group_id) for group_id in group_ids] == [GROUP_ID]


def test_sample_relay_example_lists_the_placeholder_member():
    source = SAMPLE.read_text(encoding="utf-8")
    commented = re.search(r"(?m)^  # relays:\n(?:^  # {2,}.*\n)+", source)
    assert commented is not None
    example = yaml.safe_load(re.sub(r"(?m)^  # ", "", commented[0]))
    assert example["relays"][0]["members"] == [OWNER]


def test_env_example_leaves_relay_key_blank():
    source = (SAMPLE.parent / ".env.example").read_text(encoding="utf-8")
    assert [line for line in source.splitlines() if line.startswith(f"{KEY_ENV}=")] == [
        f"{KEY_ENV}="
    ]


def test_env_example_explains_relay_key_placement():
    source = (SAMPLE.parent / ".env.example").read_text(encoding="utf-8")
    lines = source.splitlines()
    key_line = lines.index(f"{KEY_ENV}=")
    assert key_line > 0
    comment = lines[key_line - 1]
    assert comment.startswith("#")
    assert "placed by token-place" in comment
    assert "never on the vps" in comment


@pytest.mark.parametrize("name", TIMING_DEFAULTS)
@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_relay_timings_refuse_startup(name, value):
    raw = _raw_with_relays([_relay(**{name: value})])
    with pytest.raises(ConfigError, match=rf"{name}.*positive") as exc:
        Config.from_dict(raw, env={KEY_ENV: KEY_HEX})
    assert GROUP_ID not in str(exc.value)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("guard_max_envelopes", 20.5, id="fractional-count-below-ceiling"),
        pytest.param("guard_max_envelopes", 30.5, id="fractional-count-above-ceiling"),
        pytest.param("guard_max_envelopes", 31, id="too-many-parts"),
        pytest.param("guard_window_minutes", 9, id="short-window"),
    ],
)
def test_relay_guard_does_not_accept_a_weaker_limit(name, value):
    raw = _raw_with_relays([_relay(**{name: value})])
    with pytest.raises(ConfigError, match=name):
        Config.from_dict(raw, env={KEY_ENV: KEY_HEX})


@pytest.mark.parametrize("name", TIMING_DEFAULTS)
@pytest.mark.parametrize("literal", [".inf", ".nan", "true", "false"], ids=[
    "infinity", "nan", "true", "false",
])
def test_non_finite_and_boolean_relay_timings_refuse_startup(name, literal):
    raw = _raw_with_relays([_relay(**{name: yaml.safe_load(literal)})])
    with pytest.raises(ConfigError, match=name):
        Config.from_dict(raw, env={KEY_ENV: KEY_HEX})


def test_startup_pins_transport_loggers_to_warning_under_debug(monkeypatch, caplog):
    monkeypatch.setenv("HENK_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("HENK_CONFIG", str(SAMPLE))
    transport_loggers = ("websockets", "httpx", "httpcore")
    caplog.set_level(logging.DEBUG)
    for name in transport_loggers:
        caplog.set_level(logging.DEBUG, logger=name)

    async def no_runtime(config):
        pass

    monkeypatch.setattr(entrypoint, "_amain", no_runtime)
    entrypoint.main()

    assert logging.getLogger().getEffectiveLevel() == logging.DEBUG
    for name in transport_loggers:
        assert logging.getLogger(name).level == logging.WARNING, name


PLAIN_TOPIC_KEYS = ("events.events_topic", "events.handoffs_topic", "sessions.topic")
VALID_TOPIC_VALUES = ("henk-events", "Henk_Events-2", " henk-events ", "henk-events, henk-other")


def _plain_topic_error(key, topic):
    return (
        f"{key} ({topic}) is not a plain ntfy topic name — use letters, digits, "
        "- and _ only while signal.relays is set"
    )


@pytest.mark.parametrize("key", PLAIN_TOPIC_KEYS)
@pytest.mark.parametrize(
    ("value", "element"),
    [
        ("events/../pam-outbox", "events/../pam-outbox"),
        ("./pam-outbox", "./pam-outbox"),
        ("pam-outbox/", "pam-outbox/"),
        ("pam-outbox/json", "pam-outbox/json"),
        ("pam-outbox?x=1", "pam-outbox?x=1"),
        ("pam-outbox#x", "pam-outbox#x"),
        ("pam%2Doutbox", "pam%2Doutbox"),
        ("pam outbox", "pam outbox"),
        ("pám-outbox", "pám-outbox"),
        ("henk-events,,x", ""),
        ("henk-events,", ""),
        ("henk-events, events/../pam-outbox", "events/../pam-outbox"),
    ],
)
def test_relay_requires_plain_topic_elements(tmp_path, key, value, element):
    section, field = key.split(".")
    raw = _raw_with_relays([])
    raw[section] = {field: value}

    if section == "sessions" and ("/" in value or "," in value):
        with pytest.raises(ConfigError, match=r"sessions\.topic must be a SINGLE ntfy topic name"):
            _load_raw(tmp_path, raw, env={})
    else:
        config = _load_raw(tmp_path, raw, env={})
        assert getattr(getattr(config, section), field) == value

    raw["signal"]["relays"] = [_relay()]
    raw["endpoints"]["ntfy"]["base_url"] = "http://vps:2586"
    with pytest.raises(ConfigError) as caught:
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
    assert str(caught.value) == _plain_topic_error(key, element)


@pytest.mark.parametrize("key", PLAIN_TOPIC_KEYS)
@pytest.mark.parametrize("value", VALID_TOPIC_VALUES)
def test_relay_accepts_plain_topics_with_existing_consumer_rules(tmp_path, key, value):
    section, field = key.split(".")
    raw = _raw_with_relays([_relay()])
    raw[section] = {field: value}

    if section == "sessions" and "," in value:
        with pytest.raises(ConfigError, match=r"sessions\.topic must be a SINGLE ntfy topic name"):
            _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
    else:
        config = _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
        expected = value.strip() if section == "sessions" else value
        assert getattr(getattr(config, section), field) == expected


@pytest.mark.parametrize("value", ["", "   "])
def test_plain_topic_check_skips_blank_and_non_string_values(tmp_path, value):
    raw = _raw_with_relays([_relay()])
    raw["events"] = {"events_topic": value, "handoffs_topic": value}
    config = _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
    assert config.events.events_topic == config.events.handoffs_topic == value

    raw["sessions"] = {"topic": value}
    with pytest.raises(ConfigError, match=r"sessions\.topic must be a non-empty ntfy topic name"):
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})


@pytest.mark.parametrize(
    ("url", "values", "expected"),
    [
        ("http://invalid", ("events/../pam-outbox", "pam-outbox", "bad?"),
         RELAY_NTFY_ERROR),
        ("http://vps:2586", ("bad!, pam-outbox", "bad?", "bad#"),
         _plain_topic_error("events.events_topic", "bad!")),
        ("http://vps:2586", ("pam-outbox, bad!", "bad?", "bad#"),
         _relay_topic_error("events.events_topic", "pam-outbox")),
        ("http://vps:2586", ("henk-events", "bad?, bad!", "bad#"),
         _plain_topic_error("events.handoffs_topic", "bad?")),
    ],
)
def test_plain_topic_refusals_follow_origin_key_and_element_order(tmp_path, url, values, expected):
    raw = _raw_with_relays([_relay()])
    raw["endpoints"]["ntfy"]["base_url"] = url
    for key, value in zip(PLAIN_TOPIC_KEYS, values, strict=True):
        section, field = key.split(".")
        raw.setdefault(section, {})[field] = value

    with pytest.raises(ConfigError) as caught:
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
    assert str(caught.value) == expected


async def test_plain_topics_at_the_ntfy_request_boundary(tmp_path, monkeypatch):
    import httpx

    from henk.events.intake import NtfyEventStream

    paths = []

    def respond(request):
        paths.append(request.url.path)
        return httpx.Response(200, text='{"event":"open"}\n')

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )

    async def request(topic):
        stream = NtfyEventStream("http://vps:2586", topic)
        assert [frame async for frame in stream.subscribe(None)] == [{"event": "open"}]

    alias = "events/../pam-outbox"
    raw = _raw_with_relays([])
    raw["events"] = {"events_topic": alias}
    config = _load_raw(tmp_path, raw, env={})
    await request(config.events.events_topic)
    assert paths == ["/pam-outbox/json"]

    raw = _raw_with_relays([_relay()])
    for value in VALID_TOPIC_VALUES:
        raw["events"] = {"events_topic": value}
        config = _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
        await request(config.events.events_topic)
        assert paths[-1] == f"/{value}/json"
        for element in config.events.events_topic.split(","):
            topic = element.strip()
            await request(topic)
            assert paths[-1] == f"/{topic}/json"

    raw["events"] = {"events_topic": alias}
    with pytest.raises(ConfigError) as caught:
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
    assert str(caught.value) == _plain_topic_error("events.events_topic", alias)


EVENT_TOPIC_KEYS = ("events.events_topic", "events.handoffs_topic")
NON_STRING_TOPIC_VALUES = (
    ["henk-events", "events/../pam-outbox"],
    {"a": "pam-outbox"},
    42,
    True,
    None,
)


@pytest.mark.parametrize("key", EVENT_TOPIC_KEYS)
@pytest.mark.parametrize(
    "value", NON_STRING_TOPIC_VALUES, ids=["list", "mapping", "number", "boolean", "null"],
)
def test_relay_refuses_non_string_event_topics(tmp_path, key, value):
    section, field = key.split(".")
    raw = _raw_with_relays([])
    raw[section] = {field: value}
    config = _load_raw(tmp_path, raw, env={})
    assert getattr(config.events, field) == value

    raw["signal"]["relays"] = [_relay()]
    raw["endpoints"]["ntfy"]["base_url"] = "http://vps:2586"
    with pytest.raises(ConfigError) as caught:
        _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
    assert str(caught.value) == (
        f"{key} ({str(value)}) is not a plain ntfy topic name — use letters, digits, "
        "- and _ only while signal.relays is set"
    )


async def test_non_string_event_topic_aliases_at_the_ntfy_request_boundary(
    tmp_path, monkeypatch,
):
    import httpx

    from henk.events.intake import NtfyEventStream

    paths = []

    def respond(request):
        paths.append(request.url.path)
        return httpx.Response(200, text='{"event":"open"}\n')

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )

    for value, aliased in (
        (["henk-events", "events/../pam-outbox"], None),
        (["henk-events", "/../../pam-outbox/json?"], "/pam-outbox/json"),
    ):
        raw = _raw_with_relays([])
        raw["events"] = {"events_topic": value}
        config = _load_raw(tmp_path, raw, env={})
        stream = NtfyEventStream("http://vps:2586", config.events.events_topic)
        assert [frame async for frame in stream.subscribe(None)] == [{"event": "open"}]
        requested = paths[-1]
        # The old check skipped the whole value; its plain element is not what is requested.
        assert requested != "/henk-events/json"
        if aliased is None:
            assert re.fullmatch(r"/[A-Za-z0-9_-]+/json", requested) is None
        else:
            assert requested == aliased

        raw = _raw_with_relays([_relay()])
        raw["events"] = {"events_topic": value}
        with pytest.raises(ConfigError) as caught:
            _load_raw(tmp_path, raw, env={KEY_ENV: KEY_HEX})
        assert str(caught.value) == (
            f"events.events_topic ({str(value)}) is not a plain ntfy topic name — use "
            "letters, digits, - and _ only while signal.relays is set"
        )
    assert len(paths) == 2
