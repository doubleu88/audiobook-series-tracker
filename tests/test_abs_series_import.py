import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.audiobookshelf import ABSClient
from app.main import _build_abs_import_rows, _build_merge_candidates, _split_series_source, templates
from app.models import Base, Book, Series, SeriesSource, Subscription, User, UserBookStatus
from app.scraper import (
    ScrapedBook,
    ScrapedEdition,
    ScrapedSeries,
    extract_series_asin,
    lookup_series_for_asins,
    merge_scraped_series,
    resolve_abs_series_batch,
)


def test_list_series_in_library_paginates_and_extracts_asins():
    page0 = {
        "results": [
            {
                "id": f"abs-{i}",
                "name": f"Series {i}",
                "books": [
                    {"sequence": "1", "media": {"metadata": {"asin": f"b0test{i:04d}", "title": f"Book {i}"}}},
                ],
            }
            for i in range(500)
        ]
    }
    page1 = {
        "results": [
            {
                "id": "abs-500",
                "name": "System Apocalypse",
                "books": [
                    {"sequence": "1", "media": {"metadata": {"asin": "B079NFJFVW", "title": "Life in the North"}}},
                    {"sequence": "10-12", "media": {"metadata": {"asin": "B0CP8BW3VR", "title": "Books 10-12"}}},
                    {"sequence": "99", "media": {"metadata": {"title": "No ASIN Book"}}},
                ],
            }
        ]
    }

    resp0 = MagicMock(status_code=200)
    resp0.json.return_value = page0
    resp1 = MagicMock(status_code=200)
    resp1.json.return_value = page1

    mock_client = MagicMock()
    mock_client.get.side_effect = [resp0, resp1]
    mock_client.__enter__.return_value = mock_client

    with patch("app.audiobookshelf.httpx.Client", return_value=mock_client):
        result = ABSClient("http://abs:80", "tok").list_series_in_library("lib-1")

    assert len(result) == 501
    last = result[-1]
    assert last["abs_series_id"] == "abs-500"
    assert last["name"] == "System Apocalypse"
    assert last["total_book_count"] == 3
    assert [b["asin"] for b in last["books"]] == ["B079NFJFVW", "B0CP8BW3VR"]
    assert last["books"][1]["sequence"] == "10-12"


def test_lookup_series_for_asins_batches_and_normalizes_urls():
    asins = [f"B0TEST{i:04d}" for i in range(55)]
    resp1 = MagicMock(status_code=200)
    resp1.json.return_value = {
        "products": [
            {
                "asin": "B0TEST0000",
                "product_images": {"500": "https://img/0.jpg"},
                "series": [{"asin": "B0SER000", "title": "First Series", "url": "/pd/First-Series/B0SER000"}],
            }
        ]
    }
    resp2 = MagicMock(status_code=200)
    resp2.json.return_value = {
        "products": [
            {
                "asin": "B0TEST0054",
                "product_images": {"500": "https://img/54.jpg"},
                "series": [{"asin": "B0SER054", "title": "Last Series", "url": "https://www.audible.com/pd/B0SER054"}],
            }
        ]
    }

    mock_client = MagicMock()
    mock_client.get.side_effect = [resp1, resp2]
    mock_client.__enter__.return_value = mock_client

    with patch("app.scraper.httpx.Client", return_value=mock_client):
        resolved = lookup_series_for_asins(asins)

    assert mock_client.get.call_count == 2
    assert resolved["B0TEST0000"][0]["series_asin"] == "B0SER000"
    assert resolved["B0TEST0000"][0]["series_url"] == "https://www.audible.com/series/x/B0SER000"
    assert resolved["B0TEST0000"][0]["cover_image"] == "https://img/0.jpg"
    assert resolved["B0TEST0054"][0]["series_asin"] == "B0SER054"
    assert resolved["B0TEST0054"][0]["series_url"] == "https://www.audible.com/series/x/B0SER054"
    assert extract_series_asin("https://www.audible.com/series/B0GM247LW7") == "B0GM247LW7"
    assert extract_series_asin("https://www.audible.com/series/x/B0GM247LW7") == "B0GM247LW7"


