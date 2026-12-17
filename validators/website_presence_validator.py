"""Validator: excludes companies with no website.

Companies without a website have no contact point for this campaign — exclude them.
This should be the first validator in the chain to skip all further checks early.
"""
from validators.base_validator import BaseValidator, ValidationResult


class WebsitePresenceValidator(BaseValidator):
    """Excludes companies that have no website field."""

    def validate(self, company: dict) -> ValidationResult:
        if not (company.get('website') or '').strip():
            return ValidationResult(valid=False)
        return ValidationResult(valid=True)