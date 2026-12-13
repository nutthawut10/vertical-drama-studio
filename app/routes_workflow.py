from __future__ import annotations

import json
import threading

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import joinedload

from app.database import SessionLocal
from app.models import ApiKey, Episode, EpisodeScene, SeriesProject
from app.security import check_csrf, decrypt_secret, flash
from app.services.scene_workflow import (
    format_qa_notes,
    gateway_chat_fn,
    generate_storyboard,
)

router = APIRouter()

_SB_LOCK = threading.Lock()
_SB_RUNNING: set[int] = set()


def _build_storyboard_for_episode(db, episode: Episode, api_key: str) -> tuple[int, int]:
    """Generate and persist validated shot_plan + continuity qa_notes for an episode.

    Returns (llm_count, fallback_count).
    """
    series = episode.series
    scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
    if not scenes:
        return 0, 0
    char_by_id = {c.id: c for c in series.characters}
    chars_payload = [
        {
            "name": c.name,
            "role_type": c.role_type,
            "appearance_prompt": c.appearance_prompt,
        }
        for c in sorted(series.characters, key=lambda c: c.id)
    ]
    scenes_payload = [
        {
            "id": s.id,
            "scene_order": s.scene_order,
            "duration_sec": s.duration_sec,
            "dialogue_text": s.dialogue_text or "",
            "speaker_name": char_by_id[s.speaker_character_id].name
            if s.speaker_character_id in char_by_id
            else "",
            "visual_prompt": s.visual_prompt or "",
            "camera_movement": s.camera_movement or "static",
        }
        for s in scenes
    ]
    prev_recap = ""
    if episode.episode_number > 1:
        prev_ep = (
            db.query(Episode)
            .filter(
                Episode.series_id == series.id,
                Episode.episode_number == episode.episode_number - 1,
            )
            .first()
        )
        if prev_ep is not None:
            prev_recap = f"{prev_ep.title}: {prev_ep.cliffhanger_hook or ''}".strip(": ")

    chat = gateway_chat_fn(api_key) if api_key.strip() else None
    results = generate_storyboard(
        scenes_payload,
        chars_payload,
        chat=chat,
        previous_recap=prev_recap,
        visual_style=series.visual_style or "",
    )
    llm_count = 0
    fallback_count = 0
    for s in scenes:
        entry = results.get(s.id)
        if not entry:
            continue
        s.shot_plan = json.dumps(entry["plan"], ensure_ascii=False)
        note = format_qa_notes(entry["source"], entry["warnings"])
        if note:
            s.qa_notes = note
        elif s.approval_status != "rejected":
            s.qa_notes = None
        if entry["source"] == "llm":
            llm_count += 1
        else:
            fallback_count += 1
    db.commit()
    return llm_count, fallback_count


def _storyboard_background(episode_id: int) -> None:
    db = SessionLocal()
    try:
        episode = (
            db.query(Episode)
            .options(
                joinedload(Episode.scenes),
                joinedload(Episode.series).joinedload(SeriesProject.characters),
            )
            .filter(Episode.id == episode_id)
            .one_or_none()
        )
        if episode is None:
            return
        gw_row = (
            db.query(ApiKey)
            .filter(
                ApiKey.user_id == episode.series.user_id,
                ApiKey.provider == "ai_gateway",
            )
            .one_or_none()
        )
        api_key = decrypt_secret(gw_row.encrypted_key) if gw_row else ""
        _build_storyboard_for_episode(db, episode, api_key)
    except Exception:
        db.rollback()
    finally:
        db.close()
        with _SB_LOCK:
            _SB_RUNNING.discard(episode_id)


@router.post("/studio/episodes/{episode_id}/storyboard")
def build_storyboard(request: Request, episode_id: int, csrf: str = Form("")):
    from app.main import _own_episode, current_user, db_session, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        if not episode.scenes:
            flash(request, "ยังไม่มีฉากในตอนนี้ กรุณาสร้างบทหรือเพิ่มฉากก่อน", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)

        gw_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == episode.series.user_id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        if not gw_row:
            _build_storyboard_for_episode(db, episode, "")
            flash(
                request,
                "สร้าง Storyboard แบบแผนสำรองแล้ว (ยังไม่ได้ใส่คีย์ AI Gateway ในหน้าตั้งค่า)",
                "info",
            )
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)

        with _SB_LOCK:
            if episode.id in _SB_RUNNING:
                flash(request, "กำลังสร้าง Storyboard ของตอนนี้อยู่แล้ว กรุณารอสักครู่แล้วรีเฟรช", "info")
                return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
            _SB_RUNNING.add(episode.id)

        threading.Thread(target=_storyboard_background, args=(episode.id,), daemon=True).start()
        flash(
            request,
            "เริ่มสร้าง Storyboard ด้วย AI เบื้องหลังแล้ว รีเฟรชหน้านี้ในอีกสักครู่เพื่อตรวจผล",
            "ok",
        )
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/approve")
def approve_scene(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
    from app.main import _own_episode, current_user, db_session, go_login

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
        scene.approval_status = "approved"
        db.commit()
        flash(request, f"อนุมัติฉาก {scene.scene_order} แล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/reject")
def reject_scene(
    request: Request,
    episode_id: int,
    scene_id: int,
    note: str = Form(""),
    csrf: str = Form(""),
):
    from app.main import _own_episode, current_user, db_session, go_login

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
        scene.approval_status = "rejected"
        clean_note = note.strip()[:500]
        if clean_note:
            scene.qa_notes = clean_note
        db.commit()
        flash(request, f"ตีกลับฉาก {scene.scene_order} แล้ว", "warn")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/approve-all")
def approve_all_scenes(request: Request, episode_id: int, csrf: str = Form("")):
    from app.main import _own_episode, current_user, db_session, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        scenes = list(episode.scenes)
        if not scenes:
            flash(request, "ยังไม่มีฉากให้อนุมัติ", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
        for scene in scenes:
            scene.approval_status = "approved"
        db.commit()
        flash(request, f"อนุมัติครบทุกฉากแล้ว ({len(scenes)} ฉาก) พร้อมส่งเรนเดอร์", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()
