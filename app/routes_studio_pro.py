from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse

from app.config import settings
from app.models import ApiKey, EpisodeScene, SeriesCharacter
from app.security import check_rate_limit, decrypt_secret, enforce_rate_limit
from app.services.bgm_engine import BGM_MOODS, save_episode_audio_settings
from app.services.clip_versions import restore_clip_version
from app.services.ffmpeg_composer import probe_duration
from app.services.hook_scorer import compute_and_save_hook_score
from app.services.tts_engine import synthesize, voice_sample_path_for, voice_sample_ref_text
from app.services.video_providers import estimate_scene_cost

router = APIRouter()


@router.post("/studio/episodes/{episode_id}/audio-settings")
def update_audio_settings(
    request: Request,
    episode_id: int,
    bgm_mood: str = Form("none"),
    bgm_volume: float = Form(0.16),
    auto_duck: str = Form(""),
    chain_frames: str = Form(""),
    csrf: str = Form(""),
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
        saved = save_episode_audio_settings(
            episode.series_id,
            episode.id,
            bgm_mood=bgm_mood,
            bgm_volume=bgm_volume,
            auto_duck=bool(auto_duck),
            chain_frames=bool(chain_frames),
        )
        mood_label = BGM_MOODS.get(saved["bgm_mood"], {}).get("label", saved["bgm_mood"])
        flash(request, f"บันทึกการตั้งค่าเสียง/ความต่อเนื่องแล้ว ({mood_label})", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#audio-panel", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/preview-voice")
def preview_scene_voice(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
    from app.main import _own_episode, _rel, check_csrf, current_user, db_session

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        if not check_rate_limit(f"ai:gen:{user.id}", 30, 60):
            return JSONResponse({"ok": False, "error": "ส่งคำขอถี่เกินไป กรุณารอสักครู่แล้วลองใหม่"}, status_code=429)
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        text = (scene.dialogue_text or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "ฉากนี้ยังไม่มีบทพูด"}, status_code=400)

        # Resolve speaker voice
        voice_id = "th-TH-PremwadeeNeural"
        chars = {c.id: c for c in episode.series.characters}
        char = chars.get(scene.speaker_character_id) if scene.speaker_character_id else None
        if char is None and ":" in text:
            prefix = text.split(":", 1)[0].strip()
            char = next((c for c in episode.series.characters if (c.name or "").strip() == prefix), None)
        if char and char.voice_id:
            voice_id = char.voice_id

        def _key(provider: str) -> str:
            row = (
                db.query(ApiKey)
                .filter(ApiKey.user_id == episode.series.user_id, ApiKey.provider == provider)
                .one_or_none()
            )
            return decrypt_secret(row.encrypted_key) if row else ""

        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        folder.mkdir(parents=True, exist_ok=True)
        audio = folder / f"scene_{scene.scene_order:02d}.mp3"
        sample_p = voice_sample_path_for(episode.series_id, char.id) if char else None
        sample_txt = voice_sample_ref_text(episode.series_id, char.id) if char else ""
        provider = synthesize(
            text,
            voice_id,
            audio,
            _key("elevenlabs"),
            ai_gateway_key=_key("ai_gateway"),
            ai_gateway_url=settings.ai_gateway_url,
            google_key=_key("gemini"),
            voice_sample_path=sample_p if (sample_p and sample_p.is_file()) else None,
            voice_ref_text=sample_txt,
        )
        if provider == "silent" or not audio.is_file():
            return JSONResponse({"ok": False, "error": "สร้างเสียงไม่สำเร็จ"}, status_code=500)
        scene.audio_path = str(audio)
        db.commit()
        dur = round(probe_duration(audio), 2)
        rel = _rel(str(audio))
        return JSONResponse({
            "ok": True,
            "audio_url": f"/media/{rel}?v={int(time.time())}",
            "provider": provider,
            "duration_s": dur,
        })
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/restore-version")
def restore_scene_version(
    request: Request,
    episode_id: int,
    scene_id: int,
    version_name: str = Form(""),
    csrf: str = Form(""),
):
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login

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
        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        target = Path(scene.clip_path) if scene.clip_path else (folder / f"scene_{scene.scene_order:02d}.mp4")
        if restore_clip_version(episode.series_id, episode.id, scene.id, version_name, target):
            scene.clip_path = str(target)
            scene.status = "completed"
            scene.render_note = f"กู้คืนเวอร์ชัน {Path(version_name).name}"[:255]
            db.commit()
            flash(request, f"กู้คืนคลิปฉาก {scene.scene_order} จากเวอร์ชัน {Path(version_name).name} เรียบร้อยแล้ว", "ok")
        else:
            flash(request, "ไม่พบเวอร์ชันที่ต้องการกู้คืน", "warn")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/reorder")
async def reorder_scenes(request: Request, episode_id: int):
    from app.main import _own_episode, check_csrf, current_user, db_session

    db = db_session()
    try:
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            body = await request.json()
            csrf = str(body.get("csrf") or "")
            raw_order = body.get("order") or []
        else:
            form = await request.form()
            csrf = str(form.get("csrf") or "")
            val = str(form.get("order") or "")
            raw_order = [x.strip() for x in val.split(",") if x.strip()]
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        wanted = [int(x) for x in raw_order if str(x).isdigit()]
        by_id = {s.id: s for s in episode.scenes}
        if not wanted or set(wanted) != set(by_id.keys()):
            return JSONResponse({"ok": False, "error": "รายการลำดับฉากไม่ครบถ้วน"}, status_code=400)
        for idx, sid in enumerate(wanted, start=1):
            by_id[sid].scene_order = idx
        db.commit()
        return JSONResponse({"ok": True, "order": wanted})
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/split")
def split_scene(request: Request, episode_id: int, scene_id: int, csrf: str = Form("")):
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login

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
        ordered = sorted(episode.scenes, key=lambda s: s.scene_order)
        idx = next((i for i, s in enumerate(ordered) if s.id == scene.id), None)
        if idx is None:
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)

        # Split dialogue cleanly near midpoint
        dlg = (scene.dialogue_text or "").strip()
        prefix = ""
        body_text = dlg
        if ":" in dlg:
            p, b = dlg.split(":", 1)
            prefix, body_text = p.strip() + ": ", b.strip()
        if len(body_text) > 12:
            mid = len(body_text) // 2
            split_pos = max(body_text.rfind(" ", 0, mid + 10), body_text.rfind("...", 0, mid + 10))
            if split_pos < 4:
                split_pos = mid
            part_a = prefix + body_text[:split_pos].strip()
            part_b = prefix + body_text[split_pos:].strip()
        else:
            part_a, part_b = dlg, dlg

        half = max(2, int(round((scene.duration_sec or 4) / 2)))
        scene.dialogue_text = part_a
        scene.duration_sec = half
        scene.status = "pending"
        scene.approval_status = "draft"
        scene.scene_cost_usd = estimate_scene_cost(scene.video_provider, half)

        # Shift subsequent scenes forward
        for s in ordered[idx + 1:]:
            s.scene_order += 1

        new_scene = EpisodeScene(
            episode_id=episode.id,
            scene_order=scene.scene_order + 1,
            speaker_character_id=scene.speaker_character_id,
            dialogue_text=part_b,
            visual_prompt=scene.visual_prompt,
            video_provider=scene.video_provider,
            camera_movement=scene.camera_movement,
            duration_sec=half,
            status="pending",
            approval_status="draft",
            scene_cost_usd=estimate_scene_cost(scene.video_provider, half),
            recommendation_reason=scene.recommendation_reason,
        )
        db.add(new_scene)
        db.flush()
        episode.estimated_cost_usd = sum((s.scene_cost_usd or 0 for s in episode.scenes), Decimal("0"))
        db.commit()
        flash(request, f"แยกฉาก {scene.scene_order} ออกเป็น 2 ฉากเรียบร้อยแล้ว (สถานะร่าง รออนุมัติ)", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{new_scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/hook-score")
def score_episode_hook(request: Request, episode_id: int, csrf: str = Form("")):
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        enforce_rate_limit(request, f"ai:gen:{user.id}", 30, 60)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        gw_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == episode.series.user_id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        gw_key = decrypt_secret(gw_row.encrypted_key) if gw_row else ""
        ordered = sorted(episode.scenes, key=lambda s: s.scene_order)
        res = compute_and_save_hook_score(
            series_id=episode.series_id,
            episode_id=episode.id,
            title=episode.title,
            cliffhanger_hook=episode.cliffhanger_hook or "",
            scenes=[
                {"dialogue": s.dialogue_text or "", "visual": s.visual_prompt or "", "duration": s.duration_sec}
                for s in ordered
            ],
            ai_gateway_key=gw_key,
            origin=settings.ai_gateway_url,
        )
        flash(
            request,
            f"วิเคราะห์แล้ว: Hook {res['hook_score']}/100 · Cliffhanger {res['cliffhanger_score']}/100 ({res['source']})",
            "ok",
        )
        return RedirectResponse(f"/studio/episodes/{episode.id}#hook-card", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/{character_id}/upload-voice")
async def upload_character_voice(
    request: Request,
    series_id: int,
    character_id: int,
    voice_sample: UploadFile = File(...),
    ref_text: str = Form(""),
    csrf: str = Form(""),
):
    """อัปโหลดไฟล์เสียงตัวอย่าง 5-10 วินาทีของตัวละคร (แปลงเป็น WAV 24kHz mono) เพื่อโคลนเสียงด้วย F5-TTS-Thai บน Colab."""
    import shutil
    import subprocess
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login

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
        raw = await voice_sample.read()
        if not raw or len(raw) > 15 * 1024 * 1024:
            flash(request, "ไฟล์เสียงต้องมีขนาดไม่เกิน 15 MB", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        dest = voice_sample_path_for(series.id, character.id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_in = dest.with_suffix(".upload.bin")
        tmp_wav = dest.with_suffix(".conv.wav")
        tmp_in.write_bytes(raw)
        try:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ffmpeg not installed")
            subprocess.run(
                [ffmpeg, "-y", "-i", str(tmp_in), "-t", "15", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(tmp_wav)],
                check=True,
                capture_output=True,
                timeout=30,
            )
            if not tmp_wav.is_file() or tmp_wav.stat().st_size < 1000:
                raise RuntimeError("converted wav too small")
            shutil.move(str(tmp_wav), str(dest))
            if ref_text.strip():
                dest.with_suffix(".txt").write_text(ref_text.strip()[:400], encoding="utf-8")
            character.voice_id = "gateway-clone"
            db.commit()
            flash(request, f"อัปโหลดเสียงตัวอย่างของ «{character.name}» เรียบร้อยแล้ว — ตั้งเสียงเป็น Colab F5-TTS-Thai โคลนเสียงอัตโนมัติ", "ok")
        except Exception as exc:
            flash(request, f"ไฟล์เสียงไม่ถูกต้อง ({exc.__class__.__name__})", "danger")
        finally:
            tmp_in.unlink(missing_ok=True)
            tmp_wav.unlink(missing_ok=True)
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/auto-voices")
def auto_assign_character_voices(
    request: Request,
    series_id: int,
    csrf: str = Form(""),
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
        try:
            from app.services import tts_engine

            assign_fn = getattr(tts_engine, "assign_distinct_voices", None)
        except Exception:
            assign_fn = None
        if not callable(assign_fn):
            flash(request, "ระบบแยกเสียงอัตโนมัติยังไม่พร้อมใช้งาน", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        updated = int(assign_fn(list(series.characters)) or 0)
        db.commit()
        if updated > 0:
            flash(request, f"แยกเสียงให้ตัวละคร {updated} คนเรียบร้อยแล้ว — แต่ละคนมีโทนเสียงเฉพาะตัว", "ok")
        else:
            flash(request, "ตัวละครทุกตัวมีเสียงที่แตกต่างกันอยู่แล้ว", "info")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()
