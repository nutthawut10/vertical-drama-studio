from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.config import settings


def _font(size: int) -> ImageFont.ImageFont:
    path = settings.font_path
    if path.exists():
        return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def portrait_path_for(series_id: int, character_id: int) -> Path:
    """Dedicated filename for user-uploaded real portraits (never overwritten by wireframe sheet)."""
    return settings.storage_path / f"series_{series_id}" / "characters" / f"{character_id}_portrait.png"


def is_real_portrait(path: Path | None) -> bool:
    """Return True if path is a real photo/portrait (safe for I2V), False if missing or wireframe sheet."""
    if path is None or not path.is_file():
        return False
    if path.name.endswith("_portrait.png"):
        return True
    if path.with_suffix(path.suffix + ".uploaded").is_file():
        return True
    # Backward compatibility for previously uploaded real portraits saved as {id}.png
    try:
        with Image.open(path) as im:
            thumb = im.convert("RGB").resize((64, 64))
            pixels = list(thumb.getdata())
            near_white = sum(1 for r, g, b in pixels if r >= 232 and g >= 232 and b >= 232)
            # Wireframe sheets have >75% near-white/light-gray background and low saturation
            colorful = sum(1 for r, g, b in pixels if (max(r, g, b) - min(r, g, b)) >= 25)
            if near_white / len(pixels) > 0.72 and colorful / len(pixels) < 0.08:
                return False
            return True
    except Exception:
        return False


def draw_reference_sheet(name: str, role: str, appearance: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (1080, 1440), "#F2F2F7")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((48, 48, 1032, 1392), radius=36, fill="#FFFFFF")
    draw.text((88, 88), "CHARACTER LOCK", font=_font(22), fill="#8E8E93")
    draw.text((88, 128), name, font=_font(64), fill="#1C1C1E")
    draw.text((88, 210), role, font=_font(28), fill="#007AFF")
    panels = [("Front", 88), ("Side", 392), ("Expression", 696)]
    for label, x in panels:
        draw.rounded_rectangle((x, 290, x + 280, 760), radius=28, fill="#F2F2F7")
        draw.ellipse((x + 70, 360, x + 210, 520), outline="#1C1C1E", width=4)
        draw.arc((x + 90, 430, x + 190, 500), 20, 160, fill="#1C1C1E", width=3)
        draw.line((x + 140, 520, x + 140, 680), fill="#1C1C1E", width=4)
        draw.text((x + 24, 700), label, font=_font(24), fill="#1C1C1E")
    wrapped = appearance.strip()
    y = 820
    while wrapped and y < 1280:
        draw.text((88, y), wrapped[:42], font=_font(28), fill="#1C1C1E")
        wrapped = wrapped[42:]
        y += 40
    draw.text((88, 1300), "ใช้ภาพนี้เป็นตัวอ้างอิงทุกฉาก เพื่อไม่ให้หน้าเปลี่ยนข้ามตอน", font=_font(22), fill="#8E8E93")
    image.save(destination, "PNG")
