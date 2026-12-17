"""The privacy filter in the LLM client.

Every call names its policy; the values are filtered before they fill the
prompt and the template never is. With the switch on and the model missing
nothing is sent; with it off nothing is filtered. No removed value reaches a
log record. Texts are the synthetic fixture of ``test/fixtures/pii_de``.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

from shared.app_config import AppConfig
from shared.llm import client as llm_client
from shared.llm import pii
from shared.llm.errors import ErrorKind, LLMError, no_answer_now
from shared.llm.pii import Policy
from test.fixtures.pii_de.docs import DOCS
from test.test_llm_client import FakeAdapter, _client

TEMPLATE = ('Beispiel: Geschäftsführer Thomas Müller, info@firma.example, Tel. 030 1234567.\n'
            'Antworte als JSON {"paragraph": "..."}.\nSeite:\n{page}')
IMPRESSUM = DOCS[0]
FIRM = "Holzbau Brennecke Ostwald GmbH"


def _private_values(doc) -> list[str]:
    """The values of *doc* that must never reach the AI or a log."""
    return [span.value for span in doc.parse()[1] if span.kind in "PETI"]


def _send(adapter: FakeAdapter, text: str, **kwargs: object) -> llm_client.LLMResult:
    llm = _client(adapter)
    for name, value in kwargs.pop("client", {}).items():
        setattr(llm, name, value)
    return llm.generate_prompt(TEMPLATE, {"page": text}, task="ki_text",
                               pii=kwargs.pop("pii", Policy.FULL), **kwargs)


def test_pii_is_required():
    llm = _client(FakeAdapter())
    with pytest.raises(TypeError):
        llm.generate_prompt("x", task="ki_text")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        llm.generate("prompts/x.txt", {}, task="enrichment")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        llm.generate_prompt("x", task="ki_text", pii="full")  # type: ignore[arg-type]


def test_the_prompt_holds_no_personal_data_of_the_page_but_the_template_unchanged():
    adapter = FakeAdapter()
    text, _spans = IMPRESSUM.parse()
    result = _send(adapter, text, keep=[FIRM])
    prompt = adapter.prompts[0][1]
    assert prompt.startswith(TEMPLATE.replace("{page}", ""))
    for value in _private_values(IMPRESSUM):
        assert value not in prompt
    assert FIRM in prompt
    assert "[PERSON_1]" in prompt and "[E-MAIL_1]" in prompt and "[TELEFON_1]" in prompt
    assert pii.restore("[PERSON_1] leitet die Firma.", result.placeholders) == (
        "Jürgen Kleinschmidt leitet die Firma.")


def test_a_prompt_file_keeps_its_examples(tmp_path):
    path = tmp_path / "prompt.txt"
    path.write_text(TEMPLATE, encoding="utf-8")
    adapter = FakeAdapter()
    _client(adapter).generate(path, {"page": "Inhaberin: Petra Gründler"}, task="ki_text",
                              pii=Policy.FULL)
    assert adapter.prompts[0][1] == TEMPLATE.replace("{page}", "Inhaberin: [PERSON_1]")


def test_the_same_value_gets_the_same_placeholder_across_values():
    result = pii.redact({"a": "Herr Dominik Seidl, Tel. 089 2103774",
                         "b": "Fragen an Herr Dominik Seidl unter 089 2103774"}, Policy.FULL)
    assert result.values == {"a": "Herr [PERSON_1], Tel. [TELEFON_1]",
                             "b": "Fragen an Herr [PERSON_1] unter [TELEFON_1]"}
    assert result.summary() == "1 PERSON, 1 TELEFON"


def test_the_firms_own_name_stays_even_when_it_is_a_persons_name():
    text = "Malerbetrieb Hans Kessler e.K. – Inhaber: Hans Kessler. Büro: Frau Petra Gründler."
    result = pii.redact({"page": text}, Policy.FULL, keep=["Malerbetrieb Hans Kessler e.K."])
    assert result.values["page"] == (
        "Malerbetrieb Hans Kessler e.K. – Inhaber: Hans Kessler. Büro: Frau [PERSON_1].")


def test_policy_none_leaves_the_values():
    text = IMPRESSUM.parse()[0]
    assert pii.APPLIED == {Policy.FULL, Policy.FULL_HTML, Policy.MINIMISE}
    assert pii.redact({"page": text}, Policy.NONE).values == {"page": text}


def test_with_the_switch_off_the_prompt_is_unchanged():
    adapter = FakeAdapter()
    text = IMPRESSUM.parse()[0]
    result = _send(adapter, text, client={"privacy_filter": lambda: False})
    assert adapter.prompts[0][1] == TEMPLATE.replace("{page}", text)
    assert result.placeholders == {}


@pytest.fixture
def model_missing(monkeypatch):
    """The privacy filter's model is not installed."""
    monkeypatch.setattr(pii, "MODEL", "de_core_news_not_installed")
    monkeypatch.setattr(pii, "_process_engine", None)


