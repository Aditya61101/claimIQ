from pathlib import Path

import pytest
from claimiq.core.config import Settings, get_settings
from pydantic import ValidationError


def test_default_data_directory():
    settings = Settings()

    assert isinstance(settings.data_dir, Path)
    assert settings.data_dir.is_absolute()


def test_custom_data_directory(tmp_path):
    settings = Settings(data_dir=tmp_path)

    assert settings.data_dir == tmp_path.resolve()


def test_derived_paths(tmp_path):
    settings = Settings(data_dir=tmp_path)

    root = tmp_path.resolve()

    assert settings.database_dir == root / "database"

    assert settings.database_path == root / "database" / "claimiq.db"

    assert settings.checkpoint_path == root / "database" / "checkpoints.db"

    assert settings.policy_documents_dir == root / "documents" / "policies"

    assert settings.claim_documents_dir == root / "documents" / "claims"

    assert settings.indexes_dir == root / "indexes"
    assert settings.exports_dir == root / "exports"
    assert settings.logs_dir == root / "logs"
    assert settings.temp_dir == root / "temp"


def test_environment_variable_override(
    tmp_path,
    monkeypatch,
):
    custom_dir = tmp_path / "custom-claimiq"

    monkeypatch.setenv(
        "CLAIMIQ_DATA_DIR",
        str(custom_dir),
    )

    settings = Settings()

    assert settings.data_dir == custom_dir.resolve()


def test_relative_path_rejected():
    with pytest.raises(
        ValidationError,
        match="absolute path",
    ):
        Settings(data_dir=Path("relative/path"))


def test_configuration_does_not_create_directories(
    tmp_path,
):
    target = tmp_path / "nonexistent"

    settings = Settings(data_dir=target)

    assert not settings.data_dir.exists()


def test_cached_settings():
    get_settings.cache_clear()

    try:
        first = get_settings()
        second = get_settings()

        assert first is second

    finally:
        get_settings.cache_clear()
