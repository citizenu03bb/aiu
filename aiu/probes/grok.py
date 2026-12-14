# SPDX-License-Identifier: GPL-3.0-or-later
"""Probe: Grok (Grok Build CLI / Desktop / The X Subscription quota).

Usage is a subscription quota shared across Grok, Grok Build CLI and Grok Build
Desktop. aiu asks the Grok Build CLI itself: `grok usage --json` runs no model
turn and prints the account's plan, used percentage, reset time and pay-as-you-go
state. grok keeps its own sign-in (~/.grok/auth.json) and talks to its backend;
aiu reads no Grok token and makes no network call for Grok.

grok is found and run by aiu.clis (`grok_cmd`, else GROK_LOCATIONS, never PATH),
in a throwaway empty working directory so its ephemeral background service skips
project-level MCP servers. Each run still starts that service (~3.5 s), so a
reading is cached: 15 minutes, 5 after a failure."""
from __future__ import annotations

import json
import math
import tempfile

from aiu.clis import cached, find_cli, run_cli
from aiu.i18n import tr
from aiu.probes.common import (Malformed, _humanize_reset, _iso_epoch, _malformed_note, _plan_name,
                               _with_plan)
from aiu.rows import Row


# Where the Grok Build CLI installers put `grok`, in order; `grok_cmd` overrides
# the list, PATH is never read.
GROK_LOCATIONS = ("~/.local/bin/grok", "~/.grok/bin/grok", "/usr/local/bin/grok",
                  "/usr/bin/grok", "/opt/homebrew/bin/grok", "/home/linuxbrew/.linuxbrew/bin/grok")
GROK_ARGS = ("usage", "--json")
GROK_TIMEOUT = 30       # seconds; measured ~3.7 s in an empty directory
CACHE_NAME = "grok"
TTL_READING = 15 * 60   # at most 96 runs a day, whatever the extension's interval
TTL_FAILED = 5 * 60

PERIODS = {
    "weekly": ("Weekly Limit", 7 * 86400),
    "monthly": ("Monthly Limit", 30 * 86400),
    None: ("Usage Limit", None),
}
KEEP_KEYS = ("status", "plan", "period", "usedPercent", "resetsAt", "payAsYouGo", "partialFailure")
STATUS_ERRORS = ("managedByTeam", "apiKey", "modelEndpoint", "selfMetered", "noBillingData")
NOTE_MAX = 120


def _error(note: str) -> list[Row]:
    return [Row("grok", "—", "error", note=note)]


def _finite_number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _clean_note(v) -> str:
    if not isinstance(v, str):
        return ""
    cleaned = "".join(c for c in v if c >= " " or c in "\t\n\r")
    cleaned = " ".join(cleaned.split())
    return cleaned[:NOTE_MAX]


def _pay_as_you_go_row(pay) -> Row | None:
    """Extra Usage row when pay-as-you-go is active; None when disabled or absent."""
    if pay is None:
        return None
    if not isinstance(pay, dict):
        raise Malformed("`payAsYouGo` is not an object")
    mode = pay.get("mode")
    if mode in (None, "disabled", "unknownUsageLimit"):
        return None
    if mode == "limited":
        used_cents = _finite_number(pay.get("usedCents"))
        limit_cents = _finite_number(pay.get("limitCents"))
        if used_cents is None or limit_cents is None or used_cents < 0 or limit_cents <= 0:
            raise Malformed("`payAsYouGo` amounts are invalid")
        return Row("grok", "Extra Usage", "quota",
                   used=used_cents / limit_cents, limit=1.0, unit="%",
                   note=f"{used_cents / 100:.2f}/{limit_cents / 100:.2f} USD")
    if mode in ("unlimited", "noPersonalLimit"):
        used_cents = _finite_number(pay.get("usedCents"))
        if used_cents is not None and used_cents > 0:
            return Row("grok", "Extra Usage", "spend",
                       used=round(used_cents / 100.0, 2), unit="USD")
        return None
    return None


