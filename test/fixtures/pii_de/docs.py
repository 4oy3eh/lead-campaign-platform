"""Synthetic German website texts for the privacy filter (shared/llm/pii.py).

Every firm, person, address, email address and phone number here is
invented. Markup in the text:

- ``[[P:..]]`` a person's name: must be removed.
- ``[[E:..]]`` an email address (also obfuscated ``(at)`` forms): must be removed.
- ``[[T:..]]`` a phone or fax number: must be removed.
- ``[[I:..]]`` an IBAN: must be removed.
- ``[[K:..]]`` text that must stay: firm, street, city, product. A firm
  name built from a person's name is a ``K`` span when it is the firm's own
  name, and so is that person's name.

Each :class:`Doc` carries the firm's own name as the database holds it; the
letter text passes it as ``keep``. :data:`DOCS` holds 29 hand-written texts
and :func:`generated_docs` builds the rest from templates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MARK = re.compile(r"\[\[([PETIK]):(.+?)\]\]", re.S)


@dataclass(frozen=True)
class Span:
    """One marked span of a parsed text.

    Attributes:
        kind: ``P``, ``E``, ``T``, ``I`` or ``K`` (see the module docstring).
        start: Offset of its first character in the plain text.
        end: Offset after its last character.
        value: Its text.
    """

    kind: str
    start: int
    end: int
    value: str


@dataclass(frozen=True)
class Doc:
    """One marked-up text and the firm it belongs to.

    Attributes:
        firm: The firm's own name, as the database holds it.
        text: The text with its markup.
    """

    firm: str
    text: str

    def parse(self) -> tuple[str, list[Span]]:
        """The plain text and its marked spans."""
        parts: list[str] = []
        spans: list[Span] = []
        pos = last = 0
        for match in MARK.finditer(self.text):
            parts.append(self.text[last:match.start()])
            pos += match.start() - last
            value = match.group(2)
            spans.append(Span(match.group(1), pos, pos + len(value), value))
            parts.append(value)
            pos += len(value)
            last = match.end()
        parts.append(self.text[last:])
        return "".join(parts), spans


DOCS = [
    # --- Impressum blocks ---------------------------------------------------
    Doc("Holzbau Brennecke Ostwald GmbH", """Impressum. Angaben gemäß § 5 TMG: [[K:Holzbau Brennecke Ostwald GmbH]], [[K:Am Mühlengraben 14]], 37081 [[K:Göttingen]].
Vertreten durch den Geschäftsführer [[P:Jürgen Kleinschmidt]]. Telefon: [[T:+49 551 7834210]], Telefax: [[T:+49 551 7834219]].
E-Mail: [[E:info@holzbau-brennecke-ostwald.example]]. Registergericht: Amtsgericht Göttingen, HRB 204517. USt-IdNr.: DE287451903."""),
    Doc("Malerbetrieb Hans Kessler e.K.", """Impressum
[[K:Malerbetrieb Hans Kessler e.K.]]
Inhaber: [[K:Hans Kessler]]
[[K:Konrad-Adenauer-Straße 7]]
76131 [[K:Karlsruhe]]
Tel. [[T:0721 / 93 41 22]]
Mobil [[T:0172 4419087]]
Mail: [[E:h.kessler@malerbetrieb-kessler-ka.example]]"""),
    Doc("Steuerkanzlei Lindqvist & Partner mbB", """Anbieterkennzeichnung: [[K:Steuerkanzlei Lindqvist & Partner mbB]], [[K:Goethestraße 41]], 04109 [[K:Leipzig]].
Partner: [[P:Dr. Ingrid Lindqvist]], [[P:Matthias Ebersbach]], [[P:Aylin Yıldız]] (Steuerberater).
Zuständige Kammer: Steuerberaterkammer Sachsen. Fon [[T:(0341) 22 81 40-0]], [[E:kanzlei@lindqvist-partner-stb.example]]."""),
    Doc("Ferienwohnung Seeblick Ahrenshoop", """IMPRESSUM – [[K:Ferienwohnung Seeblick Ahrenshoop]]. Vermieterin: [[P:Marlene Voß]], [[K:Dorfstraße 3a]], 18347 [[K:Ahrenshoop]].
