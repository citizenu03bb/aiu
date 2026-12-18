# SPDX-License-Identifier: GPL-3.0-or-later
"""Companion nanobot-host-broker plugin exposing `aiu` as the `ai_usage` tool."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

_FLAGS = {
    "table": [],
    "advise": ["--advise"],
    "alert": ["--alert"],
    "json": ["--json"],
}

_ONLY_RE = re.compile(r"[a-z_]+(,[a-z_]+)*")

META: dict = {
    "name": "ai_usage",
    "summary": "Show local AI subscription quotas, paid balances, and routing advice via `aiu`.",
    "extra": None,
    "options": {
        "command": {
            "type": "str",
            "required": False,
            "description": "Path or command name for the `aiu` executable (auto-detected from PATH if omitted).",
        },
    },
    "manual_steps": [
        "Install `aiu` on the host (e.g. `pipx install git+https://github.com/citizenu03bb/aiu`) and configure providers with `aiu config`.",
    ],
}


def _resolve_command(options: dict | None = None) -> str:
    opts = options or {}
    raw = opts.get("command") or opts.get("aiu")
    if raw:
        return str(Path(str(raw)).expanduser())
    return shutil.which("aiu") or str(Path.home() / ".local/bin/aiu")


def check_prereqs(options: dict | None = None) -> list[dict]:
    """Check that the `aiu` executable is installed and executable on the host."""
    cmd = _resolve_command(options)
    resolved = shutil.which(cmd)
    if resolved:
        return [{"name": "aiu", "ok": True, "detail": f"found at {resolved}"}]
    if Path(cmd).exists():
        detail = f"{cmd} exists but is not executable"
    else:
        detail = f"{cmd} not found (install aiu or set options.command)"
    return [{"name": "aiu", "ok": False, "detail": detail}]


def register(broker, options: dict) -> None:
    from hostbroker import core

    aiu_cmd = _resolve_command(options)

    def ai_usage(mode: str = "table", only: str = "") -> str:
        """Run {owner}'s `aiu` on the host and return its standard output: quotas of the AI subscriptions (Claude, Codex, Gemini, Mistral) and paid balances (DeepSeek, OpenRouter).

        mode: "table" (the snapshot), "advise" (where to route work: subscriptions
        with the most unused quota first), "alert" (quota that will be lost at the
        next reset, credits about to expire), or "json". only: optional
        comma-separated providers, e.g. "codex,deepseek". Relay the output as
        is, in a code block, without recomputing the numbers. Takes 5 to 60 s.
        """
        if mode not in _FLAGS:
            return f"mode must be one of: {', '.join(_FLAGS)}"
        only = only.strip()
        if only and not _ONLY_RE.fullmatch(only):
            return "only must be comma-separated provider names, e.g. codex,deepseek"
        env = {**core.session_env(), "COLUMNS": "100", "NO_COLOR": "1", "TERM": "dumb"}
        argv = [aiu_cmd, *_FLAGS[mode], *(["--only", only] if only else [])]
        rc, out, err = core.run(argv, timeout=120, env=env)
        out = "\n".join(line.rstrip() for line in out.strip("\n").splitlines())
        if not out:
            return f"aiu printed nothing (exit {rc}) {err.strip()[:500]}"
        # --alert exits 1 when it found something to warn about: that is not a failure
        return core.cap(out if rc in (0, 1) else f"{out}\n(exit {rc}) {err.strip()[:300]}")

    ai_usage.__doc__ = core.fill(ai_usage.__doc__ or "")
    broker.tool(trust="trusted", effect="read")(ai_usage)
