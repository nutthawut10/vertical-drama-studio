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
    "romantic": ("-8%", "-2Hz"),
    "sad": ("-14%", "-5Hz"),
    "tense": ("+4%", "+2Hz"),
    "angry": ("+10%", "+4Hz"),
    "whisper": ("-12%", "-6Hz"),
    "excited": ("+10%", "+6Hz"),
}


def _spoken_text(text: str) -> str:
    spoken = (text or "").strip()
    if ":" in spoken:
        spoken = spoken.split(":", 1)[1].strip()
    return spoken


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


VOICE_OPTIONS = [
    ("th-TH-PremwadeeNeural", "ไทย หญิง · Premwadee (ค่าเริ่มต้น)", "th"),
    ("th-TH-NiwatNeural", "ไทย ชาย · Niwat", "th"),
    ("en-US-JennyNeural", "English Female · Jenny", "en"),
    ("en-US-AriaNeural", "English Female · Aria (Expressive)", "en"),
    ("en-US-GuyNeural", "English Male · Guy", "en"),
    ("en-US-AndrewNeural", "English Male · Andrew (Warm)", "en"),
]


def _lang_for_voice(voice: str) -> str:
    return "en" if str(voice or "").lower().startswith("en-") else "th"


def direct_voice_with_llm(
    text: str,
    ai_gateway_key: str,
    origin: str = "https://ai.nutthawut.dev",
    language: str = "th",
) -> tuple[str, str, str, str]:
    """ใช้ LLM บน ai.nutthawut.dev ปรับบทพูดให้เป็นธรรมชาติแบบคนจริง (ไทยค่าเริ่มต้น / อังกฤษ) พร้อมกำหนดอารมณ์."""
    raw = _spoken_text(text)
    if not raw or not ai_gateway_key.strip():
        return raw, "neutral", "+0%", "+0Hz"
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
    for model_name in ("gemini-2.5-flash", "openai/gpt-oss-120b", "auto"):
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
            emotion = str(data.get("emotion") or "neutral").lower()
            if emotion not in _EMOTION_PROSODY:
                emotion = "neutral"
            def_rate, def_pitch = _EMOTION_PROSODY[emotion]
            rate = _clamp_rate(data.get("rate") or def_rate)
            pitch = _clamp_pitch(data.get("pitch") or def_pitch)
            return spoken, emotion, rate, pitch
        except Exception:
            continue
    return raw, "neutral", "+0%", "+0Hz"


def _eleven_voice(voice: str) -> str:
    if voice and "Neural" not in voice:
        return voice
    if any(token in voice for token in ("Niwat", "Guy", "Andrew")):
        return _ELEVEN_MALE
    return _ELEVEN_FEMALE


def _elevenlabs(api_key: str, text: str, voice: str, destination: Path) -> bool:
    try:
        response = httpx.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{_eleven_voice(voice)}",
            headers={"xi-api-key": api_key, "Content-Type": "application/json"},
            json={
                "text": text,
                "model_id": "eleven_multilingual_v2",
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


def _master_voice(destination: Path) -> None:
    """ปรับแต่งเสียงด้วย FFmpeg ให้ฟังอบอุ่น เป็นธรรมชาติ และดังพอดีระดับ Broadcast (-16 LUFS)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not destination.is_file():
        return
    tmp = destination.with_suffix(".master.mp3")
    af = (
        "adelay=120|120,"
        "highpass=f=85,"
        "equalizer=f=320:t=q:w=1.2:g=-1.5,"
        "equalizer=f=3200:t=q:w=1.5:g=2.2,"
        "acompressor=threshold=-20dB:ratio=3:attack=15:release=180,"
        "loudnorm=I=-16:TP=-1.5:LRA=11"
    )
    try:
        subprocess.run(
            [ffmpeg, "-y", "-i", str(destination), "-af", af, "-c:a", "libmp3lame", "-b:a", "192k", str(tmp)],
            check=True,
            capture_output=True,
            text=True,
        )
        if tmp.is_file() and tmp.stat().st_size > 0:
            shutil.move(str(tmp), str(destination))
    except Exception:
        tmp.unlink(missing_ok=True)


def synthesize(
    text: str,
    voice: str,
    destination: Path,
    eleven_key: str = "",
    ai_gateway_key: str = "",
    ai_gateway_url: str = "https://ai.nutthawut.dev",
) -> str:
    """สร้างไฟล์เสียงพากย์แบบธรรมชาติด้วย LLM Voice Director + Audio Mastering."""
    raw_spoken = _spoken_text(text)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not raw_spoken:
        return "silent"

    lang = _lang_for_voice(voice)
    spoken, emotion, rate, pitch = direct_voice_with_llm(raw_spoken, ai_gateway_key, ai_gateway_url, language=lang)

    if eleven_key.strip() and _elevenlabs(eleven_key.strip(), spoken, voice, destination):
        _master_voice(destination)
        return "elevenlabs"

    for attempt in range(3):
        try:
            if destination.exists():
                destination.unlink()
            asyncio.run(_edge_save(spoken, voice, destination, rate=rate, pitch=pitch))
            if destination.exists() and destination.stat().st_size > 0:
                _master_voice(destination)
                return f"edge-tts:{emotion}" if ai_gateway_key.strip() else "edge-tts"
        except Exception:
            pass
        time.sleep(1.2 * (attempt + 1))
    return "silent"