def test_build_abs_import_rows_detects_subscribed_by_series_or_book_asin():
    abs_cache = [
        {"abs_series_id": "1", "name": "Alpha", "total_book_count": 2, "books": [{"asin": "B0ALPHA1"}]},
        {"abs_series_id": "2", "name": "Beta", "total_book_count": 3, "books": [{"asin": "B0BETA1"}]},
        {"abs_series_id": "3", "name": "Gamma", "total_book_count": 1, "books": [{"asin": "B0GAMMA1"}]},
    ]
    resolved_map = {
        "B0ALPHA1": [{"series_asin": "B0SER_A", "series_title": "Alpha", "series_url": "https://a", "cover_image": None}],
        "B0BETA1": [{"series_asin": "B0SER_B", "series_title": "Beta", "series_url": "https://b", "cover_image": "https://b.jpg"}],
        "B0GAMMA1": [{"series_asin": "B0SER_C", "series_title": "Gamma", "series_url": "https://c", "cover_image": "https://c.jpg"}],
    }

    rows = _build_abs_import_rows(
        subscribed_series_asins={"B0SER_B": 42},
        subscribed_book_asins={"B0ALPHA1": 17},
        abs_series_cache=abs_cache,
        resolved_map={"B0GAMMA1": resolved_map["B0GAMMA1"], "B0BETA1": resolved_map["B0BETA1"]},
        subscribed_series_info={
            17: {"series_asin": "B0SER_A", "series_title": "Alpha DB", "series_url": "https://www.audible.com/series/x/B0SER_A"}
        },
    )

    by_name = {r["abs_name"]: r for r in rows}
    assert by_name["Alpha"]["already_subscribed"] is True
    assert by_name["Alpha"]["subscribed_series_id"] == 17
    assert by_name["Alpha"]["match"]["series_title"] == "Alpha DB"
    assert by_name["Beta"]["already_subscribed"] is True
    assert by_name["Beta"]["subscribed_series_id"] == 42
    assert by_name["Gamma"]["already_subscribed"] is False
    assert by_name["Gamma"]["subscribed_series_id"] is None
    assert by_name["Gamma"]["cover"] == "https://c.jpg"
    assert by_name["Gamma"]["match"]["series_url"] == "https://www.audible.com/series/x/B0SER_C"


def test_import_abs_template_renders_rows():
    html = templates.env.get_template("import_abs.html").render(
        request=SimpleNamespace(url=SimpleNamespace(path="/import/abs"), query_params={}),
        user=SimpleNamespace(id=1, username="tester", is_admin=False),
        abs_connected=True,
        has_cache=True,
        rows=[
            {
                "abs_series_id": "1",
                "abs_name": "System Apocalypse: Australia",
                "total_book_count": 1,
                "asin_count": 1,
                "cover": "https://img/aus.jpg",
                "match": {
                    "series_asin": "B0AUS000",
                    "series_title": "The System Apocalypse: Australia",
                    "series_url": "https://www.audible.com/series/x/B0AUS000",
                    "subscribed": False,
                    "subscribed_series_id": None,
                    "book_count": 3,
                    "overlap_count": 1,
                },
                "matches": [
                    {
                        "series_asin": "B0AUS000",
                        "series_title": "The System Apocalypse: Australia",
                        "series_url": "https://www.audible.com/series/x/B0AUS000",
                        "subscribed": False,
                        "subscribed_series_id": None,
                        "book_count": 3,
                        "overlap_count": 1,
                    }
                ],
                "already_subscribed": False,
            }
        ],
        unsubscribed_count=1,
    )
    assert "System Apocalypse: Australia" in html
    assert "3 on Audible, 1 matched" in html
    assert "Subscribe selected" in html
    assert 'data-subscribed="false"' in html


