import os
import subprocess
import sys
from logging import Logger

import pytest
from claimiq.application import create_application
from claimiq.core.config import Settings
from claimiq.core.database import Database
from claimiq.core.exceptions import (
    ConfigurationError,
    InitializationError,
    StorageError,
)
from claimiq.core.logging import ApplicationLogging
from claimiq.storage.local import DocumentCategory
from sqlalchemy import event, inspect, text


def test_import_has_no_workspace_side_effects(tmp_path):
    workspace = tmp_path / "workspace"
    subprocess.run(
        [sys.executable, "-c", "import claimiq.application"],
        env={**os.environ, "CLAIMIQ_DATA_DIR": str(workspace)},
        check=True,
    )
    assert not workspace.exists()


def test_application_resources_and_workflow(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "workspace")
    lifecycle = create_application(settings)
    closed = []
    close = Database.close

    def track_close(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(Database, "close", track_close)
    assert not settings.data_dir.exists()

    source = tmp_path / "document.txt"
    source.write_text("Synthetic document for testing.", encoding="utf-8")
    with lifecycle as app:
        assert app.settings is settings
        assert app.database.settings is settings
        assert app.extraction_router.settings is settings
        assert app.storage.settings is settings
        assert inspect(app.database.engine).get_table_names() == []
        imported = app.storage.import_file(source, DocumentCategory.POLICY)
        path = app.storage.lookup(DocumentCategory.POLICY, imported.storage_id)
        assert "Synthetic document" in app.extraction_router.extract(path).full_text
        with app.database.transaction() as session:
            assert session.execute(text("SELECT 1")).scalar_one() == 1

    assert closed == [app.database]
    log = (settings.logs_dir / "claimiq.log").read_text(encoding="utf-8")
    assert "application_started" in log
    assert "application_stopped" in log
    assert "document.txt" not in log


def test_application_configuration_error_is_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIQ_DATA_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("CLAIMIQ_MAX_FILE_SIZE_BYTES", "private-invalid-value")
    with pytest.raises(ConfigurationError) as error:
        with create_application():
            pytest.fail("Invalid configuration entered the application")
    assert error.value.to_public_error() == {
        "code": "configuration_error",
        "message": "ClaimIQ settings could not be loaded. Check the configuration.",
    }
    assert error.value.__cause__ is not None
    assert not (tmp_path / "workspace").exists()


def test_application_storage_failure_is_safe(tmp_path):
    target = tmp_path / "existing-file"
    target.touch()
    with pytest.raises(StorageError) as error:
        with create_application(Settings(data_dir=target)):
            pytest.fail("Invalid workspace entered the application")
    assert error.value.code == "storage_error"
    assert str(target) not in str(error.value)
    assert isinstance(error.value.__cause__, OSError)


@pytest.mark.parametrize("fail_to_close", [False, True])
def test_application_cleans_up_partially_initialized_resources(
    tmp_path, monkeypatch, fail_to_close
):
    settings = Settings(data_dir=tmp_path / "workspace")
    closed = []
    startup_failure = OSError(str(settings.database_path))
    initialize = Database.initialize
    close_database = Database.close
    close_logging = ApplicationLogging.close

    def fail_after_connect(self):
        initialize(self)
        raise startup_failure

    def track_database_close(self):
        closed.append("database")
        close_database(self)
        if fail_to_close:
            raise OSError("database cleanup failed")

    def track_logging_close(self):
        closed.append("logging")
        close_logging(self)

    monkeypatch.setattr(Database, "initialize", fail_after_connect)
    monkeypatch.setattr(Database, "close", track_database_close)
    monkeypatch.setattr(ApplicationLogging, "close", track_logging_close)
    with pytest.raises(InitializationError) as error:
        with create_application(settings):
            pytest.fail("Failed startup entered the application")

    assert error.value.code == "initialization_error"
    assert str(settings.database_path) not in str(error.value)
    assert error.value.__cause__ is startup_failure
    assert closed == ["database", "logging"]
    assert bool(getattr(error.value, "__notes__", ())) is fail_to_close
    log = settings.logs_dir / "claimiq.log"
    assert "application_startup_failed" in log.read_text(encoding="utf-8")
    assert str(settings.data_dir) not in log.read_text(encoding="utf-8")
    log.rename(log.with_suffix(".closed"))


def test_application_disposes_engine_on_database_constructor_failure(
    tmp_path, monkeypatch
):
    settings = Settings(data_dir=tmp_path / "workspace")
    disposed = []
    failure = RuntimeError("failed to configure database")

    def fail_after_engine_creation(database):
        event.listen(database.engine, "engine_disposed", disposed.append)
        with database.engine.connect():
            pass
        raise failure

    monkeypatch.setattr(Database, "_configure_sqlite", fail_after_engine_creation)
    with pytest.raises(InitializationError) as error:
        with create_application(settings):
            pytest.fail("Failed startup entered the application")

    assert error.value.__cause__ is failure
    assert len(disposed) == 1


def test_application_preserves_context_exception_and_closes(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "workspace")
    closed = []
    close = Database.close

    def track_close(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(Database, "close", track_close)
    failure = ValueError("private marker")
    with pytest.raises(ValueError) as error:
        with create_application(settings) as app:
            raise failure

    assert error.value is failure
    assert closed == [app.database]
    log = settings.logs_dir / "claimiq.log"
    contents = log.read_text(encoding="utf-8")
    assert "application_context_failed" in contents
    assert "private marker" not in contents
    log.rename(log.with_suffix(".closed"))


def test_application_instances_have_independent_workspaces(tmp_path):
    first_settings = Settings(data_dir=tmp_path / "first")
    second_settings = Settings(data_dir=tmp_path / "second")
    with create_application(first_settings) as first:
        with create_application(second_settings) as second:
            assert first.database is not second.database
            with first.database.transaction() as session:
                session.execute(text("CREATE TABLE first_only (id INTEGER)"))
            assert inspect(second.database.engine).get_table_names() == []

    for settings in (first_settings, second_settings):
        log = (settings.logs_dir / "claimiq.log").read_text(encoding="utf-8")
        assert log.count("application_started") == log.count("application_stopped") == 1


def test_application_log_open_failure_precedes_database_start(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    (settings.logs_dir / "claimiq.log").mkdir(parents=True)

    with pytest.raises(InitializationError) as error:
        with create_application(settings):
            pytest.fail("Failed logging startup entered the application")

    assert isinstance(error.value.__cause__, OSError)
    assert not settings.database_path.exists()


def test_application_closes_log_handler_after_partial_attachment(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "workspace")
    failure = RuntimeError("handler attachment failed")
    opened = []
    add_handler = Logger.addHandler

    def fail_after_attach(logger, handler):
        add_handler(logger, handler)
        if logger.name == "claimiq.application":
            opened.append((logger, handler, handler.stream))
            raise failure

    monkeypatch.setattr(Logger, "addHandler", fail_after_attach)
    with pytest.raises(InitializationError) as error:
        with create_application(settings):
            pytest.fail("Failed logging startup entered the application")

    assert error.value.__cause__ is failure
    [(logger, handler, stream)] = opened
    assert handler not in logger.handlers
    assert stream.closed
    assert not settings.database_path.exists()


def test_database_rollback_leaves_independent_file_import_intact(tmp_path):
    source = tmp_path / "document.txt"
    source.write_bytes(b"synthetic")
    settings = Settings(data_dir=tmp_path / "workspace")

    with create_application(settings) as app:
        with app.database.transaction() as session:
            session.execute(text("CREATE TABLE test_records (id INTEGER)"))
        with pytest.raises(RuntimeError, match="stop transaction"):
            with app.database.transaction() as session:
                session.execute(text("INSERT INTO test_records VALUES (1)"))
                imported = app.storage.import_file(source, DocumentCategory.CLAIM)
                raise RuntimeError("stop transaction")

        with app.database.session() as session:
            assert (
                session.execute(text("SELECT count(*) FROM test_records")).scalar_one()
                == 0
            )
        assert (
            app.storage.lookup(DocumentCategory.CLAIM, imported.storage_id).read_bytes()
            == b"synthetic"
        )
