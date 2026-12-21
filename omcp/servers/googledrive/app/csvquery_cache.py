# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Generation snapshot cache for Drive CSV queries.

One Drive file (or one resolved Sheets tab) maps to one cache directory holding
numbered *generations*: ``gen-N.duckdb`` plus its metadata sidecar and its
reader lock. A published symlink named ``current`` names the generation new
queries should use.

The cache exists so an unchanged remote file is answered from the DuckDB file
that is already on disk: the hit path only reads metadata and takes that
generation's shared lock, so it never downloads, never rebuilds, and never
touches ``rebuild.lock``.

Refreshing is the only writing path. It serializes on a per-key exclusive
``rebuild.lock``, rechecks freshness (so callers that queued behind another
process's rebuild reuse what that process just published), builds into temp
names, fsyncs, and flips ``current`` with an atomic rename. Published files are
never rewritten in place, so a query holding an older generation keeps reading a
consistent database; cleanup only unlinks an unpublished generation whose reader
lock can be taken exclusively without blocking, or one that has no lock file at
all — the lock inode is created before any data, so its absence proves no reader
ever reached that generation.

Filesystem names are a SHA-256 digest of the Drive identity, so raw file ids —
which are attacker-influenced strings — never become path components.
"""

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .csvquery_sql import SNAPSHOT_RECIPE

CACHE_DIR_ENV = 'GOOGLE_DRIVE_CSVQUERY_CACHE_DIR'

#: Container volume mount used when the environment does not override it.
DEFAULT_CACHE_DIR = Path('/var/lib/mcp-googledrive/csvquery')

CURRENT_LINK_NAME = 'current'
REBUILD_LOCK_NAME = 'rebuild.lock'

_GENERATION_PATTERN = re.compile(r'^gen-(\d+)$')
_TEMP_PREFIX = '.tmp-'

# A lock-free selection can lose a race with a concurrent flip. Retrying is
# cheap and bounded; exhausting the attempts means something is thrashing.
_MAX_SELECTION_ATTEMPTS = 5


class CsvQueryCacheError(Exception):
    """The snapshot cache could not publish or select a usable generation."""


@dataclass(frozen=True)
class RemoteSnapshot:
    """Fresh Drive identity used to decide hit versus refresh.

    ``sheet_id`` is the resolved numeric tab id for native spreadsheets and
    ``None`` for uploaded CSV/TSV; it is part of the cache identity so renaming
    a tab does not fork the cache. ``md5_checksum`` and ``version`` are optional
    because Google omits them for some file kinds.
    """

    file_id: str
    name: str
    mime_type: str
    modified_time: str
    md5_checksum: str | None
    version: str | None
    sheet_id: int | None
    sheet_title: str | None


#: A refresh builds the database at the given path and may return the identity
#: it actually observed while fetching (for example a tab renamed since the last
#: snapshot). Returning ``None`` keeps the identity the caller asked for.
RefreshFn = Callable[[Path], 'RemoteSnapshot | None']


@dataclass(frozen=True)
class SnapshotHandle:
    """Locked read-only generation selected for one query.

    ``snapshot_at`` is when *this* generation was built, not when it was
    selected, so a hit keeps reporting the original build time. The generation's
    shared reader lock is held for as long as the :func:`snapshot` block runs.
    """

    database_path: Path
    snapshot_at: str
    cache: Literal['hit', 'refresh']


def cache_root() -> Path:
    """Return the configured cache root for this Drive identity.

    Read per call rather than cached at import so a redeployed container (and
    tests) can point the cache at another directory.
    """
    raw = os.environ.get(CACHE_DIR_ENV, '').strip()
    return Path(raw) if raw else DEFAULT_CACHE_DIR


def key_directory(remote: RemoteSnapshot) -> Path:
    """Return the cache directory that holds one file/tab's generations."""
    return cache_root() / _key_digest(remote)


@contextmanager
def snapshot(
    remote: RemoteSnapshot,
    *,
    refresh: RefreshFn,
) -> Iterator[SnapshotHandle]:
    """Reuse a fresh generation or publish and lock one new generation.

    ``refresh`` is handed a path that does not exist yet and must create a valid
    DuckDB database there; it is called only while this process holds the
    per-key rebuild lock, so concurrent stale callers download once. A refresh
    that raises (for example an oversize download) leaves the published
    generation untouched. It may return a corrected :class:`RemoteSnapshot` to
    publish — a tab renamed since the last snapshot, say — as long as the
    identity that keys the cache is unchanged.

    The yielded handle's database file is protected by a shared lock for the
    duration of the block and released on exit, so a concurrent refresh can
    publish a newer generation but cannot delete the one being queried.
    """
    key_dir = key_directory(remote)
    key_dir.mkdir(parents=True, exist_ok=True)
    handle, lock_fd = _acquire(remote, key_dir, refresh)
    try:
        yield handle
    finally:
        # Closing the descriptor releases this generation's shared flock.
        os.close(lock_fd)


def _acquire(
    remote: RemoteSnapshot,
    key_dir: Path,
    refresh: RefreshFn,
) -> tuple[SnapshotHandle, int]:
    """Return a locked handle plus the file descriptor holding its shared lock."""
    selected = _select_fresh(remote, key_dir)
    if selected is not None:
        return selected
    return _refresh_generation(remote, key_dir, refresh)


def _select_fresh(remote: RemoteSnapshot, key_dir: Path) -> tuple[SnapshotHandle, int] | None:
    """Lock the published generation when it still matches the remote file.

    Returns ``None`` when there is nothing fresh to reuse, which is the caller's
    signal to refresh. Because no rebuild lock is held here, ``current`` can flip
    between reading metadata and taking the shared lock; the selection is
    re-verified under the lock and retried when it raced.
    """
    for _ in range(_MAX_SELECTION_ATTEMPTS):
        generation = _read_current(key_dir)
        if generation is None:
            return None

        meta = _read_meta(key_dir, generation)
        if meta is None or not _matches_remote(meta, remote):
            return None

        database_path = _database_path(key_dir, generation)
        if not database_path.is_file():
            return None

        lock_fd = _open_shared(_readers_lock_path(key_dir, generation))
        if lock_fd is None:
            # The lock file went away with its generation; look again.
            continue

        if _read_current(key_dir) != generation or not database_path.is_file():
            os.close(lock_fd)
            continue

        handle = SnapshotHandle(
            database_path=database_path,
            snapshot_at=str(meta['snapshot_at']),
            cache='hit',
        )
        return handle, lock_fd

    raise CsvQueryCacheError('snapshot selection kept racing with a concurrent refresh')


def _refresh_generation(
    remote: RemoteSnapshot,
    key_dir: Path,
    refresh: RefreshFn,
) -> tuple[SnapshotHandle, int]:
    """Publish and lock one new generation under the per-key rebuild lock.

    Freshness is rechecked while holding the lock so a caller that waited for
    another process's rebuild reuses that result instead of downloading again.
    """
    with _exclusive_lock(key_dir / REBUILD_LOCK_NAME):
        selected = _select_fresh(remote, key_dir)
        if selected is not None:
            return selected

        generation = _next_generation(key_dir)
        database_path, snapshot_at = _build_generation(remote, key_dir, generation, refresh)
        _publish_generation(key_dir, generation)

        lock_fd = _open_shared(_readers_lock_path(key_dir, generation))
        if lock_fd is None:
            raise CsvQueryCacheError('published snapshot generation could not be locked')

        try:
            _remove_unused_generations(key_dir, generation)
        except BaseException:
            # Only a returned handle gets its descriptor closed by ``snapshot``,
            # so anything raised after the lock is taken must release it here.
            os.close(lock_fd)
            raise

        handle = SnapshotHandle(
            database_path=database_path,
            snapshot_at=snapshot_at,
            cache='refresh',
        )
        return handle, lock_fd


def _build_generation(
    remote: RemoteSnapshot,
    key_dir: Path,
    generation: str,
    refresh: RefreshFn,
) -> tuple[Path, str]:
    """Build one generation's database and metadata, then move them into place.

    Assumes the caller holds the rebuild lock. Everything is written under temp
    names and fsynced first, so a failure (or a crash) leaves ``current`` and
    every published generation exactly as they were.

    The sidecar records whatever identity the refresh actually observed, so a
    detail Google only reveals while fetching — a renamed tab title — is stored
    instead of the caller's stale copy.
    """
    token = uuid.uuid4().hex
    temp_database = key_dir / f'{_TEMP_PREFIX}{token}.duckdb'
    temp_meta = key_dir / f'{_TEMP_PREFIX}{token}.meta.json'
    snapshot_at = _utc_now()

    built = False
    try:
        published = _published_identity(remote, refresh(temp_database))
        if not temp_database.is_file():
            raise CsvQueryCacheError('refresh did not produce a snapshot database')
        _fsync_file(temp_database)

        document = _meta_document(published, generation, snapshot_at)
        temp_meta.write_text(json.dumps(document, sort_keys=True), encoding='utf-8')
        _fsync_file(temp_meta)
        built = True
    finally:
        if not built:
            _discard(temp_database)
            _discard(temp_meta)

    database_path = _database_path(key_dir, generation)
    meta_path = _meta_path(key_dir, generation)
    lock_path = _readers_lock_path(key_dir, generation)

    moved = False
    try:
        # The lock inode comes first for two reasons: readers take it before
        # opening the database, and cleanup uses it to find collectable
        # generations — so data must never exist under a published name while
        # the lock file does not.
        lock_path.touch(exist_ok=True)
        os.replace(temp_database, database_path)
        os.replace(temp_meta, meta_path)
        moved = True
    finally:
        if not moved:
            # This generation number was never published, so nothing can be
            # reading these names; drop every trace instead of leaking files.
            _discard(temp_database)
            _discard(temp_meta)
            _discard(database_path)
            _discard(meta_path)
            lock_path.unlink(missing_ok=True)

    _fsync_directory(key_dir)
    return database_path, snapshot_at


def _published_identity(remote: RemoteSnapshot, resolved: RemoteSnapshot | None) -> RemoteSnapshot:
    """Return the identity to store, refusing one that belongs in another key.

    The key digest is already fixed by the time a refresh runs, so a refresh
    reporting a different file or tab would publish a snapshot under the wrong
    directory; that is a bug in the caller, not a recoverable state.
    """
    if resolved is None:
        return remote
    if resolved.file_id != remote.file_id or resolved.sheet_id != remote.sheet_id:
        raise CsvQueryCacheError('refresh resolved an identity that belongs to another cache key')
    return resolved


def _publish_generation(key_dir: Path, generation: str) -> None:
    """Point ``current`` at one generation with an atomic symlink replacement.

    The link target is the generation name (``gen-3``), not a file name, because
    several files share that name; nothing ever dereferences the link itself.
    """
    temp_link = key_dir / f'{_TEMP_PREFIX}{uuid.uuid4().hex}.current'
    os.symlink(generation, temp_link)
    try:
        os.replace(temp_link, key_dir / CURRENT_LINK_NAME)
    except OSError:
        # Nothing ever reads the temp name, so a failed flip must not leave it
        # behind for later runs to trip over.
        temp_link.unlink(missing_ok=True)
        raise
    _fsync_directory(key_dir)


def _remove_unused_generations(key_dir: Path, current_generation: str) -> None:
    """Delete generations no query holds, never the published one.

    A non-blocking exclusive lock is the test for "nobody is reading this":
    queries hold the same file shared for their whole run, so a locked
    generation is simply skipped and collected by a later refresh. A generation
    with no lock file is collected instead of skipped, because that is what an
    interrupted publish leaves behind and no reader can have opened it.
    """
    for generation in _existing_generations(key_dir):
        if generation == current_generation:
            continue

        lock_path = _readers_lock_path(key_dir, generation)
        try:
            lock_fd = os.open(lock_path, os.O_RDWR)
        except OSError:
            # No lock inode means no reader can exist (a reader must open this
            # file first), so leftovers from a crashed publish are collectable
            # right here rather than leaking for the directory's lifetime.
            _discard(_database_path(key_dir, generation))
            _discard(_meta_path(key_dir, generation))
            continue

        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock_fd)
            continue

        try:
            _discard(_database_path(key_dir, generation))
            _discard(_meta_path(key_dir, generation))
            lock_path.unlink(missing_ok=True)
        finally:
            os.close(lock_fd)

    _fsync_directory(key_dir)


