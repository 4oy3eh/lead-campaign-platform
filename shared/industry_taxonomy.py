"""Canonical AI industry taxonomy — single source of truth (v2, two-level).

Everything category-related is DERIVED from :data:`CATEGORY_SPECS` below:

  * ``CANONICAL_CATEGORIES``        — the closed enum (what the model may emit)
  * ``homepage_response_schema()``  — Gemini constrained-decoding schema
  * ``industry_response_schema()``  — schema for the legacy classify-only mode
  * ``build_classification_guide()``— the category list injected into prompts
    via the ``{industry_categories}`` placeholder (``inject_categories()``)
  * ``ALIASES`` / keyword fallbacks — normalisation of stray labels

Adding/renaming/merging a category therefore means editing ONE spec entry;
prompts, schema, and normalisation follow automatically. The profile AI
matrix filters campaigns by EXACT match on ``companies.industry_ai_category``,
so the set of category values must stay closed.

Two-level model: the category is the closed enum; fine granularity (shop
types, cuisine, single crafts, …) belongs in ``industry_ai_subcategory``
(free text, LIKE-filterable) — never as a new category unless it is a
distinct campaign target group.

v1 → v2 migration: categories that were SPLIT in v2 (``LEGACY_PASSTHROUGH``)
remain recognised — :func:`normalize_category` returns them unchanged so
existing DB rows keep their value until the planned batch re-classification —
but they are NOT offered to the model and ``is_canonical()`` is False.

Unknown / unmappable labels normalise to ``""`` so the company re-enters the
enrichment selection (missing industry) and gets re-classified under the
enum-constrained prompt after the recheck cooldown.
"""
from __future__ import annotations

from dataclasses import dataclass

TAXONOMY_VERSION = 2

# Sentinel the prompt uses when the industry cannot be determined.
# Normalises to "" — never stored in the DB.
UNKNOWN_LABEL = "Unbekannt"

# Placeholder in prompt templates replaced by build_classification_guide().
CATEGORIES_PLACEHOLDER = "{industry_categories}"


@dataclass(frozen=True)
class CategorySpec:
    """One canonical industry category.

    Attributes:
        name: Canonical category value (exactly as stored in the DB and
            offered to the model in the enum).
        examples: German subcategory examples shown in the prompt guide
            ("Name → examples" line). Keep them concrete — they teach the
            model both the category boundary and good subcategory style.
        aliases: Exact stray labels (casefolded) observed in the DB or model
            output that map to this category.
        keywords: Conservative substring fallbacks for label families the
            model kept reinventing. First spec (in CATEGORY_SPECS order) with
            a matching keyword wins — order entries accordingly. Ambiguous
            families get NO keywords and normalise to "" for honest
            re-classification.
    """

    name: str
    examples: str
    aliases: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()


