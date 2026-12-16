from __future__ import annotations

import json
import mimetypes
import re
import secrets
import shutil
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from app.bootstrap import init_db
from app.config import ROOT, settings
from app.database import SessionLocal, engine
from app.models import (
    ApiKey,
    Episode,
    EpisodeScene,
    PublishSchedule,
    RenderJob,
    SeriesCharacter,
    SeriesProject,
    User,
)
from app.security import (
    PLAN_QUEUE_LIMIT,
    PLAN_SERIES_LIMIT,
    PROVIDERS,
    active_providers,
    check_csrf,
    check_rate_limit,
    client_ip,
    current_user,
    decrypt_secret,
    encrypt_secret,
    enforce_rate_limit,
    ensure_csrf,
    flash,
    hash_password,
    new_reset_token,
    pop_flash,
    verify_password,
)
from app.services.llm_scriptwriter import (
    GENRE_LABELS,
    default_characters,
    draft_series_meta_with_ai_gateway,
    write_episode_local,
    write_episode_with_ai_gateway,
    write_episode_with_openrouter,
    write_season_local,
    DraftCharacter,
)
from app.services.key_check import check_provider
from app.services.social_publisher import PLATFORM_LABELS, build_caption, key_name_for, schedule_block_reason
from app.services.character_sheet import draw_reference_sheet, is_real_portrait, portrait_path_for
from app.services.ffmpeg_composer import probe_duration
from app.services.nas_storage import (
    NAS_CATEGORIES,
    clear_nas_password,
    clear_thumb_cache as nas_clear_thumb_cache,
    delete_file as nas_delete_file,
    download_file as nas_download_file,
    get_migration_status as nas_migration_status,
    has_nas_file as nas_has_file,
    list_media_catalog as nas_list_media_catalog,
    nas_config_summary,
    save_nas_config,
    start_full_migration as nas_start_full_migration,
    test_connection as nas_test_connection,
    upload_file as nas_upload_file,
    upload_file_async as nas_upload_file_async,
)
from app.services.subtitle_style import (
    SUBTITLE_PRESETS,
    load_episode_subtitle_style,
    save_episode_subtitle_style,
)
from app.services.compute_router import (
    IMAGE_TARGET_CHOICES,
    KEYFRAME_ENGINE_CHOICES,
    LIPSYNC_ENGINE_CHOICES,
    LLM_MODEL_CHOICES,
    TTS_MODEL_CHOICES,
    UPSCALE_ENGINE_CHOICES,
    UPSCALE_RES_CHOICES,
    VIDEO_MODEL_CHOICES,
    VIDEO_TARGET_CHOICES,
    VOICE_TARGET_CHOICES,
    fetch_vast_status,
    format_render_task_id,
    load_compute_prefs,
    parse_render_task_id,
    save_compute_prefs,
)
from app.services.location_bible import list_locations
from app.services.ops_notify import disk_usage_summary, load_notify_settings
from app.services.teaser_export import load_export_pack
from app.services.tts_engine import VOICE_OPTIONS
from app.services.video_providers import (
    DEFAULT_VIDEO_PROVIDER,
    VIDEO_PROVIDERS,
    estimate_scene_cost,
    provider_choices,
    resolve_provider_routing,
)
from app.workers.pipeline_tasks import start_worker, stop_worker

templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
BANGKOK = timezone(timedelta(hours=7))


def parse_bangkok_local(value: str) -> datetime:
    local = datetime.fromisoformat(value)
    if local.tzinfo is None:
        local = local.replace(tzinfo=BANGKOK)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def format_bangkok(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.replace(tzinfo=timezone.utc).astimezone(BANGKOK).strftime("%Y-%m-%d %H:%M")


templates.env.filters["bangkok"] = format_bangkok


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    start_worker()
    yield
    stop_worker()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    same_site="lax",
    https_only=settings.base_url.startswith("https"),
    max_age=60 * 60 * 24 * 14,
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith("/static/") and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    accept = (request.headers.get("accept") or "").lower()
    if request.url.path.startswith("/api/") or "application/json" in accept:
        return JSONResponse({"ok": False, "error": str(exc.detail or "error")}, status_code=exc.status_code)
    from app.i18n import get_lang, make_inline_l, make_translator

    lang = get_lang(request)
    is_th = lang == "th"
    db = db_session()
    try:
        try:
            user = current_user(request, db)
        except Exception:
            user = None
        if exc.status_code == 404:
            title = "ไม่พบหน้าที่ต้องการ" if is_th else "Page Not Found"
            detail = "หน้านี้อาจถูกย้ายหรือไม่มีอยู่แล้ว" if is_th else "This page may have been moved or does not exist."
        else:
            title = "เกิดข้อผิดพลาด" if is_th else "Something Went Wrong"
            detail = (
                str(exc.detail)
                if exc.status_code < 500 and exc.detail
                else ("ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง" if is_th else "Temporary server error. Please try again.")
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "user": user,
                "lang": lang,
                "t": make_translator(lang),
                "L": make_inline_l(lang),
                "csrf": ensure_csrf(request),
                "flash_messages": [],
                "app_name": settings.app_name,
                "asset_v": _ASSET_V,
                "active_path": request.url.path,
                "base_url": settings.base_url.rstrip("/"),
                "ai_gateway_url": settings.ai_gateway_url.rstrip("/"),
                "openrouter_enabled": settings.openrouter_enabled,
                "status_code": exc.status_code,
                "error_title": title,
                "error_detail": detail,
            },
            status_code=exc.status_code,
        )
    finally:
        db.close()
class CachedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            qs = (scope.get("query_string") or b"").decode("latin1", errors="ignore")
            if "v=" in qs:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers.setdefault("Cache-Control", "public, max-age=86400")
        return response


app.mount("/static", CachedStaticFiles(directory=str(ROOT / "app" / "static")), name="static")

_ASSET_V = int(
    max((path.stat().st_mtime for path in (ROOT / "app" / "static").rglob("*") if path.is_file()), default=0)
)


def db_session() -> Session:
    return SessionLocal()


def render_page(request: Request, name: str, db: Session, **extra):
    from app.i18n import (
        GENRE_LABELS_EN,
        ROLE_LABELS_EN,
        ROLE_LABELS_TH,
        STATUS_LABELS_EN,
        STATUS_LABELS_TH,
        get_lang,
        make_inline_l,
        make_translator,
    )

    user = current_user(request, db)
    lang = get_lang(request)
    is_th = lang == "th"
    context = {
        "request": request,
        "user": user,
        "lang": lang,
        "t": make_translator(lang),
        "L": make_inline_l(lang),
        "csrf": ensure_csrf(request),
        "flash_messages": pop_flash(request),
        "app_name": settings.app_name,
        "genres": GENRE_LABELS if is_th else GENRE_LABELS_EN,
        "providers": provider_choices(),
        "video_target_choices": VIDEO_TARGET_CHOICES,
        "voice_target_choices": VOICE_TARGET_CHOICES,
        "image_target_choices": IMAGE_TARGET_CHOICES,
        "asset_v": _ASSET_V,
        "active_path": request.url.path,
        "base_url": settings.base_url.rstrip("/"),
        "status_labels": STATUS_LABELS_TH if is_th else STATUS_LABELS_EN,
        "role_labels": ROLE_LABELS_TH if is_th else ROLE_LABELS_EN,
        "openrouter_enabled": settings.openrouter_enabled,
        "ai_gateway_url": settings.ai_gateway_url.rstrip("/"),
        "nas_info": nas_config_summary(),
    }
    context.update(extra)
    if "role_labels" in extra and not is_th:
        context["role_labels"] = ROLE_LABELS_EN
    return templates.TemplateResponse(request, name, context)


@app.get("/set-lang")
def set_language(request: Request, lang: str = "en", next: str = "/"):
    from app.i18n import DEFAULT_LANG, SUPPORTED_LANGS, safe_redirect_target

    chosen = lang.strip().lower() if lang else DEFAULT_LANG
    if chosen not in SUPPORTED_LANGS:
        chosen = DEFAULT_LANG
    dest = safe_redirect_target(next)
    resp = RedirectResponse(dest, status_code=303)
    resp.set_cookie(
        "lang",
        chosen,
        max_age=31536000,
        path="/",
        samesite="lax",
        secure=settings.base_url.startswith("https://"),
    )
    return resp


_GW_CACHE: dict[int, tuple[float, dict]] = {}


def _user_gateway_key(db: Session, user: User | None) -> str:
    if user is None:
        return ""
    row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
    return decrypt_secret(row.encrypted_key) if row else ""


def _gateway_status(db: Session, user: User | None, *, force_refresh: bool = False) -> dict:
    empty = {
        "configured": False, "online": False, "node_name": "colab-video-ads",
        "status": "MISSING", "gpu_info": "", "vram_used_mb": 0, "vram_total_mb": 0,
        "latency_ms": 0, "uptime_seconds": 0, "queued_jobs": 0,
        "colab_notebook_url": "", "wake_status": "", "wake_detail": "",
    }
    if user is None:
        return empty
    row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
    if row is None:
        return empty
    import time as _time

    now = _time.monotonic()
    cached = _GW_CACHE.get(user.id)
    if not force_refresh and cached and now - cached[0] < 15:
        return cached[1]
    secret = decrypt_secret(row.encrypted_key)
    info = {**empty, "configured": True, "status": "OFFLINE"}
    if secret:
        try:
            r = httpx.get(
                f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/status",
                headers={"Authorization": f"Bearer {secret}"},
                timeout=6,
            )
            if r.status_code == 200:
                body = r.json() if r.content else {}
                if not isinstance(body, dict):
                    body = {}
                info = {
                    "configured": True,
                    "online": bool(body.get("online")),
                    "node_name": str(body.get("node_name") or "colab-video-ads"),
                    "status": str(body.get("status") or ("ONLINE" if body.get("online") else "OFFLINE")),
                    "gpu_info": str(body.get("gpu_info") or ""),
                    "vram_used_mb": int(body.get("vram_used_mb") or 0),
                    "vram_total_mb": int(body.get("vram_total_mb") or 0),
                    "latency_ms": round(float(body.get("latency_ms") or 0), 1),
                    "uptime_seconds": int(body.get("uptime_seconds") or 0),
                    "queued_jobs": int(body.get("queued_jobs") or 0),
                    "colab_notebook_url": str(body.get("colab_notebook_url") or ""),
                    "wake_status": str(body.get("wake_status") or ""),
                    "wake_detail": str(body.get("wake_detail") or ""),
                }
        except (httpx.HTTPError, ValueError):
            pass
    _GW_CACHE[user.id] = (now, info)
    return info


_STATUS_LABELS = {
    "draft": "ร่าง",
    "queued": "รอคิว",
    "rendering": "กำลังเรนเดอร์",
    "ready": "พร้อมโพสต์",
    "published": "โพสต์แล้ว",
    "failed": "ไม่สำเร็จ",
    "pending": "รอทำ",
    "processing": "กำลังทำ",
    "completed": "เสร็จแล้ว",
    "scheduled": "รอถึงเวลา",
    "posting": "กำลังโพสต์",
}


def go_login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def _save_episode_draft(db: Session, episode: Episode, draft, characters: list[SeriesCharacter]) -> None:
    for scene in list(episode.scenes):
        db.delete(scene)
    db.flush()
    by_name = {c.name: c.id for c in characters}
    estimated = Decimal("0")
    for scene in draft.scenes:
        cost = estimate_scene_cost(scene.video_provider, scene.duration_sec)
        estimated += cost
        db.add(
            EpisodeScene(
                episode_id=episode.id,
                scene_order=scene.scene_order,
                duration_sec=scene.duration_sec,
                camera_movement=(scene.camera_movement or "")[:100] or None,
                dialogue_text=scene.dialogue_text,
                speaker_character_id=by_name.get(scene.speaker_name),
                visual_prompt=scene.visual_prompt,
                video_provider=scene.video_provider,
                recommendation_reason=(scene.recommendation_reason or "")[:255],
                scene_cost_usd=cost,
                approval_status="draft",
                status="pending",
            )
        )
    episode.title = (draft.title or episode.title or f"ตอนที่ {episode.episode_number}")[:255]
    episode.cliffhanger_hook = draft.cliffhanger_hook
    episode.estimated_cost_usd = estimated
    episode.status = "draft"


def _queue_episode(
    db: Session,
    user: User,
    episode: Episode,
    scene_id: int | None = None,
    *,
    local_only: bool = False,
    task_mode: str | None = None,
) -> str | None:
    active = (
        db.query(RenderJob)
        .join(Episode)
        .join(SeriesProject)
        .filter(
            SeriesProject.user_id == user.id,
            RenderJob.completed_at.is_(None),
            RenderJob.current_step.in_(["queued", "running"]),
        )
        .count()
    )
    limit = PLAN_QUEUE_LIMIT.get(user.plan_tier, 1)
    if active >= limit:
        return f"แพ็กเกจ {user.plan_tier} เรนเดอร์พร้อมกันได้ {limit} งาน"
    resolved_mode = task_mode if task_mode is not None else ("local-preview" if local_only else None)
    job = RenderJob(
        episode_id=episode.id,
        current_step="queued",
        progress_percent=0,
        target_scene_id=scene_id,
        celery_task_id=resolved_mode,
        started_at=None,
        completed_at=None,
    )
    episode.status = "queued"
    db.add(job)
    return None


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    with engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1")
    return {"ok": True, "service": "vertical-drama-studio"}


@app.api_route("/favicon.ico", methods=["GET", "HEAD"])
def favicon_redirect():
    return RedirectResponse("/static/favicon.svg", status_code=301)


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    base = settings.base_url.rstrip("/")
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /dashboard\n"
        "Disallow: /studio\n"
        "Disallow: /queue\n"
        "Disallow: /settings\n"
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Disallow: /media/\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )


@app.get("/sitemap.xml")
def sitemap_xml():
    base = settings.base_url.rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{base}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
        f"  <url><loc>{base}/login</loc><changefreq>monthly</changefreq><priority>0.5</priority></url>\n"
        f"  <url><loc>{base}/register</loc><changefreq>monthly</changefreq><priority>0.7</priority></url>\n"
        "</urlset>\n"
    )
    return PlainTextResponse(xml, media_type="application/xml")


@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user:
            return RedirectResponse("/dashboard", status_code=303)
        return render_page(request, "landing.html", db)
    finally:
        db.close()


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    db = db_session()
    try:
        if current_user(request, db):
            return RedirectResponse("/dashboard", status_code=303)
        return render_page(request, "auth.html", db, mode="login", google_ready=bool(settings.google_client_id))
    finally:
        db.close()


