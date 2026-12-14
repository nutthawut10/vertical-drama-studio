from __future__ import annotations

import threading
import time

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.config import settings
from app.models import ApiKey, RenderJob
from app.security import check_rate_limit, decrypt_secret
from app.workers.pipeline_tasks import cancel_episode_jobs

router = APIRouter()

_LIVE_CACHE_LOCK = threading.Lock()
_LIVE_STATUS_CACHE: dict[int, tuple[float, dict]] = {}
_LIVE_CACHE_TTL_SEC = 5.0


def _safe_back(back: str, fallback: str) -> str:
    back = (back or "").strip()
    if back.startswith("/") and not back.startswith("//") and "\\" not in back:
        return back
    return fallback


def _infer_gpu_tier(gpu_info: str, vram_total_mb: int) -> str:
    upper = (gpu_info or "").upper()
    if vram_total_mb >= 36000 or "A100" in upper:
        return "A100"
    if vram_total_mb >= 18000 or "L4" in upper:
        return "L4"
    if "T4" in upper:
        return "T4"
    if vram_total_mb > 0 or upper:
        return "GPU"
    return "CPU"


@router.post("/studio/episodes/{episode_id}/cancel-render")
def cancel_episode_render(
    request: Request,
    episode_id: int,
    csrf: str = Form(""),
    back: str = Form(""),
):
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        cancelled = cancel_episode_jobs(db, episode.id)
        if cancelled:
            flash(request, f"สั่งหยุดการเรนเดอร์ตอนที่ {episode.episode_number} แล้ว ({cancelled} งาน)", "warn")
        else:
            flash(request, "ไม่มีงานเรนเดอร์ที่กำลังทำงานอยู่", "info")
        target = _safe_back(back, f"/studio/episodes/{episode.id}")
        return RedirectResponse(target, status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/cancel-all")
def cancel_series_all_renders(
    request: Request,
    series_id: int,
    csrf: str = Form(""),
    back: str = Form(""),
):
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        total = 0
        for ep in series.episodes:
            total += cancel_episode_jobs(db, ep.id)
        if total:
            flash(request, f"สั่งหยุดการเรนเดอร์ทั้งซีรีส์แล้ว ({total} งาน)", "warn")
        else:
            flash(request, "ไม่มีงานเรนเดอร์ที่ค้างอยู่ในซีรีส์นี้", "info")
        target = _safe_back(back, f"/studio/series/{series.id}")
        return RedirectResponse(target, status_code=303)
    finally:
        db.close()


@router.get("/studio/episodes/{episode_id}/render-state")
def episode_render_state(request: Request, episode_id: int):
    from app.main import _own_episode, current_user, db_session

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"error": "login"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"error": "missing"}, status_code=404)
        job = (
            db.query(RenderJob)
            .filter(RenderJob.episode_id == episode.id)
            .order_by(RenderJob.id.desc())
            .first()
        )
        step = job.current_step if job is not None else "draft"
        progress = int(job.progress_percent or 0) if job is not None else 0
        job_id = job.id if job is not None else None
        cancelled = step == "cancelled"
        can_cancel = bool(
            episode.status in {"queued", "rendering"}
            or (job is not None and job.completed_at is None and step not in {"cancelled"})
        )
        scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
        scene_notes = [
            {
                "id": s.id,
                "scene_order": s.scene_order,
                "status": s.status,
                "note": f"ฉาก {s.scene_order}: {s.render_note}",
            }
            for s in scenes
            if (s.render_note or "").strip()
        ]
        return JSONResponse(
            {
                "status": episode.status,
                "step": step,
                "progress": progress,
                "job_id": job_id,
                "can_cancel": can_cancel,
                "cancelled": cancelled,
                "scene_notes": scene_notes,
            }
        )
    finally:
        db.close()


