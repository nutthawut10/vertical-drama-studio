from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import httpx

_ELEVEN_FEMALE = "21m00Tcm4TlvDq8ikWAM"
_ELEVEN_MALE = "pNInz6obpgDQGcFmaJgB"

_EMOTION_PROSODY = {
    "neutral": ("+0%", "+0Hz"),
    "cute": ("+4%", "+4Hz"),
    "playful": ("+6%", "+4Hz"),
    "sarcastic": ("-2%", "-1Hz"),
    "romantic": ("-8%", "-2Hz"),
    "sad": ("-14%", "-5Hz"),
    "tense": ("+4%", "+2Hz"),
    "angry": ("+10%", "+4Hz"),
    "whisper": ("-12%", "-6Hz"),
    "excited": ("+10%", "+6Hz"),
}


def _normalize_thai_speech(text: str) -> str:
    """ทำความสะอาดสัญลักษณ์/มาร์กดาวน์เพื่อให้ TTS อ่านภาษาไทยเป็นธรรมชาติไม่สะดุด."""
    t = (text or "").strip()
    t = re.sub(r"[*_`~«»\"“”]", "", t)
    t = re.sub(r"฿\s*([0-9,]+(?:\.[0-9]+)?)", r"\1 บาท", t)
    t = t.replace("%", " เปอร์เซ็นต์").replace("฿", " บาท")
    t = re.sub(r"\s*[-–—]\s*", " ... ", t)
    t = re.sub(r"\.{4,}", "...", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


_CUE_EMOTION_MAP = (
    (re.compile(r"ขี้เล่น|แซว|หยอก|กวน|หัวเราะ|ขำ|ตลก|playful|teas|chuckle|jok", re.I), "playful"),
    (re.compile(r"ประชด|เหน็บ|เสียดสี|ยิ้มมุมปาก|sarcas|smirk|witty", re.I), "sarcastic"),
    (re.compile(r"น่ารัก|สดใส|อ้อน|ยิ้ม|cute|sweet|cheerful", re.I), "cute"),
    (re.compile(r"โกรธ|เดือด|ตวาด|ฟาด|แค้น|angry|furious", re.I), "angry"),
    (re.compile(r"เร่ง|ด่วน|หนี|อันตราย|ตึงเครียด|ช็อก|ตกใจ|หอบ|tense|urgent|panic|action", re.I), "tense"),
    (re.compile(r"กระซิบ|เบา|ซุ่ม|เงียบ|เย็นชา|เยือกเย็น|whisper|cold", re.I), "whisper"),
    (re.compile(r"ตื่นเต้น|สะใจ|เฮ|ชนะ|ตื่นตา|excited|triumph", re.I), "excited"),
    (re.compile(r"เศร้า|ร้องไห้|เจ็บปวด|สะอื้น|เสียใจ|sad|cry", re.I), "sad"),
    (re.compile(r"อบอุ่น|โรแมนติก|อ่อนโยน|รัก|romantic|warm", re.I), "romantic"),
)


def _extract_raw_cue(text: str) -> str:
    """ดึงคำกำกับอารมณ์ดิบในวงเล็บเหลี่ยม เช่น 'น่ารักขี้เล่น', 'สุภาพลื่นไหล' เพื่อส่งตรงให้ Gemini TTS แสดงอารมณ์."""
    cues = [m.group(1).strip() for m in re.finditer(r"\[([^\]]{1,40})\]", text or "") if m.group(1).strip()]
    return ", ".join(cues[:2])


def _extract_cue_emotion(text: str) -> str:
    """อ่านแท็กอารมณ์ในวงเล็บเหลี่ยม เช่น [เร่งรีบ] [โกรธจัด] [กระซิบ] เพื่อบังคับอารมณ์เสียงพากย์."""
    for m in re.finditer(r"\[([^\]]{1,40})\]", text or ""):
        cue = m.group(1).strip()
        for rx, emo in _CUE_EMOTION_MAP:
            if rx.search(cue):
                return emo
    return ""


def _spoken_text(text: str) -> str:
    spoken = (text or "").strip()
    if ":" in spoken:
        spoken = spoken.split(":", 1)[1].strip()
    spoken = re.sub(r"\[[^\]]{1,40}\]\s*", "", spoken)
    return _normalize_thai_speech(spoken)


def _clamp_rate(val: str) -> str:
    m = re.match(r"^([+-]?\d{1,2})%$", str(val or "").strip())
    if not m:
        return "+0%"
    n = max(-25, min(25, int(m.group(1))))
    return f"{n:+d}%"


def _clamp_pitch(val: str) -> str:
    m = re.match(r"^([+-]?\d{1,2})Hz$", str(val or "").strip(), re.I)
    if not m:
        return "+0Hz"
    n = max(-12, min(12, int(m.group(1))))
    return f"{n:+d}Hz"


VOICE_PERSONAS: dict[str, dict[str, object]] = {
    "th-female-lead": {
        "base_voice": "th-TH-PremwadeeNeural",
        "rate_delta": 0,
        "pitch_delta": 0,
        "timbre_ratio": 1.00,
        "eq_filter": "equalizer=f=260:t=q:w=1.2:g=1.4,equalizer=f=3400:t=q:w=1.4:g=2.0",
        "label": "นางเอกอบอุ่น-คมชัด",
    },
    "th-female-rival": {
        "base_voice": "th-TH-PremwadeeNeural",
        "rate_delta": 4,
        "pitch_delta": -3,
        "timbre_ratio": 0.95,
        "eq_filter": "equalizer=f=220:t=q:w=1.2:g=-1.2,equalizer=f=4200:t=q:w=1.3:g=3.0",
        "label": "ตัวร้ายเฉียบคม-เยือกเย็น",
    },
    "th-female-soft": {
        "base_voice": "th-TH-PremwadeeNeural",
        "rate_delta": -5,
        "pitch_delta": 3,
        "timbre_ratio": 1.05,
        "eq_filter": "equalizer=f=420:t=q:w=1.3:g=1.8,equalizer=f=5500:t=q:w=1.5:g=1.5",
        "label": "อ่อนหวาน-นุ่มนวล",
    },
    "th-male-lead": {
        "base_voice": "th-TH-NiwatNeural",
        "rate_delta": -2,
        "pitch_delta": 1,
        "timbre_ratio": 1.01,
        "eq_filter": "equalizer=f=190:t=q:w=1.2:g=1.8,equalizer=f=2800:t=q:w=1.4:g=1.8",
        "label": "พระเอกสุขุม-อบอุ่น",
    },
    "th-male-patriarch": {
        "base_voice": "th-TH-NiwatNeural",
        "rate_delta": -8,
        "pitch_delta": -5,
        "timbre_ratio": 0.93,
        "eq_filter": "equalizer=f=135:t=q:w=1.1:g=3.2,equalizer=f=2400:t=q:w=1.5:g=1.2",
        "label": "ผู้อาวุโสทุ้ม-ทรงอำนาจ",
    },
    "th-male-rival": {
        "base_voice": "th-TH-NiwatNeural",
        "rate_delta": 5,
        "pitch_delta": 3,
        "timbre_ratio": 1.05,
        "eq_filter": "equalizer=f=260:t=q:w=1.2:g=-1.8,equalizer=f=3600:t=q:w=1.3:g=2.8",
        "label": "ตัวร้ายเจ้าเล่ห์-คม",
    },
}

VOICE_OPTIONS = [
    ("th-female-lead", "ไทย หญิง · นางเอกอบอุ่น-คมชัด (Persona)", "th"),
    ("th-female-rival", "ไทย หญิง · ตัวร้ายเฉียบคม-เยือกเย็น (Persona)", "th"),
    ("th-female-soft", "ไทย หญิง · อ่อนหวาน-นุ่มนวล (Persona)", "th"),
    ("th-male-lead", "ไทย ชาย · พระเอกสุขุม-อบอุ่น (Persona)", "th"),
    ("th-male-patriarch", "ไทย ชาย · ผู้อาวุโสทุ้ม-ทรงอำนาจ (Persona)", "th"),
    ("th-male-rival", "ไทย ชาย · ตัวร้ายเจ้าเล่ห์-คม (Persona)", "th"),
    ("th-TH-PremwadeeNeural", "ไทย หญิง · Premwadee (ค่าเริ่มต้น)", "th"),
    ("th-TH-NiwatNeural", "ไทย ชาย · Niwat", "th"),
    ("en-US-JennyNeural", "English Female · Jenny", "en"),
    ("en-US-AriaNeural", "English Female · Aria (Expressive)", "en"),
    ("en-US-GuyNeural", "English Male · Guy", "en"),
    ("en-US-AndrewNeural", "English Male · Andrew (Warm)", "en"),
    ("google-kore", "ไทย หญิง · Google Gemini Kore (AI Gateway · แนะนำ)", "th"),
    ("google-leda", "ไทย หญิง · Google Gemini Leda (อ่อนโยน · AI Gateway)", "th"),
    ("google-aoede", "ไทย หญิง · Google Gemini Aoede (สดใส-มีพลัง · AI Gateway)", "th"),
    ("google-zephyr", "ไทย หญิง · Google Gemini Zephyr (นุ่มละมุน · AI Gateway)", "th"),
    ("google-puck", "ไทย ชาย · Google Gemini Puck (สดใส · AI Gateway)", "th"),
    ("google-charon", "ไทย ชาย · Google Gemini Charon (ทุ้มนุ่ม · AI Gateway)", "th"),
    ("google-fenrir", "ไทย ชาย · Google Gemini Fenrir (เข้มแข็ง-ดุดัน · AI Gateway)", "th"),
    ("google-orus", "ไทย ชาย · Google Gemini Orus (สุขุม-น่าเกรงขาม · AI Gateway)", "th"),
    ("gateway-clone", "ไทย · Colab F5-TTS-Thai (โคลนเสียงตัวละคร 24kHz)", "th"),
    ("gateway-th", "ไทย · Colab GPU (MMS-TTS ผ่าน AI Gateway)", "th"),
    ("gateway-en", "English · Colab GPU (MMS-TTS via AI Gateway)", "en"),
]

_MALE_HINTS = re.compile(
    r"\b(male|man|men|boy|gentleman|husband|father|dad|brother|uncle|grandfather|patriarch|mr\.?|sir|king|prince|handsome)\b"
    r"|(ผู้ชาย|ชายหนุ่ม|ชายวัย|คุณพ่อ|พ่อ|พี่ชาย|น้องชาย|สามี|ลุง|ปู่|ตา|พระเอก|เจ้าสัว|นายใหญ่)",
    re.I,
)
_FEMALE_HINTS = re.compile(
    r"\b(female|woman|women|girl|lady|wife|mother|mom|sister|aunt|grandmother|matriarch|ms\.?|mrs\.?|miss|queen|princess|beautiful|gown|dress|blouse)\b"
    r"|(ผู้หญิง|หญิงสาว|หญิงวัย|คุณแม่|แม่|พี่สาว|น้องสาว|ภรรยา|ป้า|ย่า|ยาย|นางเอก|คุณหญิง)",
    re.I,
)
_OLDER_HINTS = re.compile(
    r"\b(5\d|6\d|7\d|8\d|older|elder|elderly|senior|patriarch|father|dad|uncle|grandfather|chairman|tycoon|mature|grey hair|gray hair|silver hair)\b"
    r"|(อาวุโส|สูงวัย|วัยกลางคน|คุณพ่อ|พ่อ|เจ้าสัว|ประธาน|ผู้ใหญ่|ผมหงอก|ผมสีดอกเลา)",
    re.I,
)


def _infer_gender(character) -> str:
    text = " ".join(
        str(getattr(character, attr, "") or "")
        for attr in ("appearance_prompt", "name", "role_type")
    )
    female_hits = len(_FEMALE_HINTS.findall(text))
    male_hits = len(_MALE_HINTS.findall(text))
    if male_hits > female_hits:
        return "male"
    if female_hits > male_hits:
        return "female"
    voice = str(getattr(character, "voice_id", "") or "").lower()
    if any(tok in voice for tok in ("niwat", "male", "guy", "andrew", "puck", "charon", "fenrir", "orus")):
        return "male"
    return "female"


def _has_uploaded_voice_sample(character) -> bool:
    if getattr(character, "has_voice_sample", False):
        return True
    series_id = getattr(character, "series_id", None)
    char_id = getattr(character, "id", None)
    if series_id and char_id:
        try:
            return voice_sample_path_for(int(series_id), int(char_id)).is_file()
        except Exception:
            return False
    return False


def assign_distinct_voices(characters) -> int:
    """Assign a unique, non-overlapping human voice persona to every character in a series.

    Preserves `gateway-clone` if the character already has an uploaded voice sample.
    Returns the number of characters whose `voice_id` was updated.
    """
    female_pool = ["google-kore", "google-aoede", "google-leda", "google-zephyr"]
    male_pool = ["google-charon", "google-orus", "google-fenrir", "google-puck"]
    used: set[str] = set()
    updated = 0

    for ch in characters:
        cur_voice = str(getattr(ch, "voice_id", "") or "").strip()
        if cur_voice == "gateway-clone" and _has_uploaded_voice_sample(ch):
            used.add(cur_voice)
            continue

        gender = _infer_gender(ch)
        role = str(getattr(ch, "role_type", "") or "").lower()
        text = " ".join(
            str(getattr(ch, attr, "") or "")
            for attr in ("appearance_prompt", "name", "role_type")
        )
        is_older = bool(_OLDER_HINTS.search(text))

        if gender == "male":
            if is_older:
                order = ["google-orus", "google-charon", "google-fenrir", "google-puck"]
            elif "antag" in role or "rival" in role or "villain" in role:
                order = ["google-fenrir", "google-orus", "google-charon", "google-puck"]
            elif "protag" in role or "lead" in role:
                order = ["google-charon", "google-puck", "google-orus", "google-fenrir"]
            else:
                order = list(male_pool)
            fallback_pool = male_pool
        else:
            if "antag" in role or "rival" in role or "villain" in role:
                order = ["google-aoede", "google-kore", "google-zephyr", "google-leda"]
            elif "protag" in role or "lead" in role:
                order = ["google-kore", "google-leda", "google-zephyr", "google-aoede"]
            else:
                order = ["google-leda", "google-zephyr", "google-kore", "google-aoede"]
            fallback_pool = female_pool

        chosen = next((v for v in order if v not in used), None)
        if chosen is None:
            # All personas in this gender pool used; pick least-recently used deterministically
            chosen = fallback_pool[len(used) % len(fallback_pool)]
        used.add(chosen)
        if cur_voice != chosen:
            ch.voice_id = chosen
            updated += 1
    return updated


def voice_display_label(spoken: str, voice_id: str = "") -> str:
    """Friendly Thai voice label for scene.render_note."""
    if spoken.startswith("edge-tts-persona:"):
        parts = spoken.split(":")
        pid = parts[1] if len(parts) > 1 else voice_id
        emo = parts[2] if len(parts) > 2 else ""
        persona = VOICE_PERSONAS.get(pid)
        plabel = str(persona["label"]) if persona else pid
        return f"พากย์เสียง AI · {plabel} ({emo})" if emo else f"พากย์เสียง · {plabel}"
    if spoken.startswith("edge-tts:"):
        return f"พากย์เสียง AI ({spoken.split(':', 1)[1]})"
    return {
        "elevenlabs": "พากย์ ElevenLabs (Multilingual v2)",
        "elevenlabs-v2": "พากย์ ElevenLabs (Multilingual v2)",
        "elevenlabs-flash": "พากย์ ElevenLabs (Flash v2.5)",
        "gateway-qwen3": "พากย์ Qwen3-TTS (Vast.ai)",
        "google-gemini": "พากย์ Google Gemini 2.5 Pro TTS",
        "gateway-f5": "พากย์ Colab F5-TTS-Thai โคลนเสียง",
        "gateway-mms": "พากย์ Colab GPU",
        "edge-tts": "พากย์เสียงในเครื่อง",
        "silent": "ไม่มีเสียงพากย์",
    }.get(spoken, "")


def _lang_for_voice(voice: str) -> str:
    v = str(voice or "").lower()
    return "en" if v.startswith("en-") or v == "gateway-en" else "th"


_GEMINI_EMOTION_STYLE = {
    "neutral": "in a natural, conversational tone",
    "cute": "brightly and sweetly, with warm playful charm",
    "playful": "playfully and teasingly, with a light amused edge",
    "sarcastic": "dryly and sarcastically, with a sharp smug undertone",
    "romantic": "softly and tenderly, with warmth",
    "sad": "sadly, with a trembling, heavy voice",
    "tense": "tensely, quick and controlled, with suppressed fear",
    "angry": "coldly furious, low and sharp",
    "whisper": "in a hushed whisper",
    "excited": "excitedly, bright and energetic",
}

_VOICE_VOCAL_ANCHORS: dict[str, str] = {
    "google-leda": "adult Thai woman in her late 20s, warm clear medium-high voice, expressive natural Bangkok Thai accent",
    "google-kore": "adult Thai woman in her late 20s, crisp poised mezzo-soprano voice, articulate Bangkok Thai accent",
    "google-aoede": "adult Thai woman in her mid-20s, bright vibrant confident voice, natural Bangkok Thai accent",
    "google-zephyr": "mature Thai woman in her 40s, soft warm gentle alto voice, graceful Bangkok Thai accent",
    "google-charon": "adult Thai man in his early 30s, deep warm charismatic baritone voice, calm natural Bangkok Thai accent",
    "google-fenrir": "adult Thai man in his early 30s, rich commanding low-mid male voice, sharp controlled Bangkok Thai accent",
    "google-orus": "mature Thai man in his 40s-50s, resonant authoritative deep bass-baritone voice, measured Bangkok Thai accent",
    "google-puck": "young adult Thai man in his mid-20s, clear warm energetic tenor voice, natural Bangkok Thai accent",
    "th-female-lead": "adult Thai woman in her late 20s, warm clear medium-high voice, natural Bangkok Thai accent",
    "th-female-rival": "adult Thai woman in her late 20s, crisp sharp cool mezzo voice, articulate Bangkok Thai accent",
    "th-female-soft": "adult Thai woman in her mid-20s, gentle soft sweet voice, natural Bangkok Thai accent",
    "th-male-lead": "adult Thai man in his early 30s, warm steady baritone voice, natural Bangkok Thai accent",
    "th-male-patriarch": "mature Thai man in his 50s, deep authoritative low baritone voice, measured Bangkok Thai accent",
    "th-male-rival": "adult Thai man in his early 30s, sharp sleek mid-low male voice, Bangkok Thai accent",
    "th-th-premwadeeneural": "adult Thai woman in her late 20s, clear warm natural Bangkok Thai voice",
    "th-th-niwatneural": "adult Thai man in his early 30s, clear steady baritone Bangkok Thai voice",
    "en-us-jennyneural": "adult woman in her late 20s, warm clear natural American English voice",
    "en-us-arianeural": "adult woman in her late 20s, expressive confident American English voice",
    "en-us-guyneural": "adult man in his early 30s, warm steady baritone American English voice",
    "en-us-andrewneural": "adult man in his mid-30s, calm resonant American English voice",
}

_GOOGLE_VOICE_MAP_BY_PERSONA: dict[str, str] = {
    "th-female-lead": "google-kore",
    "th-female-rival": "google-aoede",
    "th-female-soft": "google-leda",
    "th-male-lead": "google-charon",
    "th-male-patriarch": "google-orus",
    "th-male-rival": "google-fenrir",
    "th-th-premwadeeneural": "google-kore",
    "th-th-niwatneural": "google-charon",
    "en-us-jennyneural": "google-kore",
    "en-us-arianeural": "google-aoede",
    "en-us-guyneural": "google-charon",
    "en-us-andrewneural": "google-orus",
}

_EDGE_PERSONA_FROM_GOOGLE: dict[str, str] = {
    "google-kore": "th-female-lead",
    "google-aoede": "th-female-rival",
    "google-leda": "th-female-soft",
    "google-zephyr": "th-female-soft",
    "google-charon": "th-male-lead",
    "google-puck": "th-male-lead",
    "google-orus": "th-male-patriarch",
    "google-fenrir": "th-male-rival",
}


def is_male_voice_id(voice: str) -> bool:
    low = str(voice or "").strip().lower()
    return any(tok in low for tok in ("puck", "charon", "fenrir", "orus", "niwat", "-male-", "guy", "andrew"))


def resolve_character_voice_id(
    character,
    *,
    preferred_family: str = "google",
    lang: str = "th",
) -> str:
    """Deterministically resolve a locked, gender-consistent voice_id for a character across all episodes."""
    cur = str(getattr(character, "voice_id", "") or "").strip() if character is not None else ""
    gender = _infer_gender(character) if character is not None else ("male" if is_male_voice_id(cur) else "female")
    role = str(getattr(character, "role_type", "") or "").lower() if character is not None else ""
    text = " ".join(
        str(getattr(character, attr, "") or "")
        for attr in ("appearance_prompt", "name", "role_type")
    ) if character is not None else ""
    is_older = bool(_OLDER_HINTS.search(text))

    if cur:
        # Preserve explicit valid voice_id unless language requires English mapping
        if lang == "en" and cur.lower().startswith("th-"):
            return "en-US-GuyNeural" if (is_male_voice_id(cur) or gender == "male") else "en-US-JennyNeural"
        return cur

    if lang == "en":
        return "en-US-GuyNeural" if gender == "male" else "en-US-JennyNeural"

    if preferred_family == "edge":
        if gender == "male":
            if is_older:
                return "th-male-patriarch"
            if "antag" in role or "rival" in role or "villain" in role:
                return "th-male-rival"
            return "th-male-lead"
        if "antag" in role or "rival" in role or "villain" in role:
            return "th-female-rival"
        if "support" in role:
            return "th-female-soft"
        return "th-female-lead"

    # Default: Google Gemini voice family (matches assign_distinct_voices)
    if gender == "male":
        if is_older:
            return "google-orus"
        if "antag" in role or "rival" in role or "villain" in role:
            return "google-fenrir"
        if "protag" in role or "lead" in role:
            return "google-charon"
        return "google-puck"
    if "antag" in role or "rival" in role or "villain" in role:
        return "google-aoede"
    if "protag" in role or "lead" in role:
        return "google-kore"
    return "google-leda"


def _google_voice_for(voice: str, character_gender: str = "") -> str:
    v = str(voice or "").strip()
    low = v.lower()
    if low.startswith("google-"):
        return low
    if low in _GOOGLE_VOICE_MAP_BY_PERSONA:
        return _GOOGLE_VOICE_MAP_BY_PERSONA[low]
    if is_male_voice_id(low) or character_gender.lower() == "male":
        return "google-charon"
    return "google-kore"


def build_character_vocal_anchor(
    voice: str,
    *,
    character_name: str = "",
    character_gender: str = "",
    character_role: str = "",
    lang: str = "th",
) -> str:
    """Build a deterministic per-character vocal anchor injected BEFORE emotion cues so the speaker voice never drifts."""
    low = str(voice or "").strip().lower()
    base = _VOICE_VOCAL_ANCHORS.get(low, "")
    if not base:
        is_male = (character_gender.lower() == "male") or is_male_voice_id(low)
        if lang == "en":
            base = (
                "adult man in his early 30s, steady natural American English baritone voice"
                if is_male
                else "adult woman in her late 20s, clear warm natural American English voice"
            )
        else:
            base = (
                "adult Thai man in his early 30s, steady warm baritone voice, clear Bangkok Thai accent"
                if is_male
                else "adult Thai woman in her late 20s, clear warm medium-high voice, natural Bangkok Thai accent"
            )
    name_tag = f" ({character_name.strip()[:32]})" if (character_name or "").strip() else ""
    return (
        f"VOICE IDENTITY LOCK{name_tag}: {base}. "
        "Keep the exact same speaker voice, age, pitch register, timbre, and accent across every line; vary ONLY emotional delivery"
    )


def _build_locked_style_hint(voice_anchor: str, emotion: str, raw_cue: str = "") -> str:
    emo_style = _GEMINI_EMOTION_STYLE.get((emotion or "neutral").lower(), _GEMINI_EMOTION_STYLE["neutral"])
    cue = (raw_cue or "").strip()[:60]
    delivery = f"{emo_style} ({cue})" if cue else emo_style
    if voice_anchor:
        return f"{voice_anchor}. Emotional delivery: {delivery}"
    return f"Emotional delivery: {delivery}"


def _google_tts(
    api_key: str,
    text: str,
    voice: str,
    lang: str,
    emotion: str,
    destination: Path,
    *,
    voice_anchor: str = "",
    raw_cue: str = "",
) -> bool:
    """Gemini TTS (generativelanguage API) -> PCM 24kHz -> MP3. ล็อก vocal anchor ของตัวละครก่อนใส่อารมณ์เพื่อให้เสียงเหมือนกันทุกฉาก."""
    import base64

    ffmpeg = shutil.which("ffmpeg")
    if not api_key.strip() or not ffmpeg:
        return False
    name = (voice.split("-", 1)[1] if "-" in voice else "kore").capitalize()
    locked_style = _build_locked_style_hint(voice_anchor, emotion, raw_cue)
    language = "Thai" if lang == "th" else "English"
    prompt = (
        f"{locked_style}. "
        f"Speak the following {language} drama dialogue naturally like a real live-action actor with natural breath pauses, "
        f"never sounding robotic or changing speaker identity: {text}"
    )
    for model in ("gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"):
        for attempt in range(2):
            try:
                r = httpx.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": api_key.strip(), "Content-Type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "responseModalities": ["AUDIO"],
                            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": name}}},
                        },
                    },
                    timeout=90,
                )
                if r.status_code != 200:
                    if r.status_code >= 500 or r.status_code == 429:
                        time.sleep(1.2 * (attempt + 1))
                        continue
                    break
                parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                b64 = next(
                    ((p.get("inlineData") or {}).get("data") for p in parts if isinstance(p, dict) and (p.get("inlineData") or {}).get("data")),
                    None,
                )
                if not b64:
                    continue
                pcm = destination.with_suffix(".g.pcm")
                pcm.write_bytes(base64.b64decode(b64))
                try:
                    subprocess.run(
                        [ffmpeg, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(pcm),
                         "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(destination)],
                        check=True, capture_output=True, timeout=90,
                    )
                finally:
                    pcm.unlink(missing_ok=True)
                if destination.exists() and destination.stat().st_size > 0:
                    return True
            except Exception:
                if attempt == 0:
                    time.sleep(1.2)
                continue
    return False


def voice_sample_path_for(series_id: int, character_id: int) -> Path:
    from app.config import settings

    return settings.storage_path / f"series_{series_id}" / "characters" / f"{character_id}_voice.wav"


def voice_sample_ref_text(series_id: int, character_id: int) -> str:
    txt = voice_sample_path_for(series_id, character_id).with_suffix(".txt")
    if txt.is_file():
        try:
            return txt.read_text(encoding="utf-8").strip()[:400]
        except Exception:
            pass
    return ""


def _classify_gateway_tts_header(model_hdr: str, provider_hdr: str, fallback: str) -> str:
    """Map AI Gateway X-TTS-Model / X-TTS-Provider response headers to Drama Studio's provider label."""
    mh = (model_hdr or "").strip().lower()
    ph = (provider_hdr or "").strip().lower()
    combined = f"{ph} {mh}"
    if "eleven_flash" in combined or "flash_v2_5" in combined:
        return "elevenlabs-flash"
    if "eleven" in combined:
        return "elevenlabs-v2"
    if "qwen" in combined:
        return "gateway-qwen3"
    if "gemini" in combined or "google" in combined:
        return "google-gemini"
    if "f5" in combined or "clone" in combined:
        return "gateway-f5"
    if "mms" in combined or "colab" in combined:
        return "gateway-mms"
    return fallback


def _gateway_tts(
    text: str,
    lang: str,
    key: str,
    origin: str,
    destination: Path,
    speed: float = 1.0,
    emotion: str = "neutral",
    voice: str = "",
    provider: str = "",
    voice_sample_path: Path | None = None,
    voice_ref_text: str = "",
    style_hint: str = "",
    model: str = "",
    target_backend: str = "",
    meta_out: dict[str, str] | None = None,
) -> bool:
    """เรียก POST /v1/audio/speech บน AI Gateway (ElevenLabs v2/Flash, Qwen3-TTS, Google Gemini 2.5 TTS หรือ Colab F5-TTS-Thai) แล้วแปลงเป็น MP3."""
    import base64

    if not key.strip():
        return False
    payload: dict[str, object] = {"input": text, "language": lang, "speed": speed, "emotion": emotion}
    if style_hint:
        payload["style_hint"] = style_hint[:360]
    if voice:
        payload["voice"] = voice
    if provider:
        payload["provider"] = provider
    if model:
        payload["model"] = model
    if target_backend:
        payload["target_backend"] = target_backend
    if voice_sample_path is not None and voice_sample_path.is_file():
        try:
            payload["reference_audio_base64"] = base64.b64encode(voice_sample_path.read_bytes()).decode("ascii")
            if voice_ref_text.strip():
                payload["ref_text"] = voice_ref_text.strip()[:400]
        except Exception:
            pass
    r = None
    for attempt in range(2):
        try:
            r = httpx.post(
                f"{origin.rstrip('/')}/v1/audio/speech",
                headers={"Authorization": f"Bearer {key.strip()}"},
                json=payload,
                timeout=300,
            )
        except httpx.HTTPError:
            if attempt == 0:
                time.sleep(1.5)
                continue
            return False
        if r.status_code == 200 and r.content:
            break
        if r.status_code >= 500 or r.status_code == 429:
            if attempt == 0:
                time.sleep(1.5)
                continue
        return False
    if r is None or r.status_code != 200 or not r.content:
        return False
    if meta_out is not None:
        meta_out["model"] = str(r.headers.get("X-TTS-Model") or r.headers.get("x-tts-model") or "").strip()
        meta_out["provider"] = str(r.headers.get("X-TTS-Provider") or r.headers.get("x-tts-provider") or "").strip()
    ctype = (r.headers.get("content-type") or "").lower()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if "mpeg" in ctype or "mp3" in ctype:
            destination.write_bytes(r.content)
            return destination.exists() and destination.stat().st_size > 0
        return False
    wav = destination.with_suffix(".gw.wav")
    wav.write_bytes(r.content)
    try:
        subprocess.run([ffmpeg, "-y", "-i", str(wav), "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(destination)],
                       check=True, capture_output=True, timeout=90)
    except Exception:
        return False
    finally:
        wav.unlink(missing_ok=True)
    return destination.exists() and destination.stat().st_size > 0


def direct_voice_with_llm(
    text: str,
    ai_gateway_key: str,
    origin: str = "https://ai.nutthawut.dev",
    language: str = "th",
    *,
    character_gender: str = "",
    character_name: str = "",
) -> tuple[str, str, str, str]:
    """ใช้ LLM บน ai.nutthawut.dev กำหนดอารมณ์และจังหวะการพูด (คงคำพูดต้นฉบับและเพศตัวละครไว้ 100% เพื่อไม่ให้โทนภาษาเปลี่ยนไปมา)."""
    cue_emo = _extract_cue_emotion(text)
    raw = _spoken_text(text)
    if not raw or not re.search(r"[\w\u0E00-\u0E7F]", raw):
        return raw, cue_emo or "neutral", "+0%", "+0Hz"
    gw_key = (ai_gateway_key or "").strip()
    origin_clean = (origin or "https://ai.nutthawut.dev").strip() or "https://ai.nutthawut.dev"
    if not gw_key:
        emo = cue_emo or "neutral"
        r0, p0 = _EMOTION_PROSODY.get(emo, ("+0%", "+0Hz"))
        return raw, emo, r0, p0
    gender_hint = (
        f"Speaker: {character_name or 'character'} ({character_gender or 'unspecified'}). "
        if (character_name or character_gender)
        else ""
    )
    if language == "en":
        system_prompt = (
            f"You are a film voice director. {gender_hint}"
            "Keep the exact meaning and speaker register (do NOT change character personality or add random filler words). "
            "Translate only if input is Thai, otherwise keep original wording with subtle '...' breath pauses. "
            "Respond with JSON only: "
            '{"spoken": str, "emotion": "neutral|romantic|sad|tense|angry|whisper|excited", '
            '"rate": "-10%", "pitch": "-2Hz"}'
        )
    else:
        system_prompt = (
            f"คุณเป็นผู้กำกับเสียงพากย์ซีรีส์ไทยระดับมืออาชีพ {gender_hint}"
            "กฎเหล็ก: คงคำพูดภาษาไทยต้นฉบับและระดับภาษา/คำลงท้ายของตัวละครเดิมไว้ 100% "
            "(ห้ามเปลี่ยนคำว่า ค่ะ/ครับ/ฉัน/ผม/แก ห้ามเติมคำสร้อยใหม่ที่ไม่จำเป็น ห้ามเปลี่ยนบุคลิกตัวละคร) "
            "อนุญาตให้ใส่แค่จังหวะหยุดหายใจ '...' หรือ ',' เล็กน้อยและเลือกอารมณ์/rate/pitch ให้ตรงบริบท "
            "ไม่เกินช่วง -16%..+12% และ -6Hz..+6Hz "
            "ตอบเป็น JSON เท่านั้น: "
            '{"spoken": str, "emotion": "neutral|romantic|sad|tense|angry|whisper|excited", '
            '"rate": "-10%", "pitch": "-2Hz"}'
        )
    for model_name in ("gemini-2.5-flash", "gemini-3-flash-preview", "openai/gpt-oss-120b", "auto"):
        try:
            r = httpx.post(
                f"{origin_clean.rstrip('/')}/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {gw_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": raw[:600]},
                    ],
                    "temperature": 0.15,
                    "max_tokens": 500,
                },
                timeout=25,
            )
            if r.status_code != 200:
                continue
            body = r.json() if r.content else {}
            content = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            match = re.search(r"\{.*\}", content, re.S)
            if not match:
                continue
            data = json.loads(match.group(0))
            cand = _spoken_text(str(data.get("spoken") or raw)) or raw
            # For Thai, preserve original wording if LLM drifted >25% in length or flipped polite gender particles
            if language == "th":
                len_ratio = len(cand) / max(1, len(raw))
                flipped_gender = (
                    (character_gender == "female" and "ครับ" in cand and "ครับ" not in raw)
                    or (character_gender == "male" and ("ค่ะ" in cand or "คะ" in cand) and ("ค่ะ" not in raw and "คะ" not in raw))
                )
                spoken = raw if (flipped_gender or len_ratio < 0.78 or len_ratio > 1.22) else cand
            else:
                spoken = cand
            emotion = cue_emo or str(data.get("emotion") or "neutral").lower()
            if emotion not in _EMOTION_PROSODY:
                emotion = "neutral"
            def_rate, def_pitch = _EMOTION_PROSODY[emotion]
            rate = _clamp_rate(data.get("rate") or def_rate)
            pitch = _clamp_pitch(data.get("pitch") or def_pitch)
            return spoken, emotion, rate, pitch
        except Exception:
            continue
    emo = cue_emo or "neutral"
    r0, p0 = _EMOTION_PROSODY.get(emo, ("+0%", "+0Hz"))
    return raw, emo, r0, p0