def test_resolve_abs_series_batch_runs_second_pass_for_uncovered_asins():
    abs_series = [
        {
            "abs_series_id": "sys-apoc",
            "name": "System Apocalypse",
            "books": [
                {"asin": "B0BOOK1"},
                {"asin": "B0BOOK2"},
                {"asin": "B0OMNI1"},
            ],
        }
    ]
    with patch("app.scraper.lookup_series_for_asins") as mock_books, \
         patch("app.scraper.lookup_series_details") as mock_details:
        mock_books.side_effect = [
            {"B0BOOK1": [{"series_asin": "B0SER_MAIN", "series_title": "Main", "series_url": "u1", "cover_image": None}]},
            {"B0OMNI1": [{"series_asin": "B0SER_OMNI", "series_title": "Omni", "series_url": "u2", "cover_image": None}]},
        ]
        mock_details.side_effect = [
            {"B0SER_MAIN": {"title": "Main", "child_asins": ["B0BOOK1", "B0BOOK2"], "child_count": 2, "sequence_count": 2}},
            {"B0SER_OMNI": {"title": "Omni", "child_asins": ["B0OMNI1"], "child_count": 1, "sequence_count": 1}},
        ]

        resolved, details = resolve_abs_series_batch(abs_series)

    assert mock_books.call_args_list[0].args[0] == ["B0BOOK1"]
    # B0BOOK2 was covered by B0SER_MAIN's child_asins, so pass 2 picks B0OMNI1
    assert mock_books.call_args_list[1].args[0] == ["B0OMNI1"]
    assert "B0SER_MAIN" in details
    assert "B0SER_OMNI" in details
    assert resolved["B0OMNI1"][0]["series_asin"] == "B0SER_OMNI"


def test_build_abs_import_rows_supports_multiple_audible_series_per_abs_row():
    abs_cache = [
        {
            "abs_series_id": "1",
            "name": "System Apocalypse",
            "total_book_count": 3,
            "books": [{"asin": "B0BOOK1"}, {"asin": "B0BOOK2"}, {"asin": "B0OMNI1"}],
        }
    ]
    resolved_map = {
        "B0BOOK1": [{"series_asin": "B0SER_MAIN", "series_title": "System Apocalypse", "series_url": "u1", "cover_image": None}],
        "B0OMNI1": [{"series_asin": "B0SER_OMNI", "series_title": "System Apocalypse Omnibus", "series_url": "u2", "cover_image": None}],
    }
    series_details = {
        "B0SER_MAIN": {"child_asins": ["B0BOOK1", "B0BOOK2"], "sequence_count": 12},
        "B0SER_OMNI": {"child_asins": ["B0OMNI1"], "sequence_count": 4},
    }
    rows = _build_abs_import_rows(
        subscribed_series_asins={"B0SER_MAIN": 10},
        subscribed_book_asins={"B0BOOK1": 10},
        abs_series_cache=abs_cache,
        resolved_map=resolved_map,
        series_details=series_details,
    )
    row = rows[0]
    assert len(row["matches"]) == 2
    assert row["matches"][0]["subscribed"] is True
    assert row["matches"][0]["book_count"] == 12
    assert row["matches"][0]["overlap_count"] == 2
    assert row["matches"][1]["subscribed"] is False
    assert row["matches"][1]["book_count"] == 4
    assert row["matches"][1]["overlap_count"] == 1
    assert row["already_subscribed"] is False
    assert row["subscribed_targets"][0]["asin"] == "B0SER_MAIN"

    merged_rows = _build_abs_import_rows(
        subscribed_series_asins={"B0SER_MAIN": 10},
        subscribed_book_asins={"B0BOOK1": 10},
        abs_series_cache=abs_cache,
        resolved_map=resolved_map,
        series_details=series_details,
        merged_source_map={"B0SER_OMNI": {"series_id": 10, "asin": "B0SER_MAIN", "name": "System Apocalypse"}},
    )
    assert merged_rows[0]["already_subscribed"] is True
    assert merged_rows[0]["matches"][1]["merged_into_series_id"] == 10
    assert merged_rows[0]["matches"][1]["merged_into_asin"] == "B0SER_MAIN"


