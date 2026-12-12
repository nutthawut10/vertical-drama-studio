from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from app.config import settings

PALETTE = ("0x1C1C1E", "0x2C2C2E", "0x3A3A3C", "0x1D2A36", "0x2B241C", "0x243028")


def ffmpeg_path() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _run(args: list[str]) -> None:
    subprocess.run(args, check=True, capture_output=True, text=True)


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


def mix_voice(clip: Path, voice: Path | None, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if voice is None or not voice.exists() or voice.stat().st_size == 0:
        if clip != destination:
            shutil.copyfile(clip, destination)
        return
    _run(
        [
            ffmpeg_path(),
            "-y",
            "-i",
            str(clip),
            "-i",
            str(voice),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            str(destination),
        ]
    )


def _ass_for(
    lines: list[tuple[float, float, str]],
    width: int,
    height: int,
    bottom_margin: int,
    style: dict | None = None,
) -> str:
    from app.services.subtitle_style import DEFAULT_STYLE, hex_to_ass

    st = {**DEFAULT_STYLE, **(style or {})}
    primary = hex_to_ass(st.get("primary_hex", "#FFFFFF"), "00")
    outline_col = hex_to_ass(st.get("outline_hex", "#000000"), "30")
    back_col = hex_to_ass("#000000", "70" if st.get("box") else "96")
    bold_flag = -1 if st.get("bold") else 0
    border_style = 3 if st.get("box") else 1
    outline_w = int(st.get("outline") or 3)
    font_size = int(st.get("font_size") or 52)
    events = []
    for start, end, text in lines:
        safe = text.replace("\n", " ").replace("{", "(").replace("}", ")")
        events.append(
            f"Dialogue: 0,{_ts(start)},{_ts(end)},Default,,0,0,0,,{safe}"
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
Style: Default,Noto Sans Thai,{font_size},{primary},&H000000FF,{outline_col},{back_col},{bold_flag},0,0,0,100,100,0,0,{border_style},{outline_w},0,2,72,72,{bottom_margin},1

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
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = destination.parent / f".build-{destination.stem}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    scaled: list[Path] = []
    width, height = size
    for index, clip in enumerate(clips):
        out = work / f"{index:02d}.mp4"
        _run(
            [
                ffmpeg_path(),
                "-y",
                "-i",
                str(clip),
                "-vf",
                f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                str(out),
            ]
        )
        scaled.append(out)
    concat_list = work / "list.txt"
    concat_list.write_text("".join(f"file '{p.as_posix()}'\n" for p in scaled), encoding="utf-8")
    merged = work / "merged.mp4"
    _run(
        [
            ffmpeg_path(),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            str(merged),
        ]
    )
    cursor = 0.0
    cues: list[tuple[float, float, str]] = []
    for text, duration in zip(dialogues, durations):
        spoken = (text or "").strip()
        if ":" in spoken:
            spoken = spoken.split(":", 1)[1].strip()
        if spoken:
            cues.append((cursor + 0.2, cursor + max(duration - 0.2, 0.8), spoken))
        cursor += duration
    if not cues:
        shutil.copyfile(merged, destination)
        shutil.rmtree(work, ignore_errors=True)
        return
    # Safe zone: keep subtitles above the bottom caption bar.
    margin = int(height * 0.22)
    ass = work / "subs.ass"
    ass.write_text(_ass_for(cues, width, height, margin, style=subtitle_style), encoding="utf-8")
    fonts = settings.font_path.parent
    _run(
        [
            ffmpeg_path(),
            "-y",
            "-i",
            str(merged),
            "-vf",
            f"ass={ass.as_posix()}:fontsdir={fonts.as_posix()}",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(destination),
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
        )
        return max(0.0, float((out.stdout or "").strip()))
    except Exception:
        return 0.0


def upscale_and_match(
    src: Path,
    target_duration: float,
    dest: Path,
    width: int = 720,
    height: int = 1280,
) -> None:
    """Upscale คลิปจาก Colab (เช่น 480x832) เป็น 720x1280 พร้อมปรับความยาวให้พอดีฉาก."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = max(1.0, float(target_duration or 3.0))
    actual = probe_duration(src)
    vf_parts = [
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={width}:{height}",
        "unsharp=3:3:0.5:3:3:0.0",
        "eq=contrast=1.06:saturation=1.04:gamma=0.98",
        "colorbalance=rs=0.02:bs=-0.02:rh=0.02:bh=-0.02",
    ]
    if actual > 0.5 and target > actual + 0.15:
        factor = min(1.6, target / actual)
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
            "-shortest",
            str(tmp),
        ]
    )
    shutil.move(str(tmp), str(dest))


def stitch_shots_crossfade(shots: list[Path], dest: Path, fade_sec: float = 0.35) -> None:
    """ต่อหลาย shot เข้าด้วยกันแบบ crossfade เนียนตาสำหรับฉากยาว."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not shots:
        raise ValueError("No shots to stitch")
    if len(shots) == 1:
        shutil.copyfile(shots[0], dest)
        return
    args = [ffmpeg_path(), "-y"]
    for shot in shots:
        args.extend(["-i", str(shot)])
    durations = [max(1.0, probe_duration(s)) for s in shots]
    filters: list[str] = []
    cur_label = "[0:v]"
    offset = max(0.2, durations[0] - fade_sec)
    for i in range(1, len(shots)):
        out_label = f"[v{i}]"
        f = min(fade_sec, durations[i] * 0.25, durations[i - 1] * 0.25)
        filters.append(f"{cur_label}[{i}:v]xfade=transition=fade:duration={f:.3f}:offset={offset:.3f}{out_label}")
        cur_label = out_label
        offset = max(offset + 0.2, offset + durations[i] - f)
    args.extend([
        "-filter_complex",
        ";".join(filters),
        "-map",
        cur_label,
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(dest),
    ])
    try:
        _run(args)
    except subprocess.CalledProcessError:
        # Fallback: simple concat if xfade fails on odd codec/fps
        lst = dest.with_suffix(".concat.txt")
        lst.write_text("\n".join(f"file '{p.as_posix()}'" for p in shots), encoding="utf-8")
        try:
            _run([
                ffmpeg_path(), "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(dest),
            ])
        finally:
            lst.unlink(missing_ok=True)
