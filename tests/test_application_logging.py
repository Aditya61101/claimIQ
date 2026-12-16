import logging
import os

import pytest
from claimiq.core.config import Settings
from claimiq.core.logging import ApplicationEvent, ApplicationLogging


def test_logging_configuration_and_handler_lifecycle(tmp_path, capsys, caplog):
    settings = Settings(data_dir=tmp_path)
    app_logging = ApplicationLogging(settings)
    log_path = settings.logs_dir / "claimiq.log"
    assert not log_path.exists()

    settings.logs_dir.mkdir()
    root_handlers = list(logging.getLogger().handlers)
    try:
        app_logging.initialize()
        handler = app_logging._handler
        assert handler is not None
        stream = handler.stream
        assert stream.encoding == "utf-8"
        assert handler.maxBytes > 0
        assert handler.backupCount > 0

        app_logging.initialize()
        assert app_logging._logger.handlers == [handler]
        app_logging.record(ApplicationEvent.STARTED)
        assert log_path.read_text(encoding="utf-8").count("application_started") == 1
        with pytest.raises(TypeError, match="ApplicationEvent"):
            app_logging.record("untrusted message")
    finally:
        app_logging.close()

    app_logging.close()
    assert stream.closed
    assert not app_logging._logger.handlers
    assert logging.getLogger().handlers == root_handlers
    assert not caplog.records
    assert capsys.readouterr().out == ""
    app_logging.record(ApplicationEvent.STOPPED)
    assert "application_stopped" not in log_path.read_text(encoding="utf-8")


def test_logging_honors_settings_environment_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIQ_LOG_LEVEL", "warning")
    settings = Settings(data_dir=tmp_path)
    settings.logs_dir.mkdir()
    app_logging = ApplicationLogging(settings)
    app_logging.initialize()
    try:
        app_logging.record(ApplicationEvent.STARTED)
        app_logging.record(ApplicationEvent.CONTEXT_FAILED)
    finally:
        app_logging.close()

    contents = (settings.logs_dir / "claimiq.log").read_text(encoding="utf-8")
    assert "application_started" not in contents
    assert "ERROR application_context_failed" in contents


def test_logging_rotates_with_bounded_retention(tmp_path):
    settings = Settings(data_dir=tmp_path)
    settings.logs_dir.mkdir()
    app_logging = ApplicationLogging(settings)
    app_logging.initialize()
    try:
        handler = app_logging._handler
        assert handler is not None
        handler.maxBytes = 100
        for _ in range(20):
            app_logging.record(ApplicationEvent.STARTED)
    finally:
        app_logging.close()

    assert sorted(path.name for path in settings.logs_dir.iterdir()) == [
        "claimiq.log",
        "claimiq.log.1",
        "claimiq.log.2",
        "claimiq.log.3",
    ]


def test_logging_rollover_failure_keeps_private_diagnostics_off_host_streams(
    tmp_path, monkeypatch, capsys, caplog
):
    settings = Settings(data_dir=tmp_path / "private-workspace")
    settings.logs_dir.mkdir(parents=True)
    app_logging = ApplicationLogging(settings)
    app_logging.initialize()
    rollover_attempts = []
    try:
        handler = app_logging._handler
        assert handler is not None
        app_logging.record(ApplicationEvent.STARTED)
        handler.maxBytes = 1

        def fail_rollover():
            rollover_attempts.append(True)
            raise OSError(str(settings.logs_dir / "claimiq.log"))

        monkeypatch.setattr(handler, "doRollover", fail_rollover)
        monkeypatch.setattr(logging, "raiseExceptions", True)
        app_logging.record(ApplicationEvent.STARTED)
    finally:
        app_logging.close()

    assert rollover_attempts == [True]
    assert capsys.readouterr() == ("", "")
    assert not caplog.records


@pytest.mark.parametrize("name", ["claimiq.log", "claimiq.log.2"])
def test_logging_rejects_hardlinked_paths(tmp_path, name):
    settings = Settings(data_dir=tmp_path / "workspace")
    settings.logs_dir.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"private")
    try:
        os.link(outside, settings.logs_dir / name)
    except OSError as exc:
        pytest.skip(f"Hard links unavailable: {exc}")
    app_logging = ApplicationLogging(settings)
    try:
        with pytest.raises(OSError):
            app_logging.initialize()
    finally:
        app_logging.close()
    assert outside.read_bytes() == b"private"
