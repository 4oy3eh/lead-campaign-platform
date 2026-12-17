"""The privacy filter: personal data out of website text before an AI request.

The LLM client runs every call's ``values`` (the page text) through
:func:`redact` before they fill the prompt; the prompt template itself, with
its invented example names, is never touched. Names of people, email
addresses, phone numbers and IBANs become placeholders (``[PERSON_1]``,
``[E-MAIL_1]``, ``[TELEFON_1]``, ``[IBAN_1]``), the same value always the
same placeholder within one call. :func:`restore` puts the originals back
into an answer; the mapping lives only in memory for that call and is never
logged.

The recognizers: spaCy's German model (:data:`MODEL`) for names, through
presidio-analyzer, which also finds phone numbers (DE/AT/CH, checked by
phonenumbers) and IBANs. Own patterns, linear in the text's length, find
email addresses, plain and written out (``info(at)firma(punkt)de``,
``info @ firma . de``), German phone formats, names after
``Herr``/``Frau`` or a role (``Geschäftsführer:``) and names in capitals.
Places, firms and products are never removed, nor the tokens of the firm's
own name (``keep``): a sole trader's firm is a person's name.

presidio and spaCy are imported on first use, so the app starts without
them; the engine is built once per process (about 1.5 s) and one lock
serialises the analysis. When the model cannot be loaded, :func:`redact`
raises ``LLMError(PRIVACY_GATE)``: nothing may be sent then.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from shared.llm.errors import ErrorKind, LLMError
from shared.llm.pii_html import decoded_page, visible_text

logger = logging.getLogger(__name__)

#: Characters past a call's ``limit`` the filter also sees: a call site
#: slices its text to ``limit + MARGIN``, so an address or a name across the
#: final cut is whole when it is filtered (and then dropped whole).
MARGIN = 200
#: The spaCy model that finds the names.
MODEL = "de_core_news_md"
#: The model's components the filter does not load: it needs only the names.
_UNUSED_PIPES = ("tok2vec", "tagger", "morphologizer", "parser", "lemmatizer",
                 "attribute_ruler")


class Policy(Enum):
    """What a call site lets the AI see of the personal data in its values."""

    #: Page text: names, emails, phones and IBANs are removed.
    FULL = "full"
    #: Page HTML: like FULL, but the language model reads only the visible
    #: text (:mod:`shared.llm.pii_html`); the email, phone and IBAN patterns
    #: run over the whole page, ``mailto:`` and ``tel:`` links included.
    #: Tags, link targets and form fields stay.
    FULL_HTML = "full_html"
    #: CEO and imprint analysis, whose purpose is the names and emails: only
    #: phones and IBANs go, and the language model is not needed for them.
    MINIMISE = "minimise"
    #: Nothing is removed: the values are no page text, or the data is the input.
    NONE = "none"


#: The policies :func:`redact` applies; values of any other pass unchanged.
APPLIED = frozenset({Policy.FULL, Policy.FULL_HTML, Policy.MINIMISE})

#: Placeholder label per kind of data.
_LABELS = {"EMAIL": "E-MAIL", "IBAN": "IBAN", "PHONE": "TELEFON", "PERSON": "PERSON"}
#: Which kind a merged span takes when spans of several kinds overlap.
_PRIORITY = {"EMAIL": 0, "IBAN": 1, "PHONE": 2, "PERSON": 3}
#: presidio's entity names.
_ENTITIES = {"PERSON": "PERSON", "PHONE_NUMBER": "PHONE", "IBAN_CODE": "IBAN"}

#: A placeholder the filter writes, or a variant a model may make of it: any
#: case, spaces inside the brackets, ``-``, ``_``, a space or nothing before the
#: number (``[Person 1]``, ``[EMAIL_1]``, ``[ E-Mail_1 ]``), or without brackets
#: and with ``_``/``-`` (``PERSON_1``).
PLACEHOLDER = re.compile(
    r"\[\s*(?P<kind>PERSON|E[-_ ]?MAIL|TELEFON|IBAN)[\s_\-]*(?P<number>\d+)\s*\]"
    r"|\b(?P<bare_kind>PERSON|E[-_]?MAIL|TELEFON|IBAN)[_\-](?P<bare_number>\d+)\b",
    re.IGNORECASE)

#: A local part starts a word and has at most 64 characters (RFC 5321). Both
#: bounds keep the patterns linear: no start inside a long run of letters.
#: Letters are any script's (``\w``: müller, öztürk, ÖZTÜRK), digits too.
_LOCAL = r"(?<![\w.%+\-])(?P<local>[\w.%+\-]{1,64})"
_LABEL = r"[\w\-]{1,63}"
#: A top-level domain: letters only.
_TLD = r"[^\W\d_]{2,24}"
#: A placeholder whose label a model translated, e.g. under the English
#: language override: found as left over, never restored.
_TRANSLATED = re.compile(
    r"\[\s*(?:PHONE(?:[-_ ]?NUMBER)?|NAME|TELEFONNUMMER|E[-_ ]?MAIL[-_ ]?(?:ADDRESS|ADRESSE))"
    r"[\s_\-]*\d+\s*\]", re.IGNORECASE)
_EMAIL = re.compile(rf"{_LOCAL}@[\w.\-]{{1,253}}\.{_TLD}\b")
#: The ``@`` written out: (at) [at] {at} (ät) with spaces inside or around, a
#: spaced " @ ", or the word " at " / " ät ".
_AT = (r"(?:[ \t]{0,3}[(\[{][ \t]{0,3}(?:at|ät)[ \t]{0,3}[)\]}][ \t]{0,3}"
       r"|[ \t]{0,3}@[ \t]{0,3}|[ \t]{1,3}(?P<word_at>at|ät)[ \t]{1,3})")
#: A dot: plain, spaced " . ", (punkt) [dot] {.} …, or the word " punkt " / " dot ".
_DOT = (r"(?:[ \t]{0,3}[(\[{][ \t]{0,3}(?:punkt|dot|\.)[ \t]{0,3}[)\]}][ \t]{0,3}"
        r"|[ \t]{0,3}\.[ \t]{0,3}|[ \t]{1,3}(?:punkt|dot)[ \t]{1,3})")
_EMAIL_OBFUSCATED = re.compile(
    rf"{_LOCAL}{_AT}{_LABEL}(?:{_DOT}{_LABEL}){{0,4}}{_DOT}{_TLD}\b", re.IGNORECASE)
#: Words before a bare " at " that make it English prose, not an address
#: ("Visit us at shop.example.com").
_NOT_A_LOCAL_PART = frozenset({"us", "me", "we", "you", "him", "her", "them", "it", "here",
                               "there", "available", "online", "find", "visit", "shop", "buy",
                               "order", "now", "look", "home", "work", "located", "based"})
#: +49/0049/(0)… or 0…, digit groups split by space, dash or slash.
_PHONE = re.compile(
    r"(?<![\w.])(?:(?:\+|00)(?:49|43|41)[\s\-/]*(?:\(0\)[\s\-/]*)?|\(?0)"
    r"\d{1,5}\)?(?:[\s\-/]{0,3}\d{1,5}){1,6}(?!\w)")
_PHONE_MIN_DIGITS = 6
#: Phone numbers of other countries, and German ones written with dots.
_OTHER_PHONE = re.compile(r"(?<![\w+])\+[1-9](?:[\s\-/().]{0,3}\d){7,14}(?!\d)"
                          r"|(?<![\w.,])0[1-9]\d{1,3}(?:\.\d{2,8}){1,5}(?!\d)")
#: What :data:`_PHONE` also matches: "03/2024", "01/2019 - 12/2021",
#: "01067-01099", "0701-0702".
_MONTH = r"(?:0?[1-9]|[12]\d|3[01])(?:[\s/\-]{1,3}(?:0?[1-9]|1[0-2]))?[\s/\-]{1,3}(?:19|20)\d{2}"
_NO_PHONE = re.compile(rf"{_MONTH}(?:\s?-\s?{_MONTH})?|0\d{{3,4}}\s?[\-/]\s?0\d{{3,4}}")
#: The groups after the first one of a large number written with spaces.
_THOUSANDS = re.compile(r"0\d{2}(?: \d{3})+")
#: The number after it belongs to a standard ("DIN VDE 0100-600").
_STANDARD = re.compile(r"\b(?:DIN|EN|ISO|IEC|VDE|VDI|DGUV|VdS)[ \-]?$")
#: An IBAN by its shape, in groups of four or in one run; the checksum is not
#: asked, so a mistyped one counts too.
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ .\-]?[A-Z0-9]{4}){2,7}(?:[ .\-]?[A-Z0-9]{1,4})?\b",
                   re.IGNORECASE)
_IBAN_MIN_DIGITS = 10
#: An address whose ``@`` is the bare word " at ", and a dot written as a word.
_BARE_AT = re.compile(r"\w[ \t]+(?:at|ät)[ \t]+\w", re.IGNORECASE)
_DOT_AS_WORD = re.compile(r"[ \t(\[{](?:punkt|dot)[ \t)\]}]", re.IGNORECASE)
_NAME = r"[A-ZÄÖÜ][a-zäöüßçğıłńśşźćéèá]+(?:-[A-ZÄÖÜ][a-zäöüßçğıłńśşźćéèá]+)?"
#: A name after Herr/Frau, or after a role and its colon; its words on one line.
_CONTEXT_NAME = re.compile(
    r"\b(?:Herrn?|Frau|(?:Geschäftsführer(?:in)?|Geschäftsführung|Inhaber(?:in)?"
    r"|Ansprechpartner(?:in)?|Prokura)\s*:)\s*"
    rf"(?P<name>(?:(?:Dr|Prof)\.[ \t]*)?{_NAME}(?:[ \t]+{_NAME}){{0,2}})")
#: A word in capitals; two or more in a row may be a name (``THOMAS BERGER``).
_CAPS_WORD = re.compile(r"\b[A-ZÄÖÜ]{2,}\b")
_CAPS_RUN = re.compile(r"\b[A-ZÄÖÜ]{2,}(?:[ \t]+[A-ZÄÖÜ]{2,})+\b")
_WORD = re.compile(r"\w+")
#: Where a name tagged by the model ends at the latest: a digit or an email's ``@``.
_NOT_A_NAME = re.compile(r"[\d@]")
#: Contact labels the model may tag as a name next to a number.
_LABEL_WORDS = frozenset({"tel", "telefon", "telefax", "fon", "fax", "mobil", "handy", "mail",
                          "e", "email", "kontakt", "whatsapp", "hotline", "durchwahl"})
#: A run without white space longer than any name: the language model never
#: reads one (a long token holds the engine for seconds).
_LONG_RUN = re.compile(r"\S{65,}")
#: Words of a name span that are no part of the name itself.
_TITLES = frozenset({"herr", "herrn", "frau", "dr", "prof", "med", "dent", "dipl", "ing"})


@dataclass(frozen=True)
class Redacted:
    """The values of one call with their personal data replaced.

    Attributes:
        values: The values, placeholders in place of the data.
        mapping: Placeholder to original; in memory for this call only.
        counts: How many distinct values of each kind were replaced.
    """

    values: dict[str, str]
    mapping: dict[str, str] = field(default_factory=dict, repr=False)
    counts: Counter = field(default_factory=Counter)

    def summary(self) -> str:
        """``3 PERSON, 2 E-MAIL``: counts only, never a value."""
        return ", ".join(f"{count} {label}" for label, count in sorted(self.counts.items()))


@dataclass(frozen=True)
class _Span:
    """One value to replace: its kind, its offsets and, if not the text there, its value.

    A name found in the visible text of a page has its decoded form as
    *value* (``Jürgen`` for ``J&uuml;rgen``), and each of its pieces between
    two tags is a span with that value.
    """

    kind: str
    start: int
    end: int
    value: str | None = None

    def text(self, page: str) -> str:
        """The value of the span in *page*."""
        return self.value if self.value is not None else page[self.start:self.end]


class _Numbering:
    """Hands out the placeholders of one call: the same value, the same one."""

    def __init__(self) -> None:
        self.mapping: dict[str, str] = {}
        self.counts: Counter = Counter()
        self._by_value: dict[tuple[str, str], str] = {}

    def placeholder(self, kind: str, value: str) -> str:
        """The placeholder of *value*, a new one on its first sight.

        A phone number is the same by its digits, an email address in any case.
        """
        if kind == "PHONE":
            key = (kind, "".join(char for char in value if char.isdigit()))
        else:
            key = (kind, value.casefold() if kind == "EMAIL" else value)
        if key not in self._by_value:
            label = _LABELS[kind]
            self.counts[label] += 1
            placeholder = f"[{label}_{self.counts[label]}]"
            self._by_value[key] = placeholder
            self.mapping[placeholder] = value
        return self._by_value[key]


def redact(values: Mapping[str, str], policy: Policy, keep: Sequence[str] = (),
           limit: int | None = None) -> Redacted:
    """Replace the personal data in *values* under *policy*.

    Args:
        values: The page text of one call, by slot name.
        policy: What the call site lets through (:class:`Policy`).
        keep: Names whose words are never removed as a person: the firm's own
            name as the database holds it.
        limit: Keep of each value only the text before this original offset,
            cut between two words once its spans are known: a span across
            the cut is dropped whole, and nothing at or past the offset is
            kept (placeholders shorter than their values never pull it in).

    Returns:
        The values with placeholders, and the mapping back.

    Raises:
        LLMError: ``PRIVACY_GATE`` when the model cannot be loaded.
    """
    if policy not in APPLIED:
        return Redacted({name: text if limit is None else cut(text, limit)
                         for name, text in values.items()})
    engine = _engine()
    keep_words = _keep_words(keep)
    numbering = _Numbering()
    redacted = {}
    for name, text in values.items():
        spans = _merge([span for span in _FINDERS[policy](engine, text) if span.kind != "PERSON"
                        or not _kept(span.text(text), keep_words)])
        end = len(text) if limit is None else _cut_point(text, spans, limit)
        kept = _replace(text[:end], [span for span in spans if span.end <= end], numbering)
        redacted[name] = kept if end == len(text) else kept.rstrip()
    return Redacted(redacted, numbering.mapping, numbering.counts)


def restore(text: str, mapping: Mapping[str, str]) -> str:
    """Put the originals back for the placeholders of *mapping* in *text*.

    Any variant of a placeholder (:data:`PLACEHOLDER`) gets the original of
    its canonical form; one without an original stays as it is.
    """
    return PLACEHOLDER.sub(lambda match: mapping.get(_canonical(match), match.group()), text)


def cut(text: str, limit: int) -> str:
    """*text* cut to at most *limit* characters, between two words.

    The word the limit would split is dropped whole; a text without a space
    before *limit* (one long token) is cut hard.
    """
    if len(text) <= limit:
        return text
    return text[:_cut_point(text, [], limit)].rstrip()


def _cut_point(text: str, spans: list[_Span], limit: int) -> int:
    """The original offset to cut *text* at: at most *limit*, between two words.

    A span across the point moves it to the span's start, so its value is
    dropped whole; a word across it moves it to the word's start. Both
    repeat until the point stays. Text without a space before the point
    (one long token) is cut hard there.
    """
    if len(text) <= limit:
        return len(text)
    point = limit
    while True:
        moved = point
        for span in spans:
            if span.start < moved < span.end:
                moved = span.start
        if 0 < moved < len(text) and not text[moved].isspace() and not text[moved - 1].isspace():
            start = moved
            while start > 0 and not text[start - 1].isspace():
                start -= 1
            moved = start or moved
        if moved == point:
            return point
        point = moved


#: A placeholder exactly as the filter writes it, nothing looser.
_EXACT = re.compile(r"\[(?:PERSON|E-MAIL|TELEFON|IBAN)_\d+\]")


def restore_exact(text: str, mapping: Mapping[str, str]) -> str:
    """Put the originals back only for placeholders spelt as the filter spells them.

    For answers that quote the page's own markup, such as form field names:
    ``email_1``, ``telefon-1`` or ``vfb-email-1`` are names, not placeholders,
    and stay. Only ``[E-MAIL_1]``, ``[TELEFON_1]``, ``[PERSON_1]`` and
    ``[IBAN_1]`` in exactly this form get their original; one without an
    original stays as it is. The letter text uses :func:`restore`.
    """
    return _EXACT.sub(lambda match: mapping.get(match.group(), match.group()), text)


def has_exact_placeholder(text: str) -> bool:
    """True when *text* holds a placeholder spelt exactly as the filter writes it.

    The counterpart of :func:`restore_exact` for answers that cannot be
    restored (the night batch keeps no mapping): ``email_1`` or
    ``telefon-1`` are field names, not placeholders.
    """
    return _EXACT.search(text) is not None


def ensure_ready() -> None:
    """Build the process-wide engine now, before any text is to be filtered.

    Raises:
        LLMError: ``PRIVACY_GATE`` when the model cannot be loaded.
    """
    _engine()


def contact_data_kind(text: str) -> str | None:
    """Say which contact or bank data *text* contains, by patterns alone.

    For an answer that must hold none (``workers.paragraph_check``). It needs
    no language model, so it answers with the filter switched off or out. Two
    things differ from what :func:`redact` removes: numbers that only look
    like a phone number (``03/2024``, ``DIN VDE 0701-0702``, a range of
    postcodes) do not count, nor does a bare " at " in English prose; and
    other numbers do, such as ``+33 …`` or ``0170.1234567``.

    Args:
        text: The text to look at.

    Returns:
        ``"EMAIL"``, ``"IBAN"`` or ``"PHONE"``, the first one found in this
        order, or None.
    """
    if any(_is_address(span.text(text)) for span in _emails(text)):
        return "EMAIL"
    if any(sum(char.isdigit() for char in match.group()) >= _IBAN_MIN_DIGITS
           for match in _IBAN.finditer(text)):
        return "IBAN"
    if _OTHER_PHONE.search(text) or any(_is_phone(text, span) for span in _phones(text)):
        return "PHONE"
    return None


def _is_address(value: str) -> bool:
    """False for prose around a bare " at " ("arrive at Hamburg. The"): its dot must be a word."""
    return _BARE_AT.search(value) is None or _DOT_AS_WORD.search(value) is not None


def _is_phone(text: str, span: _Span) -> bool:
    """False for a month, a range of postcodes, the number of a standard or "1 000 000"."""
    value, before = span.text(text), text[max(0, span.start - 12):span.start]
    if _THOUSANDS.fullmatch(value) and re.search(r"\d $", before):
        return False
    return _NO_PHONE.fullmatch(value) is None and _STANDARD.search(before) is None


def has_placeholder(text: str) -> bool:
    """True when *text* still contains a placeholder of the filter, in any variant.

    A placeholder translated by the model (``[PHONE_1]``, ``[NAME_1]``,
    ``[Telefonnummer_1]``) counts too; it cannot be restored.
    """
    return PLACEHOLDER.search(text) is not None or _TRANSLATED.search(text) is not None


def _canonical(match: re.Match[str]) -> str:
    """The placeholder as the filter writes it (``[E-MAIL_1]``) for a variant of it."""
    kind = (match.group("kind") or match.group("bare_kind")).upper()
    number = int(match.group("number") or match.group("bare_number"))
    label = "E-MAIL" if kind.endswith("MAIL") else kind
    return f"[{label}_{number}]"


def _words(text: str) -> set[str]:
    """The lower-case words of *text*."""
    return {word.casefold() for word in _WORD.findall(text)}


def _keep_words(keep: Sequence[str]) -> set[str]:
    """The lower-case words of the firm's own name *keep*, in every slug spelling.

    A word with an umlaut is also kept transliterated and folded (``müller``,
    ``mueller``, ``muller``), so a link slug such as ``/hans-mueller-bau`` of
    the firm ``Hans Müller Bau`` stays as well.
    """
    words = _words(" ".join(keep))
    return words | {word.translate(table) for word in words
                    for table in (_TRANSLITERATED, _FOLDED)}


def _kept(name: str, keep_words: set[str]) -> bool:
    """True when every word of the name *name* belongs to the firm's own name."""
    words = _words(name) - _TITLES
    return bool(words) and words <= keep_words


