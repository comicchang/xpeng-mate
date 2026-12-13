"""Behavioural tests for the car command registry (``xpengmate.car_commands``).

The expected ids are the HA client's own provisional route keys
(``ROUTES`` in ``custom_components/xpeng_mate/xpeng_client.py``) —
this registry must cover exactly that control surface, no more and
no less, and must refuse anything else.
"""

from __future__ import annotations

import dataclasses
import unittest

from xpengmate.car_commands import (
    CLIMATE_MAX_TEMP,
    CLIMATE_MIN_TEMP,
    EXPECT_TARGET,
    WIRE_CONFIRM_FIELDS,
    CommandDef,
    CommandResult,
    UnknownCommandError,
    all_commands,
    climate_temperature_params,
    get_command,
    matches_expect,
    normalize_confirm_value,
    set_temperature_params,
)

#: Canonical ids: ROUTES keys minus the read-only ``vehicle_status``.
EXPECTED_IDS = {
    "lock",
    "unlock",
    "find_vehicle",
    "whistle",
    "double_flash",
    "open_trunk",
    "close_trunk",
    "start_vehicle",
    "climate_on",
    "climate_off",
    "set_temperature",
    "start_charging",
    "stop_charging",
}

#: Wire names from the HA client's ``_COMMAND_MAP``.
WIRE_ALIASES = {
    "CAR_LOCK": "lock",
    "CAR_UNLOCK": "unlock",
    "CAR_FIND_VEHICLE": "find_vehicle",
    "CAR_FIND_HORN": "whistle",
    "CAR_FIND_DIRECTION_LAMP": "double_flash",
    "CAR_OPEN_TRUNK": "open_trunk",
    "CAR_CLOSE_TRUNK": "close_trunk",
    "CAR_START": "start_vehicle",
}

#: Fields that exist on the HA ``VehicleStatus`` model today.
KNOWN_STATUS_FIELDS = {
    "battery_level",
    "range_km",
    "charge_status",
    "is_charging",
    "is_plugged_in",
    "is_locked",
    "is_climate_on",
    "climate_temp",
    "latitude",
    "longitude",
    "last_update",
    "raw",
}


