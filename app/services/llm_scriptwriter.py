from __future__ import annotations

import json
import re
from dataclasses import dataclass

import httpx

from app.services.scene_workflow import (
    LLM_TEMPERATURE,
    call_with_retries,
    extract_json,
    gateway_chat_fn,
    lint_prompt,
    snap_duration,
    validate_script,
)
from app.services.video_providers import estimate_scene_cost, recommend_scene_provider

GENRE_LABELS = {
    "romance": "โรแมนติก",
    "revenge": "แก้แค้น",
    "thriller": "ระทึกขวัญ",
    "fantasy": "แฟนตาซี",
}

_BEATS = {
    "romance": [
        ("ใกล้แต่ไม่กล้าพูด", "slow push-in", "{a} ยืนอยู่ห่าง {b} แค่คืบเดียว แต่ยังไม่สบตา"),
        ("ความทรงจำที่หล่น", "handheld close-up", "{a} หยิบของเก่าที่ทั้งคู่เคยใช้ร่วมกัน"),
        ("ประโยคที่ค้าง", "over-shoulder", "{a} เริ่มพูดแล้วหยุดกลางประโยค"),
        ("สายฝนบางๆ", "static wide", "ฝนปรอยบนทางเท้า แสงร้านสะดวกซื้อสะท้อนพื้นเปียก"),
        ("คำที่หลุดออกมา", "eye-level two shot", "{b} หันมาเมื่อ {a} เรียกชื่อ"),
        ("จังหวะที่โลกเงียบ", "tight close-up", "เสียงเมืองจางลง เหลือแค่ลมหายใจ"),
        ("มือที่ยังไม่แตะ", "insert hands", "นิ้วของทั้งคู่เกือบแตะกันบนราวสะพาน"),
        ("ปมที่ยังไม่คลี่", "slow zoom out", "{b} เดินจากไป แต่หันกลับมาครึ่งหนึ่ง"),
    ],
    "revenge": [
        ("รอยที่ยังไม่จาง", "cold wide", "{a} มองอาคารเก่าที่เคยทำให้ครอบครัวล้ม"),
        ("ชื่อในรายการ", "top-down desk", "รายชื่อบนกระดาษถูกขีดฆ่าทีละบรรทัด"),
        ("คนที่จำได้", "rack focus", "{b} เดินผ่านแล้วชะงักเมื่อเห็น {a}"),
        ("ข้อเสนอที่ไม่มีทางปฏิเสธ", "low angle", "{a} วางซองเอกสารตรงหน้า {b}"),
        ("เสียงหัวเราะเก่า", "flash insert", "ภาพงานเลี้ยงในอดีตตัดกับห้องที่มืดลง"),
        ("ทางเลือกสุดท้าย", "profile duel", "{b} ถามว่าต้องการอะไรกันแน่"),
        ("ราคาของความจริง", "handheld push", "{a} เปิดหลักฐานชิ้นที่ยังไม่เคยให้ใครเห็น"),
        ("ประตูที่ยังไม่ปิด", "hold on doorway", "{b} ยืนค้างที่ประตู ยังไม่เดินออก"),
    ],
    "thriller": [
        ("เสียงในทางเดิน", "tracking", "{a} ได้ยินฝีเท้าตามหลังในอาคารที่ควรจะว่าง"),
        ("ประตูที่แง้ม", "slow push", "ประตูห้องทำงานแง้มทั้งที่ {a} จำได้ว่าปิดไว้"),
        ("ข้อความไม่มีผู้ส่ง", "phone close-up", "หน้าจอสว่างขึ้นด้วยประโยคที่รู้ความลับของ {a}"),
        ("คนที่ไว้ใจ", "two shot uneasy", "{b} ยืนยันว่าไม่มีอะไรผิด แต่ไม่สบตา"),
        ("กล้องที่ขยับเอง", "security cam", "ภาพวงจรปิดกระตุกไปที่ทางออกฉุกเฉิน"),
        ("เวลาที่หายไป", "clock insert", "นาฬิกาเดินช้ากว่าที่ {a} จำได้สิบสองนาที"),
        ("คำตอบที่ไม่ครบ", "interrogation angle", "{b} ตอบได้ทุกคำถาม ยกเว้นคำถามสุดท้าย"),
        ("เงาที่ยังอยู่ในห้อง", "snap zoom", "ไฟดับครึ่งวินาที พอติดอีกครั้งมีคนเพิ่มขึ้นหนึ่งคน"),
    ],
    "fantasy": [
        ("ประตูที่ไม่มีในแผนที่", "rising crane", "{a} พบซอยที่ไม่มีอยู่บนแผนที่เมือง"),
        ("ชื่อที่ถูกเรียก", "floating embers", "เสียงเรียกชื่อ {a} ทั้งที่ไม่มีใครอยู่ในซอย"),
        ("ของขวัญที่จำไม่ได้", "macro object", "{b} ยื่นวัตถุเก่าให้ {a} แล้วบอกว่าเคยเป็นของ {a}"),
        ("กฎของที่นี่", "circular move", "แสงไฟถนนโค้งเข้าหาศูนย์กลางที่ไม่มีอยู่จริง"),
        ("ราคาของการข้าม", "low mythic", "{b} บอกว่าถ้าก้าวต่อไป จะจำโลกเดิมไม่ครบ"),
        ("เงาสองชั้น", "split light", "เงาของ {a} ขยับช้ากว่าตัวหนึ่งจังหวะ"),
        ("สัญญาที่ไม่ยอมเซ็น", "altar close", "{a} อ่านข้อความบนวัตถุแล้วหยุดมือ"),
        ("ทางกลับที่เล็กลง", "pull back", "ปากซอยด้านหลังแคบลงทุกครั้งที่ {a} เหลือบมอง"),
    ],
}