def _parse_report(report: dict) -> list[Row]:
    status = report.get("status")
    if not isinstance(status, str):
        raise Malformed("no `status`")
    match status:
        case "managedByTeam":
            return _error(tr("Grok usage is managed by your team"))
        case "apiKey":
            return _error(tr("Grok is using an API key (no plan quota)"))
        case "modelEndpoint":
            return _error(tr("Grok is using a custom model endpoint (no plan quota)"))
        case "selfMetered":
            return _error(tr("Grok deployment meters its own usage"))
        case "noBillingData":
            return _error(tr("Grok returned no billing data"))
        case "ok":
            pass
        case _:
            raise Malformed("unknown `status`")

    pct = _finite_number(report.get("usedPercent"))
    if pct is None:
        raise Malformed("no `usedPercent`")
    if not 0.0 <= pct <= 1000.0:
        raise Malformed("`usedPercent` is out of range")

    period = report.get("period")
    if period not in PERIODS:
        raise Malformed("unknown `period`")
    metric, window_secs = PERIODS[period]

    reset = report.get("resetsAt")
    if reset is not None and not isinstance(reset, str):
        raise Malformed("`resetsAt` is not a string")
    epoch = _iso_epoch(reset) if isinstance(reset, str) and len(reset) <= 64 else None
    reset_h = _humanize_reset(reset) if epoch is not None else None

    note = _clean_note(report.get("partialFailure"))
    rows = [Row("grok", metric, "quota",
                used=pct / 100.0, limit=1.0, unit="%",
                reset=reset_h, note=note,
                reset_epoch=epoch, window_secs=window_secs)]
    extra = _pay_as_you_go_row(report.get("payAsYouGo"))
    if extra is not None:
        rows.append(extra)
    return _with_plan(rows, _plan_name(report.get("plan")))


def _run_usage(exe: str) -> tuple[dict, float]:
    """One `grok usage --json`: (what the cache keeps, its time-to-live). Only
    the report fields aiu reads are kept; rows are rebuilt on every probe so
    reset times stay relative to now."""
    try:
        with tempfile.TemporaryDirectory(prefix="aiu-grok-") as cwd:
            done = run_cli([exe, *GROK_ARGS], timeout=GROK_TIMEOUT, cwd=cwd)
    except OSError:
        return {"error": "start"}, TTL_FAILED
    if done is None:
        return {"error": "start"}, TTL_FAILED
    code, out = done
    if code < 0:
        return {"error": "timeout"}, TTL_FAILED
    if code != 0:
        return {"error": "exit", "code": code}, TTL_FAILED
    try:
        reply = json.loads(out)
    except ValueError:
        return {"error": "json"}, TTL_FAILED
    if not isinstance(reply, dict):
        return {"error": "json"}, TTL_FAILED
    report = {k: reply[k] for k in KEEP_KEYS if k in reply}
    try:
        rows = _parse_report(report)
    except Malformed as e:
        return {"error": "malformed", "detail": str(e)}, TTL_FAILED
    ttl = TTL_READING if any(r.kind != "error" for r in rows) else TTL_FAILED
    return {"report": report}, ttl


def _rows(reading) -> list[Row]:
    if not isinstance(reading, dict):
        return _error(_malformed_note(Malformed("unreadable cached reading")))
    if "report" in reading and isinstance(reading["report"], dict):
        try:
            return _parse_report(reading["report"])
        except Exception as e:
            return _error(_malformed_note(e))
    match reading.get("error"):
        case "timeout":
            return _error(tr("grok usage timed out"))
        case "exit" if type(code := reading.get("code")) is int:
            return _error(tr("grok usage exited with code {code} (is grok signed in?)", code=code))
        case "start":
            return _error(tr("grok could not be started"))
        case "json":
            return _error(_malformed_note(Malformed("not JSON")))
        case "malformed" if isinstance(detail := reading.get("detail"), str):
            return _error(_malformed_note(Malformed(detail)))
    return _error(_malformed_note(Malformed("unreadable cached reading")))


def probe_grok(cfg: dict) -> list[Row]:
    exe = find_cli("grok_cmd", cfg, GROK_LOCATIONS)
    if not exe:
        if cfg.get("grok_cmd"):  # find_cli said why on stderr
            return _error("grok_cmd not run (see the warning on stderr)")
        return _error(tr("install the Grok Build CLI (grok) to read the Grok quota"))
    return _rows(cached(CACHE_NAME, lambda: _run_usage(exe)))


# The Probe protocol (aiu.probes): what collect() and `aiu config` read.
NAME = "grok"
OPTIONS = {"enabled": ("bool", False), "grok_cmd": ("string", None)}
probe = probe_grok