class TestRegistryCompleteness(unittest.TestCase):
    def test_covers_every_ha_control_id(self):
        self.assertEqual({c.id for c in all_commands()}, EXPECTED_IDS)

    def test_no_duplicate_ids(self):
        ids = [c.id for c in all_commands()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_all_commands_are_mutating_cloud_commands(self):
        for command in all_commands():
            self.assertTrue(command.mutating, command.id)
            self.assertEqual(command.transport, "cloud", command.id)

    def test_confirm_fields_exist_on_vehicle_status(self):
        for command in all_commands():
            for field_name in command.confirm_fields:
                self.assertIn(field_name, KNOWN_STATUS_FIELDS, command.id)

    def test_stateful_commands_declare_confirm_fields(self):
        self.assertEqual(get_command("lock").confirm_fields, ("is_locked",))
        self.assertEqual(
            get_command("climate_on").confirm_fields, ("is_climate_on",))
        self.assertEqual(
            get_command("set_temperature").confirm_fields, ("climate_temp",))
        self.assertEqual(
            get_command("start_charging").confirm_fields, ("is_charging",))

    def test_unobservable_commands_declare_empty_explicitly(self):
        for command_id in (
            "find_vehicle",
            "whistle",
            "double_flash",
            "open_trunk",
            "close_trunk",
            "start_vehicle",
        ):
            self.assertEqual(get_command(command_id).confirm_fields, (), command_id)


class TestLookup(unittest.TestCase):
    def test_wire_names_resolve_to_canonical_ids(self):
        for wire_name, canonical in WIRE_ALIASES.items():
            self.assertEqual(get_command(wire_name).id, canonical, wire_name)

    def test_unknown_id_is_refused(self):
        with self.assertRaises(UnknownCommandError):
            get_command("self_destruct")
        with self.assertRaises(ValueError):
            get_command("vehicle_status")  # read-only route, not a command

    def test_command_def_is_frozen(self):
        command = get_command("lock")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            command.id = "unlock"  # type: ignore[misc]


class TestCommandResult(unittest.TestCase):
    def test_lifecycle_states(self):
        self.assertEqual(
            {r.value for r in CommandResult},
            {"pending", "success", "failed", "unconfirmed"},
        )


class TestValueDirectionExpectations(unittest.TestCase):
    def test_stateful_commands_declare_directional_expect(self):
        self.assertEqual(get_command("lock").confirm_expect, {"is_locked": True})
        self.assertEqual(get_command("unlock").confirm_expect, {"is_locked": False})
        self.assertEqual(
            get_command("climate_on").confirm_expect, {"is_climate_on": True})
        self.assertEqual(
            get_command("climate_off").confirm_expect, {"is_climate_on": False})
        self.assertEqual(
            get_command("start_charging").confirm_expect, {"is_charging": True})
        self.assertEqual(
            get_command("stop_charging").confirm_expect, {"is_charging": False})
        self.assertEqual(
            get_command("set_temperature").confirm_expect,
            {"climate_temp": EXPECT_TARGET})

    def test_expect_keys_match_confirm_fields(self):
        for command in all_commands():
            self.assertEqual(
                set(command.confirm_expect), set(command.confirm_fields),
                command.id)

    def test_unobservable_commands_have_empty_expect(self):
        for command_id in (
            "find_vehicle", "whistle", "double_flash",
            "open_trunk", "close_trunk", "start_vehicle",
        ):
            self.assertEqual(get_command(command_id).confirm_expect, {})

    def test_wire_confirm_fields_cover_stateful_fields(self):
        self.assertEqual(WIRE_CONFIRM_FIELDS["is_locked"],
                         ("lockStatus", "doorLockStatus"))
        self.assertEqual(WIRE_CONFIRM_FIELDS["is_climate_on"],
                         ("acStatus", "airConditionStatus"))
        self.assertEqual(WIRE_CONFIRM_FIELDS["climate_temp"],
                         ("acTemperature", "targetTemp"))
        self.assertEqual(WIRE_CONFIRM_FIELDS["is_charging"],
                         ("chargeStatus", "chargeState"))

    def test_wire_values_normalise_to_model_direction(self):
        self.assertIs(normalize_confirm_value("lockStatus", 1), True)
        self.assertIs(normalize_confirm_value("lockStatus", 0), False)
        self.assertIs(normalize_confirm_value("is_climate_on", "on"), True)
        self.assertIs(normalize_confirm_value("acStatus", 0), False)
        self.assertIs(normalize_confirm_value("chargeStatus", 1), True)
        self.assertIs(normalize_confirm_value("chargeStatus", 0), False)
        self.assertTrue(matches_expect("lockStatus", 1, True))
        self.assertFalse(matches_expect("lockStatus", 0, True))
        self.assertTrue(matches_expect("lockStatus", 0, False))

    def test_temperature_target_tolerance(self):
        self.assertTrue(matches_expect("climate_temp", 24.4, 24.0))
        self.assertTrue(matches_expect("climate_temp", 23.5, 24.0))
        self.assertFalse(matches_expect("climate_temp", 24.6, 24.0))
        # Unresolved sentinel never matches on presence alone.
        self.assertFalse(matches_expect("climate_temp", 24.0, EXPECT_TARGET))

    def test_default_command_def_has_empty_expect(self):
        self.assertEqual(CommandDef("lock").confirm_expect, {})


class TestClimateTemperatureParams(unittest.TestCase):
    def test_accepts_bounds_inclusively(self):
        self.assertEqual(
            climate_temperature_params(CLIMATE_MIN_TEMP),
            {"temperature": 16.0},
        )
        self.assertEqual(
            climate_temperature_params(CLIMATE_MAX_TEMP),
            {"temperature": 32.0},
        )

    def test_accepts_int_and_returns_float(self):
        params = climate_temperature_params(22)
        self.assertEqual(params, {"temperature": 22.0})
        self.assertIsInstance(params["temperature"], float)

    def test_out_of_range_is_refused_not_clamped(self):
        for temp in (15.9, 32.1, 0.0, -5.0, 100.0):
            with self.assertRaises(ValueError, msg=str(temp)):
                climate_temperature_params(temp)

    def test_non_finite_is_refused(self):
        for temp in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError, msg=str(temp)):
                climate_temperature_params(temp)

    def test_non_numeric_is_refused(self):
        for temp in (None, True, "warm"):
            with self.assertRaises(TypeError, msg=repr(temp)):
                climate_temperature_params(temp)  # type: ignore[arg-type]

    def test_alias_matches_route_name(self):
        self.assertIs(set_temperature_params, climate_temperature_params)

    def test_defaults(self):
        command = CommandDef("lock")
        self.assertTrue(command.mutating)
        self.assertEqual(command.confirm_fields, ())
        self.assertEqual(command.transport, "cloud")


if __name__ == "__main__":
    unittest.main()
