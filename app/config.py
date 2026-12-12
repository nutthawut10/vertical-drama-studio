from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(ROOT / ".env"), extra="ignore")

    app_name: str = "Vertical Drama Studio OS"
    secret_key: str = "change-me-in-env"
    fernet_key: str = ""
    database_url: str = "mysql+pymysql://user:pass@127.0.0.1:3306/vertical_drama_os?charset=utf8mb4"
    admin_email: str = "nutthawut@cook.co.th"
    admin_password: str = ""
    admin_name: str = "ณัฐวุฒิ มีกล้า"
    owner_username: str = "nutthawut10"
    owner_email: str = "nutthawut10@nutthawut.dev"
    owner_password: str = ""
    base_url: str = "http://127.0.0.1:8011"
    google_client_id: str = ""
    google_client_secret: str = ""
    storage_dir: str = ""
    seed_demo: bool = True
    openrouter_enabled: bool = False
    ai_gateway_url: str = "https://ai.nutthawut.dev"
    redis_url: str = "redis://127.0.0.1:6379/0"

    @property
    def storage_path(self) -> Path:
        path = Path(self.storage_dir) if self.storage_dir else ROOT / "storage"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def font_path(self) -> Path:
        return ROOT / "app" / "static" / "fonts" / "NotoSansThai-Regular.ttf"


settings = Settings()
