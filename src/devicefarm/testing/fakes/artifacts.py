"""In-memory ArtifactStore with sequential IDs so tests are deterministic."""

from __future__ import annotations

import hashlib

from devicefarm.contracts.errors import ArtifactNotFound
from devicefarm.contracts.ids import ArtifactId
from devicefarm.contracts.models import ArtifactMeta, ArtifactRecord
from devicefarm.contracts.protocols import Clock


class FakeArtifactStore:
    """Keeps content and records in dicts; content is copied so callers cannot mutate it."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._content: dict[ArtifactId, bytes] = {}
        self._records: dict[ArtifactId, ArtifactRecord] = {}

    async def put(self, content: bytes, meta: ArtifactMeta) -> ArtifactRecord:
        artifact_id = ArtifactId(f"art-{len(self._records) + 1:04d}")
        record = ArtifactRecord(
            id=artifact_id,
            meta=meta,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            created_at=self._clock.now(),
        )
        self._content[artifact_id] = bytes(content)
        self._records[artifact_id] = record
        return record

    async def get(self, artifact_id: ArtifactId) -> bytes:
        self._require(artifact_id)
        return self._content[artifact_id]

    async def record(self, artifact_id: ArtifactId) -> ArtifactRecord:
        self._require(artifact_id)
        return self._records[artifact_id]

    def _require(self, artifact_id: ArtifactId) -> None:
        if artifact_id not in self._records:
            raise ArtifactNotFound(
                f"artifact {artifact_id} does not exist", {"artifact_id": artifact_id}
            )
