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
    ("google-kore", "ไทย หญิง · Google Gemini Kore (น่าเชื่อถือ)", "th"),
    ("google-leda", "ไทย หญิง · Google Gemini Leda (อ่อนโยน)", "th"),
    ("google-puck", "ไทย ชาย · Google Gemini Puck (สดใส)", "th"),
    ("google-charon", "ไทย ชาย · Google Gemini Charon (ทุ้มนุ่ม)", "th"),
    ("gateway-clone", "ไทย · Colab F5-TTS-Thai (โคลนเสียงตัวละคร 24kHz)", "th"),
    ("gateway-th", "ไทย · Colab GPU (MMS-TTS ผ่าน AI Gateway)", "th"),
    ("gateway-en", "English · Colab GPU (MMS-TTS via AI Gateway)", "en"),
]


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
                    check=True, capture_output=True,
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


def _gateway_tts(
    text: str,
    lang: str,
    key: str,
    origin: str,
    destination: Path,
    speed: float = 1.0,
    emotion: str = "neutral",
    voice_sample_path: Path | None = None,
    voice_ref_text: str = "",
) -> bool:
    """เรียก POST /v1/audio/speech บน AI Gateway (ปลายทางคือ Colab GPU: F5-TTS-Thai / MMS-TTS) แล้วแปลง WAV -> MP3."""
    import base64

    if not key.strip():
        return False
    payload: dict[str, object] = {"input": text, "language": lang, "speed": speed, "emotion": emotion}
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
    wav = destination.with_suffix(".gw.wav")
    wav.write_bytes(r.content)
    ffmpeg = shutil.which("ffmpeg")
    try:
        if ffmpeg:
            subprocess.run([ffmpeg, "-y", "-i", str(wav), "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "160k", str(destination)],
                           check=True, capture_output=True)
        else:
            return False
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


def _split_clauses(spoken: str) -> list[tuple[str, int]]:
    """แยกเป็นวลี พร้อมความยาวช่วงหยุดหลังวลี (ms) ให้จังหวะเหมือนคนพูด."""
    parts = re.split(r"(\.{3}|…|[?!？！]|[,，;；]|\s{2,}|\n)", spoken)
    out: list[tuple[str, int]] = []
    cur = ""
    for p in parts:
        if p is None or p == "":
            continue
        if re.fullmatch(r"\.{3}|…", p):
            if cur.strip():
                out.append((cur.strip(), 520))
            cur = ""
        elif re.fullmatch(r"[?!？！]", p):
            if cur.strip():
                out.append((cur.strip() + p, 380))
            cur = ""
        elif re.fullmatch(r"[,，;；]|\n|\s{2,}", p):
            if cur.strip():
                out.append((cur.strip(), 240))
            cur = ""
        else:
            cur += p
    if cur.strip():
        out.append((cur.strip(), 0))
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
                subprocess.run(
                    [ffmpeg, "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", f"{pause/1000:.2f}",
                     "-c:a", "libmp3lame", str(sil)],
                    check=True, capture_output=True,
                )
                inputs.append(str(sil))
        lst = tmpdir / "list.txt"
        lst.write_text("".join(f"file '{Path(x).as_posix()}'\n" for x in inputs), encoding="utf-8")
        subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-ar", "24000", "-ac", "1",
             "-c:a", "libmp3lame", "-b:a", "160k", str(destination)],
            check=True, capture_output=True,
        )
        return destination.exists() and destination.stat().st_size > 0
    except Exception:
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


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
) -> str:
    """สร้างไฟล์เสียงพากย์แบบธรรมชาติด้วย LLM Voice Director + Audio Mastering."""
    raw_spoken = _spoken_text(text)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not raw_spoken:
        return "silent"

    lang = _lang_for_voice(voice)
    spoken, emotion, rate, pitch = direct_voice_with_llm(raw_spoken, ai_gateway_key, ai_gateway_url, language=lang)

    if str(voice or "").startswith("google-"):
        if _google_tts(google_key, spoken, voice, lang, emotion, destination):
            _master_voice(destination)
            return "google-gemini"
        voice = "th-TH-PremwadeeNeural" if lang == "th" else "en-US-JennyNeural"  # fallback
    if str(voice or "").startswith("gateway-"):
        if _gateway_tts(
            spoken, lang, ai_gateway_key, ai_gateway_url, destination,
            emotion=emotion, voice_sample_path=voice_sample_path, voice_ref_text=voice_ref_text,
        ):
            _master_voice(destination)
            return "gateway-f5" if (voice_sample_path and voice_sample_path.is_file()) else "gateway-mms"
        voice = "th-TH-PremwadeeNeural" if lang == "th" else "en-US-JennyNeural"  # fallback: Colab ออฟไลน์

    if eleven_key.strip() and _elevenlabs(eleven_key.strip(), spoken, voice, destination):
        _master_voice(destination)
        return "elevenlabs"

    for attempt in range(3):
        try:
            if destination.exists():
                destination.unlink()
            if not _synth_expressive(spoken, voice, destination, rate, pitch):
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