def _key_digest(remote: RemoteSnapshot) -> str:
    """Hash the Drive identity so file ids never become path components.

    The NUL separator keeps ``(file_id, sheet_id)`` pairs unambiguous, and a
    missing tab selector is a literal underscore so uploaded CSV/TSV files get
    their own directory rather than colliding with tab zero.
    """
    selector = '_' if remote.sheet_id is None else str(remote.sheet_id)
    identity = f'{remote.file_id}\0{selector}'.encode()
    return hashlib.sha256(identity).hexdigest()


def _database_path(key_dir: Path, generation: str) -> Path:
    """Return one generation's DuckDB database path."""
    return key_dir / f'{generation}.duckdb'


def _meta_path(key_dir: Path, generation: str) -> Path:
    """Return one generation's metadata sidecar path."""
    return key_dir / f'{generation}.meta.json'


def _readers_lock_path(key_dir: Path, generation: str) -> Path:
    """Return the lock file whose shared holders are that generation's readers."""
    return key_dir / f'{generation}.readers.lock'


def _read_current(key_dir: Path) -> str | None:
    """Return the generation ``current`` names, or None when it is unusable.

    A missing, non-symlink, or unrecognized link is treated as no published
    generation at all, which makes the caller refresh instead of guessing.
    """
    try:
        target = os.readlink(key_dir / CURRENT_LINK_NAME)
    except OSError:
        return None
    return target if _GENERATION_PATTERN.match(target) else None


