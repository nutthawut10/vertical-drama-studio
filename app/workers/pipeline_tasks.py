from __future__ import annotations

import hashlib
import json
import queue as _queue
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import ApiKey, Episode, EpisodeScene, RenderJob, SeriesCharacter
from app.security import decrypt_secret
from app.services import cancel_registry
from app.services.ai_gateway_video import try_generate_colab_video
from app.services.cancel_registry import JobCancelled
from app.services.bgm_engine import load_episode_audio_settings, mix_bgm_ducking
from app.services.clip_versions import archive_clip_version
from app.services.character_sheet import draw_reference_sheet, is_real_portrait, select_best_character_ref
from app.services.ffmpeg_composer import burn_master, export_ratios, mix_voice, probe_duration, render_animatic, upscale_and_match
from app.services.nas_storage import upload_many
from app.services.subtitle_style import load_episode_subtitle_style
from app.services.llm_scriptwriter import (
    DraftCharacter,
    write_episode_local,
    write_episode_with_ai_gateway,
    write_episode_with_openrouter,
)
from app.services.remote_video import try_download_remote
from app.services.sfx_engine import (
    detect_scene_sfx,
    load_episode_sound_design,
    mix_scene_soundscape,
    mix_sfx_into_clip,
    recommend_scene_sound_design,
    resolve_scene_soundscape,
    save_scene_sound_design,
)
from app.services.social_publisher import build_caption, key_name_for, publish
from app.services.tts_engine import (
    _infer_gender,
    resolve_character_voice_id,
    synthesize,
    voice_display_label,
    voice_sample_path_for,
    voice_sample_ref_text,
)
from app.services.video_providers import VIDEO_PROVIDERS

_stop = threading.Event()
_thread: threading.Thread | None = None
_lane_lock = threading.Lock()
_active_lanes: dict[int, str] = {}  # job_id -> "colab" | "vast" | "split" | "auto" | "local"
_vps_post_lock = threading.Lock()
_vps_post_queued_ids: set[int] = set()
_vps_post_queue: _queue.Queue[int] = _queue.Queue()
_vps_post_thread: threading.Thread | None = None

_CANCEL_STEPS = {"cancelling", "cancelled"}
_CANCEL_NOTE = "ยกเลิกโดยผู้ใช้"
_PENDING_APPROVAL_NOTE = "รออนุมัติ"
_last_db_check: dict[int, float] = {}
_last_auto_resume_ts: float = 0.0


_SHOT_PROGRESSION_TEMPLATES = (
    "Medium/Establishing framing showing character posture, wardrobe, and full environment set, neutral closed resting lips",
    "Close-up Emotion/Speaking framing on face and expressive eyes, subtle micro-expression, neutral closed resting lips (clean canvas for lip-sync)",
    "Reaction/Prop Insert framing with subtle camera push-in on emotional reaction or key hand prop, neutral resting expression",
)


def _extract_shot_plan_beats(scene: EpisodeScene) -> list[str]:
    raw = getattr(scene, "shot_plan_data", None)
    beats: list[str] = []
    if raw:
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            items = data.get("shots") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for idx, it in enumerate(items or []):
                cam_stage = _SHOT_PROGRESSION_TEMPLATES[idx % len(_SHOT_PROGRESSION_TEMPLATES)]
                if isinstance(it, str) and it.strip():
                    b = it.strip()
                    if "lip" not in b.lower() and "mouth" not in b.lower():
                        b = f"{b}, neutral closed resting lips"
                    beats.append(b[:240])
                elif isinstance(it, dict):
                    desc = str(it.get("visual") or it.get("action") or it.get("prompt") or it.get("description") or "").strip()
                    cam = str(it.get("camera") or "").strip()
                    if desc:
                        combined = f"{desc} ({cam})" if cam else f"{desc} ({cam_stage.split(' showing ')[0]})"
                        if "lip" not in combined.lower() and "mouth" not in combined.lower():
                            combined = f"{combined}, neutral closed resting lips"
                        beats.append(combined[:240])
        except Exception:
            beats = []
    if not beats:
        vis = (scene.visual_prompt or "").strip()[:120]
        if vis:
            beats = [
                f"{vis} — {_SHOT_PROGRESSION_TEMPLATES[0]}"[:240],
                f"{vis} — {_SHOT_PROGRESSION_TEMPLATES[1]}"[:240],
                f"{vis} — {_SHOT_PROGRESSION_TEMPLATES[2]}"[:240],
            ]
    return beats