@dataclass
class DraftCharacter:
    name: str
    role_type: str
    appearance_prompt: str
    voice_id: str


@dataclass
class DraftScene:
    scene_order: int
    duration_sec: int
    camera_movement: str
    dialogue_text: str
    speaker_name: str
    visual_prompt: str
    video_provider: str
    recommendation_reason: str
    scene_cost_usd: str
    is_climax: bool


@dataclass
class DraftEpisode:
    episode_number: int
    title: str
    cliffhanger_hook: str
    scenes: list[DraftScene]


def default_characters(genre: str) -> list[DraftCharacter]:
    pairs = {
        "romance": (
            DraftCharacter("มีน", "protagonist", "หญิงไทยอายุ 27 ผมยาวสีน้ำตาลเข้ม ตาเรียว เสื้อเชิ้ตครีม กางเกงทรงตรง ใบหน้าเดียวกันทุกตอน", "th-TH-PremwadeeNeural"),
            DraftCharacter("ธาม", "protagonist", "ชายไทยอายุ 29 ผมสั้นสีดำ ขากรรไกรชัด เสื้อยืดเทาเข้ม นาฬิกาข้อมือเรียบ ใบหน้าเดียวกันทุกตอน", "th-TH-NiwatNeural"),
        ),
        "revenge": (
            DraftCharacter("ลิน", "protagonist", "หญิงไทยอายุ 31 ผมรวบต่ำ เสื้อสูทดำด้าน ต่างหูเม็ดเล็ก สายตานิ่ง ใบหน้าเดียวกันทุกตอน", "th-TH-PremwadeeNeural"),
            DraftCharacter("ภาส", "antagonist", "ชายไทยอายุ 40 ผมเสยหลัง เสื้อเชิ้ตสีกรมท่า ไม่ยิ้มง่าย ใบหน้าเดียวกันทุกตอน", "th-TH-NiwatNeural"),
        ),
        "thriller": (
            DraftCharacter("ขวัญ", "protagonist", "หญิงไทยอายุ 26 ผมประบ่า เสื้อฮู้ดสีเทาเข้ม ใบหน้าซีดเล็กน้อยแต่คม ใบหน้าเดียวกันทุกตอน", "th-TH-PremwadeeNeural"),
            DraftCharacter("มนัส", "supporting", "ชายไทยอายุ 34 แว่นบาง เสื้อเชิ้ตสีฟ้าซีด กิริยาสุภาพเกินเหตุ ใบหน้าเดียวกันทุกตอน", "th-TH-NiwatNeural"),
        ),
        "fantasy": (
            DraftCharacter("ดาว", "protagonist", "หญิงไทยอายุ 24 ผมดำยาว เสื้อคลุมผ้าฝ้ายสีทราย ต่างหูวงเงินบาง ใบหน้าเดียวกันทุกตอน", "th-TH-PremwadeeNeural"),
            DraftCharacter("ริน", "supporting", "ชายไทยอายุ 30 ผมยาวประบ่ามัดหลวม เสื้อสีหมึก ดวงตาเข้ม ใบหน้าเดียวกันทุกตอน", "th-TH-NiwatNeural"),
        ),
    }
    return list(pairs.get(genre, pairs["romance"]))


