# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the companion nanobot-host-broker plugin (aiu.hostbroker_plugin)."""

from __future__ import annotations

import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiu import hostbroker_plugin as plugin  # noqa: E402


class _FakeBroker:
    def __init__(self):
        self.tools: dict[str, dict] = {}

    def tool(self, name: str | None = None, *, trust: str = "trusted", effect: str = "read",
             self_confirm: bool = False):
        def decorator(fn):
            tool_name = name or fn.__name__
            self.tools[tool_name] = {
                "fn": fn,
                "trust": trust,
                "effect": effect,
                "self_confirm": self_confirm,
                "doc": fn.__doc__ or "",
            }
            return fn
        return decorator


def _get_or_stub_core():
    """Return real hostbroker.core when installed, or a minimal stub for offline CI."""
    try:
        from hostbroker import core
        return core, None
    except ModuleNotFoundError:
        pkg = types.ModuleType("hostbroker")
        core = types.ModuleType("hostbroker.core")
        core.settings = types.SimpleNamespace(owner="the user", agent="nanobot", max_output=20_000)
        core.fill = lambda text: text.replace("{owner}", core.settings.owner).replace("{agent}", core.settings.agent)
        core.cap = lambda text, limit=None: text[: (limit or core.settings.max_output)]
        core.session_env = lambda: dict(os.environ)
        core.run = lambda *a, **kw: (0, "", "")
        pkg.core = core
        patcher = mock.patch.dict(sys.modules, {"hostbroker": pkg, "hostbroker.core": core})
        return core, patcher