_ELEVEN_VOICE_MAP: dict[str, str] = {
    # 4 Distinct Handsome Male Voices (ElevenLabs Multilingual v2 / Flash v2.5)
    "google-charon": "pNInz6obpgDQGcFmaJgB",   # Adam — deep charismatic male lead
    "google-fenrir": "VR6AewLTigWG4xSOukaG",   # Arnold — commanding intense villain
    "google-puck": "TxGEqnHWrfWFTfGW9XjX",     # Josh — warm energetic young ally
    "google-orus": "onwK4e9ZLuTAKqWW03F9",     # Daniel — mature executive baritone
    # 4 Distinct Beautiful Female Voices (ElevenLabs Multilingual v2 / Flash v2.5)
    "google-leda": "EXAVITQu4vr4xnSDxMaL",     # Bella — sweet expressive heroine
    "google-kore": "21m00Tcm4TlvDq8ikWAM",     # Rachel — crisp confident female
    "google-aoede": "AZnzlk1XvdvUeBnXmlld",    # Domi — sharp glamorous rival
    "google-zephyr": "MF3mGyEYCl7XYWbV9V6O",   # Elli — gentle soothing healer
}


def _eleven_voice(voice: str) -> str:
    v = (voice or "").strip()
    if re.fullmatch(r"[A-Za-z0-9]{18,32}", v):
        return v
    low = v.lower()
    if low in _ELEVEN_VOICE_MAP:
        return _ELEVEN_VOICE_MAP[low]
    if any(token in low for token in ("patriarch", "chairman", "elder", "orus")):
        return _ELEVEN_VOICE_MAP["google-orus"]
    if any(token in low for token in ("villain", "fenrir")) and any(t in low for t in ("male", "niwat", "fenrir")):
        return _ELEVEN_VOICE_MAP["google-fenrir"]
    if any(token in low for token in ("puck", "ally", "friend")) and any(t in low for t in ("male", "niwat", "puck")):
        return _ELEVEN_VOICE_MAP["google-puck"]
    if any(token in low for token in ("niwat", "guy", "andrew", "-male-", "charon")):
        return _ELEVEN_VOICE_MAP["google-charon"]
    if any(token in low for token in ("villain", "aoede")):
        return _ELEVEN_VOICE_MAP["google-aoede"]
    if any(token in low for token in ("zephyr", "healer", "soft")):
        return _ELEVEN_VOICE_MAP["google-zephyr"]
    if "kore" in low:
        return _ELEVEN_VOICE_MAP["google-kore"]
    return _ELEVEN_VOICE_MAP["google-leda"]