_LINES = {
    "romance": {
        "ความทรงจำที่หล่น": "{a}: ของชิ้นนี้ยังอยู่ในกระเป๋าฉัน ทั้งที่เราเลิกกันไปแล้ว",
        "ประโยคที่ค้าง": "{a}: ฉันซ้อมประโยคนี้มาทั้งทาง แต่พอเจอหน้าเธอก็พูดไม่ออก",
        "สายฝนบางๆ": "{b}: ฝนหยุดแล้ว นั่งตรงนี้สักครู่ได้ไหม",
        "คำที่หลุดออกมา": "{a}: ฉันไม่ได้มาเพื่อขอคืนดี ฉันมาเพื่อบอกความจริงที่ปิดไว้",
        "จังหวะที่โลกเงียบ": "{b}: งั้นพูดมาตรงๆ เลย ฉันยังไม่ลืมวันนั้น",
        "มือที่ยังไม่แตะ": "{a}: อย่าเพิ่งจับมือ ถ้าเธอยังตอบคำถามนั้นไม่ได้",
    },
    "revenge": {
        "ชื่อในรายการ": "{a}: ชื่อเธออยู่บรรทัดสุดท้าย และฉันขีดมันทิ้งไม่ได้",
        "คนที่จำได้": "{b}: เราไม่เคยเจอกัน เลิกมองแบบนั้นได้แล้ว",
        "ข้อเสนอที่ไม่มีทางปฏิเสธ": "{a}: เซ็นตรงนี้ แล้วเรื่องของครอบครัวฉันจะจบในคืนนี้",
        "เสียงหัวเราะเก่า": "{b}: เธอเก็บคลิปนั้นไว้ทำไม",
        "ทางเลือกสุดท้าย": "{a}: เลือกได้หนึ่งอย่าง ความจริง หรือชื่อเสียง",
        "ราคาของความจริง": "{b}: ถ้าเปิดเอกสารนั้น เธอจะเสียมากกว่าฉัน",
    },
    "thriller": {
        "ประตูที่แง้ม": "{a}: ฉันปิดประตูนี้ไว้ ใครเปิดอีกรอบ",
        "ข้อความไม่มีผู้ส่ง": "{a}: ข้อความนี้รู้เรื่องที่ฉันไม่เคยบอกใคร",
        "คนที่ไว้ใจ": "{b}: ฉันอยู่กับเธอทั้งคืน ไม่มีใครเข้ามา",
        "กล้องที่ขยับเอง": "{a}: กล้องตัวนั้นหันเอง โดยไม่มีคนเดินผ่าน",
        "เวลาที่หายไป": "{b}: นาฬิกาเธอช้าไปสิบสองนาที เช็กกับของฉันสิ",
        "คำตอบที่ไม่ครบ": "{a}: ตอบมาให้ครบ ใครอยู่ในห้องตอนไฟดับ",
    },
    "fantasy": {
        "ชื่อที่ถูกเรียก": "{b}: ที่นี่เรียกชื่อเธอได้ ทั้งที่เธอเพิ่งก้าวเข้ามา",
        "ของขวัญที่จำไม่ได้": "{a}: ฉันไม่เคยเห็นของชิ้นนี้ แต่ฝาในมีชื่อฉัน",
        "กฎของที่นี่": "{b}: ก้าวต่อไปได้ ถ้ายอมลืมหนึ่งอย่างจากโลกเดิม",
        "ราคาของการข้าม": "{a}: ฉันจะไม่แลกความจำแม่กับทางกลับ",
        "เงาสองชั้น": "{b}: เงาเธอขยับช้ากว่าตัว อย่าเพิ่งหันไปมอง",
        "สัญญาที่ไม่ยอมเซ็น": "{a}: ฉันอ่านจบแล้ว และฉันจะไม่เซ็น",
    },
}


def _line_for(genre: str, title: str, speaker: str, names: list[str]) -> str:
    template = _LINES.get(genre, {}).get(title)
    if not template:
        return f"{speaker}: {title}"
    filled = _fill(template, names)
    # เก็บชื่อคนพูดให้ตรงกับบทที่สลับฉาก
    if ":" in filled:
        return f"{speaker}: {filled.split(':', 1)[1].strip()}"
    return f"{speaker}: {filled}"