Kontakt: [[T:038220 66 512]] oder [[E:marlene.voss@seeblick-ahrenshoop-fewo.example]]."""),
    Doc("Albers Medientechnik GmbH", """Verantwortlich für den Inhalt nach § 18 Abs. 2 MStV: [[P:Katharina Albers-Rieger]], Anschrift wie oben.
[[K:Albers Medientechnik GmbH]], Geschäftsführung: [[P:Peter Albers]], [[P:Katharina Albers-Rieger]].
Telefon [[T:0049 (0)89 54 12 33 70]] · E-Mail [[E:service@albers-medientechnik-muc.example]]"""),
    Doc("Elektro Wenzel Haustechnik GmbH & Co. KG", """Impressum: [[K:Elektro Wenzel Haustechnik GmbH & Co. KG]], [[K:Industriestraße 22]], 33602 [[K:Bielefeld]].
Persönlich haftende Gesellschafterin: [[K:Wenzel Verwaltungs GmbH]], diese vertreten durch [[P:Torsten Wenzel]] und [[P:Sabine Wenzel-Hoppe]].
T [[T:+49 (0) 521 / 98 76 54-0]] F [[T:+49 (0) 521 / 98 76 54-99]] [[E:kontakt@elektro-wenzel-bi.example]]"""),
    Doc("Zahnarztpraxis Dr. Felix Oberhauser", """Praxis [[K:Dr. med. dent. Felix Oberhauser]], Zahnarzt. [[K:Marktplatz 5]], 6020 [[K:Innsbruck]], Österreich.
Tel.: [[T:+43 512 58 44 10]]. Zuständige Kammer: Österreichische Zahnärztekammer. [[E:praxis@zahnarzt-oberhauser-ibk.example]]"""),
    Doc("Weingut Rebenhof Strohmeier GbR", """Impressum [[K:Weingut Rebenhof Strohmeier]]: [[P:Klaus Strohmeier]] und [[P:Monika Strohmeier]] GbR, [[K:Weinbergweg 9]], 55278 [[K:Selzen]].
Telefon [[T:06737 81 22 3]], E-Mail: [[E:weingut@rebenhof-strohmeier-selzen.example]]
Bankverbindung: IBAN [[I:DE72 5502 0500 0001 2345 67]]"""),
    Doc("Zimmerei Ostwald & Söhne GmbH", """Impressum. [[K:Zimmerei Ostwald & Söhne GmbH]]. Geschäftsführer: [[P:Bernd Ostwald]], [[P:Lukas Ostwald]].
Sitz: [[K:Friedrich-Ebert-Allee 120]], 53113 [[K:Bonn]]. Kontakt: [[E:info@zimmerei-ostwald-soehne.example]], [[T:0228 / 4 29 81-0]]."""),
    Doc("Tuncay Automobile", """Angaben gemäß § 5 DDG. [[K:Kfz-Meisterbetrieb Tuncay Automobile]] – Inhaber [[P:Mehmet Tuncay]]. [[K:Schillerstraße 88]], 45127 [[K:Essen]].
Telefon: [[T:0201 8 47 39 20]]. WhatsApp: [[T:0157 31 48 22 90]]. E-Mail: [[E:werkstatt@tuncay-automobile-essen.example]]"""),
    Doc("Gartenbau Grünwerk Huber GmbH", """IMPRESSUM  [[K:Gartenbau Grünwerk Huber GmbH]]  [[K:Lindenallee 2]]  83022 [[K:Rosenheim]]  GESCHÄFTSFÜHRER: [[P:THOMAS BERGER]]
