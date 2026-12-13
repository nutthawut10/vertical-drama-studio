"""Procedural FFmpeg SFX engine for vertical drama scenes.

Generates and caches lightweight ambient/impact SFX beds under `storage/sfx/{name}.mp3`
and softly mixes them into scene clips without re-encoding video (`-c:v copy`).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from app.config import settings

SFX_RECIPES: dict[str, tuple[str, str]] = {
    "rain": (
        "anoisesrc=color=pink:sample_rate=44100:duration=8:amplitude=0.35",
        "bandpass=f=1800:width_type=q:w=0.8,lowpass=f=4800,afade=t=in:st=0:d=0.6,afade=t=out:st=7.2:d=0.8",
    ),
    "thunder": (
        "anoisesrc=color=brown:sample_rate=44100:duration=4.5:amplitude=0.75",
        "lowpass=f=180,aecho=0.8:0.85:260:0.45,afade=t=in:st=0:d=0.15,afade=t=out:st=2.4:d=2.0",
    ),
    "heartbeat": (
        "aevalsrc=0.75*sin(2*PI*55*t)*(exp(-25*mod(t,0.85))+0.65*exp(-28*mod(t+0.62,0.85))):s=44100:d=6.0",
        "lowpass=f=150,afade=t=in:st=0:d=0.2,afade=t=out:st=5.5:d=0.5",
    ),
    "whoosh": (
        "anoisesrc=color=pink:sample_rate=44100:duration=1.8:amplitude=0.55",
        "bandpass=f=900:width_type=q:w=1.2,afade=t=in:st=0:d=0.35,afade=t=out:st=0.8:d=1.0",
    ),
    "door": (
        "aevalsrc=0.8*sin(2*PI*110*t)*exp(-14*t)+0.45*sin(2*PI*240*t)*exp(-22*t):s=44100:d=1.5",
        "lowpass=f=450,aecho=0.7:0.75:90:0.25,afade=t=out:st=0.5:d=1.0",
    ),
    "tension_hit": (
        "aevalsrc=0.75*sin(2*PI*48*t)*exp(-2.2*t)+0.30*sin(2*PI*311*t)*exp(-3.5*t):s=44100:d=3.0",
        "lowpass=f=1200,aecho=0.8:0.8:180:0.4,afade=t=out:st=1.4:d=1.6",
    ),
}

_SFX_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("thunder", re.compile(r"(ฟ้าร้อง|ฟ้าผ่า|พายุ|\bthunder\b|\blightning\b|\bstorm\b)", re.I)),
    ("rain", re.compile(r"(ฝนตก|สายฝน|เปียกฝน|กลางฝน|ฝน|\brain\b|\brainy\b|\bdrizzle\b|\bdownpour\b)", re.I)),
    ("tension_hit", re.compile(r"(ตบหน้า|ตบ|กรี๊ด|กระแทก|ชน|ระเบิด|แก้วแตก|\bslap\b|\bscream\b|\bcrash\b|\bslam\b|\bshatter\b|\bgunshot\b|\bexplosion\b)", re.I)),
    ("door", re.compile(r"(ประตู|เคาะ|\bdoor\b|\bknock\b|\bknocking\b)", re.I)),
    ("heartbeat", re.compile(r"(หัวใจ|ใจเต้น|ตื่นเต้น|อกสั่น|\bheartbeat\b|\bpulse\b|\bpanic\b)", re.I)),
    ("whoosh", re.compile(r"(วิ่งผ่าน|พุ่ง|หันขวับ|ย้อนอดีต|\bwhoosh\b|\bflashback\b|\bswoosh\b)", re.I)),
]


def detect_scene_sfx(dialogue: str, visual_prompt: str) -> str | None:
    """Detect the best matching procedural SFX key from Thai/English dialogue + visual prompt."""
    haystack = f"{dialogue or ''} {visual_prompt or ''}".strip()
    if not haystack:
        return None
    for sfx_name, pattern in _SFX_RULES:
        if pattern.search(haystack):
            return sfx_name
    return None


def ensure_sfx_track(sfx_name: str) -> Path | None:
    """Generate and cache a procedural SFX MP3 under `storage/sfx/{name}.mp3`."""
    key = str(sfx_name or "").strip().lower()
    recipe = SFX_RECIPES.get(key)
    if recipe is None:
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out = settings.storage_path / "sfx" / f"{key}.mp3"
    if out.is_file() and out.stat().st_size > 1000:
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.mp3")
    src_expr, af = recipe
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-f", "lavfi",
                "-i", src_expr,
                "-af", af,
                "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k",
                str(tmp),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        if tmp.is_file() and tmp.stat().st_size > 500:
            shutil.move(str(tmp), str(out))
            return out
    except Exception:
        tmp.unlink(missing_ok=True)
    return None


def mix_sfx_into_clip(clip_path: Path, sfx_name: str, volume: float = 0.20) -> bool:
    """Softly blend procedural SFX into a scene clip's audio while copying video (`-c:v copy`)."""
    if not clip_path.is_file():
        return False
    sfx_path = ensure_sfx_track(sfx_name)
    if sfx_path is None:
        return False
    from app.services.ffmpeg_composer import _run, ffmpeg_path, has_audio, probe_duration

    dur = max(0.5, probe_duration(clip_path))
    vol = max(0.03, min(0.5, float(volume)))
    fade_out_st = max(0.0, dur - 0.6)
    tmp = clip_path.with_suffix(".sfx.mp4")
    try:
        sfx_chain = (
            f"[1:a]aloop=loop=-1:size=2e9,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"volume={vol:.3f},afade=t=in:st=0:d=0.25,afade=t=out:st={fade_out_st:.3f}:d=0.6[sfx]"
        )
        if has_audio(clip_path):
            fc = f"{sfx_chain};[0:a][sfx]amix=inputs=2:duration=first:dropout_transition=1,alimiter=limit=0.95[aout]"
        else:
            fc = f"{sfx_chain};[sfx]alimiter=limit=0.95[aout]"
        _run(
            [
                ffmpeg_path(), "-y",
                "-i", str(clip_path),
                "-i", str(sfx_path),
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                "-shortest",
                str(tmp),
            ]
        )
        if tmp.is_file() and tmp.stat().st_size > 1000:
            shutil.move(str(tmp), str(clip_path))
            return True
    except Exception:
        tmp.unlink(missing_ok=True)
    return False
