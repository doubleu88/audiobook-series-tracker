from collections import Counter, defaultdict
import csv
import datetime
import io
import json
import logging
import re
import secrets
import time
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import and_, func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from starlette.middleware.sessions import SessionMiddleware

from app.audiobookshelf import ABSClient, ABSError
from app.auth import (
    get_current_user,
    get_optional_user,
    get_or_create_session_secret,
    hash_password,
    require_admin,
    verify_password,
)
from app.calendar_feed import calendar_feed_response
from app.db import DATA_DIR, get_session, init_db
from app.logging_config import configure_logging, is_debug_enabled, set_debug_logging
from app.models import Book, DismissedAbsSeries, PushSubscription, Series, SeriesSource, Subscription, User, UserBookStatus
from app.prowlarr import ProwlarrClient, ProwlarrError
from app.push import get_vapid_public_key_b64
from app.scheduler import (
    get_cached_abs_asins,
    get_user_scan_progress,
    is_user_scanning,
    mark_user_scanning,
    reconcile_series_with_cached_asins,
    refresh_series,
    resolve_and_cache_abs_series,
    run_scan_for_user,
    start_scheduler,
    update_series_from_scraped,
)
from app.scraper import (
    SeriesPageError,
    _series_url,
    extract_series_asin,
    fetch_merged_series,
    fetch_series,
    find_best_match,
    search_series,
)
from app.timeutil import humanize_relative, shift_months
from app.version import CURRENT_VERSION, get_update_status

configure_logging()
logger = logging.getLogger(__name__)

app = FastAPI(title="Audiobook Series Tracker")
ONE_YEAR_SECONDS = 60 * 60 * 24 * 365
app.add_middleware(
    SessionMiddleware,
    secret_key=get_or_create_session_secret(),
    max_age=ONE_YEAR_SECONDS,
)
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["app_version"] = CURRENT_VERSION
templates.env.globals["update_status"] = get_update_status
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.exception_handler(Exception)
def _log_unhandled_exception(request: Request, exc: Exception):
    # Belt-and-braces: every route below also logs the specific errors it
    # knows how to expect, but this guarantees that even a genuinely
    # unanticipated exception is logged with a full traceback before the
    # user sees a generic error, rather than only ever showing up as
    # whatever uvicorn's own default handler prints.
    logger.error("Unhandled exception on %s %s", request.method, request.url.path, exc_info=exc)
    return HTMLResponse(
        "<h1>Something went wrong</h1><p>This has been logged. Check the server logs "
        "(<code>docker compose logs</code>) for details, or enable debug logging from "
        "the admin health page for more information next time.</p>",
        status_code=500,
    )


@app.get("/manifest.json")
def manifest():
    return FileResponse("app/static/manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse("app/static/sw.js", media_type="application/javascript")

init_db()
scheduler = start_scheduler()


def _signup_open(session) -> bool:
    return session.query(User).count() == 0


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if get_optional_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    session = get_session()
    try:
        signup_open = _signup_open(session)
    finally:
        session.close()
    return templates.TemplateResponse(
        "login.html", {"request": request, "error": None, "signup_open": signup_open}
    )


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    session = get_session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if user is None or not verify_password(password, user.password_hash):
            logger.info("Failed login attempt for username %r", username)
            return templates.TemplateResponse(
                "login.html", {"request": request, "error": "Incorrect username or password."}
            )
        user.last_login = datetime.datetime.utcnow()
        session.commit()
        request.session["user_id"] = user.id
        return RedirectResponse("/", status_code=303)
    finally:
        session.close()


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request):
    if get_optional_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    session = get_session()
    try:
        if not _signup_open(session):
            return RedirectResponse("/login", status_code=303)
    finally:
        session.close()
    return templates.TemplateResponse("signup.html", {"request": request, "error": None})


@app.post("/signup")
def signup(request: Request, username: str = Form(...), password: str = Form(...)):
    username = username.strip()
    session = get_session()
    try:
        if not _signup_open(session):
            return RedirectResponse("/login", status_code=303)

        if not username or not password:
            return templates.TemplateResponse(
                "signup.html", {"request": request, "error": "Username and password are required."}
            )
        if len(password) < 8:
            return templates.TemplateResponse(
                "signup.html", {"request": request, "error": "Password must be at least 8 characters."}
            )

        # This is the initial-setup account — the only time /signup is reachable.
        # It becomes admin and inherits any series already sitting in the database
        # (e.g. from an older single-user version of this app).
        user = User(
            username=username,
            password_hash=hash_password(password),
            is_admin=True,
            last_login=datetime.datetime.utcnow(),
        )
        session.add(user)
        session.commit()

        unclaimed_series = [s for s in session.query(Series).all() if not s.subscriptions]
        for series in unclaimed_series:
            session.add(Subscription(user_id=user.id, series_id=series.id))
        session.commit()

        request.session["user_id"] = user.id
        return RedirectResponse("/", status_code=303)
    finally:
        session.close()


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/account/password", response_class=HTMLResponse)
def account_password_form(request: Request, user: User = Depends(get_current_user)):
    return templates.TemplateResponse(
        "account_password.html", {"request": request, "user": user, "error": None, "success": False}
    )


@app.post("/account/password")
def account_password_update(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        error = None
        if not verify_password(current_password, db_user.password_hash):
            error = "Current password is incorrect."
        elif len(new_password) < 8:
            error = "New password must be at least 8 characters."
        elif new_password != confirm_password:
            error = "New password and confirmation don't match."

        if error:
            return templates.TemplateResponse(
                "account_password.html", {"request": request, "user": user, "error": error, "success": False}
            )

        db_user.password_hash = hash_password(new_password)
        session.commit()
        return templates.TemplateResponse(
            "account_password.html", {"request": request, "user": user, "error": None, "success": True}
        )
    finally:
        session.close()


@app.get("/account/export.csv")
def export_subscriptions_csv(user: User = Depends(get_current_user)):
    session = get_session()
    try:
        series_list = (
            session.query(Series)
            .join(Subscription)
            .filter(Subscription.user_id == user.id)
            .order_by(Series.name)
            .all()
        )
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["Series", "Status", "URL", "Latest Released", "Next Book", "Next Release Date"])
        for series in series_list:
            latest_released = next((b for b in reversed(series.books) if b.released), None)
            upcoming = next((b for b in series.books if not b.released), None)
            writer.writerow(
                [
                    series.name,
                    "Ended" if series.ended else "Ongoing",
                    series.url,
                    latest_released.title if latest_released else "",
                    upcoming.title if upcoming else "",
                    upcoming.release_date.isoformat() if upcoming and upcoming.release_date else "",
                ]
            )
        return Response(
            content=buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=audiobook-subscriptions.csv"},
        )
    finally:
        session.close()


@app.get("/calendar/{token}.ics")
def calendar_feed(token: str):
    session = get_session()
    try:
        user = session.query(User).filter_by(calendar_token=token).first()
        if user is None:
            raise HTTPException(status_code=404)

        series_list = (
            session.query(Series)
            .join(Subscription)
            .filter(Subscription.user_id == user.id, Subscription.muted.is_(False))
            .all()
        )
        return calendar_feed_response(series_list)
    finally:
        session.close()


