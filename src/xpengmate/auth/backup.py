"""Extract XPeng credentials from an unencrypted iTunes / Finder backup.

The no-jailbreak onboarding path relies on the fact that an app-group
container without backup exclusion lands in a standard local device backup.
This module turns that into a repeatable offline step:

    backup dir --Manifest.db--> staging (0700/0600)
        +- App Group plist --auth.ios.load_appgroup_credentials--> Credentials
        +- Documents/tee_store/*  (XP-Ptoken material, analysis input)

Phase 1 scope, deliberately:

* **Unencrypted backups only.**  An encrypted backup keeps every file blob
  under the backup keybag (per-file keys derived from the backup password);
  parsing ``BackupKeyBag`` is a separate deliverable.  Encrypted backups are
  refused with an actionable message instead of being half-extracted.
* The App Group plist is the only credential source here; ``tee_store``
  files are extracted for later analysis but are not loader inputs.
* No network.  No credential value is ever logged, repr'd or placed in an
  error message.

The staging tree is created 0700 with files 0600 so a shared machine cannot
read the extracted material.  The caller is expected to seal it into a Vault
profile (``xpengmate import-vault --credentials <staging>/…plist``) and then
remove the staging copy.

Backup layout relied on (the standard iTunes / Finder layout; pinned by the
fixtures in ``tests/test_backup.py``):

* ``Manifest.db`` is an SQLite database whose ``Files`` table maps
  ``(domain, relativePath)`` to ``fileID``.
* A file's bytes live at ``<backup>/<fileID[:2]>/<fileID>``; backups written
  by older iTunes stored them flat at ``<backup>/<fileID>`` (still accepted).
* ``Manifest.plist`` carries ``IsEncrypted`` and, when encrypted, a
  ``BackupKeyBag``.
"""

from __future__ import annotations

import plistlib
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple, Union

from ..errors import ConfigurationError
from .ios import load_appgroup_credentials

__all__ = [
    "APP_DOMAIN",
    "APP_GROUP_DOMAIN",
    "APP_GROUP_PLIST_PATH",
    "TEE_STORE_PREFIX",
    "BackupError",
    "ExtractResult",
    "ManifestEntry",
    "extract_backup",
    "load_backup_credentials",
    "read_manifest",
]

#: The app-group preferences domain (``group.xiaopeng.cookie``; matches the
#: ``kXPAppGroupCookiesKey*`` contract in :mod:`xpengmate.credentials`).
APP_GROUP_DOMAIN = "AppDomainGroup-group.xiaopeng.cookie"
APP_GROUP_PLIST_PATH = "Library/Preferences/group.xiaopeng.cookie.plist"

#: The app's own container domain (``AppDomain-<bundle id>``).
APP_DOMAIN = "AppDomain-com.xiaopeng.XiaoPengQiChe"

#: ``Documents/tee_store/`` inside the app container holds NSKeyedArchiver blobs.
TEE_STORE_PREFIX = "Documents/tee_store/"


class BackupError(ConfigurationError):
    """A backup cannot yield the expected material.

    Subclass of :class:`~xpengmate.errors.ConfigurationError` so callers that
    already fail closed on configuration problems (the CLI, the importer)
    treat a bad backup the same way: loud, before anything is written.
    """


@dataclass(frozen=True)
class ManifestEntry:
    """One row of ``Manifest.db``'s ``Files`` table."""

    file_id: str
    domain: str
    relative_path: str
    flags: int

    @property
    def is_file(self) -> bool:
        # flags: 1 = file, 2 = directory, 4 = symbolic link.
        return bool(self.flags & 1)


@dataclass
class ExtractResult:
    """Where the extracted material landed.

    Carries paths and counts only — never a credential value.
    """

    staging_dir: Path
    app_group_plist: Path
    tee_store_files: Tuple[Path, ...] = ()
    bytes_copied: int = 0
    source_backup: str = field(default="", repr=False)


def _require_backup_dir(backup_dir: Path) -> None:
    if not backup_dir.is_dir():
        raise BackupError(f"backup directory does not exist: {backup_dir}")
    if not (backup_dir / "Manifest.db").is_file():
        raise BackupError(
            f"{backup_dir} is not an iTunes/Finder backup directory: "
            "Manifest.db is missing. Pass the per-device backup folder "
            "(the one containing Manifest.db), not its parent.")


def assert_unencrypted(backup_dir: Union[str, Path]) -> None:
    """Fail closed on encrypted backups; their blobs need the keybag."""
    backup_dir = Path(backup_dir)
    manifest_plist = backup_dir / "Manifest.plist"
    if not manifest_plist.is_file():
        # A missing Manifest.plist is tolerated: some partial copies carry
        # only Manifest.db, and an unencrypted layout is then still readable.
        return
    try:
        with open(manifest_plist, "rb") as fh:
            data = plistlib.load(fh)
    except Exception as exc:  # noqa: BLE001 - rethrown as the module error
        raise BackupError(f"cannot parse {manifest_plist}: {exc}") from exc
    if isinstance(data, dict) and (
            data.get("IsEncrypted") or "BackupKeyBag" in data):
        raise BackupError(
            f"{backup_dir} is an encrypted backup: its file blobs are "
            "wrapped under the backup keybag and Phase 1 does not unwrap "
            "them. Take an unencrypted backup (Finder: uncheck 'Encrypt "
            "local backup'), or use the jailbreak direct-read route.")