TEL [[T:08031 23 45 67]]  MAIL [[E:hallo@gruenwerk-huber-ro.example]]"""),
    Doc("Schreinerei Holzwerk Brandt", """Impressum: [[K:Schreinerei Holzwerk Brandt]], [[P:Andreas Brandt]], Schreinermeister, [[K:Bahnhofstraße 17]], 79098 [[K:Freiburg]].
E-Mail: [[E:andreas.brandt@holzwerk-brandt-fr.example]]. Telefon: [[T:+49 761 2 34 56 78]]."""),
    Doc("Treuhand Bergmann AG", """Kontakt Schweiz: [[K:Treuhand Bergmann AG]], [[K:Bahnhofplatz 4]], 8001 [[K:Zürich]]. Verwaltungsrat: [[P:Urs Bergmann]] (Präsident), [[P:Regula Imhof]].
Tel. [[T:+41 44 211 33 90]] · [[E:office@treuhand-bergmann-zh.example]]"""),
    # --- team pages ---------------------------------------------------------
    Doc("Autohaus Hoffmeister GmbH", """Unser Team. [[P:Sandra Vogt]] – Buchhaltung und Lohn. [[P:Mehmet Öztürk]] – Kfz-Meister, seit 2009 bei uns. [[P:Jana Krüger]] – Auszubildende im zweiten Lehrjahr.
[[P:Christian Hoffmeister]] leitet die Werkstatt in [[K:Bad Oeynhausen]]. Direktdurchwahl: [[T:05731 25 60-14]]."""),
    Doc("Nordtec Antriebe GmbH", """Ihre Ansprechpartner: Vertrieb Nord – [[P:Frau Lea Brinkmann]], [[E:l.brinkmann@nordtec-antriebe-muster.example]], Tel. [[T:040 / 32 90 18-22]].
Vertrieb Süd – [[P:Herr Dominik Seidl]], [[E:d.seidl@nordtec-antriebe-muster.example]], Tel. [[T:089 / 21 03 77-41]].
Technischer Support: [[E:support@nordtec-antriebe-muster.example]]."""),
    Doc("Hagedorn Metallbau", """Wir über uns: Gegründet 1987 von [[P:Werner Hagedorn]], wird [[K:Hagedorn Metallbau]] heute in zweiter Generation von seiner Tochter [[P:Svenja Hagedorn]] geführt.
Unsere 24 Mitarbeiter fertigen Treppen, Geländer und Stahlkonstruktionen für Kunden in [[K:Ostwestfalen]]."""),
    Doc("Hausarztpraxis Fischbach", """Das Praxisteam: [[P:Dr. Anna-Lena Fischbach]] (Fachärztin für Allgemeinmedizin), [[P:Birgit Sommer]] (MFA), [[P:Olga Petrenko]] (MFA, Praxismanagement).
Terminvereinbarung unter [[T:0911 / 44 55 60]]."""),
    Doc("Baumgartner Kunststofftechnik GmbH", """Geschäftsleitung: [[P:Friedrich Baumgartner]]. Prokura: [[P:Ute Lorenz]]. Qualitätsmanagement: [[P:Ingo Behrendt]], Mail [[E:qm@baumgartner-kunststofftechnik.example]]."""),
    # --- contact pages ------------------------------------------------------
    Doc("Küchenwelt RheinMain GmbH", """Kontakt. So erreichen Sie uns: Montag bis Freitag 8–17 Uhr unter [[T:0800 123 45 67]] (kostenfrei) oder per E-Mail an [[E:anfrage@kuechenwelt-rheinmain.example]].
Ihr persönlicher Berater: [[P:Herr Kowalski]]. Besuchen Sie unsere Ausstellung in der [[K:Hanauer Landstraße 300]], 60314 [[K:Frankfurt am Main]]."""),
    Doc("Versandhaus Gründler", """Schreiben Sie uns! Für Rückfragen zu Ihrer Bestellung wenden Sie sich an [[P:Frau Petra Gründler]] ([[E:p.gruendler@versandhaus-gruendler.example]]).
Hotline: [[T:+49 (0)30 120 45 67 0]]. Unser Lager befindet sich in der [[K:Rudolf-Diesel-Straße 5]] in [[K:Ludwigsfelde]]."""),
    Doc("Fahrradhof Lünen", """Fragen? Rufen Sie [[P:Dieter]] an: [[T:0151 / 27 44 81 06]] – oder schreiben Sie an [[E:dieter@fahrradhof-luenen.example]]."""),
    # --- company descriptions (what the letter is written from) -------------
    Doc("Brennecke Ostwald Holzbau GmbH", """Die [[K:Brennecke Ostwald Holzbau GmbH]] plant und errichtet seit 1994 Holzrahmenhäuser, Aufstockungen und Carports in [[K:Südniedersachsen]].
Eigene Abbundanlage, zertifiziert nach [[K:RAL-Gütezeichen Holzhausbau]]. Für Architekten bieten wir Werkplanung und Statik aus einer Hand."""),
    Doc("Lichtwerk Sauerland GmbH", """[[K:Lichtwerk Sauerland]] entwickelt LED-Hallenbeleuchtung für Industrie und Logistik. Unser Produkt [[K:Lumora X2]] spart bis zu 70 % Energie.
Referenzen: Logistikzentren in [[K:Dortmund]], [[K:Hamm]] und [[K:Unna]]. Fördermittelberatung über die [[K:KfW]] inklusive."""),
    Doc("Hotel Zum Goldenen Hirsch", """Das [[K:Hotel Zum Goldenen Hirsch]] in [[K:Rothenburg]] bietet 32 Zimmer, ein Restaurant mit fränkischer Küche und einen Tagungsraum für 40 Personen.
Seit 2015 führt [[P:Familie Leitner]] das Haus. Auszeichnung: [[K:Bayerische Gastlichkeit 2025]]."""),
    Doc("Bäckerei Konditorei Anton Hofmeister", """Die [[K:Bäckerei Konditorei Anton Hofmeister]] backt in [[K:Passau]] täglich 40 Brotsorten nach eigenen Rezepten.
Spezialität: [[K:Hofmeisters Dinkel-Kruste]]. Filialen in der [[K:Ludwigstraße]] und am [[K:Domplatz]]."""),
    Doc("Fliesen Krause", """Willkommen bei [[K:Fliesen Krause]]! Seit drei Generationen verlegen wir Fliesen, Naturstein und Großformate in [[K:Kiel]] und Umgebung.
Meister [[P:Jörg Krause]] berät Sie gern persönlich im Showroom an der [[K:Holtenauer Straße 210]]."""),
    Doc("Mertens Logistik GmbH", """[[K:Mertens Logistik]] ist Ihr Partner für Kontraktlogistik am Standort [[K:Duisburg]]. 45.000 m² Lagerfläche, Zollabwicklung und Gefahrgut nach ADR.
Kunden aus Chemie und Handel vertrauen seit 2002 auf uns. Kontakt: [[E:logistik@mertens-duisburg-log.example]]."""),
    Doc("Apotheke am Bismarckplatz", """Sie finden die [[K:Apotheke am Bismarckplatz]] in der [[K:Bismarckstraße 12]] in [[K:Heidelberg]]. Inhaberin: [[P:Apothekerin Dr. Henrike Saalfeld]]. Botendienst täglich."""),
    Doc("Tischlerei Wollmann", """Schreiben Sie an [[E:info(at)tischlerei-wollmann(punkt)example]] oder an [[E:m.wollmann [at] tischlerei-wollmann [dot] example]]. Tel. [[T:0 22 34 / 9 87 65]]."""),
    # --- every common way of writing an email address against harvesters ---
    Doc("Holzbau Beispielhof GmbH", """Ansprechpartner Vertrieb: [[P:Jens Albrecht]], [[E:jens.albrecht(at)holzbau-beispielhof.example]].
