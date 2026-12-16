"""Theatrical Series & Episode Cover / Poster Auto-Generator.

Generates broadcast-ready cinema posters in both:
- `9:16` vertical cinema poster (`1080x1920`) -> `storage/series_{id}/cover_9x16.jpg`
- `16:9` widescreen cover (`1920x1080`)      -> `storage/series_{id}/cover_16x9.jpg`

Key design features:
- Includes 100% of the series cast (`ครบทุกคน`) using their actual prepared
  portraits (`front_neutral.png` / `{id}_portrait.png` / `reference_image_path`),
  arranged in a true theatrical movie-poster pyramid (protagonists largest &
  front-center, antagonists & supporting cast flanking symmetrically behind).
- Soft feathered elliptical/bottom-dissolve alpha masks (no harsh boxes),
  unified cinema color grading, warm golden rim lighting, atmospheric bokeh,
  and subtle film vignette.
- Optional AI Gateway cinematic backdrop (`/v1/images/storyboard`) with instant
  procedural moody cinema backdrop fallback so generation never fails.
- Bold, high-contrast Thai/EN typography using `Prompt-Bold.ttf` (with automatic
  fallback to `Prompt-SemiBold.ttf` / `NotoSansThai-Regular.ttf`), metallic
  gold-ivory title fill, genre/episode metadata pill, and full cast billing line.
"""
from __future__ import annotations

import base64
import hashlib
import io
import math
import os
import random
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from app.config import settings
from app.services.character_sheet import (
    CHARACTER_REF_SLOTS,
    character_ref_dir,
    is_real_portrait,
    portrait_path_for,
)

# Standard output resolutions
COVER_SIZES: dict[str, tuple[int, int]] = {
    "9x16": (1080, 1920),
    "16x9": (1920, 1080),
}

# Genre -> (bg_top, bg_mid, bg_bottom, accent_primary, accent_secondary)
_GENRE_PALETTES: dict[str, tuple[tuple[int, int, int], ...]] = {
    "revenge": ((8, 9, 16), (26, 12, 18), (6, 6, 10), (218, 164, 72), (168, 36, 48)),
    "drama": ((10, 11, 19), (24, 16, 26), (7, 7, 12), (224, 178, 92), (142, 48, 66)),
    "thriller": ((7, 11, 16), (16, 26, 36), (5, 7, 11), (214, 158, 68), (52, 116, 148)),
    "mystery": ((7, 13, 16), (14, 30, 36), (5, 8, 10), (206, 162, 82), (44, 124, 138)),
    "crime": ((8, 10, 14), (24, 18, 22), (5, 6, 9), (216, 152, 62), (156, 42, 46)),
    "action": ((9, 10, 16), (30, 18, 16), (6, 6, 10), (232, 154, 58), (176, 56, 36)),
    "romance": ((16, 10, 22), (38, 18, 34), (10, 7, 14), (236, 194, 118), (186, 86, 112)),
    "melodrama": ((14, 10, 20), (34, 16, 30), (9, 7, 13), (228, 184, 104), (168, 68, 94)),
    "horror": ((6, 8, 10), (18, 12, 14), (4, 4, 6), (196, 146, 78), (142, 26, 32)),
    "comedy": ((14, 18, 34), (32, 26, 46), (10, 10, 18), (242, 200, 104), (214, 116, 72)),
    "fantasy": ((10, 12, 28), (26, 20, 48), (7, 8, 16), (232, 192, 106), (102, 88, 188)),
}
_DEFAULT_PALETTE = ((9, 11, 19), (26, 16, 24), (6, 7, 11), (224, 176, 88), (152, 44, 58))

_GENRE_THAI_LABELS: dict[str, str] = {
    "revenge": "ดราม่า / แก้แค้น",
    "drama": "ดราม่าเข้มข้น",
    "romance": "โรแมนติก ดราม่า",
    "melodrama": "เมโลดราม่า",
    "thriller": "ระทึกขวัญ",
    "mystery": "สืบสวนลึกลับ",
    "crime": "อาชญากรรม",
    "action": "แอ็กชัน ดราม่า",
    "horror": "สยองขวัญ",
    "comedy": "โรแมนติก คอเมดี้",
    "fantasy": "แฟนตาซี ดราม่า",
    "ceo_romance": "รักท่านประธาน",
    "family_drama": "ดราม่าครอบครัว",
    "slice_of_life": "ดราม่าชีวิต",
}


def series_cover_path(series_id: int, ratio: str = "9x16") -> Path:
    norm = "16x9" if str(ratio).strip().lower() in ("16x9", "16:9", "landscape", "wide") else "9x16"
    return settings.storage_path / f"series_{series_id}" / f"cover_{norm}.jpg"


def episode_cover_path(series_id: int, episode_id: int, ratio: str = "9x16") -> Path:
    norm = "16x9" if str(ratio).strip().lower() in ("16x9", "16:9", "landscape", "wide") else "9x16"
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id) / f"cover_{norm}.jpg"


def get_series_cover_status(series_id: int) -> dict[str, Any]:
    from app.services.nas_storage import has_nas_file

    root = settings.storage_path.resolve()
    p9 = series_cover_path(series_id, "9x16")
    p16 = series_cover_path(series_id, "16x9")
    rel9 = p9.resolve().relative_to(root).as_posix()
    rel16 = p16.resolve().relative_to(root).as_posix()
    m9 = has_nas_file(rel9)
    m16 = has_nas_file(rel16)
    has_9 = (p9.is_file() and p9.stat().st_size > 1024) or bool(m9)
    has_16 = (p16.is_file() and p16.stat().st_size > 1024) or bool(m16)
    ver = 0
    if p9.is_file():
        ver = max(ver, int(p9.stat().st_mtime))
    elif m9:
        ver = max(ver, int(float(m9.get("mtime") or 1)))
    if p16.is_file():
        ver = max(ver, int(p16.stat().st_mtime))
    elif m16:
        ver = max(ver, int(float(m16.get("mtime") or 1)))
    return {
        "has_9x16": has_9,
        "has_16x9": has_16,
        "has_any": has_9 or has_16,
        "version": ver,
        "path_9x16": str(p9) if has_9 else "",
        "path_16x9": str(p16) if has_16 else "",
    }


def _resolve_font_path(weight: str = "bold") -> Path | None:
    """Resolve `Prompt` TTF font from `app/static/fonts/` with clean fallbacks."""
    fonts_dir = Path(__file__).resolve().parent.parent / "static" / "fonts"
    if weight == "bold":
        candidates = [
            fonts_dir / "Prompt-Bold.ttf",
            fonts_dir / "Prompt-SemiBold.ttf",
            fonts_dir / "Prompt-Regular.ttf",
            fonts_dir / "NotoSansThai-Bold.ttf",
            fonts_dir / "NotoSansThai-Regular.ttf",
            settings.font_path,
        ]
    elif weight == "semibold":
        candidates = [
            fonts_dir / "Prompt-SemiBold.ttf",
            fonts_dir / "Prompt-Bold.ttf",
            fonts_dir / "Prompt-Regular.ttf",
            fonts_dir / "NotoSansThai-Regular.ttf",
            settings.font_path,
        ]
    else:
        candidates = [
            fonts_dir / "Prompt-Regular.ttf",
            fonts_dir / "Prompt-SemiBold.ttf",
            fonts_dir / "NotoSansThai-Regular.ttf",
            settings.font_path,
        ]
    for cand in candidates:
        if cand and cand.is_file() and cand.stat().st_size > 4096:
            return cand
    return None


def _load_font(size: int, weight: str = "bold") -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    fp = _resolve_font_path(weight)
    if fp is not None:
        try:
            return ImageFont.truetype(str(fp), size=max(10, int(size)))
        except Exception:
            pass
    return ImageFont.load_default()


def _palette_for_genre(genre: str) -> tuple[tuple[int, int, int], ...]:
    g = (genre or "").strip().lower()
    if g in _GENRE_PALETTES:
        return _GENRE_PALETTES[g]
    for key, pal in _GENRE_PALETTES.items():
        if key in g:
            return pal
    if any(k in g for k in ("แค้น", "แก้แค้น", "ชิง", "ตบ")):
        return _GENRE_PALETTES["revenge"]
    if any(k in g for k in ("รัก", "โรแมนติก", "ประธาน", "หวาน")):
        return _GENRE_PALETTES["romance"]
    if any(k in g for k in ("ผี", "สยอง", "หลอน")):
        return _GENRE_PALETTES["horror"]
    if any(k in g for k in ("สืบ", "ลึกลับ", "ฆาตกรรม")):
        return _GENRE_PALETTES["mystery"]
    if any(k in g for k in ("ตลก", "คอเมดี้", "ฮา")):
        return _GENRE_PALETTES["comedy"]
    return _DEFAULT_PALETTE


def _genre_display_label(genre: str) -> str:
    raw = (genre or "").strip()
    if not raw:
        return "ซีรีส์ดราม่า"
    key = raw.lower()
    if key in _GENRE_THAI_LABELS:
        return _GENRE_THAI_LABELS[key]
    return raw.replace("_", " ").title() if raw.isascii() else raw


