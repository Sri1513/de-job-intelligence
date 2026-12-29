# src/core/ops_artifacts.py
"""Resume artifact storage for the ops orchestration (Day 4).

Artifacts are exact PDF bytes Friday rendered and verified. They live
OUTSIDE git under private/artifacts/ (gitignored, like the canonical
profile brief) and are addressed only by their ops.resume_artifacts
row id -- never by a caller-supplied path. storage_uri stores just
the bare file name ("<artifact-uuid>.pdf"); resolution rejects any
uri containing separators, so path traversal is impossible by
construction. Bytes are sha256-verified against the row before they
are served or attached: a mismatch is a hard stop, never a fallback
to some other resume.
"""
import hashlib
import uuid
from pathlib import Path

from src.core.config import BASE_DIR, settings


class ArtifactMissing(Exception):
    """Row exists but the file is gone (or uri is malformed)."""


class ArtifactMismatch(Exception):
    """File bytes do not match the sha256 recorded on the row."""


def artifact_dir() -> Path:
    path = Path(settings.OPS_ARTIFACT_DIR)
    return path if path.is_absolute() else BASE_DIR / path


def resolve_storage_path(storage_uri: str) -> Path:
    """Map a stored uri to a path inside the artifact dir, safely."""
    name = Path(storage_uri or "").name
    if not name or name != storage_uri or not name.endswith(".pdf"):
        raise ArtifactMissing(f"malformed storage_uri: {storage_uri!r}")
    base = artifact_dir().resolve()
    resolved = (base / name).resolve()
    if resolved.parent != base:
        raise ArtifactMissing(f"storage_uri escapes artifact dir: {storage_uri!r}")
    return resolved


def store_artifact_bytes(artifact_id: uuid.UUID, data: bytes) -> str:
    """Write PDF bytes under the artifact dir; return storage_uri."""
    directory = artifact_dir()
    directory.mkdir(parents=True, exist_ok=True)
    uri = f"{artifact_id}.pdf"
    target = directory / uri
    tmp = directory / f".{artifact_id}.tmp"
    tmp.write_bytes(data)
    tmp.replace(target)  # atomic: readers never see a partial PDF
    return uri


def load_verified_artifact(row: dict) -> bytes:
    """Read the artifact file and verify sha256 against its row."""
    path = resolve_storage_path(row["storage_uri"])
    if not path.is_file():
        raise ArtifactMissing(f"artifact file missing: {row['storage_uri']}")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != (row.get("sha256") or "").lower():
        raise ArtifactMismatch(
            f"sha256 mismatch for artifact {row.get('id')}: "
            f"row={row.get('sha256')} file={digest}"
        )
    return data
