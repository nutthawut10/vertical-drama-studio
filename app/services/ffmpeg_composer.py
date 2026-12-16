from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from app.config import settings

PALETTE = ("0x1C1C1E", "0x2C2C2E", "0x3A3A3C", "0x1D2A36", "0x2B241C", "0x243028")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9.]+)")


def subtitle_fonts_dir() -> Path:
    """Always resolve the bundled app/static/fonts directory containing Prompt TTFs."""
    local_dir = Path(__file__).resolve().parent.parent / "static" / "fonts"
    if local_dir.is_dir():
        return local_dir
    return settings.font_path.parent


def _primary_ttf_path() -> Path:
    fonts_dir = subtitle_fonts_dir()
    for candidate in ("Prompt-Bold.ttf", "Prompt-SemiBold.ttf", "Prompt-Regular.ttf"):
        p = fonts_dir / candidate
        if p.is_file():
            return p
    return settings.font_path


def _ffmpeg_filter_path(path: Path) -> str:
    """Escape and quote a path for FFmpeg libass filter options (safe with spaces and Windows drive letters)."""
    s = path.resolve().as_posix()
    s = s.replace("\\", "/").replace("'", "\\'").replace(":", "\\:")
    return f"'{s}'"


def ffmpeg_path() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _run(args: list[str]) -> None:
    from app.services import cancel_registry

    cancel_registry.run(args)


def _wrap(draw, text: str, font, width: int) -> list[str]:
    words = text.replace("\n", " ").split(" ")
    # ภาษาไทยไม่มีเว้นวรรคทุกคำ จึงตัดตามความกว้างทีละตัวอักษรถ้าคำยาวจนล้น
    lines: list[str] = []
    current = ""
    pieces = words if len(words) > 1 else list(text)
    joiner = " " if len(words) > 1 else ""
    for piece in pieces:
        trial = piece if not current else current + joiner + piece
        if draw.textlength(trial, font=font) <= width:
            current = trial
        else:
            if current:
                lines.append(current)
            current = piece
    if current:
        lines.append(current)
    return lines[:6]


def render_animatic(
    destination: Path,
    duration_sec: int,
    scene_order: int,
    title: str,
    speaker: str,
    dialogue: str,
    aspect_ratio: str = "9:16",
) -> None:
    from PIL import Image, ImageDraw, ImageFont

    destination.parent.mkdir(parents=True, exist_ok=True)
    card = destination.with_suffix(".png")
    is_wide = str(aspect_ratio or "9:16").strip() == "16:9"
    w, h = (1280, 720) if is_wide else (720, 1280)
    image = Image.new("RGB", (w, h), "#141820")
    draw = ImageDraw.Draw(image)
    font_path = _primary_ttf_path()
    title_font = ImageFont.truetype(str(font_path), 28) if font_path.exists() else ImageFont.load_default()
    name_font = ImageFont.truetype(str(font_path), 36) if font_path.exists() else ImageFont.load_default()
    body_font = ImageFont.truetype(str(font_path), 40 if is_wide else 42) if font_path.exists() else ImageFont.load_default()
    if is_wide:
        draw.rounded_rectangle((64, 150, w - 64, h - 64), radius=24, fill="#1C1C1E")
        draw.text((72, 42), f"ฉาก {scene_order}", font=title_font, fill="#8E8E93")
        draw.text((72, 82), (title or "Cinema Drama")[:46], font=name_font, fill="#F2F2F7")
    else:
        draw.rounded_rectangle((48, 220, 672, 980), radius=28, fill="#1C1C1E")
        draw.text((64, 80), f"ฉาก {scene_order}", font=title_font, fill="#8E8E93")
        draw.text((64, 124), (title or "Vertical Drama")[:28], font=name_font, fill="#F2F2F7")
    spoken = (dialogue or "").strip()
    if ":" in spoken:
        spoken = spoken.split(":", 1)[1].strip()
    y = 195 if is_wide else 280
    wrap_w = (w - 190) if is_wide else 560
    for line in _wrap(draw, spoken or "…", body_font, wrap_w):
        draw.text((92 if is_wide else 72, y), line, font=body_font, fill="#FFFFFF")
        y += 54 if is_wide else 58
    draw.text((92 if is_wide else 72, h - 120 if is_wide else 900), speaker or "", font=name_font, fill="#007AFF")
    image.save(card, "PNG")
    try:
        _run(
            [
                ffmpeg_path(),
                "-y",
                "-loop",
                "1",
                "-i",
                str(card),
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-t",
                str(max(duration_sec, 1)),
                "-r",
                "30",
                "-shortest",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(destination),
            ]
        )
    finally:
        card.unlink(missing_ok=True)


def render_color_clip(destination: Path, duration_sec: int, scene_order: int) -> None:
    render_animatic(destination, duration_sec, scene_order, "Vertical Drama", "", "")


