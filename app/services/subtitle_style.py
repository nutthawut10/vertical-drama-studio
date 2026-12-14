from __future__ import annotations

import json
import re
from pathlib import Path

from app.config import settings

SUBTITLE_PRESETS = {
    "lakorn_clean": {
        "label": "ละครทีวี สะอาดตา (Clean White)",
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 46,
        "bold": False,
        "outline": 2,
        "box": False,
        "hide_speaker": True,
    },
    "clean_white": {
        "label": "ขาวสะอาด (มาตรฐาน)",
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 52,
        "bold": False,
        "outline": 3,
        "box": False,
        "hide_speaker": True,
    },
    "cinema_yellow": {
        "label": "เหลืองทองภาพยนตร์",
        "primary_hex": "#FFD60A",
        "outline_hex": "#000000",
        "font_size": 54,
        "bold": True,
        "outline": 3,
        "box": False,
        "hide_speaker": True,
    },
    "tiktok_pop": {
        "label": "ตัวหนาเด่น TikTok",
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 60,
        "bold": True,
        "outline": 5,
        "box": False,
        "hide_speaker": True,
    },
    "dark_box": {
        "label": "กล่องดำโปร่งแสง",
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 50,
        "bold": False,
        "outline": 2,
        "box": True,
        "hide_speaker": True,
    },
    "minimal_soft": {
        "label": "มินิมอลนุ่มนวล",
        "primary_hex": "#F8FAFC",
        "outline_hex": "#1E293B",
        "font_size": 46,
        "bold": False,
        "outline": 2,
        "box": False,
        "hide_speaker": True,
    },
}

DEFAULT_STYLE = {
    "language": "th",
    "preset": "lakorn_clean",
    "prompt_font": "",
    "font_size": 46,
    "primary_hex": "#FFFFFF",
    "outline_hex": "#000000",
    "bold": False,
    "outline": 2,
    "box": False,
    "hide_speaker": True,
    "enabled": True,
}


_EMOTION_TAG_RE = re.compile(r"\[[^\]]{1,48}\]")
_SPEAKER_PREFIX_RE = re.compile(r"^[^:\n]{1,36}:\s*")


def clean_subtitle_text(text: str, hide_speaker: bool = True) -> str:
    """Clean burned-in subtitle text: strip speaker prefix and [emotion] tags when hide_speaker is True."""
    s = (text or "").replace("\r", " ").replace("\n", " ").strip()
    if not s:
        return ""
    if hide_speaker:
        s = _EMOTION_TAG_RE.sub("", s).strip()
        s = _SPEAKER_PREFIX_RE.sub("", s, count=1).strip()
        s = _EMOTION_TAG_RE.sub("", s).strip()
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def hex_to_ass(hex_color: str, alpha: str = "00") -> str:
    h = (hex_color or "#FFFFFF").strip().lstrip("#")
    if len(h) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        h = "FFFFFF"
    rr, gg, bb = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha}{bb}{gg}{rr}".upper()


def parse_prompt_font(prompt_text: str, base: dict | None = None) -> dict:
    """แปลง Prompt ภาษาไทย/อังกฤษ ให้เป็นค่าสี ขนาด ความหนา และกรอบซับไตเติลจริง."""
    cfg = {**DEFAULT_STYLE, **(base or {})}
    p = (prompt_text or "").lower()
    if not p:
        return cfg
    if any(k in p for k in ("เหลือง", "ทอง", "yellow", "gold")):
        cfg["primary_hex"] = "#FFD60A"
    elif any(k in p for k in ("ฟ้า", "น้ำเงิน", "cyan", "blue")):
        cfg["primary_hex"] = "#38BDF8"
    elif any(k in p for k in ("แดง", "red", "crimson")):
        cfg["primary_hex"] = "#F87171"
    elif any(k in p for k in ("เขียว", "green", "mint")):
        cfg["primary_hex"] = "#4ADE80"
    elif any(k in p for k in ("ชมพู", "pink", "rose")):
        cfg["primary_hex"] = "#F472B6"
    elif any(k in p for k in ("ขาว", "white")):
        cfg["primary_hex"] = "#FFFFFF"

    if any(k in p for k in ("กล่อง", "พื้นหลัง", "แถบดำ", "box", "pill", "background")):
        cfg["box"] = True
    if any(k in p for k in ("ไม่มีกล่อง", "no box", "transparent")):
        cfg["box"] = False
    if any(k in p for k in ("หนา", "bold", "เด่น", "tiktok", "pop")):
        cfg["bold"] = True
        cfg["outline"] = 5
    if any(k in p for k in ("บาง", "มินิมอล", "minimal", "thin", "soft")):
        cfg["bold"] = False
        cfg["outline"] = 2
    if any(k in p for k in ("ใหญ่", "large", "big", "huge")):
        cfg["font_size"] = max(58, int(cfg.get("font_size") or 52))
    elif any(k in p for k in ("เล็ก", "small", "compact")):
        cfg["font_size"] = min(44, int(cfg.get("font_size") or 52))
    return cfg


def _style_path(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id) / ".subtitle.json"


def load_episode_subtitle_style(series_id: int, episode_id: int) -> dict:
    p = _style_path(series_id, episode_id)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {**DEFAULT_STYLE, **data}
        except Exception:
            pass
    return dict(DEFAULT_STYLE)


def save_episode_subtitle_style(
    series_id: int,
    episode_id: int,
    *,
    language: str = "th",
    preset: str = "lakorn_clean",
    prompt_font: str = "",
    font_size: int = 46,
    enabled: bool = True,
    hide_speaker: bool = True,
) -> dict:
    base = SUBTITLE_PRESETS.get(preset, SUBTITLE_PRESETS["lakorn_clean"])
    cfg = {
        **DEFAULT_STYLE,
        **base,
        "language": "en" if language == "en" else "th",
        "preset": preset if preset in SUBTITLE_PRESETS else "lakorn_clean",
        "prompt_font": (prompt_font or "").strip()[:300],
        "font_size": max(36, min(int(font_size or base["font_size"]), 76)),
        "enabled": bool(enabled),
        "hide_speaker": bool(hide_speaker),
    }
    if cfg["prompt_font"]:
        cfg = parse_prompt_font(cfg["prompt_font"], cfg)
    p = _style_path(series_id, episode_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg
