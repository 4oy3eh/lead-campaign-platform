#!/usr/bin/env python3
"""Regression tests for the profile/config data-loss class of bugs.

Covers the atomic-write + resilient-read utility and the ProfileManager guard
that must never blank a corrupt profile.json by minting a fresh UUID over it.

Run:
    python -m pytest test/test_data_safety.py -v
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from config_manager import ConfigManager  # noqa: E402 -- needs the sys.path insert above
from shared.atomic_io import (  # noqa: E402
    read_json_resilient,
    write_json_atomic,
)
from shared.backup_manager import BackupManager  # noqa: E402
from shared.profile_manager import (  # noqa: E402
    ProfileConfigCorrupt,
    ProfileManager,
    ProfileStore,
)


# --------------------------------------------------------------------------- #
# atomic_io
# --------------------------------------------------------------------------- #

def test_atomic_write_keeps_backup_of_previous(tmp_path):
    """Each write preserves the prior good file as <path>.bak."""
    p = tmp_path / "profile.json"
    write_json_atomic(p, {"v": 1})
    write_json_atomic(p, {"v": 2})
    assert json.loads(p.read_text()) == {"v": 2}
    assert json.loads((tmp_path / "profile.json.bak").read_text()) == {"v": 1}


def test_resilient_read_recovers_from_backup(tmp_path):
    """A corrupt file with a good .bak is recovered, and the corrupt bytes kept."""
    p = tmp_path / "config.json"
    write_json_atomic(p, {"good": True})       # creates config.json
    write_json_atomic(p, {"good": "v2"})       # creates config.json.bak = {good:True}
    p.write_text("{ this is : not json", encoding="utf-8")  # corrupt the live file

    data, status = read_json_resilient(p)
    assert status == "recovered"
    assert data == {"good": True}
    # corrupt bytes were quarantined, never silently dropped
    assert list(tmp_path.glob("config.json.corrupt-*"))


def test_resilient_read_quarantines_when_unrecoverable(tmp_path):
    """Corrupt file with no backup → quarantine + status 'corrupt' (not silent)."""
    p = tmp_path / "profile.json"
    p.write_text("garbage{", encoding="utf-8")
    data, status = read_json_resilient(p)
    assert status == "corrupt"
    assert data == {}
    assert list(tmp_path.glob("profile.json.corrupt-*"))


def test_resilient_read_missing_is_not_corrupt(tmp_path):
    """A missing file is 'missing' (safe to create), never 'corrupt'."""
    data, status = read_json_resilient(tmp_path / "nope.json")
    assert status == "missing"
    assert data == {}


# --------------------------------------------------------------------------- #
# ProfileManager guard — the historic blank-on-corrupt bug
# --------------------------------------------------------------------------- #

def _make_pm(tmp_path):
    pm = ProfileManager.__new__(ProfileManager)
    pm._store = ProfileStore(tmp_path / "profiles")
    pm.config = ConfigManager(str(tmp_path / "config.json"))
    pm.config.settings.active_profile = "acme"
    pm._id_cache = {}
    return pm


def test_corrupt_profile_is_not_blanked_with_new_uuid(tmp_path):
    """get_profile_id must NOT overwrite a corrupt profile.json with {id}.

    This is the exact regression: read returned {} for a corrupt file, so the
    old code minted a fresh UUID and wrote it over the real settings.
    """
    pm = _make_pm(tmp_path)
    prof_dir = tmp_path / "profiles" / "acme"
    prof_dir.mkdir(parents=True)
    corrupt_bytes = '{"id": "orig", "smtp": {"host": "mail.example.com" TRUNCATED'
    (prof_dir / "profile.json").write_text(corrupt_bytes, encoding="utf-8")

    returned = pm.get_profile_id("acme")

    # Falls back to the name; does NOT invent+persist a new UUID.
    assert returned == "acme"
    # The live file was left exactly as-is (NOT replaced by a blank {id}).
    assert (prof_dir / "profile.json").read_text(encoding="utf-8") == corrupt_bytes
    # And the corrupt bytes were quarantined for recovery.
    assert list(prof_dir.glob("profile.json.corrupt-*"))


def test_corrupt_profile_recovers_from_backup(tmp_path):
    """If a .bak exists, a corrupt profile.json is transparently recovered."""
    pm = _make_pm(tmp_path)
    # First good write creates profile.json; second creates the .bak.
    pm._store.write_json("acme", {"id": "keep-me", "smtp": {"host": "h"}})
    pm._store.write_json("acme", {"id": "keep-me", "smtp": {"host": "h2"}})
    prof_dir = tmp_path / "profiles" / "acme"
    (prof_dir / "profile.json").write_text("broken{", encoding="utf-8")

    assert pm.get_profile_id("acme") == "keep-me"  # recovered from .bak, id intact


# --------------------------------------------------------------------------- #
# The same guard on every save_* mutator (code audit, 2026-09-26)
#
# get_profile_id was guarded; the eleven read-modify-write mutators were not.
# Each read profile.json through read_json(), which returns {} for a corrupt
# file, put its own section into that empty dict and wrote it back — so the
# save did not update the profile, it replaced it, dropping smtp/sender/campaign
# and the id every per-profile database table is keyed by.
# --------------------------------------------------------------------------- #

CORRUPT = '{"id": "orig", "smtp": {"host": "mail.example.com" TRUNCATED'


def _corrupt_profile(tmp_path, name="acme"):
    """Write an unparseable profile.json and return (pm, path, original bytes)."""
    pm = _make_pm(tmp_path)
    prof_dir = tmp_path / "profiles" / name
    prof_dir.mkdir(parents=True)
    path = prof_dir / "profile.json"
    path.write_text(CORRUPT, encoding="utf-8")
    return pm, path


def test_read_json_for_update_refuses_a_corrupt_file(tmp_path):
    pm, _ = _corrupt_profile(tmp_path)
    with pytest.raises(ProfileConfigCorrupt) as exc:
        pm._store.read_json_for_update("acme")
    # The message is shown to the user by the Save buttons.
    assert "acme" in str(exc.value)
    assert exc.value.profile_name == "acme"


def test_read_json_for_update_allows_a_missing_file(tmp_path):
    """A profile being created has no file yet — that is not corruption."""
    pm = _make_pm(tmp_path)
    assert pm._store.read_json_for_update("brand-new") == {}


def test_read_json_for_update_passes_a_good_file_through(tmp_path):
    pm = _make_pm(tmp_path)
    pm._store.write_json("acme", {"id": "keep", "smtp": {"host": "h"}})
    assert pm._store.read_json_for_update("acme")["id"] == "keep"


def test_read_json_for_update_accepts_a_recovered_file(tmp_path):
    """Recovered from .bak means real data — writing it back repairs the file."""
    pm = _make_pm(tmp_path)
    pm._store.write_json("acme", {"id": "keep-me", "smtp": {"host": "h"}})
    pm._store.write_json("acme", {"id": "keep-me", "smtp": {"host": "h2"}})
    (tmp_path / "profiles" / "acme" / "profile.json").write_text("broken{", encoding="utf-8")

    assert pm._store.read_json_for_update("acme")["id"] == "keep-me"


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("save_config", ("acme", "Title", {"name": "X"})),
        ("save_smtp", ("acme", {"host": "h"}, {"email_subject": "s"})),
        ("save_campaign_settings", ("acme", {"terminlink": "u"})),
        ("save_attachments", ("acme", ["/tmp/a.pdf"])),
        ("update_profile_fields", ("acme", {"app_title": "T"})),
        ("save_pdf_margins", ("acme", {"margin_left_mm": 20})),
        ("set_pdf_mode", ("acme", True)),
        ("save_gemini_key", ("acme", "AIzaSomething")),
        ("save_ki_intro_phrase", ("acme", "Guten Tag")),
    ],
)
def test_no_mutator_overwrites_a_corrupt_profile(tmp_path, method, args):
    pm, path = _corrupt_profile(tmp_path)

    with pytest.raises(ProfileConfigCorrupt):
        getattr(pm, method)(*args)

    # The live file still holds the original bytes: nothing was replaced.
    assert path.read_text(encoding="utf-8") == CORRUPT


def test_a_good_profile_still_saves(tmp_path):
    """The guard must not stand in the way of the normal path."""
    pm = _make_pm(tmp_path)
    pm._store.write_json("acme", {"id": "keep", "sender": {"name": "Old"}})

    pm.save_smtp("acme", {"host": "mail.example.com"}, {"email_subject": "Hallo"})

    data = pm._store.read_json("acme")
    assert data["smtp"]["host"] == "mail.example.com"
    assert data["campaign"]["email_subject"] == "Hallo"
    # Untouched sections survive the read-modify-write.
    assert data["id"] == "keep"
    assert data["sender"] == {"name": "Old"}


def test_fixing_duplicate_uuids_skips_a_corrupt_profile(tmp_path):
    """One unreadable file must not stop the other profiles being repaired."""
    pm = _make_pm(tmp_path)
    pm._store.write_json("first", {"id": "shared-uuid"})
    pm._store.write_json("second", {"id": "shared-uuid", "smtp": {"host": "keep"}})
    broken = tmp_path / "profiles" / "third"
    broken.mkdir(parents=True)
    (broken / "profile.json").write_text(CORRUPT, encoding="utf-8")

    fixed = pm.fix_duplicate_profile_ids()

    # The duplicate that could be read was given a new UUID and kept its data.
    assert "second" in fixed
    assert pm._store.read_json("second")["smtp"] == {"host": "keep"}
    assert pm._store.read_json("second")["id"] != "shared-uuid"
    # The corrupt one was skipped, not rewritten.
    assert "third" not in fixed
    assert (broken / "profile.json").read_text(encoding="utf-8") == CORRUPT


# --------------------------------------------------------------------------- #
# BackupManager — automatic startup snapshots
# --------------------------------------------------------------------------- #

def _seed_app_data(root):
    """Create a minimal config.json + one profile with a template and snapshot dir."""
    (root / "config.json").write_text('{"active_profile": "acme"}', encoding="utf-8")
    prof = root / "profiles" / "acme"
    (prof / "campaign_snapshots").mkdir(parents=True)
    (prof / "profile.json").write_text('{"id": "x", "smtp": {"host": "h"}}', encoding="utf-8")
    (prof / "email_1.txt").write_text("hello", encoding="utf-8")
    (prof / "campaign_snapshots" / "big.bin").write_text("x" * 1000, encoding="utf-8")


def test_startup_backup_snapshots_settings_and_skips_snapshots_dir(tmp_path):
    _seed_app_data(tmp_path)
    snap = BackupManager(tmp_path).create_startup_backup()
    assert snap is not None
    assert (snap / "config.json").is_file()
    assert (snap / "profiles" / "acme" / "profile.json").is_file()
    assert (snap / "profiles" / "acme" / "email_1.txt").is_file()
    # bulky/transient campaign_snapshots is excluded
    assert not (snap / "profiles" / "acme" / "campaign_snapshots").exists()


def test_startup_backup_dedupes_when_unchanged(tmp_path):
    _seed_app_data(tmp_path)
    bm = BackupManager(tmp_path)
    assert bm.create_startup_backup() is not None
    assert bm.create_startup_backup() is None  # unchanged → no redundant snapshot
    # a real settings change triggers a new snapshot
    (tmp_path / "config.json").write_text('{"active_profile": "beta"}', encoding="utf-8")
    assert bm.create_startup_backup() is not None


def test_startup_backup_prunes_to_max_keep(tmp_path):
    _seed_app_data(tmp_path)
    bm = BackupManager(tmp_path, max_keep=3)
    for i in range(6):
        (tmp_path / "config.json").write_text(f'{{"n": {i}}}', encoding="utf-8")
        bm.create_startup_backup()
    assert len(bm.list_backups()) == 3


def test_restore_brings_settings_back(tmp_path):
    _seed_app_data(tmp_path)
    bm = BackupManager(tmp_path)
    snap = bm.create_startup_backup()
    # simulate a wipe
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    (tmp_path / "profiles" / "acme" / "profile.json").write_text('{"id": "x"}', encoding="utf-8")
    bm.restore(snap.name)
    assert '"host": "h"' in (tmp_path / "profiles" / "acme" / "profile.json").read_text()
    assert "acme" in (tmp_path / "config.json").read_text()
