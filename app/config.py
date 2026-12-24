from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Riesgos Ecuador Bot API"
    app_debug: bool = False
    app_root_path: str = ""
    database_url: str
    telegram_bot_token: SecretStr | None = None
    telegram_admin_user_ids: str = ""
    barridos_async: bool = False
    barridos_piloto: bool = False
    barridos_general_permanente: bool = False
    barridos_por_segundo: int = Field(20, ge=1, le=25)
    barridos_concurrencia: int = Field(15, ge=1, le=32)
    barridos_max_reintentos: int = Field(5, ge=0, le=10)
    db_pool_size: int = Field(5, ge=1, le=30)
    db_max_overflow: int = Field(10, ge=0, le=30)

    @field_validator("app_root_path")
    @classmethod
    def normalizar_app_root_path(cls, valor: str) -> str:
        valor = valor.strip()
        if not valor or valor == "/":
            return ""
        return f"/{valor.strip('/')}"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