def _replace(text: str, spans: list[_Span], numbering: _Numbering) -> str:
    """*text* with each span replaced by its placeholder."""
    placeholders = [numbering.placeholder(span.kind, span.text(text)) for span in spans]
    for span, placeholder in reversed(list(zip(spans, placeholders, strict=True))):
        text = text[:span.start] + placeholder + text[span.end:]
    return text


def _merge(spans: list[_Span]) -> list[_Span]:
    """Overlapping spans joined into one, of the kind that ranks first.

    The joined span keeps the value of the span whose kind it takes, if that
    one has a value of its own; else the text it covers is its value.
    """
    merged: list[_Span] = []
    for span in sorted(spans, key=lambda item: (item.start, -item.end)):
        if merged and span.start < merged[-1].end:
            last = merged[-1]
            first = min(last, span, key=lambda item: _PRIORITY[item.kind])
            end = max(last.end, span.end)
            value = first.value if (first.start, first.end) == (last.start, end) else None
            merged[-1] = _Span(first.kind, last.start, end, value)
        else:
            merged.append(span)
    return merged


def _find(engine: _Engine, text: str) -> list[_Span]:
    """Every span of personal data in *text*, overlapping ones included (``FULL``).

    Names are also looked for in a copy with words in capitals in title case
    (same offsets), where the model and the role words recognise them.
    """
    titled = _title_case_copy(text)
    spans = [named for span in engine.analyze(text, titled)
             if (named := _name_part(text, span)) is not None]
    spans += _emails(text) + _phones(text)
    spans += [_Span("PERSON", m.start("name"), m.end("name"))
              for m in _CONTEXT_NAME.finditer(titled)]
    return spans + _other_occurrences(text, spans)


