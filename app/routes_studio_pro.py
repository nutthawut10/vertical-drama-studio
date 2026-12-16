from __future__ import annotations

import base64
import inspect
import json
import shutil
import subprocess
import time
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from app.config import settings
from app.models import ApiKey, Episode, EpisodeScene, RenderJob, SeriesCharacter, SeriesProject
from app.security import check_rate_limit, decrypt_secret, enforce_rate_limit
from app.services.bgm_engine import BGM_MOODS, load_episode_audio_settings, save_episode_audio_settings
from app.services.clip_versions import restore_clip_version
from app.services.ffmpeg_composer import probe_duration
from app.services.hook_scorer import compute_and_save_hook_score
from app.services.location_bible import add_location, delete_location, match_location_prompt
from app.services.ops_notify import (
    cleanup_temp_files,
    load_notify_settings,
    save_notify_settings,
    send_notification,
)
from app.services.teaser_export import build_episode_teaser
from app.services.tts_engine import synthesize, voice_sample_path_for, voice_sample_ref_text
from app.services.video_providers import estimate_scene_cost

router = APIRouter()


def _save_audio_safe(series_id: int, episode_id: int, **kwargs) -> dict:
    sig = inspect.signature(save_episode_audio_settings)
    accepted = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return save_episode_audio_settings(series_id, episode_id, **accepted)


