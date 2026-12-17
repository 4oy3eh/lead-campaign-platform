#!/usr/bin/env python3
"""Unit tests for the ProfileManager name → UUID cache (pure logic, no Qt).

Run:
    python -m pytest test/test_profile_id_cache.py -v
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config_manager import ConfigManager  # noqa: E402 -- needs the sys.path insert above
from shared.profile_manager import ProfileManager, ProfileStore  # noqa: E402


class _CountingStore(ProfileStore):
    """ProfileStore that counts read_json calls to prove caching works."""

    def __init__(self, profiles_dir):
        super().__init__(profiles_dir)
        self.read_count = 0

    def read_json(self, name):
        self.read_count += 1
        return super().read_json(name)


class _StubTemplateLoader:
    def __init__(self, bundled_dir):
        self.bundled_dir = bundled_dir

    def reload(self, *args, **kwargs):
        pass

    def list_template_sets(self):
        return []

    def set_active_set(self, *args, **kwargs):
        pass


def _make_pm(tmp_path):
    pm = ProfileManager.__new__(ProfileManager)
    pm._store = _CountingStore(tmp_path / "profiles")
    pm.config = ConfigManager(str(tmp_path / "config.json"))
    pm.config.settings.active_profile = "alpha"
    pm.template_loader = _StubTemplateLoader(tmp_path / "bundled")
    for name in ("alpha", "beta"):
        pm._store.write_json(name, {"id": f"uuid-{name}"})
    return pm


def test_get_profile_id_hits_disk_once(tmp_path):
    pm = _make_pm(tmp_path)
    assert pm.get_profile_id("alpha") == "uuid-alpha"
    reads_after_first = pm._store.read_count
    for _ in range(5):
        assert pm.get_profile_id("alpha") == "uuid-alpha"
    assert pm._store.read_count == reads_after_first


def test_get_profile_name_by_id_uses_cache(tmp_path):
    pm = _make_pm(tmp_path)
    assert pm.get_profile_name_by_id("uuid-beta") == "beta"
    reads_after_first = pm._store.read_count
    assert pm.get_profile_name_by_id("uuid-beta") == "beta"
    assert pm.get_profile_name_by_id("uuid-alpha") == "alpha"
    assert pm._store.read_count == reads_after_first


def test_rename_moves_cache_entry(tmp_path):
    pm = _make_pm(tmp_path)
    assert pm.get_profile_id("beta") == "uuid-beta"
    pm.rename_profile("beta", "gamma")
    assert pm.get_profile_id("gamma") == "uuid-beta"
    assert pm._ids().get("beta") is None


def test_delete_pops_cache_entry(tmp_path):
    pm = _make_pm(tmp_path)
    assert pm.get_profile_id("beta") == "uuid-beta"
    pm.delete_profile("beta")  # active is "alpha", so allowed
    assert "beta" not in pm._ids()
    # A re-created profile with the same name must not reuse the stale UUID
    pm._store.write_json("beta", {"id": "uuid-new"})
    assert pm.get_profile_id("beta") == "uuid-new"


def test_fix_duplicate_ids_updates_cache(tmp_path):
    pm = _make_pm(tmp_path)
    pm._store.write_json("beta", {"id": "uuid-alpha"})  # duplicate of alpha
    fixed = pm.fix_duplicate_profile_ids()
    assert fixed == ["beta"]
    new_id = pm._store.read_json("beta")["id"]
    assert new_id != "uuid-alpha"
    assert pm.get_profile_id("beta") == new_id
