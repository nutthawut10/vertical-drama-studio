from __future__ import annotations

import json
import secrets
import shutil
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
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
    check_csrf,
    current_user,
    decrypt_secret,
    encrypt_secret,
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
    write_episode_local,
    write_episode_with_gemini,
    write_season_local,
    DraftCharacter,
)
from app.services.social_publisher import PLATFORM_LABELS, build_caption
from app.services.video_providers import VIDEO_PROVIDERS, estimate_scene_cost, provider_choices
from app.workers.pipeline_tasks import start_worker, stop_worker

templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    start_worker()
    yield
    stop_worker()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    same_site="lax",
    https_only=settings.base_url.startswith("https"),
    max_age=60 * 60 * 24 * 14,
)
app.mount("/static", StaticFiles(directory=str(ROOT / "app" / "static")), name="static")


def db_session() -> Session:
    return SessionLocal()


def render_page(request: Request, name: str, db: Session, **extra):
    user = current_user(request, db)
    context = {
        "request": request,
        "user": user,
        "csrf": ensure_csrf(request),
        "flash_messages": pop_flash(request),
        "app_name": settings.app_name,
        "genres": GENRE_LABELS,
        "providers": provider_choices(),
    }
    context.update(extra)
    return templates.TemplateResponse(request, name, context)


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
                camera_movement=scene.camera_movement,
                dialogue_text=scene.dialogue_text,
                speaker_character_id=by_name.get(scene.speaker_name),
                visual_prompt=scene.visual_prompt,
                video_provider=scene.video_provider,
                recommendation_reason=scene.recommendation_reason[:255],
                scene_cost_usd=cost,
                status="pending",
            )
        )
    episode.title = draft.title
    episode.cliffhanger_hook = draft.cliffhanger_hook
    episode.estimated_cost_usd = estimated
    episode.status = "draft"


def _queue_episode(db: Session, user: User, episode: Episode, scene_id: int | None = None) -> str | None:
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
    job = RenderJob(
        episode_id=episode.id,
        current_step="queued",
        progress_percent=0,
        target_scene_id=scene_id,
        started_at=None,
        completed_at=None,
    )
    episode.status = "queued"
    db.add(job)
    return None


@app.get("/health")
def health():
    with engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1")
    return {"ok": True, "service": "vertical-drama-studio"}


@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    db = db_session()
    try:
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
        user = db.query(User).filter(User.email == email.strip().lower()).one_or_none()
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
        email_clean = email.strip().lower()
        if "@" not in email_clean or len(password) < 8 or len(full_name.strip()) < 2:
            flash(request, "กรอกชื่อ อีเมล และรหัสผ่านอย่างน้อย 8 ตัว", "danger")
            return RedirectResponse("/register", status_code=303)
        if db.query(User).filter(User.email == email_clean).first():
            flash(request, "อีเมลนี้มีบัญชีแล้ว", "danger")
            return RedirectResponse("/register", status_code=303)
        user = User(
            email=email_clean,
            password_hash=hash_password(password),
            full_name=full_name.strip(),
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
        user = db.query(User).filter(User.email == email.strip().lower()).one_or_none()
        if user is None:
            flash(request, "ถ้าอีเมลนี้อยู่ในระบบ จะมีลิงก์ให้ตั้งรหัสใหม่", "info")
            return RedirectResponse("/forgot", status_code=303)
        token, expires = new_reset_token()
        user.reset_token = token
        user.reset_expires = expires
        db.commit()
        flash(request, "เครื่องนี้ไม่ได้ส่งอีเมล ใช้ลิงก์นี้ภายใน 2 ชั่วโมง: " + f"{settings.base_url}/reset/{token}", "info")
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
    state = secrets.token_urlsafe(16)
    request.session["google_state"] = state
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": settings.base_url.rstrip("/") + "/auth/google/callback",
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
        }
    )
    return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + query, status_code=302)


