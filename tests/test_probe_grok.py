# SPDX-License-Identifier: GPL-3.0-or-later
"""Grok probe — no network: a fake `grok` in tmp/bin replays the real reply of
`grok usage --json`, captured on 2026-12-14."""
import copy
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiu import clis, config  # noqa: E402
from aiu.probes import common, grok  # noqa: E402

REPLY = json.loads(r"""
{
  "status": "ok",
  "plan": "Free",
  "period": null,
  "usedPercent": 0.0,
  "resetsAt": "2027-01-14T07:16:18Z",
  "payAsYouGo": {
    "mode": "disabled"
  },
  "partialFailure": null
}
""")
NOW = 1797232800.0  # 2026-12-14 07:20:00 UTC, when the reply was captured

INSTALL = "install the Grok Build CLI (grok) to read the Grok quota"


@pytest.fixture
def clock(monkeypatch):
    """time.time() is NOW until a test moves it; datetime.now() too, through it."""
    now = [NOW]
    monkeypatch.setattr(time, "time", lambda: now[0])

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now[0], tz)

    monkeypatch.setattr(common, "datetime", Frozen)
    return now


@pytest.fixture
def fake_grok(tmp_path):
    """A fake grok at tmp/bin/grok (the only place the probe looks, see conftest)."""
    return FakeGrok(tmp_path)