def _validate_final_video_qa(video_path: Path | None) -> tuple[bool, str]:
    """Pre-publish QA guard: never mark an episode ready if final_9x16.mp4 is a placeholder (<15 MB or <800 kbps)."""
    if video_path is None or not video_path.is_file():
        return False, "missing final_9x16.mp4"
    size_bytes = video_path.stat().st_size
    if size_bytes < 15 * 1024 * 1024:
        return False, f"final_9x16.mp4 too small ({size_bytes / (1024 * 1024):.1f} MB < 15 MB)"
    try:
        import shutil as _sh
        import subprocess as _sp

        ffprobe = _sh.which("ffprobe") or "ffprobe"
        res = _sp.run(
            [
                ffprobe, "-v", "error",
                "-show_entries", "format=duration,bit_rate",
                "-of", "json", str(video_path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            fmt = (json.loads(res.stdout).get("format") or {})
            dur = float(fmt.get("duration") or 0.0)
            br = float(fmt.get("bit_rate") or 0.0)
            if br <= 0 and dur > 0:
                br = (size_bytes * 8.0) / dur
            if br > 0 and br < 800_000:
                return False, f"final_9x16.mp4 bitrate too low ({br / 1000:.0f} kbps < 800 kbps)"
    except Exception:
        pass
    return True, "ok"


def _prepare_scene_keyframe_and_context(
    *,
    series_id: int,
    episode_id: int,
    folder: Path,
    scene: EpisodeScene,
    resolved_cid: int | None,
    char_obj: SeriesCharacter | None,
    appearances: dict[int, str],
    ref_images: dict[int, Path],
    wf_node: dict,
    wf_locs_map: dict,
    spoken_tag: str,
    ai_gateway_key: str,
    prev_end_state: str = "",
    visual_style: str = "",
    aspect_ratio: str = "9:16",
    on_note=None,
) -> tuple[str, str, str, list[str], Path | None, str, Path | None]:
    """Compile full Story+Location+Character+ShotPlan context AND auto-generate Stage 1 Scene Keyframe PNG for 100% locked I2V."""
    from app.services.workflow_graph import compile_deterministic_prompt as _compile_p

    base_vis = (scene.visual_prompt or "").strip() or (
        "Vertical 9:16 cinematic live-action Thai drama scene, " + (scene.dialogue_text or "").strip()[:200]
    ).strip(" ,")
    wf_loc = wf_locs_map.get(str(wf_node.get("location_id") or ""))
    if not wf_loc and wf_locs_map:
        matched = _match_location(series_id, base_vis)
        if matched:
            wf_loc = {"name": "Matched Set", "prompt": matched}
        else:
            wf_loc = next(iter(wf_locs_map.values()), None)
    loc_prompt = str((wf_loc or {}).get("prompt") or "").strip() or _match_location(series_id, base_vis)

    best_ref, ref_slot_used = select_best_character_ref(
        series_id,
        resolved_cid,
        visual_prompt=base_vis,
        camera=scene.camera_movement or "",
        emotion=spoken_tag.split(":")[-1] if ":" in spoken_tag else "",
        fallback_path=ref_images.get(resolved_cid),
        preferred_slot="" if wf_node.get("ref_slot") in (None, "", "auto") else str(wf_node.get("ref_slot")),
    )

    scene_prompt = base_vis
    try:
        compiled = _compile_p(scene, wf_node, char_obj, wf_loc, prev_end_state=prev_end_state)
        if compiled.get("final_prompt"):
            scene_prompt = compiled["final_prompt"]
    except Exception:
        pass
    if scene.camera_movement and scene.camera_movement.lower() not in scene_prompt.lower():
        scene_prompt = f"{scene_prompt}. Camera movement: {scene.camera_movement}"

    combined_appearance = appearances.get(resolved_cid, "")
    if loc_prompt:
        combined_appearance = f"{combined_appearance}. Location set lock: {loc_prompt}" if combined_appearance else f"Location set lock: {loc_prompt}"

    shot_beats = _extract_shot_plan_beats(scene)
    dlg_ctx = (scene.dialogue_text or "").strip()

    # STAGE 1: Auto-generate (or reuse up-to-date) Scene Keyframe PNG combining Character Face + Exact Location Set + Action!
    from app.services.ai_gateway_video import (
        is_dark_cinematic_scene as _is_dark_scene,
        is_luxury_glam_scene as _is_glam_scene,
        strip_ai_gloss as _strip_gloss,
    )

    sb_path = folder / f"storyboard_scene_{scene.id}.png"
    sb_sig_path = folder / f".sb_sig_{scene.id}.txt"
    dark_scene = _is_dark_scene(base_vis, loc_prompt, dlg_ctx, shot_beats[0] if shot_beats else "")
    glam_scene = _is_glam_scene(visual_style, base_vis, combined_appearance, loc_prompt, dlg_ctx)
    clean_base_vis = _strip_gloss(base_vis, dark_scene=dark_scene, glam_scene=glam_scene) or base_vis
    clean_loc = _strip_gloss(loc_prompt, dark_scene=dark_scene, glam_scene=glam_scene) if loc_prompt else ""
    if glam_scene and dark_scene:
        kf_look = (
            "High-fashion C-Drama / K-Drama luxury night editorial live-action still, motivated practical low-key "
            "warm amber rim lighting with clean natural shadows, luminous glass-skin East/Southeast Asian idol-actor beauty, "
            "sculpted jawline, glossy hair, high-fashion luxury wardrobe, soft creamy 85mm f/1.4 bokeh, "
            "realistic hand-prop interaction, expressive magnetic eye emotion, upright vertical 9:16, "
            "zero plastic skin, zero text, zero subtitles, zero watermark."
        )
        kf_header = "Vertical 9:16 high-fashion Luxury Glam C-Drama / K-Drama night live-action frame. "
        kf_ver = "v4-luxuryglam"
    elif glam_scene:
        kf_look = (
            "High-fashion C-Drama / K-Drama luxury live-action still, warm golden-hour teakwood and marble "
            "luxury villa and hotel interior lighting, luminous glass-skin East/Southeast Asian idol-actor beauty, "
            "sculpted jawline, glossy hair, high-fashion luxury wardrobe, soft creamy 85mm f/1.4 bokeh, "
            "subtle warm amber highlight glow, realistic hand-prop interaction, expressive magnetic eye emotion, "
            "upright vertical 9:16, zero plastic skin, zero text, zero subtitles, zero watermark."
        )
        kf_header = "Vertical 9:16 high-fashion Luxury Glam C-Drama / K-Drama live-action frame. "
        kf_ver = "v4-luxuryglam"
    elif dark_scene:
        kf_look = (
            "Raw candid 35mm live-action night cinema frame, motivated practical low-key rim lighting with clean natural shadows, "
            "authentic imperfect human skin pores and natural Thai skin tones, realistic hand-prop interaction, "
            "expressive eye emotion and subtle micro-expressions, zero beauty filter, zero plastic skin, zero text, zero subtitles, zero watermark."
        )
        kf_header = "Vertical 9:16 raw candid live-action Thai night drama frame. "
        kf_ver = "v3-rawcandid"
    else:
        kf_look = (
            "Raw candid 35mm live-action film still, natural unpolished daylight, "
            "authentic imperfect human skin pores and subtle texture, natural wardrobe, "
            "realistic hand-prop interaction (holding envelopes, phones, or microphones cleanly), "
            "expressive unguarded eye emotion and subtle micro-expressions, zero beauty filter, zero plastic skin, zero text, zero subtitles, zero watermark."
        )
        kf_header = "Vertical 9:16 raw candid live-action Thai short-drama frame. "
        kf_ver = "v3-rawcandid"
    face_lock_directive = (
        "STRICT FACE IDENTITY LOCK: The main actor MUST have the EXACT same face, facial bone structure, "
        "eyes, eyebrows, nose, lips, skin tone, and hairstyle as the attached reference portrait photo — "
        "NEVER replace or redesign the actor's face. "
        if best_ref is not None
        else ""
    )
    kf_prompt = (
        kf_header
        + face_lock_directive
        + f"Scene action: {clean_base_vis}. "
        + (f"Environment & location set: {clean_loc}. " if clean_loc else "")
        + (f"Character ({char_obj.name}): {appearances.get(resolved_cid, '')}. " if char_obj else "")
        + (f"Dialogue emotion & expression: {dlg_ctx[:180]}. " if dlg_ctx else "")
        + (f"Opening shot framing: {shot_beats[0]}. " if shot_beats else "")
        + kf_look
    )
    eff_aspect = "16:9" if str(aspect_ratio or "9:16").strip() == "16:9" else "9:16"
    if eff_aspect == "16:9":
        kf_prompt = (
            kf_prompt.replace("Vertical 9:16", "Widescreen 16:9")
            .replace("upright vertical 9:16", "widescreen horizontal 16:9 cinema")
            .replace("vertical 9:16", "widescreen 16:9")
        )
    # Fetch existing Storyboard Frame 1 from NAS if offloaded — NEVER overwrite an existing user/3-frame storyboard!
    if not sb_path.is_file():
        try:
            from app.services.storyboard_gen import resolve_scene_storyboard_paths
            resolve_scene_storyboard_paths(series_id, episode_id, scene.id)
        except Exception:
            pass
    kf_sig = hashlib.sha1(f"{kf_ver}|{eff_aspect}|{kf_prompt}|{best_ref}|{ref_slot_used}".encode("utf-8")).hexdigest()[:16]
    need_kf = (not sb_path.is_file()) or (sb_path.stat().st_size < 5000)
    if need_kf and ai_gateway_key.strip():
        try:
            if on_note:
                on_note("กำลังสร้างภาพ Keyframe ล็อกหน้าตัวละคร + ฉากสถานที่...")
            from app.services.storyboard_gen import generate_storyboard_image
            kf_res = generate_storyboard_image(
                api_key=ai_gateway_key,
                prompt=kf_prompt[:1450],
                image_target="gateway_imagen",
                aspect_ratio=eff_aspect,
                reference_image_path=best_ref,
            )
            if kf_res.get("ok") and kf_res.get("image_bytes"):
                folder.mkdir(parents=True, exist_ok=True)
                sb_path.write_bytes(kf_res["image_bytes"])
                sb_sig_path.write_text(kf_sig, encoding="utf-8")
        except Exception:
            pass

    effective_ref = sb_path if (sb_path.is_file() and sb_path.stat().st_size >= 5000) else best_ref
    ref_tag = f"keyframe+{ref_slot_used or 'portrait'}" if effective_ref == sb_path else (ref_slot_used or "portrait")
    return scene_prompt, combined_appearance, loc_prompt, shot_beats, effective_ref, ref_tag, best_ref


def _existing_scene_audio_valid(audio_path: Path | None) -> bool:
    """Return True if a scene already has a valid pre-generated voice audio file (>= 4 KB)
    so Render / Force Re-Render preserves the existing voice instead of overwriting it.
    """
    try:
        return bool(audio_path is not None and audio_path.is_file() and audio_path.stat().st_size >= 4096)
    except OSError:
        return False


def try_lip_sync_via_gateway(
    *,
    api_key: str,
    video_path: Path,
    audio_path: Path,
    destination: Path,
    engine: str = "latentsync",
    target_backend: str = "auto",
    origin: str | None = None,
    cancel_check=None,
) -> tuple[bool, str, str]:
    """Run neural Lip-Sync via AI Gateway with duration-preserving audio padding, resolution-safe
    transport guard, backend routing (Colab + Vast.ai), and atomic output validation.

    Returns `(applied, engine_label, error_reason)`.
    """
    import base64 as _b64
    import shutil as _sh
    import httpx as _hx
    from app.services.ffmpeg_composer import _run as _ff_run, ffmpeg_path as _ff_bin

    secret = (api_key or "").strip()
    if not secret or not video_path.is_file() or not audio_path.is_file():
        return False, "", "missing_input"

    gw_origin = (origin or settings.ai_gateway_url).rstrip("/")
    lip_eng = (engine or "latentsync").strip() or "latentsync"
    pref_bk = (target_backend or "auto").strip().lower()
    if pref_bk not in ("auto", "split", "colab", "vast"):
        pref_bk = "auto"

    # Measure video & audio durations:
    # 1) If a speaking clip is noticeably longer than its voice track (> +0.65s), trim the video
    #    to (aud_dur + 0.35s) BEFORE lip-sync so the character NEVER keeps flapping lips with no voice!
    # 2) Pad only the tiny remaining breath tail (<= 0.35s) using sample-accurate WAV (zero MP3 priming shift!).
    vid_dur = probe_duration(video_path)
    aud_dur = probe_duration(audio_path)

    send_video = video_path
    send_audio = audio_path
    tmp_clean_wav: Path | None = None
    tmp_trim: Path | None = None
    tmp_slim: Path | None = None
    tmp_slim_720: Path | None = None
    tmp_pad_audio: Path | None = None
    tmp_out: Path | None = None
    try:
        # VAD-like silence gate + vocal clarity EQ so mouth closes cleanly on breath pauses
        from app.services.ffmpeg_composer import prepare_clean_lipsync_wav
        tmp_clean_wav = destination.with_suffix(".lipsync_gated.wav")
        send_audio = prepare_clean_lipsync_wav(audio_path, tmp_clean_wav)
        if aud_dur >= 1.5 and vid_dur > aud_dur + 0.65:
            trim_to = round(aud_dur + 0.35, 3)
            tmp_trim = destination.with_suffix(".lipsync_trim.mp4")
            try:
                _ff_run([
                    _ff_bin(), "-y", "-i", str(video_path),
                    "-t", f"{trim_to:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-an", "-movflags", "+faststart", str(tmp_trim),
                ])
                if tmp_trim.is_file() and tmp_trim.stat().st_size > 1000:
                    send_video = tmp_trim
                    vid_dur = probe_duration(tmp_trim) or trim_to
            except Exception:
                tmp_trim.unlink(missing_ok=True)
                tmp_trim = None

        elif aud_dur >= 1.5 and aud_dur > vid_dur + 0.12:
            # Never clip off the end of spoken dialogue! Gently extend video tail with smooth last-frame hold (+0.45s breath)
            pad_s = round(min(4.0, (aud_dur - vid_dur) + 0.45), 3)
            tmp_trim = destination.with_suffix(".lipsync_pad.mp4")
            try:
                _ff_run([
                    _ff_bin(), "-y", "-i", str(video_path),
                    "-vf", f"tpad=stop_mode=clone:stop_duration={pad_s:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-an", "-movflags", "+faststart", str(tmp_trim),
                ])
                if tmp_trim.is_file() and tmp_trim.stat().st_size > 1000:
                    send_video = tmp_trim
                    vid_dur = probe_duration(tmp_trim) or (vid_dur + pad_s)
            except Exception:
                tmp_trim.unlink(missing_ok=True)
                tmp_trim = None

        # 1. Pad VAD-gated audio with trailing silence as exact sample-accurate WAV (eliminates MP3 encoder delay shift).
        if vid_dur > 0.5 and aud_dur > 0.1 and (vid_dur - aud_dur) > 0.05:
            tmp_pad_audio = destination.with_suffix(".lipsync_aud.wav")
            try:
                _ff_run([
                    _ff_bin(), "-y", "-i", str(send_audio),
                    "-af", f"apad=whole_dur={vid_dur:.3f}",
                    "-t", f"{vid_dur:.3f}",
                    "-ar", "16000", "-ac", "1",
                    "-c:a", "pcm_s16le",
                    str(tmp_pad_audio),
                ])
                if tmp_pad_audio.is_file() and tmp_pad_audio.stat().st_size > 1000:
                    send_audio = tmp_pad_audio
            except Exception:
                tmp_pad_audio.unlink(missing_ok=True)
                tmp_pad_audio = None

        # 2. Resolution-preserving transport size guard:
        # First re-encode at ORIGINAL resolution (CRF 24) if > 10MB so 1080p stays 1080p!
        # Only downscale to 720p if the CRF 24 copy is still > 14MB.
        if send_video.stat().st_size > 10 * 1024 * 1024:
            tmp_slim = destination.with_suffix(".lipsync_in.mp4")
            try:
                _ff_run([
                    _ff_bin(), "-y", "-i", str(send_video),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                    "-an", "-movflags", "+faststart", str(tmp_slim),
                ])
                if tmp_slim.is_file() and tmp_slim.stat().st_size > 14 * 1024 * 1024:
                    tmp_slim_720 = destination.with_suffix(".lipsync_in720.mp4")
                    _ff_run([
                        _ff_bin(), "-y", "-i", str(send_video),
                        "-vf", "scale='min(720,iw)':-2:flags=lanczos",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                        "-an", "-movflags", "+faststart", str(tmp_slim_720),
                    ])
                    if tmp_slim_720.is_file() and tmp_slim_720.stat().st_size > 1000:
                        _sh.move(str(tmp_slim_720), str(tmp_slim))
                if tmp_slim.is_file() and tmp_slim.stat().st_size > 1000:
                    send_video = tmp_slim
            except Exception:
                tmp_slim.unlink(missing_ok=True)
                tmp_slim = None

        vid_b64 = _b64.b64encode(send_video.read_bytes()).decode("ascii")
        aud_b64 = _b64.b64encode(send_audio.read_bytes()).decode("ascii")
        if pref_bk == "split":
            backends_to_try = ["vast", "colab", "auto"]
        elif pref_bk == "auto":
            backends_to_try = ["auto"]
        else:
            backends_to_try = [pref_bk, "auto"]
        last_err = ""
        for bk in backends_to_try:
            if cancel_registry.is_cancelled() or (callable(cancel_check) and cancel_check()):
                raise JobCancelled(_CANCEL_NOTE)
            try:
                resp = _hx.post(
                    f"{gw_origin}/v1/videos/lip-sync",
                    headers={"Authorization": f"Bearer {secret}"},
                    json={
                        "video_base64": vid_b64,
                        "audio_base64": aud_b64,
                        "engine": lip_eng,
                        "target_backend": bk,
                    },
                    timeout=320,
                )
            except Exception as exc:
                last_err = exc.__class__.__name__
                continue
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}"
                continue
            try:
                data = resp.json() if resp.content else {}
            except ValueError:
                last_err = "non_json"
                continue
            if data.get("applied") and data.get("video_base64"):
                tmp_out = destination.with_suffix(".lipsync_out.mp4")
                tmp_out.write_bytes(_b64.b64decode(data["video_base64"]))
                out_dur = probe_duration(tmp_out)
                # Guard against corrupted or severely truncated lip-sync responses
                min_ok_dur = max(0.5, vid_dur * 0.72) if vid_dur > 1.0 else 0.3
                if out_dur < min_ok_dur:
                    last_err = f"truncated({out_dur:.1f}s<{vid_dur:.1f}s)"
                    tmp_out.unlink(missing_ok=True)
                    tmp_out = None
                    continue
                _sh.move(str(tmp_out), str(destination))
                tmp_out = None
                real_engine = str(data.get("engine") or lip_eng).strip()
                return True, real_engine, ""
            last_err = str(data.get("note") or data.get("detail") or "not_applied")[:80]
        return False, "", last_err or "unavailable"
    finally:
        for _tmp in (tmp_clean_wav, tmp_trim, tmp_slim, tmp_slim_720, tmp_pad_audio, tmp_out):
            if _tmp is not None:
                _tmp.unlink(missing_ok=True)


def _match_location(series_id: int, visual_prompt: str) -> str:
    try:
        from app.services.location_bible import match_location_prompt

        return str(match_location_prompt(series_id, visual_prompt) or "").strip()
    except Exception:
        return ""


def _notify_user(user_id: int | None, title: str, message: str) -> None:
    if not user_id:
        return
    try:
        from app.services.ops_notify import send_notification

        send_notification(int(user_id), title, message)
    except Exception:
        pass


def _auto_resume_offline_episodes() -> None:
    """Every ~60s, auto-enqueue episodes that failed due to Colab offline in the last 12h once Colab is back online."""
    global _last_auto_resume_ts
    now = time.monotonic()
    if now - _last_auto_resume_ts < 60.0:
        return
    _last_auto_resume_ts = now

    import httpx

    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(hours=12)
        candidates = (
            db.query(RenderJob)
            .join(Episode, RenderJob.episode_id == Episode.id)
            .filter(
                RenderJob.current_step == "failed",
                RenderJob.completed_at >= cutoff,
                RenderJob.error_log.isnot(None),
                RenderJob.error_log.contains("ออฟไลน์"),
                Episode.status == "failed",
            )
            .order_by(RenderJob.id.desc())
            .limit(12)
            .all()
        )
        if not candidates:
            return
        # Deduplicate by episode_id (keep most recent failed job)
        by_ep: dict[int, RenderJob] = {}
        for job in candidates:
            by_ep.setdefault(job.episode_id, job)

        online_cache: dict[int, bool] = {}
        resumed = 0
        for ep_id, failed_job in by_ep.items():
            busy = (
                db.query(RenderJob)
                .filter(RenderJob.episode_id == ep_id, RenderJob.completed_at.is_(None))
                .first()
            )
            if busy is not None:
                continue
            episode = failed_job.episode
            if episode is None or episode.series is None:
                continue
            uid = episode.series.user_id
            if uid not in online_cache:
                key = _user_secret(db, uid, "ai_gateway")
                is_online = False
                if key:
                    try:
                        r = httpx.get(
                            f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/status",
                            headers={"Authorization": f"Bearer {key}"},
                            timeout=6,
                        )
                        if r.status_code == 200:
                            is_online = bool((r.json() or {}).get("online"))
                    except Exception:
                        is_online = False
                online_cache[uid] = is_online
            if not online_cache[uid]:
                continue
            db.add(
                RenderJob(
                    episode_id=ep_id,
                    current_step="queued",
                    progress_percent=0,
                    target_scene_id=failed_job.target_scene_id,
                    celery_task_id=failed_job.celery_task_id or "colab-gpu:ss_cinema",
                )
            )
            episode.status = "queued"
            resumed += 1
        if resumed:
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


class NonRetryableError(RuntimeError):
    """Failure that retrying cannot fix (e.g. nothing approved to render)."""


def _cancel_requested(job_id: int, *, force: bool = False) -> bool:
    """True when the user cancelled this job (in-process flag first, DB flag every ~1.5s as fallback)."""
    if cancel_registry.is_cancelled(job_id):
        return True
    now = time.monotonic()
    if not force and now - _last_db_check.get(job_id, 0.0) < 1.5:
        return False
    _last_db_check[job_id] = now
    db = SessionLocal()
    try:
        step = db.query(RenderJob.current_step).filter(RenderJob.id == job_id).scalar()
    finally:
        db.close()
    if step in _CANCEL_STEPS:
        cancel_registry.request_cancel(job_id)
        return True
    return False


def _check_cancel(job_id: int, *, force: bool = False) -> None:
    if _cancel_requested(job_id, force=force):
        raise JobCancelled(_CANCEL_NOTE)


def _restore_episode_status(db: Session, episode: Episode) -> None:
    """After a cancel: back to 'ready' when a final video already exists, else 'draft'."""
    active = (
        db.query(RenderJob)
        .filter(
            RenderJob.episode_id == episode.id,
            RenderJob.completed_at.is_(None),
            RenderJob.current_step.notin_(list(_CANCEL_STEPS)),
        )
        .count()
    )
    if active:
        return
    if episode.status in {"queued", "rendering"}:
        qa_ok, _ = _validate_final_video_qa(Path(episode.final_video_9_16) if episode.final_video_9_16 else None)
        episode.status = "ready" if qa_ok else "draft"


def _reset_generating_scenes(db: Session, episode_id: int) -> None:
    for scene in db.query(EpisodeScene).filter(EpisodeScene.episode_id == episode_id, EpisodeScene.status == "generating"):
        scene.status = "pending"
        scene.render_note = _CANCEL_NOTE


def _mark_cancelled(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        if job is None:
            return
        job.current_step = "cancelled"
        job.completed_at = datetime.utcnow()
        job.error_log = _CANCEL_NOTE
        episode = job.episode
        _reset_generating_scenes(db, episode.id)
        db.flush()
        _restore_episode_status(db, episode)
        db.commit()
    finally:
        db.close()


def cancel_episode_jobs(db: Session, episode_id: int) -> int:
    """Cancel every active/queued render job of an episode INSTANTLY (DB + worker threads + remote GPU)."""
    jobs = (
        db.query(RenderJob)
        .filter(RenderJob.episode_id == episode_id, RenderJob.completed_at.is_(None))
        .all()
    )
    episode = db.get(Episode, episode_id)
    count = 0
    cancelled_ids: list[int] = []
    for job in jobs:
        if job.current_step in {"cancelled"}:
            continue
        count += 1
        cancelled_ids.append(job.id)
        # Immediately finalize DB state so UI unlocks in <1s without waiting for remote HTTP/FFmpeg cleanup
        job.current_step = "cancelled"
        job.completed_at = datetime.utcnow()
        job.error_log = _CANCEL_NOTE
    if episode is not None:
        _reset_generating_scenes(db, episode_id)
        db.flush()
        _restore_episode_status(db, episode)
    db.commit()
    for job_id in cancelled_ids:
        cancel_registry.request_cancel(job_id)
        with _lane_lock:
            _active_lanes.pop(job_id, None)
    # Best-effort immediate remote GPU free/cancel signal on AI Gateway (non-blocking)
    if episode is not None and episode.series is not None and cancelled_ids:
        gw_key = _user_secret(db, episode.series.user_id, "ai_gateway")
        if gw_key:
            def _notify_gpu_stop(key: str) -> None:
                import httpx as _hx
                try:
                    _hx.post(
                        f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/node/free-gpu",
                        headers={"Authorization": f"Bearer {key}"},
                        timeout=6,
                    )
                except Exception:
                    pass
            threading.Thread(target=_notify_gpu_stop, args=(gw_key,), daemon=True).start()
    return count


def start_worker() -> None:
    global _thread
    _ensure_vps_post_worker()
    recover_interrupted_jobs()
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="drama-queue", daemon=True)
    _thread.start()


def stop_worker() -> None:
    _stop.set()


def _all_approved_clips_ready(db: Session, job: RenderJob) -> bool:
    """True when every approved scene of the job's episode has a valid local clip file."""
    episode = job.episode
    if episode is None:
        return False
    scenes = [
        s
        for s in sorted(episode.scenes, key=lambda sc: sc.scene_order)
        if getattr(s, "approval_status", "approved") == "approved"
    ]
    if not scenes:
        return False
    for s in scenes:
        if not s.clip_path:
            return False
        cp = Path(s.clip_path)
        if not cp.is_file() or cp.stat().st_size <= 1000:
            return False
    return True


def recover_interrupted_jobs() -> None:
    post_to_enqueue: list[int] = []
    db = SessionLocal()
    try:
        # Finalize jobs that were mid-cancel when the process stopped; never resurrect cancelled jobs.
        cancelling = (
            db.query(RenderJob)
            .filter(RenderJob.current_step == "cancelling", RenderJob.completed_at.is_(None))
            .all()
        )
        for job in cancelling:
            job.current_step = "cancelled"
            job.completed_at = datetime.utcnow()
            job.error_log = _CANCEL_NOTE
            if job.episode is not None:
                _reset_generating_scenes(db, job.episode.id)
                db.flush()
                _restore_episode_status(db, job.episode)

        # Jobs interrupted during VPS post-production: resume FFmpeg merge directly if clips are ready.
        post_jobs = (
            db.query(RenderJob)
            .filter(
                RenderJob.current_step.in_(("ffmpeg_merge", "vps_post_queued")),
                RenderJob.completed_at.is_(None),
            )
            .all()
        )
        for job in post_jobs:
            if _all_approved_clips_ready(db, job):
                job.current_step = "vps_post_queued"
                job.progress_percent = max(job.progress_percent or 0, 86)
                job.error_log = "ต่อคิวรวมไฟล์หลังบริการกลับมา"
                post_to_enqueue.append(job.id)
            else:
                job.current_step = "queued"
                job.error_log = "เริ่มใหม่หลังบริการกลับมา"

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

    for jid in post_to_enqueue:
        _enqueue_vps_post(jid)


def _vps_post_loop() -> None:
    while True:
        job_id = _vps_post_queue.get()
        try:
            _run_vps_post_phase(job_id)
        except Exception:
            traceback.print_exc()
        finally:
            _vps_post_queue.task_done()


def _ensure_vps_post_worker() -> None:
    global _vps_post_thread
    with _vps_post_lock:
        if _vps_post_thread is not None and _vps_post_thread.is_alive():
            return
        _vps_post_thread = threading.Thread(
            target=_vps_post_loop,
            name="vps-post",
            daemon=True,
        )
        _vps_post_thread.start()


def _enqueue_vps_post(job_id: int) -> bool:
    """Enqueue a job for single-worker VPS post-production. Returns False if already queued."""
    with _vps_post_lock:
        if job_id in _vps_post_queued_ids:
            return False
        _vps_post_queued_ids.add(job_id)
        _vps_post_queue.put(job_id)
    _ensure_vps_post_worker()
    return True


def _resolve_job_lane(db: Session, job: RenderJob) -> str:
    from app.services.compute_router import load_compute_prefs, parse_render_task_id

    is_local, _q, bk = parse_render_task_id(job.celery_task_id)
    if is_local:
        return "local"
    if bk:
        return bk
    uid = job.episode.series.user_id if (job.episode and job.episode.series) else None
    prefs = load_compute_prefs(uid)
    return str(prefs.get("video_target") or prefs.get("backend") or "split")


def _can_start_lane(lane: str, running_lanes: set[str]) -> bool:
    if lane == "local":
        return "local" not in running_lanes
    gpu_running = running_lanes - {"local"}
    if not gpu_running:
        return True
    # Allow running 1 Colab episode + 1 Vast.ai episode simultaneously!
    if lane == "colab" and gpu_running == {"vast"}:
        return True
    if lane == "vast" and gpu_running == {"colab"}:
        return True
    return False


def _run_job_in_lane(job_id: int, lane: str) -> None:
    handed_off = False
    cancel_registry.begin(job_id)
    try:
        _run_gpu_phase(job_id)
        # Hand off FFmpeg merge / subtitles / cover / teaser / NAS upload to the dedicated
        # single-worker VPS post queue and release the GPU lane immediately.
        _enqueue_vps_post(job_id)
        handed_off = True
    except JobCancelled:
        _mark_cancelled(job_id)
    except Exception as exc:
        _fail_or_retry(job_id, exc)
    finally:
        with _lane_lock:
            _active_lanes.pop(job_id, None)
        if not handed_off:
            cancel_registry.end(job_id)
            _last_db_check.pop(job_id, None)


def _loop() -> None:
    while not _stop.wait(2):
        try:
            _publish_due()
            _auto_resume_offline_episodes()
            for _ in range(3):
                claimed = _claim_next_for_lanes()
                if not claimed:
                    break
                job_id, lane = claimed
                t = threading.Thread(
                    target=_run_job_in_lane,
                    args=(job_id, lane),
                    name=f"drama-job-{job_id}-{lane}",
                    daemon=True,
                )
                t.start()
        except Exception:
            traceback.print_exc()


def _claim_next_for_lanes() -> tuple[int, str] | None:
    with _lane_lock:
        running_lanes = set(_active_lanes.values())
    if "split" in running_lanes and "local" in running_lanes:
        return None
    db = SessionLocal()
    try:
        candidates = (
            db.query(RenderJob)
            .filter(RenderJob.completed_at.is_(None), RenderJob.current_step == "queued")
            .order_by(RenderJob.id.asc())
            .limit(12)
            .all()
        )
        for job in candidates:
            with _vps_post_lock:
                if job.id in _vps_post_queued_ids:
                    continue
            lane = _resolve_job_lane(db, job)
            with _lane_lock:
                if not _can_start_lane(lane, set(_active_lanes.values())):
                    continue
                if job.id in _active_lanes:
                    continue
                _active_lanes[job.id] = lane
            job.current_step = "running"
            job.started_at = job.started_at or datetime.utcnow()
            episode = job.episode
            episode.status = "rendering"
            db.commit()
            return job.id, lane
        return None
    finally:
        db.close()


def _touch(job_id: int, step: str, progress: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        if job is None:
            return
        if job.current_step in _CANCEL_STEPS or cancel_registry.is_cancelled(job_id):
            raise JobCancelled(_CANCEL_NOTE)
        job.current_step = str(step or "running")[:100]
        job.progress_percent = progress
        db.commit()
    finally:
        db.close()


def _run_gpu_phase(job_id: int) -> None:
    """GPU-heavy phase: script -> character ref -> scene video rendering."""
    _check_cancel(job_id, force=True)
    _ensure_script(job_id)
    _touch(job_id, "character_ref", 18)
    _ensure_characters(job_id)
    _touch(job_id, "video_scenes", 30)
    _render_scenes(job_id)
    _check_cancel(job_id, force=True)
    _touch(job_id, "ffmpeg_merge", 86)


def _run_vps_post_phase(job_id: int) -> None:
    """VPS-only post-production phase (single worker): FFmpeg merge -> subtitles/cover/teaser/NAS."""
    cancel_registry.begin(job_id)
    try:
        _check_cancel(job_id, force=True)
        _touch(job_id, "ffmpeg_merge", 86)
        _merge(job_id)
        _check_cancel(job_id, force=True)
        _finish(job_id)
    except JobCancelled:
        _mark_cancelled(job_id)
    except Exception as exc:
        _fail_or_retry(job_id, exc)
    finally:
        with _vps_post_lock:
            _vps_post_queued_ids.discard(job_id)
        cancel_registry.end(job_id)
        _last_db_check.pop(job_id, None)


def execute_job(job_id: int) -> None:
    """Run the full job synchronously end-to-end (fallback for direct callers)."""
    cancel_registry.begin(job_id)
    try:
        _run_gpu_phase(job_id)
        _check_cancel(job_id)
        _merge(job_id)
        _check_cancel(job_id, force=True)
        _finish(job_id)
    except JobCancelled:
        _mark_cancelled(job_id)
    except Exception as exc:
        _fail_or_retry(job_id, exc)
    finally:
        cancel_registry.end(job_id)
        _last_db_check.pop(job_id, None)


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
        gateway_key = _user_secret(db, series.user_id, "ai_gateway")
        router_key = _user_secret(db, series.user_id, "openrouter") if settings.openrouter_enabled else ""
        draft = None
        if gateway_key:
            draft = write_episode_with_ai_gateway(
                api_key=gateway_key,
                idea=series.idea or series.synopsis or series.title,
                genre=series.genre,
                episode_number=episode.episode_number,
                episode_count=series.episode_target or 1,
                characters=characters,
                visual_style=series.visual_style,
                origin=settings.ai_gateway_url,
            )
        if draft is None and router_key:
            draft = write_episode_with_openrouter(
                api_key=router_key,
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
                camera_movement=(scene.camera_movement or "static")[:100],
                dialogue_text=scene.dialogue_text,
                speaker_character_id=by_name.get(scene.speaker_name),
                visual_prompt=scene.visual_prompt,
                video_provider=scene.video_provider,
                recommendation_reason=(scene.recommendation_reason or "")[:255],
                scene_cost_usd=Decimal(scene.scene_cost_usd),
                status="pending",
            )
            estimated += Decimal(scene.scene_cost_usd)
            db.add(row)
        episode.title = (draft.title or f"ตอนที่ {episode.episode_number}")[:255]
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


def _sig_file(folder: Path) -> Path:
    return folder / ".scene_sig.json"


def _load_sigs(folder: Path) -> dict:
    f = _sig_file(folder)
    if f.is_file():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def _save_sigs(folder: Path, sigs: dict) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _sig_file(folder).write_text(json.dumps(sigs, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _scene_signature(scene, kind: str, quality: str, appearance: str, ref_image: Path | None, sub_lang: str, aspect_ratio: str = "9:16") -> str:
    ref_stamp = ""
    if ref_image is not None and ref_image.is_file():
        st = ref_image.stat()
        ref_stamp = f"{st.st_size}:{int(st.st_mtime)}"
    raw = "|".join([
        kind, quality, sub_lang, aspect_ratio or "9:16",
        scene.visual_prompt or "", scene.dialogue_text or "", str(scene.duration_sec or 0),
        scene.video_provider or "", scene.camera_movement or "", appearance or "", ref_stamp,
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _resolve_scene_character_id(
    sc: EpisodeScene,
    chars_by_id: dict[int, SeriesCharacter],
) -> int | None:
    """Deterministically resolve the speaking character across both single-lane and split-cluster renders."""
    if sc.speaker_character_id and sc.speaker_character_id in chars_by_id:
        return sc.speaker_character_id
    dlg = (sc.dialogue_text or "").strip()
    prefix = dlg.split(":", 1)[0].strip() if ":" in dlg else ""
    if prefix:
        prefix_low = prefix.lower()
        for c in chars_by_id.values():
            if c.name and c.name.strip().lower() == prefix_low:
                return c.id
    hay = f"{dlg} {sc.visual_prompt or ''}"
    for c in chars_by_id.values():
        if c.name and len(c.name.strip()) >= 2 and c.name.strip() in hay:
            return c.id
    return None


def _resolve_locked_voice_profile(
    char_obj: SeriesCharacter | None,
    voices: dict[int, str],
    chars_by_id: dict[int, SeriesCharacter],
    sub_lang: str,
) -> tuple[str, str, str, str]:
    """Return `(voice_id, character_name, character_gender, character_role)` locked to the character's identity."""
    lang = "en" if str(sub_lang or "th").lower() == "en" else "th"
    has_google_series = any(str(v or "").startswith("google-") for v in voices.values())
    pref_family = "google" if has_google_series else "edge"
    if char_obj is not None:
        cid = char_obj.id
        gender = _infer_gender(char_obj)
        explicit_voice = (voices.get(cid) or char_obj.voice_id or "").strip()
        if explicit_voice:
            # Ensure language override still respects character gender
            if lang == "en" and explicit_voice.lower().startswith("th-"):
                voice_id = "en-US-GuyNeural" if gender == "male" else "en-US-JennyNeural"
            else:
                voice_id = explicit_voice
        else:
            voice_id = resolve_character_voice_id(char_obj, preferred_family=pref_family, lang=lang)
        return voice_id, (char_obj.name or "").strip(), gender, (char_obj.role_type or "").strip()
    fallback_voice = "google-kore" if (pref_family == "google" and lang == "th") else (
        "en-US-JennyNeural" if lang == "en" else "th-female-lead"
    )
    return fallback_voice, "", "female", ""


def _render_scenes(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        episode = job.episode
        series = episode.series
        all_scenes = sorted(episode.scenes, key=lambda s: s.scene_order)
        if not all_scenes:
            raise NonRetryableError("ตอนนี้ยังไม่มีฉากให้เรนเดอร์")
        # Workflow gate: only scenes approved by a human are sent to the video model.
        scenes = [s for s in all_scenes if getattr(s, "approval_status", "approved") == "approved"]
        for held in all_scenes:
            if held not in scenes:
                if held.status != "completed":
                    held.status = "pending"
                held.render_note = _PENDING_APPROVAL_NOTE
        db.commit()
        if job.target_scene_id and not any(s.id == job.target_scene_id for s in scenes):
            raise NonRetryableError("ฉากที่เลือกยังไม่ได้รับการอนุมัติ กรุณาอนุมัติฉากก่อนเรนเดอร์")
        if not scenes:
            raise NonRetryableError("ยังไม่มีฉากที่อนุมัติ กรุณาอนุมัติฉากก่อนเรนเดอร์ (หรือกด อนุมัติทั้งหมด)")
        secrets = {
            name: _user_secret(db, series.user_id, name)
            for name in ("openrouter", "ai_gateway", "elevenlabs", "gemini")
        }
        voices = {c.id: c.voice_id for c in series.characters}
        voices_names = {c.id: c.name for c in series.characters}
        appearances = {c.id: c.appearance_prompt for c in series.characters}
        ref_images = {
            c.id: Path(c.reference_image_path)
            for c in series.characters
            if c.reference_image_path and is_real_portrait(Path(c.reference_image_path))
        }
        chars_by_id = {c.id: c for c in series.characters}

        def _resolve_char_id(sc) -> int | None:
            return _resolve_scene_character_id(sc, chars_by_id)
        folder = settings.storage_path / f"series_{series.id}" / "episodes" / str(episode.id)
        total = len(scenes)
        actual = Decimal("0")
        sigs = _load_sigs(folder)
        run_mode = job.celery_task_id or ""
        from app.services.compute_router import (
            fetch_vast_status,
            load_compute_prefs,
            parse_render_aspect_mode,
            parse_render_task_id,
        )

        run_local, run_quality, job_backend_override = parse_render_task_id(run_mode)
        c_prefs = load_compute_prefs(series.user_id)
        aspect_mode = parse_render_aspect_mode(run_mode) if "#" in run_mode else str(c_prefs.get("aspect_mode") or "9:16")
        aspects_to_run = ["9:16", "16:9"] if aspect_mode == "both" else (["16:9"] if aspect_mode == "16:9" else ["9:16"])
        gen_aspect = aspects_to_run[0]
        effective_backend = job_backend_override or str(c_prefs.get("video_target") or c_prefs.get("backend") or "split")
        locked_video_model = str(c_prefs.get("video_model") or "ltx-2.5-22b")
        locked_tts_model = str(c_prefs.get("tts_model") or "eleven_multilingual_v2")
        locked_voice_target = str(c_prefs.get("voice_target") or "elevenlabs_v2")
        locked_keyframe = str(c_prefs.get("keyframe_engine") or "flux1-dev-pulid")
        locked_lipsync = str(c_prefs.get("lipsync_engine") or "latentsync")
        locked_upscale = str(c_prefs.get("upscale_engine") or "seedvr2")
        locked_upscale_res = str(c_prefs.get("upscale_res") or "1080p")
        colab_offload_on = bool(c_prefs.get("colab_offload", True))
        run_sub = load_episode_subtitle_style(series.id, episode.id)
        audio_cfg = load_episode_audio_settings(series.id, episode.id)
        sound_design_map = load_episode_sound_design(series.id, episode.id)
        try:
            from app.services.location_bible import list_locations as _list_locs
            from app.services.workflow_graph import compile_deterministic_prompt as _compile_prompt, load_workflow_graph as _load_wf

            _wf_locs = _list_locs(series.id)
            _wf_locs_map = {str(l.get("id")): l for l in _wf_locs}
            _wf_graph = _load_wf(series.id, episode.id, scenes, list(series.characters), _wf_locs)
            _wf_nodes = {int(n["scene_id"]): n for n in _wf_graph.get("nodes", [])}
        except Exception:
            _wf_locs_map = {}
            _wf_nodes = {}

        # Auto Sound Design pre-flight: fill missing scene entries in sound_design.json safely
        try:
            _sd_added = False
            for _sc_sd in scenes:
                if _sc_sd.id in sound_design_map:
                    continue
                _wf_sd_node = _wf_nodes.get(_sc_sd.id, {})
                _loc_sd_id = str(_wf_sd_node.get("location_id") or "")
                _loc_sd_obj = _wf_locs_map.get(_loc_sd_id) if _loc_sd_id else None
                _loc_sd_ctx = str((_loc_sd_obj or {}).get("prompt_anchor") or (_loc_sd_obj or {}).get("prompt") or (_loc_sd_obj or {}).get("description") or "").strip()
                _rec_sd = recommend_scene_sound_design(
                    dialogue=_sc_sd.dialogue_text or "",
                    visual_prompt=_sc_sd.visual_prompt or "",
                    location_context=_loc_sd_ctx,
                    camera_movement=_sc_sd.camera_movement or "",
                    scene_order=_sc_sd.scene_order,
                )
                save_scene_sound_design(
                    series.id,
                    episode.id,
                    _sc_sd.id,
                    ambience=_rec_sd["ambience"],
                    sfx1=_rec_sd["sfx1"],
                    sfx2=_rec_sd["sfx2"],
                    sfx_vol=_rec_sd["sfx_vol"],
                    amb_vol=_rec_sd["amb_vol"],
                )
                _sd_added = True
            if _sd_added:
                sound_design_map = load_episode_sound_design(series.id, episode.id)
        except Exception:
            pass

        # Determine if Split-Cluster Parallel mode (Colab + Vast.ai simultaneously) is available;
        # when Colab is offline while Vast.ai is online, route directly to Vast.ai A100 without waiting on Colab!
        split_parallel = False
        if effective_backend == "split" and not run_local and secrets.get("ai_gateway"):
            v_st = fetch_vast_status(secrets["ai_gateway"], force_refresh=True)
            v_on = bool(v_st.get("vast_online"))
            c_on = bool(v_st.get("colab_online"))
            if c_on and v_on and not job.target_scene_id and len(scenes) >= 2:
                split_parallel = True
            elif v_on and not c_on:
                effective_backend = "vast"
            elif c_on and not v_on:
                effective_backend = "colab"

        if split_parallel:
            for _cur_aspect in aspects_to_run:
                _is_sec = aspect_mode == "both" and _cur_aspect == "16:9"
                _render_scenes_split_cluster(
                    job_id=job_id,
                    series_id=series.id,
                    episode_id=episode.id,
                    episode_title=episode.title,
                    scene_ids=[s.id for s in scenes],
                    folder=folder,
                    sigs=sigs,
                    secrets=secrets,
                    voices=voices,
                    voices_names=voices_names,
                    appearances=appearances,
                    ref_images=ref_images,
                    chars_by_id=chars_by_id,
                    run_quality=run_quality,
                    run_sub=run_sub,
                    audio_cfg=audio_cfg,
                    sound_design_map=sound_design_map,
                    wf_nodes=_wf_nodes,
                    wf_locs_map=_wf_locs_map,
                    locked_video_model=locked_video_model,
                    locked_tts_model=locked_tts_model,
                    locked_voice_target=locked_voice_target,
                    locked_keyframe=locked_keyframe,
                    locked_lipsync=locked_lipsync,
                    locked_upscale=locked_upscale,
                    locked_upscale_res=locked_upscale_res,
                    colab_offload_on=colab_offload_on,
                    visual_style=series.visual_style or "",
                    gen_aspect=_cur_aspect,
                    is_secondary_aspect=_is_sec,
                )
            return

        _prev_end_state = ""
        episode_tts_provider = ""
        from concurrent.futures import ThreadPoolExecutor as _TPE

        prefetch_exec = _TPE(max_workers=1, thread_name_prefix="drama-prefetch")
        prefetch_futures: dict[int, object] = {}

        def _run_lookahead_prefetch(
            *,
            nxt_scene_id: int,
            nxt_order: int,
            nxt_dialogue: str,
            nxt_visual_prompt: str,
            nxt_resolved_cid: int | None,
            nxt_voice_id: str,
            nxt_char_name: str,
            nxt_char_gender: str,
            nxt_char_role: str,
            nxt_sample_p: Path | None,
            nxt_sample_txt: str,
            nxt_locked_prov: str,
            nxt_ref_path: Path | None,
            nxt_shot_beats: list[str],
            nxt_use_colab: bool,
        ) -> dict:
            """Prepare Scene N+1 TTS + 3-frame Storyboards in background while GPU renders Scene N."""
            res: dict = {"spoken": "", "sb_kfs": []}
            if _cancel_requested(job_id):
                return res
            nxt_audio = folder / f"scene_{nxt_order:02d}.mp3"
            if _existing_scene_audio_valid(nxt_audio):
                res["spoken"] = "cached-existing"
            else:
                try:
                    res["spoken"] = synthesize(
                        nxt_dialogue,
                        nxt_voice_id,
                        nxt_audio,
                        secrets.get("elevenlabs", ""),
                        ai_gateway_key=secrets.get("ai_gateway", ""),
                        ai_gateway_url=settings.ai_gateway_url,
                        google_key=secrets.get("gemini", ""),
                        voice_sample_path=nxt_sample_p if (nxt_sample_p and nxt_sample_p.is_file()) else None,
                        voice_ref_text=nxt_sample_txt,
                        tts_model=locked_tts_model,
                        voice_target=locked_voice_target,
                        character_name=nxt_char_name,
                        character_gender=nxt_char_gender,
                        character_role=nxt_char_role,
                        locked_provider=nxt_locked_prov,
                    )
                except Exception:
                    pass
            if _cancel_requested(job_id):
                return res
            if nxt_use_colab and secrets.get("ai_gateway"):
                try:
                    from app.services.storyboard_gen import ensure_scene_3frame_storyboards

                    res["sb_kfs"] = ensure_scene_3frame_storyboards(
                        series_id=series.id,
                        episode_id=episode.id,
                        scene_id=nxt_scene_id,
                        api_key=secrets.get("ai_gateway", ""),
                        prompt=nxt_visual_prompt,
                        aspect_ratio=gen_aspect,
                        reference_image_path=nxt_ref_path,
                        shot_plan=nxt_shot_beats,
                        target_frames=1,
                        force_regenerate=False,
                        enable_visual_qa=True,
                        dialogue_text=nxt_dialogue,
                        speaker_name=nxt_char_name,
                        cancel_check=lambda _j=job_id: _cancel_requested(_j),
                    )
                except Exception:
                    pass
            return res

        try:
         _total_passes = len(aspects_to_run) * total
         _pass_done = 0
         for _cur_aspect in aspects_to_run:
          gen_aspect = _cur_aspect
          _is_secondary_aspect = aspect_mode == "both" and _cur_aspect == "16:9"
          _prev_end_state = ""
          for index, scene in enumerate(scenes, start=1):
            _check_cancel(job_id, force=True)
            _pass_done += 1
            raw = folder / (f"scene_{scene.scene_order:02d}_16x9_raw.mp4" if gen_aspect == "16:9" else f"scene_{scene.scene_order:02d}_raw.mp4")
            voiced = folder / (f"scene_{scene.scene_order:02d}_16x9.mp4" if gen_aspect == "16:9" else f"scene_{scene.scene_order:02d}.mp4")
            audio = folder / f"scene_{scene.scene_order:02d}.mp3"
            sig_key = f"{scene.id}:16x9" if _is_secondary_aspect else str(scene.id)
            if job.target_scene_id and scene.id != job.target_scene_id:
                _existing_ok = voiced.exists() if _is_secondary_aspect else bool(scene.clip_path and Path(scene.clip_path).exists())
                if _existing_ok:
                    if not _is_secondary_aspect:
                        actual += scene.scene_cost_usd or 0
                    continue
            run_spec = VIDEO_PROVIDERS.get(scene.video_provider)
            run_colab = (not run_local) and (run_mode.startswith("colab-gpu") or (run_spec is not None and run_spec.key_provider == "ai_gateway"))
            kind = "preview" if run_local else ("colab" if run_colab else "remote")
            resolved_cid = _resolve_char_id(scene)
            sig = _scene_signature(
                scene, kind, run_quality,
                appearances.get(resolved_cid, ""),
                ref_images.get(resolved_cid),
                str(run_sub.get("language") or "th"),
                aspect_ratio=gen_aspect,
            )
            # reuse a finished clip when nothing about the scene changed (saves GPU time on re-render)
            _reuse_ok = (
                voiced.is_file() and voiced.stat().st_size > 1000
                if _is_secondary_aspect
                else bool(scene.status == "completed" and scene.clip_path and Path(scene.clip_path).exists())
            )
            if (
                not job.target_scene_id
                and _reuse_ok
                and sigs.get(sig_key) == sig
            ):
                if not _is_secondary_aspect:
                    actual += scene.scene_cost_usd or 0
                    scene.render_note = ("ใช้คลิปเดิม (ไม่มีการแก้ไข) · " + (scene.render_note or ""))[:255]
                progress = 30 + int(50 * _pass_done / max(1, _total_passes))
                job.progress_percent = progress
                db.commit()
                continue
            if not _is_secondary_aspect:
                scene.status = "generating"
                scene.render_note = "กำลังสังเคราะห์เสียงพากย์ (TTS)..."
            else:
                scene.render_note = (f"[16:9] กำลังเรนเดอร์คลิปแนวนอน..." )[:255]
            db.commit()
            local_only = run_local
            quality = run_quality
            spec = VIDEO_PROVIDERS.get(scene.video_provider)
            use_colab = (not local_only) and (run_mode.startswith("colab-gpu") or (spec is not None and spec.key_provider == "ai_gateway"))

            # Audio-First: check if Lookahead Prefetch already prepared TTS + Storyboard while previous scene ran on GPU!
            sub_style = load_episode_subtitle_style(series.id, episode.id)
            char_obj = chars_by_id.get(resolved_cid) if resolved_cid else None
            voice_id, char_name, char_gender, char_role = _resolve_locked_voice_profile(
                char_obj, voices, chars_by_id, str(sub_style.get("language") or "th")
            )
            sample_p = voice_sample_path_for(series.id, resolved_cid) if resolved_cid else None
            sample_txt = voice_sample_ref_text(series.id, resolved_cid) if resolved_cid else ""
            prefetched_res: dict | None = None
            pf_fut = prefetch_futures.pop(scene.id, None)
            if pf_fut is not None:
                try:
                    prefetched_res = pf_fut.result(timeout=180)
                except Exception:
                    prefetched_res = None
            if _existing_scene_audio_valid(audio):
                spoken = "cached-existing"
            elif (
                prefetched_res
                and str(prefetched_res.get("spoken") or "").startswith(("cached-existing", "edge-tts", "google", "gateway-", "elevenlabs"))
                and audio.is_file()
                and audio.stat().st_size > 0
            ):
                spoken = str(prefetched_res["spoken"])
            else:
                spoken = synthesize(
                    scene.dialogue_text or "",
                    voice_id,
                    audio,
                    secrets.get("elevenlabs", ""),
                    ai_gateway_key=secrets.get("ai_gateway", ""),
                    ai_gateway_url=settings.ai_gateway_url,
                    google_key=secrets.get("gemini", ""),
                    voice_sample_path=sample_p if (sample_p and sample_p.is_file()) else None,
                    voice_ref_text=sample_txt,
                    tts_model=locked_tts_model,
                    voice_target=locked_voice_target,
                    character_name=char_name,
                    character_gender=char_gender,
                    character_role=char_role,
                    locked_provider=episode_tts_provider,
                )
            voiced_ok = (
                spoken.startswith(("cached-existing", "edge-tts", "google", "gateway-", "elevenlabs"))
                and audio.is_file()
                and audio.stat().st_size > 0
            )
            if voiced_ok and not episode_tts_provider and not spoken.startswith(("edge-tts", "cached-existing")):
                episode_tts_provider = spoken
            _check_cancel(job_id, force=True)
            audio_dur = probe_duration(audio) if voiced_ok else 0.0
            if voiced_ok and audio_dur >= 1.2:
                # TTS-First Duration Lock: give +0.60s natural breath tail so expressive Google TTS never clips
                target_dur = max(2.5, min(30.0, round(audio_dur + 0.60, 2)))
            else:
                target_dur = max(2.5, min(30.0, float(scene.duration_sec or 4)))

            wf_node = _wf_nodes.get(scene.id, {})
            scene_prompt, combined_appearance, loc_prompt, shot_beats, effective_ref, ref_slot_used, char_portrait_ref = _prepare_scene_keyframe_and_context(
                series_id=series.id,
                episode_id=episode.id,
                folder=folder,
                scene=scene,
                resolved_cid=resolved_cid,
                char_obj=chars_by_id.get(resolved_cid) if resolved_cid else None,
                appearances=appearances,
                ref_images=ref_images,
                wf_node=wf_node,
                wf_locs_map=_wf_locs_map,
                spoken_tag=spoken,
                ai_gateway_key=secrets.get("ai_gateway", ""),
                prev_end_state=_prev_end_state,
                visual_style=series.visual_style or "",
                aspect_ratio=gen_aspect,
                on_note=lambda msg, _s=scene: _update_scene_note(db, _s, msg),
            )
            use_chain = bool(audio_cfg.get("chain_frames", True)) and wf_node.get("transition_to_next", "last_frame_chain") == "last_frame_chain"
            scene_backend = "auto"
            if local_only:
                ok, note = False, "พรีวิวในเครื่อง ไม่ได้เรียก API"
            elif use_colab:
                from app.services.video_providers import resolve_provider_routing

                sc_bk_hint, sc_model_hint = resolve_provider_routing(scene.video_provider)
                scene_backend = effective_backend if job_backend_override else (effective_backend or sc_bk_hint or "split")
                if quality in ("tela_h3_ref2va", "rtx4090_48gb_cinema"):
                    scene_video_model = "tela-minimax-h3-ref2va"
                elif quality == "tela_h3_fl2va":
                    scene_video_model = "tela-minimax-h3-fl2va"
                else:
                    scene_video_model = sc_model_hint if (scene.video_provider in ("vast_wan_22", "colab_l4") and not job_backend_override) else locked_video_model
                eff_lipsync_eng = (locked_lipsync if locked_lipsync != "off" else "latentsync") if (locked_lipsync != "off" or audio_cfg.get("lip_sync", False)) else "off"
                from app.services.storyboard_gen import ensure_scene_3frame_storyboards
                _already_fresh_sb = bool(prefetched_res and prefetched_res.get("sb_kfs"))
                sb_kfs = ensure_scene_3frame_storyboards(
                    series_id=series.id,
                    episode_id=episode.id,
                    scene_id=scene.id,
                    api_key=secrets.get("ai_gateway", ""),
                    prompt=scene_prompt,
                    aspect_ratio=gen_aspect,
                    reference_image_path=char_portrait_ref or effective_ref,
                    shot_plan=shot_beats,
                    target_frames=1,
                    force_regenerate=False,
                    enable_visual_qa=True,
                    dialogue_text=scene.dialogue_text or "",
                    speaker_name=char_name,
                    location_context=loc_prompt,
                    on_progress=lambda msg, _s=scene: _update_scene_note(db, _s, msg),
                    cancel_check=lambda _j=job_id: _cancel_requested(_j),
                )
                if sb_kfs:
                    effective_ref = sb_kfs[0]
                if len(sb_kfs) <= 1:
                    use_chain = True
                # Lookahead Prefetch: prepare Scene N+1 TTS + 3-frame Storyboard while GPU renders Scene N!
                if not _is_secondary_aspect and not job.target_scene_id and index < len(scenes):
                    nxt_sc = scenes[index]
                    if nxt_sc.id not in prefetch_futures and nxt_sc.status != "completed":
                        nxt_cid = _resolve_char_id(nxt_sc)
                        nxt_char_obj = chars_by_id.get(nxt_cid) if nxt_cid else None
                        nxt_vid, nxt_cname, nxt_cgen, nxt_crole = _resolve_locked_voice_profile(
                            nxt_char_obj, voices, chars_by_id, str(sub_style.get("language") or "th")
                        )
                        nxt_sp = voice_sample_path_for(series.id, nxt_cid) if nxt_cid else None
                        nxt_stxt = voice_sample_ref_text(series.id, nxt_cid) if nxt_cid else ""
                        nxt_wf = _wf_nodes.get(nxt_sc.id, {})
                        nxt_beats = [str(b) for b in (nxt_wf.get("shot_beats") or []) if str(b).strip()]
                        nxt_loc_id = str(nxt_wf.get("location_id") or "")
                        nxt_loc_obj = _wf_locs_map.get(nxt_loc_id) if nxt_loc_id else None
                        nxt_loc_txt = str((nxt_loc_obj or {}).get("prompt_anchor") or (nxt_loc_obj or {}).get("description") or "").strip()
                        nxt_app_txt = str(appearances.get(nxt_cid, "") or "").strip() if nxt_cid else ""
                        nxt_rich_prompt = " ".join(
                            part for part in (
                                (nxt_sc.visual_prompt or "").strip(),
                                f"Location: {nxt_loc_txt}." if nxt_loc_txt else "",
                                f"Character ({nxt_cname}): {nxt_app_txt}." if (nxt_cname and nxt_app_txt) else "",
                                f"Visual style: {series.visual_style}." if (series.visual_style or "").strip() else "",
                            ) if part
                        )
                        prefetch_futures[nxt_sc.id] = prefetch_exec.submit(
                            _run_lookahead_prefetch,
                            nxt_scene_id=nxt_sc.id,
                            nxt_order=nxt_sc.scene_order,
                            nxt_dialogue=nxt_sc.dialogue_text or "",
                            nxt_visual_prompt=nxt_rich_prompt or (nxt_sc.visual_prompt or ""),
                            nxt_resolved_cid=nxt_cid,
                            nxt_voice_id=nxt_vid,
                            nxt_char_name=nxt_cname,
                            nxt_char_gender=nxt_cgen,
                            nxt_char_role=nxt_crole,
                            nxt_sample_p=nxt_sp,
                            nxt_sample_txt=nxt_stxt,
                            nxt_locked_prov=episode_tts_provider,
                            nxt_ref_path=ref_images.get(nxt_cid) if nxt_cid else None,
                            nxt_shot_beats=nxt_beats,
                            nxt_use_colab=use_colab,
                        )
                ok, note = try_generate_colab_video(
                    api_key=secrets.get("ai_gateway", ""),
                    cancel_check=lambda _j=job_id: _cancel_requested(_j),
                    prompt=scene_prompt,
                    duration_sec=target_dur,
                    destination=raw,
                    appearance_notes=combined_appearance,
                    dialogue_context=scene.dialogue_text or "",
                    location_context=loc_prompt,
                    shot_plan=shot_beats,
                    reference_image_path=effective_ref,
                    character_portrait_path=char_portrait_ref,
                    shot_keyframes=sb_kfs,
                    aspect_ratio=gen_aspect,
                    quality=quality,
                    seed_key=f"s{series.id}-e{episode.id}-c{scene.id}",
                    on_progress=lambda msg, _s=scene: _update_scene_note(db, _s, msg),
                    chain_frames=use_chain,
                    target_backend=scene_backend,
                    video_model=scene_video_model,
                    keyframe_engine=locked_keyframe,
                    lipsync_engine=eff_lipsync_eng,
                    upscale_engine=locked_upscale,
                    upscale_res=locked_upscale_res,
                    visual_style=series.visual_style or "",
                )
                if ok and ref_slot_used:
                    used_ref_tag = (
                        f"portrait:{ref_slot_used.split('+', 1)[-1]}"
                        if (quality in ("tela_h3_ref2va", "rtx4090_48gb_cinema") and char_portrait_ref is not None and char_portrait_ref.is_file())
                        else ref_slot_used
                    )
                    note = f"{note} · ref:{used_ref_tag}"
            else:
                key = secrets.get(spec.key_provider if spec else "", "")
                ok, note = try_download_remote(
                    provider=scene.video_provider,
                    api_key=key,
                    prompt=scene_prompt,
                    duration_sec=int(round(target_dur)),
                    destination=raw,
                    aspect_ratio=gen_aspect,
                )
            _prev_end_state = str(wf_node.get("end_state") or "") if wf_node.get("transition_to_next") == "last_frame_chain" else ""
            _check_cancel(job_id, force=True)
            if not ok:
                spk_cid = scene.speaker_character_id or resolved_cid
                speaker_name = voices_names.get(spk_cid, "") if spk_cid else ""
                render_animatic(
                    raw,
                    max(1, int(round(target_dur))),
                    scene.scene_order,
                    episode.title,
                    speaker_name,
                    scene.dialogue_text or "",
                    aspect_ratio=gen_aspect,
                )
                if not _is_secondary_aspect:
                    scene.scene_cost_usd = Decimal("0")
            elif use_colab:
                if not _is_secondary_aspect:
                    scene.scene_cost_usd = Decimal("0")
            else:
                if not _is_secondary_aspect:
                    actual += scene.scene_cost_usd or 0
            # Archive previous clip before overwriting so user can roll back
            if not _is_secondary_aspect and voiced.is_file():
                archive_clip_version(series.id, episode.id, scene.id, voiced)
            pic_src = raw
            need_lipsync = ok and (locked_lipsync != "off" or audio_cfg.get("lip_sync", False)) and voiced_ok and not local_only and secrets.get("ai_gateway")
            need_4k_upscale = ok and (locked_upscale != "off" and str(locked_upscale_res).lower() == "4k") and not local_only and secrets.get("ai_gateway")
            if need_lipsync or need_4k_upscale:
                import base64 as _b64
                import httpx as _hx

                mix_voice(raw, audio if voiced_ok else None, voiced)
                if need_lipsync:
                    lip_eng = locked_lipsync if locked_lipsync != "off" else "latentsync"
                    _update_scene_note(db, scene, f"กำลังทำ Lip-Sync ปากตรงเสียง ({lip_eng})...")
                    ls_ok, ls_engine, ls_err = try_lip_sync_via_gateway(
                        api_key=secrets["ai_gateway"],
                        video_path=voiced,
                        audio_path=audio,
                        destination=voiced,
                        engine=lip_eng,
                        target_backend=scene_backend,
                        cancel_check=lambda _j=job_id: _cancel_requested(_j),
                    )
                    if ls_ok:
                        pic_src = voiced
                        note = f"{note} · {ls_engine}"
                    else:
                        note = f"{note} · lip-sync:skip({ls_err[:36]})"
                if need_4k_upscale:
                    _check_cancel(job_id, force=True)
                    try:
                        _ur = _hx.post(
                            f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/upscale",
                            headers={"Authorization": f"Bearer {secrets['ai_gateway'].strip()}"},
                            json={
                                "video_base64": _b64.b64encode(voiced.read_bytes()).decode("ascii"),
                                "engine": locked_upscale,
                                "target_res": locked_upscale_res,
                                "target_backend": scene_backend,
                            },
                            timeout=600,
                        )
                        if _ur.status_code == 200:
                            _ud = _ur.json() or {}
                            if _ud.get("applied") and _ud.get("video_base64"):
                                _up_bytes = _b64.b64decode(_ud["video_base64"])
                                if len(_up_bytes) > 1000:
                                    _up_tmp = voiced.with_suffix(".up4k.mp4")
                                    _up_tmp.write_bytes(_up_bytes)
                                    _src_dur = probe_duration(voiced)
                                    _up_dur = probe_duration(_up_tmp)
                                    if _up_dur >= max(0.5, _src_dur * 0.72):
                                        _up_tmp.replace(voiced)
                                        pic_src = voiced
                                        note = f"{note} · {locked_upscale} {locked_upscale_res}"
                                    else:
                                        _up_tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
            _check_cancel(job_id)
            if not local_only:
                scape = resolve_scene_soundscape(
                    dialogue=scene.dialogue_text or "",
                    visual_prompt=scene_prompt,
                    location_context=loc_prompt,
                    shot_plan_text=" ".join(shot_beats),
                    episode_audio_cfg=audio_cfg,
                    scene_override=sound_design_map.get(scene.id),
                )
                ok_sc, sc_tag = mix_scene_soundscape(
                    video_source=pic_src,
                    voice_path=audio if voiced_ok else None,
                    destination=voiced,
                    ambience_key=scape["ambience"],
                    sfx_cues=scape["sfx_cues"],
                    ambience_volume=scape["amb_vol"],
                    sfx_volume=scape["sfx_vol"],
                )
                if ok_sc and sc_tag and "ใช้เสียงเดิม" not in sc_tag and "ผสมเสียงพากย์" not in sc_tag:
                    note = f"{note} · {sc_tag}"
            else:
                mix_voice(raw, audio if voiced_ok else None, voiced)
            _is_16x9_clip = voiced.name.endswith("_16x9.mp4")
            _primary_9x16_path = voiced.parent / f"scene_{scene.scene_order:02d}.mp4"
            _keep_primary_9x16 = _is_16x9_clip and (
                _primary_9x16_path.is_file() or (scene.clip_path and not str(scene.clip_path).endswith("_16x9.mp4"))
            )
            if not _is_secondary_aspect and not _is_16x9_clip:
                scene.clip_path = str(voiced)
                scene.audio_path = str(audio) if voiced_ok else None
                voice_label = "ใช้เสียงเดิมที่เจนไว้" if spoken == "cached-existing" else voice_display_label(spoken, voice_id)
                scene.render_note = f"{note} · {voice_label}".strip(" ·")[:255]
                scene.status = "completed"
            elif ok:
                if "+16:9" not in (scene.render_note or ""):
                    scene.render_note = ((scene.render_note or "") + " · +16:9")[:255]
                if _keep_primary_9x16 and _primary_9x16_path.is_file():
                    scene.clip_path = str(_primary_9x16_path)
                    scene.status = "completed"
            # Only cache scene signature when GPU render succeeded (or explicit local preview);
            # NEVER cache fallback animatic clips after a GPU error or future renders will skip GPU!
            if ok or local_only:
                sigs[sig_key] = sig
            else:
                sigs.pop(sig_key, None)
            _save_sigs(folder, sigs)
            progress = 30 + int(50 * _pass_done / max(1, _total_passes))
            db.refresh(job)
            if job.current_step in _CANCEL_STEPS:
                db.commit()
                raise JobCancelled(_CANCEL_NOTE)
            job.current_step = "tts_audio" if _pass_done == _total_passes else "video_scenes"
            job.progress_percent = progress
            db.commit()
        finally:
            prefetch_exec.shutdown(wait=False, cancel_futures=True)
        episode.actual_cost_usd = actual
        db.commit()
    finally:
        db.close()


def _update_scene_note(db: Session, scene: EpisodeScene, note: str) -> None:
    try:
        scene.render_note = str(note or "")[:255]
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _update_scene_note_by_id(scene_id: int, note: str) -> None:
    db = SessionLocal()
    try:
        sc = db.get(EpisodeScene, scene_id)
        if sc is not None:
            sc.render_note = str(note or "")[:255]
            db.commit()
    except Exception:
        pass
    finally:
        db.close()


def _render_scenes_split_cluster(
    *,
    job_id: int,
    series_id: int,
    episode_id: int,
    episode_title: str,
    scene_ids: list[int],
    folder: Path,
    sigs: dict[str, str],
    secrets: dict[str, str],
    voices: dict[int, str],
    voices_names: dict[int, str],
    appearances: dict[int, str],
    ref_images: dict[int, Path],
    chars_by_id: dict[int, SeriesCharacter],
    run_quality: str,
    run_sub: dict,
    audio_cfg: dict,
    wf_nodes: dict,
    wf_locs_map: dict,
    locked_video_model: str,
    sound_design_map: dict | None = None,
    locked_tts_model: str = "eleven_multilingual_v2",
    locked_voice_target: str = "elevenlabs_v2",
    locked_keyframe: str = "flux1-dev-pulid",
    locked_lipsync: str = "latentsync",
    locked_upscale: str = "seedvr2",
    locked_upscale_res: str = "1080p",
    colab_offload_on: bool = True,
    visual_style: str = "",
    gen_aspect: str = "9:16",
    is_secondary_aspect: bool = False,
) -> None:
    """Vast.ai Primary (Hero/Dialogue + Lip-Sync + SeedVR2) + Colab Pro+ Helper (B-roll/Establishing Offload + Work-Stealing)."""
    from app.services.compute_router import classify_scene_server

    total = len(scene_ids)
    vast_q: _queue.Queue[int] = _queue.Queue()
    colab_q: _queue.Queue[int] = _queue.Queue()
    _init_db = SessionLocal()
    try:
        for sid in scene_ids:
            sc = _init_db.get(EpisodeScene, sid)
            if sc is None:
                continue
            if colab_offload_on:
                sc_cid = _resolve_scene_character_id(sc, chars_by_id)
                tgt, _rsn = classify_scene_server(
                    visual_prompt=sc.visual_prompt or "",
                    dialogue_text=sc.dialogue_text or "",
                    camera_movement=sc.camera_movement or "",
                    has_character_ref=bool(sc_cid and sc_cid in ref_images),
                )
            else:
                tgt = "vast"
            if tgt == "colab":
                colab_q.put(sid)
            else:
                vast_q.put(sid)
    finally:
        _init_db.close()

    state_lock = threading.Lock()
    done_count = [0]
    first_err: list[BaseException] = []
    episode_tts_provider_box = [""]

    def _resolve_cid(sc: EpisodeScene) -> int | None:
        return _resolve_scene_character_id(sc, chars_by_id)

    def _worker(pinned_backend: str) -> None:
        tok = cancel_registry.attach_thread(job_id)
        try:
            _worker_inner(pinned_backend)
        finally:
            cancel_registry.detach_thread(tok)

    def _worker_inner(pinned_backend: str) -> None:
        srv_tag = "Vast.ai" if pinned_backend == "vast" else "Colab"
        my_q = vast_q if pinned_backend == "vast" else colab_q
        other_q = colab_q if pinned_backend == "vast" else vast_q
        while True:
            if first_err or _cancel_requested(job_id, force=True):
                return
            try:
                sid = my_q.get_nowait()
            except _queue.Empty:
                try:
                    sid = other_q.get_nowait()
                except _queue.Empty:
                    return
            db = SessionLocal()
            try:
                scene = db.get(EpisodeScene, sid)
                if scene is None:
                    continue
                resolved_cid = _resolve_cid(scene)
                sig_key = f"{scene.id}:16x9" if is_secondary_aspect else str(scene.id)
                raw = folder / (f"scene_{scene.scene_order:02d}_16x9_raw.mp4" if gen_aspect == "16:9" else f"scene_{scene.scene_order:02d}_raw.mp4")
                voiced = folder / (f"scene_{scene.scene_order:02d}_16x9.mp4" if gen_aspect == "16:9" else f"scene_{scene.scene_order:02d}.mp4")
                audio = folder / f"scene_{scene.scene_order:02d}.mp3"
                sig = _scene_signature(
                    scene, "colab", run_quality,
                    appearances.get(resolved_cid, ""),
                    ref_images.get(resolved_cid),
                    str(run_sub.get("language") or "th"),
                    aspect_ratio=gen_aspect,
                )
                with state_lock:
                    cached_sig = sigs.get(sig_key)
                _clip_cached_ok = (
                    voiced.is_file() and voiced.stat().st_size > 1000
                    if is_secondary_aspect
                    else bool(scene.status == "completed" and scene.clip_path and Path(scene.clip_path).exists())
                )
                if _clip_cached_ok and cached_sig == sig:
                    if not is_secondary_aspect:
                        scene.render_note = (f"[{srv_tag}] ใช้คลิปเดิม · " + (scene.render_note or ""))[:255]
                        db.commit()
                else:
                    eff_video_model = (
                        "tela-minimax-h3-ref2va"
                        if run_quality in ("tela_h3_ref2va", "rtx4090_48gb_cinema")
                        else ("tela-minimax-h3-fl2va" if run_quality == "tela_h3_fl2va" else locked_video_model)
                    )
                    if not is_secondary_aspect:
                        scene.status = "generating"
                        scene.render_note = f"[{srv_tag}] กำลังเริ่ม ({eff_video_model})"[:255]
                        db.commit()
                    else:
                        scene.render_note = f"[{srv_tag}] กำลังเรนเดอร์ 16:9 ({eff_video_model})"[:255]
                        db.commit()

                    char_obj = chars_by_id.get(resolved_cid) if resolved_cid else None
                    voice_id, char_name, char_gender, char_role = _resolve_locked_voice_profile(
                        char_obj, voices, chars_by_id, str(run_sub.get("language") or "th")
                    )
                    sample_p = voice_sample_path_for(series_id, resolved_cid) if resolved_cid else None
                    sample_txt = voice_sample_ref_text(series_id, resolved_cid) if resolved_cid else ""
                    with state_lock:
                        cur_locked_prov = episode_tts_provider_box[0]
                    if _existing_scene_audio_valid(audio):
                        spoken = "cached-existing"
                    else:
                        spoken = synthesize(
                            scene.dialogue_text or "",
                            voice_id,
                            audio,
                            secrets.get("elevenlabs", ""),
                            ai_gateway_key=secrets.get("ai_gateway", ""),
                            ai_gateway_url=settings.ai_gateway_url,
                            google_key=secrets.get("gemini", ""),
                            voice_sample_path=sample_p if (sample_p and sample_p.is_file()) else None,
                            voice_ref_text=sample_txt,
                            tts_model=locked_tts_model,
                            voice_target=locked_voice_target,
                            character_name=char_name,
                            character_gender=char_gender,
                            character_role=char_role,
                            locked_provider=cur_locked_prov,
                        )
                    voiced_ok = (
                        spoken.startswith(("cached-existing", "edge-tts", "google", "gateway-", "elevenlabs"))
                        and audio.is_file()
                        and audio.stat().st_size > 0
                    )
                    if voiced_ok and not spoken.startswith(("edge-tts", "cached-existing")):
                        with state_lock:
                            if not episode_tts_provider_box[0]:
                                episode_tts_provider_box[0] = spoken
                    _check_cancel(job_id, force=True)
                    audio_dur = probe_duration(audio) if voiced_ok else 0.0
                    if voiced_ok and audio_dur >= 1.2:
                        target_dur = max(2.5, min(30.0, round(audio_dur + 0.35, 2)))
                    else:
                        target_dur = max(2.5, min(30.0, float(scene.duration_sec or 4)))

                    wf_node = wf_nodes.get(scene.id, {})
                    scene_prompt, combined_appearance, loc_prompt, shot_beats, effective_ref, ref_slot_used, char_portrait_ref = _prepare_scene_keyframe_and_context(
                        series_id=series_id,
                        episode_id=episode_id,
                        folder=folder,
                        scene=scene,
                        resolved_cid=resolved_cid,
                        char_obj=chars_by_id.get(resolved_cid) if resolved_cid else None,
                        appearances=appearances,
                        ref_images=ref_images,
                        wf_node=wf_node,
                        wf_locs_map=wf_locs_map,
                        spoken_tag=spoken,
                        ai_gateway_key=secrets.get("ai_gateway", ""),
                        visual_style=visual_style,
                        aspect_ratio=gen_aspect,
                        on_note=lambda msg, _sid=sid, _tag=srv_tag: _update_scene_note_by_id(_sid, f"[{_tag}] {msg}"),
                    )
                    use_chain = bool(audio_cfg.get("chain_frames", True)) and wf_node.get("transition_to_next", "last_frame_chain") == "last_frame_chain"
                    eff_lipsync_eng = (locked_lipsync if locked_lipsync != "off" else "latentsync") if (locked_lipsync != "off" or audio_cfg.get("lip_sync", False)) else "off"
                    from app.services.storyboard_gen import ensure_scene_3frame_storyboards
                    sb_kfs = ensure_scene_3frame_storyboards(
                        series_id=series_id,
                        episode_id=episode_id,
                        scene_id=scene.id,
                        api_key=secrets.get("ai_gateway", ""),
                        prompt=scene_prompt,
                        aspect_ratio=gen_aspect,
                        reference_image_path=char_portrait_ref or effective_ref,
                        shot_plan=shot_beats,
                        target_frames=1,
                        force_regenerate=False,
                        enable_visual_qa=True,
                        dialogue_text=scene.dialogue_text or "",
                        speaker_name=char_name,
                        location_context=loc_prompt,
                        on_progress=lambda msg, _sid=sid, _tag=srv_tag: _update_scene_note_by_id(_sid, f"[{_tag}] {msg}"),
                        cancel_check=lambda _j=job_id: _cancel_requested(_j),
                    )
                    if sb_kfs:
                        effective_ref = sb_kfs[0]
                    if len(sb_kfs) <= 1:
                        use_chain = True
                    ok, note = try_generate_colab_video(
                        api_key=secrets.get("ai_gateway", ""),
                        cancel_check=lambda _j=job_id: _cancel_requested(_j),
                        prompt=scene_prompt,
                        duration_sec=target_dur,
                        destination=raw,
                        appearance_notes=combined_appearance,
                        dialogue_context=scene.dialogue_text or "",
                        location_context=loc_prompt,
                        shot_plan=shot_beats,
                        reference_image_path=effective_ref,
                        character_portrait_path=char_portrait_ref,
                        shot_keyframes=sb_kfs,
                        aspect_ratio=gen_aspect,
                        quality=run_quality,
                        seed_key=f"s{series_id}-e{episode_id}-c{scene.id}",
                        on_progress=lambda msg, _sid=sid, _tag=srv_tag: _update_scene_note_by_id(_sid, f"[{_tag}] {msg}"),
                        chain_frames=use_chain,
                        target_backend=pinned_backend,
                        video_model=eff_video_model,
                        keyframe_engine=locked_keyframe,
                        lipsync_engine=eff_lipsync_eng,
                        upscale_engine=locked_upscale if pinned_backend == "vast" else "off",
                        upscale_res=locked_upscale_res,
                        visual_style=visual_style,
                    )
                    if not ok and pinned_backend == "colab" and "ออฟไลน์" in note:
                        _update_scene_note_by_id(sid, "[Colab->Vast.ai] Colab ออฟไลน์ กำลังสลับไปเรนเดอร์บน Vast.ai...")
                        ok, note = try_generate_colab_video(
                            api_key=secrets.get("ai_gateway", ""),
                            cancel_check=lambda _j=job_id: _cancel_requested(_j),
                            prompt=scene_prompt,
                            duration_sec=target_dur,
                            destination=raw,
                            appearance_notes=combined_appearance,
                            dialogue_context=scene.dialogue_text or "",
                            location_context=loc_prompt,
                            shot_plan=shot_beats,
                            reference_image_path=effective_ref,
                            character_portrait_path=char_portrait_ref,
                            shot_keyframes=sb_kfs,
                            aspect_ratio=gen_aspect,
                            quality=run_quality,
                            seed_key=f"s{series_id}-e{episode_id}-c{scene.id}",
                            on_progress=lambda msg, _sid=sid: _update_scene_note_by_id(_sid, f"[Vast.ai] {msg}"),
                            chain_frames=use_chain,
                            target_backend="vast",
                            video_model=eff_video_model,
                            keyframe_engine=locked_keyframe,
                            lipsync_engine=eff_lipsync_eng,
                            upscale_engine=locked_upscale,
                            upscale_res=locked_upscale_res,
                            visual_style=visual_style,
                        )
                    if ok and ref_slot_used:
                        used_ref_tag = (
                            f"portrait:{ref_slot_used.split('+', 1)[-1]}"
                            if (run_quality in ("tela_h3_ref2va", "rtx4090_48gb_cinema") and char_portrait_ref is not None and char_portrait_ref.is_file())
                            else ref_slot_used
                        )
                        note = f"[{srv_tag} · {eff_video_model}] {note} · ref:{used_ref_tag}"
                    elif ok:
                        note = f"[{srv_tag} · {eff_video_model}] {note}"
                    _check_cancel(job_id, force=True)
                    if not ok:
                        spk_cid = scene.speaker_character_id or resolved_cid
                        speaker_name = voices_names.get(spk_cid, "") if spk_cid else ""
                        render_animatic(raw, max(1, int(round(target_dur))), scene.scene_order, episode_title, speaker_name, scene.dialogue_text or "", aspect_ratio=gen_aspect)
                    if not is_secondary_aspect and voiced.is_file():
                        archive_clip_version(series_id, episode_id, scene.id, voiced)
                    pic_src = raw
                    need_lipsync = ok and (locked_lipsync != "off" or audio_cfg.get("lip_sync", False)) and voiced_ok and secrets.get("ai_gateway")
                    need_4k_upscale = ok and (locked_upscale != "off" and str(locked_upscale_res).lower() == "4k") and secrets.get("ai_gateway")
                    if need_lipsync or need_4k_upscale:
                        import base64 as _b64
                        import httpx as _hx

                        mix_voice(raw, audio if voiced_ok else None, voiced)
                        if need_lipsync:
                            lip_eng = locked_lipsync if locked_lipsync != "off" else "latentsync"
                            _update_scene_note_by_id(sid, f"[{srv_tag}] กำลังทำ Lip-Sync ปากตรงเสียง ({lip_eng})...")
                            ls_ok, ls_engine, ls_err = try_lip_sync_via_gateway(
                                api_key=secrets["ai_gateway"],
                                video_path=voiced,
                                audio_path=audio,
                                destination=voiced,
                                engine=lip_eng,
                                target_backend=pinned_backend,
                                cancel_check=lambda _j=job_id: _cancel_requested(_j),
                            )
                            if ls_ok:
                                pic_src = voiced
                                note = f"{note} · {ls_engine}"
                            else:
                                note = f"{note} · lip-sync:skip({ls_err[:36]})"
                        if need_4k_upscale:
                            _check_cancel(job_id, force=True)
                            try:
                                _ur = _hx.post(
                                    f"{settings.ai_gateway_url.rstrip('/')}/v1/videos/upscale",
                                    headers={"Authorization": f"Bearer {secrets['ai_gateway'].strip()}"},
                                    json={
                                        "video_base64": _b64.b64encode(voiced.read_bytes()).decode("ascii"),
                                        "engine": locked_upscale,
                                        "target_res": locked_upscale_res,
                                        "target_backend": pinned_backend,
                                    },
                                    timeout=600,
                                )
                                if _ur.status_code == 200:
                                    _ud = _ur.json() or {}
                                    if _ud.get("applied") and _ud.get("video_base64"):
                                        _up_bytes = _b64.b64decode(_ud["video_base64"])
                                        if len(_up_bytes) > 1000:
                                            _up_tmp = voiced.with_suffix(".up4k.mp4")
                                            _up_tmp.write_bytes(_up_bytes)
                                            _src_dur = probe_duration(voiced)
                                            _up_dur = probe_duration(_up_tmp)
                                            if _up_dur >= max(0.5, _src_dur * 0.72):
                                                _up_tmp.replace(voiced)
                                                pic_src = voiced
                                                note = f"{note} · {locked_upscale} {locked_upscale_res}"
                                            else:
                                                _up_tmp.unlink(missing_ok=True)
                            except Exception:
                                pass
                    _check_cancel(job_id)
                    scape = resolve_scene_soundscape(
                        dialogue=scene.dialogue_text or "",
                        visual_prompt=scene_prompt,
                        location_context=loc_prompt,
                        shot_plan_text=" ".join(shot_beats),
                        episode_audio_cfg=audio_cfg,
                        scene_override=(sound_design_map or {}).get(scene.id),
                    )
                    ok_sc, sc_tag = mix_scene_soundscape(
                        video_source=pic_src,
                        voice_path=audio if voiced_ok else None,
                        destination=voiced,
                        ambience_key=scape["ambience"],
                        sfx_cues=scape["sfx_cues"],
                        ambience_volume=scape["amb_vol"],
                        sfx_volume=scape["sfx_vol"],
                    )
                    if ok_sc and sc_tag and "ใช้เสียงเดิม" not in sc_tag and "ผสมเสียงพากย์" not in sc_tag:
                        note = f"{note} · {sc_tag}"
                    _is_16x9_clip = voiced.name.endswith("_16x9.mp4")
                    _primary_9x16_path = voiced.parent / f"scene_{scene.scene_order:02d}.mp4"
                    _keep_primary_9x16 = _is_16x9_clip and (
                        _primary_9x16_path.is_file() or (scene.clip_path and not str(scene.clip_path).endswith("_16x9.mp4"))
                    )
                    if not is_secondary_aspect and not _is_16x9_clip:
                        scene.clip_path = str(voiced)
                        scene.audio_path = str(audio) if voiced_ok else None
                        scene.scene_cost_usd = Decimal("0")
                        voice_label = "ใช้เสียงเดิมที่เจนไว้" if spoken == "cached-existing" else voice_display_label(spoken, voice_id)
                        scene.render_note = f"{note} · {voice_label}".strip(" ·")[:255]
                        scene.status = "completed"
                    elif ok:
                        if "+16:9" not in (scene.render_note or ""):
                            scene.render_note = ((scene.render_note or "") + " · +16:9")[:255]
                        if _keep_primary_9x16 and _primary_9x16_path.is_file():
                            scene.clip_path = str(_primary_9x16_path)
                            scene.status = "completed"
                    db.commit()
                    with state_lock:
                        if ok:
                            sigs[sig_key] = sig
                        else:
                            sigs.pop(sig_key, None)
                        _save_sigs(folder, sigs)

                with state_lock:
                    done_count[0] += 1
                    prog = 30 + int(50 * done_count[0] / total)
                    step_name = "tts_audio" if done_count[0] == total else "video_scenes"
                jdb = SessionLocal()
                try:
                    jrow = jdb.get(RenderJob, job_id)
                    if jrow is not None:
                        if jrow.current_step in _CANCEL_STEPS:
                            raise JobCancelled(_CANCEL_NOTE)
                        jrow.current_step = step_name
                        jrow.progress_percent = prog
                        jdb.commit()
                finally:
                    jdb.close()
            except BaseException as exc:
                with state_lock:
                    if not first_err:
                        first_err.append(exc)
                return
            finally:
                db.close()

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"cluster-ep{episode_id}") as ex:
        f_vast = ex.submit(_worker, "vast")
        f_colab = ex.submit(_worker, "colab")
        f_vast.result()
        f_colab.result()
    if first_err:
        raise first_err[0]


def _local_preview_note(note: str) -> bool:
    return "พรีวิวในเครื่อง" in note or note.startswith("ยังไม่มี")


def _merge(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        episode = job.episode
        scenes = [
            s
            for s in sorted(episode.scenes, key=lambda s: s.scene_order)
            if getattr(s, "approval_status", "approved") == "approved"
        ]
        from app.services.compute_router import load_compute_prefs, parse_render_aspect_mode
        from app.services.nas_storage import ensure_local_file

        root = settings.storage_path.resolve()
        clips = []
        for s in scenes:
            if not s.clip_path:
                continue
            cp = Path(s.clip_path)
            if not cp.is_file():
                try:
                    rel_cp = cp.resolve().relative_to(root).as_posix()
                    ensure_local_file(rel_cp, cp)
                except Exception:
                    pass
            if cp.is_file():
                clips.append(cp)
        if not scenes or len(clips) != len(scenes):
            raise RuntimeError("คลิปบางฉากยังไม่พร้อม")
        folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
        master = folder / "final_9x16.mp4"
        out_4_5 = folder / "final_4x5.mp4"
        out_16_9 = folder / "final_16x9.mp4"
        sub_style = load_episode_subtitle_style(episode.series_id, episode.id)
        local_preview = all(_local_preview_note(s.render_note or "") for s in scenes)
        burn_subs = bool(sub_style.get("enabled", True)) and not local_preview
        wm_path = settings.storage_path / f"series_{episode.series_id}" / "channel_logo.png"
        if not wm_path.is_file():
            try:
                rel_wm = wm_path.resolve().relative_to(root).as_posix()
                ensure_local_file(rel_wm, wm_path)
            except Exception:
                pass
        if not wm_path.is_file():
            default_wm = Path(__file__).resolve().parent.parent / "static" / "img" / "logo-watermark.png"
            if default_wm.is_file():
                wm_path = default_wm

        raw_tid = job.celery_task_id or ""
        uid = episode.series.user_id if episode.series else None
        aspect_mode = parse_render_aspect_mode(raw_tid) if "#" in raw_tid else str(load_compute_prefs(uid).get("aspect_mode") or "9:16")
        audio_cfg = load_episode_audio_settings(episode.series_id, episode.id)
        use_bgm = audio_cfg.get("bgm_mood", "none") != "none" and not local_preview
        dialogues_for_sub = [s.dialogue_text or "" for s in scenes] if burn_subs else []
        durations_for_sub = [s.duration_sec for s in scenes]
        voice_paths_for_sub = [Path(s.audio_path) if s.audio_path else None for s in scenes]

        def _apply_bgm(target_mp4: Path) -> None:
            if use_bgm and target_mp4.is_file():
                mix_bgm_ducking(
                    target_mp4,
                    target_mp4,
                    str(audio_cfg["bgm_mood"]),
                    float(audio_cfg.get("bgm_volume", 0.16)),
                    bool(audio_cfg.get("auto_duck", True)),
                    custom_bgm_path=folder / "custom_bgm.mp3",
                )

        # Cover-Before-Merge: generate 9:16 + 16:9 Episode Highlight Covers BEFORE resolving intro cards
        from app.services.cover_generator import episode_cover_path, generate_episode_cover
        if not local_preview and episode.series is not None:
            try:
                generate_episode_cover(episode.series, episode, ratios=("9x16", "16x9"))
            except Exception:
                pass
        ep_cov_9 = episode_cover_path(episode.series_id, episode.id, "9x16")
        ep_cov_16 = episode_cover_path(episode.series_id, episode.id, "16x9")
        for _cp_img in (ep_cov_9, ep_cov_16):
            if not _cp_img.is_file():
                try:
                    ensure_local_file(_cp_img.resolve().relative_to(root).as_posix(), _cp_img)
                except Exception:
                    pass
        intro_9 = ep_cov_9 if (ep_cov_9.is_file() and not local_preview) else None
        intro_16 = ep_cov_16 if (ep_cov_16.is_file() and not local_preview) else None
        # Query next episode's cliffhanger hook / title for Dynamic Outro instead of repeating current episode's summary
        ep_outro_hook = ""
        if not local_preview:
            next_ep = (
                db.query(Episode)
                .filter(Episode.series_id == episode.series_id, Episode.episode_number == episode.episode_number + 1)
                .first()
            )
            if next_ep is not None:
                ep_outro_hook = (next_ep.cliffhanger_hook or next_ep.title or "").strip()
            if not ep_outro_hook:
                ep_outro_hook = (episode.cliffhanger_hook or "").strip()
        cold_open_mode = not local_preview
        ep_num_val = int(getattr(episode, "episode_number", 1) or 1)
        scene_locations = [str(getattr(s, "visual_prompt", "") or "")[:120] for s in scenes]

        outputs_to_upload: list[Path] = []
        if aspect_mode == "16:9":
            burn_master(
                clips,
                dialogues_for_sub,
                durations_for_sub,
                out_16_9,
                (1920, 1080),
                subtitle_style=sub_style,
                watermark_path=wm_path,
                intro_cover_path=intro_16,
                outro_hook=ep_outro_hook,
                voice_paths=voice_paths_for_sub,
                cold_open=cold_open_mode,
                episode_number=ep_num_val,
                scene_locations=scene_locations,
                skip_loudnorm=use_bgm,
            )
            _apply_bgm(out_16_9)
            episode.final_video_16_9 = str(out_16_9) if out_16_9.is_file() else None
            if master.is_file() and master.stat().st_size > 1000:
                episode.final_video_9_16 = str(master)
            if out_4_5.is_file() and out_4_5.stat().st_size > 1000:
                episode.final_video_4_5 = str(out_4_5)
            outputs_to_upload.append(out_16_9)
        elif aspect_mode == "both":
            # Build BOTH native 9:16 AND native 16:9 Full HD (1080p) with properly proportioned Prompt subtitles + watermark!
            clips_16: list[Path] = []
            for s in scenes:
                cp16 = folder / f"scene_{s.scene_order:02d}_16x9.mp4"
                if not cp16.is_file():
                    try:
                        ensure_local_file(cp16.resolve().relative_to(root).as_posix(), cp16)
                    except Exception:
                        pass
                if cp16.is_file() and cp16.stat().st_size > 1000:
                    clips_16.append(cp16)
            use_clips_16 = clips_16 if len(clips_16) == len(scenes) else clips
            burn_master(
                clips,
                dialogues_for_sub,
                durations_for_sub,
                master,
                (1080, 1920),
                subtitle_style=sub_style,
                watermark_path=wm_path,
                intro_cover_path=intro_9,
                outro_hook=ep_outro_hook,
                voice_paths=voice_paths_for_sub,
                cold_open=cold_open_mode,
                episode_number=ep_num_val,
                scene_locations=scene_locations,
                skip_loudnorm=use_bgm,
            )
            _apply_bgm(master)
            burn_master(
                use_clips_16,
                dialogues_for_sub,
                durations_for_sub,
                out_16_9,
                (1920, 1080),
                subtitle_style=sub_style,
                watermark_path=wm_path,
                intro_cover_path=intro_16,
                outro_hook=ep_outro_hook,
                voice_paths=voice_paths_for_sub,
                cold_open=cold_open_mode,
                episode_number=ep_num_val,
                scene_locations=scene_locations,
                skip_loudnorm=use_bgm,
            )
            _apply_bgm(out_16_9)
            # Also produce 4:5 from vertical master (skip redundant 16:9 re-encode)
            export_ratios(master, out_4_5, None, watermark_path=wm_path, intro_offset=0.0 if cold_open_mode else 1.6, outro_dur=2.0 if ep_outro_hook else 0.0)
            episode.final_video_9_16 = str(master) if master.is_file() else None
            episode.final_video_4_5 = str(out_4_5) if out_4_5.is_file() else None
            episode.final_video_16_9 = str(out_16_9) if out_16_9.is_file() else None
            outputs_to_upload.extend([master, out_4_5, out_16_9])
        else:
            burn_master(
                clips,
                dialogues_for_sub,
                durations_for_sub,
                master,
                (1080, 1920),
                subtitle_style=sub_style,
                watermark_path=wm_path,
                intro_cover_path=intro_9,
                outro_hook=ep_outro_hook,
                voice_paths=voice_paths_for_sub,
                cold_open=cold_open_mode,
                episode_number=ep_num_val,
                scene_locations=scene_locations,
                skip_loudnorm=use_bgm,
            )
            _apply_bgm(master)
            export_ratios(master, out_4_5, out_16_9, watermark_path=wm_path, intro_offset=0.0 if cold_open_mode else 1.6, outro_dur=2.0 if ep_outro_hook else 0.0)
            episode.final_video_9_16 = str(master) if master.is_file() else None
            episode.final_video_4_5 = str(out_4_5) if out_4_5.is_file() else None
            episode.final_video_16_9 = str(out_16_9) if out_16_9.is_file() else None
            outputs_to_upload.extend([master, out_4_5, out_16_9])

        db.commit()
        try:
            pairs = []
            for p in outputs_to_upload:
                if p.is_file():
                    rel = p.resolve().relative_to(root).as_posix()
                    pairs.append((p, rel))
            if pairs:
                upload_many(pairs)
        except Exception:
            pass
    finally:
        db.close()


def _finish(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        if job.current_step in _CANCEL_STEPS:
            raise JobCancelled(_CANCEL_NOTE)
        episode = job.episode
        qa_target = Path(episode.final_video_9_16) if (episode and episode.final_video_9_16) else None
        qa_ok, qa_reason = _validate_final_video_qa(qa_target)
        if not qa_ok and episode and episode.final_video_16_9 and not episode.final_video_9_16:
            # 16:9-only job with no 9:16 master yet: validate 16:9 instead
            qa_ok, qa_reason = _validate_final_video_qa(Path(episode.final_video_16_9))
        job.completed_at = datetime.utcnow()
        if qa_ok:
            job.current_step = "ready"
            job.progress_percent = 100
            job.error_log = None
            if episode is not None:
                episode.status = "ready"
        else:
            job.current_step = "failed"
            job.error_log = f"QA guard blocked publish: {qa_reason}"
            if episode is not None:
                episode.status = "draft"
        series = episode.series if episode else None
        uid = series.user_id if series else None
        ep_title = episode.title if episode else f"Episode #{job.episode_id}"
        ep_num = episode.episode_number if episode else 0
        db.commit()

        # Auto Post-Pack (each step guarded independently so optional failures never fail a completed render)
        if episode is not None and series is not None:
            root = settings.storage_path.resolve()
            folder = settings.storage_path / f"series_{series.id}" / "episodes" / str(episode.id)
            approved_scenes = [
                s
                for s in sorted(episode.scenes, key=lambda sc: sc.scene_order)
                if getattr(s, "approval_status", "approved") == "approved"
            ]
            postpack_files: list[Path] = []

            # 1) Safety fallback: ensure 9:16 + 16:9 covers exist
            try:
                from app.services.cover_generator import episode_cover_path, generate_episode_cover

                cov9 = episode_cover_path(series.id, episode.id, "9x16")
                cov16 = episode_cover_path(series.id, episode.id, "16x9")
                if not cov9.is_file() or not cov16.is_file():
                    generate_episode_cover(series, episode, ratios=("9x16", "16x9"))
                for _c in (cov9, cov16):
                    if _c.is_file():
                        postpack_files.append(_c)
            except Exception:
                pass

            # 2) Standalone .srt / .ass auto subtitle export
            try:
                from app.services.ffmpeg_composer import auto_generate_episode_subtitles

                sub_style = load_episode_subtitle_style(series.id, episode.id)
                sub_scenes = [
                    {
                        "dialogue": sc.dialogue_text or "",
                        "clip_path": sc.clip_path,
                        "audio_path": sc.audio_path,
                        "duration": sc.duration_sec,
                    }
                    for sc in approved_scenes
                ]
                if sub_scenes:
                    sub_res = auto_generate_episode_subtitles(
                        series.id,
                        episode.id,
                        sub_scenes,
                        size=(1080, 1920),
                        subtitle_style=sub_style,
                    )
                    for _k in ("srt_path", "ass_path"):
                        _p = sub_res.get(_k)
                        if isinstance(_p, Path) and _p.is_file():
                            postpack_files.append(_p)
            except Exception:
                pass

            # 3) Teaser MP4 + thumbnail + export_pack.json
            try:
                from app.services.teaser_export import build_episode_teaser

                if approved_scenes:
                    build_episode_teaser(episode, approved_scenes)
                    for _name in ("teaser_9x16.mp4", "teaser_thumb.jpg", "export_pack.json"):
                        _tp = folder / _name
                        if _tp.is_file():
                            postpack_files.append(_tp)
            except Exception:
                pass

            # 4) Hook / cliffhanger score (only if not yet computed)
            try:
                from app.services.hook_scorer import compute_and_save_hook_score, load_hook_score

                if load_hook_score(series.id, episode.id) is None and approved_scenes:
                    _gw_key = _user_secret(db, series.user_id, "ai_gateway")
                    compute_and_save_hook_score(
                        series_id=series.id,
                        episode_id=episode.id,
                        title=episode.title or "",
                        cliffhanger_hook=episode.cliffhanger_hook or "",
                        scenes=[
                            {
                                "dialogue": sc.dialogue_text or "",
                                "visual": sc.visual_prompt or "",
                                "duration": sc.duration_sec,
                            }
                            for sc in approved_scenes
                        ],
                        ai_gateway_key=_gw_key or "",
                        origin=settings.ai_gateway_url,
                    )
                _hp = folder / "hook_score.json"
                if _hp.is_file():
                    postpack_files.append(_hp)
            except Exception:
                pass

            # 5) Offload generated post-pack files to NAS
            try:
                pairs: list[tuple[Path, str]] = []
                for _pf in postpack_files:
                    if _pf.is_file():
                        pairs.append((_pf, _pf.resolve().relative_to(root).as_posix()))
                if pairs:
                    upload_many(pairs)
            except Exception:
                pass

        _notify_user(
            uid,
            f"เรนเดอร์เสร็จแล้ว: ตอนที่ {ep_num}",
            f"ตอน '{ep_title}' เรนเดอร์เสร็จสมบูรณ์พร้อมตรวจสอบและเผยแพร่แล้ว",
        )
    finally:
        db.close()


def _fail_or_retry(job_id: int, exc: Exception) -> None:
    db = SessionLocal()
    try:
        job = db.get(RenderJob, job_id)
        if job is None:
            return
        if job.current_step in _CANCEL_STEPS:
            _mark_cancelled(job_id)
            return
        job.retry_count += 1
        job.error_log = "".join(traceback.format_exception_only(type(exc), exc))[:2000]
        if isinstance(exc, NonRetryableError):
            job.retry_count = 3
        if job.retry_count < 3:
            job.current_step = "queued"
            job.progress_percent = 0
            job.episode.status = "queued"
        else:
            job.current_step = "failed"
            job.completed_at = datetime.utcnow()
            job.episode.status = "failed"
        notify_fail = job.current_step == "failed"
        uid = job.episode.series.user_id if job.episode and job.episode.series else None
        ep_title = job.episode.title if job.episode else f"Episode #{job.episode_id}"
        ep_num = job.episode.episode_number if job.episode else 0
        err_summary = (job.error_log or str(exc))[:240]
        db.commit()
        if notify_fail:
            _notify_user(
                uid,
                f"เรนเดอร์ไม่สำเร็จ: ตอนที่ {ep_num}",
                f"ตอน '{ep_title}' ล้มเหลว: {err_summary}",
            )
    finally:
        db.close()


def _publish_due() -> None:
    db = SessionLocal()
    try:
        from app.models import PublishSchedule

        due = (
            db.query(PublishSchedule)
            .join(Episode, PublishSchedule.episode_id == Episode.id)
            .filter(
                PublishSchedule.publish_status == "scheduled",
                PublishSchedule.scheduled_at <= datetime.utcnow(),
                Episode.status.in_(("ready", "published")),
            )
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
                item.platform_post_url = (detail or "")[:500] or None
                episode.status = "published"
            else:
                item.publish_status = "failed"
                item.platform_post_url = None
                item.last_error = (detail or "โพสต์ไม่สำเร็จ")[:500]
            db.commit()
    finally:
        db.close()
