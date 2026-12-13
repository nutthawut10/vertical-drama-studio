from __future__ import annotations

import io
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings


def _locations_file(series_id: int) -> Path:
    return settings.storage_path / f"series_{int(series_id)}" / "locations.json"


def _locations_dir(series_id: int) -> Path:
    return settings.storage_path / f"series_{int(series_id)}" / "locations"


def list_locations(series_id: int) -> list[dict]:
    p = _locations_file(series_id)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict) and item.get("id") and item.get("name")]
    except Exception:
        pass
    return []


def _save_locations(series_id: int, items: list[dict]) -> None:
    p = _locations_file(series_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def add_location(
    series_id: int,
    name: str,
    prompt: str,
    mood: str = "",
    image_bytes: bytes | None = None,
) -> dict:
    clean_name = (name or "").strip()[:120]
    clean_prompt = (prompt or "").strip()[:800]
    clean_mood = (mood or "").strip()[:80]
    if not clean_name or not clean_prompt:
        raise ValueError("ต้องระบุชื่อสถานที่และคำอธิบายฉาก")

    loc_id = secrets.token_hex(6)
    ref_image_rel = ""
    if image_bytes:
        if len(image_bytes) > 15 * 1024 * 1024:
            raise ValueError("ไฟล์รูปต้องมีขนาดไม่เกิน 15 MB")
        from PIL import Image, ImageOps

        dest = _locations_dir(series_id) / f"{loc_id}.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(io.BytesIO(image_bytes)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im = ImageOps.fit(im, (720, 480), method=Image.Resampling.LANCZOS)
            im.save(dest, "PNG", optimize=True)
        ref_image_rel = dest.resolve().relative_to(settings.storage_path.resolve()).as_posix()

    entry = {
        "id": loc_id,
        "name": clean_name,
        "prompt": clean_prompt,
        "mood": clean_mood,
        "ref_image_rel": ref_image_rel,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    items = list_locations(series_id)
    items.append(entry)
    _save_locations(series_id, items)
    return entry


def delete_location(series_id: int, loc_id: str) -> bool:
    items = list_locations(series_id)
    target = next((item for item in items if item.get("id") == loc_id), None)
    if target is None:
        return False
    remaining = [item for item in items if item.get("id") != loc_id]
    _save_locations(series_id, remaining)
    img_path = _locations_dir(series_id) / f"{loc_id}.png"
    img_path.unlink(missing_ok=True)
    return True


def match_location_prompt(series_id: int, visual_prompt: str) -> str:
    """Return matching location's visual lock prompt if its name appears in visual_prompt."""
    hay = (visual_prompt or "").strip().lower()
    if not hay:
        return ""
    for loc in list_locations(series_id):
        name = str(loc.get("name") or "").strip()
        if len(name) < 2:
            continue
        if name.lower() in hay:
            prompt = str(loc.get("prompt") or "").strip()
            mood = str(loc.get("mood") or "").strip()
            if not prompt:
                continue
            mood_part = f" ({mood})" if mood else ""
            return f"Location consistency lock [{name}{mood_part}]: {prompt}"
    return ""
