"""Record references, defined in the shared Memory package."""

from valaskjalf_memory.references import (
    AmbiguousRecordReference,
    InvalidRecordReference,
    RecordCandidate,
    normalize_prefix,
    uuid_candidate,
)

__all__ = [
    "AmbiguousRecordReference",
    "InvalidRecordReference",
    "RecordCandidate",
    "normalize_prefix",
    "uuid_candidate",
]
