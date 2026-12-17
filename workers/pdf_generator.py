#!/usr/bin/env python3
"""
PDF Generator - Professional German Business Letters (DIN 5008)
For Lead Campaign Platform

ARCHITECTURE:
- PDFConfig: All measurements and styling constants
- PDFLayoutCalculator: Calculate boundaries and positions
- PDFContentRenderer: Render text with formatting
- PDFGenerator: Main orchestrator

FEATURES:
- DIN 5008 compliant envelope window positioning
- Bold text support with **text** syntax
- Formatting tags: {right}, {center}, {left}, {blank:x}, {br}, {blue}...{/blue}
- Multi-page support with different headers
- Professional German business letter formatting
"""

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (
    BaseDocTemplate, Frame, PageTemplate, NextPageTemplate,
    Paragraph, Spacer, Table, TableStyle,
)
from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple
import io
import logging
import os
import re
from shared.app_config import PdfConfig
from shared.paths import get_resource_path
from shared.person_name import is_usable_person_name
from workers.template_engine import TemplateEngine, escape_pdf_markup
from workers.letter_diagnostics import LetterDefect, LetterReport, new_report
from workers.address_block import (
    DEFAULT_ADDRESS_FIELD_MM,
    DEFAULT_ADDRESS_OVERFLOW_MM,
    DIN_ADDRESS_FIELD_BOTTOM_MM,
    DESIGN_LINES as ADDRESS_BLOCK_DESIGN_LINES,
    MM as _MM_PT,
    AddressField,
    fit_address_lines,
)

logger = logging.getLogger(__name__)

# ReportLab's Frame default padding, subtracted on both sides to get the width
# a Paragraph actually has (Frame is built without explicit padding).
_FRAME_PADDING = 6.0

# A '{...}' that survived rendering: the template names a field the data
# does not have. Harmless in a log, embarrassing on a posted letter.
_UNRESOLVED_PLACEHOLDER = re.compile(r'\{[a-zA-Z_][a-zA-Z0-9_.]*\}')


# ============================================================================
# INTER FONT REGISTRATION
# ============================================================================

def register_inter_font():
    """
    Register Inter font family for use in ReportLab
    Searches for Inter TTF files in common locations
    """
    # Get project root (go up from workers/ to project root)
    current_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.abspath(os.path.join(current_dir, '..', '..', '..'))
    
    # Common locations for Inter font files
    font_search_paths = [
        # ✅ Frozen app: PyInstaller _MEIPASS (Windows _internal/ and macOS .app/Contents/MacOS/_internal/)
        str(get_resource_path('assets/fonts')),
        # Project-relative paths (dev mode)
        os.path.join(project_root, 'assets', 'fonts'),          # Project root
        os.path.join(current_dir, 'assets', 'fonts'),           # Current dir
        os.path.join(current_dir, '..', 'assets', 'fonts'),     # Parent dir
        'assets/fonts',
        'fonts',
        # System paths
        '/usr/share/fonts/truetype/inter',
        '/usr/local/share/fonts/inter',
        os.path.expanduser('~/.fonts/inter'),
        # Windows
        'C:/Windows/Fonts',
        # macOS
        '/Library/Fonts',
        '/System/Library/Fonts',
        os.path.expanduser('~/Library/Fonts'),
    ]
    
    # Font file names to look for
    font_files = {
        'Inter': 'Inter-Regular.ttf',
        'Inter-Bold': 'Inter-Bold.ttf',
        'Inter-Italic': 'Inter-Italic.ttf',
        'Inter-BoldItalic': 'Inter-BoldItalic.ttf',
    }
    
    registered_fonts = []
    
    for font_name, font_filename in font_files.items():
        # Try to find the font file
        font_path = None
        
        for search_path in font_search_paths:
            if not os.path.exists(search_path):
                continue
            
            # Check if file exists directly in path
            candidate = os.path.join(search_path, font_filename)
            if os.path.exists(candidate):
                font_path = candidate
                break
            
            # Also check in Inter subdirectory
            candidate = os.path.join(search_path, 'Inter', font_filename)
            if os.path.exists(candidate):
                font_path = candidate
                break
        
        # Register if found
        if font_path:
            try:
                pdfmetrics.registerFont(TTFont(font_name, font_path))
                registered_fonts.append(font_name)
            except Exception as e:
                print(f"⚠️  Could not register {font_name}: {e}")
        else:
            # Only Regular is required, others are optional
            if font_name == 'Inter':
                print(f"⚠️  Inter font not found. Searched in: {', '.join(font_search_paths)}")
                print(f"   Please install Inter font or place {font_filename} in assets/fonts/")
    
    # Register font family if we have at least Regular
    if 'Inter' in registered_fonts:
        try:
            from reportlab.pdfbase.pdfmetrics import registerFontFamily
            registerFontFamily(
                'Inter',
                normal='Inter',
                bold='Inter-Bold' if 'Inter-Bold' in registered_fonts else 'Inter',
                italic='Inter-Italic' if 'Inter-Italic' in registered_fonts else 'Inter',
                boldItalic='Inter-BoldItalic' if 'Inter-BoldItalic' in registered_fonts else 'Inter'
            )
            print(f"✅ Inter font registered successfully ({', '.join(registered_fonts)})")
            return True
        except Exception as e:
            print(f"⚠️  Could not register Inter font family: {e}")
            return False
    else:
        print("⚠️  Inter font not available - falling back to Helvetica")
        return False


# Try to register Inter font on module import
INTER_AVAILABLE = register_inter_font()


def get_font_name(preferred: str = 'Inter') -> str:
    """
    Get font name with fallback to Helvetica if preferred font not available
    
    Args:
        preferred: Preferred font name
    
    Returns:
        Font name to use (preferred or Helvetica)
    """
    if preferred == 'Inter' and not INTER_AVAILABLE:
        return 'Helvetica'
    return preferred


# ============================================================================
# CONFIGURATION - Single Source of Truth
# ============================================================================

