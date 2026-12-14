"""Shared, hash-bearing evidence primitives.

Digests produced here are stored in the live database, in manifests, and in
receipts. Any change to the byte output of these functions invalidates stored
evidence, so the formulas are fixed: canonical JSON is ``sort_keys=True``,
compact separators, ASCII-escaped, and UTF-8 encoded before SHA-256.

Formulas that differ on purpose (for example a ``sha256:`` prefix, a
``default=str`` encoder, or a ``Z`` datetime suffix) stay with their callers.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from decimal import Decimal
from pathlib import Path

_FILE_CHUNK_BYTES = 1024 * 1024


def canonical_json(payload: object) -> str:
    """Return the canonical compact JSON text used for evidence digests."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def canonical_sha256(payload: object) -> str:
    """Return the SHA-256 hex digest of the canonical JSON of ``payload``."""
    return sha256_hex(canonical_json(payload).encode("utf-8"))


def file_sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file's bytes; raise ``OSError`` if unreadable."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(_FILE_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def decimal_text(value: Decimal) -> str:
    """Return the normalized fixed-point text of a decimal; zero is ``"0"``."""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def optional_decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else decimal_text(value)


def paths_alias(first: Path, second: Path) -> bool:
    """Return whether two paths name the same file, resolved or hard-linked."""
    if first.resolve(strict=False) == second.resolve(strict=False):
        return True
    try:
        return first.exists() and second.exists() and os.path.samefile(first, second)
    except OSError:
        return False


def write_private_file(path: Path, payload: bytes, *, replace: bool) -> None:
    """Durably write ``payload`` to an owner-only (0600) file.

    With ``replace=False`` the file is created exclusively and an existing
    file raises ``FileExistsError``. With ``replace=True`` the bytes go to a
    private temporary file in the same directory that atomically replaces
    ``path``; the temporary file is removed on any failure.
    """
    if not replace:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            # Path-based: `os.fchmod` is missing on Windows before Python 3.13,
            # and the Windows host runs these writers.
            os.chmod(temporary_path, 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise
