from abc import ABC, abstractmethod
from pathlib import Path

from claimiq.extraction.contracts import ExtractionResult


class BaseExtractor(ABC):
    """Common interface for raw document extractors."""

    @abstractmethod
    def extract(
        self,
        file_path: Path,
    ) -> ExtractionResult:
        """Extract source-aware content from a document."""
        raise NotImplementedError
