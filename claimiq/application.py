from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from pydantic import ValidationError
from pydantic_settings import SettingsError

from claimiq.core.config import Settings
from claimiq.core.database import Database
from claimiq.core.exceptions import (
    ConfigurationError,
    InitializationError,
    StorageError,
)
from claimiq.core.logging import ApplicationEvent, ApplicationLogging
from claimiq.extraction.router import ExtractionRouter
from claimiq.services import Services
from claimiq.storage.local import LocalStorage


@dataclass(frozen=True, slots=True)
class Application:
    settings: Settings
    database: Database
    extraction_router: ExtractionRouter
    storage: LocalStorage
    services: Services


@contextmanager
def create_application(settings: Settings | None = None) -> Iterator[Application]:
    """Start on context entry and release owned resources on exit."""
    if settings is None:
        try:
            settings = Settings()
        except (ValidationError, SettingsError, OSError, RuntimeError) as exc:
            raise ConfigurationError() from exc

    resources = ExitStack()
    app_logging = None
    try:
        try:
            app_logging = ApplicationLogging(settings)
            resources.callback(app_logging.close)
            storage = LocalStorage(settings)
            storage.initialize()
            app_logging.initialize()

            database = Database(settings)
            resources.callback(database.close)
            database.initialize()

            app = Application(
                settings,
                database,
                ExtractionRouter(settings),
                storage,
                Services.compose(database, storage),
            )
        except Exception as exc:
            if app_logging is not None:
                app_logging.record(ApplicationEvent.STARTUP_FAILED)
            if isinstance(exc, StorageError):
                raise
            raise InitializationError() from exc

        app_logging.record(ApplicationEvent.STARTED)
        try:
            yield app
        except BaseException:
            app_logging.record(ApplicationEvent.CONTEXT_FAILED)
            raise
        finally:
            app_logging.record(ApplicationEvent.STOPPED)
    except BaseException as exc:
        try:
            resources.close()
        except Exception:
            exc.add_note("An application resource also failed to close.")
        raise
    else:
        resources.close()
