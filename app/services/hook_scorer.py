from __future__ import annotations

import json
import re
from pathlib import Path

import httpx

from app.config import settings


def _score_path(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id) / "hook_score.json"


def load_hook_score(series_id: int, episode_id: int) -> dict | None:
    p = _score_path(series_id, episode_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _heuristic_score(title: str, hook: str, scenes: list[dict]) -> dict:
    """คำนวณคะแนนแบบ deterministic เมื่อไม่มีคีย์ LLM หรือ Gateway ออฟไลน์."""
    hook_score = 55
    cliff_score = 55
    tips: list[str] = []
    if scenes:
        first_dlg = (scenes[0].get("dialogue") or "").strip()
        first_vis = (scenes[0].get("visual") or "").strip()
        if first_dlg and len(first_dlg) <= 90:
            hook_score += 18
        if any(w in first_dlg for w in ("!", "?", "ตาย", "หลอก", "รู้", "เงิน", "แค้น", "หยุด", "ไม่")):
            hook_score += 15
        if first_vis and len(first_vis) > 25:
            hook_score += 7
        if not first_dlg:
            tips.append("ฉากแรกควรมีประโยคเปิดแรงๆ ภายใน 3 วินาทีแรกเพื่อดึงคนดูไม่ให้เลื่อนผ่าน")

        last_dlg = (scenes[-1].get("dialogue") or "").strip()
        if any(w in (hook + " " + last_dlg) for w in ("?", "!", "แต่", "ความลับ", "พรุ่งนี้", "ยังไม่จบ", "รู้", "แค้น", "เกม")):
            cliff_score += 22
        if hook.strip():
            cliff_score += 12
        else:
            tips.append("เพิ่มคำโปรยปมท้ายตอน (cliffhanger hook) เพื่อกระตุ้นให้คนกดดูตอนถัดไป")

        if len(scenes) < 4:
            tips.append("ตอนมีจำนวนฉากน้อย ลองแตกฉากสำคัญเพื่อเพิ่มจังหวะตัดสลับ")
    else:
        hook_score = 0
        cliff_score = 0
        tips.append("ยังไม่มีฉากในตอนนี้")

    if not tips:
        tips.append("โครงสร้าง Hook และปมท้ายตอนแข็งแรง พร้อมสำหรับเรนเดอร์จริง")

    return {
        "hook_score": min(100, max(0, hook_score)),
        "cliffhanger_score": min(100, max(0, cliff_score)),
        "pacing": "กระชับ" if 4 <= len(scenes) <= 10 else ("สั้น" if len(scenes) < 4 else "แน่น"),
        "tips": tips[:3],
        "source": "heuristic",
    }


def compute_and_save_hook_score(
    *,
    series_id: int,
    episode_id: int,
    title: str,
    cliffhanger_hook: str,
    scenes: list[dict],
    ai_gateway_key: str = "",
    origin: str = "https://ai.nutthawut.dev",
) -> dict:
    """ให้ LLM วิเคราะห์ Hook 3 วินาทีแรก, Cliffhanger ท้ายตอน และจังหวะการเล่าเรื่อง พร้อม fallback."""
    result: dict | None = None
    if ai_gateway_key.strip() and scenes:
        brief = "\n".join(
            f"ฉาก {i + 1} ({s.get('duration', 5)}s): บท=\"{(s.get('dialogue') or '')[:120]}\" | ภาพ=\"{(s.get('visual') or '')[:100]}\""
            for i, s in enumerate(scenes[:12])
        )
        sys_prompt = (
            "คุณเป็นบรรณาธิการซีรีส์สั้นแนวตั้ง (TikTok/Reels) วิเคราะห์ตอนต่อไปนี้แล้วให้คะแนน "
            "ตอบเป็น JSON เท่านั้น: "
            '{"hook_score": 0-100, "cliffhanger_score": 0-100, "pacing": "กระชับ|ช้า|แน่น", "tips": ["คำแนะนำสั้นๆ ภาษาไทย ไม่เกิน 3 ข้อ"]}'
        )
        for model_name in ("gemini-2.5-flash", "openai/gpt-oss-120b", "auto"):
            try:
                r = httpx.post(
                    f"{origin.rstrip('/')}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {ai_gateway_key.strip()}", "Content-Type": "application/json"},
                    json={
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": f"ชื่อตอน: {title}\nปมท้ายตอน: {cliffhanger_hook}\n\n{brief}"},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 500,
                    },
                    timeout=30,
                )
                if r.status_code != 200:
                    continue
                content = str((((r.json() or {}).get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                m = re.search(r"\{.*\}", content, re.S)
                if not m:
                    continue
                data = json.loads(m.group(0))
                result = {
                    "hook_score": min(100, max(0, int(data.get("hook_score") or 60))),
                    "cliffhanger_score": min(100, max(0, int(data.get("cliffhanger_score") or 60))),
                    "pacing": str(data.get("pacing") or "กระชับ")[:24],
                    "tips": [str(t)[:140] for t in (data.get("tips") or [])[:3]],
                    "source": model_name,
                }
                break
            except Exception:
                continue

    if result is None:
        result = _heuristic_score(title, cliffhanger_hook, scenes)

    p = _score_path(series_id, episode_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
