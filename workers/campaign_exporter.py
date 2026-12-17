"""campaign_exporter — CSV export for scheduled campaign companies."""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, QThread, pyqtSignal

logger = logging.getLogger(__name__)

# Column mapping: (db_field, german_header).
# Changing headers or adding columns only requires editing this list.
EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("name", "Firmenname"),
    ("address", "Adresse"),
    ("plz", "PLZ"),
    ("city", "Stadt"),
    ("country", "Land"),
    ("email", "E-Mail"),
    ("phone", "Telefon"),
    ("website", "Website"),
    ("ceo_name", "Ansprechpartner"),
    ("industry", "Branche"),
    ("industry_ai_category", "KI-Kategorie"),
    ("industry_ai_subcategory", "KI-Unterkategorie"),
    ("source", "Quelle"),
]


def export_campaign_to_csv(
    companies: list[dict],
    filepath: str | Path,
    *,
    columns: list[tuple[str, str]] | None = None,
) -> int:
    """Write company list to a CSV file with German headers.

    Args:
        companies: List of company dicts from DB.
        filepath: Destination file path.
        columns: Column mapping (field, header). Defaults to EXPORT_COLUMNS.

    Returns:
        Number of data rows written.
    """
    cols = columns or EXPORT_COLUMNS
    with Path(filepath).open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow([header for _, header in cols])
        for company in companies:
            writer.writerow([company.get(field) or "" for field, _ in cols])
    return len(companies)


class CampaignExportWorker(QThread):
    """Background worker: fetches company details and writes CSV.

    Args:
        fetch_companies: Returns the company detail dicts for a campaign ID
            (the UI passes ``ScheduledCampaignController.companies_detail_reader()``,
            which opens a connection of its own and raises instead of using the
            GUI thread's). Called on the worker thread. A callable instead of
            the controller keeps ``workers/`` free of controller imports.
        campaign_id: ID of the scheduled campaign to export.
        filepath: Destination CSV file path.
        parent: Optional Qt parent.

    Signals:
        export_finished(int): Emitted with row count on success. Named
            ``export_finished`` (not ``finished``) so the built-in
            ``QThread.finished`` stays available for safe disposal.
        error(str): Emitted with error message on failure.
    """

    export_finished = pyqtSignal(int)
    error = pyqtSignal(str)

    def __init__(
        self,
        fetch_companies: Callable[[int], list[dict]],
        campaign_id: int,
        filepath: str,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._fetch_companies = fetch_companies
        self._campaign_id = campaign_id
        self._filepath = filepath

    def run(self) -> None:
        """Fetch company data from DB and write CSV."""
        try:
            companies = self._fetch_companies(self._campaign_id)
            count = export_campaign_to_csv(companies, self._filepath)
            self.export_finished.emit(count)
        except Exception as exc:
            logger.exception("CSV export failed for campaign %d", self._campaign_id)
            self.error.emit(str(exc))
