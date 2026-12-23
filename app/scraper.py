# Audible's Catalog API (/1.0/catalog/products) provides structured series
# relationships and child book metadata. Series data is fetched directly via
# the Catalog API, with multi-market deduplication favoring canonical US editions
# and proper handling for upcoming/Date TBD placeholder releases.
# Plain-text series search uses the Catalog API too, falling back to Audible's
# search page via curl if the API search fails or finds nothing.

import datetime
import logging
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field

from bs4 import BeautifulSoup
import httpx

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

ASIN_RE = re.compile(r"/([A-Z0-9]{10})(?:[/?]|$)")

_STATUS_MARKER = "__HTTP_STATUS__"


class SeriesPageError(Exception):
    pass


def _curl_get(url: str, params: dict[str, str] | None = None) -> str:
    # Audible's WAF blocks plain httpx requests (confirmed: identical requests via
    # curl succeed, via httpx/curl_cffi with full Chrome TLS impersonation still get
    # a 503 — this isn't a simple TLS/JA3 fingerprint thing). Shelling out to the
    # actual curl binary reliably works, so that's what both scraping paths use.
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    try:
        result = subprocess.run(
            [
                "curl", "-sL",
                "-A", USER_AGENT,
                "--max-time", "25",
                "-w", f"\n{_STATUS_MARKER}%{{http_code}}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise SeriesPageError(f"Request to Audible timed out: {url}") from exc

    if result.returncode != 0:
        raise SeriesPageError(f"curl failed ({result.returncode}) fetching {url}: {result.stderr.strip()}")

    body, _, status = result.stdout.rpartition(_STATUS_MARKER)
    if not status.strip().startswith("2"):
        raise SeriesPageError(f"Audible returned HTTP {status.strip()} for {url}")

    return body


@dataclass
class ScrapedEdition:
    asin: str
    title: str
    sku: str | None = None
    format_type: str | None = None
    is_primary: bool = False


@dataclass
class ScrapedBook:
    asin: str
    title: str
    position: float | None
    release_date: datetime.date | None
    url: str
    image_url: str | None
    editions: list[ScrapedEdition] = field(default_factory=list)


@dataclass
class ScrapedSeries:
    asin: str
    name: str
    url: str
    books: list[ScrapedBook]


@dataclass
class SeriesSearchResult:
    asin: str
    name: str
    url: str
    author: str | None
    sample_title: str
    book_count: int | None = None


def extract_series_asin(url_or_asin: str) -> str:
    candidate = url_or_asin.strip()
    if re.fullmatch(r"[A-Z0-9]{10}", candidate):
        return candidate
    match = re.search(r"/series/(?:[^/]+/)?([A-Z0-9]{10})", candidate)
    if match:
        return match.group(1)
    raise SeriesPageError(f"Could not find a series ASIN in: {url_or_asin!r}")


def _series_url(asin: str) -> str:
    return f"https://www.audible.com/series/x/{asin}"


def _is_us_edition(prod: dict) -> bool:
    # 1. Direct Audible Catalog API rights check
    if prod.get("is_world_rights") is True:
        return True
    regions = prod.get("distribution_rights_region")
    if regions is not None:
        return "US" in regions

    # 2. Heuristic fallback based on SKU and publisher
    sku = prod.get("sku") or ""
    pub = (prod.get("publisher_name") or "").lower()
    if any(sku.endswith(m) for m in ("UK", "AU", "CA", "DE", "FR")):
        return False
    if re.search(r"_[A-Z]{2,3}(UK|AU|CA|DE|FR)_", sku):
        return False
    if any(fp in sku for fp in ("_HODD_", "_HBGA_", "_WFHO_", "_BLND_", "_ORIO_", "_QUER_", "_HOWE_")):
        return False
    if any(fp in pub for fp in (
        "hodder", "bolinda", "w.f. howes", "wf howes", "howes", "orion", "quercus",
        "little, brown audio", "little, brown book group", "time warner", "pan macmillan",
    )):
        return False
    return True


def _classify_edition(prod: dict) -> str:
    title = (prod.get("title") or "").lower()
    subtitle = (prod.get("subtitle") or "").lower()
    full_text = f"{title} {subtitle}"
    if any(term in full_text for term in ("dramatized", "graphicaudio", "graphic audio", "soundtrack")):
        return "dramatized"
    if "booktrack" in full_text:
        return "booktrack"
    if any(term in full_text for term in ("box set", "boxed set", "omnibus", "collection")) or re.search(r"books?\s*\d+\s*[-–—to]+\s*\d+", full_text):
        return "box_set"
    if "abridged" in full_text and "unabridged" not in full_text:
        return "abridged"
    if not _is_us_edition(prod):
        return "foreign"
    return "standard"


def _parse_omnibus_range(*texts: str | None) -> tuple[float, float] | None:
    for text in texts:
        if not text:
            continue
        s = str(text).strip()
        # 1. 'books 1-3' or 'books 1 to 3'
        m1 = re.search(r"books?\s*(\d+(?:\.\d+)?)\s*(?:[-–—]|\bto\b)\s*(\d+(?:\.\d+)?)", s, re.IGNORECASE)
        if m1:
            try:
                st, en = float(m1.group(1)), float(m1.group(2))
                if st < en:
                    return st, en
            except ValueError:
                pass
        # 2. Direct sequence range like '1-3', '1 - 3', '1 to 3', '1-3 (Omnibus)'
        m2 = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:[-–—]|\bto\b)\s*(\d+(?:\.\d+)?)\b", s, re.IGNORECASE)
        if m2:
            try:
                st, en = float(m2.group(1)), float(m2.group(2))
                if st < en and (en - st) >= 1:
                    return st, en
            except ValueError:
                pass
        # 3. 'Book 1, 2, 3' or 'Books 1, 2 and 3' or sequence '1, 2, 3'
        m3 = re.search(r"(?:books?\s*)?(\d+)(?:\s*,\s*\d+)+\s*(?:,|and|\s)+\s*(\d+)", s, re.IGNORECASE)
        if m3:
            try:
                st, en = float(m3.group(1)), float(m3.group(2))
                if st < en:
                    return st, en
            except ValueError:
                pass
    return None


def _parse_sequence(seq_str: str | None) -> float | None:
    if not seq_str:
        return None
    s = str(seq_str).strip()
    if _parse_omnibus_range(s):
        return None
    s_clean = re.sub(r"^(?:book|volume|episode|part|#)\s*", "", s, flags=re.IGNORECASE).strip()
    try:
        return float(s_clean)
    except ValueError:
        pass
    m = re.match(r"^(\d+(?:\.\d+)?)", s_clean)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return None


def _norm_title_for_group(title: str, series_name: str = "") -> str:
    # 1. Strip bracketed / parenthetical expressions (e.g. (Dramatized Adaptation), [Booktrack Edition])
    t = re.sub(r"[\(\[\{].*?[\)\]\}]", "", title)
    # 2. Strip leading series name prefix (e.g. "Warlock Holmes: The Finality Problem" -> "The Finality Problem")
    if series_name:
        s_pat = re.escape(series_name.strip()) + r"[:\s—\-]+"
        t = re.sub(f"^{s_pat}", "", t, flags=re.IGNORECASE)
    # 3. Strip subtitles after colon, em-dash, or hyphen-space
    t = t.split(":")[0].split("—")[0].split(" - ")[0].strip().lower()
    cleaned = re.sub(r"[^a-z0-9]", "", t)
    return cleaned or re.sub(r"[^a-z0-9]", "", title.lower())


def fetch_series_via_api(series_asin: str, fallback_url: str) -> ScrapedSeries:
    url = f"https://api.audible.com/1.0/catalog/products/{series_asin}"
    params = {"response_groups": "product_attrs,product_desc,relationships"}
    headers = {"User-Agent": USER_AGENT}
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url, params=params, headers=headers)
            if resp.status_code != 200:
                raise SeriesPageError(f"Audible API returned HTTP {resp.status_code} for series {series_asin}")
            data = resp.json().get("product", {})

            series_name = data.get("title") or "Unknown series"
            relationships = data.get("relationships", []) or []
            series_rels = [
                r for r in relationships
                if r.get("relationship_type") == "series" and r.get("asin")
            ]
            if not series_rels:
                raise SeriesPageError(f"No series relationships found in Audible API for series {series_asin}")

            child_asins = list(dict.fromkeys(r["asin"] for r in series_rels))
            products_by_asin: dict[str, dict] = {}
            for i in range(0, len(child_asins), 50):
                chunk = child_asins[i : i + 50]
                chunk_products = None
                last_err = None
                for attempt in range(3):
                    try:
                        p_resp = client.get(
                            "https://api.audible.com/1.0/catalog/products",
                            params={
                                "asins": ",".join(chunk),
                                "response_groups": "product_attrs,product_desc,contributors,media,sku,rights",
                            },
                            headers=headers,
                        )
                        if p_resp.status_code == 200:
                            chunk_products = p_resp.json().get("products", [])
                            break
                        elif p_resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                            time.sleep(1 * (attempt + 1))
                            continue
                        else:
                            last_err = f"HTTP {p_resp.status_code}"
                    except Exception as chunk_exc:
                        last_err = str(chunk_exc)
                        if attempt < 2:
                            time.sleep(1 * (attempt + 1))
                            continue

                if chunk_products is None:
                    raise SeriesPageError(
                        f"Failed to fetch product chunk for series {series_asin}: {last_err or 'unknown error'}"
                    )

                for p in chunk_products:
                    products_by_asin[p["asin"]] = p

        # Group candidate child products into series slots.
        # A slot represents a single book entry / position in the series, which can hold
        # multiple editions (e.g. US edition, UK edition, GraphicAudio, Booktrack).
        slots: dict[tuple, list[tuple[dict, dict]]] = {}
        for r_item in series_rels:
            asin = r_item["asin"]
            p = products_by_asin.get(asin, {})
            pos = _parse_sequence(r_item.get("sequence"))
            title = p.get("title") or asin
            norm = _norm_title_for_group(title, series_name)

            if pos is not None:
                slot_key = ("pos", pos)
            else:
                slot_key = ("title", norm)

            slots.setdefault(slot_key, []).append((r_item, p))

        # Check for omnibus / box sets that span multiple positions and attach to covered slots.
        # Only unnumbered or range-sequenced box sets (sequence like "1-3" or None) should be
        # absorbed across slots; products with a single concrete position in the series (e.g. sequence "1", "2")
        # represent distinct entries/volumes in this series and must not span across other positions.
        omnibus_asins_absorbed = set()
        for r_item in series_rels:
            if _parse_sequence(r_item.get("sequence")) is not None:
                continue
            asin = r_item["asin"]
            p = products_by_asin.get(asin, {})
            rng = _parse_omnibus_range(r_item.get("sequence"), p.get("title"), p.get("subtitle"))
            if rng:
                start, end = rng
                covered_slots = [
                    slot_key for slot_key in slots.keys()
                    if slot_key[0] == "pos" and start <= slot_key[1] <= end
                ]
                if covered_slots:
                    omnibus_asins_absorbed.add(asin)
                    for slot_key in covered_slots:
                        items = slots[slot_key]
                        if not any(it_r["asin"] == asin for it_r, _ in items):
                            items.append((r_item, p))

        # Remove standalone unnumbered slots that were just absorbed omnibuses
        if omnibus_asins_absorbed:
            to_delete = [
                slot_key for slot_key, items in slots.items()
                if slot_key[0] == "title" and len(items) == 1 and items[0][0]["asin"] in omnibus_asins_absorbed
            ]
            for k in to_delete:
                del slots[k]

        books: list[ScrapedBook] = []
        for slot_key, group in slots.items():
            def _candidate_rank(item):
                rel, prod = item
                sku = prod.get("sku") or rel.get("sku") or ""
                is_placeholder = sku.startswith("PL_HLDR") or prod.get("release_date") == "2200-01-01"
                f = _classify_edition(prod)
                return (
                    is_placeholder,
                    f == "box_set",
                    not _is_us_edition(prod),
                    f in ("dramatized", "booktrack", "abridged"),
                    rel["asin"],
                )

            group.sort(key=_candidate_rank)
            best_rel, best_prod = group[0]
            asin = best_rel["asin"]
            title = best_prod.get("title") or asin
            position = slot_key[1] if slot_key[0] == "pos" else _parse_sequence(best_rel.get("sequence"))
            sku = best_prod.get("sku") or ""
            raw_date = best_prod.get("release_date")

            if raw_date == "2200-01-01" or sku.startswith("PL_HLDR"):
                release_date = None
                book_url = fallback_url
            elif raw_date:
                try:
                    release_date = datetime.date.fromisoformat(raw_date)
                except ValueError:
                    release_date = None
                book_url = f"https://www.audible.com/pd/{asin}"
            else:
                release_date = None
                book_url = f"https://www.audible.com/pd/{asin}"

            images = best_prod.get("product_images", {}) or {}
            image_url = images.get("500") or images.get("120")

            editions = []
            seen_edition_asins = set()
            for idx, (item_rel, item_prod) in enumerate(group):
                ed_asin = item_rel["asin"]
                if ed_asin not in seen_edition_asins:
                    seen_edition_asins.add(ed_asin)
                    editions.append(
                        ScrapedEdition(
                            asin=ed_asin,
                            title=item_prod.get("title") or ed_asin,
                            sku=item_prod.get("sku"),
                            format_type=_classify_edition(item_prod),
                            is_primary=(idx == 0),
                        )
                    )

            books.append(
                ScrapedBook(
                    asin=asin,
                    title=title,
                    position=position,
                    release_date=release_date,
                    url=book_url,
                    image_url=image_url,
                    editions=editions,
                )
            )

        books.sort(
            key=lambda b: (
                b.position if b.position is not None else 9999,
                b.release_date or datetime.date.max,
                b.title,
            )
        )
        if not books:
            raise SeriesPageError(f"No books found in Audible API for series {series_asin}")

        return ScrapedSeries(
            asin=series_asin, name=series_name, url=fallback_url, books=books
        )
    except SeriesPageError:
        raise
    except Exception as e:
        logger.warning("Audible API series lookup failed for %s: %s", series_asin, e)
        raise SeriesPageError(f"Audible API series lookup failed for {series_asin}: {e}") from e


