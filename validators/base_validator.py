"""Base class for all company validators."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class ValidationResult:
    """Result of a single validation check.

    Attributes:
        valid: Whether the company passed validation.
        exclude: Unused — kept for backward compatibility only.
        reason: Human-readable explanation if not valid.
        metadata: Optional extra data (e.g. detected country code).
    """
    valid: bool
    exclude: bool = False
    reason: str = ""
    metadata: dict = field(default_factory=dict)


class BaseValidator(ABC):
    """Abstract base for all company validators.

    Validators are pure Python — no PyQt6, no DB calls, no side effects.
    They receive a company dict and return a ValidationResult.
    DB writes and UI updates are handled by the caller (worker or CLI).
    """

    @abstractmethod
    def validate(self, company: dict) -> ValidationResult:
        """Validate a single company.

        Args:
            company: Company dict with keys:
                id, name, website, address, city, plz, country

        Returns:
            ValidationResult describing the outcome.
        """