@dataclass
class PDFConfig:
    """
    All PDF measurements and styling configuration
    Follows DIN 5008 standards for German business letters
    """
    
    # ========================================================================
    # PAGE SETTINGS (A4)
    # ========================================================================
    page_width: float = A4[0]
    page_height: float = A4[1]
    
    # ========================================================================
    # MARGINS (DIN 5008 Form B — all values in points, 1mm = 2.8346pt)
    #
    # A4: 210 × 297mm = 595.28 × 841.89pt
    # Schreibrand links:  25mm = 70.87pt
    # Schreibrand rechts: 20mm = 56.69pt
    # Anschriftfeld top:  45mm = 127.56pt  (Form B — envelope window starts here)
    # ========================================================================
    margin_left: float = 70.87         # 25mm — DIN 5008 Schreibrand links
    margin_right: float = 56.69        # 20mm — DIN 5008 Schreibrand rechts

    # Top of text area = top of Empfängeradresse (DIN 5008 Form B = 50mm).
    # Rücksendeadresse (45–50mm zone) lives in the PDF blank template — not rendered here.
    margin_top: float = 141.73         # 50mm — recipient address starts here

    # Top margin for page 2 and later (no address block, just logo).
    margin_top_p2: float = 70.87       # 25mm — body text start on pages 2+

    # Bottom margin: keep body text clear of footer area.
    # Footer line is at 69.5pt from bottom; 10pt buffer above → ~79.5pt total.
    margin_bottom: float = 79.37       # ≈ 28mm

    # ========================================================================
    # HEADER (Address Block) - First Page Only
    # ========================================================================
    # Recipient address (Empfängeradresse) — 50–85mm zone, 12pt
    recipient_font: str = 'Inter'
    recipient_size: int = 12
    recipient_leading: float = 14.4    # 1.2× leading for 12pt

    # Gap between last address line and body text.
    # DIN 5008: body text starts at ~98.5mm = 279.27pt from top.
    # With topMargin=141.73 and a 4-line address (4×14.4 = 57.6pt):
    #   address bottom at 141.73 + 57.6 = 199.33pt (70.3mm)
    #   gap needed = 279.27 − 199.33 = 79.94pt
    address_block_gap: float = 79.94   # ≈ 28mm → body at 98.5mm ✓

    # Usable width of the DIN 5008 address field. The field is 85mm but sits
    # inset from the left edge of the envelope window, so 80mm is what a line
    # may actually occupy. Every recipient line is fitted to this.
    address_field_width: float = DEFAULT_ADDRESS_FIELD_MM * _MM_PT

    # Width a line may borrow when the normal one would cost it text. Set to 0
    # to keep every line strictly inside the DIN address field.
    address_overflow_width: float = DEFAULT_ADDRESS_OVERFLOW_MM * _MM_PT

    # Lines a single company name may be laid out over before it is clamped.
    # Two, not three: a name over three lines reads as a paragraph rather than
    # an addressee. See workers/address_block.py for the measured trade-off.
    max_name_lines: int = 2

    @property
    def address_block_reserved_height(self) -> float:
        """Fixed height of the recipient block plus the gap below it, in points.

        The body starts right after this, so reserving a constant height is what
        keeps it at the DIN 5008 position no matter how many lines a profile's
        address.txt holds. A shorter block grows the gap; a longer one eats into
        it (see :attr:`AddressField.max_lines`).
        """
        return ADDRESS_BLOCK_DESIGN_LINES * self.recipient_leading + self.address_block_gap

    @property
    def address_window_height(self) -> float:
        """Room from the top of the block to the bottom of the envelope window.

        The block starts at :attr:`margin_top`; the DIN 5008 Form B address
        field ends at 90mm. A line printed past that is not visible through the
        envelope window, no matter how comfortably it fits the page — a limit
        the reserved height knows nothing about, since that one only protects
        where the body starts.
        """
        return max(0.0, DIN_ADDRESS_FIELD_BOTTOM_MM * _MM_PT - self.margin_top)

    @property
    def address_text_frame_width(self) -> float:
        """Widest a recipient line may be before ReportLab wraps it itself.

        A wrapped line silently adds a row to the block and pushes everything
        below it, so no configured width may exceed the frame.
        """
        return (
            self.page_width - self.margin_left - self.margin_right
            - 2 * _FRAME_PADDING
        )

    @property
    def address_field(self) -> AddressField:
        """Geometry handed to :mod:`workers.address_block` for line fitting."""
        frame = self.address_text_frame_width
        overflow = min(self.address_overflow_width, frame)
        if overflow < self.address_field_width:
            overflow = 0.0        # narrower than normal = no overflow at all
        return AddressField(
            width=min(self.address_field_width, frame),
            line_height=self.recipient_leading,
            reserved_height=self.address_block_reserved_height,
            font=self.recipient_font,
            font_size=self.recipient_size,
            max_name_lines=self.max_name_lines,
            window_height=self.address_window_height,
            overflow_width=overflow,
        )

    @property
    def max_address_lines(self) -> int:
        """Recipient lines that fit the reserved height, leaving one blank line."""
        return self.address_field.max_lines
    
    # ========================================================================
    # BODY TEXT
    # ========================================================================
    body_font: str = 'Inter'
    body_font_size: int = 12                  # 12pt
    body_leading: float = 14.4               # 1.2× (clean DIN 5008 line spacing)
    body_alignment: str = 'left'

    use_wider_font_variant: bool = False

    # German hyphenation (Silbentrennung)
    enable_hyphenation: bool = True
    hyphenation_language: str = 'de_DE'

    # Paragraph spacing: 5mm between paragraphs (standard for business letters)
    paragraph_spacing: float = 0.5 * cm      # 5mm = 14.17pt
    
    # ========================================================================
    # LOGO
    # ========================================================================
    logo_path: str = 'assets/header_logo.png'
    
    # First page logo (40% of page width)
    logo_first_width_percent: float = 0.40    # 40% of A4 width
    logo_first_top_offset_percent: float = 0.05  # 5% from width as top offset
    
    # Logo position adjustments (in pixels)
    logo_horizontal_offset: float = -4.5      # Move left by 4.5px
    logo_vertical_offset: float = 1           # Move down by 1px
    
    # Later pages logo (same for now)
    logo_later_width_percent: float = 0.40
    logo_later_top_offset_percent: float = 0.05
    
    # ========================================================================
    # TEMPLATE PATHS
    # ========================================================================
    templates_dir: str = 'templates/default'
    address_template: str = 'address.txt'

    # When set, used instead of reading address.txt from disk (snapshot mode).
    address_override: Optional[str] = None

    # When set, blank PDFs and signature images are loaded from this directory
    # instead of the live profile dir (scheduled campaign snapshot mode).
    snapshot_dir: Optional[str] = None

    # ========================================================================
    # PDF BLANK OVERLAY MODE (always active — standard mode is legacy)
    # Text is rendered on top of existing PDF blanks (no logo/footer drawn).
    # ========================================================================
    blank_page1_path: Optional[str] = None   # profiles/<name>/pdf_blank_1.pdf
    blank_page2_path: Optional[str] = None   # profiles/<name>/pdf_blank_2.pdf

    # When set, all profile-specific resources (logo, templates, blank PDFs,
    # margins) are resolved from this profile's directory instead of the
    # currently active profile.  This ensures that parallel
    # campaigns with different profiles remain isolated from each other and
    # from user-driven profile switches while the campaigns are running.
    profile_name: Optional[str] = None

    # The app's ConfigManager: names the active profile when profile_name is
    # not set, and holds the margins when there is no profile.json.
    app_config: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        """Resolve resource paths and apply font fallback."""
        import json as _json
        from shared.paths import get_app_data_dir as _get_app_data_dir

        app_dir = _get_app_data_dir()

        # Determine which profile directory to use.
        # self.profile_name (explicit, per-campaign) takes priority so that
        # parallel campaigns with different profiles stay fully isolated.
        # Only fall back to the active one when no explicit name was supplied.
        active_profile: str = self.profile_name or ""
        if not active_profile and self.app_config is not None:
            active_profile = self.app_config.settings.active_profile
        if not active_profile:
            active_profile = "default"

        # Resolve logo:
        # Priority: 1) active profile dir  2) global assets/  3) bundled resource
        if not os.path.isabs(self.logo_path):
            profile_logo = app_dir / "profiles" / active_profile / "header_logo.png"
            global_logo = app_dir / self.logo_path
            if profile_logo.exists():
                self.logo_path = str(profile_logo)
            elif global_logo.exists():
                self.logo_path = str(global_logo)
            else:
                self.logo_path = str(get_resource_path(self.logo_path))

        # Resolve templates dir:
        # Priority: 1) active profile dir  2) bundled resource
        if not os.path.isabs(self.templates_dir):
            profile_dir = app_dir / "profiles" / active_profile
            if profile_dir.exists() and (profile_dir / "address.txt").exists():
                self.templates_dir = str(profile_dir)
            else:
                self.templates_dir = str(get_resource_path(self.templates_dir))

        # Resolve PDF blank paths — snapshot dir takes priority over live profile dir
        profile_dir = app_dir / "profiles" / active_profile
        _blank_search_dirs = []
        if self.snapshot_dir:
            from pathlib import Path as _Path
            _blank_search_dirs.append(_Path(self.snapshot_dir))
        _blank_search_dirs.append(profile_dir)
        for _bdir in _blank_search_dirs:
            blank1 = _bdir / "pdf_blank_1.pdf"
            blank2 = _bdir / "pdf_blank_2.pdf"
            if blank1.exists() and not self.blank_page1_path:
                self.blank_page1_path = str(blank1)
            if blank2.exists() and not self.blank_page2_path:
                self.blank_page2_path = str(blank2)
            if self.blank_page1_path and self.blank_page2_path:
                break

        # Resolve margin values.
        # Priority: 1) profile.json["pdf_margins"] — per-profile, authoritative
        #           2) the defaults, when the profile has none
        #           3) app_config["pdf"]            — no profile.json to ask
        _MM = 2.8346
        margin_values: dict = {}
        try:
            profile_json = profile_dir / "profile.json"
            if profile_json.exists():
                pdata = _json.loads(profile_json.read_text(encoding="utf-8"))
                margin_values = pdata.get("pdf_margins") or PdfConfig().model_dump()
        except Exception:
            pass
        if not margin_values and self.app_config is not None:
            margin_values = self.app_config.settings.pdf.model_dump()
        if "margin_left_mm" in margin_values:
            self.margin_left = float(margin_values["margin_left_mm"]) * _MM
        if "margin_right_mm" in margin_values:
            self.margin_right = float(margin_values["margin_right_mm"]) * _MM
        if "margin_top_p1_mm" in margin_values:
            self.margin_top = float(margin_values["margin_top_p1_mm"]) * _MM
        if "margin_top_p2_mm" in margin_values:
            self.margin_top_p2 = float(margin_values["margin_top_p2_mm"]) * _MM
        if "margin_bottom_mm" in margin_values:
            self.margin_bottom = float(margin_values["margin_bottom_mm"]) * _MM
        if "address_gap_mm" in margin_values:
            self.address_block_gap = float(margin_values["address_gap_mm"]) * _MM

        if not INTER_AVAILABLE:
            # Fallback to Helvetica if Inter not available
            if self.recipient_font == 'Inter':
                self.recipient_font = 'Helvetica'
            if self.body_font == 'Inter':
                self.body_font = 'Helvetica'

    # ========================================================================
    # SELF-CHECK
    # ========================================================================

    def _blank_text_in_address_zone(self) -> List[str]:
        """Return text the page-1 blank already prints where our block goes.

        A letterhead is expected to carry a small Absenderzeile just above the
        recipient block (DIN 5008 puts it at 45–50mm); that is fine and is not
        reported. What is not fine is a blank that still carries a whole
        recipient address of its own — a scanned letter or invoice reused as a
        template — because our block is merged straight on top of it and the
        letter goes out showing two addressees.

        Only the left column is examined; the right-hand contact column of a
        letterhead sits well clear of the address field.

        Returns:
            The offending lines, empty when the zone is clear or unreadable.
        """
        path = self.blank_page1_path
        if not path or not os.path.exists(path):
            return []
        top = self.margin_top
        bottom = top + self.address_field.max_lines * self.recipient_leading
        right = self.margin_left + self.address_field_width
        try:
            import pymupdf

            found: List[str] = []
            with pymupdf.open(path) as doc:
                if not doc.page_count:
                    return []
                for block in doc[0].get_text("dict")["blocks"]:
                    for line in block.get("lines", []):
                        text = "".join(
                            span["text"] for span in line.get("spans", [])
                        ).strip()
                        if not text:
                            continue
                        x0, y0, _x1, _y1 = line["bbox"]
                        if x0 < right and top <= y0 <= bottom:
                            found.append(text)
            return found
        except Exception as exc:
            # A blank we cannot parse is not evidence of a fault.
            logger.debug(f"Could not scan {path} for address-zone text: {exc}")
            return []

    def validate(self, report: LetterReport) -> None:
        """Check the resources this config resolved, before anything is rendered.

        ``__post_init__`` resolves the logo, the templates directory and the
        blank letterheads by falling back until something exists. That is the
        right behaviour for rendering but it hides breakage: a profile whose
        ``pdf_blank_1.pdf`` went missing silently produced a letter on white
        paper. Every fallback that matters is reported here instead.

        Args:
            report: Collector the findings are recorded into.
        """
        if not self.blank_page1_path:
            report.error(
                "blank_1_missing",
                "This profile has no pdf_blank_1.pdf, so the letter would be "
                "printed on a blank page with no letterhead or logo; upload it "
                "in the Company tab",
                f"profile dir: {self.templates_dir}",
            )
        elif not os.path.exists(self.blank_page1_path):
            report.error(
                "blank_1_unreadable",
                "The profile's PDF letterhead could not be read",
                self.blank_page1_path,
            )

        # Page 2 only matters when the letter actually reaches page 2; that is
        # checked against the finished document in PDFGenerator.
        if self.blank_page2_path and not os.path.exists(self.blank_page2_path):
            report.warn(
                "blank_2_unreadable",
                "The profile's page-2 letterhead could not be read",
                self.blank_page2_path,
            )

        collisions = self._blank_text_in_address_zone()
        if collisions:
            report.error(
                "blank_has_own_address",
                "The profile's PDF letterhead already prints text where the "
                "recipient address goes, so the letter would show two "
                "addressees on top of each other; use a blank letterhead with "
                "an empty address field",
                " / ".join(collisions[:4])[:160],
            )

        if not INTER_AVAILABLE:
            report.warn(
                "font_fallback",
                "The Inter font is not installed, so the letter is set in "
                "Helvetica and line breaks may differ from the design",
            )

        field = self.address_field
        if field.max_lines < ADDRESS_BLOCK_DESIGN_LINES:
            limit = (
                "the envelope window"
                if 0 < field.lines_by_window < field.lines_by_reserve
                else "the address gap"
            )
            report.error(
                "address_space_too_small",
                f"The PDF margins leave no room for a full recipient block "
                f"({limit} is the constraint); check them in the Company tab",
                f"{field.max_lines} lines available, "
                f"{ADDRESS_BLOCK_DESIGN_LINES} needed",
            )


