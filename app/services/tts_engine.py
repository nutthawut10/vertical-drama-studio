from __future__ import annotations

import asyncio
from pathlib import Path


async def _edge_save(text: str, voice: str, destination: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(destination))


def synthesize(text: str, voice: str, destination: Path) -> str:
    """สร้างไฟล์เสียงพากย์. คืนค่า 'edge-tts' หรือ 'silent'."""
    spoken = (text or "").strip()
    if ":" in spoken:
        spoken = spoken.split(":", 1)[1].strip()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not spoken:
        return "silent"
    try:
        asyncio.run(_edge_save(spoken, voice or "th-TH-PremwadeeNeural", destination))
        if destination.exists() and destination.stat().st_size > 0:
            return "edge-tts"
    except Exception:
        return "silent"
    return "silent"
