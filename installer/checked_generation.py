#!/usr/bin/env python3
"""Make the generation integrity check cheap without making it weaker.

Two separate savings (P2, slow skill proposals):

* ``read_once``: one check computes several digests and a safety scan over the same
  files. Inside this block each file is read from disk once and the bytes are reused.
  Nothing outlives the block, so every check still looks at the real bytes.
* ``pin_for_proposal``: recording or evaluating a proposal changes no installed skill,
  so a generation that already passed the full check is not read again while every file
  in it still has the same size, times and identity. Applying a proposal, running,
  leasing, rollback, verify and doctor never use this: they always do the full check.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

try:
    from . import generation_lifecycle as lifecycle
except ImportError:
    import generation_lifecycle as lifecycle

RECORD_SCHEMA_VERSION = 1
RECORD_FILENAME = "checked-generation.json"
MAX_HELD_BYTES = 256 * 1024 * 1024
_held = threading.local()


@contextlib.contextmanager
def read_once() -> Iterator[None]:
    """Within this block, ``read_bytes`` reads each file from disk once."""

    if getattr(_held, "files", None) is not None:
        yield
        return
    _held.files, _held.total = {}, 0
    try:
        yield
    finally:
        _held.files, _held.total = None, 0


def read_bytes(path: Path) -> bytes:
    files = getattr(_held, "files", None)
    if files is None:
        return Path(path).read_bytes()
    key = str(path)
    data = files.get(key)
    if data is None:
        data = Path(path).read_bytes()
        if _held.total + len(data) <= MAX_HELD_BYTES:
            files[key] = data
            _held.total += len(data)
    return data


def _files_fingerprint(generation: Path) -> str:
    """Hash of every entry's name, type, size, times and identity; reads no contents."""

    h = hashlib.sha256()
    pending = [str(generation)]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                info = os.lstat(entry.path)
                row = [
                    os.path.relpath(entry.path, generation), info.st_mode, info.st_size,
                    info.st_mtime_ns, info.st_ctime_ns, info.st_ino,
                ]
                if stat.S_ISLNK(info.st_mode):
                    row.append(os.readlink(entry.path))
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                h.update(json.dumps(row).encode("utf-8") + b"\n")
    return h.hexdigest()


def _checker_fingerprint() -> str:
    """Changes whenever the checks themselves or the trust policy change."""

    here = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for path in sorted(here.glob("*.py")) + [here.parent / "registry" / "trust-policy.json"]:
        h.update(path.name.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def _has_link(generation: Path) -> bool:
    """A link's target can change without changing the link, so never trust a record over one."""

    for folder, names, files in os.walk(generation):
        if any(os.path.islink(os.path.join(folder, name)) for name in names + files):
            return True
    return False


def pin_for_proposal(impl: Any, root: Path) -> Any:
    """Pin the active generation; read its files only if something changed since they last passed."""

    root = Path(root).resolve()
    generation_id = str(lifecycle.read_active_pointer(root)["generation_id"])
    generation = lifecycle.generation_path(root, generation_id)
    record_path = lifecycle.controller_path(root, RECORD_FILENAME)
    before: Optional[Dict[str, Any]] = None
    try:
        before = {
            "schema_version": RECORD_SCHEMA_VERSION,
            "generation_id": generation_id,
            "files": _files_fingerprint(generation),
            "checker": _checker_fingerprint(),
        }
        if json.loads(record_path.read_text(encoding="utf-8")) == before:
            manifest = lifecycle.read_generation_manifest(root, generation_id)
            digest = str(manifest.get("generation_digest_sha256", ""))
            if digest:
                return lifecycle.GenerationPin(generation_id, generation, manifest, digest)
    except (OSError, ValueError):
        pass  # No usable record: do the full check.

    pin = impl.pin_active_generation(root, impl.digest)
    try:
        # Record only what stayed still for the whole check.
        if (
            before is not None
            and pin.generation_id == generation_id
            and not _has_link(generation)
            and _files_fingerprint(generation) == before["files"]
        ):
            impl._atomic_json_write(record_path, before)
    except OSError:
        pass  # The record only saves time; a proposal must not fail because of it.
    return pin