@router.post("/studio/episodes/{episode_id}/audio-settings")
def update_audio_settings(
    request: Request,
    episode_id: int,
    bgm_mood: str = Form("none"),
    bgm_volume: float = Form(0.16),
    auto_duck: str = Form(""),
    chain_frames: str = Form(""),
    sfx_enabled: str = Form(""),
    sfx_volume: float = Form(0.22),
    ambience_enabled: str = Form(""),
    ambience_volume: float = Form(0.14),
    default_ambience: str = Form("auto"),
    lip_sync: str = Form(""),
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
        saved = _save_audio_safe(
            episode.series_id,
            episode.id,
            bgm_mood=bgm_mood,
            bgm_volume=bgm_volume,
            auto_duck=bool(auto_duck),
            chain_frames=bool(chain_frames),
            sfx_enabled=bool(sfx_enabled),
            sfx_volume=sfx_volume,
            ambience_enabled=bool(ambience_enabled),
            ambience_volume=ambience_volume,
            default_ambience=default_ambience,
            lip_sync=bool(lip_sync),
        )
        mood_label = BGM_MOODS.get(saved["bgm_mood"], {}).get("label", saved["bgm_mood"])
        flash(request, f"บันทึกการตั้งค่าเสียงบรรยากาศ/SFX/BGM แล้ว ({mood_label})", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#audio-panel", status_code=303)
    finally:
        db.close()


@router.get("/studio/audio-preview/{kind}/{key}")
def preview_sound_asset(request: Request, kind: str, key: str):
    """Stream cached/procedural MP3 preview for any SFX, Ambience bed, or BGM mood."""
    from app.main import current_user, db_session
    from app.services.bgm_engine import ensure_bgm_track
    from app.services.sfx_engine import ensure_ambience_track, ensure_sfx_track

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    finally:
        db.close()

    k_type = str(kind or "").strip().lower()
    k_name = str(key or "").strip().lower()
    track: Path | None = None
    try:
        if k_type == "sfx":
            track = ensure_sfx_track(k_name)
        elif k_type == "ambience":
            track = ensure_ambience_track(k_name)
        elif k_type == "bgm":
            track = ensure_bgm_track(k_name, duration_sec=16.0)
    except Exception:
        track = None
    if track is None or not track.is_file():
        return JSONResponse({"ok": False, "error": "track_not_found"}, status_code=404)
    return FileResponse(str(track), media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=3600"})


def _extract_clean_video_source(folder: Path, scene: EpisodeScene) -> Path | None:
    """Return `scene_XX_raw.mp4` if available, else strip audio from `scene.clip_path` into `scene_XX_raw.mp4` so remixes never stack."""
    from app.services.ffmpeg_composer import _run, ffmpeg_path

    raw_p = folder / f"scene_{scene.scene_order:02d}_raw.mp4"
    if raw_p.is_file() and raw_p.stat().st_size > 2000:
        return raw_p
    clip_p = Path(scene.clip_path) if scene.clip_path else (folder / f"scene_{scene.scene_order:02d}.mp4")
    if not clip_p.is_file() or clip_p.stat().st_size < 2000:
        return None
    try:
        _run([ffmpeg_path(), "-y", "-i", str(clip_p), "-an", "-c:v", "copy", "-movflags", "+faststart", str(raw_p)])
        if raw_p.is_file() and raw_p.stat().st_size > 1000:
            return raw_p
    except Exception:
        pass
    return clip_p


def _scene_location_context(series_id: int, episode_id: int, scenes: list[EpisodeScene], characters: list[SeriesCharacter]) -> dict[int, str]:
    from app.services.location_bible import list_locations
    from app.services.workflow_graph import load_workflow_graph

    locs = list_locations(series_id)
    locs_by_id = {str(l.get("id")): l for l in locs}
    wf = load_workflow_graph(series_id, episode_id, scenes, characters, locs)
    out: dict[int, str] = {}
    for n in wf.get("nodes", []):
        sid = int(n.get("scene_id") or 0)
        lobj = locs_by_id.get(str(n.get("location_id") or "")) or {}
        out[sid] = f"{lobj.get('name') or ''} {lobj.get('prompt') or ''}".strip()
    return out


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/sound-design")
def update_scene_sound_design_route(
    request: Request,
    episode_id: int,
    scene_id: int,
    ambience: str = Form("auto"),
    sfx1: str = Form("auto"),
    sfx2: str = Form("none"),
    amb_vol: float = Form(0.14),
    sfx_vol: float = Form(0.22),
    csrf: str = Form(""),
):
    """Save per-scene Ambience + SFX cues and instantly remix into rendered scene clip (< 1s, no GPU needed)."""
    from app.main import _own_episode, _rel, check_csrf, current_user, db_session, flash, go_login
    from app.services.clip_versions import archive_clip_version
    from app.services.sfx_engine import mix_scene_soundscape, resolve_scene_soundscape, save_scene_sound_design

    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse("/studio", status_code=303)

        ov = save_scene_sound_design(
            episode.series_id,
            episode.id,
            scene.id,
            ambience=ambience,
            sfx1=sfx1,
            sfx2=sfx2,
            sfx_vol=sfx_vol,
            amb_vol=amb_vol,
        )
        audio_cfg = load_episode_audio_settings(episode.series_id, episode.id)
        loc_map = _scene_location_context(episode.series_id, episode.id, list(episode.scenes), list(episode.series.characters))
        sp_data = scene.shot_plan_data or {}
        sp_txt = " ".join(str(sh.get("action") or "") for sh in (sp_data.get("shots") or []) if isinstance(sh, dict))
        scape = resolve_scene_soundscape(
            dialogue=scene.dialogue_text or "",
            visual_prompt=scene.visual_prompt or "",
            location_context=loc_map.get(scene.id, ""),
            shot_plan_text=sp_txt,
            episode_audio_cfg=audio_cfg,
            scene_override=ov,
        )

        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        pic_src = _extract_clean_video_source(folder, scene)
        vo_p = Path(scene.audio_path) if (scene.audio_path and Path(scene.audio_path).is_file()) else (folder / f"scene_{scene.scene_order:02d}.mp3")
        dest_clip = Path(scene.clip_path) if scene.clip_path else (folder / f"scene_{scene.scene_order:02d}.mp4")
        remixed = False
        clip_url = ""
        mix_tag = ""
        if pic_src is not None and pic_src.is_file():
            if dest_clip.is_file():
                archive_clip_version(episode.series_id, episode.id, scene.id, dest_clip)
            ok_mix, mix_tag = mix_scene_soundscape(
                video_source=pic_src,
                voice_path=vo_p if vo_p.is_file() else None,
                destination=dest_clip,
                ambience_key=scape["ambience"],
                sfx_cues=scape["sfx_cues"],
                ambience_volume=scape["amb_vol"],
                sfx_volume=scape["sfx_vol"],
            )
            if ok_mix:
                remixed = True
                scene.clip_path = str(dest_clip)
                base_note = (scene.render_note or "").split(" · amb:")[0].split(" · sfx:")[0].strip()
                scene.render_note = f"{base_note} · {mix_tag}".strip(" ·")[:255]
                db.commit()
                rel_c = _rel(str(dest_clip))
                clip_url = f"/media/{rel_c}?v={int(time.time())}" if rel_c else ""

        if wants_json:
            return JSONResponse({
                "ok": True,
                "remixed": remixed,
                "clip_url": clip_url,
                "soundscape": scape,
                "note": mix_tag or "บันทึกการออกแบบเสียงแล้ว",
            })
        msg = (
            f"ฉาก {scene.scene_order}: ผสมเสียงบรรยากาศ/SFX ลงคลิปเรียบร้อยแล้ว ({mix_tag or 'พร้อมใช้'})"
            if remixed
            else f"ฉาก {scene.scene_order}: บันทึกเสียงบรรยากาศ/SFX แล้ว (จะผสมอัตโนมัติเมื่อเรนเดอร์คลิป)"
        )
        flash(request, msg, "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/apply-soundscape")
def apply_episode_soundscape_route(request: Request, episode_id: int, csrf: str = Form("")):
    """Apply Ambience + SFX across ALL rendered scenes in an episode and reassemble master MP4 in seconds."""
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login
    from app.services.bgm_engine import mix_bgm_ducking
    from app.services.clip_versions import archive_clip_version
    from app.services.ffmpeg_composer import burn_master, export_ratios
    from app.services.sfx_engine import load_episode_sound_design, mix_scene_soundscape, resolve_scene_soundscape
    from app.services.subtitle_style import load_episode_subtitle_style

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)

        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        audio_cfg = load_episode_audio_settings(episode.series_id, episode.id)
        overrides = load_episode_sound_design(episode.series_id, episode.id)
        ordered = sorted(episode.scenes, key=lambda s: s.scene_order)
        loc_map = _scene_location_context(episode.series_id, episode.id, ordered, list(episode.series.characters))

        updated = 0
        for sc in ordered:
            pic_src = _extract_clean_video_source(folder, sc)
            if pic_src is None or not pic_src.is_file():
                continue
            vo_p = Path(sc.audio_path) if (sc.audio_path and Path(sc.audio_path).is_file()) else (folder / f"scene_{sc.scene_order:02d}.mp3")
            dest_clip = Path(sc.clip_path) if sc.clip_path else (folder / f"scene_{sc.scene_order:02d}.mp4")
            sp_data = sc.shot_plan_data or {}
            sp_txt = " ".join(str(sh.get("action") or "") for sh in (sp_data.get("shots") or []) if isinstance(sh, dict))
            scape = resolve_scene_soundscape(
                dialogue=sc.dialogue_text or "",
                visual_prompt=sc.visual_prompt or "",
                location_context=loc_map.get(sc.id, ""),
                shot_plan_text=sp_txt,
                episode_audio_cfg=audio_cfg,
                scene_override=overrides.get(sc.id),
            )
            if dest_clip.is_file():
                archive_clip_version(episode.series_id, episode.id, sc.id, dest_clip)
            ok_mix, mix_tag = mix_scene_soundscape(
                video_source=pic_src,
                voice_path=vo_p if vo_p.is_file() else None,
                destination=dest_clip,
                ambience_key=scape["ambience"],
                sfx_cues=scape["sfx_cues"],
                ambience_volume=scape["amb_vol"],
                sfx_volume=scape["sfx_vol"],
            )
            if ok_mix:
                sc.clip_path = str(dest_clip)
                base_note = (sc.render_note or "").split(" · amb:")[0].split(" · sfx:")[0].strip()
                sc.render_note = f"{base_note} · {mix_tag}".strip(" ·")[:255]
                updated += 1

        ready_scenes = [s for s in ordered if s.clip_path and Path(s.clip_path).is_file()]
        rebuilt_master = False
        master_err = ""
        if updated and episode.final_video_9_16 and len(ready_scenes) == len(ordered):
            master = folder / "final_9x16.mp4"
            out_4_5 = folder / "final_4x5.mp4"
            out_16_9 = folder / "final_16x9.mp4"
            sub_style = load_episode_subtitle_style(episode.series_id, episode.id)
            burn_subs = bool(sub_style.get("enabled", True))
            wm_path = settings.storage_path / f"series_{episode.series_id}" / "channel_logo.png"
            try:
                burn_master(
                    [Path(s.clip_path) for s in ready_scenes],
                    [s.dialogue_text or "" for s in ready_scenes] if burn_subs else [],
                    [max(1, int(round(probe_duration(Path(s.clip_path)) or (s.duration_sec or 4)))) for s in ready_scenes],
                    master,
                    (1080, 1920),
                    subtitle_style=sub_style,
                    watermark_path=wm_path if wm_path.is_file() else None,
                )
                if audio_cfg.get("bgm_mood", "none") != "none":
                    mix_bgm_ducking(
                        master, master,
                        str(audio_cfg["bgm_mood"]),
                        float(audio_cfg.get("bgm_volume", 0.16)),
                        bool(audio_cfg.get("auto_duck", True)),
                        custom_bgm_path=folder / "custom_bgm.mp3",
                    )
                export_ratios(master, out_4_5, out_16_9)
                rebuilt_master = True
            except Exception as exc:
                master_err = f"{exc.__class__.__name__}: {str(exc)[:100]}"

        db.commit()
        if updated == 0:
            flash(request, "ยังไม่มีคลิปฉากที่เรนเดอร์ไว้ (การตั้งค่าเสียงจะมีผลอัตโนมัติทันทีที่เรนเดอร์)", "warn")
        elif master_err:
            flash(request, f"ผสมเสียงครบ {updated} ฉากแล้ว แต่อัปเดตวิดีโอหลักไม่สำเร็จ ({master_err})", "warn")
        elif rebuilt_master:
            flash(request, f"ผสมเสียงบรรยากาศ & เอฟเฟกต์ครบ {updated} ฉาก และอัปเดตวิดีโอหลักทั้งตอนเรียบร้อยแล้ว", "ok")
        else:
            flash(request, f"ผสมเสียงบรรยากาศ & เอฟเฟกต์ลงคลิปฉากที่เรนเดอร์แล้ว {updated} ฉากเรียบร้อย", "ok")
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

        from app.services.compute_router import load_compute_prefs

        c_prefs = load_compute_prefs(episode.series.user_id)
        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        folder.mkdir(parents=True, exist_ok=True)
        audio = folder / f"scene_{scene.scene_order:02d}.mp3"
        sample_p = voice_sample_path_for(episode.series_id, char.id) if char else None
        sample_txt = voice_sample_ref_text(episode.series_id, char.id) if char else ""
        try:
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
                tts_model=str(c_prefs.get("tts_model") or ""),
                voice_target=str(c_prefs.get("voice_target") or ""),
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"สร้างเสียงไม่สำเร็จ ({exc.__class__.__name__})"}, status_code=500)
        if provider == "silent" or not audio.is_file():
            return JSONResponse({"ok": False, "error": "สร้างเสียงไม่สำเร็จ"}, status_code=500)
        scene.audio_path = str(audio)
        db.commit()
        from app.services.tts_engine import voice_display_label

        dur = round(probe_duration(audio), 2)
        rel = _rel(str(audio))
        return JSONResponse({
            "ok": True,
            "audio_url": f"/media/{rel}?v={int(time.time())}",
            "provider": provider,
            "provider_label": voice_display_label(provider, voice_id),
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
            try:
                body = await request.json()
            except Exception:
                return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
            csrf = str((body or {}).get("csrf") or "")
            raw_order = (body or {}).get("order") or []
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
        if not isinstance(raw_order, list):
            raw_order = []
        wanted = [int(x) for x in raw_order if str(x).isdigit()]
        by_id = {s.id: s for s in episode.scenes}
        if not wanted or len(wanted) != len(by_id) or set(wanted) != set(by_id.keys()):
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
        try:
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
        except Exception as exc:
            flash(request, f"วิเคราะห์ Hook ไม่สำเร็จ ({exc.__class__.__name__})", "warn")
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


@router.post("/api/ops/cleanup-temp")
def ops_cleanup_temp(request: Request, csrf: str = Form("")):
    from app.main import check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        res = cleanup_temp_files(max_age_hours=24)
        if res["removed_count"] > 0:
            flash(
                request,
                f"ล้างไฟล์ชั่วคราวแล้ว {res['removed_count']} รายการ คืนพื้นที่ได้ {res['freed_mb']:.2f} MB",
                "ok",
            )
        else:
            flash(request, "ไม่มีไฟล์ชั่วคราวเก่ากว่า 24 ชม. ที่ต้องล้าง", "info")
        return RedirectResponse("/dashboard", status_code=303)
    finally:
        db.close()


@router.post("/settings/notifications")
def save_notifications_route(
    request: Request,
    enabled: str = Form(""),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
    webhook_url: str = Form(""),
    csrf: str = Form(""),
):
    from app.main import check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        save_notify_settings(
            user.id,
            enabled=bool(enabled),
            telegram_bot_token=telegram_bot_token,
            telegram_chat_id=telegram_chat_id,
            webhook_url=webhook_url,
        )
        flash(request, "บันทึกการตั้งค่าแจ้งเตือน Telegram / Webhook เรียบร้อยแล้ว", "ok")
        return RedirectResponse("/settings/vault", status_code=303)
    finally:
        db.close()


@router.post("/settings/notifications/test")
def test_notifications_route(
    request: Request,
    enabled: str = Form(""),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
    webhook_url: str = Form(""),
    csrf: str = Form(""),
):
    from app.main import check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        # Persist any values submitted with the test button so user can test before saving separately
        if telegram_bot_token.strip() or telegram_chat_id.strip() or webhook_url.strip():
            prev = load_notify_settings(user.id)
            save_notify_settings(
                user.id,
                enabled=bool(enabled) if enabled else bool(prev.get("enabled", True)),
                telegram_bot_token=telegram_bot_token or prev.get("telegram_bot_token", ""),
                telegram_chat_id=telegram_chat_id or prev.get("telegram_chat_id", ""),
                webhook_url=webhook_url or prev.get("webhook_url", ""),
            )
        ok, detail = send_notification(
            user.id,
            "🎬 Vertical Drama Studio",
            "ทดสอบการแจ้งเตือนสำเร็จ! ระบบจะส่งข้อความเมื่อเรนเดอร์ตอนเสร็จหรือเกิดข้อผิดพลาด",
            force=True,
        )
        flash(request, detail, "ok" if ok else "warn")
        return RedirectResponse("/settings/vault", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/locations")
async def add_series_location(
    request: Request,
    series_id: int,
    name: str = Form(""),
    prompt: str = Form(""),
    mood: str = Form(""),
    image: UploadFile | None = File(None),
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
        raw_img = None
        if image is not None and (image.filename or "").strip():
            raw_img = await image.read()
            if not raw_img:
                raw_img = None
            elif len(raw_img) > 15 * 1024 * 1024:
                flash(request, "ไฟล์รูปสถานที่ต้องมีขนาดไม่เกิน 15 MB", "warn")
                return RedirectResponse(f"/studio/series/{series.id}#locations-card", status_code=303)
        try:
            loc = add_location(series.id, name, prompt, mood, image_bytes=raw_img)
            flash(request, f"เพิ่มสถานที่ «{loc['name']}» เข้าคลัง Location Bible แล้ว", "ok")
        except Exception as exc:
            flash(request, f"เพิ่มสถานที่ไม่สำเร็จ: {exc}", "warn")
        return RedirectResponse(f"/studio/series/{series.id}#locations-card", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/locations/{loc_id}/delete")
def delete_series_location(
    request: Request,
    series_id: int,
    loc_id: str,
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
        if delete_location(series.id, loc_id):
            flash(request, "ลบสถานที่ออกจาก Location Bible แล้ว", "ok")
        else:
            flash(request, "ไม่พบสถานที่ที่ต้องการลบ", "warn")
        return RedirectResponse(f"/studio/series/{series.id}#locations-card", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/upload-bgm")
async def upload_episode_bgm(
    request: Request,
    episode_id: int,
    bgm_file: UploadFile = File(...),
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
        raw = await bgm_file.read()
        if not raw or len(raw) > 25 * 1024 * 1024:
            flash(request, "ไฟล์เพลง BGM ต้องมีขนาดไม่เกิน 25 MB", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#audio-panel", status_code=303)
        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / "custom_bgm.mp3"
        tmp_in = folder / ".tmp_bgm_upload.bin"
        tmp_out = folder / ".tmp_bgm_conv.mp3"
        tmp_in.write_bytes(raw)
        try:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ไม่พบ ffmpeg ในระบบ")
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(tmp_in),
                    "-vn",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "160k",
                    str(tmp_out),
                ],
                check=True,
                capture_output=True,
                timeout=45,
            )
            if not tmp_out.is_file() or tmp_out.stat().st_size < 1000:
                raise RuntimeError("แปลงไฟล์เสียงไม่สำเร็จ")
            shutil.move(str(tmp_out), str(dest))
            cur = load_episode_audio_settings(episode.series_id, episode.id)
            _save_audio_safe(
                episode.series_id,
                episode.id,
                bgm_mood="custom",
                bgm_volume=float(cur.get("bgm_volume", 0.16)),
                auto_duck=bool(cur.get("auto_duck", True)),
                chain_frames=bool(cur.get("chain_frames", True)),
                sfx_enabled=bool(cur.get("sfx_enabled", True)),
                lip_sync=bool(cur.get("lip_sync", False)),
            )
            flash(request, "อัปโหลดเพลง BGM ส่วนตัวเรียบร้อยแล้ว — ตั้งโหมด BGM เป็นเพลงที่อัปโหลดเองอัตโนมัติ", "ok")
        except Exception as exc:
            flash(request, f"ไฟล์เสียง BGM ไม่ถูกต้อง ({exc.__class__.__name__})", "danger")
        finally:
            tmp_in.unlink(missing_ok=True)
            tmp_out.unlink(missing_ok=True)
        return RedirectResponse(f"/studio/episodes/{episode.id}#audio-panel", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/teaser")
def create_episode_teaser(
    request: Request,
    episode_id: int,
    csrf: str = Form(""),
):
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
        try:
            pack = build_episode_teaser(episode, list(episode.scenes))
            flash(
                request,
                f"สร้าง Teaser ({pack['clip_count']} คลิป) + ภาพปก + แคปชันพร้อมโพสต์เรียบร้อยแล้ว",
                "ok",
            )
        except Exception as exc:
            flash(request, f"สร้าง Teaser ไม่สำเร็จ: {exc}", "warn")
        return RedirectResponse(f"/studio/episodes/{episode.id}#teaser-card", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/storyboard-image")
def generate_scene_storyboard_image(
    request: Request,
    episode_id: int,
    scene_id: int,
    aspect_ratio: str = Form("9:16"),
    frame_count: int = Form(1),
    slot: int = Form(0),
    csrf: str = Form(""),
):
    from app.main import _ensure_webp_thumbnail, _own_episode, _rel, check_csrf, current_user, db_session
    from app.services.nas_storage import upload_file_async

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "กรุณาเข้าสู่ระบบก่อน"}, status_code=401)
        if not check_rate_limit(f"ai:gen:{user.id}", 30, 60):
            return JSONResponse({"ok": False, "error": "ส่งคำขอถี่เกินไป กรุณารอสักครู่"}, status_code=429)
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            return JSONResponse({"ok": False, "error": "ไม่พบฉากที่ต้องการ"}, status_code=404)

        gw_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == episode.series.user_id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        secret = decrypt_secret(gw_row.encrypted_key) if gw_row else ""
        if not secret:
            return JSONResponse({"ok": False, "error": "ยังไม่ได้ตั้งค่าคีย์ AI Gateway ในหน้าตั้งค่า"}, status_code=400)

        from app.services.character_sheet import is_real_portrait, select_best_character_ref
        from app.services.compute_router import load_compute_prefs
        from app.services.storyboard_gen import (
            STORYBOARD_FRAME_BEATS,
            adapt_storyboard_prompt_aspect,
            generate_storyboard_image,
            list_scene_storyboard_frames,
            storyboard_frame_path,
        )

        eff_ar = "16:9" if str(aspect_ratio or "").strip() in ("16:9", "16x9", "landscape") else "9:16"
        prompt_parts = [(scene.visual_prompt or "").strip()]
        loc_lock = match_location_prompt(episode.series_id, scene.visual_prompt or "")
        if loc_lock:
            prompt_parts.append(loc_lock)
        base_prompt = adapt_storyboard_prompt_aspect(" ".join(p for p in prompt_parts if p).strip(), eff_ar)
        if not base_prompt:
            return JSONResponse({"ok": False, "error": "ฉากนี้ยังไม่มีพรอมป์ภาพ"}, status_code=400)

        c_prefs = load_compute_prefs(episode.series.user_id)
        img_target = str(c_prefs.get("image_target") or "gateway_imagen")
        ref_path: Path | None = None
        if scene.speaker_character_id:
            ch = db.get(SeriesCharacter, scene.speaker_character_id)
            fallback_p = Path(ch.reference_image_path) if (ch and ch.reference_image_path) else None
            best_p, _selected_slot = select_best_character_ref(
                episode.series_id,
                scene.speaker_character_id,
                visual_prompt=base_prompt,
                camera=scene.camera_movement or "",
                emotion=scene.dialogue_text or "",
                fallback_path=fallback_p if is_real_portrait(fallback_p) else None,
            )
            ref_path = best_p
            if ch and (ch.appearance_prompt or "").strip():
                base_prompt = f"{base_prompt} Character lock ({ch.name}): {(ch.appearance_prompt or '').strip()[:260]}"
        if ref_path is not None and img_target != "colab_sdxl":
            img_target = "gateway_imagen"

        if int(slot or 0) in (1, 2, 3):
            slots_to_gen = [int(slot)]
        else:
            cnt = 3 if int(frame_count or 1) >= 2 else 1
            slots_to_gen = list(range(1, cnt + 1))

        last_res: dict = {}
        generated_slots: list[int] = []
        total_latency = 0
        for sl in slots_to_gen:
            beat_dir = STORYBOARD_FRAME_BEATS[sl]["directive"]
            slot_prompt = f"{beat_dir} {base_prompt}" if len(slots_to_gen) > 1 or sl > 1 else base_prompt
            try:
                res = generate_storyboard_image(
                    api_key=secret,
                    prompt=slot_prompt,
                    image_target=img_target,
                    aspect_ratio=eff_ar,
                    reference_image_path=ref_path,
                    origin=settings.ai_gateway_url,
                )
            except Exception as exc:
                if generated_slots:
                    break
                return JSONResponse(
                    {"ok": False, "error": f"สร้างภาพ Storyboard เฟรม {sl} ไม่สำเร็จ ({exc.__class__.__name__})"},
                    status_code=502,
                )
            if not res.get("ok"):
                if generated_slots:
                    break
                return JSONResponse(
                    {"ok": False, "error": str(res.get("error") or f"สร้างภาพ Storyboard เฟรม {sl} ไม่สำเร็จ")},
                    status_code=int(res.get("status_code") or 502),
                )
            dest = storyboard_frame_path(episode.series_id, episode.id, scene.id, sl)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(res["image_bytes"])
            rel = _rel(str(dest))
            try:
                _ensure_webp_thumbnail(dest, rel, 360)
                upload_file_async(dest, rel)
            except Exception:
                pass
            generated_slots.append(sl)
            last_res = res
            total_latency += int(res.get("latency_ms") or 0)

        frames = list_scene_storyboard_frames(episode.series_id, episode.id, scene.id)
        hero_url = frames[0]["url"] if frames else ""
        return JSONResponse(
            {
                "ok": True,
                "image_url": hero_url,
                "frames": frames,
                "generated_slots": generated_slots,
                "aspect_ratio": eff_ar,
                "model": str(last_res.get("model") or "gemini-2.5-flash-image"),
                "image_target": str(last_res.get("image_target") or img_target),
                "backend_used": str(last_res.get("backend_used") or ""),
                "latency_ms": total_latency,
            }
        )
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/storyboard-primary")
def set_primary_storyboard_frame(
    request: Request,
    episode_id: int,
    scene_id: int,
    slot: int = Form(2),
    csrf: str = Form(""),
):
    """Promote storyboard frame 2 or 3 to Hero slot 1 (swapping cleanly on local & NAS)."""
    import shutil as _shutil
    from app.main import _ensure_webp_thumbnail, _own_episode, _rel, check_csrf, current_user, db_session
    from app.services.nas_storage import ensure_local_file, upload_file_async
    from app.services.storyboard_gen import list_scene_storyboard_frames, storyboard_frame_path

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id or slot not in (2, 3):
            return JSONResponse({"ok": False, "error": "invalid"}, status_code=400)
        p1 = storyboard_frame_path(episode.series_id, episode.id, scene.id, 1)
        ps = storyboard_frame_path(episode.series_id, episode.id, scene.id, slot)
        root = settings.storage_path.resolve()
        if not ps.is_file():
            ensure_local_file(ps.resolve().relative_to(root).as_posix(), ps)
        if not ps.is_file():
            return JSONResponse({"ok": False, "error": "ไม่พบเฟรมที่เลือก"}, status_code=404)
        if not p1.is_file():
            ensure_local_file(p1.resolve().relative_to(root).as_posix(), p1)
        tmp = p1.with_suffix(".swap.tmp")
        if p1.is_file():
            _shutil.copy2(p1, tmp)
            _shutil.copy2(ps, p1)
            _shutil.copy2(tmp, ps)
            tmp.unlink(missing_ok=True)
        else:
            _shutil.copy2(ps, p1)
        for p in (p1, ps):
            if p.is_file():
                rel = _rel(str(p))
                _ensure_webp_thumbnail(p, rel, 360)
                upload_file_async(p, rel)
        frames = list_scene_storyboard_frames(episode.series_id, episode.id, scene.id)
        return JSONResponse({"ok": True, "frames": frames, "image_url": frames[0]["url"] if frames else ""})
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/{character_id}/generate-portrait")
def generate_character_portrait_route(
    request: Request,
    series_id: int,
    character_id: int,
    csrf: str = Form(""),
):
    """สร้างภาพหน้าตัวละครด้วย AI โดยใช้ Image Target ที่ผู้ใช้เลือก (Vast.ai FLUX / AI Gateway Imagen / Colab GPU)."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.character_sheet import portrait_path_for, save_character_ref_slot
    from app.services.compute_router import load_compute_prefs
    from app.services.storyboard_gen import generate_character_portrait

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        enforce_rate_limit(request, f"ai:gen:{user.id}", 20, 60)
        series = _own_series(db, user, series_id)
        character = db.get(SeriesCharacter, character_id)
        if series is None or character is None or character.series_id != series.id:
            return RedirectResponse("/studio", status_code=303)
        gw_row = (
            db.query(ApiKey)
            .filter(ApiKey.user_id == series.user_id, ApiKey.provider == "ai_gateway")
            .one_or_none()
        )
        secret = decrypt_secret(gw_row.encrypted_key) if gw_row else ""
        if not secret:
            flash(request, "ยังไม่ได้ตั้งค่าคีย์ AI Gateway ในหน้าตั้งค่า", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        c_prefs = load_compute_prefs(series.user_id)
        img_target = str(c_prefs.get("image_target") or "vast_flux_pulid")
        try:
            res = generate_character_portrait(
                api_key=secret,
                name=character.name,
                role_type=character.role_type,
                appearance_prompt=character.appearance_prompt,
                image_target=img_target,
                origin=settings.ai_gateway_url,
            )
            if not res.get("ok"):
                flash(request, f"สร้างภาพตัวละครไม่สำเร็จ: {res.get('error')}", "warn")
                return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
            save_character_ref_slot(res["image_bytes"], series.id, character.id, "front_neutral")
            character.reference_image_path = str(portrait_path_for(series.id, character.id))
            db.commit()
            flash(
                request,
                f"สร้างภาพหน้าตัวละคร «{character.name}» เรียบร้อยแล้ว ({res.get('model')} · {res.get('backend_used')})",
                "ok",
            )
        except Exception as exc:
            flash(request, f"สร้างภาพตัวละครไม่สำเร็จ ({exc.__class__.__name__})", "warn")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/{character_id}/refs/{slot}")
async def upload_character_ref_slot(
    request: Request,
    series_id: int,
    character_id: int,
    slot: str,
    image: UploadFile = File(...),
    csrf: str = Form(""),
):
    """อัปโหลดรูปอ้างอิงเฉพาะมุม/อารมณ์ (6-Slot Visual Pack) ของตัวละคร."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.character_sheet import CHARACTER_REF_SLOTS, portrait_path_for, save_character_ref_slot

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
        if slot not in CHARACTER_REF_SLOTS:
            flash(request, "ช่องรูปอ้างอิงไม่ถูกต้อง", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        raw = await image.read()
        if not raw or len(raw) > 12 * 1024 * 1024:
            flash(request, "ไฟล์รูปต้องมีขนาดไม่เกิน 12 MB", "warn")
            return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
        try:
            dest = save_character_ref_slot(raw, series.id, character.id, slot)
            if slot == "front_neutral" or not character.reference_image_path:
                character.reference_image_path = str(portrait_path_for(series.id, character.id) if slot == "front_neutral" else dest)
                db.commit()
            flash(request, f"อัปโหลดรูป «{character.name}» ({CHARACTER_REF_SLOTS[slot]}) เรียบร้อยแล้ว", "ok")
        except Exception as exc:
            flash(request, f"อัปโหลดรูปไม่สำเร็จ ({exc})", "danger")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/{character_id}/refs/{slot}/delete")
def delete_character_ref_slot_route(
    request: Request,
    series_id: int,
    character_id: int,
    slot: str,
    csrf: str = Form(""),
):
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.character_sheet import delete_character_ref_slot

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
        delete_character_ref_slot(series.id, character.id, slot)
        flash(request, "ลบรูปอ้างอิงช่องนี้แล้ว", "ok")
        return RedirectResponse(f"/studio/series/{series_id}/characters", status_code=303)
    finally:
        db.close()


@router.get("/studio/episodes/{episode_id}/workflow-graph")
def get_workflow_graph(request: Request, episode_id: int):
    from app.main import _own_episode, current_user, db_session
    from app.services.location_bible import list_locations
    from app.services.workflow_graph import load_workflow_graph

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        locs = list_locations(episode.series_id)
        graph = load_workflow_graph(episode.series_id, episode.id, list(episode.scenes), list(episode.series.characters), locs)
        return JSONResponse({"ok": True, "graph": graph})
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/workflow-graph")
async def update_workflow_graph(request: Request, episode_id: int):
    """บันทึก Visual Workflow Canvas: ลำดับซีน, ตัวละคร, ช่องรูปอ้างอิง, สถานที่ และเส้นเชื่อม (transition)."""
    from app.main import _own_episode, check_csrf, current_user, db_session
    from app.services.location_bible import list_locations
    from app.services.workflow_graph import load_workflow_graph, save_workflow_graph

    db = db_session()
    try:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        check_csrf(request, str((body or {}).get("csrf") or ""))
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)

        nodes_in = (body or {}).get("nodes") or []
        if not isinstance(nodes_in, list):
            return JSONResponse({"ok": False, "error": "invalid_nodes"}, status_code=400)
        by_id = {s.id: s for s in episode.scenes}
        valid_cids = {c.id for c in episode.series.characters}
        ordered_ids: list[int] = []
        for item in nodes_in:
            if not isinstance(item, dict):
                continue
            try:
                sid = int(item.get("scene_id"))
            except (TypeError, ValueError):
                continue
            sc = by_id.get(sid)
            if sc is None:
                continue
            ordered_ids.append(sid)
            if "character_id" in item:
                raw_cid = item.get("character_id")
                if raw_cid in (None, "", 0, "0"):
                    sc.speaker_character_id = None
                else:
                    try:
                        cid = int(raw_cid)
                        if cid in valid_cids:
                            sc.speaker_character_id = cid
                    except (TypeError, ValueError):
                        pass
        if len(ordered_ids) == len(by_id) and set(ordered_ids) == set(by_id.keys()):
            for idx, sid in enumerate(ordered_ids, start=1):
                by_id[sid].scene_order = idx
        db.commit()

        save_workflow_graph(episode.series_id, episode.id, nodes_in)
        locs = list_locations(episode.series_id)
        refreshed = load_workflow_graph(episode.series_id, episode.id, list(episode.scenes), list(episode.series.characters), locs)
        return JSONResponse({"ok": True, "graph": refreshed})
    finally:
        db.close()


@router.get("/studio/episodes/{episode_id}/export-dataset.jsonl")
def download_training_dataset(request: Request, episode_id: int):
    """ส่งออกซีนที่อนุมัติแล้วเป็นไฟล์ JSONL สำหรับเทรน/ปรับแต่ง AI LLM Director."""
    from fastapi.responses import PlainTextResponse
    from app.main import _own_episode, current_user, db_session, go_login
    from app.services.location_bible import list_locations
    from app.services.workflow_graph import export_training_jsonl

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        locs = list_locations(episode.series_id)
        jsonl = export_training_jsonl(episode.series, episode, list(episode.scenes), list(episode.series.characters), locs)
        return PlainTextResponse(
            content=jsonl,
            media_type="application/x-ndjson; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="series_{episode.series_id}_ep_{episode.episode_number}_dataset.jsonl"'},
        )
    finally:
        db.close()


@router.get("/studio/series/{series_id}/trailer")
def series_trailer_studio_page(request: Request, series_id: int):
    """หน้า Trailer Studio สำหรับสร้างเทรลเลอร์หนัง / เทรลเลอร์ซีรีส์ (ล็อกจนกว่าข้อมูลซีรีส์จะครบ)."""
    from app.main import _own_series, current_user, db_session, go_login, render_page
    from app.services.trailer_studio import (
        TRAILER_TYPES,
        check_series_trailer_readiness,
        read_trailer_meta,
        read_trailer_status,
    )
    from app.services.tts_engine import VOICE_OPTIONS

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        from app.i18n import get_lang

        readiness = check_series_trailer_readiness(series, lang=get_lang(request))
        return render_page(
            request,
            "trailer_studio.html",
            db,
            series=series,
            readiness=readiness,
            trailer_types=TRAILER_TYPES,
            bgm_moods=BGM_MOODS,
            voice_options=VOICE_OPTIONS,
            trailer_meta=read_trailer_meta(series.id),
            trailer_status=read_trailer_status(series.id),
        )
    finally:
        db.close()


@router.post("/studio/series/{series_id}/trailer/generate")
def generate_series_trailer_route(
    request: Request,
    series_id: int,
    trailer_type: str = Form("series"),
    bgm_mood: str = Form("revenge"),
    narrator_voice: str = Form("google-orus"),
    custom_tagline: str = Form(""),
    release_label: str = Form("เร็วๆ นี้ · COMING SOON"),
    csrf: str = Form(""),
):
    """เริ่มสร้างเทรลเลอร์หนัง/ซีรีส์ — บล็อกทันทีหากข้อมูลซีรีส์ยังไม่ครบตามเกณฑ์."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.trailer_studio import (
        TRAILER_TYPES,
        check_series_trailer_readiness,
        start_trailer_job,
    )

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        enforce_rate_limit(request, f"ai:gen:{user.id}", 15, 60)
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)

        from app.i18n import get_lang

        readiness = check_series_trailer_readiness(series, lang=get_lang(request))
        if not readiness["ready"]:
            missing_txt = " · ".join(readiness["missing"][:3])
            flash(
                request,
                f"ยังไม่สามารถสร้างเทรลเลอร์ได้ กรุณากรอกข้อมูลซีรีส์ให้ครบก่อน ({readiness['passed_count']}/{readiness['total_count']}): {missing_txt}",
                "warn",
            )
            return RedirectResponse(f"/studio/series/{series.id}/trailer", status_code=303)

        ttype = trailer_type if trailer_type in TRAILER_TYPES else "series"
        started = start_trailer_job(
            series_id=series.id,
            trailer_type=ttype,
            bgm_mood=bgm_mood,
            narrator_voice=narrator_voice,
            custom_tagline=custom_tagline.strip()[:120],
            release_label=(release_label.strip() or "เร็วๆ นี้ · COMING SOON")[:60],
        )
        if started:
            flash(request, f"เริ่มสร้าง {TRAILER_TYPES[ttype]['label']} แล้ว — กำลังประมวลผลเบื้องหลัง", "ok")
        else:
            flash(request, "กำลังสร้างเทรลเลอร์ของเรื่องนี้อยู่แล้ว กรุณารอสักครู่", "warn")
        return RedirectResponse(f"/studio/series/{series.id}/trailer", status_code=303)
    finally:
        db.close()


@router.get("/studio/series/{series_id}/trailer/status")
def series_trailer_status_route(request: Request, series_id: int):
    """Polling สถานะการสร้างเทรลเลอร์แบบเรียลไทม์."""
    from app.main import _own_series, current_user, db_session
    from app.services.trailer_studio import read_trailer_meta, read_trailer_status

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        st = read_trailer_status(series.id)
        return JSONResponse({
            "ok": True,
            "status": st.get("status", "idle"),
            "progress": st.get("progress", 0),
            "step": st.get("step", ""),
            "error": st.get("error", ""),
            "meta": read_trailer_meta(series.id) if st.get("status") == "ready" else None,
        })
    finally:
        db.close()


@router.post("/studio/series/{series_id}/trailer/delete")
def delete_series_trailer_route(request: Request, series_id: int, csrf: str = Form("")):
    """ลบไฟล์เทรลเลอร์และโปสเตอร์ของซีรีส์."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.trailer_studio import delete_series_trailer

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        delete_series_trailer(series.id)
        flash(request, "ลบไฟล์เทรลเลอร์และโปสเตอร์แล้ว", "ok")
        return RedirectResponse(f"/studio/series/{series.id}/trailer", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/generate-voices")
def batch_generate_episode_voices(request: Request, episode_id: int, csrf: str = Form("")):
    """สร้างเสียงพากย์ทุกฉากของตอนในเบื้องหลัง เพื่อให้ทดลองฟังเสียงทั้งตอนก่อนสั่งเรนเดอร์วิดีโอ."""
    import threading
    from app.database import SessionLocal
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login
    from app.models import Episode

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        enforce_rate_limit(request, f"ai:gen:{user.id}", 12, 60)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        ep_id = episode.id
        sc_count = len(episode.scenes)

        def _bg_voices() -> None:
            sdb = SessionLocal()
            try:
                ep = sdb.get(Episode, ep_id)
                if ep is None or ep.series is None:
                    return
                chars = {c.id: c for c in ep.series.characters}

                def _k(prov: str) -> str:
                    row = (
                        sdb.query(ApiKey)
                        .filter(ApiKey.user_id == ep.series.user_id, ApiKey.provider == prov)
                        .one_or_none()
                    )
                    return decrypt_secret(row.encrypted_key) if row else ""

                from app.services.compute_router import load_compute_prefs

                c_prefs = load_compute_prefs(ep.series.user_id)
                gw_k, el_k, gem_k = _k("ai_gateway"), _k("elevenlabs"), _k("gemini")
                folder = settings.storage_path / f"series_{ep.series_id}" / "episodes" / str(ep.id)
                folder.mkdir(parents=True, exist_ok=True)
                for sc in sorted(ep.scenes, key=lambda s: s.scene_order):
                    text = (sc.dialogue_text or "").strip()
                    if not text:
                        continue
                    char = chars.get(sc.speaker_character_id) if sc.speaker_character_id else None
                    vid = (char.voice_id if (char and char.voice_id) else "google-leda")
                    audio = folder / f"scene_{sc.scene_order:02d}.mp3"
                    sp = voice_sample_path_for(ep.series_id, char.id) if char else None
                    stxt = voice_sample_ref_text(ep.series_id, char.id) if char else ""
                    try:
                        prov = synthesize(
                            text,
                            vid,
                            audio,
                            el_k,
                            ai_gateway_key=gw_k,
                            ai_gateway_url=settings.ai_gateway_url,
                            google_key=gem_k,
                            voice_sample_path=sp if (sp and sp.is_file()) else None,
                            voice_ref_text=stxt,
                            tts_model=str(c_prefs.get("tts_model") or ""),
                            voice_target=str(c_prefs.get("voice_target") or ""),
                        )
                        if prov != "silent" and audio.is_file():
                            sc.audio_path = str(audio)
                            sdb.commit()
                    except Exception:
                        sdb.rollback()
            finally:
                sdb.close()

        threading.Thread(target=_bg_voices, name=f"voices-ep{ep_id}", daemon=True).start()
        flash(request, f"เริ่มสร้างเสียงพากย์ทั้ง {sc_count} ฉากเบื้องหลังแล้ว (รีเฟรชใน ~30–60 วิเพื่อกดฟังทุกฉาก)", "ok")
        return RedirectResponse(f"/studio/episodes/{ep_id}", status_code=303)
    finally:
        db.close()


@router.get("/studio/series/{series_id}/bible.md")
def export_series_bible_markdown(request: Request, series_id: int):
    """ส่งออก Series Bible และบทพูดทุกตอนเป็นไฟล์ Markdown (.md) สำหรับอ่าน/พิมพ์/ตรวจสอบ."""
    from fastapi.responses import PlainTextResponse
    from app.main import _own_series, current_user, db_session, go_login
    from app.services.location_bible import list_locations

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        locs = list_locations(series.id)
        lines = [
            f"# {series.title}",
            f"- **Genre:** {series.genre} | **Aspect:** {series.default_aspect_ratio}",
            f"- **Synopsis:** {series.synopsis or ''}",
            "",
            "## Cast",
        ]
        for c in series.characters:
            lines.append(f"- **{c.name}** ({c.role_type} · `{c.voice_id}`): {c.appearance_prompt}")
        if locs:
            lines.extend(["", "## Locations"])
            for loc in locs:
                lines.append(f"- **{loc['name']}** ({loc.get('mood', '')}): {loc.get('prompt', '')}")
        lines.extend(["", "## Episodes & Screenplay"])
        for ep in sorted(series.episodes, key=lambda e: e.episode_number):
            ep_sec = sum(s.duration_sec or 0 for s in ep.scenes)
            lines.append(f"\n### {ep.title} (~{ep_sec/60:.1f} min)")
            if ep.cliffhanger_hook:
                lines.append(f"> **Hook:** {ep.cliffhanger_hook}")
            for sc in sorted(ep.scenes, key=lambda s: s.scene_order):
                cam = f" | Camera: {sc.camera_movement}" if sc.camera_movement else ""
                lines.append(f"\n**Scene {sc.scene_order:02d}** ({sc.duration_sec}s{cam})")
                lines.append(f"- Dialogue: {sc.dialogue_text or ''}")
                lines.append(f"- Visual: {sc.visual_prompt or ''}")
        body = "\n".join(lines) + "\n"
        return PlainTextResponse(
            content=body,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="series_{series.id}_screenplay_bible.md"'},
        )
    finally:
        db.close()


@router.post("/settings/compute")
def save_compute_backend_route(
    request: Request,
    backend: str = Form(""),
    video_target: str = Form(""),
    voice_target: str = Form(""),
    image_target: str = Form(""),
    keyframe_engine: str = Form(""),
    video_model: str = Form(""),
    llm_model: str = Form(""),
    tts_model: str = Form(""),
    lipsync_engine: str = Form(""),
    upscale_engine: str = Form(""),
    upscale_res: str = Form(""),
    colab_offload: str = Form(""),
    back: str = Form("/dashboard"),
    csrf: str = Form(""),
):
    """บันทึกการตั้งค่า Compute Routing แยกตามประเภทงาน (Video / Voice / Image) และสูตร Production Pipeline 4 ขั้นตอน."""
    from app.i18n import safe_redirect_target
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.services.compute_router import save_compute_prefs

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        is_pipeline_form = bool(
            keyframe_engine.strip() or video_model.strip() or llm_model.strip()
            or tts_model.strip() or lipsync_engine.strip() or upscale_engine.strip() or upscale_res.strip()
        )
        is_target_form = bool(video_target.strip() or voice_target.strip() or image_target.strip())
        saved = save_compute_prefs(
            user.id,
            backend=backend.strip() or None,
            video_target=video_target.strip() or None,
            voice_target=voice_target.strip() or None,
            image_target=image_target.strip() or None,
            keyframe_engine=keyframe_engine.strip() or None,
            video_model=video_model.strip() or None,
            llm_model=llm_model.strip() or None,
            tts_model=tts_model.strip() or None,
            lipsync_engine=lipsync_engine.strip() or None,
            upscale_engine=upscale_engine.strip() or None,
            upscale_res=upscale_res.strip() or None,
            colab_offload=(colab_offload.strip() in ("1", "true", "on")) if is_pipeline_form else None,
        )
        try:
            from app.routes_render import _LIVE_CACHE_LOCK, _LIVE_STATUS_CACHE
            with _LIVE_CACHE_LOCK:
                _LIVE_STATUS_CACHE.pop(user.id, None)
        except Exception:
            pass
        labels = {
            "auto": "Auto (Vast.ai หลัก → Colab สำรอง)",
            "split": "Vast.ai หลัก + Colab ช่วยแบ่งเบา (Smart Offload)",
            "colab": "Colab Pro+ (colab-video-ads)",
            "vast": "Vast.ai GPU Cloud (A100/RTX 5090)",
        }
        if is_pipeline_form:
            flash(
                request,
                f"บันทึก Production Pipeline แล้ว: {saved['keyframe_engine']} → {saved['video_model']} → {saved['tts_model']} + {saved['lipsync_engine']} → {saved['upscale_engine']} ({saved['upscale_res']})",
                "ok",
            )
        elif is_target_form:
            flash(
                request,
                f"บันทึก Per-Task Routing แล้ว: Video={saved['video_target']} · Voice={saved['voice_target']} · Image={saved['image_target']}",
                "ok",
            )
        else:
            flash(request, f"ตั้งค่าโหมด GPU หลักเป็น {labels.get(saved['backend'], saved['backend'])} แล้ว", "ok")
        return RedirectResponse(safe_redirect_target(back), status_code=303)
    finally:
        db.close()


@router.post("/queue/jobs/{job_id}/server")
def assign_queue_job_server(
    request: Request,
    job_id: int,
    backend: str = Form("auto"),
    csrf: str = Form(""),
):
    """กำหนดหรือย้ายเซิร์ฟเวอร์เป้าหมาย (Auto / Split / Colab / Vast.ai) ให้กับงานที่รออยู่ในคิว."""
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.services.compute_router import VALID_BACKENDS, format_render_task_id, parse_render_aspect_mode, parse_render_task_id

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        job = db.get(RenderJob, job_id)
        if job is None or job.episode is None or job.episode.series is None:
            flash(request, "ไม่พบงานในคิวนี้", "warn")
            return RedirectResponse("/queue", status_code=303)
        if job.episode.series.user_id != user.id and user.role != "admin":
            flash(request, "ไม่มีสิทธิ์แก้ไขงานนี้", "danger")
            return RedirectResponse("/queue", status_code=303)
        if job.completed_at is not None or job.current_step != "queued":
            flash(request, "ย้ายเซิร์ฟเวอร์ได้เฉพาะงานที่กำลังรอคิวอยู่", "warn")
            return RedirectResponse("/queue", status_code=303)
        bk = backend.strip().lower()
        if bk not in VALID_BACKENDS:
            bk = "auto"
        is_local, qual, _old_bk = parse_render_task_id(job.celery_task_id)
        if is_local:
            flash(request, "งานพรีวิวในเครื่องไม่ได้รันบน GPU Server", "info")
            return RedirectResponse("/queue", status_code=303)
        aspect_mode = parse_render_aspect_mode(job.celery_task_id)
        job.celery_task_id = format_render_task_id(qual, bk, aspect_mode)
        db.commit()
        flash(request, f"กำหนดเซิร์ฟเวอร์ของงาน #{job.id} เป็น {bk.upper()} แล้ว", "ok")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@router.post("/queue/auto-balance")
def auto_balance_queue_servers(
    request: Request,
    csrf: str = Form(""),
):
    """แบ่งงานที่รอคิวอยู่ทั้งหมดสลับกันระหว่าง Colab Pro+ และ Vast.ai เพื่อให้รัน 2 ตอนพร้อมกันทันที."""
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.services.compute_router import format_render_task_id, parse_render_aspect_mode, parse_render_task_id

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        queued = (
            db.query(RenderJob)
            .join(Episode, RenderJob.episode_id == Episode.id)
            .join(SeriesProject, Episode.series_id == SeriesProject.id)
            .filter(
                SeriesProject.user_id == user.id,
                RenderJob.completed_at.is_(None),
                RenderJob.current_step == "queued",
            )
            .order_by(Episode.episode_number.asc(), RenderJob.id.asc())
            .all()
        )
        n_colab, n_vast = 0, 0
        for idx, job in enumerate(queued):
            is_local, qual, _old = parse_render_task_id(job.celery_task_id)
            if is_local:
                continue
            aspect_mode = parse_render_aspect_mode(job.celery_task_id)
            target = "vast" if (idx % 2 == 0) else "colab"
            job.celery_task_id = format_render_task_id(qual, target, aspect_mode)
            if target == "vast":
                n_vast += 1
            else:
                n_colab += 1
        db.commit()
        if n_colab + n_vast == 0:
            flash(request, "ยังไม่มีงาน GPU ที่รอคิวให้แบ่งเซิร์ฟเวอร์", "info")
        else:
            flash(request, f"แบ่งคิวอัตโนมัติแล้ว: Vast.ai {n_vast} ตอน · Colab Pro+ {n_colab} ตอน (รันคู่ขนานพร้อมกันทันที)", "ok")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@router.post("/settings/vast/launch")
def launch_vast_gpu_route(
    request: Request,
    gpu_name: str = Form(""),
    back: str = Form("/settings/vault"),
    csrf: str = Form(""),
):
    """สั่งเปิดเครื่อง Vast.ai GPU ที่คุ้มค่าที่สุดผ่าน AI Gateway (ai.nutthawut.dev/#vast)."""
    from app.i18n import safe_redirect_target
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.services.compute_router import launch_vast_cheapest

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        enforce_rate_limit(request, f"ai:gen:{user.id}", 6, 60)
        row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        gw_key = decrypt_secret(row.encrypted_key) if row else ""
        ok, msg = launch_vast_cheapest(gw_key, gpu_name=gpu_name)
        try:
            from app.routes_render import _LIVE_CACHE_LOCK, _LIVE_STATUS_CACHE
            with _LIVE_CACHE_LOCK:
                _LIVE_STATUS_CACHE.pop(user.id, None)
        except Exception:
            pass
        flash(request, msg, "ok" if ok else "warn")
        return RedirectResponse(safe_redirect_target(back), status_code=303)
    finally:
        db.close()



@router.post("/settings/vast/instances/{instance_id}/{action}")
def control_vast_instance_route(
    request: Request,
    instance_id: int,
    action: str,
    back: str = Form("/settings/vault"),
    csrf: str = Form(""),
):
    """สั่ง Start / Stop / Destroy เครื่อง Vast.ai ผ่าน AI Gateway."""
    from app.i18n import safe_redirect_target
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.services.compute_router import control_vast_instance

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        gw_key = decrypt_secret(row.encrypted_key) if row else ""
        ok, msg = control_vast_instance(gw_key, instance_id, action)
        try:
            from app.routes_render import _LIVE_CACHE_LOCK, _LIVE_STATUS_CACHE
            with _LIVE_CACHE_LOCK:
                _LIVE_STATUS_CACHE.pop(user.id, None)
        except Exception:
            pass
        flash(request, msg, "ok" if ok else "warn")
        return RedirectResponse(safe_redirect_target(back), status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/rerender")
def rerender_episode_fresh(
    request: Request,
    episode_id: int,
    quality: str = Form("tela_h3_ref2va"),
    server_target: str = Form(""),
    aspect_mode: str = Form(""),
    csrf: str = Form(""),
):
    """ล้างแคชคลิปเดิมทั้งหมดของตอน (พร้อม Backup เข้า History) แล้วสั่งเรนเดอร์ใหม่ทั้งตอนแบบสด 100%."""
    from app.main import _approved_scene_count, _own_episode, _queue_episode, check_csrf, current_user, db_session, flash, go_login
    from app.services.clip_versions import archive_clip_version
    from app.services.compute_router import format_render_task_id, load_compute_prefs, normalize_aspect_mode, save_compute_prefs
    from app.workers.pipeline_tasks import cancel_episode_jobs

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
            flash(request, "ยังไม่มีฉากที่อนุมัติ กรุณาอนุมัติฉากก่อนสั่งเรนเดอร์ใหม่", "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
        has_key = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").first()
        if not has_key:
            flash(request, "ยังไม่ได้ใส่คีย์ AI Gateway (sk-gw-...) กรุณาไปที่หน้าตั้งค่า API ก่อน", "warn")
            return RedirectResponse("/settings/vault", status_code=303)

        # Cancel any stuck job, clear scene signature cache, archive old clips & reset approved scenes
        cancel_episode_jobs(db, episode.id)
        ep_dir = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        for sig_name in (".scene_sig.json", ".scene_sigs.json"):
            sig_file = ep_dir / sig_name
            if sig_file.is_file():
                try:
                    sig_file.unlink()
                except OSError:
                    pass
        for sc in episode.scenes:
            if getattr(sc, "approval_status", "approved") == "approved":
                if sc.clip_path and Path(sc.clip_path).is_file():
                    try:
                        archive_clip_version(episode.series_id, episode.id, sc.id, Path(sc.clip_path))
                    except Exception:
                        pass
                sc.status = "pending"
                sc.render_note = "รอเรนเดอร์ใหม่ทั้งหมด (Fresh Render)"
        db.flush()

        q = quality if quality in {"rtx4090_48gb_cinema", "tela_h3_ref2va", "tela_h3_fl2va", "a100_cinema", "ss_cinema", "production", "fast"} else "tela_h3_ref2va"
        _cp = load_compute_prefs(user.id)
        chosen_bk = (server_target or "").strip().lower() or _cp.get("video_target", "split")
        eff_aspect = normalize_aspect_mode(aspect_mode) if aspect_mode.strip() else str(_cp.get("aspect_mode") or "9:16")
        if aspect_mode.strip():
            save_compute_prefs(user.id, aspect_mode=eff_aspect)
        task_mode = format_render_task_id(q, chosen_bk, eff_aspect)
        message = _queue_episode(db, user, episode, None, task_mode=task_mode)
        if message:
            flash(request, message, "warn")
        else:
            db.commit()
            srv_lbl = {"auto": "Auto", "split": "Vast หลัก + Colab ช่วย", "colab": "Colab Pro+ GPU (A100/L4)", "vast": "Vast.ai Cloud GPU (RTX 4090 / A100 / L40S)"}.get(chosen_bk, chosen_bk)
            asp_lbl = {"9:16": "แนวตั้ง 9:16", "16:9": "แนวนอน 16:9", "both": "ทั้งสองแนว 9:16 + 16:9"}.get(eff_aspect, eff_aspect)
            flash(request, f"ล้างแคชเดิมและเข้าคิวเรนเดอร์ใหม่ ({asp_lbl}) บน {srv_lbl} แล้ว (เก็บคลิปเก่าใน History ให้เรียบร้อย)", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


def _wants_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("accept") or "").lower()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/edit-clip")
def edit_scene_clip_route(
    request: Request,
    episode_id: int,
    scene_id: int,
    trim_start: float = Form(0.0),
    trim_end: float = Form(0.0),
    speed: float = Form(1.0),
    volume_db: float = Form(0.0),
    csrf: str = Form(""),
):
    """ตัดต่อคลิปฉากเดิม (ตัดหัว/ท้าย, ปรับความเร็ว 0.5x–2.0x, ปรับระดับเสียง -12..+12 dB) พร้อมเก็บสำรองเวอร์ชันเก่าอัตโนมัติ."""
    from app.main import _own_episode, _rel, check_csrf, current_user, db_session, flash, go_login
    from app.services.clip_editor import edit_scene_clip
    from app.services.clip_versions import archive_clip_version

    wants_json = _wants_json(request)
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        if not check_rate_limit(f"ai:gen:{user.id}", 30, 60):
            msg = "ส่งคำขอถี่เกินไป กรุณารอสักครู่แล้วลองใหม่"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=429)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode_id}#scene-{scene_id}", status_code=303)
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            if wants_json:
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            return RedirectResponse("/studio", status_code=303)
        clip_p = Path(scene.clip_path) if scene.clip_path else None
        if clip_p is None or not clip_p.is_file():
            msg = "ฉากนี้ยังไม่มีคลิปวิดีโอ กรุณาเรนเดอร์ก่อนตัดต่อ"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)

        archive_clip_version(episode.series_id, episode.id, scene.id, clip_p)
        ok, note = edit_scene_clip(
            clip_p,
            trim_start=trim_start,
            trim_end=trim_end,
            speed=speed,
            volume_db=volume_db,
        )
        if not ok:
            if wants_json:
                return JSONResponse({"ok": False, "error": note}, status_code=400)
            flash(request, note, "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)

        new_dur = round(probe_duration(clip_p), 2)
        if new_dur >= 0.5:
            scene.duration_sec = max(1, int(round(new_dur)))
        scene.render_note = note[:255]
        db.commit()
        rel = _rel(str(clip_p))
        if wants_json:
            return JSONResponse({
                "ok": True,
                "clip_url": f"/media/{rel}?v={int(time.time())}" if rel else "",
                "duration_s": new_dur,
                "note": note,
            })
        flash(request, f"ฉาก {scene.scene_order}: {note} (สามารถกู้คืนเวอร์ชันเดิมได้ตลอดเวลา)", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/scenes/{scene_id}/regen-voice-remix")
def regen_voice_and_remix_route(
    request: Request,
    episode_id: int,
    scene_id: int,
    dialogue_text: str = Form(""),
    speaker_character_id: str = Form(""),
    voice_override: str = Form(""),
    csrf: str = Form(""),
):
    """สร้างเสียงพากย์ใหม่ (รองรับเปลี่ยนบท/เสียง) และผสมลงคลิปเดิมทันทีโดยไม่ต้องเรนเดอร์วิดีโอใหม่."""
    from app.main import _own_episode, _rel, check_csrf, current_user, db_session, flash, go_login
    from app.services.clip_editor import remix_voice_into_clip
    from app.services.clip_versions import archive_clip_version
    from app.services.compute_router import load_compute_prefs
    from app.services.tts_engine import voice_display_label

    wants_json = _wants_json(request)
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        if not check_rate_limit(f"ai:gen:{user.id}", 30, 60):
            msg = "ส่งคำขอถี่เกินไป กรุณารอสักครู่แล้วลองใหม่"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=429)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode_id}#scene-{scene_id}", status_code=303)
        episode = _own_episode(db, user, episode_id)
        scene = db.get(EpisodeScene, scene_id) if episode else None
        if episode is None or scene is None or scene.episode_id != episode.id:
            if wants_json:
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            return RedirectResponse("/studio", status_code=303)

        chars = {c.id: c for c in episode.series.characters}
        if dialogue_text.strip():
            scene.dialogue_text = dialogue_text.strip()
        if speaker_character_id.strip():
            try:
                cid = int(speaker_character_id.strip())
                if cid in chars:
                    scene.speaker_character_id = cid
            except ValueError:
                pass

        text = (scene.dialogue_text or "").strip()
        if not text:
            msg = "ฉากนี้ยังไม่มีบทพูด"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)

        char = chars.get(scene.speaker_character_id) if scene.speaker_character_id else None
        if char is None and ":" in text:
            prefix = text.split(":", 1)[0].strip()
            char = next((c for c in episode.series.characters if (c.name or "").strip() == prefix), None)

        voice_id = voice_override.strip() or (char.voice_id if (char and char.voice_id) else "th-TH-PremwadeeNeural")

        def _key(prov: str) -> str:
            row = (
                db.query(ApiKey)
                .filter(ApiKey.user_id == episode.series.user_id, ApiKey.provider == prov)
                .one_or_none()
            )
            return decrypt_secret(row.encrypted_key) if row else ""

        c_prefs = load_compute_prefs(episode.series.user_id)
        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        folder.mkdir(parents=True, exist_ok=True)
        audio = folder / f"scene_{scene.scene_order:02d}.mp3"
        sample_p = voice_sample_path_for(episode.series_id, char.id) if char else None
        sample_txt = voice_sample_ref_text(episode.series_id, char.id) if char else ""

        try:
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
                tts_model=str(c_prefs.get("tts_model") or ""),
                voice_target=str(c_prefs.get("voice_target") or ""),
            )
        except Exception as exc:
            msg = f"สร้างเสียงไม่สำเร็จ ({exc.__class__.__name__})"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=500)
            flash(request, msg, "danger")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
        if provider == "silent" or not audio.is_file() or audio.stat().st_size == 0:
            msg = "สร้างเสียงพากย์ใหม่ไม่สำเร็จ"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=500)
            flash(request, msg, "danger")
            return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)

        scene.audio_path = str(audio)
        prov_label = voice_display_label(provider, voice_id) or provider
        remixed = False
        remix_note = ""
        clip_url = ""
        clip_p = Path(scene.clip_path) if scene.clip_path else None
        if clip_p is not None and clip_p.is_file():
            from app.services.sfx_engine import load_episode_sound_design, mix_scene_soundscape, resolve_scene_soundscape

            archive_clip_version(episode.series_id, episode.id, scene.id, clip_p)
            pic_src = _extract_clean_video_source(folder, scene) or clip_p
            audio_cfg_rmx = load_episode_audio_settings(episode.series_id, episode.id)
            ov_rmx = load_episode_sound_design(episode.series_id, episode.id).get(scene.id)
            loc_map_rmx = _scene_location_context(episode.series_id, episode.id, list(episode.scenes), list(episode.series.characters))
            sp_data_rmx = scene.shot_plan_data or {}
            sp_txt_rmx = " ".join(str(sh.get("action") or "") for sh in (sp_data_rmx.get("shots") or []) if isinstance(sh, dict))
            scape_rmx = resolve_scene_soundscape(
                dialogue=scene.dialogue_text or "",
                visual_prompt=scene.visual_prompt or "",
                location_context=loc_map_rmx.get(scene.id, ""),
                shot_plan_text=sp_txt_rmx,
                episode_audio_cfg=audio_cfg_rmx,
                scene_override=ov_rmx,
            )
            ok_mix, mix_msg = mix_scene_soundscape(
                video_source=pic_src,
                voice_path=audio,
                destination=clip_p,
                ambience_key=scape_rmx["ambience"],
                sfx_cues=scape_rmx["sfx_cues"],
                ambience_volume=scape_rmx["amb_vol"],
                sfx_volume=scape_rmx["sfx_vol"],
            )
            if not ok_mix:
                ok_mix, mix_msg = remix_voice_into_clip(clip_p, audio)
            if ok_mix:
                remixed = True
                remix_note = mix_msg
                new_clip_dur = probe_duration(clip_p)
                if new_clip_dur >= 0.5:
                    scene.duration_sec = max(1, int(round(new_clip_dur)))
                scene.render_note = f"{mix_msg} · {prov_label}"[:255]
                rel_c = _rel(str(clip_p))
                clip_url = f"/media/{rel_c}?v={int(time.time())}" if rel_c else ""
            else:
                remix_note = mix_msg
        else:
            scene.render_note = f"พากย์เสียงใหม่แล้ว · {prov_label}"[:255]

        db.commit()
        dur = round(probe_duration(audio), 2)
        rel_a = _rel(str(audio))
        audio_url = f"/media/{rel_a}?v={int(time.time())}" if rel_a else ""
        if wants_json:
            return JSONResponse({
                "ok": True,
                "audio_url": audio_url,
                "clip_url": clip_url,
                "remixed": remixed,
                "provider": provider,
                "provider_label": prov_label,
                "duration_s": dur,
                "note": remix_note or prov_label,
            })
        if remixed:
            flash(request, f"ฉาก {scene.scene_order}: สร้างเสียงใหม่ ({prov_label}) และผสมลงคลิปเรียบร้อยแล้ว", "ok")
        else:
            flash(request, f"ฉาก {scene.scene_order}: สร้างเสียงใหม่ ({prov_label} · {dur:.1f}s) เรียบร้อยแล้ว", "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}#scene-{scene.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/episodes/{episode_id}/reassemble")
def reassemble_episode_route(
    request: Request,
    episode_id: int,
    csrf: str = Form(""),
):
    """ประกอบวิดีโอตอนใหม่จากคลิปฉากที่มีอยู่แล้วด้วย FFmpeg (~10 วินาที ไม่ต้องรัน GPU ใหม่)."""
    from app.main import _own_episode, _rel, check_csrf, current_user, db_session, flash, go_login
    from app.services.bgm_engine import mix_bgm_ducking
    from app.services.ffmpeg_composer import burn_master, export_ratios
    from app.services.subtitle_style import load_episode_subtitle_style

    wants_json = _wants_json(request)
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        if not check_rate_limit(f"ai:gen:{user.id}", 15, 60):
            msg = "ส่งคำขอถี่เกินไป กรุณารอสักครู่"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=429)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode_id}", status_code=303)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            if wants_json:
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            return RedirectResponse("/studio", status_code=303)

        busy = (
            db.query(RenderJob)
            .filter(RenderJob.episode_id == episode.id, RenderJob.completed_at.is_(None))
            .first()
        )
        if busy is not None:
            msg = "ตอนนี้กำลังมีงานเรนเดอร์ทำงานอยู่ กรุณารอให้เสร็จก่อนประกอบวิดีโอใหม่"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=409)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)

        ordered = sorted(episode.scenes, key=lambda s: s.scene_order)
        ready_scenes = [s for s in ordered if s.clip_path and Path(s.clip_path).is_file()]
        if not ready_scenes:
            msg = "ยังไม่มีคลิปฉากที่เรนเดอร์ไว้สำหรับประกอบวิดีโอ"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)

        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        folder.mkdir(parents=True, exist_ok=True)
        bg_file = folder / ".bg_task.json"
        cancel_file = folder / ".bg_cancel"
        if bg_file.is_file():
            try:
                cur_bg = json.loads(bg_file.read_text(encoding="utf-8"))
                if cur_bg.get("state") == "running" and (time.time() - float(cur_bg.get("started_at") or 0)) < 1800:
                    msg = f"กำลังทำงานพื้นหลังอยู่แล้ว: {cur_bg.get('label') or 'ประกอบวิดีโอ'}"
                    if wants_json:
                        return JSONResponse({"ok": True, "background": True, "message": msg})
                    flash(request, msg, "info")
                    return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
            except Exception:
                pass
        try:
            cancel_file.unlink(missing_ok=True)
        except Exception:
            pass

        master = folder / "final_9x16.mp4"
        out_4_5 = folder / "final_4x5.mp4"
        out_16_9 = folder / "final_16x9.mp4"
        sub_style = load_episode_subtitle_style(episode.series_id, episode.id)
        burn_subs = bool(sub_style.get("enabled", True))
        wm_path = settings.storage_path / f"series_{episode.series_id}" / "channel_logo.png"
        audio_cfg = load_episode_audio_settings(episode.series_id, episode.id)
        ep_id = episode.id
        clips = [Path(s.clip_path) for s in ready_scenes]
        dlgs = [s.dialogue_text or "" for s in ready_scenes] if burn_subs else []
        durs = [max(1, int(round(probe_duration(Path(s.clip_path)) or (s.duration_sec or 4)))) for s in ready_scenes]

        def _write_bg(state: str, label: str, progress: int, message: str = "", started_at: float | None = None) -> None:
            now_ts = time.time()
            payload = json.dumps(
                {
                    "state": state,
                    "action": "reassemble",
                    "label": label,
                    "progress": progress,
                    "started_at": started_at or now_ts,
                    "updated_at": now_ts,
                    "message": message,
                },
                ensure_ascii=False,
            )
            tmp_bg = bg_file.with_suffix(".json.tmp")
            tmp_bg.write_text(payload, encoding="utf-8")
            tmp_bg.replace(bg_file)

        t_start = time.time()
        _write_bg("running", "กำลังประกอบวิดีโอใหม่ (Full HD 1080p + ซับ + โลโก้)...", 15, started_at=t_start)

        def _bg_reassemble() -> None:
            from app.database import SessionLocal as _BgSL
            bg_db = _BgSL()
            try:
                if cancel_file.is_file():
                    return
                _write_bg("running", "กำลังรวมคลิป + เบิร์นซับ Prompt + โลโก้ (1080×1920)...", 35, started_at=t_start)
                burn_master(
                    clips,
                    dlgs,
                    durs,
                    master,
                    (1080, 1920),
                    subtitle_style=sub_style,
                    watermark_path=wm_path if wm_path.is_file() else None,
                )
                if cancel_file.is_file():
                    return
                if audio_cfg.get("bgm_mood", "none") != "none":
                    _write_bg("running", "กำลังมิกซ์เพลงประกอบ (BGM ducking)...", 80, started_at=t_start)
                    mix_bgm_ducking(
                        master,
                        master,
                        str(audio_cfg["bgm_mood"]),
                        float(audio_cfg.get("bgm_volume", 0.16)),
                        bool(audio_cfg.get("auto_duck", True)),
                        custom_bgm_path=folder / "custom_bgm.mp3",
                    )
                if cancel_file.is_file():
                    return
                bg_ep = bg_db.get(Episode, ep_id)
                if bg_ep is not None:
                    bg_ep.final_video_9_16 = str(master) if master.is_file() else None
                    bg_ep.final_video_4_5 = str(out_4_5) if out_4_5.is_file() else None
                    bg_ep.final_video_16_9 = str(out_16_9) if out_16_9.is_file() else None
                    bg_ep.status = "ready"
                    bg_db.commit()
                try:
                    from app.services.nas_storage import upload_many
                    rel_m = master.resolve().relative_to(settings.storage_path.resolve()).as_posix()
                    upload_many([(master, rel_m)])
                except Exception:
                    pass
                if cancel_file.is_file():
                    return
                _write_bg("done", "ประกอบวิดีโอ Full HD 1080×1920 เสร็จแล้ว!", 100, f"รวม {len(clips)} ฉากเรียบร้อย พร้อมเปิดดูทันที", started_at=t_start)
            except Exception as exc:
                if cancel_file.is_file():
                    return
                _write_bg("error", "ประกอบวิดีโอไม่สำเร็จ", 0, f"{exc.__class__.__name__}: {str(exc)[:140]}", started_at=t_start)
            finally:
                bg_db.close()

        import threading as _bg_th
        _bg_th.Thread(target=_bg_reassemble, daemon=True).start()
        msg = f"ส่งงานประกอบวิดีโอใหม่ ({len(clips)} ฉาก, Full HD 1080×1920) ไปทำในพื้นหลังแล้ว — ปิดหน้าเว็บหรือทำงานอื่นต่อได้ครับ"
        if wants_json:
            return JSONResponse({"ok": True, "background": True, "clip_count": len(clips), "message": msg})
        flash(request, msg, "ok")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@router.get("/studio/episodes/{episode_id}/bg-status")