def test_merge_scraped_series_deduplicates_and_prefers_real_release_dates():
    primary = ScrapedSeries(
        asin="B00DDXRG9E",
        name="Saga of Recluce",
        url="https://www.audible.com/series/x/B00DDXRG9E",
        books=[
            ScrapedBook(
                asin="B00DC2DJQK",
                title="The Magic of Recluce",
                position=1.0,
                release_date=datetime.date(2013, 7, 1),
                url="u1",
                image_url=None,
                editions=[ScrapedEdition(asin="B00DC2DJQK", title="The Magic of Recluce")],
            ),
            ScrapedBook(
                asin="B00H3N6HYA",
                title="The Order War",
                position=4.0,
                release_date=datetime.date(2013, 12, 9),
                url="u4",
                image_url=None,
                editions=[ScrapedEdition(asin="B00H3N6HYA", title="The Order War")],
            ),
        ],
    )
    extra1 = ScrapedSeries(
        asin="B09TQ3PVKG",
        name="The Saga of Recluce",
        url="https://www.audible.com/series/x/B09TQ3PVKG",
        books=[
            ScrapedBook(
                asin="B09TQ4J87Y",
                title="The Magic of Recluce",
                position=1.0,
                release_date=datetime.date(2200, 1, 1),
                url="u1-uk",
                image_url=None,
                editions=[ScrapedEdition(asin="B09TQ4J87Y", title="The Magic of Recluce")],
            ),
            ScrapedBook(
                asin="B00GGO61MA",
                title="The Magic Engineer",
                position=3.0,
                release_date=datetime.date(2013, 11, 11),
                url="u3",
                image_url=None,
                editions=[ScrapedEdition(asin="B00GGO61MA", title="The Magic Engineer")],
            ),
            ScrapedBook(
                asin="B00H3N6HYA",
                title="The Order War",
                position=4.0,
                release_date=datetime.date(2013, 12, 9),
                url="u4",
                image_url=None,
                editions=[ScrapedEdition(asin="B00H3N6HYA", title="The Order War")],
            ),
        ],
    )
    extra2 = ScrapedSeries(
        asin="B0EXTRA333",
        name="Recluce Extras",
        url="https://www.audible.com/series/x/B0EXTRA333",
        books=[
            ScrapedBook(
                asin="B0CRKDHNXB",
                title="From the Forest",
                position=23.0,
                release_date=datetime.date(2024, 2, 13),
                url="u23",
                image_url=None,
                editions=[ScrapedEdition(asin="B0CRKDHNXB", title="From the Forest")],
            ),
        ],
    )

    merged = merge_scraped_series(primary, [extra1, extra2])
    assert [b.position for b in merged.books] == [1.0, 3.0, 4.0, 23.0]
    assert merged.books[0].asin == "B00DC2DJQK"
    assert merged.books[0].release_date == datetime.date(2013, 7, 1)
    assert {ed.asin for ed in merged.books[0].editions} == {"B00DC2DJQK", "B09TQ4J87Y"}
    assert merged.books[1].asin == "B00GGO61MA"
    assert merged.books[3].asin == "B0CRKDHNXB"


