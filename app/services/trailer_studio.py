"""Series & Movie Trailer Studio — Commercial-grade trailer generator.

Features:
- Strict Series Completeness Gate (blocks trailer generation until series data is complete)
- Movie Trailer (60-90s, 3-Act cinematic arc) vs Series Trailer (30-45s, fast-cut hook + character showcase)
- LLM Trailer Director (via AI Gateway with deterministic fallback)
- Dramatic Narrator Voiceover (Google Gemini 2.5 TTS via AI Gateway / Edge-TTS Personas / F5-TTS)
- Crisp Thai Cinema Title Cards & Character Lower-Thirds (Pillow + Prompt font)
- Flexible Visuals: real rendered scene clips, optional Colab GPU shot gen, or Ken-Burns portrait/storyboard motion
- BGM + Auto-Ducking (`bgm_engine`)
- Dual-Aspect Export (9:16 Vertical Reels/TikTok + 16:9 Widescreen YouTube/Movie) + Cinema Poster + Social Copy Pack
- Background job execution with live JSON progress polling
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from app.config import settings
from app.services.bgm_engine import BGM_MOODS, mix_bgm_ducking
from app.services.character_sheet import is_real_portrait, list_character_refs, portrait_path_for
from app.services.ffmpeg_composer import mix_voice, probe_duration
from app.services.tts_engine import synthesize

_ACTIVE_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

TRAILER_TYPES: dict[str, dict[str, Any]] = {
    "movie": {
        "label": "เทรลเลอร์หนัง (Movie Trailer)",
        "badge": "60–90 วินาที · 3-Act Cinema",
        "desc": "โครงสร้างหนังโรง 3 องก์ (ปูเรื่อง → จุดแตกหัก → ไคลแม็กซ์) พร้อม Title Card ภาษาไทย เสียงพากย์บรรยาย และเพลงประกอบเร้าอารมณ์",
        "target_beats": 6,
        "beat_dur": 5.5,
        "card_dur": 2.4,
    },
    "series": {
        "label": "เทรลเลอร์ซีรีส์ (Series Trailer)",
        "badge": "30–45 วินาที · Fast-Cut Hook",
        "desc": "ตัดต่อกระชับสไตล์ซีรีส์แนวตั้ง เปิดด้วย Hook ทันที แนะนำตัวละครหลักพร้อมป้ายชื่อ และปิดท้ายด้วยปมชวนติดตามตอนแรก",
        "target_beats": 5,
        "beat_dur": 4.0,
        "card_dur": 2.0,
    },
}


def _series_lock(series_id: int) -> threading.Lock:
    with _LOCKS_GUARD:
        lk = _ACTIVE_LOCKS.get(series_id)
        if lk is None:
            lk = threading.Lock()
            _ACTIVE_LOCKS[series_id] = lk
        return lk


def trailer_dir(series_id: int) -> Path:
    d = settings.storage_path / f"series_{series_id}" / "trailer"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _status_file(series_id: int) -> Path:
    return trailer_dir(series_id) / "status.json"


def _meta_file(series_id: int) -> Path:
    return trailer_dir(series_id) / "meta.json"


def read_trailer_status(series_id: int) -> dict[str, Any]:
    p = _status_file(series_id)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"status": "idle", "progress": 0, "step": "", "error": ""}


def _write_status(series_id: int, status: str, progress: int, step: str, error: str = "") -> None:
    p = _status_file(series_id)
    payload = {
        "status": status,
        "progress": max(0, min(100, int(progress))),
        "step": step,
        "error": error,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def read_trailer_meta(series_id: int) -> dict[str, Any] | None:
    p = _meta_file(series_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        # Verify primary output still exists on disk
        tdir = trailer_dir(series_id)
        f9 = tdir / "trailer_9x16.mp4"
        f16 = tdir / "trailer_16x9.mp4"
        fp = tdir / "trailer_poster.jpg"
        if not f9.is_file():
            return None
        v = int(f9.stat().st_mtime)
        data["url_9x16"] = f"/media/series_{series_id}/trailer/trailer_9x16.mp4?v={v}"
        data["url_16x9"] = f"/media/series_{series_id}/trailer/trailer_16x9.mp4?v={v}" if f16.is_file() else ""
        data["poster_url"] = f"/media/series_{series_id}/trailer/trailer_poster.jpg?v={v}" if fp.is_file() else ""
        return data
    except Exception:
        return None


def delete_series_trailer(series_id: int) -> bool:
    d = settings.storage_path / f"series_{series_id}" / "trailer"
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
        return True
    return False


def _character_has_real_image(series_id: int, char: Any) -> Path | None:
    """Return path to a real portrait/reference photo for this character, or None."""
    p_path = portrait_path_for(series_id, char.id)
    if is_real_portrait(p_path):
        return p_path
    if getattr(char, "reference_image_path", None):
        rp = Path(char.reference_image_path)
        if is_real_portrait(rp):
            return rp
    refs = list_character_refs(series_id, char.id)
    for slot_key in ("front_neutral", "profile_side", "full_body", "expr_angry", "expr_sad", "outfit_alt"):
        if slot_key in refs:
            cand = Path(refs[slot_key]["path"])
            if cand.is_file() and cand.stat().st_size > 1000:
                return cand
    return None


def check_series_trailer_readiness(series: Any, lang: str = "en") -> dict[str, Any]:
    """Strict completeness gate required before generating a Movie/Series Trailer."""
    is_th = lang == "th"
    title = (getattr(series, "title", "") or "").strip()
    synopsis = (getattr(series, "synopsis", "") or "").strip()
    genre = (getattr(series, "genre", "") or "").strip()
    chars = list(getattr(series, "characters", []) or [])
    episodes = sorted(list(getattr(series, "episodes", []) or []), key=lambda e: getattr(e, "episode_number", 0))

    meta_ok = len(title) >= 2 and len(synopsis) >= 20 and len(genre) >= 2
    chars_with_prompt = [c for c in chars if len((getattr(c, "appearance_prompt", "") or "").strip()) >= 10]
    chars_with_portrait = [c for c in chars if _character_has_real_image(series.id, c) is not None]

    all_scenes = []
    rendered_clips = 0
    for ep in episodes:
        for sc in sorted(list(getattr(ep, "scenes", []) or []), key=lambda s: getattr(s, "scene_order", 0)):
            all_scenes.append(sc)
            cp = getattr(sc, "clip_path", "") or ""
            if cp and Path(cp).is_file() and Path(cp).stat().st_size > 5000:
                rendered_clips += 1

    valid_script_scenes = [
        sc for sc in all_scenes
        if len((getattr(sc, "dialogue_text", "") or "").strip()) >= 4
        and len((getattr(sc, "visual_prompt", "") or "").strip()) >= 8
    ]

    checks = [
        {
            "key": "series_meta",
            "label": "ข้อมูลเรื่องครบ (ชื่อเรื่อง + เรื่องย่อ ≥ 20 ตัวอักษร + แนวเรื่อง)" if is_th else "Series overview complete (title, genre, synopsis ≥ 20 chars)",
            "ok": meta_ok,
            "detail": (f"เรื่องย่อ {len(synopsis)} ตัวอักษร · แนว {genre or '-'}" if is_th else f"Synopsis {len(synopsis)} chars · Genre {genre or '-'}"),
            "fix_url": f"/studio/series/{series.id}",
            "fix_label": "ดูหน้าซีรีส์" if is_th else "Edit series",
        },
        {
            "key": "characters_profile",
            "label": "มีตัวละครพร้อมคำบรรยายลักษณะอย่างน้อย 1 คน" if is_th else "At least 1 character with visual description",
            "ok": len(chars_with_prompt) >= 1,
            "detail": (f"ครบ {len(chars_with_prompt)}/{len(chars)} ตัวละคร" if is_th else f"{len(chars_with_prompt)}/{len(chars)} characters described"),
            "fix_url": f"/studio/series/{series.id}/characters",
            "fix_label": "จัดการตัวละคร" if is_th else "Manage cast",
        },
        {
            "key": "character_portrait",
            "label": "อัปโหลดรูปหน้าตัวละครจริง (Portrait / Multi-Ref) อย่างน้อย 1 คน" if is_th else "At least 1 character with real portrait photo",
            "ok": len(chars_with_portrait) >= 1,
            "detail": (f"มีรูปจริงแล้ว {len(chars_with_portrait)}/{len(chars)} ตัวละคร" if is_th else f"{len(chars_with_portrait)}/{len(chars)} portraits uploaded"),
            "fix_url": f"/studio/series/{series.id}/characters",
            "fix_label": "อัปโหลดรูปตัวละคร" if is_th else "Upload portrait",
        },
        {
            "key": "episodes_exist",
            "label": "มีตอนในซีรีส์อย่างน้อย 1 ตอน" if is_th else "At least 1 episode created",
            "ok": len(episodes) >= 1,
            "detail": (f"มีทั้งหมด {len(episodes)} ตอน" if is_th else f"{len(episodes)} episodes"),
            "fix_url": f"/studio/series/{series.id}",
            "fix_label": "เพิ่มตอนใหม่" if is_th else "Add episode",
        },
        {
            "key": "scenes_script",
            "label": "มีซีนที่มีบทพูดและพรอมป์ภาพครบอย่างน้อย 2 ซีน" if is_th else "At least 2 scenes with dialogue and visual prompt",
            "ok": len(valid_script_scenes) >= 2,
            "detail": (f"พร้อมใช้งาน {len(valid_script_scenes)} ซีน (มีคลิปเรนเดอร์แล้ว {rendered_clips} คลิป)" if is_th else f"{len(valid_script_scenes)} scripted scenes ({rendered_clips} rendered clips)"),
            "fix_url": f"/studio/episodes/{episodes[0].id}" if episodes else f"/studio/series/{series.id}",
            "fix_label": "เขียนบท/แก้ซีน" if is_th else "Edit scenes",
        },
    ]

    passed = sum(1 for c in checks if c["ok"])
    total = len(checks)
    missing = [c["label"] for c in checks if not c["ok"]]
    return {
        "ready": passed == total,
        "score_pct": int(round((passed / total) * 100)) if total else 0,
        "passed_count": passed,
        "total_count": total,
        "checks": checks,
        "missing": missing,
        "stats": {
            "episodes": len(episodes),
            "scenes": len(all_scenes),
            "valid_scenes": len(valid_script_scenes),
            "characters": len(chars),
            "portraits": len(chars_with_portrait),
            "rendered_clips": rendered_clips,
        },
    }


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        settings.font_path,
        "/usr/share/fonts/truetype/prompt/Prompt-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/tahoma.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    for path in candidates:
        if path and Path(path).is_file():
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    lines: list[str] = []
    for para in text.splitlines():
        para = para.strip()
        if not para:
            continue
        cur = ""
        for ch in para:
            test = cur + ch
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] - bbox[0] <= max_width or not cur:
                cur = test
            else:
                lines.append(cur.strip())
                cur = ch
        if cur.strip():
            lines.append(cur.strip())
    return lines[:5]


def _render_title_card_png(
    dest: Path,
    headline: str,
    subtitle: str = "",
    kicker: str = "",
    size: tuple[int, int] = (720, 1280),
    accent: tuple[int, int, int] = (232, 185, 92),
) -> Path:
    """Render a crisp dark cinema Thai title card via Pillow."""
    w, h = size
    img = Image.new("RGB", (w, h), (9, 10, 16))
    draw = ImageDraw.Draw(img)

    # Subtle vertical cinema gradient + warm gold radial vignette feel
    for y in range(h):
        ratio = abs((y / max(1, h - 1)) - 0.5) * 2.0
        r = int(20 * (1 - ratio) + 6 * ratio)
        g = int(17 * (1 - ratio) + 7 * ratio)
        b = int(28 * (1 - ratio) + 12 * ratio)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Cinema letterbox bars & hairline gold frame
    bar = int(h * 0.08)
    draw.rectangle([(0, 0), (w, bar)], fill=(0, 0, 0))
    draw.rectangle([(0, h - bar), (w, h)], fill=(0, 0, 0))
    draw.line([(int(w * 0.14), int(h * 0.36)), (int(w * 0.86), int(h * 0.36))], fill=accent, width=2)
    draw.line([(int(w * 0.14), int(h * 0.66)), (int(w * 0.86), int(h * 0.66))], fill=accent, width=2)

    f_kicker = _load_font(max(20, int(w * 0.036)))
    f_head = _load_font(max(36, int(w * 0.072)))
    f_sub = _load_font(max(22, int(w * 0.04)))

    center_y = int(h * 0.44)
    if kicker:
        kb = draw.textbbox((0, 0), kicker, font=f_kicker)
        kw = kb[2] - kb[0]
        draw.text(((w - kw) // 2, int(h * 0.38)), kicker, font=f_kicker, fill=accent)

    head_lines = _wrap_text(draw, headline, f_head, int(w * 0.82))
    y = center_y
    for ln in head_lines:
        bb = draw.textbbox((0, 0), ln, font=f_head)
        lw, lh = bb[2] - bb[0], bb[3] - bb[1]
        draw.text(((w - lw) // 2 + 2, y + 2), ln, font=f_head, fill=(0, 0, 0))
        draw.text(((w - lw) // 2, y), ln, font=f_head, fill=(248, 249, 252))
        y += lh + 14

    if subtitle:
        sub_lines = _wrap_text(draw, subtitle, f_sub, int(w * 0.8))
        y += 14
        for ln in sub_lines:
            bb = draw.textbbox((0, 0), ln, font=f_sub)
            lw, lh = bb[2] - bb[0], bb[3] - bb[1]
            draw.text(((w - lw) // 2, y), ln, font=f_sub, fill=(208, 214, 228))
            y += lh + 8

    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest, "PNG")
    return dest


def _compose_beat_frame_png(
    dest: Path,
    source_image: Path | None,
    character_name: str,
    character_role: str,
    caption_line: str,
    size: tuple[int, int] = (720, 1280),
) -> Path:
    """Create a 9:16 cinematic frame from a character portrait/storyboard with lower-third."""
    w, h = size
    if source_image and source_image.is_file():
        try:
            src = Image.open(source_image).convert("RGB")
            sw, sh = src.size
            scale = max(w / max(1, sw), h / max(1, sh))
            nw, nh = int(sw * scale), int(sh * scale)
            src = src.resize((nw, nh), Image.Resampling.LANCZOS)
            left = max(0, (nw - w) // 2)
            top = max(0, int((nh - h) * 0.22))
            img = src.crop((left, top, left + w, top + h))
            # Subtle cinema contrast & moody grade
            img = ImageEnhance.Contrast(img).enhance(1.12)
            img = ImageEnhance.Color(img).enhance(0.92)
        except Exception:
            img = Image.new("RGB", (w, h), (16, 18, 26))
    else:
        img = Image.new("RGB", (w, h), (16, 18, 26))

    # Dark lower gradient overlay for legibility
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    grad_start = int(h * 0.58)
    for y in range(grad_start, h):
        alpha = int(215 * ((y - grad_start) / max(1, h - grad_start)))
        odraw.line([(0, y), (w, y)], fill=(6, 8, 14, alpha))
    # Top letterbox & subtle top shadow
    odraw.rectangle([(0, 0), (w, int(h * 0.06))], fill=(0, 0, 0, 235))
    odraw.rectangle([(0, int(h * 0.94)), (w, h)], fill=(0, 0, 0, 235))
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(img)
    f_name = _load_font(34)
    f_role = _load_font(20)
    f_cap = _load_font(28)

    if character_name:
        bx = 44
        by = int(h * 0.72)
        draw.rectangle([(bx, by), (bx + 6, by + 56)], fill=(232, 185, 92))
        draw.text((bx + 20, by - 2), character_name, font=f_name, fill=(255, 255, 255))
        if character_role:
            draw.text((bx + 20, by + 38), character_role, font=f_role, fill=(232, 185, 92))

    if caption_line:
        lines = _wrap_text(draw, caption_line, f_cap, w - 96)
        cy = int(h * 0.81)
        for ln in lines[:2]:
            bb = draw.textbbox((0, 0), ln, font=f_cap)
            lw, lh = bb[2] - bb[0], bb[3] - bb[1]
            draw.text(((w - lw) // 2 + 2, cy + 2), ln, font=f_cap, fill=(0, 0, 0))
            draw.text(((w - lw) // 2, cy), ln, font=f_cap, fill=(246, 248, 252))
            cy += lh + 8

    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest, "PNG")
    return dest


def _image_to_motion_clip(
    image_path: Path,
    dest_mp4: Path,
    duration_s: float,
    zoom_in: bool = True,
    fade_s: float = 0.35,
    size: tuple[int, int] = (720, 1280),
) -> None:
    """Convert a still frame/title-card PNG into a smooth Ken-Burns MP4 with silent stereo track."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ไม่พบ ffmpeg บนเซิร์ฟเวอร์")
    w, h = size
    fps = 24
    frames = max(24, int(round(duration_s * fps)))
    if zoom_in:
        z_expr = f"min(zoom+0.0011,1.14)"
    else:
        z_expr = f"if(lte(zoom,1.0),1.12,max(1.0,zoom-0.0010))"
    fade_out_st = max(0.1, duration_s - fade_s)
    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
        f"zoompan=z='{z_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={w}x{h}:fps={fps},"
        f"fade=t=in:st=0:d={fade_s:.2f},fade=t=out:st={fade_out_st:.2f}:d={fade_s:.2f},format=yuv420p"
    )
    subprocess.run(
        [
            ffmpeg, "-y",
            "-loop", "1", "-i", str(image_path),
            "-f", "lavfi", "-t", f"{duration_s:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{duration_s:.2f}",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-shortest",
            str(dest_mp4),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )


def _trim_scene_clip(src_mp4: Path, dest_mp4: Path, duration_s: float, size: tuple[int, int] = (720, 1280)) -> None:
    """Trim & normalize an existing rendered scene clip for trailer assembly."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ไม่พบ ffmpeg บนเซิร์ฟเวอร์")
    w, h = size
    src_dur = probe_duration(src_mp4)
    start_s = 0.0
    if src_dur > duration_s + 1.0:
        start_s = min(1.0, (src_dur - duration_s) * 0.25)
    fade_s = 0.25
    fade_out_st = max(0.1, duration_s - fade_s)
    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
        f"fps=24,eq=contrast=1.06:saturation=1.04,"
        f"fade=t=in:st=0:d={fade_s:.2f},fade=t=out:st={fade_out_st:.2f}:d={fade_s:.2f},format=yuv420p"
    )
    subprocess.run(
        [
            ffmpeg, "-y",
            "-ss", f"{start_s:.2f}", "-t", f"{duration_s:.2f}", "-i", str(src_mp4),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k",
            str(dest_mp4),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )


def _concat_segments_fast(segments: list[Path], dest: Path) -> None:
    """Fast normalized concat for trailer segments (each segment already has fade-in/out)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ไม่พบ ffmpeg บนเซิร์ฟเวอร์")
    lst = dest.parent / "concat_list.txt"
    lst.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in segments), encoding="utf-8")
    # Try stream-copy first (instant); fallback to fast single-pass re-encode if codecs differ
    try:
        subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(dest)],
            check=True,
            capture_output=True,
            timeout=60,
        )
        if dest.is_file() and dest.stat().st_size > 10_000:
            return
    except Exception:
        pass
    subprocess.run(
        [
            ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k", "-movflags", "+faststart",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=180,
    )


def _render_16x9_widescreen(src_9x16: Path, dest_16x9: Path) -> None:
    """Create a 16:9 widescreen cinema version (blurred ambient sidebars + sharp center frame)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return
    fc = (
        "[0:v]scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,boxblur=22:2,eq=brightness=-0.18[bg];"
        "[0:v]scale=-2:720[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
    )
    subprocess.run(
        [
            ffmpeg, "-y", "-i", str(src_9x16),
            "-filter_complex", fc,
            "-map", "[v]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(dest_16x9),
        ],
        check=True,
        capture_output=True,
        timeout=180,
    )


def _render_trailer_poster(
    dest: Path,
    series_title: str,
    genre_label: str,
    tagline: str,
    release_label: str,
    portrait_paths: list[Path],
    trailer_type: str,
) -> Path:
    """Generate a 1080x1600 Cinema Key-Art Poster combining character portraits & Thai typography."""
    w, h = 1080, 1600
    poster = Image.new("RGB", (w, h), (10, 11, 18))

    # Background / Hero portrait(s)
    valid_imgs = [p for p in portrait_paths if p and p.is_file()][:3]
    if len(valid_imgs) == 1:
        try:
            im = Image.open(valid_imgs[0]).convert("RGB")
            sc = max(w / im.width, int(h * 0.85) / im.height)
            im = im.resize((int(im.width * sc), int(im.height * sc)), Image.Resampling.LANCZOS)
            left = max(0, (im.width - w) // 2)
            poster.paste(im.crop((left, 0, left + w, min(im.height, h))), (0, 0))
        except Exception:
            pass
    elif len(valid_imgs) >= 2:
        # Triptych / Split collage with lead in center
        cols = len(valid_imgs)
        col_w = w // cols
        for i, p in enumerate(valid_imgs):
            try:
                im = Image.open(p).convert("RGB")
                sc = max(col_w / im.width, int(h * 0.78) / im.height)
                im = im.resize((int(im.width * sc), int(im.height * sc)), Image.Resampling.LANCZOS)
                lx = max(0, (im.width - col_w) // 2)
                crop = im.crop((lx, 0, lx + col_w, min(im.height, int(h * 0.82))))
                poster.paste(crop, (i * col_w, 0))
            except Exception:
                continue

    # Rich cinematic vignette gradient
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for y in range(int(h * 0.42), h):
        a = int(248 * ((y - h * 0.42) / (h * 0.58)) ** 1.15)
        od.line([(0, y), (w, y)], fill=(8, 9, 15, min(252, a)))
    for y in range(0, int(h * 0.16)):
        a = int(170 * (1 - y / (h * 0.16)))
        od.line([(0, y), (w, y)], fill=(8, 9, 15, a))
    poster = Image.alpha_composite(poster.convert("RGBA"), overlay).convert("RGB")
    poster = ImageEnhance.Contrast(poster).enhance(1.08)

    draw = ImageDraw.Draw(poster)
    gold = (234, 188, 96)
    f_badge = _load_font(28)
    f_title = _load_font(86)
    f_tag = _load_font(36)
    f_rel = _load_font(30)

    kicker = "OFFICIAL MOVIE TRAILER" if trailer_type == "movie" else "OFFICIAL SERIES TRAILER"
    kb = draw.textbbox((0, 0), kicker, font=f_badge)
    draw.text(((w - (kb[2] - kb[0])) // 2, 56), kicker, font=f_badge, fill=gold)

    # Genre pill
    if genre_label:
        gb = draw.textbbox((0, 0), genre_label, font=f_badge)
        gw = gb[2] - gb[0]
        draw.text(((w - gw) // 2, int(h * 0.63)), f"• {genre_label} •", font=f_badge, fill=gold)

    # Main Title
    tlines = _wrap_text(draw, series_title, f_title, w - 120)
    ty = int(h * 0.67)
    for ln in tlines[:2]:
        bb = draw.textbbox((0, 0), ln, font=f_title)
        lw, lh = bb[2] - bb[0], bb[3] - bb[1]
        draw.text(((w - lw) // 2 + 3, ty + 3), ln, font=f_title, fill=(0, 0, 0))
        draw.text(((w - lw) // 2, ty), ln, font=f_title, fill=(255, 255, 255))
        ty += lh + 16

    # Tagline
    if tagline:
        slines = _wrap_text(draw, tagline, f_tag, w - 160)
        ty += 18
        for ln in slines[:2]:
            bb = draw.textbbox((0, 0), ln, font=f_tag)
            lw, lh = bb[2] - bb[0], bb[3] - bb[1]
            draw.text(((w - lw) // 2, ty), ln, font=f_tag, fill=(214, 220, 232))
            ty += lh + 10

    # Release label footer
    rel = (release_label or "เร็วๆ นี้ · COMING SOON").strip()
    rb = draw.textbbox((0, 0), rel, font=f_rel)
    draw.line([(w // 2 - 180, h - 138), (w // 2 + 180, h - 138)], fill=gold, width=2)
    draw.text(((w - (rb[2] - rb[0])) // 2, h - 118), rel, font=f_rel, fill=gold)

    dest.parent.mkdir(parents=True, exist_ok=True)
    poster.save(dest, "JPEG", quality=92)
    return dest


def _plan_trailer_with_llm(
    series_title: str,
    synopsis: str,
    genre: str,
    trailer_type: str,
    characters: list[dict[str, Any]],
    scenes: list[dict[str, Any]],
    custom_tagline: str,
    release_label: str,
    ai_gateway_key: str,
) -> dict[str, Any]:
    """Use AI Gateway LLM to plan dramatic trailer beats, voiceover, title cards & social copy."""
    spec = TRAILER_TYPES.get(trailer_type, TRAILER_TYPES["series"])
    target_beats = spec["target_beats"]

    # Deterministic high-drama fallback plan
    char_names = [c["name"] for c in characters] or ["ตัวเอก"]
    fallback_beats: list[dict[str, Any]] = []
    if scenes:
        step = max(1, len(scenes) // target_beats)
        picked = [scenes[min(len(scenes) - 1, i * step)] for i in range(target_beats)]
    else:
        picked = []

    acts_movie = ["องก์ 1 · จุดเริ่มต้น", "องก์ 1 · ความลับ", "องก์ 2 · จุดแตกหัก", "องก์ 2 · การเผชิญหน้า", "องก์ 3 · ไคลแม็กซ์", "องก์ 3 · บทสรุป"]
    acts_series = ["เปิดปม", "แนะนำตัวละคร", "ความขัดแย้ง", "จุดหักมุม", "ทิ้งท้ายชวนดู"]
    acts = acts_movie if trailer_type == "movie" else acts_series

    for idx in range(target_beats):
        sc = picked[idx] if idx < len(picked) else {}
        ch = characters[idx % len(characters)] if characters else {"id": None, "name": char_names[0], "role": ""}
        dlg = (sc.get("dialogue_text") or "").strip()
        if ":" in dlg:
            dlg = dlg.split(":", 1)[1].strip()
        narr = dlg[:110] if dlg else f"เมื่อความจริงที่ถูกซ่อนไว้กำลังจะถูกเปิดเผย... {series_title}"
        fallback_beats.append({
            "act": acts[idx % len(acts)],
            "title_card": acts[idx % len(acts)] if (trailer_type == "movie" and idx in (0, 2, 4)) else "",
            "narrator_line": narr,
            "character_name": sc.get("speaker_name") or ch.get("name") or "",
            "character_id": sc.get("speaker_character_id") or ch.get("id"),
            "scene_id": sc.get("id"),
            "duration_s": spec["beat_dur"],
        })

    default_tagline = custom_tagline.strip() or (
        f"ทุกความลับมีราคาที่ต้องจ่าย..." if trailer_type == "movie" else f"พลาดไม่ได้แม้แต่วินาทีเดียว"
    )
    fallback_plan = {
        "opening_card": "จากสตูดิโอ Vertical Drama Studio" if trailer_type == "movie" else "ตัวอย่างซีรีส์อย่างเป็นทางการ",
        "tagline": default_tagline,
        "release_label": release_label.strip() or "เร็วๆ นี้ · COMING SOON",
        "beats": fallback_beats,
        "social_caption": f"🎬 ตัวอย่างอย่างเป็นทางการ «{series_title}»\n{default_tagline}\n\n{synopsis[:180]}",
        "hashtags": f"#{re.sub(r'[^0-9A-Za-zก-๙]+', '', series_title)[:24]} #ซีรีส์แนวตั้ง #ตัวอย่างซีรีส์ #DramaStudio #Trailer",
        "source": "deterministic",
    }

    if not ai_gateway_key.strip():
        return fallback_plan

    char_brief = "\n".join(f"- {c['name']} ({c['role']}): {c['appearance'][:90]}" for c in characters[:6])
    scene_brief = "\n".join(
        f"- scene_id={s['id']} (Ep{s['ep_num']}): {s['dialogue_text'][:90]}"
        for s in scenes[:14]
    )
    prompt = (
        f"คุณคือผู้กำกับตัดต่อเทรลเลอร์มืออาชีพระดับ Netflix / โรงภาพยนตร์\n"
        f"จงวางแผน {spec['label']} สำหรับเรื่อง «{series_title}» (แนว: {genre})\n"
        f"เรื่องย่อ: {synopsis[:500]}\n"
        f"ตัวละคร:\n{char_brief}\n"
        f"ฉากที่มี:\n{scene_brief}\n\n"
        f"ตอบเป็น JSON เท่านั้น (ห้ามมี markdown fence) รูปแบบ:\n"
        f'{{"opening_card":"ข้อความเปิดสั้นๆภาษาไทย",'
        f'"tagline":"สโลแกนเด็ดภาษาไทย 1 บรรทัด",'
        f'"beats":[{{"act":"ชื่อช่วง","title_card":"ข้อความคั่นสั้นๆหรือว่าง","narrator_line":"บทพากย์เสียงบรรยายภาษาไทยสั้นทรงพลัง 1 ประโยค","character_name":"ชื่อตัวละคร","scene_id":0}}],'
        f'"social_caption":"แคปชันโปรโมตภาษาไทยชวนดู 2-3 บรรทัด",'
        f'"hashtags":"#แท็ก1 #แท็ก2 #แท็ก3 #แท็ก4"}}\n'
        f"สร้าง beats ทั้งหมด {target_beats} ช่วง ให้เร้าใจและสอดคล้องกับเนื้อเรื่อง"
    )
    try:
        r = httpx.post(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/chat/completions",
            headers={"Authorization": f"Bearer {ai_gateway_key.strip()}", "Content-Type": "application/json"},
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.75,
                "max_tokens": 1100,
            },
            timeout=45,
        )
        if r.status_code == 200:
            content = (((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            m = re.search(r"\{[\s\S]*\}", content)
            if m:
                parsed = json.loads(m.group(0))
                raw_beats = parsed.get("beats") or []
                if isinstance(raw_beats, list) and len(raw_beats) >= 3:
                    merged_beats = []
                    for i, b in enumerate(raw_beats[:target_beats]):
                        fb = fallback_beats[min(i, len(fallback_beats) - 1)]
                        merged_beats.append({
                            "act": str(b.get("act") or fb["act"])[:48],
                            "title_card": str(b.get("title_card") or "")[:64],
                            "narrator_line": str(b.get("narrator_line") or fb["narrator_line"])[:180],
                            "character_name": str(b.get("character_name") or fb["character_name"])[:48],
                            "character_id": fb.get("character_id"),
                            "scene_id": int(b.get("scene_id") or 0) or fb.get("scene_id"),
                            "duration_s": spec["beat_dur"],
                        })
                    return {
                        "opening_card": str(parsed.get("opening_card") or fallback_plan["opening_card"])[:70],
                        "tagline": (custom_tagline.strip() or str(parsed.get("tagline") or fallback_plan["tagline"]))[:120],
                        "release_label": release_label.strip() or "เร็วๆ นี้ · COMING SOON",
                        "beats": merged_beats,
                        "social_caption": str(parsed.get("social_caption") or fallback_plan["social_caption"])[:600],
                        "hashtags": str(parsed.get("hashtags") or fallback_plan["hashtags"])[:240],
                        "source": "llm",
                    }
    except Exception:
        pass
    return fallback_plan


def generate_series_trailer_sync(
    series_id: int,
    trailer_type: str = "series",
    bgm_mood: str = "revenge",
    narrator_voice: str = "google-orus",
    custom_tagline: str = "",
    release_label: str = "เร็วๆ นี้ · COMING SOON",
) -> dict[str, Any]:
    """Build complete Movie/Series Trailer (9:16 + 16:9 + Poster + Social Pack) synchronously."""
    from app.database import SessionLocal
    from app.models import ApiKey, SeriesProject
    from app.security import decrypt_secret

    trailer_type = trailer_type if trailer_type in TRAILER_TYPES else "series"
    spec = TRAILER_TYPES[trailer_type]
    lock = _series_lock(series_id)
    if not lock.acquire(blocking=False):
        raise RuntimeError("กำลังสร้างเทรลเลอร์ของซีรีส์นี้อยู่แล้ว กรุณารอสักครู่")

    db = SessionLocal()
    work_dir = trailer_dir(series_id) / ".work"
    try:
        series = db.get(SeriesProject, series_id)
        if series is None:
            raise RuntimeError("ไม่พบซีรีส์ที่ต้องการ")
        readiness = check_series_trailer_readiness(series)
        if not readiness["ready"]:
            raise RuntimeError("ข้อมูลซีรีส์ยังไม่ครบตามเกณฑ์: " + ", ".join(readiness["missing"]))

        _write_status(series_id, "running", 8, "กำลังเตรียมข้อมูลซีรีส์และวางสคริปต์เทรลเลอร์...")

        def _key(provider: str) -> str:
            row = (
                db.query(ApiKey)
                .filter(ApiKey.user_id == series.user_id, ApiKey.provider == provider)
                .one_or_none()
            )
            return decrypt_secret(row.encrypted_key) if row else ""

        gw_key = _key("ai_gateway")
        el_key = _key("elevenlabs")
        gem_key = _key("gemini")

        role_labels = {"protagonist": "ตัวละครหลัก", "antagonist": "ตัวร้าย", "supporting": "ตัวละครสมทบ"}
        chars_data = []
        char_img_map: dict[int, Path] = {}
        char_name_img: dict[str, Path] = {}
        char_role_map: dict[str, str] = {}
        portrait_list: list[Path] = []
        for c in series.characters:
            img_p = _character_has_real_image(series.id, c)
            if img_p:
                char_img_map[c.id] = img_p
                char_name_img[(c.name or "").strip()] = img_p
                portrait_list.append(img_p)
            char_role_map[(c.name or "").strip()] = role_labels.get(c.role_type, c.role_type)
            chars_data.append({
                "id": c.id,
                "name": c.name,
                "role": role_labels.get(c.role_type, c.role_type),
                "appearance": c.appearance_prompt or "",
            })

        scenes_data = []
        scene_clip_map: dict[int, Path] = {}
        scene_sb_map: dict[int, Path] = {}
        for ep in sorted(series.episodes, key=lambda e: e.episode_number):
            ep_dir = settings.storage_path / f"series_{series.id}" / "episodes" / str(ep.id)
            for sc in sorted(ep.scenes, key=lambda s: s.scene_order):
                if sc.clip_path and Path(sc.clip_path).is_file() and Path(sc.clip_path).stat().st_size > 5000:
                    scene_clip_map[sc.id] = Path(sc.clip_path)
                sb = ep_dir / f"storyboard_scene_{sc.id}.png"
                if sb.is_file():
                    scene_sb_map[sc.id] = sb
                sp = next((c.name for c in series.characters if c.id == sc.speaker_character_id), "")
                scenes_data.append({
                    "id": sc.id,
                    "ep_num": ep.episode_number,
                    "dialogue_text": sc.dialogue_text or "",
                    "visual_prompt": sc.visual_prompt or "",
                    "speaker_character_id": sc.speaker_character_id,
                    "speaker_name": sp,
                })

        plan = _plan_trailer_with_llm(
            series.title,
            series.synopsis or "",
            series.genre or "drama",
            trailer_type,
            chars_data,
            scenes_data,
            custom_tagline,
            release_label,
            gw_key,
        )

        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)

        segments: list[Path] = []
        seg_idx = 0

        # 1. Opening Cinema Card
        _write_status(series_id, "running", 20, "กำลังสร้างฉากเปิด (Opening Title Card)...")
        open_png = _render_title_card_png(
            work_dir / "open_card.png",
            headline=plan["opening_card"],
            subtitle=series.title if trailer_type == "series" else "",
            kicker="VERTICAL DRAMA STUDIO PRESENTS",
        )
        open_mp4 = work_dir / f"seg_{seg_idx:02d}_open.mp4"
        _image_to_motion_clip(open_png, open_mp4, duration_s=spec["card_dur"], zoom_in=True)
        segments.append(open_mp4)
        seg_idx += 1

        # 2. Build each trailer beat (optional mid-card + visual clip + narrator TTS)
        beats = plan["beats"]
        total_beats = max(1, len(beats))
        voice_provider_used = "silent"
        for i, beat in enumerate(beats):
            pct = 25 + int((i / total_beats) * 48)
            _write_status(series_id, "running", pct, f"กำลังสร้างช่วงที่ {i + 1}/{total_beats}: {beat.get('act', '')}...")

            # Optional dramatic inter-title card for Movie Trailer
            if beat.get("title_card") and trailer_type == "movie":
                card_png = _render_title_card_png(
                    work_dir / f"mid_card_{i}.png",
                    headline=beat["title_card"],
                    kicker=f"ACT {min(3, (i // 2) + 1)}",
                )
                card_mp4 = work_dir / f"seg_{seg_idx:02d}_card.mp4"
                _image_to_motion_clip(card_png, card_mp4, duration_s=1.8, zoom_in=(i % 2 == 0))
                segments.append(card_mp4)
                seg_idx += 1

            # Synthesize narrator voiceover for this beat
            narr_text = (beat.get("narrator_line") or "").strip()
            audio_mp3 = work_dir / f"beat_{i}_voice.mp3"
            voice_ok = False
            if narr_text:
                prov = synthesize(
                    narr_text,
                    narrator_voice or "google-orus",
                    audio_mp3,
                    el_key,
                    ai_gateway_key=gw_key,
                    ai_gateway_url=settings.ai_gateway_url,
                    google_key=gem_key,
                )
                if prov != "silent" and audio_mp3.is_file() and audio_mp3.stat().st_size > 200:
                    voice_ok = True
                    voice_provider_used = prov

            beat_dur = float(beat.get("duration_s") or spec["beat_dur"])
            if voice_ok:
                v_dur = probe_duration(audio_mp3)
                beat_dur = max(beat_dur, min(9.0, v_dur + 0.5))

            raw_clip = work_dir / f"beat_{i}_raw.mp4"
            sid = beat.get("scene_id")
            if sid and sid in scene_clip_map:
                _trim_scene_clip(scene_clip_map[sid], raw_clip, duration_s=beat_dur)
            else:
                cname = (beat.get("character_name") or "").strip()
                cid = beat.get("character_id")
                src_img = (
                    (scene_sb_map.get(sid) if sid else None)
                    or (char_img_map.get(cid) if cid else None)
                    or char_name_img.get(cname)
                    or (portrait_list[i % len(portrait_list)] if portrait_list else None)
                )
                frame_png = _compose_beat_frame_png(
                    work_dir / f"beat_{i}_frame.png",
                    source_image=src_img,
                    character_name=cname if trailer_type == "series" or i < 3 else "",
                    character_role=char_role_map.get(cname, ""),
                    caption_line=narr_text if not voice_ok else "",
                )
                _image_to_motion_clip(frame_png, raw_clip, duration_s=beat_dur, zoom_in=(i % 2 == 0))

            final_beat = work_dir / f"seg_{seg_idx:02d}_beat.mp4"
            if voice_ok:
                mix_voice(raw_clip, audio_mp3, final_beat)
            else:
                shutil.copyfile(raw_clip, final_beat)
            segments.append(final_beat)
            seg_idx += 1

        # 3. Closing Title Card (Series Title + Tagline + Release Label)
        _write_status(series_id, "running", 76, "กำลังสร้างฉากปิดท้าย (Title Reveal & Release Card)...")
        close_png = _render_title_card_png(
            work_dir / "close_card.png",
            headline=series.title,
            subtitle=f"{plan['tagline']}\n{plan['release_label']}",
            kicker="OFFICIAL MOVIE TRAILER" if trailer_type == "movie" else "OFFICIAL SERIES TRAILER",
        )
        close_mp4 = work_dir / f"seg_{seg_idx:02d}_close.mp4"
        _image_to_motion_clip(close_png, close_mp4, duration_s=3.2, zoom_in=False)
        segments.append(close_mp4)

        # 4. Concatenate + BGM Auto-Ducking
        _write_status(series_id, "running", 82, "กำลังรวมคลิปทั้งหมดและมิกซ์เพลง BGM (Auto-Ducking)...")
        tdir = trailer_dir(series_id)
        raw_master = work_dir / "trailer_raw_9x16.mp4"
        _concat_segments_fast(segments, raw_master)

        final_9x16 = tdir / "trailer_9x16.mp4"
        mood = bgm_mood if bgm_mood in BGM_MOODS else "revenge"
        mixed = False
        if mood != "none":
            mixed = bool(
                mix_bgm_ducking(
                    raw_master,
                    final_9x16,
                    bgm_mood=mood,
                    bgm_volume=0.22,
                    auto_duck=True,
                )
            )
        if not mixed or not final_9x16.is_file():
            shutil.copyfile(raw_master, final_9x16)

        # 5. Export 16:9 Widescreen Cinema Version
        _write_status(series_id, "running", 90, "กำลังสร้างเวอร์ชันจอกว้าง 16:9 (YouTube / Movie)...")
        final_16x9 = tdir / "trailer_16x9.mp4"
        try:
            _render_16x9_widescreen(final_9x16, final_16x9)
        except Exception:
            pass

        # 6. Render Cinema Poster
        _write_status(series_id, "running", 95, "กำลังออกแบบโปสเตอร์โปรโมต (Key-Art Poster)...")
        final_poster = tdir / "trailer_poster.jpg"
        _render_trailer_poster(
            final_poster,
            series_title=series.title,
            genre_label=series.genre or "Drama",
            tagline=plan["tagline"],
            release_label=plan["release_label"],
            portrait_paths=portrait_list,
            trailer_type=trailer_type,
        )

        dur_s = round(probe_duration(final_9x16), 1)
        meta = {
            "series_id": series.id,
            "series_title": series.title,
            "trailer_type": trailer_type,
            "trailer_label": spec["label"],
            "bgm_mood": mood,
            "narrator_voice": narrator_voice,
            "voice_provider": voice_provider_used,
            "duration_s": dur_s,
            "beat_count": len(beats),
            "opening_card": plan["opening_card"],
            "tagline": plan["tagline"],
            "release_label": plan["release_label"],
            "beats": beats,
            "social_caption": plan["social_caption"],
            "hashtags": plan["hashtags"],
            "plan_source": plan.get("source", "deterministic"),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        _meta_file(series_id).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        _write_status(series_id, "ready", 100, f"สร้าง{spec['label']}สำเร็จ ({dur_s} วินาที)")
        return read_trailer_meta(series_id) or meta
    except Exception as exc:
        _write_status(series_id, "failed", 0, "สร้างเทรลเลอร์ไม่สำเร็จ", error=str(exc)[:300])
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        db.close()
        lock.release()


def start_trailer_job(
    series_id: int,
    trailer_type: str = "series",
    bgm_mood: str = "revenge",
    narrator_voice: str = "google-orus",
    custom_tagline: str = "",
    release_label: str = "เร็วๆ นี้ · COMING SOON",
) -> bool:
    """Spawn a background daemon thread to generate the series/movie trailer."""
    st = read_trailer_status(series_id)
    if st.get("status") == "running" and _series_lock(series_id).locked():
        return False

    _write_status(series_id, "running", 3, "กำลังเริ่มคิวสร้างเทรลเลอร์...")

    def _worker() -> None:
        try:
            generate_series_trailer_sync(
                series_id=series_id,
                trailer_type=trailer_type,
                bgm_mood=bgm_mood,
                narrator_voice=narrator_voice,
                custom_tagline=custom_tagline,
                release_label=release_label,
            )
        except Exception:
            pass

    t = threading.Thread(target=_worker, name=f"trailer-s{series_id}", daemon=True)
    t.start()
    return True
