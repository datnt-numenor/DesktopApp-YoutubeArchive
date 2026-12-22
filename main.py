import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

import crud
import i18n
from i18n import tr
from cover_color import CoverColors, cover_colors
from last_played import LastPlayed, read_last_played, write_last_played
from auth import (
    authenticate_desktop_user,
    change_desktop_password,
    clear_login_cookie,
    csrf_token_for_request,
    desktop_password_is_configured,
    get_current_user,
    get_optional_user,
    require_csrf,
    revoke_sessions,
    set_csrf_cookie,
    set_initial_desktop_password,
    set_login_cookie,
)
from config import BASE_DIR, settings
from database import AsyncSessionLocal, get_session, init_db
from downloader import (
    canonicalize_playlist_url,
    extract_playlist_id_from_url,
    request_download_shutdown,
    reset_download_shutdown,
)
from media_import import receive_mp3_upload
from managed_ytdlp import ManagedYtDlpError, ensure_ytdlp_binary, get_ytdlp_status
from models import PlaylistSource, SyncEventType, SyncRunStatus, User
from schemas import (
    BaseResponse,
    CoverColorsResponse,
    CustomPlaylistCreateRequest,
    LastPlayedRequest,
    LibraryVideosAddRequest,
    OrphanedMediaDeleteRequest,
    OrphanedMediaFileSchema,
    OrphanedMediaResponse,
    PasswordChangeRequest,
    PlaylistAutoSyncRequest,
    PlaylistAddRequest,
    PlaylistAddResponse,
    PlaylistSearchVideoSchema,
    PlaylistTrackSchema,
    SyncScheduleRequest,
    SyncRequest,
    TaskResponse,
    TaskStatusResponse,
    YtDlpStatusResponse,
    YoutubeVideosAddRequest,
)
from storage import storage
from sync_lock import SyncAlreadyRunning, sync_process_lock
from tasks import (
    enqueue_custom_youtube_import,
    enqueue_metadata_import,
    enqueue_sync,
    get_task_status,
    list_task_statuses,
)
from windows_scheduler import (
    WindowsSchedulerError,
    get_scheduled_sync_info,
    install_scheduled_sync,
    set_scheduled_sync_time,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
LOCAL_HOSTS = ["127.0.0.1", "localhost"]
ASSET_VERSION = "20261222-tuneshelf-green"

@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await init_db()
    reset_download_shutdown()
    async with AsyncSessionLocal() as cleanup_session:
        try:
            await crud.fail_interrupted_app_sync_runs(cleanup_session)
            await crud.cleanup_sync_history(cleanup_session)
        except Exception:  # noqa: BLE001 - maintenance must not prevent the desktop app from opening
            await cleanup_session.rollback()
            logger.exception("Could not clean sync history during startup; continuing")
        try:
            users = list((await cleanup_session.execute(select(User))).scalars().all())
            for user in users:
                await crud.recalculate_user_storage(cleanup_session, user, settings.downloads_dir.parent)
        except Exception:  # noqa: BLE001 - a stale usage figure must not keep the app from opening
            await cleanup_session.rollback()
            logger.exception("Could not recalculate storage usage during startup; continuing")
    # Automatic sync is owned by Windows Task Scheduler, which also runs while the app is closed.
    try:
        yield
    finally:
        # Without this, shutdown waits for the current yt-dlp download (up to an hour) and the
        # process lingers invisibly while still holding the sync lock.
        await asyncio.to_thread(request_download_shutdown)


app = FastAPI(title=settings.app_name, lifespan=lifespan)
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)
# The server only listens on 127.0.0.1, but a web page can point its own domain at that address
# (DNS rebinding) and talk to the app as same-origin. Rejecting other Host headers blocks that.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.exception_handler(HTTPException)
async def translated_http_exception_handler(request: Request, exc: HTTPException):
    if isinstance(exc.detail, str):
        exc = HTTPException(status_code=exc.status_code, detail=tr(exc.detail), headers=exc.headers)
    return await http_exception_handler(request, exc)
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def format_duration(seconds: int | None) -> str:
    if not seconds:
        return "00:00"
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_bytes(value: int | None) -> str:
    if not value:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(value)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"


def format_gigabytes(value: int | None) -> str:
    size = float(value or 0) / (1024 * 1024 * 1024)
    if size == 0:
        return "0 GB"
    if size < 0.1:
        return f"{size:.2f} GB"
    if size < 10:
        return f"{size:.1f} GB"
    return f"{size:.0f} GB"