def _other_occurrences(text: str, spans: list[_Span]) -> list[_Span]:
    """Every occurrence in *text* of a name found in it, as a whole word.

    The model may tag a name once and miss it elsewhere on the page, in a
    heading or an image text without context.
    """
    names = {text[span.start:span.end] for span in spans if span.kind == "PERSON"}
    if not names:
        return []
    alternatives = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return [_Span("PERSON", m.start(), m.end())
            for m in re.finditer(rf"(?<!\w)(?:{alternatives})(?!\w)", text)]


def _find_in_html(engine: _Engine, page: str) -> list[_Span]:
    """The spans of personal data in the HTML *page* (``FULL_HTML``).

    Email addresses, phone numbers and IBANs are looked for in the whole
    page, attributes, scripts and ``mailto:``/``tel:`` links included. Names
    only in its visible text (:func:`shared.llm.pii_html.visible_text`),
    which also finds the addresses written with character references; each
    span found there becomes one span per text node it touches, so a tag
    inside a name stays.
    """
    spans = _emails(page) + _phones(page) + engine.numbers(page)
    visible = visible_text(page)
    names: set[str] = set()
    for span in _find(engine, visible.text):
        value = visible.text[span.start:span.end]
        if span.kind == "PERSON":
            names.add(" ".join(value.split()))
        spans += [_Span(span.kind, start, end, value)
                  for start, end in visible.pieces(span.start, span.end)]
    return spans + _names_in_markup(page, names)