class FakeGrok:
    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.path = tmp_path / "bin" / "grok"
        self.log = tmp_path / "grok-runs"
        self.cwd_log = tmp_path / "grok-cwd"
        self.reply(REPLY)

    def reply(self, out, code=0):
        body = self.dir / "grok-out"
        body.write_text(out if isinstance(out, str) else json.dumps(out))
        self.path.write_text(
            f"#!/bin/sh\n"
            f"echo \"$*\" >> {self.log}\n"
            f"/bin/pwd > {self.cwd_log}\n"
            f"/bin/cat {body}\n"
            f"exit {code}\n"
        )
        self.path.chmod(0o755)
        return self

    def runs(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


def epoch(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


# ---------------------------------------------------------------------------
# Normal readings (Free, paid weekly/monthly, payAsYouGo, partialFailure)
# ---------------------------------------------------------------------------
def test_real_free_reply(fake_grok, clock):
    [row] = grok.probe_grok({})
    assert row.provider == "grok"
    assert row.metric == "Usage Limit"
    assert row.kind == "quota"
    assert row.used == 0.0 and row.limit == 1.0 and row.unit == "%"
    assert row.plan == "Free"
    assert row.note == ""
    assert row.window_secs is None
    assert row.reset_epoch == epoch("2027-01-14T07:16:18Z")
    assert row.reset == "in 30d 23h"
    assert fake_grok.runs() == ["usage --json"]


@pytest.mark.parametrize("period, metric, window_secs", [
    ("weekly", "Weekly Limit", 7 * 86400),
    ("monthly", "Monthly Limit", 30 * 86400),
    (None, "Usage Limit", None),
])
def test_periods_and_used_percent_scaling(fake_grok, clock, period, metric, window_secs):
    fake_grok.reply({
        "status": "ok",
        "plan": "Super",
        "period": period,
        "usedPercent": 42.5,
        "resetsAt": "2026-12-21T07:20:00Z",
        "payAsYouGo": {"mode": "disabled"},
        "partialFailure": None,
    })
    [row] = grok.probe_grok({})
    assert (row.metric, row.kind, row.used, row.limit, row.unit, row.plan, row.window_secs) == (
        metric, "quota", pytest.approx(0.425), 1.0, "%", "Super", window_secs
    )
    assert row.reset == "in 7d 0h"


def test_pay_as_you_go_limited_adds_extra_usage_row(fake_grok, clock):
    fake_grok.reply({
        **REPLY,
        "plan": "Premium",
        "period": "weekly",
        "usedPercent": 80.0,
        "payAsYouGo": {"mode": "limited", "usedCents": 1250, "limitCents": 5000},
    })
    rows = grok.probe_grok({})
    assert [r.metric for r in rows] == ["Weekly Limit", "Extra Usage"]
    extra = rows[1]
    assert extra.kind == "quota"
    assert extra.used == pytest.approx(0.25)
    assert extra.limit == 1.0 and extra.unit == "%"
    assert extra.note == "12.50/50.00 USD"
    assert extra.plan == "Premium"


@pytest.mark.parametrize("mode", ["unlimited", "noPersonalLimit"])
def test_pay_as_you_go_unbounded_spend_row(fake_grok, clock, mode):
    fake_grok.reply({
        **REPLY,
        "plan": "Ultra",
        "period": "weekly",
        "usedPercent": 100.0,
        "payAsYouGo": {"mode": mode, "usedCents": 345},
    })
    rows = grok.probe_grok({})
    assert [r.metric for r in rows] == ["Weekly Limit", "Extra Usage"]
    assert (rows[1].kind, rows[1].used, rows[1].limit, rows[1].unit, rows[1].plan) == (
        "spend", 3.45, None, "USD", "Ultra"
    )


@pytest.mark.parametrize("pay", [
    {"mode": "unlimited", "usedCents": 0},
    {"mode": "noPersonalLimit"},
    {"mode": "unknownUsageLimit"},
    None,
])
def test_pay_as_you_go_idle_modes_emit_no_extra_row(fake_grok, clock, pay):
    fake_grok.reply({**REPLY, "payAsYouGo": pay})
    rows = grok.probe_grok({})
    assert [r.metric for r in rows] == ["Usage Limit"]


def test_partial_failure_is_sanitized_into_note(fake_grok, clock):
    fake_grok.reply({**REPLY, "partialFailure": "hard limit\x00\n unavailable  for now"})
    [row] = grok.probe_grok({})
    assert row.kind == "quota"
    assert row.note == "hard limit unavailable for now"


# ---------------------------------------------------------------------------
# Environment, working directory, caching
# ---------------------------------------------------------------------------
def test_runs_in_empty_tempdir_with_clean_env_and_no_network(fake_grok, http, monkeypatch, tmp_path):
    monkeypatch.setenv("XAI_API_KEY", "should-not-pass")
    env_file = tmp_path / "env"
    fake_grok.path.write_text(
        f"#!/bin/sh\n/usr/bin/env > {env_file}\n/bin/pwd > {fake_grok.cwd_log}\n"
        f"/bin/cat {fake_grok.dir / 'grok-out'}\n"
    )
    fake_grok.path.chmod(0o755)
    rows = grok.probe_grok({})
    assert len(rows) == 1 and rows[0].kind == "quota"
    assert "XAI_API_KEY" not in env_file.read_text()
    cwd = Path(fake_grok.cwd_log.read_text().strip())
    assert cwd != Path.cwd() and cwd.name.startswith("aiu-grok-")
    assert not cwd.exists()  # cleaned up after the run
    assert http.calls == []


def test_second_probe_within_15_minutes_uses_cache_and_updates_reset(fake_grok, clock):
    first = grok.probe_grok({})
    clock[0] += 14 * 60
    fake_grok.reply("never read", code=1)
    second = grok.probe_grok({})
    assert len(fake_grok.runs()) == 1
    assert second[0].used == first[0].used
    assert second[0].reset_epoch == first[0].reset_epoch
    # 14 minutes closer to reset (30d 23h 56m -> 30d 23h 42m, still 30d 23h; advance 2h to verify)
    clock[0] += 2 * 60  # past 15m TTL -> reruns and sees failure
    [row] = grok.probe_grok({})
    assert len(fake_grok.runs()) == 2 and row.kind == "error"


def test_cache_recomputes_relative_reset(fake_grok, clock):
    fake_grok.reply({**REPLY, "resetsAt": "2026-12-14T09:20:00Z"})
    [first] = grok.probe_grok({})
    assert first.reset == "in 2h 0m"
    clock[0] += 10 * 60
    [second] = grok.probe_grok({})
    assert second.reset == "in 1h 50m"
    assert len(fake_grok.runs()) == 1


def test_cache_file_is_private_and_drops_unknown_fields(fake_grok, home):
    fake_grok.reply({**REPLY, "email": "secret@example.com", "userId": "grok|user_123"})
    grok.probe_grok({})
    path = home / ".local" / "state" / "aiu" / "readings" / "grok.json"
    assert path.stat().st_mode & 0o777 == 0o600
    raw = path.read_text()
    assert "secret@example.com" not in raw and "user_123" not in raw
    assert json.loads(raw)["ttl"] == 15 * 60


def test_failed_reading_is_cached_for_5_minutes(fake_grok, clock):
    fake_grok.reply("", code=1)
    [first] = grok.probe_grok({})
    assert first.kind == "error" and "exited with code 1" in first.note
    fake_grok.reply(REPLY, code=0)
    clock[0] += 4 * 60
    [cached_err] = grok.probe_grok({})
    assert cached_err.kind == "error" and len(fake_grok.runs()) == 1
    clock[0] += 2 * 60
    [ok] = grok.probe_grok({})
    assert ok.kind == "quota" and len(fake_grok.runs()) == 2


# ---------------------------------------------------------------------------
# Non-ok statuses and malformed replies
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status, expected_en, expected_fr", [
    ("managedByTeam", "Grok usage is managed by your team", "l'usage Grok est géré par ton équipe"),
    ("apiKey", "Grok is using an API key (no plan quota)",
     "Grok utilise une clé API (pas de quota de forfait)"),
    ("modelEndpoint", "Grok is using a custom model endpoint (no plan quota)",
     "Grok utilise un point d'accès de modèle personnalisé (pas de quota de forfait)"),
    ("selfMetered", "Grok deployment meters its own usage", "ce déploiement Grok mesure son propre usage"),
    ("noBillingData", "Grok returned no billing data", "Grok n'a renvoyé aucune donnée de facturation"),
])
def test_non_ok_statuses(fake_grok, monkeypatch, status, expected_en, expected_fr):
    fake_grok.reply({"status": status})
    [row] = grok.probe_grok({})
    assert row.kind == "error" and row.note == expected_en
    monkeypatch.setenv("AIU_LANG", "fr")
    [row_fr] = grok.probe_grok({})
    assert row_fr.kind == "error" and row_fr.note == expected_fr


