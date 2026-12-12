from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx

_ELEVEN_FEMALE = "21m00Tcm4TlvDq8ikWAM"
_ELEVEN_MALE = "pNInz6obpgDQGcFmaJgB"


def _spoken_text(text: str) -> str:
    spoken = (text or "").strip()
    if ":" in spoken:
        spoken = spoken.split(":", 1)[1].strip()
    return spoken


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
            json={"text": text, "model_id": "eleven_multilingual_v2"},
            timeout=60,
        )
    except httpx.HTTPError:
        return False
    if response.status_code != 200 or not response.content:
        return False
    destination.write_bytes(response.content)
    return destination.stat().st_size > 0


async def _edge_save(text: str, voice: str, destination: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text, voice or "th-TH-PremwadeeNeural")
    await communicate.save(str(destination))


def synthesize(text: str, voice: str, destination: Path, eleven_key: str = "") -> str:
    """สร้างไฟล์เสียงพากย์. คืนค่า elevenlabs, edge-tts หรือ silent."""
    spoken = _spoken_text(text)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not spoken:
        return "silent"
    if eleven_key.strip() and _elevenlabs(eleven_key.strip(), spoken, voice, destination):
        return "elevenlabs"
    for attempt in range(3):
        try:
            if destination.exists():
                destination.unlink()
            asyncio.run(_edge_save(spoken, voice, destination))
            if destination.exists() and destination.stat().st_size > 0:
                return "edge-tts"
        except Exception:
            pass
        time.sleep(1.2 * (attempt + 1))
    return "silent"