def _read_meta(key_dir: Path, generation: str) -> dict[str, Any] | None:
    """Return one generation's metadata, or None when missing or unusable.

    Corrupt metadata is deliberately indistinguishable from a missing snapshot:
    both mean the cache cannot prove the local copy matches the remote file.
    """
    try:
        document = json.loads(_meta_path(key_dir, generation).read_text(encoding='utf-8'))
    except OSError:
        return None
    except ValueError:
        return None
    if not isinstance(document, dict) or not isinstance(document.get('snapshot_at'), str):
        return None
    return document


def _meta_document(remote: RemoteSnapshot, generation: str, snapshot_at: str) -> dict[str, Any]:
    """Return the sidecar recording which remote state this generation captured."""
    return {
        'generation': generation,
        'snapshot_at': snapshot_at,
        'snapshot_recipe': SNAPSHOT_RECIPE,
        'file_id': remote.file_id,
        'name': remote.name,
        'mime_type': remote.mime_type,
        'modified_time': remote.modified_time,
        'md5_checksum': remote.md5_checksum,
        'version': remote.version,
        'sheet_id': remote.sheet_id,
        'sheet_title': remote.sheet_title,
    }


def _matches_remote(meta: dict[str, Any], remote: RemoteSnapshot) -> bool:
    """Decide whether a stored generation still represents the remote file.

    Conservative by design: anything that cannot be compared counts as stale, so
    a snapshot is reused only when identity, MIME type, and modification time
    still agree, plus any checksum or version Google actually sends. A
    generation built by a different parser is stale even when the remote file
    has not moved, because its stored table no longer matches what a build
    would produce today.
    """
    if meta.get('snapshot_recipe') != SNAPSHOT_RECIPE:
        return False
    if meta.get('file_id') != remote.file_id:
        return False
    if meta.get('mime_type') != remote.mime_type:
        return False
    if meta.get('sheet_id') != remote.sheet_id:
        return False

    stored_modified = _parsed_time(meta.get('modified_time'))
    remote_modified = _parsed_time(remote.modified_time)
    if stored_modified is None or remote_modified is None:
        return False
    if remote_modified > stored_modified:
        return False

    for field, remote_value in (('md5_checksum', remote.md5_checksum), ('version', remote.version)):
        if remote_value is not None and meta.get(field) != remote_value:
            return False
    return True


