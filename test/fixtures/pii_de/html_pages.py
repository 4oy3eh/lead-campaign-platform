"""Synthetic HTML pages for the privacy filter's HTML policy.

Team, Impressum and contact pages as the enrichment fetches them: navigation
links, ``mailto:``/``tel:`` links, a JSON-LD script, an image ``alt``, a form
with its fields, written-out and entity-encoded addresses, names with
umlauts, and one long unbroken token. The markup of :mod:`docs` marks what
must go (``P``, ``E``, ``T``, ``I``) and what must stay (``K``); every firm,
person, address and number is invented, every domain ends in ``.example``.

:data:`STRUCTURE` lists markup the analysers need, which must reach the AI
unchanged: link targets to non-personal paths, form field names, the form's
action.
"""

from __future__ import annotations

from test.fixtures.pii_de.docs import Doc

FIRM = "Zimmerei Lindenhof GmbH"

TEAM = Doc(FIRM, """<!DOCTYPE html>
<html lang="de"><head><title>Team | [[K:Zimmerei Lindenhof GmbH]]</title>
<meta name="description" content="Ihr Zimmerer in [[K:Würzburg]]">
<style>.team{margin:0 0 12px 0}</style>
<script type="application/ld+json">{"@type":"LocalBusiness","telephone":"[[T:+49 931 4471230]]","email":"[[E:kontakt@zimmerei-lindenhof.example]]"}</script>
</head><body>
<nav><a href="/">Start</a> <a href="/leistungen/dachstuhl">Leistungen</a> <a href="/team">Team</a> <a href="/kontakt">Kontakt</a> <a href="/impressum">Impressum</a></nav>
<h1>Unser Team</h1>
<div class="team"><img src="/img/team1.jpg" alt="[[P:Matthias Gräßle]]">
<h3>[[P:Matthias Gräßle]]</h3><p>Geschäftsführer, Zimmerermeister</p>
<p><a href="mailto:[[E:m.graessle@zimmerei-lindenhof.example]]">[[E:m.graessle@zimmerei-lindenhof.example]]</a><br>
<a href="tel:[[T:+499314471231]]">[[T:0931 447123-1]]</a></p></div>
<div class="team"><h3>[[P:Svenja Ödemir]]</h3><p>Büro und Buchhaltung</p>
<p>E-Mail: [[E:s.ödemir@zimmerei-lindenhof.example]]</p></div>
<div class="team"><p>Ansprechpartner: <strong>[[P:Lukas]]</strong> <em>[[P:Brandhuber]]</em>, Projektleitung Holzbau</p></div>
<p>Wir planen und bauen Dachstühle, Carports und Holzrahmenhäuser in [[K:Unterfranken]].</p>
</body></html>""")

IMPRESSUM = Doc(FIRM, """<html><body>
<nav><a href="/kontakt">Kontakt</a> <a href="/datenschutz">Datenschutz</a></nav>
<h1>Impressum</h1>
<p>[[K:Zimmerei Lindenhof GmbH]]<br>[[K:Lindenstraße 12]]<br>97070 [[K:Würzburg]]</p>
<p>Vertreten durch den Geschäftsführer: [[P:J&uuml;rgen Wei&szlig;]]</p>
<p>Telefon: [[T:0931 4471230]]<br>Telefax: [[T:0931 4471239]]</p>
<p>E-Mail: [[E:info(at)zimmerei-lindenhof(punkt)example]]</p>
<p>Bankverbindung: Sparkasse Mainfranken, IBAN: [[I:DE89 3704 0044 0532 0130 00]]</p>
<p>Registergericht: Amtsgericht Würzburg, HRB 13579. USt-IdNr.: DE298765432.</p>
</body></html>""")

CONTACT = Doc(FIRM, """<html><body>
<h1>Kontakt</h1>
<p>Ihr Ansprechpartner: Herr [[P:Tobias Rautenberg]], Telefon <a href="tel:[[T:0931-4471234]]">[[T:0931 4471234]]</a></p>
<p>Oder schreiben Sie an [[E:anfrage [at] zimmerei-lindenhof [punkt] example]].</p>
<form id="kontaktformular" action="/kontakt/senden" method="post">
<input type="hidden" name="recipient" value="[[E:anfrage@zimmerei-lindenhof.example]]">
<label for="vorname">Vorname</label><input type="text" name="vorname" id="vorname" required>
<label for="nachname">Nachname</label><input type="text" name="nachname" id="nachname" required>
<input type="email" name="email" placeholder="ihre@adresse.example">
<input type="tel" name="telefon">
<textarea name="nachricht" rows="6"></textarea>
<input type="checkbox" name="datenschutz" value="1"> Ich stimme der <a href="/datenschutz">Datenschutzerklärung</a> zu.
<button type="submit">Senden</button>
</form>
<p>Prüfsumme: LONGTOKEN</p>
</body></html>""".replace("LONGTOKEN", "Qm9yZWFs" * 2_500))

