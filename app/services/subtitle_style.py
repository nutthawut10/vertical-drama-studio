from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings

DEFAULT_FONT_FAMILY = "Prompt"

SUBTITLE_PRESETS = {
    "lakorn_clean": {
        "label": "ละครสั้น ชัดคม (Prompt Bold)",
        "font_family": DEFAULT_FONT_FAMILY,
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 58,
        "bold": True,
        "outline": 4.2,
        "shadow": 1.8,
        "box": False,
        "hide_speaker": True,
    },
    "clean_white": {
        "label": "ขาวสะอาด (Prompt มาตรฐาน)",
        "font_family": DEFAULT_FONT_FAMILY,
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 52,
        "bold": False,
        "outline": 3.0,
        "shadow": 1.4,
        "box": False,
        "hide_speaker": True,
    },
    "cinema_yellow": {
        "label": "เหลืองทองภาพยนตร์ (Prompt Cinema)",
        "font_family": DEFAULT_FONT_FAMILY,
        "primary_hex": "#FFD60A",
        "outline_hex": "#000000",
        "font_size": 54,
        "bold": True,
        "outline": 3.0,
        "shadow": 1.5,
        "box": False,
        "hide_speaker": True,
    },
    "tiktok_pop": {
        "label": "ตัวหนาเด่น TikTok (Prompt Bold)",
        "font_family": DEFAULT_FONT_FAMILY,
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 58,
        "bold": True,
        "outline": 4.5,
        "shadow": 1.5,
        "box": False,
        "hide_speaker": True,
    },
    "dark_box": {
        "label": "กล่องดำโปร่งแสง (Prompt Box)",
        "font_family": DEFAULT_FONT_FAMILY,
        "primary_hex": "#FFFFFF",
        "outline_hex": "#000000",
        "font_size": 48,
        "bold": False,
        "outline": 2.0,
        "shadow": 0.0,
        "box": True,
        "hide_speaker": True,
    },
    "minimal_soft": {
        "label": "มินิมอลนุ่มนวล (Prompt Minimal)",
        "font_family": DEFAULT_FONT_FAMILY,
        "primary_hex": "#F8FAFC",
        "outline_hex": "#1E293B",
        "font_size": 46,
        "bold": False,
        "outline": 2.5,
        "shadow": 1.0,
        "box": False,
        "hide_speaker": True,
    },
}

DEFAULT_STYLE = {
    "language": "th",
    "preset": "lakorn_clean",
    "font_family": DEFAULT_FONT_FAMILY,
    "prompt_font": "",
    "font_size": 58,
    "primary_hex": "#FFFFFF",
    "outline_hex": "#000000",
    "bold": True,
    "outline": 4.2,
    "shadow": 1.8,
    "box": False,
    "hide_speaker": True,
    "enabled": True,
}


_EMOTION_TAG_RE = re.compile(r"\[[^\]]{1,48}\]")
_SPEAKER_PREFIX_RE = re.compile(r"^[^:\n]{1,36}:\s*")
_THAI_LEADING_VOWELS = frozenset("เแโใไ")
_THAI_COMBINING = frozenset(
    "\u0e31\u0e33\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a"
    "\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e\u0e30\u0e32\u0e45\u0e46"
)
_THAI_BREAK_MARKERS = (
    "แต่",
    "เพราะ",
    "หรือ",
    "และ",
    "ถ้า",
    "แล้ว",
    "ส่วน",
    "ดังนั้น",
    "จนกว่า",
    "เมื่อ",
    "เพื่อ",
    "ก่อนที่",
    "หลังจาก",
    "ว่า",
    "ก็",
    "ฉัน",
    "คุณ",
    "ผม",
    "เธอ",
    "เขา",
    "เรา",
    "มัน",
    "ไม่",
)
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?…。！？])\s+|(?<=[;,:—–])\s+|\s{2,}|\n+")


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


def _safe_split_index(text: str, target: int, min_idx: int, max_idx: int) -> int:
    """Find a clean Thai/English split point near `target` without breaking tone marks or words."""
    n = len(text)
    lo = max(1, min(min_idx, n - 1))
    hi = max(lo, min(max_idx, n - 1))

    # 1. Prefer whitespace closest to target
    best_space = -1
    best_dist = 10**9
    for idx in range(lo, hi + 1):
        if text[idx] == " ":
            dist = abs(idx - target)
            if dist < best_dist:
                best_dist = dist
                best_space = idx
    if best_space != -1:
        return best_space

    # 2. Prefer splitting right before common Thai clause/pronoun markers
    best_marker = -1
    best_dist = 10**9
    for marker in _THAI_BREAK_MARKERS:
        start = lo
        while start <= hi:
            pos = text.find(marker, start, hi + len(marker))
            if pos == -1 or pos > hi:
                break
            if pos >= lo and text[pos] not in _THAI_COMBINING:
                dist = abs(pos - target)
                if dist < best_dist:
                    best_dist = dist
                    best_marker = pos
            start = pos + 1
    if best_marker != -1:
        return best_marker

    # 3. Fallback: split near target, never leaving a leading vowel dangling or splitting before a combining mark
    cut = max(lo, min(target, hi))
    while cut > 1 and text[cut - 1] in _THAI_LEADING_VOWELS:
        cut -= 1
    while cut < n - 1 and text[cut] in _THAI_COMBINING:
        cut += 1
    return cut


_CUSTOM_THAI_WORDS = (
    "นรินทร์กรุ๊ป",
    "อคิราห์",
    "เพนต์เฮาส์",
    "นลิน",
    "มิริน",
    "คิริน",
    "ธนพล",
    "พลอยใส",
    "คุณหญิงดารา",
    "ภีม",
    "ไสหัว",
    "เดรัจฉาน",
    "พันทวี",
    "หมื่นล้าน",
    "พันล้าน",
    "เซ็นซะ",
    "หุบปาก",
    "แขกผู้ใหญ่",
    "โอนสิทธิ์",
    "งานหมั้น",
    "หน้าตา",
    "ซีดเซียว",
    "ผู้หญิง",
    "โดยชอบธรรม",
    "ความรัก",
    "ความลับ",
    "เพื่อนรัก",
    "น่าเบื่อ",
    "น่าประทับใจ",
    "ตระกูลฉัน",
    "ทางผ่าน",
    "ฝันร้าย",
    "วิญญาณ",
    "คำสาบาน",
    "ห้องบอลรูม",
    "พิธีเซ็นสัญญา",
    "ฤกษ์มงคล",
    "เอกสาร",
    "สารเลว",
    "สำนึก",
    "หรือเปล่า",
    "เป็นอะไร",
    "ไร้เดียงสา",
    "วินาทีสุดท้าย",
    "เพ้อเจ้อ",
    "ลงไป",
    "สร้างมา",
    "สัญญาหมั้น",
    "เซ็นสัญญา",
    "เต็มฮอลล์",
    "ที่น่าประทับใจ",
)
_THAI_DICT_TRIE = None
_GOOD_SPLIT_BEFORE = frozenset({
    "แต่", "เพราะ", "หรือ", "และ", "ถ้า", "แล้ว", "ส่วน", "เมื่อ", "เพื่อ", "ว่า", "ก็",
    "ฉัน", "คุณ", "ผม", "เธอ", "เขา", "เรา", "มัน", "ไม่", "โดย", "ช่าง", "คิด",
    "รีบ", "จะ", "ต้อง", "ให้", "กับ", "ใน", "ที่", "จาก", "ถึง",
})
_DANGLING_TAIL_TOKENS = frozenset({
    "ของ", "ใน", "ที่", "เป็น", "อย่าง", "คน", "การ", "ความ", "งาน", "แขก", "โอน",
    "ผู้", "จะ", "ได้", "มา", "ไป", "ให้", "กับ", "และ", "หรือ", "แต่", "ว่า", "ก็",
    "ช่าง", "เธอ", "ฉัน", "คุณ", "ผม", "เรา", "มัน", "ยัง", "ไม่", "อัน", "จน",
    "ลง", "สร้าง", "เซ็น", "สัญญา",
})


def thai_word_tokenize(text: str) -> list[str]:
    """Tokenize Thai text cleanly using pythainlp newmm + custom drama dictionary."""
    global _THAI_DICT_TRIE
    from pythainlp.tokenize import word_tokenize as _th_tok

    if _THAI_DICT_TRIE is None:
        try:
            from pythainlp.corpus.common import thai_words
            from pythainlp.util import dict_trie

            _THAI_DICT_TRIE = dict_trie(set(thai_words()) | set(_CUSTOM_THAI_WORDS))
        except Exception:
            _THAI_DICT_TRIE = False
    if _THAI_DICT_TRIE:
        return _th_tok(text, engine="newmm", custom_dict=_THAI_DICT_TRIE)
    return _th_tok(text, engine="newmm")


