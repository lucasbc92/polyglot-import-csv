"""Write-ahead journal of one import run, the basis of the rollback.

A run is the folder ``<root>/<run_id>/`` holding ``header.json`` (written and
fsynced by ``RunJournal.create``, whole or not at all), ``entries.bin``
(append-only records), ``lock`` and, once the run finished or was rolled back, an
empty ``done`` marker.

The run that creates the journal holds an exclusive OS lock on ``lock`` until it
ends (``release``); the OS drops it when the process dies. A journal whose lock is
held belongs to a run still going on, so ``find_journals`` reports it as running,
never as pending: only a run that died or ended without finishing is rolled back.

A record of ``entries.bin`` is an 8-byte big-endian size followed by
``pickle.dumps(entry)``. Only the last record can be torn (cut short, or not
loading as an entry, possibly followed by the zeros a crash leaves when the file
grew but the data never reached the disk): a record that does not load with other
bytes after it means the file was damaged, and reading the journal raises ``JournalCorruptError``
instead of cutting it there. Pickle keeps Decimal, timezone-aware datetime, date,
UUID and bytes values exact. It is acceptable here because the tool only reads
files it wrote itself, in the user's own journal folder; never point it at a
journal from an untrusted source.

The module is DBMS-agnostic: what each entry means is up to the sinks and the
rollback code that consume it.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import secrets
import shutil
import struct
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from .business_exception import JournalCorruptError

logger = logging.getLogger(__name__)

_ENV_DIR = "POLYGLOTIMPORTCSV_JOURNAL_DIR"
_HEADER = "header.json"
_ENTRIES = "entries.bin"
_DONE = "done"
_LOCK = "lock"
ROLLING_BACK = "rolling_back"  # empty marker: the holder of the lock is a ``--rollback``
_LEN = struct.Struct(">Q")

if sys.platform == "win32":
    import msvcrt

    def _lock(fh) -> None:
        """Exclusive and non-blocking; ``OSError`` when another handle holds it."""
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(fh) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fh) -> None:
        """Exclusive and non-blocking; ``OSError`` when another handle holds it."""
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True)
class Structure:
    kind: str  # "schema" | "keyspace" | "table" | "type" | "collection" | "index" | "constraint" | "foreign_key"
    name: str  # for table/collection, equal to BeforeImage.target
    implies_empty: bool = False  # True when its absence proves the target held no data
    parent: Optional[str] = None  # foreign_key: its table; index: its collection
    ddl: Optional[str] = None  # foreign_key: the command that recreates it


@dataclass
class BeforeImage:
    kind: str  # "rows" | "edges"
    target: str  # table, collection, label, edge type; "" in Redis
    key_fields: Tuple[str, ...]
    absent: List[Tuple[Any, ...]]  # keys that did not exist
    present: List[Dict[str, Any]]  # full old records, keys included
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def rows(self) -> int:
        return len(self.absent) + len(self.present)


@dataclass(frozen=True)
class DbmsStarted:
    dbms: str


@dataclass(frozen=True)
class StructureCreated:
    dbms: str
    structure: Structure


@dataclass(frozen=True)
class StructureDropped:
    dbms: str
    structure: Structure


@dataclass(frozen=True)
class BatchImage:
    dbms: str
    image: BeforeImage


@dataclass(frozen=True)
class DbmsDone:
    dbms: str


@dataclass(frozen=True)
class DbmsRolledBack:
    dbms: str


@dataclass(frozen=True)
class EntryRef:
    offset: int
    kind: str  # class name of the entry
    dbms: str


@dataclass(frozen=True)
class JournalHeader:
    run_id: str
    started_at: str  # ISO-8601, seconds
    config_path: str
    dbms_config_path: str
    dbms_order: List[str]
    targets: Dict[str, Dict[str, Any]]


def _write_synced(path: Path, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _is_locked(folder: Path) -> bool:
    """True while a live run holds the folder's lock."""
    try:
        fh = open(folder / _LOCK, "r+b")
    except FileNotFoundError:
        return False
    with fh:
        try:
            _lock(fh)
        except OSError:
            return True
        _unlock(fh)
        return False


def _only_zeros_left(f) -> bool:
    """True when nothing but zero bytes follows the current position.

    A crash during an append can leave the file longer than the data that reached
    the disk, the rest reading back as zeros (NTFS, XFS): that is a torn tail too.
    """
    while chunk := f.read(1 << 20):
        if chunk.count(0) != len(chunk):
            return False
    return True