def _is_valid_image_file(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 2048:
        return False
    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        return False


def resolve_character_portrait(series_id: int, character: Any) -> Path | None:
    """Locate the highest-quality real face portrait for a character."""
    char_id = getattr(character, "id", None)
    if char_id:
        rdir = character_ref_dir(series_id, int(char_id))
        for slot in ("front_neutral", "outfit_alt", "expr_angry", "expr_sad", "profile_side", "full_body"):
            cand = rdir / f"{slot}.png"
            if _is_valid_image_file(cand):
                return cand
        main_p = portrait_path_for(series_id, int(char_id))
        if _is_valid_image_file(main_p):
            return main_p

    # Check avatar_path / reference_image_path attributes
    for attr in ("avatar_path", "reference_image_path"):
        val = getattr(character, attr, None)
        if val:
            p = Path(str(val))
            if is_real_portrait(p) and _is_valid_image_file(p):
                return p
            # Check relative to storage_path
            p2 = settings.storage_path / str(val).lstrip("/\\")
            if is_real_portrait(p2) and _is_valid_image_file(p2):
                return p2
    return None


def series_has_real_portraits(series: Any) -> bool:
    """Return True if at least one character in the series has a real portrait."""
    chars = list(getattr(series, "characters", None) or [])
    for c in chars:
        if resolve_character_portrait(series.id, c) is not None:
            return True
    return False


def _make_monogram_portrait(
    name: str,
    role: str,
    size: tuple[int, int],
    palette: tuple[tuple[int, int, int], ...],
) -> Image.Image:
    """Fallback moody silhouette portrait when a character has no uploaded photo yet."""
    w, h = size
    bg_top, bg_mid, bg_bot, accent1, accent2 = palette
    img = Image.new("RGB", (w, h), bg_mid)
    draw = ImageDraw.Draw(img)

    # Vertical moody gradient
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(bg_mid[0] * (1 - t) + bg_bot[0] * t)
        g = int(bg_mid[1] * (1 - t) + bg_bot[1] * t)
        b = int(bg_mid[2] * (1 - t) + bg_bot[2] * t)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Rim-lit dramatic head & shoulders silhouette
    rim_col = accent1 if role == "protagonist" else accent2
    cx, head_cy = w // 2, int(h * 0.34)
    head_r = int(min(w, h) * 0.17)
    # Soft backlight halo
    halo = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo)
    hd.ellipse(
        (cx - int(head_r * 2.1), head_cy - int(head_r * 1.9), cx + int(head_r * 2.1), head_cy + int(head_r * 2.1)),
        fill=(rim_col[0], rim_col[1], rim_col[2], 95),
    )
    halo = halo.filter(ImageFilter.GaussianBlur(radius=max(12, w // 10)))
    img = Image.alpha_composite(img.convert("RGBA"), halo).convert("RGB")
    draw = ImageDraw.Draw(img)

    # Shoulders & head silhouette
    sil_col = (18, 20, 28)
    draw.ellipse(
        (cx - int(w * 0.42), int(h * 0.50), cx + int(w * 0.42), int(h * 1.15)),
        fill=sil_col,
        outline=rim_col,
        width=max(2, w // 140),
    )
    draw.ellipse(
        (cx - head_r, head_cy - head_r, cx + head_r, head_cy + head_r),
        fill=sil_col,
        outline=rim_col,
        width=max(2, w // 140),
    )
    # Subtle initial monogram
    initial = ((name or "").strip()[:1] or "?").upper()
    fnt = _load_font(int(head_r * 1.05), "bold")
    bb = draw.textbbox((0, 0), initial, font=fnt)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    draw.text((cx - tw // 2 - bb[0], head_cy - th // 2 - bb[1]), initial, font=fnt, fill=(242, 224, 185))
    return img


def _build_procedural_backdrop(
    width: int,
    height: int,
    palette: tuple[tuple[int, int, int], ...],
    seed_key: str,
) -> Image.Image:
    """Create a rich, moody theatrical cinema backdrop with lighting rays & bokeh."""
    bg_top, bg_mid, bg_bot, accent1, accent2 = palette
    rng = random.Random(int(hashlib.md5(seed_key.encode("utf-8", errors="ignore")).hexdigest()[:8], 16))

    # 1. Smooth 3-stop vertical cinema gradient (computed at 1/4 res then smoothly upscaled)
    sw, sh = max(64, width // 4), max(64, height // 4)
    grad = Image.new("RGB", (sw, sh))
    px = grad.load()
    for y in range(sh):
        t = y / max(1, sh - 1)
        if t < 0.48:
            u = t / 0.48
            c = tuple(int(bg_top[i] * (1 - u) + bg_mid[i] * u) for i in range(3))
        else:
            u = (t - 0.48) / 0.52
            c = tuple(int(bg_mid[i] * (1 - u) + bg_bot[i] * u) for i in range(3))
        for x in range(sw):
            px[x, y] = c
    base = grad.resize((width, height), Image.Resampling.BICUBIC).convert("RGBA")

    # 2. Dramatic dual-tone atmospheric glow behind the cast pyramid
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    # Warm center-upper hero backlight
    cx, cy = int(width * 0.50), int(height * 0.40)
    rx, ry = int(width * 0.46), int(height * 0.34)
    gd.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=(accent1[0], accent1[1], accent1[2], 74))
    # Secondary dramatic rim color on opposing diagonals
    gd.ellipse(
        (-int(width * 0.12), int(height * 0.14), int(width * 0.42), int(height * 0.66)),
        fill=(accent2[0], accent2[1], accent2[2], 66),
    )
    gd.ellipse(
        (int(width * 0.60), int(height * 0.18), int(width * 1.14), int(height * 0.70)),
        fill=(accent2[0], accent2[1], accent2[2], 54),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(36, width // 14)))
    base = Image.alpha_composite(base, glow)

    # 3. Subtle cinematic diagonal light shafts
    rays = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rays)
    for idx in range(3):
        x0 = int(width * (0.18 + idx * 0.28))
        spread = int(width * 0.08)
        poly = [
            (x0, 0),
            (x0 + spread, 0),
            (x0 + int(width * 0.22) + spread, int(height * 0.72)),
            (x0 + int(width * 0.14), int(height * 0.72)),
        ]
        rd.polygon(poly, fill=(accent1[0], accent1[1], accent1[2], 18))
    rays = rays.filter(ImageFilter.GaussianBlur(radius=max(24, width // 22)))
    base = Image.alpha_composite(base, rays)

    # 4. Out-of-focus cinematic bokeh orbs & floating golden embers
    bokeh = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bokeh)
    for _ in range(28):
        bx = rng.randint(0, width)
        by = rng.randint(int(height * 0.05), int(height * 0.80))
        br = rng.randint(max(6, width // 130), max(22, width // 28))
        col = accent1 if rng.random() < 0.68 else accent2
        alpha = rng.randint(18, 62)
        bd.ellipse((bx - br, by - br, bx + br, by + br), fill=(col[0], col[1], col[2], alpha))
    bokeh = bokeh.filter(ImageFilter.GaussianBlur(radius=max(8, width // 85)))
    base = Image.alpha_composite(base, bokeh)

    # 5. Crisp tiny starlight/gold dust specks
    dust = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dust)
    for _ in range(42):
        dx = rng.randint(0, width)
        dy = rng.randint(int(height * 0.06), int(height * 0.76))
        dr = rng.randint(1, max(2, width // 360))
        alpha = rng.randint(40, 125)
        dd.ellipse((dx - dr, dy - dr, dx + dr, dy + dr), fill=(255, 240, 200, alpha))
    base = Image.alpha_composite(base, dust)

    return base


def _try_ai_backdrop(
    *,
    api_key: str,
    width: int,
    height: int,
    ratio: str,
    genre: str,
    visual_style: str,
    synopsis: str,
) -> Image.Image | None:
    """Optional AI Gateway cinematic backdrop (strictly NO people/text), fast timeout + fallback."""
    if not (api_key or "").strip():
        return None
    try:
        from app.services.storyboard_gen import generate_storyboard_image

        aspect = "16:9" if ratio == "16x9" else "9:16"
        mood_hint = (synopsis or "")[:160].replace("\n", " ").strip()
        prompt = (
            f"Cinematic theatrical movie poster background plate, {genre} drama atmosphere, "
            f"{visual_style or 'luxurious dark cinema lighting'}, dramatic volumetric golden and moody rim light, "
            f"shallow depth of field, blurred Bangkok luxury skyline bokeh lights, atmospheric mist, "
            f"STRICTLY NO PEOPLE, NO FACES, NO CHARACTERS, NO TEXT, NO LETTERS, empty atmospheric backdrop only. "
            f"{mood_hint}"
        )
        res = generate_storyboard_image(
            api_key=api_key,
            prompt=prompt,
            image_target="gateway_imagen",
            aspect_ratio=aspect,
        )
        if not res.get("ok") or not res.get("image_base64"):
            return None
        raw = base64.b64decode(res["image_base64"])
        with Image.open(io.BytesIO(raw)) as im:
            bg = ImageOps.fit(im.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS)
            # Darken & soften slightly so foreground cast portraits always pop
            bg = bg.filter(ImageFilter.GaussianBlur(radius=max(3, width // 260)))
            bg = ImageEnhance.Brightness(bg).enhance(0.58)
            bg = ImageEnhance.Contrast(bg).enhance(1.12)
            return bg.convert("RGBA")
    except Exception:
        return None


def _feathered_portrait_mask(
    w: int,
    h: int,
    *,
    bottom_fade_start: float = 0.64,
    edge_softness: float = 0.28,
) -> Image.Image:
    """Create a smooth feathered elliptical + bottom-dissolve alpha mask (pure Pillow, fast)."""
    mw, mh = 120, max(120, int(round(120 * (h / max(1, w)))))
    mask = Image.new("L", (mw, mh), 0)
    px = mask.load()
    cx = mw * 0.5
    cy = mh * 0.44
    rx = mw * 0.49
    ry = mh * 0.50

    for y in range(mh):
        ny = y / max(1, mh - 1)
        # Smooth bottom cinema dissolve into dark scrim
        if ny >= bottom_fade_start:
            bt = (ny - bottom_fade_start) / max(0.01, 1.0 - bottom_fade_start)
            bottom_alpha = 0.5 * (1.0 + math.cos(math.pi * min(1.0, bt)))
        else:
            bottom_alpha = 1.0

        # Gentle top feather so top of hair blends cleanly
        top_alpha = min(1.0, ny / 0.14) if ny < 0.14 else 1.0
        dy = (y - cy) / max(1.0, ry)
        dy2 = dy * dy

        for x in range(mw):
            dx = (x - cx) / max(1.0, rx)
            # Superellipse (n=2.4) keeps shoulders wider while feathering corners smoothly
            dist = (abs(dx) ** 2.4 + abs(dy) ** 2.4) ** (1.0 / 2.4)
            inner = 1.0 - edge_softness
            if dist <= inner:
                rad_alpha = 1.0
            elif dist >= 1.0:
                rad_alpha = 0.0
            else:
                u = (dist - inner) / max(0.01, edge_softness)
                rad_alpha = 0.5 * (1.0 + math.cos(math.pi * u))

            a = rad_alpha * bottom_alpha * top_alpha
            px[x, y] = max(0, min(255, int(round(a * 255))))

    return mask.resize((w, h), Image.Resampling.BILINEAR)


def _grade_portrait(
    im: Image.Image,
    *,
    is_lead: bool,
    palette: tuple[tuple[int, int, int], ...],
    depth_dim: float = 1.0,
) -> Image.Image:
    """Apply unified cinema color grading so every cast photo looks shot on the same set."""
    rgb = ImageOps.exif_transpose(im).convert("RGB")
    rgb = ImageEnhance.Contrast(rgb).enhance(1.10 if is_lead else 1.04)
    rgb = ImageEnhance.Color(rgb).enhance(0.96 if is_lead else 0.86)
    rgb = ImageEnhance.Brightness(rgb).enhance(depth_dim)
    if is_lead:
        rgb = ImageEnhance.Sharpness(rgb).enhance(1.12)

    # Subtle shadow/highlight tint toward the poster's cinema palette
    _, _, _, accent1, accent2 = palette
    tint_col = accent1 if is_lead else accent2
    tint = Image.new("RGB", rgb.size, tint_col)
    rgb = Image.blend(rgb, tint, 0.055 if is_lead else 0.095)
    return rgb


def _order_cast_hierarchy(characters: Sequence[Any]) -> list[tuple[Any, str]]:
    """Order cast into theatrical tiers: protagonists -> antagonists -> supporting."""
    leads: list[tuple[Any, str]] = []
    rivals: list[tuple[Any, str]] = []
    support: list[tuple[Any, str]] = []
    for c in characters:
        role = str(getattr(c, "role_type", "supporting") or "supporting").strip().lower()
        if role == "protagonist":
            leads.append((c, "protagonist"))
        elif role == "antagonist":
            rivals.append((c, "antagonist"))
        else:
            support.append((c, "supporting"))
    # If nobody was marked protagonist, promote the first 1-2 characters as leads
    if not leads and (rivals or support):
        pool = rivals + support
        promote_n = 2 if len(pool) >= 4 else 1
        leads = [(c, "protagonist") for c, _ in pool[:promote_n]]
        rest = pool[promote_n:]
        rivals = [item for item in rest if item[1] == "antagonist"]
        support = [item for item in rest if item[1] != "antagonist"]
    return leads + rivals + support


def _compute_pyramid_slots(
    cast_ordered: list[tuple[Any, str]],
    width: int,
    height: int,
    ratio: str,
) -> list[dict[str, Any]]:
    """Compute theatrical pyramid placements (drawn back-to-front) for 100% of the cast."""
    n = len(cast_ordered)
    if n == 0:
        return []

    leads = [item for item in cast_ordered if item[1] == "protagonist"]
    others = [item for item in cast_ordered if item[1] != "protagonist"]

    # Keep at most 2-3 heroes in the front hero row so the pyramid stays dramatic
    max_front = 2 if n >= 3 else n
    front_group = leads[:max_front]
    overflow_leads = leads[max_front:]
    mid_and_back = overflow_leads + others

    slots: list[dict[str, Any]] = []

    if ratio == "9x16":
        # Vertical 1080x1920 theatrical pyramid:
        # Upper arc (back), Mid flanks, Front Hero row (bottom-center above title scrim)
        if n == 1:
            slots.append({
                "char": front_group[0][0], "role": front_group[0][1], "is_lead": True,
                "cx": 0.50, "cy": 0.44, "w": 0.86, "h": 0.62, "z": 3, "dim": 1.0,
            })
        elif n == 2:
            slots.append({
                "char": cast_ordered[1][0], "role": cast_ordered[1][1], "is_lead": cast_ordered[1][1] == "protagonist",
                "cx": 0.68, "cy": 0.42, "w": 0.62, "h": 0.48, "z": 2, "dim": 0.94,
            })
            slots.append({
                "char": cast_ordered[0][0], "role": cast_ordered[0][1], "is_lead": True,
                "cx": 0.36, "cy": 0.47, "w": 0.66, "h": 0.52, "z": 3, "dim": 1.0,
            })
        else:
            # Split non-front cast into mid-flank row and upper-back arc
            if len(mid_and_back) <= 2:
                back_group: list[tuple[Any, str]] = []
                mid_group = mid_and_back
            elif len(mid_and_back) <= 4:
                mid_group = mid_and_back[:2]
                back_group = mid_and_back[2:]
            else:
                # 5+ supporting/antagonists (e.g. 7-10 total cast)
                mid_count = min(3, max(2, len(mid_and_back) // 2))
                mid_group = mid_and_back[:mid_count]
                back_group = mid_and_back[mid_count:]

            # Back/Upper row (z=1, highest y, soft atmospheric depth)
            if back_group:
                nb = len(back_group)
                # Spread evenly across 16%..84% width with subtle arch
                pw = min(0.42, max(0.28, 0.96 / max(nb, 2)))
                ph = pw * 1.18 * (width / height) * 1.35
                for i, (c, r) in enumerate(back_group):
                    fx = 0.50 if nb == 1 else (0.17 + (0.66 * i / (nb - 1)))
                    arch = -0.028 * math.cos(math.pi * (fx - 0.50) * 1.5)
                    slots.append({
                        "char": c, "role": r, "is_lead": False,
                        "cx": fx, "cy": 0.25 + arch, "w": pw, "h": ph, "z": 1, "dim": 0.80,
                    })

            # Mid flanking row (z=2)
            if mid_group:
                nm = len(mid_group)
                pw = min(0.50, max(0.36, 1.05 / max(nm, 2)))
                ph = pw * 1.18 * (width / height) * 1.38
                if nm == 1:
                    xs = [0.50]
                elif nm == 2:
                    xs = [0.22, 0.78]
                else:
                    xs = [0.18 + (0.64 * i / (nm - 1)) for i in range(nm)]
                for i, (c, r) in enumerate(mid_group):
                    cy_base = 0.37 if back_group else 0.32
                    slots.append({
                        "char": c, "role": r, "is_lead": r == "protagonist",
                        "cx": xs[i], "cy": cy_base + (0.02 if i % 2 else 0.0), "w": pw, "h": ph, "z": 2, "dim": 0.90,
                    })

            # Front Hero row (z=3, largest & sharpest)
            nf = len(front_group)
            if nf == 1:
                slots.append({
                    "char": front_group[0][0], "role": front_group[0][1], "is_lead": True,
                    "cx": 0.50, "cy": 0.54, "w": 0.66, "h": 0.48, "z": 3, "dim": 1.02,
                })
            else:
                # 2 leads prominent in front-center
                xs = [0.33, 0.67]
                for i, (c, r) in enumerate(front_group):
                    slots.append({
                        "char": c, "role": r, "is_lead": True,
                        "cx": xs[i], "cy": 0.53 + (0.015 if i == 1 else 0.0), "w": 0.54, "h": 0.44,
                        "z": 3 + (1 - i), "dim": 1.02,
                    })
    else:
        # Widescreen 1920x1080 cinematic horizontal ensemble pyramid
        # Front hero(es) center, antagonists inner-flank, supporting outer-flank
        if n == 1:
            slots.append({
                "char": front_group[0][0], "role": front_group[0][1], "is_lead": True,
                "cx": 0.50, "cy": 0.45, "w": 0.42, "h": 0.84, "z": 3, "dim": 1.02,
            })
        elif n == 2:
            slots.append({
                "char": cast_ordered[1][0], "role": cast_ordered[1][1], "is_lead": cast_ordered[1][1] == "protagonist",
                "cx": 0.63, "cy": 0.44, "w": 0.38, "h": 0.80, "z": 2, "dim": 0.95,
            })
            slots.append({
                "char": cast_ordered[0][0], "role": cast_ordered[0][1], "is_lead": True,
                "cx": 0.37, "cy": 0.46, "w": 0.40, "h": 0.84, "z": 3, "dim": 1.02,
            })
        else:
            # Place others symmetrically alternating left/right outward from center
            # Build left wing and right wing
            left_wing: list[tuple[Any, str]] = []
            right_wing: list[tuple[Any, str]] = []
            for idx, item in enumerate(mid_and_back):
                if idx % 2 == 0:
                    left_wing.append(item)
                else:
                    right_wing.append(item)

            # Outer wings first (back z=1), moving inward toward center (z=2)
            def _place_wing(wing: list[tuple[Any, str]], side: int) -> None:
                nw = len(wing)
                if nw == 0:
                    return
                for j, (c, r) in enumerate(wing):
                    # j=0 is inner-flank (closer to lead), j=nw-1 is outermost
                    # Spread evenly from 0.22..0.44 from center, lifting outer rows slightly so every face is clear
                    t = j / max(1, nw - 1) if nw > 1 else 0.0
                    offset = 0.225 + (0.215 * t if nw > 1 else 0.075)
                    cx = 0.50 + side * offset
                    scale_factor = max(0.62, 0.90 - 0.13 * j)
                    pw = min(0.24, max(0.16, 0.24 * scale_factor))
                    ph = min(0.72, max(0.50, 0.72 * scale_factor))
                    cy = 0.43 - 0.055 * j
                    z = max(1, 3 - j)
                    dim = max(0.76, 0.92 - 0.06 * j)
                    slots.append({
                        "char": c, "role": r, "is_lead": r == "protagonist",
                        "cx": max(0.08, min(0.92, cx)), "cy": cy, "w": pw, "h": ph, "z": z, "dim": dim,
                    })

            _place_wing(left_wing, -1)
            _place_wing(right_wing, 1)

            # Front center leads (z=3/4)
            nf = len(front_group)
            if nf == 1:
                slots.append({
                    "char": front_group[0][0], "role": front_group[0][1], "is_lead": True,
                    "cx": 0.50, "cy": 0.47, "w": 0.34, "h": 0.84, "z": 4, "dim": 1.03,
                })
            else:
                for i, (c, r) in enumerate(front_group):
                    cx = 0.41 if i == 0 else 0.59
                    slots.append({
                        "char": c, "role": r, "is_lead": True,
                        "cx": cx, "cy": 0.47, "w": 0.30, "h": 0.80, "z": 4 - i, "dim": 1.03,
                    })

    # Sort back-to-front by z so front heroes always overlap cleanly on top
    slots.sort(key=lambda s: (s["z"], -abs(s["cx"] - 0.50)))
    return slots


def _composite_cast_pyramid(
    canvas: Image.Image,
    series_id: int,
    characters: Sequence[Any],
    palette: tuple[tuple[int, int, int], ...],
    ratio: str,
) -> tuple[Image.Image, int]:
    """Composite ALL cast members onto the canvas in a theatrical pyramid. Returns (canvas, real_portrait_count)."""
    w, h = canvas.size
    ordered = _order_cast_hierarchy(characters)
    slots = _compute_pyramid_slots(ordered, w, h, ratio)
    real_count = 0
    accent1 = palette[3]

    # Subtle golden hero rim glow behind front leads
    hero_glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    hgd = ImageDraw.Draw(hero_glow)
    for slot in slots:
        if slot["is_lead"]:
            cx_px = int(slot["cx"] * w)
            cy_px = int(slot["cy"] * h)
            rx_px = int(slot["w"] * w * 0.42)
            ry_px = int(slot["h"] * h * 0.42)
            hgd.ellipse(
                (cx_px - rx_px, cy_px - ry_px, cx_px + rx_px, cy_px + ry_px),
                fill=(accent1[0], accent1[1], accent1[2], 62),
            )
    hero_glow = hero_glow.filter(ImageFilter.GaussianBlur(radius=max(26, w // 24)))
    canvas = Image.alpha_composite(canvas, hero_glow)

    for slot in slots:
        char = slot["char"]
        role = slot["role"]
        is_lead = bool(slot["is_lead"])
        pw = max(120, int(round(slot["w"] * w)))
        ph = max(150, int(round(slot["h"] * h)))

        portrait_path = resolve_character_portrait(series_id, char)
        if portrait_path is not None:
            try:
                with Image.open(portrait_path) as raw_im:
                    # Centering (0.5, 0.20) guarantees eyes & head are framed in upper third
                    cropped = ImageOps.fit(
                        ImageOps.exif_transpose(raw_im).convert("RGB"),
                        (pw, ph),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.20),
                    )
                graded = _grade_portrait(cropped, is_lead=is_lead, palette=palette, depth_dim=float(slot["dim"]))
                real_count += 1
            except Exception:
                graded = _make_monogram_portrait(str(getattr(char, "name", None) or "?"), role, (pw, ph), palette)
        else:
            graded = _make_monogram_portrait(str(getattr(char, "name", None) or "?"), role, (pw, ph), palette)

        mask = _feathered_portrait_mask(
            pw,
            ph,
            bottom_fade_start=0.62 if is_lead else 0.56,
            edge_softness=0.25 if is_lead else 0.34,
        )
        rgba = graded.convert("RGBA")
        rgba.putalpha(mask)

        x0 = int(round(slot["cx"] * w - pw / 2))
        y0 = int(round(slot["cy"] * h - ph / 2))

        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        layer.paste(rgba, (x0, y0), rgba)
        canvas = Image.alpha_composite(canvas, layer)

    return canvas, real_count


def _apply_cinema_scrims_and_vignette(canvas: Image.Image, ratio: str) -> Image.Image:
    """Apply smooth top & bottom dark cinema scrims + subtle edge vignette for high-contrast typography."""
    w, h = canvas.size
    sw, sh = max(64, w // 4), max(64, h // 4)
    scrim = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    px = scrim.load()

    bot_start = 0.54 if ratio == "9x16" else 0.48
    top_end = 0.16 if ratio == "9x16" else 0.18
    cx, cy = sw * 0.5, sh * 0.44

    for y in range(sh):
        ny = y / max(1, sh - 1)
        # Bottom title scrim
        if ny >= bot_start:
            bt = (ny - bot_start) / max(0.01, 1.0 - bot_start)
            bot_a = (bt ** 1.45) * 238
        else:
            bot_a = 0.0
        # Top editorial scrim
        if ny <= top_end:
            tt = 1.0 - (ny / max(0.01, top_end))
            top_a = (tt ** 1.6) * 150
        else:
            top_a = 0.0

        dy = (y - cy) / max(1.0, sh * 0.56)
        for x in range(sw):
            dx = (x - cx) / max(1.0, sw * 0.56)
            r2 = dx * dx + dy * dy
            vig_a = max(0.0, (r2 - 0.72) * 115.0)
            a = min(246, int(max(bot_a, top_a) + vig_a * 0.55))
            px[x, y] = (5, 6, 10, a)

    scrim_full = scrim.resize((w, h), Image.Resampling.BILINEAR)
    return Image.alpha_composite(canvas, scrim_full)


_THAI_LEADING_VOWELS = set("เแโใไ")
_THAI_COMBINING_OR_FOLLOWING = set("ัิีึืุู็่้๊๋์ํะาำๆฯๅ")


def _thai_grapheme_clusters(text: str) -> list[str]:
    """Split text into indivisible Thai/Latin grapheme clusters (leading vowels stay with their consonant, combining marks attach)."""
    clusters: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # Attach leading Thai vowel(s) to the following base consonant
        buf = ch
        i += 1
        if ch in _THAI_LEADING_VOWELS and i < n:
            buf += text[i]
            i += 1
        # Attach all trailing combining marks / tone marks / following short vowels
        while i < n and text[i] in _THAI_COMBINING_OR_FOLLOWING:
            buf += text[i]
            i += 1
        clusters.append(buf)
    return clusters


def _thai_word_segments(text: str) -> list[str]:
    """Segment Thai/mixed text into word/syllable units without ever splitting a leading vowel or combining mark."""
    # Optional pythainlp if installed in environment
    try:
        from pythainlp.tokenize import word_tokenize  # type: ignore

        segs = [s for s in word_tokenize(text, engine="newmm") if s]
        if len(segs) >= 2:
            return segs
    except Exception:
        pass

    # Pure-Python syllable-aware segmentation:
    # Group grapheme clusters and prefer breaking before leading vowels (เ แ โ ใ ไ),
    # punctuation/spaces, or after trailing vowels (า ะ ำ ๆ ฯ).
    clusters = _thai_grapheme_clusters(text)
    if len(clusters) <= 1:
        return clusters
    segments: list[str] = []
    cur = clusters[0]
    for cl in clusters[1:]:
        starts_with_leading = cl[0] in _THAI_LEADING_VOWELS
        prev_ends_vowel = cur[-1] in set("ะาำๆฯ")
        is_space_or_punct = cl[0].isspace() or cl[0] in ":|-—–·•,/()[]"
        prev_is_space_or_punct = cur[-1].isspace() or cur[-1] in ":|-—–·•,/()[]"
        if starts_with_leading or prev_ends_vowel or is_space_or_punct or prev_is_space_or_punct:
            segments.append(cur)
            cur = cl
        else:
            cur += cl
    if cur:
        segments.append(cur)
    # If segmentation produced only 1 long chunk (no leading/trailing vowels), fall back to clusters
    if len(segments) <= 1 and len(clusters) >= 2:
        return clusters
    return segments


def _measure_text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> int:
    bb = draw.textbbox((0, 0), text, font=font)
    return int(bb[2] - bb[0])


def _wrap_text_to_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    """Wrap Thai or English title cleanly into 1-2 balanced lines without mid-word/floating-vowel breaks."""
    clean = " ".join((text or "").strip().split())
    if not clean:
        return []
    if _measure_text_w(draw, clean, font) <= max_width or max_lines <= 1:
        return [clean]

    # 1. Prefer clean natural split on subtitle separators (`:`, `|`, `—`, ` - `)
    for sep in (" : ", ": ", ":", " | ", " — ", " - ", " – "):
        if sep in clean:
            left, right = clean.split(sep, 1)
            l1, l2 = left.strip(), right.strip()
            if l1 and l2:
                w1 = _measure_text_w(draw, l1, font)
                w2 = _measure_text_w(draw, l2, font)
                if w1 <= max_width and w2 <= max_width:
                    return [l1, l2]

    # 2. Word-based wrap if spaces exist
    words = clean.split(" ")
    if len(words) >= 2:
        best_split: tuple[str, str] | None = None
        best_diff = 10**9
        for i in range(1, len(words)):
            l1 = " ".join(words[:i]).strip()
            l2 = " ".join(words[i:]).strip()
            if not l1 or not l2:
                continue
            w1 = _measure_text_w(draw, l1, font)
            w2 = _measure_text_w(draw, l2, font)
            if w1 <= max_width and w2 <= max_width:
                diff = abs(w1 - w2)
                if diff < best_diff:
                    best_diff = diff
                    best_split = (l1, l2)
        if best_split:
            return [best_split[0], best_split[1]]

    # 3. Thai word/syllable-aware balanced split (never splits a leading vowel or combining mark!)
    segs = _thai_word_segments(clean)
    if len(segs) >= 2:
        best_seg_split: tuple[str, str] | None = None
        best_seg_score = 10**9
        # First try splits where both lines fit within max_width
        for i in range(1, len(segs)):
            l1 = "".join(segs[:i]).strip()
            l2 = "".join(segs[i:]).strip()
            if not l1 or not l2:
                continue
            w1 = _measure_text_w(draw, l1, font)
            w2 = _measure_text_w(draw, l2, font)
            if w1 <= max_width and w2 <= max_width:
                score = abs(w1 - w2)
                if score < best_seg_score:
                    best_seg_score = score
                    best_seg_split = (l1, l2)
        if best_seg_split:
            return [best_seg_split[0], best_seg_split[1]]
        # Otherwise pick the most balanced segment split (caller shrinks font size to fit)
        for i in range(1, len(segs)):
            l1 = "".join(segs[:i]).strip()
            l2 = "".join(segs[i:]).strip()
            if not l1 or not l2:
                continue
            w1 = _measure_text_w(draw, l1, font)
            w2 = _measure_text_w(draw, l2, font)
            score = abs(w1 - w2) + max(0, max(w1, w2) - max_width) * 2
            if score < best_seg_score:
                best_seg_score = score
                best_seg_split = (l1, l2)
        if best_seg_split:
            return [best_seg_split[0], best_seg_split[1]]

    # 4. Last-resort grapheme-cluster midpoint split (still never splits leading vowel or combining mark)
    clusters = _thai_grapheme_clusters(clean)
    if len(clusters) >= 2:
        mid = len(clusters) // 2
        return ["".join(clusters[:mid]).strip(), "".join(clusters[mid:]).strip()]
    return [clean]


def _draw_metallic_title(
    canvas: Image.Image,
    lines: list[str],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    center_x: int,
    base_y: int,
    line_spacing: int,
    accent: tuple[int, int, int],
) -> tuple[int, Image.Image]:
    """Render bold gold-ivory metallic gradient title with crisp shadow. Returns bottom Y."""
    w, h = canvas.size
    tmp_draw = ImageDraw.Draw(canvas)

    # Measure total block
    metrics: list[tuple[str, int, int, int, int]] = []
    for line in lines:
        bb = tmp_draw.textbbox((0, 0), line, font=font)
        tw = bb[2] - bb[0]
        th = bb[3] - bb[1]
        metrics.append((line, tw, th, bb[0], bb[1]))

    # Render soft shadow layer
    shadow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow_layer)
    # Render crisp alpha mask of the text for metallic gradient fill
    text_mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(text_mask)
    stroke_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    std = ImageDraw.Draw(stroke_layer)

    cur_y = base_y
    stroke_w = max(2, int(round(w / 340)))
    for line, tw, th, bx0, by0 in metrics:
        tx = center_x - tw // 2 - bx0
        ty = cur_y - by0
        sd.text((tx, ty + max(5, w // 180)), line, font=font, fill=(0, 0, 0, 215))
        std.text(
            (tx, ty),
            line,
            font=font,
            fill=(16, 12, 8, 220),
            stroke_width=stroke_w,
            stroke_fill=(12, 10, 8, 235),
        )
        md.text((tx, ty), line, font=font, fill=255)
        cur_y += th + line_spacing

    total_bottom = cur_y - line_spacing
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(8, w // 110)))
    canvas = Image.alpha_composite(canvas, shadow_layer)
    canvas = Image.alpha_composite(canvas, stroke_layer)

    # Create vertical metallic ivory-to-gold gradient across the title band
    band_h = max(2, total_bottom - base_y + 12)
    grad = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    top_col = (255, 253, 245)
    mid_col = (250, 234, 184)
    bot_col = (
        min(255, int(accent[0] * 0.95 + 15)),
        min(255, int(accent[1] * 0.88 + 10)),
        min(255, int(accent[2] * 0.78 + 10)),
    )
    for y in range(max(0, base_y - 6), min(h, total_bottom + 12)):
        t = (y - base_y) / max(1, band_h)
        t = max(0.0, min(1.0, t))
        if t < 0.52:
            u = t / 0.52
            c = tuple(int(top_col[i] * (1 - u) + mid_col[i] * u) for i in range(3))
        else:
            u = (t - 0.52) / 0.48
            c = tuple(int(mid_col[i] * (1 - u) + bot_col[i] * u) for i in range(3))
        gd.line([(0, y), (w, y)], fill=(c[0], c[1], c[2], 255))

    grad.putalpha(text_mask)
    canvas = Image.alpha_composite(canvas, grad)
    return total_bottom, canvas


def _draw_editorial_typography(
    canvas: Image.Image,
    *,
    title: str,
    genre: str,
    episode_count: int,
    cast_names: list[str],
    palette: tuple[tuple[int, int, int], ...],
    ratio: str,
    episode_badge: str = "",
) -> Image.Image:
    """Draw editorial top stamp, bold Prompt metallic title, genre/episode pill, and full cast billing."""
    w, h = canvas.size
    accent = palette[3]
    draw = ImageDraw.Draw(canvas)

    # 1. Top editorial stamp with thin gold flanking hairlines
    top_y = int(h * (0.042 if ratio == "9x16" else 0.048))
    stamp_text = episode_badge if episode_badge else "ORIGINAL DRAMA SERIES"
    stamp_font = _load_font(int(w * (0.024 if ratio == "9x16" else 0.015)), "semibold")
    sbb = draw.textbbox((0, 0), stamp_text, font=stamp_font)
    stw, sth = sbb[2] - sbb[0], sbb[3] - sbb[1]
    sx = w // 2 - stw // 2
    draw.text((sx - sbb[0], top_y - sbb[1]), stamp_text, font=stamp_font, fill=(242, 220, 168, 225))
    line_y = top_y + sth // 2
    line_len = int(w * (0.10 if ratio == "9x16" else 0.08))
    gap = int(w * 0.022)
    gold_line = (accent[0], accent[1], accent[2], 155)
    draw.line([(sx - gap - line_len, line_y), (sx - gap, line_y)], fill=gold_line, width=2)
    draw.line([(sx + stw + gap, line_y), (sx + stw + gap + line_len, line_y)], fill=gold_line, width=2)

    # 2. Hero Series Title (auto-sized & wrapped to 1-2 lines in Prompt-Bold)
    max_title_w = int(w * (0.88 if ratio == "9x16" else 0.80))
    base_title_sz = int(w * (0.098 if ratio == "9x16" else 0.056))
    min_title_sz = int(w * (0.056 if ratio == "9x16" else 0.036))

    chosen_font = _load_font(base_title_sz, "bold")
    lines = _wrap_text_to_width(draw, title, chosen_font, max_title_w, max_lines=2)
    sz = base_title_sz
    while sz > min_title_sz:
        chosen_font = _load_font(sz, "bold")
        lines = _wrap_text_to_width(draw, title, chosen_font, max_title_w, max_lines=2)
        widest = max((draw.textbbox((0, 0), ln, font=chosen_font)[2] for ln in lines), default=0)
        if widest <= max_title_w:
            break
        sz = int(sz * 0.92)

    line_sp = int(sz * 0.22)
    # Calculate total title height so we anchor cleanly above the pill & billing line
    total_th = sum(
        (draw.textbbox((0, 0), ln, font=chosen_font)[3] - draw.textbbox((0, 0), ln, font=chosen_font)[1])
        for ln in lines
    ) + line_sp * max(0, len(lines) - 1)

    title_anchor_bottom = int(h * (0.825 if ratio == "9x16" else 0.805))
    title_top = title_anchor_bottom - total_th

    title_bottom, canvas = _draw_metallic_title(
        canvas,
        lines,
        chosen_font,
        w // 2,
        title_top,
        line_sp,
        accent,
    )
    draw = ImageDraw.Draw(canvas)

    # 3. Subtle genre + episode count pill
    pill_parts: list[str] = []
    if episode_count > 0:
        pill_parts.append(f"{episode_count} ตอน")
    pill_parts.append(_genre_display_label(genre))
    pill_text = "  ·  ".join(pill_parts)
    pill_font = _load_font(int(w * (0.028 if ratio == "9x16" else 0.017)), "semibold")
    pbb = draw.textbbox((0, 0), pill_text, font=pill_font)
    ptw, pth = pbb[2] - pbb[0], pbb[3] - pbb[1]
    pad_x = int(w * (0.032 if ratio == "9x16" else 0.018))
    pad_y = int(h * (0.008 if ratio == "9x16" else 0.011))
    pill_y = title_bottom + int(h * (0.022 if ratio == "9x16" else 0.026))
    pill_box = (
        w // 2 - ptw // 2 - pad_x,
        pill_y,
        w // 2 + ptw // 2 + pad_x,
        pill_y + pth + pad_y * 2,
    )
    pill_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill_layer)
    pd.rounded_rectangle(
        pill_box,
        radius=(pill_box[3] - pill_box[1]) // 2,
        fill=(14, 15, 22, 185),
        outline=(accent[0], accent[1], accent[2], 175),
        width=2,
    )
    canvas = Image.alpha_composite(canvas, pill_layer)
    draw = ImageDraw.Draw(canvas)
    draw.text(
        (w // 2 - ptw // 2 - pbb[0], pill_y + pad_y - pbb[1]),
        pill_text,
        font=pill_font,
        fill=(248, 242, 224, 245),
    )

    # 4. Full cast billing line at bottom (`ครบทุกคน`)
    if cast_names:
        clean_names = [nm.strip() for nm in cast_names if (nm or "").strip()]
        if clean_names:
            billing_font = _load_font(int(w * (0.023 if ratio == "9x16" else 0.0145)), "regular")
            billing_prefix = "นำแสดงโดย  "
            billing_full = billing_prefix + "  ·  ".join(clean_names)
            max_bill_w = int(w * (0.88 if ratio == "9x16" else 0.84))
            bill_lines = _wrap_text_to_width(draw, billing_full, billing_font, max_bill_w, max_lines=2)
            by = pill_box[3] + int(h * (0.022 if ratio == "9x16" else 0.026))
            for bl in bill_lines:
                bbb = draw.textbbox((0, 0), bl, font=billing_font)
                btw, bth = bbb[2] - bbb[0], bbb[3] - bbb[1]
                draw.text(
                    (w // 2 - btw // 2 - bbb[0], by - bbb[1]),
                    bl,
                    font=billing_font,
                    fill=(226, 222, 214, 220),
                )
                by += bth + int(h * 0.008)

    # Stamp sleek Drama Studio emblem watermark at top-right corner of cover
    is_wide = ratio == "16x9"
    wm_file = Path(__file__).resolve().parent.parent / "static" / "img" / "logo-watermark.png"
    if wm_file.is_file():
        try:
            with Image.open(wm_file) as wm_src:
                wm_img = wm_src.convert("RGBA")
                target_w = int(w * (0.24 if not is_wide else 0.16))
                scale = target_w / max(1, wm_img.width)
                target_h = max(1, int(wm_img.height * scale))
                wm_resized = wm_img.resize((target_w, target_h), Image.Resampling.LANCZOS)
                pad_x = int(w * 0.04)
                pad_y = int(h * (0.025 if not is_wide else 0.04))
                canvas.alpha_composite(wm_resized, (w - target_w - pad_x, pad_y))
        except Exception:
            pass

    return canvas


def _save_jpeg_atomic(image: Image.Image, dest: Path, quality: int = 93) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{os.getpid()}.{random.randint(1000, 9999)}.tmp.jpg")
    try:
        image.convert("RGB").save(tmp, format="JPEG", quality=quality, subsampling=0, optimize=True)
        os.replace(tmp, dest)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise
    return dest


def generate_series_covers(
    series: Any,
    *,
    api_key: str = "",
    use_ai_bg: bool = False,
    ratios: Sequence[str] = ("9x16", "16x9"),
    episode: Any | None = None,
) -> dict[str, Any]:
    """Generate theatrical 9:16 and/or 16:9 cinema covers for a series (or episode).

    Includes ALL cast members (`series.characters`) in a layered movie-poster pyramid
    with feathered blending, Prompt-Bold metallic typography, genre/episode pill, and
    full cast billing.
    """
    characters = list(getattr(series, "characters", None) or [])
    episodes = list(getattr(series, "episodes", None) or [])
    ep_count = len(episodes) if episodes else int(getattr(series, "episode_target", 0) or 0)
    title = str(getattr(series, "title", "") or "Untitled Drama").strip()
    genre = str(getattr(series, "genre", "drama") or "drama").strip()
    visual_style = str(getattr(series, "visual_style", "") or "").strip()
    synopsis = str(getattr(series, "synopsis", "") or "").strip()
    palette = _palette_for_genre(genre)

    ordered_cast = _order_cast_hierarchy(characters)
    cast_names = [str(getattr(c, "name", "") or "").strip() for c, _ in ordered_cast]

    episode_badge = ""
    if episode is not None:
        ep_num = getattr(episode, "episode_number", None)
        ep_title = str(getattr(episode, "title", "") or "").strip()
        if ep_num is not None and ep_title:
            episode_badge = f"EP.{ep_num}  ·  {ep_title[:38]}"
        elif ep_num is not None:
            episode_badge = f"EPISODE {ep_num}"

    outputs: dict[str, str] = {}
    ai_bg_used = False
    portrait_count = 0

    for raw_ratio in ratios:
        norm = "16x9" if str(raw_ratio).strip().lower() in ("16x9", "16:9", "landscape", "wide") else "9x16"
        w, h = COVER_SIZES[norm]

        backdrop: Image.Image | None = None
        if use_ai_bg and api_key:
            backdrop = _try_ai_backdrop(
                api_key=api_key,
                width=w,
                height=h,
                ratio=norm,
                genre=genre,
                visual_style=visual_style,
                synopsis=synopsis,
            )
            if backdrop is not None:
                ai_bg_used = True

        if backdrop is None:
            backdrop = _build_procedural_backdrop(w, h, palette, seed_key=f"{series.id}:{title}:{norm}")

        canvas, p_cnt = _composite_cast_pyramid(backdrop, int(series.id), characters, palette, norm)
        portrait_count = max(portrait_count, p_cnt)
        canvas = _apply_cinema_scrims_and_vignette(canvas, norm)
        canvas = _draw_editorial_typography(
            canvas,
            title=title,
            genre=genre,
            episode_count=ep_count,
            cast_names=cast_names,
            palette=palette,
            ratio=norm,
            episode_badge=episode_badge,
        )

        dest = (
            episode_cover_path(int(series.id), int(episode.id), norm)
            if episode is not None
            else series_cover_path(int(series.id), norm)
        )
        _save_jpeg_atomic(canvas, dest)
        try:
            from app.services.nas_storage import upload_file_async
            rel = dest.resolve().relative_to(settings.storage_path.resolve()).as_posix()
            upload_file_async(dest, rel)
        except Exception:
            pass
        outputs[norm] = str(dest)

    font_used = _resolve_font_path("bold")
    return {
        "ok": True,
        "series_id": int(series.id),
        "files": outputs,
        "cast_count": len(characters),
        "portrait_count": portrait_count,
        "ai_bg_used": ai_bg_used,
        "font": font_used.name if font_used else "default",
    }



# ---------------------------------------------------------------------------
# Automatic Episode Highlight Cover Engine (Prompt Font · 9:16 & 16:9)
# ---------------------------------------------------------------------------

_HIGHLIGHT_KEYWORDS = (
    "ตบ", "แค้น", "ทรยศ", "หักหลัง", "ความลับ", "หักมุม", "จูบ", "กอด",
    "ดาดฟ้า", "ประมูล", "พินัยกรรม", "ย้อนเวลา", "เซ็นซะ", "เปิดโปง", "ช็อก",
    "ตะลึง", "เลิฟซีน", "แสงเทียน", "คำสาบาน", "พินาศ", "บัลลังก์",
    "slap", "revenge", "betrayal", "kiss", "embrace", "cliffhanger", "rooftop",
)


def get_episode_cover_status(series_id: int, episode_id: int) -> dict[str, Any]:
    """Return existence & cache-busted URLs for an episode's 9:16 and 16:9 covers (local or NAS)."""
    from app.services.nas_storage import has_nas_file

    root = settings.storage_path.resolve()
    p9 = episode_cover_path(series_id, episode_id, "9x16")
    p16 = episode_cover_path(series_id, episode_id, "16x9")
    rel9 = p9.resolve().relative_to(root).as_posix()
    rel16 = p16.resolve().relative_to(root).as_posix()
    m9 = has_nas_file(rel9)
    m16 = has_nas_file(rel16)
    has_9 = (p9.is_file() and p9.stat().st_size > 1024) or bool(m9)
    has_16 = (p16.is_file() and p16.stat().st_size > 1024) or bool(m16)
    ver = 0
    if p9.is_file():
        ver = max(ver, int(p9.stat().st_mtime))
    elif m9:
        ver = max(ver, int(float(m9.get("mtime") or 1)))
    if p16.is_file():
        ver = max(ver, int(p16.stat().st_mtime))
    elif m16:
        ver = max(ver, int(float(m16.get("mtime") or 1)))
    return {
        "has_9x16": has_9,
        "has_16x9": has_16,
        "has_any": has_9 or has_16,
        "version": ver or 1,
        "url_9x16": f"/media/{rel9}?v={ver or 1}" if has_9 else "",
        "thumb_9x16": f"/media/{rel9}?w=360&v={ver or 1}" if has_9 else "",
        "url_16x9": f"/media/{rel16}?v={ver or 1}" if has_16 else "",
        "thumb_16x9": f"/media/{rel16}?w=360&v={ver or 1}" if has_16 else "",
    }


def _score_highlight_scene(scene: Any, idx: int, total: int) -> int:
    txt = f"{getattr(scene, 'dialogue_text', '') or ''} {getattr(scene, 'visual_prompt', '') or ''}".lower()
    score = 0
    for kw in _HIGHLIGHT_KEYWORDS:
        if kw in txt:
            score += 3
    # Prefer climax / hook scenes (opening hook or final third)
    if idx == 0:
        score += 4
    elif total > 3 and idx >= int(total * 0.65):
        score += 5
    if getattr(scene, "clip_path", None):
        score += 2
    if getattr(scene, "speaker_character_id", None):
        score += 2
    return score


def _extract_video_highlight_frame(video_path: Path) -> Image.Image | None:
    """Extract a sharp representative frame (~35% into clip) via FFmpeg."""
    import subprocess
    import tempfile
    from app.services.ffmpeg_composer import ffmpeg_path, probe_duration

    if not video_path.is_file():
        return None
    dur = max(1.0, probe_duration(video_path))
    ts = max(0.3, min(dur - 0.3, dur * 0.35))
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
        tmp_jpg = Path(tf.name)
    try:
        cmd = [
            ffmpeg_path(), "-y",
            "-ss", f"{ts:.2f}",
            "-i", str(video_path),
            "-frames:v", "1",
            "-q:v", "2",
            str(tmp_jpg),
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=False)
        if tmp_jpg.is_file() and tmp_jpg.stat().st_size > 2048:
            with Image.open(tmp_jpg) as im:
                return im.convert("RGB").copy()
    except Exception:
        return None
    finally:
        tmp_jpg.unlink(missing_ok=True)
    return None


def _pick_episode_highlight_image(series: Any, episode: Any) -> tuple[Image.Image | None, str, Any | None]:
    """Pick the best highlight image for an episode:
    1) Extracted frame from the highest-drama rendered scene clip
    2) Highest-drama generated Storyboard keyframe
    3) Scene-matched Character Multi-Ref portrait (26-slot pack, NAS-aware)
    Returns `(PIL.Image | None, source_tag, chosen_scene)`.
    """
    from app.services.character_sheet import select_best_character_ref
    from app.services.nas_storage import ensure_local_file, has_nas_file

    root = settings.storage_path.resolve()
    series_id = int(getattr(series, "id", 0) or 0)
    episode_id = int(getattr(episode, "id", 0) or 0)
    scenes = sorted(list(getattr(episode, "scenes", None) or []), key=lambda s: int(getattr(s, "scene_order", 0) or 0))
    total = len(scenes)
    ranked = sorted(
        [(idx, sc, _score_highlight_scene(sc, idx, total)) for idx, sc in enumerate(scenes)],
        key=lambda t: (-t[2], t[0]),
    )
    ep_folder = settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id)

    # Priority 1: Real rendered scene video clip frame
    for _idx, sc, _score in ranked:
        cp_str = getattr(sc, "clip_path", None)
        if not cp_str:
            continue
        cp = Path(cp_str)
        if not cp.is_file():
            try:
                rel_cp = cp.resolve().relative_to(root).as_posix()
                if has_nas_file(rel_cp):
                    ensure_local_file(rel_cp, cp)
            except Exception:
                pass
        if cp.is_file():
            frame = _extract_video_highlight_frame(cp)
            if frame is not None:
                return frame, f"clip:scene_{sc.id}", sc

    # Priority 2: Generated Storyboard keyframe
    for _idx, sc, _score in ranked:
        sb = ep_folder / f"storyboard_scene_{sc.id}.png"
        if not sb.is_file():
            try:
                rel_sb = sb.resolve().relative_to(root).as_posix()
                if has_nas_file(rel_sb):
                    ensure_local_file(rel_sb, sb)
            except Exception:
                pass
        if sb.is_file():
            try:
                with Image.open(sb) as im:
                    return im.convert("RGB").copy(), f"storyboard:scene_{sc.id}", sc
            except Exception:
                pass

    # Priority 3: Character 26-slot Multi-Ref photo matching the highlight scene's mood & wardrobe
    chars = list(getattr(series, "characters", None) or [])
    chars_by_id = {int(c.id): c for c in chars if getattr(c, "id", None)}
    for _idx, sc, _score in ranked:
        cid = getattr(sc, "speaker_character_id", None)
        ch = chars_by_id.get(int(cid)) if cid else (chars[0] if chars else None)
        if ch is None:
            continue
        fb = Path(ch.reference_image_path) if getattr(ch, "reference_image_path", None) else None
        best_p, slot = select_best_character_ref(
            series_id,
            int(ch.id),
            visual_prompt=f"{getattr(sc, 'visual_prompt', '') or ''} {getattr(sc, 'dialogue_text', '') or ''}",
            camera=str(getattr(sc, "camera_movement", "") or ""),
            fallback_path=fb,
        )
        if best_p is not None and best_p.is_file():
            try:
                with Image.open(best_p) as im:
                    return im.convert("RGB").copy(), f"cast:{ch.name}:{slot}", sc
            except Exception:
                pass

    # Priority 4: Any protagonist portrait
    if chars:
        ch = chars[0]
        fb = Path(ch.reference_image_path) if getattr(ch, "reference_image_path", None) else None
        best_p, slot = select_best_character_ref(series_id, int(ch.id), fallback_path=fb)
        if best_p is not None and best_p.is_file():
            try:
                with Image.open(best_p) as im:
                    return im.convert("RGB").copy(), f"cast:{ch.name}:{slot}", (scenes[0] if scenes else None)
            except Exception:
                pass

    return None, "procedural", (scenes[0] if scenes else None)


def _wrap_prompt_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int, max_lines: int = 2) -> list[str]:
    clean = " ".join((text or "").replace("\n", " ").split()).strip()
    if not clean:
        return []
    lines: list[str] = []
    cur = ""
    # Thai-safe wrapping: try space tokens first, fallback to character split when a token exceeds max_width
    tokens = clean.split(" ")
    for tok in tokens:
        cand = f"{cur} {tok}".strip() if cur else tok
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
                if len(lines) >= max_lines:
                    break
                cur = ""
            if draw.textlength(tok, font=font) <= max_width:
                cur = tok
            else:
                buf = ""
                for ch in tok:
                    if draw.textlength(buf + ch, font=font) <= max_width:
                        buf += ch
                    else:
                        if buf:
                            lines.append(buf)
                            if len(lines) >= max_lines:
                                buf = ""
                                break
                        buf = ch
                cur = buf
        if len(lines) >= max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    # Ellipsize last line if truncated
    joined = "".join(lines)
    if len(joined) + 3 < len(clean.replace(" ", "")) and lines:
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        lines[-1] = (last.rstrip() + "…") if last else "…"
    return lines[:max_lines]


def _render_episode_cover_canvas(
    highlight_img: Image.Image | None,
    *,
    series_title: str,
    episode_number: int,
    episode_title: str,
    hook_line: str,
    genre: str,
    ratio: str,
    series_id: int,
    include_watermark: bool = False,
) -> Image.Image:
    is_wide = ratio == "16x9"
    w, h = COVER_SIZES[ratio]
    palette = _palette_for_genre(genre)
    accent_gold = palette[3]
    accent_crimson = palette[4]

    if highlight_img is not None:
        bg = ImageOps.fit(
            highlight_img.convert("RGB"),
            (w, h),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.22),
        )
        # Subtle cinema grade: slightly deeper contrast & rich film warmth
        bg = ImageEnhance.Contrast(bg).enhance(1.10)
        bg = ImageEnhance.Color(bg).enhance(1.08)
        bg = ImageEnhance.Sharpness(bg).enhance(1.12)
        canvas = bg.convert("RGBA")
    else:
        canvas = _build_procedural_backdrop(w, h, palette, seed_key=f"ep:{series_id}:{episode_number}:{ratio}").convert("RGBA")

    # Cinema scrim overlay (top vignette for EP badge + deep bottom gradient for Prompt typography)
    scrim = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    top_h = int(h * (0.24 if not is_wide else 0.28))
    for y in range(top_h):
        a = int(175 * ((1.0 - y / max(1, top_h)) ** 1.5))
        sd.line([(0, y), (w, y)], fill=(6, 7, 12, a))
    bot_start = int(h * (0.48 if not is_wide else 0.44))
    bot_span = max(1, h - bot_start)
    for y in range(bot_start, h):
        t = (y - bot_start) / bot_span
        a = int(242 * (t ** 1.35))
        sd.line([(0, y), (w, y)], fill=(6, 7, 12, a))
    canvas = Image.alpha_composite(canvas, scrim)

    draw = ImageDraw.Draw(canvas)
    pad_x = int(w * (0.055 if not is_wide else 0.045))
    pad_y = int(h * (0.036 if not is_wide else 0.05))

    # 1. Hero Episode Number Badge ("ตอนที่ X" in Prompt-Bold gold-obsidian glass pill)
    ep_badge_text = f"ตอนที่ {episode_number}"
    ep_sub_text = f"EP.{episode_number:02d}"
    f_badge_main = _load_font(int(w * (0.068 if not is_wide else 0.044)), "bold")
    f_badge_sub = _load_font(int(w * (0.028 if not is_wide else 0.018)), "semibold")

    bw_main = int(draw.textlength(ep_badge_text, font=f_badge_main))
    bw_sub = int(draw.textlength(ep_sub_text, font=f_badge_sub))
    pill_pad_x = int(w * (0.036 if not is_wide else 0.022))
    pill_pad_y = int(h * (0.014 if not is_wide else 0.018))
    pill_w = bw_main + bw_sub + pill_pad_x * 2 + int(w * 0.022)
    pill_h = int(w * (0.095 if not is_wide else 0.062)) + pill_pad_y
    px0, py0 = pad_x, pad_y
    px1, py1 = px0 + pill_w, py0 + pill_h

    badge_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bd = ImageDraw.Draw(badge_layer)
    bd.rounded_rectangle(
        [px0, py0, px1, py1],
        radius=int(pill_h * 0.28),
        fill=(12, 13, 18, 220),
        outline=(*accent_gold, 245),
        width=max(3, int(w * 0.003)),
    )
    # Left crimson-gold accent bar inside pill
    bar_w = max(8, int(w * 0.008))
    bd.rounded_rectangle(
        [px0 + 8, py0 + 10, px0 + 8 + bar_w, py1 - 10],
        radius=4,
        fill=(*accent_gold, 255),
    )
    canvas = Image.alpha_composite(canvas, badge_layer)
    draw = ImageDraw.Draw(canvas)

    tx_badge = px0 + 8 + bar_w + int(pill_pad_x * 0.65)
    ty_badge = py0 + int((pill_h - int(w * (0.072 if not is_wide else 0.046))) * 0.34)
    draw.text((tx_badge + 2, ty_badge + 3), ep_badge_text, font=f_badge_main, fill=(0, 0, 0, 200))
    draw.text((tx_badge, ty_badge), ep_badge_text, font=f_badge_main, fill=(252, 224, 146, 255))

    tx_sub = tx_badge + bw_main + int(w * 0.016)
    ty_sub = py0 + int((pill_h - int(w * (0.032 if not is_wide else 0.02))) * 0.46)
    draw.text((tx_sub, ty_sub), ep_sub_text, font=f_badge_sub, fill=(226, 232, 240, 230))

    # 2. Channel / Drama Studio Watermark top-right (disabled by default to avoid double-logo collision in video intro)
    if include_watermark:
        wm_file = settings.storage_path / f"series_{series_id}" / "channel_logo.png"
        if not wm_file.is_file():
            wm_file = Path(__file__).resolve().parent.parent / "static" / "img" / "logo-watermark.png"
        if wm_file.is_file():
            try:
                with Image.open(wm_file) as wm_src:
                    wm_img = wm_src.convert("RGBA")
                    target_w = int(w * (0.22 if not is_wide else 0.14))
                    scale = target_w / max(1, wm_img.width)
                    target_h = max(1, int(wm_img.height * scale))
                    wm_resized = wm_img.resize((target_w, target_h), Image.Resampling.LANCZOS)
                    canvas.alpha_composite(wm_resized, (w - target_w - pad_x, pad_y))
                    draw = ImageDraw.Draw(canvas)
            except Exception:
                pass

    # 3. Bottom Editorial Typography (Series eyebrow + Episode Title + Highlight Hook in Prompt Font)
    max_text_w = w - pad_x * 2
    f_series = _load_font(int(w * (0.030 if not is_wide else 0.020)), "semibold")
    f_title = _load_font(int(w * (0.064 if not is_wide else 0.045)), "bold")
    f_hook = _load_font(int(w * (0.031 if not is_wide else 0.021)), "regular")

    # Strip redundant "ตอนที่ X:" prefix from episode_title since we have the hero EP badge!
    clean_ep_title = episode_title.strip()
    import re as _re
    clean_ep_title = _re.sub(r"^(ตอนที่\s*\d+\s*[:：\-·]?\s*|EP\.?\s*\d+\s*[:：\-·]?\s*)", "", clean_ep_title, flags=_re.IGNORECASE).strip() or episode_title.strip()

    title_lines = _wrap_prompt_text(draw, clean_ep_title, f_title, max_text_w, max_lines=2)
    hook_lines = _wrap_prompt_text(draw, hook_line, f_hook, max_text_w, max_lines=2) if hook_line else []

    lh_title = int(w * (0.080 if not is_wide else 0.056))
    lh_hook = int(w * (0.043 if not is_wide else 0.029))
    lh_series = int(w * (0.044 if not is_wide else 0.029))
    bottom_margin = int(h * (0.055 if not is_wide else 0.065))

    block_h = lh_series + 10 + len(title_lines) * lh_title + (18 + len(hook_lines) * lh_hook if hook_lines else 0)
    cur_y = h - bottom_margin - block_h

    # Series eyebrow + gold accent line
    series_line = _wrap_prompt_text(draw, series_title, f_series, max_text_w, max_lines=1)
    if series_line:
        draw.text((pad_x + 2, cur_y + 2), series_line[0], font=f_series, fill=(0, 0, 0, 210))
        draw.text((pad_x, cur_y), series_line[0], font=f_series, fill=(*accent_gold, 255))
    cur_y += lh_series + 6

    # Gold divider accent bar
    draw.rounded_rectangle(
        [pad_x, cur_y, pad_x + int(w * (0.14 if not is_wide else 0.09)), cur_y + 5],
        radius=3,
        fill=(*accent_gold, 240),
    )
    cur_y += 14

    # Episode Title (Prompt-Bold crisp ivory-white with cinematic drop shadow)
    for line in title_lines:
        draw.text((pad_x + 3, cur_y + 4), line, font=f_title, fill=(0, 0, 0, 230))
        draw.text((pad_x, cur_y), line, font=f_title, fill=(255, 252, 244, 255))
        cur_y += lh_title

    # Highlight quote / cliffhanger hook
    if hook_lines:
        cur_y += 10
        for line in hook_lines:
            draw.text((pad_x + 2, cur_y + 2), line, font=f_hook, fill=(0, 0, 0, 220))
            draw.text((pad_x, cur_y), line, font=f_hook, fill=(226, 232, 240, 238))
            cur_y += lh_hook

    # Subtle outer gold cinema hairline frame
    draw.rectangle([10, 10, w - 11, h - 11], outline=(*accent_gold, 65), width=2)
    return canvas


def generate_episode_cover(
    series: Any,
    episode: Any,
    *,
    ratios: Sequence[str] = ("9x16", "16x9"),
    include_watermark: bool = False,
) -> dict[str, Any]:
    """Automatically generate 9:16 and 16:9 Episode Highlight Covers using Prompt font and offload to NAS."""
    from app.services.nas_storage import upload_file_async

    series_id = int(getattr(series, "id", 0) or 0)
    episode_id = int(getattr(episode, "id", 0) or 0)
    ep_num = int(getattr(episode, "episode_number", 1) or 1)
    series_title = str(getattr(series, "title", "") or "Drama Studio").strip()
    ep_title = str(getattr(episode, "title", "") or f"ตอนที่ {ep_num}").strip()
    genre = str(getattr(series, "genre", "drama") or "drama").strip()

    highlight_img, source_tag, chosen_scene = _pick_episode_highlight_image(series, episode)

    hook_line = str(getattr(episode, "cliffhanger_hook", "") or "").strip()
    if not hook_line and chosen_scene is not None:
        raw_dlg = str(getattr(chosen_scene, "dialogue_text", "") or "").strip()
        import re as _re
        raw_dlg = _re.sub(r"\[[^\]]+\]", "", raw_dlg).strip()
        if ":" in raw_dlg:
            raw_dlg = raw_dlg.split(":", 1)[1].strip()
        hook_line = raw_dlg[:90]

    root = settings.storage_path.resolve()
    outputs: dict[str, str] = {}
    for raw_ratio in ratios:
        norm = "16x9" if str(raw_ratio).strip().lower() in ("16x9", "16:9", "landscape", "wide") else "9x16"
        canvas = _render_episode_cover_canvas(
            highlight_img,
            series_title=series_title,
            episode_number=ep_num,
            episode_title=ep_title,
            hook_line=hook_line,
            genre=genre,
            ratio=norm,
            series_id=series_id,
            include_watermark=include_watermark,
        )
        dest = episode_cover_path(series_id, episode_id, norm)
        _save_jpeg_atomic(canvas, dest)
        try:
            rel = dest.resolve().relative_to(root).as_posix()
            upload_file_async(dest, rel)
        except Exception:
            pass
        outputs[norm] = str(dest)

    font_used = _resolve_font_path("bold")
    return {
        "ok": True,
        "series_id": series_id,
        "episode_id": episode_id,
        "episode_number": ep_num,
        "source": source_tag,
        "files": outputs,
        "font": font_used.name if font_used else "default",
    }
