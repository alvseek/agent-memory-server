"""The reasoning index row: contract vectors for ``{uuid, name, conclusion}``.

The vectors are a shared artifact (`tests/conformance/reasoning_index_vectors.json`) that
Hermod's independent row shaper runs verbatim, so the two servers cannot derive a rule's
name or conclusion differently without one of them failing. Its checksum is pinned here;
changing a vector therefore has to be a deliberate edit in both repositories.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from munnin.business_services.memory_service import _reasoning_index_row
from munnin.data_entities.memory_record import RecordType, SharedRecord

#: sha256 of the shared artifact. If this fails, the vectors changed — either re-record it
#: here and in Hermod's copy, or restore the file.
VECTORS_SHA256 = "a92065bc8e3bb2389cad27f8d0399da77431e1c04e8f9b0345e5e33bf12be7d7"
VECTORS_PATH = pathlib.Path(__file__).resolve().parents[1] / "conformance" / (
    "reasoning_index_vectors.json"
)

VECTORS = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))["vectors"]


def test_artifact_checksum_is_pinned() -> None:
    digest = hashlib.sha256(VECTORS_PATH.read_bytes()).hexdigest()
    assert digest == VECTORS_SHA256


def test_vectors_cover_the_contract_surface() -> None:
    names = {vector["name"] for vector in VECTORS}
    for expected in (
        "current-format-display-name",
        "older-format-title-stands-in",
        "crlf-line-endings",
        "missing-marker-null-conclusion",
        "blank-conclusion-is-null",
        "none-declared-opt-out-is-null",
        "record-id-wins-over-body-uuid",
    ):
        assert expected in names


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_vector(vector: dict) -> None:
    record = vector["record"]
    row = _reasoning_index_row(
        SharedRecord(
            uuid=record["uuid"],
            user_id="",
            record_type=RecordType.reasoning,
            title=record["title"],
            full_content=record["content"],
        )
    )
    assert row == vector["expected"]
