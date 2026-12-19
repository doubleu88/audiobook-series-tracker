import datetime
from types import SimpleNamespace

from app.main import _compute_watchlist_series_flags, templates


def _entry(series_id: int, book_id: int, position: float | None, *, acknowledged: bool = False, in_library: bool = False, release_date: datetime.date | None = None):
    return {
        "series": SimpleNamespace(id=series_id, name=f"Series {series_id}"),
        "book": SimpleNamespace(
            id=book_id,
            position=position,
            release_date=release_date or datetime.date(2024, 1, book_id),
        ),
        "acknowledged": acknowledged,
        "in_library": in_library,
    }


def test_series_with_no_owned_books_is_excluded_from_both_filters():
    entries = [
        _entry(1, 1, 1.0),
        _entry(1, 2, 2.0),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(
        not e["series_has_owned"]
        and e["series_needed_count"] == 2
        and not e["series_missing_1_2"]
        and not e["series_missing_first"]
        and not e["series_missing_only_first"]
        for e in entries
    )


def test_series_missing_two_books_with_first_owned():
    entries = [
        _entry(1, 1, 1.0, acknowledged=True),
        _entry(1, 2, 2.0),
        _entry(1, 3, 3.0),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(
        e["series_has_owned"]
        and e["series_needed_count"] == 2
        and e["series_missing_1_2"]
        and not e["series_missing_first"]
        for e in entries
    )


def test_series_missing_first_and_three_others_has_missing_first_but_not_only_first_or_1_2():
    entries = [
        _entry(1, 1, 1.0),
        _entry(1, 2, 2.0, in_library=True),
        _entry(1, 3, 3.0),
        _entry(1, 4, 4.0),
        _entry(1, 5, 5.0),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(not e["series_missing_1_2"] and e["series_missing_first"] and not e["series_missing_only_first"] for e in entries)


def test_series_missing_first_and_one_other_matches_missing_1_2_and_missing_first_but_not_only_first():
    entries = [
        _entry(1, 1, 1.0),
        _entry(1, 2, 2.0, acknowledged=True),
        _entry(1, 3, 3.0),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(e["series_missing_1_2"] and e["series_missing_first"] and not e["series_missing_only_first"] for e in entries)


def test_series_missing_only_first_matches_all_three_flags():
    entries = [
        _entry(1, 1, 1.0),
        _entry(1, 2, 2.0, acknowledged=True),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(e["series_missing_1_2"] and e["series_missing_first"] and e["series_missing_only_first"] for e in entries)


def test_complete_series_matches_neither_filter():
    entries = [
        _entry(1, 1, 1.0, acknowledged=True),
        _entry(1, 2, 2.0, in_library=True),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(not e["series_missing_1_2"] and not e["series_missing_first"] for e in entries)


def test_acknowledged_prequel_does_not_mask_missing_book_one():
    entries = [
        _entry(1, 1, 0.5, acknowledged=True),
        _entry(1, 2, 1.0),
        _entry(1, 3, 2.0, acknowledged=True),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(e["series_missing_1_2"] and e["series_missing_first"] for e in entries)


def test_unnumbered_earlier_packs_are_not_beaten_by_late_numbered_book():
    entries = [
        _entry(1, 1, None, acknowledged=True, in_library=True, release_date=datetime.date(2020, 4, 14)),
        _entry(1, 2, 15.0, release_date=datetime.date(2026, 12, 15)),
    ]
    _compute_watchlist_series_flags(entries)
    assert all(e["series_missing_1_2"] and not e["series_missing_first"] for e in entries)


def test_watchlist_template_renders_series_filter_chips_and_row_attributes_without_abs():
    entries = [
        {
            "book": SimpleNamespace(
                id=1,
                title="Book One",
                url="https://www.audible.com/pd/B0BOOK001",
                cover_image=None,
                release_date=datetime.date(2023, 1, 1),
                position=1.0,
            ),
            "series": SimpleNamespace(id=10, name="Almost Done"),
            "acknowledged": False,
            "in_library": False,
            "library_checked": False,
        },
        {
            "book": SimpleNamespace(
                id=2,
                title="Book Two",
                url="https://www.audible.com/pd/B0BOOK002",
                cover_image=None,
                release_date=datetime.date(2024, 1, 1),
                position=2.0,
            ),
            "series": SimpleNamespace(id=10, name="Almost Done"),
            "acknowledged": True,
            "in_library": False,
            "library_checked": False,
        },
    ]
    _compute_watchlist_series_flags(entries)

    html = templates.env.get_template("watchlist.html").render(
        request=SimpleNamespace(url=SimpleNamespace(path="/watchlist"), query_params={}),
        user=SimpleNamespace(id=1, username="tester", is_admin=False),
        entries=entries,
        unacknowledged_count=1,
        abs_connected=False,
    )
    assert 'id="series-chip-island"' in html
    assert 'data-series-filter="missing_1_2"' in html
    assert 'data-series-filter="missing_first"' in html
    assert 'id="series-max-missing-select"' in html
    assert 'data-series-has-owned="true"' in html
    assert 'data-series-needed-count="1"' in html
    assert 'data-series-missing-first="true"' in html
    assert 'data-series-missing-only-first="true"' in html
