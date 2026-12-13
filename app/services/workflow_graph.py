from __future__ import annotations

import json
import re
from pathlib import Path

from app.config import settings
from app.services.character_sheet import CHARACTER_REF_SLOTS, is_real_portrait, list_character_refs

TRANSITION_TYPES: dict[str, dict[str, str]] = {
    "last_frame_chain": {"label": "ต่อเฟรมสุดท้าย (I2V Chain)", "short": "🔗 Chain", "color": "blue"},
    "crossfade": {"label": "ซ้อนจาง (Crossfade)", "short": "✨ Fade", "color": "purple"},
    "hard_cut": {"label": "ตัดฉับ (Hard Cut)", "short": "✂️ Cut", "color": "gray"},
}

_BANNED_STYLE_RE = re.compile(r"\b(cartoon|anime|3d render|cgi|watermark|subtitle|text overlay|logo)\b", re.I)


def _graph_path(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id) / "workflow_graph.json"


def compute_consistency_score(
    scene,
    node: dict,
    character,
    location: dict | None,
    has_multi_refs: int = 0,
    prev_location_id: str = "",
) -> tuple[int, list[str]]:
    """คำนวณคะแนนความสอดคล้อง (0–100%) ก่อนส่งให้ Video Model เพื่อป้องกันภาพเพี้ยน."""
    score = 45
    notes: list[str] = []
    vp = (getattr(scene, "visual_prompt", "") or "").strip()

    if character is not None:
        score += 12
        ref_p = Path(character.reference_image_path) if character.reference_image_path else None
        if has_multi_refs >= 2:
            score += 20
        elif has_multi_refs == 1 or is_real_portrait(ref_p):
            score += 14
        else:
            notes.append("ตัวละครยังไม่มีรูปถ่ายจริง (แนะนำอัปโหลดรูปเพื่อล็อกหน้า I2V)")
    else:
        notes.append("ยังไม่ได้ผูกตัวละครหลักในซีนนี้")

    if location is not None:
        score += 13
    else:
        notes.append("ยังไม่ได้ผูกสถานที่จาก Location Bible")

    if len(vp) >= 35:
        score += 10
    else:
        notes.append("พรอมป์ภาพสั้นเกินไป ควรเพิ่มรายละเอียดแสง/การเคลื่อนไหว")

    if _BANNED_STYLE_RE.search(vp):
        score -= 18
        notes.append("พบคำต้องห้ามสไตล์การ์ตูน/3D/ข้อความในพรอมป์")

    if node.get("transition_to_next") == "last_frame_chain" and prev_location_id and location and location.get("id") != prev_location_id:
        score -= 8
        notes.append("เปลี่ยนสถานที่แต่ใช้ Last-Frame Chain — แนะนำเปลี่ยนเส้นเชื่อมเป็น Hard Cut")

    return max(0, min(100, score)), notes


def compile_deterministic_prompt(
    scene,
    node: dict,
    character=None,
    location: dict | None = None,
    prev_end_state: str = "",
) -> dict[str, str]:
    """ประกอบพรอมป์ 6 ช่องแบบ Deterministic จาก Workflow Graph เพื่อคุม LLM & Video Model ไม่ให้มั่ว."""
    raw_vp = _BANNED_STYLE_RE.sub("", (getattr(scene, "visual_prompt", "") or "").strip()).strip()
    subject_lock = (
        f"{character.name}: {character.appearance_prompt.strip()}"
        if character is not None and (character.appearance_prompt or "").strip()
        else "Authentic Thai live-action drama actor, natural skin texture with subtle pores"
    )
    wardrobe_lock = ""
    if node.get("ref_slot") == "outfit_alt":
        wardrobe_lock = "Wearing luxury evening gala outfit consistent with reference portrait."
    elif location and location.get("mood"):
        wardrobe_lock = f"Wardrobe consistent with {location.get('name', 'scene')} ({location.get('mood')})."

    env_lighting = (
        f"Location lock — {location['name']}: {location['prompt']}"
        if location and location.get("prompt")
        else "Cinematic soft volumetric lighting, authentic Bangkok drama set"
    )
    cam = (getattr(scene, "camera_movement", "") or "").strip() or "smooth cinematic dolly push-in, 85mm f/1.8 shallow depth of field"
    action_motion = raw_vp or "Subtle natural human breathing, expressive eye movement, authentic emotional performance"
    continuity = f"Continuing seamlessly from previous frame: {prev_end_state}." if prev_end_state else ""
    negative_guard = "cartoon, anime, 3d render, cgi, plastic skin, deformed face, text overlay, subtitles, watermark"

    parts = [p for p in (action_motion, subject_lock, wardrobe_lock, env_lighting, f"Camera: {cam}", continuity) if p]
    return {
        "subject_lock": subject_lock,
        "wardrobe_lock": wardrobe_lock,
        "action_motion": action_motion,
        "environment_lighting": env_lighting,
        "camera_lens": cam,
        "negative_guard": negative_guard,
        "final_prompt": " | ".join(parts)[:1450],
    }