Buchhaltung: [[E:buchhaltung [at] holzbau-beispielhof.example]], Personal: [[E:personal (at) holzbau-beispielhof.example]].
Presse: [[E:presse{at}holzbau-beispielhof{punkt}example]], Lager: [[E:lager at holzbau-beispielhof.example]].
Werkstatt: [[E:werkstatt(ät)holzbau-beispielhof[punkt]example]], Ausbildung: [[E:ausbildung [at] holzbau-beispielhof (dot) example]].
Einkauf: [[E:einkauf(AT)holzbau-beispielhof(DOT)example]], Service: [[E:service [ at ] holzbau-beispielhof [ punkt ] example]]."""),
    # --- addresses with umlauts and accents ---------------------------------
    Doc("Müller Bau GmbH", """Ihr Bauleiter [[P:Thomas Berger]]: [[E:thomas.berger@müller-bau.example]], allgemein [[E:info@müller-bau.example]].
Disposition: [[P:Selin Öztürk]], [[E:s.öztürk@müller-bau.example]] oder [[E:ÖZTÜRK@müller-bau.example]].
Bäckerei im Haus: [[E:jürgen.weiß (at) bäckerei-beispiel (punkt) example]]."""),
]

# --- generated texts ----------------------------------------------------------
# Invented names, combined by fixed strides so every text is different and the
# set is the same on every run.
_FIRST = ["Jürgen", "Sabine", "Mehmet", "Katrin", "Tobias", "Ewa", "Henrik", "Ayşe",
          "Florian", "Gabriele", "Dariusz", "Lena", "Volker", "Nadine", "Sven", "Irina",
          "Matthias", "Elif", "Ralf", "Carola", "Jonas", "Bettina", "Kai", "Swetlana", "Uwe"]
_LAST = ["Brückner", "Hollmann", "Yılmaz", "Pietsch", "Kowalczyk", "Rademacher",
         "Engelhardt", "Schäfer-Lindner", "Nowak", "Gutzeit", "Behrens", "Oltmanns", "Demir",
         "Wiegand", "Kirchhoff", "Pfeiffer", "Lübbers", "Grabowski", "Seidenschwarz",
         "Tiedemann", "Ahrens", "Kuhlmann", "Szymański", "Vogelsang", "Reimers"]
_TRADES = [("Dachdeckerei", "Steildächer, Flachdächer und Spenglerarbeiten"),
           ("Sanitär", "Bäder, Heizungen und Wärmepumpen"),
           ("Elektrotechnik", "Elektroinstallation, Photovoltaik und Ladestationen"),
           ("Metallbau", "Treppen, Geländer und Vordächer aus Edelstahl"),
           ("Gebäudereinigung", "Unterhaltsreinigung, Glasreinigung und Hausmeisterdienste"),
           ("Steuerberatung", "Finanzbuchhaltung, Lohnabrechnung und Jahresabschlüsse"),
           ("Autohaus", "Neuwagen, Gebrauchtwagen und Werkstattservice"),
           ("Druckerei", "Offsetdruck, Digitaldruck und Verpackungen"),
           ("Tischlerei", "Einbauschränke, Treppen und Innentüren nach Maß"),
           ("Physiotherapie", "Krankengymnastik, manuelle Therapie und Rehasport")]
_CITIES = [("Kassel", "0561"), ("Würzburg", "0931"), ("Lübeck", "0451"),
           ("Regensburg", "0941"), ("Osnabrück", "0541"), ("Freiburg", "0761"),
           ("Erfurt", "0361"), ("Rostock", "0381"), ("Mainz", "06131"), ("Augsburg", "0821"),
           ("Bremen", "0421"), ("Dresden", "0351"), ("Münster", "0251"), ("Ulm", "0731"),
           ("Trier", "0651")]
_STREETS = ["Lindenstraße", "Am Bahnhof", "Gewerbering", "Hauptstraße", "Mühlenweg",
            "Kirchplatz", "Industriestraße", "Schulstraße", "Uferweg", "Gartenstraße"]
_MOBILE = ["0151", "0160", "0171", "0176", "0157"]


@dataclass(frozen=True)
class _Seed:
    """The parts one generated text is built from."""

    first: tuple[str, str, str]
    last: tuple[str, str, str]
    trade: str
    offer: str
    city: str
    area: str
    street: str
    number: int

    def digits(self, salt: int) -> str:
        """Six invented subscriber digits, grouped like a German number."""
        value = f"{(self.number * 7919 + salt * 104729) % 900000 + 100000}"
        return f"{value[:2]} {value[2:4]} {value[4:]}"

    @property
    def slug(self) -> str:
        """An invented domain label for the firm."""
        table = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "ı": "i",
                               "ş": "s", "ń": "n", " ": "-"})
        return f"{self.trade}-{self.last[2]}-{self.city}".lower().translate(table) + "-beispiel"


def _seed(index: int) -> _Seed:
    """The parts of generated text *index*."""
    pick = [(index * stride + offset) for stride, offset in ((3, 0), (7, 5), (11, 9))]
    trade, offer = _TRADES[index % len(_TRADES)]
    city, area = _CITIES[(index * 2) % len(_CITIES)]
    return _Seed(
        tuple(_FIRST[i % len(_FIRST)] for i in pick),  # type: ignore[arg-type]
        tuple(_LAST[(i + 3) % len(_LAST)] for i in pick),  # type: ignore[arg-type]
        trade, offer, city, area, _STREETS[index % len(_STREETS)], index)


def _impressum(s: _Seed) -> Doc:
    firm = f"{s.trade} {s.last[2]} GmbH"
    return Doc(firm, f"""Impressum. [[K:{firm}]], [[K:{s.street} {s.number % 90 + 1}]], [[K:{s.city}]].