def format_local_datetime(value: object, weekday: bool = False, date_only: bool = False, language: str = "vi") -> str:
    """Render a timestamp as dd/mm/yyyy in local time; unknown text passes through.

    SQLite returns naive datetimes for values the app stored in UTC, so naive datetime objects are
    UTC. Naive strings come from Task Scheduler, which already reports local time.
    """
    if not value:
        return ""
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        has_seconds = True
    else:
        text_value = str(value).strip()
        try:
            moment = datetime.fromisoformat(text_value)
        except ValueError:
            return text_value
        has_seconds = text_value.count(":") >= 2
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    if date_only:
        label = moment.strftime("%d/%m/%Y")
    else:
        label = moment.strftime("%d/%m/%Y %H:%M:%S" if has_seconds else "%d/%m/%Y %H:%M")
    return f"{i18n.WEEKDAYS[language][moment.weekday()]}, {label}" if weekday else label


@pass_context
def local_datetime_filter(context, value: object, weekday: bool = False, date_only: bool = False) -> str:
    return format_local_datetime(value, weekday=weekday, date_only=date_only, language=context.get("lang", "vi"))


templates.env.filters["duration"] = format_duration
templates.env.filters["bytes"] = format_bytes
templates.env.filters["local_datetime"] = local_datetime_filter


@pass_context
def stored_text_filter(context, value: object) -> str:
    return i18n.translate_text(context.get("lang", "vi"), value)


templates.env.filters["tr_text"] = stored_text_filter


def translated_task(task) -> dict[str, object]:
    """Task progress as sent to the page, with stored error messages in the UI language."""
    data = task.to_dict()
    language = i18n.current_language()
    if data.get("error"):
        data["error"] = i18n.translate_text(language, data["error"])
    for item in data.get("errors") or []:
        if item.get("message"):
            item["message"] = i18n.translate_text(language, item["message"])
    return data


def calculate_storage_percent(user: User) -> int:
    if not user.storage_quota_bytes:
        return 0
    return min(100, round((user.storage_used_bytes / user.storage_quota_bytes) * 100))


def calculate_storage_level(percent: int) -> str:
    if percent >= 100:
        return "full"
    if percent >= 95:
        return "danger"
    if percent >= 80:
        return "warning"
    return "normal"


async def build_topbar_stats(session: AsyncSession, user: User) -> dict[str, object]:
    storage_percent = calculate_storage_percent(user)
    return {
        "downloaded_count": await crud.count_downloaded_media(session, user.id),
        "storage_percent": storage_percent,
        "storage_level": calculate_storage_level(storage_percent),
        "storage_used_label": format_gigabytes(user.storage_used_bytes),
        "storage_quota_label": format_gigabytes(user.storage_quota_bytes),
    }


async def build_shell_context(
    session: AsyncSession,
    user: User,
    *,
    playlists: list | None = None,
    active_playlist_id: int | None = None,
) -> dict[str, object]:
    """Data for the sidebar on every signed-in page; pass `playlists` when they are already loaded."""
    return {
        "topbar_stats": await build_topbar_stats(session, user),
        "sidebar_playlists": (
            playlists if playlists is not None else await crud.list_sidebar_playlists(session, user.id)
        ),
        "active_playlist_id": active_playlist_id,
    }


async def video_cover_colors(session: AsyncSession, owner_id: str, video_id: int | None) -> CoverColors | None:
    """Colours of a song's saved cover, or None when there is no saved cover to read."""
    if video_id is None:
        return None
    try:
        path = await crud.get_thumbnail_path_for_video(session, owner_id, video_id)
    except HTTPException:
        return None
    return await asyncio.to_thread(cover_colors, path if path.is_absolute() else BASE_DIR / path)


async def build_continue_listening(session: AsyncSession, user: User, playlists: list) -> dict[str, object] | None:
    """The playlist on top of the dashboard: the last one played, else the newest with saved songs."""
    playable = {playlist.id: playlist for playlist in playlists if playlist.downloaded_count}
    played = await asyncio.to_thread(read_last_played)
    if played and played.playlist_id in playable:
        try:
            entry = await crud.get_playlist_video_for_owner(session, played.playlist_id, played.video_id, user.id)
        except HTTPException:
            entry = None
        if entry and entry.hidden_at is None and entry.local_file_path:
            return {"playlist": playable[played.playlist_id], "video_id": entry.video.id, "title": entry.video.title}
    if not playable:
        return None
    return {"playlist": next(iter(playable.values())), "video_id": None, "title": None}


def safe_next_path(next_path: str | None) -> str:
    r"""Allow only same-site paths after login.

    Browsers treat "\" like "/" in URLs, so "/\evil.com" would act as "//evil.com"; control
    characters can be stripped by the browser with the same effect. Reject both outright.
    """
    if not next_path or not next_path.startswith("/") or next_path.startswith("//"):
        return "/"
    if "\\" in next_path or any(ord(character) < 32 or ord(character) == 127 for character in next_path):
        return "/"
    parsed = urlparse(next_path)
    if parsed.scheme or parsed.netloc:
        return "/"
    return next_path