def _names_in_markup(page: str, names: set[str]) -> list[_Span]:
    """Every occurrence of *names* in the whole *page*, markup and scripts included.

    A name found in the visible text also stands in JSON-LD, a ``data-`` or
    hidden ``value`` attribute, or a link slug (``/team/thomas-berger``). The
    search runs over the page with its references decoded, the name as a
    whole word with any white space between its words; a name of two words
    or more also in lower case joined by ``-`` or ``_``, umlauts as they
    are, transliterated (``juergen-weiss``) or folded (``jurgen-weiss``).
    A slug keeps its own spelling as its value, so it is restored as a slug.
    """
    if not names:
        return []
    decoded = decoded_page(page)
    spans = []
    for match in _markup_name_pattern(names).finditer(decoded.text):
        found = match.group()
        value = " ".join(found.split()) if match.lastgroup == "name" else found
        spans += [_Span("PERSON", start, end, value)
                  for start, end in decoded.pieces(match.start(), match.end())]
    return spans


#: Umlauts and ß as a slug writes them: transliterated, or folded.
_TRANSLITERATED = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_FOLDED = str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss"})


def _markup_name_pattern(names: set[str]) -> re.Pattern[str]:
    """The search of :func:`_names_in_markup` for *names*, longest first."""
    exact: list[str] = []
    slugs: set[str] = set()
    for name in sorted(names, key=len, reverse=True):
        words = name.split()
        exact.append(r"\s+".join(map(re.escape, words)))
        if len(words) > 1:
            lower = name.lower()
            for spelling in (lower, lower.translate(_TRANSLITERATED), lower.translate(_FOLDED)):
                slugs.add("[-_]".join(map(re.escape, spelling.split())))
    alternatives = f"(?P<name>{'|'.join(exact)})"
    if slugs:
        alternatives += f"|(?P<slug>(?i:{'|'.join(sorted(slugs, key=len, reverse=True))}))"
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)")


