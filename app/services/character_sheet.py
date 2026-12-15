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
    "back_over_shoulder": "หันหลังเหลียวมอง",
    "expr_happy": "ยิ้มสวย / อ่อนหวาน",
    "expr_smirk": "ยิ้มมุมปาก / เหนือกว่า",
    "expr_angry": "โกรธ / ตึงเครียด",
    "expr_sad": "เศร้า / อ่อนโยน",
    "expr_shocked": "ตกใจ / ช็อก",
    "expr_romantic_gaze": "สายตาหวาน / โรแมนติกใกล้ชิด",
    "outfit_alt": "ชุดกาล่า / งานพิเศษ",
    "outfit_casual": "ชุดลำรอง / คาเฟ่-อยู่บ้าน",
    "outfit_office": "ชุดทำงาน / ประชุมบอร์ด",
    "outfit_luxury_day": "ชุดหรูกลางวัน / รีสอร์ต",
    "outfit_evening_glam": "ชุดราตรีหรู / ดินเนอร์ VIP",
    "outfit_sleepwear": "ชุดนอนซาติน / ห้องนอน",
    "outfit_action_rain": "ชุดโค้ท / กลางคืน-ฝนตก",
    "outfit_yacht": "ชุดยอชต์ / ริมทะเลหรู",
    "outfit_cocktail_red": "ชุดค็อกเทลแดง / งานเปิดตัว",
    "outfit_sport_lux": "ชุดสปอร์ตหรู / พิลาทิส-กอล์ฟ",
    "outfit_winter_chic": "ชุดกันหนาวหรู / ต่างประเทศ",
    "outfit_bridal_engagement": "ชุดงานหมั้น / ชุดขาวหรู",
    "outfit_traditional_lux": "ชุดไทยร่วมสมัย / งานพิธี",
    "outfit_street_chic": "ชุดสตรีทไฮเอนด์ / ช้อปปิ้ง",
    "outfit_club_vip": "ชุดปาร์ตี้ VIP / เลานจ์กลางคืน",
    "outfit_romantic_silk": "ชุดไหมซาตินโรแมนติก / คืนหวาน",
}

