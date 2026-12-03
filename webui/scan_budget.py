"""Local scanning policy, independent of the upload worker and UI.

The legacy 10,000-entry bound is a user-notification boundary, not the
size of a transaction. The internal budgets are provisional and injectable.
"""
from dataclasses import dataclass
import time

LEGACY_CONFIRM_ENTRIES = 10_000
CONFIRM_SECONDS = 30
READ_CHUNK_BYTES = 1024 * 1024

@dataclass(frozen=True)
class ScanPolicy:
    confirm_entries: int = LEGACY_CONFIRM_ENTRIES
    confirm_seconds: int = CONFIRM_SECONDS
    batch_entries: int = 256
    batch_bytes: int = 256 * READ_CHUNK_BYTES
    batch_seconds: float = 5.0

    def __post_init__(self):
        if min(self.confirm_entries, self.confirm_seconds, self.batch_entries,
               self.batch_bytes, self.batch_seconds) <= 0:
            raise ValueError("scan limits must be positive")

class BatchBudget:
    """Soft elapsed-time/byte bounds at safe file boundaries.

    Work estimates represent possible disk reads, not memory allocation.
    An oversize file is allowed only as a singleton. An interrupted large
    file must be rehashed; this does not imply a serializable SHA state.
    """
    def __init__(self, policy, clock=time.monotonic):
        self.policy = policy
        self.clock = clock
        self.start = clock()
        self.count = 0
        self.estimated = 0
        self.read_bytes = 0

    def stop_reason(self, next_bytes):
        if next_bytes < 0:
            raise ValueError("negative work estimate")
        if not self.count:
            return None
        if self.count >= self.policy.batch_entries:
            return "entries"
        if self.estimated + next_bytes > self.policy.batch_bytes:
            return "bytes"
        if self.clock() - self.start >= self.policy.batch_seconds:
            return "time"
        return None

    def record(self, estimated, actual):
        if min(estimated, actual) < 0:
            raise ValueError("negative byte count")
        self.count += 1
        self.estimated += estimated
        self.read_bytes += actual

def confirmation_required(processed, next_exists, approved, policy):
    return bool(next_exists and not approved and processed >= policy.confirm_entries)
