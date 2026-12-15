"""Full Series Export & Import Service (.zip bundle / standalone .json manifest).

Provides portable backup, transfer, and duplication of an entire Drama Studio
series including:
- Series metadata, characters, episodes, scenes, shot plans, and location bible
- All character portraits, ALL Multi-Ref Visual Pack slots (12 / 24+ slots),
  and custom voice samples (.wav / .mp3 + ref text)
- Series 9:16 & 16:9 cinema covers and channel watermark logo
- Location bible reference images
- Per-episode subtitle styles, audio settings, and workflow graphs

Rendered video files (.mp4, .mov, .mkv, .webm) are intentionally excluded so
bundles stay fast and lightweight (~30-120 MB even with 192+ portraits).
"""
from __future__ import annotations

import io
import json
import re
import secrets
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Episode, EpisodeScene, SeriesCharacter, SeriesProject, User
from app.services.bgm_engine import load_episode_audio_settings, save_episode_audio_settings
from app.services.character_sheet import character_ref_dir, portrait_path_for
from app.services.cover_generator import series_cover_path
from app.services.location_bible import list_locations
from app.services.subtitle_style import load_episode_subtitle_style, save_episode_subtitle_style
from app.services.tts_engine import voice_sample_path_for, voice_sample_ref_text
from app.services.workflow_graph import _graph_path as workflow_graph_path
from app.services.workflow_graph import save_workflow_graph

FORMAT_VERSION = "1.0"

# Security caps
MAX_BUNDLE_UPLOAD_BYTES = 300 * 1024 * 1024       # 300 MB compressed upload
MAX_BUNDLE_UNCOMPRESSED_BYTES = 300 * 1024 * 1024  # 300 MB decompressed total
MAX_SINGLE_ASSET_BYTES = 25 * 1024 * 1024          # 25 MB per asset file
MAX_ZIP_ENTRIES = 2000

_EXCLUDED_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".ts"})
_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_ALLOWED_AUDIO_EXTS = frozenset({".wav", ".mp3"})

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SLUG_STRIP_RE = re.compile(r"[^a-zA-Z0-9_-]+")

# Valid DB enum values (matching app/models.py)
_VALID_ASPECT_RATIOS = frozenset({"9:16", "4:5", "16:9"})
_VALID_ROUTING_MODES = frozenset({"auto_cost_optimizer", "manual"})
_VALID_ROLE_TYPES = frozenset({"protagonist", "antagonist", "supporting"})
_VALID_VIDEO_PROVIDERS = frozenset({
    "vast_ltx_25",
    "vast_wan_22",
    "cluster_split",
    "colab_l4",
    "colab_wan21",
    "colab_wan",
    "google_veo_lite",
    "kling_omni",
    "runway_gen4",
    "google_veo_fast",
    "google_veo_standard",
})


def safe_bundle_slug(title: str, max_len: int = 48) -> str:
    """Create an ASCII-safe filename slug for Content-Disposition downloads."""
    raw = (title or "").strip().lower().replace(" ", "_")
    slug = _SLUG_STRIP_RE.sub("_", raw).strip("_")
    return (slug[:max_len] or "series").strip("_") or "series"


def _clamp_str(val: Any, max_len: int, default: str = "") -> str:
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    return s[:max_len]


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _validate_zip_member_name(name: str) -> str | None:
    """Return normalized POSIX path if safe against zip-slip, else None."""
    if not name or "\x00" in name or "\\" in name:
        return None
    if name.startswith("/") or name.startswith("~"):
        return None
    p = PurePosixPath(name)
    if p.is_absolute():
        return None
    parts = p.parts
    if not parts:
        return None
    for part in parts:
        if part in ("", ".", "..") or ":" in part:
            return None
    return "/".join(parts)


def _is_within_dir(target: Path, base: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    remaining_budget: int,
    max_file_bytes: int = MAX_SINGLE_ASSET_BYTES,
) -> bytes:
    """Read a zip entry while strictly enforcing uncompressed byte limits."""
    limit = min(remaining_budget, max_file_bytes)
    if limit <= 0:
        raise ValueError("ขนาดไฟล์หลังแตกไฟล์เกินกำหนด (สูงสุด 300 MB)")
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("ขนาดไฟล์หลังแตกไฟล์เกินกำหนด (สูงสุด 300 MB)")
            chunks.append(chunk)
    return b"".join(chunks)