# ============================================================================
# CONTENT RENDERER - Render Text with Formatting
# ============================================================================

class PDFContentRenderer:
    """
    Handle text formatting and rendering
    Processes tags: **bold**, {right}, {center}, {left}, {blank:x}, {br}, {blue}
    Supports German hyphenation with pyphen
    """
    
    def __init__(self, config: PDFConfig):
        self.config = config
        
        # Initialize German hyphenation
        self.hyphenator = None
        if config.enable_hyphenation:
            try:
                import pyphen
                self.hyphenator = pyphen.Pyphen(lang=config.hyphenation_language)
            except ImportError:
                print("⚠️  pyphen not installed - hyphenation disabled. Install with: pip install pyphen")
            except Exception as e:
                print(f"⚠️  Could not initialize hyphenation: {e}")
    
    # URL pattern — used to detect whether a line contains a URL.
    _URL_RE = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)

    def protect_urls(self, text: str) -> str:
        """No-op — URL protection is handled via splitLongWords=False in the style."""
        return text

    def _line_has_url(self, text: str) -> bool:
        """Return True if text contains a URL."""
        return bool(self._URL_RE.search(text))

    def convert_bold_to_reportlab(self, text: str) -> str:
        """
        Convert **text** to ReportLab <b>text</b>
        Uses helper from workers.bold_converter (like old implementation)

        Args:
            text: Text with **bold** markers

        Returns:
            Text with <b>bold</b> tags
        """
        try:
            from workers.bold_converter import convert_bold_for_reportlab
            return convert_bold_for_reportlab(text)
        except ImportError:
            # Fallback: simple regex replacement
            return re.sub(r'( ?)\*\*(.+?)\*\*', lambda m: (('&#32;' if m.group(1) else '') + f'<b>{m.group(2)}</b>'), text)
    
    def add_soft_hyphens(self, text: str) -> str:
        """
        Add soft hyphens (­) to enable German word breaking
        ReportLab recognizes ­ (soft hyphen HTML entity)
        
        Args:
            text: Plain text (may contain HTML tags)
        
        Returns:
            Text with soft hyphens inserted
        """
        if not self.hyphenator:
            return text
        
        # Don't hyphenate text inside HTML tags
        # Split by < and > to separate tags from text
        parts = re.split(r'(<[^>]+>)', text)
        
        result = []
        for part in parts:
            # If this is an HTML tag, keep it as is
            if part.startswith('<') and part.endswith('>'):
                result.append(part)
            else:
                # Process text: split into words, preserving spaces and punctuation
                words = re.split(r'(\s+|[.,;:!?()"\'-])', part)
                
                hyphenated_words = []
                for word in words:
                    # Only hyphenate actual German words (not spaces/punctuation/numbers)
                    if word and word.strip() and word.isalpha() and len(word) > 4:
                        # Insert soft hyphens using pyphen
                        # Use ­ (HTML entity for soft hyphen)
                        hyphenated = self.hyphenator.inserted(word, hyphen='­')
                        hyphenated_words.append(hyphenated)
                    else:
                        hyphenated_words.append(word)
                
                result.append(''.join(hyphenated_words))
        
        return ''.join(result)
    
    def process_formatting_tags(self, text: str) -> Tuple[str, Dict, Dict]:
        """
        Process all formatting tags in text
        
        Tags:
        - {blank:x} → Spacer of x cm
        - {right}...{/right} → Right-aligned paragraph
        - {center}...{/center} → Center-aligned paragraph
        - {left}...{/left} → Left-aligned paragraph
        - {br} → Line break
        - {blue}...{/blue} → Blue text
        
        Args:
            text: Raw text with tags
        
        Returns:
            (processed_text, blank_data, align_data)
            - processed_text: Text with markers replacing tags
            - blank_data: {marker_id: size_in_cm}
            - align_data: {marker_id: (alignment, content)}
        """
        # Normalise tag order first so alignment is always outermost regardless
        # of how the user wrote the tags (e.g. {blue}{right}…{/right}{/blue}).
        text = self._normalize_tag_order(text)
        remaining_text = text

        # 1. Process {br} tags - convert to ReportLab <br/>
        remaining_text = remaining_text.replace('{br}', '<br/>')
        
        # 2. Process {blue}...{/blue} tags
        # IMPORTANT: Convert space before tag to non-breaking space to preserve it
        def replace_blue(match):
            content = match.group(1)
            return f'<font color="blue">{content}</font>'
        
        # First, protect spaces before {blue} tags
        remaining_text = re.sub(r' \{blue\}', '&nbsp;{blue}', remaining_text)
        
        # Then process the tags
        remaining_text = re.sub(
            r'\{blue\}(.*?)\{/blue\}',
            replace_blue,
            remaining_text,
            flags=re.DOTALL
        )
        
        # 3. Process {blank:x} tags
        blank_data = {}
        blank_counter = [0]
        
        def replace_blank(match):
            size = float(match.group(1))
            idx = blank_counter[0]
            blank_data[idx] = size
            blank_counter[0] += 1
            return f'__BLANK_{idx}__'
        
        remaining_text = re.sub(r'\{blank:([\d.]+)\}', replace_blank, remaining_text)
        
        # 4. Process {right}, {center}, {left} tags
        align_data = {}
        align_counter = [0]
        
        def replace_align(match):
            align_type = match.group(1)
            content = match.group(2).strip()
            idx = align_counter[0]
            align_data[idx] = (align_type, content)
            align_counter[0] += 1
            return f'__ALIGN_{idx}__'
        
        remaining_text = re.sub(
            r'\{(right|center|left)\}(.*?)\{/\1\}',
            replace_align,
            remaining_text,
            flags=re.DOTALL
        )
        
        return (remaining_text, blank_data, align_data)
    
    def create_paragraph_style(self, alignment: str = 'left',
                               split_long_words: bool = True) -> ParagraphStyle:
        """
        Create ReportLab paragraph style with German hyphenation
        
        Args:
            alignment: 'left', 'center', 'right'
            split_long_words: Break a word longer than the line (False for URLs).
        
        Returns:
            ParagraphStyle
        """
        # Map alignment string to ReportLab constant
        alignment_map = {
            'left': TA_LEFT,
            'center': TA_CENTER,
            'right': TA_RIGHT
        }
        
        ta_alignment = alignment_map.get(alignment, TA_LEFT)
        
        style = ParagraphStyle(
            'CustomBody',
            fontName=self.config.body_font,
            fontSize=self.config.body_font_size,
            alignment=ta_alignment,
            leading=self.config.body_leading,
            wordWrap='LTR',
            splitLongWords=split_long_words,
            hyphenationLang='de_DE' if self.config.enable_hyphenation else None,
        )

        return style

    def create_url_paragraph_style(self, alignment: str = 'left') -> ParagraphStyle:
        """Style variant with splitLongWords=False so URLs are never broken."""
        return self.create_paragraph_style(alignment, split_long_words=False)
    
    # Matches a trailing {blank:x} or {br} token (with optional surrounding whitespace).
    _TRAILING_SPACING_RE = re.compile(r'(\{blank:[\d.]+\}|\{br\})\s*$', re.IGNORECASE)

    @staticmethod
    def _normalize_line_tags(line: str) -> str:
        """Rewrite a single line so the alignment tag is always the outermost wrapper.

        Iteratively strips {right}/{center}/{left}, {blue}, and ** wrappers from
        the outside in (regardless of order), collects which styles are present,
        then reassembles in canonical order:
            {alignment} > {blue} > ** > content

        Only acts when the line is *entirely* enclosed by these wrappers (i.e. the
        wrappers cover the whole line, not just part of it).  Lines with no
        alignment tag are returned unchanged.
        """
        stripped = line.strip()
        if not stripped or not re.search(r'\{(?:right|center|left)\}', stripped, re.IGNORECASE):
            return line

        alignment: str | None = None
        has_blue = False
        is_bold = False
        content = stripped

        changed = True
        while changed:
            changed = False

            # Try to strip an outermost alignment wrapper.
            for tag in ('right', 'center', 'left'):
                m = re.match(
                    rf'^\{{{tag}\}}(.*)\{{/{tag}\}}\s*$', content, re.DOTALL | re.IGNORECASE
                )
                if m:
                    alignment = tag
                    content = m.group(1).strip()
                    changed = True
                    break

            if changed:
                continue

            # Try to strip an outermost {blue}…{/blue}.
            m = re.match(r'^\{blue\}(.*)\{/blue\}\s*$', content, re.DOTALL | re.IGNORECASE)
            if m:
                has_blue = True
                content = m.group(1).strip()
                changed = True
                continue

            # Try to strip outermost **…** (entire content is bold).
            m = re.match(r'^\*\*(.*)\*\*\s*$', content, re.DOTALL)
            if m:
                is_bold = True
                content = m.group(1).strip()
                changed = True

        if alignment is None:
            return line  # Alignment tag was partial (not outermost) — leave unchanged.

        # Reconstruct in canonical order: {align} > {blue} > ** > content
        if is_bold:
            content = f'**{content}**'
        if has_blue:
            content = f'{{blue}}{content}{{/blue}}'
        return f'{{{alignment}}}{content}{{/{alignment}}}'

    @staticmethod
    def _normalize_tag_order(text: str) -> str:
        """Normalise tag order across all lines so the pipeline always sees alignment outermost.

        Handles any mix of {right}/{center}/{left}, {blue}, and ** applied to the
        same text in arbitrary order.  Operates line-by-line; multi-line blocks are
        preserved unchanged if partial wrapping is detected.
        """
        return '\n'.join(
            PDFContentRenderer._normalize_line_tags(ln) for ln in text.split('\n')
        )

    @staticmethod
    def strip_trailing_spacing_tokens(text: str) -> str:
        """Remove trailing {blank:x} / {br} tokens before rendering.

        Prevents trailing spacers from pushing ReportLab past the page boundary
        and generating a blank second page.  The post-render extract_text() guard
        in generate_single_letter_blank_overlay() remains as a second line of
        defence for any edge cases this pre-pass misses.
        """
        text = text.rstrip()
        prev: str | None = None
        while prev != text:
            prev = text
            text = PDFContentRenderer._TRAILING_SPACING_RE.sub('', text).rstrip()
        return text

    def render_text_to_story(
        self,
        text: str,
        story: List,
        doc_width: float
    ) -> None:
        """
        Render text with formatting to ReportLab story

        Args:
            text: Text to render (may contain tags)
            story: ReportLab story list to append to
            doc_width: Document width for tables
        """
        text = self.strip_trailing_spacing_tokens(text)

        # Process tags
        processed_text, blank_data, align_data = self.process_formatting_tags(text)
        
        # Split into paragraphs
        lines_list = processed_text.split('\n')
        
        # Group lines into paragraphs
        paragraphs = []
        current_para = []
        
        for line in lines_list:
            line_stripped = line.strip()
            if line_stripped:
                current_para.append(line_stripped)
            else:
                # Empty line - end of paragraph
                if current_para:
                    paragraphs.append('\n'.join(current_para))
                    current_para = []
        
        # Don't forget last paragraph
        if current_para:
            paragraphs.append('\n'.join(current_para))
        
        # Render each paragraph
        default_style = self.create_paragraph_style(self.config.body_alignment)
        
        for para in paragraphs:
            para_stripped = para.strip()
            if not para_stripped:
                continue
            
            # Split paragraph into lines to handle multiple markers
            para_lines = para_stripped.split('\n')
            
            for line in para_lines:
                line_stripped = line.strip()
                if not line_stripped:
                    continue
                
                # Check for BLANK marker
                if line_stripped.startswith('__BLANK_') and line_stripped.endswith('__'):
                    blank_match = re.search(r'__BLANK_(\d+)__', line_stripped)
                    if blank_match:
                        idx = int(blank_match.group(1))
                        if idx in blank_data:
                            story.append(Spacer(1, blank_data[idx] * cm))
                        continue
                
                # Check for ALIGN marker
                if line_stripped.startswith('__ALIGN_') and line_stripped.endswith('__'):
                    align_match = re.search(r'__ALIGN_(\d+)__', line_stripped)
                    if align_match:
                        idx = int(align_match.group(1))
                        if idx in align_data:
                            align_type, content = align_data[idx]
                            
                            content_bold = self.convert_bold_to_reportlab(content)
                            has_url = self._line_has_url(content)

                            # Create aligned paragraph
                            if align_type == 'right':
                                align_style = (self.create_url_paragraph_style('right') if has_url
                                               else self.create_paragraph_style('right'))
                                align_table = Table(
                                    [[Paragraph(content_bold, align_style)]],
                                    colWidths=[doc_width]
                                )
                                align_table.setStyle(TableStyle([
                                    ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
                                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                                ]))
                                story.append(align_table)
                            elif align_type == 'center':
                                align_style = (self.create_url_paragraph_style('center') if has_url
                                               else self.create_paragraph_style('center'))
                                align_table = Table(
                                    [[Paragraph(content_bold, align_style)]],
                                    colWidths=[doc_width]
                                )
                                align_table.setStyle(TableStyle([
                                    ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                                ]))
                                story.append(align_table)
                            else:  # left
                                align_style = (self.create_url_paragraph_style('left') if has_url
                                               else self.create_paragraph_style('left'))
                                story.append(Paragraph(content_bold, align_style))
                            
                            story.append(Spacer(1, self.config.paragraph_spacing))
                        continue
                
                # Regular text line
                line_bold = self.convert_bold_to_reportlab(line_stripped)

                # Add soft hyphens for German hyphenation
                if self.config.enable_hyphenation:
                    line_bold = self.add_soft_hyphens(line_bold)

                # Use URL-safe style (no word-breaking) when line contains a link.
                para_style = (
                    self.create_url_paragraph_style(self.config.body_alignment)
                    if self._line_has_url(line_stripped)
                    else default_style
                )
                story.append(Paragraph(line_bold, para_style))
                story.append(Spacer(1, self.config.paragraph_spacing))


