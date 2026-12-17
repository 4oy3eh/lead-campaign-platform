#!/usr/bin/env python3
"""
Validation module for Lead Campaign Platform personalization.
Post-processing validation for Gemini AI generated paragraphs.
"""

import re
import logging
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass

from shared.ki_intro import DEFAULT_KI_INTRO, valid_starts

logger = logging.getLogger(__name__)


@dataclass
class ValidationResult:
    """Single paragraph validation result."""
    valid: bool
    issues: List[str]
    text: str
    word_count: int
    severity: str  # "pass", "warning", "error"


class PersonalizationValidator:
    """
    Validator for AI-personalized paragraphs.

    Checks:
    1. Text length (50-90 words)
    2. Forbidden phrases (interest, marketing, generic, political)
    3. Time mentions (HH:MM format)
    4. Ratings and reviews
    5. Correct sentence opening
    """
    
    # Forbidden phrases: expressions of interest (legal risk)
    # ========================================================================
    FORBIDDEN_INTEREST = [
        "interessant finden",
        "besonders interessant",
        "hat uns beeindruckt",
        "möchten wir hervorheben",
        "finden wir spannend",
        "begeistert uns",
        "fällt uns auf",
        "möchten wir betonen",
        "hat uns überzeugt",
        "beeindruckt uns",
    ]
    
    # Forbidden phrases: marketing (copying company slogans)
    # ========================================================================
    FORBIDDEN_MARKETING = [
        "freut sich auf",
        "freut sich darauf",
        "verwöhnt seine gäste",
        "verwöhnen ihre gäste",
        "begeistert kunden seit",
        "stolz darauf",
        "mit leidenschaft",
        "herzlich willkommen",
        "wir laden sie ein",
    ]
    
    # Forbidden phrases: generic/obvious statements
    # ========================================================================
    FORBIDDEN_GENERIC = [
        "ansprechpartner auf der webseite",
        "auf der webseite genannt",
        "öffnungszeiten sind aufgeführt",
        "öffnungszeiten detailliert aufgeführt",
        "kontaktformular verfügbar",
        "auf der webseite zu finden",
    ]
    
    # Forbidden phrases: political/social topics (legal risk)
    # ========================================================================
    FORBIDDEN_POLITICAL = [
        "positioniert sich gegen rassismus",
        "gegen rassismus",
        "gegen faschismus",
        "gegen homophobie",
        "gegen sexismus",
        "gegen diskriminierung",
        "setzt sich für lgbtq",
        "unterstützt lgbtq",
    ]
    
    # Regex patterns
    # ========================================================================

    # Time in HH:MM or H:MM format
    PATTERN_TIME = r'\b\d{1,2}:\d{2}\b'

    # Ratings and reviews
    PATTERN_RATINGS = [
        r'\d+[,\.]\d+\s*sterne',          # "4,7 Sterne"
        r'google[- ]?bewertung',          # "Google-Bewertung"
        r'facebook[- ]?rating',           # "Facebook-Rating"
        r'\d+\s*von\s*5\s*sternen',       # "4 von 5 Sternen"
        r'\d+[,\.]\d+[/]\d+',             # "4.7/5"
        r'positiv(e|en)?\s+bewertung',    # "positive Bewertung"
        r'gut\s+bewertet',                # "gut bewertet"
        r'ausgezeichnet\s+bewertet',      # "ausgezeichnet bewertet"
    ]
    
    # Required sentence openings
    # ========================================================================
    #: Openings accepted when no phrase is passed in. Derived from the
    #: default so this class and shared.ki_intro can never drift apart.
    VALID_STARTS = valid_starts(DEFAULT_KI_INTRO)

    def __init__(
        self,
        strict_mode: bool = True,
        intro_phrase: Optional[str] = DEFAULT_KI_INTRO,
    ):
        """
        Args:
            strict_mode: If True, any issue fails validation.
                        If False, only errors fail (warnings pass).
            intro_phrase: The configured opening phrase the paragraph must
                begin with (see :mod:`shared.ki_intro`). Pass ``None`` to skip
                the opening check entirely - the right choice for a
                ``{ki_url_text:LANG}`` run, where the model translates the
                opening into another language.
        """
        self.strict_mode = strict_mode
        self.intro_phrase = intro_phrase
        self.valid_starts = (
            None if intro_phrase is None else valid_starts(intro_phrase)
        )
    
    def validate(self, text: str, url: str = "") -> ValidationResult:
        """
        Run all validation checks on a generated paragraph.

        Args:
            text: Generated paragraph text.
            url: Company URL (for logging context).

        Returns:
            ValidationResult with detailed issue breakdown.
        """
        issues = []
        severity = "pass"
        
        # 1. Length check
        word_count = len(text.split())
        if word_count < 50:
            issues.append(f"TOO_SHORT: {word_count} words (min 50)")
            severity = "error"
        elif word_count > 90:
            issues.append(f"TOO_LONG: {word_count} words (max 90)")
            severity = "error"
        
        # 2. Required opening phrase (skipped when intro_phrase is None,
        #    e.g. a foreign-language paragraph with a translated opening)
        if self.valid_starts is not None:
            starts_correctly = any(
                text.strip().startswith(start)
                for start in self.valid_starts
            )
            if not starts_correctly:
                issues.append(
                    f"WRONG_START: must begin with {self.intro_phrase!r}"
                )
                severity = "error"
        
        # 3. Forbidden interest phrases
        interest_found = self._check_forbidden_phrases(
            text, 
            self.FORBIDDEN_INTEREST, 
            "INTEREST"
        )
        if interest_found:
            issues.extend(interest_found)
            severity = "error"  # Legal risk

        # 4. Forbidden marketing phrases
        marketing_found = self._check_forbidden_phrases(
            text, 
            self.FORBIDDEN_MARKETING, 
            "MARKETING"
        )
        if marketing_found:
            issues.extend(marketing_found)
            if severity == "pass":
                severity = "warning"

        # 5. Time mentions (HH:MM)
        time_found = self._check_time_mentions(text)
        if time_found:
            issues.extend(time_found)
            severity = "error"

        # 6. Ratings and reviews
        ratings_found = self._check_ratings(text)
        if ratings_found:
            issues.extend(ratings_found)
            severity = "error"

        # 7. Generic/obvious statements
        generic_found = self._check_forbidden_phrases(
            text,
            self.FORBIDDEN_GENERIC,
            "GENERIC"
        )
        if generic_found:
            issues.extend(generic_found)
            if severity == "pass":
                severity = "warning"
        
        # 8. Political statements
        political_found = self._check_forbidden_phrases(
            text,
            self.FORBIDDEN_POLITICAL,
            "POLITICAL"
        )
        if political_found:
            issues.extend(political_found)
            severity = "error"  # Legal risk

        # Final validity
        if self.strict_mode:
            valid = len(issues) == 0
        else:
            # Non-strict mode: only errors fail, warnings pass
            valid = severity != "error"
        
        return ValidationResult(
            valid=valid,
            issues=issues,
            text=text,
            word_count=word_count,
            severity=severity
        )
    
    def _check_forbidden_phrases(
        self, 
        text: str, 
        phrases: List[str], 
        category: str
    ) -> List[str]:
        """Check text against a list of forbidden phrases in the given category."""
        found = []
        text_lower = text.lower()
        
        for phrase in phrases:
            if phrase.lower() in text_lower:
                found.append(f"{category}_PHRASE: '{phrase}'")
        
        return found
    
    def _check_time_mentions(self, text: str) -> List[str]:
        """Check for time mentions in HH:MM format."""
        found = []
        matches = re.findall(self.PATTERN_TIME, text)
        
        if matches:
            found.append(f"TIME_MENTIONED: {matches}")
        
        return found
    
    def _check_ratings(self, text: str) -> List[str]:
        """Check for rating/review mentions."""
        found = []
        
        for pattern in self.PATTERN_RATINGS:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                found.append(f"RATING_MENTIONED: {matches} (pattern: {pattern})")
        
        return found
    
    def get_validation_summary(self, results: List[ValidationResult]) -> Dict:
        """
        Aggregate statistics across multiple validation results.

        Args:
            results: List of ValidationResult objects.

        Returns:
            Dict with pass/fail counts, pass rate, avg word count, and issue breakdown.
        """
        total = len(results)
        passed = sum(1 for r in results if r.valid)
        failed = total - passed
        
        # Group issues by type
        issue_counts = {}
        for result in results:
            for issue in result.issues:
                # Extract issue type (before first ":")
                issue_type = issue.split(":")[0]
                issue_counts[issue_type] = issue_counts.get(issue_type, 0) + 1
        
        # Average word count
        avg_words = sum(r.word_count for r in results) / total if total > 0 else 0
        
        return {
            "total": total,
            "passed": passed,
            "failed": failed,
            "pass_rate": f"{(passed/total*100):.1f}%" if total > 0 else "0%",
            "avg_word_count": round(avg_words, 1),
            "issue_breakdown": issue_counts
        }