class TestHostbrokerPlugin(unittest.TestCase):
    def setUp(self):
        self.core, self._stub_patcher = _get_or_stub_core()
        if self._stub_patcher is not None:
            self._stub_patcher.start()
            self.addCleanup(self._stub_patcher.stop)
        self._orig_owner = self.core.settings.owner
        self.core.settings.owner = "Alice"
        self.addCleanup(setattr, self.core.settings, "owner", self._orig_owner)

    def _register(self, options: dict | None = None):
        broker = _FakeBroker()
        plugin.register(broker, options or {})
        return broker, broker.tools["ai_usage"]["fn"]

    def test_meta_and_registration(self):
        self.assertEqual(plugin.META["name"], "ai_usage")
        self.assertIn("summary", plugin.META)
        self.assertIn("command", plugin.META["options"])
        self.assertTrue(plugin.META["manual_steps"])
        self.assertIsNone(re.search(r"\bPat\b", repr(plugin.META)))

        broker, _ = self._register({"command": "/usr/local/bin/aiu"})
        entry = broker.tools["ai_usage"]
        self.assertEqual(entry["trust"], "trusted")
        self.assertEqual(entry["effect"], "read")
        self.assertIn("Alice", entry["doc"])
        self.assertNotIn("{owner}", entry["doc"])
        self.assertIsNone(re.search(r"\bPat\b", entry["doc"]))

    def test_command_option_and_legacy_fallback(self):
        with mock.patch.object(self.core, "run", return_value=(0, "ok\n", "")) as m_run:
            _, fn = self._register({"command": "/opt/bin/aiu"})
            fn()
            self.assertEqual(m_run.call_args.args[0], ["/opt/bin/aiu"])

        with mock.patch.object(self.core, "run", return_value=(0, "ok\n", "")) as m_run:
            _, fn = self._register({"aiu": "/legacy/bin/aiu"})
            fn()
            self.assertEqual(m_run.call_args.args[0], ["/legacy/bin/aiu"])

        with mock.patch("shutil.which", return_value="/detected/aiu"), \
             mock.patch.object(self.core, "run", return_value=(0, "ok\n", "")) as m_run:
            _, fn = self._register({})
            fn()
            self.assertEqual(m_run.call_args.args[0], ["/detected/aiu"])

        with mock.patch("shutil.which", return_value=None), \
             mock.patch.object(self.core, "run", return_value=(0, "ok\n", "")) as m_run:
            _, fn = self._register({})
            fn()
            self.assertEqual(m_run.call_args.args[0], [str(Path.home() / ".local/bin/aiu")])

    def test_mode_validation_and_flags(self):
        _, fn = self._register({"command": "/bin/aiu"})
        expected = {
            "table": ["/bin/aiu"],
            "advise": ["/bin/aiu", "--advise"],
            "alert": ["/bin/aiu", "--alert"],
            "json": ["/bin/aiu", "--json"],
        }
        for mode, argv in expected.items():
            with self.subTest(mode=mode), \
                 mock.patch.object(self.core, "run", return_value=(0, "snapshot\n", "")) as m_run:
                res = fn(mode=mode)
                self.assertEqual(res, "snapshot")
                self.assertEqual(m_run.call_args.args[0], argv)

        with mock.patch.object(self.core, "run") as m_run:
            res = fn(mode="bogus")
            self.assertIn("mode must be one of", res)
            m_run.assert_not_called()

    def test_only_validation(self):
        _, fn = self._register({"command": "/bin/aiu"})
        for good in ("codex", "codex,deepseek", "claude_code,mistral_vibe", " codex,deepseek "):
            with self.subTest(good=good), \
                 mock.patch.object(self.core, "run", return_value=(0, "ok\n", "")) as m_run:
                res = fn(mode="table", only=good)
                self.assertEqual(res, "ok")
                self.assertEqual(m_run.call_args.args[0], ["/bin/aiu", "--only", good.strip()])

        for bad in ("--config=/etc/passwd", "codex, deepseek", "Codex", "codex;id", ",codex", "codex,"):
            with self.subTest(bad=bad), mock.patch.object(self.core, "run") as m_run:
                res = fn(mode="table", only=bad)
                self.assertIn("comma-separated provider names", res)
                m_run.assert_not_called()

    def test_env_passed_to_subprocess(self):
        _, fn = self._register({"command": "/bin/aiu"})
        with mock.patch.object(self.core, "session_env", return_value={"XDG_RUNTIME_DIR": "/run/user/1000"}), \
             mock.patch.object(self.core, "run", return_value=(0, "ok\n", "")) as m_run:
            fn()
            env = m_run.call_args.kwargs["env"]
            self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1000")
            self.assertEqual(env["COLUMNS"], "100")
            self.assertEqual(env["NO_COLOR"], "1")
            self.assertEqual(env["TERM"], "dumb")

    def test_exit_codes_0_1_and_errors(self):
        _, fn = self._register({"command": "/bin/aiu"})

        # Exit 0: trailing spaces stripped per line
        with mock.patch.object(self.core, "run", return_value=(0, "line1   \nline2  \n", "")):
            self.assertEqual(fn(mode="table"), "line1\nline2")

        # Exit 1 (--alert warning): treated as normal output, no "(exit 1)" suffix
        with mock.patch.object(self.core, "run", return_value=(1, "ALERT: quota expiring\n", "ignored")):
            self.assertEqual(fn(mode="alert"), "ALERT: quota expiring")

        # Exit 2 with output: appends exit code and stderr snippet
        with mock.patch.object(self.core, "run", return_value=(2, "partial\n", "boom\n")):
            self.assertEqual(fn(mode="table"), "partial\n(exit 2) boom")

        # Empty output: reports failure with exit code and stderr
        with mock.patch.object(self.core, "run", return_value=(127, "", "No such file")):
            self.assertEqual(fn(mode="table"), "aiu printed nothing (exit 127) No such file")

    def test_check_prereqs(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "aiu"
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)

            res = plugin.check_prereqs({"command": str(exe)})
            self.assertEqual(len(res), 1)
            self.assertTrue(res[0]["ok"])
            self.assertEqual(res[0]["name"], "aiu")
            self.assertIn(str(exe), res[0]["detail"])

            # Legacy key fallback
            res_legacy = plugin.check_prereqs({"aiu": str(exe)})
            self.assertTrue(res_legacy[0]["ok"])

            # Non-executable file
            non_exe = Path(tmp) / "aiu-noexec"
            non_exe.write_text("#!/bin/sh\n")
            non_exe.chmod(0o644)
            res_noexec = plugin.check_prereqs({"command": str(non_exe)})
            self.assertFalse(res_noexec[0]["ok"])
            self.assertIn("not executable", res_noexec[0]["detail"])

            # Missing file
            missing = Path(tmp) / "does-not-exist"
            res_missing = plugin.check_prereqs({"command": str(missing)})
            self.assertFalse(res_missing[0]["ok"])
            self.assertIn("not found", res_missing[0]["detail"])


if __name__ == "__main__":
    unittest.main()
