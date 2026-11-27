"""Pam relay configuration, runtime key removal and transport logging."""

from __future__ import annotations

import logging
import os
import re

import pytest
import yaml

from henk import __main__ as entrypoint
from henk.config import Config, ConfigError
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
    return raw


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
    entry = _relay(members=[OTHER_MEMBER, OWNER], **supplied)
    config = Config.from_dict(_raw_with_relays([entry]), env={KEY_ENV: KEY_HEX})
    (relay,) = config.signal.relays
    assert relay.members == (OTHER_MEMBER, OWNER)
    for name, value in supplied.items():
        assert getattr(relay, name) == value, name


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


def test_sample_config_leaves_the_relay_off_and_ships_only_the_placeholder_group():
    source = SAMPLE.read_text()
    assert yaml.safe_load(source)["signal"]["relays"] == []
    group_ids = re.findall(r"(?m)^[ \t]*(?:#[ \t]*)?group_id:[ \t]*(.*)$", source)
    assert [yaml.safe_load(group_id) for group_id in group_ids] == [GROUP_ID]


@pytest.mark.parametrize("name", TIMING_DEFAULTS)
@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_relay_timings_refuse_startup(name, value):
    raw = _raw_with_relays([_relay(**{name: value})])
    with pytest.raises(ConfigError, match=rf"{name}.*positive") as exc:
        Config.from_dict(raw, env={KEY_ENV: KEY_HEX})
    assert GROUP_ID not in str(exc.value)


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