def _find_numbers(engine: _Engine, text: str) -> list[_Span]:
    """The phone numbers and IBANs in *text*, none inside an email address (``MINIMISE``).

    The language model is not needed: names and email addresses stay.
    """
    emails = _emails(text)
    return [span for span in _phones(text) + engine.numbers(text)
            if not any(email.start < span.end and span.start < email.end for email in emails)]


def _emails(text: str) -> list[_Span]:
    """The email addresses in *text*, plain and written out."""
    return [_Span("EMAIL", m.start(), m.end()) for m in _EMAIL.finditer(text)] + \
        _written_out_emails(text)


def _phones(text: str) -> list[_Span]:
    """The phone numbers the own pattern finds in *text*."""
    return [_Span("PHONE", m.start(), m.end()) for m in _PHONE.finditer(text)
            if sum(char.isdigit() for char in m.group()) >= _PHONE_MIN_DIGITS]


#: How each policy that filters finds its spans.
_FINDERS = {Policy.FULL: _find, Policy.FULL_HTML: _find_in_html, Policy.MINIMISE: _find_numbers}


def _written_out_emails(text: str) -> list[_Span]:
    """The email addresses written out in *text* (``info (at) firma (punkt) de``).

    A bare " at " after an English word ("us at") starts no address; the
    search goes on right after that " at ", so an address behind it
    ("Contact us at k.weber (at) …") is still found whole.
    """
    spans = []
    position = 0
    while (match := _EMAIL_OBFUSCATED.search(text, position)) is not None:
        if match.group("word_at") and match.group("local").casefold() in _NOT_A_LOCAL_PART:
            position = match.end("word_at")
        else:
            spans.append(_Span("EMAIL", match.start(), match.end()))
            position = match.end()
    return spans


