from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.config import settings


def _font(size: int) -> ImageFont.ImageFont:
    path = settings.font_path
    if path.exists():
        return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


CHARACTER_REF_SLOTS: dict[str, str] = {
    "front_neutral": "หน้าตรง (หลัก)",
    "profile_side": "หันข้าง 45°/90°",
    "full_body": "เต็มตัว (เห็นชุด)",
    "expr_angry": "โกรธ / ตึงเครียด",
    "expr_sad": "เศร้า / อ่อนโยน",
    "outfit_alt": "ชุดกาล่า / งานพิเศษ",
    "outfit_casual": "ชุดลำรอง / คาเฟ่-อยู่บ้าน",
    "outfit_office": "ชุดทำงาน / ประชุมบอร์ด",
    "outfit_luxury_day": "ชุดหรูกลางวัน / รีสอร์ต",
    "outfit_evening_glam": "ชุดราตรีหรู / ดินเนอร์ VIP",
    "outfit_sleepwear": "ชุดนอนซาติน / ห้องนอน",
    "outfit_action_rain": "ชุดโค้ท / กลางคืน-ฝนตก",
}

WARDROBE_SLOT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("มุมกล้อง & อารมณ์ (6)", ("front_neutral", "profile_side", "full_body", "expr_angry", "expr_sad", "outfit_alt")),
    ("คลังเสื้อผ้าหลายวัน / Multi-Day Wardrobe (6)", ("outfit_casual", "outfit_office", "outfit_luxury_day", "outfit_evening_glam", "outfit_sleepwear", "outfit_action_rain")),
)