def best_thai_phrase_split(
    text: str,
    target_pos: int,
    *,
    min_head_vis: int = 5,
    min_tail_vis: int = 4,
    max_head_vis: int | None = None,
) -> int | None:
    """Pick the most natural Thai phrase boundary near target_pos (preferring spaces/clauses, avoiding dangling prepositions)."""
    comb = frozenset("\u0e31\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e")

    def _vlen(s: str) -> int:
        return sum(1 for ch in s if ch not in comb)

    toks = thai_word_tokenize(text)
    if len(toks) < 2:
        return None
    pos = 0
    best_p: int | None = None
    best_score = 10**9
    for idx in range(len(toks) - 1):
        tk = toks[idx]
        nxt = toks[idx + 1]
        pos += len(tk)
        head_v = _vlen(text[:pos])
        tail_v = _vlen(text[pos:])
        if head_v < min_head_vis or tail_v < min_tail_vis:
            continue
        if max_head_vis is not None and head_v > max_head_vis:
            continue
        score = float(abs(pos - target_pos))
        # Strong bonus for natural space or punctuation boundary
        if tk.isspace() or tk.endswith((" ", ",", "…", ".", "!", "?")) or nxt.isspace():
            score -= 16.0
        # Bonus for splitting right before a clause/pronoun starter
        if nxt.strip() in _GOOD_SPLIT_BEFORE:
            score -= 8.0
        # Strong penalty for leaving a dangling preposition/modifier at the end of a line/cue
        if tk.strip() in _DANGLING_TAIL_TOKENS:
            score += 14.0
        if score < best_score:
            best_score = score
            best_p = pos
    return best_p


def segment_dialogue_into_cues(
    text: str,
    *,
    max_chars_per_line: int = 21,
    max_lines: int = 2,
) -> list[str]:
    """Segment a scene's cleaned Thai/EN dialogue into crisp, bold 1-2 line spoken-phrase cues using visible Thai chars & word boundaries."""
    cleaned = re.sub(r"\s{2,}", " ", (text or "").replace("\r", "\n")).strip()
    if not cleaned:
        return []

    comb = frozenset("\u0e31\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e")

    def _vlen(s: str) -> int:
        return sum(1 for ch in s if ch not in comb)

    max_cue_vis = max(16, int(max_chars_per_line) * max(1, int(max_lines)))
    soft_cue_vis = max(14, int(max_cue_vis * 0.85))

    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(cleaned) if c and c.strip()]
    if not raw_clauses:
        raw_clauses = [cleaned]

    # Step 1: Split overly long clauses cleanly on Thai word boundaries (pythainlp) or _safe_split_index
    pieces: list[str] = []
    for clause in raw_clauses:
        rem = clause.strip()
        while _vlen(rem) > max_cue_vis:
            chunks_needed = (_vlen(rem) + max_cue_vis - 1) // max_cue_vis
            target_vis = _vlen(rem) // chunks_needed
            cur_v = 0
            target = len(rem) // 2
            for idx_c, ch in enumerate(rem):
                if ch not in comb:
                    cur_v += 1
                if cur_v >= target_vis:
                    target = idx_c + 1
                    break
            cut = None
            try:
                cut = best_thai_phrase_split(
                    rem,
                    target,
                    min_head_vis=6,
                    min_tail_vis=4,
                    max_head_vis=max_cue_vis,
                )
            except Exception:
                pass
            if cut is None:
                lo = max(6, int(target * 0.65))
                hi = min(len(rem) - 4, int(target * 1.35))
                if hi <= lo:
                    hi = max(lo, len(rem) - 1)
                cut = _safe_split_index(rem, target, lo, hi)
            head = rem[:cut].strip()
            tail = rem[cut:].strip()
            if not head or not tail:
                break
            pieces.append(head)
            rem = tail
        if rem:
            pieces.append(rem)

    # Step 2: Merge very short adjacent clauses when they fit comfortably inside one 1-2 line cue
    merged: list[str] = []
    for piece in pieces:
        if not merged:
            merged.append(piece)
            continue
        prev = merged[-1]
        ends_strong = prev[-1] in ".!?…。！？"
        combined = f"{prev} {piece}".strip()
        if (not ends_strong and _vlen(combined) <= soft_cue_vis) or (
            _vlen(prev) <= 8 and _vlen(combined) <= max_cue_vis
        ):
            merged[-1] = combined
        else:
            merged.append(piece)

    return [m for m in merged if m.strip(" .-–—…()[]")]


def hex_to_ass(hex_color: str, alpha: str = "00") -> str:
    h = (hex_color or "#FFFFFF").strip().lstrip("#")
    if len(h) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        h = "FFFFFF"
    rr, gg, bb = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha}{bb}{gg}{rr}".upper()


