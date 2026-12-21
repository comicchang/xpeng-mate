"""Behavioural tests for independent clean-room capabilities absorbed from peer research.

Covers:
- Resilient ``VehicleCapabilities.from_payload`` across official container shapes.
- Capability-based filtering in ``xpengmate.car_commands.filter_commands_by_capabilities``.
- Stale-snapshot guard & anti-flicker helpers in ``xpengmate.car_link.CarLink``.
- Idempotent ``double_redact_text`` and compact ``<=4000``-char ``doctor --issue-report``.
"""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from xpengmate import cli
from xpengmate.car_commands import (
    CommandDef,
    CommandResult,
    MqttCommandSpec,
    filter_commands_by_capabilities,
)
from xpengmate.car_link import CarLink
from xpengmate.doctor import (
    ISSUE_REPORT_MAX_CHARS,
    double_redact_text,
    format_issue_report,
    run_doctor,
)
from xpengmate.models import Vehicle, parse_capabilities
from xpengmate.storage import Database


class TestVehicleCapabilitiesParser(unittest.TestCase):
    def test_parses_flat_and_wrapped_dicts(self):
        caps = parse_capabilities({
            "capabilities": {
                "steering_wheel_heat": 1,
                "seat_ventilation": True,
                "remote_trunk": "supported",
                "mirror_heat": 0,
                "rear_defrost": "false",
                "nested_feature": {"support": "1"},
            }
        })
        self.assertIs(caps.supports("steering_wheel_heat"), True)
        self.assertIs(caps.supports("SteeringWheelHeat"), True)
        self.assertIs(caps.supports("seat_ventilation"), True)
        self.assertIs(caps.supports("remote_trunk"), True)
        self.assertIs(caps.supports("nested_feature"), True)
        self.assertIs(caps.supports("mirror_heat"), False)
        self.assertIs(caps.supports("rear_defrost"), False)
        self.assertIsNone(caps.supports("nonexistent_feature"))
        self.assertIn("remote_trunk", caps.enabled_keys())
        self.assertIn("mirror_heat", caps.disabled_keys())

    def test_parses_list_of_strings_and_list_of_objects(self):
        caps_str = parse_capabilities(["REMOTE_TRUNK", "FRONT_DEFROST"])
        self.assertIs(caps_str.supports("remote_trunk"), True)
        self.assertIs(caps_str.supports("front_defrost"), True)

        caps_obj = parse_capabilities({
            "list": [
                {"abilityKey": "seatHeat", "enable": 1},
                {"code": "powerTrunk", "support": False},
                {"name": "mirrorHeat"},  # listed with no value field -> enabled
            ]
        })
        self.assertIs(caps_obj.supports("seat_heat"), True)
        self.assertIs(caps_obj.supports("power_trunk"), False)
        self.assertIs(caps_obj.supports("mirror_heat"), True)

    def test_tolerates_none_and_malformed_payloads(self):
        self.assertEqual(parse_capabilities(None).flags, {})
        self.assertEqual(parse_capabilities(123).flags, {})
        self.assertEqual(parse_capabilities([None, {}, {"x": 1}]).flags, {"x": True})


class TestCapabilityCommandFiltering(unittest.TestCase):
    def test_filters_command_defs_and_mqtt_specs(self):
        caps = parse_capabilities({
            "power_trunk": False,
            "seat_heat": True,
        })
        cmds = (
            CommandDef("lock"),
            CommandDef("open_trunk", capability_keys=("power_trunk",)),
            CommandDef("heat_seat", capability_keys=("seatHeat",)),
            CommandDef("mirror_heat", capability_keys=("mirror_heat",)),
        )
        # include_unknown=True keeps commands whose capability key was absent
        kept = filter_commands_by_capabilities(caps, cmds)
        self.assertEqual([c.id for c in kept], ["lock", "heat_seat", "mirror_heat"])

        # include_unknown=False keeps only universally applicable or confirmed True
        strict = filter_commands_by_capabilities(caps, cmds, include_unknown=False)
        self.assertEqual([c.id for c in strict], ["lock", "heat_seat"])

        # Works identically with MqttCommandSpec and plain dict
        mqtt_specs = (
            MqttCommandSpec("door.lock", "door", 9, {"cmd_type": 1}),
            MqttCommandSpec("trunk.open", "door", 9, {"cmd_type": 2}, capability_keys=("power_trunk",)),
        )
        kept_mqtt = filter_commands_by_capabilities({"power_trunk": False}, mqtt_specs)
        self.assertEqual([c.id for c in kept_mqtt], ["door.lock"])