@app.post("/login")
def login_submit(request: Request, email: str = Form(""), password: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        enforce_rate_limit(
            request,
            f"auth:login:{client_ip(request)}",
            20,
            300,
            "พยายามเข้าสู่ระบบถี่เกินไป กรุณารอ 5 นาทีแล้วลองใหม่อีกครั้ง",
        )
        ident = email.strip().lower()
        user = db.query(User).filter((User.email == ident) | (User.username == ident)).one_or_none()
        if user is None or not verify_password(password, user.password_hash):
            flash(request, "อีเมลหรือรหัสผ่านไม่ถูกต้อง", "danger")
            return RedirectResponse("/login", status_code=303)
        if not user.is_active:
            flash(request, "บัญชีนี้ถูกระงับ ติดต่อผู้ดูแลระบบ", "danger")
            return RedirectResponse("/login", status_code=303)
        request.session["uid"] = user.id
        return RedirectResponse("/dashboard", status_code=303)
    finally:
        db.close()


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    db = db_session()
    try:
        return render_page(request, "auth.html", db, mode="register", google_ready=bool(settings.google_client_id))
    finally:
        db.close()


@app.post("/register")
def register_submit(
    request: Request,
    full_name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        enforce_rate_limit(
            request,
            f"auth:register:{client_ip(request)}",
            20,
            300,
            "สมัครสมาชิกถี่เกินไป กรุณารอ 5 นาทีแล้วลองใหม่อีกครั้ง",
        )
        email_clean = email.strip().lower()[:255]
        if "@" not in email_clean or len(password) < 8 or len(full_name.strip()) < 2:
            flash(request, "กรอกชื่อ อีเมล และรหัสผ่านอย่างน้อย 8 ตัว", "danger")
            return RedirectResponse("/register", status_code=303)
        if db.query(User).filter(User.email == email_clean).first():
            flash(request, "อีเมลนี้มีบัญชีแล้ว", "danger")
            return RedirectResponse("/register", status_code=303)
        user = User(
            email=email_clean,
            password_hash=hash_password(password),
            full_name=full_name.strip()[:150],
            role="user",
            plan_tier="free",
            is_active=True,
            email_verified=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        request.session["uid"] = user.id
        flash(request, "สมัครแล้ว เข้าสู่สตูดิโอได้เลย บัญชียังไม่ยืนยันอีเมลเพราะเครื่องนี้ไม่ได้ต่อจดหมาย", "info")
        return RedirectResponse("/dashboard", status_code=303)
    finally:
        db.close()


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request):
    db = db_session()
    try:
        return render_page(request, "auth.html", db, mode="forgot", google_ready=False)
    finally:
        db.close()


@app.post("/forgot")
def forgot_submit(request: Request, email: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        enforce_rate_limit(
            request,
            f"auth:forgot:{client_ip(request)}",
            10,
            300,
            "ขอรีเซ็ตรหัสผ่านถี่เกินไป กรุณารอสักครู่แล้วลองใหม่",
        )
        user = db.query(User).filter(User.email == email.strip().lower()).one_or_none()
        if user is None:
            flash(request, "ถ้าอีเมลนี้อยู่ในระบบ จะมีลิงก์ให้ตั้งรหัสใหม่", "info")
            return RedirectResponse("/forgot", status_code=303)
        token, expires = new_reset_token()
        user.reset_token = token
        user.reset_expires = expires
        db.commit()
        if settings.base_url.startswith("https"):
            flash(
                request,
                "หากอีเมลนี้อยู่ในระบบ กรุณาติดต่อผู้ดูแลระบบเพื่อขอตั้งรหัสผ่านใหม่ หรือเข้าสู่ระบบด้วย Google หากเคยเชื่อมบัญชีไว้",
                "info",
            )
        else:
            flash(request, "ลิงก์สำหรับทดสอบภายในเครื่อง (หมดอายุใน 2 ชั่วโมง): " + f"{settings.base_url}/reset/{token}", "info")
        return RedirectResponse("/forgot", status_code=303)
    finally:
        db.close()


@app.get("/reset/{token}", response_class=HTMLResponse)
def reset_page(request: Request, token: str):
    db = db_session()
    try:
        return render_page(request, "auth.html", db, mode="reset", token=token, google_ready=False)
    finally:
        db.close()


@app.post("/reset/{token}")
def reset_submit(request: Request, token: str, password: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = db.query(User).filter(User.reset_token == token, User.reset_expires > datetime.utcnow()).one_or_none()
        if user is None or len(password) < 8:
            flash(request, "ลิงก์หมดอายุ หรือรหัสผ่านสั้นกว่า 8 ตัว", "danger")
            return RedirectResponse(f"/reset/{token}", status_code=303)
        user.password_hash = hash_password(password)
        user.reset_token = None
        user.reset_expires = None
        db.commit()
        flash(request, "ตั้งรหัสผ่านใหม่แล้ว", "ok")
        return RedirectResponse("/login", status_code=303)
    finally:
        db.close()


@app.get("/auth/google")
def google_start(request: Request):
    if not settings.google_client_id or not settings.google_client_secret:
        db = db_session()
        try:
            flash(request, "ยังไม่ได้ตั้งค่า Google OAuth", "warn")
        finally:
            db.close()
        return RedirectResponse("/login", status_code=303)
    request.session.pop("google_link", None)
    return _google_redirect(request)


@app.get("/auth/google/link")
def google_link(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        if not settings.google_client_id or not settings.google_client_secret:
            flash(request, "ยังไม่ได้ตั้งค่า Google OAuth", "warn")
            return RedirectResponse("/settings/account", status_code=303)
        request.session["google_link"] = user.id
        return _google_redirect(request)
    finally:
        db.close()


def _google_redirect(request: Request) -> RedirectResponse:
    state = secrets.token_urlsafe(16)
    request.session["google_state"] = state
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": settings.base_url.rstrip("/") + "/auth/google/callback",
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
    )
    return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + query, status_code=302)


@app.get("/auth/youtube")
def youtube_connect(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        if not settings.google_client_id or not settings.google_client_secret:
            flash(request, "ยังไม่ได้ตั้งค่า Google OAuth สำหรับเชื่อมช่อง", "warn")
            return RedirectResponse("/settings/vault", status_code=303)
        state = secrets.token_urlsafe(16)
        request.session["youtube_state"] = state
        query = urlencode(
            {
                "client_id": settings.google_client_id,
                "redirect_uri": settings.base_url.rstrip("/") + "/auth/youtube/callback",
                "response_type": "code",
                "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly",
                "state": state,
                "access_type": "offline",
                "prompt": "consent select_account",
                "include_granted_scopes": "true",
            }
        )
        return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + query, status_code=302)
    finally:
        db.close()


@app.get("/auth/youtube/callback")
def youtube_callback(request: Request, code: str = "", state: str = ""):
    expected_state = request.session.pop("youtube_state", None)
    if not state or state != expected_state:
        return RedirectResponse("/settings/vault", status_code=303)
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        token_res = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.base_url.rstrip("/") + "/auth/youtube/callback",
                "grant_type": "authorization_code",
            },
            timeout=20,
        )
        if token_res.status_code >= 400:
            flash(request, "Google ไม่ได้ให้โทเคนของช่อง", "danger")
            return RedirectResponse("/settings/vault", status_code=303)
        payload = token_res.json()
        stored = str(payload.get("refresh_token") or payload.get("access_token") or "")
        if not stored:
            flash(request, "Google ไม่ได้ส่งโทเคนกลับมา", "danger")
            return RedirectResponse("/settings/vault", status_code=303)
        access = str(payload.get("access_token") or "")
        probe = httpx.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet", "mine": "true", "access_token": access},
            timeout=20,
        )
        if probe.status_code != 200:
            flash(request, f"YouTube ตอบ {probe.status_code}", "danger")
            return RedirectResponse("/settings/vault", status_code=303)
        items = probe.json().get("items") or []
        title = ""
        if items:
            title = str(items[0].get("snippet", {}).get("title") or "")
        row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "youtube").one_or_none()
        cipher = encrypt_secret(stored)
        if row is None:
            db.add(ApiKey(user_id=user.id, provider="youtube", encrypted_key=cipher, is_valid=True))
        else:
            row.encrypted_key = cipher
            row.is_valid = True
        db.commit()
        flash(
            request,
            f"เชื่อมช่อง YouTube แล้ว{(' · ' + title) if title else ''} · ช่องนี้ใช้โพสต์ Shorts ได้ คีย์ Data API ในตู้ถูกแทนที่ด้วยการล็อกอินช่อง",
            "ok",
        )
        return RedirectResponse("/settings/vault", status_code=303)
    except httpx.HTTPError:
        flash(request, "เชื่อมช่อง YouTube ไม่สำเร็จ", "danger")
        return RedirectResponse("/settings/vault", status_code=303)
    finally:
        db.close()