# ============================================================================
# PDF GENERATOR - Main Orchestrator
# ============================================================================

class PDFGenerator:
    """
    Main PDF generator
    Orchestrates content rendering with SimpleDocTemplate
    """
    
    def __init__(self, config: Optional[PDFConfig] = None):
        """
        Initialize PDF generator
        
        Args:
            config: PDFConfig instance (uses default if None)
        """
        self.config = config or PDFConfig()
        self.renderer = PDFContentRenderer(self.config)
    
    # A named addressee is required on German business letters; when the DB
    # holds a salutation or a placeholder instead of a name, the letter falls
    # back to 'z. Hd. der Geschäftsführung' (see shared.person_name).

    def _build_address(
        self, company_data: dict, report: Optional[LetterReport] = None
    ) -> List[str]:
        """Build the recipient address block.

        The recipient lines are rendered from address.txt, which each profile
        owns and edits in the Company tab's Address Block editor; the
        placeholders fill per-company from the DB.

        When the template is empty, falls back to the built-in
        firma / CEO / street / PLZ-city layout. An unknown CEO is replaced with
        'z. Hd. der Geschäftsführung' so the letter always has a named addressee
        (required on German business letters).

        Args:
            company_data: Dictionary with address fields.
            report: Collector for findings — an empty block, an unresolved
                placeholder or a dropped line is recorded there so the caller
                can refuse to send rather than posting a broken address.

        Returns:
            List of non-empty recipient address lines.
        """
        lines = self._build_address_raw(company_data, report)
        if report is not None:
            self._check_address(lines, report)
        return lines

    @staticmethod
    def _check_address_placeholders(
        body: str, ctx: dict, report: LetterReport
    ) -> None:
        """Judge the placeholders in address.txt against the data available.

        The template engine renders an unknown field to nothing, so a typo in
        address.txt does not fail loudly — it deletes that line from the posted
        address. The two cases are told apart here because they need different
        answers:

        * a name the data never has is a **template** fault — the same line
          vanishes for every company, so block the send;
        * a name that exists but is empty for this row is a **data** gap — the
          letter is still correct for the companies that have it, so warn.

        Args:
            body: The address.txt body about to be rendered.
            ctx: The rendering context (company fields).
            report: Collector the findings are recorded into.
        """
        names = set(_UNRESOLVED_PLACEHOLDER.findall(body))
        unknown, empty = [], []
        for token in sorted(names):
            key = token.strip("{}").split(".")[0]
            if key not in ctx:
                unknown.append(token)
            elif not str(ctx.get(key) or "").strip():
                empty.append(token)
        if unknown:
            report.error(
                "address_placeholder_unknown",
                "address.txt uses a field that does not exist, so that line "
                "would be dropped from every letter; fix it in the Company "
                "tab's Address Block editor",
                ", ".join(unknown)[:160],
            )
        if empty:
            report.warn(
                "address_placeholder_empty",
                "A field used by address.txt is empty for this company, so "
                "its line is left out",
                ", ".join(empty)[:160],
            )

    def _check_address(self, lines: List[str], report: LetterReport) -> None:
        """Judge a finished recipient block. See :mod:`workers.letter_diagnostics`.

        Args:
            lines: The block as it would be printed.
            report: Collector the findings are recorded into.
        """
        if not lines:
            report.error(
                "address_empty",
                "The recipient address came out empty, so the letter would "
                "have nobody to be addressed to",
            )
            return
        leftovers = [ln for ln in lines if _UNRESOLVED_PLACEHOLDER.search(ln)]
        if leftovers:
            # A literal {firma} on a posted letter is the template's fault, but
            # the recipient is the one who reads it.
            report.error(
                "address_placeholder_unresolved",
                "The address block still contains an unfilled placeholder; "
                "check address.txt in the Company tab's Address Block editor",
                " / ".join(leftovers)[:160],
            )

    def _build_address_raw(
        self, company_data: dict, report: Optional[LetterReport] = None
    ) -> List[str]:
        """Render and fit the block; see :meth:`_build_address` for the contract."""
        body = self._load_recipient_template()
        if body:
            ctx = dict(company_data)
            ctx['firma'] = (company_data.get('firma') or '').strip()
            ceo_name = (company_data.get('ceo_name') or '').strip()
            if not is_usable_person_name(ceo_name):
                # Render the addressee line as the fallback rather than a blank.
                ctx['ceo_gender'] = ''
                ctx['ceo_name'] = 'z. Hd. der Geschäftsführung'
            if report is not None:
                self._check_address_placeholders(body, ctx, report)
            try:
                rendered = TemplateEngine().render(body, ctx)
                lines = [ln.strip() for ln in rendered.splitlines() if ln.strip()]
                if lines:
                    return self._clamp_address_lines(lines, report)
            except Exception as exc:
                logger.warning(
                    f"Recipient address template render failed: {exc}; "
                    "using built-in layout"
                )
        return self._clamp_address_lines(
            self._build_address_fallback(company_data), report
        )

    def _clamp_address_lines(
        self, lines: List[str], report: Optional[LetterReport] = None
    ) -> List[str]:
        """Fit the recipient block into the address field and its reserved space.

        Delegates to :func:`workers.address_block.fit_address_lines`, which lays
        a line too wide for the field over up to
        :attr:`PDFConfig.max_name_lines` lines rather than cutting it, and caps
        the block at what the reserved height holds. Both matter: a wrapped line
        or a surplus line pushes the body down and spills the closing onto
        page 2 — under the continuation letterhead, or onto a white page for a
        profile with no ``pdf_blank_2.pdf``.

        Args:
            lines: Recipient lines, already rendered from the template.

        Returns:
            Non-empty lines, each fitting the address field, at most
            ``max_address_lines`` of them.
        """
        return fit_address_lines(lines, self.config.address_field, report)

    def _load_recipient_template(self) -> str:
        """Return the recipient-address block from address.txt.

        address.txt **is** the recipient block, used verbatim — every line is
        printed as written. Placeholders are optional, so a profile may address
        a fixed department ("Marketing Team") instead of a per-company CEO.
        Each profile owns its address.txt, edited in the Company tab's Address
        Block editor.

        The return address is printed from the PDF blank letterhead and has no
        business in this file; profiles that still carried it as a header are
        corrected once by ``ProfileManager._migrate_address_templates``.

        Tries a snapshot override first (scheduled campaigns), then address.txt
        from the resolved profile dir. Returns '' when neither holds any text,
        so the caller uses the built-in layout.
        """
        candidates: List[str] = []
        if self.config.address_override is not None:
            candidates.append(self.config.address_override)
        template_path = os.path.join(
            self.config.templates_dir, self.config.address_template
        )
        if os.path.exists(template_path):
            try:
                with open(template_path, 'r', encoding='utf-8') as f:
                    candidates.append(f.read())
            except Exception as exc:
                logger.warning(f"Could not read {template_path}: {exc}")

        for source in candidates:
            body = (source or '').strip()
            if body:
                return body
        return ''

    def _build_address_fallback(self, company_data: dict) -> List[str]:
        """Built-in recipient layout used when address.txt has no usable body."""
        address_lines = []

        # Firma
        firma = (company_data.get('firma') or '').strip()
        if firma:
            address_lines.append(firma)

        # Salutation + full CEO name directly from DB fields.
        # Fallback to "z. Hd. der Geschäftsführung" when CEO name is unknown
        # so the letter always has a named addressee (required in Germany).
        salutation = (company_data.get('ceo_gender') or '').strip()
        ceo_name = (company_data.get('ceo_name') or '').strip()
        if is_usable_person_name(ceo_name):
            name_line_parts = [p for p in [salutation, ceo_name] if p]
            address_lines.append(' '.join(name_line_parts))
        else:
            address_lines.append('z. Hd. der Geschäftsführung')

        # Street
        if company_data.get('strasse'):
            address_lines.append(company_data['strasse'])

        # PLZ + City
        plz_city_parts = []
        if company_data.get('plz'):
            plz_city_parts.append(str(company_data['plz']))
        if company_data.get('ort'):
            plz_city_parts.append(company_data['ort'])
        if plz_city_parts:
            address_lines.append(' '.join(plz_city_parts))

        return address_lines
    
    def _draw_logo_on_canvas(
        # LEGACY — logo lives in the PDF blank template; unused in blank overlay mode.
        self,
        canvas_obj: canvas.Canvas,
        is_first_page: bool
    ) -> None:
        """
        Draw logo on canvas
        
        Args:
            canvas_obj: ReportLab canvas
            is_first_page: True for first page, False for later pages
        """
        if not os.path.exists(self.config.logo_path):
            return

        # Calculate logo width
        if is_first_page:
            logo_width = self.config.page_width * self.config.logo_first_width_percent
            top_offset = self.config.page_width * self.config.logo_first_top_offset_percent
        else:
            logo_width = self.config.page_width * self.config.logo_later_width_percent
            top_offset = self.config.page_width * self.config.logo_later_top_offset_percent

        # Read logo fresh from disk via PIL → BytesIO to bypass ReportLab's
        # module-level image cache, which prevents updated logos from appearing.
        try:
            from PIL import Image
            from reportlab.lib.utils import ImageReader
            with Image.open(self.config.logo_path) as img:
                aspect_ratio = img.width / img.height
                logo_height = logo_width / aspect_ratio
                buf = io.BytesIO()
                img.save(buf, format=img.format or "PNG")
                buf.seek(0)
            image_source = ImageReader(buf)
        except Exception:
            logo_height = logo_width / 8.0
            image_source = self.config.logo_path

        # Center horizontally, then apply horizontal offset
        x = (self.config.page_width - logo_width) / 2 + self.config.logo_horizontal_offset

        # Y position (bottom of logo), then apply vertical offset
        y = self.config.page_height - top_offset - logo_height - self.config.logo_vertical_offset

        canvas_obj.drawImage(
            image_source,
            x, y,
            width=logo_width,
            height=logo_height,
            preserveAspectRatio=True,
            mask='auto'
        )
    
    def _create_letter_story(
        self,
        address_lines: List[str],
        body_text: str,
        doc_width: float
    ) -> List:
        """
        Create ReportLab story for a letter
        
        Args:
            address_lines: Address block lines (recipient)
            body_text: Letter body content
            doc_width: Document width
        
        Returns:
            ReportLab story list
        """
        story = []

        # ====================================================================
        # RECIPIENT ADDRESS BLOCK — First Page Only
        # Rücksendeadresse lives in the PDF blank template; we only render
        # the recipient address here (starts at margin_top = 50mm).
        # ====================================================================

        # Recipient address (12pt)
        recipient_style = ParagraphStyle(
            'RecipientAddress',
            fontName=self.config.recipient_font,
            fontSize=self.config.recipient_size,
            leading=self.config.recipient_leading,
            alignment=TA_LEFT
        )
        
        # address.txt knows no formatting: every line is printed as written.
        # Escaped only here, after the lines were measured and fitted.
        for line in address_lines:
            story.append(Paragraph(escape_pdf_markup(line), recipient_style))

        # Reserve a CONSTANT height for block + gap, so the body starts at the
        # DIN 5008 position (98.5mm) whatever the profile's address.txt holds.
        # A fixed gap instead would shift the whole letter by one leading per
        # extra line and spill the closing onto page 2 — under the continuation
        # letterhead, or onto a white page for a profile with no pdf_blank_2.
        used = len(address_lines) * self.config.recipient_leading
        story.append(Spacer(1, max(self.config.address_block_reserved_height - used, 0)))
        
        # ====================================================================
        # BODY TEXT
        # ====================================================================
        
        self.renderer.render_text_to_story(body_text, story, doc_width)
        
        return story
    
    def _build_doc(
        self,
        output: object,
        on_first_page: Optional[object] = None,
        on_later_pages: Optional[object] = None,
    ) -> tuple:
        """
        Build a BaseDocTemplate with separate page templates for p.1 and p.2+.

        Uses margin_top for page 1 and margin_top_p2 for subsequent pages,
        allowing independent control over each. Header/footer callbacks are
        attached directly to PageTemplates (BaseDocTemplate pattern).

        Args:
            output: File path (str) or BytesIO buffer for the document.
            on_first_page: Canvas callback for page 1 (logo + footer). Optional.
            on_later_pages: Canvas callback for pages 2+ (logo only). Optional.

        Returns:
            Tuple of (BaseDocTemplate, Frame for page 1).
            The caller must prepend NextPageTemplate('later') to the story.
        """
        _noop = lambda c, d: None  # noqa: E731
        cfg = self.config
        pw, ph = cfg.page_width, cfg.page_height
        frame_width = pw - cfg.margin_left - cfg.margin_right

        frame_p1 = Frame(
            x1=cfg.margin_left,
            y1=cfg.margin_bottom,
            width=frame_width,
            height=ph - cfg.margin_top - cfg.margin_bottom,
            id='p1',
        )
        frame_p2 = Frame(
            x1=cfg.margin_left,
            y1=cfg.margin_bottom,
            width=frame_width,
            height=ph - cfg.margin_top_p2 - cfg.margin_bottom,
            id='p2',
        )
        doc = BaseDocTemplate(
            output,
            pagesize=A4,
            pageTemplates=[
                PageTemplate(
                    id='first',
                    frames=[frame_p1],
                    onPage=on_first_page or _noop,
                ),
                PageTemplate(
                    id='later',
                    frames=[frame_p2],
                    onPage=on_later_pages or _noop,
                ),
            ],
        )
        return doc, frame_p1

    def _generate_text_overlay_in_memory(
        self,
        company_data: dict,
        letter_body: str,
        report: Optional[LetterReport] = None,
    ) -> io.BytesIO:
        """
        Render address block + body text into an in-memory PDF (no logo, no footer).

        Used by blank overlay mode: logo and footer both live in the PDF blank
        template, so only the DIN 5008 text layer is rendered here.

        Args:
            company_data: Dictionary with company/address data.
            letter_body: Letter body content.
            report: Collector for findings about the recipient block.

        Returns:
            BytesIO buffer positioned at 0 containing the text-only PDF.
        """
        buf = io.BytesIO()
        address_lines = self._build_address(company_data, report)
        doc, frame_p1 = self._build_doc(buf)
        story = [NextPageTemplate('later')] + self._create_letter_story(
            address_lines, letter_body, frame_p1.width
        )
        doc.build(story)
        buf.seek(0)
        return buf

    def generate_single_letter_blank_overlay(
        self,
        company_data: dict,
        letter_body: str,
        output_path: str,
        report: Optional[LetterReport] = None,
    ) -> str:
        """
        Generate a PDF letter by overlaying DIN 5008 text on blank PDF templates.

        For each output page the matching blank template (page 1 or page 2+) is
        used as the background.  If no blank is available, the text-only page is
        written directly (white background).

        Args:
            company_data: Dictionary with company/address data.
            letter_body: Letter body content.
            output_path: Destination PDF file path.

        Returns:
            output_path
        """
        from pypdf import PdfReader, PdfWriter

        overlay_buf = self._generate_text_overlay_in_memory(
            company_data, letter_body, report
        )
        overlay_reader = PdfReader(overlay_buf)

        # Drop trailing pages that carry no text (e.g. a lone trailing spacer
        # that pushed ReportLab past the page boundary with blank content).
        overlay_pages = list(overlay_reader.pages)
        while len(overlay_pages) > 1:
            if (overlay_pages[-1].extract_text() or "").strip():
                break
            overlay_pages.pop()

        blank1_reader = PdfReader(self.config.blank_page1_path) if self.config.blank_page1_path else None
        blank2_reader = PdfReader(self.config.blank_page2_path) if self.config.blank_page2_path else None

        if blank1_reader is None:
            logger.warning(
                "PDF blank template not found for this profile — letter will have no letterhead. "
                "Upload pdf_blank_1.pdf / pdf_blank_2.pdf in the Company tab."
            )

        writer = PdfWriter()
        bare_pages: List[int] = []
        for i, overlay_page in enumerate(overlay_pages):
            blank_reader = blank1_reader if i == 0 else blank2_reader
            if blank_reader:
                writer.add_page(blank_reader.pages[0])
                writer.pages[-1].merge_page(overlay_page)
            else:
                # No letterhead for this page — it comes out white. This is the
                # fault that produced a bare page 2 when a letter grew.
                bare_pages.append(i + 1)
                writer.add_page(overlay_page)

        with open(output_path, "wb") as f:
            writer.write(f)

        if bare_pages and report is not None:
            pages = ", ".join(str(p) for p in bare_pages)
            if bare_pages == [2] or bare_pages[0] > 1:
                report.error(
                    "page_without_letterhead",
                    f"The letter runs onto page {pages}, but this profile has "
                    "no pdf_blank_2.pdf, so that page would print with no "
                    "letterhead; upload it in the Company tab or shorten the "
                    "letter text",
                    f"{len(overlay_pages)} pages generated",
                )
            else:
                report.error(
                    "page_without_letterhead",
                    f"Page {pages} of the letter has no letterhead because the "
                    "profile's PDF blank is missing",
                    f"{len(overlay_pages)} pages generated",
                )

        return output_path

    def generate_single_letter(
        self,
        company_data: dict,
        letter_body: str,
        output_path: str,
        report: Optional[LetterReport] = None,
    ) -> str:
        """Generate a single PDF letter using blank overlay mode.

        Args:
            company_data: Dictionary with company/address data
            letter_body: Letter content (without address)
            output_path: Output PDF path
            report: Collector for findings about this letter.

        Returns:
            Output path
        """
        if report is not None and not (letter_body or "").strip():
            report.error(
                "body_empty",
                "A letter body is empty; check the letter templates in the "
                "Company tab",
            )
        return self.generate_single_letter_blank_overlay(
            company_data, letter_body, output_path, report
        )
    
    def generate_pdf_letters(
        self,
        message_data: dict,
        output_dir: str,
        report: Optional[LetterReport] = None,
    ) -> Tuple[str, str]:
        """
        Generate TWO PDF letters (Schreiben 1 and Schreiben 2)

        Args:
            message_data: Dictionary with:
                - letter_1_body, letter_2_body: Letter content, its values
                  escaped (``TemplateEngine.render_template``)
                - firma, anrede, titel, vorname, nachname, strasse, plz, ort: Address
                - datum_schreiben_1, datum_schreiben_2: Dates (optional)
            output_dir: Output directory
            report: Collector for findings. When given, the config is validated
                before rendering and every stage records into it; the caller
                decides whether the result may be sent.

        Returns:
            (pdf1_path, pdf2_path)
        """
        if report is not None:
            self.config.validate(report)
        # Ensure output directory exists
        os.makedirs(output_dir, exist_ok=True)
        
        # Generate filenames (like old implementation)
        firma = message_data.get('firma', 'Company').replace(' ', '_').replace('/', '_')
        firma = ''.join(c for c in firma if c.isalnum() or c in ('_', '-'))[:50]
        
        # Handle dates
        datum1 = message_data.get('datum_schreiben_1', '')
        datum2 = message_data.get('datum_schreiben_2', '')
        
        if hasattr(datum1, 'strftime'):
            datum1_str = datum1.strftime('%d.%m.%Y')
        else:
            datum1_str = str(datum1)
        
        if hasattr(datum2, 'strftime'):
            datum2_str = datum2.strftime('%d.%m.%Y')
        else:
            datum2_str = str(datum2)
        
        datum1_filename = datum1_str.replace('.', '_')
        datum2_filename = datum2_str.replace('.', '_')
        
        pdf1_filename = f"{firma}_{datum1_filename}.pdf"
        if datum2_filename == datum1_filename:
            pdf2_filename = f"{firma}_{datum2_filename}_2.pdf"
        else:
            pdf2_filename = f"{firma}_{datum2_filename}.pdf"
        
        pdf1_path = os.path.join(output_dir, pdf1_filename)
        pdf2_path = os.path.join(output_dir, pdf2_filename)
        
        # Generate letter 1
        self.generate_single_letter(
            message_data,
            message_data.get('letter_1_body', ''),
            pdf1_path,
            report,
        )
        
        # Generate letter 2
        self.generate_single_letter(
            message_data,
            message_data.get('letter_2_body', ''),
            pdf2_path,
            report,
        )
        
        return (pdf1_path, pdf2_path)