def test_build_merge_candidates_groups_shared_asins_and_others(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()

    user = User(username="u1", password_hash="h")
    session.add(user)
    session.commit()

    s_target = Series(asin="B00DDXRG9E", name="Saga of Recluce", url="u1")
    s_overlap = Series(asin="B09TQ3PVKG", name="The Saga of Recluce", url="u2")
    s_unrelated = Series(asin="B0UNREL000", name="Unrelated Series", url="u3")
    session.add_all([s_target, s_overlap, s_unrelated])
    session.commit()

    session.add_all([
        Subscription(user_id=user.id, series_id=s_target.id),
        Subscription(user_id=user.id, series_id=s_overlap.id),
        Subscription(user_id=user.id, series_id=s_unrelated.id),
        Book(series_id=s_target.id, asin="B00H3N6HYA", title="The Order War", position=4.0, url="b4"),
        Book(series_id=s_overlap.id, asin="B00H3N6HYA", title="The Order War", position=4.0, url="b4"),
        Book(series_id=s_overlap.id, asin="B00GGO61MA", title="The Magic Engineer", position=3.0, url="b3"),
        Book(series_id=s_unrelated.id, asin="B0OTHER001", title="Other Book", position=1.0, url="bo1"),
    ])
    session.commit()

    with patch("app.main.DATA_DIR", tmp_path):
        suggested, others = _build_merge_candidates(session, user, s_target)

    assert len(suggested) == 1
    assert suggested[0]["id"] == s_overlap.id
    assert suggested[0]["shared_count"] == 1
    assert suggested[0]["new_count"] == 1
    assert len(others) == 1
    assert others[0]["id"] == s_unrelated.id

    html = templates.env.get_template("series_merge.html").render(
        request=SimpleNamespace(url=SimpleNamespace(path=f"/series/{s_target.id}/merge"), query_params={}),
        user=user,
        series=s_target,
        suggested=suggested,
        others=others,
        error=None,
    )
    assert "The Saga of Recluce" in html
    assert "1 shared book" in html
    assert "Show all other subscribed series (1)" in html
    session.close()


def test_split_series_source_prunes_books_and_resubscribes_with_status():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()

    user = User(username="u1", password_hash="h")
    session.add(user)
    session.commit()

    target = Series(asin="B01LX8RR84", name="The Green Ember", url="https://www.audible.com/series/x/B01LX8RR84")
    session.add(target)
    session.commit()
    session.add(Subscription(user_id=user.id, series_id=target.id))
    src = SeriesSource(series_id=target.id, asin="B07L1HXF4D", url="https://www.audible.com/series/x/B07L1HXF4D")
    session.add(src)
    b1 = Book(series_id=target.id, asin="B00T50R42I", title="The Green Ember", position=1.0, url="u1")
    b_split = Book(series_id=target.id, asin="B0OLDNAT01", title="Old Natalia", position=5.0, url="u5")
    session.add_all([b1, b_split])
    session.commit()
    session.add(UserBookStatus(user_id=user.id, book_id=b_split.id, acknowledged=True, in_library=True, matched_asin="B0OLDNAT01"))
    session.commit()

    scraped_target = ScrapedSeries(
        asin="B01LX8RR84",
        name="The Green Ember",
        url="https://www.audible.com/series/x/B01LX8RR84",
        books=[ScrapedBook(asin="B00T50R42I", title="The Green Ember", position=1.0, release_date=None, url="u1", image_url=None)],
    )
    scraped_split = ScrapedSeries(
        asin="B07L1HXF4D",
        name="Green Ember Old Natalia",
        url="https://www.audible.com/series/x/B07L1HXF4D",
        books=[ScrapedBook(asin="B0OLDNAT01", title="Old Natalia", position=5.0, release_date=None, url="u5", image_url=None)],
    )

    with patch("app.main.fetch_merged_series", return_value=scraped_target), \
         patch("app.main.fetch_series", return_value=scraped_split), \
         patch("app.main.reconcile_series_with_cached_asins"):
        split_series = _split_series_source(session, user, target, src)

    session.refresh(target)
    assert [b.asin for b in target.books] == ["B00T50R42I"]
    assert split_series is not None
    assert split_series.asin == "B07L1HXF4D"
    assert [b.asin for b in split_series.books] == ["B0OLDNAT01"]
    sub = session.query(Subscription).filter_by(user_id=user.id, series_id=split_series.id).first()
    assert sub is not None
    st = session.query(UserBookStatus).filter_by(user_id=user.id, book_id=split_series.books[0].id).first()
    assert st is not None and st.acknowledged is True and st.in_library is True
    session.close()


def test_build_abs_import_rows_computes_slot_grouped_completion_filters():
    abs_cache = [
        {"abs_series_id": "1", "name": "Missing Book 1 Only", "total_book_count": 2, "books": [{"asin": "B0B2US"}, {"asin": "B0B3US"}]},
        {"abs_series_id": "2", "name": "Has All Multi-Edition", "total_book_count": 2, "books": [{"asin": "B0B1UK"}, {"asin": "B0B2US"}]},
        {"abs_series_id": "3", "name": "Missing Book 1 And 3", "total_book_count": 1, "books": [{"asin": "B0B2US"}]},
    ]
    resolved_map = {
        "B0B2US": [{"series_asin": "B0SER1", "series_title": "S1", "series_url": "u1", "cover_image": None}],
        "B0B1UK": [{"series_asin": "B0SER2", "series_title": "S2", "series_url": "u2", "cover_image": None}],
    }
    # B0SER1: slots 1,2,3 (slot 1 has US+UK editions); row 1 owns 2,3 -> missing only 1
    # B0SER2: slots 1,2 (slot 1 has US+UK); row 2 owns 1(UK)+2 -> 0 missing
    series_details = {
        "B0SER1": {"slots": {"1": ["B0B1US", "B0B1UK"], "2": ["B0B2US"], "3": ["B0B3US"]}, "sequence_count": 3},
        "B0SER2": {"slots": {"1": ["B0B1US", "B0B1UK"], "2": ["B0B2US"]}, "sequence_count": 2},
    }
    rows = _build_abs_import_rows(
        subscribed_series_asins={},
        subscribed_book_asins={},
        abs_series_cache=abs_cache,
        resolved_map={
            "B0B2US": [{"series_asin": "B0SER1", "series_title": "S1", "series_url": "u1", "cover_image": None}],
            "B0B1UK": [{"series_asin": "B0SER2", "series_title": "S2", "series_url": "u2", "cover_image": None}],
        },
        series_details=series_details,
    )
    by_name = {r["abs_name"]: r for r in rows}

    r1 = by_name["Missing Book 1 Only"]
    assert r1["series_has_owned"] is True
    assert r1["series_needed_count"] == 1
    assert r1["series_missing_first"] is True
    assert r1["series_missing_only_first"] is True

    r2 = by_name["Has All Multi-Edition"]
    assert r2["series_has_owned"] is True
    assert r2["series_needed_count"] == 0
    assert r2["series_missing_first"] is False

    r3 = by_name["Missing Book 1 And 3"]
    assert r3["series_has_owned"] is True
    assert r3["series_needed_count"] == 2
    assert r3["series_missing_first"] is True
    assert r3["series_missing_only_first"] is False

    # Range bundle '1-3' shouldn't mark series as missing book 1 when 1, 2, 3 are owned
    bundle_rows = _build_abs_import_rows(
        subscribed_series_asins={},
        subscribed_book_asins={},
        abs_series_cache=[
            {
                "abs_series_id": "4",
                "name": "A Dream of Wings & Flame",
                "total_book_count": 3,
                "books": [{"asin": "B0B1"}, {"asin": "B0B2"}, {"asin": "B0B3"}],
            }
        ],
        resolved_map={"B0B1": [{"series_asin": "B0BD4", "series_title": "Wings", "series_url": "u", "cover_image": None}]},
        series_details={
            "B0BD4": {
                "slots": {"1": ["B0B1"], "2": ["B0B2"], "3": ["B0B3"], "1-3": ["B0BUNDLE"]},
                "sequence_count": 4,
            }
        },
    )
    assert bundle_rows[0]["series_needed_count"] == 0
    assert bundle_rows[0]["series_missing_first"] is False


def test_extract_sequence_for_series():
    assert ABSClient._extract_sequence_for_series("Age of Darkness", "Age of Darkness #0.5") == "0.5"
    assert ABSClient._extract_sequence_for_series("Age of Darkness", "Other #2, age of darkness #1") == "1"
    assert ABSClient._extract_sequence_for_series("Missing", "Other #2") is None
    assert ABSClient._extract_sequence_for_series("NoSeq", "NoSeq") is None
    assert ABSClient._extract_sequence_for_series("NoSeq", None) is None


def test_is_non_integer_sequence():
    from app.main import _is_non_integer_sequence

    assert _is_non_integer_sequence("0.5") is True
    assert _is_non_integer_sequence("1.5") is True
    assert _is_non_integer_sequence("1") is False
    assert _is_non_integer_sequence("1.0") is False
    assert _is_non_integer_sequence("") is False
    assert _is_non_integer_sequence(None) is False


def test_compute_slot_breakdown_dramatized_elsewhere_alt_and_missing():
    from app.main import _compute_slot_breakdown

    sd = {
        "slots": {
            "1": ["A1", "A1_ALT"],
            "1, Dramatized Adaptation": ["A1_GA"],
            "2": ["A2"],
            "2, Dramatized Adaptation, Part 1": ["A2_P1"],
            "2, Dramatized Adaptation, Part 2": ["A2_P2"],
            "3": ["A3"],
        },
        "sequence_count": 6,
    }
    sb = _compute_slot_breakdown(
        sd,
        row_asins={"A1", "A1_GA", "A2"},
        all_owned={"A1", "A1_GA", "A2", "A3"},
        asin_to_series_info={"A3": [{"abs_series_id": "other-id", "name": "Other ABS"}]},
    )
    # 5 normalized slots: "1" (collapses standalone Dramatized), "2", "2 ... Part 1", "2 ... Part 2", "3"
    assert sb["slot_count"] == 5
    assert sb["matched_slots"] == 2
    assert sb["extra_editions"] == 1
    assert sb["elsewhere_slots"] == 1
    assert sb["elsewhere_details"] == [
        {"slot": "3", "asins": ["A3"], "locations": [{"abs_series_id": "other-id", "name": "Other ABS"}]}
    ]
    assert len(sb["unmatched_slots"]) == 2
    assert {u["slot"] for u in sb["unmatched_slots"]} == {
        "2, Dramatized Adaptation, Part 1",
        "2, Dramatized Adaptation, Part 2",
    }


def test_build_abs_import_rows_relationships_novellas_misassigned_and_dismissed():
    abs_series_cache = [
        {
            "abs_series_id": "parent",
            "name": "Umbrella",
            "total_book_count": 5,
            "books": [
                {"asin": "P1", "title": "P1", "sequence": "1"},
                {"asin": "P2", "title": "P2", "sequence": "2"},
                {"asin": "P3", "title": "P3", "sequence": "3"},
                {"asin": "P4", "title": "P4", "sequence": "4"},
                {"asin": "P5", "title": "P5", "sequence": "5"},
            ],
        },
        {
            "abs_series_id": "child",
            "name": "Sub",
            "total_book_count": 2,
            "books": [
                {"asin": "P1", "title": "P1", "sequence": "1"},
                {"asin": "P2", "title": "P2", "sequence": "2"},
            ],
        },
        {
            "abs_series_id": "dark",
            "name": "Age of Darkness",
            "total_book_count": 4,
            "books": [
                {"asin": "D05", "title": "Of Gods and Men", "sequence": "0.5"},
                {"asin": "D1", "title": "Battlemage", "sequence": "1"},
                {"asin": "D2", "title": "Bloodmage", "sequence": "2"},
                {"asin": "D3", "title": "Chaosmage", "sequence": "3"},
            ],
        },
        {
            "abs_series_id": "multi",
            "name": "Multi Perfect",
            "total_book_count": 2,
            "books": [
                {"asin": "M1", "title": "M1", "sequence": "1"},
                {"asin": "M2", "title": "M2", "sequence": "2"},
            ],
        },
        {
            "abs_series_id": "z0",
            "name": "Zer0es",
            "total_book_count": 2,
            "books": [
                {"asin": "ZW1", "title": "Zeroes", "sequence": "1"},
                {"asin": "ZW2", "title": "Invasive", "sequence": "2"},
            ],
        },
        {
            "abs_series_id": "z1",
            "name": "Zeroes",
            "total_book_count": 3,
            "books": [
                {"asin": "ZS1", "title": "Zeroes", "sequence": "1"},
                {"asin": "ZS2", "title": "Swarm", "sequence": "2"},
                {"asin": "ZW1", "title": "Zeroes", "sequence": "3"},
            ],
        },
    ]
    resolved_map = {
        "D1": [{"series_asin": "SDARK", "series_title": "Age of Darkness", "series_url": "u", "cover_image": None}],
        "M1": [{"series_asin": "SM1", "series_title": "Series One", "series_url": "u1", "cover_image": None}],
        "M2": [{"series_asin": "SM2", "series_title": "Series Two", "series_url": "u2", "cover_image": None}],
        "ZW1": [{"series_asin": "SZ0", "series_title": "Zer0es", "series_url": "uz0", "cover_image": None}],
        "ZS1": [{"series_asin": "SZ1", "series_title": "Zeroes", "series_url": "uz1", "cover_image": None}],
    }
    series_details = {
        "SDARK": {"child_asins": ["D1", "D2", "D3"], "slots": {"1": ["D1"], "2": ["D2"], "3": ["D3"]}, "sequence_count": 3},
        "SM1": {"child_asins": ["M1"], "slots": {"1": ["M1"]}, "sequence_count": 1},
        "SM2": {"child_asins": ["M2"], "slots": {"1": ["M2"]}, "sequence_count": 1},
        "SZ0": {"child_asins": ["ZW1", "ZW2"], "slots": {"1": ["ZW1"], "2": ["ZW2"]}, "sequence_count": 2},
        "SZ1": {"child_asins": ["ZS1", "ZS2"], "slots": {"1": ["ZS1"], "2": ["ZS2"]}, "sequence_count": 2},
    }

    rows = _build_abs_import_rows(
        subscribed_series_asins={},
        subscribed_book_asins={},
        abs_series_cache=abs_series_cache,
        resolved_map=resolved_map,
        series_details=series_details,
        dismissed_ids={"multi"},
    )
    by_id = {r["abs_series_id"]: r for r in rows}

    assert [s["abs_series_id"] for s in by_id["parent"]["sub_abs_series"]] == ["child"]
    assert by_id["parent"]["sub_covered_count"] == 2
    assert [p["abs_series_id"] for p in by_id["child"]["parent_abs_series"]] == ["parent"]

    assert by_id["dark"]["unmatched_asin_count"] == 0
    assert [b["asin"] for b in by_id["dark"]["optional_unmatched_books"]] == ["D05"]
    assert by_id["dark"]["is_perfect_match"] is True

    assert by_id["multi"]["is_perfect_match"] is True
    assert by_id["multi"]["dismissed"] is True

    z0_match_under_z1 = next(m for m in by_id["z1"]["matches"] if m["series_asin"] == "SZ0")
    assert z0_match_under_z1["likely_misassigned"]["abs_series_id"] == "z0"
    assert z0_match_under_z1["likely_misassigned"]["overlap_count"] == 2


def test_multi_match_does_not_mix_needed_count_and_missing_first():
    rows = _build_abs_import_rows(
        subscribed_series_asins={},
        subscribed_book_asins={},
        abs_series_cache=[
            {
                "abs_series_id": "bc",
                "name": "Blandings Castle",
                "total_book_count": 2,
                "books": [{"asin": "UF1"}, {"asin": "BC2"}],
            }
        ],
        resolved_map={
            "UF1": [{"series_asin": "SUF", "series_title": "Uncle Fred", "series_url": "u1", "cover_image": None}],
            "BC2": [{"series_asin": "SBC", "series_title": "Blandings Castle", "series_url": "u2", "cover_image": None}],
        },
        series_details={
            "SUF": {"child_asins": ["UF1", "UF2"], "slots": {"1": ["UF1"], "2": ["UF2"]}, "sequence_count": 2},
            "SBC": {"child_asins": ["BC1", "BC2", "BC3", "BC4"], "slots": {"1": ["BC1"], "2": ["BC2"], "3": ["BC3"], "4": ["BC4"]}, "sequence_count": 4},
        },
    )
    row = rows[0]
    assert row["series_needed_count"] == 1
    assert row["series_missing_first"] is False
    assert row["series_missing_only_first"] is False


def test_compute_slot_breakdown_skips_unowned_redundant_range_bundles():
    from app.main import _compute_slot_breakdown

    # Mirrors Dark Dungeon Realm (B09BMZJSJN): 0.5 owned in row, 2 owned elsewhere, 1 missing, 1-2 unowned bundle.
    sd = {
        "slots": {
            "0.5": ["B0P"],
            "1": ["B01"],
            "2": ["B02"],
            "1-2": ["B0BUNDLE"],
        },
        "sequence_count": 4,
    }
    sb = _compute_slot_breakdown(sd, row_asins={"B0P"}, all_owned={"B0P", "B02"})
    assert sb["slot_count"] == 3
    assert sb["matched_slots"] == 1
    assert sb["elsewhere_slots"] == 1
    assert sb["unmatched_slots"] == [{"slot": "1", "asins": ["B01"]}]
    assert sb["optional_unmatched_slots"] == []

    # Unowned bundle covering positions with NO individual single slots is still shown as missing.
    sd_standalone_bundle = {
        "slots": {"1": ["B01"], "2-3": ["B0B23"]},
        "sequence_count": 2,
    }
    sb2 = _compute_slot_breakdown(sd_standalone_bundle, row_asins={"B01"}, all_owned={"B01"})
    assert sb2["slot_count"] == 2
    assert sb2["matched_slots"] == 1
    assert sb2["unmatched_slots"] == [{"slot": "2-3", "asins": ["B0B23"]}]

    # Owned omnibus bundle covering single slots satisfies those slots (they are not reported missing).
    sd_owned_bundle = {
        "slots": {"1": ["B01"], "2": ["B02"], "3": ["B03"], "1-2": ["B0B12"]},
        "sequence_count": 4,
    }
    sb3 = _compute_slot_breakdown(sd_owned_bundle, row_asins={"B0B12"}, all_owned={"B0B12"})
    assert sb3["slot_count"] == 2
    assert sb3["matched_slots"] == 1
    assert sb3["elsewhere_slots"] == 0
    assert sb3["unmatched_slots"] == [{"slot": "3", "asins": ["B03"]}]