def _name_part(text: str, span: _Span) -> _Span | None:
    """A person span cut before a number or email the model took into it.

    None when what is left is no name (``Tel.``); other spans unchanged.
    """
    if span.kind != "PERSON":
        return span
    stop = _NOT_A_NAME.search(text, span.start, span.end)
    if stop is None:
        return span
    end = stop.start()
    while end > span.start and not text[end - 1].isalpha():
        end -= 1
    words = _words(text[span.start:end])
    if not words or words <= _LABEL_WORDS:
        return None
    return _Span(span.kind, span.start, end)


def _title_case_copy(text: str) -> str:
    """*text* with its words in capitals in title case, every offset kept."""
    copy = _CAPS_WORD.sub(lambda match: match.group().title(), text)
    # A letter whose title case is longer would move the offsets: no copy then.
    return copy if len(copy) == len(text) else text


def _blank_long_runs(text: str) -> str:
    """*text* with each run of :data:`_LONG_RUN` replaced by spaces, offsets kept."""
    return _LONG_RUN.sub(lambda match: " " * len(match.group()), text)


def _number_only(text: str, span: _Span) -> _Span:
    """A phone span without a label before the number (``Tel. ``)."""
    if span.kind != "PHONE":
        return span
    start = span.start
    while start < span.end and text[start] not in "+(0123456789":
        start += 1
    return _Span(span.kind, start, span.end) if start < span.end else span