class TestCarLinkStaleSnapshotGuard(unittest.TestCase):
    def test_stale_pre_command_receipt_is_ignored_until_fresh_snapshot_arrives(self):
        now = {"t": 100.0}
        link = CarLink(clock=lambda: now["t"], receipt_timeout_s=50.0)
        msg_id = link.begin("lock", issued_wall_at=1_700_000_100.0)
        self.assertTrue(link.is_pending(msg_id))
        self.assertEqual(link.pending_ids(), (msg_id,))

        # A stale snapshot from 5s BEFORE command dispatch must be ignored even
        # if its field happens to match the target direction.
        stale = link.on_receipt(msg_id, {"is_locked": True}, observed_at=1_700_000_095.0)
        self.assertIsNone(stale)
        self.assertTrue(link.is_pending(msg_id))

        # A fresh snapshot at or after dispatch confirms normally.
        fresh = link.on_receipt(msg_id, {"is_locked": True}, observed_at=1_700_000_112.0)
        self.assertIsNotNone(fresh)
        assert fresh is not None
        self.assertEqual(fresh.result, CommandResult.SUCCESS)
        self.assertFalse(link.is_pending(msg_id))
        self.assertEqual(link.pending_ids(), ())


class TestDoubleRedactionAndIssueReport(unittest.TestCase):
    def test_double_redact_is_idempotent_and_masks_sensitive_patterns(self):
        fake_home = "/" + "home/" + "alice/xpeng/db"
        fake_jwt = ".".join(["eyJ" + "a" * 10, "eyJ" + "b" * 10, "c" * 12])
        fake_tok = "A" * 26 + "b" * 26 + "012345"
        fake_vin = "L" + "XTESTV1N" + "00001234"
        sample = (
            f"path={fake_home} "
            f"vin={fake_vin} uid=9988776655 "
            "latitude=\"31.2304\" lon=121.4737 "
            f"jwt={fake_jwt} "
            f"tok={fake_tok}"
        )
        once = double_redact_text(sample)
        twice = double_redact_text(once)
        self.assertEqual(once, twice)
        for leak in (
            "alice",
            fake_vin,
            "9988776655",
            "31.2304",
            "121.4737",
            fake_jwt[:10],
            fake_tok[:20],
        ):
            self.assertNotIn(leak, once)

    def test_doctor_issue_report_is_compact_and_redacted(self):
        synth_vin = "SYNTHVIN000077777"
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "diag.db"
            with Database(db_path) as db:
                db.upsert_vehicle(Vehicle(
                    vin=synth_vin,
                    vehicle_type_code="FA",
                    vehicle_type_name="F30",
                    plate_no="SYNTH999",
                ))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["--db", str(db_path), "doctor", "--issue-report"])
            self.assertIn(rc, (0, 1))
            md = out.getvalue()
            self.assertIn("### XPengMate Diagnostic Snapshot (Redacted)", md)
            self.assertIn("model=`G6`", md)
            self.assertNotIn(synth_vin, md)
            self.assertNotIn("SYNTH999", md)
            self.assertLessEqual(len(md), ISSUE_REPORT_MAX_CHARS + 2)

            # Truncation guard honors tight max_chars strictly
            report = run_doctor(db_path, environ={}, redact=True)
            short = format_issue_report(report, max_chars=260)
            self.assertLessEqual(len(short), 260)
            self.assertIn("truncated", short)


if __name__ == "__main__":
    unittest.main()