def test_model_missing_and_switch_on_sends_nothing(model_missing, caplog):
    adapter = FakeAdapter()
    with pytest.raises(LLMError) as raised:
        _send(adapter, IMPRESSUM.parse()[0])
    assert raised.value.kind is ErrorKind.PRIVACY_GATE
    assert raised.value.db_message.startswith("PRIVACY_GATE: de_core_news_not_installed")
    assert no_answer_now(raised.value)
    assert adapter.prompts == []


def test_model_missing_and_switch_off_sends_the_text(model_missing):
    adapter = FakeAdapter()
    text = IMPRESSUM.parse()[0]
    _send(adapter, text, client={"privacy_filter": lambda: False})
    assert adapter.prompts[0][1] == TEMPLATE.replace("{page}", text)


def test_no_removed_value_reaches_a_log_record(caplog):
    caplog.set_level(logging.DEBUG)
    for doc in DOCS:
        _send(FakeAdapter(), doc.parse()[0], keep=[doc.firm])
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "pii: " in messages
    for doc in DOCS:
        for value in _private_values(doc):
            assert value not in messages


def test_the_engine_is_built_once_for_eight_threads(monkeypatch):
    built: list[int] = []
    monkeypatch.setattr(pii, "_process_engine", None)
    monkeypatch.setattr(pii, "_build", lambda: built.append(1) or object())
    threads = [threading.Thread(target=pii._engine) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert built == [1]


def test_the_switch_is_read_from_the_settings_at_each_call():
    settings = AppConfig()
    assert settings.llm.privacy_filter is True
    llm = llm_client.make_llm(settings)
    assert llm.privacy_filter() is True
    settings.llm.privacy_filter = False
    assert llm.privacy_filter() is False


def test_the_enrichment_stops_with_the_privacy_filter_text():
    from shared.i18n import tr
    from shared.i18n_keys import K
    from workers.llm_status import enrichment_stop_text

    error = LLMError(ErrorKind.PRIVACY_GATE, "de_core_news_md: OSError")
    assert enrichment_stop_text(error) == tr(K.enrichment.ai_stopped_privacy_filter)


@pytest.mark.parametrize("address", [
    "jens.albrecht(at)holzbau-beispielhof.example",
    "jens.albrecht [at] holzbau-beispielhof.example",
    "jens.albrecht (at) holzbau-beispielhof.example",
    "jens.albrecht{at}holzbau-beispielhof{punkt}example",
    "jens.albrecht at holzbau-beispielhof.example",
    "jens.albrecht(ät)holzbau-beispielhof[punkt]example",
    "jens.albrecht [at] holzbau-beispielhof (dot) example",
    "jens.albrecht(AT)holzbau-beispielhof(DOT)example",
    "jens.albrecht [ at ] holzbau-beispielhof [ punkt ] example",
    "jens.albrecht @ holzbau-beispielhof . example",
    "jens.albrecht at holzbau-beispielhof dot example",
    "jens.albrecht at holzbau-beispielhof punkt example",
    "jens.albrecht (at) holzbau-beispielhof punkt example",
])
def test_every_written_out_email_form_is_removed(address):
    result = pii.redact({"page": f"Schreiben Sie an {address} – wir antworten."}, Policy.FULL)
    assert result.values["page"] == "Schreiben Sie an [E-MAIL_1] – wir antworten."


#: A mapping as the filter hands it out (canonical placeholders).
MAPPING = {"[PERSON_1]": "Jürgen Kleinschmidt", "[E-MAIL_1]": "info@holzbau-beispiel.example",
           "[TELEFON_1]": "0551 7834210", "[PERSON_10]": "Petra Gründler"}


@pytest.mark.parametrize(("answer", "original"), [
    ("[PERSON_1]", "Jürgen Kleinschmidt"), ("[Person_1]", "Jürgen Kleinschmidt"),
    ("[person_1]", "Jürgen Kleinschmidt"), ("[PERSON 1]", "Jürgen Kleinschmidt"),
    ("[ PERSON_1 ]", "Jürgen Kleinschmidt"), ("[PERSON-1]", "Jürgen Kleinschmidt"),
    ("[PERSON1]", "Jürgen Kleinschmidt"), ("PERSON_1", "Jürgen Kleinschmidt"),
    ("[EMAIL_1]", "info@holzbau-beispiel.example"), ("[E-Mail_1]", "info@holzbau-beispiel.example"),
    ("[E_MAIL_1]", "info@holzbau-beispiel.example"), ("[e-mail 1]", "info@holzbau-beispiel.example"),
    ("EMAIL_1", "info@holzbau-beispiel.example"), ("[Telefon_1]", "0551 7834210"),
    ("[PERSON_10]", "Petra Gründler"), ("PERSON_10", "Petra Gründler"),
])
def test_every_variant_of_a_placeholder_is_found_and_restored(answer, original):
    text = f"Kontakt: {answer}, gern."
    assert pii.has_placeholder(text)
    restored = pii.restore(text, MAPPING)
    assert restored == f"Kontakt: {original}, gern."
    assert not pii.has_placeholder(restored)


@pytest.mark.parametrize("answer", ["[EMAIL_7]", "[Person_3]", "TELEFON_2", "[ IBAN 4 ]",
                                    "unter [EMAIL_1]0"])
def test_a_variant_without_an_original_stays_and_is_found(answer):
    restored = pii.restore(f"Schreiben Sie {answer}.", {"[PERSON_1]": "Jürgen Kleinschmidt"})
    assert pii.has_placeholder(restored)


@pytest.mark.parametrize("text", ["Pro Person 1 Getränk.", "Telefon 1 und 2", "Per E-Mail an uns",
                                  "IBAN folgt", "[Firma] baut Häuser."])
def test_ordinary_text_holds_no_placeholder(text):
    assert not pii.has_placeholder(text)


@pytest.mark.parametrize("values", [None, {}])
def test_an_applied_policy_without_values_is_an_error(values):
    """It would filter nothing: the page text must come as values."""
    adapter = FakeAdapter()
    with pytest.raises(ValueError):
        _client(adapter).generate_prompt("Seite: Inhaberin Petra Gründler", values,
                                         task="ki_text", pii=Policy.FULL)
    with pytest.raises(ValueError):
        _client(adapter).generate("prompts/x.txt", values or {}, task="enrichment",
                                  pii=Policy.FULL)
    assert adapter.prompts == []


def test_fixed_slots_are_part_of_the_prompt_and_never_filtered(tmp_path):
    path = tmp_path / "prompt.txt"
    path.write_text("Liste:\n{guide}\nSeite:\n{page}", encoding="utf-8")
    adapter = FakeAdapter()
    _client(adapter).generate(path, {"page": "Inhaberin: Petra Gründler"}, task="enrichment",
                              pii=Policy.FULL, fixed={"guide": "Beispiel: Herr Dominik Seidl"})
    assert adapter.prompts[0][1] == (
        "Liste:\nBeispiel: Herr Dominik Seidl\nSeite:\nInhaberin: [PERSON_1]")


@pytest.mark.parametrize("text", ["Visit us at shop.example.com today.",
                                  "Find us at holzbau-beispiel.example.",
                                  "Wir sind at home und am 3. 4. da.",
                                  "Preis: 3 . 50 Euro pro Stück."])
def test_ordinary_text_with_at_and_dots_stays(text):
    assert pii.redact({"page": text}, Policy.FULL).values["page"] == text


@pytest.mark.timing
@pytest.mark.parametrize("text", ["a." * 5000 + "(at)", "a." * 5000 + "@", "a" * 10000 + " at ",
                                  "x" * 10000 + "@" + "y." * 3000, "ä." * 5000 + "@",
                                  "ö" * 10000 + " (at) ", "ü" * 10000 + "@" + "ß." * 3000])
def test_a_pathological_text_is_filtered_in_time(text):
    pii.redact({"warm": "Herr Beispiel"}, Policy.FULL)
    started = time.perf_counter()
    pii.redact({"page": text}, Policy.FULL)
    assert time.perf_counter() - started < 1.5


@pytest.mark.parametrize("answer", ["[PHONE_1]", "[Name_1]", "[NAME 2]", "[Telefonnummer_1]",
                                    "[Telefon_1]", "[phone number 1]", "[E-Mail-Adresse_1]",
                                    "[email address 1]"])
def test_a_translated_placeholder_counts_as_left_over(answer):
    assert pii.has_placeholder(f"Rufen Sie {answer} an.")


def test_a_span_across_the_limit_is_dropped_whole():
    text = "Wir bauen Häuser. Fragen an Herr Dominik Seidl, danach mehr."
    limit = text.index("Seidl") + 2
    result = pii.redact({"page": text}, Policy.FULL, limit=limit)
    assert result.values["page"] == "Wir bauen Häuser. Fragen an Herr"
    assert result.mapping == {}


def test_with_the_switch_off_the_limit_still_cuts():
    adapter = FakeAdapter()
    llm = _client(adapter)
    llm.privacy_filter = lambda: False
    llm.generate_prompt("Seite: {page}", {"page": "eins zwei drei vier"}, task="ki_text",
                        pii=Policy.FULL, limit=12)
    assert adapter.prompts[0][1] == "Seite: eins zwei"


@pytest.mark.parametrize("address", [
    "thomas.berger@müller-bau.example", "info@müller-bau.example", "s.öztürk@firma-beispiel.example",
    "ÖZTÜRK@firma-beispiel.example", "jürgen.weiß (at) bäckerei-beispiel (punkt) example",
    "zoë.françois@café-beispiel.example",
])
def test_an_address_with_umlauts_is_removed_whole(address):
    result = pii.redact({"page": f"Schreiben Sie an {address} – danke."}, Policy.FULL)
    assert result.values["page"] == "Schreiben Sie an [E-MAIL_1] – danke."


@pytest.mark.parametrize(("text", "expected"), [
    ("Contact us at k.weber (at) firma-beispiel (punkt) example today.",
     "Contact us at [E-MAIL_1] today."),
    ("Write to us at k.weber at firma-beispiel dot example today.",
     "Write to us at [E-MAIL_1] today."),
    ("Find us at k.weber@firma-beispiel.example today.", "Find us at [E-MAIL_1] today."),
])
def test_an_english_at_does_not_hide_the_address_after_it(text, expected):
    assert pii.redact({"page": text}, Policy.FULL).values["page"] == expected
