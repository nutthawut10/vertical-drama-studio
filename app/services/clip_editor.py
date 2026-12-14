"""Non-destructive Scene Clip Editor & Audio Remix service (FFmpeg).

Provides fast post-render editing without re-running GPU video generation:
- `edit_scene_clip`: frame-accurate trim (start/end), playback speed (0.5x–2.0x), and volume (-12..+12 dB)
- `remix_voice_into_clip`: cleanly replace/remix a scene clip's voice track (extending last frame if voice is longer)

Callers should archive the previous clip via `archive_clip_version` before calling these functions.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from app.services.ffmpeg_composer import ffmpeg_path, has_audio, probe_duration


def _atempo_chain(speed: float) -> list[str]:
    """Build FFmpeg atempo filter chain for any speed in [0.25, 4.0] (each stage within [0.5, 2.0])."""
    stages: list[str] = []
    rem = float(speed)
    while rem > 2.0 + 1e-6:
        stages.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5 - 1e-6:
        stages.append("atempo=0.5")
        rem /= 0.5
    if abs(rem - 1.0) > 1e-4:
        stages.append(f"atempo={rem:.4f}")
    return stages


def _touch_mtime(path: Path) -> None:
    now = time.time()
    try:
        os.utime(path, (now, now))
    except OSError:
        pass


def edit_scene_clip(
    clip_path: Path,
    *,
    trim_start: float = 0.0,
    trim_end: float = 0.0,
    speed: float = 1.0,
    volume_db: float = 0.0,
) -> tuple[bool, str]:
    """Trim, change speed (0.5x–2.0x), and/or adjust volume (-12..+12 dB) on an existing scene clip.

    Preserves 9:16 H.264 (`yuv420p`) + AAC 44.1kHz stereo compatibility for seamless `burn_master` merging.
    """
    if not clip_path or not clip_path.is_file():
        return False, "ไม่พบไฟล์คลิปของฉากนี้"
    ff = ffmpeg_path()
    if not shutil.which(ff) and ff == "ffmpeg":
        return False, "ไม่พบ FFmpeg ในระบบ"

    try:
        t_start = max(0.0, float(trim_start or 0.0))
        t_end = max(0.0, float(trim_end or 0.0))
        spd = float(speed if speed not in (None, "") else 1.0)
        vol = float(volume_db or 0.0)
    except (TypeError, ValueError):
        return False, "ค่าพารามิเตอร์ตัดต่อไม่ถูกต้อง"

    if spd < 0.5 or spd > 2.0:
        return False, "ความเร็วต้องอยู่ระหว่าง 0.5x ถึง 2.0x"
    if vol < -12.0 or vol > 12.0:
        return False, "ระดับเสียงต้องอยู่ระหว่าง -12 dB ถึง +12 dB"

    orig_dur = probe_duration(clip_path)
    if orig_dur > 0:
        if t_start >= orig_dur - 0.2:
            return False, f"เวลาเริ่มตัด ({t_start:.1f}s) เกินความยาวคลิป ({orig_dur:.1f}s)"
        if t_end > 0 and t_end > orig_dur:
            t_end = orig_dur
    if t_end > 0 and t_end <= t_start + 0.2:
        return False, "เวลาจบต้องมากกว่าเวลาเริ่มอย่างน้อย 0.2 วินาที"

    no_trim = t_start <= 1e-4 and t_end <= 1e-4
    no_speed = abs(spd - 1.0) <= 1e-4
    no_vol = abs(vol) <= 1e-4
    if no_trim and no_speed and no_vol:
        return False, "ยังไม่ได้เปลี่ยนค่าตัดต่อ (ตัดเวลา / ความเร็ว / เสียง)"

    clip_has_audio = has_audio(clip_path)

    # Build frame-accurate video filter chain
    vf_parts: list[str] = []
    if not no_trim:
        if t_end > 0:
            vf_parts.append(f"trim=start={t_start:.3f}:end={t_end:.3f}")
        else:
            vf_parts.append(f"trim=start={t_start:.3f}")
        vf_parts.append("setpts=PTS-STARTPTS")
    if not no_speed:
        vf_parts.append(f"setpts=({1.0 / spd:.6f})*PTS")
    vf_parts.append("format=yuv420p")
    vf_str = ",".join(vf_parts)

    tmp = clip_path.with_suffix(".edit.tmp.mp4")
    tmp.unlink(missing_ok=True)
    try:
        if clip_has_audio:
            af_parts: list[str] = []
            if not no_trim:
                if t_end > 0:
                    af_parts.append(f"atrim=start={t_start:.3f}:end={t_end:.3f}")
                else:
                    af_parts.append(f"atrim=start={t_start:.3f}")
                af_parts.append("asetpts=PTS-STARTPTS")
            if not no_speed:
                af_parts.extend(_atempo_chain(spd))
            if not no_vol:
                af_parts.append(f"volume={vol:+.1f}dB")
            af_str = ",".join(af_parts) if af_parts else "anull"
            cmd = [
                ff, "-y",
                "-i", str(clip_path),
                "-vf", vf_str,
                "-af", af_str,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                "-movflags", "+faststart",
                str(tmp),
            ]
        else:
            cmd = [
                ff, "-y",
                "-i", str(clip_path),
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-vf", vf_str,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                "-shortest", "-movflags", "+faststart",
                str(tmp),
            ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1000:
            err_tail = (proc.stderr or "").strip().splitlines()[-1:] or ["ffmpeg failed"]
            return False, f"ตัดต่อคลิปไม่สำเร็จ ({err_tail[0][:120]})"
        shutil.move(str(tmp), str(clip_path))
        _touch_mtime(clip_path)
    except subprocess.TimeoutExpired:
        tmp.unlink(missing_ok=True)
        return False, "ตัดต่อคลิปใช้เวลานานเกินกำหนด"
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        return False, f"ตัดต่อคลิปไม่สำเร็จ ({exc.__class__.__name__})"
    finally:
        tmp.unlink(missing_ok=True)

    new_dur = probe_duration(clip_path)
    parts: list[str] = []
    if not no_trim:
        end_lbl = f"{t_end:.1f}s" if t_end > 0 else "จบ"
        parts.append(f"ตัด {t_start:.1f}s–{end_lbl}")
    if not no_speed:
        parts.append(f"สปีด {spd:.2g}x")
    if not no_vol:
        parts.append(f"เสียง {vol:+.0f}dB")
    summary = " · ".join(parts)
    return True, f"ตัดต่อคลิปแล้ว ({summary} · {new_dur:.1f}s)"


def remix_voice_into_clip(
    clip_path: Path,
    audio_path: Path,
    *,
    voice_gain_db: float = 0.0,
) -> tuple[bool, str]:
    """Replace/remix the voice track of an existing scene clip cleanly without re-rendering video."""
    if not clip_path or not clip_path.is_file():
        return False, "ไม่พบไฟล์คลิปของฉากนี้"
    if not audio_path or not audio_path.is_file() or audio_path.stat().st_size < 100:
        return False, "ไม่พบไฟล์เสียงพากย์ใหม่"
    ff = ffmpeg_path()
    if not shutil.which(ff) and ff == "ffmpeg":
        return False, "ไม่พบ FFmpeg ในระบบ"

    try:
        gain = max(-12.0, min(12.0, float(voice_gain_db or 0.0)))
    except (TypeError, ValueError):
        gain = 0.0

    video_len = probe_duration(clip_path)
    voice_len = probe_duration(audio_path)
    gap = voice_len - video_len

    af_parts: list[str] = []
    if abs(gain) > 1e-4:
        af_parts.append(f"volume={gain:+.1f}dB")
    af_parts.append("apad")
    af_str = ",".join(af_parts)

    tmp = clip_path.with_suffix(".remix.tmp.mp4")
    tmp.unlink(missing_ok=True)
    try:
        cmd = [ff, "-y", "-i", str(clip_path), "-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0"]
        if gap > 0.05:
            cmd += [
                "-vf", f"tpad=stop_mode=clone:stop_duration={gap + 0.15:.3f},format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            ]
        else:
            cmd += ["-c:v", "copy"]
        cmd += [
            "-af", af_str,
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            "-shortest", "-movflags", "+faststart",
            str(tmp),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1000:
            err_tail = (proc.stderr or "").strip().splitlines()[-1:] or ["ffmpeg remix failed"]
            return False, f"ผสมเสียงใหม่ไม่สำเร็จ ({err_tail[0][:120]})"
        shutil.move(str(tmp), str(clip_path))
        _touch_mtime(clip_path)
    except subprocess.TimeoutExpired:
        tmp.unlink(missing_ok=True)
        return False, "ผสมเสียงใหม่ใช้เวลานานเกินกำหนด"
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        return False, f"ผสมเสียงใหม่ไม่สำเร็จ ({exc.__class__.__name__})"
    finally:
        tmp.unlink(missing_ok=True)

    new_dur = probe_duration(clip_path)
    return True, f"ผสมเสียงพากย์ใหม่ลงคลิปแล้ว ({new_dur:.1f}s)"