def load_workflow_graph(series_id: int, episode_id: int, scenes: list, characters: list, locations: list[dict]) -> dict:
    """โหลด workflow_graph.json และซิงก์ให้ตรงกับรายการซีนล่าสุดเสมอ พร้อมคะแนนความสอดคล้อง."""
    saved: dict = {}
    p = _graph_path(series_id, episode_id)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                saved = raw
        except Exception:
            saved = {}

    saved_nodes = {int(n["scene_id"]): n for n in (saved.get("nodes") or []) if str(n.get("scene_id", "")).isdigit()}
    chars_by_id = {c.id: c for c in characters}
    locs_by_id = {str(loc.get("id")): loc for loc in locations}
    ref_counts = {c.id: len(list_character_refs(series_id, c.id)) for c in characters}

    ordered = sorted(scenes, key=lambda s: s.scene_order)
    nodes: list[dict] = []
    edges: list[dict] = []
    prev_loc = ""
    for idx, sc in enumerate(ordered):
        prev = saved_nodes.get(sc.id, {})
        loc_id = str(prev.get("location_id") or "")
        if loc_id not in locs_by_id:
            loc_id = ""
        ref_slot = str(prev.get("ref_slot") or "auto")
        if ref_slot != "auto" and ref_slot not in CHARACTER_REF_SLOTS:
            ref_slot = "auto"
        trans = str(prev.get("transition_to_next") or "last_frame_chain")
        if trans not in TRANSITION_TYPES:
            trans = "last_frame_chain"
        char_obj = chars_by_id.get(sc.speaker_character_id) if sc.speaker_character_id else None
        loc_obj = locs_by_id.get(loc_id) if loc_id else None
        score, notes = compute_consistency_score(
            sc,
            {"transition_to_next": trans},
            char_obj,
            loc_obj,
            has_multi_refs=ref_counts.get(char_obj.id, 0) if char_obj else 0,
            prev_location_id=prev_loc,
        )
        node = {
            "scene_id": sc.id,
            "order": sc.scene_order,
            "character_id": sc.speaker_character_id,
            "ref_slot": ref_slot,
            "location_id": loc_id,
            "transition_to_next": trans,
            "consistency_score": score,
            "consistency_notes": notes,
            "end_state": str(prev.get("end_state") or (sc.dialogue_text or sc.visual_prompt or "")[:120]),
        }
        nodes.append(node)
        if idx + 1 < len(ordered):
            edges.append({
                "from": sc.id,
                "to": ordered[idx + 1].id,
                "transition": trans,
                "continuity_lock": trans == "last_frame_chain",
            })
        prev_loc = loc_id

    avg_score = round(sum(n["consistency_score"] for n in nodes) / len(nodes)) if nodes else 0
    return {
        "episode_id": episode_id,
        "avg_consistency": avg_score,
        "nodes": nodes,
        "edges": edges,
    }


def save_workflow_graph(series_id: int, episode_id: int, nodes_in: list[dict]) -> dict:
    clean_nodes = []
    for n in nodes_in:
        try:
            sid = int(n.get("scene_id"))
        except (TypeError, ValueError):
            continue
        ref_slot = str(n.get("ref_slot") or "auto")
        if ref_slot != "auto" and ref_slot not in CHARACTER_REF_SLOTS:
            ref_slot = "auto"
        trans = str(n.get("transition_to_next") or "last_frame_chain")
        if trans not in TRANSITION_TYPES:
            trans = "last_frame_chain"
        clean_nodes.append({
            "scene_id": sid,
            "ref_slot": ref_slot,
            "location_id": str(n.get("location_id") or "")[:64],
            "transition_to_next": trans,
            "end_state": str(n.get("end_state") or "")[:200],
        })
    payload = {"episode_id": episode_id, "nodes": clean_nodes}
    p = _graph_path(series_id, episode_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def export_training_jsonl(series, episode, scenes: list, characters: list, locations: list[dict]) -> str:
    """ส่งออกข้อมูลซีนที่อนุมัติแล้วเป็นไฟล์ JSONL สำหรับนำเข้าเทรน / Few-Shot LLM Director."""
    graph = load_workflow_graph(series.id, episode.id, scenes, characters, locations)
    node_map = {n["scene_id"]: n for n in graph["nodes"]}
    chars_by_id = {c.id: c for c in characters}
    locs_by_id = {str(loc.get("id")): loc for loc in locations}
    lines: list[str] = []
    prev_end = ""
    for sc in sorted(scenes, key=lambda s: s.scene_order):
        if getattr(sc, "approval_status", "approved") != "approved":
            continue
        node = node_map.get(sc.id, {})
        char_obj = chars_by_id.get(sc.speaker_character_id) if sc.speaker_character_id else None
        loc_obj = locs_by_id.get(node.get("location_id", "")) if node.get("location_id") else None
        compiled = compile_deterministic_prompt(sc, node, char_obj, loc_obj, prev_end_state=prev_end)
        rec = {
            "series_title": series.title,
            "episode_number": episode.episode_number,
            "episode_title": episode.title,
            "scene_order": sc.scene_order,
            "duration_sec": sc.duration_sec,
            "dialogue": sc.dialogue_text or "",
            "graph_node": {
                "character": char_obj.name if char_obj else None,
                "ref_slot": node.get("ref_slot", "auto"),
                "location": loc_obj.get("name") if loc_obj else None,
                "transition_to_next": node.get("transition_to_next", "last_frame_chain"),
                "consistency_score": node.get("consistency_score", 0),
            },
            "compiled_prompt": compiled,
            "shot_plan": sc.shot_plan_data,
        }
        lines.append(json.dumps(rec, ensure_ascii=False))
        prev_end = node.get("end_state") or ""
    return "\n".join(lines) + ("\n" if lines else "")