#: A page whose visible names also stand in its markup: a JSON-LD script, a
#: ``data-`` attribute, an entity-encoded ``title``, a hidden form value and
#: link slugs (plain and with umlauts transliterated).
MARKUP_NAMES = Doc(FIRM, """<html><head>
<script type="application/ld+json">{"@type":"Organization","name":"[[K:Zimmerei Lindenhof GmbH]]","founder":{"@type":"Person","name":"[[P:Thomas Berger]]"}}</script>
</head><body>
<nav><a href="/team/[[P:thomas-berger]]">Team</a> <a href="/team/[[P:juergen-weiss]]">B&uuml;ro</a> <a href="/team/[[P:jurgen_weiss]]/kontakt">Mail</a> <a href="/kontakt">Kontakt</a></nav>
<p>Geschäftsführer: [[P:Thomas Berger]]</p>
<p>Geschäftsführer: [[P:Jürgen Weiß]]</p>
<div class="card" data-person="[[P:Thomas Berger]]" title="[[P:J&uuml;rgen Wei&szlig;]]"></div>
<form action="/rueckruf" method="post"><input type="hidden" name="ansprechpartner" value="[[P:Thomas&nbsp;Berger]]"><input type="text" name="nachricht"></form>
</body></html>""")

HTML_DOCS = [TEAM, IMPRESSUM, CONTACT]

#: Markup the analysers need: it must reach the AI as it is.
STRUCTURE = (
    'href="/leistungen/dachstuhl"', 'href="/kontakt"', 'href="/impressum"',
    'href="/datenschutz"', 'action="/kontakt/senden"', 'method="post"',
    'name="vorname"', 'name="nachname"', 'name="email"', 'name="telefon"',
    'name="nachricht"', 'name="recipient"', 'type="hidden"', 'id="kontaktformular"',
    '<form', '</form>', '<textarea', 'type="submit"',
)


#: Markup around each paragraph, as a page builder writes it.
_WIDGET = ('<div class="elementor-element elementor-element-{n:05x} elementor-widget '
           'elementor-widget-text-editor" data-id="{n:05x}" data-element_type="widget" '
           'data-widget_type="text-editor.default"><div class="elementor-widget-container">'
           '<p class="has-text-align-left">{text}</p></div></div>\n')
#: A script and a style block of a typical page.
_SCRIPT = ('<script>var wpData={"ajaxurl":"\\/wp-admin\\/admin-ajax.php","nonce":"3f9a1c",'
           '"i18n":{"close":"Schlie\\u00dfen","next":"Weiter"}};</script>\n')
_STYLE = '<style>.elementor-{n:05x}{{margin:0 0 12px;padding:8px 16px;color:#33373d}}</style>\n'


def big_page(chars: int = 100_000) -> str:
    """A synthetic page of *chars* characters: the three pages, then paragraphs.

    The paragraphs are the generated texts of :mod:`docs`, so their names are
    many and different; each sits in a page builder's widget markup, with a
    script and a style block between, so about a third of the page is
    visible text, as on a real page.
    """
    from test.fixtures.pii_de.docs import generated_docs

    parts = [doc.parse()[0] for doc in HTML_DOCS]
    prose = [doc.parse()[0] for doc in generated_docs()]
    index = 0
    while sum(len(part) for part in parts) < chars:
        text = prose[index % len(prose)]
        parts.append(_WIDGET.format(n=index, text=text) + _SCRIPT + _STYLE.format(n=index))
        index += 1
    return "".join(parts)[:chars]


def text_page(chars: int = 100_000) -> str:
    """A page of *chars* characters that is nearly all visible text: the worst case."""
    from test.fixtures.pii_de.docs import generated_docs

    prose = [f"<p>{doc.parse()[0]}</p>\n" for doc in generated_docs()]
    return "".join(prose * (chars // sum(len(part) for part in prose) + 1))[:chars]
