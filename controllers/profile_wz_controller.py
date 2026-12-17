"""ProfileWZController — which WZ 2025 industries each profile targets.

The assignment lives in each profile's ``profile.json`` (section ``"wz"``,
see :mod:`shared.wz_assignment`), so it moves with the profile on copy,
rename, delete and backup. The controller addresses profiles by their stable
UUID, like the rest of the campaign code, and resolves the directory name
through :class:`~shared.profile_manager.ProfileManager`.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from shared.wz_assignment import ERROR_UNREADABLE, WZAssignment, invalid, toggle_code

if TYPE_CHECKING:
    from shared.profile_manager import ProfileManager

logger = logging.getLogger(__name__)


class ProfileWZController:
    """Read and change the per-profile WZ assignment.

    Args:
        profile_manager: The app's profile manager.
    """

    def __init__(self, profile_manager: "ProfileManager") -> None:
        self._profiles = profile_manager

    def profiles(self) -> list[tuple[str, str]]:
        """All profiles as ``(display name, UUID)``, sorted by name."""
        return [(name, self._profiles.get_profile_id(name))
                for name in self._profiles.list_profiles()]

    def _name(self, profile_id: str) -> str:
        """Directory name of a profile.

        Raises:
            ValueError: No profile has this UUID.
        """
        name = self._profiles.get_profile_name_by_id(profile_id)
        if name is None:
            raise ValueError(f"No profile with id {profile_id!r}")
        return name

    def get(self, profile_id: str) -> WZAssignment:
        """The profile's assignment (empty when the profile is unknown).

        Fails closed: when the profile's file cannot be read, the result is
        an invalid assignment (no company qualifies), never "no restriction".

        Args:
            profile_id: Profile UUID.
        """
        name = self._profiles.get_profile_name_by_id(profile_id)
        if name is None:
            return WZAssignment()
        try:
            return self._profiles.get_wz_assignment(name)
        except Exception as exc:  # noqa: BLE001 - fail closed, logged
            logger.error(f"Could not read the WZ assignment of profile '{name}': {exc}")
            return invalid(ERROR_UNREADABLE)

    def set(self, profile_id: str, codes: list[str], match: str) -> WZAssignment:
        """Replace the profile's assignment.

        Args:
            profile_id: Profile UUID.
            codes: Codes of any level.
            match: ``"primary"`` or ``"any"``.

        Returns:
            The assignment as saved (normalised).

        Raises:
            ValueError: Unknown profile or match mode.
            ProfileConfigCorrupt: The profile's file cannot be parsed.
        """
        return self._profiles.save_wz_assignment(self._name(profile_id), codes, match)

    def toggle(self, profile_id: str, code: str, on: bool) -> WZAssignment:
        """Assign or unassign one tree row for a profile.

        Args:
            profile_id: Profile UUID.
            code: Head code of the row.
            on: True to assign.

        Returns:
            The assignment as saved. Assigning a code on a broken assignment
            replaces it with that code (the user's explicit fix).

        Raises:
            ValueError: Unassigning on a broken assignment.
        """
        current = self.get(profile_id)
        if not current.is_valid and not on:
            # Nothing is checked in a broken assignment; saving the empty
            # result would turn it into "all industries" silently.
            raise ValueError(f"The WZ assignment is broken ({current.error}); "
                             "assign codes first")
        codes = toggle_code(current.codes, code, on)
        return self.set(profile_id, list(codes), current.match)

    def set_match(self, profile_id: str, match: str) -> WZAssignment:
        """Change which of a company's codes count for the profile.

        Args:
            profile_id: Profile UUID.
            match: ``"primary"`` or ``"any"``.

        Returns:
            The assignment as saved.

        Raises:
            ValueError: The stored assignment is broken; saving only the
                match mode would turn it into "all industries" silently.
        """
        current = self.get(profile_id)
        if not current.is_valid:
            raise ValueError(f"The WZ assignment is broken ({current.error}); "
                             "assign codes first")
        return self.set(profile_id, list(current.codes), match)

    def all_assignments(self) -> dict[str, WZAssignment]:
        """Every profile's assignment, keyed by UUID."""
        result: dict[str, WZAssignment] = {}
        for name, profile_id in self.profiles():
            try:
                result[profile_id] = self._profiles.get_wz_assignment(name)
            except Exception as exc:  # noqa: BLE001 - one bad profile must not hide the rest
                logger.warning(f"Could not read the WZ assignment of profile '{name}': {exc}")
                result[profile_id] = invalid(ERROR_UNREADABLE)
        return result
