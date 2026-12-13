"""Tests for the adaptive sampling policy.

Pure logic: no clock, no sleep, no network. Jitter comes from seeded
:class:`random.Random` instances, so every expected value below can be
recomputed by hand from the seed.
"""

import random
import unittest

from xpengmate.sampler import (
    DEFAULT_CHARGING_FACTOR,
    JITTER_FRACTION,
    MAX_INTERVAL_S,
    MIN_INTERVAL_S,
    MODE_CHARGING,
    MODE_ERROR,
    MODE_IDLE,
    SamplingPolicy,
)

VIN_A = "CAR-A"
VIN_B = "CAR-B"


def _policy(base: float = 900.0, seed: int = 1) -> SamplingPolicy:
    return SamplingPolicy(base, rng=random.Random(seed))


class DeterminismTests(unittest.TestCase):
    def test_same_seed_same_sequence(self) -> None:
        a = _policy(seed=42)
        b = _policy(seed=42)
        seq_a = [a.next_interval(VIN_A) for _ in range(20)]
        seq_b = [b.next_interval(VIN_A) for _ in range(20)]
        self.assertEqual(seq_a, seq_b)

    def test_different_seed_different_sequence(self) -> None:
        a = _policy(seed=1)
        b = _policy(seed=2)
        seq_a = [a.next_interval(VIN_A) for _ in range(20)]
        seq_b = [b.next_interval(VIN_A) for _ in range(20)]
        self.assertNotEqual(seq_a, seq_b)


class JitterBoundTests(unittest.TestCase):
    def test_idle_interval_within_jitter_band(self) -> None:
        policy = _policy(base=900.0)
        policy.next_interval(VIN_A)  # consume the one-off phase offset
        for _ in range(500):
            value = policy.next_interval(VIN_A)
            self.assertGreaterEqual(value, 900.0 * (1 - JITTER_FRACTION))
            self.assertLessEqual(value, 900.0 * (1 + JITTER_FRACTION))

    def test_charging_interval_within_scaled_jitter_band(self) -> None:
        policy = _policy(base=900.0)
        policy.observe(MODE_CHARGING)
        policy.next_interval(VIN_A)
        expected = 900.0 * DEFAULT_CHARGING_FACTOR
        for _ in range(500):
            value = policy.next_interval(VIN_A)
            self.assertGreaterEqual(value, expected * (1 - JITTER_FRACTION))
            self.assertLessEqual(value, expected * (1 + JITTER_FRACTION))


class PhaseTests(unittest.TestCase):
    def test_phase_offset_stable_across_instances(self) -> None:
        first = _policy(seed=1).phase_offset(VIN_A)
        second = _policy(seed=999).phase_offset(VIN_A)
        self.assertEqual(first, second)

    def test_phase_offset_in_range(self) -> None:
        policy = _policy(base=900.0)
        for vin in (VIN_A, VIN_B, "X", "LSJ" + "9" * 14):
            phi = policy.phase_offset(vin)
            self.assertGreaterEqual(phi, 0.0)
            self.assertLess(phi, 900.0)

    def test_phase_offset_scales_with_base(self) -> None:
        small = SamplingPolicy(100.0).phase_offset(VIN_A)
        large = SamplingPolicy(1000.0).phase_offset(VIN_A)
        self.assertAlmostEqual(large, small * 10.0)

    def test_phase_applied_only_on_first_call(self) -> None:
        # Reference draws come from an identical rng, so the expected value is
        # recomputable: first call = base*(1+j1)+phi, later calls = base*(1+j2).
        ref = random.Random(5)
        policy = SamplingPolicy(900.0, rng=random.Random(5))
        phi = policy.phase_offset(VIN_A)
        first = policy.next_interval(VIN_A)
        second = policy.next_interval(VIN_A)
        self.assertAlmostEqual(first, 900.0 * (1 + ref.uniform(-0.1, 0.1)) + phi)
        self.assertAlmostEqual(second, 900.0 * (1 + ref.uniform(-0.1, 0.1)))


class ModeTransitionTests(unittest.TestCase):
    def test_starts_idle(self) -> None:
        self.assertEqual(_policy().mode, MODE_IDLE)

    def test_observe_charging_then_idle(self) -> None:
        policy = _policy()
        policy.observe(MODE_CHARGING)
        self.assertEqual(policy.mode, MODE_CHARGING)
        policy.observe(MODE_IDLE)
        self.assertEqual(policy.mode, MODE_IDLE)

    def test_observe_error_sets_mode(self) -> None:
        policy = _policy()
        policy.observe(MODE_ERROR)
        self.assertEqual(policy.mode, MODE_ERROR)

    def test_charging_is_denser_than_idle(self) -> None:
        idle = _policy(seed=3)
        charging = _policy(seed=3)
        charging.observe(MODE_CHARGING)
        idle.next_interval(VIN_A)
        charging.next_interval(VIN_A)
        self.assertLess(charging.next_interval(VIN_A), idle.next_interval(VIN_A))

    def test_unknown_state_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _policy().observe("driving")

    def test_observe_does_not_clear_backoff(self) -> None:
        policy = _policy()
        policy.accept_backoff(120.0)
        policy.observe(MODE_CHARGING)
        self.assertEqual(policy.backoff_floor, 120.0)


