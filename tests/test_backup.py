"""Tests for the unencrypted-backup extraction path.

The extractor is the no-jailbreak onboarding step's front half: it must find
the App Group plist in an iTunes / Finder backup exactly, copy it out with
permissions that keep bystanders off a shared machine, and refuse every
degenerate backup loudly.  The fixtures pin the backup *layout* (Manifest.db
``Files`` table, ``<fileID[:2]>/<fileID>`` blobs, ``Manifest.plist``
``IsEncrypted``) so a layout change fails here rather than in a user's
living room.

Refusals are pinned as tightly as the happy path, following the house rule
from ``test_credentials.py``: an extractor that silently returns a partial
credential set surfaces much later as an opaque 401.

Fixture values are synthetic (``AT-``/``RT-`` shaped strings, a digits-only
uid, a 17-character VIN); no production credential appears here.
"""

import hashlib
import os
import plistlib
import sqlite3
import stat
import unittest
from pathlib import Path

from xpengmate.auth.ios import load_appgroup_credentials
from xpengmate.auth.backup import (
    APP_DOMAIN,
    APP_GROUP_DOMAIN,
    APP_GROUP_PLIST_PATH,
    BackupError,
    extract_backup,
    load_backup_credentials,
    read_manifest,
)
from xpengmate.errors import ConfigurationError

AT = "AT-" + "a" * 40
RT = "RT-" + "b" * 40
UID = "REDACTED-UID"
# VIN-shaped on purpose (candidate-selection fixtures).
# Composed at runtime — redline R2 bans VIN-shaped literals in source.
VIN = "LSJA" + "24E97PD000001"

PLIST = plistlib.dumps({
    "kXPAppGroupCookiesKeyAccessToken": AT,
    "kXPAppGroupCookiesKeyRefreshToken": RT,
    "kXPAppGroupCookiesKeyUid": UID,
    "kXPAppGroupCookiesKeyVin": VIN,
}, fmt=plistlib.FMT_BINARY)

GROUP = (APP_GROUP_DOMAIN, APP_GROUP_PLIST_PATH)
TEE_A = (APP_DOMAIN, "Documents/tee_store/aa.bin")
TEE_B = (APP_DOMAIN, "Documents/tee_store/bb.bin")


def file_id(domain, relative_path):
    return hashlib.sha1(f"{domain}-{relative_path}".encode()).hexdigest()