Geschäftsführer: [[P:{s.first[0]} {s.last[0]}]]. Telefon: [[T:{s.area} {s.digits(1)}]], Fax: [[T:{s.area} {s.digits(2)}]].
E-Mail: [[E:info@{s.slug}.example]]. Registergericht: Amtsgericht {s.city}, HRB {s.number * 37 + 1000}.""")


def _sole_trader(s: _Seed) -> Doc:
    firm = f"{s.trade} {s.first[0]} {s.last[0]} e.K."
    return Doc(firm, f"""[[K:{firm}]] – Inhaber: [[K:{s.first[0]} {s.last[0]}]].
Ihre Ansprechpartnerin im Büro ist [[P:{s.first[1]} {s.last[1]}]], erreichbar unter [[T:{_MOBILE[s.number % 5]} {s.digits(3)}0]]
oder [[E:{s.first[1][0].lower()}.{s.slug.split('-')[0]}@{s.slug}.example]]. Wir bieten {s.offer} in [[K:{s.city}]].""")


def _team(s: _Seed) -> Doc:
    firm = f"{s.trade} {s.city} GmbH"
    return Doc(firm, f"""Unser Team: [[P:{s.first[0]} {s.last[0]}]] (Meister und Betriebsleiter), [[P:{s.first[1]} {s.last[1]}]] (Büro und Abrechnung)
und [[P:{s.first[2]} {s.last[2]}]] (Auszubildende). Durchwahl Büro: [[T:{s.area} {s.digits(4)}-14]].""")


def _prose(s: _Seed) -> Doc:
    firm = f"{s.trade} am {s.street}"
    return Doc(firm, f"""Seit {1980 + s.number % 40} führt [[P:{s.first[0]} {s.last[0]}]] den Betrieb [[K:{firm}]] in [[K:{s.city}]].