@pytest.mark.parametrize("payload", [
    "not json at all",
    [],
    {},
    {"status": "mystery"},
    {"status": "ok"},
    {"status": "ok", "usedPercent": True},
    {"status": "ok", "usedPercent": -1},
    {"status": "ok", "usedPercent": 1001},
    {"status": "ok", "usedPercent": 10, "period": "hourly"},
    {"status": "ok", "usedPercent": 10, "resetsAt": 12345},
    {"status": "ok", "usedPercent": 10, "payAsYouGo": "bad"},
    {"status": "ok", "usedPercent": 10, "payAsYouGo": {"mode": "limited", "usedCents": 10, "limitCents": 0}},
], ids=["not-json", "list", "no-status", "unknown-status", "no-pct", "bool-pct",
        "neg-pct", "huge-pct", "bad-period", "bad-reset", "bad-payg", "zero-limit"])
def test_malformed_replies(fake_grok, payload):
    fake_grok.reply(payload)
    [row] = grok.probe_grok({})
    assert row.kind == "error" and row.note.startswith("malformed response:")


# ---------------------------------------------------------------------------
# Missing, custom, untrusted, or failing grok binary
# ---------------------------------------------------------------------------
def test_no_grok(http):
    [row] = grok.probe_grok({})
    assert (row.kind, row.metric, row.note) == ("error", "—", INSTALL)
    assert http.calls == []


def test_no_grok_in_french(monkeypatch):
    monkeypatch.setenv("AIU_LANG", "fr")
    [row] = grok.probe_grok({})
    assert row.note == "installe la CLI Grok Build (grok) pour lire le quota Grok"


def test_custom_grok_cmd(tmp_path):
    custom = tmp_path / "my-grok"
    custom.write_text(f"#!/bin/sh\n/bin/cat <<'EOF'\n{json.dumps(REPLY)}\nEOF\n")
    custom.chmod(0o755)
    [row] = grok.probe_grok({"grok_cmd": str(custom)})
    assert row.kind == "quota" and row.plan == "Free"


def test_untrusted_grok_cmd_is_refused(tmp_path, capsys):
    bad = tmp_path / "bad-grok"
    bad.write_text("#!/bin/sh\necho oops\n")
    bad.chmod(0o777)
    [row] = grok.probe_grok({"grok_cmd": str(bad)})
    assert row.kind == "error" and row.note == "grok_cmd not run (see the warning on stderr)"
    assert "writable by other users" in capsys.readouterr().err


def test_timeout(fake_grok, monkeypatch):
    monkeypatch.setattr(grok, "GROK_TIMEOUT", 0.2)
    fake_grok.path.write_text("#!/bin/sh\n/bin/sleep 10\n")
    fake_grok.path.chmod(0o755)
    [row] = grok.probe_grok({})
    assert row.kind == "error" and row.note == "grok usage timed out"
    monkeypatch.setenv("AIU_LANG", "fr")
    [row_fr] = grok.probe_grok({})
    assert row_fr.note == "grok usage n'a pas répondu à temps"


def test_corrupted_cache_file_returns_error(fake_grok, home):
    grok.probe_grok({})
    path = home / ".local" / "state" / "aiu" / "readings" / "grok.json"
    path.write_text(json.dumps({"written_at": time.time(), "ttl": 900, "value": "oops"}))
    [row] = grok.probe_grok({})
    assert row.kind == "error" and "malformed response" in row.note


def test_config_template_includes_grok(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg = config.load_config(cfg_path)
    assert "grok" in cfg and cfg["grok"]["enabled"] is False