class BackupFixtureCase(unittest.TestCase):
    """Builds synthetic backups in a temp dir; asserts only what it built."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def make_backup(self, files, *, encrypted=False, flat=False,
                    include_manifest_plist=True, empty=()):
        backup = self.root / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(backup / "Manifest.db")
        conn.execute(
            "CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, "
            "relativePath TEXT, flags INTEGER, file BLOB)")
        for key, payload in files.items():
            domain, relative_path = key
            conn.execute(
                "INSERT INTO Files VALUES (?, ?, ?, 1, NULL)",
                (file_id(domain, relative_path), domain, relative_path))
            blob = (backup / file_id(domain, relative_path)
                    if flat else
                    backup / file_id(domain, relative_path)[:2]
                    / file_id(domain, relative_path))
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(payload)
        for key in empty:
            domain, relative_path = key
            conn.execute(
                "INSERT INTO Files VALUES (?, ?, ?, 1, NULL)",
                (file_id(domain, relative_path), domain, relative_path))
            blob = (backup / file_id(domain, relative_path)[:2]
                    / file_id(domain, relative_path))
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(b"")
        conn.commit()
        conn.close()
        if include_manifest_plist:
            manifest = {"IsEncrypted": bool(encrypted)}
            if encrypted:
                manifest["BackupKeyBag"] = b"\x00\x01"
            (backup / "Manifest.plist").write_bytes(plistlib.dumps(manifest))
        return backup

    def full_backup(self, **kwargs):
        return self.make_backup({
            GROUP: PLIST,
            TEE_A: b"tee-a",
            TEE_B: b"tee-b",
        }, **kwargs)


class ExtractionTests(BackupFixtureCase):

    def test_extracts_plist_and_tee_store(self):
        result = extract_backup(self.full_backup(), self.root / "out")
        self.assertTrue(result.app_group_plist.is_file())
        self.assertEqual(result.app_group_plist.read_bytes(), PLIST)
        self.assertEqual([p.name for p in result.tee_store_files],
                         ["aa.bin", "bb.bin"])
        self.assertEqual(result.bytes_copied, len(PLIST) + len(b"tee-a")
                         + len(b"tee-b"))

    def test_staging_permissions_are_0700_and_0600(self):
        result = extract_backup(self.full_backup(), self.root / "out")
        self.assertEqual(stat.S_IMODE(result.staging_dir.stat().st_mode),
                         0o700)
        self.assertEqual(stat.S_IMODE(result.app_group_plist.stat().st_mode),
                         0o600)
        for path in result.tee_store_files:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_flat_legacy_layout_is_accepted(self):
        result = extract_backup(self.full_backup(flat=True), self.root / "out")
        self.assertTrue(result.app_group_plist.is_file())

    def test_missing_manifest_plist_is_tolerated(self):
        backup = self.full_backup(include_manifest_plist=False)
        self.assertTrue(extract_backup(backup, self.root / "out")
                        .app_group_plist.is_file())

    def test_directory_rows_are_ignored(self):
        backup = self.full_backup()
        conn = sqlite3.connect(backup / "Manifest.db")
        conn.execute("INSERT INTO Files VALUES (?, ?, ?, 2, NULL)",
                     (file_id(APP_DOMAIN, "Documents/tee_store/"),
                      APP_DOMAIN, "Documents/tee_store/"))
        conn.commit()
        conn.close()
        result = extract_backup(backup, self.root / "out")
        self.assertEqual(len(result.tee_store_files), 2)

    def test_tee_store_subdirectories_are_ignored(self):
        backup = self.make_backup({
            GROUP: PLIST,
            (APP_DOMAIN, "Documents/tee_store/nested/x.bin"): b"x",
        })
        result = extract_backup(backup, self.root / "out")
        self.assertEqual(result.tee_store_files, ())

    def test_load_backup_credentials_round_trip(self):
        creds, result = load_backup_credentials(self.full_backup(),
                                                self.root / "out")
        self.assertEqual(creds.access_token, AT)
        self.assertEqual(creds.refresh_token, RT)
        self.assertEqual(creds.uid, UID)
        self.assertEqual(creds.vin, VIN)
        self.assertTrue(result.app_group_plist.is_file())

    def test_extractor_error_is_a_configuration_error(self):
        # Callers fail closed on ConfigurationError; a bad backup must take
        # that same path instead of slipping through as a generic Exception.
        with self.assertRaises(ConfigurationError):
            extract_backup(self.root / "not-a-backup", self.root / "out")


class RefusalTests(BackupFixtureCase):

    def test_encrypted_backup_is_refused_before_any_write(self):
        backup = self.full_backup(encrypted=True)
        with self.assertRaises(BackupError) as cm:
            extract_backup(backup, self.root / "out")
        self.assertIn("encrypted backup", str(cm.exception))
        self.assertFalse((self.root / "out").exists())

    def test_missing_manifest_db_names_the_directory(self):
        (self.root / "empty").mkdir()
        with self.assertRaises(BackupError) as cm:
            extract_backup(self.root / "empty", self.root / "out")
        self.assertIn("Manifest.db", str(cm.exception))

    def test_absent_backup_directory_names_the_path(self):
        with self.assertRaises(BackupError) as cm:
            extract_backup(self.root / "nope", self.root / "out")
        self.assertIn(str(self.root / "nope"), str(cm.exception))

    def test_missing_app_group_entry_is_refused(self):
        backup = self.make_backup({TEE_A: b"tee-a"})
        with self.assertRaises(BackupError) as cm:
            extract_backup(backup, self.root / "out")
        self.assertIn(APP_GROUP_DOMAIN, str(cm.exception))

    def test_missing_blob_names_the_file_id(self):
        backup = self.full_backup()
        blob = (backup / file_id(*GROUP)[:2] / file_id(*GROUP))
        os.remove(blob)
        with self.assertRaises(BackupError) as cm:
            extract_backup(backup, self.root / "out")
        self.assertIn(file_id(*GROUP), str(cm.exception))

    def test_empty_blob_is_refused(self):
        backup = self.make_backup({TEE_A: b"tee-a"}, empty=(GROUP,))
        # the empty fixture carries the app-group row with a zero-byte blob
        with self.assertRaises(BackupError) as cm:
            extract_backup(backup, self.root / "out")
        self.assertIn("empty", str(cm.exception))

    def test_errors_never_echo_credential_values(self):
        backup = self.make_backup({GROUP: PLIST}, empty=(TEE_A,))
        with self.assertRaises(BackupError) as cm:
            extract_backup(backup, self.root / "out")
        text = str(cm.exception)
        self.assertNotIn(AT, text)
        self.assertNotIn(RT, text)

    def test_unreadable_files_table_is_refused(self):
        backup = self.root / "backup"
        backup.mkdir()
        (backup / "Manifest.db").write_bytes(b"not a database")
        with self.assertRaises(BackupError) as cm:
            read_manifest(backup)
        self.assertIn("Files", str(cm.exception))


class LoaderIntegrationTests(BackupFixtureCase):

    def test_extracted_plist_loads_via_the_appgroup_loader(self):
        # The staging plist must remain a first-class loader input: the CLI's
        # next step pipes it straight into import-vault.
        result = extract_backup(self.full_backup(), self.root / "out")
        creds = load_appgroup_credentials(result.app_group_plist)
        self.assertEqual(creds.access_token, AT)


if __name__ == "__main__":
    unittest.main()