# ============================================================================
# Convenience functions
# ============================================================================

def validate_paragraph(
    text: str,
    url: str = "",
    strict: bool = True,
    intro_phrase: Optional[str] = DEFAULT_KI_INTRO,
) -> Dict:
    """
    Validate a single paragraph (shorthand).

    Args:
        text: Paragraph text.
        url: Company URL (optional, for logging).
        strict: Strict mode flag.
        intro_phrase: Configured opening phrase, or None to skip that check.

    Returns:
        Dict with valid, issues, word_count, severity, text.
    """
    validator = PersonalizationValidator(
        strict_mode=strict, intro_phrase=intro_phrase
    )
    result = validator.validate(text, url)
    
    return {
        "valid": result.valid,
        "issues": result.issues,
        "word_count": result.word_count,
        "severity": result.severity,
        "text": result.text
    }


def batch_validate(
    texts: List[Tuple[str, str]],
    strict: bool = True,
    intro_phrase: Optional[str] = DEFAULT_KI_INTRO,
) -> Dict:
    """
    Validate multiple paragraphs and return aggregate summary.

    Args:
        texts: List of (text, url) tuples.
        strict: Strict mode flag.
        intro_phrase: Configured opening phrase, or None to skip that check.

    Returns:
        Dict with summary statistics and per-item results.
    """
    validator = PersonalizationValidator(
        strict_mode=strict, intro_phrase=intro_phrase
    )
    results = [validator.validate(text, url) for text, url in texts]
    summary = validator.get_validation_summary(results)
    
    return {
        "summary": summary,
        "results": [
            {
                "url": url,
                "valid": r.valid,
                "issues": r.issues,
                "severity": r.severity,
                "word_count": r.word_count
            }
            for (_, url), r in zip(texts, results)
        ]
    }