def _load_raw_workflow_graph(series_id: int, episode_id: int) -> dict | None:
    p = workflow_graph_path(series_id, episode_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("nodes"), list):
            return data
    except Exception:
        pass
    return None


def _resolve_export_portrait(series_id: int, character: SeriesCharacter) -> Path | None:
    """Find the best portrait file to bundle for a character."""
    p = portrait_path_for(series_id, character.id)
    if p.is_file() and p.stat().st_size > 0 and p.suffix.lower() in _ALLOWED_IMAGE_EXTS:
        return p
    if character.reference_image_path:
        rp = Path(character.reference_image_path)
        if rp.is_file() and rp.stat().st_size > 0 and rp.suffix.lower() in _ALLOWED_IMAGE_EXTS:
            return rp
    return None


def _write_bundle_zip(db: Session, series: SeriesProject, zf: zipfile.ZipFile) -> None:
    """Populate an open ZipFile with manifest.json and all portable series assets."""
    characters = (
        db.query(SeriesCharacter)
        .filter(SeriesCharacter.series_id == series.id)
        .order_by(SeriesCharacter.id.asc())
        .all()
    )
    episodes = (
        db.query(Episode)
        .filter(Episode.series_id == series.id)
        .order_by(Episode.episode_number.asc(), Episode.id.asc())
        .all()
    )

    series_dir = settings.storage_path / f"series_{series.id}"
    char_entries: list[dict[str, Any]] = []

    for ch in characters:
        # 1. Portrait
        has_portrait = False
        portrait_p = _resolve_export_portrait(series.id, ch)
        if portrait_p is not None:
            zf.write(
                portrait_p,
                arcname=f"assets/characters/{ch.id}_portrait.png",
                compress_type=zipfile.ZIP_STORED,
            )
            has_portrait = True

        # 2. ALL Multi-Ref Visual Pack slots (dynamically discovers all 12/24+ slots)
        ref_slots: list[str] = []
        rdir = character_ref_dir(series.id, ch.id)
        if rdir.is_dir():
            for ref_file in sorted(rdir.iterdir(), key=lambda x: x.name):
                if not ref_file.is_file() or ref_file.stat().st_size <= 0:
                    continue
                if ref_file.suffix.lower() not in _ALLOWED_IMAGE_EXTS:
                    continue
                slot_name = ref_file.stem
                if not _SAFE_TOKEN_RE.match(slot_name):
                    continue
                zf.write(
                    ref_file,
                    arcname=f"assets/characters/{ch.id}_refs/{slot_name}.png",
                    compress_type=zipfile.ZIP_STORED,
                )
                ref_slots.append(slot_name)

        # 3. Custom voice sample (.wav / .mp3) + reference text
        voice_ext = ""
        wav_p = voice_sample_path_for(series.id, ch.id)
        mp3_p = wav_p.with_suffix(".mp3")
        if wav_p.is_file() and wav_p.stat().st_size > 0:
            zf.write(
                wav_p,
                arcname=f"assets/characters/{ch.id}_voice.wav",
                compress_type=zipfile.ZIP_DEFLATED,
            )
            voice_ext = ".wav"
        elif mp3_p.is_file() and mp3_p.stat().st_size > 0:
            zf.write(
                mp3_p,
                arcname=f"assets/characters/{ch.id}_voice.mp3",
                compress_type=zipfile.ZIP_STORED,
            )
            voice_ext = ".mp3"
        ref_txt = voice_sample_ref_text(series.id, ch.id)

        char_entries.append({
            "id": ch.id,
            "name": ch.name,
            "role_type": ch.role_type,
            "appearance_prompt": ch.appearance_prompt,
            "voice_id": ch.voice_id,
            "has_portrait": has_portrait,
            "ref_slots": ref_slots,
            "voice_sample_ext": voice_ext,
            "voice_sample_ref_text": ref_txt,
        })

    # 4. Covers & Channel Logo
    covers_meta: dict[str, bool] = {}
    for ratio in ("9x16", "16x9"):
        cov_p = series_cover_path(series.id, ratio)
        if cov_p.is_file() and cov_p.stat().st_size > 0:
            zf.write(
                cov_p,
                arcname=f"assets/covers/cover_{ratio}.jpg",
                compress_type=zipfile.ZIP_STORED,
            )
            covers_meta[f"cover_{ratio}"] = True
        else:
            covers_meta[f"cover_{ratio}"] = False

    logo_p = series_dir / "channel_logo.png"
    if logo_p.is_file() and logo_p.stat().st_size > 0:
        zf.write(
            logo_p,
            arcname="assets/covers/channel_logo.png",
            compress_type=zipfile.ZIP_STORED,
        )
        covers_meta["channel_logo"] = True
    else:
        covers_meta["channel_logo"] = False

    # 5. Locations & Location reference images
    raw_locations = list_locations(series.id)
    loc_entries: list[dict[str, Any]] = []
    loc_dir = series_dir / "locations"
    for loc in raw_locations:
        loc_copy = dict(loc)
        loc_id = str(loc.get("id") or "").strip()
        asset_name = ""
        if loc_id and _SAFE_TOKEN_RE.match(loc_id):
            cand = loc_dir / f"{loc_id}.png"
            if not cand.is_file() and loc.get("ref_image_rel"):
                rel_cand = settings.storage_path / str(loc["ref_image_rel"])
                if rel_cand.is_file() and _is_within_dir(rel_cand, settings.storage_path):
                    cand = rel_cand
            if cand.is_file() and cand.stat().st_size > 0 and cand.suffix.lower() in _ALLOWED_IMAGE_EXTS:
                asset_name = f"{loc_id}{cand.suffix.lower()}"
                zf.write(
                    cand,
                    arcname=f"assets/locations/{asset_name}",
                    compress_type=zipfile.ZIP_STORED,
                )
        loc_copy["asset_filename"] = asset_name
        loc_entries.append(loc_copy)

    # 6. Episodes, Scenes & Per-Episode Configs
    episode_entries: list[dict[str, Any]] = []
    default_video_provider = "vast_ltx_25"
    found_provider = False

    for ep in episodes:
        scenes = (
            db.query(EpisodeScene)
            .filter(EpisodeScene.episode_id == ep.id)
            .order_by(EpisodeScene.scene_order.asc(), EpisodeScene.id.asc())
            .all()
        )
        scene_id_to_order = {sc.id: sc.scene_order for sc in scenes}
        scene_entries: list[dict[str, Any]] = []
        for sc in scenes:
            if not found_provider and sc.video_provider:
                default_video_provider = sc.video_provider
                found_provider = True
            shot_plan_val: Any = sc.shot_plan_data
            if shot_plan_val is None and sc.shot_plan:
                shot_plan_val = sc.shot_plan
            scene_entries.append({
                "old_id": sc.id,
                "scene_order": sc.scene_order,
                "duration_sec": sc.duration_sec,
                "camera_movement": sc.camera_movement or "",
                "dialogue_text": sc.dialogue_text or "",
                "visual_prompt": sc.visual_prompt or "",
                "speaker_old_char_id": sc.speaker_character_id,
                "video_provider": sc.video_provider,
                "recommendation_reason": sc.recommendation_reason or "",
                "shot_plan": shot_plan_val,
                "approval_status": sc.approval_status or "draft",
                "qa_notes": sc.qa_notes or "",
            })

        sub_style = load_episode_subtitle_style(series.id, ep.id)
        audio_cfg = load_episode_audio_settings(series.id, ep.id)
        wf_graph = _load_raw_workflow_graph(series.id, ep.id)
        if wf_graph and isinstance(wf_graph.get("nodes"), list):
            enriched_nodes = []
            for n in wf_graph["nodes"]:
                if isinstance(n, dict):
                    nc = dict(n)
                    sid = nc.get("scene_id")
                    if sid in scene_id_to_order:
                        nc["scene_order"] = scene_id_to_order[sid]
                    enriched_nodes.append(nc)
            wf_graph = {"nodes": enriched_nodes}

        episode_entries.append({
            "old_id": ep.id,
            "episode_number": ep.episode_number,
            "title": ep.title,
            "cliffhanger_hook": ep.cliffhanger_hook or "",
            "subtitle_style": sub_style,
            "audio_settings": audio_cfg,
            "workflow_graph": wf_graph,
            "scenes": scene_entries,
        })

    manifest = {
        "format_version": FORMAT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "series": {
            "old_id": series.id,
            "title": series.title,
            "genre": series.genre,
            "idea": series.idea or "",
            "synopsis": series.synopsis or "",
            "visual_style": series.visual_style,
            "target_audience": series.target_audience,
            "default_aspect_ratio": series.default_aspect_ratio,
            "routing_mode": series.routing_mode,
            "episode_target": series.episode_target,
            "video_provider": default_video_provider,
        },
        "covers": covers_meta,
        "characters": char_entries,
        "episodes": episode_entries,
        "locations": loc_entries,
    }

    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    zf.writestr("manifest.json", manifest_bytes, compress_type=zipfile.ZIP_DEFLATED)


