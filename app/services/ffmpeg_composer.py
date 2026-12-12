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


def render_color_clip(destination: Path, duration_sec: int, scene_order: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    color = PALETTE[(scene_order - 1) % len(PALETTE)]
    _run(
        [
            ffmpeg_path(),
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=720x1280:d={max(duration_sec, 1)}:r=30",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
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


def _ass_for(lines: list[tuple[float, float, str]], width: int, height: int, bottom_margin: int) -> str:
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
Style: Default,Noto Sans Thai,54,&H00FFFFFF,&H000000FF,&H96000000,&H64000000,0,0,0,0,100,100,0,0,1,3,0,2,90,90,{bottom_margin},1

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
    # Safe zone: keep subtitles above the bottom caption bar.
    margin = int(height * 0.22)
    ass = work / "subs.ass"
    ass.write_text(_ass_for(cues, width, height, margin), encoding="utf-8")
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
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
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
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(dest),
            ]
        )
