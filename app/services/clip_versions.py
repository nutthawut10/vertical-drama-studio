from __future__ import annotations

import shutil
import time
from datetime import datetime
from pathlib import Path

from app.config import settings

MAX_VERSIONS_PER_SCENE = 3


def versions_dir(series_id: int, episode_id: int, scene_id: int) -> Path:
    return (
        settings.storage_path
        / f"series_{series_id}"
        / "episodes"
        / str(episode_id)
        / "versions"
        / f"scene_{scene_id}"
    )


def archive_clip_version(series_id: int, episode_id: int, scene_id: int, clip_path: Path | None) -> Path | None:
    """เก็บสำรองคลิปฉากเดิมก่อนเรนเดอร์ทับ (สูงสุด 3 เวอร์ชันล่าสุด)."""
    if clip_path is None or not clip_path.is_file() or clip_path.stat().st_size < 1000:
        return None
    vdir = versions_dir(series_id, episode_id, scene_id)
    vdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = vdir / f"v_{stamp}.mp4"
    # Avoid collision when archiving rapidly
    if dest.exists():
        dest = vdir / f"v_{stamp}_{int(time.time() * 1000) % 1000}.mp4"
    try:
        shutil.copy2(clip_path, dest)
        # Prune oldest beyond MAX_VERSIONS_PER_SCENE
        existing = sorted(vdir.glob("v_*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[MAX_VERSIONS_PER_SCENE:]:
            old.unlink(missing_ok=True)
        return dest
    except Exception:
        dest.unlink(missing_ok=True)
        return None


def list_clip_versions(series_id: int, episode_id: int, scene_id: int) -> list[dict]:
    vdir = versions_dir(series_id, episode_id, scene_id)
    if not vdir.is_dir():
        return []
    root = settings.storage_path.resolve()
    items: list[dict] = []
    for p in sorted(vdir.glob("v_*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            st = p.stat()
            rel = p.resolve().relative_to(root).as_posix()
            items.append({
                "name": p.name,
                "url": f"/media/{rel}?v={int(st.st_mtime)}",
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "label": datetime.fromtimestamp(st.st_mtime).strftime("%d/%m %H:%M"),
            })
        except Exception:
            continue
    return items


def restore_clip_version(series_id: int, episode_id: int, scene_id: int, version_name: str, target_clip: Path) -> bool:
    """กู้คืนคลิปเวอร์ชันเก่ากลับมาเป็นคลิปหลักของฉาก (พร้อมเก็บเวอร์ชันปัจจุบันเข้าคลังก่อน)."""
    safe_name = Path(version_name or "").name
    if not safe_name.startswith("v_") or not safe_name.endswith(".mp4"):
        return False
    src = versions_dir(series_id, episode_id, scene_id) / safe_name
    if not src.is_file():
        return False
    target_clip.parent.mkdir(parents=True, exist_ok=True)
    # Copy requested version to temp BEFORE archiving current clip, because archiving prunes oldest!
    tmp = target_clip.with_suffix(".restore.tmp.mp4")
    shutil.copy2(src, tmp)
    try:
        if target_clip.is_file():
            archive_clip_version(series_id, episode_id, scene_id, target_clip)
        shutil.move(str(tmp), str(target_clip))
    finally:
        tmp.unlink(missing_ok=True)
    # Bump mtime so browser cache-busting updates immediately
    now = time.time()
    try:
        import os

        os.utime(target_clip, (now, now))
    except OSError:
        pass
    return True