def has_audio(path: Path) -> bool:
    """True when the media file contains at least one audio stream."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=25,
        )
        return "audio" in (out.stdout or "")
    except Exception:
        return False


def mix_voice(clip: Path, voice: Path | None, destination: Path) -> None:
    """Lay the voice-over on the clip without ever truncating either side.

    - voice shorter than picture  -> pad the audio with silence (picture keeps its full length)
    - voice longer than picture   -> hold the last frame so the sentence is never cut off
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    if voice is None or not voice.exists() or voice.stat().st_size == 0:
        if clip.resolve() != destination.resolve():
            shutil.copyfile(clip, destination)
        return
    video_len = probe_duration(clip)
    voice_len = probe_duration(voice)
    gap = voice_len - video_len
    same_target = clip.resolve() == destination.resolve()
    out_target = destination.with_suffix(".mixvoice.mp4") if same_target else destination
    args = [ffmpeg_path(), "-y", "-i", str(clip), "-i", str(voice), "-map", "0:v:0", "-map", "1:a:0"]
    if gap > 0.05:
        args += [
            "-vf", f"tpad=stop_mode=clone:stop_duration={gap + 0.15:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        ]
    else:
        args += ["-c:v", "copy"]
    args += ["-af", "apad", "-c:a", "aac", "-b:a", "192k", "-shortest", str(out_target)]
    try:
        _run(args)
        if same_target:
            shutil.move(str(out_target), str(destination))
    except Exception:
        if same_target:
            out_target.unlink(missing_ok=True)
        raise


def _wrap_subtitle_2lines(text: str, max_chars_per_line: int = 22) -> str:
    """Wrap Thai/English subtitle text neatly into balanced 2 crisp centered lines using visible-char width & ASS \\N.
    Counts visible Thai base characters (excluding combining vowels/tone marks) so lines never look cramped or cut off.
    """
    from app.services.subtitle_style import _safe_split_index

    s = (text or "").strip()
    limit = max(14, int(max_chars_per_line or 22))
    combining = set(
        "\u0e31\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a"
        "\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e"
    )

    def _vis_len(t: str) -> int:
        return sum(1 for ch in t if ch not in combining)

    if not s or _vis_len(s) <= limit + 2:
        return s

    # Find balanced midpoint by visible character count (not raw codepoints)
    total_vis = _vis_len(s)
    target_vis = total_vis // 2
    cur_vis = 0
    mid = len(s) // 2
    for idx, ch in enumerate(s):
        if ch not in combining:
            cur_vis += 1
        if cur_vis >= target_vis:
            mid = idx + 1
            break

    # Prefer phrase-aware Thai word boundaries (with custom drama dict) so lines break naturally
    split_at = None
    try:
        from app.services.subtitle_style import best_thai_phrase_split

        cand = best_thai_phrase_split(s, mid, min_head_vis=5, min_tail_vis=4)
        if cand is not None and abs(cand - mid) <= max(14, len(s) // 2):
            split_at = cand
    except Exception:
        pass

    if split_at is None:
        lo = max(4, mid - 6)
        hi = min(len(s) - 3, mid + 6)
        if hi <= lo:
            split_at = mid
            while split_at < len(s) - 2 and s[split_at] in combining:
                split_at += 1
        else:
            split_at = _safe_split_index(s, mid, lo, hi)

    line1 = s[:split_at].strip()
    line2 = s[split_at:].strip()
    # Only ellipsize if line2 is extraordinarily long (> 2.2x limit) so real dialogue is never truncated
    max_line2_vis = int(limit * 2.2)
    if _vis_len(line2) > max_line2_vis:
        vis = 0
        cut = len(line2)
        for idx, ch in enumerate(line2):
            if ch not in combining:
                vis += 1
            if vis >= max_line2_vis:
                cut = idx + 1
                break
        while cut < len(line2) and line2[cut] in combining:
            cut += 1
        line2 = line2[:cut].rstrip(" ,") + "…"
    return f"{line1}\\N{line2}" if (line1 and line2) else (line1 or line2)


_SUB_HIGHLIGHT_KEYWORDS = (
    "ย้อนเวลา", "พันล้าน", "หมื่นล้าน", "ทรยศ", "หักหลัง", "แก้แค้น", "ล้างแค้น",
    "ความลับ", "พินัยกรรม", "บัลลังก์", "เซ็นซะ", "หุบปาก", "แต่งงาน", "ประมูล",
    "คำสาบาน", "ราชินี", "อาณาจักร", "เพนต์เฮาส์", "ชดใช้", "ล่มสลาย", "หลักฐาน",
    "รักคุณ", "จูบ", "หึง", "แค้น", "ตาย", "ช็อก", "โง่", "นรินทร์กรุ๊ป", "อคิราห์",
    "revenge", "betrayal", "billion", "secret", "empire", "promise",
)


def _highlight_ass_keywords(wrapped: str) -> str:
    """Emphasize high-impact Thai/EN drama keywords in metallic cinema gold (ReelShort style)."""
    out = wrapped
    # ASS BGR color for rich cinema gold (#FFD86B -> &H006BD8FF&)
    for kw in _SUB_HIGHLIGHT_KEYWORDS:
        if kw in out:
            out = out.replace(kw, f"{{\\c&H006BD8FF&\\b1}}{kw}{{\\r}}", 1)
            break
    return f"{{\\fad(90,70)}}{out}"


def prepare_clean_lipsync_wav(src_audio: Path, dst_wav: Path) -> Path:
    """Apply VAD-like noise/silence gate + vocal clarity EQ before sending audio to Lip-Sync
    so the character's mouth closes cleanly during breath pauses without jitter.
    """
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    af = (
        "highpass=f=85,"
        "agate=threshold=0.014:ratio=4:attack=12:release=140,"
        "equalizer=f=3200:t=q:w=1.2:g=2.0,"
        "alimiter=limit=0.95"
    )
    try:
        _run(
            [
                ffmpeg_path(), "-y",
                "-i", str(src_audio),
                "-af", af,
                "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le",
                str(dst_wav),
            ]
        )
        if dst_wav.is_file() and dst_wav.stat().st_size > 1000:
            return dst_wav
    except Exception:
        pass
    return src_audio


def _build_intro_card_clip(cover_img: Path, dst_mp4: Path, width: int, height: int, dur: float = 1.6) -> bool:
    """Render a sleek 1.6s Cinema Intro Title Card from the Episode Highlight Cover."""
    if not cover_img.is_file():
        return False
    fade_out_st = max(0.2, dur - 0.35)
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps=30,setsar=1,"
        f"fade=t=in:st=0:d=0.30,fade=t=out:st={fade_out_st:.2f}:d=0.35"
    )
    try:
        _run(
            [
                ffmpeg_path(), "-y",
                "-loop", "1", "-t", f"{dur:.2f}", "-i", str(cover_img),
                "-f", "lavfi", "-t", f"{dur:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-vf", vf,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                "-shortest", str(dst_mp4),
            ]
        )
        return dst_mp4.is_file() and dst_mp4.stat().st_size > 2000
    except Exception:
        return False


def _build_cold_open_badge_png(episode_number: int, width: int, height: int, dst_png: Path) -> bool:
    """Render a sleek 1.8s transparent-background EP.XX corner badge PNG for Cold-Open."""
    try:
        from PIL import Image, ImageDraw
        from app.services.cover_generator import _load_font

        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)
        is_wide = width > height
        f_ep = _load_font(max(24, int(width * (0.036 if not is_wide else 0.024))), "bold")
        label = f"EP.{int(episode_number):02d}"
        tw = int(draw.textlength(label, font=f_ep))
        th = max(28, int(width * (0.040 if not is_wide else 0.026)))
        pad_x = max(18, int(width * 0.022))
        pad_y = max(10, int(height * 0.008))
        bx0 = max(32, int(width * 0.038))
        by0 = max(44, int(height * 0.042))
        bx1 = bx0 + tw + pad_x * 2
        by1 = by0 + th + pad_y * 2
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=14, fill=(10, 12, 20, 210), outline=(218, 170, 82, 235), width=2)
        draw.text((bx0 + pad_x, by0 + pad_y - 2), label, font=f_ep, fill=(252, 224, 146, 255))
        canvas.save(dst_png, format="PNG")
        return dst_png.is_file() and dst_png.stat().st_size > 500
    except Exception:
        return False


def _is_major_transition(prev_loc: str, curr_loc: str) -> bool:
    """Detect major location or time-jump transitions between consecutive scenes."""
    p = (prev_loc or "").lower().strip()
    c = (curr_loc or "").lower().strip()
    if not p or not c:
        return False
    jump_markers = (
        "3 ปี", "ย้อน", "flashback", "years earlier", "three years", "next morning",
        "วันรุ่งขึ้น", "คืนนั้น", "ต่อมา", "hospital", "ballroom", "penthouse",
        "pool", "tarmac", "war room", "study", "rooftop", "mansion", "villa",
    )
    for m in jump_markers:
        if (m in c) != (m in p):
            return True
    p_words = {w for w in p.replace(",", " ").replace(".", " ").split() if len(w) > 3}
    c_words = {w for w in c.replace(",", " ").replace(".", " ").split() if len(w) > 3}
    if p_words and c_words:
        overlap = len(p_words & c_words) / max(1, min(len(p_words), len(c_words)))
        if overlap < 0.15:
            return True
    return False


