from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from app.config import settings

BGM_MOODS: dict[str, dict[str, str]] = {
    "none": {"label": "ไม่ใส่ดนตรีประกอบ", "expr": ""},
    "custom": {"label": "เพลงที่อัปโหลดเอง (Custom MP3)", "expr": ""},
    "action_hunter": {
        "label": "แอ็กชันฮันเตอร์ / ปลุกพลัง (Action Hunter)",
        "expr": "0.38*sin(2*PI*55*t)*(0.55+0.45*sin(2*PI*1.25*t))+0.26*sin(2*PI*82.4*t)+0.22*sin(2*PI*110*t)*(0.5+0.5*sin(2*PI*2.5*t))+0.14*sin(2*PI*164.8*t)",
    },
    "epic_climax": {
        "label": "ไคลแม็กซ์ / เผด็จศึก (Epic Climax)",
        "expr": "0.42*sin(2*PI*49*t)*(0.6+0.4*sin(2*PI*1.5*t))+0.28*sin(2*PI*73.4*t)+0.22*sin(2*PI*98*t)+0.16*sin(2*PI*146.8*t)*(0.5+0.5*sin(2*PI*0.75*t))",
    },
    "tense": {
        "label": "ตึงเครียด / ระทึก (Tense)",
        "expr": "0.35*sin(2*PI*55*t)*(0.6+0.4*sin(2*PI*0.35*t))+0.25*sin(2*PI*82.4*t)+0.18*sin(2*PI*110*t)*(0.5+0.5*sin(2*PI*0.7*t))+0.12*sin(2*PI*116.5*t)",
    },
    "revenge": {
        "label": "แก้แค้น / ดุดัน (Revenge)",
        "expr": "0.40*sin(2*PI*49*t)*(0.65+0.35*sin(2*PI*0.5*t))+0.25*sin(2*PI*73.4*t)+0.20*sin(2*PI*98*t)*(0.5+0.5*sin(2*PI*1.0*t))+0.10*sin(2*PI*146.8*t)",
    },
    "romantic": {
        "label": "โรแมนติก / อบอุ่น (Romantic)",
        "expr": "0.30*sin(2*PI*130.8*t)+0.25*sin(2*PI*164.8*t)+0.22*sin(2*PI*196*t)+0.18*sin(2*PI*246.9*t)*(0.7+0.3*sin(2*PI*0.25*t))",
    },
    "sad": {
        "label": "เศร้า / ดราม่า (Sad)",
        "expr": "0.34*sin(2*PI*110*t)+0.26*sin(2*PI*130.8*t)+0.22*sin(2*PI*164.8*t)*(0.6+0.4*sin(2*PI*0.2*t))+0.12*sin(2*PI*220*t)",
    },
    "mystery": {
        "label": "ลึกลับ / หักมุม (Mystery)",
        "expr": "0.32*sin(2*PI*65.4*t)*(0.6+0.4*sin(2*PI*0.3*t))+0.22*sin(2*PI*98*t)+0.18*sin(2*PI*123.5*t)+0.16*sin(2*PI*155.6*t)*(0.5+0.5*sin(2*PI*0.4*t))",
    },
}

DEFAULT_AUDIO_SETTINGS = {
    "bgm_mood": "none",
    "bgm_volume": 0.16,
    "auto_duck": True,
    "chain_frames": True,
    "sfx_enabled": True,
    "sfx_volume": 0.22,
    "ambience_enabled": True,
    "ambience_volume": 0.14,
    "default_ambience": "auto",
    "lip_sync": False,
}


def _audio_file(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id) / "audio_settings.json"


def load_episode_audio_settings(series_id: int, episode_id: int) -> dict:
    data = dict(DEFAULT_AUDIO_SETTINGS)
    p = _audio_file(series_id, episode_id)
    if p.is_file():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                mood = str(loaded.get("bgm_mood") or "none").lower()
                if mood not in BGM_MOODS:
                    mood = "none"
                data["bgm_mood"] = mood
                vol = float(loaded.get("bgm_volume", DEFAULT_AUDIO_SETTINGS["bgm_volume"]))
                data["bgm_volume"] = round(max(0.0, min(0.5, vol)), 2)
                data["auto_duck"] = bool(loaded.get("auto_duck", True))
                data["chain_frames"] = bool(loaded.get("chain_frames", True))
                data["sfx_enabled"] = bool(loaded.get("sfx_enabled", True))
                data["sfx_volume"] = round(max(0.0, min(0.6, float(loaded.get("sfx_volume", 0.22)))), 2)
                data["ambience_enabled"] = bool(loaded.get("ambience_enabled", True))
                data["ambience_volume"] = round(max(0.0, min(0.5, float(loaded.get("ambience_volume", 0.14)))), 2)
                data["default_ambience"] = str(loaded.get("default_ambience") or "auto").lower()
                data["lip_sync"] = bool(loaded.get("lip_sync", False))
        except Exception:
            pass
    return data


