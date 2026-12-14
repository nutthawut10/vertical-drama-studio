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
    "romantic": "softly and tenderly, with warmth",
    "sad": "sadly, with a trembling, heavy voice",
    "tense": "tensely, quick and controlled, with suppressed fear",
    "angry": "coldly furious, low and sharp",
    "whisper": "in a hushed whisper",
    "excited": "excitedly, bright and energetic",
}


def _google_tts(api_key: str, text: str, voice: str, lang: str, emotion: str, destination: Path) -> bool:
    """Gemini TTS (generativelanguage API) -> PCM 24kHz -> MP3. รับ style prompt ได้ จึงใส่อารมณ์ได้."""
    import base64

    ffmpeg = shutil.which("ffmpeg")
    if not api_key.strip() or not ffmpeg:
        return False
    name = (voice.split("-", 1)[1] if "-" in voice else "kore").capitalize()
    style = _GEMINI_EMOTION_STYLE.get(emotion, _GEMINI_EMOTION_STYLE["neutral"])
    language = "Thai" if lang == "th" else "English"
    prompt = f"Say the following {language} line like a real actor in a live-action drama, {style}. Natural pauses, no reading-aloud tone: {text}"
    for model in ("gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"):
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
                continue
            parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])
            b64 = (parts[0].get("inlineData") or {}).get("data")
            if not b64:
                continue
            pcm = destination.with_suffix(".g.pcm")
            pcm.write_bytes(base64.b64decode(b64))
            try:
                subprocess.run(
                    [ffmpeg, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(pcm),
                     "-c:a", "libmp3lame", "-b:a", "160k", str(destination)],
                    check=True, capture_output=True, timeout=90,
                )
            finally:
                pcm.unlink(missing_ok=True)
            if destination.exists() and destination.stat().st_size > 0:
                return True
        except Exception:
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
        payload["style_hint"] = style_hint[:120]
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
    try:
        r = httpx.post(
            f"{origin.rstrip('/')}/v1/audio/speech",
            headers={"Authorization": f"Bearer {key.strip()}"},
            json=payload,
            timeout=300,
        )
    except httpx.HTTPError:
        return False
    if r.status_code != 200 or not r.content:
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
        subprocess.run([ffmpeg, "-y", "-i", str(wav), "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "160k", str(destination)],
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
) -> tuple[str, str, str, str]:
    """ใช้ LLM บน ai.nutthawut.dev ปรับบทพูดให้เป็นธรรมชาติแบบคนจริง (ไทยค่าเริ่มต้น / อังกฤษ) พร้อมกำหนดอารมณ์."""
    cue_emo = _extract_cue_emotion(text)
    raw = _spoken_text(text)
    if not raw:
        return raw, cue_emo or "neutral", "+0%", "+0Hz"
    if not ai_gateway_key.strip():
        emo = cue_emo or "neutral"
        r0, p0 = _EMOTION_PROSODY.get(emo, ("+0%", "+0Hz"))
        return raw, emo, r0, p0
    if language == "en":
        system_prompt = (
            "You are a film voice director. Translate (if Thai) or polish the dialogue into natural, "
            "emotional spoken English suitable for a live-action vertical drama (preserve exact meaning, "
            "no character name prefix). Add brief breath pauses with '...' where dramatic. "
            "Respond with JSON only: "
            '{"spoken": str, "emotion": "neutral|romantic|sad|tense|angry|whisper|excited", '
            '"rate": "-10%", "pitch": "-2Hz"}'
        )
    else:
        system_prompt = (
            "คุณเป็นผู้กำกับเสียงพากย์ซีรีส์ไทยระดับมืออาชีพ ปรับประโยคให้เป็นภาษาพูดธรรมชาติเหมือนคนจริงพูด "
            "ใช้คำลงท้าย/คำเชื่อมแบบคนจริง (นะ, ค่ะ, ครับ, เอ่อ, แล้วก็) เท่าที่เข้ากับอารมณ์ ตัดภาษาเขียนที่แข็งออก "
            "(ห้ามเปลี่ยนความหมาย ห้ามใส่ชื่อตัวละคร ห้ามยาวกว่าเดิมเกิน 20%) แทรกจังหวะหยุดหายใจด้วย '...' หรือ ',' ตามอารมณ์ "
            "เลือกอารมณ์ให้ตรงบริบท และปรับ rate/pitch ให้ละเอียด ไม่เกินช่วง -20%..+15% และ -8Hz..+8Hz "
            "ตอบเป็น JSON เท่านั้น: "
            '{"spoken": str, "emotion": "neutral|romantic|sad|tense|angry|whisper|excited", '
            '"rate": "-14%", "pitch": "-4Hz"}'
        )
    for model_name in ("gemini-3-flash-preview", "gemini-2.5-flash", "openai/gpt-oss-120b", "auto"):
        try:
            r = httpx.post(
                f"{origin.rstrip('/')}/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {ai_gateway_key.strip()}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": raw[:600]},
                    ],
                    "temperature": 0.5,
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
            spoken = _spoken_text(str(data.get("spoken") or raw)) or raw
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