def _elevenlabs(
    api_key: str,
    text: str,
    voice: str,
    destination: Path,
    *,
    model_id: str = "eleven_multilingual_v2",
    emotion: str = "neutral",
) -> bool:
    mid = model_id if model_id in ("eleven_multilingual_v2", "eleven_flash_v2_5") else "eleven_multilingual_v2"
    emo = (emotion or "neutral").lower()
    # Keep stability >= 0.54 and similarity_boost=0.85 so speaker timbre stays locked across scenes
    # while allowing controlled emotional variation via style.
    style_val = 0.36 if emo in ("angry", "excited", "sad", "tense") else (0.20 if emo == "whisper" else 0.26)
    stability_val = 0.54 if emo in ("angry", "excited", "sad") else 0.62
    for attempt in range(2):
        try:
            response = httpx.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{_eleven_voice(voice)}",
                headers={"xi-api-key": api_key, "Content-Type": "application/json"},
                json={
                    "text": text,
                    "model_id": mid,
                    "voice_settings": {
                        "stability": stability_val,
                        "similarity_boost": 0.85,
                        "style": style_val,
                        "use_speaker_boost": True,
                    },
                },
                timeout=60,
            )
        except httpx.HTTPError:
            if attempt == 0:
                time.sleep(1.5)
                continue
            return False
        if response.status_code == 200 and response.content:
            destination.write_bytes(response.content)
            return destination.stat().st_size > 0
        if response.status_code >= 500 or response.status_code == 429:
            if attempt == 0:
                time.sleep(1.5)
                continue
        return False
    return False