WARDROBE_SLOT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "มุมกล้อง & อารมณ์ (10)",
        (
            "front_neutral",
            "profile_side",
            "full_body",
            "back_over_shoulder",
            "expr_happy",
            "expr_smirk",
            "expr_angry",
            "expr_sad",
            "expr_shocked",
            "expr_romantic_gaze",
        ),
    ),
    (
        "คลังเสื้อผ้าหลายวัน / Multi-Day Wardrobe (16)",
        (
            "outfit_office",
            "outfit_casual",
            "outfit_luxury_day",
            "outfit_evening_glam",
            "outfit_alt",
            "outfit_cocktail_red",
            "outfit_club_vip",
            "outfit_romantic_silk",
            "outfit_yacht",
            "outfit_sport_lux",
            "outfit_street_chic",
            "outfit_winter_chic",
            "outfit_bridal_engagement",
            "outfit_traditional_lux",
            "outfit_sleepwear",
            "outfit_action_rain",
        ),
    ),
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
    "back_over_shoulder": (
        "Cinematic over-the-shoulder three-quarter back view portrait of the EXACT same woman from the reference image, identical face and glossy long wavy hair, turning her head gracefully to glance back at the camera with poised allure, curvy hourglass S-curve silhouette in a sleek tailored dress, warm golden-hour luxury penthouse corridor, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Cinematic over-the-shoulder three-quarter back view portrait of the EXACT same man from the reference image, identical face, sharp jawline, and styled dark hair, tall broad-shouldered C-Drama male lead turning back over his tailored suit shoulder with a magnetic composed gaze, warm golden-hour luxury corridor, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "expr_happy": (
        "Radiant heartwarming medium close-up portrait of the EXACT same woman from the reference image, identical face, sparkling eyes, and glossy hair, genuine sweet graceful smile, soft luminous East-Asian beauty, warm golden-hour sunlight in a luxury penthouse lounge, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Warm charismatic medium close-up portrait of the EXACT same man from the reference image, identical face and styled dark hair, handsome C-Drama/K-Drama male lead with a gentle genuine affectionate smile and soft eyes, warm golden-hour sunlight in a modern luxury suite, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "expr_smirk": (
        "Confident high-status medium close-up portrait of the EXACT same woman from the reference image, identical face, eyes, and glossy hair, subtle poised victorious smirk, slightly raised brow, cool effortless dominance, dramatic golden-hour luxury penthouse lighting, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Confident billionaire CEO medium close-up portrait of the EXACT same man from the reference image, identical face, sharp jawline, and styled dark hair, subtle charismatic knowing smirk, cool composed superiority, dramatic golden-hour penthouse lighting, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "expr_angry": (
        "Intense dramatic medium close-up portrait of the EXACT same woman from the reference image, identical face and hair, fierce cold anger, furrowed brows, piercing glare, tense jaw, warm golden-hour penthouse lighting, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
        "Intense dramatic medium close-up portrait of the EXACT same man from the reference image, identical face and hair, fierce cold anger, furrowed brows, sharp intense glare, clenched jaw, warm golden-hour penthouse lighting, 85mm f/1.4 bokeh, photorealistic live-action, zero text",
    ),
    "expr_sad": (
        "Emotional vulnerable medium close-up portrait of the EXACT same woman from the reference image, identical face and hair, glistening teary eyes, gentle sorrowful expression, soft warm window light, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Emotional vulnerable medium close-up portrait of the EXACT same man from the reference image, identical face and hair, glistening eyes, restrained heartbreak and quiet sorrow, soft warm window light, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "expr_shocked": (
        "High-drama emotional medium close-up portrait of the EXACT same woman from the reference image, identical face and glossy hair, wide-eyed stunned disbelief and sudden shock, lips slightly parted in dramatic realization, cinematic luxury interior lighting, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "High-drama emotional medium close-up portrait of the EXACT same man from the reference image, identical face and styled dark hair, stunned wide-eyed shock and sudden disbelief, tense frozen expression, cinematic luxury interior lighting, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "expr_romantic_gaze": (
        "Intimate romantic close-up beauty portrait of the EXACT same woman from the reference image, identical face, fair luminous porcelain skin, glossy wavy dark hair, warm tender alluring gaze with softly parted glossy rose lips, soft golden candlelight and twilight reflections, luxury C-Drama romantic tension, 85mm f/1.4 dreamy bokeh, photorealistic live-action, zero text",
        "Intimate romantic close-up portrait of the EXACT same man from the reference image, identical face, sharp sculpted jawline, deep devoted romantic gaze with gentle intensity and soft warm eyes, golden candlelight luxury penthouse atmosphere, C-Drama male lead romance, 85mm f/1.4 dreamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_romantic_silk": (
        "Glamorous romantic evening portrait of the EXACT same woman from the reference image, identical face and loose glossy dark waves, curvy hourglass S-curve figure wearing an alluring fitted champagne-rose silk satin spaghetti-strap evening slip dress with delicate lace trim and draped silk shawl, warm candlelit luxury penthouse suite with soft golden city skyline bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Glamorous romantic evening portrait of the EXACT same man from the reference image, identical face and slightly tousled dark hair, tall athletic build wearing a sleek unbuttoned-collar obsidian-black silk luxury shirt with sleeves casually rolled up and luxury watch, warm candlelit luxury penthouse suite with soft golden city skyline bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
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
    "outfit_yacht": (
        "Glamorous Riviera superyacht deck portrait of the EXACT same woman from the reference image, identical face and sun-kissed glossy wavy hair, curvy hourglass S-curve East-Asian beauty wearing a chic belted white resort linen-silk halter midi dress with oversized designer sunglasses and gold hoop earrings, sparkling turquoise sea and golden sunset marina bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Glamorous Riviera superyacht deck portrait of the EXACT same man from the reference image, identical face and wind-styled dark hair, tall handsome C-Drama male lead wearing a crisp open-collar white Italian linen shirt with rolled sleeves, tailored navy resort trousers, and luxury gold-steel chronometer watch, sparkling turquoise sea and golden sunset bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_cocktail_red": (
        "Show-stopping red-carpet premiere portrait of the EXACT same woman from the reference image, identical face and glamorous wavy hair, curvy hourglass S-curve East-Asian beauty wearing a sculpted crimson-ruby silk-satin cocktail midi dress with diamond tennis necklace and clutch, warm luxury gallery launch event bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Show-stopping red-carpet launch event portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall handsome K-Drama male lead wearing a razor-sharp burgundy-charcoal bespoke double-breasted designer suit over a sleek black silk shirt, warm luxury gala event lighting bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_sport_lux": (
        "Chic old-money country-club athleisure portrait of the EXACT same woman from the reference image, identical face and sleek high ponytail, curvy hourglass S-curve East-Asian beauty wearing a tailored ivory-and-forest-green luxury tennis-golf polo top with a pleated high-waisted athletic skirt and designer visor in hand, sunlit private golf club terrace bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Chic old-money country-club sport portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall athletic C-Drama male lead wearing a fitted navy-and-white luxury merino golf polo shirt with tailored stone-gray performance trousers and sport watch, sunlit private golf club terrace bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_winter_chic": (
        "High-fashion European winter editorial portrait of the EXACT same woman from the reference image, identical face and glossy long wavy hair, curvy hourglass S-curve East-Asian beauty wearing a belted luxury cashmere ivory-camel wool long coat over a fitted turtleneck with designer silk-wool scarf and leather gloves, softly blurred Paris-Tokyo winter boulevard golden lights bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "High-fashion European winter editorial portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall handsome K-Drama male lead wearing a tailored charcoal-camel cashmere double-breasted overcoat over a sleek black merino turtleneck and cashmere scarf, softly blurred winter boulevard evening lights bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_bridal_engagement": (
        "Ethereal luxury engagement ceremony portrait of the EXACT same woman from the reference image, identical face and romantic softly pinned wavy hair, curvy hourglass S-curve East-Asian beauty wearing an exquisite modern pearl-white satin-and-lace couture engagement gown with delicate diamond earrings and white orchid bouquet, sunlit white marble luxury conservatory bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Distinguished luxury engagement ceremony portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall handsome C-Drama male lead wearing a bespoke ivory-champagne formal wedding suit with crisp white shirt, silk tie, and white orchid boutonniere, sunlit white marble luxury conservatory bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_traditional_lux": (
        "Regal contemporary Thai luxury ceremony portrait of the EXACT same woman from the reference image, identical face and elegant sleek chignon updo, curvy hourglass S-curve East-Asian beauty wearing an exquisite modern gold-and-ivory handwoven Thai silk Chakri-inspired couture ensemble with fine gold-and-diamond jewelry, warm gilded teakwood heritage pavilion bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Regal contemporary Thai luxury ceremony portrait of the EXACT same man from the reference image, identical face and neatly styled dark hair, tall handsome Thai-Chinese male lead wearing a bespoke ivory-cream Thai silk Raj Pattern mandarin-collar formal jacket with tailored dark silk trousers, warm gilded teakwood heritage pavilion bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_street_chic": (
        "Trendsetting high-fashion luxury shopping portrait of the EXACT same woman from the reference image, identical face and glossy wavy hair, curvy hourglass S-curve East-Asian beauty wearing a cropped designer boucle jacket over a fitted black knit top, high-waisted tailored wide-leg trousers, and iconic quilted leather handbag, sunlit luxury flagship boutique avenue bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Trendsetting high-fashion luxury street-style portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall handsome K-Drama male lead wearing a structured designer espresso-brown suede overshirt jacket over a fitted white crew tee and tailored black trousers, sunlit luxury flagship boutique avenue bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
    ),
    "outfit_club_vip": (
        "Magnetic VIP nightlife lounge portrait of the EXACT same woman from the reference image, identical face and voluminous glossy wavy hair, curvy hourglass S-curve East-Asian beauty wearing a shimmering midnight-sequin and velvet tailored cocktail dress with statement chandelier earrings, moody amber-and-gold luxury VIP sky-lounge neon bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
        "Magnetic VIP nightlife lounge portrait of the EXACT same man from the reference image, identical face and styled dark hair, tall handsome C-Drama male lead wearing a sleek dark satin-lapel designer evening bomber-blazer over an open-collar charcoal silk shirt with subtle silver chain, moody amber-and-gold luxury VIP sky-lounge bokeh, 85mm f/1.4 creamy bokeh, photorealistic live-action, zero text",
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
        try:
            from app.services.nas_storage import upload_file_async
            root = settings.storage_path.resolve()
            upload_file_async(dest, dest.resolve().relative_to(root).as_posix())
        except Exception:
            pass
        if slot == "front_neutral":
            main_p = portrait_path_for(series_id, character_id)
            main_p.parent.mkdir(parents=True, exist_ok=True)
            im.save(main_p, "PNG", optimize=True)
            try:
                from app.services.nas_storage import upload_file_async
                root = settings.storage_path.resolve()
                upload_file_async(main_p, main_p.resolve().relative_to(root).as_posix())
            except Exception:
                pass
    return dest


def delete_character_ref_slot(series_id: int, character_id: int, slot: str) -> bool:
    if slot not in CHARACTER_REF_SLOTS:
        return False
    p = character_ref_dir(series_id, character_id) / f"{slot}.png"
    removed = False
    if p.is_file():
        p.unlink(missing_ok=True)
        removed = True
    try:
        from app.services.nas_storage import delete_file as nas_delete_file
        rel = p.resolve().relative_to(settings.storage_path.resolve()).as_posix()
        if nas_delete_file(rel):
            removed = True
    except Exception:
        pass
    return removed


def list_character_refs(series_id: int, character_id: int) -> dict[str, dict[str, object]]:
    """Return uploaded slots for a character (local or NAS-archived) with cache-busted /media URLs."""
    from app.services.nas_storage import has_nas_file

    rdir = character_ref_dir(series_id, character_id)
    root = settings.storage_path.resolve()
    out: dict[str, dict[str, object]] = {}
    for slot in CHARACTER_REF_SLOTS:
        p = rdir / f"{slot}.png"
        rel = (rdir / f"{slot}.png").resolve().relative_to(root).as_posix()
        if p.is_file():
            try:
                st = p.stat()
                out[slot] = {"path": str(p), "rel": rel, "url": f"/media/{rel}?v={int(st.st_mtime)}", "mtime": int(st.st_mtime)}
            except Exception:
                continue
        else:
            m = has_nas_file(rel)
            if m:
                mt = int(float(m.get("mtime") or 1))
                out[slot] = {"path": str(p), "rel": rel, "url": f"/media/{rel}?v={mt}", "mtime": mt, "on_nas": True}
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
    from app.services.nas_storage import ensure_local_file, has_nas_file, pin_local_file
    root = settings.storage_path.resolve()

    if not character_id:
        if fallback_path is not None:
            if not fallback_path.is_file():
                try:
                    rel_fb = fallback_path.resolve().relative_to(root).as_posix()
                    if has_nas_file(rel_fb):
                        ensure_local_file(rel_fb, fallback_path)
                except Exception:
                    pass
            elif fallback_path.is_file():
                try:
                    pin_local_file(fallback_path.resolve().relative_to(root).as_posix())
                except Exception:
                    pass
        return (fallback_path if (fallback_path is not None and fallback_path.is_file() and is_real_portrait(fallback_path)) else None), ""
    rdir = character_ref_dir(series_id, character_id)
    order: list[str] = []
    if preferred_slot and preferred_slot in CHARACTER_REF_SLOTS:
        order.append(preferred_slot)

    hay = f"{visual_prompt} {camera}".lower()
    emo = (emotion or "").lower()
    # 1. Context-aware Multi-Day Wardrobe matching across all 15 luxury outfits
    if any(k in hay for k in ("love scene", "candlelit", "candlelight", "embrace", "kiss", "intimate", "romantic night", "silk slip", "เลิฟซีน", "จูบ", "โอบเอว", "ใกล้ชิด", "คืนหวาน", "แสงเทียน", "โรแมนติก")):
        order.extend(["outfit_romantic_silk", "expr_romantic_gaze"])
    if any(k in hay for k in ("bedroom", "waking up", "wake up", "morning bed", "pajama", "robe", "ห้องนอน", "ตื่นนอน", "ลืมตาตื่น", "เตียง")):
        order.append("outfit_sleepwear")
    if any(k in hay for k in ("rooftop", "rain", "storm", "airport", "rainy", "trench coat", "overcoat", "ดาดฟ้า", "ฝนตก", "สนามบิน", "พายุ")):
        order.append("outfit_action_rain")
    if any(k in hay for k in ("wedding", "engagement", "bridal", "bride", "groom", "proposal", "ring ceremony", "white gown", "งานแต่ง", "งานหมั้น", "เจ้าสาว", "เจ้าบ่าว", "ชุดขาว", "ขอแต่งงาน")):
        order.append("outfit_bridal_engagement")
    if any(k in hay for k in ("temple", "ceremony", "traditional", "thai silk", "merit", "blessing", "elders", "heritage", "วัด", "ทำบุญ", "งานพิธี", "ชุดไทย", "ไหว้ผู้ใหญ่", "พิธีมงคล")):
        order.append("outfit_traditional_lux")
    if any(k in hay for k in ("yacht", "marina", "ocean", "beach", "sea", "cruise", "deck", "boat", "ยอชต์", "เรือยอชต์", "ทะเล", "ริมทะเล", "ชายหาด", "ล่องเรือ")):
        order.append("outfit_yacht")
    if any(k in hay for k in ("pilates", "golf", "tennis", "gym", "fitness", "country club", "workout", "sport", "พิลาทิส", "กอล์ฟ", "เทนนิส", "ฟิตเนส", "ออกกำลังกาย", "สปอร์ตคลับ")):
        order.append("outfit_sport_lux")
    if any(k in hay for k in ("snow", "winter", "europe", "paris", "london", "tokyo", "korea", "switzerland", "scarf", "chalet", "abroad", "หิมะ", "ฤดูหนาว", "ต่างประเทศ", "ยุโรป", "ปารีส", "โตเกียว", "เกาหลี", "สวิตเซอร์แลนด์", "เมืองหนาว")):
        order.append("outfit_winter_chic")
    if any(k in hay for k in ("club", "vip lounge", "nightclub", "bar", "champagne lounge", "cocktail bar", "midnight party", "sky lounge", "ไนต์คลับ", "ผับ", "เลานจ์", "บาร์", "ปาร์ตี้กลางคืน", "คลับวีไอพี")):
        order.append("outfit_club_vip")
    if any(k in hay for k in ("launch", "premiere", "press", "red dress", "cocktail", "media event", "opening", "gallery", "งานเปิดตัว", "แถลงข่าว", "พรมแดง", "ค็อกเทล", "ชุดแดง")):
        order.append("outfit_cocktail_red")
    if any(k in hay for k in ("shopping", "mall", "boutique", "street", "flagship", "designer store", "avenue", "ช้อปปิ้ง", "ห้าง", "บูติก", "สตรีท", "แบรนด์เนม", "เดินห้าง")):
        order.append("outfit_street_chic")
    if any(k in hay for k in ("boardroom", "office", "meeting", "conference", "contract", "company", "hq", "ห้องประชุม", "ออฟฟิศ", "บริษัท", "เซ็นสัญญา", "ประชุมบอร์ด")):
        order.append("outfit_office")
    if any(k in hay for k in ("vip dinner", "rooftop dinner", "auction", "charity", "red carpet", "fine dining", "ดินเนอร์", "ประมูล", "งานราตรี")):
        order.append("outfit_evening_glam")
    if any(k in hay for k in ("gala", "ballroom", "evening gown", "banquet", "party", "งานเลี้ยง", "กาล่า", "ชุดราตรี")):
        order.extend(["outfit_alt", "outfit_evening_glam"])
    if any(k in hay for k in ("resort", "villa", "lobby", "poolside", "garden", "afternoon tea", "รีสอร์ต", "วิลล่า", "ล็อบบี้", "จิบชา")):
        order.append("outfit_luxury_day")
    if any(k in hay for k in ("cafe", "coffee", "casual", "living room", "home", "park", "คาเฟ่", "ร้านกาแฟ", "อยู่บ้าน", "วันหยุด", "ลำรอง")):
        order.append("outfit_casual")
    # 2. Framing & Camera Angle matching
    if any(k in hay for k in ("over-the-shoulder", "over the shoulder", "looking back", "turning back", "walk away", "glancing back", "หันหลัง", "เหลียวมอง", "หันกลับมา")):
        order.append("back_over_shoulder")
    if any(k in hay for k in ("wide shot", "full body", "walking", "entering", "establishing", "เต็มตัว", "เดิน")):
        order.append("full_body")
    if any(k in hay for k in ("side-profile", "profile", "looking away", "หันข้าง")):
        order.append("profile_side")
    # 3. Emotion matching across all 5 expression slots
    if emo in {"shocked", "surprised", "stunned"} or any(k in hay for k in ("shocked", "stunned", "gasp", "disbelief", "horrified", "wide eyes", "ตกใจ", "ช็อก", "อึ้ง", "ตะลึง")):
        order.append("expr_shocked")
    if emo in {"smirk", "confident", "smug", "scheming", "victorious"} or any(k in hay for k in ("smirk", "smug", "scheming", "victorious", "cold smile", "arrogant", "ยิ้มมุมปาก", "เหนือกว่า", "เยาะเย้ย", "แสยะยิ้ม")):
        order.append("expr_smirk")
    if emo in {"angry", "tense", "revenge"} or any(k in hay for k in ("angry", "furious", "glare", "rage", "โกรธ", "แค้น")):
        order.append("expr_angry")
    if emo in {"sad", "heartbreak", "vulnerable"} or any(k in hay for k in ("cry", "tears", "sad", "tender", "เศร้า", "ร้องไห้", "น้ำตา")):
        order.append("expr_sad")
    if emo in {"happy", "romantic", "warm", "joyful"} or any(k in hay for k in ("happy", "smiling", "warm smile", "laughing", "sweet", "delighted", "ยิ้ม", "มีความสุข", "อ่อนหวาน", "หัวเราะ", "อบอุ่น")):
        order.append("expr_happy")
    order.extend([
        "front_neutral", "outfit_office", "outfit_luxury_day", "outfit_casual",
        "outfit_evening_glam", "outfit_alt", "outfit_cocktail_red", "outfit_street_chic",
        "outfit_club_vip", "outfit_romantic_silk", "outfit_yacht", "outfit_sport_lux", "outfit_winter_chic",
        "outfit_bridal_engagement", "outfit_traditional_lux", "outfit_action_rain", "outfit_sleepwear",
        "profile_side", "full_body", "back_over_shoulder",
        "expr_happy", "expr_romantic_gaze", "expr_smirk", "expr_angry", "expr_sad", "expr_shocked",
    ])

    seen_slots: set[str] = set()
    for slot in order:
        if slot in seen_slots:
            continue
        seen_slots.add(slot)
        cand = rdir / f"{slot}.png"
        if cand.is_file():
            try:
                pin_local_file(cand.resolve().relative_to(root).as_posix())
            except Exception:
                pass
            return cand, slot
        try:
            rel = cand.resolve().relative_to(root).as_posix()
            if has_nas_file(rel):
                fetched = ensure_local_file(rel, cand)
                if fetched is not None and fetched.is_file():
                    return fetched, slot
        except Exception:
            pass
    if fallback_path is not None and not fallback_path.is_file():
        try:
            rel_fb = fallback_path.resolve().relative_to(root).as_posix()
            if has_nas_file(rel_fb):
                ensure_local_file(rel_fb, fallback_path)
        except Exception:
            pass
    elif fallback_path is not None and fallback_path.is_file():
        try:
            pin_local_file(fallback_path.resolve().relative_to(root).as_posix())
        except Exception:
            pass
    if fallback_path is not None and fallback_path.is_file() and is_real_portrait(fallback_path):
        return fallback_path, "portrait"
    return None, ""


def is_real_portrait(path: Path | None) -> bool:
    """Return True if path is a real photo/portrait (safe for I2V), False if missing or wireframe sheet."""
    if path is None:
        return False
    if not path.is_file():
        # Support NAS-archived real portraits & 26-slot refs when keep_local=False
        try:
            from app.services.nas_storage import has_nas_file

            rel = path.resolve().relative_to(settings.storage_path.resolve()).as_posix()
            if has_nas_file(rel) and (path.name.endswith("_portrait.png") or "_refs/" in rel):
                return True
        except Exception:
            pass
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
