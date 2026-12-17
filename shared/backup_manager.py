"""Automatic timestamped backups of the app's settings (config + profiles).

Settings live next to the executable (``config.json`` and ``profiles/``) and are
not under version control, so a bad update, a crash, or on-disk corruption can
lose them. This module snapshots them on every startup — *before* the app writes
anything — into ``<app_data>/backups/<timestamp>/``, keeping the last N and
skipping when nothing changed since the previous snapshot.

It is deliberately independent of whatever ships updates: a snapshot always
exists from the last good launch, so the settings can be recovered by hand (or
via :meth:`BackupManager.restore`) no matter how the loss happened.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

from shared.paths import get_app_data_dir

logger = logging.getLogger(__name__)


class BackupManager:
    """Create and prune settings snapshots under ``<app_data>/backups/``."""

    # Subdirectories never worth copying into a snapshot (bulky / transient).
    _SKIP = ("campaign_snapshots", "__pycache__", "backups")

    def __init__(self, app_data_dir: Optional[Path] = None, max_keep: int = 15) -> None:
        """Initialize the manager.

        Args:
            app_data_dir: Root holding ``config.json`` and ``profiles/``
                (defaults to the portable app-data dir).
            max_keep: How many recent snapshots to retain.
        """
        self.root = Path(app_data_dir) if app_data_dir else get_app_data_dir()
        self.backups_dir = self.root / "backups"
        self.max_keep = max_keep

    def create_startup_backup(self) -> Optional[Path]:
        """Snapshot config + profiles unless unchanged since the last backup.

        Returns:
            The new snapshot directory, or None if there was nothing to back up
            or the settings are identical to the most recent snapshot.
        """
        config = self.root / "config.json"
        profiles = self.root / "profiles"
        signature = self._signature(config, profiles)
        if not signature:
            return None  # nothing to protect yet (fresh install)

        latest = self._latest()
        if latest is not None and self._read_manifest(latest) == signature:
            return None  # settings unchanged — no redundant snapshot

        # Microseconds keep names unique even for rapid successive snapshots.
        dest = self.backups_dir / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        try:
            dest.mkdir(parents=True, exist_ok=True)
            if config.is_file():
                shutil.copy2(str(config), str(dest / "config.json"))
            if profiles.is_dir():
                for prof in profiles.iterdir():
                    if prof.is_dir():
                        shutil.copytree(
                            str(prof),
                            str(dest / "profiles" / prof.name),
                            ignore=shutil.ignore_patterns(*self._SKIP),
                            dirs_exist_ok=True,
                        )
            (dest / "manifest.json").write_text(
                json.dumps(signature, indent=2), encoding="utf-8"
            )
            self._prune()
            logger.info("Settings backup created: %s", dest.name)
            return dest
        except OSError as exc:
            logger.warning("Startup backup failed (%s): %s", dest.name, exc)
            shutil.rmtree(str(dest), ignore_errors=True)
            return None

    def list_backups(self) -> list[Path]:
        """Return snapshot directories, newest first."""
        if not self.backups_dir.is_dir():
            return []
        return sorted(
            (p for p in self.backups_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )

    def restore(self, name: str) -> None:
        """Copy a snapshot back over the live config + profiles (manual recovery).

        Overwrites same-named files; profile-only files present live but absent
        in the snapshot (e.g. campaign_snapshots) are left untouched.

        Args:
            name: Snapshot directory name (see :meth:`list_backups`).

        Raises:
            FileNotFoundError: If the snapshot does not exist.
        """
        src = self.backups_dir / name
        if not src.is_dir():
            raise FileNotFoundError(f"Backup not found: {src}")
        cfg = src / "config.json"
        if cfg.is_file():
            shutil.copy2(str(cfg), str(self.root / "config.json"))
        src_profiles = src / "profiles"
        if src_profiles.is_dir():
            for prof in src_profiles.iterdir():
                if prof.is_dir():
                    shutil.copytree(
                        str(prof),
                        str(self.root / "profiles" / prof.name),
                        dirs_exist_ok=True,
                    )
        logger.info("Restored settings from backup: %s", name)

    # -- internals ------------------------------------------------------------

    def _signature(self, config: Path, profiles: Path) -> dict:
        """Return {relpath: sha1} for config.json + every profiles/*/profile.json.

        Only the settings files that actually matter are hashed, so the dedup
        check ignores bulky assets that don't represent a settings change.
        """
        sig: dict[str, str] = {}
        if config.is_file():
            sig["config.json"] = _sha1(config)
        if profiles.is_dir():
            for prof in sorted(profiles.iterdir()):
                pj = prof / "profile.json"
                if pj.is_file():
                    sig[f"profiles/{prof.name}/profile.json"] = _sha1(pj)
        return sig

    def _latest(self) -> Optional[Path]:
        """Return the most recent snapshot directory, or None."""
        backups = self.list_backups()
        return backups[0] if backups else None

    @staticmethod
    def _read_manifest(snapshot: Path) -> dict:
        """Return a snapshot's stored signature manifest, or {} if unreadable."""
        manifest = snapshot / "manifest.json"
        if manifest.is_file():
            try:
                return json.loads(manifest.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                return {}
        return {}

    def _prune(self) -> None:
        """Delete snapshots beyond ``max_keep`` (oldest first)."""
        backups = self.list_backups()
        for stale in backups[self.max_keep:]:
            shutil.rmtree(str(stale), ignore_errors=True)


def _sha1(path: Path) -> str:
    """Return the SHA-1 hex digest of a file's bytes."""
    return hashlib.sha1(path.read_bytes()).hexdigest()
