"""No test touches the app's real ``profiles/`` (``test/profile_guard.py``).

In a source checkout ``profiles/`` next to ``main.py`` holds the firms' real
profile data. The guard refuses every open, listing or change of a path in it
during the test run, and the ``conftest`` fixture fails the test that tried.
These tests check the guard itself: each tries a path in a profile folder
that does not exist, and the refusal comes before the file system is asked.
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from shared.paths import get_app_data_dir
from test import profile_guard
from test.profile_guard import ProfilesTouched

#: A profile folder in the checkout's profiles/ that no one has: nothing real is touched.
NOWHERE = profile_guard.ROOT / "profiles" / f"guard-check-{uuid.uuid4().hex}"


@pytest.mark.parametrize("touch", [
    lambda: open(NOWHERE / "profile.json", encoding="utf-8"),
    lambda: (NOWHERE / "profile.json").read_text(encoding="utf-8"),
    lambda: (NOWHERE / "profile.json").write_text("{}", encoding="utf-8"),
    lambda: os.open(NOWHERE / "profile.json", os.O_RDONLY),
    lambda: os.listdir(NOWHERE),
    lambda: list(NOWHERE.iterdir()),
    lambda: os.scandir(NOWHERE),
    lambda: NOWHERE.mkdir(parents=True),
    lambda: shutil.rmtree(NOWHERE),
    lambda: os.replace(NOWHERE / "a", NOWHERE / "b"),
    lambda: os.remove(NOWHERE / "profile.json"),
], ids=["open", "read_text", "write_text", "os.open", "listdir", "iterdir", "scandir", "mkdir",
        "rmtree", "replace", "remove"])
def test_the_guard_refuses_and_remembers(touch: Callable[[], object]) -> None:
    with pytest.raises(ProfilesTouched):
        touch()
    assert profile_guard.take(), "the refusal must be remembered for the test's fixture"


def test_a_relative_path_and_the_app_data_folder_count_too(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(profile_guard.ROOT)
    assert profile_guard.is_protected(os.path.join("profiles", NOWHERE.name, "profile.json"))
    assert profile_guard.is_protected(get_app_data_dir() / "profiles" / NOWHERE.name)
    assert profile_guard.is_protected(profile_guard.ROOT / "profiles")


@pytest.mark.parametrize("path", [
    "profiles_backup/x.json", "profiles.json", 3, None, b"\0",
], ids=["sibling folder", "sibling file", "file descriptor", "none", "bad bytes"])
def test_other_paths_are_no_profiles(path: object, monkeypatch) -> None:
    monkeypatch.chdir(profile_guard.ROOT)
    assert not profile_guard.is_protected(path)


def test_a_profiles_folder_of_the_test_is_allowed(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "default" / "profile.json"
    profile.parent.mkdir(parents=True)
    profile.write_text("{}", encoding="utf-8")
    assert profile.read_text(encoding="utf-8") == "{}"
    assert profile_guard.take() == []


@pytest.mark.parametrize("event, args", [
    ("open", ("profiles", None, os.O_RDONLY)),  # os.open(name, dir_fd=...) in shutil.rmtree
    ("os.rmdir", ("profiles", 7)),
    ("os.remove", ("profile.json", 7)),
    ("os.mkdir", ("profiles", 0o777, 7)),
    ("os.replace", ("a", "profiles", 7, 7)),
], ids=["os.open", "rmdir", "remove", "mkdir", "replace"])
def test_a_name_relative_to_a_directory_descriptor_is_not_judged(event, args, monkeypatch):
    """CI on Linux: pruning a settings backup removed its own ``profiles`` folder this way."""
    monkeypatch.chdir(profile_guard.ROOT)
    assert profile_guard.refused(event, args) is None


@pytest.mark.parametrize("event, args", [
    ("open", ("profiles/x/profile.json", "r", 0)),  # builtin open: relative to the cwd
    ("open", (str(NOWHERE / "profile.json"), None, os.O_RDONLY)),  # os.open, absolute
    ("os.rmdir", (str(NOWHERE), 7)),  # absolute: the descriptor does not matter
    ("os.rmdir", ("profiles", None)),
    ("shutil.rmtree", ("profiles", None)),
], ids=["open", "os.open absolute", "rmdir absolute", "rmdir relative", "rmtree"])
def test_a_path_relative_to_the_working_directory_is_judged(event, args, monkeypatch):
    monkeypatch.chdir(profile_guard.ROOT)
    assert profile_guard.refused(event, args) is not None


def test_removing_a_tree_with_a_profiles_folder_elsewhere_is_allowed(tmp_path, monkeypatch):
    """A settings backup holds a ``profiles`` folder; pruning it must work from any cwd."""
    monkeypatch.chdir(profile_guard.ROOT)
    snapshot = tmp_path / "backups" / "20261212-000000" / "profiles" / "acme"
    snapshot.mkdir(parents=True)
    (snapshot / "profile.json").write_text("{}", encoding="utf-8")
    shutil.rmtree(tmp_path / "backups" / "20261212-000000")
    assert profile_guard.take() == []
    assert not (tmp_path / "backups" / "20261212-000000").exists()
