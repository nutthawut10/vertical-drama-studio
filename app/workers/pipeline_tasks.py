from __future__ import annotations

import threading
import traceback
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import ApiKey, Episode, EpisodeScene, RenderJob, SeriesCharacter
from app.security import decrypt_secret
from app.services.character_sheet import draw_reference_sheet
from app.services.ffmpeg_composer import burn_master, export_ratios, mix_voice, render_color_clip
from app.services.llm_scriptwriter import (
    DraftCharacter,
    write_episode_local,
    write_episode_with_gemini,
)
from app.services.remote_video import try_download_remote
from app.services.social_publisher import build_caption, key_name_for, publish
from app.services.tts_engine import synthesize
from app.services.video_providers import VIDEO_PROVIDERS

_stop = threading.Event()
_thread: threading.Thread | None = None


def start_worker() -> None:
    global _thread
    recover_interrupted_jobs()
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="drama-queue", daemon=True)
    _thread.start()


def stop_worker() -> None:
    _stop.set()


def recover_interrupted_jobs() -> None:
    db = SessionLocal()
    try:
        jobs = (
            db.query(RenderJob)
            .filter(RenderJob.current_step == "running", RenderJob.completed_at.is_(None))
            .all()
        )
        for job in jobs:
            job.current_step = "queued"
            job.error_log = "เริ่มใหม่หลังบริการกลับมา"
        db.commit()
    finally:
        db.close()


def _loop() -> None:
    while not _stop.wait(2):
        try:
            _publish_due()
            job_id = _claim_next()
            if job_id:
                execute_job(job_id)
        except Exception:
            traceback.print_exc()


def _claim_next() -> int | None:
    db = SessionLocal()
    try:
        job = (
            db.query(RenderJob)
            .filter(RenderJob.completed_at.is_(None), RenderJob.current_step == "queued")
            .order_by(RenderJob.id.asc())
            .with_for_update(skip_locked=True)
            .first()
        )
        if job is None:
            return None
        job.current_step = "running"
        job.started_at = job.started_at or datetime.utcnow()
        episode = job.episode
        episode.status = "rendering"
        db.commit()
        return job.id
    finally:
        db.close()