def _build_outro_card_clip(
    hook_text: str,
    dst_mp4: Path,
    width: int,
    height: int,
    dur: float = 2.0,
    last_frame_src: Path | None = None,
) -> bool:
    """Render a 2.0s Dynamic Cliffhanger Outro Card (blurred/darkened last frame + subtle zoom + next-episode hook)."""
    try:
        from PIL import Image, ImageDraw
        from app.services.cover_generator import _load_font, _wrap_prompt_text

        is_wide = width > height
        # Render transparent typography overlay first
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        draw.rectangle([22, 22, width - 23, height - 23], outline=(218, 170, 82, 210), width=2)
        f_head = _load_font(int(width * (0.068 if not is_wide else 0.046)), "bold")
        f_sub = _load_font(int(width * (0.036 if not is_wide else 0.024)), "semibold")
        f_brand = _load_font(int(width * (0.026 if not is_wide else 0.017)), "regular")

        head = "ติดตามตอนต่อไป..."
        hw = draw.textlength(head, font=f_head)
        cy = int(height * 0.40)
        draw.text(((width - hw) / 2 + 2, cy + 3), head, font=f_head, fill=(0, 0, 0, 210))
        draw.text(((width - hw) / 2, cy), head, font=f_head, fill=(252, 224, 146, 255))
        bar_w = int(width * 0.18)
        bar_y = cy + int(width * (0.09 if not is_wide else 0.06))
        draw.rounded_rectangle([(width - bar_w) / 2, bar_y, (width + bar_w) / 2, bar_y + 5], radius=3, fill=(218, 170, 82, 255))
        if hook_text:
            lines = _wrap_prompt_text(draw, hook_text, f_sub, int(width * 0.80), max_lines=2)
            ly = cy + int(width * (0.12 if not is_wide else 0.08))
            for ln in lines:
                lw = draw.textlength(ln, font=f_sub)
                draw.text(((width - lw) / 2 + 1, ly + 2), ln, font=f_sub, fill=(0, 0, 0, 200))
                draw.text(((width - lw) / 2, ly), ln, font=f_sub, fill=(241, 245, 249, 255))
                ly += int(width * (0.052 if not is_wide else 0.034))
        brand = "DRAMA STUDIO · REBORN EMPIRE"
        bw = draw.textlength(brand, font=f_brand)
        draw.text(((width - bw) / 2, int(height * 0.86)), brand, font=f_brand, fill=(203, 213, 225, 220))

        # Try dynamic blurred/darkened last frame + subtle zoom
        last_frame_png = dst_mp4.with_suffix(".lastframe.png")
        overlay_png = dst_mp4.with_suffix(".outro_ov.png")
        overlay.save(overlay_png, format="PNG")
        if last_frame_src is not None and last_frame_src.is_file():
            try:
                _run([
                    ffmpeg_path(), "-y", "-sseof", "-0.15", "-i", str(last_frame_src),
                    "-frames:v", "1", str(last_frame_png),
                ])
            except Exception:
                last_frame_png.unlink(missing_ok=True)

        if last_frame_png.is_file() and last_frame_png.stat().st_size > 1000:
            frames_n = max(30, int(round(dur * 30)))
            fade_out_st = max(0.2, dur - 0.35)
            fc = (
                f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
                f"boxblur=18:4,eq=brightness=-0.22:saturation=0.72,"
                f"zoompan=z='min(zoom+0.0014,1.08)':d={frames_n}:s={width}x{height}:fps=30[bg];"
                f"[bg][1:v]overlay=0:0,fade=t=in:st=0:d=0.25,fade=t=out:st={fade_out_st:.2f}:d=0.35,setsar=1[vout]"
            )
            _run([
                ffmpeg_path(), "-y",
                "-i", str(last_frame_png),
                "-loop", "1", "-t", f"{dur:.2f}", "-i", str(overlay_png),
                "-f", "lavfi", "-t", f"{dur:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "2:a:0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                "-t", f"{dur:.2f}", str(dst_mp4),
            ])
            last_frame_png.unlink(missing_ok=True)
            overlay_png.unlink(missing_ok=True)
            if dst_mp4.is_file() and dst_mp4.stat().st_size > 2000:
                return True

        # Fallback to obsidian-gold card
        bg = Image.new("RGBA", (width, height), (9, 11, 18, 255))
        comp = Image.alpha_composite(bg, overlay).convert("RGB")
        tmp_png = dst_mp4.with_suffix(".outro.png")
        comp.save(tmp_png, format="PNG")
        ok = _build_intro_card_clip(tmp_png, dst_mp4, width, height, dur=dur)
        tmp_png.unlink(missing_ok=True)
        overlay_png.unlink(missing_ok=True)
        last_frame_png.unlink(missing_ok=True)
        return ok
    except Exception:
        return False
        return False


