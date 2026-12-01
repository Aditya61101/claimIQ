from functools import lru_cache
from pathlib import Path
from typing import Literal

from platformdirs import user_data_path
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central application configuration for ClaimIQ."""

    model_config = SettingsConfigDict(
        env_prefix="CLAIMIQ_",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    data_dir: Path = Field(
        default_factory=lambda: user_data_path(
            appname="ClaimIQ",
            appauthor=False,
        )
    )

    @field_validator("data_dir")
    @classmethod
    def normalize_data_dir(cls, value: Path) -> Path:
        value = value.expanduser()

        if not value.is_absolute():
            raise ValueError("data_dir must be an absolute path")

        return value.resolve()

    @property
    def database_dir(self) -> Path:
        return self.data_dir / "database"

    @property
    def database_path(self) -> Path:
        return self.database_dir / "claimiq.db"

    @property
    def checkpoint_path(self) -> Path:
        return self.database_dir / "checkpoints.db"

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def policy_documents_dir(self) -> Path:
        return self.documents_dir / "policies"

    @property
    def claim_documents_dir(self) -> Path:
        return self.documents_dir / "claims"

    @property
    def indexes_dir(self) -> Path:
        return self.data_dir / "indexes"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def temp_dir(self) -> Path:
        return self.data_dir / "temp"

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    max_file_size_bytes: int = Field(default=50 * 1024 * 1024, gt=0)

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    ocr_language: str = Field(
        default="eng",
        min_length=1,
    )

    ocr_timeout_seconds: int = Field(
        default=60,
        gt=0,
    )

    tesseract_cmd: str | None = None

    ocr_max_image_dimension: int = Field(
        default=4000,
        ge=1000,
        le=8000,
    )

    pdf_render_dpi: int = Field(
        default=300,
        ge=72,
        le=400,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide application configuration."""

    return Settings()