@app.post("/account/digest/toggle")
def toggle_digest(request: Request, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        db_user.digest_enabled = not db_user.digest_enabled
        session.commit()
    finally:
        session.close()
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.post("/account/calendar-token/regenerate")
def regenerate_calendar_token(request: Request, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        db_user.calendar_token = secrets.token_urlsafe(24)
        session.commit()
    finally:
        session.close()
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


def _safe_return_to(url: str | None, default: str | None = None) -> str | None:
    """Ensures return_to is a safe same-origin path, preventing open redirects and script injection."""
    if not url:
        return default
    url = url.strip()
    if url.startswith("/") and not url.startswith("//") and not url.startswith("/\\"):
        return url
    return default


def _json_or_redirect(
    request: Request,
    payload: dict,
    redirect_url: str,
    status_code: int = 200,
) -> Response:
    if request.headers.get("accept") == "application/json":
        return JSONResponse(payload, status_code=status_code)
    safe_url = _safe_return_to(redirect_url, default="/") or "/"
    return RedirectResponse(safe_url, status_code=303)


def _integrations_context(request: Request, user: User, session, abs_error: str | None = None, prowlarr_error: str | None = None) -> dict:
    db_user = session.get(User, user.id)
    abs_libraries = []
    if db_user.abs_base_url and db_user.abs_api_key and abs_error is None:
        try:
            abs_libraries = ABSClient(db_user.abs_base_url, db_user.abs_api_key).list_libraries()
        except ABSError as exc:
            abs_error = str(exc)
            logger.warning("Audiobookshelf check failed for user %s: %s", db_user.username, exc)

    prowlarr_ok = None
    if db_user.prowlarr_base_url and db_user.prowlarr_api_key and prowlarr_error is None:
        try:
            ProwlarrClient(db_user.prowlarr_base_url, db_user.prowlarr_api_key).test_connection()
            prowlarr_ok = True
        except ProwlarrError as exc:
            prowlarr_error = str(exc)
            logger.warning("Prowlarr check failed for user %s: %s", db_user.username, exc)

    last_scanned_at = (
        session.query(func.max(UserBookStatus.checked_at))
        .filter(UserBookStatus.user_id == user.id)
        .scalar()
    )

    return {
        "request": request,
        "user": db_user,
        "abs_libraries": abs_libraries,
        "abs_error": abs_error,
        "prowlarr_error": prowlarr_error,
        "prowlarr_ok": prowlarr_ok,
        "last_scanned_at": last_scanned_at,
        "abs_scanning": is_user_scanning(user.id),
        "abs_scan_progress": get_user_scan_progress(user.id),
    }


@app.get("/account/integrations", response_class=HTMLResponse)
def integrations_form(
    request: Request,
    return_to: str | None = None,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        context = _integrations_context(request, user, session)
        raw_return_to = return_to or request.query_params.get("return_to")
        context["return_to"] = _safe_return_to(raw_return_to, default=None)
    finally:
        session.close()
    return templates.TemplateResponse("integrations.html", context)


@app.post("/account/integrations/audiobookshelf")
def save_audiobookshelf(
    request: Request,
    abs_base_url: str = Form(...),
    abs_api_key: str = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        db_user.abs_base_url = abs_base_url.strip().rstrip("/")
        db_user.abs_api_key = abs_api_key.strip()
        session.commit()
        context = _integrations_context(request, user, session)
    finally:
        session.close()
    return templates.TemplateResponse("integrations.html", context)


@app.post("/account/integrations/audiobookshelf/library")
def save_audiobookshelf_library(
    request: Request,
    background_tasks: BackgroundTasks,
    abs_library_id: str = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        if db_user.abs_library_id != abs_library_id:
            db_user.abs_library_id = abs_library_id
            session.query(UserBookStatus).filter_by(user_id=user.id).update(
                {"in_library": False, "checked_at": None}
            )
        session.commit()
    finally:
        session.close()
    if mark_user_scanning(user.id):
        background_tasks.add_task(run_scan_for_user, user.id)
    return RedirectResponse("/account/integrations", status_code=303)


@app.post("/account/integrations/audiobookshelf/disconnect")
def disconnect_audiobookshelf(user: User = Depends(get_current_user)):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        db_user.abs_base_url = None
        db_user.abs_api_key = None
        db_user.abs_library_id = None
        # Null only the ABS-specific fields, not the whole row — acknowledged/
        # requested_at/last_error must survive disconnecting Audiobookshelf.
        session.query(UserBookStatus).filter_by(user_id=user.id).update(
            {"in_library": False, "checked_at": None}
        )
        session.commit()
    finally:
        session.close()
    return RedirectResponse("/account/integrations", status_code=303)


@app.post("/account/integrations/prowlarr")
def save_prowlarr(
    request: Request,
    prowlarr_base_url: str = Form(...),
    prowlarr_api_key: str = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        db_user.prowlarr_base_url = prowlarr_base_url.strip().rstrip("/")
        db_user.prowlarr_api_key = prowlarr_api_key.strip()
        session.commit()
        context = _integrations_context(request, user, session)
    finally:
        session.close()
    return templates.TemplateResponse("integrations.html", context)


@app.post("/account/integrations/prowlarr/disconnect")
def disconnect_prowlarr(user: User = Depends(get_current_user)):
    session = get_session()
    try:
        db_user = session.get(User, user.id)
        db_user.prowlarr_base_url = None
        db_user.prowlarr_api_key = None
        session.commit()
    finally:
        session.close()
    return RedirectResponse("/account/integrations", status_code=303)


@app.post("/account/library-status/refresh")
def refresh_library_status(
    request: Request,
    background_tasks: BackgroundTasks,
    return_to: str = Form(default=""),
    user: User = Depends(get_current_user),
):
    started = mark_user_scanning(user.id)
    if started:
        background_tasks.add_task(run_scan_for_user, user.id)
    fallback = _safe_return_to(return_to) or request.headers.get("referer") or "/account/integrations"
    return _json_or_redirect(
        request,
        {"ok": True, "scanning": True, "started": started},
        fallback,
    )


@app.get("/account/library-status/progress")
def library_status_progress(user: User = Depends(get_current_user)):
    scanning = is_user_scanning(user.id)
    progress = get_user_scan_progress(user.id)
    session = get_session()
    try:
        last_scanned_at = (
            session.query(func.max(UserBookStatus.checked_at))
            .filter(UserBookStatus.user_id == user.id)
            .scalar()
        )
    finally:
        session.close()

    formatted_last_scanned = (
        last_scanned_at.strftime("%Y-%m-%d %H:%M UTC") if last_scanned_at else None
    )

    return {
        "scanning": scanning,
        "progress": progress,
        "last_scanned_at": formatted_last_scanned,
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    recent_months: int = 3,
    upcoming_months: int = 3,
    user: User = Depends(get_current_user),
):
    recent_months = max(1, min(recent_months, 24))
    upcoming_months = max(1, min(upcoming_months, 24))

    session = get_session()
    try:
        series_rows = (
            session.query(Series, Subscription.muted)
            .join(Subscription)
            .filter(Subscription.user_id == user.id)
            .order_by(Series.name)
            .all()
        )
        rows = []
        today = datetime.date.today()
        recent_cutoff = shift_months(today, -recent_months)
        upcoming_cutoff = shift_months(today, upcoming_months)

        recent_books = []
        upcoming_books = []

        acknowledged_book_ids = {
            row.book_id
            for row in session.query(UserBookStatus.book_id)
            .filter(UserBookStatus.user_id == user.id, UserBookStatus.acknowledged.is_(True))
            .all()
        }

        for series, muted in series_rows:
            upcoming = next((b for b in series.books if not b.released), None)
            latest_released = next(
                (b for b in reversed(series.books) if b.released), None
            )
            released_count = sum(1 for b in series.books if b.released)
            watchlist_count = sum(
                1 for b in series.books if b.released and b.id not in acknowledged_book_ids
            )
            cover = next((b.cover_image for b in series.books if b.cover_image), None)
            rows.append(
                {
                    "series": series,
                    "upcoming": upcoming,
                    "latest_released": latest_released,
                    "released_count": released_count,
                    "watchlist_count": watchlist_count,
                    "cover": cover,
                    "muted": muted,
                }
            )

            if muted:
                continue

            for book in series.books:
                if book.release_date is None:
                    continue
                if recent_cutoff <= book.release_date <= today:
                    recent_books.append(
                        {
                            "book": book,
                            "series": series,
                            "relative": humanize_relative((book.release_date - today).days),
                            "acknowledged": book.id in acknowledged_book_ids,
                        }
                    )
                elif today < book.release_date <= upcoming_cutoff:
                    upcoming_books.append(
                        {
                            "book": book,
                            "series": series,
                            "relative": humanize_relative((book.release_date - today).days),
                        }
                    )

        recent_books.sort(key=lambda r: r["book"].release_date, reverse=True)
        upcoming_books.sort(key=lambda r: r["book"].release_date)

        db_user = session.get(User, user.id)
        abs_connected = bool(db_user.abs_base_url and db_user.abs_library_id)
        prowlarr_connected = bool(db_user.prowlarr_base_url and db_user.prowlarr_api_key)
        if abs_connected or prowlarr_connected:
            statuses = {
                s.book_id: s
                for s in session.query(UserBookStatus)
                .filter(
                    UserBookStatus.user_id == user.id,
                    UserBookStatus.book_id.in_([entry["book"].id for entry in recent_books]),
                )
                .all()
            }
            for entry in recent_books:
                entry["status"] = statuses.get(entry["book"].id)

        impacted_series_id = request.session.pop("impacted_series_id", None)
        impacted_row = next((r for r in rows if r["series"].id == impacted_series_id), None) if impacted_series_id else None

        return templates.TemplateResponse(
            "dashboard.html",
            {
                "request": request,
                "user": user,
                "rows": rows,
                "impacted_row": impacted_row,
                "recent_books": recent_books,
                "upcoming_books": upcoming_books,
                "recent_months": recent_months,
                "upcoming_months": upcoming_months,
                "abs_connected": abs_connected,
                "prowlarr_connected": prowlarr_connected,
            },
        )
    finally:
        session.close()


def _get_subscribed_asins_map(session, user_id: int) -> dict[str, int]:
    subscribed = {
        asin: series_id
        for asin, series_id in session.query(Series.asin, Series.id)
        .join(Subscription)
        .filter(Subscription.user_id == user_id)
        .all()
    }
    for src_asin, sid in (
        session.query(SeriesSource.asin, Series.id)
        .join(Series, SeriesSource.series_id == Series.id)
        .join(Subscription, Subscription.series_id == Series.id)
        .filter(Subscription.user_id == user_id)
        .all()
    ):
        subscribed.setdefault(src_asin, sid)
    return subscribed


@app.get("/search", response_class=HTMLResponse)
def search_form(request: Request, q: str | None = None, user: User = Depends(get_current_user)):
    results = []
    error = None
    abs_matches: list[dict] = []
    session = get_session()
    try:
        if q:
            try:
                results = search_series(q)
            except Exception as exc:  # noqa: BLE001 - surface any lookup failure to the page
                error = f"Search failed: {exc}"
                logger.exception("Search failed for query %r", q)

            _, _, all_abs_rows = _get_user_abs_import_rows(session, user, refresh=False, allow_resolve=False)
            q_lower = q.strip().lower()
            if q_lower and all_abs_rows:
                for row in all_abs_rows:
                    haystack = [row["abs_name"].lower()] + [
                        (m.get("series_title") or "").lower() for m in (row.get("matches") or [])
                    ]
                    if any(q_lower in h for h in haystack):
                        abs_matches.append(row)

        subscribed_asins = _get_subscribed_asins_map(session, user.id)
    finally:
        session.close()

    return templates.TemplateResponse(
        "search.html",
        {
            "request": request,
            "user": user,
            "q": q or "",
            "results": results,
            "abs_matches": abs_matches,
            "error": error,
            "subscribed_asins": subscribed_asins,
        },
    )


def _set_impacted_series(request: Request, series_id: int) -> None:
    request.session["impacted_series_id"] = series_id


def _subscribe_to_url(session, user: User, url: str) -> int:
    """Finds-or-creates the Series for this URL and ensures a Subscription for
    this user, returning the series id. Raises SeriesPageError if the URL
    doesn't resolve to a scrapeable series page."""
    scraped = fetch_series(url)

    series = session.query(Series).filter_by(asin=scraped.asin).first()
    if series is None:
        series = Series(asin=scraped.asin, name=scraped.name, url=scraped.url)
        session.add(series)
        session.commit()

    if not session.query(SeriesSource).filter_by(series_id=series.id, asin=series.asin.upper()).first():
        session.add(
            SeriesSource(
                series_id=series.id,
                asin=series.asin.upper(),
                title=series.name,
                url=series.url,
                is_primary=True,
            )
        )
        session.commit()

    already_subscribed = session.query(Subscription).filter_by(user_id=user.id, series_id=series.id).first()
    if already_subscribed is None:
        session.add(Subscription(user_id=user.id, series_id=series.id))
        session.commit()

    session.refresh(series, attribute_names=["sources"])
    extra_asins = [src.asin for src in series.sources if not src.is_primary]
    if extra_asins:
        scraped = fetch_merged_series(series.url, extra_asins)
    update_series_from_scraped(session, series, scraped)
    try:
        reconcile_series_with_cached_asins(session, user.id, series)
    except Exception:
        logger.warning(
            "Non-fatal error reconciling series %s with cached ASINs on subscription; "
            "subscription created successfully, ABS sync will retry on next scan",
            series.id,
            exc_info=True,
        )

    return series.id


@app.get("/add", response_class=HTMLResponse)
def add_series_form(request: Request, user: User = Depends(get_current_user)):
    return templates.TemplateResponse("add_series.html", {"request": request, "user": user, "error": None})


@app.post("/add")
def add_series(
    request: Request,
    url: str = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        try:
            series_id = _subscribe_to_url(session, user, url)
            _set_impacted_series(request, series_id)
        except SeriesPageError as exc:
            logger.warning("Failed to add series from %r for user %s: %s", url, user.username, exc)
            return templates.TemplateResponse(
                "add_series.html", {"request": request, "user": user, "error": str(exc)}
            )
    finally:
        session.close()

    return RedirectResponse("/", status_code=303)


@app.get("/import", response_class=HTMLResponse)
def import_form(request: Request, user: User = Depends(get_current_user)):
    return templates.TemplateResponse("import.html", {"request": request, "user": user})


@app.post("/import")
def import_preview(request: Request, lines: str = Form(...), user: User = Depends(get_current_user)):
    raw_lines = [line.strip() for line in lines.splitlines() if line.strip()][:60]

    session = get_session()
    try:
        subscribed_asins = _get_subscribed_asins_map(session, user.id)
    finally:
        session.close()

    results = []
    for index, line in enumerate(raw_lines):
        if index > 0:
            # Audible rate-limits rapid-fire search requests — confirmed by hitting a
            # 503 in testing after a couple of back-to-back calls with no delay.
            time.sleep(1.0)

        try:
            candidates = search_series(line)
        except Exception as exc:  # noqa: BLE001 - surface per-line failures, don't abort the whole batch
            results.append({"query": line, "match": None, "candidates": [], "error": str(exc)})
            logger.warning("Import search failed for line %r: %s", line, exc)
            continue

        best = find_best_match(line, candidates)
        results.append(
            {
                "query": line,
                "match": best,
                "candidates": candidates[:5],
                "already_subscribed": best is not None and best.asin in subscribed_asins,
                "error": None,
            }
        )

    return templates.TemplateResponse(
        "import_review.html", {"request": request, "user": user, "results": results}
    )


@app.post("/import/confirm")
def import_confirm(
    request: Request,
    urls: list[str] = Form(default=[]),
    user: User = Depends(get_current_user),
):
    session = get_session()
    last_id = None
    try:
        for url in urls:
            try:
                last_id = _subscribe_to_url(session, user, url)
            except SeriesPageError as exc:
                logger.warning("Import confirm: failed to add %r for user %s: %s", url, user.username, exc)
                continue
        if last_id is not None:
            _set_impacted_series(request, last_id)
    finally:
        session.close()

    return RedirectResponse("/", status_code=303)


def _read_abs_json(path, expected_type, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, expected_type) else default
    except Exception:
        logger.warning("Failed to read ABS cache %s", path)
        return default


def _load_abs_series_cache(user_id: int) -> list[dict] | None:
    return _read_abs_json(DATA_DIR / f"abs_series_{user_id}.json", list, None)


def _load_abs_resolved_cache(user_id: int) -> dict[str, list[dict]]:
    return _read_abs_json(DATA_DIR / f"abs_series_resolved_{user_id}.json", dict, {})


def _load_abs_series_details_cache(user_id: int) -> dict[str, dict]:
    return _read_abs_json(DATA_DIR / f"abs_series_details_{user_id}.json", dict, {})


_STANDALONE_DRAMATIZED_RE = re.compile(r",\s*dramatized\s+adaptation\s*$", re.IGNORECASE)


def _is_non_integer_sequence(seq: str | None) -> bool:
    if not seq:
        return False
    s = str(seq).strip()
    m = re.match(r"^(\d+)\.(\d+)$", s)
    if not m:
        return False
    return int(m.group(2)) != 0


def _normalized_slot_groups(sd: dict) -> list[tuple[str, list[str]]]:
    slots = sd.get("slots") or {}
    if not slots:
        return []
    groups: dict[str, tuple[str, list[str]]] = {}
    for seq, slot_asins in slots.items():
        s = str(seq).strip()
        if not re.search(r"\bpart\s+\d+", s, re.IGNORECASE):
            s = _STANDALONE_DRAMATIZED_RE.sub("", s).strip()
        key = s.lower()
        if key not in groups:
            groups[key] = (s, [])
        existing = groups[key][1]
        for a in slot_asins or []:
            au = str(a).upper()
            if au not in existing:
                existing.append(au)
    return list(groups.values())


def _compute_slot_breakdown(
    sd: dict,
    row_asins: set[str],
    all_owned: set[str],
    asin_to_series_info: dict[str, list[dict]] | None = None,
) -> dict:
    groups = _normalized_slot_groups(sd)
    if not groups:
        return {
            "slot_count": sd.get("sequence_count"),
            "matched_slots": None,
            "elsewhere_slots": 0,
            "elsewhere_details": [],
            "extra_editions": 0,
            "unmatched_slots": [],
            "optional_unmatched_slots": [],
        }

    single_positions: list[float] = []
    owned_ranges: list[tuple[float, float]] = []
    parsed_labels: list[tuple[float, float | None] | None] = []
    for label, asins in groups:
        parsed = _parse_seq_range(label)
        parsed_labels.append(parsed)
        if parsed is not None:
            start, end = parsed
            if end is None or end <= start:
                single_positions.append(start)
            elif any(a in all_owned for a in asins):
                owned_ranges.append((start, end))

    matched_slots = 0
    elsewhere_slots = 0
    elsewhere_details: list[dict] = []
    extra_editions = 0
    unmatched_slots: list[dict] = []
    optional_unmatched_slots: list[dict] = []
    loc_map = asin_to_series_info or {}

    for (label, asins), parsed in zip(groups, parsed_labels):
        in_row = [a for a in asins if a in row_asins]
        if in_row:
            matched_slots += 1
            if len(in_row) > 1:
                extra_editions += len(in_row) - 1
        else:
            owned_elsewhere = [a for a in asins if a in all_owned]
            if owned_elsewhere:
                elsewhere_slots += 1
                seen_locs: set[str] = set()
                locs: list[dict] = []
                for a in owned_elsewhere:
                    for info in loc_map.get(a, []):
                        sid = info.get("abs_series_id") or ""
                        if sid and sid not in seen_locs:
                            seen_locs.add(sid)
                            locs.append(info)
                elsewhere_details.append(
                    {"slot": label, "asins": owned_elsewhere, "locations": locs}
                )
            elif (
                parsed is not None
                and parsed[1] is not None
                and parsed[1] > parsed[0]
                and any(parsed[0] <= p <= parsed[1] for p in single_positions)
            ):
                # Unowned range bundle whose positions are already tracked as single slots.
                continue
            elif (
                parsed is not None
                and (parsed[1] is None or parsed[1] <= parsed[0])
                and any(start <= parsed[0] <= end for start, end in owned_ranges)
            ):
                # Single slot already satisfied by an owned range bundle/omnibus.
                continue
            elif _is_non_integer_sequence(label):
                optional_unmatched_slots.append({"slot": label, "asins": asins})
            else:
                unmatched_slots.append({"slot": label, "asins": asins})

    total_slots = matched_slots + elsewhere_slots + len(unmatched_slots)
    return {
        "slot_count": total_slots,
        "matched_slots": matched_slots,
        "elsewhere_slots": elsewhere_slots,
        "elsewhere_details": elsewhere_details,
        "extra_editions": extra_editions,
        "unmatched_slots": unmatched_slots,
        "optional_unmatched_slots": optional_unmatched_slots,
    }


def _parse_seq_range(seq: str) -> tuple[float, float | None] | None:
    s = str(seq).strip()
    m_range = re.match(r"^(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)$", s)
    if m_range:
        return float(m_range.group(1)), float(m_range.group(2))
    m_single = re.search(r"(\d+(?:\.\d+)?)", s)
    if m_single:
        return float(m_single.group(1)), None
    return None


def _compute_match_completion(slots: dict[str, list[str]], owned_asins: set[str]) -> tuple[bool, int, bool, bool]:
    singles: dict[float, bool] = {}
    ranges: list[tuple[float, float, bool]] = []
    for seq, slot_asins in slots.items():
        parsed = _parse_seq_range(seq)
        if parsed is None:
            continue
        start, end = parsed
        is_owned = any(a.upper() in owned_asins for a in slot_asins)
        if end is not None and end > start:
            ranges.append((start, end, is_owned))
        else:
            singles[start] = singles.get(start, False) or is_owned

    # Owning a range bundle (e.g. 1-3) satisfies all single slots in [start, end].
    for start, end, is_owned in ranges:
        if is_owned:
            for p in list(singles.keys()):
                if start <= p <= end:
                    singles[p] = True
            if not any(start <= p <= end for p in singles):
                singles[start] = True
        elif not any(start <= p <= end for p in singles):
            singles.setdefault(start, False)

    if not singles:
        return False, 0, False, False

    has_owned = any(singles.values())
    needed_count = sum(1 for owned in singles.values() if not owned)
    pos_ge_one = [p for p in singles if p >= 1]
    first_pos = min(pos_ge_one) if pos_ge_one else min(singles)
    missing_first = has_owned and not singles[first_pos]
    missing_only_first = missing_first and needed_count == 1
    return has_owned, needed_count, missing_first, missing_only_first


def _build_abs_import_rows(
    subscribed_series_asins: set[str] | dict[str, int],
    subscribed_book_asins: set[str] | dict[str, int],
    abs_series_cache: list[dict],
    resolved_map: dict[str, list[dict]],
    subscribed_series_info: dict[int, dict] | None = None,
    series_details: dict[str, dict] | None = None,
    merged_source_map: dict[str, dict] | None = None,
    owned_asins: set[str] | None = None,
    dismissed_ids: set[str] | None = None,
) -> list[dict]:
    rows = []
    details_map = series_details or {}
    merged_map = merged_source_map or {}
    dismissed_set = dismissed_ids or set()
    base_owned = {a.upper() for a in (owned_asins or set())}
    sorted_entries = sorted(abs_series_cache, key=lambda e: (e.get("name") or "").lower())
    entry_asin_sets: list[set[str]] = [
        {b["asin"].upper() for b in (e.get("books") or []) if b.get("asin")}
        for e in sorted_entries
    ]
    asin_to_entries: dict[str, list[int]] = defaultdict(list)
    asin_to_series_info: dict[str, list[dict]] = defaultdict(list)
    for idx, aset in enumerate(entry_asin_sets):
        einfo = {
            "abs_series_id": sorted_entries[idx].get("abs_series_id") or "",
            "name": sorted_entries[idx].get("name") or "(Unnamed series)",
        }
        for a in aset:
            asin_to_entries[a].append(idx)
            asin_to_series_info[a].append(einfo)

    # First pass: track how strongly each Audible series matches each ABS series
    audible_to_abs: dict[str, list[tuple[int, str, str, int]]] = defaultdict(list)
    for idx, entry in enumerate(sorted_entries):
        bset = entry_asin_sets[idx]
        seen_s: set[str] = set()
        for a in bset:
            for cand in resolved_map.get(a) or []:
                s_asin = (cand.get("series_asin") or "").strip().upper()
                if not s_asin or s_asin in seen_s:
                    continue
                seen_s.add(s_asin)
                child_asins = set((details_map.get(s_asin) or {}).get("child_asins") or [])
                ov_cnt = len(bset & child_asins)
                if ov_cnt:
                    audible_to_abs[s_asin].append(
                        (
                            idx,
                            entry.get("abs_series_id") or "",
                            entry.get("name") or "(Unnamed series)",
                            ov_cnt,
                        )
                    )

    for idx, entry in enumerate(sorted_entries):
        books = entry.get("books") or []
        book_asins = [b["asin"].upper() for b in books if b.get("asin")]
        book_asin_set = entry_asin_sets[idx]
        row_owned = base_owned | book_asin_set

        seen_series: set[str] = set()
        matches: list[dict] = []
        cover = None
        for asin in book_asins:
            for cand in resolved_map.get(asin) or []:
                s_asin = (cand.get("series_asin") or "").strip().upper()
                if not s_asin or s_asin in seen_series:
                    continue
                seen_series.add(s_asin)
                if cover is None and cand.get("cover_image"):
                    cover = cand.get("cover_image")
                sub_id = (
                    subscribed_series_asins.get(s_asin)
                    if isinstance(subscribed_series_asins, dict)
                    else None
                )
                is_sub = s_asin in subscribed_series_asins
                merged_info = merged_map.get(s_asin) if not is_sub else None
                sd = details_map.get(s_asin) or {}
                child_asins = set(sd.get("child_asins") or [])
                sb = _compute_slot_breakdown(sd, book_asin_set, row_owned, asin_to_series_info)
                matches.append(
                    {
                        **cand,
                        "series_asin": s_asin,
                        "series_url": _series_url(s_asin),
                        "subscribed": is_sub,
                        "subscribed_series_id": sub_id,
                        "merged_into_series_id": merged_info["series_id"] if merged_info else None,
                        "merged_into_asin": merged_info["asin"] if merged_info else None,
                        "book_count": sb["slot_count"],
                        "overlap_count": len(book_asin_set & child_asins) if child_asins else None,
                        "matched_slots": sb["matched_slots"],
                        "elsewhere_slots": sb["elsewhere_slots"],
                        "elsewhere_details": sb["elsewhere_details"],
                        "extra_editions": sb["extra_editions"],
                        "unmatched_slots": sb["unmatched_slots"],
                        "optional_unmatched_slots": sb["optional_unmatched_slots"],
                    }
                )

        if not matches and isinstance(subscribed_book_asins, dict):
            for a in book_asins:
                if a in subscribed_book_asins:
                    sub_id = subscribed_book_asins[a]
                    info = (subscribed_series_info or {}).get(sub_id)
                    if info:
                        s_asin = info["series_asin"].upper()
                        sd = details_map.get(s_asin) or {}
                        child_asins = set(sd.get("child_asins") or [])
                        sb = _compute_slot_breakdown(sd, book_asin_set, row_owned, asin_to_series_info)
                        matches.append(
                            {
                                **info,
                                "subscribed": True,
                                "subscribed_series_id": sub_id,
                                "merged_into_series_id": None,
                                "merged_into_asin": None,
                                "book_count": sb["slot_count"],
                                "overlap_count": len(book_asin_set & child_asins) if child_asins else None,
                                "matched_slots": sb["matched_slots"],
                                "elsewhere_slots": sb["elsewhere_slots"],
                                "elsewhere_details": sb["elsewhere_details"],
                                "extra_editions": sb["extra_editions"],
                                "unmatched_slots": sb["unmatched_slots"],
                            }
                        )
                    break

        primary_match = matches[0] if matches else None
        subscribed_series_id = primary_match["subscribed_series_id"] if primary_match else None
        if subscribed_series_id is None and isinstance(subscribed_book_asins, dict):
            for a in book_asins:
                if a in subscribed_book_asins:
                    subscribed_series_id = subscribed_book_asins[a]
                    break

        subscribed_targets = [
            {
                "series_id": m["subscribed_series_id"],
                "asin": m["series_asin"],
                "title": m.get("series_title") or m["series_asin"],
            }
            for m in matches
            if m["subscribed"] and m.get("subscribed_series_id")
        ]

        if matches:
            already_subscribed = all(
                m["subscribed"] or bool(m.get("merged_into_series_id"))
                for m in matches
            )
        else:
            already_subscribed = any(a in subscribed_book_asins for a in book_asins)

        series_has_owned = False
        series_needed_count = 0
        series_missing_first = False
        series_missing_only_first = False
        cand_for_completion = [
            m for m in matches if not m["subscribed"] and not m.get("merged_into_series_id")
        ] or matches
        comp_stats = []
        for m in cand_for_completion:
            sd = details_map.get(m["series_asin"]) or {}
            slots = sd.get("slots") or {}
            if slots:
                ho, nc, mf, mof = _compute_match_completion(slots, row_owned)
                if ho:
                    comp_stats.append((ho, nc, mf, mof))
        if comp_stats:
            series_has_owned = True
            best = min(comp_stats, key=lambda t: (t[1], not t[2]))
            series_needed_count = best[1]
            series_missing_first = best[2]
            series_missing_only_first = any(t[3] for t in comp_stats)

        total_book_count = entry.get("total_book_count", len(books))
        missing_asin_count = max(0, total_book_count - len(book_asins))
        matched_asins: set[str] = set()
        for m in matches:
            sd = details_map.get(m["series_asin"]) or {}
            matched_asins.update(book_asin_set & set(sd.get("child_asins") or []))
        unmatched_asin_set = (book_asin_set - matched_asins) if matches else set()
        unmatched_books = []
        optional_unmatched_books = []
        if unmatched_asin_set:
            seen_unmatched: set[str] = set()
            for b in books:
                raw_a = b.get("asin")
                if not raw_a:
                    continue
                a_up = raw_a.upper()
                if a_up in unmatched_asin_set and a_up not in seen_unmatched:
                    seen_unmatched.add(a_up)
                    seq = b.get("sequence")
                    ub = {"asin": a_up, "title": b.get("title") or a_up, "sequence": seq}
                    if _is_non_integer_sequence(seq):
                        optional_unmatched_books.append(ub)
                    else:
                        unmatched_books.append(ub)
        unmatched_asin_count = len(unmatched_books)

        overlap_counts: Counter[int] = Counter()
        for a in book_asin_set:
            for other_idx in asin_to_entries[a]:
                if other_idx != idx:
                    overlap_counts[other_idx] += 1

        dup_series: list[dict] = []
        sub_series: list[dict] = []
        sub_covered_asins: set[str] = set()
        parent_series: list[dict] = []
        see_also_series: list[dict] = []

        self_len = len(book_asin_set)
        for other_idx, cnt in overlap_counts.most_common():
            other_set = entry_asin_sets[other_idx]
            other_len = len(other_set)
            if not self_len or not other_len:
                continue
            item = {
                "abs_series_id": sorted_entries[other_idx].get("abs_series_id") or "",
                "name": sorted_entries[other_idx].get("name") or "(Unnamed series)",
                "overlap_count": cnt,
                "other_count": other_len,
            }
            cont_self_in_other = cnt / self_len
            cont_other_in_self = cnt / other_len
            jacc = cnt / (self_len + other_len - cnt)

            if jacc >= 0.7 and (cont_self_in_other >= 0.8 or cont_other_in_self >= 0.8):
                dup_series.append(item)
            elif cont_other_in_self >= 0.8 and other_len < self_len:
                sub_series.append(item)
                sub_covered_asins.update(book_asin_set & other_set)
            elif cont_self_in_other >= 0.8 and self_len < other_len:
                parent_series.append(item)
            elif cnt >= 2 or cnt / min(self_len, other_len) >= 0.5:
                see_also_series.append(item)

        related_ids = {
            x["abs_series_id"]
            for x in (dup_series + sub_series + parent_series)
            if x.get("abs_series_id")
        }
        if len(matches) >= 2:
            for m in matches:
                if m.get("overlap_count") != 1:
                    continue
                s_asin = m["series_asin"]
                sd = details_map.get(s_asin) or {}
                child_asins = set(sd.get("child_asins") or [])
                stray_asins = sorted(book_asin_set & child_asins)
                better = [
                    x
                    for x in audible_to_abs.get(s_asin, [])
                    if x[0] != idx and x[3] > 1 and x[1] not in related_ids
                ]
                if better:
                    best = max(better, key=lambda x: x[3])
                    m["likely_misassigned"] = {
                        "abs_series_id": best[1],
                        "abs_name": best[2],
                        "overlap_count": best[3],
                        "sample_asin": stray_asins[0] if stray_asins else "",
                    }

        has_misassigned = any(bool(m.get("likely_misassigned")) for m in matches)
        all_matches_complete = bool(matches) and all(
            m.get("book_count") is not None
            and m.get("matched_slots") == m.get("book_count")
            and not m.get("elsewhere_slots")
            and not m.get("unmatched_slots")
            for m in matches
        )
        is_perfect_match = (
            missing_asin_count == 0
            and unmatched_asin_count == 0
            and all_matches_complete
            and not has_misassigned
            and not dup_series
        )

        abs_sid = entry.get("abs_series_id") or ""
        rows.append(
            {
                "abs_series_id": abs_sid,
                "dismissed": bool(abs_sid and abs_sid in dismissed_set),
                "abs_name": entry.get("name") or "(Unnamed series)",
                "total_book_count": total_book_count,
                "asin_count": len(book_asins),
                "missing_asin_count": missing_asin_count,
                "missing_asin_books": entry.get("missing_asin_books") or [],
                "unmatched_asin_count": unmatched_asin_count,
                "unmatched_books": unmatched_books,
                "optional_unmatched_books": optional_unmatched_books,
                "is_perfect_match": is_perfect_match,
                "dup_abs_series": dup_series[:4],
                "sub_abs_series": sub_series[:4],
                "sub_abs_series_total": len(sub_series),
                "sub_abs_series_extra": max(0, len(sub_series) - 4),
                "sub_covered_count": len(sub_covered_asins),
                "parent_abs_series": parent_series[:4],
                "overlapping_abs_series": see_also_series[:4],
                "cover": cover,
                "match": primary_match,
                "matches": matches,
                "subscribed_targets": subscribed_targets,
                "already_subscribed": already_subscribed,
                "subscribed_series_id": subscribed_series_id,
                "series_has_owned": series_has_owned,
                "series_needed_count": series_needed_count,
                "series_missing_first": series_missing_first,
                "series_missing_only_first": series_missing_only_first,
            }
        )
    return rows


def _get_user_abs_import_rows(
    session,
    user: User,
    refresh: bool = False,
    allow_resolve: bool = True,
) -> tuple[bool, bool, list[dict]]:
    abs_connected = bool(user.abs_base_url and user.abs_library_id)
    abs_series_cache = _load_abs_series_cache(user.id) if abs_connected else None
    if not abs_connected or abs_series_cache is None:
        return abs_connected, False, []

    sub_rows = (
        session.query(Series.id, Series.asin, Series.name)
        .join(Subscription)
        .filter(Subscription.user_id == user.id)
        .all()
    )
    subscribed_series_asins = {asin.upper(): sid for sid, asin, _ in sub_rows if asin}
    subscribed_series_info = {
        sid: {
            "series_asin": asin.upper(),
            "series_title": name or asin,
            "series_url": _series_url(asin.upper()),
        }
        for sid, asin, name in sub_rows
        if asin
    }
    subscribed_book_asins = {
        asin.upper(): series_id
        for asin, series_id in session.query(Book.asin, Series.id)
        .join(Series)
        .join(Subscription)
        .filter(Subscription.user_id == user.id)
        .all()
    }
    merged_source_map = {
        src_asin.upper(): {"series_id": sid, "asin": primary_asin.upper(), "name": sname}
        for src_asin, sid, primary_asin, sname in session.query(
            SeriesSource.asin, Series.id, Series.asin, Series.name
        )
        .join(Series, SeriesSource.series_id == Series.id)
        .join(Subscription, Subscription.series_id == Series.id)
        .filter(Subscription.user_id == user.id)
        .all()
    }

    resolved_file = DATA_DIR / f"abs_series_resolved_{user.id}.json"
    details_file = DATA_DIR / f"abs_series_details_{user.id}.json"
    resolved_map = _load_abs_resolved_cache(user.id) if not refresh else {}
    series_details = _load_abs_series_details_cache(user.id) if not refresh else {}
    needs_slots_backfill = any("slots" not in v for v in series_details.values())
    if allow_resolve and (refresh or not resolved_file.exists() or not details_file.exists() or needs_slots_backfill):
        resolved_map, series_details = resolve_and_cache_abs_series(
            user.id,
            abs_series_cache,
            refresh=bool(refresh),
        )

    dismissed_ids = {
        r.abs_series_id
        for r in session.query(DismissedAbsSeries)
        .filter_by(user_id=user.id)
        .all()
    }
    rows = _build_abs_import_rows(
        subscribed_series_asins,
        subscribed_book_asins,
        abs_series_cache,
        resolved_map,
        subscribed_series_info=subscribed_series_info,
        series_details=series_details,
        merged_source_map=merged_source_map,
        owned_asins=get_cached_abs_asins(user.id),
        dismissed_ids=dismissed_ids,
    )
    return abs_connected, True, rows


@app.get("/import/abs", response_class=HTMLResponse)
def import_from_abs(
    request: Request,
    refresh: int = 0,
    q: str = "",
    return_to: str | None = None,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        abs_connected, has_cache, rows = _get_user_abs_import_rows(
            session,
            user,
            refresh=bool(refresh),
            allow_resolve=True,
        )
        last_scanned_at = (
            session.query(func.max(UserBookStatus.checked_at))
            .filter(UserBookStatus.user_id == user.id)
            .scalar()
        )
    finally:
        session.close()

    unsubscribed_count = sum(1 for r in rows if not r["already_subscribed"] and not r["dismissed"])
    dismissed_count = sum(1 for r in rows if r["dismissed"])
    safe_return_to = _safe_return_to(return_to, default="/")
    return templates.TemplateResponse(
        "import_abs.html",
        {
            "request": request,
            "user": user,
            "abs_connected": abs_connected,
            "has_cache": has_cache,
            "rows": rows,
            "q": q,
            "unsubscribed_count": unsubscribed_count,
            "dismissed_count": dismissed_count,
            "return_to": safe_return_to,
            "abs_scanning": is_user_scanning(user.id),
            "abs_scan_progress": get_user_scan_progress(user.id),
            "last_scanned_at": last_scanned_at,
        },
    )


class _AbsSubscribePayload(BaseModel):
    url: str


class _AbsDismissPayload(BaseModel):
    abs_series_id: str


@app.post("/import/abs/dismiss")
def import_abs_dismiss(
    payload: _AbsDismissPayload,
    user: User = Depends(get_current_user),
):
    sid = (payload.abs_series_id or "").strip()
    if not sid:
        return JSONResponse({"ok": False, "error": "Missing abs_series_id"}, status_code=400)
    session = get_session()
    try:
        existing = session.query(DismissedAbsSeries).filter_by(user_id=user.id, abs_series_id=sid).first()
        if existing is None:
            session.add(DismissedAbsSeries(user_id=user.id, abs_series_id=sid))
            session.commit()
        count = session.query(DismissedAbsSeries).filter_by(user_id=user.id).count()
        return JSONResponse({"ok": True, "dismissed": True, "dismissed_count": count})
    finally:
        session.close()


@app.post("/import/abs/restore")
def import_abs_restore(
    payload: _AbsDismissPayload,
    user: User = Depends(get_current_user),
):
    sid = (payload.abs_series_id or "").strip()
    if not sid:
        return JSONResponse({"ok": False, "error": "Missing abs_series_id"}, status_code=400)
    session = get_session()
    try:
        session.query(DismissedAbsSeries).filter_by(user_id=user.id, abs_series_id=sid).delete()
        session.commit()
        count = session.query(DismissedAbsSeries).filter_by(user_id=user.id).count()
        return JSONResponse({"ok": True, "dismissed": False, "dismissed_count": count})
    finally:
        session.close()


@app.post("/import/abs/subscribe")
def import_abs_subscribe(
    request: Request,
    payload: _AbsSubscribePayload,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        series_id = _subscribe_to_url(session, user, payload.url)
        series = session.get(Series, series_id)
        _set_impacted_series(request, series_id)

        total_books = 0
        released_books = 0
        in_library_count = 0
        if series:
            session.expire_all()
            books = session.query(Book).filter_by(series_id=series_id).all()
            today = datetime.date.today()
            statuses = (
                {
                    row.book_id: bool(row.in_library)
                    for row in session.query(UserBookStatus)
                    .filter(UserBookStatus.user_id == user.id)
                    .filter(UserBookStatus.book_id.in_([b.id for b in books]))
                    .all()
                }
                if books
                else {}
            )
            total_books = len(books)
            for b in books:
                is_released = b.release_date is None or b.release_date <= today
                if is_released:
                    released_books += 1
                    if statuses.get(b.id):
                        in_library_count += 1
        is_complete = released_books > 0 and in_library_count >= released_books

        return JSONResponse(
            {
                "ok": True,
                "series_id": series_id,
                "series_asin": series.asin if series else None,
                "series_name": series.name if series else None,
                "total_books": total_books,
                "released_books": released_books,
                "in_library_count": in_library_count,
                "is_complete": is_complete,
            }
        )
    except SeriesPageError as exc:
        logger.warning("ABS import subscribe failed for %r (user %s): %s", payload.url, user.username, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("ABS import subscribe unexpected error for %r (user %s)", payload.url, user.username)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    finally:
        session.close()


class _AbsMergePayload(BaseModel):
    target_series_id: int
    source_url: str


def _link_sources_and_refresh(
    session,
    user: User,
    target: Series,
    source_entries: list[tuple[str, str | None]],
) -> None:
    existing_sources = {src.asin.upper() for src in target.sources}
    added = False
    for raw_asin, title in source_entries:
        sa = raw_asin.upper()
        if sa != target.asin.upper() and sa not in existing_sources:
            session.add(SeriesSource(series_id=target.id, asin=sa, title=title, url=_series_url(sa)))
            existing_sources.add(sa)
            added = True
    if added:
        session.commit()

    session.refresh(target, attribute_names=["sources"])
    scraped = fetch_merged_series(target.url, [src.asin for src in target.sources if not src.is_primary])
    update_series_from_scraped(session, target, scraped)
    try:
        reconcile_series_with_cached_asins(session, user.id, target)
    except Exception:
        logger.warning("Non-fatal error reconciling merged series %s", target.id, exc_info=True)


def _merge_source_into_series(session, user: User, target_series_id: int, source_url: str) -> Series:
    if _require_subscription(session, user, target_series_id) is None:
        raise HTTPException(status_code=404, detail="Subscribed series not found")
    target = session.get(Series, target_series_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Series not found")

    _link_sources_and_refresh(session, user, target, [(extract_series_asin(source_url), None)])
    return target


@app.post("/import/abs/merge")
def import_abs_merge(
    request: Request,
    payload: _AbsMergePayload,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        target = _merge_source_into_series(session, user, payload.target_series_id, payload.source_url)
        _set_impacted_series(request, target.id)
        return JSONResponse(
            {
                "ok": True,
                "series_id": target.id,
                "target_asin": target.asin,
                "target_name": target.name,
            }
        )
    except HTTPException:
        raise
    except SeriesPageError as exc:
        logger.warning(
            "ABS import merge failed for %r -> series %s (user %s): %s",
            payload.source_url,
            payload.target_series_id,
            user.username,
            exc,
        )
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        logger.exception("ABS import merge unexpected error")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    finally:
        session.close()


def _book_slot_asins(book: Book) -> set[str]:
    asins = {book.asin.upper()} if book.asin else set()
    for ed in book.editions:
        if ed.asin:
            asins.add(ed.asin.upper())
    return asins


def _series_slot_asins(series: Series) -> set[str]:
    asins: set[str] = set()
    for b in series.books:
        asins.update(_book_slot_asins(b))
    return asins


def _build_merge_candidates(session, user: User, target: Series) -> tuple[list[dict], list[dict]]:
    target_book_asins = _series_slot_asins(target)
    target_series_asins = {target.asin.upper()} | {s.asin.upper() for s in target.sources}

    abs_siblings: dict[str, str] = {}
    abs_cache = _load_abs_series_cache(user.id) or []
    resolved_map = _load_abs_resolved_cache(user.id)
    for entry in abs_cache:
        entry_series_asins: set[str] = set()
        for b in entry.get("books") or []:
            a = (b.get("asin") or "").upper()
            for m in resolved_map.get(a) or []:
                sa = (m.get("series_asin") or "").upper()
                if sa:
                    entry_series_asins.add(sa)
        if entry_series_asins & target_series_asins:
            abs_name = entry.get("name") or "(Unnamed ABS series)"
            for sa in entry_series_asins - target_series_asins:
                abs_siblings.setdefault(sa, abs_name)

    other_series = (
        session.query(Series)
        .join(Subscription)
        .filter(Subscription.user_id == user.id, Series.id != target.id)
        .order_by(Series.name)
        .all()
    )

    suggested: list[dict] = []
    others: list[dict] = []
    for cand in other_series:
        cand_book_asins = _series_slot_asins(cand)
        shared_count = len(target_book_asins & cand_book_asins)
        new_count = 0
        for b in cand.books:
            if not (_book_slot_asins(b) & target_book_asins):
                new_count += 1
        abs_name = abs_siblings.get(cand.asin.upper())
        item = {
            "id": cand.id,
            "asin": cand.asin,
            "name": cand.name,
            "url": cand.url,
            "book_count": len(cand.books),
            "shared_count": shared_count,
            "new_count": new_count,
            "abs_name": abs_name,
        }
        if shared_count > 0 or abs_name:
            suggested.append(item)
        else:
            others.append(item)

    suggested.sort(key=lambda c: (-c["shared_count"], not bool(c["abs_name"]), c["name"].lower()))
    others.sort(key=lambda c: c["name"].lower())
    return suggested, others


@app.get("/series/{series_id}/merge", response_class=HTMLResponse)
def series_merge_page(request: Request, series_id: int, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        if _require_subscription(session, user, series_id) is None:
            raise HTTPException(status_code=404, detail="Series not found")
        target = session.get(Series, series_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Series not found")
        suggested, others = _build_merge_candidates(session, user, target)
        return templates.TemplateResponse(
            "series_merge.html",
            {
                "request": request,
                "user": user,
                "series": target,
                "suggested": suggested,
                "others": others,
                "error": None,
            },
        )
    finally:
        session.close()


@app.post("/series/{series_id}/merge")
def series_merge_submit(
    request: Request,
    series_id: int,
    source_series_id: int = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        if series_id == source_series_id:
            raise HTTPException(status_code=400, detail="Cannot merge a series into itself")
        if _require_subscription(session, user, series_id) is None:
            raise HTTPException(status_code=404, detail="Target series not found")
        source_sub = _require_subscription(session, user, source_series_id)
        if source_sub is None:
            raise HTTPException(status_code=404, detail="Source series not found")
        target = session.get(Series, series_id)
        source = session.get(Series, source_series_id)
        if target is None or source is None:
            raise HTTPException(status_code=404, detail="Series not found")

        preserved_by_asin = _snapshot_user_statuses(session, user.id, source)

        source_entries = [(source.asin.upper(), source.name)] + [
            (src.asin.upper(), src.title) for src in source.sources
        ]
        _link_sources_and_refresh(session, user, target, source_entries)
        _apply_user_statuses(session, user.id, target, preserved_by_asin)

        session.delete(source_sub)
        session.commit()
        remaining_subs = session.query(Subscription).filter_by(series_id=source.id).count()
        if remaining_subs == 0:
            session.delete(source)
            session.commit()

        _set_impacted_series(request, target.id)
        return RedirectResponse(f"/series/{target.id}", status_code=303)
    except SeriesPageError as exc:
        logger.warning("Failed merging series %s into %s: %s", source_series_id, series_id, exc)
        target = session.get(Series, series_id)
        suggested, others = _build_merge_candidates(session, user, target) if target else ([], [])
        return templates.TemplateResponse(
            "series_merge.html",
            {
                "request": request,
                "user": user,
                "series": target,
                "suggested": suggested,
                "others": others,
                "error": f"Merge failed: {exc}",
            },
            status_code=400,
        )
    finally:
        session.close()


def _snapshot_user_statuses(session, user_id: int, series: Series) -> dict[str, tuple[bool, bool, str | None]]:
    preserved: dict[str, tuple[bool, bool, str | None]] = {}
    book_ids = [b.id for b in series.books]
    if not book_ids:
        return preserved
    statuses = {
        s.book_id: s
        for s in session.query(UserBookStatus)
        .filter(UserBookStatus.user_id == user_id, UserBookStatus.book_id.in_(book_ids))
        .all()
    }
    for b in series.books:
        st = statuses.get(b.id)
        if st and (st.acknowledged or st.in_library):
            val = (bool(st.acknowledged), bool(st.in_library), st.matched_asin)
            if b.asin:
                preserved[b.asin.upper()] = val
            for ed in b.editions:
                if ed.asin:
                    preserved.setdefault(ed.asin.upper(), val)
    return preserved


def _apply_user_statuses(
    session,
    user_id: int,
    series: Series,
    preserved: dict[str, tuple[bool, bool, str | None]],
) -> None:
    if not preserved:
        return
    session.refresh(series)
    now = datetime.datetime.utcnow()
    for b in series.books:
        for a in _book_slot_asins(b):
            if a in preserved:
                ack, in_lib, m_asin = preserved[a]
                st = (
                    session.query(UserBookStatus)
                    .filter_by(user_id=user_id, book_id=b.id)
                    .first()
                )
                if st is None:
                    session.add(
                        UserBookStatus(
                            user_id=user_id,
                            book_id=b.id,
                            acknowledged=ack,
                            acknowledged_at=now if ack else None,
                            in_library=in_lib,
                            matched_asin=m_asin,
                            checked_at=now if in_lib else None,
                        )
                    )
                else:
                    if ack and not st.acknowledged:
                        st.acknowledged = True
                        st.acknowledged_at = now
                    if in_lib and not st.in_library:
                        st.in_library = True
                        st.matched_asin = m_asin
                        st.checked_at = now
                break
    session.commit()


def _split_series_source(session, user: User, target: Series, src: SeriesSource) -> Series | None:
    """Removes `src` from `target`, prunes books on `target` that only belonged
    to `src`, and re-subscribes `src.asin` as its own standalone Series while
    preserving user statuses."""
    src_asin = src.asin.upper()
    preserved = _snapshot_user_statuses(session, user.id, target)

    session.delete(src)
    session.commit()
    session.refresh(target, attribute_names=["sources"])

    try:
        remaining_scraped = fetch_merged_series(target.url, [s.asin for s in target.sources if not s.is_primary])
        update_series_from_scraped(session, target, remaining_scraped)
        remaining_asins = {b.asin.upper() for b in remaining_scraped.books if b.asin} | {
            ed.asin.upper() for b in remaining_scraped.books for ed in b.editions if ed.asin
        }
        session.refresh(target)
        for b in list(target.books):
            if not (_book_slot_asins(b) & remaining_asins):
                session.delete(b)
        session.commit()
    except SeriesPageError as exc:
        logger.warning("Failed refreshing target series %s after splitting %s: %s", target.id, src_asin, exc)

    split_series = None
    try:
        split_id = _subscribe_to_url(session, user, _series_url(src_asin))
        split_series = session.get(Series, split_id)
        if split_series is not None:
            _apply_user_statuses(session, user.id, split_series, preserved)
    except SeriesPageError as exc:
        logger.warning("Failed re-subscribing split source %s: %s", src_asin, exc)
    return split_series


@app.post("/series/{series_id}/sources/{source_id}/delete")
def delete_series_source(
    request: Request,
    series_id: int,
    source_id: int,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        if _require_subscription(session, user, series_id) is None:
            raise HTTPException(status_code=404, detail="Subscribed series not found")
        target = session.get(Series, series_id)
        src = session.query(SeriesSource).filter_by(id=source_id, series_id=series_id).first()
        if target is not None and src is not None and not src.is_primary:
            _split_series_source(session, user, target, src)
            _set_impacted_series(request, series_id)
    finally:
        session.close()
    return RedirectResponse(f"/series/{series_id}", status_code=303)


def _require_subscription(session, user: User, series_id: int) -> Subscription | None:
    return session.query(Subscription).filter_by(user_id=user.id, series_id=series_id).first()


def _redirect_series_or_dash(request: Request, series_id: int) -> RedirectResponse:
    referer = request.headers.get("referer", "")
    if referer:
        path = urlparse(referer).path.rstrip("/")
        if path == f"/series/{series_id}":
            return RedirectResponse(f"/series/{series_id}", status_code=303)
    return RedirectResponse("/", status_code=303)


@app.post("/series/{series_id}/refresh")
def refresh_one(request: Request, series_id: int, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        if _require_subscription(session, user, series_id) is None:
            return _redirect_series_or_dash(request, series_id)
    finally:
        session.close()
    refresh_series(series_id)
    _set_impacted_series(request, series_id)
    return _redirect_series_or_dash(request, series_id)


@app.post("/series/{series_id}/toggle-ended")
def toggle_ended(request: Request, series_id: int, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        if _require_subscription(session, user, series_id) is None:
            return _redirect_series_or_dash(request, series_id)
        series = session.get(Series, series_id)
        if series is not None:
            series.ended = not series.ended
            session.commit()
            _set_impacted_series(request, series_id)
    finally:
        session.close()
    return _redirect_series_or_dash(request, series_id)


@app.post("/series/{series_id}/toggle-mute")
def toggle_mute(request: Request, series_id: int, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        subscription = _require_subscription(session, user, series_id)
        if subscription is not None:
            subscription.muted = not subscription.muted
            session.commit()
            _set_impacted_series(request, series_id)
    finally:
        session.close()
    return _redirect_series_or_dash(request, series_id)


@app.post("/series/{series_id}/unsubscribe")
def unsubscribe(request: Request, series_id: int, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        if request.session.get("impacted_series_id") == series_id:
            request.session.pop("impacted_series_id", None)
        subscription = _require_subscription(session, user, series_id)
        if subscription is not None:
            session.delete(subscription)
            session.commit()

            remaining = session.query(Subscription).filter_by(series_id=series_id).count()
            if remaining == 0:
                series = session.get(Series, series_id)
                if series is not None:
                    session.delete(series)
                    session.commit()
    finally:
        session.close()
    return RedirectResponse("/", status_code=303)


@app.get("/series/{series_id}", response_class=HTMLResponse)
def series_detail(
    request: Request,
    series_id: int,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        sub = _require_subscription(session, user, series_id)
        if sub is None:
            raise HTTPException(status_code=404, detail="Series not found or not subscribed")
        series = session.get(Series, series_id)
        if series is None:
            raise HTTPException(status_code=404, detail="Series not found")

        try:
            reconcile_series_with_cached_asins(session, user.id, series)
        except Exception:
            logger.warning(
                "Non-fatal error reconciling series %s with cached ASINs; "
                "rendering series detail with existing library state",
                series_id,
                exc_info=True,
            )

        today = datetime.date.today()
        books = list(series.books)
        books.sort(
            key=lambda b: (
                b.position is None,
                b.position if b.position is not None else 0,
                b.release_date or datetime.date.max,
            )
        )

        statuses = {
            s.book_id: s
            for s in session.query(UserBookStatus).filter_by(user_id=user.id).all()
        }

        db_user = session.get(User, user.id)
        abs_connected = bool(db_user.abs_base_url and db_user.abs_library_id)
        prowlarr_connected = bool(db_user.prowlarr_base_url and db_user.prowlarr_api_key)

        book_entries = []
        released_count = 0
        watchlist_count = 0
        in_library_unack_count = 0

        for b in books:
            st = statuses.get(b.id)
            if b.released:
                released_count += 1
                if not (st and st.acknowledged):
                    watchlist_count += 1
            if st and st.in_library and not st.acknowledged and b.released:
                in_library_unack_count += 1

            rel = ""
            if b.release_date:
                diff_days = (b.release_date - today).days
                rel = humanize_relative(diff_days)

            matched_edition = None
            if st and st.in_library and st.matched_asin:
                matched_edition = next(
                    (ed for ed in b.editions if ed.asin == st.matched_asin), None
                )

            book_entries.append(
                {
                    "book": b,
                    "status": st,
                    "relative": rel,
                    "matched_edition": matched_edition,
                }
            )

        series_cover = next((b.cover_image for b in books if b.cover_image), None)
        _set_impacted_series(request, series.id)

        abs_last_scanned_at = (
            session.query(func.max(UserBookStatus.checked_at))
            .filter(UserBookStatus.user_id == user.id)
            .scalar()
        )

        source_titles: dict[str, str] = {}
        if series.sources:
            resolved_cache = None
            for src in series.sources:
                if src.title:
                    source_titles[src.asin] = src.title
                else:
                    if resolved_cache is None:
                        resolved_cache = _load_abs_resolved_cache(user.id)
                    found_title = next(
                        (
                            m["series_title"]
                            for lst in resolved_cache.values()
                            for m in (lst or [])
                            if (m.get("series_asin") or "").upper() == src.asin.upper() and m.get("series_title")
                        ),
                        None,
                    )
                    if found_title:
                        source_titles[src.asin] = found_title

        return templates.TemplateResponse(
            "series_detail.html",
            {
                "request": request,
                "user": user,
                "series": series,
                "subscription": sub,
                "books": books,
                "book_entries": book_entries,
                "series_cover": series_cover,
                "released_count": released_count,
                "watchlist_count": watchlist_count,
                "in_library_unack_count": in_library_unack_count,
                "abs_connected": abs_connected,
                "abs_scanning": is_user_scanning(user.id),
                "abs_last_scanned_at": abs_last_scanned_at,
                "prowlarr_connected": prowlarr_connected,
                "source_titles": source_titles,
            },
        )
    finally:
        session.close()


@app.post("/series/{series_id}/acknowledge-in-library")
def acknowledge_in_library(
    request: Request,
    series_id: int,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        sub = _require_subscription(session, user, series_id)
        if sub is None:
            raise HTTPException(status_code=404, detail="Series not found")
        series = session.get(Series, series_id)
        if series is None:
            raise HTTPException(status_code=404, detail="Series not found")

        try:
            reconcile_series_with_cached_asins(session, user.id, series)
        except Exception:
            logger.warning(
                "Failed pre-reconciling series %s with cached ASINs before bulk acknowledge; "
                "safe to proceed with acknowledging books already confirmed in library. "
                "Any newly cached ASINs will reconcile on the next scan.",
                series_id,
                exc_info=True,
            )

        now = datetime.datetime.utcnow()
        for book in series.books:
            if not book.released:
                continue
            status = session.query(UserBookStatus).filter_by(user_id=user.id, book_id=book.id).first()
            if status is not None and status.in_library and not status.acknowledged:
                status.acknowledged = True
                status.acknowledged_at = now
        session.commit()
        _set_impacted_series(request, series_id)
    finally:
        session.close()

    return RedirectResponse(f"/series/{series_id}", status_code=303)


def _require_subscription_for_book(session, user: User, book_id: int) -> Book | None:
    """Returns the Book if the user is subscribed to its series, else None. Book has
    no user_id of its own (it's a shared row across subscribers), so every book-scoped
    action needs this same guard the series-scoped actions below already use."""
    book = session.get(Book, book_id)
    if book is None:
        return None
    if _require_subscription(session, user, book.series_id) is None:
        return None
    return book


@app.get("/books/{book_id}/download", response_class=HTMLResponse)
def download_book_form(
    request: Request,
    book_id: int,
    query: str | None = None,
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        book = _require_subscription_for_book(session, user, book_id)
        if book is None:
            return RedirectResponse("/", status_code=303)

        db_user = session.get(User, user.id)
        if not (db_user.prowlarr_base_url and db_user.prowlarr_api_key):
            return RedirectResponse("/account/integrations", status_code=303)

        search_query = query.strip() if query and query.strip() else book.title
        error = None
        results = []
        try:
            results = ProwlarrClient(db_user.prowlarr_base_url, db_user.prowlarr_api_key).search(search_query)
        except ProwlarrError as exc:
            error = str(exc)
            logger.warning("Prowlarr search failed for user %s, query %r: %s", user.username, search_query, exc)

        return templates.TemplateResponse(
            "book_download.html",
            {
                "request": request,
                "user": user,
                "book": book,
                "search_query": search_query,
                "results": results,
                "error": error,
            },
        )
    finally:
        session.close()


@app.post("/books/{book_id}/download/grab")
def download_book_grab(
    book_id: int,
    guid: str = Form(...),
    indexer_id: int = Form(...),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        book = _require_subscription_for_book(session, user, book_id)
        if book is None:
            return RedirectResponse("/", status_code=303)

        db_user = session.get(User, user.id)
        if not (db_user.prowlarr_base_url and db_user.prowlarr_api_key):
            return RedirectResponse("/account/integrations", status_code=303)

        stmt = (
            sqlite_insert(UserBookStatus)
            .values(user_id=user.id, book_id=book.id)
            .on_conflict_do_nothing(index_elements=["user_id", "book_id"])
        )
        session.execute(stmt)
        status = session.query(UserBookStatus).filter_by(user_id=user.id, book_id=book.id).first()

        try:
            ProwlarrClient(db_user.prowlarr_base_url, db_user.prowlarr_api_key).grab(guid, indexer_id)
            status.requested_at = datetime.datetime.utcnow()
            status.last_error = None
        except ProwlarrError as exc:
            status.last_error = str(exc)[:500]
            logger.warning("Prowlarr grab failed for user %s, book id %s: %s", user.username, book_id, exc)
        session.commit()
    finally:
        session.close()
    return RedirectResponse("/", status_code=303)


def _watchlist_query(
    session,
    user: User,
    unacknowledged_only: bool = True,
    include_status: bool = False,
):
    """Released books in the user's non-muted subscriptions. If unacknowledged_only
    is True, excludes books with an acknowledged UserBookStatus row."""
    entities = (Book, Series, UserBookStatus) if include_status else (Book, Series)
    query = (
        session.query(*entities)
        .join(Series)
        .join(Subscription, Subscription.series_id == Series.id)
        .filter(
            Subscription.user_id == user.id,
            Subscription.muted.is_(False),
            Book.release_date.isnot(None),
            Book.release_date <= datetime.date.today(),
        )
    )
    if include_status:
        query = query.outerjoin(
            UserBookStatus,
            and_(
                UserBookStatus.book_id == Book.id,
                UserBookStatus.user_id == user.id,
            ),
        )
    if unacknowledged_only:
        acknowledged_book_ids = (
            session.query(UserBookStatus.book_id)
            .filter(UserBookStatus.user_id == user.id, UserBookStatus.acknowledged.is_(True))
            .subquery()
        )
        query = query.filter(Book.id.notin_(acknowledged_book_ids))
    return query.order_by(Book.release_date.asc(), Series.name.asc(), Book.position.asc(), Book.id.asc())


@app.get("/watchlist", response_class=HTMLResponse)
def watchlist(request: Request, user: User = Depends(get_current_user)):
    series_id_param = request.query_params.get("series_id")
    if series_id_param and series_id_param.isdigit():
        return RedirectResponse(f"/series/{series_id_param}", status_code=302)

    session = get_session()
    try:
        rows = _watchlist_query(
            session, user, unacknowledged_only=False, include_status=True
        ).all()
        entries = [
            {
                "book": book,
                "series": series,
                "acknowledged": bool(status and status.acknowledged),
                "in_library": bool(status and status.in_library),
                "library_checked": bool(status and status.checked_at is not None),
            }
            for book, series, status in rows
        ]
        unacknowledged_count = sum(1 for e in entries if not e["acknowledged"])
        abs_connected = bool(user.abs_base_url and user.abs_library_id)
        return templates.TemplateResponse(
            "watchlist.html",
            {
                "request": request,
                "user": user,
                "entries": entries,
                "unacknowledged_count": unacknowledged_count,
                "abs_connected": abs_connected,
            },
        )
    finally:
        session.close()


def _acknowledge_book(session, user: User, book: Book) -> None:
    now = datetime.datetime.utcnow()
    stmt = (
        sqlite_insert(UserBookStatus)
        .values(
            user_id=user.id,
            book_id=book.id,
            acknowledged=True,
            acknowledged_at=now,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "book_id"],
            set_={
                "acknowledged": True,
                "acknowledged_at": now,
            },
        )
    )
    session.execute(stmt)


def _unacknowledge_book(session, user: User, book: Book) -> None:
    status = session.query(UserBookStatus).filter_by(user_id=user.id, book_id=book.id).first()
    if status is not None:
        status.acknowledged = False
        status.acknowledged_at = None



@app.post("/books/{book_id}/acknowledge")
def acknowledge_book(
    request: Request,
    book_id: int,
    return_to: str | None = Form(None),
    user: User = Depends(get_current_user),
):
    raw_return_to = return_to or request.query_params.get("return_to")
    redirect_url = _safe_return_to(raw_return_to, default="/watchlist") or "/watchlist"
    session = get_session()
    try:
        book = _require_subscription_for_book(session, user, book_id)
        if book is None:
            return _json_or_redirect(
                request,
                {"ok": False, "error": "Book not found or not subscribed"},
                redirect_url,
                status_code=404,
            )
        _acknowledge_book(session, user, book)
        session.commit()
    finally:
        session.close()
    return _json_or_redirect(
        request,
        {"ok": True, "book_id": book_id, "acknowledged": True},
        redirect_url,
    )


@app.post("/books/{book_id}/unacknowledge")
def unacknowledge_book(
    request: Request,
    book_id: int,
    return_to: str | None = Form(None),
    user: User = Depends(get_current_user),
):
    raw_return_to = return_to or request.query_params.get("return_to")
    redirect_url = _safe_return_to(raw_return_to, default="/watchlist") or "/watchlist"
    session = get_session()
    try:
        book = _require_subscription_for_book(session, user, book_id)
        if book is None:
            return _json_or_redirect(
                request,
                {"ok": False, "error": "Book not found or not subscribed"},
                redirect_url,
                status_code=404,
            )
        _unacknowledge_book(session, user, book)
        session.commit()
    finally:
        session.close()
    return _json_or_redirect(
        request,
        {"ok": True, "book_id": book_id, "acknowledged": False},
        redirect_url,
    )


@app.post("/watchlist/acknowledge-all")
def acknowledge_all(
    request: Request,
    library_filter: str | None = Form(None),
    book_ids: str | None = Form(None),
    user: User = Depends(get_current_user),
):
    session = get_session()
    try:
        rows = _watchlist_query(session, user).all()
        if book_ids:
            target_ids = {int(x) for x in book_ids.split(",") if x.strip().isdigit()}
            rows = [r for r in rows if r[0].id in target_ids]
        elif library_filter in ("in_library", "in_library_unacknowledged"):
            in_lib_ids = {
                s.book_id
                for s in session.query(UserBookStatus.book_id)
                .filter(
                    UserBookStatus.user_id == user.id,
                    UserBookStatus.in_library.is_(True),
                )
                .all()
            }
            rows = [r for r in rows if r[0].id in in_lib_ids]
        elif library_filter == "not_in_library":
            in_lib_ids = {
                s.book_id
                for s in session.query(UserBookStatus.book_id)
                .filter(
                    UserBookStatus.user_id == user.id,
                    UserBookStatus.in_library.is_(True),
                )
                .all()
            }
            rows = [r for r in rows if r[0].id not in in_lib_ids]
        elif library_filter in ("not_in_library_acknowledged", "missing_acknowledged"):
            rows = []

        acknowledged_ids = []
        for book, _series in rows:
            _acknowledge_book(session, user, book)
            acknowledged_ids.append(book.id)
        session.commit()

        return _json_or_redirect(
            request,
            {"ok": True, "acknowledged_ids": acknowledged_ids, "count": len(acknowledged_ids)},
            "/watchlist",
        )
    finally:
        session.close()


@app.get("/admin/health", response_class=HTMLResponse)
def admin_health(request: Request, admin: User = Depends(require_admin)):
    session = get_session()
    try:
        unhealthy = (
            session.query(Series)
            .filter(Series.consecutive_failures > 0)
            .order_by(Series.consecutive_failures.desc())
            .all()
        )
        never_checked = session.query(Series).filter(Series.last_checked.is_(None)).all()
        return templates.TemplateResponse(
            "admin_health.html",
            {
                "request": request,
                "user": admin,
                "unhealthy": unhealthy,
                "never_checked": never_checked,
                "debug_logging_enabled": is_debug_enabled(),
            },
        )
    finally:
        session.close()


@app.post("/admin/debug-logging/toggle")
def admin_toggle_debug_logging(admin: User = Depends(require_admin)):
    enabled = not is_debug_enabled()
    set_debug_logging(enabled)
    logger.info("Debug logging %s by admin %s", "enabled" if enabled else "disabled", admin.username)
    return RedirectResponse("/admin/health", status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, admin: User = Depends(require_admin)):
    session = get_session()
    try:
        users = session.query(User).order_by(User.created_at).all()
        return templates.TemplateResponse(
            "admin_users.html",
            {"request": request, "user": admin, "users": users, "error": None},
        )
    finally:
        session.close()


@app.post("/admin/users")
def admin_create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    is_admin: bool = Form(False),
    admin: User = Depends(require_admin),
):
    username = username.strip()
    session = get_session()
    try:
        users = session.query(User).order_by(User.created_at).all()

        if not username or not password:
            error = "Username and password are required."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif session.query(User).filter_by(username=username).first() is not None:
            error = "That username is already taken."
        else:
            new_user = User(username=username, password_hash=hash_password(password), is_admin=is_admin)
            session.add(new_user)
            session.commit()
            return RedirectResponse("/admin/users", status_code=303)

        return templates.TemplateResponse(
            "admin_users.html",
            {"request": request, "user": admin, "users": users, "error": error},
        )
    finally:
        session.close()


@app.post("/admin/users/{target_user_id}/toggle-admin")
def admin_toggle_admin(target_user_id: int, admin: User = Depends(require_admin)):
    session = get_session()
    try:
        target = session.get(User, target_user_id)
        if target is not None:
            remaining_admins = session.query(User).filter_by(is_admin=True).count()
            if not (target.is_admin and remaining_admins <= 1):
                target.is_admin = not target.is_admin
                session.commit()
    finally:
        session.close()
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{target_user_id}/delete")
def admin_delete_user(target_user_id: int, admin: User = Depends(require_admin)):
    session = get_session()
    try:
        if target_user_id != admin.id:
            target = session.get(User, target_user_id)
            if target is not None:
                subscribed_series_ids = [
                    sub.series_id for sub in session.query(Subscription).filter_by(user_id=target.id).all()
                ]
                session.delete(target)
                session.commit()

                for series_id in subscribed_series_ids:
                    remaining = session.query(Subscription).filter_by(series_id=series_id).count()
                    if remaining == 0:
                        series = session.get(Series, series_id)
                        if series is not None:
                            session.delete(series)
                session.commit()
    finally:
        session.close()
    return RedirectResponse("/admin/users", status_code=303)


class PushSubscriptionIn(BaseModel):
    endpoint: str
    keys: dict[str, str]


class PushUnsubscribeIn(BaseModel):
    endpoint: str


@app.get("/push/vapid-public-key")
def vapid_public_key(user: User = Depends(get_current_user)):
    return {"key": get_vapid_public_key_b64()}


@app.post("/push/subscribe")
def push_subscribe(payload: PushSubscriptionIn, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        existing = session.query(PushSubscription).filter_by(endpoint=payload.endpoint).first()
        if existing is None:
            session.add(
                PushSubscription(
                    user_id=user.id,
                    endpoint=payload.endpoint,
                    p256dh=payload.keys["p256dh"],
                    auth=payload.keys["auth"],
                )
            )
        else:
            existing.user_id = user.id
            existing.p256dh = payload.keys["p256dh"]
            existing.auth = payload.keys["auth"]
        session.commit()
    finally:
        session.close()
    return {"ok": True}


@app.post("/push/unsubscribe")
def push_unsubscribe(payload: PushUnsubscribeIn, user: User = Depends(get_current_user)):
    session = get_session()
    try:
        session.query(PushSubscription).filter_by(endpoint=payload.endpoint, user_id=user.id).delete()
        session.commit()
    finally:
        session.close()
    return {"ok": True}