@router.get("/api/colab/live-status")
def colab_live_status(request: Request):
    from app.main import current_user, db_session

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"error": "login"}, status_code=401)

        now = time.monotonic()
        with _LIVE_CACHE_LOCK:
            cached = _LIVE_STATUS_CACHE.get(user.id)
            if cached and (now - cached[0]) < _LIVE_CACHE_TTL_SEC:
                return JSONResponse(cached[1])

        empty = {
            "online": False,
            "node_name": "colab-video-ads",
            "gpu_info": "",
            "gpu_tier": "",
            "vram_used_mb": 0,
            "vram_total_mb": 0,
            "worker_version": "",
            "status": "MISSING",
        }
        row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        if row is None:
            with _LIVE_CACHE_LOCK:
                _LIVE_STATUS_CACHE[user.id] = (now, empty)
            return JSONResponse(empty)

        secret = decrypt_secret(row.encrypted_key)
        info = {**empty, "status": "OFFLINE", "compute_backend": "auto", "vast_online": False, "vast_gpu": "", "active_backend": "none"}
        if secret:
            from app.services.compute_router import fetch_vast_status, load_compute_prefs

            c_backend = load_compute_prefs(user.id).get("backend", "auto")
            info["compute_backend"] = c_backend
            try:
                r = httpx.get(
                    f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/status",
                    headers={"Authorization": f"Bearer {secret}"},
                    timeout=5,
                )
                if r.status_code == 200:
                    body = r.json() if r.content else {}
                    online = bool(body.get("online"))
                    gpu_info = str(body.get("gpu_info") or "")
                    vram_used = int(body.get("vram_used_mb") or 0)
                    vram_total = int(body.get("vram_total_mb") or 0)
                    gpu_tier = str(body.get("gpu_tier") or "").strip() or (
                        _infer_gpu_tier(gpu_info, vram_total) if online else ""
                    )
                    info.update({
                        "online": online,
                        "node_name": str(body.get("node_name") or "colab-video-ads"),
                        "gpu_info": gpu_info,
                        "gpu_tier": gpu_tier,
                        "vram_used_mb": vram_used,
                        "vram_total_mb": vram_total,
                        "worker_version": str(body.get("worker_version") or ""),
                        "status": str(body.get("status") or ("ONLINE" if online else "OFFLINE")),
                        "active_backend": "colab" if online else "none",
                    })
            except httpx.HTTPError:
                pass
            try:
                vast = fetch_vast_status(secret)
                vast_online = bool(vast.get("vast_online"))
                vast_gpu = str(vast.get("vast_gpu") or "")
                vast_node = str(vast.get("vast_node") or "")
                info["vast_online"] = vast_online
                info["vast_gpu"] = vast_gpu
                info["vast_node"] = vast_node
                if c_backend == "split":
                    both_on = bool(vast_online and info["online"])
                    if both_on:
                        info["online"] = True
                        info["status"] = "ONLINE"
                        info["gpu_tier"] = "Cluster 2x"
                        info["active_backend"] = "split"
                    elif vast_online:
                        info["online"] = True
                        info["status"] = "ONLINE"
                        info["node_name"] = vast_node or "vast-gpu"
                        info["gpu_info"] = vast_gpu
                        info["gpu_tier"] = f"Vast {vast_gpu}" if vast_gpu else "Vast"
                        info["active_backend"] = "vast"
                elif c_backend == "vast":
                    info["online"] = vast_online
                    info["status"] = "ONLINE" if vast_online else "OFFLINE"
                    info["node_name"] = vast_node or "vast-gpu"
                    info["gpu_info"] = vast_gpu
                    info["gpu_tier"] = f"Vast {vast_gpu}" if vast_online and vast_gpu else ("Vast" if vast_online else "")
                    info["active_backend"] = "vast" if vast_online else "none"
                elif c_backend == "auto" and vast_online:
                    info["online"] = True
                    info["status"] = "ONLINE"
                    info["node_name"] = vast_node or "vast-gpu"
                    info["gpu_info"] = vast_gpu
                    info["gpu_tier"] = f"Vast {vast_gpu}" if vast_gpu else "Vast"
                    info["active_backend"] = "vast"
            except Exception:
                pass
        with _LIVE_CACHE_LOCK:
            _LIVE_STATUS_CACHE[user.id] = (now, info)
        return JSONResponse(info)
    finally:
        db.close()


@router.post("/api/colab/free-gpu")
async def colab_free_gpu(request: Request):
    from app.main import check_csrf, current_user, db_session

    db = db_session()
    try:
        csrf_token = (request.headers.get("x-csrf-token") or "").strip()
        if not csrf_token:
            ctype = (request.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                try:
                    body = await request.json()
                    if isinstance(body, dict):
                        csrf_token = str(body.get("csrf") or "").strip()
                except Exception:
                    pass
            elif "form" in ctype or "multipart" in ctype:
                try:
                    form = await request.form()
                    csrf_token = str(form.get("csrf") or "").strip()
                except Exception:
                    pass
        check_csrf(request, csrf_token)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401)
        if not check_rate_limit(f"colab:freegpu:{user.id}", 10, 60):
            return JSONResponse({"ok": False, "error": "ส่งคำขอถี่เกินไป กรุณารอสักครู่"}, status_code=429)

        row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        if row is None:
            return JSONResponse({"ok": False, "error": "ยังไม่ได้ใส่คีย์ AI Gateway"}, status_code=400)
        secret = decrypt_secret(row.encrypted_key)
        if not secret:
            return JSONResponse({"ok": False, "error": "คีย์ AI Gateway ไม่ถูกต้อง"}, status_code=400)

        with _LIVE_CACHE_LOCK:
            _LIVE_STATUS_CACHE.pop(user.id, None)
        try:
            r = httpx.post(
                f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/node/free-gpu",
                headers={"Authorization": f"Bearer {secret}"},
                timeout=25,
            )
            payload = r.json() if r.content else {}
            if r.status_code == 200:
                return JSONResponse(
                    {
                        "ok": bool(payload.get("ok", True)),
                        "vram_used_mb": int(payload.get("vram_used_mb") or 0),
                        "vram_total_mb": int(payload.get("vram_total_mb") or 0),
                        "detail": str(payload.get("detail") or payload.get("message") or "ล้างหน่วยความจำ GPU แล้ว"),
                    }
                )
            return JSONResponse(
                {
                    "ok": False,
                    "vram_used_mb": 0,
                    "vram_total_mb": 0,
                    "error": str(payload.get("detail") or payload.get("message") or f"HTTP {r.status_code}"),
                },
                status_code=503 if r.status_code == 503 else r.status_code,
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"ok": False, "vram_used_mb": 0, "vram_total_mb": 0, "error": f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"},
                status_code=503,
            )
    finally:
        db.close()
