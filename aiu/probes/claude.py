# SPDX-License-Identifier: GPL-3.0-or-later
"""Probe: Claude Max. Read from what Claude Code itself reports, written by the
aiu-claude-usage plugin (claude-code-plugin/) to a file in aiu's state
directory. Reading Claude Code's own OAuth token and calling the usage
endpoint with it is an opt-in (claude.read_token): Anthropic's terms say
developers may not collect, store, or intermediate Claude.ai credentials.

The plan ("pro", "max") is not in the plugin's reading: `claude auth status`
says it, and aiu keeps that one field (the email and organization it also
prints are dropped unread), at most every CLAUDE_PLAN_TTL seconds."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import httpx

from aiu.clis import cached, find_cli, run_cli
from aiu.probes.common import (Malformed, _humanize_reset, _humanize_reset_unix, _iso_epoch,
                               _json_object, _malformed_note, _network_note, _plan_name, _with_plan)
from aiu.rows import Row
from aiu.util import state_dir


ANTHROPIC_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_QUOTA_LABELS = {
    "five_hour": "5-Hour Limit",
    "seven_day": "Weekly (all models)",
    "seven_day_sonnet": "Weekly Sonnet",
    "seven_day_opus": "Weekly Opus",
    "seven_day_overage_included": "Weekly Fable",
    "seven_day_oauth_apps": "Weekly OAuth Apps",
    "seven_day_cowork": "Weekly Cowork",
    "monthly_limit": "Monthly Limit",
    "extra_usage": "Extra Usage",
}
# Windows on one model or product inside the plan's own: full, they stop only that one.
CLAUDE_SUBLIMITS = {"seven_day_sonnet", "seven_day_opus", "seven_day_overage_included",
                    "seven_day_oauth_apps", "seven_day_cowork"}
CLAUDE_WINDOW = {  # window length in seconds, for advise/alert
    "five_hour": 5 * 3600,
    "seven_day": 7 * 86400,
    "seven_day_sonnet": 7 * 86400,
    "seven_day_opus": 7 * 86400,
    "seven_day_overage_included": 7 * 86400,
    "seven_day_oauth_apps": 7 * 86400,
    "seven_day_cowork": 7 * 86400,
    "monthly_limit": 30 * 86400,
    "extra_usage": 30 * 86400,
}


def _read_claude_token() -> tuple[str | None, int | None]:
    """Return (access_token, expires_at_ms) from the local Claude Code creds."""
    p = Path(os.path.expanduser("~/.claude/.credentials.json"))
    if not p.is_file():
        return None, None
    try:
        d = json.loads(p.read_text())
        oauth = d.get("claudeAiOauth", {})
        return oauth.get("accessToken"), oauth.get("expiresAt")
    except Exception:
        return None, None


def _claude_login_ended() -> bool:
    """True when Claude Code signed itself out: it blanks the tokens and
    records why in `loginEnded` (e.g. "time_limit"). Starting `claude` does
    not sign back in then; `claude auth login` does."""
    p = Path(os.path.expanduser("~/.claude/.credentials.json"))
    try:
        oauth = json.loads(p.read_text()).get("claudeAiOauth") or {}
        return bool(oauth.get("loginEnded")) and not oauth.get("accessToken")
    except Exception:
        return False


# Where the installers put `claude`, in order: native installer, the old
# local npm install, then system-wide ones. `claude_cmd` overrides the list.
CLAUDE_LOCATIONS = ("~/.local/bin/claude", "~/.claude/local/claude",
                    "/usr/local/bin/claude", "/usr/bin/claude", "/opt/homebrew/bin/claude")
CLAUDE_REFRESH_BACKOFF = 3600  # seconds without retrying after a failed refresh


def _refresh_claude_token(cfg: dict | None = None) -> bool:
    """Have the CLI refresh ~/.claude/.credentials.json. Any `claude` start does
    it, `auth status` without spending a request; the desktop app keeps its own
    token and never rewrites the file, so it goes stale 8h after the last CLI run.
    Clean environment: a host Claude session's variables (ANTHROPIC_BASE_URL,
    host-managed auth) must not steer the child.

    Which binary runs, and how, is aiu.clis: `claude_cmd` from the [claude]
    config, or else the first of CLAUDE_LOCATIONS, never PATH. A failed run
    is not retried for CLAUDE_REFRESH_BACKOFF seconds. It can race an interactive `claude` over the same refresh token; the
    backoff keeps that to one attempt per stale period."""
    marker = Path(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) \
        / "aiu" / "claude-refresh-failed"
    try:
        if time.time() - marker.stat().st_mtime < CLAUDE_REFRESH_BACKOFF:
            return False
    except OSError:
        pass
    exe = find_cli("claude_cmd", cfg, CLAUDE_LOCATIONS)
    if not exe:
        return False
    done = run_cli([exe, "auth", "status"], timeout=60)
    ok = done is not None and done[0] == 0
    try:
        if ok:
            marker.unlink(missing_ok=True)
        else:
            marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker.touch(mode=0o600)
            os.utime(marker, (time.time(),) * 2)
    except OSError:
        pass
    return ok


# The plugin's file: docs/json-schema.md, "claude-usage.json".
CLAUDE_USAGE_FILE = "claude-usage.json"
CLAUDE_USAGE_MAX_BYTES = 64 * 1024  # a bigger file is not the plugin's
CLAUDE_USAGE_MAX_WINDOWS = 32
# Claude Code writes after a turn that moved a window by a whole point, so a
# reading only ages while Claude Code is idle; usage from claude.ai or another
# machine meanwhile is not in it. Older than this, a row says how old it is,
# and the reading is used only while one of its windows has yet to reset.
CLAUDE_USAGE_STALE = 3600
CLAUDE_PLUGIN_INSTALL = "/plugin install aiu-claude-usage --marketplace citizenu03bb/aiu"


def _iso_time(v) -> float | None:
    return _iso_epoch(v) if isinstance(v, str) and len(v) <= 64 else None


def _read_claude_usage() -> dict | None:
    """The plugin's last reading, {"written_at": epoch, "windows": [(kind,
    percent, reset epoch or None)]} for the windows aiu has a label for, or None
    when the file is missing, too big, not JSON, not schema 1 from claude-code
    in every field, or holds no such window."""
    path = state_dir() / CLAUDE_USAGE_FILE
    try:
        if not path.is_file():  # nor a FIFO left there to hang the probe
            return None
        with open(path, "rb") as f:
            raw = f.read(CLAUDE_USAGE_MAX_BYTES + 1)
        if len(raw) > CLAUDE_USAGE_MAX_BYTES:
            return None
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("source") != "claude-code":
        return None
    written = _iso_time(data.get("written_at"))
    limits = data.get("rate_limits")
    if written is None or written > time.time() + 300 or not isinstance(limits, list) \
            or len(limits) > CLAUDE_USAGE_MAX_WINDOWS:
        return None
    windows = []
    for w in limits:
        if not isinstance(w, dict):
            return None
        kind, pct, reset = w.get("kind"), w.get("percent_used"), w.get("resets_at")
        if not isinstance(kind, str) or not 0 < len(kind) <= 100:
            return None
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not 0 <= pct <= 1000:
            return None
        if reset is not None and _iso_time(reset) is None:
            return None
        if kind in CLAUDE_QUOTA_LABELS:  # not, e.g., a gateway's spend_limit
            windows.append((kind, float(pct), _iso_time(reset) if reset is not None else None))
    return {"written_at": written, "windows": windows} if windows else None


def _ago(secs: float) -> str:
    m = int(secs) // 60
    d, h = divmod(m // 60, 24)
    return f"{d}d {h}h" if d else f"{h}h {m % 60}m" if h else f"{m}m"


def _claude_usage_rows(reading: dict) -> list[Row] | None:
    """Rows from the plugin's reading, or None when it is too old to use: past
    CLAUDE_USAGE_STALE with every window reset since. A window that reset since
    the reading is at 0 % with its next reset unknown."""
    now = time.time()
    age = max(0.0, now - reading["written_at"])
    stale = age > CLAUDE_USAGE_STALE
    note = f"Claude Code reading from {_ago(age)} ago" if stale else ""
    rows, ahead = [], False
    for kind, pct, reset in reading["windows"]:
        window = CLAUDE_WINDOW.get(kind)
        passed = reset <= now if reset is not None else bool(window and age >= window)
        ahead |= reset is not None and not passed
        rows.append(Row("claude", CLAUDE_QUOTA_LABELS[kind], "quota",
                        used=0.0 if passed else pct / 100.0, limit=1.0, unit="%",
                        reset=None if passed else _humanize_reset_unix(reset),
                        note=note, reset_epoch=None if passed else reset, window_secs=window,
                        sublimit=kind in CLAUDE_SUBLIMITS))
    return None if stale and not ahead else rows


CLAUDE_PLAN_CACHE = "claude-plan"
CLAUDE_PLAN_TTL = 6 * 3600        # a plan changes rarely; each run may refresh the sign-in
CLAUDE_PLAN_TTL_FAILED = 3600
CLAUDE_PLAN_TIMEOUT = 30          # seconds; it takes about 0.2


def _ask_claude_plan(exe: str) -> tuple[str, float]:
    """`claude auth status --json`'s subscriptionType, or "" (signed out, an
    API key, an unreadable answer), with its time-to-live for the cache."""
    done = run_cli([exe, "auth", "status", "--json"], timeout=CLAUDE_PLAN_TIMEOUT)
    try:
        status = json.loads(done[1]) if done and done[0] == 0 else None
    except ValueError:
        status = None
    plan = ""
    if isinstance(status, dict) and status.get("loggedIn") is True:
        plan = _plan_name(status.get("subscriptionType"))
    return plan, CLAUDE_PLAN_TTL if plan else CLAUDE_PLAN_TTL_FAILED


def _claude_plan(cfg: dict) -> str:
    exe = find_cli("claude_cmd", cfg, CLAUDE_LOCATIONS)
    return _plan_name(cached(CLAUDE_PLAN_CACHE, lambda: _ask_claude_plan(exe))) if exe else ""


def probe_claude(cfg: dict) -> list[Row]:
    """The rows, with the plan when there is a reading to show it on."""
    rows = _claude_rows(cfg)
    if any(r.kind != "error" for r in rows):
        _with_plan(rows, _claude_plan(cfg))
    return rows


def _claude_rows(cfg: dict) -> list[Row]:
    """The plugin's reading first; the token read only with claude.read_token,
    and then only for what the reading lacks (credits, resets, other windows)."""
    reading = _read_claude_usage()
    rows = _claude_usage_rows(reading) if reading else None
    if not cfg.get("read_token"):
        if rows:
            return rows
        if reading:
            age = _ago(max(0.0, time.time() - reading["written_at"]))
            return [Row("claude", "—", "error",
                        note=f"last Claude Code reading is {age} old: use Claude Code to take "
                             "a new one (or set claude.read_token = true)")]
        return [Row("claude", "—", "error",
                    note=f"no reading from Claude Code: install its aiu plugin "
                         f"({CLAUDE_PLUGIN_INSTALL}), or set claude.read_token = true")]
    at_wall = bool(rows and any(r.kind == "quota" and (r.used or 0) >= 1.0 for r in rows))
    token_rows = _probe_claude_token(cfg, at_wall=at_wall)
    if not rows:
        return token_rows
    have = {r.metric for r in rows}
    return rows + [r for r in token_rows if r.metric not in have]


def _is_at_wall(data: dict) -> bool:
    """True when any active quota window (except paid Extra Usage) is at 100%+."""
    for key in CLAUDE_QUOTA_LABELS:
        if key == "extra_usage":
            continue
        entry = data.get(key)
        if not isinstance(entry, dict) or entry.get("is_enabled") is False:
            continue
        util = entry.get("utilization")
        if isinstance(util, (int, float)) and not isinstance(util, bool) and util >= 100:
            return True
    limits = data.get("limits")
    if isinstance(limits, list):
        for item in limits:
            if isinstance(item, dict) and item.get("kind") == "weekly_scoped":
                pct = item.get("percent")
                if isinstance(pct, (int, float)) and not isinstance(pct, bool) and pct >= 100:
                    return True
    return False


def _probe_claude_token(cfg: dict, at_wall: bool = False) -> list[Row]:
    """Claude Code's stored OAuth token, refreshed by `claude auth status` when
    stale, sent to the usage endpoint the Claude apps read. Opt-in only."""
    token, expires_at = _read_claude_token()
    if token and expires_at and expires_at / 1000 < time.time() + 60 and _refresh_claude_token(cfg):
        token, expires_at = _read_claude_token()
    if not token:
        if _claude_login_ended():
            return [Row("claude", "—", "error",
                        note="Claude Code signed out — run `claude auth login`")]
        return [Row("claude", "—", "error",
                    note="no token in ~/.claude/.credentials.json (run `claude` once)")]
    warn = ""
    if expires_at and expires_at / 1000 < time.time():
        warn = "token expired — run `claude` to refresh; "
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-cli/2.1.321 (external, cli)",
    }
    url = f"{ANTHROPIC_USAGE_URL}?cedar_ember=1" + ("&at_wall=1" if at_wall else "")
    try:
        r = httpx.get(url, headers=headers, timeout=30)
    except Exception as e:
        return [Row("claude", "—", "error", note=warn + _network_note(e))]
    if r.status_code in (401, 403):
        return [Row("claude", "—", "error",
                    note=f"{warn}auth rejected ({r.status_code}) — run `claude` to refresh")]
    if r.status_code != 200:
        return [Row("claude", "—", "error", note=f"{warn}HTTP {r.status_code}")]
    rows: list[Row] = []
    try:
        data = _json_object(r)
        if not at_wall and _is_at_wall(data) and data.get("juniper_tide") is None:
            try:
                r2 = httpx.get(f"{ANTHROPIC_USAGE_URL}?cedar_ember=1&at_wall=1",
                               headers=headers, timeout=30)
                if r2.status_code == 200:
                    data = _json_object(r2)
            except Exception:
                pass
        for key, label in CLAUDE_QUOTA_LABELS.items():
            entry = data.get(key)
            if not entry or entry.get("utilization") is None:
                continue
            if entry.get("is_enabled") is False:
                continue
            reset = entry.get("resets_at")
            reset_h = _humanize_reset(reset) if reset else None
            # API reports utilization already as a 0-100 percentage (Claude console
            # "1% used" == API value 1.0). Store as a 0-1 fraction internally.
            rows.append(Row("claude", label, "quota",
                            used=float(entry["utilization"]) / 100.0, limit=1.0, unit="%",
                            reset=reset_h, note=warn.strip(),
                            reset_epoch=_iso_epoch(reset) if reset else None,
                            window_secs=CLAUDE_WINDOW.get(key), sublimit=key in CLAUDE_SUBLIMITS))
        rows.extend(_claude_scoped_limits(data, warn, {r.metric for r in rows}))
        rows.extend(_claude_credits(data, warn))
        rows.extend(_claude_resets(data, warn))
    except Exception as e:
        return [Row("claude", "—", "error", note=warn + _malformed_note(e))]
    if not rows:
        rows.append(Row("claude", "—", "quota", note=f"{warn}no active quotas reported"))
    return rows


# Promo dollar grants sit under codenamed keys that change without notice
# (the Nov-2026 cloud-session credit is "iguana_necktie"), so match on shape.
CLAUDE_CREDIT_LABELS = {
    "iguana_necktie": "Cloud Credit",
    "wattle_ember": "Fable Credit",
    "cinder_cove": "Claude Code Credit",
}
CLAUDE_RESET_LABELS = {
    "cedar_ember": "Fable reset",
    "juniper_tide": "5-Hour Limit reset",
}
CLAUDE_MAX_GRANTS = 64


def _clean_label(v) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or len(v) > 64 or any(c < " " for c in v):
        raise Malformed("`label` is invalid")
    return v.strip() or None


def _unique(label: str, seen: set[str]) -> str:
    out, n = label, 2
    while out in seen:
        out, n = f"{label} ({n})", n + 1
    seen.add(out)
    return out


def _claude_scoped_limits(data: dict, warn: str, have: set[str]) -> list[Row]:
    """Model-scoped weekly sublimits from `limits[]` (e.g. Fable's `weekly_scoped`
    entry when `seven_day_overage_included` is omitted from the top level)."""
    limits = data.get("limits")
    if not isinstance(limits, list):
        return []
    rows: list[Row] = []
    for item in limits[:CLAUDE_USAGE_MAX_WINDOWS]:
        if not isinstance(item, dict) or item.get("kind") != "weekly_scoped":
            continue
        scope = item.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        name = _clean_label(model.get("display_name")) if isinstance(model, dict) else None
        pct = item.get("percent")
        if not name or not isinstance(pct, (int, float)) or isinstance(pct, bool):
            continue
        label = f"Weekly {name}"
        if label in have:
            continue
        have.add(label)
        reset = item.get("resets_at")
        rows.append(Row("claude", label, "quota",
                        used=float(pct) / 100.0, limit=1.0, unit="%",
                        reset=_humanize_reset(reset) if reset else None,
                        note=warn.strip(),
                        reset_epoch=_iso_epoch(reset) if reset else None,
                        window_secs=7 * 86400, sublimit=True))
    return rows


def _claude_credits(data: dict, warn: str) -> list[Row]:
    rows = []
    for key, entry in data.items():
        if not isinstance(entry, dict) or entry.get("limit_dollars") is None:
            continue
        label = _clean_label(entry.get("label")) or CLAUDE_CREDIT_LABELS.get(key, f"Credit ({key})")
        limit = float(entry["limit_dollars"])
        left = entry.get("remaining_dollars")
        if left is None and entry.get("used_dollars") is not None:
            left = limit - float(entry["used_dollars"])
        if left is None:  # unknown spend: never assume the grant is untouched
            rows.append(Row("claude", label, "error",
                            note=warn + "malformed response: no `remaining_dollars` or `used_dollars`"))
            continue
        reset = entry.get("resets_at")
        note = warn + (f"locked: {entry['locked_reason']}" if entry.get("locked_reason") else "")
        rows.append(Row("claude", label, "credit",
                        used=round(float(left), 2), limit=limit, unit="USD",
                        reset=f"expires {_humanize_reset(reset)}" if reset else None,
                        note=note.strip(),
                        reset_epoch=_iso_epoch(reset) if reset else None))
    return rows


def _claude_grant_label(g: dict, key: str) -> str:
    """Short UI name for a `cedar_ember` grant, matching Claude Code (`Ye`) and
    Claude Desktop (`nQ`), since `g["label"]` is a long campaign description."""
    if g.get("gives_back_weekly") is True:
        return "Fable reset"
    clears = g.get("clears")
    clears = clears if isinstance(clears, list) else []
    gtype = g.get("type")
    if gtype == "session":
        return "5-hour reset"
    if gtype == "weekly":
        return "Weekly reset"
    if clears:
        has_5h = "five_hour" in clears
        has_other = any(c != "five_hour" for c in clears)
        if has_5h and not has_other:
            return "5-hour reset"
        if has_other and not has_5h:
            return "Weekly reset"
        return "Full reset"
    if gtype == "full":
        return "Full reset"
    return _clean_label(g.get("label")) or CLAUDE_RESET_LABELS.get(key, f"Limit reset ({key})")


def _claude_resets(data: dict, warn: str) -> list[Row]:
    """One `credit` row per available rate-limit reset (`cedar_ember`,
    `juniper_tide`), lost at its `ends_at`, so --alert and the advice flag a
    reset about to expire unused."""
    rows: list[Row] = []
    seen: set[str] = set()
    for key, entry in data.items():
        if entry is None:
            continue
        if key not in CLAUDE_RESET_LABELS and not (isinstance(entry, dict) and "grants" in entry):
            continue
        if not isinstance(entry, dict):
            raise Malformed(f"`{key}` is not an object")
        if "grants" not in entry and key == "juniper_tide":
            if entry.get("eligible") is True and entry.get("available") is True:
                total = entry.get("resets_per_week", 1)
                if not isinstance(total, (int, float)) or isinstance(total, bool) or total <= 0:
                    raise Malformed("invalid grant counts")
                ends = entry.get("weekly_resets_at")
                if ends is not None and _iso_time(ends) is None:
                    raise Malformed("`weekly_resets_at` is not a date")
                rows.append(Row("claude", _unique(CLAUDE_RESET_LABELS[key], seen), "credit",
                                used=1.0, limit=float(total), unit="reset",
                                reset=f"expires {_humanize_reset(ends)}" if ends else None,
                                note=warn.strip(),
                                reset_epoch=_iso_epoch(ends) if ends else None))
            continue
        grants = entry.get("grants")
        if not isinstance(grants, list):
            raise Malformed("`grants` is not a list")
        if len(grants) > CLAUDE_MAX_GRANTS:
            raise Malformed("too many `grants`")
        for g in grants:
            if not isinstance(g, dict):
                raise Malformed("a grant is not an object")
            left, total = g.get("resets_left"), g.get("resets_total")
            if (not isinstance(left, (int, float)) or isinstance(left, bool)
                    or not isinstance(total, (int, float)) or isinstance(total, bool)
                    or total <= 0 or not 0 <= left <= total):
                raise Malformed("invalid grant counts")
            if left <= 0:
                continue
            ends = g.get("ends_at")
            if ends is not None and _iso_time(ends) is None:
                raise Malformed("`ends_at` is not a date")
            label = _claude_grant_label(g, key)
            rows.append(Row("claude", _unique(label, seen), "credit",
                            used=float(left), limit=float(total), unit="reset",
                            reset=f"expires {_humanize_reset(ends)}" if ends else None,
                            note=warn.strip(),
                            reset_epoch=_iso_epoch(ends) if ends else None))
    return rows


# The Probe protocol (aiu.probes): what collect() and `aiu config` read.
# NOTICES: what `aiu config set` prints when an option is turned on.
NAME = "claude"
OPTIONS = {"enabled": ("bool", False), "read_token": ("bool", False),
           "claude_cmd": ("string", None)}
probe = probe_claude
NOTICES = {"read_token": (
    "aiu now reads Claude Code's sign-in token (~/.claude/.credentials.json) and sends it to "
    "Anthropic's usage endpoint, as the Claude apps do. Anthropic's terms say: \"developers may "
    "not collect, store, or intermediate Claude.ai credentials or session tokens\" "
    "(code.claude.com/docs/en/legal-and-compliance). The aiu-claude-usage plugin for Claude Code "
    "needs no token: /plugin install aiu-claude-usage --marketplace citizenu03bb/aiu. "
    "To turn this off: aiu config set claude.read_token false")}