async def _edge_save(text: str, voice: str, destination: Path, rate: str = "+0%", pitch: str = "+0Hz") -> None:
    import edge_tts

    communicate = edge_tts.Communicate(
        text,
        voice or "th-TH-PremwadeeNeural",
        rate=rate,
        pitch=pitch,
    )
    await communicate.save(str(destination))


def _measure_volume_db(ffmpeg: str, path: Path) -> tuple[float | None, float | None]:
    try:
        res = subprocess.run(
            [ffmpeg, "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        m_mean = re.search(r"mean_volume:\s*([-0-9.]+)", res.stderr or "")
        m_max = re.search(r"max_volume:\s*([-0-9.]+)", res.stderr or "")
        return (
            float(m_mean.group(1)) if m_mean else None,
            float(m_max.group(1)) if m_max else None,
        )
    except Exception:
        return None, None


def _normalize_neural_voice(destination: Path, *, emotion: str = "neutral") -> None:
    """Consistent broadcast vocal polish for all neural TTS voices:
    highpass=85Hz + gentle broadcast compressor + loudnorm (-16 LUFS / TP -1.5 / LRA 9) + 44100 Hz stereo,
    plus a short-clip safety gain guard so brief exclamations (<2.5s) never drop to -34 dB.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not destination.is_file() or destination.stat().st_size == 0:
        return
    tmp = destination.with_suffix(".norm.mp3")
    target_lufs = -18 if (emotion or "").lower() == "whisper" else -16
    af = (
        "highpass=f=85,"
        "acompressor=threshold=-18dB:ratio=2.4:attack=12:release=140:makeup=1.5,"
        f"loudnorm=I={target_lufs}:TP=-1.5:LRA=9"
    )
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(destination),
                "-af", af,
                "-ar", "44100", "-ac", "2",
                "-c:a", "libmp3lame", "-b:a", "192k", str(tmp),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if tmp.is_file() and tmp.stat().st_size > 0:
            shutil.move(str(tmp), str(destination))
    except Exception:
        tmp.unlink(missing_ok=True)
        return

    # Short-clip / quiet-gasp safety guard: FFmpeg single-pass loudnorm can under-normalize
    # clips < 3s (e.g. a 1.8s gasp ending up at -34 dB). Boost cleanly with a -1.5dB limiter.
    mean_db, max_db = _measure_volume_db(ffmpeg, destination)
    if mean_db is not None and max_db is not None and mean_db < -23.0 and max_db > -50.0 and max_db < -4.0:
        desired_boost = min(14.0, (-17.5 - mean_db), (-2.0 - max_db))
        if desired_boost >= 2.0:
            tmp2 = destination.with_suffix(".boost.mp3")
            try:
                subprocess.run(
                    [
                        ffmpeg, "-y", "-i", str(destination),
                        "-af", f"volume={desired_boost:.1f}dB,alimiter=limit=0.84:attack=5:release=50",
                        "-ar", "44100", "-ac", "2",
                        "-c:a", "libmp3lame", "-b:a", "192k", str(tmp2),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if tmp2.is_file() and tmp2.stat().st_size > 0:
                    shutil.move(str(tmp2), str(destination))
            except Exception:
                tmp2.unlink(missing_ok=True)


def _master_voice(
    destination: Path,
    persona: dict[str, object] | None = None,
    emotion: str = "neutral",
) -> None:
    """ปรับแต่งเสียงระดับห้องอัดภาพยนตร์: แยก timbre/EQ ตามตัวละคร, ลดเสียงซ่า (de-ess), ใส่ห้องเสียงหนังบางๆ, ปรับตามอารมณ์ และ Broadcast -16 LUFS."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not destination.is_file():
        return
    tmp = destination.with_suffix(".master.mp3")
    filters: list[str] = []
    if persona:
        ratio = float(persona.get("timbre_ratio", 1.0) or 1.0)
        ratio = max(0.93, min(1.06, ratio))
        if abs(ratio - 1.0) >= 0.005:
            shifted_rate = int(round(24000 * ratio))
            inv_tempo = 1.0 / ratio
            filters.append(
                f"aresample=24000,asetrate={shifted_rate},aresample=24000,atempo={inv_tempo:.5f}"
            )
        eq_filter = str(persona.get("eq_filter") or "").strip()
        if eq_filter:
            filters.append(eq_filter)

    emo = (emotion or "neutral").lower()
    target_lufs = -16
    if emo == "whisper":
        filters.append("equalizer=f=180:t=q:w=1.2:g=2.4,equalizer=f=5200:t=q:w=1.4:g=-2.5")
        target_lufs = -19
    elif emo in {"angry", "tense"}:
        filters.append("equalizer=f=2800:t=q:w=1.3:g=1.8")
    elif emo in {"sad", "romantic"}:
        filters.append("equalizer=f=220:t=q:w=1.2:g=1.6,equalizer=f=5600:t=q:w=1.5:g=-1.6")

    filters.extend([
        "adelay=110|110",
        "highpass=f=85",
        "equalizer=f=320:t=q:w=1.2:g=-1.4",
        "equalizer=f=3100:t=q:w=1.4:g=1.8",
        # Soft de-esser ลดเสียง ส/ซ/ช ที่แหลมแบบสังเคราะห์
        "equalizer=f=7200:t=q:w=2.0:g=-2.8",
        # Subtle cinema room early reflections ให้เสียงอยู่ในฉากจริง ไม่แห้งเหมือนหุ่นยนต์
        "aecho=0.92:0.88:18|34:0.08|0.04",
        "acompressor=threshold=-18dB:ratio=2.4:attack=12:release=140:makeup=1.5",
        f"loudnorm=I={target_lufs}:TP=-1.5:LRA=9",
    ])
    af = ",".join(filters)
    try:
        subprocess.run(
            [ffmpeg, "-y", "-i", str(destination), "-af", af, "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(tmp)],
            check=True,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if tmp.is_file() and tmp.stat().st_size > 0:
            shutil.move(str(tmp), str(destination))
    except Exception:
        tmp.unlink(missing_ok=True)


def _split_clauses(spoken: str) -> list[tuple[str, int]]:
    """แยกเป็นวลีธรรมชาติ พร้อมช่วงหยุดหายใจ (ms) รวมถึงประโยคไทยยาวที่ไม่มีเครื่องหมายวรรคตอน."""
    parts = re.split(r"(\.{3}|…|[?!？！]|[,，;；]|\s{2,}|\n)", spoken)
    raw_out: list[tuple[str, int]] = []
    cur = ""
    for p in parts:
        if p is None or p == "":
            continue
        if re.fullmatch(r"\.{3}|…", p):
            if cur.strip():
                raw_out.append((cur.strip(), 460))
            cur = ""
        elif re.fullmatch(r"[?!？！]", p):
            if cur.strip():
                raw_out.append((cur.strip() + p, 340))
            cur = ""
        elif re.fullmatch(r"[,，;；]|\n|\s{2,}", p):
            if cur.strip():
                raw_out.append((cur.strip(), 220))
            cur = ""
        else:
            cur += p
    if cur.strip():
        raw_out.append((cur.strip(), 0))

    # แบ่งประโยคไทยยาวๆ (> 45 ตัวอักษร) ตามช่องว่างธรรมชาติให้มีจังหวะหายใจสั้นๆ 140ms
    out: list[tuple[str, int]] = []
    for clause, pause in raw_out:
        if len(clause) > 45 and " " in clause:
            words = clause.split(" ")
            buf = ""
            for w in words:
                if buf and len(buf) + len(w) > 38:
                    out.append((buf.strip(), 140))
                    buf = w
                else:
                    buf = f"{buf} {w}".strip()
            if buf:
                out.append((buf.strip(), pause))
        else:
            out.append((clause, pause))
    return out or [(spoken, 0)]


def _num(val: str) -> int:
    m = re.match(r"^([+-]?\d+)", str(val))
    return int(m.group(1)) if m else 0


def _synth_expressive(spoken: str, voice: str, destination: Path, rate: str, pitch: str) -> bool:
    """สังเคราะห์ทีละวลีด้วย prosody ต่างกันเล็กน้อย + เว้นจังหวะ แล้วต่อเป็นไฟล์เดียว."""
    ffmpeg = shutil.which("ffmpeg")
    clauses = _split_clauses(spoken)
    if not ffmpeg or len(clauses) < 2:
        return False
    import random

    rng = random.Random(hash(spoken) & 0xFFFF)
    base_r, base_p = _num(rate), _num(pitch)
    tmpdir = destination.parent / f".{destination.stem}_clauses"
    tmpdir.mkdir(exist_ok=True)
    try:
        inputs: list[str] = []
        n = len(clauses)
        for idx, (clause, pause) in enumerate(clauses):
            r = base_r + rng.randint(-3, 3)
            p = base_p + rng.randint(-1, 1)
            if clause.endswith("?"):
                p += 3
            if idx == n - 1:  # ประโยคท้ายช้าลงและเสียงตกเล็กน้อย
                r -= 4
                p -= 2
            seg = tmpdir / f"c{idx}.mp3"
            asyncio.run(_edge_save(clause, voice, seg, rate=_clamp_rate(f"{r:+d}%"), pitch=_clamp_pitch(f"{p:+d}Hz")))
            if not seg.exists() or seg.stat().st_size == 0:
                return False
            inputs.append(str(seg))
            if pause and idx < n - 1:
                sil = tmpdir / f"s{idx}.mp3"
                # ใช้ room-tone เบาๆ แทน dead digital silence เพื่อให้จังหวะหายใจสมจริงไม่ตัดขาด
                dur_s = pause / 1000.0
                fade_d = min(0.05, dur_s * 0.35)
                subprocess.run(
                    [
                        ffmpeg, "-y", "-f", "lavfi",
                        "-i", f"anoisesrc=color=pink:sample_rate=24000:amplitude=0.0022:d={dur_s:.2f}",
                        "-af", f"lowpass=f=850,afade=t=in:st=0:d={fade_d:.3f},afade=t=out:st={max(0.0, dur_s-fade_d):.3f}:d={fade_d:.3f}",
                        "-ac", "1", "-c:a", "libmp3lame", str(sil),
                    ],
                    check=True, capture_output=True, timeout=45,
                )
                inputs.append(str(sil))
        lst = tmpdir / "list.txt"
        lst.write_text(
            "".join("file '" + Path(x).as_posix().replace("'", "'\\''") + "'\n" for x in inputs),
            encoding="utf-8",
        )
        subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-ar", "24000", "-ac", "1",
             "-c:a", "libmp3lame", "-b:a", "160k", str(destination)],
            check=True, capture_output=True, timeout=90,
        )
        return destination.exists() and destination.stat().st_size > 0
    except Exception:
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _resolve_voice_target(voice_target: str, tts_model: str) -> str:
    vt = (voice_target or "").strip().lower()
    if vt in ("elevenlabs_v2", "elevenlabs_flash", "qwen3_vast", "gemini_pro", "colab_f5"):
        return vt
    tm = (tts_model or "").strip().lower()
    return {
        "eleven_multilingual_v2": "elevenlabs_v2",
        "eleven_flash_v2_5": "elevenlabs_flash",
        "qwen3-tts": "qwen3_vast",
        "gemini-2.5-pro-preview-tts": "gemini_pro",
        "gemini-2.5-flash-preview-tts": "gemini_pro",
        "colab-f5-tts": "colab_f5",
    }.get(tm, "")


def _edge_fallback_voice(voice: str, lang: str, character_gender: str = "") -> str:
    v = str(voice or "").strip()
    low = v.lower()
    if low in _EDGE_PERSONA_FROM_GOOGLE:
        if lang == "en":
            return "en-US-GuyNeural" if is_male_voice_id(low) else "en-US-JennyNeural"
        return _EDGE_PERSONA_FROM_GOOGLE[low]
    if v in VOICE_PERSONAS or v.endswith("Neural"):
        return v
    is_male = is_male_voice_id(low) or (character_gender.lower() == "male")
    if lang == "en":
        return "en-US-GuyNeural" if is_male else "en-US-JennyNeural"
    return "th-male-lead" if is_male else "th-female-lead"


def synthesize(
    text: str,
    voice: str,
    destination: Path,
    eleven_key: str = "",
    ai_gateway_key: str = "",
    ai_gateway_url: str = "https://ai.nutthawut.dev",
    google_key: str = "",
    voice_sample_path: Path | None = None,
    voice_ref_text: str = "",
    tts_model: str = "",
    voice_target: str = "",
    *,
    character_name: str = "",
    character_gender: str = "",
    character_role: str = "",
    locked_provider: str = "",
) -> str:
    """สร้างไฟล์เสียงพากย์แบบธรรมชาติด้วย Per-Character Vocal Anchor + Broadcast Mastering (ล็อกเสียงตัวละครให้เหมือนกันทุกฉากทุกตอน)."""
    raw_spoken = _spoken_text(text)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not raw_spoken or not re.search(r"[\w\u0E00-\u0E7F]", raw_spoken):
        return "silent"

    eleven_key = (eleven_key or "").strip()
    google_key = (google_key or "").strip()
    ai_gateway_url = (ai_gateway_url or "https://ai.nutthawut.dev").strip() or "https://ai.nutthawut.dev"

    lang = _lang_for_voice(voice)
    raw_cue = _extract_raw_cue(text)
    eff_gender = (character_gender or "").strip().lower() or ("male" if is_male_voice_id(voice) else "female")
    spoken, emotion, rate, pitch = direct_voice_with_llm(
        text,
        ai_gateway_key,
        ai_gateway_url,
        language=lang,
        character_gender=eff_gender,
        character_name=character_name,
    )
    tm = (tts_model or "").strip().lower()
    vt = _resolve_voice_target(voice_target, tm)
    # If caller passed an episode-locked provider (from scene 1), map it to voice_target so
    # subsequent scenes in the same episode stay locked to the exact same TTS provider.
    lp = (locked_provider or "").strip().lower()
    if lp:
        lp_vt = {
            "elevenlabs-v2": "elevenlabs_v2",
            "elevenlabs": "elevenlabs_v2",
            "elevenlabs-flash": "elevenlabs_flash",
            "gateway-qwen3": "qwen3_vast",
            "google-gemini": "gemini_pro",
            "gateway-f5": "colab_f5",
            "gateway-mms": "colab_f5",
        }.get(lp, "")
        if lp_vt:
            vt = lp_vt

    has_sample = bool(voice_sample_path is not None and voice_sample_path.is_file())
    gw_key = (ai_gateway_key or "").strip()
    vocal_anchor = build_character_vocal_anchor(
        voice,
        character_name=character_name,
        character_gender=eff_gender,
        character_role=character_role,
        lang=lang,
    )
    locked_style_hint = _build_locked_style_hint(vocal_anchor, emotion, raw_cue)

    # 1. Per-task Voice Target routing (elevenlabs_v2 | elevenlabs_flash | qwen3_vast | gemini_pro | colab_f5)
    gw_meta: dict[str, str] = {}
    if vt in ("elevenlabs_v2", "elevenlabs_flash"):
        el_model = "eleven_flash_v2_5" if vt == "elevenlabs_flash" else "eleven_multilingual_v2"
        lbl = "elevenlabs-flash" if vt == "elevenlabs_flash" else "elevenlabs-v2"
        if eleven_key.strip() and _elevenlabs(
            eleven_key.strip(), spoken, voice, destination, model_id=el_model, emotion=emotion
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return lbl
        if gw_key and _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=voice, provider="elevenlabs", model=el_model, style_hint=locked_style_hint,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), lbl)

    elif vt == "qwen3_vast" and gw_key:
        if _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=voice, provider="qwen3", model="qwen3-tts",
            target_backend="vast",
            voice_sample_path=voice_sample_path if has_sample else None,
            voice_ref_text=voice_ref_text,
            style_hint=locked_style_hint,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), "gateway-qwen3")

    elif vt == "gemini_pro":
        g_voice = _google_voice_for(voice, eff_gender)
        if google_key.strip() and _google_tts(
            google_key, spoken, g_voice, lang, emotion, destination,
            voice_anchor=vocal_anchor, raw_cue=raw_cue,
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return "google-gemini"
        if gw_key and _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=g_voice, provider="google",
            model="gemini-2.5-pro-preview-tts", style_hint=locked_style_hint,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), "google-gemini")

    elif vt == "colab_f5" and gw_key:
        if _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=voice, provider="colab", target_backend="colab",
            voice_sample_path=voice_sample_path if has_sample else None,
            voice_ref_text=voice_ref_text, style_hint=locked_style_hint,
            meta_out=gw_meta,
        ):
            _master_voice(destination, emotion=emotion)
            fallback_lbl = "gateway-f5" if has_sample else "gateway-mms"
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), fallback_lbl)

    # 2. Reliable secondary fallback: Google Gemini TTS (direct or AI Gateway)
    if str(voice or "").startswith("google-") or (vt and vt != "gemini_pro"):
        g_voice = _google_voice_for(voice, eff_gender)
        if google_key.strip() and _google_tts(
            google_key, spoken, g_voice, lang, emotion, destination,
            voice_anchor=vocal_anchor, raw_cue=raw_cue,
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return "google-gemini"
        if gw_key and _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=g_voice, provider="google",
            model=tm if "gemini" in tm else "", style_hint=locked_style_hint,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination, emotion=emotion)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), "google-gemini")

    # 3. Character-level gateway-clone / gateway-th / gateway-en fallback
    if str(voice or "").startswith("gateway-") and vt != "colab_f5" and gw_key:
        if _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, target_backend="colab",
            voice_sample_path=voice_sample_path if has_sample else None,
            voice_ref_text=voice_ref_text,
            style_hint=locked_style_hint,
            meta_out=gw_meta,
        ):
            _master_voice(destination, emotion=emotion)
            fallback_lbl = "gateway-f5" if has_sample else "gateway-mms"
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), fallback_lbl)

    # 4. Direct ElevenLabs key fallback if user has one saved
    if vt not in ("elevenlabs_v2", "elevenlabs_flash") and eleven_key.strip():
        el_m = tm if tm.startswith("eleven_") else "eleven_multilingual_v2"
        if _elevenlabs(eleven_key.strip(), spoken, voice, destination, model_id=el_m, emotion=emotion):
            _normalize_neural_voice(destination, emotion=emotion)
            return "elevenlabs-flash" if el_m == "eleven_flash_v2_5" else "elevenlabs-v2"

    # 5. Zero-failure local Edge-TTS fallback (always sanitize non-Edge voice names!)
    persona_id = _edge_fallback_voice(voice, lang, character_gender=eff_gender)
    persona = VOICE_PERSONAS.get(persona_id)
    edge_voice = str(persona["base_voice"]) if persona else (persona_id or "th-TH-PremwadeeNeural")
    eff_rate = _clamp_rate(f"{_num(rate) + int(persona['rate_delta']):+d}%") if persona else rate
    eff_pitch = _clamp_pitch(f"{_num(pitch) + int(persona['pitch_delta']):+d}Hz") if persona else pitch

    for attempt in range(3):
        try:
            if destination.exists():
                destination.unlink()
            if not _synth_expressive(spoken, edge_voice, destination, eff_rate, eff_pitch):
                if destination.exists():
                    destination.unlink()
                asyncio.run(_edge_save(spoken, edge_voice, destination, rate=eff_rate, pitch=eff_pitch))
            if destination.exists() and destination.stat().st_size > 0:
                _master_voice(destination, persona=persona, emotion=emotion)
                if persona:
                    return f"edge-tts-persona:{persona_id}:{emotion}" if gw_key else f"edge-tts-persona:{persona_id}"
                return f"edge-tts:{emotion}" if gw_key else "edge-tts"
        except Exception:
            pass
        time.sleep(1.2 * (attempt + 1))
    return "silent"