class BackoffTests(unittest.TestCase):
    def test_accept_backoff_never_shortens(self) -> None:
        policy = _policy()
        policy.accept_backoff(300.0)
        policy.accept_backoff(40.0)
        self.assertEqual(policy.backoff_floor, 300.0)

    def test_accept_backoff_lengthens(self) -> None:
        policy = _policy()
        policy.accept_backoff(30.0)
        policy.accept_backoff(90.0)
        self.assertEqual(policy.backoff_floor, 90.0)

    def test_backoff_floor_is_monotone_across_calls(self) -> None:
        policy = _policy()
        floors = []
        for seconds in (5.0, 3.0, 20.0, 1.0, 20.0, 60.0, 2.0):
            policy.accept_backoff(seconds)
            floors.append(policy.backoff_floor)
        self.assertEqual(floors, sorted(floors))

    def test_backoff_floor_applies_in_charging_mode(self) -> None:
        policy = _policy(base=900.0)
        policy.observe(MODE_CHARGING)
        policy.accept_backoff(500.0)
        for _ in range(50):
            self.assertGreaterEqual(policy.next_interval(VIN_A), 500.0)

    def test_backoff_floor_caps_at_max(self) -> None:
        policy = _policy()
        policy.accept_backoff(1e9)
        self.assertEqual(policy.backoff_floor, MAX_INTERVAL_S)
        self.assertEqual(policy.next_interval(VIN_A), MAX_INTERVAL_S)

    def test_accept_backoff_rejects_invalid(self) -> None:
        policy = _policy()
        for bad in (-1.0, float("nan"), float("inf"), True, "10"):
            with self.assertRaises(ValueError):
                policy.accept_backoff(bad)  # type: ignore[arg-type]

    def test_reset_clears_floor(self) -> None:
        policy = _policy(base=900.0)
        policy.accept_backoff(500.0)
        policy.reset_backoff()
        self.assertEqual(policy.backoff_floor, 0.0)
        policy.next_interval(VIN_A)  # consume the first-call phase offset
        self.assertLessEqual(policy.next_interval(VIN_A), 900.0 * 1.1)


class BaseBoundaryTests(unittest.TestCase):
    def test_min_and_max_base_accepted(self) -> None:
        SamplingPolicy(MIN_INTERVAL_S)
        SamplingPolicy(MAX_INTERVAL_S)

    def test_base_below_min_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SamplingPolicy(MIN_INTERVAL_S - 0.001)

    def test_base_above_max_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SamplingPolicy(MAX_INTERVAL_S + 0.001)

    def test_non_finite_or_bool_base_rejected(self) -> None:
        for bad in (float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                SamplingPolicy(bad)  # type: ignore[arg-type]

    def test_small_base_charging_clamped_to_min(self) -> None:
        policy = SamplingPolicy(MIN_INTERVAL_S, rng=random.Random(0))
        policy.observe(MODE_CHARGING)
        for _ in range(100):
            value = policy.next_interval(VIN_A)
            self.assertGreaterEqual(value, MIN_INTERVAL_S)
            self.assertLessEqual(value, MAX_INTERVAL_S)

    def test_max_base_stays_within_bounds(self) -> None:
        policy = SamplingPolicy(MAX_INTERVAL_S, rng=random.Random(0))
        for _ in range(100):
            value = policy.next_interval(VIN_A)
            self.assertGreaterEqual(value, MIN_INTERVAL_S)
            self.assertLessEqual(value, MAX_INTERVAL_S)

    def test_invalid_charging_factor_rejected(self) -> None:
        for bad in (0.0, -0.5, 1.5):
            with self.assertRaises(ValueError):
                SamplingPolicy(900.0, charging_factor=bad)


class DualVinIsolationTests(unittest.TestCase):
    def test_phases_differ_between_vins(self) -> None:
        policy = _policy(base=900.0)
        self.assertNotEqual(policy.phase_offset(VIN_A), policy.phase_offset(VIN_B))

    def test_each_vin_gets_its_own_first_phase(self) -> None:
        # One policy, two VINs: B's first call must carry B's phase, not A's
        # phase having been consumed by the earlier A call.
        ref = random.Random(11)
        policy = SamplingPolicy(900.0, rng=random.Random(11))
        phi_a = policy.phase_offset(VIN_A)
        phi_b = policy.phase_offset(VIN_B)
        a_first = policy.next_interval(VIN_A)
        b_first = policy.next_interval(VIN_B)
        self.assertAlmostEqual(a_first, 900.0 * (1 + ref.uniform(-0.1, 0.1)) + phi_a)
        self.assertAlmostEqual(b_first, 900.0 * (1 + ref.uniform(-0.1, 0.1)) + phi_b)

    def test_separate_instances_do_not_share_backoff_or_mode(self) -> None:
        a = _policy(base=900.0, seed=1)
        b = _policy(base=900.0, seed=1)
        a.observe(MODE_CHARGING)
        a.accept_backoff(400.0)
        self.assertEqual(b.mode, MODE_IDLE)
        self.assertEqual(b.backoff_floor, 0.0)

    def test_empty_vin_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _policy().next_interval("")


if __name__ == "__main__":
    unittest.main()