# Order matters twice: it is the display order in the prompt guide, and the
# keyword-fallback priority (first match wins — e.g. "kunststoff" must be
# tested before "kunst", "sportverein" before "verein").
CATEGORY_SPECS: tuple[CategorySpec, ...] = (
    # --- Gesundheit (v1 "Gesundheitswesen" split into 9) --------------------
    CategorySpec(
        "Ärzte & Medizinische Praxen",
        "Arztpraxis, Facharztpraxis, Hausarzt, MVZ",
    ),
    CategorySpec(
        "Zahnärzte",
        "Zahnarztpraxis, Kieferorthopädie, Dentallabor",
        keywords=("zahnarzt", "zahnärzt", "kieferorthopäd"),
    ),
    CategorySpec(
        "Apotheken",
        "Apotheke, Versandapotheke",
        keywords=("apothek",),
    ),
    CategorySpec(
        "Kliniken & Krankenhäuser",
        "Krankenhaus, Klinik, Reha-Zentrum",
        keywords=("krankenhaus", "klinik"),
    ),
    CategorySpec(
        "Pflege",
        "Pflegedienst, Pflegeheim, Seniorenbetreuung, Tagespflege",
        keywords=("pflegedienst", "pflegeheim", "altenpflege", "seniorenpflege"),
    ),
    CategorySpec(
        "Therapie & Heilpraktik",
        "Physiotherapie, Ergotherapie, Logopädie, Heilpraktiker, "
        "Hebammenpraxis, Psychotherapie",
        keywords=("physiotherap", "ergotherap", "logopäd", "heilprakt"),
    ),
    CategorySpec(
        "Optik & Hörakustik",
        "Optiker, Hörgeräteakustiker",
        keywords=("optiker", "hörakust", "hörgerät"),
    ),
    CategorySpec(
        "Pharma & Medizintechnik",
        "Pharmaunternehmen, Medizintechnik, Sanitätshaus, Biotechnologie",
        keywords=("pharma", "medizintechnik", "biotech", "sanitätshaus"),
    ),
    CategorySpec(
        "Tiermedizin",
        "Tierarztpraxis, Tierklinik",
        keywords=("tierarzt", "tierärzt", "tiermedizin", "veterinär"),
    ),
    # --- Recht, Steuern, Beratung, Personal ---------------------------------
    CategorySpec(
        "Rechtsberatung",
        "Rechtsanwalt, Notar, Kanzlei, Patentanwalt",
        keywords=("rechtsanwalt", "kanzlei", "notar"),
    ),
    CategorySpec(
        "Steuerberatung",
        "Steuerberater, Wirtschaftsprüfer, Buchführung, Lohnabrechnung",
        keywords=("steuerberat", "wirtschaftsprüf"),
    ),
    CategorySpec(
        "Unternehmensberatung",
        "Managementberatung, Strategieberatung, Organisationsentwicklung, "
        "Prozessoptimierung",
    ),
    CategorySpec(
        "Coaching & Beratung",
        "Life-Coaching, Business-Coaching, Mentaltraining, "
        "Persönlichkeitsentwicklung, Mediation, Supervision",
    ),
    CategorySpec(
        "Personal & Recruiting",
        "Personalberatung, Personalvermittlung, Zeitarbeit, Recruiting-Agentur",
        keywords=("personalberat", "personalvermitt", "zeitarbeit", "recruiting"),
    ),
    # --- Finanzen (v1 "Finanzdienstleistungen" split into 3) ----------------
    CategorySpec(
        "Banken & Fintech",
        "Bank, Sparkasse, Fintech, Zahlungsdienstleister",
        keywords=("fintech", "sparkasse"),
    ),
    CategorySpec(
        "Versicherungen",
        "Versicherung, Versicherungsmakler, Krankenkasse",
        keywords=("versicherung", "krankenkasse"),
    ),
    CategorySpec(
        "Finanz- & Vermögensberatung",
        "Finanzberatung, Vermögensverwaltung, Asset Management, Finanzmakler, "
        "Kreditvermittlung, Edelmetallhandel",
        keywords=("vermögensverwalt", "finanzberat", "finanzmakler", "edelmetall"),
    ),
    # --- Marketing, Medien, Vertrieb ----------------------------------------
    CategorySpec(
        "Marketing & Werbung",
        "Werbeagentur, Online-Marketing, SEO, Social Media, PR-Agentur, "
        "Grafikdesign, Influencer-Marketing, Affiliate-Marketing",
        keywords=("marketing", "werbeagentur", "werbung"),
    ),
    CategorySpec(
        "Medien & Verlag",
        "Zeitung, Verlag, Redaktion, Journalismus, Filmproduktion, "
        "Fotografie, Fotostudio, Tonstudio, Musikverlag",
        keywords=("verlag", "presse", "journalis"),
    ),
    CategorySpec(
        "Druck & Verpackung",
        "Druckerei, Copyshop, Verpackungsherstellung",
        keywords=("druckerei", "verpackung"),
    ),
    CategorySpec(
        "Vertrieb & Handelsvertretung",
        "Direktvertrieb, Handelsvertretung, Callcenter, Network-Marketing, "
        "Franchise-Systeme",
        keywords=("callcenter", "direktvertrieb", "handelsvertret"),
    ),
    # --- IT & Kommunikation (v1 "IT-Dienstleistungen" narrowed + 2 new) -----
    CategorySpec(
        "IT-Dienstleistungen",
        "IT-Beratung, Systemhaus, Managed Services, Cloud-Services, "
        "IT-Sicherheit, Cybersecurity, Webentwicklung",
        keywords=("systemhaus", "it-dienstleist", "cybersecurity"),
    ),
    CategorySpec(
        "Software & KI",
        "Softwareentwicklung, SaaS, KI-Lösungen, App-Entwicklung",
        keywords=("software", "künstliche intelligenz"),
    ),
    CategorySpec(
        "Telekommunikation",
        "Telekommunikationsanbieter, Internetprovider, Mobilfunk",
        keywords=("telekommunikation", "mobilfunk"),
    ),
    # --- Bau & Handwerk (v1 "Handwerk" split; "Handwerk" stays as catch-all)
    CategorySpec(
        "Baugewerbe",
        "Hochbau, Tiefbau, Straßenbau, Bauunternehmen, Gerüstbau, Abbruch",
        keywords=("hochbau", "tiefbau", "bauunternehm"),
    ),
    CategorySpec(
        "Architektur & Ingenieurwesen",
        "Architekturbüro, Ingenieurbüro, Planungsbüro, Statik, Vermessung",
        keywords=("architektur", "ingenieur"),
    ),
    CategorySpec(
        "Sanitär, Heizung & Klima",
        "Sanitärinstallation, Heizungsbau, Klimatechnik, Lüftungstechnik",
        keywords=("sanitär", "heizung", "klimatechnik"),
    ),
    CategorySpec(
        "Elektrohandwerk",
        "Elektroinstallation, Elektrotechnik (Handwerk), "
        "Photovoltaik-Installation",
        keywords=("elektroinstall",),
    ),
    CategorySpec(
        "Dach & Fassade",
        "Dachdeckerei, Zimmerei, Fassadenbau, Glaserei",
        keywords=("dachdeck", "zimmerei", "glaserei"),
    ),
    CategorySpec(
        "Maler & Ausbau",
        "Malerbetrieb, Lackiererei, Trockenbau, Bodenleger, Stuckateur",
        keywords=("malerbetrieb", "trockenbau", "stuckateur"),
    ),
    CategorySpec(
        "Garten- & Landschaftsbau",
        "GaLaBau, Gartenpflege, Baumpflege, Landschaftsgärtnerei",
        keywords=("landschaftsbau", "galabau", "gartenpflege", "baumpflege"),
    ),
    CategorySpec(
        "Handwerk",
        "Tischlerei, Schreinerei, Schlosserei, Metallbau, Schuhmacherei, "
        "Schneiderei, Polsterei — nur Gewerke OHNE eigene Kategorie",
        keywords=("tischlerei", "schreinerei", "schlosserei"),
    ),
    # --- Industrie & Produktion ---------------------------------------------
    CategorySpec(
        "Maschinenbau & Industrie",
        "Anlagenbau, Werkzeugbau, Sondermaschinenbau, Automatisierungstechnik, "
        "Metallverarbeitung, Industrieproduktion",
        aliases=("industrie", "gewerbe & industrie"),
        keywords=("maschinenbau", "anlagenbau"),
    ),
    CategorySpec(
        "Chemie & Kunststoff",
        "Chemieproduktion, Kunststoffverarbeitung, Lacke & Farben",
        keywords=("chemie", "chemisch", "kunststoff"),
    ),
    CategorySpec(
        "Textil & Bekleidung",
        "Textilproduktion, Bekleidungshersteller, Textilveredelung "
        "(Produktion — Textileinzelhandel gehört zu Einzelhandel)",
    ),
    CategorySpec(
        "Automotive & Fahrzeugindustrie",
        "Automobilhersteller, Automobilzulieferer, Fahrzeugbau, "
        "Luft- & Raumfahrt",
        keywords=("automotive", "fahrzeugbau", "luftfahrt"),
    ),
    CategorySpec(
        "Lebensmittel & Getränke",
        "Lebensmittelproduktion, Getränkehersteller, Brauerei, Molkerei "
        "(Produktion — Bäckerei/Metzgerei gehören zu Gastronomie)",
        keywords=("brauerei", "molkerei", "lebensmittelproduktion"),
    ),
    # --- Kfz, Energie, Umwelt, Agrar ----------------------------------------
    CategorySpec(
        "Kfz-Handel & -Service",
        "Autohaus, Kfz-Werkstatt, Reifendienst, Kfz-Teilehandel, "
        "Autoaufbereitung, Waschstraße, Autovermietung, Tankstelle, Parkhaus",
        keywords=("autohaus", "kfz-werkstatt", "autowerkstatt", "reifendienst"),
    ),
    CategorySpec(
        "Energieversorgung",
        "Stadtwerke, Solarunternehmen, Windenergie, Elektromobilität, "
        "Energiehandel",
        keywords=("energieversorg", "stadtwerke", "windenergie"),
    ),
    CategorySpec(
        "Entsorgung & Wasser",
        "Entsorgung, Recycling, Abfallwirtschaft, Wasserversorgung, Abwasser",
        keywords=("entsorgung", "recycling", "abfall"),
    ),
    CategorySpec(
        "Landwirtschaft",
        "Bauernhof, Gärtnerei, Weinbau, Forstwirtschaft, Imkerei, Agrarhandel",
        keywords=("landwirtschaft", "forstwirtschaft", "agrar"),
    ),
    # --- Handel & Logistik ----------------------------------------------------
    CategorySpec(
        "Einzelhandel",
        "Geschäft, Laden, Online-Shop, Supermarkt, Floristik, Mode, Schuhe, "
        "Schmuck, Buchhandlung, Spielwaren, Baumarkt, Möbelhaus, "
        "Elektronikmarkt, Drogerie, Kiosk, Tierhandlung, Musikgeschäft",
        aliases=("handel",),
    ),
    CategorySpec(
        "Großhandel & Distribution",
        "Großhandel, Distribution, Import/Export, Baustoffhandel, "
        "Lagerhaltung, Büroeinrichtung",
        keywords=("großhandel", "grosshandel"),
    ),
    CategorySpec(
        "Logistik & Transport",
        "Spedition, Kurierdienst, Paketdienst, Umzugsunternehmen, "
        "Lagerlogistik, Taxi, Personenbeförderung",
        aliases=("verkehr & transport", "verkehr & mobilität"),
        keywords=("spedition", "logistik", "verkehr"),
    ),
    # --- Gastronomie, Tourismus, Event ---------------------------------------
    CategorySpec(
        "Gastronomie",
        "Restaurant, Café, Bar, Bistro, Imbiss, Catering, Bäckerei, "
        "Konditorei, Metzgerei, Weinstube, Diskothek, Lieferservice",
        keywords=("restaurant", "gastronomie"),
    ),
    CategorySpec(
        "Hotellerie & Tourismus",
        "Hotel, Pension, Ferienwohnung, Hostel, Jugendherberge, Campingplatz, "
        "Reisebüro, Reiseveranstalter, Raststätte",
        keywords=("tourismus", "touristik", "hotel"),
    ),
    CategorySpec(
        "Veranstaltungen & Event",
        "Eventplanung, Eventtechnik, Messebau, Veranstaltungshalle, "
        "Hochzeitslocation, Tagungszentrum, DJ",
        keywords=("event", "messebau"),
    ),
    # --- Immobilien & Gebäudedienste ------------------------------------------
    CategorySpec(
        "Immobilien",
        "Immobilienmakler, Hausverwaltung, Projektentwicklung, "
        "Wohnungsbaugesellschaft",
        keywords=("immobilien",),
    ),
    CategorySpec(
        "Facility Management & Reinigung",
        "Facility Management, Gebäudereinigung, Reinigungsservice, Wäscherei, "
        "Hausmeisterservice",
        # No bare "reinigung": it is a substring of "Vereinigung" and would
        # steal labels like "Sportvereinigung" from later categories.
        keywords=("gebäudereinigung", "facility", "reinigungsservice",
                  "reinigungsdienst"),
    ),
    # --- Bildung, Wissenschaft, Kultur, Sport ---------------------------------
    CategorySpec(
        "Bildung",
        "Schule, Hochschule, Kita, Kindergarten, Nachhilfe, Sprachschule, "
        "Musikschule, Fahrschule, Volkshochschule, berufliche Weiterbildung",
        keywords=("bildung", "weiterbildung"),
    ),
    CategorySpec(
        "Wissenschaft & Forschung",
        "Forschungsinstitut, Labor, wissenschaftliche Einrichtung",
        keywords=("wissenschaft", "forschung"),
    ),
    CategorySpec(
        "Kultur & Kunst",
        "Museum, Theater, Kino, Galerie, Künstler, Orchester, Bibliothek, "
        "Kulturzentrum",
        keywords=("kultur", "kunst", "museum", "galerie"),
    ),
    CategorySpec(
        "Sport & Fitness",
        "Fitnessstudio, Sportverein, Fußballverein, Tennisclub, Golfplatz, "
        "Reitstall, Schwimmbad, Tanzschule, Yoga-Studio, Kampfsportschule",
        keywords=("fitness", "sportverein"),
    ),
    # --- Sonstiges -------------------------------------------------------------
    CategorySpec(
        "Beauty & Körperpflege",
        "Friseur, Barbershop, Kosmetikstudio, Nagelstudio, Tattoo-Studio, "
        "Sonnenstudio",
        keywords=("friseur", "kosmetik", "barbershop"),
    ),
    CategorySpec(
        "Bestattung",
        "Bestattungsinstitut, Trauerredner",
        keywords=("bestattung",),
    ),
    CategorySpec(
        "Dienstleistungen",
        "Hundesalon, sonstige persönliche & gewerbliche Dienstleistungen "
        "OHNE eigene Kategorie",
    ),
    CategorySpec(
        "Vereine & Verbände",
        "Verein, Verband, Berufsverband, Kammer, Interessenvertretung",
        aliases=("verein",),
        keywords=("verband", "verbände", "verein"),
    ),
    CategorySpec(
        "Soziale Einrichtungen",
        "Stiftung, NGO, Sozialarbeit, Jugendhilfe, Umweltorganisation",
        aliases=(
            "organisationen",
            "organisationen & vereine",
            "umweltschutz",
            "umweltorganisation",
            "umweltschutzorganisation",
        ),
        keywords=("umwelt", "naturschutz", "sozial"),
    ),
    CategorySpec(
        "Kirche & Religion",
        "Kirchengemeinde, Seelsorge, religiöse Gemeinschaft",
        keywords=("kirche",),
    ),
    CategorySpec(
        "Öffentlicher Sektor",
        "Behörde, Stadtverwaltung, Polizei, Feuerwehr, Politik, Partei, "
        "Gewerkschaft, Zulassungsstelle",
        aliases=("politik", "gewerkschaft", "interessenvertretung"),
        keywords=("politik", "behörde", "stadtverwaltung", "regierung",
                  "gewerkschaft"),
    ),
)

