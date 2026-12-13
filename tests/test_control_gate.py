"""Behavioural tests for the per-command release gate (``control_gate``).

The gate is default-closed: nothing is released unless explicitly
enabled *and* the individual command is allowlisted.  These tests pin
that fail-closed behaviour, the env parsing, and alias handling.
"""

from __future__ import annotations

import unittest

from xpengmate.control_gate import ControlGate


class TestDefaultClosed(unittest.TestCase):
    def test_default_gate_refuses_everything(self):
        gate = ControlGate()
        self.assertFalse(gate.enabled)
        with self.assertRaises(PermissionError):
            gate.check("lock")

    def test_allowlist_without_enable_still_refuses(self):
        gate = ControlGate(enabled=False, allowed=frozenset({"lock"}))
        with self.assertRaises(PermissionError):
            gate.check("lock")

    def test_enabled_without_allowlist_refuses(self):
        gate = ControlGate(enabled=True)
        with self.assertRaises(PermissionError):
            gate.check("lock")


class TestPerCommandRelease(unittest.TestCase):
    def test_released_command_passes(self):
        gate = ControlGate(enabled=True, allowed=frozenset({"lock"}))
        self.assertIsNone(gate.check("lock"))

    def test_unreleased_command_refused_with_name(self):
        gate = ControlGate(enabled=True, allowed=frozenset({"lock"}))
        with self.assertRaises(PermissionError) as ctx:
            gate.check("unlock")
        self.assertIn("unlock", str(ctx.exception))

    def test_wire_alias_resolves_to_canonical_release(self):
        gate = ControlGate(enabled=True, allowed=frozenset({"lock"}))
        self.assertIsNone(gate.check("CAR_LOCK"))
        gate = ControlGate(enabled=True, allowed=frozenset({"CAR_LOCK"}))
        self.assertEqual(gate.allowed, frozenset({"lock"}))
        self.assertIsNone(gate.check("lock"))

    def test_unknown_command_always_refused(self):
        gate = ControlGate(enabled=True, allowed=frozenset({"self_destruct"}))
        with self.assertRaises(PermissionError) as ctx:
            gate.check("self_destruct")
        self.assertIn("self_destruct", str(ctx.exception))


class TestFromEnv(unittest.TestCase):
    def test_unset_env_is_disabled(self):
        gate = ControlGate.from_env({})
        self.assertFalse(gate.enabled)
        with self.assertRaises(PermissionError):
            gate.check("lock")

    def test_enabled_spellings(self):
        for value in ("1", "true", "TRUE", " True "):
            gate = ControlGate.from_env({"XPENG_CONTROL_ENABLED": value})
            self.assertTrue(gate.enabled, value)

    def test_disabled_spellings(self):
        for value in ("0", "false", "", "off"):
            gate = ControlGate.from_env({"XPENG_CONTROL_ENABLED": value})
            self.assertFalse(gate.enabled, value)

    def test_allow_parsing_splits_and_strips(self):
        gate = ControlGate.from_env({
            "XPENG_CONTROL_ENABLED": "1",
            "XPENG_CONTROL_ALLOW": " lock , unlock,,whistle ",
        })
        self.assertEqual(gate.allowed, frozenset({"lock", "unlock", "whistle"}))
        self.assertIsNone(gate.check("lock"))
        self.assertIsNone(gate.check("whistle"))
        with self.assertRaises(PermissionError):
            gate.check("climate_on")

    def test_enabled_env_without_allow_releases_nothing(self):
        gate = ControlGate.from_env({"XPENG_CONTROL_ENABLED": "true"})
        self.assertTrue(gate.enabled)
        with self.assertRaises(PermissionError):
            gate.check("lock")


if __name__ == "__main__":
    unittest.main()