def _parsed_time(value: Any) -> dt.datetime | None:
    """Parse one RFC 3339 timestamp into an aware UTC datetime, or None.

    Google sends ``Z``-suffixed times; a naive value is read as UTC so stored
    and remote times always compare against the same zone.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def _utc_now() -> str:
    """Return the current UTC time in the ISO-8601 ``Z`` form stored in metadata."""
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _existing_generations(key_dir: Path) -> list[str]:
    """Return every generation name that still owns files in the key directory."""
    names: set[str] = set()
    for entry in key_dir.iterdir():
        candidate = entry.name.split('.', 1)[0]
        if _GENERATION_PATTERN.match(candidate):
            names.add(candidate)
    return sorted(names)


def _next_generation(key_dir: Path) -> str:
    """Return the next unused generation name.

    Numbers only ever increase, so a published file is never rewritten and a
    name freed by cleanup is not reused while an old reader may still hold it.
    """
    highest = 0
    for name in _existing_generations(key_dir):
        match = _GENERATION_PATTERN.match(name)
        if match is not None:
            highest = max(highest, int(match.group(1)))
    return f'gen-{highest + 1}'


def _open_shared(lock_path: Path) -> int | None:
    """Take a blocking shared lock on one generation, or None when it is gone.

    The file is opened without ``O_CREAT``: a missing lock file means the
    generation was cleaned up, and the caller must select another one.
    """
    try:
        lock_fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
    except OSError:
        os.close(lock_fd)
        return None
    return lock_fd


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    """Hold one exclusive lock file so only one caller rebuilds a key at a time."""
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock_fd)


def _fsync_file(path: Path) -> None:
    """Flush one file's contents before it is renamed into its published name."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    """Flush directory entries so renames and the ``current`` flip survive a crash."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _discard(path: Path) -> None:
    """Remove one snapshot file and any DuckDB write-ahead log beside it."""
    path.unlink(missing_ok=True)
    Path(f'{path}.wal').unlink(missing_ok=True)