def _elevenlabs(api_key: str, text: str, voice: str, destination: Path, *, model_id: str = "eleven_multilingual_v2") -> bool:
    mid = model_id if model_id in ("eleven_multilingual_v2", "eleven_flash_v2_5") else "eleven_multilingual_v2"
    try:
        response = httpx.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{_eleven_voice(voice)}",
            headers={"xi-api-key": api_key, "Content-Type": "application/json"},
            json={
                "text": text,
                "model_id": mid,
                "voice_settings": {"stability": 0.42, "similarity_boost": 0.80, "style": 0.35},
            },
            timeout=60,
        )
    except httpx.HTTPError:
        return False
    if response.status_code != 200 or not response.content:
        return False
    destination.write_bytes(response.content)
    return destination.stat().st_size > 0


async def _edge_save(text: str, voice: str, destination: Path, rate: str = "+0%", pitch: str = "+0Hz") -> None:
    import edge_tts

    communicate = edge_tts.Communicate(
        text,
        voice or "th-TH-PremwadeeNeural",
        rate=rate,
        pitch=pitch,
    )
    await communicate.save(str(destination))


def _normalize_neural_voice(destination: Path) -> None:
    """Clean studio loudness normalization ONLY for Google Gemini 2.5 neural voices (zero metallic echo/muffling)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not destination.is_file() or destination.stat().st_size == 0:
        return
    tmp = destination.with_suffix(".norm.mp3")
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(destination),
                "-af", "highpass=f=70,loudnorm=I=-16:TP=-1.5:LRA=11",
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
        "highpass=f=80",
        "equalizer=f=320:t=q:w=1.2:g=-1.4",
        "equalizer=f=3100:t=q:w=1.4:g=1.8",
        # Soft de-esser ลดเสียง ส/ซ/ช ที่แหลมแบบสังเคราะห์
        "equalizer=f=7200:t=q:w=2.0:g=-2.8",
        # Subtle cinema room early reflections ให้เสียงอยู่ในฉากจริง ไม่แห้งเหมือนหุ่นยนต์
        "aecho=0.92:0.88:18|34:0.08|0.04",
        "acompressor=threshold=-20dB:ratio=2.8:attack=15:release=180",
        f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11",
    ])
    af = ",".join(filters)
    try:
        subprocess.run(
            [ffmpeg, "-y", "-i", str(destination), "-af", af, "-c:a", "libmp3lame", "-b:a", "192k", str(tmp)],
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
        lst.write_text("".join(f"file '{Path(x).as_posix()}'\n" for x in inputs), encoding="utf-8")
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


def _edge_fallback_voice(voice: str, lang: str) -> str:
    v = str(voice or "").strip()
    low = v.lower()
    if low.startswith(("google-", "gateway-")) or not v:
        is_male = any(k in low for k in ("puck", "charon", "fenrir", "orus", "male", "niwat", "guy", "andrew"))
        if lang == "en":
            return "en-US-GuyNeural" if is_male else "en-US-JennyNeural"
        return "th-male-lead" if is_male else "th-female-lead"
    return v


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
) -> str:
    """สร้างไฟล์เสียงพากย์แบบธรรมชาติด้วย LLM Voice Director + Audio Mastering (รองรับ voice_target แยกอิสระ)."""
    raw_spoken = _spoken_text(text)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not raw_spoken:
        return "silent"

    lang = _lang_for_voice(voice)
    raw_cue = _extract_raw_cue(text)
    spoken, emotion, rate, pitch = direct_voice_with_llm(text, ai_gateway_key, ai_gateway_url, language=lang)
    tm = (tts_model or "").strip().lower()
    vt = _resolve_voice_target(voice_target, tm)
    has_sample = bool(voice_sample_path is not None and voice_sample_path.is_file())
    gw_key = (ai_gateway_key or "").strip()

    # 1. Per-task Voice Target routing (elevenlabs_v2 | elevenlabs_flash | qwen3_vast | gemini_pro | colab_f5)
    gw_meta: dict[str, str] = {}
    if vt in ("elevenlabs_v2", "elevenlabs_flash"):
        el_model = "eleven_flash_v2_5" if vt == "elevenlabs_flash" else "eleven_multilingual_v2"
        lbl = "elevenlabs-flash" if vt == "elevenlabs_flash" else "elevenlabs-v2"
        if eleven_key.strip() and _elevenlabs(eleven_key.strip(), spoken, voice, destination, model_id=el_model):
            _normalize_neural_voice(destination)
            return lbl
        if gw_key and _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=voice, provider="elevenlabs", model=el_model, style_hint=raw_cue,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), lbl)

    elif vt == "qwen3_vast" and gw_key:
        if _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=voice, provider="qwen3", model="qwen3-tts",
            target_backend="vast",
            voice_sample_path=voice_sample_path if has_sample else None,
            voice_ref_text=voice_ref_text,
            style_hint=raw_cue,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), "gateway-qwen3")

    elif vt == "gemini_pro":
        g_voice = voice if str(voice or "").startswith("google-") else (
            "google-charon" if any(k in str(voice or "").lower() for k in ("niwat", "male", "guy", "andrew")) else "google-kore"
        )
        if google_key.strip() and _google_tts(google_key, spoken, g_voice, lang, emotion, destination):
            _normalize_neural_voice(destination)
            return "google-gemini"
        if gw_key and _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=g_voice, provider="google",
            model="gemini-2.5-pro-preview-tts", style_hint=raw_cue,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), "google-gemini")

    elif vt == "colab_f5" and gw_key:
        if _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=voice, provider="colab", target_backend="colab",
            voice_sample_path=voice_sample_path if has_sample else None,
            voice_ref_text=voice_ref_text, style_hint=raw_cue,
            meta_out=gw_meta,
        ):
            _master_voice(destination, emotion=emotion)
            fallback_lbl = "gateway-f5" if has_sample else "gateway-mms"
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), fallback_lbl)

    # 2. Reliable secondary fallback: Google Gemini TTS (direct or AI Gateway)
    if str(voice or "").startswith("google-") or (vt and vt != "gemini_pro"):
        g_voice = voice if str(voice or "").startswith("google-") else (
            "google-charon" if any(k in str(voice or "").lower() for k in ("niwat", "male", "guy", "andrew", "puck", "charon", "fenrir", "orus")) else "google-kore"
        )
        if google_key.strip() and _google_tts(google_key, spoken, g_voice, lang, emotion, destination):
            _normalize_neural_voice(destination)
            return "google-gemini"
        if gw_key and _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, voice=g_voice, provider="google",
            model=tm if "gemini" in tm else "", style_hint=raw_cue,
            meta_out=gw_meta,
        ):
            _normalize_neural_voice(destination)
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), "google-gemini")

    # 3. Character-level gateway-clone / gateway-th / gateway-en fallback
    if str(voice or "").startswith("gateway-") and vt != "colab_f5" and gw_key:
        if _gateway_tts(
            spoken, lang, gw_key, ai_gateway_url, destination,
            emotion=emotion, target_backend="colab",
            voice_sample_path=voice_sample_path if has_sample else None,
            voice_ref_text=voice_ref_text,
            meta_out=gw_meta,
        ):
            _master_voice(destination, emotion=emotion)
            fallback_lbl = "gateway-f5" if has_sample else "gateway-mms"
            return _classify_gateway_tts_header(gw_meta.get("model", ""), gw_meta.get("provider", ""), fallback_lbl)

    # 4. Direct ElevenLabs key fallback if user has one saved
    if vt not in ("elevenlabs_v2", "elevenlabs_flash") and eleven_key.strip():
        el_m = tm if tm.startswith("eleven_") else "eleven_multilingual_v2"
        if _elevenlabs(eleven_key.strip(), spoken, voice, destination, model_id=el_m):
            _normalize_neural_voice(destination)
            return "elevenlabs-flash" if el_m == "eleven_flash_v2_5" else "elevenlabs-v2"

    # 5. Zero-failure local Edge-TTS fallback (always sanitize non-Edge voice names!)
    persona_id = _edge_fallback_voice(voice, lang)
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