@app.get("/auth/google/callback")
def google_callback(request: Request, code: str = "", state: str = ""):
    expected_state = request.session.pop("google_state", None)
    if not state or state != expected_state:
        return RedirectResponse("/login", status_code=303)
    db = db_session()
    try:
        token_res = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.base_url.rstrip("/") + "/auth/google/callback",
                "grant_type": "authorization_code",
            },
            timeout=20,
        )
        token_res.raise_for_status()
        access = token_res.json().get("access_token", "")
        profile = httpx.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access}"},
            timeout=20,
        )
        profile.raise_for_status()
        info = profile.json()
        email = str(info.get("email", "")).lower()
        sub = str(info.get("sub") or "")
        if not email:
            flash(request, "Google ไม่ได้ส่งอีเมลมา", "danger")
            return RedirectResponse("/login", status_code=303)
        link_id = request.session.pop("google_link", None)
        if link_id and request.session.get("uid") == link_id:
            owner = db.get(User, link_id)
            taken = db.query(User).filter(User.google_sub == sub, User.id != link_id).first() if sub else None
            if owner is None or taken is not None:
                flash(request, "บัญชี Google นี้ผูกกับผู้ใช้อื่นแล้ว", "danger")
                return RedirectResponse("/settings/account", status_code=303)
            owner.google_sub = sub
            db.commit()
            flash(request, f"เชื่อม Google แล้ว · {email} · เข้าสู่ระบบด้วยบัญชีนี้จะเข้าสตูดิโอนี้", "ok")
            return RedirectResponse("/settings/account", status_code=303)
        user = db.query(User).filter(User.google_sub == sub).one_or_none() if sub else None
        if user is None:
            user = db.query(User).filter(User.email == email).one_or_none()
        if user is None:
            user = User(
                email=email,
                password_hash=hash_password(secrets.token_urlsafe(24)),
                full_name=str(info.get("name") or email.split("@")[0])[:150],
                role="user",
                google_sub=sub,
                email_verified=True,
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
        elif sub and not user.google_sub:
            user.google_sub = sub
            db.commit()
        if not user.is_active:
            flash(request, "บัญชีนี้ถูกระงับ", "danger")
            return RedirectResponse("/login", status_code=303)
        request.session["uid"] = user.id
        return RedirectResponse("/dashboard", status_code=303)
    except httpx.HTTPError:
        flash(request, "เข้าสู่ระบบด้วย Google ไม่สำเร็จ", "danger")
        return RedirectResponse("/login", status_code=303)
    finally:
        db.close()


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = (
            db.query(SeriesProject)
            .filter(SeriesProject.user_id == user.id)
            .options(selectinload(SeriesProject.episodes))
            .order_by(SeriesProject.id.desc())
            .all()
        )
        episode_ids = [ep.id for item in series for ep in item.episodes]
        spent = Decimal("0")
        provider_counts = {key: 0 for key in VIDEO_PROVIDERS}
        if episode_ids:
            spent = db.query(func.coalesce(func.sum(Episode.actual_cost_usd), 0)).filter(Episode.id.in_(episode_ids)).scalar() or 0
            rows = (
                db.query(EpisodeScene.video_provider, func.count(EpisodeScene.id))
                .filter(EpisodeScene.episode_id.in_(episode_ids))
                .group_by(EpisodeScene.video_provider)
                .all()
            )
            for name, count in rows:
                provider_counts[name] = int(count)
        schedules = []
        if episode_ids:
            schedules = (
                db.query(PublishSchedule)
                .filter(PublishSchedule.episode_id.in_(episode_ids))
                .order_by(PublishSchedule.scheduled_at.desc())
                .limit(12)
                .all()
            )
        views = sum(s.views_count or 0 for s in schedules)
        completion = 0
        subs = sum(s.subscribers_gained or 0 for s in schedules)
        rated = [float(s.completion_rate or 0) for s in schedules if s.completion_rate]
        if rated:
            completion = round(sum(rated) / len(rated), 1)
        budget = float(user.monthly_budget_usd or 0)
        spent_value = float(spent or 0)
        chart = {
            "spent": spent_value,
            "budget": budget,
            "budget_ratio": int(min(100, (spent_value / budget) * 100)) if budget else 0,
            "providers": [{"name": VIDEO_PROVIDERS[k].display_name, "count": provider_counts[k]} for k in provider_counts],
            "funnel": {"views": views, "completion": completion, "subscribers": subs},
            "episodes": [
                {"label": f"{ep.series.title[:18]} · {ep.episode_number}", "cost": float(ep.estimated_cost_usd or 0)}
                for item in series
                for ep in sorted(item.episodes, key=lambda e: e.episode_number)[:4]
            ][:8],
        }
        ready_count = sum(
            1 for item in series for ep in item.episodes if ep.status in ("ready", "published")
        )
        queued_count = 0
        if episode_ids:
            queued_count = (
                db.query(RenderJob)
                .filter(RenderJob.episode_id.in_(episode_ids), RenderJob.completed_at.is_(None))
                .count()
            )
        from app.services.cover_generator import get_series_cover_status
        series_covers = {}
        for item in series:
            st_c = get_series_cover_status(item.id)
            if st_c.get("has_9x16"):
                series_covers[item.id] = f"/media/series_{item.id}/cover_9x16.jpg?w=360&v={st_c.get('version') or 1}"
            elif st_c.get("has_16x9"):
                series_covers[item.id] = f"/media/series_{item.id}/cover_16x9.jpg?w=360&v={st_c.get('version') or 1}"
        return render_page(
            request,
            "dashboard.html",
            db,
            series_list=series,
            series_covers=series_covers,
            chart=chart,
            chart_json=json.dumps(chart),
            schedules=schedules,
            episode_count=len(episode_ids),
            ready_count=ready_count,
            queued_count=queued_count,
            gateway=_gateway_status(db, user),
            compute_prefs=load_compute_prefs(user.id),
            vast_info=fetch_vast_status(_user_gateway_key(db, user)),
            llm_model_choices=LLM_MODEL_CHOICES,
            video_model_choices=VIDEO_MODEL_CHOICES,
            tts_model_choices=TTS_MODEL_CHOICES,
            keyframe_engine_choices=KEYFRAME_ENGINE_CHOICES,
            lipsync_engine_choices=LIPSYNC_ENGINE_CHOICES,
            upscale_engine_choices=UPSCALE_ENGINE_CHOICES,
            upscale_res_choices=UPSCALE_RES_CHOICES,
            platforms=PLATFORM_LABELS,
            disk_info=disk_usage_summary(),
        )
    finally:
        db.close()


@app.get("/settings/vault", response_class=HTMLResponse)
def vault_page(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        saved = {row.provider: row for row in user.api_keys}
        cards = []
        for provider in active_providers():
            row = saved.get(provider)
            hint = ""
            if row:
                plain = decrypt_secret(row.encrypted_key)
                hint = ("••••" + plain[-4:]) if len(plain) >= 4 else "บันทึกแล้ว"
            cards.append({
                "provider": provider,
                "label": {
                    "ai_gateway": "AI Gateway (LLM + Colab / Vast.ai GPU)",
                    "gemini": "Google Gemini API (เสียงพากย์ TTS)",
                    "openrouter": "OpenRouter (ปิดใช้งานชั่วคราว)",
                    "elevenlabs": "ElevenLabs (เสียงพากย์)",
                    "tiktok": "TikTok",
                    "youtube": "YouTube Shorts",
                    "meta": "Meta (Reels)",
                }.get(provider, provider),
                "detail": {
                    "ai_gateway": "วางคีย์ sk-gw-... จาก ai.nutthawut.dev ใช้ทั้งเขียนบท LLM, พากย์เสียง Pro-TTS และสร้างวิดีโอผ่าน Colab Pro+ หรือ Vast.ai GPU Cloud",
                    "openrouter": "สำรองไว้สำหรับกรณีต้องการเปิดใช้งานภายหลัง (OPENROUTER_ENABLED=true)",
                    "elevenlabs": "ถ้าใส่คีย์ ระบบพากย์ด้วย ElevenLabs ถ้าเว้นว่างจะใช้เสียงไทย Edge-TTS ในเครื่องฟรี",
                    "gemini": "คีย์จาก Google AI Studio ใช้ทำเสียงพากย์ Gemini TTS (เลือกเสียง Google ในหน้าตัวละคร) งานวิดีโอยังใช้ Colab",
                    "tiktok": "วางโทเคน OAuth ของบัญชี TikTok หรือคัดลอกแคปชันจากหน้าห้องตัดต่อไปโพสต์เองได้เลย",
                    "youtube": "กดเชื่อมช่อง YouTube ผ่าน OAuth เพื่อโพสต์ Shorts อัตโนมัติ",
                    "meta": "วางโทเคนที่เข้าถึงเพจและบัญชี Instagram ธุรกิจ",
                }.get(provider, ""),
                "hint": hint,
                "stored": row is not None,
                "valid": bool(row and row.is_valid),
            })
        return render_page(
            request,
            "vault.html",
            db,
            cards=cards,
            gateway=_gateway_status(db, user),
            compute_prefs=load_compute_prefs(user.id),
            vast_info=fetch_vast_status(_user_gateway_key(db, user)),
            llm_model_choices=LLM_MODEL_CHOICES,
            video_model_choices=VIDEO_MODEL_CHOICES,
            tts_model_choices=TTS_MODEL_CHOICES,
            keyframe_engine_choices=KEYFRAME_ENGINE_CHOICES,
            lipsync_engine_choices=LIPSYNC_ENGINE_CHOICES,
            upscale_engine_choices=UPSCALE_ENGINE_CHOICES,
            upscale_res_choices=UPSCALE_RES_CHOICES,
            notify_cfg=load_notify_settings(user.id),
        )
    finally:
        db.close()


@app.post("/settings/vault")
def vault_save(request: Request, provider: str = Form(""), secret: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        if provider not in PROVIDERS:
            flash(request, "ไม่รู้จักผู้ให้บริการนี้", "danger")
            return RedirectResponse("/settings/vault", status_code=303)
        secret = secret.strip()
        existing = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == provider).one_or_none()
        if not secret:
            if existing:
                db.delete(existing)
                db.commit()
            flash(request, "ลบคีย์แล้ว", "ok")
            return RedirectResponse("/settings/vault", status_code=303)
        cipher = encrypt_secret(secret)
        if existing:
            existing.encrypted_key = cipher
            existing.is_valid = False
        else:
            db.add(ApiKey(user_id=user.id, provider=provider, encrypted_key=cipher, is_valid=False))
        db.commit()
        flash(request, "เก็บคีย์แบบเข้ารหัสแล้ว", "ok")
        return RedirectResponse("/settings/vault", status_code=303)
    finally:
        db.close()


@app.post("/settings/vault/test")
def vault_test(request: Request, provider: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == provider).one_or_none()
        secret = decrypt_secret(row.encrypted_key) if row else ""
        ok, message = check_provider(provider, secret)
        if row is not None:
            row.is_valid = ok
            db.commit()
        flash(request, message, "ok" if ok else "danger")
        return RedirectResponse("/settings/vault", status_code=303)
    finally:
        db.close()


@app.get("/settings/account", response_class=HTMLResponse)
def account_page(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        return render_page(
            request,
            "account.html",
            db,
            series_limit=PLAN_SERIES_LIMIT.get(user.plan_tier, 1),
            queue_limit=PLAN_QUEUE_LIMIT.get(user.plan_tier, 1),
        )
    finally:
        db.close()


@app.post("/settings/account")
def account_save(
    request: Request,
    full_name: str = Form(""),
    username: str = Form(""),
    current_password: str = Form(""),
    new_password: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        if full_name.strip():
            user.full_name = full_name.strip()[:150]
        handle = username.strip().lower()[:64]
        if handle:
            taken = db.query(User).filter(User.username == handle, User.id != user.id).first()
            if taken:
                flash(request, "ชื่อผู้ใช้นี้มีคนใช้แล้ว", "danger")
                return RedirectResponse("/settings/account", status_code=303)
            user.username = handle
        if new_password:
            if len(new_password) < 8 or not verify_password(current_password, user.password_hash):
                flash(request, "รหัสเดิมไม่ถูกต้อง หรือรหัสใหม่สั้นกว่า 8 ตัว", "danger")
                return RedirectResponse("/settings/account", status_code=303)
            user.password_hash = hash_password(new_password)
        db.commit()
        flash(request, "บันทึกบัญชีแล้ว", "ok")
        return RedirectResponse("/settings/account", status_code=303)
    finally:
        db.close()


@app.get("/studio", response_class=HTMLResponse)
def studio_home(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = (
            db.query(SeriesProject)
            .options(
                selectinload(SeriesProject.episodes),
                selectinload(SeriesProject.characters),
            )
            .filter(SeriesProject.user_id == user.id)
            .order_by(SeriesProject.id.desc())
            .all()
        )
        return render_page(
            request,
            "series_list.html",
            db,
            series_list=series,
            series_limit=PLAN_SERIES_LIMIT.get(user.plan_tier, 1),
            compute_prefs=load_compute_prefs(user.id),
        )
    finally:
        db.close()


def _rewrite_series_background(series_id: int) -> None:
    db = SessionLocal()
    try:
        series = (
            db.query(SeriesProject)
            .options(joinedload(SeriesProject.characters), joinedload(SeriesProject.episodes).joinedload(Episode.scenes))
            .filter(SeriesProject.id == series_id)
            .one_or_none()
        )
        if series is None:
            return
        gw_row = db.query(ApiKey).filter(ApiKey.user_id == series.user_id, ApiKey.provider == "ai_gateway").one_or_none()
        if not gw_row:
            for ep in series.episodes:
                if ep.status == "queued":
                    ep.status = "ready" if ep.final_video_9_16 else "draft"
            db.commit()
            return
        api_key = decrypt_secret(gw_row.encrypted_key)
        characters = [
            DraftCharacter(c.name, c.role_type, c.appearance_prompt, c.voice_id) for c in series.characters
        ]
        ordered = sorted(series.episodes, key=lambda e: e.episode_number)
        prev_hook = ""
        for ep in ordered:
            restore = "ready" if ep.final_video_9_16 else "draft"
            try:
                draft = write_episode_with_ai_gateway(
                    api_key=api_key,
                    idea=series.idea or series.title,
                    genre=series.genre,
                    episode_number=ep.episode_number,
                    episode_count=len(ordered),
                    characters=characters,
                    visual_style=series.visual_style,
                    previous_hook=prev_hook,
                    origin=settings.ai_gateway_url,
                    llm_model=load_compute_prefs(series.user_id).get("llm_model", ""),
                )
                if draft is not None:
                    _save_episode_draft(db, ep, draft, list(series.characters))
                    for scene in ep.scenes:
                        scene.render_note = "เขียนบทต่อเนื่องผ่าน AI Gateway (ai.nutthawut.dev)"
                    ep.status = restore
                    prev_hook = draft.cliffhanger_hook or prev_hook
                else:
                    ep.status = restore
                db.commit()
            except Exception:
                db.rollback()
                ep_row = db.get(Episode, ep.id)
                if ep_row is not None and ep_row.status == "queued":
                    ep_row.status = restore
                    db.commit()
    finally:
        db.close()


@app.post("/studio/series")
def create_series(
    request: Request,
    title: str = Form(""),
    genre: str = Form("romance"),
    idea: str = Form(""),
    episode_target: int = Form(3),
    audience: str = Form("ผู้ชมซีรีส์สั้นอายุ 18-35"),
    visual_style: str = Form(""),
    routing_mode: str = Form(DEFAULT_VIDEO_PROVIDER),
    video_provider: str = Form(""),
    voice_target: str = Form(""),
    image_target: str = Form(""),
    aspect: str = Form("9:16"),
    use_llm: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        owned = db.query(SeriesProject).filter(SeriesProject.user_id == user.id).count()
        limit = PLAN_SERIES_LIMIT.get(user.plan_tier, 1)
        if owned >= limit:
            flash(request, f"แพ็กเกจนี้เปิดได้ {limit} เรื่อง", "warn")
            return RedirectResponse("/studio", status_code=303)
        if genre not in GENRE_LABELS:
            genre = "romance"
        title = (title.strip() or "ซีรีส์ไม่มีชื่อ")[:255]
        idea = idea.strip() or title
        count = max(1, min(int(episode_target or 1), 20))
        from app.routes_studio_pro import VISUAL_STYLE_PRESETS

        vs_raw = (visual_style or "").strip()
        vs_key = vs_raw.lower()
        if vs_key in VISUAL_STYLE_PRESETS:
            resolved_visual_style = VISUAL_STYLE_PRESETS[vs_key]["value"][:120]
        elif vs_raw:
            resolved_visual_style = vs_raw[:120]
        else:
            resolved_visual_style = VISUAL_STYLE_PRESETS["luxury_glam"]["value"][:120]
        visual_style = resolved_visual_style

        gw_row = (
            db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
            if use_llm == "1"
            else None
        )
        gw_key = decrypt_secret(gw_row.encrypted_key) if gw_row else ""

        characters = default_characters(genre)
        synopsis = ""
        used_ai_meta = False
        if gw_key:
            ai_meta = draft_series_meta_with_ai_gateway(
                api_key=gw_key,
                title=title,
                idea=idea,
                genre=genre,
                origin=settings.ai_gateway_url,
            )
            if ai_meta is not None:
                synopsis, characters = ai_meta
                used_ai_meta = True

        local_synopsis, drafts = write_season_local(
            idea=idea,
            genre=genre,
            episode_count=count,
            characters=characters,
            visual_style=visual_style,
        )
        if not synopsis:
            synopsis = local_synopsis

        chosen_provider = (video_provider or "").strip() or (
            routing_mode.strip() if routing_mode.strip() in VIDEO_PROVIDERS else ""
        )
        db_routing_mode = "manual" if routing_mode.strip() == "manual" else "auto_cost_optimizer"
        if chosen_provider or voice_target.strip() or image_target.strip():
            vt_hint, vm_hint = resolve_provider_routing(chosen_provider) if chosen_provider else ("", "")
            save_compute_prefs(
                user.id,
                video_target=vt_hint or None,
                video_model=vm_hint or None,
                voice_target=voice_target.strip() or None,
                image_target=image_target.strip() or None,
            )

        series = SeriesProject(
            user_id=user.id,
            title=title,
            genre=genre,
            synopsis=synopsis,
            idea=idea,
            visual_style=visual_style,
            target_audience=(audience.strip() or "ผู้ชมซีรีส์สั้นอายุ 18-35")[:150],
            episode_target=count,
            routing_mode=db_routing_mode,
            default_aspect_ratio=aspect if aspect in {"9:16", "4:5", "16:9"} else "9:16",
        )
        db.add(series)
        db.flush()
        char_rows = []
        for character in characters:
            row = SeriesCharacter(
                series_id=series.id,
                name=(character.name or "ตัวละคร")[:100],
                role_type=character.role_type if character.role_type in {"protagonist", "antagonist", "supporting"} else "supporting",
                appearance_prompt=character.appearance_prompt,
                voice_id=(character.voice_id or "th-TH-PremwadeeNeural")[:100],
            )
            db.add(row)
            char_rows.append(row)
        db.flush()
        for draft in drafts:
            episode = Episode(
                series_id=series.id,
                episode_number=draft.episode_number,
                title=(draft.title or f"ตอนที่ {draft.episode_number}")[:255],
                cliffhanger_hook=draft.cliffhanger_hook,
                status="queued" if gw_key else "draft",
            )
            db.add(episode)
            db.flush()
            _save_episode_draft(db, episode, draft, char_rows)
            if chosen_provider and chosen_provider in VIDEO_PROVIDERS:
                for sc in episode.scenes:
                    sc.video_provider = chosen_provider
                    sc.recommendation_reason = VIDEO_PROVIDERS[chosen_provider].best_for[:255]
                    sc.scene_cost_usd = estimate_scene_cost(chosen_provider, sc.duration_sec)
            if gw_key:
                episode.status = "queued"
        db.commit()
        if gw_key:
            threading.Thread(target=_rewrite_series_background, args=(series.id,), daemon=True).start()
            flash(
                request,
                f"สร้างซีรีส์{'พร้อมเรื่องย่อและตัวละครจาก AI' if used_ai_meta else ''}แล้ว · กำลังให้ LLM บน ai.nutthawut.dev เขียนบททั้ง {count} ตอนต่อเนื่องเบื้องหลัง",
                "ok",
            )
        else:
            flash(
                request,
                "ร่างบทจากห้องเครื่องแล้ว (เปิดใช้ LLM โดยติ๊กตัวเลือก LLM และใส่คีย์ ai.nutthawut.dev ในเมนูเชื่อมต่อ API)",
                "info",
            )
        return RedirectResponse(f"/studio/series/{series.id}", status_code=303)
    finally:
        db.close()


@app.get("/studio/series/{series_id}", response_class=HTMLResponse)
def series_detail(request: Request, series_id: int):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        episodes = sorted(series.episodes, key=lambda e: e.episode_number)
        for episode in episodes:
            _align_episode_costs(db, episode)
        sheets = {character.id: _ensure_character_sheet(character) for character in series.characters}
        sheet_versions = {
            c.id: int(Path(c.reference_image_path).stat().st_mtime)
            if (c.reference_image_path and Path(c.reference_image_path).is_file())
            else 1
            for c in series.characters
        }
        from app.i18n import get_lang
        from app.services.trailer_studio import check_series_trailer_readiness, read_trailer_meta

        logo_file = settings.storage_path / f"series_{series.id}" / "channel_logo.png"
        channel_logo_rel = _rel(str(logo_file)) if logo_file.is_file() else ""
        channel_logo_ver = int(logo_file.stat().st_mtime) if logo_file.is_file() else 0

        db.commit()
        from app.services.cover_generator import get_episode_cover_status
        episode_covers = {ep.id: get_episode_cover_status(series.id, ep.id) for ep in episodes}
        return render_page(
            request,
            "series_detail.html",
            db,
            series=series,
            episodes=episodes,
            episode_covers=episode_covers,
            sheets=sheets,
            sheet_versions=sheet_versions,
            role_labels=_ROLE_LABELS,
            locations=list_locations(series.id),
            voice_options=VOICE_OPTIONS,
            trailer_readiness=check_series_trailer_readiness(series, lang=get_lang(request)),
            trailer_meta=read_trailer_meta(series.id),
            compute_prefs=load_compute_prefs(user.id),
            vast_info=fetch_vast_status(_user_gateway_key(db, user)),
            channel_logo_rel=channel_logo_rel,
            channel_logo_ver=channel_logo_ver,
        )
    finally:
        db.close()


_LOCAL_PREVIEW_NOTE = "ตอนนั้นเรนเดอร์เป็นพรีวิวในเครื่อง"
_STALE_KEY_NOTES = (
    "ยังไม่มีคีย์ gemini",
    "ยังไม่มีคีย์ kling",
    "ยังไม่มีคีย์ runway",
    "ยังไม่มีคีย์ claude",
    "ยังไม่มีคีย์ openrouter",
)


def _snap_duration(provider: str, duration_sec: int) -> int:
    spec = VIDEO_PROVIDERS.get(provider, VIDEO_PROVIDERS[DEFAULT_VIDEO_PROVIDER])
    raw = max(2, min(int(duration_sec or 4), 30))
    if provider == "colab_wan21":
        return raw
    return min(spec.allowed_durations, key=lambda item: (abs(item - raw), -item))


def _align_episode_costs(db: Session, episode: Episode) -> None:
    total = Decimal("0")
    dirty = False
    for scene in episode.scenes:
        snapped = _snap_duration(scene.video_provider, scene.duration_sec)
        if scene.duration_sec != snapped:
            scene.duration_sec = snapped
            dirty = True
        cost = estimate_scene_cost(scene.video_provider, scene.duration_sec)
        if scene.scene_cost_usd != cost:
            scene.scene_cost_usd = cost
            dirty = True
        total += cost
        note = scene.render_note or ""
        if any(old in note.lower() for old in _STALE_KEY_NOTES):
            scene.render_note = _LOCAL_PREVIEW_NOTE
            dirty = True
        reason = (scene.recommendation_reason or "").replace("Kling Omni", "Runway Gen-4.5").replace("Veo 3.1 Standard", "Veo 3.1")
        if reason != (scene.recommendation_reason or ""):
            scene.recommendation_reason = reason[:255]
            dirty = True
    if episode.estimated_cost_usd != total:
        episode.estimated_cost_usd = total
        dirty = True
    if dirty:
        db.commit()


_ROLE_LABELS = {"protagonist": "ตัวละครหลัก", "antagonist": "ตัวร้าย", "supporting": "ตัวละครสมทบ"}


def _save_uploaded_portrait(raw: bytes, series_id: int, character_id: int) -> Path:
    """Validate and save a real character portrait using top-weighted cropping to preserve faces."""
    import io
    from PIL import Image, ImageOps

    if not raw or len(raw) > 15 * 1024 * 1024:
        raise ValueError("ไฟล์รูปต้องมีขนาดไม่เกิน 15 MB")
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im = ImageOps.fit(im, (720, 960), method=Image.Resampling.LANCZOS, centering=(0.5, 0.2))
        dest = portrait_path_for(series_id, character_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        im.save(dest, "PNG", optimize=True)
    return dest


def _media_rel_and_ver(path_str: str | None) -> tuple[str, int]:
    """Return `(rel_path, mtime)` if file exists locally OR is archived in NAS manifest."""
    if not path_str:
        return "", 0
    rel = _rel(path_str)
    if not rel:
        return "", 0
    p = Path(path_str)
    if p.is_file():
        try:
            return rel, int(p.stat().st_mtime)
        except OSError:
            return rel, 1
    m = nas_has_file(rel)
    if m:
        return rel, int(float(m.get("mtime") or 1))
    return "", 0


def _ensure_character_sheet(character: SeriesCharacter) -> str:
    from app.services.character_sheet import list_character_refs

    existing = Path(character.reference_image_path) if character.reference_image_path else None
    existing_rel = ""
    if existing is not None:
        rel_ex, _ = _media_rel_and_ver(str(existing))
        if rel_ex:
            existing_rel = rel_ex
            # If it's already a real portrait or ref photo (not the legacy white wireframe sheet), use it directly
            if is_real_portrait(existing) or "_portrait" in rel_ex or "_refs/" in rel_ex:
                return rel_ex

    # Prefer the character's real photorealistic front portrait from the 26-slot ref pack (local or NAS!)
    refs = list_character_refs(character.series_id, character.id)
    if refs:
        pick = refs.get("front_neutral") or refs.get("front") or next(iter(refs.values()))
        rel_ref = str(pick.get("rel") or "").strip()
        if not rel_ref and pick.get("url"):
            u = str(pick["url"]).split("?", 1)[0]
            if u.startswith("/media/"):
                rel_ref = u[len("/media/"):]
        if rel_ref:
            character.reference_image_path = str(settings.storage_path / rel_ref)
            return rel_ref

    if existing_rel:
        return existing_rel

    path = settings.storage_path / f"series_{character.series_id}" / "characters" / f"{character.id}.png"
    draw_reference_sheet(
        character.name,
        _ROLE_LABELS.get(character.role_type, character.role_type),
        character.appearance_prompt,
        path,
    )
    character.reference_image_path = str(path)
    return _rel(str(path))


def _own_series(db: Session, user: User, series_id: int) -> SeriesProject | None:
    series = (
        db.query(SeriesProject)
        .options(
            selectinload(SeriesProject.characters),
            selectinload(SeriesProject.episodes).selectinload(Episode.scenes),
        )
        .filter(SeriesProject.id == series_id)
        .one_or_none()
    )
    if series is None or (series.user_id != user.id and user.role != "admin"):
        return None
    return series


@app.get("/studio/series/{series_id}/characters", response_class=HTMLResponse)
def characters_page(request: Request, series_id: int):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        from app.services.character_sheet import CHARACTER_REF_SLOTS, list_character_refs
        from app.services.tts_engine import voice_sample_path_for, voice_sample_ref_text

        sheets = {c.id: _ensure_character_sheet(c) for c in series.characters}
        voice_samples = {}
        char_refs = {}
        for c in series.characters:
            char_refs[c.id] = list_character_refs(series.id, c.id)
            vp = voice_sample_path_for(series.id, c.id)
            if vp.is_file():
                rel_v = _rel(str(vp))
                if rel_v:
                    voice_samples[c.id] = {
                        "url": f"/media/{rel_v}?v={int(vp.stat().st_mtime)}",
                        "ref_text": voice_sample_ref_text(series.id, c.id),
                    }
        portrait_flags = {
            c.id: (
                bool(char_refs.get(c.id))
                or is_real_portrait(Path(c.reference_image_path) if c.reference_image_path else None)
                or bool(c.reference_image_path and ("_portrait" in c.reference_image_path or "_refs/" in c.reference_image_path) and _media_rel_and_ver(c.reference_image_path)[0])
            )
            for c in series.characters
        }
        sheet_versions = {
            c.id: _media_rel_and_ver(c.reference_image_path)[1]
            for c in series.characters
        }
        db.commit()
        return render_page(
            request,
            "characters.html",
            db,
            series=series,
            sheets=sheets,
            portrait_flags=portrait_flags,
            sheet_versions=sheet_versions,
            voice_samples=voice_samples,
            char_refs=char_refs,
            ref_slots=CHARACTER_REF_SLOTS,
            role_labels=_ROLE_LABELS,
            voice_options=VOICE_OPTIONS,
            compute_prefs=load_compute_prefs(user.id),
        )
    finally:
        db.close()


@app.post("/studio/series/{series_id}/characters/{character_id}/update")
def update_character(
    request: Request,
    series_id: int,
    character_id: int,
    name: str = Form(""),
    role_type: str = Form("supporting"),
    appearance: str = Form(""),
    voice_id: str = Form("th-TH-PremwadeeNeural"),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        character = db.get(SeriesCharacter, character_id)
        if series is None or character is None or character.series_id != series.id:
            return RedirectResponse("/studio", status_code=303)
        if name.strip():
            character.name = name.strip()[:100]
        if role_type in {"protagonist", "antagonist", "supporting"}:
            character.role_type = role_type
        if appearance.strip():
            character.appearance_prompt = appearance.strip()
        character.voice_id = (voice_id.strip() or "th-TH-PremwadeeNeural")[:100]
        # Keep real uploaded portraits intact! Only regenerate wireframe placeholder sheets.
        existing = Path(character.reference_image_path) if character.reference_image_path else None
        if not is_real_portrait(existing):
            sheet_path = settings.storage_path / f"series_{character.series_id}" / "characters" / f"{character.id}.png"
            sheet_path.unlink(missing_ok=True)
            character.reference_image_path = None
            _ensure_character_sheet(character)
        db.commit()
        flash(request, f"บันทึกตัวละคร «{character.name}» เรียบร้อยแล้ว", "ok")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/characters/ai-generate")
def ai_generate_character(
    request: Request,
    series_id: int,
    prompt: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        gw_row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        if not gw_row:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway (sk-gw-...)", "warn")
            return RedirectResponse("/settings/vault", status_code=303)
        secret = decrypt_secret(gw_row.encrypted_key)
        import re as _re

        sys_p = (
            "คุณเป็น Casting Director ซีรีส์แนวตั้งไทยระดับภาพยนตร์ ตอบเป็น JSON เท่านั้น: "
            '{"name": str, "role_type": "protagonist|antagonist|supporting", '
            '"appearance_prompt": "detailed live-action photorealistic English description (age, face, hair, outfit, lighting vibe)", '
            '"voice_gender": "female|male"}'
        )
        usr_p = f"ซีรีส์: {series.title} ({series.genre})\nไอเดียเรื่อง: {series.idea}\nคำสั่งออกแบบตัวละคร: {prompt.strip() or 'ตัวละครสมทบที่มีปมขัดแย้งน่าสนใจ'}"
        try:
            r = httpx.post(
                f"{settings.ai_gateway_url.rstrip('/')}/v1/chat/completions",
                headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
                json={
                    "model": "gemini-2.5-flash",
                    "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}],
                    "temperature": 0.7,
                },
                timeout=45,
            )
            body = r.json() if r.content else {}
            content = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            m = _re.search(r"\{.*\}", content, _re.S)
            data = json.loads(m.group(0)) if m else None
            if not data or not data.get("name") or not data.get("appearance_prompt"):
                raise RuntimeError("AI ไม่ส่งข้อมูลตัวละครครบ")
            role = str(data.get("role_type") or "supporting")
            if role not in {"protagonist", "antagonist", "supporting"}:
                role = "supporting"
            gender = str(data.get("voice_gender") or "female").lower()
            voice = "th-TH-NiwatNeural" if gender == "male" else "th-TH-PremwadeeNeural"
            row = SeriesCharacter(
                series_id=series.id,
                name=str(data["name"]).strip()[:100],
                role_type=role,
                appearance_prompt=str(data["appearance_prompt"]).strip(),
                voice_id=voice,
            )
            db.add(row)
            db.flush()
            _ensure_character_sheet(row)
            db.commit()
            flash(request, f"AI สร้างตัวละคร «{row.name}» เรียบร้อยแล้ว", "ok")
        except Exception as exc:
            flash(request, f"สร้างตัวละครด้วย AI ไม่สำเร็จ: {exc}", "warn")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/characters/{character_id}/ai-enhance")
def ai_enhance_character(request: Request, series_id: int, character_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        character = db.get(SeriesCharacter, character_id)
        if series is None or character is None or character.series_id != series.id:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        gw_row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        if not gw_row:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        from app.services.ai_gateway_video import enhance_prompt_via_gateway

        enhanced = enhance_prompt_via_gateway(
            api_key=decrypt_secret(gw_row.encrypted_key),
            visual_prompt=character.appearance_prompt,
            shot_hint="Character portrait sheet, live-action photorealistic human actor, neutral lighting, full identity lock",
            origin=settings.ai_gateway_url,
        )
        character.appearance_prompt = enhanced
        existing = Path(character.reference_image_path) if character.reference_image_path else None
        if not is_real_portrait(existing):
            sheet_path = settings.storage_path / f"series_{character.series_id}" / "characters" / f"{character.id}.png"
            sheet_path.unlink(missing_ok=True)
            character.reference_image_path = None
            _ensure_character_sheet(character)
        db.commit()
        flash(request, f"AI ปรับพรอมป์ตัวละคร «{character.name}» เป็นคนจริงระดับ Cinema แล้ว", "ok")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/subtitle-style")
def save_subtitle_style_route(
    request: Request,
    episode_id: int,
    language: str = Form("th"),
    preset: str = Form("lakorn_clean"),
    prompt_font: str = Form(""),
    font_size: int = Form(46),
    enabled: str = Form(""),
    hide_speaker: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        save_episode_subtitle_style(
            episode.series_id,
            episode.id,
            language=language,
            preset=preset,
            prompt_font=prompt_font,
            font_size=font_size,
            enabled=enabled == "1",
            hide_speaker=hide_speaker == "1",
        )
        flash(request, f"บันทึกสไตล์ซับไตเติลและภาษา ({'ไทย' if language != 'en' else 'English'}) แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/characters")
async def add_character(
    request: Request,
    series_id: int,
    name: str = Form(""),
    role_type: str = Form("supporting"),
    appearance: str = Form(""),
    voice_id: str = Form("th-TH-PremwadeeNeural"),
    avatar: UploadFile | None = File(None),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None or not name.strip() or not appearance.strip():
            flash(request, "ใส่ชื่อและลักษณะตัวละคร", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        if role_type not in {"protagonist", "antagonist", "supporting"}:
            role_type = "supporting"
        character = SeriesCharacter(
            series_id=series.id,
            name=name.strip()[:100],
            role_type=role_type,
            appearance_prompt=appearance.strip(),
            voice_id=(voice_id.strip() or "th-TH-PremwadeeNeural")[:100],
        )
        db.add(character)
        db.flush()
        uploaded_ok = False
        if avatar is not None and (avatar.filename or "").strip():
            try:
                raw = await avatar.read()
                if raw:
                    dest = _save_uploaded_portrait(raw, series.id, character.id)
                    character.reference_image_path = str(dest)
                    uploaded_ok = True
            except Exception as exc:
                flash(request, f"เพิ่มตัวละครแล้ว แต่ไฟล์รูปไม่ถูกต้อง ({exc})", "warn")
        if not uploaded_ok:
            _ensure_character_sheet(character)
        db.commit()
        flash(
            request,
            "เพิ่มตัวละครพร้อมรูปหน้าแล้ว — จะใช้สร้างวิดีโอ I2V ทันที"
            if uploaded_ok
            else "เพิ่มตัวละครแล้ว สามารถอัปโหลดรูปหน้าเพื่อใช้ I2V ได้ในหน้านี้",
            "ok",
        )
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/delete")
def delete_series(request: Request, series_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None or (series.user_id != user.id and user.role != "admin"):
            return RedirectResponse("/studio", status_code=303)
        title = series.title
        ep_ids = [ep.id for ep in series.episodes]
        # เก็บรายการไฟล์สำหรับลบออกจาก NAS ใน background (ไม่ block HTTP response)
        nas_rels: list[str] = []
        for ep in series.episodes:
            for path_str in (ep.final_video_9_16, ep.final_video_4_5, ep.final_video_16_9):
                rel = _rel(path_str)
                if rel:
                    nas_rels.append(rel)
            for sc in ep.scenes:
                for p in (sc.clip_path, sc.audio_path):
                    rel = _rel(p)
                    if rel:
                        nas_rels.append(rel)
        # ยกเลิกงานเรนเดอร์ที่ยังค้างอยู่ของซีรีส์นี้ก่อนลบ DB
        if ep_ids:
            try:
                from app.services import cancel_registry

                active_jobs = (
                    db.query(RenderJob)
                    .filter(RenderJob.episode_id.in_(ep_ids), RenderJob.completed_at.is_(None))
                    .all()
                )
                for job in active_jobs:
                    cancel_registry.request_cancel(job.id)
                    job.current_step = "cancelled"
                    job.completed_at = datetime.utcnow()
            except Exception:
                pass
        series_dir = settings.storage_path / f"series_{series.id}"
        db.delete(series)
        db.commit()
        if series_dir.exists():
            shutil.rmtree(series_dir, ignore_errors=True)
        # ลบไฟล์บน NAS แบบ background เพื่อไม่ให้หน้าเว็บค้าง/timeout
        if nas_rels:
            import threading

            def _bg_nas_cleanup(paths: list[str]) -> None:
                for rel in paths:
                    try:
                        nas_delete_file(rel)
                    except Exception:
                        pass

            threading.Thread(target=_bg_nas_cleanup, args=(nas_rels,), daemon=True).start()
        flash(request, f"ลบซีรีส์ \"{title}\" และไฟล์วิดีโอทั้งหมดเรียบร้อยแล้ว", "ok")
        return RedirectResponse("/studio", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/characters/{character_id}/upload-avatar")
async def upload_character_avatar(
    request: Request,
    series_id: int,
    character_id: int,
    avatar: UploadFile = File(...),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        character = db.get(SeriesCharacter, character_id)
        if series is None or character is None or character.series_id != series.id:
            return RedirectResponse("/studio", status_code=303)
        raw = await avatar.read()
        if not raw or len(raw) > 15 * 1024 * 1024:
            flash(request, "ไฟล์รูปต้องมีขนาดไม่เกิน 15 MB", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        try:
            dest = _save_uploaded_portrait(raw, series.id, character.id)
            character.reference_image_path = str(dest)
            db.commit()
            flash(request, f"อัปโหลดรูปหน้า «{character.name}» เรียบร้อยแล้ว — จะถูกส่งใช้สร้างวิดีโอ I2V ทุกฉากของตัวละครนี้ (เรนเดอร์ใหม่เพื่ออัปเดตคลิปเก่า)", "ok")
        except Exception as exc:
            flash(request, f"ไฟล์รูปไม่ถูกต้อง ({exc.__class__.__name__})", "danger")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/characters/{character_id}/delete")
def delete_character(request: Request, series_id: int, character_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        character = db.get(SeriesCharacter, character_id)
        if series is None or character is None or character.series_id != series.id:
            return RedirectResponse("/studio", status_code=303)
        from app.services.character_sheet import character_ref_dir
        from app.services.tts_engine import voice_sample_path_for

        v_wav = voice_sample_path_for(series.id, character.id)
        for orphan in (
            settings.storage_path / f"series_{series.id}" / "characters" / f"{character.id}.png",
            portrait_path_for(series.id, character.id),
            v_wav,
            v_wav.with_suffix(".txt"),
        ):
            orphan.unlink(missing_ok=True)
        rdir = character_ref_dir(series.id, character.id)
        if rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
        db.delete(character)
        db.commit()
        flash(request, "ลบตัวละครแล้ว", "ok")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@app.get("/studio/episodes/{episode_id}", response_class=HTMLResponse)
def workspace(request: Request, episode_id: int):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        _align_episode_costs(db, episode)
        scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
        job = (
            db.query(RenderJob)
            .filter(RenderJob.episode_id == episode.id)
            .order_by(RenderJob.id.desc())
            .first()
        )
        videos = {
            "9:16": _rel(episode.final_video_9_16),
            "4:5": _rel(episode.final_video_4_5),
            "16:9": _rel(episode.final_video_16_9),
        }
        scene_clips = {}
        scene_clips_16_9 = {}
        scene_audios = {}
        scene_versions = {}
        storyboard_images = {}
        from app.services.bgm_engine import BGM_MOODS, load_episode_audio_settings
        from app.services.clip_versions import list_clip_versions
        from app.services.hook_scorer import load_hook_score

        ep_folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        has_custom_bgm = (ep_folder / "custom_bgm.mp3").is_file()
        export_pack = load_export_pack(episode.series_id, episode.id)

        from app.services.storyboard_gen import list_scene_storyboard_frames
        storyboard_frames = {}
        for sc in scenes:
            rel_clip, ver_clip = _media_rel_and_ver(sc.clip_path)
            if rel_clip:
                scene_clips[sc.id] = f"{rel_clip}?v={ver_clip}"
            clip_16_9_path = ep_folder / f"scene_{sc.scene_order:02d}_16x9.mp4"
            rel_16_9, ver_16_9 = _media_rel_and_ver(str(clip_16_9_path))
            if rel_16_9:
                scene_clips_16_9[sc.id] = f"{rel_16_9}?v={ver_16_9}"
            rel_aud, ver_aud = _media_rel_and_ver(sc.audio_path)
            if rel_aud:
                scene_audios[sc.id] = f"{rel_aud}?v={ver_aud}"
            vers = list_clip_versions(episode.series_id, episode.id, sc.id)
            if vers:
                scene_versions[sc.id] = vers
            frames = list_scene_storyboard_frames(episode.series_id, episode.id, sc.id)
            if frames:
                storyboard_frames[sc.id] = frames
                storyboard_images[sc.id] = frames[0]["url"]
        # Estimate GPU render time only for approved scenes needing generation
        pending_shots = sum(
            max(1, int((max(2, s.duration_sec or 4) + 4.4) // 4.5))
            for s in scenes
            if (s.approval_status or "draft") == "approved" and s.status != "completed"
        )
        vast_info_ctx = fetch_vast_status(_user_gateway_key(db, user))
        gw_ctx = _gateway_status(db, user)
        colab_is_a100 = "A100" in str(gw_ctx.get("gpu_info") or "").upper()
        if pending_shots:
            if vast_info_ctx.get("vast_online") and vast_info_ctx.get("colab_online"):
                per_shot_min = 0.28 if colab_is_a100 else 0.32
            elif vast_info_ctx.get("vast_online") or (vast_info_ctx.get("colab_online") and colab_is_a100):
                per_shot_min = 0.42
            elif vast_info_ctx.get("colab_online"):
                per_shot_min = 0.95
            else:
                per_shot_min = 0.55
            render_eta_min = round(pending_shots * per_shot_min, 1)
        else:
            render_eta_min = 0.0
        video_v = max(
            (
                int(Path(p).stat().st_mtime)
                for p in (episode.final_video_9_16, episode.final_video_4_5, episode.final_video_16_9)
                if p and Path(p).is_file()
            ),
            default=0,
        )
        characters = sorted(episode.series.characters, key=lambda c: c.id)
        approved_count = sum(1 for s in scenes if (s.approval_status or "draft") == "approved")
        draft_count = sum(1 for s in scenes if (s.approval_status or "draft") == "draft")
        rejected_count = sum(1 for s in scenes if (s.approval_status or "draft") == "rejected")
        caption_preview, pinned_preview = build_caption(
            episode.title, episode.cliffhanger_hook or "", "tiktok"
        )
        from app.services.character_sheet import CHARACTER_REF_SLOTS, list_character_refs
        from app.services.location_bible import list_locations
        from app.services.sfx_engine import (
            AMBIENCE_CATALOG,
            SFX_CATALOG,
            load_episode_sound_design,
            resolve_scene_soundscape,
        )
        from app.services.workflow_graph import TRANSITION_TYPES, load_workflow_graph

        locations = list_locations(episode.series_id)
        locs_by_id = {str(l.get("id")): l for l in locations}
        workflow_graph = load_workflow_graph(episode.series_id, episode.id, scenes, characters, locations)
        wf_by_sc = {int(n["scene_id"]): n for n in workflow_graph.get("nodes", []) if "scene_id" in n}
        audio_settings_ctx = load_episode_audio_settings(episode.series_id, episode.id)
        scene_sound_overrides = load_episode_sound_design(episode.series_id, episode.id)
        scene_soundscapes = {}
        for sc in scenes:
            nd = wf_by_sc.get(sc.id, {})
            loc_obj = locs_by_id.get(str(nd.get("location_id") or "")) or {}
            loc_ctx = f"{loc_obj.get('name') or ''} {loc_obj.get('prompt') or ''}".strip()
            sp_data = sc.shot_plan_data or {}
            sp_txt = " ".join(str(sh.get("action") or "") for sh in (sp_data.get("shots") or []) if isinstance(sh, dict))
            scene_soundscapes[sc.id] = resolve_scene_soundscape(
                dialogue=sc.dialogue_text or "",
                visual_prompt=sc.visual_prompt or "",
                location_context=loc_ctx,
                shot_plan_text=sp_txt,
                episode_audio_cfg=audio_settings_ctx,
                scene_override=scene_sound_overrides.get(sc.id),
            )
        char_thumbs = {}
        char_ref_counts = {}
        for c in characters:
            char_ref_counts[c.id] = len(list_character_refs(episode.series_id, c.id))
            rel_c = _rel(c.reference_image_path) if c.reference_image_path and Path(c.reference_image_path).is_file() else ""
            if rel_c:
                char_thumbs[c.id] = f"/media/{rel_c}?v={int(Path(c.reference_image_path).stat().st_mtime)}"
        from app.services.cover_generator import get_episode_cover_status
        episode_cover = get_episode_cover_status(episode.series_id, episode.id)
        return render_page(
            request,
            "studio_workspace.html",
            db,
            episode=episode,
            episode_cover=episode_cover,
            scenes=scenes,
            characters=characters,
            locations=locations,
            workflow_graph=workflow_graph,
            ref_slots=CHARACTER_REF_SLOTS,
            transition_types=TRANSITION_TYPES,
            char_thumbs=char_thumbs,
            char_ref_counts=char_ref_counts,
            approved_count=approved_count,
            draft_count=draft_count,
            rejected_count=rejected_count,
            job=job,
            progress=progress_payload(episode, job),
            platforms=PLATFORM_LABELS,
            video_rel=videos["9:16"],
            videos=videos,
            scene_clips=scene_clips,
            scene_clips_16_9=scene_clips_16_9,
            scene_audios=scene_audios,
            scene_versions=scene_versions,
            storyboard_images=storyboard_images,
            storyboard_frames=storyboard_frames,
            has_custom_bgm=has_custom_bgm,
            export_pack=export_pack,
            audio_settings=audio_settings_ctx,
            bgm_moods=BGM_MOODS,
            ambience_catalog=AMBIENCE_CATALOG,
            sfx_catalog=SFX_CATALOG,
            scene_soundscapes=scene_soundscapes,
            scene_sound_overrides=scene_sound_overrides,
            hook_score=load_hook_score(episode.series_id, episode.id),
            render_eta_min=render_eta_min,
            pending_shots=pending_shots,
            video_v=video_v,
            gateway=gw_ctx,
            compute_prefs=load_compute_prefs(user.id),
            vast_info=vast_info_ctx,
            caption_preview=caption_preview,
            pinned_preview=pinned_preview,
            sub_style=load_episode_subtitle_style(episode.series_id, episode.id),
            sub_presets=SUBTITLE_PRESETS,
            voice_options=VOICE_OPTIONS,
        )
    finally:
        db.close()


def _own_episode(db: Session, user: User, episode_id: int) -> Episode | None:
    episode = (
        db.query(Episode)
        .options(
            selectinload(Episode.scenes),
            joinedload(Episode.series).selectinload(SeriesProject.characters),
            selectinload(Episode.schedules),
        )
        .filter(Episode.id == episode_id)
        .one_or_none()
    )
    if episode is None or episode.series is None:
        return None
    if episode.series.user_id != user.id and user.role != "admin":
        return None
    return episode


@app.get("/studio/series/{series_id}/episodes")
def list_series_episodes_redirect(series_id: int):
    return RedirectResponse(f"/studio/series/{series_id}", status_code=303)


@app.post("/studio/series/{series_id}/rewrite-all")
def rewrite_series_all(request: Request, series_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        gw_row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").first()
        if not gw_row:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway (sk-gw-...) กรุณาไปที่หน้าเชื่อมต่อ API ก่อน", "warn")
            return RedirectResponse("/settings/vault", status_code=303)
        for ep in series.episodes:
            if ep.status != "rendering":
                ep.status = "queued"
        db.commit()
        threading.Thread(target=_rewrite_series_background, args=(series.id,), daemon=True).start()
        flash(request, f"กำลังให้ LLM บน ai.nutthawut.dev เขียนบทใหม่ต่อเนื่องทั้ง {len(series.episodes)} ตอนเบื้องหลัง รีเฟรชดูผลได้เลย", "ok")
        return RedirectResponse(f"/studio/series/{series.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/episodes")
def add_episode(request: Request, series_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        ordered = sorted(series.episodes, key=lambda e: e.episode_number)
        next_num = (ordered[-1].episode_number if ordered else 0) + 1
        prev_hook = (ordered[-1].cliffhanger_hook or "") if ordered else ""
        characters = [
            DraftCharacter(c.name, c.role_type, c.appearance_prompt, c.voice_id) for c in series.characters
        ]
        gw_row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        draft = None
        note = ""
        if gw_row:
            draft = write_episode_with_ai_gateway(
                api_key=decrypt_secret(gw_row.encrypted_key),
                idea=series.idea or series.title,
                genre=series.genre,
                episode_number=next_num,
                episode_count=max(next_num, series.episode_target or next_num),
                characters=characters,
                visual_style=series.visual_style,
                previous_hook=prev_hook,
                origin=settings.ai_gateway_url,
            )
            if draft is not None:
                note = "เขียนบทต่อเนื่องผ่าน AI Gateway (ai.nutthawut.dev)"
        if draft is None:
            draft = write_episode_local(
                idea=series.idea or series.title,
                genre=series.genre,
                episode_number=next_num,
                episode_count=max(next_num, series.episode_target or next_num),
                characters=characters,
                visual_style=series.visual_style,
            )
            note = "ร่างจากห้องเครื่อง"
        episode = Episode(
            series_id=series.id,
            episode_number=next_num,
            title=(draft.title or f"ตอนที่ {next_num}")[:255],
            cliffhanger_hook=draft.cliffhanger_hook,
            status="draft",
        )
        db.add(episode)
        db.flush()
        _save_episode_draft(db, episode, draft, list(series.characters))
        for scene in episode.scenes:
            scene.render_note = note[:255]
        series.episode_target = max(series.episode_target or 0, next_num)
        db.commit()
        flash(request, f"เพิ่มตอนที่ {next_num} แล้ว ({note})", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/meta")
def update_episode_meta(
    request: Request,
    episode_id: int,
    title: str = Form(""),
    cliffhanger_hook: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        if title.strip():
            episode.title = title.strip()[:255]
        episode.cliffhanger_hook = cliffhanger_hook.strip()
        db.commit()
        flash(request, "บันทึกชื่อตอนและปมท้ายตอนแล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/scenes")
def add_scene(
    request: Request,
    episode_id: int,
    dialogue_text: str = Form(""),
    visual_prompt: str = Form(""),
    duration_sec: int = Form(4),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        next_order = max((s.scene_order for s in episode.scenes), default=0) + 1
        provider = "colab_wan21" if not settings.openrouter_enabled else "kling_omni"
        dur = _snap_duration(provider, duration_sec)
        scene = EpisodeScene(
            episode_id=episode.id,
            scene_order=next_order,
            duration_sec=dur,
            camera_movement="slow push-in",
            dialogue_text=dialogue_text.strip(),
            visual_prompt=visual_prompt.strip() or "Vertical 9:16 cinematic Thai drama scene",
            video_provider=provider,
            recommendation_reason="เพิ่มฉากเอง",
            scene_cost_usd=estimate_scene_cost(provider, dur),
            status="pending",
        )
        db.add(scene)
        db.commit()
        flash(request, f"เพิ่มฉาก {next_order} แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}/delete")
def delete_scene(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return RedirectResponse("/studio", status_code=303)
        db.delete(scene)
        db.flush()
        for idx, item in enumerate(sorted(episode.scenes, key=lambda s: s.scene_order), start=1):
            item.scene_order = idx
        db.commit()
        flash(request, "ลบฉากและจัดลำดับใหม่แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


def _srt_ts(seconds: float) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    hrs, ms = divmod(ms, 3_600_000)
    mins, ms = divmod(ms, 60_000)
    secs, ms = divmod(ms, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


@app.get("/studio/episodes/{episode_id}/subtitles.srt")
def download_srt(request: Request, episode_id: int):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        lines: list[str] = []
        cursor = 0.0
        idx = 1
        for scene in sorted(episode.scenes, key=lambda s: s.scene_order):
            text = (scene.dialogue_text or "").strip()
            dur = _clip_seconds(scene)
            if text:
                lines.append(f"{idx}\n{_srt_ts(cursor)} --> {_srt_ts(cursor + dur)}\n{text}\n")
                idx += 1
            cursor += dur
        body = "\n".join(lines) or "1\n00:00:00,000 --> 00:00:04,000\n...\n"
        return PlainTextResponse(
            body,
            headers={
                "Content-Disposition": f'attachment; filename="episode-{episode.episode_number}.srt"',
                "Content-Type": "text/plain; charset=utf-8",
            },
        )
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}")
def update_scene(
    request: Request,
    episode_id: int,
    scene_id: int,
    dialogue_text: str = Form(""),
    visual_prompt: str = Form(""),
    video_provider: str = Form(DEFAULT_VIDEO_PROVIDER),
    camera_movement: str = Form(""),
    duration_sec: int = Form(6),
    speaker_character_id: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return RedirectResponse("/studio", status_code=303)
        if video_provider not in VIDEO_PROVIDERS:
            video_provider = DEFAULT_VIDEO_PROVIDER
        before = (
            (scene.dialogue_text or "").strip(),
            scene.visual_prompt,
            scene.video_provider,
            scene.duration_sec,
            scene.speaker_character_id,
        )
        scene.dialogue_text = dialogue_text.strip()
        scene.visual_prompt = visual_prompt.strip() or scene.visual_prompt
        scene.video_provider = video_provider
        scene.camera_movement = (camera_movement.strip() or scene.camera_movement or "")[:100] or None
        scene.duration_sec = _snap_duration(video_provider, duration_sec)
        if speaker_character_id.strip():
            try:
                cid = int(speaker_character_id.strip())
                char = db.get(SeriesCharacter, cid)
                if char is not None and char.series_id == episode.series_id:
                    scene.speaker_character_id = char.id
            except ValueError:
                pass
        after = (scene.dialogue_text, scene.visual_prompt, scene.video_provider, scene.duration_sec, scene.speaker_character_id)
        if before != after:
            scene.approval_status = "draft"
            if scene.status in {"completed", "failed"}:
                scene.status = "pending"  # content changed -> needs a fresh render (old clip is kept until then)
        scene.scene_cost_usd = estimate_scene_cost(scene.video_provider, scene.duration_sec)
        scene.recommendation_reason = VIDEO_PROVIDERS[scene.video_provider].best_for[:255]
        episode.estimated_cost_usd = sum((s.scene_cost_usd or 0 for s in episode.scenes), Decimal("0"))
        db.commit()
        flash(request, f"บันทึกฉาก {scene.scene_order} แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


def _rewrite_background(episode_id: int) -> None:
    db = SessionLocal()
    try:
        episode = (
            db.query(Episode)
            .options(joinedload(Episode.scenes), joinedload(Episode.series).joinedload(SeriesProject.characters))
            .filter(Episode.id == episode_id)
            .one_or_none()
        )
        if episode is None or episode.series is None:
            return
        series = episode.series
        had_scenes = bool(list(episode.scenes))
        restore = "ready" if episode.final_video_9_16 else "draft"
        characters = [
            DraftCharacter(c.name, c.role_type, c.appearance_prompt, c.voice_id) for c in series.characters
        ]
        gw_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == series.user_id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        router_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == series.user_id, ApiKey.provider == "openrouter", ApiKey.is_valid.is_(True))
            .one_or_none()
            if settings.openrouter_enabled
            else None
        )
        draft = None
        note = ""
        if gw_row:
            draft = write_episode_with_ai_gateway(
                api_key=decrypt_secret(gw_row.encrypted_key),
                idea=series.idea or series.title,
                genre=series.genre,
                episode_number=episode.episode_number,
                episode_count=series.episode_target or 1,
                characters=characters,
                visual_style=series.visual_style,
                origin=settings.ai_gateway_url,
            )
            if draft is not None:
                note = "เขียนบทผ่าน AI Gateway (ai.nutthawut.dev)"
        if draft is None and router_row:
            draft = write_episode_with_openrouter(
                api_key=decrypt_secret(router_row.encrypted_key),
                idea=series.idea or series.title,
                genre=series.genre,
                episode_number=episode.episode_number,
                episode_count=series.episode_target or 1,
                characters=characters,
                visual_style=series.visual_style,
            )
            if draft is not None:
                note = "เขียนบทผ่าน OpenRouter"
        if draft is None and had_scenes:
            episode.status = restore
            db.commit()
            return
        if draft is None:
            draft = write_episode_local(
                idea=series.idea or series.title,
                genre=series.genre,
                episode_number=episode.episode_number,
                episode_count=series.episode_target or 1,
                characters=characters,
                visual_style=series.visual_style,
            )
            note = "เขียนจากห้องเครื่อง เพราะยังไม่ได้ตั้งค่าคีย์ AI Gateway"
        _save_episode_draft(db, episode, draft, list(series.characters))
        for scene in episode.scenes:
            scene.render_note = note[:255]
        db.commit()
    except Exception:
        db.rollback()
        episode = db.get(Episode, episode_id)
        if episode is not None and episode.status == "queued":
            episode.status = "ready" if episode.final_video_9_16 else "draft"
            db.commit()
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/rewrite")
def rewrite_episode(request: Request, episode_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        busy = (
            db.query(RenderJob)
            .filter(RenderJob.episode_id == episode.id, RenderJob.completed_at.is_(None))
            .first()
        )
        if busy or episode.status == "queued":
            flash(request, "มีงานค้างอยู่ รอให้จบก่อนเขียนบทใหม่", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
        episode.status = "queued"
        db.commit()
        threading.Thread(target=_rewrite_background, args=(episode.id,), daemon=True).start()
        flash(request, "กำลังเขียนบทใหม่เบื้องหลัง หน้านี้จะโหลดเองเมื่อเสร็จ และจะไม่ลบบทเดิมถ้า OpenRouter ไม่ตอบ", "info")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


def _approved_scene_count(db: Session, episode_id: int) -> int:
    return (
        db.query(EpisodeScene)
        .filter(EpisodeScene.episode_id == episode_id, EpisodeScene.approval_status == "approved")
        .count()
    )


@app.post("/studio/episodes/{episode_id}/render")
def render_episode(request: Request, episode_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        if _approved_scene_count(db, episode.id) == 0:
            flash(
                request,
                "ยังไม่มีฉากที่อนุมัติ กรุณาตรวจและกดอนุมัติฉาก หรือกดปุ่ม 'อนุมัติทั้งหมด' ก่อนสั่งเรนเดอร์",
                "warn",
            )
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
        message = _queue_episode(db, user, episode, None)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            flash(request, "เข้าคิวแล้ว ระบบจะขอคลิปจาก OpenRouter ก่อน งานที่รับแล้วอาจมีค่าใช้จ่าย", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/series/{series_id}/render-all")
def render_series_all_colab(
    request: Request,
    series_id: int,
    quality: str = Form("tela_h3_ref2va"),
    server_target: str = Form("split"),
    aspect_mode: str = Form(""),
    force: str = Form(""),
    csrf: str = Form(""),
):
    from app.services.clip_versions import archive_clip_version
    from app.services.compute_router import normalize_aspect_mode
    from app.workers.pipeline_tasks import cancel_episode_jobs

    force_overwrite = str(force or "").strip().lower() in ("1", "true", "yes", "on")
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        has_key = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").first()
        if not has_key:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway (sk-gw-...) กรุณาไปที่หน้าเชื่อมต่อ API ก่อน", "warn")
            return RedirectResponse("/settings/vault", status_code=303)
        q = quality if quality in {"rtx4090_48gb_cinema", "tela_h3_ref2va", "tela_h3_fl2va", "a100_cinema", "ss_cinema", "production", "fast"} else "tela_h3_ref2va"
        _cp = load_compute_prefs(user.id)
        srv = (server_target or "").strip().lower()
        if srv not in {"split", "balance", "vast", "colab", "auto"}:
            srv = _cp.get("video_target", "split")
        eff_aspect = normalize_aspect_mode(aspect_mode) if aspect_mode.strip() else str(_cp.get("aspect_mode") or "9:16")
        if aspect_mode.strip():
            save_compute_prefs(user.id, aspect_mode=eff_aspect)
        queued = 0
        skipped_unapproved = 0
        for idx_ep, ep in enumerate(sorted(series.episodes, key=lambda e: e.episode_number)):
            if _approved_scene_count(db, ep.id) == 0:
                skipped_unapproved += 1
                continue
            if force_overwrite:
                cancel_episode_jobs(db, ep.id)
                ep_dir = settings.storage_path / f"series_{ep.series_id}" / "episodes" / str(ep.id)
                for sig_name in (".scene_sig.json", ".scene_sigs.json", ".bg_cancel"):
                    sig_file = ep_dir / sig_name
                    if sig_file.is_file():
                        try:
                            sig_file.unlink()
                        except OSError:
                            pass
                for sc in ep.scenes:
                    if getattr(sc, "approval_status", "approved") == "approved":
                        if sc.clip_path and Path(sc.clip_path).is_file():
                            try:
                                archive_clip_version(ep.series_id, ep.id, sc.id, Path(sc.clip_path))
                            except Exception:
                                pass
                        sc.status = "pending"
                        sc.render_note = "รอเรนเดอร์ใหม่ทับทั้งหมด (Force Overwrite)"
                db.flush()
            else:
                busy = (
                    db.query(RenderJob)
                    .filter(RenderJob.episode_id == ep.id, RenderJob.completed_at.is_(None))
                    .first()
                )
                if busy:
                    continue
            ep_bk = ("vast" if idx_ep % 2 == 0 else "colab") if srv == "balance" else srv
            db.add(RenderJob(
                episode_id=ep.id,
                current_step="queued",
                progress_percent=0,
                celery_task_id=format_render_task_id(q, ep_bk, eff_aspect),
            ))
            ep.status = "queued"
            queued += 1
        if queued == 0 and skipped_unapproved > 0:
            flash(
                request,
                "ยังไม่มีฉากที่อนุมัติในซีรีส์นี้ กรุณาเข้าแต่ละตอนเพื่อกดอนุมัติฉาก หรือกด 'อนุมัติทั้งหมด' ก่อนสั่งเรนเดอร์",
                "warn",
            )
            return RedirectResponse(f"/studio/series/{series.id}", status_code=303)
        db.commit()
        asp_lbl = {"9:16": "แนวตั้ง 9:16", "16:9": "แนวนอน 16:9", "both": "ทั้งสองแนว 9:16 + 16:9"}.get(eff_aspect, eff_aspect)
        mode_lbl = "เรนเดอร์ใหม่ทับทั้งซีรีส์" if force_overwrite else "เข้าคิวเรนเดอร์ทั้งซีรีส์"
        flash(request, f"{mode_lbl} ({queued} ตอน · {asp_lbl} · โหมด {q}) บน GPU แล้ว", "ok")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/render-colab")
def render_episode_colab(
    request: Request,
    episode_id: int,
    quality: str = Form("tela_h3_ref2va"),
    server_target: str = Form(""),
    aspect_mode: str = Form(""),
    csrf: str = Form(""),
):
    from app.services.compute_router import normalize_aspect_mode
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        if _approved_scene_count(db, episode.id) == 0:
            flash(
                request,
                "ยังไม่มีฉากที่อนุมัติ กรุณาตรวจและกดอนุมัติฉาก หรือกดปุ่ม 'อนุมัติทั้งหมด' ก่อนสั่งเรนเดอร์",
                "warn",
            )
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
        has_key = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway")
            .first()
        )
        if not has_key:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway (sk-gw-...) กรุณาไปที่หน้าเชื่อมต่อ API ก่อน", "warn")
            return RedirectResponse("/settings/vault", status_code=303)
        q = quality if quality in {"rtx4090_48gb_cinema", "tela_h3_ref2va", "tela_h3_fl2va", "a100_cinema", "ss_cinema", "production", "fast"} else "tela_h3_ref2va"
        _cp = load_compute_prefs(user.id)
        chosen_bk = server_target.strip().lower() or str(_cp.get("video_target") or _cp.get("backend") or "split")
        eff_aspect = normalize_aspect_mode(aspect_mode) if aspect_mode.strip() else str(_cp.get("aspect_mode") or "9:16")
        if aspect_mode.strip():
            save_compute_prefs(user.id, aspect_mode=eff_aspect)
        task_mode = format_render_task_id(q, chosen_bk, eff_aspect)
        message = _queue_episode(db, user, episode, None, task_mode=task_mode)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            label = {
                "rtx4090_48gb_cinema": "RTX 4090 48GB / L40S · Tela 14-Step 720p 24fps (Vast.ai)",
                "tela_h3_ref2va": "Tela MiniMax-H3 Ref2VA (INT4 · L4/A100)",
                "tela_h3_fl2va": "Tela MiniMax-H3 FL2VA (INT4 · L4/A100)",
                "a100_cinema": "Wan 2.1/2.2 14B Cinema (Vast A100)",
                "ss_cinema": "LTX-Video Fast I2V (A100/L4)",
                "production": "Production (28 steps)",
                "fast": "Fast Draft (20 steps)",
            }[q]
            srv_lbl = {"auto": "Auto", "split": "Split 2x (Colab + Vast.ai)", "colab": "Colab Pro+", "vast": "Vast.ai Cloud"}.get(chosen_bk, chosen_bk)
            asp_lbl = {"9:16": "แนวตั้ง 9:16", "16:9": "แนวนอน 16:9", "both": "ทั้งสองแนว 9:16 + 16:9"}.get(eff_aspect, eff_aspect)
            flash(request, f"เข้าคิวเรนเดอร์ {label} ({asp_lbl}) บน {srv_lbl} แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/preview")
def preview_episode(request: Request, episode_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        message = _queue_episode(db, user, episode, None, local_only=True)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            flash(request, "เข้าคิวพรีวิวในเครื่องแล้ว ไม่ได้เรียก OpenRouter", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}/rerender")
def rerender_scene(
    request: Request,
    episode_id: int,
    scene_id: int,
    csrf: str = Form(""),
    aspect_mode: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return RedirectResponse("/studio", status_code=303)
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        if (scene.approval_status or "draft") != "approved":
            flash(request, f"ฉาก {scene.scene_order} ยังไม่ได้รับการอนุมัติ กรุณากดอนุมัติฉากนี้ก่อนสั่งเรนเดอร์ใหม่", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
        scene.status = "pending"
        from app.services.compute_router import normalize_aspect_mode as _norm_am
        req_am = _norm_am(aspect_mode) if (aspect_mode or "").strip() else ""
        task_mode_ov = None
        if req_am:
            prefs = load_compute_prefs(user.id)
            bk = str(prefs.get("video_target") or prefs.get("backend") or "vast").strip().lower()
            vm = str(prefs.get("video_model") or "tela-minimax-h3-ref2va").strip().lower()
            gp = str(prefs.get("vast_gpu_profile") or "rtx_4090_48gb").strip().lower()
            if "ref2va" in vm:
                q = "rtx4090_48gb_cinema" if gp in ("rtx_4090_48gb", "l40s_48gb") else "tela_h3_ref2va"
            elif "fl2va" in vm:
                q = "tela_h3_fl2va"
            else:
                q = "a100_cinema"
            task_mode_ov = format_render_task_id(q, bk, req_am)
        message = _queue_episode(db, user, episode, scene.id, task_mode=task_mode_ov)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            lbl = f"แนวนอน 16:9 ใหม่" if req_am == "16:9" else ("แนวตั้ง 9:16 ใหม่" if req_am == "9:16" else "ใหม่")
            flash(request, f"ส่งฉาก {scene.scene_order} เข้าคิวเจนคลิป{lbl}บน GPU แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/schedule")
def schedule_post(
    request: Request,
    episode_id: int,
    platform: str = Form("tiktok"),
    scheduled_at: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None or platform not in PLATFORM_LABELS:
            return RedirectResponse("/studio", status_code=303)
        try:
            when = parse_bangkok_local(scheduled_at)
        except ValueError:
            flash(request, "เวลาไม่ถูกต้อง", "danger")
            return RedirectResponse(f"/studio/episodes/{episode_id}", status_code=303)
        key_row = (
            db.query(ApiKey)
            .filter(
                ApiKey.user_id == user.id,
                ApiKey.provider == key_name_for(platform),
                ApiKey.is_valid.is_(True),
            )
            .one_or_none()
        )
        token = decrypt_secret(key_row.encrypted_key) if key_row else ""
        blocked = schedule_block_reason(
            status=episode.status,
            video_path=episode.final_video_9_16 or "",
            platform=platform,
            token=token,
        )
        if blocked:
            flash(request, blocked, "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
        caption, pinned = build_caption(episode.title, episode.cliffhanger_hook or "", platform)
        db.add(
            PublishSchedule(
                episode_id=episode.id,
                platform=platform,
                scheduled_at=when,
                caption=caption,
                pinned_comment=pinned,
                publish_status="scheduled",
            )
        )
        db.commit()
        flash(request, "ตั้งเวลาโพสต์แล้ว จะยิงเมื่อถึงเวลาและมีโทเคนของแพลตฟอร์มนั้น", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


def progress_payload(episode: Episode, job: RenderJob | None) -> dict:
    order = ["script", "character_ref", "video_scenes", "tts_audio", "ffmpeg_merge", "ready"]
    labels = {
        "script": "เขียนบท",
        "character_ref": "ภาพตัวละคร",
        "video_scenes": "เจนวิดีโอ",
        "tts_audio": "พากย์เสียง",
        "ffmpeg_merge": "ตัดต่อ",
        "ready": "พร้อมเผยแพร่",
    }
    if episode.status in {"ready", "published"} and (job is None or job.progress_percent == 100):
        steps = [{"key": key, "label": labels[key], "percent": 100} for key in order]
        return {"status": episode.status, "progress": 100, "step": "ready", "steps": steps, "error": ""}
    if job is None:
        steps = [{"key": key, "label": labels[key], "percent": 0} for key in order]
        return {"status": episode.status, "progress": 0, "step": "draft", "steps": steps, "error": ""}
    current = job.current_step if job.current_step in order else "video_scenes"
    if job.current_step in {"queued", "running"}:
        current = "script"
    idx = order.index(current) if current in order else 0
    steps = []
    for position, key in enumerate(order):
        if job.progress_percent >= 100:
            percent = 100
        elif position < idx:
            percent = 100
        elif position == idx:
            percent = min(95, max(10, job.progress_percent))
        else:
            percent = 0
        steps.append({"key": key, "label": labels[key], "percent": percent})
    return {
        "status": episode.status,
        "progress": job.progress_percent,
        "step": job.current_step,
        "steps": steps,
        "error": job.error_log or "",
    }


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}/export-16x9")
def export_scene_16x9(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401)
        try:
            check_csrf(request, csrf)
        except Exception:
            return JSONResponse({"ok": False, "error": "csrf"}, status_code=403)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"ok": False, "error": "missing"}, status_code=404)
        scene = next((s for s in episode.scenes if s.id == scene_id), None)
        if scene is None or not scene.clip_path:
            return JSONResponse({"ok": False, "error": "ฉากนี้ยังไม่มีคลิปวิดีโอ"}, status_code=404)

        from app.services.nas_storage import ensure_local_file, upload_file_async
        from app.services.ffmpeg_composer import ffmpeg_path, probe_dimensions, _run as _ff_run

        src_p = Path(scene.clip_path)
        if not src_p.is_file():
            rel_src = _rel(scene.clip_path)
            if rel_src:
                ensure_local_file(rel_src, src_p)
        if not src_p.is_file():
            return JSONResponse({"ok": False, "error": "ไม่พบไฟล์คลิปต้นฉบับ"}, status_code=404)

        ep_folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        ep_folder.mkdir(parents=True, exist_ok=True)
        out_16_9 = ep_folder / f"scene_{scene.scene_order:02d}_16x9.mp4"
        if not out_16_9.is_file() or out_16_9.stat().st_size < 10_000:
            w_in, h_in = probe_dimensions(src_p)
            if w_in >= h_in and w_in > 0:
                vf = "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1,format=yuv420p"
                _ff_run([
                    ffmpeg_path(), "-y", "-i", str(src_p), "-vf", vf,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-c:a", "copy", "-movflags", "+faststart", str(out_16_9),
                ])
            else:
                fc = (
                    "[0:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,boxblur=24:6,eq=brightness=-0.12:saturation=0.88[bg];"
                    "[0:v]scale=-2:1080:force_original_aspect_ratio=decrease[fg];"
                    "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[vout]"
                )
                _ff_run([
                    ffmpeg_path(), "-y", "-i", str(src_p), "-filter_complex", fc,
                    "-map", "[vout]", "-map", "0:a?",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-c:a", "copy", "-movflags", "+faststart", str(out_16_9),
                ])
            rel_out = _rel(str(out_16_9))
            if rel_out:
                upload_file_async(out_16_9, rel_out, keep_local_override=True)

        rel_final, ver_final = _media_rel_and_ver(str(out_16_9))
        return JSONResponse({"ok": True, "url": f"/media/{rel_final}?v={ver_final}"})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:180]}, status_code=500)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}/re-lipsync")
def re_lipsync_scene(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
    """Re-run neural Thai Lip-Sync (Pose Guard + Fast CodeFormer) on an existing scene clip using its latest voice track."""
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return RedirectResponse("/studio", status_code=303)
        ep_dir = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        clip_p = Path(scene.clip_path) if scene.clip_path else (ep_dir / f"scene_{scene.scene_order:02d}.mp4")
        aud_p = ep_dir / f"scene_{scene.scene_order:02d}.mp3"
        if not clip_p.is_file() or not aud_p.is_file():
            flash(request, f"ฉาก {scene.scene_order} ยังไม่มีคลิปหรือไฟล์เสียงสำหรับ Re-LipSync", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
        gw_key = get_user_api_key(db, user.id, "ai_gateway") or ""
        if not gw_key.strip():
            flash(request, "ยังไม่ได้ตั้งค่า AI Gateway API Key", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
        from app.workers.pipeline_tasks import _apply_colab_lipsync
        from app.services.nas_storage import upload_file_async
        tmp_out = ep_dir / f"scene_{scene.scene_order:02d}.relipsync.mp4"
        ok, engine = _apply_colab_lipsync(gw_key, clip_p, aud_p, tmp_out, target_backend="vast")
        if ok and tmp_out.is_file() and tmp_out.stat().st_size > 10_000:
            tmp_out.replace(clip_p)
            rel_c = _rel(str(clip_p))
            if rel_c:
                upload_file_async(clip_p, rel_c, keep_local_override=True)
            flash(request, f"Re-LipSync ฉาก {scene.scene_order} สำเร็จ ({engine})", "ok")
        else:
            tmp_out.unlink(missing_ok=True)
            flash(request, f"Re-LipSync ฉาก {scene.scene_order} ไม่สำเร็จ — กรุณาตรวจสอบว่า GPU Node เปิดอยู่ ({engine})", "warn")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@app.get("/api/episodes/{episode_id}/progress")
def episode_progress(request: Request, episode_id: int):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"error": "login"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"error": "missing"}, status_code=404)
        job = db.query(RenderJob).filter(RenderJob.episode_id == episode.id).order_by(RenderJob.id.desc()).first()
        payload = progress_payload(episode, job)
        payload["videos"] = {
            "9:16": f"/media/{_rel(episode.final_video_9_16)}" if episode.final_video_9_16 else "",
            "4:5": f"/media/{_rel(episode.final_video_4_5)}" if episode.final_video_4_5 else "",
            "16:9": f"/media/{_rel(episode.final_video_16_9)}" if episode.final_video_16_9 else "",
        }
        return payload
    finally:
        db.close()


def _clip_seconds(scene) -> float:
    """Real length of the rendered scene clip (falls back to the planned duration)."""
    try:
        if scene.clip_path and Path(scene.clip_path).is_file():
            measured = probe_duration(Path(scene.clip_path))
            if measured > 0.3:
                return measured
    except Exception:
        pass
    return float(scene.duration_sec or 4)


def _rel(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).resolve().relative_to(settings.storage_path.resolve()).as_posix()
    except ValueError:
        return ""


@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request, status: str = "all"):
    from app.services.compute_router import parse_render_aspect_mode
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        all_jobs = (
            db.query(RenderJob)
            .options(joinedload(RenderJob.episode).joinedload(Episode.series))
            .join(Episode)
            .join(SeriesProject)
            .filter(SeriesProject.user_id == user.id)
            .order_by(RenderJob.id.desc())
            .limit(100)
            .all()
        )
        counts = {"all": len(all_jobs), "running": 0, "queued": 0, "ready": 0, "stopped": 0}
        job_meta = {}
        for j in all_jobs:
            is_loc, qual, bk = parse_render_task_id(j.celery_task_id)
            am = parse_render_aspect_mode(j.celery_task_id)
            is_active = j.completed_at is None and j.current_step not in ("ready", "failed", "cancelled")
            if is_active and j.current_step == "queued":
                counts["queued"] += 1
            elif is_active:
                counts["running"] += 1
            elif j.current_step == "ready":
                counts["ready"] += 1
            else:
                counts["stopped"] += 1
            job_meta[j.id] = {
                "is_local": is_loc,
                "quality": qual,
                "backend": bk or "auto",
                "aspect_mode": am,
                "is_active": is_active,
            }

        st_filter = (status or "all").strip().lower()
        if st_filter == "active":
            jobs = [j for j in all_jobs if job_meta[j.id]["is_active"]]
        elif st_filter == "ready":
            jobs = [j for j in all_jobs if j.current_step == "ready"]
        elif st_filter == "stopped":
            jobs = [j for j in all_jobs if j.current_step in ("failed", "cancelled")]
        else:
            st_filter = "all"
            jobs = all_jobs

        return render_page(
            request,
            "queue.html",
            db,
            jobs=jobs,
            job_meta=job_meta,
            queue_counts=counts,
            active_filter=st_filter,
            gateway=_gateway_status(db, user),
            compute_prefs=load_compute_prefs(user.id),
            vast_info=fetch_vast_status(_user_gateway_key(db, user)),
        )
    finally:
        db.close()


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, q: str = "", plan: str = ""):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        if user.role != "admin":
            flash(request, "หน้านี้สำหรับผู้ดูแลระบบ", "warn")
            return RedirectResponse("/dashboard", status_code=303)
        query = db.query(User).order_by(User.id.desc())
        if q.strip():
            like = f"%{q.strip()}%"
            query = query.filter(
                (User.email.like(like)) | (User.full_name.like(like)) | (User.username.like(like))
            )
        if plan in {"free", "creator", "studio"}:
            query = query.filter(User.plan_tier == plan)
        users = query.limit(200).all()
        jobs = (
            db.query(RenderJob)
            .options(joinedload(RenderJob.episode))
            .order_by(RenderJob.id.desc())
            .limit(15)
            .all()
        )
        usage = shutil.disk_usage(settings.storage_path)
        storage_bytes = 0
        for p in settings.storage_path.rglob("*"):
            try:
                if p.is_file():
                    storage_bytes += p.stat().st_size
            except OSError:
                pass
        return render_page(
            request,
            "admin.html",
            db,
            users=users,
            jobs=jobs,
            disk_free=usage.free,
            disk_total=usage.total,
            storage_bytes=storage_bytes,
            q=q,
            plan=plan,
        )
    finally:
        db.close()


@app.post("/admin/users/{user_id}")
def admin_update_user(
    request: Request,
    user_id: int,
    action: str = Form(""),
    plan_tier: str = Form("free"),
    monthly_budget_usd: str = Form("100"),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        actor = current_user(request, db)
        if actor is None:
            return go_login()
        if actor.role != "admin":
            return RedirectResponse("/dashboard", status_code=303)
        target = db.get(User, user_id)
        if target is None:
            return RedirectResponse("/admin", status_code=303)
        if action == "suspend":
            if target.id != actor.id:
                target.is_active = not target.is_active
                flash(request, f"อัปเดตสถานะของ {target.email} แล้ว", "ok")
        elif action == "reset":
            temporary = secrets.token_urlsafe(8)
            target.password_hash = hash_password(temporary)
            flash(request, f"รหัสชั่วคราวของ {target.email}: {temporary}", "ok")
        elif action == "plan":
            if plan_tier in {"free", "creator", "studio"}:
                target.plan_tier = plan_tier
            try:
                budget_val = Decimal(monthly_budget_usd)
                if budget_val >= 0:
                    target.monthly_budget_usd = budget_val
                    flash(request, f"บันทึกโควตาของ {target.email} แล้ว", "ok")
                else:
                    flash(request, "งบรายเดือนต้องไม่ติดลบ", "warn")
            except Exception:
                flash(request, "รูปแบบงบรายเดือนไม่ถูกต้อง", "warn")
        elif action == "verify":
            target.email_verified = True
            flash(request, f"ยืนยันอีเมลให้ {target.email} แล้ว", "ok")
        db.commit()
        return RedirectResponse("/admin", status_code=303)
    finally:
        db.close()


@app.api_route("/media/public/{exp}/{sig}/{rel_path:path}", methods=["GET", "HEAD"])
def public_media(request: Request, exp: int, sig: str, rel_path: str):
    from app.services.social_publisher import verify_public_media

    if not verify_public_media(rel_path, exp, sig):
        return JSONResponse({"error": "expired"}, status_code=404)
    root = settings.storage_path.resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents and target != root:
        return JSONResponse({"error": "path"}, status_code=404)
    if not target.is_file():
        if not nas_download_file(rel_path, target):
            return JSONResponse({"error": "missing"}, status_code=404)
    return _range_file_response(request, target, cache_control="public, max-age=3600")


@app.get("/api/colab/status")
def colab_status_api(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"error": "login"}, status_code=401)
        return _gateway_status(db, user, force_refresh=True)
    finally:
        db.close()


@app.post("/settings/colab/{action}")
def colab_power_route(request: Request, action: str, back: str = Form("/dashboard"), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        safe_back = back if back.startswith("/") and not back.startswith("//") and "\\" not in back else "/dashboard"
        if action not in {"start", "stop", "refresh"}:
            return RedirectResponse(safe_back, status_code=303)
        _GW_CACHE.pop(user.id, None)
        if action == "refresh":
            st = _gateway_status(db, user, force_refresh=True)
            label = "ออนไลน์พร้อมใช้งาน" if st.get("online") else "ออฟไลน์"
            flash(request, f"สถานะ {st.get('node_name')}: {label} {st.get('gpu_info') or ''}".strip(), "ok" if st.get("online") else "info")
            return RedirectResponse(safe_back, status_code=303)
        row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        if row is None:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway (sk-gw-...)", "warn")
            return RedirectResponse("/settings/vault", status_code=303)
        secret = decrypt_secret(row.encrypted_key)
        try:
            r = httpx.post(
                f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/node/{action}",
                headers={"Authorization": f"Bearer {secret}"},
                timeout=30,
            )
            body = r.json() if r.content else {}
            if not isinstance(body, dict):
                body = {}
            msg = str(body.get("message") or body.get("detail") or f"HTTP {r.status_code}")
            flash(request, msg, "ok" if r.status_code == 200 else "warn")
        except (httpx.HTTPError, ValueError) as exc:
            flash(request, f"สั่ง {action} เครื่องไม่สำเร็จ ({exc.__class__.__name__})", "danger")
        _GW_CACHE.pop(user.id, None)
        return RedirectResponse(safe_back, status_code=303)
    finally:
        db.close()


def _enrich_nas_catalog_with_series(db: Session, user: User, data: dict) -> dict[int, str]:
    series_map = {
        s.id: s.title
        for s in db.query(SeriesProject.id, SeriesProject.title).filter(SeriesProject.user_id == user.id).all()
    }
    for sg in data.get("series_groups", []):
        sid = sg.get("series_id")
        if sid is None:
            sg["title_th"] = "คลังเสียงกลาง (SFX / BGM / Ambience)"
            sg["title_en"] = "Shared Audio Pool (SFX / BGM / Ambience)"
        else:
            title = series_map.get(sid) or f"Series #{sid}"
            sg["title_th"] = title
            sg["title_en"] = title
    for it in data.get("items", []):
        sid = it.get("series_id")
        if sid is None:
            it["series_title"] = "คลังเสียงกลาง"
        else:
            it["series_title"] = series_map.get(sid) or f"Series #{sid}"
    return series_map


@app.get("/settings/nas", response_class=HTMLResponse)
def nas_settings_page(
    request: Request,
    category: str = "all",
    series_id: str = "all",
    q: str = "",
    location: str = "all",
    page: int = 1,
):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        catalog = nas_list_media_catalog(
            category=category, series_id=series_id, q=q, location=location, page=page, per_page=36
        )
        series_map = _enrich_nas_catalog_with_series(db, user, catalog)
        return render_page(
            request,
            "nas_settings.html",
            db,
            catalog=catalog,
            nas_categories=NAS_CATEGORIES,
            active_category=category or "all",
            active_series=series_id or "all",
            active_location=location or "all",
            q=q,
            series_map=series_map,
        )
    finally:
        db.close()


@app.get("/api/nas/catalog")
def nas_catalog_api(
    request: Request,
    category: str = "all",
    series_id: str = "all",
    q: str = "",
    location: str = "all",
    page: int = 1,
    per_page: int = 36,
):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"error": "login"}, status_code=401)
        data = nas_list_media_catalog(
            category=category, series_id=series_id, q=q, location=location, page=page, per_page=per_page
        )
        _enrich_nas_catalog_with_series(db, user, data)
        return JSONResponse(data)
    finally:
        db.close()


@app.post("/settings/nas/migrate")
def nas_migrate_route(request: Request, only_unsynced: str = Form("0"), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        ok, msg = nas_start_full_migration(only_unsynced=(only_unsynced == "1"))
        flash(request, msg, "ok" if ok else "warn")
        return RedirectResponse("/settings/nas", status_code=303)
    finally:
        db.close()


@app.post("/api/nas/migrate")
def nas_migrate_api(request: Request, only_unsynced: str = Form("0"), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401)
        ok, msg = nas_start_full_migration(only_unsynced=(only_unsynced == "1"))
        return JSONResponse({"ok": ok, "message": msg, "status": nas_migration_status()})
    finally:
        db.close()


@app.get("/api/nas/migrate/status")
def nas_migrate_status_api(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"error": "login"}, status_code=401)
        return JSONResponse(nas_migration_status())
    finally:
        db.close()


@app.post("/api/nas/sync-file")
def nas_sync_single_api(request: Request, rel_path: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401)
        clean = rel_path.replace("\\", "/").lstrip("/")
        root = settings.storage_path.resolve()
        target = (root / clean).resolve()
        if root not in target.parents or not target.is_file():
            return JSONResponse({"ok": False, "error": "ไม่พบไฟล์ในเครื่อง"}, status_code=404)
        ok, detail = nas_upload_file(target, clean)
        return JSONResponse({"ok": ok, "detail": detail})
    finally:
        db.close()


@app.post("/api/nas/delete-file")
def nas_delete_single_api(request: Request, rel_path: str = Form(""), csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401)
        clean = rel_path.replace("\\", "/").lstrip("/")
        if not clean or ".." in clean:
            return JSONResponse({"ok": False, "error": "invalid_path"}, status_code=400)
        ok = nas_delete_file(clean)
        return JSONResponse({"ok": ok})
    finally:
        db.close()


@app.post("/settings/nas/clear-thumb-cache")
def nas_clear_thumb_cache_route(request: Request, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        count, freed_mb = nas_clear_thumb_cache()
        flash(request, f"ล้างแคชรูป WebP Thumbnail แล้ว {count} ไฟล์ (ประหยัด {freed_mb} MB)", "ok")
        return RedirectResponse("/settings/nas", status_code=303)
    finally:
        db.close()


@app.post("/settings/nas")
def nas_settings_save(
    request: Request,
    enabled: str = Form(""),
    protocol: str = Form("synology"),
    host: str = Form("nas.que-home.com"),
    webdav_url: str = Form("https://nas.que-home.com"),
    base_path: str = Form("/video/drama-studio"),
    nas_user: str = Form(""),
    nas_password: str = Form(""),
    mount_path: str = Form(""),
    keep_local: str = Form(""),
    csrf: str = Form(""),
):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        save_nas_config(
            enabled=enabled == "1",
            protocol=protocol,
            host=host,
            webdav_url=webdav_url,
            base_path=base_path,
            user=nas_user,
            password=nas_password,
            mount_path=mount_path,
            keep_local=keep_local == "1",
        )
        flash(request, "บันทึกการตั้งค่า NAS แล้ว (มีผลทันทีโดยไม่ต้องรีสตาร์ทเซิร์ฟเวอร์)", "ok")
        return RedirectResponse("/settings/nas", status_code=303)
    finally:
        db.close()


@app.post("/settings/nas/clear-password")
def nas_clear_password_route(request: Request, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        clear_nas_password()
        flash(request, "ลบรหัสผ่าน NAS ที่บันทึกไว้แล้ว", "ok")
        return RedirectResponse("/settings/nas", status_code=303)
    finally:
        db.close()


@app.post("/settings/nas/test")
def nas_test_route(request: Request, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        ok, message = nas_test_connection()
        flash(request, message, "ok" if ok else "warn")
        return RedirectResponse("/settings/nas", status_code=303)
    finally:
        db.close()


def _video_size_bytes(path_str: str | None) -> int:
    if not path_str:
        return 0
    try:
        p = Path(path_str)
        return p.stat().st_size if p.is_file() else 0
    except OSError:
        return 0


@app.get("/videos", response_class=HTMLResponse)
def videos_library(request: Request, q: str = "", series_id: str = ""):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series_list = (
            db.query(SeriesProject)
            .filter(SeriesProject.user_id == user.id)
            .order_by(SeriesProject.id.desc())
            .all()
        )
        ep_query = (
            db.query(Episode)
            .join(SeriesProject)
            .options(joinedload(Episode.series), selectinload(Episode.scenes))
            .filter(SeriesProject.user_id == user.id)
            .order_by(Episode.id.desc())
        )
        if series_id.isdigit():
            ep_query = ep_query.filter(Episode.series_id == int(series_id))
        if q.strip():
            like = f"%{q.strip()}%"
            ep_query = ep_query.filter(Episode.title.like(like))
        items = []
        total_bytes = 0
        for ep in ep_query.all():
            v9 = _rel(ep.final_video_9_16)
            v4 = _rel(ep.final_video_4_5)
            v16 = _rel(ep.final_video_16_9)
            size_b = (
                _video_size_bytes(ep.final_video_9_16)
                + _video_size_bytes(ep.final_video_4_5)
                + _video_size_bytes(ep.final_video_16_9)
            )
            total_bytes += size_b
            if v9 or v4 or v16:
                dur = sum(int(s.duration_sec or 0) for s in ep.scenes)
                items.append({
                    "episode": ep,
                    "series": ep.series,
                    "v9": v9,
                    "v4": v4,
                    "v16": v16,
                    "size_mb": round(size_b / (1024 * 1024), 2),
                    "duration_sec": dur,
                    "scene_count": len(ep.scenes),
                })
        return render_page(
            request,
            "videos.html",
            db,
            items=items,
            series_list=series_list,
            total_mb=round(total_bytes / (1024 * 1024), 2),
            q=q,
            selected_series=series_id,
        )
    finally:
        db.close()


@app.post("/videos/{episode_id}/sync-nas")
def video_sync_nas(request: Request, episode_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/videos", status_code=303)
        uploaded = 0
        failed = []
        for path_str in (episode.final_video_9_16, episode.final_video_4_5, episode.final_video_16_9):
            if not path_str:
                continue
            p = Path(path_str)
            rel = _rel(path_str)
            if p.is_file() and rel:
                ok, detail = nas_upload_file(p, rel)
                if ok:
                    uploaded += 1
                else:
                    failed.append(detail)
        if uploaded:
            flash(request, f"ซิงค์ไฟล์ขึ้น NAS ({settings.nas_host}) สำเร็จ {uploaded} ไฟล์", "ok")
        else:
            flash(request, f"ยังไม่ได้อัปโหลดไป NAS: {', '.join(failed) or 'ตรวจสอบการตั้งค่า NAS ใน .env'}", "warn")
        return RedirectResponse("/videos", status_code=303)
    finally:
        db.close()


@app.post("/videos/{episode_id}/delete-files")
def video_delete_files(request: Request, episode_id: int, csrf: str = Form("")):
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/videos", status_code=303)
        for path_str in (episode.final_video_9_16, episode.final_video_4_5, episode.final_video_16_9):
            rel = _rel(path_str)
            if rel:
                nas_delete_file(rel)
        episode.final_video_9_16 = None
        episode.final_video_4_5 = None
        episode.final_video_16_9 = None
        episode.status = "draft"
        db.commit()
        flash(request, f"ลบไฟล์วิดีโอของ {episode.title} แล้ว (บทและฉากยังอยู่ครบ)", "ok")
        return RedirectResponse("/videos", status_code=303)
    finally:
        db.close()


_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
_MEDIA_CHUNK_SIZE = 1024 * 256
_THUMB_ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".webp"}


def _webp_thumb_path(rel_path: str, width: int) -> Path:
    import hashlib
    key = hashlib.sha1(f"{rel_path}|w={width}".encode("utf-8")).hexdigest()[:24]
    d = settings.storage_path / ".thumb_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}_w{width}.webp"


def _ensure_webp_thumbnail(source: Path, rel_path: str, width: int) -> Path | None:
    if source.suffix.lower() not in _THUMB_ALLOWED_EXT:
        return None
    thumb = _webp_thumb_path(rel_path, width)
    try:
        if thumb.is_file() and source.is_file() and thumb.stat().st_mtime >= source.stat().st_mtime:
            return thumb
        from PIL import Image, ImageOps
        with Image.open(source) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            w0, h0 = im.size
            if w0 > width:
                h1 = max(1, int(round(h0 * (width / float(w0)))))
                im = im.resize((width, h1), Image.Resampling.LANCZOS)
            import os
            tmp = thumb.with_name(f"{thumb.stem}.{os.getpid()}.{threading.get_ident()}.tmp.webp")
            try:
                im.save(tmp, format="WEBP", quality=82, method=4)
                tmp.replace(thumb)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            return thumb
    except Exception:
        return None


def _range_file_response(
    request: Request,
    target: Path,
    *,
    cache_control: str = "private, max-age=3600",
):
    stat_res = target.stat()
    file_size = stat_res.st_size
    content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    etag = f'"{stat_res.st_mtime_ns:x}-{file_size:x}"'
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": cache_control,
        "ETag": etag,
    }

    range_header = request.headers.get("range", "").strip()
    is_head = request.method.upper() == "HEAD"

    if not range_header:
        inm = (request.headers.get("if-none-match") or "").strip()
        if inm and (inm == etag or inm == f"W/{etag}"):
            return Response(status_code=304, headers=base_headers)
        if is_head:
            return Response(
                status_code=200,
                media_type=content_type,
                headers={**base_headers, "Content-Length": str(file_size)},
            )
        return FileResponse(target, media_type=content_type, headers=base_headers)

    match = _RANGE_RE.fullmatch(range_header)
    if not match or file_size == 0:
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    if start_str and end_str:
        start = int(start_str)
        end = int(end_str)
    elif start_str:
        start = int(start_str)
        end = file_size - 1
    else:
        suffix = int(end_str)
        if suffix <= 0:
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
            )
        start = max(0, file_size - suffix)
        end = file_size - 1

    if start >= file_size or start > end:
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    end = min(end, file_size - 1)
    content_length = end - start + 1
    headers = {
        **base_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(content_length),
    }

    if is_head:
        return Response(status_code=206, media_type=content_type, headers=headers)

    def _iter_file():
        remaining = content_length
        with target.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(_MEDIA_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(_iter_file(), status_code=206, media_type=content_type, headers=headers)


@app.api_route("/media/{rel_path:path}", methods=["GET", "HEAD"])
def media(request: Request, rel_path: str, w: int = 0):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        root = settings.storage_path.resolve()
        target = (root / rel_path).resolve()
        if root not in target.parents and target != root:
            return JSONResponse({"error": "path"}, status_code=404)
        parts = target.relative_to(root).parts
        if user.role != "admin" and parts and parts[0].startswith("series_"):
            try:
                series_id = int(parts[0].split("_", 1)[1])
            except ValueError:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            series = db.get(SeriesProject, series_id)
            if series is None:
                return JSONResponse({"error": "missing"}, status_code=404)
            if series.user_id != user.id:
                return JSONResponse({"error": "forbidden"}, status_code=403)

        cc = "private, max-age=604800, immutable" if request.query_params.get("v") else "private, max-age=3600"

        clean_rel = target.relative_to(root).as_posix()
        # Fast-path WebP thumbnailing: serve from .thumb_cache without hitting NAS if still fresh!
        req_w = 0
        if w and target.suffix.lower() in _THUMB_ALLOWED_EXT:
            req_w = max(160, min(960, int(w)))
            cached_thumb = _webp_thumb_path(clean_rel, req_w)
            if cached_thumb.is_file():
                thumb_mtime = cached_thumb.stat().st_mtime
                if target.is_file():
                    if thumb_mtime >= target.stat().st_mtime:
                        return _range_file_response(request, cached_thumb, cache_control=cc)
                else:
                    nas_entry = nas_has_file(clean_rel)
                    if nas_entry and thumb_mtime >= float(nas_entry.get("mtime") or 0):
                        return _range_file_response(request, cached_thumb, cache_control=cc)

        if not target.is_file():
            if not nas_download_file(clean_rel, target):
                return JSONResponse({"error": "missing"}, status_code=404)

        if req_w:
            thumb = _ensure_webp_thumbnail(target, clean_rel, req_w)
            if thumb is not None and thumb.is_file():
                return _range_file_response(request, thumb, cache_control=cc)

        return _range_file_response(request, target, cache_control=cc)
    finally:
        db.close()


# --- split routers (render control / workflow) ---
from app.routes_render import router as _render_router  # noqa: E402
from app.routes_workflow import router as _workflow_router  # noqa: E402
from app.routes_studio_pro import router as _studio_pro_router  # noqa: E402

app.include_router(_render_router)
app.include_router(_workflow_router)
app.include_router(_studio_pro_router)
