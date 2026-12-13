from __future__ import annotations

import json
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.services.ffmpeg_composer import _run, ffmpeg_path, stitch_shots_crossfade


def _episode_dir(series_id: int, episode_id: int) -> Path:
    return settings.storage_path / f"series_{int(series_id)}" / "episodes" / str(int(episode_id))


def _export_pack_path(series_id: int, episode_id: int) -> Path:
    return _episode_dir(series_id, episode_id) / "export_pack.json"


def _rel_media(path: Path) -> str:
    try:
        return path.resolve().relative_to(settings.storage_path.resolve()).as_posix()
    except ValueError:
        return ""


def _pick_teaser_clips(scenes: list) -> list[Path]:
    completed = [
        Path(s.clip_path)
        for s in sorted(scenes, key=lambda sc: sc.scene_order)
        if getattr(s, "clip_path", None) and Path(s.clip_path).is_file()
    ]
    n = len(completed)
    if n <= 5:
        return completed
    # Pick first, 2–3 middle climax scenes, and last (total 4–5 clips)
    indices = sorted({0, n // 3, n // 2, (2 * n) // 3, n - 1})
    return [completed[i] for i in indices[:5]]


def _build_teaser_caption(episode) -> tuple[str, str]:
    title = (getattr(episode, "title", "") or f"ตอนที่ {getattr(episode, 'episode_number', 1)}").strip()
    hook = (getattr(episode, "cliffhanger_hook", "") or "").strip()
    series = getattr(episode, "series", None)
    series_title = (getattr(series, "title", "") or "").strip() if series is not None else ""
    genre = (getattr(series, "genre", "") or "").strip() if series is not None else ""

    lines = []
    if series_title:
        lines.append(f"🎬 {series_title} — EP.{getattr(episode, 'episode_number', 1)}: {title}")
    else:
        lines.append(f"🎬 EP.{getattr(episode, 'episode_number', 1)}: {title}")
    if hook:
        lines.append(f"🔥 {hook}")
    lines.append("ดูเต็มตอนได้แล้ววันนี้! กดติดตามไว้ไม่พลาดตอนต่อไป 👇")

    tags = ["#ซีรีส์แนวตั้ง", "#ละครสั้น", "#VerticalDrama", "#TikTokDrama", "#Shorts", "#Reels"]
    genre_tag = {
        "romance": "#โรแมนติก",
        "revenge": "#แก้แค้น",
        "ceo": "#ท่านประธาน",
        "thriller": "#ระทึกขวัญ",
        "fantasy": "#แฟนตาซี",
        "comedy": "#ตลก",
    }.get(genre)
    if genre_tag:
        tags.insert(0, genre_tag)
    return "\n".join(lines), " ".join(tags)


def build_episode_teaser(episode, scenes: list) -> dict:
    """Build a 15–30s vertical teaser MP4 + thumbnail + social export pack from completed scene clips."""
    clips = _pick_teaser_clips(scenes)
    if not clips:
        raise ValueError("ยังไม่มีคลิปฉากที่เรนเดอร์เสร็จสำหรับสร้าง Teaser")

    folder = _episode_dir(episode.series_id, episode.id)
    folder.mkdir(parents=True, exist_ok=True)
    teaser_mp4 = folder / "teaser_9x16.mp4"
    teaser_thumb = folder / "teaser_thumb.jpg"

    ff = ffmpeg_path()
    trimmed_clips: list[Path] = []
    tmp_dir = Path(tempfile.mkdtemp(prefix=".tmp_teaser_", dir=str(folder)))
    try:
        for idx, clip in enumerate(clips, start=1):
            out = tmp_dir / f"part_{idx:02d}.mp4"
            _run(
                [
                    ff,
                    "-y",
                    "-i",
                    str(clip),
                    "-t",
                    "4.5",
                    "-vf",
                    "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,fps=24,format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "21",
                    "-c:a",
                    "aac",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-b:a",
                    "128k",
                    "-movflags",
                    "+faststart",
                    str(out),
                ]
            )
            if out.is_file() and out.stat().st_size > 1000:
                trimmed_clips.append(out)

        if not trimmed_clips:
            raise RuntimeError("ตัดคลิป Teaser ไม่สำเร็จ")

        if len(trimmed_clips) == 1:
            shutil.copy2(str(trimmed_clips[0]), str(teaser_mp4))
        else:
            stitch_shots_crossfade(trimmed_clips, teaser_mp4, fade_sec=0.3)

        # Extract thumbnail
        try:
            _run(
                [
                    ff,
                    "-y",
                    "-ss",
                    "0.5",
                    "-i",
                    str(teaser_mp4),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    str(teaser_thumb),
                ]
            )
        except Exception:
            try:
                _run(
                    [
                        ff,
                        "-y",
                        "-i",
                        str(teaser_mp4),
                        "-frames:v",
                        "1",
                        "-q:v",
                        "3",
                        str(teaser_thumb),
                    ]
                )
            except Exception:
                pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    caption, hashtags = _build_teaser_caption(episode)
    v = int(time.time())
    video_rel = _rel_media(teaser_mp4)
    thumb_rel = _rel_media(teaser_thumb) if teaser_thumb.is_file() else ""
    pack = {
        "teaser_video_rel": video_rel,
        "teaser_thumb_rel": thumb_rel,
        "teaser_video_url": f"/media/{video_rel}?v={v}" if video_rel else "",
        "teaser_thumb_url": f"/media/{thumb_rel}?v={v}" if thumb_rel else "",
        "caption": caption,
        "hashtags": hashtags,
        "full_caption": f"{caption}\n\n{hashtags}".strip(),
        "clip_count": len(trimmed_clips),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "v": v,
    }
    _export_pack_path(episode.series_id, episode.id).write_text(
        json.dumps(pack, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return pack


def load_export_pack(series_id: int, episode_id: int) -> dict | None:
    p = _export_pack_path(series_id, episode_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        video_rel = str(data.get("teaser_video_rel") or "")
        if video_rel and not (settings.storage_path / video_rel).is_file():
            return None
        return data
    except Exception:
        return None