# ============================================================================
# PUBLIC API - Backwards Compatible
# ============================================================================

def discard_generated_pdfs(paths: Iterable[str]) -> None:
    """Delete letters that are already inside a message.

    A letter is read once, into the MIME message, and never again: a follow-up
    regenerates its own from the stored data, and at 4000 mails a day two PDFs
    each add up to gigabytes. A file that will not go is logged and left, since
    a tidying failure must never decide whether a mail is sent.

    Args:
        paths: Files this run generated. Only these are touched: the output
            directory is shared with the campaigns of other profiles.
    """
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(f"Could not delete generated PDF {path}: {exc}")


def generate_pdf_letters(
    message_data: dict,
    output_dir: str,
    logo_path: Optional[str] = None,
    profile_name: Optional[str] = None,
    snapshot_dir: Optional[str] = None,
    address_override: Optional[str] = None,
    strict: bool = True,
    report: Optional[LetterReport] = None,
    app_config: Any = None,
) -> Tuple[str, str]:
    """Generate the two PDF letters, or refuse to.

    This is the gate: every stage records what it finds into one
    :class:`~workers.letter_diagnostics.LetterReport`, and a letter with a
    blocking finding is never handed back. The caller therefore cannot attach a
    letter that has no letterhead, an empty or half-printed recipient address,
    an unfilled ``{placeholder}``, or a page 2 the profile has no blank for.

    Args:
        message_data: Dictionary with letter data.
        output_dir: Output directory.
        logo_path: Path to logo (optional, uses default if None).
        profile_name: Human-readable profile name.  When supplied, margins and
            blank PDFs are resolved from that profile's directory so that
            parallel campaigns with different profiles stay fully isolated.
        snapshot_dir: Frozen asset directory for a scheduled campaign.
        address_override: Frozen address.txt for a scheduled campaign.
        strict: When True (the default) a blocking finding raises
            :class:`~workers.letter_diagnostics.LetterDefect`. Pass False only
            for previews, where showing the flawed result is the point.
        report: Optional caller-owned report; a fresh one is used otherwise.
            Pass one in to read the warnings of a letter that was accepted.
        app_config: The app's ConfigManager, for the margins when there is no
            profile.json.

    Returns:
        (pdf1_path, pdf2_path)

    Raises:
        LetterDefect: The letter must not be sent; the exception carries the
            full report and its message names the fault.
    """
    # Create config — pass profile_name so the correct profile's resources are used
    config = PDFConfig(
        profile_name=profile_name,
        snapshot_dir=snapshot_dir,
        address_override=address_override,
        app_config=app_config,
    )

    # Override logo path if provided
    if logo_path:
        config.logo_path = logo_path

    if report is None:
        report = new_report(message_data)

    generator = PDFGenerator(config)
    paths = generator.generate_pdf_letters(message_data, output_dir, report)

    if strict and not report.ok:
        raise LetterDefect(report)
    return paths