class RunJournal:
    def __init__(self, path: Path, header: JournalHeader):
        self.path = path
        self.header = header
        self._entries = path / _ENTRIES
        self._fh = None
        self._lock_fh = None

    @classmethod
    def create(cls, root: Path, header: JournalHeader) -> "RunJournal":
        """The journal of a new run, locked by this process until ``release``.

        The lock comes before the header, so a live run is never seen as pending; the
        header goes to a temporary file first, so it is never seen torn.
        """
        path = Path(root) / header.run_id
        path.mkdir(parents=True, exist_ok=False)
        journal = cls(path, header)
        try:
            journal._lock_fh = open(path / _LOCK, "w+b")
            _lock(journal._lock_fh)
            temp = path / (_HEADER + ".tmp")
            _write_synced(temp, json.dumps(asdict(header)).encode("utf-8"))
            os.replace(temp, path / _HEADER)
            (path / _ENTRIES).touch()
        except BaseException:
            journal.release()
            shutil.rmtree(path, ignore_errors=True)  # nothing was written before the header
            raise
        return journal

    @classmethod
    def open(cls, path: Path) -> "RunJournal":
        path = Path(path)
        data = json.loads((path / _HEADER).read_text(encoding="utf-8"))
        return cls(path, JournalHeader(**data))

    def try_lock(self) -> bool:
        """Take the run's lock as ``create`` does, without blocking.

        ``False`` when another handle holds it, or when the run is gone (no lock file,
        or no header once locked: another process finished and deleted it). While
        held, the journal counts as running for everyone else.
        """
        if self._lock_fh is not None:
            return True
        try:
            fh = open(self.path / _LOCK, "r+b")
        except FileNotFoundError:
            return False
        try:
            _lock(fh)
        except OSError:
            fh.close()
            return False
        self._lock_fh = fh
        if not (self.path / _HEADER).is_file():
            self.release()
            return False
        return True

    def exists(self) -> bool:
        """False once the run was deleted (its header is the first thing to go)."""
        return (self.path / _HEADER).is_file()

    def mark_rolling_back(self) -> None:
        """Tell other processes that the holder of the lock is a rollback (read only while locked)."""
        (self.path / ROLLING_BACK).write_bytes(b"")

    def is_rolling_back(self) -> bool:
        return (self.path / ROLLING_BACK).exists()

    def append(self, entry: object) -> None:
        payload = pickle.dumps(entry, protocol=pickle.HIGHEST_PROTOCOL)
        try:
            if self._fh is None:
                # A kill or a failed write mid-append can leave a partial record: cut
                # it off so the new record is not framed by its stale size header.
                end = self._scan()[1]
                if end < self._entries.stat().st_size:
                    with open(self._entries, "r+b") as f:
                        f.truncate(end)
                self._fh = open(self._entries, "ab")
            self._fh.write(_LEN.pack(len(payload)) + payload)
            self._fh.flush()
            os.fsync(self._fh.fileno())
        except BaseException:
            # Part of the record may be on disk: drop the handle so the next append
            # scans again and truncates to the last complete record.
            try:
                self._close()
            except OSError:
                pass  # keep the original error
            raise

    def _close(self) -> None:
        fh, self._fh = self._fh, None
        if fh is not None:
            fh.close()

    def release(self) -> None:
        """End this run's hold on the journal: from now on it counts as pending, unless done."""
        self._close()
        fh, self._lock_fh = self._lock_fh, None
        if fh is not None:
            try:
                _unlock(fh)
            except OSError:
                pass  # closing the handle releases it anyway
            fh.close()

    def refs(self) -> List[EntryRef]:
        """One record in memory at a time; stops at the first incomplete one."""
        return self._scan()[0]

    def _scan(self) -> Tuple[List[EntryRef], int]:
        """The complete records and the offset where the last one ends.

        The journal ends at the first record that is cut short, whose size field is
        larger than the bytes left, or that does not load as an entry with nothing but
        zero bytes after it (a torn tail): no buffer is allocated from an unchecked
        size. A record that does not load with other bytes after it raises
        ``JournalCorruptError``.
        """
        out: List[EntryRef] = []
        with open(self._entries, "rb") as f:
            total = os.fstat(f.fileno()).st_size
            offset = 0
            while True:
                head = f.read(_LEN.size)
                if len(head) < _LEN.size:
                    break
                (size,) = _LEN.unpack(head)
                if size > total - offset - _LEN.size:
                    break
                payload = f.read(size)
                if len(payload) < size:
                    break
                try:
                    entry = pickle.loads(payload)
                    ref = EntryRef(offset, type(entry).__name__, entry.dbms)
                except Exception:
                    if not _only_zeros_left(f):
                        raise JournalCorruptError(self._entries, offset) from None
                    break
                out.append(ref)
                offset += _LEN.size + size
        return out, offset

    def load(self, ref: EntryRef) -> object:
        with open(self._entries, "rb") as f:
            f.seek(ref.offset)
            (size,) = _LEN.unpack(f.read(_LEN.size))
            return pickle.loads(f.read(size))

    @property
    def size_bytes(self) -> int:
        return self._entries.stat().st_size

    def mark_done(self) -> None:
        self._close()
        _write_synced(self.path / _DONE, b"")

    def delete(self) -> None:
        """Remove the run folder: ``header.json`` first, then release the lock.

        ``find_pending`` ignores a folder without a header, so once the header is gone
        the run no longer counts as pending even if the rest cannot be removed (that
        part is best-effort). The lock is released only after that, so no other
        process sees an unlocked run that still has a header. A header that cannot
        be removed raises ``OSError`` and the lock stays held: the journal is still
        there, and its owner (an import about to roll it back, say) still uses it.
        The caller says so and releases it when it is done with it.
        """
        (self.path / _HEADER).unlink(missing_ok=True)
        self.release()
        shutil.rmtree(self.path, ignore_errors=True)