SLOT_GENERATION_PROMPTS: dict[str, tuple[str, str]] = {
    # slot -> (female_prompt_template, male_prompt_template)
    "profile_side": (
        "Three-quarter 45-degree side profile luxury beauty portrait of the EXACT same woman from the reference image, identical face, eyes, hair, and outfit, graceful turn over shoulder, warm golden-hour luxury interior lighting, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Three-quarter 45-degree side profile cinematic portrait of the EXACT same man from the reference image, identical face, jawline, hair, and suit, sharp composed side glance, warm golden-hour luxury interior lighting, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "full_body": (
        "Full-body standing editorial fashion shot from head to toe of the EXACT same woman from the reference image, identical face and hair, showing curvy hourglass S-curve silhouette and sleek stiletto heels in warm golden-hour teakwood and marble luxury hotel corridor, 50mm f/1.8, photorealistic live-action, zero text",
        "Full-body standing editorial shot from head to toe of the EXACT same man from the reference image, identical face and hair, tall broad-shouldered build in bespoke 3-piece luxury suit and leather dress shoes, warm golden-hour luxury hotel corridor, 50mm f/1.8, photorealistic live-action, zero text",
    ),
    "expr_angry": (
        "Intense dramatic medium close-up portrait of the EXACT same woman from the reference image, identical face and hair, fierce cold anger, furrowed brows, piercing glare, tense jaw, warm golden-hour penthouse lighting, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
        "Intense dramatic medium close-up portrait of the EXACT same man from the reference image, identical face and hair, fierce cold anger, furrowed brows, sharp intense glare, clenched jaw, warm golden-hour penthouse lighting, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
    ),
    "expr_sad": (
        "Emotional vulnerable medium close-up portrait of the EXACT same woman from the reference image, identical face and hair, glistening teary eyes, gentle sorrowful expression, soft warm window light, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Emotional vulnerable medium close-up portrait of the EXACT same man from the reference image, identical face and hair, glistening eyes, restrained heartbreak and quiet sorrow, soft warm window light, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_alt": (
        "Glamorous high-fashion evening gala portrait of the EXACT same woman from the reference image, identical face and hair, curvy hourglass S-curve figure wearing a fitted midnight-black silk off-shoulder evening gown with diamond necklace, warm champagne chandelier ballroom lighting, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
        "Glamorous evening gala portrait of the EXACT same man from the reference image, identical face and hair, wearing a bespoke black velvet luxury tuxedo with silk lapel and bow tie, warm champagne chandelier ballroom lighting, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
    ),
    "outfit_casual": (
        "Chic quiet-luxury daytime casual portrait of the EXACT same woman from the reference image, identical face and glossy wavy hair, curvy hourglass S-curve figure wearing a flattering fitted ribbed ivory knit cardigan top showing slender waist with high-waisted tailored denim skirt and delicate gold jewelry, bright sunlit luxury cafe terrace, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
        "Chic quiet-luxury daytime casual portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall athletic build wearing a fitted soft cream cashmere knit sweater over crisp white tee and tailored dark trousers with luxury watch, bright sunlit modern cafe lounge, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
    ),
    "outfit_office": (
        "Sharp executive CEO portrait of the EXACT same woman from the reference image, identical face and hair, curvy hourglass S-curve figure wearing a tailored luxury white-and-gold pearl-button tweed power blazer over a fitted champagne silk camisole and sleek pencil skirt, sunlit glass high-rise executive office, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
        "Sharp executive CEO portrait of the EXACT same man from the reference image, identical face and hair, broad shoulders wearing a sleek dark slate tailored blazer over crisp open-collar white dress shirt (no tie, modern billionaire look) with luxury steel watch, sunlit glass high-rise executive boardroom, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
    ),
    "outfit_luxury_day": (
        "High-fashion daytime luxury resort portrait of the EXACT same woman from the reference image, identical face and hair, curvy hourglass S-curve figure wearing a flattering body-skimming pastel-champagne silk wrap sundress with slender defined waist, designer leather handbag, sunlit tropical luxury villa terrace with teakwood and marble, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "High-fashion daytime luxury resort portrait of the EXACT same man from the reference image, identical face and hair, tall lean build wearing a crisp tailored ivory-beige linen summer blazer over a fitted charcoal silk knit polo shirt, sunlit luxury resort villa terrace with warm teakwood and pool bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_evening_glam": (
        "Ultra-glamorous VIP rooftop dinner portrait of the EXACT same woman from the reference image, identical face and hair, curvy hourglass S-curve figure wearing a dazzling fitted emerald-jade silk-satin sweetheart evening dress with diamond drop earrings, warm golden city skyline evening bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Ultra-glamorous VIP rooftop dinner portrait of the EXACT same man from the reference image, identical face and hair, wearing a sharp bespoke obsidian-black evening dinner jacket over a sleek black silk button-down shirt with subtle gold lapel pin, warm golden city skyline evening bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_sleepwear": (
        "Tasteful luxury morning bedroom portrait of the EXACT same woman from the reference image, identical face and soft loose wavy hair, wearing an elegant belted champagne-blush silk satin wrap robe over matching luxury silk loungewear, soft morning golden sunlight streaming through sheer curtains in a luxury penthouse bedroom, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Tasteful luxury morning bedroom portrait of the EXACT same man from the reference image, identical face and softly tousled dark hair, wearing a crisp dark navy-blue piped silk-cotton luxury loungewear shirt, soft morning golden sunlight streaming through sheer curtains in a luxury penthouse suite, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_action_rain": (
        "Dramatic rainy-night confrontation portrait of the EXACT same woman from the reference image, identical face and windswept dark hair, wearing a sleek belted luxury camel-beige wool trench coat over a fitted black dress, realistic night rain droplets and practical Bangkok city lights bokeh, 85mm f/1.4, photorealistic live-action, zero text",
        "Dramatic rainy-night confrontation portrait of the EXACT same man from the reference image, identical face and damp dark hair, wearing a sharp tailored long black wool overcoat over a fitted black turtleneck, realistic night rain droplets and practical Bangkok city lights bokeh, 85mm f/1.4, photorealistic live-action, zero text",
    ),
}


def portrait_path_for(series_id: int, character_id: int) -> Path:
    """Dedicated filename for user-uploaded real portraits (never overwritten by wireframe sheet)."""
    return settings.storage_path / f"series_{series_id}" / "characters" / f"{character_id}_portrait.png"


def character_ref_dir(series_id: int, character_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "characters" / f"{character_id}_refs"


def save_character_ref_slot(raw: bytes, series_id: int, character_id: int, slot: str) -> Path:
    """Validate and save one angle/mood reference image into the character's Visual Pack."""
    import io
    from PIL import ImageOps

    if slot not in CHARACTER_REF_SLOTS:
        raise ValueError("Invalid reference slot")
    if not raw or len(raw) > 15 * 1024 * 1024:
        raise ValueError("ไฟล์รูปต้องมีขนาดไม่เกิน 15 MB")
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im = ImageOps.fit(im, (720, 960), method=Image.Resampling.LANCZOS, centering=(0.5, 0.2))
        dest = character_ref_dir(series_id, character_id) / f"{slot}.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        im.save(dest, "PNG", optimize=True)
        if slot == "front_neutral":
            main_p = portrait_path_for(series_id, character_id)
            main_p.parent.mkdir(parents=True, exist_ok=True)
            im.save(main_p, "PNG", optimize=True)
    return dest


def delete_character_ref_slot(series_id: int, character_id: int, slot: str) -> bool:
    if slot not in CHARACTER_REF_SLOTS:
        return False
    p = character_ref_dir(series_id, character_id) / f"{slot}.png"
    if p.is_file():
        p.unlink(missing_ok=True)
        return True
    return False


def list_character_refs(series_id: int, character_id: int) -> dict[str, dict[str, object]]:
    """Return uploaded slots for a character with cache-busted /media URLs."""
    rdir = character_ref_dir(series_id, character_id)
    root = settings.storage_path.resolve()
    out: dict[str, dict[str, object]] = {}
    for slot in CHARACTER_REF_SLOTS:
        p = rdir / f"{slot}.png"
        if p.is_file():
            try:
                st = p.stat()
                rel = p.resolve().relative_to(root).as_posix()
                out[slot] = {"path": str(p), "url": f"/media/{rel}?v={int(st.st_mtime)}", "mtime": int(st.st_mtime)}
            except Exception:
                continue
    return out


def select_best_character_ref(
    series_id: int,
    character_id: int | None,
    *,
    visual_prompt: str = "",
    camera: str = "",
    emotion: str = "",
    fallback_path: Path | None = None,
    preferred_slot: str = "",
) -> tuple[Path | None, str]:
    """Smart Auto-Selector: pick the best matching angle/mood image from the character's Visual Pack."""
    if not character_id:
        return (fallback_path if is_real_portrait(fallback_path) else None), ""
    rdir = character_ref_dir(series_id, character_id)
    if preferred_slot and preferred_slot in CHARACTER_REF_SLOTS:
        cand = rdir / f"{preferred_slot}.png"
        if cand.is_file():
            return cand, preferred_slot

    hay = f"{visual_prompt} {camera}".lower()
    emo = (emotion or "").lower()
    order: list[str] = []
    # 1. Context-aware Multi-Day Wardrobe matching (so characters naturally wear appropriate outfits per scene!)
    if any(k in hay for k in ("bedroom", "waking up", "wake up", "morning bed", "pajama", "robe", "ห้องนอน", "ตื่นนอน", "ลืมตาตื่น", "เตียง")):
        order.append("outfit_sleepwear")
    if any(k in hay for k in ("rooftop", "rain", "storm", "airport", "rainy", "trench coat", "overcoat", "ดาดฟ้า", "ฝนตก", "สนามบิน", "พายุ")):
        order.append("outfit_action_rain")
    if any(k in hay for k in ("boardroom", "office", "meeting", "conference", "contract", "company", "hq", "ห้องประชุม", "ออฟฟิศ", "บริษัท", "เซ็นสัญญา")):
        order.append("outfit_office")
    if any(k in hay for k in ("vip dinner", "rooftop dinner", "auction", "charity", "red carpet", "ดินเนอร์", "ประมูล", "งานราตรี")):
        order.append("outfit_evening_glam")
    if any(k in hay for k in ("gala", "ballroom", "evening gown", "banquet", "party", "งานเลี้ยง", "กาล่า", "ชุดราตรี", "งานหมั้น")):
        order.extend(["outfit_alt", "outfit_evening_glam"])
    if any(k in hay for k in ("resort", "villa", "yacht", "boutique", "shopping", "lobby", "รีสอร์ต", "วิลล่า", "ยอชต์", "ช้อปปิ้ง")):
        order.append("outfit_luxury_day")
    if any(k in hay for k in ("cafe", "coffee", "casual", "living room", "home", "park", "คาเฟ่", "ร้านกาแฟ", "อยู่บ้าน", "วันหยุด", "ลำรอง")):
        order.append("outfit_casual")
    # 2. Framing & Emotion matching
    if any(k in hay for k in ("wide shot", "full body", "walking", "entering", "establishing", "เต็มตัว", "เดิน")):
        order.append("full_body")
    if any(k in hay for k in ("side-profile", "profile", "over-the-shoulder", "looking away", "หันข้าง")):
        order.append("profile_side")
    if emo in {"angry", "tense", "revenge"} or any(k in hay for k in ("angry", "furious", "glare", "โกรธ", "แค้น")):
        order.append("expr_angry")
    if emo in {"sad", "romantic"} or any(k in hay for k in ("cry", "tears", "sad", "tender", "เศร้า", "ร้องไห้")):
        order.append("expr_sad")
    order.extend([
        "front_neutral", "outfit_office", "outfit_luxury_day", "outfit_casual",
        "outfit_evening_glam", "outfit_alt", "outfit_action_rain", "outfit_sleepwear",
        "profile_side", "full_body", "expr_angry", "expr_sad",
    ])

    for slot in order:
        cand = rdir / f"{slot}.png"
        if cand.is_file():
            return cand, slot
    if is_real_portrait(fallback_path):
        return fallback_path, "portrait"
    return None, ""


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