def read_manifest(backup_dir: Union[str, Path]) -> List[ManifestEntry]:
    """Return every file row of ``Manifest.db``, oldest domain first."""
    backup_dir = Path(backup_dir)
    _require_backup_dir(backup_dir)
    uri = (backup_dir / "Manifest.db").as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise BackupError(f"cannot open {backup_dir / 'Manifest.db'}: {exc}"
                          ) from exc
    try:
        rows = conn.execute(
            "SELECT fileID, domain, relativePath, flags FROM Files").fetchall()
    except sqlite3.Error as exc:
        raise BackupError(
            f"{backup_dir / 'Manifest.db'} has no usable Files table: {exc}"
        ) from exc
    finally:
        conn.close()
    return [ManifestEntry(file_id=str(r[0]), domain=str(r[1]),
                          relative_path=str(r[2]), flags=int(r[3]))
            for r in rows]


def _find(entries: List[ManifestEntry], domain: str,
          relative_path: str) -> Optional[ManifestEntry]:
    for entry in entries:
        if (entry.is_file and entry.domain == domain
                and entry.relative_path == relative_path):
            return entry
    return None


def _blob_path(backup_dir: Path, file_id: str) -> Path:
    if not file_id or len(file_id) != 40 or any(c not in "0123456789abcdefABCDEF" for c in file_id):
        raise BackupError(f"invalid backup fileID format: {file_id!r}")
    root_resolved = backup_dir.resolve()
    nested = backup_dir / file_id[:2] / file_id
    if nested.is_file() and nested.resolve().is_relative_to(root_resolved):
        return nested
    flat = backup_dir / file_id
    if flat.is_file() and flat.resolve().is_relative_to(root_resolved):
        return flat
    raise BackupError(
        f"backup blob missing for fileID {file_id}: expected "
        f"{nested} or {flat}. The backup may be partial or still copying.")


def _copy_entry(backup_dir: Path, entry: ManifestEntry, target: Path) -> int:
    import os
    source = _blob_path(backup_dir, entry.file_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Create target with strict 0600 permissions from the start (zero world-readable window).
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as dst, source.open("rb") as src:
            shutil.copyfileobj(src, dst)
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.chmod(target, 0o600)
    size = target.stat().st_size
    if size == 0:
        raise BackupError(
            f"backup blob for {entry.domain}/{entry.relative_path} is empty; "
            "refusing to treat it as extracted material.")
    return size


def extract_backup(backup_dir: Union[str, Path],
                   staging_dir: Union[str, Path]) -> ExtractResult:
    """Copy the XPeng material out of an unencrypted backup.

    Extracts, into ``staging_dir`` (created 0700 when absent):

    * ``group.xiaopeng.cookie.plist`` — the App Group preferences, the only
      loader input;
    * ``tee_store/<name>`` for every ``Documents/tee_store/`` file in the app
      container (XP-Ptoken material; analysis input).

    Raises :class:`BackupError` when the backup is encrypted, when the backup
    layout is unrecognised, when the App Group plist is absent, or when a
    referenced blob is missing or empty.  Nothing is silently skipped: a
    missing plist is the whole point of the extraction.
    """
    backup_dir = Path(backup_dir)
    staging_dir = Path(staging_dir)
    _require_backup_dir(backup_dir)
    assert_unencrypted(backup_dir)

    entries = read_manifest(backup_dir)
    plist_entry = _find(entries, APP_GROUP_DOMAIN, APP_GROUP_PLIST_PATH)
    if plist_entry is None:
        raise BackupError(
            f"no {APP_GROUP_DOMAIN}/{APP_GROUP_PLIST_PATH} in this backup: "
            "the app-group container did not enter the backup (wrong device "
            "backup, or the app was never signed in on it).")

    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.chmod(0o700)

    copied = _copy_entry(
        backup_dir, plist_entry, staging_dir / "group.xiaopeng.cookie.plist")

    tee_files: List[Path] = []
    for entry in entries:
        if entry.domain != APP_DOMAIN or not entry.is_file:
            continue
        if not entry.relative_path.startswith(TEE_STORE_PREFIX):
            continue
        name = entry.relative_path[len(TEE_STORE_PREFIX):]
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            continue
        target = staging_dir / "tee_store" / name
        copied += _copy_entry(backup_dir, entry, target)
        tee_files.append(target)

    return ExtractResult(
        staging_dir=staging_dir,
        app_group_plist=staging_dir / "group.xiaopeng.cookie.plist",
        tee_store_files=tuple(tee_files),
        bytes_copied=copied,
        source_backup=str(backup_dir),
    )


def load_backup_credentials(
    backup_dir: Union[str, Path],
    staging_dir: Union[str, Path],
    *,
    appgroup_key: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
):
    """Extract a backup and load the App Group plist into credentials.

    Thin composition of :func:`extract_backup` and
    :func:`xpengmate.auth.ios.load_appgroup_credentials`; the extracted
    staging copy is returned alongside so the caller can seal it into a Vault
    and then delete it.
    """
    result = extract_backup(backup_dir, staging_dir)
    creds = load_appgroup_credentials(
        result.app_group_plist, appgroup_key=appgroup_key, environ=environ
    )
    return creds, result