def _fill(text: str, names: list[str]) -> str:
    a = names[0] if names else "มีน"
    b = names[1] if len(names) > 1 else "เขา"
    try:
        return (text or "").format(a=a, b=b)
    except (KeyError, ValueError, IndexError):
        return text or ""


def _scene_from_beat(
    order: int,
    total: int,
    camera: str,
    visual: str,
    dialogue: str,
    speaker: str,
    style: str,
    names: list[str],
    appearances: dict[str, str],
) -> DraftScene:
    is_last = order == total
    is_climax = order == max(2, total - 1)
    provider, reason, rate = recommend_scene_provider(order, total, bool(dialogue), is_climax=is_climax and not is_last)
    duration = 4 if order == 1 else (5 if is_last else 4)
    lock = appearances.get(speaker) or appearances.get(names[0] if names else "", "")
    prompt = (
        f"{visual}. {style}. Vertical 9:16, cinematic lighting, same character identity throughout the series. "
        f"Character lock: {lock}"
    )
    cost = estimate_scene_cost(provider, duration)
    return DraftScene(
        scene_order=order,
        duration_sec=duration,
        camera_movement=camera,
        dialogue_text=dialogue,
        speaker_name=speaker,
        visual_prompt=prompt,
        video_provider=provider,
        recommendation_reason=reason,
        scene_cost_usd=str(cost),
        is_climax=is_last,
    )


def write_episode_local(
    *,
    idea: str,
    genre: str,
    episode_number: int,
    episode_count: int,
    characters: list[DraftCharacter],
    visual_style: str,
) -> DraftEpisode:
    names = [c.name for c in characters] or ["มีน", "ธาม"]
    appearances = {c.name: c.appearance_prompt for c in characters}
    beats = _BEATS.get(genre, _BEATS["romance"])
    # เลื่อนจังหวะตามเลขตอน เพื่อไม่ให้ทุกตอนซ้ำโครงเดียวกัน
    shift = (episode_number - 1) % len(beats)
    ordered = beats[shift:] + beats[:shift]
    scenes: list[DraftScene] = []
    total = 8
    for index, (title, camera, visual) in enumerate(ordered[:total], start=1):
        speaker = names[0] if index % 2 == 1 else names[min(1, len(names) - 1)]
        if index == 1:
            line = f"{speaker}: ถ้าตอนนี้ยังไม่พูด เรื่องนี้จะไม่เหลือทางกลับ"
        elif index == total:
            line = f"{speaker}: ยังไม่จบแค่นี้ เดี๋ยวเธอจะรู้ว่าใครเป็นคนเริ่มก่อน"
        else:
            line = _line_for(genre, title, speaker, names)
        visual_text = _fill(visual, names)
        if index == 1:
            visual_text = f"Hook เปิดเรื่อง: {visual_text}. {_fill(idea, names)}"
        scenes.append(
            _scene_from_beat(index, total, camera, visual_text, line, speaker, visual_style, names, appearances)
        )
    hook = scenes[-1].dialogue_text
    title = f"ตอนที่ {episode_number}: {ordered[0][0]}"
    if episode_number == episode_count:
        title = f"ตอนที่ {episode_number}: ปมสุดท้าย"
    return DraftEpisode(episode_number=episode_number, title=title, cliffhanger_hook=hook, scenes=scenes)


def synopsis_for(idea: str, genre: str, characters: list[DraftCharacter]) -> str:
    label = GENRE_LABELS.get(genre, genre)
    names = " กับ ".join(c.name for c in characters[:2]) or "สองตัวละคร"
    idea_clean = re.sub(r"\s+", " ", idea).strip()
    return (
        f"ซีรีส์แนวตั้งแนว{label} ว่าด้วย {idea_clean} "
        f"ติดตาม {names} ทีละตอน จบทุกตอนด้วยปมที่ชวนให้กดดูต่อ"
    )


def write_season_local(
    *,
    idea: str,
    genre: str,
    episode_count: int,
    characters: list[DraftCharacter],
    visual_style: str,
) -> tuple[str, list[DraftEpisode]]:
    count = max(1, min(int(episode_count), 50))
    episodes = [
        write_episode_local(
            idea=idea,
            genre=genre,
            episode_number=n,
            episode_count=count,
            characters=characters,
            visual_style=visual_style,
        )
        for n in range(1, count + 1)
    ]
    return synopsis_for(idea, genre, characters), episodes


