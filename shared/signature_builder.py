#!/usr/bin/env python3
"""
SignatureBuilder — loads, renders and attaches the per-profile HTML email signature.

Image storage
-------------
Images live in the profile directory as ``sig_image_1.<ext>``, ``sig_image_2.<ext>``, …
(numbered from 1, no gap in sequence required — all ``sig_image_*`` files are picked up).

Reference them in the HTML with the matching CID:

    <img src="cid:sig_img_1" alt="Logo" style="max-width:120px;">
    <img src="cid:sig_img_2" alt="Banner" style="max-width:200px;">

The builder auto-discovers every ``sig_image_*`` file, maps it to its CID, and attaches
all of them as inline ``MIMEImage`` parts.

Text variables
--------------
``{sender_name}``, ``{sender_email}``, ``{sender_phone}``,
``{sender_company}``, ``{sender_website}``

Usage
-----
    from shared.signature_builder import SignatureBuilder

    builder = SignatureBuilder(profile_name="default")
    html_block, mime_parts = builder.build(profile_data)

    # Append html_block to your email HTML body.
    # Attach each part in mime_parts to a multipart/related MIME node.
"""

import html
import logging
import re
from email.mime.image import MIMEImage
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from shared.paths import get_app_data_dir
from shared.profile_files import ProfileFilesUnreadable

logger = logging.getLogger(__name__)

# Image filename prefix inside the profile directory
_IMG_PREFIX = "sig_image_"

# Supported extensions and their MIME subtypes
_IMG_SUBTYPES: Dict[str, str] = {
    ".png":  "png",
    ".jpg":  "jpeg",
    ".jpeg": "jpeg",
    ".gif":  "gif",
    ".webp": "webp",
}

# Maximum images that can be registered (safety cap)
_MAX_IMAGES = 20


class SignatureUnreadable(ProfileFilesUnreadable):
    """The profile's signature exists but cannot be read: the mail is not sent.

    Args:
        profile_name: Profile the signature belongs to.
        reason: What is wrong, for the user.
    """

    def __init__(self, profile_name: str, reason: object) -> None:
        super().__init__(f"signature of profile '{profile_name}' cannot be read: {reason}")


def cid_for_index(n: int) -> str:
    """Return the Content-ID string for image number *n* (1-based).

    The CID stored in the MIME header (without angle-brackets):
        ``sig_img_1``, ``sig_img_2``, …

    The value to put in HTML ``src``:
        ``cid:sig_img_1``, ``cid:sig_img_2``, …
    """
    return f"sig_img_{n}"