def fetch_series(url_or_asin: str) -> ScrapedSeries:
    asin = extract_series_asin(url_or_asin)
    url = url_or_asin if url_or_asin.startswith("http") else _series_url(asin)
    return fetch_series_via_api(asin, fallback_url=url)


def _is_real_release_date(release_date: datetime.date | None) -> bool:
    return release_date is not None and release_date.year < 2100


def merge_scraped_series(primary: ScrapedSeries, extras: list[ScrapedSeries]) -> ScrapedSeries:
    """Merge books from secondary Audible series into primary, deduplicating by
    ASIN/edition ASIN or matching (position, normalized title) and preferring
    real release dates over 2200-01-01 placeholders."""
    if not extras:
        return primary

    merged: list[ScrapedBook] = []
    by_asin: dict[str, int] = {}
    by_slot: dict[tuple[float, str], int] = {}

    def _register(idx: int, book: ScrapedBook) -> None:
        by_asin[book.asin.upper()] = idx
        for ed in book.editions:
            if ed.asin:
                by_asin[ed.asin.upper()] = idx
        if book.position is not None:
            norm = _norm_title_for_group(book.title)
            if norm:
                by_slot[(book.position, norm)] = idx

    for source in (primary, *extras):
        for b in source.books:
            cand_asins = {b.asin.upper()} | {ed.asin.upper() for ed in b.editions if ed.asin}
            match_idx = next((by_asin[a] for a in cand_asins if a in by_asin), None)
            if match_idx is None and b.position is not None:
                norm = _norm_title_for_group(b.title)
                if norm:
                    match_idx = by_slot.get((b.position, norm))

            if match_idx is None:
                idx = len(merged)
                merged.append(
                    ScrapedBook(
                        asin=b.asin,
                        title=b.title,
                        position=b.position,
                        release_date=b.release_date,
                        url=b.url,
                        image_url=b.image_url,
                        editions=list(b.editions),
                    )
                )
                _register(idx, merged[idx])
            else:
                existing = merged[match_idx]
                seen_ed = {ed.asin.upper() for ed in existing.editions if ed.asin}
                for ed in b.editions:
                    if ed.asin and ed.asin.upper() not in seen_ed:
                        existing.editions.append(ed)
                        seen_ed.add(ed.asin.upper())
                if not _is_real_release_date(existing.release_date) and _is_real_release_date(b.release_date):
                    existing.asin = b.asin
                    existing.title = b.title
                    existing.release_date = b.release_date
                    existing.url = b.url
                    existing.image_url = b.image_url or existing.image_url
                _register(match_idx, existing)

    merged.sort(key=lambda b: (b.position is None, b.position if b.position is not None else 0.0, b.title.lower()))
    return ScrapedSeries(asin=primary.asin, name=primary.name, url=primary.url, books=merged)