def export_series_bundle_file(db: Session, series: SeriesProject) -> Path:
    """Build a portable .zip bundle in a temporary file and return its Path.

    Callers streaming the file should unlink the returned path after sending.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=f"drama_series_{series.id}_", suffix=".zip")
    tmp_path = Path(tmp_name)
    try:
        with open(fd, "wb") as raw_fp:
            with zipfile.ZipFile(raw_fp, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                _write_bundle_zip(db, series, zf)
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def export_series_bundle(db: Session, series: SeriesProject) -> bytes:
    """Build a portable .zip bundle in memory and return raw ZIP bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        _write_bundle_zip(db, series, zf)
    return buf.getvalue()


def _parse_bundle_input(
    raw_bytes: bytes,
    filename: str,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Validate and extract manifest dict + safe asset map from .zip or .json bytes."""
    if not raw_bytes:
        raise ValueError("ไฟล์ที่อัปโหลดว่างเปล่า")
    if len(raw_bytes) > MAX_BUNDLE_UPLOAD_BYTES:
        raise ValueError("ไฟล์มีขนาดใหญ่เกินกำหนด (สูงสุด 300 MB)")

    assets: dict[str, bytes] = {}
    is_zip = zipfile.is_zipfile(io.BytesIO(raw_bytes))

    if is_zip:
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r")
        except zipfile.BadZipFile as exc:
            raise ValueError("ไฟล์ .zip เสียหายหรือไม่ถูกต้อง") from exc

        with zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValueError(f"ไฟล์ .zip มีจำนวนไฟล์ย่อยมากเกินไป (สูงสุด {MAX_ZIP_ENTRIES})")

            declared_total = 0
            safe_entries: list[tuple[str, zipfile.ZipInfo]] = []
            for info in infos:
                if info.is_dir():
                    continue
                norm = _validate_zip_member_name(info.filename)
                if norm is None:
                    raise ValueError(f"พบพาธไฟล์ที่ไม่ปลอดภัยใน .zip: {info.filename!r}")
                if info.file_size < 0:
                    raise ValueError("ข้อมูลขนาดไฟล์ใน .zip ไม่ถูกต้อง")
                declared_total += info.file_size
                if declared_total > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                    raise ValueError("ขนาดไฟล์หลังแตกไฟล์เกินกำหนด (สูงสุด 300 MB)")
                safe_entries.append((norm, info))

            # Locate manifest.json
            manifest_entry: tuple[str, zipfile.ZipInfo] | None = None
            for norm, info in safe_entries:
                if norm == "manifest.json":
                    manifest_entry = (norm, info)
                    break
            if manifest_entry is None:
                raise ValueError("ไม่พบไฟล์ manifest.json ภายในชุดข้อมูล .zip")

            budget = MAX_BUNDLE_UNCOMPRESSED_BYTES
            manifest_raw = _read_zip_member_bounded(
                zf, manifest_entry[1], budget, max_file_bytes=20 * 1024 * 1024
            )
            budget -= len(manifest_raw)

            try:
                manifest = json.loads(manifest_raw.decode("utf-8-sig"))
            except Exception as exc:
                raise ValueError("ไฟล์ manifest.json ไม่ใช่ JSON ที่ถูกต้อง") from exc

            # Extract allowed asset files only (skip videos & unexpected files)
            for norm, info in safe_entries:
                if norm == "manifest.json" or not norm.startswith("assets/"):
                    continue
                ext = PurePosixPath(norm).suffix.lower()
                if ext in _EXCLUDED_VIDEO_EXTS:
                    continue
                if ext not in _ALLOWED_IMAGE_EXTS and ext not in _ALLOWED_AUDIO_EXTS:
                    continue
                data = _read_zip_member_bounded(zf, info, budget, max_file_bytes=MAX_SINGLE_ASSET_BYTES)
                budget -= len(data)
                if data:
                    assets[norm] = data
    else:
        if filename.lower().endswith(".zip"):
            raise ValueError("ไฟล์ .zip เสียหายหรือไม่ใช่ไฟล์ ZIP ที่ถูกต้อง")
        try:
            manifest = json.loads(raw_bytes.decode("utf-8-sig"))
        except Exception as exc:
            raise ValueError("รองรับเฉพาะไฟล์ .zip หรือ .json ของ Drama Studio เท่านั้น") from exc

    if not isinstance(manifest, dict):
        raise ValueError("โครงสร้าง manifest.json ไม่ถูกต้อง (ต้องเป็น JSON Object)")
    if not isinstance(manifest.get("series"), dict):
        raise ValueError("ไม่พบข้อมูล series ใน manifest.json")
    return manifest, assets


def import_series_bundle(
    db: Session,
    user: User,
    raw_bytes: bytes,
    filename: str = "bundle.zip",
) -> tuple[SeriesProject, dict[str, int]]:
    """Import a .zip series bundle or standalone .json manifest into a new SeriesProject.

    Creates a brand-new SeriesProject owned by ``user.id``, remaps all character/
    scene/location IDs, restores portraits, Multi-Ref slots, voice samples,
    covers, logo, locations, and per-episode settings.
    """
    manifest, assets = _parse_bundle_input(raw_bytes, filename)
    series_data: dict[str, Any] = manifest["series"]
    chars_data = manifest.get("characters") if isinstance(manifest.get("characters"), list) else []
    eps_data = manifest.get("episodes") if isinstance(manifest.get("episodes"), list) else []
    locs_data = manifest.get("locations") if isinstance(manifest.get("locations"), list) else []

    fallback_title = Path(filename or "Imported Series").stem.replace("_", " ").strip() or "Imported Series"
    aspect = str(series_data.get("default_aspect_ratio") or "9:16").strip()
    if aspect not in _VALID_ASPECT_RATIOS:
        aspect = "9:16"
    routing = str(series_data.get("routing_mode") or "auto_cost_optimizer").strip()
    if routing not in _VALID_ROUTING_MODES:
        routing = "auto_cost_optimizer"
    default_video_provider = str(series_data.get("video_provider") or "vast_ltx_25").strip()
    if default_video_provider not in _VALID_VIDEO_PROVIDERS:
        default_video_provider = "vast_ltx_25"

    new_series = SeriesProject(
        user_id=user.id,
        title=_clamp_str(series_data.get("title"), 255, default=fallback_title[:255]),
        genre=_clamp_str(series_data.get("genre"), 100, default="drama"),
        idea=_clamp_str(series_data.get("idea"), 20000, default="") or None,
        synopsis=_clamp_str(series_data.get("synopsis"), 20000, default="") or None,
        visual_style=_clamp_str(
            series_data.get("visual_style"),
            150,
            default="Cinematic Korean Vertical Drama, 8k, realistic lighting",
        ),
        default_aspect_ratio=aspect,
        routing_mode=routing,
        target_audience=_clamp_str(
            series_data.get("target_audience"),
            150,
            default="ผู้ชมซีรีย์สั้นอายุ 18-35",
        ),
        episode_target=_clamp_int(
            series_data.get("episode_target"),
            1,
            100,
            max(1, len(eps_data) or 10),
        ),
    )

    series_root: Path | None = None
    try:
        db.add(new_series)
        db.flush()

        series_root = settings.storage_path / f"series_{new_series.id}"
        series_root.mkdir(parents=True, exist_ok=True)

        images_restored = 0

        # 1. Create characters & restore portraits, ALL Multi-Ref slots, and voice samples
        old_to_new_char_id: dict[int, int] = {}
        char_count = 0
        for item in chars_data:
            if not isinstance(item, dict):
                continue
            cname = _clamp_str(item.get("name"), 100)
            if not cname:
                continue
            role = str(item.get("role_type") or "supporting").strip().lower()
            if role not in _VALID_ROLE_TYPES:
                role = "supporting"
            appearance = _clamp_str(item.get("appearance_prompt"), 10000, default=cname)
            voice_id = _clamp_str(item.get("voice_id"), 100, default="th-TH-PremwadeeNeural")

            ch = SeriesCharacter(
                series_id=new_series.id,
                name=cname,
                role_type=role,
                appearance_prompt=appearance,
                voice_id=voice_id,
            )
            db.add(ch)
            db.flush()
            char_count += 1

            raw_old_cid = item.get("id") if item.get("id") is not None else item.get("old_id")
            old_cid: int | None = None
            if raw_old_cid is not None:
                try:
                    old_cid = int(raw_old_cid)
                    old_to_new_char_id[old_cid] = ch.id
                except (TypeError, ValueError):
                    old_cid = None

            if old_cid is not None:
                # Portrait
                portrait_key = f"assets/characters/{old_cid}_portrait.png"
                portrait_bytes = assets.get(portrait_key)
                if portrait_bytes:
                    dest_p = portrait_path_for(new_series.id, ch.id)
                    if _is_within_dir(dest_p, series_root):
                        dest_p.parent.mkdir(parents=True, exist_ok=True)
                        dest_p.write_bytes(portrait_bytes)
                        ch.reference_image_path = str(dest_p)[:500]
                        images_restored += 1

                # Multi-Ref slots (restores ALL slots present in the bundle: 12, 24, or more)
                ref_prefix = f"assets/characters/{old_cid}_refs/"
                rdir = character_ref_dir(new_series.id, ch.id)
                for asset_key, asset_bytes in assets.items():
                    if not asset_key.startswith(ref_prefix):
                        continue
                    fname = asset_key[len(ref_prefix):]
                    if "/" in fname:
                        continue
                    slot_name = PurePosixPath(fname).stem
                    ext = PurePosixPath(fname).suffix.lower()
                    if not _SAFE_TOKEN_RE.match(slot_name) or ext not in _ALLOWED_IMAGE_EXTS:
                        continue
                    dest_slot = rdir / f"{slot_name}.png"
                    if _is_within_dir(dest_slot, series_root):
                        dest_slot.parent.mkdir(parents=True, exist_ok=True)
                        dest_slot.write_bytes(asset_bytes)
                        images_restored += 1
                        if slot_name == "front_neutral" and not ch.reference_image_path:
                            main_p = portrait_path_for(new_series.id, ch.id)
                            main_p.parent.mkdir(parents=True, exist_ok=True)
                            main_p.write_bytes(asset_bytes)
                            ch.reference_image_path = str(main_p)[:500]

                # Voice sample (.wav / .mp3) + reference text
                wav_bytes = assets.get(f"assets/characters/{old_cid}_voice.wav")
                mp3_bytes = assets.get(f"assets/characters/{old_cid}_voice.mp3")
                voice_dest = voice_sample_path_for(new_series.id, ch.id)
                if wav_bytes and _is_within_dir(voice_dest, series_root):
                    voice_dest.parent.mkdir(parents=True, exist_ok=True)
                    voice_dest.write_bytes(wav_bytes)
                elif mp3_bytes:
                    mp3_dest = voice_dest.with_suffix(".mp3")
                    if _is_within_dir(mp3_dest, series_root):
                        mp3_dest.parent.mkdir(parents=True, exist_ok=True)
                        mp3_dest.write_bytes(mp3_bytes)

                ref_txt = _clamp_str(item.get("voice_sample_ref_text"), 400)
                if ref_txt:
                    txt_dest = voice_dest.with_suffix(".txt")
                    if _is_within_dir(txt_dest, series_root):
                        txt_dest.parent.mkdir(parents=True, exist_ok=True)
                        txt_dest.write_text(ref_txt, encoding="utf-8")

        # 2. Restore covers & channel logo
        for asset_key, dest_path in (
            ("assets/covers/cover_9x16.jpg", series_cover_path(new_series.id, "9x16")),
            ("assets/covers/cover_16x9.jpg", series_cover_path(new_series.id, "16x9")),
            ("assets/covers/channel_logo.png", series_root / "channel_logo.png"),
        ):
            data = assets.get(asset_key)
            if data and _is_within_dir(dest_path, series_root):
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_bytes(data)
                images_restored += 1

        # 3. Restore locations & location reference images
        old_to_new_loc_id: dict[str, str] = {}
        restored_locations: list[dict[str, Any]] = []
        storage_root_resolved = settings.storage_path.resolve()
        for loc in locs_data:
            if not isinstance(loc, dict):
                continue
            lname = _clamp_str(loc.get("name"), 120)
            lprompt = _clamp_str(loc.get("prompt"), 800)
            if not lname or not lprompt:
                continue
            lmood = _clamp_str(loc.get("mood"), 80)
            raw_loc_id = str(loc.get("id") or "").strip()
            new_loc_id = raw_loc_id if _SAFE_TOKEN_RE.match(raw_loc_id) else secrets.token_hex(6)
            if raw_loc_id:
                old_to_new_loc_id[raw_loc_id] = new_loc_id

            ref_image_rel = ""
            asset_fname = str(loc.get("asset_filename") or "").strip()
            candidate_keys: list[str] = []
            if asset_fname and "/" not in asset_fname:
                candidate_keys.append(f"assets/locations/{asset_fname}")
            if raw_loc_id and _SAFE_TOKEN_RE.match(raw_loc_id):
                candidate_keys.append(f"assets/locations/{raw_loc_id}.png")
            for ck in candidate_keys:
                img_bytes = assets.get(ck)
                if img_bytes:
                    ext = PurePosixPath(ck).suffix.lower()
                    if ext not in _ALLOWED_IMAGE_EXTS:
                        ext = ".png"
                    loc_img_dest = series_root / "locations" / f"{new_loc_id}{ext}"
                    if _is_within_dir(loc_img_dest, series_root):
                        loc_img_dest.parent.mkdir(parents=True, exist_ok=True)
                        loc_img_dest.write_bytes(img_bytes)
                        ref_image_rel = loc_img_dest.resolve().relative_to(storage_root_resolved).as_posix()
                        images_restored += 1
                    break

            restored_locations.append({
                "id": new_loc_id,
                "name": lname,
                "prompt": lprompt,
                "mood": lmood,
                "ref_image_rel": ref_image_rel,
                "created_at": _clamp_str(
                    loc.get("created_at"),
                    64,
                    default=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            })

        if restored_locations:
            loc_json = series_root / "locations.json"
            loc_json.write_text(json.dumps(restored_locations, ensure_ascii=False, indent=2), encoding="utf-8")

        # 4. Create episodes, scenes, and restore subtitle/audio/workflow configs
        used_ep_numbers: set[int] = set()
        ep_count = 0
        scene_count = 0

        for ep_idx, ep_data in enumerate(eps_data, start=1):
            if not isinstance(ep_data, dict):
                continue
            ep_num = _clamp_int(ep_data.get("episode_number"), 1, 9999, ep_idx)
            while ep_num in used_ep_numbers:
                ep_num += 1
            used_ep_numbers.add(ep_num)

            ep = Episode(
                series_id=new_series.id,
                episode_number=ep_num,
                title=_clamp_str(ep_data.get("title"), 255, default=f"Episode {ep_num}"),
                cliffhanger_hook=_clamp_str(ep_data.get("cliffhanger_hook"), 10000, default="") or None,
                status="draft",
            )
            db.add(ep)
            db.flush()
            ep_count += 1

            old_to_new_scene_id: dict[int, int] = {}
            order_to_new_scene_id: dict[int, int] = {}
            scenes_raw = ep_data.get("scenes") if isinstance(ep_data.get("scenes"), list) else []

            for sc_idx, sc_data in enumerate(scenes_raw, start=1):
                if not isinstance(sc_data, dict):
                    continue
                sc_order = _clamp_int(sc_data.get("scene_order"), 1, 9999, sc_idx)
                duration_sec = _clamp_int(sc_data.get("duration_sec"), 1, 120, 6)
                camera = _clamp_str(sc_data.get("camera_movement"), 100) or None
                dialogue = _clamp_str(sc_data.get("dialogue_text"), 20000) or None
                visual_prompt = _clamp_str(
                    sc_data.get("visual_prompt"),
                    20000,
                    default="Cinematic live-action drama scene, natural lighting",
                )

                raw_speaker = (
                    sc_data.get("speaker_old_char_id")
                    if sc_data.get("speaker_old_char_id") is not None
                    else sc_data.get("speaker_character_id")
                )
                speaker_id: int | None = None
                if raw_speaker is not None:
                    try:
                        speaker_id = old_to_new_char_id.get(int(raw_speaker))
                    except (TypeError, ValueError):
                        speaker_id = None

                vp = str(sc_data.get("video_provider") or default_video_provider).strip()
                if vp not in _VALID_VIDEO_PROVIDERS:
                    vp = default_video_provider

                rec_reason = _clamp_str(sc_data.get("recommendation_reason"), 255) or None
                approval = _clamp_str(sc_data.get("approval_status"), 16, default="draft")
                qa_notes = _clamp_str(sc_data.get("qa_notes"), 500) or None

                raw_sp = sc_data.get("shot_plan")
                shot_plan_str: str | None = None
                if isinstance(raw_sp, (dict, list)):
                    shot_plan_str = json.dumps(raw_sp, ensure_ascii=False)
                elif isinstance(raw_sp, str) and raw_sp.strip():
                    shot_plan_str = raw_sp.strip()

                sc = EpisodeScene(
                    episode_id=ep.id,
                    scene_order=sc_order,
                    duration_sec=duration_sec,
                    camera_movement=camera,
                    dialogue_text=dialogue,
                    speaker_character_id=speaker_id,
                    visual_prompt=visual_prompt,
                    video_provider=vp,
                    recommendation_reason=rec_reason,
                    approval_status=approval,
                    shot_plan=shot_plan_str,
                    qa_notes=qa_notes,
                    status="pending",
                )
                db.add(sc)
                db.flush()
                scene_count += 1

                order_to_new_scene_id[sc_order] = sc.id
                raw_old_sid = sc_data.get("old_id") if sc_data.get("old_id") is not None else sc_data.get("id")
                if raw_old_sid is not None:
                    try:
                        old_to_new_scene_id[int(raw_old_sid)] = sc.id
                    except (TypeError, ValueError):
                        pass

            # Restore episode subtitle_style
            sub_cfg = ep_data.get("subtitle_style")
            if isinstance(sub_cfg, dict):
                try:
                    save_episode_subtitle_style(
                        new_series.id,
                        ep.id,
                        language=str(sub_cfg.get("language") or "th"),
                        preset=str(sub_cfg.get("preset") or "lakorn_clean"),
                        prompt_font=str(sub_cfg.get("prompt_font") or ""),
                        font_size=_clamp_int(sub_cfg.get("font_size"), 36, 76, 50),
                        enabled=bool(sub_cfg.get("enabled", True)),
                        hide_speaker=bool(sub_cfg.get("hide_speaker", True)),
                    )
                except Exception:
                    pass

            # Restore episode audio_settings
            aud_cfg = ep_data.get("audio_settings")
            if isinstance(aud_cfg, dict):
                try:
                    save_episode_audio_settings(
                        new_series.id,
                        ep.id,
                        bgm_mood=str(aud_cfg.get("bgm_mood") or "none"),
                        bgm_volume=float(aud_cfg.get("bgm_volume", 0.16)),
                        auto_duck=bool(aud_cfg.get("auto_duck", True)),
                        chain_frames=bool(aud_cfg.get("chain_frames", True)),
                        sfx_enabled=bool(aud_cfg.get("sfx_enabled", True)),
                        sfx_volume=float(aud_cfg.get("sfx_volume", 0.22)),
                        ambience_enabled=bool(aud_cfg.get("ambience_enabled", True)),
                        ambience_volume=float(aud_cfg.get("ambience_volume", 0.14)),
                        default_ambience=str(aud_cfg.get("default_ambience") or "auto"),
                        lip_sync=bool(aud_cfg.get("lip_sync", False)),
                    )
                except Exception:
                    pass

            # Restore episode workflow_graph (with remapped scene_id & location_id)
            wf_cfg = ep_data.get("workflow_graph")
            if isinstance(wf_cfg, dict) and isinstance(wf_cfg.get("nodes"), list):
                remapped_nodes: list[dict[str, Any]] = []
                for node in wf_cfg["nodes"]:
                    if not isinstance(node, dict):
                        continue
                    new_sid: int | None = None
                    raw_nsid = node.get("scene_id")
                    if raw_nsid is not None:
                        try:
                            new_sid = old_to_new_scene_id.get(int(raw_nsid))
                        except (TypeError, ValueError):
                            new_sid = None
                    if new_sid is None and node.get("scene_order") is not None:
                        try:
                            new_sid = order_to_new_scene_id.get(int(node["scene_order"]))
                        except (TypeError, ValueError):
                            new_sid = None
                    if new_sid is None:
                        continue
                    raw_nloc = str(node.get("location_id") or "").strip()
                    mapped_loc = old_to_new_loc_id.get(raw_nloc, raw_nloc)
                    remapped_nodes.append({
                        "scene_id": new_sid,
                        "ref_slot": str(node.get("ref_slot") or "auto"),
                        "location_id": mapped_loc,
                        "transition_to_next": str(node.get("transition_to_next") or "last_frame_chain"),
                        "end_state": str(node.get("end_state") or "")[:200],
                    })
                if remapped_nodes:
                    try:
                        save_workflow_graph(new_series.id, ep.id, remapped_nodes)
                    except Exception:
                        pass

        db.commit()
        summary = {
            "characters": char_count,
            "episodes": ep_count,
            "scenes": scene_count,
            "images_restored": images_restored,
            "locations": len(restored_locations),
        }
        return new_series, summary
    except Exception:
        db.rollback()
        if series_root is not None and series_root.is_dir():
            shutil.rmtree(series_root, ignore_errors=True)
        raise