Gemeinsam mit [[P:{s.first[1]} {s.last[1]}]] hat er das Angebot erweitert: {s.offer}.
Für Angebote schreiben Sie an [[E:angebot@{s.slug}.example]].""")


def _contact(s: _Seed) -> Doc:
    firm = f"{s.trade} Service {s.city}"
    return Doc(firm, f"""Kontakt: Sprechen Sie mit [[P:Herrn {s.last[0]}]] oder [[P:Frau {s.last[1]}]] aus dem Vertrieb.
Telefon [[T:+49 {s.area[1:]} {s.digits(5)}]], E-Mail [[E:vertrieb(at){s.slug}(punkt)example]].
Unser Showroom: [[K:{s.street} {s.number % 50 + 2}]], [[K:{s.city}]].""")


def _all_caps(s: _Seed) -> Doc:
    firm = f"{s.trade} {s.city}"
    return Doc(firm, f"""KONTAKT  [[K:{firm.upper()}]]  [[K:{s.street.upper()} {s.number % 70 + 3}]]
INHABER: [[P:{s.first[0].upper()} {s.last[0].upper()}]]  TEL [[T:{s.area} {s.digits(6)}]]  MAIL [[E:kontakt@{s.slug}.example]]""")


def _foreign(s: _Seed) -> Doc:
    if s.number % 2:
        firm, place, phone = f"{s.trade} Wien GmbH", "Wien", f"+43 1 {s.digits(7)}"
    else:
        firm, place, phone = f"{s.trade} Zürich AG", "Zürich", f"+41 44 {s.digits(7)}"
    return Doc(firm, f"""Impressum: [[K:{firm}]], [[K:{place}]]. Geschäftsführung: [[P:{s.first[2]} {s.last[2]}]].
Tel. [[T:{phone}]], [[E:office@{s.slug}.example]].""")


def _description(s: _Seed) -> Doc:
    firm = f"{s.trade} {s.city} GmbH"
    return Doc(firm, f"""Die [[K:{firm}]] bietet {s.offer} für Privat- und Gewerbekunden in [[K:{s.city}]] und Umgebung.
Unser Betrieb in der [[K:{s.street}]] beschäftigt {10 + s.number % 30} Mitarbeiter. Zentrale: [[T:{s.area} {s.digits(8)}]].""")


def _practice(s: _Seed) -> Doc:
    firm = f"Praxis Dr. {s.first[0]} {s.last[0]}"
    return Doc(firm, f"""[[K:{firm}]], [[K:{s.street} {s.number % 40 + 1}]], [[K:{s.city}]].
Im Team: [[P:{s.first[1]} {s.last[1]}]] (Praxismanagement) und [[P:{s.first[2]} {s.last[2]}]].
Termine unter [[T:{s.area} {s.digits(9)}]] oder [[E:termine@{s.slug}.example]].""")


def _bank(s: _Seed) -> Doc:
    firm = f"{s.trade} {s.last[2]} KG"
    return Doc(firm, f"""Zahlungen an [[K:{firm}]], [[K:{s.city}]]. Kontoinhaber: [[K:{firm}]].
IBAN: [[I:DE89 3704 0044 0532 0130 00]]. Ansprechpartner Buchhaltung: [[P:{s.first[1]} {s.last[1]}]], [[T:{s.area} {s.digits(10)}]].""")


_TEMPLATES = [_impressum, _sole_trader, _team, _prose, _contact, _all_caps, _foreign,
              _description, _practice, _bank]


def generated_docs(count: int = 80) -> list[Doc]:
    """*count* texts built from the templates, the same on every run."""
    return [_TEMPLATES[i % len(_TEMPLATES)](_seed(i)) for i in range(count)]


def all_docs() -> list[Doc]:
    """The hand-written texts and the generated ones."""
    return DOCS + generated_docs()