CANONICAL_CATEGORIES: tuple[str, ...] = tuple(s.name for s in CATEGORY_SPECS)

# v1 categories that were SPLIT in v2. Recognised (identity passthrough in
# normalize_category — existing DB rows keep their value until the batch
# re-classification run) but NOT canonical and NOT offered to the model.
LEGACY_PASSTHROUGH: tuple[str, ...] = (
    "Gesundheitswesen",
    "Finanzdienstleistungen",
)

_CANONICAL_BY_KEY = {c.casefold(): c for c in CANONICAL_CATEGORIES}
_LEGACY_BY_KEY = {c.casefold(): c for c in LEGACY_PASSTHROUGH}

# Exact stray labels (casefolded) → canonical category, derived from specs.
ALIASES: dict[str, str] = {
    alias: spec.name for spec in CATEGORY_SPECS for alias in spec.aliases
}

# Keyword fallback in CATEGORY_SPECS order — first hit wins (see CategorySpec
# docstring). Ambiguous families have no keywords and normalise to "".
_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    (spec.keywords, spec.name) for spec in CATEGORY_SPECS if spec.keywords
)


def normalize_category(raw: str | None) -> str:
    """Map a raw model/DB category label to its canonical form.

    Args:
        raw: Label as returned by Gemini or stored in the DB. May be None.

    Returns:
        The canonical category, a legacy-passthrough v1 category (kept until
        re-classification), or ``""`` when the label is empty, the unknown
        sentinel, or cannot be mapped confidently.
    """
    if not raw:
        return ""
    key = " ".join(raw.split()).casefold()
    if not key or key == UNKNOWN_LABEL.casefold():
        return ""
    canonical = _CANONICAL_BY_KEY.get(key)
    if canonical:
        return canonical
    legacy = _LEGACY_BY_KEY.get(key)
    if legacy:
        return legacy
    alias = ALIASES.get(key)
    if alias:
        return alias
    for keywords, target in _KEYWORD_RULES:
        if any(kw in key for kw in keywords):
            return target
    return ""


