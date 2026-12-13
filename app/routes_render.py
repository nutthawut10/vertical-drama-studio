from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.models import RenderJob
from app.workers.pipeline_tasks import cancel_episode_jobs

router = APIRouter()


def _safe_back(back: str, fallback: str) -> str:
    back = (back or "").strip()
    if back.startswith("/") and not back.startswith("//"):
        return back
    return fallback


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
