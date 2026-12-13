"""Tests for the encrypted credential Vault (``xpengmate.vault``).

Every credential here is synthetic: invented tokens, a placeholder VIN, a
placeholder device id and freshly generated master keys. No extracted device
material is used as a fixture, so a failing assertion cannot print a real
credential.

Design references: ``02-凭据获取与生命周期.md`` §4.1 (AEAD record, external
master key, deletion) and ``03-风险与合规红线.md`` §5 items 1-4.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import secrets
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xpengmate.auth import ENV_AUTH, load_credentials
from xpengmate.authz import SecretKeyPool
from xpengmate.credentials import Credentials
from xpengmate.errors import ConfigurationError, DecryptionError
from xpengmate.vault import (
    CIPHER,
    ENV_VAULT_DIR,
    ENV_VAULT_KEY,
    ENV_VAULT_KEY_FILE,
    ENV_VAULT_PROFILE,
    FORMAT,
    STATUS_NEEDS_REAUTH,
    STATUS_OK,
    SUFFIX,
    VERSION,
    Vault,
    VaultDecryptError,
    VaultError,
    VaultFormatError,
    VaultKeyError,
    VaultProfileError,
    VaultRecord,
)

# Synthetic fixtures, shaped like the real fields and carrying no real value.
SYNTH_ACCESS = "SYNTH-ACCESS-TOKEN-0001"
SYNTH_REFRESH = "SYNTH-REFRESH-TOKEN-0002"
SYNTH_APP_SECRET = "SYNTH-APP-SECRET-0003"
SYNTH_UID = "SYNTH-UID-0004"
SYNTH_VIN = "SYNTHVIN000000001"
SYNTH_DEVICE = "SYNTH-DEVICE-0006"
SYNTH_MQTT = "SYNTH-MQTT-ACCOUNT-0005"
SYNTH_APP_ID = "synthetic.app"
SYNTH_TEE_KEYS = (b"SYNTH-TEE-KEY-01", b"SYNTH-TEE-KEY-02")


def make_credentials(*, tee: bool = True) -> Credentials:
    return Credentials(
        access_token=SYNTH_ACCESS,
        refresh_token=SYNTH_REFRESH,
        uid=SYNTH_UID,
        vin=SYNTH_VIN,
        app_id=SYNTH_APP_ID,
        app_name="SYNTHETIC",
        app_secret=SYNTH_APP_SECRET,
        device_id=SYNTH_DEVICE,
        encryption_type="SYNTH-ENC",
        tee_id="SYNTH-TEE-ID",
        magic_number="XA",
        mqtt_account=SYNTH_MQTT,
        expires_at=1900000000.5,
        degraded=["synthetic-risk-header"],
        _tee_pool=SecretKeyPool(SYNTH_TEE_KEYS) if tee else None,
        _tee_id_authoritative=True,
        source="synthetic-test-fixture",
    )


def snapshot(creds: Credentials) -> dict:
    """Every persisted field, with the TEE pool reduced to its ordered keys."""
    values = {f.name: getattr(creds, f.name)
              for f in dataclasses.fields(Credentials) if f.name != "_tee_pool"}
    pool = creds._tee_pool
    values["tee_keys"] = None if pool is None else tuple(bytes(k) for k in pool.keys)
    return values


class VaultTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault_dir = self.root / "vault"
        self.key_hex = secrets.token_hex(32)
        self.env = {ENV_VAULT_KEY: self.key_hex}
        self.vault = Vault.from_environ(self.vault_dir, environ=self.env)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def record_path(self, profile: str = "default") -> Path:
        return self.vault_dir / f"{profile}{SUFFIX}"

    def record_names(self):
        return sorted(p.name for p in self.vault_dir.iterdir())


class RoundTripTests(VaultTestCase):
    def test_round_trip_keeps_every_field_and_the_tee_pool(self):
        original = make_credentials()
        self.vault.save("default", original)
        self.assertEqual(snapshot(self.vault.load("default")), snapshot(original))

    def test_tee_pool_keys_survive_in_order(self):
        self.vault.save("default", make_credentials())
        loaded = self.vault.load("default")
        self.assertEqual(tuple(bytes(k) for k in loaded._tee_pool.keys),
                         SYNTH_TEE_KEYS)

    def test_absent_tee_pool_round_trips_as_absent(self):
        self.vault.save("default", make_credentials(tee=False))
        self.assertIsNone(self.vault.load("default")._tee_pool)

    def test_status_is_stored_and_returned(self):
        self.vault.save("default", make_credentials(), STATUS_NEEDS_REAUTH)
        record = self.vault.read("default")
        self.assertIsInstance(record, VaultRecord)
        self.assertEqual(record.profile, "default")
        self.assertEqual(record.status, STATUS_NEEDS_REAUTH)

    def test_status_defaults_to_ok(self):
        self.vault.save("default", make_credentials())
        self.assertEqual(self.vault.read("default").status, STATUS_OK)

    def test_unknown_status_is_refused_before_writing(self):
        with self.assertRaises(VaultError):
            self.vault.save("default", make_credentials(), "bogus")
        self.assertFalse(self.record_path().exists())

    def test_empty_tee_pool_is_refused_not_silently_dropped(self):
        creds = make_credentials()
        creds._tee_pool = SecretKeyPool(())
        with self.assertRaises(VaultError):
            self.vault.save("default", creds)
        self.assertFalse(self.record_path().exists())


class MasterKeyTests(VaultTestCase):
    def test_wrong_key_is_refused_with_decrypt_error(self):
        self.vault.save("default", make_credentials())
        other = Vault.from_environ(
            self.vault_dir, environ={ENV_VAULT_KEY: secrets.token_hex(32)})
        with self.assertRaises(VaultDecryptError) as ctx:
            other.load("default")
        self.assertIsInstance(ctx.exception, DecryptionError)

    def test_missing_key_is_an_explicit_error(self):
        with self.assertRaises(VaultKeyError) as ctx:
            Vault.from_environ(self.vault_dir, environ={})
        self.assertIn(ENV_VAULT_KEY, str(ctx.exception))
        self.assertIsInstance(ctx.exception, ConfigurationError)

    def test_missing_directory_is_an_explicit_error(self):
        with self.assertRaises(VaultError):
            Vault.from_environ(environ=self.env)

    def test_malformed_or_wrong_length_keys_are_refused(self):
        bad_values = (
            "not-a-key",
            secrets.token_hex(31),
            base64.b64encode(os.urandom(16)).decode("ascii"),
        )
        for value in bad_values:
            with self.subTest(length=len(value)):
                with self.assertRaises(VaultKeyError):
                    Vault.from_environ(self.vault_dir,
                                       environ={ENV_VAULT_KEY: value})

    def test_base64_key_is_accepted(self):
        key = os.urandom(32)
        encoded = base64.b64encode(key).decode("ascii")
        Vault.from_environ(self.vault_dir, environ={ENV_VAULT_KEY: encoded}) \
            .save("default", make_credentials())
        loaded = Vault.from_environ(self.vault_dir,
                                    environ={ENV_VAULT_KEY: encoded}).load("default")
        self.assertEqual(loaded.app_id, SYNTH_APP_ID)

    def test_key_file_outside_vault_directory_is_used(self):
        key_path = self.root / "keys" / "vault.key"
        key_path.parent.mkdir()
        key_path.write_text(self.key_hex + "\n", encoding="utf-8")
        key_path.chmod(0o600)
        vault = Vault.from_environ(self.vault_dir,
                                   environ={ENV_VAULT_KEY_FILE: str(key_path)})
        self.assertEqual(vault.key_source, "file")
        vault.save("default", make_credentials())
        self.assertEqual(vault.load("default").app_id, SYNTH_APP_ID)

    def test_world_readable_key_file_is_refused(self):
        key_path = self.root / "keys" / "loose.key"
        key_path.parent.mkdir(exist_ok=True)
        key_path.write_text(self.key_hex + "\n", encoding="utf-8")
        key_path.chmod(0o644)
        with self.assertRaises(VaultKeyError):
            Vault.from_environ(self.vault_dir,
                               environ={ENV_VAULT_KEY_FILE: str(key_path)})

    def test_key_file_inside_vault_directory_is_refused(self):
        self.vault_dir.mkdir()
        key_path = self.vault_dir / "vault.key"
        key_path.write_text(self.key_hex, encoding="utf-8")
        with self.assertRaises(VaultKeyError):
            Vault.from_environ(self.vault_dir,
                               environ={ENV_VAULT_KEY_FILE: str(key_path)})

    def test_missing_key_file_is_an_explicit_error(self):
        with self.assertRaises(VaultKeyError):
            Vault.from_environ(self.vault_dir, environ={
                ENV_VAULT_KEY_FILE: str(self.root / "absent.key")})

    def test_inline_and_file_key_together_are_refused(self):
        key_path = self.root / "vault.key"
        key_path.write_text(self.key_hex, encoding="utf-8")
        with self.assertRaises(VaultKeyError):
            Vault.from_environ(self.vault_dir, environ={
                ENV_VAULT_KEY: self.key_hex,
                ENV_VAULT_KEY_FILE: str(key_path)})


class OnDiskFormatTests(VaultTestCase):
    def test_ciphertext_file_contains_no_plaintext_bytes(self):
        self.vault.save("default", make_credentials())
        raw = self.record_path().read_bytes()
        needles = [s.encode("utf-8") for s in (
            SYNTH_ACCESS, SYNTH_REFRESH, SYNTH_APP_SECRET, SYNTH_UID,
            SYNTH_VIN, SYNTH_DEVICE, SYNTH_MQTT)]
        for key in SYNTH_TEE_KEYS:
            needles.append(key)
            needles.append(base64.b64encode(key))
        for needle in needles:
            self.assertFalse(needle in raw,
                             "a plaintext field or key appears in the sealed file")

    def test_envelope_declares_format_version_and_cipher(self):
        self.vault.save("default", make_credentials())
        envelope = json.loads(self.record_path().read_text(encoding="utf-8"))
        self.assertEqual(envelope["format"], FORMAT)
        self.assertEqual(envelope["version"], VERSION)
        self.assertEqual(envelope["cipher"], CIPHER)

    def test_each_save_uses_a_fresh_nonce(self):
        self.vault.save("default", make_credentials())
        first = json.loads(self.record_path().read_text(encoding="utf-8"))
        self.vault.save("default", make_credentials())
        second = json.loads(self.record_path().read_text(encoding="utf-8"))
        self.assertNotEqual(first["nonce"], second["nonce"])
        self.assertNotEqual(first["ciphertext"], second["ciphertext"])

    def test_unsupported_format_version_is_refused(self):
        self.vault.save("default", make_credentials())
        envelope = json.loads(self.record_path().read_text(encoding="utf-8"))
        envelope["version"] = VERSION + 1
        self.record_path().write_text(json.dumps(envelope), encoding="utf-8")
        with self.assertRaises(VaultFormatError) as ctx:
            self.vault.load("default")
        self.assertIn(str(VERSION + 1), str(ctx.exception))

    def test_foreign_file_is_refused(self):
        self.vault_dir.mkdir()
        self.record_path().write_text('{"format": "some-other-tool"}',
                                      encoding="utf-8")
        with self.assertRaises(VaultFormatError):
            self.vault.load("default")

    def test_tampered_ciphertext_is_refused(self):
        self.vault.save("default", make_credentials())
        envelope = json.loads(self.record_path().read_text(encoding="utf-8"))
        sealed = bytearray(base64.b64decode(envelope["ciphertext"]))
        sealed[0] ^= 0x01
        envelope["ciphertext"] = base64.b64encode(bytes(sealed)).decode("ascii")
        self.record_path().write_text(json.dumps(envelope), encoding="utf-8")
        with self.assertRaises(VaultDecryptError):
            self.vault.load("default")

    def test_renamed_record_does_not_open_under_another_profile(self):
        self.vault.save("default", make_credentials())
        (self.vault_dir / f"other{SUFFIX}").write_bytes(
            self.record_path().read_bytes())
        with self.assertRaises(VaultDecryptError):
            self.vault.load("other")


class AtomicWriteTests(VaultTestCase):
    def test_record_file_is_mode_0600_and_stays_so_on_replace(self):
        self.vault.save("default", make_credentials())
        self.assertEqual(stat.S_IMODE(os.stat(self.record_path()).st_mode), 0o600)
        self.vault.save("default", make_credentials())
        self.assertEqual(stat.S_IMODE(os.stat(self.record_path()).st_mode), 0o600)

    def test_successful_save_leaves_no_temporary_files(self):
        self.vault.save("default", make_credentials())
        self.vault.save("default", make_credentials())
        self.assertEqual(self.record_names(), [f"default{SUFFIX}"])

    def test_failed_replace_keeps_previous_record_intact(self):
        self.vault.save("default", make_credentials())
        replacement = make_credentials()
        replacement.app_id = "synthetic.replacement"
        with mock.patch("xpengmate.vault.os.replace",
                        side_effect=OSError("simulated interruption")):
            with self.assertRaises(OSError):
                self.vault.save("default", replacement)
        self.assertEqual(self.vault.load("default").app_id, SYNTH_APP_ID)
        self.assertEqual(self.record_names(), [f"default{SUFFIX}"])


class ProfileTests(VaultTestCase):
    def test_delete_makes_load_fail(self):
        self.vault.save("default", make_credentials())
        self.vault.delete_profile("default")
        self.assertFalse(self.record_path().exists())
        with self.assertRaises(VaultProfileError):
            self.vault.load("default")
        with self.assertRaises(VaultProfileError):
            self.vault.delete_profile("default")

    def test_delete_leaves_other_profiles_readable(self):
        self.vault.save("alpha", make_credentials())
        self.vault.save("beta", make_credentials())
        self.vault.delete_profile("alpha")
        self.assertEqual(self.vault.load("beta").app_id, SYNTH_APP_ID)

    def test_list_profiles_returns_only_records(self):
        self.vault.save("alpha", make_credentials())
        self.vault.save("beta", make_credentials())
        self.vault_dir.mkdir(exist_ok=True)
        (self.vault_dir / "notes.txt").write_text("not a record", encoding="utf-8")
        (self.vault_dir / ".alpha.xpvault.123.tmp").write_text(
            "leftover", encoding="utf-8")
        self.assertEqual(self.vault.list_profiles(), ["alpha", "beta"])

    def test_list_profiles_on_missing_directory_is_empty(self):
        self.assertEqual(self.vault.list_profiles(), [])

    def test_invalid_profile_names_are_refused_and_write_nothing(self):
        for index, name in enumerate(("../escape", "a/b", "", ".hidden", "x" * 65)):
            with self.subTest(index=index):
                with self.assertRaises(VaultProfileError):
                    self.vault.save(name, make_credentials())
        self.assertFalse((self.root / f"escape{SUFFIX}").exists())


class RedactionTests(VaultTestCase):
    def test_repr_of_vault_holds_no_key_material(self):
        text = repr(self.vault)
        self.assertNotIn(self.key_hex, text)
        self.assertIn("env", text)

    def test_repr_of_loaded_record_holds_no_tokens_or_keys(self):
        self.vault.save("default", make_credentials())
        text = repr(self.vault.read("default"))
        for secret in (SYNTH_ACCESS, SYNTH_REFRESH, SYNTH_APP_SECRET,
                       SYNTH_TEE_KEYS[0].decode("ascii"),
                       SYNTH_TEE_KEYS[1].decode("ascii")):
            self.assertNotIn(secret, text)
        self.assertNotIn(SYNTH_VIN, text)
        self.assertIn("status='ok'", text)

    def test_error_messages_carry_no_secret_material(self):
        self.vault.save("default", make_credentials())
        other = Vault.from_environ(
            self.vault_dir, environ={ENV_VAULT_KEY: secrets.token_hex(32)})
        failing = (
            lambda: other.load("default"),
            lambda: Vault.from_environ(self.vault_dir,
                                       environ={ENV_VAULT_KEY: "zz"}),
            lambda: self.vault.load("missing"),
        )
        for action in failing:
            with self.assertRaises(VaultError) as ctx:
                action()
            text = str(ctx.exception)
            for secret in (SYNTH_ACCESS, SYNTH_REFRESH, SYNTH_APP_SECRET,
                           self.key_hex):
                self.assertNotIn(secret, text)


class AuthDispatchTests(VaultTestCase):
    def _env(self, profile: str = "") -> dict:
        env = {ENV_AUTH: "vault", ENV_VAULT_DIR: str(self.vault_dir),
               ENV_VAULT_KEY: self.key_hex}
        if profile:
            env[ENV_VAULT_PROFILE] = profile
        return env

    def test_xpeng_auth_vault_reads_the_named_profile(self):
        self.vault.save("garage", make_credentials())
        creds = load_credentials(None, environ=self._env("garage"))
        self.assertEqual(creds.access_token, SYNTH_ACCESS)

    def test_vault_profile_defaults_to_default(self):
        self.vault.save("default", make_credentials())
        creds = load_credentials(None, environ=self._env())
        self.assertEqual(creds.uid, SYNTH_UID)

    def test_vault_source_refuses_a_credentials_file(self):
        self.vault.save("default", make_credentials())
        with self.assertRaises(ConfigurationError):
            load_credentials(self.root / "creds.json", environ=self._env())

    def test_no_path_without_vault_is_still_refused(self):
        with self.assertRaises(ConfigurationError):
            load_credentials(None, environ={})


if __name__ == "__main__":
    unittest.main()