@app.get("/auth/google/callback")
def google_callback(request: Request, code: str = "", state: str = ""):
    if not state or state != request.session.get("google_state"):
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
        if not email:
            flash(request, "Google ไม่ได้ส่งอีเมลมา", "danger")
            return RedirectResponse("/login", status_code=303)
        user = db.query(User).filter(User.email == email).one_or_none()
        if user is None:
            user = User(
                email=email,
                password_hash=hash_password(secrets.token_urlsafe(24)),
                full_name=str(info.get("name") or email.split("@")[0])[:150],
                role="user",
                google_sub=str(info.get("sub") or ""),
                email_verified=True,
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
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
            .options(joinedload(SeriesProject.episodes))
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
        chart = {
            "spent": float(spent or 0),
            "budget": budget,
            "providers": [{"name": VIDEO_PROVIDERS[k].display_name, "count": provider_counts[k]} for k in provider_counts],
            "funnel": {"views": views, "completion": completion, "subscribers": subs},
            "episodes": [
                {"label": f"{ep.series.title[:18]} · {ep.episode_number}", "cost": float(ep.estimated_cost_usd or 0)}
                for item in series
                for ep in sorted(item.episodes, key=lambda e: e.episode_number)[:4]
            ][:8],
        }
        return render_page(request, "dashboard.html", db, series_list=series, chart_json=json.dumps(chart), schedules=schedules)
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
        for provider in PROVIDERS:
            row = saved.get(provider)
            hint = ""
            if row:
                plain = decrypt_secret(row.encrypted_key)
                hint = ("••••" + plain[-4:]) if len(plain) >= 4 else "บันทึกแล้ว"
            cards.append({"provider": provider, "hint": hint, "valid": bool(row and row.is_valid)})
        return render_page(request, "vault.html", db, cards=cards)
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
            existing.is_valid = True
        else:
            db.add(ApiKey(user_id=user.id, provider=provider, encrypted_key=cipher, is_valid=True))
        db.commit()
        flash(request, "เก็บคีย์แบบเข้ารหัสแล้ว", "ok")
        return RedirectResponse("/settings/vault", status_code=303)
    finally:
        db.close()


@app.get("/studio", response_class=HTMLResponse)
def studio_home(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = db.query(SeriesProject).filter(SeriesProject.user_id == user.id).order_by(SeriesProject.id.desc()).all()
        return render_page(
            request,
            "series_list.html",
            db,
            series_list=series,
            series_limit=PLAN_SERIES_LIMIT.get(user.plan_tier, 1),
        )
    finally:
        db.close()


@app.post("/studio/series")
def create_series(
    request: Request,
    title: str = Form(""),
    genre: str = Form("romance"),
    idea: str = Form(""),
    episode_target: int = Form(3),
    audience: str = Form("ผู้ชมซีรีย์สั้นอายุ 18-35"),
    routing_mode: str = Form("auto_cost_optimizer"),
    aspect: str = Form("9:16"),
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
        title = title.strip() or "ซีรีย์ไม่มีชื่อ"
        idea = idea.strip() or title
        count = max(1, min(int(episode_target or 1), 20))
        characters = default_characters(genre)
        synopsis, drafts = write_season_local(
            idea=idea,
            genre=genre,
            episode_count=count,
            characters=characters,
            visual_style="Cinematic Korean Vertical Drama, 8k, realistic lighting",
        )
        series = SeriesProject(
            user_id=user.id,
            title=title,
            genre=genre,
            synopsis=synopsis,
            idea=idea,
            target_audience=audience.strip() or "ผู้ชมซีรีย์สั้นอายุ 18-35",
            episode_target=count,
            routing_mode=routing_mode if routing_mode in {"auto_cost_optimizer", "manual"} else "auto_cost_optimizer",
            default_aspect_ratio=aspect if aspect in {"9:16", "4:5", "16:9"} else "9:16",
        )
        db.add(series)
        db.flush()
        char_rows = []
        for character in characters:
            row = SeriesCharacter(
                series_id=series.id,
                name=character.name,
                role_type=character.role_type,
                appearance_prompt=character.appearance_prompt,
                voice_id=character.voice_id,
            )
            db.add(row)
            char_rows.append(row)
        db.flush()
        for draft in drafts:
            episode = Episode(
                series_id=series.id,
                episode_number=draft.episode_number,
                title=draft.title,
                cliffhanger_hook=draft.cliffhanger_hook,
                status="draft",
            )
            db.add(episode)
            db.flush()
            _save_episode_draft(db, episode, draft, char_rows)
        db.commit()
        flash(request, "ร่างซีรีส์และบททุกตอนแล้ว ตรวจฉากได้จากห้องตัดต่อ", "ok")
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
        return render_page(request, "series_detail.html", db, series=series, episodes=episodes)
    finally:
        db.close()


def _own_series(db: Session, user: User, series_id: int) -> SeriesProject | None:
    series = (
        db.query(SeriesProject)
        .options(joinedload(SeriesProject.characters), joinedload(SeriesProject.episodes))
        .filter(SeriesProject.id == series_id)
        .one_or_none()
    )
    if series is None or (series.user_id != user.id and user.role != "admin"):
        return None
    return series


@app.post("/studio/series/{series_id}/characters")
def add_character(
    request: Request,
    series_id: int,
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
        if series is None or not name.strip() or not appearance.strip():
            flash(request, "ใส่ชื่อและลักษณะตัวละคร", "warn")
            return RedirectResponse(f"/studio/series/{series_id}", status_code=303)
        if role_type not in {"protagonist", "antagonist", "supporting"}:
            role_type = "supporting"
        db.add(
            SeriesCharacter(
                series_id=series.id,
                name=name.strip()[:100],
                role_type=role_type,
                appearance_prompt=appearance.strip(),
                voice_id=voice_id.strip() or "th-TH-PremwadeeNeural",
            )
        )
        db.commit()
        flash(request, "เพิ่มตัวละครแล้ว ระบบจะล็อกหน้านี้ในทุกพรอมป์", "ok")
        return RedirectResponse(f"/studio/series/{series_id}", status_code=303)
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
        scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
        job = (
            db.query(RenderJob)
            .filter(RenderJob.episode_id == episode.id)
            .order_by(RenderJob.id.desc())
            .first()
        )
        return render_page(
            request,
            "studio_workspace.html",
            db,
            episode=episode,
            scenes=scenes,
            job=job,
            progress=progress_payload(episode, job),
            platforms=PLATFORM_LABELS,
            video_rel=_rel(episode.final_video_9_16),
        )
    finally:
        db.close()


def _own_episode(db: Session, user: User, episode_id: int) -> Episode | None:
    episode = (
        db.query(Episode)
        .options(
            joinedload(Episode.scenes),
            joinedload(Episode.series).joinedload(SeriesProject.characters),
            joinedload(Episode.schedules),
        )
        .filter(Episode.id == episode_id)
        .one_or_none()
    )
    if episode is None:
        return None
    if episode.series.user_id != user.id and user.role != "admin":
        return None
    return episode


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}")
def update_scene(
    request: Request,
    episode_id: int,
    scene_id: int,
    dialogue_text: str = Form(""),
    visual_prompt: str = Form(""),
    video_provider: str = Form("kling_omni"),
    camera_movement: str = Form(""),
    duration_sec: int = Form(6),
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
            video_provider = "kling_omni"
        scene.dialogue_text = dialogue_text.strip()
        scene.visual_prompt = visual_prompt.strip() or scene.visual_prompt
        scene.video_provider = video_provider
        scene.camera_movement = camera_movement.strip() or scene.camera_movement
        scene.duration_sec = max(4, min(int(duration_sec or 6), 8))
        scene.scene_cost_usd = estimate_scene_cost(scene.video_provider, scene.duration_sec)
        scene.recommendation_reason = VIDEO_PROVIDERS[scene.video_provider].best_for
        episode.estimated_cost_usd = sum((s.scene_cost_usd or 0 for s in episode.scenes), Decimal("0"))
        db.commit()
        flash(request, f"บันทึกฉาก {scene.scene_order} แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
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
        characters = [
            DraftCharacter(c.name, c.role_type, c.appearance_prompt, c.voice_id) for c in episode.series.characters
        ]
        gemini_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == user.id, ApiKey.provider == "gemini", ApiKey.is_valid.is_(True))
            .one_or_none()
        )
        draft = None
        if gemini_row:
            draft = write_episode_with_gemini(
                api_key=decrypt_secret(gemini_row.encrypted_key),
                idea=episode.series.idea or episode.series.title,
                genre=episode.series.genre,
                episode_number=episode.episode_number,
                episode_count=episode.series.episode_target or 1,
                characters=characters,
                visual_style=episode.series.visual_style,
            )
        if draft is None:
            draft = write_episode_local(
                idea=episode.series.idea or episode.series.title,
                genre=episode.series.genre,
                episode_number=episode.episode_number,
                episode_count=episode.series.episode_target or 1,
                characters=characters,
                visual_style=episode.series.visual_style,
            )
            flash(request, "เขียนบทจากห้องเครื่องของสตูดิโอ เพราะยังไม่มีคีย์ Gemini หรือ API ไม่ตอบ", "info")
        else:
            flash(request, "เขียนบทใหม่ด้วย Gemini แล้ว", "ok")
        _save_episode_draft(db, episode, draft, list(episode.series.characters))
        db.commit()
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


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
        message = _queue_episode(db, user, episode, None)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            flash(request, "เข้าคิวแล้ว ปิดหน้านี้ได้ งานยังเดินอยู่เบื้องหลัง", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@app.post("/studio/episodes/{episode_id}/scenes/{scene_id}/rerender")
def rerender_scene(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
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
        scene.status = "pending"
        message = _queue_episode(db, user, episode, scene.id)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            flash(request, f"ส่งฉาก {scene.scene_order} เข้าคิวใหม่ ทั้งตอนไม่ต้องทำซ้ำ", "ok")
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
            when = datetime.fromisoformat(scheduled_at)
        except ValueError:
            flash(request, "เวลาไม่ถูกต้อง", "danger")
            return RedirectResponse(f"/studio/episodes/{episode_id}", status_code=303)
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


def _rel(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).resolve().relative_to(settings.storage_path.resolve()).as_posix()
    except ValueError:
        return ""


@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        jobs = (
            db.query(RenderJob)
            .join(Episode)
            .join(SeriesProject)
            .filter(SeriesProject.user_id == user.id)
            .order_by(RenderJob.id.desc())
            .limit(30)
            .all()
        )
        return render_page(request, "queue.html", db, jobs=jobs)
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
            query = query.filter((User.email.like(like)) | (User.full_name.like(like)))
        if plan in {"free", "creator", "studio"}:
            query = query.filter(User.plan_tier == plan)
        users = query.limit(200).all()
        jobs = db.query(RenderJob).order_by(RenderJob.id.desc()).limit(15).all()
        usage = shutil.disk_usage(settings.storage_path)
        storage_bytes = sum(p.stat().st_size for p in settings.storage_path.rglob("*") if p.is_file())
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
        elif action == "reset":
            temporary = secrets.token_urlsafe(8)
            target.password_hash = hash_password(temporary)
            flash(request, f"รหัสชั่วคราวของ {target.email}: {temporary}", "ok")
        elif action == "plan":
            if plan_tier in {"free", "creator", "studio"}:
                target.plan_tier = plan_tier
            try:
                target.monthly_budget_usd = Decimal(monthly_budget_usd)
            except Exception:
                pass
        elif action == "verify":
            target.email_verified = True
        db.commit()
        return RedirectResponse("/admin", status_code=303)
    finally:
        db.close()


@app.get("/media/{rel_path:path}")
def media(request: Request, rel_path: str):
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        root = settings.storage_path.resolve()
        target = (root / rel_path).resolve()
        if root not in target.parents and target != root:
            return JSONResponse({"error": "path"}, status_code=404)
        if not target.is_file():
            return JSONResponse({"error": "missing"}, status_code=404)
        return FileResponse(target)
    finally:
        db.close()