def _extract_json(text: str) -> dict | None:
    data = extract_json(text)
    return data if isinstance(data, dict) else None


SCRIPT_MODELS = ("anthropic/claude-sonnet-5.5", "google/gemini-4-neon")


def draft_series_meta_with_ai_gateway(
    *,
    api_key: str,
    title: str,
    idea: str,
    genre: str,
    origin: str = "https://ai.nutthawut.dev",
    llm_model: str = "",
) -> tuple[str, list[DraftCharacter]] | None:
    """ใช้ LLM บน ai.nutthawut.dev ร่างเรื่องย่อและตัวละครหลักที่สมจริงพร้อมพรอมป์ล็อกหน้า."""
    if not (api_key or "").strip():
        return None
    prompt = (
        "คุณเป็นหัวหน้านักเขียนบทซีรีส์แนวตั้งไทยระดับภาพยนตร์ ตอบกลับเป็น JSON เท่านั้น ไม่มี markdown.\n"
        'schema: {"synopsis": str, "characters": [{"name": str, "role_type": "protagonist|antagonist|supporting", '
        '"appearance_prompt": str, "voice_gender": "female|male"}]}\n'
        "สร้างเรื่องย่อภาษาไทย 2-3 ประโยคที่ดึงดูดและมีปมขัดแย้งชัด และสร้างตัวละครหลัก 3 ตัว "
        "(appearance_prompt เป็นภาษาอังกฤษแบบคนจริง live-action ละเอียดเรื่องอายุ ใบหน้า ทรงผม ชุด เพื่อใช้ล็อกหน้าทุกตอน)\n"
        f"ชื่อเรื่อง: {title}\nแนว: {GENRE_LABELS.get(genre, genre)}\nไอเดีย: {idea}"
    )
    models_try: list[str] = []
    for m in ((llm_model or "").strip(), "gemini-3-flash-preview", "gemini-2.5-flash", "auto"):
        if m and m not in models_try:
            models_try.append(m)
    for model_name in models_try:
        try:
            resp = httpx.post(
                f"{origin.rstrip('/')}/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": "ตอบกลับเป็น JSON เท่านั้น"},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": LLM_TEMPERATURE,
                },
                timeout=45,
            )
            if resp.status_code != 200:
                continue
            body = resp.json() if resp.content else {}
            text = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            data = _extract_json(text)
            if not data:
                continue
            synopsis = str(data.get("synopsis") or "").strip()
            chars: list[DraftCharacter] = []
            for item in (data.get("characters") or [])[:4]:
                name = str(item.get("name") or "").strip()
                app_p = str(item.get("appearance_prompt") or "").strip()
                if not name or not app_p:
                    continue
                role = str(item.get("role_type") or "supporting")
                if role not in {"protagonist", "antagonist", "supporting"}:
                    role = "supporting"
                gender = str(item.get("voice_gender") or "female").lower()
                voice = "th-TH-NiwatNeural" if gender == "male" else "th-TH-PremwadeeNeural"
                chars.append(DraftCharacter(name[:100], role, app_p, voice))
            if synopsis and chars:
                return synopsis, chars
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError):
            continue
    return None


def write_episode_with_ai_gateway(
    *,
    api_key: str,
    idea: str,
    genre: str,
    episode_number: int,
    episode_count: int,
    characters: list[DraftCharacter],
    visual_style: str,
    previous_hook: str = "",
    origin: str = "https://ai.nutthawut.dev",
    llm_model: str = "",
) -> DraftEpisode | None:
    """เขียนบท 1 ตอนผ่าน LLM ของ ai.nutthawut.dev พร้อมตรวจ schema/anti-hallucination + retry."""
    if not (api_key or "").strip():
        return None
    prompt = _script_prompt(
        idea,
        genre,
        episode_number,
        episode_count,
        characters,
        visual_style,
        previous_hook=previous_hook,
    )
    messages = [
        {
            "role": "system",
            "content": (
                "คุณเป็นนักเขียนบทซีรีส์แนวตั้ง live-action ตอบกลับเป็น JSON เท่านั้น ห้าม markdown "
                "ห้ามสร้างตัวละครใหม่นอกรายการ และห้ามขอข้อความ/ซับไตเติล/โลโก้ในภาพ"
            ),
        },
        {"role": "user", "content": prompt},
    ]
    names = [c.name for c in characters]

    def _check(data):
        clean, errs = validate_script(data, names)
        if errs:
            return None, errs
        return (data, clean), []

    chat = gateway_chat_fn(api_key, origin=origin, timeout=90, model=llm_model)
    checked, _errors = call_with_retries(chat, messages, _check)
    if checked is None:
        return None
    raw_data, clean_scenes = checked
    return _build_draft_episode(
        raw_data,
        clean_scenes,
        episode_number=episode_number,
        characters=characters,
        visual_style=visual_style,
    )


