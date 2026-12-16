from __future__ import annotations

from pathlib import Path
import threading
import time

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse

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


def _safe_float(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        out = float(val)
        return out if out == out else None  # guard NaN
    except (TypeError, ValueError):
        return None


def _safe_int(val, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _infer_gpu_tier(gpu_info: str, vram_total_mb: int) -> str:
    upper = (gpu_info or "").upper()
    if "4090" in upper:
        return "RTX 4090 48GB" if vram_total_mb >= 44000 else "RTX 4090"
    if "L40S" in upper:
        return "L40S 48GB"
    if "5090" in upper:
        return "RTX 5090"
    if vram_total_mb >= 36000 or "A100" in upper:
        return "A100"
    if vram_total_mb >= 18000 or "L4" in upper:
        return "L4"
    if "T4" in upper:
        return "T4"
    if vram_total_mb > 0 or upper:
        return "GPU"
    return "CPU"


def _infer_telemetry_tier(gpu_name: str, vram_total_gb: float) -> str:
    upper = (gpu_name or "").upper()
    if vram_total_gb >= 70 or ("A100" in upper and "80" in upper):
        return "A100 80GB BF16"
    if "4090" in upper and vram_total_gb >= 44:
        return "RTX 4090 48GB · Tela 24fps"
    if "L40S" in upper:
        return "L40S 48GB · Tela 24fps"
    if "4090" in upper:
        return "RTX 4090 24GB · Tela 24fps"
    if vram_total_gb >= 36 or "A100" in upper:
        return "A100 40GB"
    if vram_total_gb >= 30 and "5090" in upper:
        return "RTX 5090 32GB · Tela 24fps"
    if vram_total_gb >= 20 or "L4" in upper:
        return "L4 24GB"
    return ""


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
        total_scenes = len(scenes)
        completed_n = sum(1 for s in scenes if s.status == "completed")
        generating_n = sum(1 for s in scenes if s.status == "generating")
        failed_n = sum(1 for s in scenes if s.status == "failed")
        pending_n = max(0, total_scenes - completed_n - generating_n - failed_n)

        import re as _re
        from datetime import datetime as _dt, timezone as _tz

        active_scenes: list[dict] = []
        recent_completed: list[dict] = []
        failed_scenes: list[dict] = []
        scene_items: list[dict] = []
        partial_done = 0.0

        def _classify_substage(note_txt: str) -> tuple[str, int, str]:
            t = (note_txt or "").lower()
            if any(k in t for k in ("ตัดต่อรวม", "ผสมเสียง", "master", "bgm", "subtitle", "ซับไตเติล", "ffmpeg_merge")):
                return "mastering", 6, "ประกอบ & มิกซ์เสียง"
            if any(k in t for k in ("อัปสเกล", "upscale", "esrgan", "seedvr", "4k", "1080p")):
                return "upscale", 5, "Upscale GPU"
            if any(k in t for k in ("lip-sync", "lipsync", "wav2lip", "latentsync", "musetalk", "codeformer", "ขยับปาก")):
                return "lipsync", 4, "Lip-Sync + Face Restore"
            if any(k in t for k in ("ช็อต", "shot", "wan", "tela", "ltx", "i2v", "วิดีโอ", "video")):
                return "video_i2v", 3, "เจนวิดีโอ I2V"
            if any(k in t for k in ("storyboard", "keyframe", "เฟรม", "flux", "imagen")):
                return "storyboard", 2, "เจน 3 เฟรม Storyboard"
            if any(k in t for k in ("tts", "พากย์", "เสียง", "elevenlabs", "gemini", "qwen3")):
                return "tts", 1, "สังเคราะห์เสียงพากย์"
            if step == "tts_audio":
                return "tts", 1, "สังเคราะห์เสียงพากย์"
            if step == "ffmpeg_merge":
                return "mastering", 6, "ประกอบ & มิกซ์เสียง"
            return "video_i2v", 3, "กำลังประมวลผล"

        for s in scenes:
            raw_note = (s.render_note or "").strip()
            shot_cur, shot_tot = 0, 0
            m_shot = _re.search(r"ช็อต\s*(\d+)\s*/\s*(\d+)", raw_note)
            if m_shot:
                shot_cur, shot_tot = int(m_shot.group(1)), max(1, int(m_shot.group(2)))
            sub_key, sub_idx, sub_label = _classify_substage(raw_note)
            item = {
                "id": s.id,
                "scene_order": s.scene_order,
                "status": s.status,
                "note": raw_note,
                "full_note": f"ฉาก {s.scene_order}: {raw_note}" if raw_note else f"ฉาก {s.scene_order}",
                "shot_current": shot_cur,
                "shot_total": shot_tot,
                "sub_stage": sub_key,
                "sub_stage_index": sub_idx,
                "sub_stage_label": sub_label,
            }
            scene_items.append(item)
            if s.status == "generating":
                active_scenes.append(item)
                if shot_tot > 0:
                    partial_done += min(0.92, max(0.08, (shot_cur - 0.5) / shot_tot))
                elif any(k in raw_note for k in ("Lip-Sync", "อัปสเกล", "ผสมเสียง", "ตัดต่อรวม")):
                    partial_done += 0.90
                elif any(k in raw_note for k in ("Keyframe", "พากย์", "TTS")):
                    partial_done += 0.12
                else:
                    partial_done += 0.15
            elif s.status == "completed":
                recent_completed.append(item)
            elif s.status == "failed":
                failed_scenes.append(item)

        # Smooth progress: during video_scenes (30..80%), interpolate by completed + active shot progress
        smooth_progress = progress
        if total_scenes > 0 and episode.status in {"queued", "rendering"} and step in {"video_scenes", "tts_audio", "video", "queued", "script", "character_images"}:
            if step in {"video_scenes", "tts_audio", "video"} or generating_n > 0 or completed_n > 0:
                frac = min(1.0, (completed_n + partial_done) / float(total_scenes))
                calc = 20 + int(round(65 * frac))
                smooth_progress = max(progress, min(88, calc)) if progress < 88 else progress

        elapsed_sec = 0
        eta_sec = None
        sec_per_scene = None
        if job is not None and job.started_at is not None:
            now_dt = _dt.now(_tz.utc) if job.started_at.tzinfo else _dt.utcnow()
            elapsed_sec = max(0, int((now_dt - job.started_at).total_seconds()))
            done_units = completed_n + partial_done
            if episode.status in {"queued", "rendering"} and total_scenes > 0 and done_units >= 0.25 and elapsed_sec >= 8:
                rate = elapsed_sec / done_units
                sec_per_scene = round(rate, 1)
                rem_units = max(0.0, total_scenes - done_units)
                eta_sec = int(rem_units * rate + 25)  # +25s for final mux/burn

        # Pull cached live GPU telemetry (zero extra latency when cached; never crashes if offline/None!)
        from app.services.compute_router import fetch_vast_status, parse_render_aspect_mode, parse_render_task_id

        raw_task_id = job.celery_task_id if job else ""
        aspect_mode = parse_render_aspect_mode(raw_task_id)
        is_local_job, render_quality, render_backend = parse_render_task_id(raw_task_id)
        stage = (
            "vps_merge"
            if step == "ffmpeg_merge"
            else (
                "gpu_queue"
                if step == "queued"
                else (
                    "gpu_render"
                    if step in {"video_scenes", "video", "tts_audio", "script", "character_images"}
                    else step
                )
            )
        )
        gpu_telemetry: dict = {
            "online": False,
            "provider": "Offline",
            "gpu_name": "",
            "vram_total_gb": None,
            "gpu_util_pct": None,
            "gpu_temp_c": None,
            "dph_usd": None,
            "dph_thb": None,
            "tier": "",
            "aspect_mode": aspect_mode,
        }
        try:
            gw_row = (
                db.query(ApiKey)
                .filter(ApiKey.user_id == user.id, ApiKey.provider == "ai_gateway")
                .one_or_none()
            )
            gw_key = str(decrypt_secret(gw_row.encrypted_key) or "").strip() if gw_row is not None else ""
            if gw_key:
                vst = fetch_vast_status(gw_key, force_refresh=False)
                if isinstance(vst, dict):
                    vast_on = bool(vst.get("vast_online"))
                    colab_on = bool(vst.get("colab_online"))
                    insts = [i for i in (vst.get("instances") or []) if isinstance(i, dict)]
                    running_ins = next(
                        (i for i in insts if str(i.get("status") or "").lower() == "running"),
                        (insts[0] if (vast_on and insts) else None),
                    )
                    ins = running_ins or {}
                    online_node = next(
                        (n for n in (vst.get("cluster_nodes") or []) if isinstance(n, dict) and n.get("online")),
                        {},
                    )
                    vram_gb = _safe_float(ins.get("vram_gb"))
                    if not vram_gb:
                        gpu_ram_mb = _safe_float(ins.get("gpu_ram"))
                        if gpu_ram_mb and gpu_ram_mb > 0:
                            vram_gb = gpu_ram_mb / 1024.0
                    if not vram_gb:
                        n_mb = _safe_float(online_node.get("vram_total_mb")) or _safe_float(vst.get("vram_total_mb"))
                        if n_mb and n_mb > 0:
                            vram_gb = n_mb / 1024.0
                    vram_total = float(vram_gb or 0.0)
                    if vast_on:
                        gpu_name = str(vst.get("vast_gpu") or ins.get("gpu_name") or "").strip()
                    elif colab_on:
                        gpu_name = str(vst.get("colab_gpu") or "").strip()
                    else:
                        gpu_name = str(vst.get("vast_gpu") or vst.get("colab_gpu") or ins.get("gpu_name") or "").strip()
                    gpu_util = next(
                        (
                            v for v in (
                                _safe_float(online_node.get("gpu_util_pct")),
                                _safe_float(vst.get("gpu_util_pct")),
                                _safe_float(ins.get("gpu_util")) if running_ins else None,
                            )
                            if v is not None
                        ),
                        None,
                    )
                    gpu_temp = next(
                        (
                            v for v in (
                                _safe_float(online_node.get("gpu_temp_c")),
                                _safe_float(vst.get("gpu_temp_c")),
                                _safe_float(ins.get("gpu_temp")) if running_ins else None,
                            )
                            if v is not None
                        ),
                        None,
                    )
                    dph_usd = _safe_float(ins.get("dph_total")) if running_ins else None
                    fx_rate = _safe_float(vst.get("usd_thb_rate")) or 34.5
                    dph_thb = round(dph_usd * fx_rate, 1) if (dph_usd is not None and dph_usd > 0) else None
                    vram_used_mb = _safe_float(online_node.get("vram_used_mb")) or _safe_float(vst.get("vram_used_mb"))
                    vram_used_gb = round(vram_used_mb / 1024.0, 1) if (vram_used_mb is not None and vram_used_mb > 0) else None
                    raw_stage = str(
                        online_node.get("active_stage")
                        or online_node.get("current_task")
                        or online_node.get("worker_stage")
                        or online_node.get("status_detail")
                        or vst.get("current_task")
                        or ""
                    ).strip()
                    w_task = ""
                    w_pct = _safe_float(online_node.get("progress_pct"))
                    if w_pct is None:
                        w_pct = _safe_float(online_node.get("task_progress"))
                    if raw_stage and raw_stage.lower() != "idle":
                        if raw_stage.lower().startswith("dl:") or "dl progress" in raw_stage.lower():
                            w_task = f"กำลังโหลดไฟล์โมเดล GPU: {raw_stage}"
                            m_pct = _re.search(r"(\d{1,3})\s*%", raw_stage)
                            if m_pct and w_pct is None:
                                w_pct = float(min(100, int(m_pct.group(1))))
                        else:
                            stage_map = {
                                "video_wan22_a100": "GPU กำลังเรนเดอร์วิดีโอ (Wan2.2 / Tela I2V)",
                                "video_tela": "GPU กำลังเรนเดอร์วิดีโอ (Tela MiniMax-H3)",
                                "lip_sync": "GPU กำลังทำ Lip-Sync + Pose Guard + CodeFormer",
                                "upscale": "GPU กำลัง Upscale Full HD 1080p",
                                "tts": "GPU กำลังสร้างเสียงพากย์ (F5-TTS-THAI)",
                                "storyboard": "GPU กำลังเจนภาพ Storyboard",
                            }
                            w_task = stage_map.get(raw_stage.lower(), f"GPU: {raw_stage}")
                    gq = online_node.get("gpu_queue_status") if isinstance(online_node.get("gpu_queue_status"), dict) else (vst.get("gpu_queue_status") if isinstance(vst.get("gpu_queue_status"), dict) else {})
                    gpu_q_depth = int((gq.get("queued") or 0) + (gq.get("running") or 0)) if gq else None
                    gpu_telemetry = {
                        "online": bool(vast_on or colab_on),
                        "provider": "Vast.ai" if vast_on else ("Colab Pro+" if colab_on else "Offline"),
                        "gpu_name": gpu_name,
                        "vram_total_gb": round(vram_total, 1) if vram_total > 0 else None,
                        "vram_used_gb": vram_used_gb,
                        "gpu_util_pct": round(gpu_util, 1) if gpu_util is not None else None,
                        "gpu_temp_c": round(gpu_temp, 1) if gpu_temp is not None else None,
                        "power_w": _safe_float(online_node.get("power_w")),
                        "dph_usd": round(dph_usd, 3) if dph_usd is not None else None,
                        "dph_thb": dph_thb,
                        "tier": _infer_telemetry_tier(gpu_name, vram_total),
                        "aspect_mode": aspect_mode,
                        "worker_task": w_task[:140],
                        "worker_pct": round(w_pct, 1) if w_pct is not None else None,
                        "gpu_queue_depth": gpu_q_depth,
                    }
        except Exception:
            pass

        # Real-time VPS server monitoring (stdlib-only, <5ms)
        import os as _os
        from pathlib import Path as _P
        vps_ram_used_mb = None
        vps_ram_total_mb = None
        vps_ram_pct = None
        vps_load_1m = None
        ffmpeg_running = False
        try:
            meminfo: dict[str, int] = {}
            for line in _P("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    meminfo[parts[0].rstrip(":")] = int(parts[1])
            tot_kb = meminfo.get("MemTotal", 0)
            avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            if tot_kb > 0:
                used_kb = max(0, tot_kb - avail_kb)
                vps_ram_total_mb = round(tot_kb / 1024)
                vps_ram_used_mb = round(used_kb / 1024)
                vps_ram_pct = round(used_kb * 100.0 / tot_kb)
        except Exception:
            pass
        try:
            vps_load_1m = round(_os.getloadavg()[0], 2)
        except Exception:
            pass
        try:
            needle = f"/episodes/{episode.id}"
            proc_root = _P("/proc")
            if proc_root.is_dir():
                for entry in proc_root.iterdir():
                    if not entry.name.isdigit():
                        continue
                    try:
                        cmd = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore")
                        if "ffmpeg" in cmd and needle in cmd and ("final_" in cmd or ".build-final" in cmd):
                            ffmpeg_running = True
                            break
                    except Exception:
                        continue
        except Exception:
            pass
        try:
            vps_post_queue = int(
                db.query(RenderJob)
                .filter(RenderJob.completed_at.is_(None), RenderJob.current_step.in_(("ffmpeg_merge", "vps_post_queued")))
                .count()
            )
        except Exception:
            vps_post_queue = 0

        if cancelled:
            activity = "ยกเลิกงานโดยผู้ใช้แล้ว"
            activity_pct = progress
        elif ffmpeg_running or step in ("ffmpeg_merge", "vps_post_queued"):
            activity = "VPS กำลังประกอบวิดีโอ / เบิร์นซับ Prompt / โลโก้ (FFmpeg)"
            activity_pct = max(86, smooth_progress)
        elif step == "queued":
            activity = "รอคิว GPU (พร้อมส่งงานทันทีเมื่อเลนว่าง)"
            activity_pct = smooth_progress
        elif gpu_telemetry.get("worker_task"):
            activity = str(gpu_telemetry["worker_task"])
            activity_pct = gpu_telemetry.get("worker_pct") if gpu_telemetry.get("worker_pct") is not None else smooth_progress
        elif active_scenes:
            sc0 = active_scenes[0]
            note0 = str(sc0.get("full_note") or "").strip()
            activity = f"ฉาก {sc0['scene_order']}/{total_scenes}: {note0 or 'GPU กำลังประมวลผล...'}"
            activity_pct = smooth_progress
        elif episode.status == "rendering":
            if gpu_telemetry.get("online") and (gpu_telemetry.get("gpu_util_pct") or 0) < 10:
                activity = "กำลังโหลดโมเดล / ไฟล์ขึ้น GPU..."
            else:
                activity = "กำลังประมวลผลบนเซิร์ฟเวอร์ GPU..."
            activity_pct = smooth_progress
        elif episode.status in ("ready", "published"):
            activity = "เสร็จสมบูรณ์ พร้อมเผยแพร่"
            activity_pct = 100
        elif episode.status == "failed":
            activity = "เกิดข้อผิดพลาด — ตรวจสอบบันทึกฉาก"
            activity_pct = smooth_progress
        else:
            activity = "พร้อมใช้งาน (Idle)"
            activity_pct = smooth_progress

        server_monitor = {
            "vps_ram_used_mb": vps_ram_used_mb,
            "vps_ram_total_mb": vps_ram_total_mb,
            "vps_ram_pct": vps_ram_pct,
            "vps_load_1m": vps_load_1m,
            "ffmpeg_running": ffmpeg_running,
            "vps_post_queue": vps_post_queue,
            "activity": activity,
            "activity_pct": round(float(activity_pct), 1) if activity_pct is not None else None,
        }

        # Prioritize active -> failed -> latest completed (never drown the user in pending "Fresh Render" rows!)
        prioritized_notes: list[dict] = []
        for it in active_scenes:
            prioritized_notes.append({"id": it["id"], "scene_order": it["scene_order"], "status": "generating", "note": it["full_note"]})
        for it in failed_scenes[-2:]:
            prioritized_notes.append({"id": it["id"], "scene_order": it["scene_order"], "status": "failed", "note": it["full_note"]})
        for it in reversed(recent_completed[-4:]):
            prioritized_notes.append({"id": it["id"], "scene_order": it["scene_order"], "status": "completed", "note": it["full_note"]})

        return JSONResponse(
            {
                "status": episode.status,
                "step": step,
                "progress": smooth_progress,
                "raw_progress": progress,
                "job_id": job_id,
                "stage": stage,
                "aspect_mode": aspect_mode,
                "quality": render_quality,
                "backend": render_backend,
                "is_local": is_local_job,
                "can_cancel": can_cancel,
                "cancelled": cancelled,
                "elapsed_sec": elapsed_sec,
                "eta_sec": eta_sec,
                "sec_per_scene": sec_per_scene,
                "gpu_telemetry": gpu_telemetry,
                "server_monitor": server_monitor,
                "counts": {
                    "total": total_scenes,
                    "completed": completed_n,
                    "generating": generating_n,
                    "failed": failed_n,
                    "pending": pending_n,
                },
                "active_scenes": active_scenes,
                "scenes": scene_items,
                "scene_notes": prioritized_notes,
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
                    if not isinstance(body, dict):
                        body = {}
                    online = bool(body.get("online"))
                    gpu_info = str(body.get("gpu_info") or "")
                    vram_used = _safe_int(body.get("vram_used_mb"), 0)
                    vram_total = _safe_int(body.get("vram_total_mb"), 0)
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
            except (httpx.HTTPError, ValueError):
                pass
            try:
                vast = fetch_vast_status(secret)
                if not isinstance(vast, dict):
                    vast = {}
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
            if not isinstance(payload, dict):
                payload = {}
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
        except (httpx.HTTPError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "vram_used_mb": 0, "vram_total_mb": 0, "error": f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"},
                status_code=503,
            )
    finally:
        db.close()


def _episode_scene_subtitle_inputs(episode) -> tuple[Path, list[dict]]:
    folder = settings.storage_path / f"series_{episode.series_id}" / "episodes" / str(episode.id)
    ordered = sorted(episode.scenes, key=lambda s: s.scene_order)
    items: list[dict] = []
    for sc in ordered:
        clip_p = Path(sc.clip_path) if sc.clip_path else (folder / f"scene_{sc.scene_order:02d}.mp4")
        if not clip_p.is_file():
            clip_p = None
        audio_p = Path(sc.audio_path) if sc.audio_path else (folder / f"scene_{sc.scene_order:02d}.mp3")
        if not audio_p.is_file():
            alt_wav = folder / f"scene_{sc.scene_order:02d}.wav"
            audio_p = alt_wav if alt_wav.is_file() else None
        items.append(
            {
                "scene_id": sc.id,
                "scene_order": sc.scene_order,
                "dialogue": sc.dialogue_text or "",
                "duration": float(sc.duration_sec or 4),
                "clip_path": clip_p,
                "audio_path": audio_p,
            }
        )
    return folder, items


def _wants_json_resp(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    xrw = (request.headers.get("x-requested-with") or "").lower()
    return "application/json" in accept or xrw in {"xmlhttprequest", "fetch"}


@router.post("/studio/episodes/{episode_id}/auto-subtitle")
def generate_episode_auto_subtitle(
    request: Request,
    episode_id: int,
    csrf: str = Form(""),
    reburn: str = Form("1"),
    back: str = Form(""),
):
    from app.main import _own_episode, check_csrf, current_user, db_session, flash, go_login
    from app.services.ffmpeg_composer import (
        auto_generate_episode_subtitles,
        burn_master,
        export_ratios,
        probe_duration,
        reburn_subtitles_on_video,
    )
    from app.services.subtitle_style import load_episode_subtitle_style

    wants_json = _wants_json_resp(request)
    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return JSONResponse({"ok": False, "error": "login"}, status_code=401) if wants_json else go_login()
        if not check_rate_limit(f"autosub:{user.id}", 20, 60):
            msg = "ส่งคำขอถี่เกินไป กรุณารอสักครู่"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=429)
            flash(request, msg, "warn")
            return RedirectResponse(_safe_back(back, f"/studio/episodes/{episode_id}"), status_code=303)

        episode = _own_episode(db, user, episode_id)
        if episode is None:
            if wants_json:
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            return RedirectResponse("/studio", status_code=303)

        folder, scene_inputs = _episode_scene_subtitle_inputs(episode)
        if not scene_inputs:
            msg = "ยังไม่มีฉากสำหรับสร้าง Auto Subtitle"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=400)
            flash(request, msg, "warn")
            return RedirectResponse(_safe_back(back, f"/studio/episodes/{episode.id}"), status_code=303)

        sub_style = load_episode_subtitle_style(episode.series_id, episode.id)
        sub_style["font_family"] = sub_style.get("font_family") or "Prompt"
        try:
            result = auto_generate_episode_subtitles(
                episode.series_id,
                episode.id,
                scene_inputs,
                size=(1080, 1920),
                subtitle_style=sub_style,
            )
        except Exception as exc:
            msg = f"สร้าง Auto Subtitle ไม่สำเร็จ ({exc.__class__.__name__}: {str(exc)[:100]})"
            if wants_json:
                return JSONResponse({"ok": False, "error": msg}, status_code=500)
            flash(request, msg, "danger")
            return RedirectResponse(_safe_back(back, f"/studio/episodes/{episode.id}"), status_code=303)

        reburned = False
        should_reburn = str(reburn or "1").strip().lower() not in {"0", "false", "no", "off"}
        master_9_16 = folder / "final_9x16.mp4"
        out_4_5 = folder / "final_4x5.mp4"
        out_16_9 = folder / "final_16x9.mp4"
        if should_reburn and master_9_16.is_file() and result["cue_count"] > 0:
            ready_inputs = [it for it in scene_inputs if it["clip_path"] is not None]
            wm_path = settings.storage_path / f"series_{episode.series_id}" / "channel_logo.png"
            try:
                if ready_inputs:
                    burn_style = {**sub_style, "enabled": True}
                    burn_master(
                        [it["clip_path"] for it in ready_inputs],
                        [it["dialogue"] for it in ready_inputs],
                        [
                            max(1, int(round(probe_duration(it["clip_path"]) or it["duration"])))
                            for it in ready_inputs
                        ],
                        master_9_16,
                        (1080, 1920),
                        subtitle_style=burn_style,
                        watermark_path=wm_path if wm_path.is_file() else None,
                    )
                else:
                    reburn_subtitles_on_video(master_9_16, result["ass_path"], master_9_16)
                if out_4_5.is_file() or out_16_9.is_file():
                    export_ratios(master_9_16, out_4_5, out_16_9)
                reburned = True
            except Exception as exc:
                if wants_json:
                    return JSONResponse(
                        {
                            "ok": True,
                            "cue_count": result["cue_count"],
                            "font_family": result["font_family"],
                            "audio_synced_scenes": result["audio_synced_scenes"],
                            "reburned": False,
                            "warning": f"สร้างไฟล์ซับสำเร็จ แต่ฝังลงวิดีโอไม่สำเร็จ: {exc}",
                            "srt_url": f"/studio/episodes/{episode.id}/auto-subtitles.srt",
                            "ass_url": f"/studio/episodes/{episode.id}/subtitles.ass",
                        }
                    )
                flash(
                    request,
                    f"สร้าง Auto Subtitle (Prompt) แล้ว {result['cue_count']} ช่วง แต่ฝังลงวิดีโอไม่สำเร็จ",
                    "warn",
                )
                return RedirectResponse(_safe_back(back, f"/studio/episodes/{episode.id}"), status_code=303)

        if wants_json:
            return JSONResponse(
                {
                    "ok": True,
                    "cue_count": result["cue_count"],
                    "font_family": result["font_family"],
                    "audio_synced_scenes": result["audio_synced_scenes"],
                    "reburned": reburned,
                    "srt_url": f"/studio/episodes/{episode.id}/auto-subtitles.srt",
                    "ass_url": f"/studio/episodes/{episode.id}/subtitles.ass",
                }
            )
        suffix = " และฝังลงวิดีโอ Master ใหม่แล้ว" if reburned else ""
        flash(
            request,
            f"สร้าง Auto Subtitle (Font: {result['font_family']}) สำเร็จ {result['cue_count']} ช่วง{suffix}",
            "ok",
        )
        return RedirectResponse(_safe_back(back, f"/studio/episodes/{episode.id}"), status_code=303)
    finally:
        db.close()


@router.get("/studio/episodes/{episode_id}/auto-subtitles.srt")
def download_auto_srt(request: Request, episode_id: int):
    from app.main import _own_episode, current_user, db_session, go_login
    from app.services.ffmpeg_composer import auto_generate_episode_subtitles
    from app.services.subtitle_style import auto_subtitle_paths, load_episode_subtitle_style

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        srt_path, _ass_path, _meta_path = auto_subtitle_paths(episode.series_id, episode.id)
        if not srt_path.is_file() or srt_path.stat().st_size == 0:
            _folder, scene_inputs = _episode_scene_subtitle_inputs(episode)
            sub_style = load_episode_subtitle_style(episode.series_id, episode.id)
            try:
                auto_generate_episode_subtitles(
                    episode.series_id,
                    episode.id,
                    scene_inputs,
                    size=(1080, 1920),
                    subtitle_style=sub_style,
                )
            except Exception:
                pass
        body = srt_path.read_text(encoding="utf-8") if srt_path.is_file() else "1\n00:00:00,000 --> 00:00:04,000\n...\n"
        return PlainTextResponse(
            body,
            headers={
                "Content-Disposition": f'attachment; filename="episode-{episode.episode_number}-auto.srt"',
                "Content-Type": "text/plain; charset=utf-8",
            },
        )
    finally:
        db.close()


@router.get("/studio/episodes/{episode_id}/subtitles.ass")
def download_auto_ass(request: Request, episode_id: int):
    from app.main import _own_episode, current_user, db_session, go_login
    from app.services.ffmpeg_composer import auto_generate_episode_subtitles
    from app.services.subtitle_style import auto_subtitle_paths, load_episode_subtitle_style

    db = db_session()
    try:
        user = current_user(request, db)
        if user is None:
            return go_login()
        episode = _own_episode(db, user, episode_id)
        if episode is None:
            return RedirectResponse("/studio", status_code=303)
        _srt_path, ass_path, _meta_path = auto_subtitle_paths(episode.series_id, episode.id)
        if not ass_path.is_file() or ass_path.stat().st_size == 0:
            _folder, scene_inputs = _episode_scene_subtitle_inputs(episode)
            sub_style = load_episode_subtitle_style(episode.series_id, episode.id)
            try:
                auto_generate_episode_subtitles(
                    episode.series_id,
                    episode.id,
                    scene_inputs,
                    size=(1080, 1920),
                    subtitle_style=sub_style,
                )
            except Exception:
                pass
        body = ass_path.read_text(encoding="utf-8") if ass_path.is_file() else ""
        return PlainTextResponse(
            body,
            headers={
                "Content-Disposition": f'attachment; filename="episode-{episode.episode_number}-prompt.ass"',
                "Content-Type": "text/plain; charset=utf-8",
            },
        )
    finally:
        db.close()



# ---------------------------------------------------------------------------
# Queue Control Center: Stop All, Delete Transaction, Bulk Delete, Clear History, Retry
# ---------------------------------------------------------------------------

def _own_render_job(db, user, job_id: int):
    from sqlalchemy.orm import joinedload
    from app.models import Episode, SeriesProject

    return (
        db.query(RenderJob)
        .options(joinedload(RenderJob.episode).joinedload(Episode.series))
        .join(Episode)
        .join(SeriesProject)
        .filter(RenderJob.id == job_id, SeriesProject.user_id == user.id)
        .first()
    )


@router.post("/queue/stop-all")
def queue_stop_all(request: Request, csrf: str = Form("")):
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.models import Episode, SeriesProject

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        active_jobs = (
            db.query(RenderJob)
            .join(Episode)
            .join(SeriesProject)
            .filter(
                SeriesProject.user_id == user.id,
                RenderJob.completed_at.is_(None),
            )
            .all()
        )
        ep_ids = sorted({j.episode_id for j in active_jobs})
        total_cancelled = 0
        for eid in ep_ids:
            total_cancelled += cancel_episode_jobs(db, eid)
        if total_cancelled:
            flash(request, f"สั่งหยุดคิวเรนเดอร์ทั้งหมดแล้ว ({total_cancelled} งาน จาก {len(ep_ids)} ตอน)", "warn")
        else:
            flash(request, "ไม่มีงานที่กำลังทำงานหรือรอคิวอยู่", "info")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@router.post("/queue/jobs/{job_id}/delete")
def queue_delete_job(request: Request, job_id: int, csrf: str = Form("")):
    from app.main import check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        job = _own_render_job(db, user, job_id)
        if job is None:
            flash(request, f"ไม่พบงาน #{job_id}", "warn")
            return RedirectResponse("/queue", status_code=303)
        if job.completed_at is None and job.current_step not in ("ready", "failed", "cancelled"):
            cancel_episode_jobs(db, job.episode_id)
        db.delete(job)
        db.commit()
        flash(request, f"ลบรายการงาน #{job_id} ออกจากคิวแล้ว", "ok")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@router.post("/queue/jobs/bulk-delete")
def queue_bulk_delete(request: Request, job_ids: str = Form(""), csrf: str = Form("")):
    import time
    from sqlalchemy.exc import OperationalError
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.models import Episode, SeriesProject

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        parsed = sorted({int(part.strip()) for part in (job_ids or "").split(",") if part.strip().isdigit()})
        if not parsed:
            flash(request, "กรุณาเลือกรายการที่ต้องการลบก่อน", "warn")
            return RedirectResponse("/queue", status_code=303)
        deleted = 0
        for attempt in range(4):
            try:
                rows = (
                    db.query(RenderJob)
                    .join(Episode)
                    .join(SeriesProject)
                    .filter(SeriesProject.user_id == user.id, RenderJob.id.in_(parsed))
                    .order_by(RenderJob.id.asc())
                    .all()
                )
                if not rows:
                    deleted = 0
                    break
                target_ids = [r.id for r in rows]
                ep_to_cancel = sorted(
                    {r.episode_id for r in rows if r.completed_at is None and r.current_step not in ("ready", "failed", "cancelled")}
                )
                for eid in ep_to_cancel:
                    cancel_episode_jobs(db, eid)
                deleted = (
                    db.query(RenderJob)
                    .filter(RenderJob.id.in_(target_ids))
                    .delete(synchronize_session=False)
                )
                db.commit()
                break
            except OperationalError as exc:
                db.rollback()
                if "1213" in str(exc) or "deadlock" in str(exc).lower():
                    if attempt < 3:
                        time.sleep(0.15 * (attempt + 1))
                        continue
                flash(request, "ฐานข้อมูลกำลังยุ่ง (Deadlock) กรุณากดลบอีกครั้งครับ", "warn")
                return RedirectResponse("/queue", status_code=303)
        flash(request, f"ลบรายการที่เลือกแล้ว {deleted} รายการ", "ok")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@router.post("/queue/clear-history")
def queue_clear_history(request: Request, scope: str = Form("finished"), csrf: str = Form("")):
    from app.main import check_csrf, current_user, db_session, flash, go_login
    from app.models import Episode, SeriesProject

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        q = (
            db.query(RenderJob)
            .join(Episode)
            .join(SeriesProject)
            .filter(SeriesProject.user_id == user.id)
        )
        sc = (scope or "finished").strip().lower()
        if sc == "failed_cancelled":
            rows = q.filter(RenderJob.current_step.in_(("failed", "cancelled"))).all()
        elif sc == "all":
            rows = q.all()
            for eid in {r.episode_id for r in rows if r.completed_at is None}:
                cancel_episode_jobs(db, eid)
        else:
            rows = q.filter(
                (RenderJob.completed_at.isnot(None))
                | (RenderJob.current_step.in_(("ready", "failed", "cancelled")))
            ).all()
        deleted = 0
        for r in rows:
            db.delete(r)
            deleted += 1
        db.commit()
        if deleted:
            flash(request, f"ล้างประวัติคิวงานเรียบร้อยแล้ว {deleted} รายการ", "ok")
        else:
            flash(request, "ไม่มีประวัติรายการที่ต้องล้าง", "info")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()


@router.post("/queue/jobs/{job_id}/retry")
def queue_retry_job(request: Request, job_id: int, csrf: str = Form("")):
    from app.main import _approved_scene_count, _queue_episode, check_csrf, current_user, db_session, flash, go_login

    db = db_session()
    try:
        check_csrf(request, csrf)
        user = current_user(request, db)
        if user is None:
            return go_login()
        job = _own_render_job(db, user, job_id)
        if job is None or job.episode is None:
            flash(request, f"ไม่พบงาน #{job_id}", "warn")
            return RedirectResponse("/queue", status_code=303)
        if _approved_scene_count(db, job.episode_id) == 0:
            flash(request, "ตอนนี้ยังไม่มีฉากที่อนุมัติ กรุณาเข้าหน้าตอนเพื่ออนุมัติก่อน", "warn")
            return RedirectResponse("/queue", status_code=303)
        task_mode = job.celery_task_id or "colab-gpu:tela_h3_ref2va@split"
        is_loc = task_mode.startswith("local-preview")
        msg = _queue_episode(db, user, job.episode, None, local_only=is_loc, task_mode=None if is_loc else task_mode)
        if msg:
            flash(request, msg, "warn")
        else:
            db.commit()
            flash(request, f"ส่งตอนที่ {job.episode.episode_number} เข้าคิวเรนเดอร์ใหม่แล้ว", "ok")
        return RedirectResponse("/queue", status_code=303)
    finally:
        db.close()
