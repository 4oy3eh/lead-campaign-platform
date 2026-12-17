"""QThread worker for importing companies from OpenStreetMap via Overpass API.

Uses the same Overpass query approach as module 01 (osm_scraper.py) but runs
inside the desktop app and writes through the PostgreSQL ``Database``.

Configuration is done via OsmImportConfig; the worker is started from
EnrichmentDialog's "Import (OSM)" tab.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from workers.worker_base import WorkerBase

if TYPE_CHECKING:
    import overpy

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Overpass server pool — same as module 01
# ---------------------------------------------------------------------------
_OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",           # main, Germany
    "https://overpass.private.coffee/api/interpreter",   # EU (Austria)
    "https://overpass.openstreetmap.fr/api/interpreter", # France
]

# ---------------------------------------------------------------------------
# OSM category → Overpass tag condition
# ---------------------------------------------------------------------------
OSM_CATEGORIES: dict[str, str] = {
    # ── Offices & professional services ──────────────────────────────────
    "office_biz": (
        '["name"]["office"]'
        '["office"!="lawyer"]["office"!="notary"]'
        '["office"!="government"]["office"!="administrative"]'
    ),

    # ── Retail ───────────────────────────────────────────────────────────
    "shop": '["name"]["shop"]',

    # ── Crafts & trades ──────────────────────────────────────────────────
    "craft": '["name"]["craft"]',

    # ── Food & drink ─────────────────────────────────────────────────────
    "food_drink": (
        '["name"]["amenity"~'
        '"restaurant|cafe|bar|pub|fast_food|ice_cream|food_court|biergarten"]'
    ),

    # ── Accommodation ────────────────────────────────────────────────────
    "accommodation": (
        '["name"]["tourism"~'
        '"hotel|motel|guest_house|hostel|apartment|chalet|camp_site|caravan_site|wilderness_hut"]'
    ),

    # ── Healthcare ───────────────────────────────────────────────────────
    "medical": (
        '["name"]["amenity"~'
        '"hospital|clinic|dentist|pharmacy|veterinary|doctors|nursing_home"]'
    ),
    "healthcare_specialist": '["name"]["healthcare"]',

    # ── Sports & fitness ─────────────────────────────────────────────────
    "sports_fitness": (
        '["name"]["leisure"~'
        '"sports_centre|fitness_centre|swimming_pool|gym|golf_course|'
        'miniature_golf|bowling_alley|horse_riding|water_park|marina"]'
    ),

    # ── Entertainment & events ───────────────────────────────────────────
    "entertainment": (
        '["name"]["amenity"~'
        '"cinema|theatre|nightclub|casino|arts_centre|'
        'conference_centre|events_venue|studio"]'
    ),

    # ── Leisure (non-sport) ──────────────────────────────────────────────
    "leisure_other": (
        '["name"]["leisure"~'
        '"escape_game|amusement_arcade|dance|sauna|spa|hackerspace|beach_resort"]'
    ),

    # ── Tourism & attractions ────────────────────────────────────────────
    "tourism_attraction": (
        '["name"]["tourism"~'
        '"museum|gallery|theme_park|zoo|aquarium|attraction"]'
    ),

    # ── Education ────────────────────────────────────────────────────────
    "education": (
        '["name"]["amenity"~'
        '"school|university|college|kindergarten|driving_school|'
        'language_school|music_school|dancing_school|prep_school"]'
    ),

    # ── Finance & banking ────────────────────────────────────────────────
    "finance": '["name"]["amenity"~"bank|bureau_de_change"]',

    # ── Automotive & transport ───────────────────────────────────────────
    "automotive": (
        '["name"]["amenity"~"fuel|car_wash|car_rental|bicycle_rental|taxi"]'
    ),

    # ── Industry & production ────────────────────────────────────────────
    "industrial": '["name"]["man_made"="works"]',
    "industrial_facility": (
        '["name"]["industrial"~"factory|workshop|warehouse|depot|port"]'
    ),

    # ── Social & care ────────────────────────────────────────────────────
    "social": (
        '["name"]["amenity"~'
        '"social_facility|childcare|animal_boarding|animal_shelter|funeral_home|marketplace"]'
    ),

    # ── Religious ────────────────────────────────────────────────────────
    "religious": '["name"]["amenity"="place_of_worship"]',

    # ── Public services ──────────────────────────────────────────────────
    "public_service": (
        '["name"]["amenity"~"post_office|library|community_centre|social_centre"]'
    ),

    # ── Excluded by default (legal & government) ─────────────────────────
    "office_legal": '["name"]["office"~"lawyer|notary"]',
    "gov_office":   '["name"]["office"~"government|administrative"]',
    "gov_public":   (
        '["name"]["amenity"~'
        '"courthouse|police|fire_station|townhall|prison|embassy|ranger_station"]'
    ),
}

# Keys excluded from the default "everything except legal & gov" preset
_EXCLUDED_KEYS: frozenset[str] = frozenset({"office_legal", "gov_office", "gov_public"})

# Default: all categories except legal & government
DEFAULT_CATEGORIES: list[str] = [k for k in OSM_CATEGORIES if k not in _EXCLUDED_KEYS]

# Name-based backup filter — catches edge cases not covered by OSM tags
_LEGAL_GOV_NAME_TERMS = [
    "rechtsanwalt", "rechtsanwälte", "anwalt", "anwälte",
    "kanzlei", "notar", "notariat",
    "gericht", "amtsgericht", "landgericht", "verwaltungsgericht",
    "justiz", "staatsanwalt",
    "finanzamt", "ordnungsamt", "bürgeramt", "rathaus",
    "polizei", "feuerwehr", "landratsamt", "bezirksamt",
]

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class OsmImportConfig:
    """Configuration for a single OSM import run.

    Attributes:
        plz_list: 5-digit postal codes to iterate.  Empty → use country-wide search.
        country: ISO-2 code (e.g. 'DE').  Used when plz_list is empty.
        categories: Subset of OSM_CATEGORIES keys to include.
        delay: Seconds to wait between Overpass requests (rate limiting).
        skip_existing: If True, skip companies whose name+PLZ already exist in DB.
        admin_level: OSM admin_level used to split country into sub-regions (4–8).
            6 = Landkreise for Germany.  Higher = smaller regions = more queries.
    """

    plz_list: list[str] = field(default_factory=list)
    country: str = ""
    categories: list[str] = field(default_factory=lambda: list(DEFAULT_CATEGORIES))
    delay: float = 2.0
    skip_existing: bool = True
    admin_level: int = 6


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clean_phone(raw: str) -> Optional[str]:
    """Strip non-phone characters from a raw phone string."""
    if not raw:
        return None
    cleaned = re.sub(r"[^\d+\-() /]", "", raw.strip())
    return cleaned or None


def _normalize_url(raw: str) -> Optional[str]:
    """Ensure URL has a scheme."""
    if not raw:
        return None
    url = raw.strip()
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url or None


def _is_legal_or_gov(name: str, industry: str) -> bool:
    """Return True if name or industry signals a legal/government entity.

    Backup filter for edge cases not caught by Overpass tag conditions.
    """
    name_lower = name.lower()
    ind_lower = (industry or "").lower()
    if any(t in ind_lower for t in ("lawyer", "notary", "government", "administrative")):
        return True
    return any(t in name_lower for t in _LEGAL_GOV_NAME_TERMS)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

class OsmImportWorker(QThread):
    """Import companies from OpenStreetMap (Overpass API) into the app's database.

    Signals:
        progress(current, total): PLZ index progress.
        log_line(str):            Log message for the UI text widget.
        stats_updated(dict):      Live counters: found, saved, skipped, errors.
        finished_stats(dict):     Final stats on completion or stop. Named
            ``finished_stats`` (not ``finished``) so the built-in
            ``QThread.finished`` stays available for safe disposal.
    """

    progress = pyqtSignal(int, int)
    log_line = pyqtSignal(str)
    stats_updated = pyqtSignal(dict)
    finished_stats = pyqtSignal(dict)

    def __init__(self, config: OsmImportConfig, db) -> None:
        super().__init__()
        self._config = config
        self._db = db          # shared manager (GUI thread); swapped for a
        self._shared_db = db   # dedicated connection inside run()
        self._stop_flag = False
        self._api: Optional[overpy.Overpass] = None
        self._server_idx = 0
        cats = set(config.categories or [])
        self._gov_wanted = bool(cats & _EXCLUDED_KEYS)

    def stop(self) -> None:
        """Request graceful stop after the current PLZ finishes."""
        self._stop_flag = True

    # ------------------------------------------------------------------
    # QThread entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Run the OSM import loop.

        Wrapped in try/finally so ``finished_stats`` is emitted on every exit
        path — including a crash inside country/PLZ mode — otherwise the UI
        would stay stuck in the "running" state with the Stop button frozen.
        """
        self._stop_flag = False
        stats: dict = {"found": 0, "saved": 0, "skipped": 0, "errors": 0, "plz_done": 0}
        own_db = None

        try:
            try:
                import overpy  # noqa: PLC0415 — intentional late import (optional dep)
            except ImportError:
                self.log_line.emit(
                    "❌ 'overpy' is not installed.\n"
                    "   Run:  pip install overpy"
                )
                return

            # Dedicated DB connection — this worker writes from its own thread.
            self._db, own_db = WorkerBase.open_dedicated_db(self._shared_db)

            self._api = overpy.Overpass(url=_OVERPASS_SERVERS[0])

            plz_list = list(self._config.plz_list)
            country = self._config.country.strip().upper()

            if not plz_list and not country:
                self.log_line.emit("❌ No PLZ list and no country specified.")
                return

            if plz_list:
                # PLZ mode — unchanged
                self._run_plz_mode(plz_list, country, overpy, stats)
            else:
                # Country mode — admin-level chunking
                self._run_country_mode(country, overpy, stats)

            self.log_line.emit(
                f"\n✅ Done.  Found: {stats['found']}  Saved: {stats['saved']}  "
                f"Skipped: {stats['skipped']}  Errors: {stats['errors']}"
            )
        except Exception as exc:
            logger.exception(f"OSM import crashed: {exc}")
            self.log_line.emit(f"\n❌ Import crashed: {exc}")
            stats["errors"] += 1
        finally:
            if own_db is not None:
                own_db.disconnect()
            self._db = self._shared_db
            self.finished_stats.emit(stats)

    # ------------------------------------------------------------------
    # PLZ mode
    # ------------------------------------------------------------------

    def _run_plz_mode(
        self,
        plz_list: list[str],
        country: str,
        overpy_module,
        stats: dict,
    ) -> None:
        """Iterate over a list of postal codes and import companies.

        Args:
            plz_list: List of 5-digit postal codes.
            country: Fallback ISO-2 country code for elements without addr:country.
            overpy_module: The imported overpy module.
            stats: Mutable stats dict to update in-place.
        """
        total = len(plz_list)
        self.progress.emit(0, total)

        for idx, plz in enumerate(plz_list):
            if self._stop_flag:
                self.log_line.emit("⏹ Stopped by user.")
                break

            self.log_line.emit(f"→ PLZ {plz}")

            try:
                result = self._fetch_plz(plz, overpy_module)
                if result is None:
                    self.log_line.emit(f"  ⚠ No data for PLZ {plz}")
                else:
                    self._process_elements(result, country, district=None, stats=stats)
            except Exception as exc:
                logger.error(f"OSM import error for PLZ {plz}: {exc}")
                self.log_line.emit(f"  ❌ {exc}")
                stats["errors"] += 1

            stats["plz_done"] += 1
            self.stats_updated.emit(dict(stats))
            self.progress.emit(idx + 1, total)

            if idx < total - 1 and not self._stop_flag:
                time.sleep(self._config.delay)

    # ------------------------------------------------------------------
    # Country mode (admin-level chunking)
    # ------------------------------------------------------------------

    def _run_country_mode(
        self,
        country: str,
        overpy_module,
        stats: dict,
    ) -> None:
        """Import companies for an entire country using admin-level sub-regions.

        Step 1: Fetch all admin_level=N relations for the country.
        Step 2: For each region, query companies inside it and tag with district name.

        Args:
            country: ISO-2 country code (e.g. 'DE').
            overpy_module: The imported overpy module.
            stats: Mutable stats dict to update in-place.
        """
        level = self._config.admin_level
        self.log_line.emit(
            f"🌍 Country-wide search: {country}  (admin_level={level})"
        )

        regions = self._fetch_admin_regions(country, level, overpy_module)
        if not regions:
            self.log_line.emit(
                f"  ❌ Could not retrieve admin_level={level} regions for {country}."
            )
            return

        self.log_line.emit(f"  📍 {len(regions)} regions found")
        total = len(regions)
        self.progress.emit(0, total)

        for idx, (rel_id, region_name) in enumerate(regions):
            if self._stop_flag:
                self.log_line.emit("⏹ Stopped by user.")
                break

            self.log_line.emit(f"→ [{idx + 1}/{total}] {region_name}")

            try:
                area_id = rel_id + 3_600_000_000
                result = self._fetch_area(area_id, overpy_module)
                if result is None:
                    self.log_line.emit(f"  ⚠ No data for {region_name}")
                else:
                    self._process_elements(
                        result, country, district=region_name, stats=stats
                    )
            except Exception as exc:
                logger.error(f"OSM import error for region {region_name}: {exc}")
                self.log_line.emit(f"  ❌ {exc}")
                stats["errors"] += 1

            stats["plz_done"] += 1
            self.stats_updated.emit(dict(stats))
            self.progress.emit(idx + 1, total)

            if idx < total - 1 and not self._stop_flag:
                time.sleep(self._config.delay)

    def _fetch_admin_regions(
        self,
        country: str,
        level: int,
        overpy_module,
    ) -> list[tuple[int, str]]:
        """Return (relation_id, name) pairs for all admin sub-regions of a country.

        Args:
            country: ISO-2 country code.
            level: OSM admin_level (e.g. 6 for German Landkreise).
            overpy_module: The imported overpy module.

        Returns:
            List of (relation_id, name) tuples, empty on failure.
        """
        query = (
            f'[out:json][timeout:120];\n'
            f'area["ISO3166-1:alpha2"="{country}"][admin_level=2]->.country_area;\n'
            f'relation["admin_level"="{level}"](area.country_area)["name"];\n'
            f'out tags;'
        )
        self.log_line.emit(f"  ⏳ Fetching admin_level={level} regions…")
        result = self._query_with_retry(query, label=f"regions({country})", overpy_module=overpy_module)
        if result is None:
            return []
        regions: list[tuple[int, str]] = []
        for rel in result.relations:
            tags = rel.tags or {}  # overpy types tags Optional; parsed JSON gives a dict
            name = tags.get("name") or tags.get("name:de") or str(rel.id)
            regions.append((rel.id, name))
        return regions

    # ------------------------------------------------------------------
    # Element processing
    # ------------------------------------------------------------------

    def _process_elements(
        self,
        result,
        search_country: str,
        district: Optional[str],
        stats: dict,
    ) -> None:
        """Save OSM elements from a result set into the database.

        Args:
            result: overpy.Result object.
            search_country: ISO-2 fallback country code.
            district: Region name to store in companies.district (None in PLZ mode).
            stats: Mutable stats dict to update in-place.
        """
        elements = (
            list(getattr(result, "nodes", []))
            + list(getattr(result, "ways", []))
        )
        self.log_line.emit(f"  {len(elements)} elements")

        for el in elements:
            if self._stop_flag:
                break
            company = self._parse_element(el, search_country, district=district)
            if company is None:
                stats["skipped"] += 1
                continue
            stats["found"] += 1
            outcome = self._db.companies.upsert_company_from_osm(
                company, skip_existing=self._config.skip_existing
            )
            if outcome == "saved":
                stats["saved"] += 1
            elif outcome == "skipped":
                stats["skipped"] += 1
            else:
                stats["errors"] += 1

    # ------------------------------------------------------------------
    # Overpass fetch helpers
    # ------------------------------------------------------------------

    def _fetch_plz(self, plz: str, overpy_module) -> Optional[object]:
        """Build and execute a PLZ-based Overpass query.

        Args:
            plz: 5-digit postal code string.
            overpy_module: The imported overpy module.

        Returns:
            overpy.Result or None on failure / stop.
        """
        cats = self._config.categories or DEFAULT_CATEGORIES
        tag_conditions = [OSM_CATEGORIES[c] for c in cats if c in OSM_CATEGORIES] or [
            OSM_CATEGORIES["office_biz"]
        ]
        node_lines = "\n".join(
            f'  node["addr:postcode"="{plz}"]{t};' for t in tag_conditions
        )
        way_lines = "\n".join(
            f'  way["addr:postcode"="{plz}"]{t};' for t in tag_conditions
        )
        query = (
            f'[out:json][timeout:90];\n'
            f'(\n{node_lines}\n{way_lines}\n);\n'
            f'out body;'
        )
        return self._query_with_retry(query, label=f"PLZ {plz}", overpy_module=overpy_module)

    def _fetch_area(self, area_id: int, overpy_module) -> Optional[object]:
        """Build and execute an area-id-based Overpass query (for admin regions).

        Args:
            area_id: Overpass area ID (relation_id + 3_600_000_000).
            overpy_module: The imported overpy module.

        Returns:
            overpy.Result or None on failure / stop.
        """
        cats = self._config.categories or DEFAULT_CATEGORIES
        tag_conditions = [OSM_CATEGORIES[c] for c in cats if c in OSM_CATEGORIES] or [
            OSM_CATEGORIES["office_biz"]
        ]
        node_lines = "\n".join(
            f'  node(area:{area_id}){t};' for t in tag_conditions
        )
        way_lines = "\n".join(
            f'  way(area:{area_id}){t};' for t in tag_conditions
        )
        query = (
            f'[out:json][timeout:120];\n'
            f'(\n{node_lines}\n{way_lines}\n);\n'
            f'out body;'
        )
        return self._query_with_retry(query, label=f"area:{area_id}", overpy_module=overpy_module)

    @property
    def _overpass(self) -> overpy.Overpass:
        """The Overpass client of the current server; :meth:`run` creates it.

        Raises:
            RuntimeError: Before :meth:`run` there is none.
        """
        if self._api is None:
            raise RuntimeError("no Overpass client before run()")
        return self._api

    def _rotate_server(self, overpy_module) -> None:
        """Advance to the next server in the pool (wraps around)."""
        self._server_idx = (self._server_idx + 1) % len(_OVERPASS_SERVERS)
        self._api = overpy_module.Overpass(url=_OVERPASS_SERVERS[self._server_idx])
        self.log_line.emit(f"  🔄 Switched to {_OVERPASS_SERVERS[self._server_idx]}")

    def _query_with_retry(
        self,
        query: str,
        label: str,
        overpy_module,
    ) -> Optional[overpy.Result]:
        """Execute an Overpass query, retrying until success or stop.

        Strategy:
        - Rate-limit (429 / too many requests / server overloaded):
            wait 15 s, retry the SAME server — never skip a region.
        - Ban / HTML error page (403 / forbidden / text/html):
            rotate to next server, retry immediately.
        - Gateway timeout:
            rotate to next server, retry immediately.
        - Unknown error:
            log and return None (skip region).

        Args:
            query: Overpass QL string.
            label: Short description for log messages.
            overpy_module: The imported overpy module.

        Returns:
            overpy.Result or None on unrecoverable failure / stop.
        """
        rotate_strikes = 0  # consecutive rotation errors across all servers

        while not self._stop_flag:
            try:
                result = self._overpass.query(query)
                rotate_strikes = 0  # reset only on actual success
                return result

            except overpy_module.exception.OverpassTooManyRequests:
                self.log_line.emit(
                    f"  ⏳ Rate-limited by {_OVERPASS_SERVERS[self._server_idx]}"
                    f" — waiting 15s before retry {label}…"
                )
                rotate_strikes = 0
                time.sleep(15)

            except overpy_module.exception.OverpassGatewayTimeout:
                self.log_line.emit(
                    f"  ⚠ Gateway timeout on {_OVERPASS_SERVERS[self._server_idx]}"
                    f" for {label} — rotating server…"
                )
                self._rotate_server(overpy_module)
                rotate_strikes += 1
                if rotate_strikes >= len(_OVERPASS_SERVERS):
                    self.log_line.emit("  ⏳ All servers timed out — waiting 30s…")
                    time.sleep(30)
                    rotate_strikes = 0

            except Exception as exc:
                msg = str(exc).lower()
                # Rate-limit / server overloaded — wait and retry same server
                if any(w in msg for w in ("too many", "rate", "429", "busy", "load", "runtime")):
                    self.log_line.emit(
                        f"  ⏳ {_OVERPASS_SERVERS[self._server_idx]} overloaded for {label}: {exc}"
                        f" — waiting 15s…"
                    )
                    rotate_strikes = 0
                    time.sleep(15)
                # Banned / HTML error page / connection error — rotate server and retry
                elif any(w in msg for w in (
                    "403", "forbidden", "html", "content type", "status",
                    "getaddrinfo", "urlopen", "connection", "errno",
                )):
                    self.log_line.emit(
                        f"  ⚠ {_OVERPASS_SERVERS[self._server_idx]} unreachable for {label}: {exc}"
                        f" — rotating server…"
                    )
                    self._rotate_server(overpy_module)
                    rotate_strikes += 1
                    if rotate_strikes >= len(_OVERPASS_SERVERS):
                        self.log_line.emit("  ⏳ All servers unreachable — waiting 30s…")
                        time.sleep(30)
                        rotate_strikes = 0
                # Unknown / unrecoverable error — skip this region
                else:
                    self.log_line.emit(f"  ❌ {label}: {exc}")
                    return None

        return None

    # ------------------------------------------------------------------
    # Element parser
    # ------------------------------------------------------------------

    def _parse_element(
        self,
        element,
        search_country: str,
        district: Optional[str] = None,
    ) -> Optional[dict]:
        """Parse one OSM node/way into a company dict.

        Args:
            element: overpy Node or Way object.
            search_country: ISO-2 country used for the Overpass query (fallback).
            district: Admin region name to tag the company with (country mode only).

        Returns:
            Company dict, or None if name is missing.
        """
        tags = element.tags

        name = tags.get("name")
        if not name:
            return None

        # Backup name filter: skip legal/gov entities when they are not wanted
        if not self._gov_wanted and _is_legal_or_gov(name, tags.get("office", "")):
            return None

        # Address
        street = tags.get("addr:street", "")
        housenumber = tags.get("addr:housenumber", "")
        if street and housenumber:
            address: Optional[str] = f"{street} {housenumber}".strip()
        else:
            address = street or None

        plz = tags.get("addr:postcode") or None
        city = tags.get("addr:city") or None

        # Country: OSM tag first, then fallback to search parameter
        raw_country = tags.get("addr:country") or ""
        country = raw_country.strip().upper()[:2] if raw_country.strip() else search_country

        # Contact
        phone = _clean_phone(tags.get("phone") or tags.get("contact:phone") or "")
        website = _normalize_url(tags.get("website") or tags.get("contact:website") or "")
        email = tags.get("email") or tags.get("contact:email") or None

        # Industry label from OSM tags
        shop = tags.get("shop")
        office = tags.get("office")
        craft = tags.get("craft")
        amenity = tags.get("amenity")
        tourism = tags.get("tourism")
        leisure = tags.get("leisure")
        man_made = tags.get("man_made")

        if shop:
            industry: Optional[str] = f"Einzelhandel: {shop}"
        elif office:
            industry = f"Büro: {office}"
        elif craft:
            industry = f"Handwerk: {craft}"
        elif amenity:
            industry = f"Dienstleistung: {amenity}"
        elif tourism:
            industry = f"Tourismus: {tourism}"
        elif leisure:
            industry = f"Sport: {leisure}"
        elif man_made:
            industry = f"Industrie: {man_made}"
        else:
            industry = None

        return {
            "osm_id":   element.id,
            "name":     name,
            "address":  address,
            "plz":      plz,
            "city":     city,
            "phone":    phone,
            "website":  website,
            "email":    email,
            "industry": industry,
            "country":  country or None,
            "district": district,
            "source":   "osm",
        }
