"""CompaniesController: the UI's pass-throughs to the companies repository.

The DB Tools window (OSM import guard, AI Enricher count, e-mail import
re-labelling and undo) and the tag autocomplete read through these calls.
The controller adds nothing: the arguments reach the
repository as given, the result comes back as returned, and a failure
reaches the UI caller. ``set_db`` swaps the database it reads. No
PostgreSQL: a fake plays the repository.
"""

from __future__ import annotations

import pytest

from controllers.companies_controller import CompaniesController


class _FakeRepo:
    """Records each call and answers with a fixed result or raises."""

    def __init__(self, result: object = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._result = result
        self._error = error

    def __getattr__(self, name: str):
        def method(*args: object, **kwargs: object) -> object:
            self.calls.append((name, args, kwargs))
            if self._error is not None:
                raise self._error
            return self._result

        return method


class _FakeDB:
    def __init__(self, repo: _FakeRepo) -> None:
        self.companies = repo


def test_count_companies_with_filters_delegates_and_returns() -> None:
    repo = _FakeRepo(result=12)
    controller = CompaniesController(_FakeDB(repo))
    assert controller.count_companies_with_filters(
        filter_countries=["DE"], filter_plz_list=["10115"], filter_source_tags=["osm"]
    ) == 12
    assert repo.calls == [(
        "count_companies_with_filters",
        (),
        {
            "filter_countries": ["DE"],
            "filter_plz_list": ["10115"],
            "filter_city_tags": None,
            "filter_industry_tags": None,
            "filter_source_tags": ["osm"],
        },
    )]


def test_get_distinct_values_delegates_and_returns() -> None:
    values = ["Berlin"]
    repo = _FakeRepo(result=values)
    controller = CompaniesController(_FakeDB(repo))
    assert controller.get_distinct_values("city", "%Ber%", limit=12) is values
    assert repo.calls == [("get_distinct_values", ("city", "%Ber%", 12), {})]


def test_replace_company_sources_delegates_and_returns() -> None:
    changes = [(1, "osm", "Messe 2027")]
    repo = _FakeRepo(result=[1])
    controller = CompaniesController(_FakeDB(repo))
    assert controller.replace_company_sources(changes) == [1]
    assert repo.calls == [("replace_company_sources", (changes,), {})]


def test_delete_imported_companies_delegates_and_returns() -> None:
    repo = _FakeRepo(result=(2, 1))
    controller = CompaniesController(_FakeDB(repo))
    assert controller.delete_imported_companies([5, 6, 7]) == (2, 1)
    assert repo.calls == [("delete_imported_companies", ([5, 6, 7],), {})]


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("count_companies_with_filters", ()),
        ("get_distinct_values", ("source", "%")),
        ("replace_company_sources", ([],)),
        ("delete_imported_companies", ([1],)),
    ],
)
def test_a_failure_reaches_the_caller(method: str, args: tuple) -> None:
    controller = CompaniesController(_FakeDB(_FakeRepo(error=RuntimeError("connection lost"))))
    with pytest.raises(RuntimeError, match="connection lost"):
        getattr(controller, method)(*args)


def test_set_db_swaps_the_database() -> None:
    old, new = _FakeRepo(result=1), _FakeRepo(result=2)
    controller = CompaniesController(_FakeDB(old))
    controller.set_db(_FakeDB(new))
    assert controller.count_companies_with_filters() == 2
    assert old.calls == []