def write_episode_with_openrouter(
    *,
    api_key: str,
    idea: str,
    genre: str,
    episode_number: int,
    episode_count: int,
    characters: list[DraftCharacter],
    visual_style: str,
) -> DraftEpisode | None:
    prompt = _script_prompt(idea, genre, episode_number, episode_count, characters, visual_style)
    for model in SCRIPT_MODELS:
        text = _openrouter_chat(api_key, model, prompt)
        draft = _draft_from_text(
            text,
            episode_number=episode_number,
            characters=characters,
            visual_style=visual_style,
        )
        if draft is not None:
            return draft
    return None


def _script_prompt(
    idea: str,
    genre: str,
    episode_number: int,
    episode_count: int,
    characters: list[DraftCharacter],
    visual_style: str,
    previous_hook: str = "",
) -> str:
    from app.services.ai_gateway_video import is_luxury_glam_scene

    roster = [
        {"name": c.name, "role": c.role_type, "look": c.appearance_prompt}
        for c in characters
    ]
    cont = f"\nปมจบตอนก่อนหน้า (ให้เล่าต่อเนื่องจากจุดนี้): {previous_hook}" if previous_hook.strip() else ""
    is_glam = is_luxury_glam_scene(visual_style, *(c.appearance_prompt for c in characters))
    if is_glam:
        visual_rule = (
            "(3) visual_prompt เขียนเป็นภาษาอังกฤษ 45-70 คำ สไตล์ Luxury Glam Allure (High-Fashion C-Drama / K-Drama CEO Romance) "
            "จัดบล็อกกิ้งในสถานที่หรูระดับ 5 ดาว (luxury hotel lobby, penthouse suite, teakwood & marble luxury villa, private lounge) "
            "สลับช็อต full-body luxury entrance walk อวดซิลูเอตชุดไฮแฟชั่น (champagne satin cocktail dress / ivory silk evening dress / bespoke 3-piece tailored suit) "
            "กับช็อต close-up romantic tension gaze แสง golden-hour อบอุ่น 85mm f/1.4 soft creamy bokeh โฟกัส 1 แอ็กชันชัดๆ ต่อฉาก ห้ามการ์ตูน/อนิเมะ/3D "
        )
    else:
        visual_rule = (
            "(3) visual_prompt เขียนเป็นภาษาอังกฤษ 45-70 คำ สไตล์ raw candid 35mm live-action Thai drama คนจริง แสงธรรมชาติ "
            "(ห้ามใช้คำ AI-gloss เช่น glowing neon, 8k, masterpiece, volumetric rays ยกเว้นฉากกลางคืน) โฟกัส 1 แอ็กชันชัดๆ ต่อฉาก ห้ามการ์ตูน/อนิเมะ/3D "
        )
    return (
        "คุณเป็นนักเขียนบทซีรีส์แนวตั้งภาษาไทยระดับ Production (สไตล์ละครสั้น ReelShort/DramaBox ที่จังหวะกระชับ เดือด สมจริง) ตอบเป็น JSON เท่านั้น ไม่มี markdown. "
        "สร้าง 1 ตอน ความยาว 8-12 ฉาก ฉากละ 6-10 วินาที (เหมาะกับการตัด Shot-Reverse-Shot ช็อตละ 2.5-3.5 วิ) ฉากแรกเป็น Hook แรงๆ ดึงคนดูใน 2 วิ ฉากสุดท้ายต้องเป็น cliffhanger หักมุมชวนกดดูตอนต่อไป. "
        "schema: {\"title\": str, \"cliffhanger_hook\": str, \"scenes\": [{\"scene_order\": int, "
        "\"duration_sec\": int, \"camera_movement\": str, \"dialogue_text\": str, "
        "\"speaker_name\": str, \"visual_prompt\": str}]}\n"
        "กฎเข้มงวด: (1) speaker_name ต้องเป็นชื่อจากรายการตัวละครด้านล่างเท่านั้น ห้ามแต่งตัวละครใหม่ "
        "(2) dialogue_text ต้องใส่แท็กอารมณ์นำหน้าเช่น 'นลิน: [เย็นชา] ...' ใช้ภาษาไทยธรรมชาติ คำกระชับ ตรงเพศตัวละคร (ค่ะ/ครับ) เหมาะกับซับ 14-18 ตัวอักษร/บรรทัด "
        f"{visual_rule}"
        "(4) ห้ามขอข้อความบนจอ ซับไตเติล หรือโลโก้ในภาพ "
        "(5) รักษาความต่อเนื่องของสถานที่และชุดจากฉากก่อนหน้า เว้นแต่บทระบุให้เปลี่ยน\n"
        f"แนว: {GENRE_LABELS.get(genre, genre)}\nไอเดีย: {idea}\n"
        f"ตอนที่ {episode_number} จาก {episode_count}{cont}\nCharacter bible: {json.dumps(roster, ensure_ascii=False)}\n"
        f"สไตล์ภาพ: {visual_style}"
    )