def parse_prompt_font(prompt_text: str, base: dict | None = None) -> dict:
    """แปลง Prompt ภาษาไทย/อังกฤษ ให้เป็นค่าสี ขนาด ความหนา และกรอบซับไตเติลจริง."""
    cfg = {**DEFAULT_STYLE, **(base or {})}
    cfg["font_family"] = cfg.get("font_family") or DEFAULT_FONT_FAMILY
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
        cfg["outline"] = 4.5
    if any(k in p for k in ("บาง", "มินิมอล", "minimal", "thin", "soft")):
        cfg["bold"] = False
        cfg["outline"] = 2.0
    if any(k in p for k in ("ใหญ่", "large", "big", "huge")):
        cfg["font_size"] = max(58, int(cfg.get("font_size") or 52))
    elif any(k in p for k in ("เล็ก", "small", "compact")):
        cfg["font_size"] = min(44, int(cfg.get("font_size") or 52))
    return cfg


def episode_subtitle_dir(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id)


def auto_subtitle_paths(series_id: int, episode_id: int) -> tuple[Path, Path, Path]:
    """Return (srt_path, ass_path, meta_json_path) inside the episode storage folder."""
    ep_dir = episode_subtitle_dir(series_id, episode_id)
    return (
        ep_dir / "episode_auto.srt",
        ep_dir / "episode_auto.ass",
        ep_dir / ".subtitle_auto.json",
    )


def load_auto_subtitle_meta(series_id: int, episode_id: int) -> dict:
    srt_p, ass_p, meta_p = auto_subtitle_paths(series_id, episode_id)
    meta: dict = {
        "cue_count": 0,
        "font_family": DEFAULT_FONT_FAMILY,
        "srt_exists": srt_p.is_file() and srt_p.stat().st_size > 0,
        "ass_exists": ass_p.is_file() and ass_p.stat().st_size > 0,
        "updated_at": "",
        "audio_synced_scenes": 0,
    }
    if meta_p.is_file():
        try:
            raw = json.loads(meta_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                meta.update(raw)
        except Exception:
            pass
    meta["srt_exists"] = srt_p.is_file() and srt_p.stat().st_size > 0
    meta["ass_exists"] = ass_p.is_file() and ass_p.stat().st_size > 0
    meta["font_family"] = meta.get("font_family") or DEFAULT_FONT_FAMILY
    return meta


def save_auto_subtitle_meta(
    series_id: int,
    episode_id: int,
    *,
    cue_count: int,
    font_family: str = DEFAULT_FONT_FAMILY,
    audio_synced_scenes: int = 0,
    total_duration_sec: float = 0.0,
) -> dict:
    srt_p, ass_p, meta_p = auto_subtitle_paths(series_id, episode_id)
    meta = {
        "cue_count": int(cue_count),
        "font_family": font_family or DEFAULT_FONT_FAMILY,
        "audio_synced_scenes": int(audio_synced_scenes),
        "total_duration_sec": round(float(total_duration_sec), 2),
        "srt_exists": srt_p.is_file() and srt_p.stat().st_size > 0,
        "ass_exists": ass_p.is_file() and ass_p.stat().st_size > 0,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    meta_p.parent.mkdir(parents=True, exist_ok=True)
    meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def _style_path(series_id: int, episode_id: int) -> Path:
    return episode_subtitle_dir(series_id, episode_id) / ".subtitle.json"


def load_episode_subtitle_style(series_id: int, episode_id: int) -> dict:
    p = _style_path(series_id, episode_id)
    cfg = dict(DEFAULT_STYLE)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    cfg["font_family"] = cfg.get("font_family") or DEFAULT_FONT_FAMILY
    auto_meta = load_auto_subtitle_meta(series_id, episode_id)
    cfg["auto_cue_count"] = int(auto_meta.get("cue_count") or 0)
    cfg["auto_srt_exists"] = bool(auto_meta.get("srt_exists"))
    cfg["auto_ass_exists"] = bool(auto_meta.get("ass_exists"))
    cfg["auto_updated_at"] = str(auto_meta.get("updated_at") or "")
    return cfg


def save_episode_subtitle_style(
    series_id: int,
    episode_id: int,
    *,
    language: str = "th",
    preset: str = "lakorn_clean",
    prompt_font: str = "",
    font_size: int = 50,
    enabled: bool = True,
    hide_speaker: bool = True,
) -> dict:
    base = SUBTITLE_PRESETS.get(preset, SUBTITLE_PRESETS["lakorn_clean"])
    cfg = {
        **DEFAULT_STYLE,
        **base,
        "font_family": DEFAULT_FONT_FAMILY,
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