def episode_bg_status_route(request: Request, episode_id: int):
    """Return live status of any background task (reassemble / audio / etc.) running on the VPS for this episode."""
    from app.main import _own_episode, current_user, db_session
    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "state": "idle"}, status_code=401)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return JSONResponse({"ok": False, "state": "idle"}, status_code=404)
        bg_file = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id) / ".bg_task.json"
        if not bg_file.is_file():
            return JSONResponse({"ok": True, "state": "idle"})
        try:
            data = json.loads(bg_file.read_text(encoding="utf-8"))
        except Exception:
            return JSONResponse({"ok": True, "state": "idle"})
        now_ts = time.time()
        started = float(data.get("started_at") or now_ts)
        updated = float(data.get("updated_at") or started)
        if data.get("state") in ("done", "cancelled") and (now_ts - updated) > 120:
            return JSONResponse({"ok": True, "state": "idle"})
        if data.get("state") == "running" and (now_ts - updated) > 1800:
            return JSONResponse({"ok": True, "state": "idle"})
        data["elapsed_s"] = max(0, int(now_ts - started))
        data["ok"] = True
        return JSONResponse(data)
    finally:
        db.close()


def _kill_episode_ffmpeg(folder: Path) -> int:
    """Safely terminate ffmpeg processes operating strictly on this episode's storage directory."""
    import os
    import signal

    needle = str(folder.resolve())
    matched: list[int] = []
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").replace("\x00", " ")
                if "ffmpeg" in cmdline and needle in cmdline:
                    pid = int(entry.name)
                    if pid != os.getpid():
                        matched.append(pid)
            except Exception:
                continue
    killed = 0
    for pid in matched:
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
        except Exception:
            pass
    if matched:
        time.sleep(0.6)
        for pid in matched:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    return killed