def fetch_merged_series(primary_url_or_asin: str, extra_asins: list[str] | None = None) -> ScrapedSeries:
    primary = fetch_series(primary_url_or_asin)
    extras: list[ScrapedSeries] = []
    seen = {primary.asin.upper()}
    for extra in extra_asins or []:
        e_asin = extract_series_asin(extra)
        if e_asin in seen:
            continue
        seen.add(e_asin)
        extras.append(fetch_series(_series_url(e_asin)))
    return merge_scraped_series(primary, extras)


def _name_from_slug(slug: str) -> str:
    words = slug.split("-")
    if words and words[-1].lower() == "audiobooks":
        words = words[:-1]
    return " ".join(words)


FOREIGN_EDITION_HINTS = (
    "french", "german", "spanish", "italian", "portuguese", "japanese",
    "korean", "chinese", "russian", "polish", "dutch", "edition",
)


def _normalize_for_match(name: str) -> str:
    name = name.lower().replace("'", "")
    name = re.sub(r"[^a-z0-9 ]", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def find_best_match(target_name: str, results: list[SeriesSearchResult]) -> SeriesSearchResult | None:
    """Picks the most likely match for a plain-text series/book name out of a set of
    search results. Returns None when nothing matches confidently or multiple
    equally-ranked candidates tie (ambiguous), rather than guessing wrong."""
    target_norm = _normalize_for_match(target_name)
    candidates = []
    for result in results:
        result_norm = _normalize_for_match(result.name)
        is_foreign = any(hint in result_norm for hint in FOREIGN_EDITION_HINTS)
        target_is_foreign = any(hint in target_norm for hint in FOREIGN_EDITION_HINTS)
        if is_foreign and not target_is_foreign:
            continue
        if result_norm == target_norm:
            candidates.append((0, result))
        elif target_norm in result_norm or result_norm in target_norm:
            candidates.append((1, result))

    if not candidates:
        return None

    candidates.sort(key=lambda pair: (pair[0], len(pair[1].name)))
    best_rank = candidates[0][0]
    tied = [result for rank, result in candidates if rank == best_rank]
    return tied[0] if len(tied) == 1 else None


def _enrich_search_results(results: dict[str, SeriesSearchResult]) -> None:
    """Fills in canonical series name, book count and authors from the catalog API.
    Best-effort: a failure here leaves the results as they were."""
    if not results:
        return
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(
                "https://api.audible.com/1.0/catalog/products",
                params={
                    "asins": ",".join(results.keys()),
                    "response_groups": "relationships,product_desc,contributors",
                },
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code != 200:
                return
            for p in resp.json().get("products", []):
                p_asin = p.get("asin")
                if p_asin not in results:
                    continue
                if p.get("title"):
                    results[p_asin].name = p.get("title")
                rels = [
                    r for r in p.get("relationships", []) or []
                    if r.get("relationship_type") == "series"
                ]
                if rels:
                    results[p_asin].book_count = len(rels)
                authors = [a.get("name") for a in p.get("authors", []) or [] if a.get("name")]
                if authors:
                    results[p_asin].author = ", ".join(authors)
    except Exception as exc:
        logger.warning("Failed to prefetch series metadata for search results: %s", exc)


def _search_series_via_api(query: str) -> dict[str, SeriesSearchResult]:
    """Keyword search against the catalog API. Unlike the HTML search page, this is
    not blocked by Audible's WAF for datacenter/VPS IPs. Each matching book carries
    the series it belongs to, so series are collected from the hits."""
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                "https://api.audible.com/1.0/catalog/products",
                params={
                    "keywords": query,
                    "num_results": "50",
                    "products_sort_by": "Relevance",
                    # product_desc is what populates the book title field.
                    "response_groups": "series,contributors,product_desc",
                },
                headers={"User-Agent": USER_AGENT},
            )
    except httpx.HTTPError as exc:
        raise SeriesPageError(f"Audible API search request failed: {exc}") from exc
    if resp.status_code != 200:
        raise SeriesPageError(f"Audible API search returned HTTP {resp.status_code}")

    results: dict[str, SeriesSearchResult] = {}
    for product in resp.json().get("products", []) or []:
        for entry in product.get("series") or []:
            series_asin = entry.get("asin")
            if not series_asin or series_asin in results:
                continue
            authors = [a.get("name") for a in product.get("authors") or [] if a.get("name")]
            results[series_asin] = SeriesSearchResult(
                asin=series_asin,
                name=entry.get("title") or series_asin,
                url=_series_url(series_asin),
                author=", ".join(authors) or None,
                sample_title=product.get("title") or "",
            )
    return results


def _search_series_via_html(query: str) -> dict[str, SeriesSearchResult]:
    html = _curl_get("https://www.audible.com/search", params={"keywords": query})
    soup = BeautifulSoup(html, "html.parser")

    results: dict[str, SeriesSearchResult] = {}
    for item in soup.select("li.productListItem"):
        series_link = item.select_one('a[href*="/series/"]')
        if series_link is None:
            continue
        href = series_link["href"].split("?")[0]
        match = re.search(r"/series/([^/]+)/([A-Z0-9]{10})", href)
        if not match:
            continue
        slug, series_asin = match.groups()
        if series_asin in results:
            continue

        author = None
        author_item = item.select_one("li.authorLabel")
        if author_item:
            author_text = author_item.get_text(" ", strip=True)
            author = re.sub(r"^By:\s*", "", author_text)
            author = re.sub(r"\s*,\s*", ", ", author).strip()
        elif item.select_one('a[href*="/author/"]'):
            author = item.select_one('a[href*="/author/"]').get_text(strip=True)

        results[series_asin] = SeriesSearchResult(
            asin=series_asin,
            name=_name_from_slug(slug),
            url=f"https://www.audible.com{href}",
            author=author,
            sample_title=item.get("aria-label", "").strip(),
        )
    return results


def search_series(query: str) -> list[SeriesSearchResult]:
    # The catalog API is primary: it needs no HTML parsing and isn't WAF-blocked from
    # datacenter IPs. The HTML search page (via curl) is kept as a fallback only when
    # the API call itself fails; an API search that simply finds nothing is a real
    # empty result, not a reason to hit the (possibly blocked) website.
    try:
        results = _search_series_via_api(query)
    except SeriesPageError as exc:
        logger.warning("Audible API search failed, falling back to HTML search: %s", exc)
        results = _search_series_via_html(query)

    _enrich_search_results(results)
    return list(results.values())


def lookup_series_for_asins(asins: list[str]) -> dict[str, list[dict]]:
    """Batch-resolve book ASINs to Audible series metadata via /1.0/catalog/products."""
    unique_asins = list(dict.fromkeys(a.strip().upper() for a in asins if a and a.strip()))
    if not unique_asins:
        return {}

    resolved: dict[str, list[dict]] = {}
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(timeout=20.0) as client:
        for i in range(0, len(unique_asins), 50):
            chunk = unique_asins[i : i + 50]
            try:
                resp = client.get(
                    "https://api.audible.com/1.0/catalog/products",
                    params={
                        "asins": ",".join(chunk),
                        "response_groups": "series,media,product_attrs",
                    },
                    headers=headers,
                )
                if resp.status_code != 200:
                    logger.warning("Audible catalog lookup returned HTTP %s", resp.status_code)
                    continue
                for p in resp.json().get("products", []):
                    p_asin = (p.get("asin") or "").strip().upper()
                    if not p_asin:
                        continue
                    images = p.get("product_images") or {}
                    cover = images.get("500") or images.get("1000") or next(iter(images.values()), None)
                    entries = []
                    for s in p.get("series") or []:
                        s_asin = (s.get("asin") or "").strip().upper()
                        if not s_asin:
                            continue
                        entries.append(
                            {
                                "series_asin": s_asin,
                                "series_title": s.get("title") or s_asin,
                                "series_url": _series_url(s_asin),
                                "cover_image": cover,
                            }
                        )
                    if entries:
                        resolved[p_asin] = entries
            except Exception as exc:
                logger.warning("Failed batch Audible series lookup for chunk: %s", exc)

    return resolved


def lookup_series_details(series_asins: list[str]) -> dict[str, dict]:
    """Batch-lookup Audible series relationships (child book ASINs and counts)
    for up to 50 series ASINs per request."""
    unique_asins = list(dict.fromkeys(a.strip().upper() for a in series_asins if a and a.strip()))
    if not unique_asins:
        return {}

    details: dict[str, dict] = {}
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(timeout=20.0) as client:
        for i in range(0, len(unique_asins), 50):
            chunk = unique_asins[i : i + 50]
            try:
                resp = client.get(
                    "https://api.audible.com/1.0/catalog/products",
                    params={
                        "asins": ",".join(chunk),
                        "response_groups": "relationships",
                    },
                    headers=headers,
                )
                if resp.status_code != 200:
                    logger.warning("Audible series relationships lookup returned HTTP %s", resp.status_code)
                    continue
                for p in resp.json().get("products", []):
                    s_asin = (p.get("asin") or "").strip().upper()
                    if not s_asin:
                        continue
                    rels = [
                        x
                        for x in (p.get("relationships") or [])
                        if x.get("relationship_type") == "series"
                        and x.get("relationship_to_product") == "child"
                    ]
                    child_asins = sorted({x["asin"].strip().upper() for x in rels if x.get("asin")})
                    slots: dict[str, list[str]] = {}
                    for x in rels:
                        seq = (x.get("sequence") or "").strip()
                        c_asin = (x.get("asin") or "").strip().upper()
                        if seq and c_asin:
                            bucket = slots.setdefault(seq, [])
                            if c_asin not in bucket:
                                bucket.append(c_asin)
                    distinct_seqs = {x.get("sequence") for x in rels if x.get("sequence")}
                    details[s_asin] = {
                        "title": p.get("title") or s_asin,
                        "child_asins": child_asins,
                        "slots": slots,
                        "child_count": len(rels),
                        "sequence_count": len(distinct_seqs) or len(rels),
                    }
            except Exception as exc:
                logger.warning("Failed batch Audible series details lookup for chunk: %s", exc)

    return details


def resolve_abs_series_batch(
    abs_series_list: list[dict],
    resolved_map: dict[str, list[dict]] | None = None,
    series_details: dict[str, dict] | None = None,
    max_passes: int = 4,
) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """Iteratively resolves ABS series book ASINs to Audible series and their
    child ASINs. On each pass, picks one uncovered book ASIN per ABS series,
    queries Audible for its series, then fetches series relationships so
    books belonging to the same Audible series are marked covered."""
    resolved = dict(resolved_map or {})
    details = dict(series_details or {})
    queried_asins: set[str] = {k.upper() for k in resolved.keys()}

    # Backfill details for any series already in resolved_map but missing from details (or lacking slots)
    existing_series_asins = [
        entry["series_asin"].upper()
        for lst in resolved.values()
        for entry in (lst or [])
        if entry.get("series_asin")
        and (
            entry["series_asin"].upper() not in details
            or "slots" not in details[entry["series_asin"].upper()]
        )
    ]
    if existing_series_asins:
        details.update(lookup_series_details(existing_series_asins))

    for _ in range(max_passes):
        to_query_books: list[str] = []
        for entry in abs_series_list:
            book_asins = [b["asin"].strip().upper() for b in (entry.get("books") or []) if b.get("asin")]
            if not book_asins:
                continue

            covered: set[str] = set(queried_asins)
            for a in book_asins:
                for m in resolved.get(a) or []:
                    sa = (m.get("series_asin") or "").upper()
                    sd = details.get(sa)
                    if sd:
                        covered.update(sd.get("child_asins") or [])

            for a in book_asins:
                if a not in covered:
                    to_query_books.append(a)
                    break

        if not to_query_books:
            break

        queried_asins.update(to_query_books)
        new_resolved = lookup_series_for_asins(to_query_books)
        resolved.update(new_resolved)

        new_series_asins = [
            entry["series_asin"].upper()
            for lst in new_resolved.values()
            for entry in (lst or [])
            if entry.get("series_asin") and entry["series_asin"].upper() not in details
        ]
        if new_series_asins:
            details.update(lookup_series_details(new_series_asins))

    return resolved, details