# ============================================================================
# TEST FUNCTION
# ============================================================================

def test_pdf_generation():
    """Test PDF generation"""
    test_data = {
        'firma': 'Test GmbH',
        'anrede': 'Herr',
        'vorname': 'Max',
        'nachname': 'Mustermann',
        'strasse': 'Teststraße 123',
        'plz': '12345',
        'ort': 'Teststadt',
        'datum_schreiben_1': '21.12.2024',
        'datum_schreiben_2': '28.12.2024',
        'letter_1_body': """
{right}21.12.2024{/right}

Sehr geehrter Herr Mustermann,

im Rahmen einer Recherche sind wir auf Ihr Unternehmen **Test GmbH** aufmerksam geworden.

{center}**Warum kommen wir auf Sie zu?**{/center}

Viele kleine und mittelständische Unternehmen ächzen unter Bürokratie und hohen Energiekosten.

{blank:1.0}

Mit freundlichen Grüßen,

Erika Musterfrau
Muster Beratung
""",
        'letter_2_body': """
{right}28.12.2024{/right}

Sehr geehrter Herr Mustermann,

ich nehme Bezug auf unser Schreiben vom **21.12.2024**.

{blue}Dies ist ein Test für blaue Farbe.{/blue}

Mit freundlichen Grüßen,

Erika Musterfrau
"""
    }
    
    output_dir = "/tmp/test_pdfs"
    os.makedirs(output_dir, exist_ok=True)
    
    pdf1, pdf2 = generate_pdf_letters(test_data, output_dir)
    print(f"✅ Test PDF 1: {pdf1}")
    print(f"✅ Test PDF 2: {pdf2}")
    return (pdf1, pdf2)


if __name__ == "__main__":
    test_pdf_generation()