@router.post("/studio/episodes/{episode_id}/bg-kill")
def episode_bg_kill_route(request: Request, episode_id: int, csrf: str = Form("")):
    """Cancel a running background task and terminate its episode-scoped FFmpeg processes."""
    from app.main import _own_episode, check_csrf, current_user, db_session, flash

    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    try:
        check_csrf(request, csrf)
    except Exception:
        if wants_json:
            return JSONResponse({"ok": False, "error": "เซสชันหมดอายุ กรุณารีเฟรชหน้า"}, status_code=403)
        flash(request, "เซสชันหมดอายุ กรุณารีเฟรชหน้า", "warn")
        return RedirectResponse(f"/studio/episodes/{episode_id}", status_code=303)

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            if wants_json:
                return JSONResponse({"ok": False, "error": "กรุณาเข้าสู่ระบบ"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            if wants_json:
                return JSONResponse({"ok": False, "error": "ไม่พบตอน"}, status_code=404)
            return RedirectResponse("/studio", status_code=303)

        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        folder.mkdir(parents=True, exist_ok=True)
        cancel_file = folder / ".bg_cancel"
        bg_file = folder / ".bg_task.json"
        now_ts = time.time()
        cancel_file.write_text(str(now_ts), encoding="utf-8")
        killed = _kill_episode_ffmpeg(folder)
        started_at = now_ts
        prev_action = "reassemble"
        if bg_file.is_file():
            try:
                old = json.loads(bg_file.read_text(encoding="utf-8"))
                started_at = float(old.get("started_at") or now_ts)
                prev_action = str(old.get("action") or "reassemble")
            except Exception:
                pass
        msg = f"ยกเลิกงานพื้นหลังเรียบร้อย (หยุดโปรเซส FFmpeg {killed} ตัว)" if killed else "ยกเลิกงานพื้นหลังเรียบร้อยแล้ว"
        tmp_bg = bg_file.with_suffix(".json.tmp")
        tmp_bg.write_text(
            json.dumps(
                {
                    "state": "cancelled",
                    "action": prev_action,
                    "label": "หยุดงานพื้นหลังแล้ว",
                    "progress": 0,
                    "started_at": started_at,
                    "updated_at": now_ts,
                    "message": msg,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp_bg.replace(bg_file)
        if wants_json:
            return JSONResponse({"ok": True, "state": "cancelled", "killed": killed, "message": msg})
        flash(request, msg, "info")
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/upload-logo")
async def upload_series_channel_logo(
    request: Request,
    series_id: int,
    logo_file: UploadFile = File(...),
    csrf: str = Form(""),
):
    """Upload transparent PNG/WebP channel watermark logo (max width 220px, RGBA preserved) overlaid on every episode."""
    import io
    from PIL import Image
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
        raw = await logo_file.read()
        if not raw or len(raw) > 8 * 1024 * 1024:
            flash(request, "ไฟล์โลโก้ต้องมีขนาดไม่เกิน 8 MB (รองรับ PNG / WebP พื้นหลังโปร่งใส)", "warn")
            return RedirectResponse(f"/studio/series/{series.id}#channel-logo-card", status_code=303)
        dest = settings.storage_path / f"series_{series.id}" / "channel_logo.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_png = dest.with_suffix(".tmp.png")
        try:
            with Image.open(io.BytesIO(raw)) as im:
                fmt = (im.format or "").upper()
                if fmt not in {"PNG", "WEBP"}:
                    flash(request, "รองรับเฉพาะไฟล์ PNG หรือ WebP พื้นหลังโปร่งใสเท่านั้น", "warn")
                    return RedirectResponse(f"/studio/series/{series.id}#channel-logo-card", status_code=303)
                rgba = im.convert("RGBA")
                if rgba.width > 220:
                    new_h = max(1, int(round(rgba.height * (220.0 / rgba.width))))
                    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
                    rgba = rgba.resize((220, new_h), resample)
                rgba.save(tmp_png, format="PNG", optimize=True)
            shutil.move(str(tmp_png), str(dest))
            flash(request, "อัปโหลดโลโก้ช่อง (Channel Watermark) เรียบร้อยแล้ว — ระบบจะซ้อนมุมขวาบนให้อัตโนมัติทุกตอน", "ok")
        except Exception as exc:
            tmp_png.unlink(missing_ok=True)
            flash(request, f"ไฟล์โลโก้ไม่ถูกต้อง ({exc.__class__.__name__})", "danger")
        return RedirectResponse(f"/studio/series/{series.id}#channel-logo-card", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/delete-logo")
def delete_series_channel_logo(
    request: Request,
    series_id: int,
    csrf: str = Form(""),
):
    """Remove the channel watermark logo from a series."""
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
        logo_p = settings.storage_path / f"series_{series.id}" / "channel_logo.png"
        if logo_p.is_file():
            logo_p.unlink(missing_ok=True)
            flash(request, "ลบโลโก้ช่อง (Channel Watermark) ออกจากซีรีส์แล้ว", "ok")
        else:
            flash(request, "ยังไม่มีโลโก้ช่องในซีรีส์นี้", "info")
        return RedirectResponse(f"/studio/series/{series.id}#channel-logo-card", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/generate-cover")
def generate_series_cover_route(
    request: Request,
    series_id: int,
    use_ai_bg: str = Form(""),
    csrf: str = Form(""),
):
    """Auto-generate theatrical 9:16 + 16:9 series cover posters featuring ALL cast members."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.cover_generator import generate_series_covers

    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse("/studio", status_code=303)

        gw_key = ""
        if bool(use_ai_bg):
            gw_row = (
                db.query(ApiKey)
                .filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway")
                .one_or_none()
            )
            if gw_row:
                gw_key = decrypt_secret(gw_row.encrypted_key)

        try:
            res = generate_series_covers(
                series,
                api_key=gw_key,
                use_ai_bg=bool(use_ai_bg and gw_key),
                ratios=("9x16", "16x9"),
            )
        except Exception as exc:
            err_msg = f"สร้างปกซีรีส์ไม่สำเร็จ ({exc.__class__.__name__}: {str(exc)[:120]})"
            if wants_json:
                return JSONResponse({"ok": False, "error": err_msg}, status_code=500)
            flash(request, err_msg, "danger")
            return RedirectResponse(f"/studio/series/{series.id}#series-cover-card", status_code=303)

        ver = int(time.time())
        url_9 = f"/studio/series/{series.id}/cover/9x16?v={ver}"
        url_16 = f"/studio/series/{series.id}/cover/16x9?v={ver}"
        if wants_json:
            return JSONResponse({
                "ok": True,
                "series_id": series.id,
                "cast_count": res["cast_count"],
                "portrait_count": res["portrait_count"],
                "ai_bg_used": res["ai_bg_used"],
                "font": res["font"],
                "version": ver,
                "url_9x16": url_9,
                "url_16x9": url_16,
            })

        bg_note = " · พื้นหลัง AI Cinema" if res["ai_bg_used"] else ""
        flash(
            request,
            f"สร้างปกซีรีส์ 9:16 และ 16:9 เรียบร้อยแล้ว (รวมนักแสดงครบ {res['cast_count']} คน · ภาพจริง {res['portrait_count']} คน{bg_note})",
            "ok",
        )
        return RedirectResponse(f"/studio/series/{series.id}?cover_v={ver}#series-cover-card", status_code=303)
    finally:
        db.close()


@router.get("/studio/series/{series_id}/cover/{ratio}")
def get_series_cover_image(
    request: Request,
    series_id: int,
    ratio: str,
    auto: str = "",
    download: str = "",
):
    """Serve generated 9:16 or 16:9 series cover with cache-busting headers.

    When `?auto=1` is passed and no cover exists yet, automatically generates both covers
    if the series has characters with real portraits.
    """
    from app.main import _own_series, current_user, db_session
    from app.services.cover_generator import (
        generate_series_covers,
        series_cover_path,
        series_has_real_portraits,
    )

    norm = str(ratio or "").strip().lower()
    if norm in ("9x16", "9:16", "vertical", "poster"):
        norm = "9x16"
    elif norm in ("16x9", "16:9", "landscape", "wide"):
        norm = "16x9"
    else:
        return JSONResponse({"ok": False, "error": "invalid_ratio"}, status_code=400)

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)

        path = series_cover_path(series.id, norm)
        if not path.is_file():
            try:
                from app.services.nas_storage import ensure_local_file
                rel = path.resolve().relative_to(settings.storage_path.resolve()).as_posix()
                ensure_local_file(rel, path)
            except Exception:
                pass
        if not path.is_file() and auto == "1" and series_has_real_portraits(series):
            try:
                generate_series_covers(series, use_ai_bg=False, ratios=("9x16", "16x9"))
            except Exception:
                pass

        if not path.is_file():
            return JSONResponse({"ok": False, "error": "cover_not_generated"}, status_code=404)

        st = path.stat()
        headers = {
            "Cache-Control": "no-cache, must-revalidate",
            "ETag": f'"{int(st.st_mtime)}-{st.st_size}"',
        }
        if download == "1":
            headers["Content-Disposition"] = f'attachment; filename="series_{series.id}_cover_{norm}.jpg"'
        return FileResponse(str(path), media_type="image/jpeg", headers=headers)
    finally:
        db.close()


@router.get("/studio/series/{series_id}/cover-status")
def get_series_cover_status_route(request: Request, series_id: int):
    """Return JSON cover availability & cast portrait counts for a series."""
    from app.main import _own_series, current_user, db_session
    from app.services.cover_generator import get_series_cover_status, resolve_character_portrait

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        st = get_series_cover_status(series.id)
        chars = list(series.characters)
        p_cnt = sum(1 for c in chars if resolve_character_portrait(series.id, c) is not None)
        ver = st["version"] or int(time.time())
        return JSONResponse({
            "ok": True,
            "series_id": series.id,
            "has_9x16": st["has_9x16"],
            "has_16x9": st["has_16x9"],
            "version": st["version"],
            "cast_count": len(chars),
            "portrait_count": p_cnt,
            "url_9x16": f"/studio/series/{series.id}/cover/9x16?v={ver}" if st["has_9x16"] else "",
            "url_16x9": f"/studio/series/{series.id}/cover/16x9?v={ver}" if st["has_16x9"] else "",
        })
    finally:
        db.close()


VISUAL_STYLE_PRESETS: dict[str, dict[str, str]] = {
    "luxury_glam": {
        "label": "Luxury Glam Allure",
        "label_th": "สวยหล่อไฮแฟชั่น (Luxury Glam)",
        "value": "Luxury Glam Allure — Warm golden-hour C-Drama/K-Drama high-fashion look, luminous skin, tailored suits & satin dresses",
    },
    "raw_candid": {
        "label": "Raw Candid 35mm",
        "label_th": "ละครไทยสมจริง 35mm (Raw Candid)",
        "value": "Raw candid 35mm live-action Thai drama, natural daylight, authentic skin, 3s hard cuts",
    },
    "dark_thriller": {
        "label": "Dark Noir Cinema",
        "label_th": "ดาร์กนัวร์ ซีนีมา (Dark Noir)",
        "value": "Dark cinematic Thai noir drama, moody rain & practical rim lighting",
    },
}


def _infer_gender_hint(voice_id: str = "", appearance: str = "") -> str:
    v = (voice_id or "").lower()
    a = (appearance or "").lower()
    male_voice_tokens = (
        "niwat", "orus", "fenrir", "charon", "puck", "enceladus", "algenib",
        "adam", "daniel", "brian", "callum", "liam", "george", "bill", "chris", "eric", "roger", "will", "male",
    )
    female_voice_tokens = (
        "premwadee", "achara", "kore", "aoede", "leda", "zephyr",
        "rachel", "sarah", "charlotte", "alice", "aria", "jessica", "laura", "lily", "matilda", "female",
    )
    if any(tok in v for tok in female_voice_tokens):
        return "female"
    if any(tok in v for tok in male_voice_tokens):
        return "male"
    if any(tok in a for tok in ("woman", "female", "actress", "dress", "gown", "ผู้หญิง", "หญิงสาว", "นางเอก")):
        return "female"
    if any(tok in a for tok in ("man", "male", "actor", "suit", "gentleman", "ผู้ชาย", "ชายหนุ่ม", "พระเอก")):
        return "male"
    return ""


def _glam_upgrade_appearance(
    name: str,
    role_type: str,
    current_appearance: str,
    voice_id: str = "",
) -> str:
    gender_hint = _infer_gender_hint(voice_id=voice_id, appearance=current_appearance)
    try:
        from app.services.storyboard_gen import build_luxury_glam_appearance

        return build_luxury_glam_appearance(
            name=name,
            role_type=role_type,
            current_appearance=current_appearance,
            gender_hint=gender_hint,
        )
    except Exception:
        base = (current_appearance or "").strip().rstrip(".")
        if gender_hint == "male":
            glam_desc = (
                "strikingly handsome tall East/Southeast Asian drama male lead, sharp sculpted jawline, "
                "luminous healthy skin, neat swept-back dark hair, broad shoulders wearing a bespoke "
                "charcoal 3-piece tailored luxury suit with silk tie and subtle gold pocket chain, "
                "warm golden-hour luxury hotel interior lighting, 85mm f/1.4 soft creamy bokeh"
            )
        else:
            glam_desc = (
                "breathtaking East/Southeast Asian idol-actress beauty, luminous glass-skin, glossy long dark waves, "
                "subtle peach-rose editorial makeup, sculpted silhouette wearing a fitted champagne satin cocktail dress "
                "with chic black tailored blazer draped over shoulders and sleek stiletto heels, "
                "warm golden-hour luxury villa interior lighting, 85mm f/1.4 soft creamy bokeh"
            )
        prefix = f"{name} ({role_type})" if name else "Lead character"
        if base:
            return f"{prefix}: {glam_desc}. Character details: {base}."[:900]
        return f"{prefix}: {glam_desc}."


@router.post("/studio/series/{series_id}/visual-style")
def update_series_visual_style(
    request: Request,
    series_id: int,
    preset: str = Form(""),
    visual_style: str = Form(""),
    back: str = Form(""),
    csrf: str = Form(""),
):
    """Switch a series's visual_style between Luxury Glam Allure, Raw Candid 35mm, and Dark Noir Cinema."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login

    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse("/studio", status_code=303)

        key = (preset or visual_style or "").strip().lower()
        if key in VISUAL_STYLE_PRESETS:
            meta = VISUAL_STYLE_PRESETS[key]
            series.visual_style = meta["value"][:150]
            chosen_label = meta["label"]
        elif visual_style.strip():
            series.visual_style = visual_style.strip()[:150]
            chosen_label = "Custom"
        else:
            meta = VISUAL_STYLE_PRESETS["luxury_glam"]
            key = "luxury_glam"
            series.visual_style = meta["value"][:150]
            chosen_label = meta["label"]

        db.commit()
        if wants_json:
            return JSONResponse({
                "ok": True,
                "series_id": series.id,
                "preset": key,
                "visual_style": series.visual_style,
            })
        flash(request, f"เปลี่ยนโทนภาพซีรีส์เป็น {chosen_label} เรียบร้อยแล้ว", "ok")
        back_clean = back.strip()
        target = back_clean if (back_clean.startswith("/studio/") and "\\" not in back_clean) else f"/studio/series/{series.id}"
        return RedirectResponse(target, status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/{char_id}/glam-upgrade")
def glam_upgrade_character_route(
    request: Request,
    series_id: int,
    char_id: int,
    regen_portrait: str = Form(""),
    csrf: str = Form(""),
):
    """Upgrade a character's appearance_prompt to Luxury Glam Allure (and optionally regenerate portrait)."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login

    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        series = _own_series(db, user, series_id)
        character = db.get(SeriesCharacter, char_id)
        if series is None or character is None or character.series_id != series.id:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse("/studio", status_code=303)

        upgraded = _glam_upgrade_appearance(
            name=character.name or "",
            role_type=character.role_type or "supporting",
            current_appearance=character.appearance_prompt or "",
            voice_id=character.voice_id or "",
        )
        character.appearance_prompt = upgraded

        portrait_regenerated = False
        portrait_note = ""
        if str(regen_portrait).strip() == "1":
            gw_row = (
                db.query(ApiKey)
                .filter(ApiKey.user_id == series.user_id, ApiKey.provider == "ai_gateway")
                .one_or_none()
            )
            secret = decrypt_secret(gw_row.encrypted_key) if gw_row else ""
            if secret:
                enforce_rate_limit(request, f"ai:gen:{user.id}", 20, 60)
                try:
                    from app.services.character_sheet import portrait_path_for, save_character_ref_slot
                    from app.services.compute_router import load_compute_prefs
                    from app.services.storyboard_gen import generate_character_portrait

                    c_prefs = load_compute_prefs(series.user_id)
                    img_target = str(c_prefs.get("image_target") or "vast_flux_pulid")
                    res = generate_character_portrait(
                        api_key=secret,
                        name=character.name,
                        role_type=character.role_type,
                        appearance_prompt=character.appearance_prompt,
                        image_target=img_target,
                        origin=settings.ai_gateway_url,
                    )
                    if res.get("ok") and res.get("image_bytes"):
                        save_character_ref_slot(res["image_bytes"], series.id, character.id, "front_neutral")
                        character.reference_image_path = str(portrait_path_for(series.id, character.id))
                        portrait_regenerated = True
                        portrait_note = " พร้อมสร้างภาพหน้าใหม่แล้ว"
                    else:
                        portrait_note = f" (สร้างภาพใหม่ไม่สำเร็จ: {res.get('error', 'unknown')})"
                except Exception as exc:
                    portrait_note = f" (สร้างภาพใหม่ไม่สำเร็จ: {str(exc)[:80]})"
            else:
                portrait_note = " (ยังไม่ได้ตั้งค่าคีย์ AI Gateway จึงข้ามการสร้างภาพใหม่)"

        db.commit()
        if wants_json:
            return JSONResponse({
                "ok": True,
                "character_id": character.id,
                "appearance_prompt": character.appearance_prompt,
                "portrait_regenerated": portrait_regenerated,
            })
        flash(
            request,
            f"อัปเกรดลุค Luxury Glam Allure ให้ «{character.name}» เรียบร้อยแล้ว{portrait_note}",
            "ok",
        )
        return RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/glam-upgrade-all")
def glam_upgrade_all_characters_route(
    request: Request,
    series_id: int,
    csrf: str = Form(""),
):
    """Upgrade ALL characters' appearance_prompt in a series and set series visual_style to Luxury Glam Allure."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login

    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse("/studio", status_code=303)

        upgraded_count = 0
        for character in list(series.characters):
            character.appearance_prompt = _glam_upgrade_appearance(
                name=character.name or "",
                role_type=character.role_type or "supporting",
                current_appearance=character.appearance_prompt or "",
                voice_id=character.voice_id or "",
            )
            upgraded_count += 1

        series.visual_style = VISUAL_STYLE_PRESETS["luxury_glam"]["value"]
        db.commit()
        if wants_json:
            return JSONResponse({
                "ok": True,
                "series_id": series.id,
                "upgraded_count": upgraded_count,
                "visual_style": series.visual_style,
            })
        flash(
            request,
            f"อัปเกรดลุค Luxury Glam Allure ครบ {upgraded_count} ตัวละคร และตั้งค่าโทนภาพซีรีส์เรียบร้อยแล้ว",
            "ok",
        )
        return RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/characters/{char_id}/gen-wardrobe")
def generate_character_wardrobe_pack_route(
    request: Request,
    series_id: int,
    char_id: int,
    overwrite: str = Form(""),
    csrf: str = Form(""),
):
    """Auto-generate all missing Multi-Day Wardrobe & Angle/Expression slots (12 total) face-locked to hero portrait."""
    from concurrent.futures import ThreadPoolExecutor
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.character_sheet import (
        SLOT_GENERATION_PROMPTS,
        character_ref_dir,
        portrait_path_for,
        save_character_ref_slot,
    )
    from app.services.storyboard_gen import _detect_glam_gender, generate_storyboard_image

    wants_json = _wants_json(request)
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse("/studio", status_code=303)
        ch = db.get(SeriesCharacter, char_id)
        if ch is None or ch.series_id != series.id:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404) if wants_json else RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)

        gw_row = db.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway").one_or_none()
        gw_key = decrypt_secret(gw_row.encrypted_key) if gw_row else ""
        if not gw_key:
            msg = "กรุณาเชื่อมต่อคีย์ AI Gateway ในหน้าตั้งค่าก่อนเจนคลังชุดตัวละคร"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)

        hero_p = portrait_path_for(series.id, ch.id)
        if not hero_p.is_file() and ch.reference_image_path and Path(ch.reference_image_path).is_file():
            hero_p = Path(ch.reference_image_path)
        if not hero_p.is_file():
            msg = f"กรุณาเจนหรืออัปโหลดรูปหลักของ {ch.name} ก่อน เพื่อให้ล็อกหน้าข้ามชุดได้แม่นยำ"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)

        rdir = character_ref_dir(series.id, ch.id)
        force = overwrite.strip().lower() in ("1", "true", "on", "yes")
        target_slots = [
            s for s in SLOT_GENERATION_PROMPTS
            if force or not (rdir / f"{s}.png").is_file()
        ]
        if not target_slots:
            msg = f"{ch.name} มีคลังรูปและชุดครบทั้ง 12 แบบแล้ว"
            if wants_json:
                return JSONResponse({"ok": True, "generated": 0, "message": msg})
            flash(request, msg, "info")
            return RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)

        gender = _detect_glam_gender(ch.name or "", ch.appearance_prompt or "", ch.voice_id or "")
        is_male = gender == "male"
        app_snippet = (ch.appearance_prompt or "")[:340]
        s_id, c_id = series.id, ch.id

        def _bg_wardrobe():
            def _one(slot_key: str):
                f_tpl, m_tpl = SLOT_GENERATION_PROMPTS[slot_key]
                base_dir = m_tpl if is_male else f_tpl
                prompt = f"{base_dir}. Subject details: {app_snippet}"
                res = generate_storyboard_image(
                    api_key=gw_key,
                    prompt=prompt,
                    image_target="gateway_imagen",
                    aspect_ratio="9:16",
                    reference_image_path=hero_p,
                )
                if res.get("ok") and res.get("image_bytes"):
                    save_character_ref_slot(res["image_bytes"], s_id, c_id, slot_key)

            with ThreadPoolExecutor(max_workers=3) as ex:
                list(ex.map(_one, target_slots))

        import threading as _threading
        _threading.Thread(target=_bg_wardrobe, daemon=True).start()
        msg = f"เริ่มเจนคลังชุดและมุมกล้องของ {ch.name} ({len(target_slots)} แบบ) ในพื้นหลังแล้ว — รีเฟรชหน้าใน ~30 วินาทีเพื่อดูภาพทั้งหมด"
        if wants_json:
            return JSONResponse({"ok": True, "queued_slots": len(target_slots), "message": msg})
        flash(request, msg, "ok")
        return RedirectResponse(f"/studio/series/{series.id}/characters", status_code=303)
    finally:
        db.close()


@router.get("/studio/series/{series_id}/export-bundle")
def export_series_bundle_route(request: Request, series_id: int):
    """Export a complete portable .zip bundle of the series (manifest, cast, all Multi-Ref slots, covers, locations, scripts)."""
    from starlette.background import BackgroundTask

    from app.main import _own_series, current_user, db_session, go_login
    from app.services.series_bundle import export_series_bundle_file, safe_bundle_slug

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)

        tmp_zip = export_series_bundle_file(db, series)
        slug = safe_bundle_slug(series.title)
        download_name = f"series_{series.id}_{slug}.zip"
        return FileResponse(
            path=str(tmp_zip),
            media_type="application/zip",
            filename=download_name,
            background=BackgroundTask(tmp_zip.unlink, missing_ok=True),
        )
    finally:
        db.close()


@router.post("/studio/series/import-bundle")
async def import_series_bundle_route(
    request: Request,
    bundle_file: UploadFile = File(...),
    csrf: str = Form(""),
):
    """Import a .zip series bundle or standalone .json manifest into a brand-new series owned by the current user."""
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.services.series_bundle import MAX_BUNDLE_UPLOAD_BYTES, import_series_bundle

    wants_json = _wants_json(request)
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401) if wants_json else go_login()

        filename = (bundle_file.filename or "bundle.zip").strip()
        chunks: list[bytes] = []
        total_read = 0
        while True:
            chunk = await bundle_file.read(1024 * 1024)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > MAX_BUNDLE_UPLOAD_BYTES:
                msg = "ไฟล์มีขนาดใหญ่เกินกำหนด (สูงสุด 300 MB)"
                if wants_json:
                    return JSONResponse({"ok": False, "error": msg}, status_code=413)
                flash(request, msg, "warn")
                return RedirectResponse("/studio", status_code=303)
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)

        try:
            new_series, stats = import_series_bundle(db, user, raw_bytes, filename=filename)
        except ValueError as exc:
            msg = str(exc) or "ไม่สามารถนำเข้าชุดข้อมูลซีรีส์ได้"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse("/studio", status_code=303)
        except Exception as exc:
            msg = f"เกิดข้อผิดพลาดระหว่างนำเข้าซีรีส์ ({exc.__class__.__name__})"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=500)
            flash(request, msg, "danger")
            return RedirectResponse("/studio", status_code=303)

        summary_msg = (
            f'นำเข้าซีรีส์ "{new_series.title}" สำเร็จ: '
            f'{stats["characters"]} ตัวละคร · '
            f'{stats["episodes"]} ตอน · '
            f'{stats["scenes"]} ฉาก · '
            f'{stats["images_restored"]} รูปภาพ'
        )
        if wants_json:
            return JSONResponse({
                "ok": True,
                "series_id": new_series.id,
                "title": new_series.title,
                "summary": stats,
                "message": summary_msg,
                "redirect_url": f"/studio/series/{new_series.id}",
            })
        flash(request, summary_msg, "ok")
        return RedirectResponse(f"/studio/series/{new_series.id}", status_code=303)
    finally:
        db.close()



