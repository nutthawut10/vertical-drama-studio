from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from app.config import settings

PALETTE = ("0x1C1C1E", "0x2C2C2E", "0x3A3A3C", "0x1D2A36", "0x2B241C", "0x243028")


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
) -> None:
    from PIL import Image, ImageDraw, ImageFont

    destination.parent.mkdir(parents=True, exist_ok=True)
    card = destination.with_suffix(".png")
    image = Image.new("RGB", (720, 1280), "#141820")
    draw = ImageDraw.Draw(image)
    font_path = settings.font_path
    title_font = ImageFont.truetype(str(font_path), 28) if font_path.exists() else ImageFont.load_default()
    name_font = ImageFont.truetype(str(font_path), 36) if font_path.exists() else ImageFont.load_default()
    body_font = ImageFont.truetype(str(font_path), 42) if font_path.exists() else ImageFont.load_default()
    draw.rounded_rectangle((48, 220, 672, 980), radius=28, fill="#1C1C1E")
    draw.text((64, 80), f"ฉาก {scene_order}", font=title_font, fill="#8E8E93")
    draw.text((64, 124), (title or "Vertical Drama")[:28], font=name_font, fill="#F2F2F7")
    spoken = (dialogue or "").strip()
    if ":" in spoken:
        spoken = spoken.split(":", 1)[1].strip()
    y = 280
    for line in _wrap(draw, spoken or "…", body_font, 560):
        draw.text((72, y), line, font=body_font, fill="#FFFFFF")
        y += 58
    draw.text((72, 900), speaker or "", font=name_font, fill="#007AFF")
    image.save(card, "PNG")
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
        if clip != destination:
            shutil.copyfile(clip, destination)
        return
    video_len = probe_duration(clip)
    voice_len = probe_duration(voice)
    gap = voice_len - video_len
    args = [ffmpeg_path(), "-y", "-i", str(clip), "-i", str(voice), "-map", "0:v:0", "-map", "1:a:0"]
    if gap > 0.05:
        args += [
            "-vf", f"tpad=stop_mode=clone:stop_duration={gap + 0.15:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        ]
    else:
        args += ["-c:v", "copy"]
    args += ["-af", "apad", "-c:a", "aac", "-b:a", "192k", "-shortest", str(destination)]
    _run(args)


def _wrap_subtitle_2lines(text: str, max_chars_per_line: int = 24) -> str:
    """Wrap Thai/English subtitle text neatly into at most 2 short centered lines using ASS \\N."""
    s = (text or "").strip()
    if not s or len(s) <= max_chars_per_line:
        return s
    # Avoid breaking combining Thai vowel/tone marks when splitting mid-string
    combining = set(
        "\u0e31\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a"
        "\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e"
    )
    mid = len(s) // 2
    # Prefer splitting at a space near the midpoint
    best_space = -1
    best_dist = 999
    for idx, ch in enumerate(s):
        if ch == " " and 4 <= idx <= len(s) - 4:
            dist = abs(idx - mid)
            if dist < best_dist:
                best_dist = dist
                best_space = idx
    if best_space != -1 and best_dist <= max(8, len(s) // 4):
        line1 = s[:best_space].strip()
        line2 = s[best_space + 1 :].strip()
    else:
        split_at = mid
        while split_at < len(s) - 2 and s[split_at] in combining:
            split_at += 1
        line1 = s[:split_at].strip()
        line2 = s[split_at:].strip()
    max_total = max_chars_per_line * 2 + 12
    if len(line2) > max_total // 2 + 8:
        cut = max_total // 2 + 8
        while cut < len(line2) and line2[cut] in combining:
            cut += 1
        line2 = line2[:cut].rstrip(" ,") + "…"
    return f"{line1}\\N{line2}" if (line1 and line2) else (line1 or line2)


def _ass_for(
    lines: list[tuple[float, float, str]],
    width: int,
    height: int,
    bottom_margin: int,
    style: dict | None = None,
) -> str:
    from app.services.subtitle_style import DEFAULT_STYLE, clean_subtitle_text, hex_to_ass

    st = {**DEFAULT_STYLE, **(style or {})}
    primary = hex_to_ass(st.get("primary_hex", "#FFFFFF"), "00")
    outline_col = hex_to_ass(st.get("outline_hex", "#000000"), "20")
    back_col = hex_to_ass("#000000", "70" if st.get("box") else "96")
    bold_flag = -1 if st.get("bold") else 0
    border_style = 3 if st.get("box") else 1
    outline_w = int(st.get("outline") or 2)
    shadow_w = 0 if st.get("box") else 1
    font_size = int(st.get("font_size") or 46)
    hide_speaker = bool(st.get("hide_speaker", True))
    max_cpl = 24 if height >= width else 38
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
        events.append(
            f"Dialogue: 0,{_ts(start)},{_ts(end)},Default,,0,0,0,,{wrapped}"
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
Style: Default,Noto Sans Thai,{font_size},{primary},&H000000FF,{outline_col},{back_col},{bold_flag},0,0,0,100,100,0,0,{border_style},{outline_w},{shadow_w},2,64,64,{bottom_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
{body}
"""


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
) -> None:
    from app.services.subtitle_style import DEFAULT_STYLE, clean_subtitle_text

    destination.parent.mkdir(parents=True, exist_ok=True)
    work = destination.parent / f".build-{destination.stem}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    scaled: list[Path] = []
    real_durations: list[float] = []
    width, height = size
    for index, clip in enumerate(clips):
        out = work / f"{index:02d}.mp4"
        audio_ok = has_audio(clip)
        args = [ffmpeg_path(), "-y", "-i", str(clip)]
        if not audio_ok:
            # every segment must carry an audio track, otherwise the concat step drops/desyncs sound
            args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        args += [
            "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps=30,setsar=1",
            "-map", "0:v:0", "-map", "0:a:0" if audio_ok else "1:a:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2",
        ]
        if not audio_ok:
            args += ["-shortest"]
        args += [str(out)]
        _run(args)
        scaled.append(out)
        measured = probe_duration(out)
        fallback = float(durations[index]) if index < len(durations) else 4.0
        real_durations.append(measured if measured > 0.3 else fallback)
    concat_list = work / "list.txt"
    concat_list.write_text("".join(f"file '{p.as_posix()}'\n" for p in scaled), encoding="utf-8")
    merged = work / "merged.mp4"
    _run([ffmpeg_path(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(merged)])
    st = {**DEFAULT_STYLE, **(subtitle_style or {})}
    hide_speaker = bool(st.get("hide_speaker", True))
    cursor = 0.0
    cues: list[tuple[float, float, str]] = []
    for text, duration in zip(dialogues, real_durations):
        spoken = clean_subtitle_text(text or "", hide_speaker=hide_speaker)
        if spoken and spoken.strip(" .-–—…()[]"):
            cues.append((cursor + 0.2, cursor + max(duration - 0.2, 0.8), spoken))
        cursor += duration
    has_wm = watermark_path is not None and watermark_path.is_file() and watermark_path.stat().st_size > 0
    if not cues and not has_wm:
        shutil.copyfile(merged, destination)
        shutil.rmtree(work, ignore_errors=True)
        return
    fonts = settings.font_path.parent
    ass_filter = ""
    if cues:
        # Safe zone: keep subtitles cleanly above TikTok / Reels / FB bottom caption bar.
        margin = int(height * 0.24) if height >= width else int(height * 0.14)
        ass = work / "subs.ass"
        ass.write_text(_ass_for(cues, width, height, margin, style=st), encoding="utf-8")
        ass_filter = f"ass={ass.as_posix()}:fontsdir={fonts.as_posix()}"
    if has_wm and cues:
        fc = (
            f"[0:v]{ass_filter}[vsub];"
            f"[1:v]scale=132:-1,format=rgba,colorchannelmixer=aa=0.88[wm];"
            f"[vsub][wm]overlay=W-w-26:26[vout]"
        )
        _run(
            [
                ffmpeg_path(), "-y", "-i", str(merged), "-i", str(watermark_path),
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "0:a:0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "copy", "-movflags", "+faststart", str(destination),
            ]
        )
    elif has_wm:
        fc = (
            "[1:v]scale=132:-1,format=rgba,colorchannelmixer=aa=0.88[wm];"
            "[0:v][wm]overlay=W-w-26:26[vout]"
        )
        _run(
            [
                ffmpeg_path(), "-y", "-i", str(merged), "-i", str(watermark_path),
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "0:a:0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "copy", "-movflags", "+faststart", str(destination),
            ]
        )
    else:
        _run(
            [
                ffmpeg_path(), "-y", "-i", str(merged),
                "-vf", ass_filter,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "copy", "-movflags", "+faststart", str(destination),
            ]
        )
    shutil.rmtree(work, ignore_errors=True)


def export_ratios(master_9_16: Path, out_4_5: Path, out_16_9: Path) -> None:
    burn_from_existing = [
        (out_4_5, (1080, 1350)),
        (out_16_9, (1920, 1080)),
    ]
    for dest, (width, height) in burn_from_existing:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if width > height:
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x111111"
            )
        else:
            vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
        _run(
            [
                ffmpeg_path(),
                "-y",
                "-i",
                str(master_9_16),
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(dest),
            ]
        )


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
        vf_parts += [
            "unsharp=3:3:0.5:3:3:0.0",
            "eq=contrast=1.06:saturation=1.04:gamma=0.98",
            "colorbalance=rs=0.02:bs=-0.02:rh=0.02:bh=-0.02",
        ]
    if actual > 0.5 and target > actual + 0.15:
        factor = min(1.18, target / actual)
        if factor > 1.02:
            vf_parts.append(f"setpts={factor:.4f}*PTS")
        stretched = actual * factor
        if target > stretched + 0.05:
            pad_sec = target - stretched
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={pad_sec:.3f}")
    vf_parts.append("fps=30")
    tmp = dest.with_suffix(".upscaled.mp4")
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


def stitch_shots_crossfade(shots: list[Path], dest: Path, fade_sec: float = 0.0) -> None:
    """Join several shots with clean cinematic hard cuts (fade_sec<=0.01) or short cross-dissolve, plus silent audio bed."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not shots:
        raise ValueError("No shots to stitch")
    if len(shots) == 1:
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
        lst.write_text("\n".join(f"file '{p.as_posix()}'" for p in shots), encoding="utf-8")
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