class _Engine:
    """presidio's analyzer on the German model, one analysis at a time."""

    def __init__(self, analyzer: Any, nlp: Any) -> None:
        """Keep the analyzer, the spaCy pipeline it runs on and its number recognizers."""
        self._analyzer = analyzer
        self._nlp = nlp
        self._lock = threading.Lock()
        self._numbers = [recognizer for recognizer in analyzer.registry.recognizers
                         if set(recognizer.supported_entities) & {"PHONE_NUMBER", "IBAN_CODE"}]

    def analyze(self, text: str, titled: str) -> list[_Span]:
        """The spans presidio finds in *text*, plus the names in capitals.

        A run without white space longer than any name is blanked first,
        offsets kept: the language model would take seconds over it.

        Args:
            text: The text.
            titled: Its copy with the words in capitals in title case.
        """
        text, titled = _blank_long_runs(text), _blank_long_runs(titled)
        with self._lock:
            results = self._analyzer.analyze(text=text, language="de",
                                             entities=list(_ENTITIES))
            spans = [_number_only(text, _Span(_ENTITIES[result.entity_type], result.start,
                                              result.end))
                     for result in results]
            return spans + self._capital_names(text, titled)

    def numbers(self, text: str) -> list[_Span]:
        """The phone numbers and IBANs presidio's recognizers find in *text*.

        The recognizers run on their own, without the language model, so
        this is fast on a whole HTML page.
        """
        with self._lock:
            results = [result for recognizer in self._numbers
                       for result in recognizer.analyze(text, list(recognizer.supported_entities))]
        return [_number_only(text, _Span(_ENTITIES[result.entity_type], result.start, result.end))
                for result in results if result.entity_type in _ENTITIES]

    def _capital_names(self, text: str, titled: str) -> list[_Span]:
        """Names written in capitals, found by the model in the title-case copy.

        Only a name inside a run of two or more words in capitals counts.
        """
        runs = [(m.start(), m.end()) for m in _CAPS_RUN.finditer(text)]
        if not runs or titled == text:
            return []
        return [_Span("PERSON", ent.start_char, ent.end_char)
                for ent in self._nlp(titled).ents
                if ent.label_ == "PER" and any(start <= ent.start_char and ent.end_char <= end
                                               for start, end in runs)]


