"""Verified artifact identities and bounded process-local verification proofs."""

from collections import OrderedDict
from sys import getsizeof
from threading import Lock
from uuid import UUID

from claimiq.evaluation.contracts import digest

PROOF_LIMIT = 16
PROOF_BYTES = 48  # One UUID and one SHA-256 per entry.


def journal_identity(context) -> tuple:
    """Use only artifacts whose stored content was verified by the loader."""
    return (
        context.identity.evaluation_id.hex,
        context.snapshot.workflow,
        context.identity.snapshot_sha256,
        context.snapshot.schema_version,
        context.snapshot.calculator_version,
        context.snapshot.result_version,
        tuple(
            (
                task.row.id.hex,
                task.row.status.value,
                digest(task.row.request_payload),
                task.row.response_sha256,
            )
            for task in context.tasks
        ),
        tuple((row.id.hex, row.key, row.digest) for row in context.receipts),
    )


class ResultProofs:
    """An LRU owned by one workspace service. No audit or source data is retained."""

    def __init__(self) -> None:
        self._entries: OrderedDict[bytes, bytes] = OrderedDict()
        self._lock = Lock()

    def matches(self, run_id: UUID, fingerprint: bytes) -> bool:
        key = run_id.bytes
        with self._lock:
            if self._entries.get(key) != fingerprint:
                self._entries.pop(key, None)
                return False
            self._entries.move_to_end(key)
            return True

    def remember(self, run_id: UUID, fingerprint: bytes) -> None:
        if len(fingerprint) != 32:
            raise ValueError("A verified result fingerprint must be a SHA-256 digest.")
        key = run_id.bytes
        with self._lock:
            self._entries[key] = fingerprint
            self._entries.move_to_end(key)
            if len(self._entries) > PROOF_LIMIT:
                self._entries.popitem(last=False)

    def discard(self, run_id: UUID) -> None:
        with self._lock:
            self._entries.pop(run_id.bytes, None)

    def retained_bytes(self) -> int:
        """Measure the mapping and all retained keys and fingerprints."""
        with self._lock:
            return getsizeof(self._entries) + sum(
                getsizeof(key) + getsizeof(value)
                for key, value in self._entries.items()
            )