def new_run_id() -> str:
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def journal_root() -> Path:
    env = os.environ.get(_ENV_DIR)
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "polyglotimportcsv" / "journal"
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "polyglotimportcsv" / "journal"


def find_journals(root: Path) -> Tuple[List[RunJournal], List[RunJournal]]:
    """``(pending, running)``, each oldest first.

    Pending: unfinished runs nobody holds any more (they died, or their rollback
    failed). Running: unfinished runs a live process still holds. Finished runs are
    deleted on the way once nobody holds them. A header that does not parse is
    skipped with a warning: nothing is written before the header exists, so such a
    folder has nothing to undo.
    """
    root = Path(root)
    if not root.is_dir():
        return [], []
    pending: List[RunJournal] = []
    running: List[RunJournal] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or not (folder / _HEADER).is_file():
            continue
        try:
            journal = RunJournal.open(folder)
        except (ValueError, TypeError) as exc:
            logger.warning("Skipping the rollback journal %s: its header does not parse (%s).",
                           folder, exc)
            continue
        locked = _is_locked(folder)
        if (folder / _DONE).exists():
            if not locked:
                try:
                    journal.delete()
                except OSError:
                    pass  # finished anyway: it is not pending, and the next run retries
        elif locked:
            running.append(journal)
        else:
            pending.append(journal)
    pending.sort(key=lambda j: j.header.started_at)
    running.sort(key=lambda j: j.header.started_at)
    return pending, running


def find_pending(root: Path) -> List[RunJournal]:
    """Unfinished runs nobody holds, oldest first (see ``find_journals``)."""
    return find_journals(root)[0]


def _strip_credentials(uri: str) -> str:
    """The URI without user, password and query string (which can carry TLS or auth secrets)."""
    parts = urlsplit(uri)
    netloc = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def target_identity(dbms: str, dbms_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Where the sink would connect, with the sinks' own defaults and no secrets."""
    conn = dbms_cfg.get("connection") or {}
    if dbms == "postgres":
        return {
            "host": conn.get("host", "127.0.0.1"),
            "port": int(conn.get("port", 5432)),
            "database": conn.get("database", "postgres"),
            "schema": dbms_cfg.get("schema") or "public",
        }
    if dbms == "mongodb":
        return {
            "uri": _strip_credentials(conn.get("uri", "mongodb://127.0.0.1:27017")),
            "database": conn.get("database", "test"),
        }
    if dbms == "cassandra":
        return {
            "hosts": list(conn.get("hosts") or ["127.0.0.1"]),
            "port": int(conn.get("port", 9042)),
            "keyspace": conn.get("keyspace", "ecommerce"),
        }
    if dbms == "redis":
        return {
            "host": conn.get("host", "127.0.0.1"),
            "port": int(conn.get("port", 6379)),
            "db": int(conn.get("db", 0)),
        }
    if dbms == "neo4j":
        return {
            "uri": _strip_credentials(conn.get("uri", "bolt://127.0.0.1:7687")),
            "database": conn.get("database") or None,
        }
    raise ValueError(f"Unknown DBMS: {dbms}")