_engine_lock = threading.Lock()
_process_engine: _Engine | None = None


def _engine() -> _Engine:
    """The process-wide engine, built on first use.

    A failed build is not kept: once the model is installed, the next call
    builds it.

    Raises:
        LLMError: ``PRIVACY_GATE`` when the model or a package is missing.
    """
    global _process_engine
    with _engine_lock:
        if _process_engine is None:
            _process_engine = _build()
        return _process_engine


def _build() -> _Engine:
    """Load the model and set up presidio's recognizers.

    Raises:
        LLMError: ``PRIVACY_GATE``, the cause chained.
    """
    try:
        import spacy

        nlp = spacy.load(MODEL, exclude=list(_UNUSED_PIPES))
        analyzer = _analyzer(nlp)
    # Whatever stops the model from loading (missing package, missing or
    # broken model, version mismatch) means the filter is unavailable: the
    # call must fail closed, never send the text unfiltered.
    except Exception as exc:
        logger.error(f"Privacy filter unavailable, model {MODEL}: {type(exc).__name__}: {exc}",
                     exc_info=True)
        raise LLMError(ErrorKind.PRIVACY_GATE, f"{MODEL}: {type(exc).__name__}") from exc
    logger.info(f"Privacy filter ready (model {MODEL})")
    return _Engine(analyzer, nlp)


def _analyzer(nlp: Any) -> Any:
    """presidio's analyzer on the loaded pipeline *nlp*."""
    from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
    from presidio_analyzer.nlp_engine import NerModelConfiguration, SpacyNlpEngine
    # presidio's email recognizer is left out: its pattern backtracks for
    # seconds on long dotted runs ("a.a.a.…@"), and the own patterns above
    # find every address of the fixture, the written-out ones included.
    from presidio_analyzer.predefined_recognizers import (
        IbanRecognizer,
        PhoneRecognizer,
        SpacyRecognizer,
    )

    class LoadedSpacyEngine(SpacyNlpEngine):
        """presidio's spaCy engine on a pipeline loaded here: it never downloads one."""

        def load(self) -> None:
            """Nothing to load: the pipeline is set already."""

    config = NerModelConfiguration(
        model_to_presidio_entity_mapping={"PER": "PERSON"},
        labels_to_ignore=["LOC", "ORG", "MISC"])
    engine = LoadedSpacyEngine(models=[{"lang_code": "de", "model_name": MODEL}],
                               ner_model_configuration=config)
    engine.nlp = {"de": nlp}
    registry = RecognizerRegistry(supported_languages=["de"])
    registry.add_recognizer(SpacyRecognizer(supported_language="de",
                                            supported_entities=["PERSON"]))
    registry.add_recognizer(PhoneRecognizer(supported_language="de",
                                            supported_regions=("DE", "AT", "CH")))
    registry.add_recognizer(IbanRecognizer(supported_language="de"))
    return AnalyzerEngine(nlp_engine=engine, registry=registry, supported_languages=["de"])