def _ass_for(
    lines: list[tuple[float, float, str]],
    width: int,
    height: int,
    bottom_margin: int,
    style: dict | None = None,
) -> str:
    from app.services.subtitle_style import (
        DEFAULT_FONT_FAMILY,
        DEFAULT_STYLE,
        clean_subtitle_text,
        hex_to_ass,
    )

    st = {**DEFAULT_STYLE, **(style or {})}
    font_family = str(st.get("font_family") or DEFAULT_FONT_FAMILY).strip() or DEFAULT_FONT_FAMILY
    primary = hex_to_ass(st.get("primary_hex", "#FFFFFF"), "00")
    outline_col = hex_to_ass(st.get("outline_hex", "#000000"), "18")
    back_col = hex_to_ass("#000000", "70" if st.get("box") else "96")
    bold_flag = -1 if st.get("bold") else 0
    border_style = 3 if st.get("box") else 1
    try:
        outline_w = max(0.0, float(st.get("outline") if st.get("outline") is not None else 2.5))
    except (TypeError, ValueError):
        outline_w = 2.5
    try:
        shadow_w = 0.0 if st.get("box") else max(0.0, float(st.get("shadow") if st.get("shadow") is not None else 1.2))
    except (TypeError, ValueError):
        shadow_w = 0.0 if st.get("box") else 1.2
    # Scale font size, stroke, and margins proportionally to PlayResY (bold mobile-first ReelShort sizing: ~87px on 1080x1920!)
    res_scale = max(0.75, float(height) / 1280.0) if height >= width else max(0.75, float(height) / 720.0)
    base_fs = max(50, int(st.get("font_size") or 54))
    font_size = max(44, min(78, int(round(base_fs * res_scale)))) if height >= width else max(44, int(round(base_fs * res_scale)))
    outline_w = round(max(3.8, outline_w) * res_scale, 1)
    shadow_w = round(max(1.4, shadow_w) * res_scale, 1) if not st.get("box") else 0.0
    margin_lr = max(56, int(round(width * 0.064)))
    scaled_margin_v = max(60, int(round(bottom_margin * res_scale))) if bottom_margin < 260 else bottom_margin
    hide_speaker = bool(st.get("hide_speaker", True))
    max_cpl = 22 if height >= width else 38
    events = []
    for start, end, text in lines:
        cleaned = clean_subtitle_text(text, hide_speaker=hide_speaker)
        if not cleaned or not cleaned.strip(" .-–—…()[]"):
            continue
        safe = cleaned.replace("{", "(").replace("}", ")").strip()
        if not safe:
            continue
        wrapped = _wrap_subtitle_2lines(safe, max_chars_per_line=max_cpl).strip()
        if not wrapped:
            continue
        styled_text = _highlight_ass_keywords(wrapped)
        events.append(
            f"Dialogue: 0,{_ts(start)},{_ts(end)},Default,,0,0,0,,{styled_text}"
        )
    body = "\n".join(events)
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_family},{font_size},{primary},&H000000FF,{outline_col},{back_col},{bold_flag},0,0,0,100,100,0,0,{border_style},{outline_w:.1f},{shadow_w:.1f},2,{margin_lr},{margin_lr},{scaled_margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
{body}
"""


def _srt_ts(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    ms = ms_total % 1000
    s_total = ms_total // 1000
    s = s_total % 60
    m_total = s_total // 60
    m = m_total % 60
    h = m_total // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _srt_for(
    lines: list[tuple[float, float, str]],
    *,
    max_chars_per_line: int = 16,
    hide_speaker: bool = True,
) -> str:
    from app.services.subtitle_style import clean_subtitle_text

    blocks: list[str] = []
    idx = 1
    for start, end, text in lines:
        cleaned = clean_subtitle_text(text, hide_speaker=hide_speaker)
        if not cleaned or not cleaned.strip(" .-–—…()[]"):
            continue
        wrapped = _wrap_subtitle_2lines(cleaned, max_chars_per_line=max_chars_per_line).replace("\\N", "\n")
        blocks.append(f"{idx}\n{_srt_ts(start)} --> {_srt_ts(end)}\n{wrapped}\n")
        idx += 1
    return "\n".join(blocks)


def detect_speech_segments(
    media_path: Path | None,
    duration_sec: float,
    *,
    noise_db: float = -34.0,
    min_silence_sec: float = 0.28,
) -> list[tuple[float, float]]:
    """Detect active speech intervals in a scene audio/video clip using FFmpeg silencedetect."""
    dur = max(0.0, float(duration_sec or 0.0))
    if media_path is None or not media_path.is_file() or media_path.stat().st_size == 0 or dur <= 0.25:
        return []
    if not has_audio(media_path):
        return []
    try:
        proc = subprocess.run(
            [
                ffmpeg_path(),
                "-hide_banner",
                "-nostats",
                "-i",
                str(media_path),
                "-af",
                f"silencedetect=noise={noise_db:.0f}dB:d={min_silence_sec:.2f}",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=18,
        )
    except Exception:
        return []

    stderr = proc.stderr or ""
    silences: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in stderr.splitlines():
        ms = _SILENCE_START_RE.search(line)
        if ms:
            try:
                cur_start = max(0.0, float(ms.group(1)))
            except ValueError:
                cur_start = None
            continue
        me = _SILENCE_END_RE.search(line)
        if me:
            try:
                end_t = min(dur, float(me.group(1)))
            except ValueError:
                continue
            start_t = 0.0 if cur_start is None else cur_start
            if end_t > start_t:
                silences.append((start_t, end_t))
            cur_start = None
    if cur_start is not None and cur_start < dur:
        silences.append((cur_start, dur))

    # Invert silence spans into speech spans
    speech: list[tuple[float, float]] = []
    pos = 0.0
    for s_start, s_end in sorted(silences):
        if s_start > pos + 0.16:
            speech.append((pos, min(dur, s_start)))
        pos = max(pos, s_end)
    if dur > pos + 0.16:
        speech.append((pos, dur))

    # Merge very short gaps (< 0.15s) to avoid flickering subtitles mid-phrase
    merged: list[tuple[float, float]] = []
    for a, b in speech:
        if merged and (a - merged[-1][1]) < 0.15:
            merged[-1] = (merged[-1][0], b)
        elif (b - a) >= 0.18:
            merged.append((a, b))
    return merged


def _prepare_trimmed_watermark(watermark_path: Path, work_dir: Path) -> Path:
    """Crop transparent dead margin around channel_logo.png so top-right sizing is crisp and accurate."""
    try:
        from PIL import Image

        with Image.open(watermark_path) as im:
            rgba = im.convert("RGBA")
            bbox = rgba.getbbox()
            if bbox:
                pad = 4
                crop_box = (
                    max(0, bbox[0] - pad),
                    max(0, bbox[1] - pad),
                    min(rgba.width, bbox[2] + pad),
                    min(rgba.height, bbox[3] + pad),
                )
                trimmed = rgba.crop(crop_box)
                out = work_dir / "wm_trimmed.png"
                trimmed.save(out, format="PNG")
                return out
    except Exception:
        pass
    return watermark_path


def _align_scene_cues(
    text: str,
    scene_offset: float,
    scene_duration: float,
    *,
    audio_path: Path | None = None,
    is_clean_voice: bool = False,
    max_chars_per_line: int = 21,
    hide_speaker: bool = True,
) -> tuple[list[tuple[float, float, str]], bool]:
    """Segment a scene's dialogue into crisp 1-2 line cues aligned strictly to spoken voice activity."""
    from app.services.subtitle_style import clean_subtitle_text, segment_dialogue_into_cues

    cleaned = clean_subtitle_text(text or "", hide_speaker=hide_speaker)
    if not cleaned or not cleaned.strip(" .-–—…()[]"):
        return [], False

    dur = max(0.8, float(scene_duration or 0.0))
    chunks = segment_dialogue_into_cues(cleaned, max_chars_per_line=max_chars_per_line, max_lines=2)
    if not chunks:
        return [], False

    detect_dur = dur
    if is_clean_voice and audio_path is not None and audio_path.is_file():
        v_dur = probe_duration(audio_path)
        if v_dur > 0.25:
            detect_dur = min(dur, v_dur)
    speech_spans = detect_speech_segments(
        audio_path,
        detect_dur,
        noise_db=-40.0 if is_clean_voice else -36.0,
        min_silence_sec=0.38 if is_clean_voice else 0.35,
    )
    audio_synced = bool(speech_spans)
    if not speech_spans:
        pad = min(0.15, detect_dur * 0.08)
        speech_spans = [(pad, max(pad + 0.6, detect_dur - pad))]

    # Map proportional character weights onto active speech spans so cues disappear cleanly during pauses
    total_speech = sum(max(0.05, e - s) for s, e in speech_spans)
    if total_speech <= 0.2:
        speech_spans = [(0.1, max(0.7, detect_dur - 0.1))]
        total_speech = speech_spans[0][1] - speech_spans[0][0]

    # Only tighten to 1-line cues when a 2-line cue would linger > 2.9s
    if chunks and (total_speech / len(chunks)) > 2.9 and len(cleaned) > max_chars_per_line + 4:
        snappy = segment_dialogue_into_cues(cleaned, max_chars_per_line=max_chars_per_line, max_lines=1)
        if snappy and (total_speech / len(snappy)) >= 1.25:
            chunks = snappy

    def _speech_pos_to_time(pos_sec: float) -> tuple[float, int]:
        rem = max(0.0, min(pos_sec, total_speech))
        for idx_sp, (s_start, s_end) in enumerate(speech_spans):
            span = max(0.0, s_end - s_start)
            if rem <= span + 1e-6:
                return s_start + rem, idx_sp
            rem -= span
        return speech_spans[-1][1], len(speech_spans) - 1

    weights = [max(1, len(c.replace(" ", ""))) for c in chunks]
    total_weight = float(sum(weights))

    cues: list[tuple[float, float, str]] = []
    acc = 0.0
    for idx, (chunk, w) in enumerate(zip(chunks, weights)):
        start_pos = (acc / total_weight) * total_speech
        acc += w
        end_pos = (acc / total_weight) * total_speech
        local_start, sp_start = _speech_pos_to_time(start_pos)
        local_end, sp_end = _speech_pos_to_time(end_pos)
        # Avoid holding a single cue across a silence gap between distinct speech spans
        if sp_end > sp_start:
            first_rem = max(0.0, speech_spans[sp_start][1] - local_start)
            next_take = max(0.0, local_end - speech_spans[sp_end][0])
            if first_rem >= next_take:
                local_end = speech_spans[sp_start][1]
            else:
                local_start = speech_spans[sp_end][0]
        # Keep cue cleanly bounded and readable
        if local_end < local_start + 0.45:
            local_end = min(dur, local_start + 0.45)
        abs_start = scene_offset + max(0.0, local_start - 0.06)
        abs_end = scene_offset + min(dur, local_end + 0.12)
        if cues and abs_start < cues[-1][1]:
            abs_start = cues[-1][1]
        if abs_end <= abs_start + 0.40:
            abs_end = min(scene_offset + dur, abs_start + 0.80)
        cues.append((round(abs_start, 3), round(abs_end, 3), chunk))

    # Production-class reading-time & linger pass: never let cues flash off in < 1.3s when gap space exists
    scene_end = scene_offset + dur
    for idx in range(len(cues)):
        st_t, en_t, txt = cues[idx]
        next_limit = (cues[idx + 1][0] - 0.03) if idx + 1 < len(cues) else (scene_end - 0.04)
        vis_chars = max(1, len(txt.replace(" ", "")))
        min_read = max(1.35, min(3.4, vis_chars / 11.5))
        desired_end = max(en_t + 0.45, st_t + min_read)
        new_end = min(next_limit, desired_end)
        if new_end > en_t:
            cues[idx] = (st_t, round(new_end, 3), txt)

    # Merge <0.85s single-word/short flash cues into adjacent cue when gap/length permits
    merged_cues: list[tuple[float, float, str]] = []
    for st_t, en_t, txt in cues:
        dur_c = en_t - st_t
        if merged_cues and dur_c < 0.85 and len(txt.replace(" ", "")) <= 14:
            p_st, p_en, p_txt = merged_cues[-1]
            if (st_t - p_en) <= 0.45 and len((p_txt + " " + txt).replace(" ", "")) <= max_chars_per_line * 2 + 4:
                merged_cues[-1] = (p_st, en_t, f"{p_txt} {txt}".strip())
                continue
        merged_cues.append((st_t, en_t, txt))
    return merged_cues, audio_synced


def auto_generate_episode_subtitles(
    series_id: int,
    episode_id: int,
    scenes: list[dict],
    *,
    size: tuple[int, int] = (1080, 1920),
    subtitle_style: dict | None = None,
) -> dict:
    """Generate audio-synced Auto Subtitles (SRT + Prompt-styled ASS) for all scenes of an episode."""
    from app.services.subtitle_style import (
        DEFAULT_FONT_FAMILY,
        DEFAULT_STYLE,
        auto_subtitle_paths,
        save_auto_subtitle_meta,
    )

    width, height = size
    st = {**DEFAULT_STYLE, **(subtitle_style or {})}
    font_family = str(st.get("font_family") or DEFAULT_FONT_FAMILY).strip() or DEFAULT_FONT_FAMILY
    st["font_family"] = font_family
    hide_speaker = bool(st.get("hide_speaker", True))
    max_cpl = 21 if height >= width else 36

    cues: list[tuple[float, float, str]] = []
    cursor = 0.0
    audio_synced_scenes = 0

    for sc in scenes:
        dialogue = str(sc.get("dialogue") or "")
        clip_path = sc.get("clip_path")
        audio_path = sc.get("audio_path")
        clip_p = Path(clip_path) if clip_path else None
        audio_p = Path(audio_path) if audio_path else None

        measured = 0.0
        if clip_p is not None and clip_p.is_file():
            measured = probe_duration(clip_p)
        if measured <= 0.3 and audio_p is not None and audio_p.is_file():
            measured = probe_duration(audio_p)
        fallback = float(sc.get("duration") or 4.0)
        scene_dur = measured if measured > 0.3 else max(1.0, fallback)

        # Prefer dedicated TTS audio for silencedetect, falling back to rendered clip audio
        has_clean_tts = audio_p is not None and audio_p.is_file()
        detect_src = audio_p if has_clean_tts else clip_p
        scene_cues, synced = _align_scene_cues(
            dialogue,
            cursor,
            scene_dur,
            audio_path=detect_src,
            is_clean_voice=has_clean_tts,
            max_chars_per_line=max_cpl,
            hide_speaker=hide_speaker,
        )
        if synced:
            audio_synced_scenes += 1
        cues.extend(scene_cues)
        cursor += scene_dur

    srt_path, ass_path, _meta_path = auto_subtitle_paths(series_id, episode_id)
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    margin = int(height * 0.24) if height >= width else int(height * 0.14)
    srt_text = _srt_for(cues, max_chars_per_line=max_cpl, hide_speaker=hide_speaker)
    ass_text = _ass_for(cues, width, height, margin, style=st)
    srt_path.write_text(srt_text, encoding="utf-8")
    ass_path.write_text(ass_text, encoding="utf-8")

    meta = save_auto_subtitle_meta(
        series_id,
        episode_id,
        cue_count=len(cues),
        font_family=font_family,
        audio_synced_scenes=audio_synced_scenes,
        total_duration_sec=cursor,
    )
    return {
        **meta,
        "cues": cues,
        "srt_path": srt_path,
        "ass_path": ass_path,
    }


def reburn_subtitles_on_video(
    src_video: Path,
    ass_path: Path,
    destination: Path,
    *,
    watermark_path: Path | None = None,
) -> None:
    """Fast (~5s) burn of a Prompt-styled ASS subtitle file onto an existing MP4."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fonts_dir = subtitle_fonts_dir()
    ass_filter = f"ass=filename={_ffmpeg_filter_path(ass_path)}:fontsdir={_ffmpeg_filter_path(fonts_dir)}"
    tmp = destination.with_suffix(".reburn.mp4")
    has_wm = watermark_path is not None and watermark_path.is_file() and watermark_path.stat().st_size > 0
    try:
        if has_wm:
            width, height = probe_dimensions(src_video)
            wm_src = _prepare_trimmed_watermark(watermark_path, destination.parent)
            wm_w = max(240, int(round(width * (0.26 if height >= width else 0.18))))
            wm_px = max(32, int(round(width * 0.032)))
            wm_py = max(44, int(round(height * 0.042)))
            fc = (
                f"[0:v]{ass_filter}[vsub];"
                f"[1:v]scale={wm_w}:-1,format=rgba,colorchannelmixer=aa=0.82[wm];"
                f"[vsub][wm]overlay=W-w-{wm_px}:{wm_py}[vout]"
            )
            _run(
                [
                    ffmpeg_path(), "-y", "-i", str(src_video), "-i", str(wm_src),
                    "-filter_complex", fc,
                    "-map", "[vout]", "-map", "0:a:0?",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-maxrate", "6000k", "-bufsize", "12000k",
                    "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                    "-c:a", "copy", "-movflags", "+faststart", str(tmp),
                ]
            )
        else:
            _run(
                [
                    ffmpeg_path(), "-y", "-i", str(src_video),
                    "-vf", ass_filter,
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-maxrate", "6000k", "-bufsize", "12000k",
                    "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                    "-c:a", "copy", "-movflags", "+faststart", str(tmp),
                ]
            )
        shutil.move(str(tmp), str(destination))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _ts(seconds: float) -> str:
    total = max(0, int(seconds * 100))
    cs = total % 100
    total //= 100
    s = total % 60
    total //= 60
    m = total % 60
    h = total // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def burn_master(
    clips: list[Path],
    dialogues: list[str],
    durations: list[int],
    destination: Path,
    size: tuple[int, int],
    subtitle_style: dict | None = None,
    watermark_path: Path | None = None,
    intro_cover_path: Path | None = None,
    outro_hook: str = "",
    voice_paths: list[Path | None] | None = None,
    cold_open: bool = False,
    episode_number: int = 1,
    scene_locations: list[str] | None = None,
    skip_loudnorm: bool = False,
) -> None:
    from app.services.subtitle_style import DEFAULT_STYLE, clean_subtitle_text

    if not clips:
        raise ValueError("No clips to merge")
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = destination.parent / f".build-{destination.stem}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    try:
        scaled: list[Path] = []
        real_durations: list[float] = []
        width, height = size

        # Cold-Open (starts directly on Scene 1 with 1.8s EP.XX badge) OR 1.6s Cinema Intro Card
        intro_offset = 0.0
        intro_mp4 = work / "00_intro.mp4"
        cold_badge_png = work / "00_ep_badge.png"
        has_cold_badge = False
        if cold_open:
            has_cold_badge = _build_cold_open_badge_png(episode_number, width, height, cold_badge_png)
        elif intro_cover_path is not None and intro_cover_path.is_file():
            if _build_intro_card_clip(intro_cover_path, intro_mp4, width, height, dur=1.6):
                intro_offset = probe_duration(intro_mp4) or 1.6

        # Unified Cinema Color Match + micro-sharpen (fast on VPS CPU; avoids slow software temporal grain)
        cinema_grade = "eq=contrast=1.04:saturation=1.06:gamma=0.99,unsharp=5:5:0.35:5:5:0.0"

        v_list_pre = voice_paths if voice_paths is not None else [None] * len(clips)
        locs = scene_locations or [""] * len(clips)
        for index, clip in enumerate(clips):
            out = work / f"{index + 1:02d}.mp4"
            info = _probe_video_stream(clip)
            src_w, src_h = info["width"], info["height"]
            audio_ok = info["has_audio"]
            if src_w == 0 and src_h == 0:
                audio_ok = has_audio(clip)
                src_w, src_h = probe_dimensions(clip)
            raw_dur = probe_duration(clip)
            vp_curr = v_list_pre[index] if index < len(v_list_pre) else None
            v_dur = probe_duration(vp_curr) if (vp_curr is not None and vp_curr.is_file()) else 0.0
            # Trim trailing dead-air to 0.18s max tail pad after voice ends
            trim_dur = raw_dur
            if v_dur > 0.35 and raw_dur > v_dur + 0.22:
                trim_dur = max(0.8, v_dur + 0.18)
            need_trim = trim_dur > 0.3 and raw_dur > 0.3 and (raw_dur - trim_dur) > 0.04
            dip_in = index > 0 and _is_major_transition(locs[index - 1] if index - 1 < len(locs) else "", locs[index] if index < len(locs) else "")
            dip_out = (index + 1 < len(clips)) and _is_major_transition(locs[index] if index < len(locs) else "", locs[index + 1] if index + 1 < len(locs) else "")

            can_stream_copy = (
                src_w == width
                and src_h == height
                and info["codec_name"] == "h264"
                and info["pix_fmt"] == "yuv420p"
                and info["audio_codec"] == "aac"
                and not need_trim
                and not dip_in
                and not dip_out
            )
            if can_stream_copy and not audio_ok:
                can_stream_copy = False

            seg_dur = trim_dur if need_trim else (raw_dur if raw_dur > 0.3 else float(durations[index] if index < len(durations) else 4.0))
            if can_stream_copy:
                # Apply 20ms audio crossfade at cuts (fast audio-only re-encode, video copied)
                af_xfade = f"afade=t=in:st=0:d=0.02,afade=t=out:st={max(0.05, seg_dur - 0.02):.3f}:d=0.02"
                _run([
                    ffmpeg_path(), "-y", "-i", str(clip),
                    "-map", "0:v:0", "-map", "0:a:0",
                    "-c:v", "copy", "-af", af_xfade, "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                    str(out),
                ])
            else:
                orient_mismatch = (
                    src_w > 0
                    and src_h > 0
                    and ((src_w < src_h and width > height) or (src_w > src_h and height > width))
                )
                args = [ffmpeg_path(), "-y", "-i", str(clip)]
                if not audio_ok:
                    args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
                fade_filters: list[str] = []
                if dip_in:
                    fade_filters.append("fade=t=in:st=0:d=0.15")
                if dip_out:
                    fade_filters.append(f"fade=t=out:st={max(0.1, seg_dur - 0.15):.3f}:d=0.15")
                fade_chain = ("," + ",".join(fade_filters)) if fade_filters else ""
                af_xfade = f"afade=t=in:st=0:d=0.02,afade=t=out:st={max(0.05, seg_dur - 0.02):.3f}:d=0.02"
                if orient_mismatch:
                    fc_seg = (
                        f"[0:v]split[bg][fg];"
                        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},boxblur=20:5,eq=brightness=-0.12[bgb];"
                        f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fgs];"
                        f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2,fps=30,setsar=1,{cinema_grade}{fade_chain}[vseg]"
                    )
                    args += [
                        "-filter_complex", fc_seg,
                        "-map", "[vseg]", "-map", "0:a:0" if audio_ok else "1:a:0",
                    ]
                else:
                    args += [
                        "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps=30,setsar=1,{cinema_grade}{fade_chain}",
                        "-map", "0:v:0", "-map", "0:a:0" if audio_ok else "1:a:0",
                    ]
                if need_trim:
                    args += ["-t", f"{trim_dur:.3f}"]
                args += [
                    "-af", af_xfade,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                ]
                if not audio_ok:
                    args += ["-shortest"]
                args += [str(out)]
                _run(args)
            scaled.append(out)
            measured = probe_duration(out)
            fallback = float(durations[index]) if index < len(durations) else 4.0
            real_durations.append(measured if measured > 0.3 else fallback)

        # Optional 2.0s Dynamic Cliffhanger Outro Card ("ติดตามตอนต่อไป...")
        outro_mp4 = work / "99_outro.mp4"
        has_outro = False
        outro_dur = 0.0
        if outro_hook or intro_offset > 0 or cold_open:
            has_outro = _build_outro_card_clip(
                outro_hook,
                outro_mp4,
                width,
                height,
                dur=2.0,
                last_frame_src=scaled[-1] if scaled else None,
            )
            if has_outro:
                outro_dur = probe_duration(outro_mp4) or 2.0

        concat_segments: list[Path] = []
        if intro_offset > 0:
            concat_segments.append(intro_mp4)
        concat_segments.extend(scaled)
        if has_outro:
            concat_segments.append(outro_mp4)

        concat_list = work / "list.txt"
        concat_list.write_text(
            "".join("file '" + p.resolve().as_posix().replace("'", "'\\''") + "'\n" for p in concat_segments),
            encoding="utf-8",
        )
        merged = work / "merged.mp4"
        try:
            _run([ffmpeg_path(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(merged)])
        except subprocess.CalledProcessError:
            # Fallback to re-encode if stream-copied segments have mismatched timebases/parameters
            _run([
                ffmpeg_path(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c:v", "libx264", "-preset", "superfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                str(merged),
            ])
        st = {**DEFAULT_STYLE, **(subtitle_style or {})}
        st["font_family"] = str(st.get("font_family") or "Prompt").strip() or "Prompt"
        hide_speaker = bool(st.get("hide_speaker", True))
        sub_enabled = bool(st.get("enabled", True))
        max_cpl = 22 if height >= width else 38
        cursor = intro_offset
        cues: list[tuple[float, float, str]] = []
        audio_synced_scenes = 0
        v_list = voice_paths if voice_paths is not None else [None] * len(scaled)
        for clip_file, text, duration, vp in zip(scaled, dialogues, real_durations, v_list):
            use_clean_voice = vp is not None and vp.is_file() and vp.stat().st_size > 1000
            scene_cues, synced = _align_scene_cues(
                text or "",
                cursor,
                duration,
                audio_path=vp if use_clean_voice else clip_file,
                is_clean_voice=use_clean_voice,
                max_chars_per_line=max_cpl,
                hide_speaker=hide_speaker,
            )
            if synced:
                audio_synced_scenes += 1
            cues.extend(scene_cues)
            cursor += duration
        # Always persist Prompt-styled Auto Subtitles (SRT + ASS) alongside the master video
        margin = int(height * 0.24) if height >= width else int(height * 0.14)
        if cues:
            try:
                auto_srt = destination.parent / "episode_auto.srt"
                auto_ass = destination.parent / "episode_auto.ass"
                auto_srt.write_text(_srt_for(cues, max_chars_per_line=max_cpl, hide_speaker=hide_speaker), encoding="utf-8")
                auto_ass.write_text(_ass_for(cues, width, height, margin, style=st), encoding="utf-8")
                import json
                from datetime import datetime, timezone

                meta_path = destination.parent / ".subtitle_auto.json"
                meta_path.write_text(
                    json.dumps(
                        {
                            "cue_count": len(cues),
                            "font_family": st["font_family"],
                            "audio_synced_scenes": audio_synced_scenes,
                            "total_duration_sec": round(cursor, 2),
                            "srt_exists": True,
                            "ass_exists": True,
                            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass
        # Broadcast Audio Mastering (-14 LUFS streaming standard + warm vocal presence EQ, natural LRA=7)
        # When BGM is mixed immediately after, defer loudnorm to mix_bgm_ducking so there is only ONE loudnorm pass.
        master_af = (
            "highpass=f=70,"
            "equalizer=f=240:t=q:w=1.0:g=1.2,"
            "equalizer=f=3400:t=q:w=1.2:g=1.8"
            + ("" if skip_loudnorm else ",loudnorm=I=-14:TP=-1.5:LRA=7")
        )
        audio_out_args = ["-af", master_af, "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k"]
        delivery_v_args = [
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-maxrate", "6000k", "-bufsize", "12000k",
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        ]

        burn_cues = cues if sub_enabled else []
        has_wm = watermark_path is not None and watermark_path.is_file() and watermark_path.stat().st_size > 0
        if not burn_cues and not has_wm and not has_cold_badge:
            _run(
                [
                    ffmpeg_path(), "-y", "-i", str(merged),
                    "-map", "0:v:0", "-map", "0:a:0?",
                    *delivery_v_args,
                    *audio_out_args,
                    "-movflags", "+faststart", str(destination),
                ]
            )
            return
        fonts = subtitle_fonts_dir()
        ass_filter = ""
        if burn_cues:
            # Safe zone: keep subtitles cleanly above TikTok / Reels / FB bottom caption bar.
            ass = work / "subs.ass"
            ass.write_text(_ass_for(burn_cues, width, height, margin, style=st), encoding="utf-8")
            ass_filter = f"ass=filename={_ffmpeg_filter_path(ass)}:fontsdir={_ffmpeg_filter_path(fonts)}"
        wm_src = _prepare_trimmed_watermark(watermark_path, work) if has_wm else watermark_path
        wm_w = max(240, int(round(width * (0.26 if height >= width else 0.18))))
        wm_px = max(32, int(round(width * 0.032)))
        wm_py = max(44, int(round(height * 0.042)))
        total_dur = intro_offset + sum(real_durations) + outro_dur
        wm_end = max(intro_offset + 0.1, total_dur - outro_dur)
        wm_enable = f":enable='between(t,{intro_offset:.3f},{wm_end:.3f})'"

        ff_inputs = [ffmpeg_path(), "-y", "-i", str(merged)]
        fc_parts: list[str] = []
        v_cur = "[0:v]"
        if burn_cues:
            fc_parts.append(f"{v_cur}{ass_filter}[vsub]")
            v_cur = "[vsub]"
        next_in = 1
        if has_wm:
            ff_inputs += ["-i", str(wm_src)]
            fc_parts.append(f"[{next_in}:v]scale={wm_w}:-1,format=rgba,colorchannelmixer=aa=0.82[wm]")
            fc_parts.append(f"{v_cur}[wm]overlay=W-w-{wm_px}:{wm_py}{wm_enable}[vwm]")
            v_cur = "[vwm]"
            next_in += 1
        if has_cold_badge:
            ff_inputs += ["-i", str(cold_badge_png)]
            fc_parts.append(f"{v_cur}[{next_in}:v]overlay=0:0:enable='between(t,0.150,1.950)'[vbadge]")
            v_cur = "[vbadge]"
            next_in += 1
        # Rename final label to [vout]
        if fc_parts:
            last_part = fc_parts[-1]
            last_bracket = last_part.rfind("[")
            fc_parts[-1] = last_part[:last_bracket] + "[vout]"
        _run(
            [
                *ff_inputs,
                "-filter_complex", ";".join(fc_parts),
                "-map", "[vout]", "-map", "0:a:0?",
                *delivery_v_args,
                *audio_out_args, "-movflags", "+faststart", str(destination),
            ]
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def export_ratios(
    master_9_16: Path,
    out_4_5: Path | None,
    out_16_9: Path | None = None,
    watermark_path: Path | None = None,
    intro_offset: float = 0.0,
    outro_dur: float = 0.0,
) -> None:
    burn_from_existing: list[tuple[Path, tuple[int, int]]] = []
    if out_4_5 is not None:
        burn_from_existing.append((out_4_5, (1080, 1350)))
    if out_16_9 is not None:
        burn_from_existing.append((out_16_9, (1920, 1080)))
    for dest, (width, height) in burn_from_existing:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if width > height:
            fc = (
                f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x111111[vout]"
            )
        else:
            # 4:5 cinema pillarbox preserves full 9:16 frame (top-right watermark + bottom subtitles) without slicing!
            fc = (
                f"[0:v]split[bg][fg];"
                f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},boxblur=20:5,eq=brightness=-0.14[bgb];"
                f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fgs];"
                f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2[vout]"
            )
        _run(
            [
                ffmpeg_path(),
                "-y",
                "-i",
                str(master_9_16),
                "-filter_complex",
                fc,
                "-map",
                "[vout]",
                "-map",
                "0:a:0?",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "20",
                "-maxrate",
                "6000k",
                "-bufsize",
                "12000k",
                "-pix_fmt",
                "yuv420p",
                "-colorspace",
                "bt709",
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(dest),
            ]
        )


def _probe_video_stream(path: Path) -> dict:
    """Probe primary video/audio stream metadata with ffprobe for fast stream-copy decisions."""
    result = {
        "codec_name": None,
        "width": 0,
        "height": 0,
        "pix_fmt": None,
        "audio_codec": None,
        "sample_rate": 0,
        "channels": 0,
        "has_audio": False,
    }
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name,width,height,pix_fmt,sample_rate,channels",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        data = json.loads(out.stdout or "{}")
        for stream in data.get("streams") or []:
            stype = stream.get("codec_type")
            if stype == "video" and result["codec_name"] is None:
                result["codec_name"] = stream.get("codec_name")
                result["width"] = int(stream.get("width") or 0)
                result["height"] = int(stream.get("height") or 0)
                result["pix_fmt"] = stream.get("pix_fmt")
            elif stype == "audio" and not result["has_audio"]:
                result["has_audio"] = True
                result["audio_codec"] = stream.get("codec_name")
                try:
                    result["sample_rate"] = int(stream.get("sample_rate") or 0)
                except (TypeError, ValueError):
                    result["sample_rate"] = 0
                try:
                    result["channels"] = int(stream.get("channels") or 0)
                except (TypeError, ValueError):
                    result["channels"] = 0
    except Exception:
        pass
    return result


def probe_dimensions(path: Path) -> tuple[int, int]:
    """อ่านความกว้าง x ความสูงของวิดีโอด้วย ffprobe (คืน (0, 0) หากอ่านไม่ได้)."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=s=x:p=0",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        raw = (out.stdout or "").strip().splitlines()[0]
        parts = raw.split("x")
        if len(parts) == 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return 0, 0


def probe_duration(path: Path) -> float:
    """อ่านความยาววิดีโอ (วินาที) ด้วย ffprobe."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=25,
        )
        return max(0.0, float((out.stdout or "").strip()))
    except Exception:
        return 0.0


def target_dimensions(aspect_ratio: str = "9:16", hd: bool = False) -> tuple[int, int]:
    """คืนขนาดวิดีโอปลายทางตามสัดส่วนภาพ (aspect-ratio-aware)."""
    ratio = (aspect_ratio or "9:16").strip()
    if hd:
        return {"16:9": (1920, 1080), "1:1": (1080, 1080)}.get(ratio, (1080, 1920))
    return {"16:9": (1280, 720), "1:1": (960, 960)}.get(ratio, (720, 1280))


def upscale_and_match(
    src: Path,
    target_duration: float,
    dest: Path,
    width: int = 720,
    height: int = 1280,
    grade: bool = True,
    crf: int = 18,
    glam_grade: bool = False,
) -> None:
    """Upscale คลิปจาก Colab (เช่น 480x832) เป็นขนาดปลายทาง พร้อมปรับความยาวและ color grade ครั้งเดียว."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = max(1.0, float(target_duration or 3.0))
    actual = probe_duration(src)
    vf_parts = [
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={width}:{height}",
        "setsar=1",
    ]
    if grade:
        if glam_grade:
            vf_parts += [
                "unsharp=3:3:0.25:3:3:0.0",
                "eq=contrast=1.04:saturation=1.06:gamma=1.01",
                "colorbalance=rs=0.03:gs=0.01:bs=-0.02:rh=0.03:bh=-0.02",
                "noise=alls=1.5:allf=t+u",
            ]
        else:
            vf_parts += [
                "unsharp=3:3:0.35:3:3:0.0",
                "eq=contrast=1.05:saturation=1.03:gamma=0.98",
                "colorbalance=rs=0.02:bs=-0.02:rh=0.02:bh=-0.02",
                "noise=alls=3:allf=t+u",
            ]
    if actual > 0.5 and target > actual + 0.15:
        factor = min(1.10, target / actual)
        if factor > 1.02:
            vf_parts.append(f"setpts={factor:.4f}*PTS")
            stretched = actual * factor
        else:
            stretched = actual
        if target > stretched + 0.05:
            pad_sec = target - stretched
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={pad_sec:.3f}")
    vf_parts.append("fps=30")
    tmp = dest.with_suffix(".upscaled.mp4")
    try:
        _run(
            [
                ffmpeg_path(),
                "-y",
                "-i",
                str(src),
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-vf",
                ",".join(vf_parts),
                "-t",
                f"{target:.3f}",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                str(max(14, min(28, int(crf)))),
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(tmp),
            ]
        )
        shutil.move(str(tmp), str(dest))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def stitch_shots_crossfade(shots: list[Path], dest: Path, fade_sec: float = 0.0) -> None:
    """Join several shots with clean cinematic hard cuts (fade_sec<=0.01) or short cross-dissolve, plus silent audio bed."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not shots:
        raise ValueError("No shots to stitch")
    if len(shots) == 1:
        if shots[0].resolve() != dest.resolve():
            shutil.copyfile(shots[0], dest)
        return
    durations = [max(0.5, probe_duration(s)) for s in shots]
    args = [ffmpeg_path(), "-y"]
    for shot in shots:
        args += ["-i", str(shot)]
    if fade_sec <= 0.01:
        # Clean cinematic hard cut — zero double-exposure ghosting between shots!
        merged_len = sum(durations)
        v_inputs = "".join(f"[{i}:v]" for i in range(len(shots)))
        filters = [f"{v_inputs}concat=n={len(shots)}:v=1:a=0[vout]"]
        cur = "[vout]"
    else:
        filters = []
        cur = "[0:v]"
        merged_len = durations[0]
        for i in range(1, len(shots)):
            f = max(0.05, min(fade_sec, durations[i] * 0.4, merged_len * 0.4))
            offset = max(0.0, merged_len - f)
            out = f"[v{i}]"
            filters.append(f"{cur}[{i}:v]xfade=transition=fade:duration={f:.3f}:offset={offset:.3f}{out}")
            cur = out
            merged_len = merged_len + durations[i] - f
    args += ["-f", "lavfi", "-t", f"{merged_len:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    args += [
        "-filter_complex", ";".join(filters),
        "-map", cur, "-map", f"{len(shots)}:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-t", f"{merged_len:.3f}", "-movflags", "+faststart", str(dest),
    ]
    try:
        _run(args)
    except subprocess.CalledProcessError:
        lst = dest.with_suffix(".concat.txt")
        lst.write_text(
            "\n".join("file '" + p.resolve().as_posix().replace("'", "'\\''") + "'" for p in shots),
            encoding="utf-8",
        )
        try:
            _run([ffmpeg_path(), "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(dest)])
        finally:
            lst.unlink(missing_ok=True)


def image_luma_stats(image_path: Path | None) -> tuple[float, float]:
    """Return (mean_rgb_luma 0..255, mean_rgb_stddev) for brightness/fade-out guards."""
    if image_path is None or not image_path.is_file():
        return 0.0, 0.0
    try:
        from PIL import Image, ImageStat

        with Image.open(image_path) as im:
            st = ImageStat.Stat(im.convert("RGB"))
            luma = sum(st.mean[:3]) / 3.0
            std = sum(st.stddev[:3]) / 3.0
            return float(luma), float(std)
    except Exception:
        return 0.0, 0.0


def extract_last_frame(
    video_path: Path,
    dest_image: Path,
    *,
    min_luma: float = 15.0,
    ref_luma: float = 0.0,
) -> bool:
    """ดึงเฟรมท้ายที่สว่างและคมชัดของคลิปเป็น PNG สำหรับ I2V Chaining (ป้องกันเฟรมมืด/fade-to-black)."""
    if not video_path.is_file():
        return False
    dest_image.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_image.with_suffix(".last.png")
    dur = max(0.4, probe_duration(video_path))
    floor_luma = max(min_luma, ref_luma * 0.42) if ref_luma > 0 else min_luma
    candidates = [
        max(0.05, dur - 0.18),
        max(0.05, dur * 0.76),
        max(0.05, dur * 0.52),
    ]
    for ts in candidates:
        try:
            tmp.unlink(missing_ok=True)
            _run([
                ffmpeg_path(), "-y",
                "-ss", f"{ts:.3f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-q:v", "2",
                str(tmp),
            ])
            if tmp.is_file() and tmp.stat().st_size > 1000:
                luma, std = image_luma_stats(tmp)
                if luma >= floor_luma and std >= 7.5:
                    shutil.move(str(tmp), str(dest_image))
                    return True
        except Exception:
            tmp.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)
    return False