def login_redirect(request: Request) -> RedirectResponse:
    return RedirectResponse(f"/login?next={request.url.path}", status_code=status.HTTP_303_SEE_OTHER)


def render_template(request: Request, template_name: str, context: dict[str, object], status_code: int = 200):
    csrf_token = csrf_token_for_request(request)
    language = i18n.current_language()
    context = {
        **context,
        "lang": language,
        "_": lambda message, **values: i18n.translate(language, message, **values),
        "js_messages": i18n.js_messages(language),
        "weekday_names": i18n.WEEKDAYS[language],
        "csrf_token": csrf_token,
        "csrf_cookie_name": settings.csrf_cookie_name,
        "csrf_header_name": settings.csrf_header_name,
        "asset_version": ASSET_VERSION,
    }
    response = templates.TemplateResponse(request, template_name, context, status_code=status_code)
    set_csrf_cookie(response, csrf_token)
    return response


async def read_form_fields(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] if values else "" for key, values in parsed.items()}


@app.get("/healthz")
async def healthz(session: AsyncSession = Depends(get_session)) -> JSONResponse:
    try:
        await session.execute(text("select 1"))
    except Exception:  # noqa: BLE001
        logger.exception("Database health check failed")
        return JSONResponse({"status": "degraded", "database": False}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    return JSONResponse({"status": "ok", "database": True})


@app.get("/login")
async def login_page(
    request: Request,
    next: str | None = None,
    current_user: User | None = Depends(get_optional_user),
    session: AsyncSession = Depends(get_session),
):
    if current_user:
        return RedirectResponse(safe_next_path(next), status_code=status.HTTP_303_SEE_OTHER)
    return render_template(
        request,
        "login.html",
        {
            "request": request,
            "app_name": settings.app_name,
            "user": None,
            "next": safe_next_path(next),
            "error": None,
            "message": None,
            "needs_setup": not await desktop_password_is_configured(session),
        },
    )


@app.post("/login")
@limiter.limit("10/minute")
async def login(
    request: Request,
    session: AsyncSession = Depends(get_session),
    _csrf: None = Depends(require_csrf),
):
    form = await read_form_fields(request)
    password = form.get("password", "")
    password_confirm = form.get("password_confirm", "")
    next_path = form.get("next")
    needs_setup = not await desktop_password_is_configured(session)

    if needs_setup:
        if password != password_confirm:
            return render_template(
                request,
                "login.html",
                {
                    "request": request,
                    "app_name": settings.app_name,
                    "user": None,
                    "next": safe_next_path(next_path),
                    "error": tr("The two passwords do not match."),
                    "message": None,
                    "needs_setup": True,
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        try:
            user = await set_initial_desktop_password(session, password)
        except HTTPException as exc:
            return render_template(
                request,
                "login.html",
                {
                    "request": request,
                    "app_name": settings.app_name,
                    "user": None,
                    "next": safe_next_path(next_path),
                    "error": tr(str(exc.detail)),
                    "message": None,
                    "needs_setup": True,
                },
                status_code=exc.status_code,
            )
    else:
        user = await authenticate_desktop_user(session, password)

    if not user:
        return render_template(
            request,
            "login.html",
            {
                "request": request,
                "app_name": settings.app_name,
                "user": None,
                "next": safe_next_path(next_path),
                "error": tr("Password is incorrect or temporarily locked."),
                "message": None,
                "needs_setup": False,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    response = RedirectResponse(safe_next_path(next_path), status_code=status.HTTP_303_SEE_OTHER)
    set_login_cookie(response, user)
    return response


@app.post("/language")
@limiter.limit("30/minute")
async def change_language(request: Request, _csrf: None = Depends(require_csrf)) -> RedirectResponse:
    form = await read_form_fields(request)
    language = form.get("language", "")
    if language not in i18n.LANGUAGES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported language")
    await asyncio.to_thread(i18n.set_language, language)
    return RedirectResponse(safe_next_path(form.get("next")), status_code=status.HTTP_303_SEE_OTHER)


@app.post("/logout")
@limiter.limit("30/minute")
async def logout(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User | None = Depends(get_optional_user),
    _csrf: None = Depends(require_csrf),
) -> RedirectResponse:
    if current_user is not None:
        # Clearing the cookie alone would leave a copied cookie valid for the rest of its 7 days.
        await revoke_sessions(session, current_user)
    response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    clear_login_cookie(response)
    return response


@app.get("/")
async def index(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User | None = Depends(get_optional_user),
):
    if not current_user:
        return login_redirect(request)
    playlists = await crud.list_playlists(session, current_user.id)
    sync_history = await crud.get_today_sync_history(session, current_user.id)
    continue_listening = await build_continue_listening(session, current_user, playlists)
    page_colors = await video_cover_colors(
        session, current_user.id, continue_listening["playlist"].cover_video_id if continue_listening else None
    )
    return render_template(
        request,
        "index.html",
        {
            "request": request,
            "app_name": settings.app_name,
            "playlists": playlists,
            "sync_history": sync_history,
            "user": current_user,
            "continue_listening": continue_listening,
            "page_colors": page_colors,
            **await build_shell_context(session, current_user, playlists=playlists),
        },
    )


HISTORY_DAYS_PER_PAGE = 10
HISTORY_EVENT_LIST_LIMIT = 200
HISTORY_EVENT_LISTS = {
    "failed": SyncEventType.DOWNLOAD_FAILED,
    "unavailable": SyncEventType.UNAVAILABLE,
}


@app.get("/history")
async def scheduled_sync_history_page(
    request: Request,
    date_from: str | None = None,
    date_to: str | None = None,
    playlist_id: str | None = None,
    result_status: str | None = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    show: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: User | None = Depends(get_optional_user),
):
    if not current_user:
        return login_redirect(request)

    today = date.today()
    earliest = today - timedelta(days=29)

    def parse_date(value: str | None, fallback: date) -> date:
        try:
            return date.fromisoformat(value) if value else fallback
        except ValueError:
            return fallback

    selected_from = max(earliest, min(parse_date(date_from, earliest), today))
    selected_to = max(earliest, min(parse_date(date_to, today), today))
    if selected_from > selected_to:
        selected_from = selected_to

    allowed_statuses = {
        SyncRunStatus.COMPLETED.value: SyncRunStatus.COMPLETED,
        SyncRunStatus.PARTIAL.value: SyncRunStatus.PARTIAL,
        SyncRunStatus.FAILED.value: SyncRunStatus.FAILED,
    }
    selected_status = result_status if result_status in allowed_statuses else ""
    history = await crud.get_scheduled_sync_history(
        session,
        current_user.id,
        date_from=selected_from,
        date_to=selected_to,
        playlist_filter=playlist_id,
        status_filter=allowed_statuses.get(selected_status),
        page=page,
        page_size=HISTORY_DAYS_PER_PAGE,
    )
    query_values = {
        "date_from": selected_from.isoformat(),
        "date_to": selected_to.isoformat(),
        "playlist_id": playlist_id or "",
        "status": selected_status,
    }
    selected_list = show if show in HISTORY_EVENT_LISTS else ""
    event_list = None
    if selected_list:
        event_list = await crud.list_scheduled_sync_events(
            session,
            current_user.id,
            HISTORY_EVENT_LISTS[selected_list],
            date_from=selected_from,
            date_to=selected_to,
            playlist_filter=playlist_id,
            status_filter=allowed_statuses.get(selected_status),
            limit=HISTORY_EVENT_LIST_LIMIT,
        )
    # Page and list links keep each other's state; the list link starts again from page 1.
    list_query = {**query_values, "show": selected_list} if selected_list else query_values

    def page_url(target_page: int) -> str:
        return f"/history?{urlencode({**list_query, 'page': target_page})}"

    def list_url(name: str) -> str:
        """Open a counter's list, or close it when it is already open."""
        return f"/history?{urlencode(query_values if name == selected_list else {**query_values, 'show': name})}"

    return render_template(
        request,
        "history.html",
        {
            "request": request,
            "app_name": settings.app_name,
            "user": current_user,
            **await build_shell_context(session, current_user),
            "history": history,
            "filters": query_values,
            "selected_list": selected_list,
            "event_list": event_list,
            "event_list_limit": HISTORY_EVENT_LIST_LIMIT,
            "list_urls": {name: list_url(name) for name in HISTORY_EVENT_LISTS},
            "close_list_url": f"/history?{urlencode(query_values)}",
            "previous_url": page_url(history["page"] - 1) if history["page"] > 1 else None,
            "next_url": page_url(history["page"] + 1) if history["page"] < history["total_pages"] else None,
        },
    )


SCHEDULED_SYNC_CACHE_SECONDS = 30.0
_scheduled_sync_cache: tuple[float, object, str | None] | None = None


async def cached_scheduled_sync_info() -> tuple[object, str | None]:
    global _scheduled_sync_cache
    if _scheduled_sync_cache and time.monotonic() - _scheduled_sync_cache[0] < SCHEDULED_SYNC_CACHE_SECONDS:
        return _scheduled_sync_cache[1], _scheduled_sync_cache[2]
    info, error = None, None
    try:
        info = await asyncio.to_thread(get_scheduled_sync_info)
    except WindowsSchedulerError as exc:
        error = str(exc)
    _scheduled_sync_cache = (time.monotonic(), info, error)
    return info, error


def invalidate_scheduled_sync_cache() -> None:
    global _scheduled_sync_cache
    _scheduled_sync_cache = None


@app.get("/settings")
async def settings_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User | None = Depends(get_optional_user),
):
    if not current_user:
        return login_redirect(request)
    storage_percent = calculate_storage_percent(current_user)
    yt_dlp_status_info = await asyncio.to_thread(get_ytdlp_status)
    return render_template(
        request,
        "settings.html",
        {
            "request": request,
            "app_name": settings.app_name,
            "user": current_user,
            # Asking Task Scheduler takes seconds, so the schedule cards render as placeholders and
            # app.js fills them in from /api/sync-schedule.
            "schedule_loading": True,
            "yt_dlp_status": yt_dlp_status_info,
            "storage_percent": storage_percent,
            **await build_shell_context(session, current_user),
            "playlist_quota": current_user.playlist_quota,
            "downloads_dir": str(settings.downloads_dir),
        },
    )


@app.get("/api/sync-schedule", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def sync_schedule_cards(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """HTML for the schedule and sync-status cards, rendered with the same template as the page."""
    del current_user
    scheduled_sync, scheduled_sync_error = await cached_scheduled_sync_info()
    response = render_template(
        request,
        "_sync_schedule_cards.html",
        {
            "request": request,
            "schedule_loading": False,
            "scheduled_sync": scheduled_sync,
            "scheduled_sync_error": scheduled_sync_error,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/yt-dlp/status", response_model=YtDlpStatusResponse)
@limiter.limit("60/minute")
async def yt_dlp_status(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> YtDlpStatusResponse:
    del request, current_user
    return YtDlpStatusResponse(**await asyncio.to_thread(get_ytdlp_status))


@app.post("/api/yt-dlp/check", response_model=YtDlpStatusResponse)
@limiter.limit("6/minute")
async def check_yt_dlp_update(
    request: Request,
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> YtDlpStatusResponse:
    del request, current_user
    try:
        await asyncio.to_thread(ensure_ytdlp_binary, force_update=True)
    except ManagedYtDlpError:
        # The failure is recorded in the updater state and shown through last_error.
        logger.warning("Manual yt-dlp update check failed", exc_info=True)
    return YtDlpStatusResponse(**await asyncio.to_thread(get_ytdlp_status))


@app.post("/settings/storage/open-folder", response_model=BaseResponse)
@limiter.limit("20/minute")
async def open_storage_folder(
    request: Request,
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    del request, current_user
    folder = settings.downloads_dir
    if not hasattr(os, "startfile"):
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Opening folders is only supported on Windows")
    try:
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(os.startfile, folder)
    except OSError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=tr("Could not open {folder}", folder=folder)) from exc
    return BaseResponse(status="ok", message=tr("Opened the storage folder"))


@app.patch("/settings/password", response_model=BaseResponse)
@limiter.limit("10/hour")
async def update_desktop_password(
    request: Request,
    response: Response,
    payload: PasswordChangeRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    # Changing the password signs out every other session; keep this window signed in.
    await change_desktop_password(session, current_user, payload.current_password, payload.new_password)
    set_login_cookie(response, current_user)
    return BaseResponse(status="ok", message=tr("Password changed successfully"))


def _orphan_name(path: Path) -> str:
    return path.relative_to(settings.downloads_dir).as_posix()


@app.get("/api/storage/orphans", response_model=OrphanedMediaResponse)
@limiter.limit("30/minute")
async def list_orphaned_media(
    request: Request,
    session: AsyncSession = Depends(get_session),
    _current_user: User = Depends(get_current_user),
) -> OrphanedMediaResponse:
    orphans = await crud.find_orphaned_media_files(session, settings.downloads_dir.parent)
    files = []
    for path in orphans:
        try:
            size = path.stat().st_size
        except OSError:
            # Deleted or moved after the scan; it is no longer there to clean up.
            continue
        files.append(OrphanedMediaFileSchema(name=_orphan_name(path), size_bytes=size))
    return OrphanedMediaResponse(files=files, count=len(files), total_bytes=sum(item.size_bytes for item in files))


@app.post("/settings/storage/orphans/delete", response_model=BaseResponse)
@limiter.limit("10/minute")
async def delete_orphaned_media(
    request: Request,
    payload: OrphanedMediaDeleteRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    try:
        # Holding the sync lock guarantees no download is about to reference one of these files.
        with sync_process_lock():
            orphans = await crud.find_orphaned_media_files(session, settings.downloads_dir.parent)
            requested = set(payload.files)
            # Only delete files the user previewed that are still unused right now.
            targets = [path for path in orphans if _orphan_name(path) in requested]

            def delete_files() -> tuple[int, int]:
                deleted = freed = 0
                for path in targets:
                    try:
                        size = path.stat().st_size
                        path.unlink()
                    except OSError:
                        logger.warning("Could not delete unused media file %s", path, exc_info=True)
                        continue
                    deleted += 1
                    freed += size
                return deleted, freed

            deleted, freed = await asyncio.to_thread(delete_files)
    except SyncAlreadyRunning as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A sync or download is running; try again when it finishes",
        ) from exc

    await crud.recalculate_user_storage(session, current_user, settings.downloads_dir.parent)
    skipped = len(requested) - deleted
    message = tr("Deleted {count} unused MP3 file(s), freed {size}", count=deleted, size=format_bytes(freed))
    if skipped:
        message += tr("; {count} file(s) were skipped because they are in use or already gone", count=skipped)
    return BaseResponse(status="ok", message=message)


@app.get("/playlist/{playlist_id}")
async def playlist_detail(
    playlist_id: int,
    request: Request,
    hidden: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user: User | None = Depends(get_optional_user),
):
    if not current_user:
        return login_redirect(request)
    detail = await crud.get_playlist_detail(session, playlist_id, current_user.id, hidden_only=hidden)
    library_videos = (
        await crud.list_downloaded_library(session, current_user.id)
        if detail.source_type == PlaylistSource.CUSTOM.value and not hidden
        else []
    )
    return render_template(
        request,
        "detail.html",
        {
            "request": request,
            "app_name": settings.app_name,
            "playlist": detail,
            "library_videos": library_videos,
            "show_hidden": hidden,
            "user": current_user,
            "page_colors": await video_cover_colors(session, current_user.id, detail.cover_video_id),
            **await build_shell_context(session, current_user, active_playlist_id=playlist_id),
        },
    )


@app.get("/api/playlists")
@limiter.limit("60/minute")
async def api_playlists(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    return await crud.list_playlists(session, current_user.id)


@app.get("/api/playlists/search-index")
@limiter.limit("60/minute")
async def api_playlist_search_index(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> dict[int, list[PlaylistSearchVideoSchema]]:
    del request
    return await crud.list_playlist_search_index(session, current_user.id)


@app.post("/playlist/custom", response_model=PlaylistAddResponse)
@limiter.limit("20/minute")
async def create_custom_playlist(
    request: Request,
    payload: CustomPlaylistCreateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> PlaylistAddResponse:
    playlist = await crud.create_custom_playlist(session, current_user, payload.title)
    return PlaylistAddResponse(status="ok", message=tr("Custom playlist created"), playlist_id=playlist.id)


@app.get("/api/library/downloaded")
@limiter.limit("60/minute")
async def downloaded_library(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    return await crud.list_downloaded_library(session, current_user.id)


@app.post("/playlist/{playlist_id}/videos/library", response_model=BaseResponse)
@limiter.limit("30/minute")
async def add_library_videos(
    request: Request,
    playlist_id: int,
    payload: LibraryVideosAddRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    added = await crud.add_library_videos_to_custom_playlist(
        session, playlist_id, current_user.id, payload.video_ids
    )
    return BaseResponse(status="ok", message=tr("Added {count} downloaded song(s)", count=added))


@app.post("/playlist/{playlist_id}/videos/upload", response_model=BaseResponse)
@limiter.limit("30/minute")
async def upload_custom_mp3(
    request: Request,
    playlist_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    await crud.get_custom_playlist_for_owner(session, playlist_id, current_user.id, load_videos=False)
    await crud.recalculate_user_storage(session, current_user, settings.downloads_dir.parent)
    remaining_bytes = max(0, current_user.storage_quota_bytes - current_user.storage_used_bytes)
    if remaining_bytes == 0:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Storage quota is full")
    # Stop writing as soon as the upload passes the free space, not after it fills the whole quota.
    imported = await receive_mp3_upload(request, settings.downloads_dir, remaining_bytes)
    if imported.is_new_file and current_user.storage_used_bytes + imported.size > current_user.storage_quota_bytes:
        imported.path.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="MP3 would exceed the storage quota")

    object_key = await storage.upload_file(
        imported.path,
        f"users/{current_user.id}/custom/{playlist_id}/{imported.path.name}",
    )
    try:
        await crud.add_local_file_to_custom_playlist(
            session,
            playlist_id,
            current_user,
            digest=imported.digest,
            title=imported.title,
            artist=imported.artist,
            duration=imported.duration,
            object_key=object_key,
            file_size=imported.size,
            count_storage=False,
        )
    except Exception:
        if imported.is_new_file:
            imported.path.unlink(missing_ok=True)
        raise
    await crud.recalculate_user_storage(session, current_user, settings.downloads_dir.parent)
    return BaseResponse(status="ok", message=tr("Imported {title}", title=imported.title))


@app.post("/playlist/{playlist_id}/videos/youtube", response_model=TaskResponse)
@limiter.limit("10/minute")
async def add_youtube_videos(
    request: Request,
    playlist_id: int,
    payload: YoutubeVideosAddRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> TaskResponse:
    playlist = await crud.get_custom_playlist_for_owner(session, playlist_id, current_user.id, load_videos=False)
    urls = list(dict.fromkeys(url.strip() for url in payload.urls if url.strip()))
    if not urls:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="At least one YouTube URL is required")
    task = enqueue_custom_youtube_import(playlist.id, current_user.id, playlist.title, urls)
    return TaskResponse(task_id=task.task_id, status=task.status, message=tr("YouTube MP3 import queued"))


@app.post("/playlist/add", response_model=PlaylistAddResponse)
@limiter.limit("10/minute")
async def add_playlist(
    request: Request,
    payload: PlaylistAddRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> PlaylistAddResponse:
    try:
        playlist_url = canonicalize_playlist_url(payload.url)
        yt_playlist_id = extract_playlist_id_from_url(playlist_url)
        playlist, created = await crud.get_or_create_pending_playlist(
            session,
            current_user,
            yt_playlist_id=yt_playlist_id,
            url=playlist_url,
        )
        task = enqueue_metadata_import(playlist.id, current_user.id, playlist.title)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to add playlist")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    message = tr("Playlist added; importing metadata") if created else tr("Playlist already exists; refreshing metadata")
    return PlaylistAddResponse(status="ok", message=message, playlist_id=playlist.id, task_id=task.task_id)


@app.post("/playlist/{playlist_id}/sync", response_model=TaskResponse)
@limiter.limit("5/minute")
async def sync_playlist(
    request: Request,
    playlist_id: int,
    payload: SyncRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> TaskResponse:
    playlist = await crud.get_playlist_for_owner(session, playlist_id, current_user.id, load_videos=False)
    if playlist.source_type != PlaylistSource.YOUTUBE:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Custom playlists do not support sync")
    try:
        task = enqueue_sync(playlist_id, current_user.id, playlist.title, payload.format)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return TaskResponse(task_id=task.task_id, status=task.status, message=tr("Sync task queued"))


@app.patch("/playlist/{playlist_id}/auto-sync", response_model=BaseResponse)
@limiter.limit("30/minute")
async def update_playlist_auto_sync(
    request: Request,
    playlist_id: int,
    payload: PlaylistAutoSyncRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    playlist = await crud.set_playlist_auto_sync(session, playlist_id, current_user.id, payload.auto_sync)
    template = "Auto-sync enabled for {title}" if playlist.auto_sync else "Auto-sync disabled for {title}"
    return BaseResponse(status="ok", message=tr(template, title=playlist.title))


@app.delete("/playlist/{playlist_id}/video/{video_id}", response_model=BaseResponse)
@limiter.limit("60/minute")
async def hide_playlist_video(
    request: Request,
    playlist_id: int,
    video_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    association = await crud.hide_playlist_video(session, playlist_id, video_id, current_user.id)
    return BaseResponse(status="ok", message=tr("Hidden {title}", title=association.video.title))


@app.post("/playlist/{playlist_id}/video/{video_id}/restore", response_model=BaseResponse)
@limiter.limit("60/minute")
async def restore_playlist_video(
    request: Request,
    playlist_id: int,
    video_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    association = await crud.restore_playlist_video(session, playlist_id, video_id, current_user.id)
    return BaseResponse(status="ok", message=tr("Restored {title}", title=association.video.title))


@app.delete("/playlist/{playlist_id}", response_model=BaseResponse)
@limiter.limit("20/minute")
async def delete_playlist(
    request: Request,
    playlist_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    orphaned_paths = await crud.delete_playlist(session, playlist_id, current_user.id)
    message = tr("Playlist deleted")
    if orphaned_paths:
        message += tr("; {count} media file(s) left for manual cleanup", count=len(orphaned_paths))
    return BaseResponse(status="ok", message=message)


@app.get("/stream/{video_id}")
async def stream_video(
    video_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    media_path = await crud.get_download_path_for_video(session, current_user.id, video_id)
    # get_file_url already returns 404 when the file is missing.
    return FileResponse(await storage.get_file_url(media_path.as_posix()))


@app.get("/thumbnail/{video_id}")
async def thumbnail_video(
    video_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    thumbnail_path = await crud.get_thumbnail_path_for_video(session, current_user.id, video_id)
    full_path = thumbnail_path if thumbnail_path.is_absolute() else BASE_DIR / thumbnail_path
    if not full_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Thumbnail file not found on disk")
    return FileResponse(full_path, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/covers/{video_id}/colors", response_model=CoverColorsResponse)
async def video_colors(
    video_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> CoverColorsResponse:
    colors = await video_cover_colors(session, current_user.id, video_id)
    if colors is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Thumbnail not found")
    return CoverColorsResponse(accent=colors.accent, tint=colors.tint)


@app.get("/api/playlists/{playlist_id}/tracks", response_model=list[PlaylistTrackSchema])
async def playlist_tracks(
    playlist_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> list[PlaylistTrackSchema]:
    """Saved songs in playing order, so a playlist can start without opening its page."""
    detail = await crud.get_playlist_detail(session, playlist_id, current_user.id)
    return [
        PlaylistTrackSchema(
            id=video.id, title=video.title, stream_url=f"/stream/{video.id}", thumbnail_url=video.thumbnail_url
        )
        for video in detail.videos
        if video.local_file_path
    ]


@app.post("/api/playback/last", response_model=BaseResponse)
@limiter.limit("120/minute")
async def remember_last_played(
    request: Request,
    payload: LastPlayedRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    del request
    await crud.get_playlist_video_for_owner(session, payload.playlist_id, payload.video_id, current_user.id)
    await asyncio.to_thread(write_last_played, LastPlayed(payload.playlist_id, payload.video_id))
    return BaseResponse(status="ok", message="")


@app.patch("/settings/sync-schedule", response_model=BaseResponse)
@limiter.limit("20/minute")
async def update_sync_schedule(
    request: Request,
    payload: SyncScheduleRequest,
    _current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    try:
        scheduled_sync = await asyncio.to_thread(set_scheduled_sync_time, payload.time)
    except WindowsSchedulerError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    invalidate_scheduled_sync_cache()
    next_run = tr("; next run {time}", time=scheduled_sync.next_run_time) if scheduled_sync.next_run_time else ""
    return BaseResponse(status="ok", message=tr("Daily MP3 sync updated to {time}", time=payload.time) + next_run)


@app.post("/settings/sync-schedule/install", response_model=BaseResponse)
@limiter.limit("10/minute")
async def install_sync_schedule(
    request: Request,
    payload: SyncScheduleRequest,
    _current_user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
) -> BaseResponse:
    try:
        scheduled_sync = await asyncio.to_thread(install_scheduled_sync, payload.time)
    except WindowsSchedulerError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    invalidate_scheduled_sync_cache()
    next_run = tr("; next run {time}", time=scheduled_sync.next_run_time) if scheduled_sync.next_run_time else ""
    return BaseResponse(status="ok", message=tr("Daily MP3 sync installed at {time}", time=payload.time) + next_run)


@app.get("/task/{task_id}/status", response_model=TaskStatusResponse)
@limiter.limit("120/minute")
async def task_status(
    request: Request,
    task_id: str,
    current_user: User = Depends(get_current_user),
) -> TaskStatusResponse:
    task = await asyncio.to_thread(get_task_status, task_id)
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if task.owner_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Task does not belong to this user")
    return TaskStatusResponse(**translated_task(task))


@app.get("/tasks/active", response_model=list[TaskStatusResponse])
@limiter.limit("120/minute")
async def active_tasks(
    request: Request,
    playlist_id: int | None = None,
    current_user: User = Depends(get_current_user),
) -> list[TaskStatusResponse]:
    tasks = await asyncio.to_thread(list_task_statuses, owner_id=current_user.id, playlist_id=playlist_id)
    return [TaskStatusResponse(**translated_task(task)) for task in tasks]


@app.get("/task/{task_id}/stream")
@limiter.limit("30/minute")
async def task_stream(
    request: Request,
    task_id: str,
    current_user: User = Depends(get_current_user),
):
    existing_task = await asyncio.to_thread(get_task_status, task_id)
    if not existing_task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if existing_task.owner_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Task does not belong to this user")

    async def events():
        while True:
            task = await asyncio.to_thread(get_task_status, task_id)
            if not task:
                yield "event: error\ndata: {\"error\":\"Task not found\"}\n\n"
                return
            yield f"data: {json.dumps(translated_task(task))}\n\n"
            if task.status in {"done", "failed"}:
                return
            await asyncio.sleep(1)

    return StreamingResponse(events(), media_type="text/event-stream")