# ---------------------------------------------------------------------------
# Automatic Episode Highlight Cover Routes (Single Episode & All Episodes)
# ---------------------------------------------------------------------------

@router.post("/studio/episodes/{episode_id}/generate-cover")
def generate_episode_cover_route(request: Request, episode_id: int, csrf: str = Form("")):
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login
    from app.services.cover_generator import generate_episode_cover

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None or episode.series is None:
            return RedirectResponse("/studio", status_code=303)
        try:
            res = generate_episode_cover(episode.series, episode, ratios=("9x16", "16x9"))
            flash(
                request,
                f"สร้างปกตอนที่ {episode.episode_number} (9:16 + 16:9 · ฟอนต์ {res.get('font', 'Prompt')}) จากภาพ Highlight ({res.get('source', '')}) เรียบร้อยแล้ว",
                "ok",
            )
        except Exception as exc:
            flash(
                request,
                f"สร้างปกตอนที่ {episode.episode_number} ไม่สำเร็จ ({exc.__class__.__name__}: {str(exc)[:100]})",
                "warn",
            )
        return RedirectResponse(f"/studio/episodes/{episode.id}", status_code=303)
    finally:
        db.close()


@router.post("/studio/series/{series_id}/generate-episode-covers")
def generate_all_episode_covers_route(request: Request, series_id: int, csrf: str = Form("")):
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.cover_generator import generate_episode_cover

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        count = 0
        for ep in sorted(series.episodes, key=lambda e: e.episode_number):
            try:
                generate_episode_cover(series, ep, ratios=("9x16", "16x9"))
                count += 1
            except Exception:
                continue
        flash(
            request,
            f"สร้างภาพหน้าปกอัตโนมัติ (9:16 + 16:9 · ฟอนต์ Prompt) ครบ {count}/{len(series.episodes)} ตอนแล้ว และกำลังซิงก์ขึ้น NAS",
            "ok",
        )
        return RedirectResponse(f"/studio/series/{series.id}", status_code=303)
    finally:
        db.close()