def _touch(job_id: int, step: str, progress: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        if job is None:
            return
        job.current_step = step
        job.progress_percent = progress
        db.commit()
    finally:
        db.close()


def execute_job(job_id: int) -> None:
    try:
        _ensure_script(job_id)
        _touch(job_id, "character_ref", 18)
        _ensure_characters(job_id)
        _touch(job_id, "video_scenes", 30)
        _render_scenes(job_id)
        _touch(job_id, "ffmpeg_merge", 86)
        _merge(job_id)
        _finish(job_id)
    except Exception as exc:
        _fail_or_retry(job_id, exc)


def _user_secret(db: Session, user_id: int, provider: str) -> str:
    row = (
        db.query(ApiKey)
        .filter(ApiKey.user_id == user_id, ApiKey.provider == provider, ApiKey.is_valid.is_(True))
        .one_or_none()
    )
    if row is None:
        return ""
    return decrypt_secret(row.encrypted_key)


def _ensure_script(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        episode = job.episode
        series = episode.series
        if episode.scenes and job.target_scene_id is None:
            _touch(job_id, "script", 12)
            return
        if episode.scenes and job.target_scene_id is not None:
            _touch(job_id, "script", 12)
            return
        characters = [
            DraftCharacter(c.name, c.role_type, c.appearance_prompt, c.voice_id) for c in series.characters
        ]
        gemini = _user_secret(db, series.user_id, "gemini")
        draft = None
        if gemini:
            draft = write_episode_with_gemini(
                api_key=gemini,
                idea=series.idea or series.synopsis or series.title,
                genre=series.genre,
                episode_number=episode.episode_number,
                episode_count=series.episode_target or 1,
                characters=characters,
                visual_style=series.visual_style,
            )
        if draft is None:
            draft = write_episode_local(
                idea=series.idea or series.synopsis or series.title,
                genre=series.genre,
                episode_number=episode.episode_number,
                episode_count=series.episode_target or 1,
                characters=characters,
                visual_style=series.visual_style,
            )
        by_name = {c.name: c.id for c in series.characters}
        estimated = Decimal("0")
        for scene in draft.scenes:
            row = EpisodeScene(
                episode_id=episode.id,
                scene_order=scene.scene_order,
                duration_sec=scene.duration_sec,
                camera_movement=scene.camera_movement,
                dialogue_text=scene.dialogue_text,
                speaker_character_id=by_name.get(scene.speaker_name),
                visual_prompt=scene.visual_prompt,
                video_provider=scene.video_provider,
                recommendation_reason=scene.recommendation_reason[:255],
                scene_cost_usd=Decimal(scene.scene_cost_usd),
                status="pending",
            )
            estimated += Decimal(scene.scene_cost_usd)
            db.add(row)
        episode.title = draft.title
        episode.cliffhanger_hook = draft.cliffhanger_hook
        episode.estimated_cost_usd = estimated
        db.commit()
        _touch(job_id, "script", 12)
    finally:
        db.close()


def _ensure_characters(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        series = job.episode.series
        folder = settings.storage_path / f"series_{series.id}" / "characters"
        for character in series.characters:
            if character.reference_image_path and Path(character.reference_image_path).exists():
                continue
            path = folder / f"{character.id}.png"
            role = {"protagonist": "ตัวละครหลัก", "antagonist": "ตัวร้าย", "supporting": "ตัวละครสมทบ"}.get(
                character.role_type, character.role_type
            )
            draw_reference_sheet(character.name, role, character.appearance_prompt, path)
            character.reference_image_path = str(path)
        db.commit()
    finally:
        db.close()


def _render_scenes(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        episode = job.episode
        series = episode.series
        scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
        if not scenes:
            raise RuntimeError("ตอนนี้ยังไม่มีฉากให้เรนเดอร์")
        secrets = {
            name: _user_secret(db, series.user_id, name)
            for name in ("gemini", "kling", "runway", "elevenlabs")
        }
        voices = {c.id: c.voice_id for c in series.characters}
        folder = settings.storage_path / f"series_{series.id}" / "episodes" / str(episode.id)
        total = len(scenes)
        actual = Decimal("0")
        for index, scene in enumerate(scenes, start=1):
            if job.target_scene_id and scene.id != job.target_scene_id and scene.clip_path and Path(scene.clip_path).exists():
                actual += scene.scene_cost_usd or 0
                continue
            scene.status = "generating"
            db.commit()
            raw = folder / f"scene_{scene.scene_order:02d}_raw.mp4"
            voiced = folder / f"scene_{scene.scene_order:02d}.mp4"
            audio = folder / f"scene_{scene.scene_order:02d}.mp3"
            spec = VIDEO_PROVIDERS.get(scene.video_provider)
            key = secrets.get(spec.key_provider if spec else "", "")
            ok, note = try_download_remote(
                provider=scene.video_provider,
                api_key=key,
                prompt=scene.visual_prompt,
                duration_sec=scene.duration_sec,
                destination=raw,
            )
            if not ok:
                render_color_clip(raw, scene.duration_sec, scene.scene_order)
                scene.scene_cost_usd = Decimal("0")
            else:
                actual += scene.scene_cost_usd or 0
            voice_id = voices.get(scene.speaker_character_id) or "th-TH-PremwadeeNeural"
            spoken = synthesize(scene.dialogue_text or "", voice_id, audio)
            mix_voice(raw, audio if spoken == "edge-tts" else None, voiced)
            scene.clip_path = str(voiced)
            scene.audio_path = str(audio) if spoken == "edge-tts" else None
            scene.render_note = note[:255]
            scene.status = "completed"
            progress = 30 + int(50 * index / total)
            job.current_step = "tts_audio" if index == total else "video_scenes"
            job.progress_percent = progress
            db.commit()
        episode.actual_cost_usd = actual
        db.commit()
    finally:
        db.close()


def _merge(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        episode = job.episode
        scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
        clips = [Path(s.clip_path) for s in scenes if s.clip_path]
        if len(clips) != len(scenes):
            raise RuntimeError("คลิปบางฉากยังไม่พร้อม")
        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        master = folder / "final_9x16.mp4"
        out_4_5 = folder / "final_4x5.mp4"
        out_16_9 = folder / "final_16x9.mp4"
        burn_master(
            clips,
            [s.dialogue_text or "" for s in scenes],
            [s.duration_sec for s in scenes],
            master,
            (720, 1280),
        )
        export_ratios(master, out_4_5, out_16_9)
        episode.final_video_9_16 = str(master)
        episode.final_video_4_5 = str(out_4_5)
        episode.final_video_16_9 = str(out_16_9)
        db.commit()
    finally:
        db.close()


def _finish(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        job.current_step = "ready"
        job.progress_percent = 100
        job.completed_at = datetime.utcnow()
        job.error_log = None
        job.episode.status = "ready"
        db.commit()
    finally:
        db.close()


def _fail_or_retry(job_id: int, exc: Exception) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        if job is None:
            return
        job.retry_count += 1
        job.error_log = "".join(traceback.format_exception_only(type(exc), exc))[:2000]
        if job.retry_count < 3:
            job.current_step = "queued"
            job.progress_percent = 0
            job.episode.status = "queued"
        else:
            job.current_step = "failed"
            job.completed_at = datetime.utcnow()
            job.episode.status = "failed"
        db.commit()
    finally:
        db.close()


def _publish_due() -> None:
    db = SessionLocal()
    try:
        from app.models import PublishSchedule

        due = (
            db.query(PublishSchedule)
            .filter(PublishSchedule.publish_status == "scheduled", PublishSchedule.scheduled_at <= datetime.utcnow())
            .limit(5)
            .all()
        )
        for item in due:
            episode = item.episode
            series = episode.series
            token = _user_secret(db, series.user_id, key_name_for(item.platform))
            video = episode.final_video_9_16 or ""
            if not item.caption:
                item.caption, item.pinned_comment = build_caption(
                    episode.title, episode.cliffhanger_hook or "", item.platform
                )
            if episode.status not in {"ready", "published"}:
                continue
            item.publish_status = "publishing"
            db.commit()
            ok, detail = publish(item.platform, token, item.caption or "", video)
            if ok:
                item.publish_status = "published"
                item.platform_post_url = detail or None
                episode.status = "published"
            else:
                item.publish_status = "failed"
                item.platform_post_url = None
                item.pinned_comment = (item.pinned_comment or "")[:400]
                # เก็บเหตุผลไว้ใน caption ไม่ทับแคปชันที่เขียนไว้แล้ว
                if detail and detail not in (item.caption or ""):
                    item.platform_post_url = None
                episode.cliffhanger_hook = episode.cliffhanger_hook
            db.commit()
            if not ok:
                # เขียน log ลงคิวเรนเดอร์ล่าสุดไม่ได้ เพราะคนละตาราง — เก็บใน pinned ถ้ายังว่าง
                if not item.pinned_comment:
                    item.pinned_comment = detail
                    db.commit()
                else:
                    item.caption = f"{item.caption}\n\nสถานะ: {detail}"
                    db.commit()
    finally:
        db.close()