# ============================================================================
# USAGE EXAMPLES
# ============================================================================

if __name__ == "__main__":
    print("=" * 80)
    print("EXAMPLE 1: Valid text")
    print("=" * 80)
    
    good_text = """Aus Ihrer Webseite entnehmen wir, dass die Tischlerei Helmut Meyer GmbH seit 50 Jahren Fenster und Türen für private, gewerbliche und öffentliche Auftraggeber fertigt. Dabei liegt ein besonderer Fokus auf Holz- und Holz-Aluminium-Fenstern sowie auf Altbausanierungen. Ihr Einzugsgebiet umfasst Winsen/Luhe und Umgebung. Durch die Kombination aus traditionellem Tischlerhandwerk und moderner CNC-Technik wird eine hohe Qualität und detailgenaue Verarbeitung gewährleistet."""
    
    result1 = validate_paragraph(good_text, "https://tischlerei-meyer.de")
    print(f"Valid: {result1['valid']}")
    print(f"Word count: {result1['word_count']}")
    print(f"Issues: {result1['issues']}")
    print(f"Severity: {result1['severity']}")
    
    print("\n" + "=" * 80)
    print("EXAMPLE 2: Invalid text (time + interest phrases)")
    print("=" * 80)
    
    bad_text = """Aus Ihrer Webseite entnehmen wir, dass Sie im Chinarestaurant Pavillon ein Mittagsbuffet anbieten, das werktags von 11:30 bis 14:00 Uhr verfügbar ist. Besonders interessant finden wir Ihr Angebot. Mit 4,7 Sternen auf Google zeigen Sie Kundenorientierung."""
    
    result2 = validate_paragraph(bad_text, "https://restaurant-pavillon.de")
    print(f"Valid: {result2['valid']}")
    print(f"Word count: {result2['word_count']}")
    print("Issues:")
    for issue in result2['issues']:
        print(f"  - {issue}")
    print(f"Severity: {result2['severity']}")
    
    print("\n" + "=" * 80)
    print("EXAMPLE 3: Batch validation")
    print("=" * 80)
    
    texts = [
        (good_text, "https://tischlerei-meyer.de"),
        (bad_text, "https://restaurant-pavillon.de"),
    ]
    
    batch_result = batch_validate(texts)
    print("Summary:")
    import json
    print(json.dumps(batch_result['summary'], indent=2, ensure_ascii=False))