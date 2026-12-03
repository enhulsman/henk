"""pam-group-relay task 3.1, the replay entry point.

``python -m henk.replay`` loads ``Config`` from its own environment and starts the
SDK's CLI subprocess without going through ``build_runtime``. On rp5 the relay key
sits in the same ``.env`` as everything else, so ``main`` removes
``PAM_RELAY_HMAC_KEY`` from ``os.environ`` once the configuration is read, the way
it removes the calendar key (``tests/test_replay_calendar.py``): unconditionally,
relay configured or not, and before any command runs.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

from henk.config import PAM_RELAY_HMAC_KEY_ENV, Config
from henk.replay import __main__ as cli
from tests.replay_fakes import T, forbidden_session_maker, sample_raw

GROUP_ID = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
KEY_HEX = bytes(range(32)).hex()  # throwaway test key, never deployed


def _relay_raw(tmp_path: Path) -> dict:
    raw = sample_raw(tmp_path)
    raw["signal"]["relays"] = [{"name": "pam", "group_id": GROUP_ID}]
    return raw


def _config(tmp_path: Path, *, relay: bool) -> Config:
    raw = _relay_raw(tmp_path) if relay else sample_raw(tmp_path)
    config = Config.from_dict(raw, env={PAM_RELAY_HMAC_KEY_ENV: KEY_HEX})
    Path(config.audit.path).write_text('{"record_type":"session"}\n')
    return config


def _main(argv, *, load_config):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, load_config=load_config, create_session=forbidden_session_maker,
                    clock=lambda: float(T + 3600), stdout=out, stderr=err,
                    environ={"CLAUDE_CONFIG_DIR": "/tmp/henk-replay"})
    return code, out.getvalue(), err.getvalue()


def test_every_command_removes_the_relay_key_once_the_config_is_read(tmp_path, monkeypatch):
    monkeypatch.setenv(PAM_RELAY_HMAC_KEY_ENV, KEY_HEX)
    config = _config(tmp_path, relay=True)
    code, _, err = _main(["list"], load_config=lambda: config)
    assert code == 0, err
    assert PAM_RELAY_HMAC_KEY_ENV not in os.environ


def test_the_relay_key_is_removed_with_the_relay_off_too(tmp_path, monkeypatch):
    # Rollback keeps the `.env` line while the config entry is gone.
    monkeypatch.setenv(PAM_RELAY_HMAC_KEY_ENV, KEY_HEX)
    config = _config(tmp_path, relay=False)
    code, _, err = _main(["list"], load_config=lambda: config)
    assert code == 0, err
    assert PAM_RELAY_HMAC_KEY_ENV not in os.environ


def test_the_relay_key_is_still_there_when_the_config_is_read(tmp_path, monkeypatch):
    # The real loader decodes the key from os.environ, so it must be removed after
    # the read, never before.
    monkeypatch.setenv(PAM_RELAY_HMAC_KEY_ENV, KEY_HEX)
    Path(_config(tmp_path, relay=True).audit.path)  # writes the audit file
    present: list[bool] = []
    loaded: list[Config] = []

    def load_config() -> Config:
        present.append(PAM_RELAY_HMAC_KEY_ENV in os.environ)
        loaded.append(Config.from_dict(_relay_raw(tmp_path), env=os.environ))
        return loaded[-1]

    code, _, err = _main(["list"], load_config=load_config)
    assert code == 0, err
    assert present == [True]
    assert PAM_RELAY_HMAC_KEY_ENV not in os.environ
    assert loaded[0].secrets.pam_relay_hmac_key == bytes(range(32))


def test_a_refused_command_removes_the_relay_key_too(tmp_path, monkeypatch):
    monkeypatch.setenv(PAM_RELAY_HMAC_KEY_ENV, KEY_HEX)
    config = _config(tmp_path, relay=True)
    Path(config.audit.path).unlink()
    code, _, err = _main(["list"], load_config=lambda: config)
    assert code == cli.REFUSED, err
    assert PAM_RELAY_HMAC_KEY_ENV not in os.environ


def test_run_handler_starts_with_relay_key_removed(tmp_path, monkeypatch):
    monkeypatch.setenv(PAM_RELAY_HMAC_KEY_ENV, KEY_HEX)
    config = _config(tmp_path, relay=True)

    def resolve_source(loaded_config, source_id):
        assert loaded_config is config
        assert source_id == "local-recording"
        assert PAM_RELAY_HMAC_KEY_ENV not in os.environ
        raise cli.ReplayRefused("Stopped before creating a replay session")

    monkeypatch.setattr(cli, "resolve_source", resolve_source)
    code, _, err = _main(
        ["run", "local-recording", "--model", "claude-sonnet-4-6", "--effort", "high"],
        load_config=lambda: config,
    )
    assert code == cli.REFUSED
    assert "Stopped before creating a replay session" in err