class SignatureBuilder:
    """Load and render the HTML email signature for a given profile.

    Args:
        profile_name: The profile whose ``signature.html`` should be used.
        snapshot_dir: Optional path to a campaign snapshot directory.  When
            supplied, ``signature.html`` and ``sig_image_*`` files are loaded
            from there instead of the live profile directory.
    """

    def __init__(
        self,
        profile_name: str = "default",
        snapshot_dir: Optional[str | Path] = None,
    ) -> None:
        self.profile_name = profile_name
        self._profile_dir: Path = get_app_data_dir() / "profiles" / profile_name
        # Snapshot dir overrides live profile dir for signature assets.
        self._snapshot_dir: Optional[Path] = Path(snapshot_dir) if snapshot_dir else None

    # =========================================================================
    # PUBLIC API
    # =========================================================================

    def build(self, profile_data: Dict) -> Tuple[str, List[MIMEImage]]:
        """Render the signature HTML and prepare all inline image attachments.

        Args:
            profile_data: Profile dict (``ProfileManager.load_profile()``).

        Returns:
            ``(html_block, mime_parts)``
            * ``html_block`` — rendered HTML to append to the email body.
              Empty string if no ``signature.html`` exists.
            * ``mime_parts`` — list of ``MIMEImage`` objects (one per image).

        Raises:
            SignatureUnreadable: The profile, its signature or an image of it
                cannot be read.
        """
        template = self._load_template()
        if not template:
            return "", []

        html_block = self._render(template, profile_data)
        mime_parts = self._build_image_mime_parts()
        return html_block, mime_parts

    def build_text(self, profile_data: Dict) -> str:
        """Render the signature as plain text for the ``text/plain`` body part.

        Derived from the same ``signature.html`` rather than a separate file, so
        existing profiles need no new template. Without this the plain part
        carries no sender contact block at all while the HTML part does — a
        divergence between the two alternatives that filters look at, and a
        missing signature for anyone reading in plain text.

        Args:
            profile_data: Profile dict (``ProfileManager.load_profile()``).

        Returns:
            Plain-text signature, or an empty string if no ``signature.html``
            exists.

        Raises:
            SignatureUnreadable: The profile or its signature cannot be read.
        """
        template = self._load_template()
        if not template:
            return ""
        return self._html_to_text(self._render(template, profile_data))

    def signature_path(self) -> Path:
        """Path to ``signature.html`` (may not exist yet)."""
        return self._profile_dir / "signature.html"

    def list_images(self) -> List[Dict]:
        """Return info about all signature images registered for this profile.

        Returns:
            List of dicts, each with:
              * ``index`` (int)  — 1-based slot number
              * ``path``  (Path) — absolute path to the file
              * ``name``  (str)  — filename
              * ``cid``   (str)  — CID without ``cid:`` prefix
              * ``src``   (str)  — value to put in HTML src attribute
        """
        images = []
        for n in range(1, _MAX_IMAGES + 1):
            p = self._find_image_file(n)
            if p is not None:
                images.append({
                    "index": n,
                    "path":  p,
                    "name":  p.name,
                    "cid":   cid_for_index(n),
                    "src":   f"cid:{cid_for_index(n)}",
                })
        return images

    def next_free_index(self) -> int:
        """Return the lowest 1-based index that has no image file yet."""
        for n in range(1, _MAX_IMAGES + 1):
            if self._find_image_file(n) is None:
                return n
        return _MAX_IMAGES + 1  # all slots full

    def save_image(self, src_path: str, index: Optional[int] = None) -> Dict:
        """Copy *src_path* into the profile directory as ``sig_image_<n>.<ext>``.

        Args:
            src_path: Absolute path to the source image file.
            index: Slot number (1-based). If None, uses the next free slot.

        Returns:
            The image info dict (same shape as ``list_images()`` entries).

        Raises:
            ValueError: If the extension is not supported or index is out of range.
        """
        import shutil
        src = Path(src_path)
        ext = src.suffix.lower()
        if ext not in _IMG_SUBTYPES:
            raise ValueError(
                f"Unsupported image format '{ext}'. "
                f"Supported: {', '.join(_IMG_SUBTYPES)}"
            )

        if index is None:
            index = self.next_free_index()
        if not (1 <= index <= _MAX_IMAGES):
            raise ValueError(f"Image index must be 1–{_MAX_IMAGES}, got {index}")

        # Remove any existing file in this slot (different extension)
        self._delete_image(index)

        dest = self._profile_dir / f"{_IMG_PREFIX}{index}{ext}"
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(dest))
        logger.info(f"Signature image saved: {dest.name} (profile={self.profile_name})")

        return {
            "index": index,
            "path":  dest,
            "name":  dest.name,
            "cid":   cid_for_index(index),
            "src":   f"cid:{cid_for_index(index)}",
        }

    def delete_image(self, index: int) -> bool:
        """Remove the image at slot *index*.

        Returns:
            True if a file was deleted, False if slot was already empty.
        """
        return self._delete_image(index)

    # =========================================================================
    # INTERNAL HELPERS
    # =========================================================================

    def _find_image_file(self, index: int) -> Optional[Path]:
        """Return the Path for image slot *index*, or None if not present.

        Checks snapshot_dir first (if set), then falls back to the live profile dir.
        """
        stem = f"{_IMG_PREFIX}{index}"
        search_dirs = [d for d in (self._snapshot_dir, self._profile_dir) if d is not None]
        for d in search_dirs:
            for ext in _IMG_SUBTYPES:
                p = d / f"{stem}{ext}"
                if p.exists():
                    return p
        return None

    def _delete_image(self, index: int) -> bool:
        p = self._find_image_file(index)
        if p is not None:
            p.unlink(missing_ok=True)
            logger.info(f"Signature image deleted: {p.name}")
            return True
        return False

    def _load_template(self) -> str:
        """Load signature.html from snapshot dir (if set) or live profile dir."""
        if not self._profile_dir.is_dir():
            raise SignatureUnreadable(self.profile_name, "the profile was renamed or deleted")
        search_paths = [
            d / "signature.html"
            for d in [self._snapshot_dir, self._profile_dir]
            if d is not None
        ]
        for path in search_paths:
            if path.exists():
                try:
                    return path.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    raise SignatureUnreadable(self.profile_name, f"{path.name}: {exc}") from exc
        logger.debug(f"No signature.html for profile '{self.profile_name}'")
        return ""

    def _render(self, template: str, profile_data: Dict) -> str:
        """Substitute ``{variable}`` placeholders with values from *profile_data*.

        The template is HTML written by the user; the values substituted into it
        are plain data typed in the Company tab, so they are escaped. A firm
        called "Meyer & Partner" would otherwise emit a bare ``&``, and a value
        holding a quotation mark would close the surrounding attribute and turn
        the rest of itself into markup — ``href="{sender_website}"`` is exactly
        that shape.
        """
        sender = profile_data.get("sender", {}) if isinstance(profile_data, dict) else {}

        ctx: Dict[str, str] = {
            key: html.escape(str(value or ""), quote=True)
            for key, value in (
                ("sender_name",    sender.get("name", "")),
                ("sender_email",   sender.get("email", "")),
                ("sender_phone",   sender.get("phone", "")),
                ("sender_company", sender.get("company", "")),
                ("sender_website", sender.get("website", "")),
            )
        }

        def _replace(match: re.Match) -> str:
            key = match.group(1).strip()
            return ctx.get(key, match.group(0))  # leave unknown vars intact

        return re.sub(r"\{(\w+)\}", _replace, template)

    @staticmethod
    def _html_to_text(html_block: str) -> str:
        """Flatten a rendered signature block into plain text.

        Handles only what signature templates actually contain (tables, links,
        line breaks) — it is not a general-purpose HTML renderer.
        """
        text = re.sub(r"<!--.*?-->", "", html_block, flags=re.DOTALL)
        # Drop <style>/<script> with their CONTENT. Stripping only the tags
        # leaves the CSS itself in the plain-text body, where the recipient
        # reads ".sig{color:#333}" above the signature.
        text = re.sub(
            r"<(style|script)\b[^>]*>.*?</\1\s*>", "", text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        # The template's own newlines and indentation are layout, not content —
        # HTML ignores them, so collapse them before tags introduce real breaks.
        # Otherwise every <br> at a line end yields a blank line.
        text = re.sub(r"\s+", " ", text)
        # Block-level ends become line breaks, cell ends become spaces.
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(
            r"</(p|div|tr|table|h[1-6]|li)\s*>", "\n", text, flags=re.IGNORECASE
        )
        text = re.sub(r"</t[dh]\s*>", " ", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = html.unescape(text)
        # &nbsp; unescapes to U+00A0, which is spacing markup in the template but
        # a stray non-breaking space (and an extra QP escape) in a text/plain body.
        text = text.replace("\u00a0", " ")

        # Collapse intra-line space runs left by entities, drop trailing spaces,
        # and reduce runs of blank lines to one.
        lines: List[str] = []
        for raw_line in text.splitlines():
            line = re.sub(r"[ \t]+", " ", raw_line).strip()
            if line or (lines and lines[-1]):
                lines.append(line)
        return "\n".join(lines).strip()

    def _build_image_mime_parts(self) -> List[MIMEImage]:
        """Build a MIMEImage for every registered signature image."""
        parts: List[MIMEImage] = []
        for info in self.list_images():
            path: Path = info["path"]
            subtype = _IMG_SUBTYPES.get(path.suffix.lower(), "png")
            try:
                data = path.read_bytes()
                part = MIMEImage(data, _subtype=subtype)
                part.add_header("Content-ID", f"<{info['cid']}>")
                part.add_header("Content-Disposition", "inline", filename=path.name)
                parts.append(part)
            except OSError as exc:
                raise SignatureUnreadable(self.profile_name, f"{path.name}: {exc}") from exc
        return parts