# ---------------------------------------------------------------------------
# Dialogue & Audio-Synced Scene Duration Estimator (Calibrated to Thai/EN TTS)
# ---------------------------------------------------------------------------

def estimate_scene_duration_sec(
    dialogue_text: str | None,
    *,
    audio_path: Path | None = None,
    min_sec: int = 3,
    max_sec: int = 18,
) -> int:
    """Estimate realistic scene duration (seconds) synced to actual TTS audio or Thai/EN dialogue pacing."""
    if audio_path is not None and audio_path.is_file():
        try:
            from app.services.ffmpeg_composer import probe_duration
            aud = probe_duration(audio_path)
            if aud > 0.4:
                return max(min_sec, min(max_sec, int(round(aud + 0.45))))
        except Exception:
            pass

    raw = (dialogue_text or "").strip()
    if not raw:
        return max(min_sec, 4)

    # Detect emotion pacing modifier from bracketed stage cues before stripping them
    cue_text = " ".join(re.findall(r"\[([^\]]+)\]", raw)).lower()
    pace = 1.0
    if any(k in cue_text for k in ("กระซิบ", "แผ่ว", "สะอื้น", "ร้องไห้", "อ่อนโยน", "เศร้า", "เยือกเย็น", "whisper", "soft", "sad", "slow")):
        pace = 1.16
    elif any(k in cue_text for k in ("ตะโกน", "ตวาด", "เร่งเร้า", "โกรธ", "หงุดหงิด", "รีบ", "shout", "angry", "urgent", "fast")):
        pace = 0.90

    clean = re.sub(r"\[[^\]]+\]", "", raw).strip()
    if ":" in clean[:32]:
        clean = clean.split(":", 1)[1].strip()
    if not clean:
        return max(min_sec, 4)

    # Count Thai base characters (excluding combining vowels/tone marks U+0E31, U+0E34-0E3A, U+0E47-0E4E)
    thai_base = 0
    latin_chars = 0
    for ch in clean:
        cp = ord(ch)
        if 0x0E01 <= cp <= 0x0E5B:
            if not (cp == 0x0E31 or (0x0E34 <= cp <= 0x0E3A) or (0x0E47 <= cp <= 0x0E4E)):
                thai_base += 1
        elif ch.isalnum():
            latin_chars += 1

    # Calibrated against ElevenLabs v2 & Gemini 2.5 Pro Thai TTS (~12.2 Thai base chars/s, ~14.5 EN chars/s)
    speech_sec = (thai_base / 12.2) + (latin_chars / 14.5)

    # Natural dramatic pauses on ellipsis, exclamations, questions, clause breaks
    ellipsis_cnt = len(re.findall(r"\.{2,}|…", clean))
    punct_cnt = len(re.findall(r"[!?]", clean))
    clause_cnt = len(re.findall(r"[,،—–]", clean)) + max(0, len(clean.split()) - 1) * 0.25
    pause_sec = ellipsis_cnt * 0.42 + punct_cnt * 0.22 + min(1.5, clause_cnt * 0.10)

    total = (speech_sec + pause_sec) * pace + 0.55
    return max(min_sec, min(max_sec, int(round(total))))