def is_canonical(raw: str | None) -> bool:
    """Return True when *raw* is exactly one of the v2 canonical categories."""
    return bool(raw) and " ".join(raw.split()).casefold() in _CANONICAL_BY_KEY


def build_classification_guide() -> str:
    """Render the category list block for prompt templates.

    One line per category: ``Name → subcategory examples`` — the format the
    homepage analyzer guide has always used. Generated from
    :data:`CATEGORY_SPECS` so prompts can never drift out of sync with the
    enum.

    Returns:
        Multi-line guide text (no leading/trailing blank lines).
    """
    return "\n".join(f"{spec.name} → {spec.examples}" for spec in CATEGORY_SPECS)


def inject_categories(template: str) -> str:
    """Replace the ``{industry_categories}`` placeholder in a prompt template.

    Templates without the placeholder are returned unchanged, so this is safe
    to apply to every loaded prompt.

    Args:
        template: Raw prompt template text.

    Returns:
        Template with the generated category guide injected.
    """
    if CATEGORIES_PLACEHOLDER not in template:
        return template
    return template.replace(CATEGORIES_PLACEHOLDER, build_classification_guide())


def homepage_response_schema() -> dict:
    """Gemini ``response_schema`` for the homepage analyzer call.

    Constrains ``industry_category`` to the canonical enum (plus the unknown
    sentinel) via constrained decoding — the model physically cannot emit a
    label outside the taxonomy. Uses the OpenAPI-subset dict accepted by both
    the google-genai SDK and the Batch API JSONL ``generation_config``.

    Returns:
        Schema dict for ``config={"response_schema": ...}``.
    """
    return {
        "type": "OBJECT",
        "properties": {
            "impressum_url": {"type": "STRING", "nullable": True},
            "contact_form_url": {"type": "STRING", "nullable": True},
            "industry_category": {
                "type": "STRING",
                "enum": [*CANONICAL_CATEGORIES, UNKNOWN_LABEL],
            },
            "industry_subcategory": {"type": "STRING"},
        },
        "required": [
            "impressum_url",
            "contact_form_url",
            "industry_category",
            "industry_subcategory",
        ],
    }


def industry_response_schema() -> dict:
    """Gemini ``response_schema`` for the classify-only mode (no URLs).

    Same enum constraint as :func:`homepage_response_schema`, for the legacy
    Industry Enrichment task (``prompts/industry_classification.txt``).

    Returns:
        Schema dict for ``config={"response_schema": ...}``.
    """
    return {
        "type": "OBJECT",
        "properties": {
            "category": {
                "type": "STRING",
                "enum": [*CANONICAL_CATEGORIES, UNKNOWN_LABEL],
            },
            "subcategory": {"type": "STRING"},
        },
        "required": ["category", "subcategory"],
    }
