from claimiq.core.config import Settings, get_settings


def initialize_storage(settings: Settings | None = None) -> None:
    """Create the directories required by ClaimIQ."""

    if settings is None:
        settings = get_settings()

    directories = (
        settings.data_dir,
        settings.database_dir,
        settings.policy_documents_dir,
        settings.claim_documents_dir,
        settings.indexes_dir,
        settings.exports_dir,
        settings.logs_dir,
        settings.temp_dir,
    )

    for directory in directories:
        directory.mkdir(
            parents=True,
            exist_ok=True,
        )