def _openrouter_chat(api_key: str, model: str, prompt: str) -> str:
    try:
        response = httpx.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": LLM_TEMPERATURE},
            timeout=25,
        )
        response.raise_for_status()
        body = response.json()
        return str(body["choices"][0]["message"]["content"])
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError):
        return ""


def _build_draft_episode(
    data: dict,
    clean_scenes: list[dict],
    *,
    episode_number: int,
    characters: list[DraftCharacter],
    visual_style: str,
) -> DraftEpisode | None:
    names = [c.name for c in characters]
    appearances = {c.name: c.appearance_prompt for c in characters}
    scenes: list[DraftScene] = []
    raw_scenes = clean_scenes[:8]
    total = len(raw_scenes) or 1
    for item in raw_scenes:
        order = int(item["scene_order"])
        speaker = str(item["speaker_name"] or "")
        dialogue = str(item["dialogue_text"] or "")
        provider, reason, _rate = recommend_scene_provider(
            order,
            total,
            bool(dialogue.strip()),
            is_climax=order == total - 1,
        )
        duration = snap_duration(provider, int(item["duration_sec"]))
        lock = appearances.get(speaker, "")
        visual = lint_prompt(
            str(item["visual_prompt"] or "vertical drama scene"),
            appearance_lock=lock,
            known_names=names,
            visual_style=visual_style,
        )
        scenes.append(
            DraftScene(
                scene_order=order,
                duration_sec=duration,
                camera_movement=str(item["camera_movement"] or "static")[:100],
                dialogue_text=dialogue,
                speaker_name=speaker,
                visual_prompt=visual,
                video_provider=provider,
                recommendation_reason=str(reason or "")[:255],
                scene_cost_usd=str(estimate_scene_cost(provider, duration)),
                is_climax=order == total,
            )
        )
    if not scenes:
        return None
    return DraftEpisode(
        episode_number=episode_number,
        title=str(data.get("title") or f"ตอนที่ {episode_number}")[:255],
        cliffhanger_hook=str(data.get("cliffhanger_hook") or scenes[-1].dialogue_text),
        scenes=scenes,
    )


def _draft_from_text(
    text: str,
    *,
    episode_number: int,
    characters: list[DraftCharacter],
    visual_style: str,
) -> DraftEpisode | None:
    data = _extract_json(text)
    if not data:
        return None
    names = [c.name for c in characters]
    clean_scenes, errors = validate_script(data, names)
    if not clean_scenes or any("not a JSON object" in e or "'scenes'" in e for e in errors):
        return None
    return _build_draft_episode(
        data,
        clean_scenes,
        episode_number=episode_number,
        characters=characters,
        visual_style=visual_style,
    )


def write_episode_with_gemini(
    *,
    api_key: str,
    idea: str,
    genre: str,
    episode_number: int,
    episode_count: int,
    characters: list[DraftCharacter],
    visual_style: str,
) -> DraftEpisode | None:
    prompt = _script_prompt(idea, genre, episode_number, episode_count, characters, visual_style)
    try:
        response = httpx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
            params={"key": api_key},
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=45,
        )
        response.raise_for_status()
        body = response.json()
        text = body["candidates"][0]["content"]["parts"][0]["text"]
    except (httpx.HTTPError, KeyError, IndexError, ValueError):
        return None
    return _draft_from_text(
        text,
        episode_number=episode_number,
        characters=characters,
        visual_style=visual_style,
    )
