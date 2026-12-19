from unittest.mock import MagicMock, patch

from app.scraper import _parse_omnibus_range, _parse_sequence, fetch_series_via_api


def test_omnibus_range_fallback_gives_start_position():
    seq = "1-2"
    assert _parse_sequence(seq) is None
    rng = _parse_omnibus_range(seq, "Legend of the Arch Magus: Publisher's Pack", None)
    assert rng == (1.0, 2.0)


def test_unabsorbed_omnibus_packs_keep_start_position():
    series_asin = "B086WJH5VT"
    parent_resp = MagicMock()
    parent_resp.status_code = 200
    parent_resp.raise_for_status = MagicMock()
    parent_resp.json.return_value = {
        "product": {
            "asin": series_asin,
            "title": "Legend of the Arch Magus",
            "relationships": [
                {"asin": "1774242877", "relationship_type": "series", "relationship_to_product": "child", "sequence": "1-2"},
                {"asin": "1774245116", "relationship_type": "series", "relationship_to_product": "child", "sequence": "3-4"},
                {"asin": "B0FINALE15", "relationship_type": "series", "relationship_to_product": "child", "sequence": "15"},
            ],
        }
    }

    batch_resp = MagicMock()
    batch_resp.status_code = 200
    batch_resp.raise_for_status = MagicMock()
    batch_resp.json.return_value = {
        "products": [
            {"asin": "1774242877", "title": "Legend of the Arch Magus: Publisher's Pack", "release_date": "2020-04-14", "format_type": "unabridged"},
            {"asin": "1774245116", "title": "Legend of the Arch Magus: Publisher's Pack 2", "release_date": "2020-09-15", "format_type": "unabridged"},
            {"asin": "B0FINALE15", "title": "Before the Finale", "release_date": "2026-12-15", "format_type": "unabridged"},
        ]
    }

    mock_client = MagicMock()
    mock_client.get.side_effect = [parent_resp, batch_resp]
    mock_client.__enter__.return_value = mock_client

    with patch("app.scraper.httpx.Client", return_value=mock_client):
        scraped = fetch_series_via_api(series_asin, f"https://www.audible.com/series/{series_asin}")

    by_asin = {b.asin: b for b in scraped.books}
    assert by_asin["1774242877"].position == 1.0
    assert by_asin["1774245116"].position == 3.0
    assert by_asin["B0FINALE15"].position == 15.0