@router.post("/studio/series/{series_id}/sync-durations")
def sync_series_durations_route(request: Request, series_id: int, csrf: str = Form("")):
    """Recalculate every scene's duration_sec from actual TTS audio (or calibrated Thai/EN dialogue pacing)."""
    from app.main import _own_series, check_csrf, current_user, db_session, flash, go_login
    from app.services.nas_storage import ensure_local_file, has_nas_file
    from app.services.tts_engine import estimate_scene_duration_sec

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        series = _own_series(db, user, series_id)
        if series is None:
            return RedirectResponse("/studio", status_code=303)
        root = settings.storage_path.resolve()
        updated = 0
        total_sec = 0
        for ep in series.episodes:
            for sc in ep.scenes:
                ap = Path(sc.audio_path) if sc.audio_path else None
                if ap is not None and not ap.is_file():
                    try:
                        rel_a = ap.resolve().relative_to(root).as_posix()
                        if has_nas_file(rel_a):
                            ensure_local_file(rel_a, ap)
                    except Exception:
                        pass
                new_dur = estimate_scene_duration_sec(sc.dialogue_text, audio_path=ap)
                if int(sc.duration_sec or 0) != new_dur:
                    sc.duration_sec = new_dur
                    updated += 1
                total_sec += new_dur
        db.commit()
        flash(
            request,
            f"ซิงก์เวลาให้ตรงกับบทพูดและเสียงจริงแล้ว {updated} ฉาก (เวลารวมทั้งซีรีส์ ~{total_sec / 60:.1f} นาที)",
            "ok",
        )
        return RedirectResponse(f"/studio/series/{series.id}", status_code=303)
    finally:
        db.close()
