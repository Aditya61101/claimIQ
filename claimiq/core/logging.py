import logging
from enum import StrEnum
from logging.handlers import RotatingFileHandler
from pathlib import Path

from claimiq.core.config import Settings
from claimiq.core.filesystem import check_directory, check_private_file


class ApplicationEvent(StrEnum):
    STARTED = "application_started"
    STARTUP_FAILED = "application_startup_failed"
    CONTEXT_FAILED = "application_context_failed"
    STOPPED = "application_stopped"


def _check_log_paths(path: Path, backups: int) -> None:
    check_directory(path.parent)
    check_private_file(path)
    for index in range(1, backups + 1):
        check_private_file(path.with_name(f"{path.name}.{index}"))


class _ApplicationFileHandler(RotatingFileHandler):
    def doRollover(self) -> None:
        _check_log_paths(Path(self.baseFilename), self.backupCount)
        super().doRollover()

    def handleError(self, record: logging.LogRecord) -> None:
        """Drop failed writes without printing diagnostics to the host streams."""


class ApplicationLogging:
    """Own a single rotating handler for one application lifecycle."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # A standalone logger keeps handlers and levels local to this instance.
        self._logger = logging.Logger("claimiq.application", settings.log_level)
        self._logger.propagate = False
        self._handler: RotatingFileHandler | None = None

    def initialize(self) -> None:
        """Open the log file after the workspace directories have been created."""
        if self._handler is not None:
            return

        path = self._settings.logs_dir / "claimiq.log"
        _check_log_paths(path, 3)

        handler = _ApplicationFileHandler(
            path,
            maxBytes=1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        self._handler = handler
        try:
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            self._logger.addHandler(handler)
        except BaseException as exc:
            try:
                self.close()
            except Exception:
                exc.add_note("The application log handler also failed to close.")
            raise

    def record(self, event: ApplicationEvent) -> None:
        """Record only predefined events, without caller-supplied fields."""
        if not isinstance(event, ApplicationEvent):
            raise TypeError("Expected an ApplicationEvent")
        if self._handler is None:
            return

        level = (
            logging.ERROR
            if event
            in (ApplicationEvent.STARTUP_FAILED, ApplicationEvent.CONTEXT_FAILED)
            else logging.INFO
        )
        self._logger.log(level, event.value)

    def close(self) -> None:
        """Detach and close this application's handler."""
        if self._handler is not None:
            handler = self._handler
            self._handler = None
            try:
                self._logger.removeHandler(handler)
            finally:
                handler.close()
