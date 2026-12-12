from __future__ import annotations

from decimal import Decimal

from sqlalchemy import text

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models import Episode, EpisodeScene, SeriesCharacter, SeriesProject, User
from app.security import hash_password
from app.services.llm_scriptwriter import default_characters, write_season_local
from app.services.video_providers import estimate_scene_cost


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.email == settings.admin_email).one_or_none()
        if admin is None and settings.admin_password:
            admin = User(
                email=settings.admin_email,
                password_hash=hash_password(settings.admin_password),
                full_name=settings.admin_name,
                role="admin",
                plan_tier="studio",
                monthly_budget_usd=Decimal("100.00"),
                is_active=True,
                email_verified=True,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
        if settings.seed_demo and admin is not None and db.query(SeriesProject).filter(SeriesProject.user_id == admin.id).count() == 0:
            _seed_demo(db, admin)
        db.execute(text("SELECT 1"))
    finally:
        db.close()


def _seed_demo(db, admin: User) -> None:
    characters = default_characters("romance")
    synopsis, episodes = write_season_local(
        idea="สองคนที่เลิกกันไปแล้วมาเจออีกครั้งใต้ป้ายรถเมล์ตอนฝนหยุดพอดี",
        genre="romance",
        episode_count=3,
        characters=characters,
        visual_style="Cinematic Korean Vertical Drama, 8k, realistic lighting",
    )
    series = SeriesProject(
        user_id=admin.id,
        title="ฝนหยุดที่ป้ายรถเมล์",
        genre="romance",
        synopsis=synopsis,
        idea="สองคนที่เลิกกันไปแล้วมาเจออีกครั้งใต้ป้ายรถเมล์ตอนฝนหยุดพอดี",
        visual_style="Cinematic Korean Vertical Drama, 8k, realistic lighting",
        default_aspect_ratio="9:16",
        routing_mode="auto_cost_optimizer",
        target_audience="ผู้ชมซีรีย์สั้นอายุ 18-35",
        episode_target=3,
    )
    db.add(series)
    db.flush()
    char_ids: dict[str, int] = {}
    for character in characters:
        row = SeriesCharacter(
            series_id=series.id,
            name=character.name,
            role_type=character.role_type,
            appearance_prompt=character.appearance_prompt,
            voice_id=character.voice_id,
        )
        db.add(row)
        db.flush()
        char_ids[character.name] = row.id
    for draft in episodes:
        estimated = sum((estimate_scene_cost(s.video_provider, s.duration_sec) for s in draft.scenes), Decimal("0"))
        episode = Episode(
            series_id=series.id,
            episode_number=draft.episode_number,
            title=draft.title,
            cliffhanger_hook=draft.cliffhanger_hook,
            status="draft",
            estimated_cost_usd=estimated,
        )
        db.add(episode)
        db.flush()
        for scene in draft.scenes:
            db.add(
                EpisodeScene(
                    episode_id=episode.id,
                    scene_order=scene.scene_order,
                    duration_sec=scene.duration_sec,
                    camera_movement=scene.camera_movement,
                    dialogue_text=scene.dialogue_text,
                    speaker_character_id=char_ids.get(scene.speaker_name),
                    visual_prompt=scene.visual_prompt,
                    video_provider=scene.video_provider,
                    recommendation_reason=scene.recommendation_reason[:255],
                    scene_cost_usd=estimate_scene_cost(scene.video_provider, scene.duration_sec),
                    status="pending",
                )
            )
    db.commit()