def save_episode_audio_settings(
    series_id: int,
    episode_id: int,
    *,
    bgm_mood: str = "none",
    bgm_volume: float = 0.16,
    auto_duck: bool = True,
    chain_frames: bool = True,
    sfx_enabled: bool = True,
    sfx_volume: float = 0.22,
    ambience_enabled: bool = True,
    ambience_volume: float = 0.14,
    default_ambience: str = "auto",
    lip_sync: bool = False,
) -> dict:
    mood = str(bgm_mood or "none").lower()
    if mood not in BGM_MOODS:
        mood = "none"
    clean = {
        "bgm_mood": mood,
        "bgm_volume": round(max(0.0, min(0.5, float(bgm_volume))), 2),
        "auto_duck": bool(auto_duck),
        "chain_frames": bool(chain_frames),
        "sfx_enabled": bool(sfx_enabled),
        "sfx_volume": round(max(0.0, min(0.6, float(sfx_volume))), 2),
        "ambience_enabled": bool(ambience_enabled),
        "ambience_volume": round(max(0.0, min(0.5, float(ambience_volume))), 2),
        "default_ambience": str(default_ambience or "auto").lower(),
        "lip_sync": bool(lip_sync),
    }
    p = _audio_file(series_id, episode_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean


def ensure_bgm_track(mood: str, duration_sec: float = 36.0) -> Path | None:
    """สร้างไฟล์ BGM bed แบบ ambient cinematic ด้วย FFmpeg และ cache ไว้ใช้ซ้ำ."""
    mood = str(mood or "none").lower()
    spec = BGM_MOODS.get(mood)
    if not spec or not spec["expr"]:
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out = settings.storage_path / "bgm" / f"{mood}.mp3"
    if out.is_file() and out.stat().st_size > 10_000:
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.mp3")
    dur = max(12.0, min(120.0, float(duration_sec)))
    # Smooth ambient synth pad with lowpass warmth & gentle reverb-like echo
    af = f"lowpass=f=520,aecho=0.8:0.85:420:0.35,afade=t=in:st=0:d=2.0,afade=t=out:st={dur-2.5:.1f}:d=2.5,volume=0.85"
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-f", "lavfi",
                "-i", f"aevalsrc={spec['expr']}:s=44100:d={dur:.1f}",
                "-af", af,
                "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k",
                str(tmp),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        if tmp.is_file() and tmp.stat().st_size > 1000:
            shutil.move(str(tmp), str(out))
            return out
    except Exception:
        tmp.unlink(missing_ok=True)
    return None


def mix_bgm_ducking(
    video_path: Path,
    dest_path: Path,
    bgm_mood: str,
    bgm_volume: float = 0.16,
    auto_duck: bool = True,
    custom_bgm_path: Path | None = None,
) -> bool:
    """ผสมดนตรีประกอบเข้ากับวิดีโอพร้อม auto-ducking (หรี่เพลงอัตโนมัติเมื่อมีเสียงพูด)."""
    mood = str(bgm_mood or "none").lower()
    if mood == "none" or bgm_volume <= 0.005 or not video_path.is_file():
        return False
    if mood == "custom":
        if custom_bgm_path is not None and custom_bgm_path.is_file() and custom_bgm_path.stat().st_size > 1000:
            bgm_path: Path | None = custom_bgm_path
        else:
            return False
    else:
        bgm_path = ensure_bgm_track(mood)
    if bgm_path is None:
        return False
    from app.services.ffmpeg_composer import _run, ffmpeg_path, has_audio, probe_duration

    dur = max(1.0, probe_duration(video_path))
    vol = max(0.02, min(0.5, float(bgm_volume)))
    fade_in_d = min(1.2, dur * 0.3)
    fade_out_d = min(2.0, dur * 0.4)
    fade_out_st = max(0.0, dur - fade_out_d)
    tmp = dest_path.with_suffix(".bgm.mp4")
    try:
        bgm_chain = (
            f"[1:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"aloop=loop=-1:size=2000000000,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"volume={vol:.3f},afade=t=in:st=0:d={fade_in_d:.2f},afade=t=out:st={fade_out_st:.3f}:d={fade_out_d:.2f}"
        )
        if has_audio(video_path) and auto_duck:
            fc = (
                f"{bgm_chain}[bgm];"
                f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo,asplit=2[vo_main][vo_sc];"
                f"[bgm][vo_sc]sidechaincompress=threshold=0.04:ratio=6:attack=60:release=420[bgm_duck];"
                f"[vo_main][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2,volume=2.0,alimiter=limit=0.95[aout]"
            )
        elif has_audio(video_path):
            fc = (
                f"{bgm_chain}[bgm];"
                f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo[vo_main];"
                f"[vo_main][bgm]amix=inputs=2:duration=first:dropout_transition=2,volume=2.0,alimiter=limit=0.95[aout]"
            )
        else:
            fc = f"{bgm_chain}[aout]"
        _run(
            [
                ffmpeg_path(), "-y",
                "-i", str(video_path),
                "-i", str(bgm_path),
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                "-movflags", "+faststart",
                "-shortest",
                str(tmp),
            ]
        )
        if tmp.is_file() and tmp.stat().st_size > 1000:
            shutil.move(str(tmp), str(dest_path))
            return True
    except Exception:
        tmp.unlink(missing_ok=True)
    return False
