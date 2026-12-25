"""Orchestrate an import: header and DBMS checks, then the inference, validation and write reads."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, ContextManager, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from rich import box
from rich.table import Table
from rich.text import Text

from polyglotimportcsv import casting, metrics
from polyglotimportcsv.auto_size import auto_chunk_mb
from polyglotimportcsv.business_exception import (
    BusinessException,
    ConfigError,
    DataValidationError,
    DbmsUnavailableError,
    ImportExecutionError,
    JournalCorruptError,
    PendingRollbackError,
    TargetSchemaError,
)
from polyglotimportcsv.config_parser import load_config, load_dbms_config, resolve_dbms_config_path
from polyglotimportcsv.data_preview import StreamDataPreview
from polyglotimportcsv.data_validation import print_validation_report, validate_data
from polyglotimportcsv.dbms_check import (
    DOWN,
    INVALID,
    REFUSED,
    STARTING,
    UP,
    DbmsCheckReport,
    check_dbms,
    format_endpoint,
    not_ready_message,
)
from polyglotimportcsv.dbms_sink import SinkFactory
from polyglotimportcsv.import_plan import DEFAULT_BATCH_LINES, ImportPlan, plan_import
from polyglotimportcsv.rollback import (
    RollbackResult,
    corrupt_journal_message,
    read_refs,
    remove_journal,
    rollback_run,
)
from polyglotimportcsv.stream_binding import entity_source_names
from polyglotimportcsv.stream_runner import StreamCounts, run_stream_import
from polyglotimportcsv.reporting import (
    DEFAULT_SAMPLE_SIZE,
    dbms_text,
    banner,
    error,
    kv,
    metrics_table,
    note,
    print_rich,
    step,
    success,
    warn,
)
from polyglotimportcsv.sinks import default_sink_factories
from polyglotimportcsv.stream_source import (
    check_source_overrides,
    read_source_headers,
)
from polyglotimportcsv.system_memory import available_mb
from polyglotimportcsv.target_schema import CHECKED_DBMS, check_target_schema, format_differences
from polyglotimportcsv.undo_journal import (
    ROLLING_BACK,
    JournalHeader,
    RunJournal,
    find_journals,
    journal_root,
    new_run_id,
    target_identity,
)
from polyglotimportcsv.validation import DBMS_NAMES, validate_headers

logger = logging.getLogger(__name__)


def _print_dbms_line(line: str) -> None:
    out = Text("  ")
    out.append_text(dbms_text(line))
    print_rich(out)


_STATE_STYLE = {UP: "green", DOWN: "red", INVALID: "red", REFUSED: "red", STARTING: "yellow"}


def _dbms_targets(config: Dict, only: Optional[Iterable[str]]) -> List[str]:
    """The DBMS the import would write to: those configured, narrowed by --only."""
    only_set = {x.strip().lower() for x in only if x and str(x).strip()} if only else set()
    return [b for b in DBMS_NAMES if b in config and (not only_set or b in only_set)]


def _no_target_dbms_message(config: Dict, only: Optional[Iterable[str]]) -> str:
    declared = [b for b in DBMS_NAMES if b in config]
    msg = f"No target DBMS to check: the import configuration declares {', '.join(declared) or 'none'}"
    if only:
        selected = [str(x).strip() for x in only if x and str(x).strip()]
        msg += f"; --only selected {', '.join(selected)}"
    return msg + "."


def _print_command(line: str) -> None:
    # Never wrapped: a line break inside a command would be pasted along with it.
    print_rich(Text("      " + line, style="bold", no_wrap=True, overflow="ignore"))


def _print_dbms_check(report: DbmsCheckReport, dbms_config_path: Path) -> None:
    # box.SQUARE for the same reason as metrics_table: the GUI font lacks the
    # heavy box glyphs.
    table = Table(header_style="bold", box=box.SQUARE)
    table.add_column("DBMS")
    table.add_column("Endpoint")
    table.add_column("Status")
    for status in report.statuses:
        where = ", ".join(format_endpoint(e) for e in status.endpoints) or "—"
        table.add_row(status.dbms, where, Text(status.state, style=_STATE_STYLE[status.state]))
    print_rich(table)
    if report.fixes:
        note(f"Fix the connection settings in {dbms_config_path.name}:")
        for line in report.fixes:
            _print_command(line)
    if report.waits:
        note("Not ready yet:")
        for line in report.waits:
            _print_command(line)
    if report.starts:
        note("To start the DBMS that are down, run in a terminal:")
        for line in report.starts:
            _print_command(line)
        if report.service_commands:
            note("Service commands (net start, systemctl) may need an administrator terminal or sudo.")


def _check_dbms_step(
    config_path: Path,
    dbms_config_path: Optional[str | Path],
    config: Dict,
    only: Optional[Iterable[str]],
    collector: Optional[metrics.MetricsCollector] = None,
) -> DbmsCheckReport:
    step("Check DBMS")
    path = resolve_dbms_config_path(config_path, dbms_config_path)
    report = check_dbms(_dbms_targets(config, only), load_dbms_config(path), path)
    _print_dbms_check(report, path)
    if collector is not None:
        for status in report.statuses:
            collector.record(status.dbms, "*", metrics.CHECK_PHASE, rows=0, seconds=status.seconds)
    return report


def _require_dbms(
    config_path: Path,
    dbms_config_path: Optional[str | Path],
    config: Dict,
    only: Optional[Iterable[str]],
    collector: Optional[metrics.MetricsCollector] = None,
) -> None:
    """Stop before any data row is read when a target DBMS is not ready."""
    report = _check_dbms_step(config_path, dbms_config_path, config, only, collector)
    if not report.ok:
        raise DbmsUnavailableError(not_ready_message(report))


def run_check(
    config_path: str | Path,
    *,
    dbms_config_path: Optional[str | Path] = None,
    only: Optional[Iterable[str]] = None,
) -> DbmsCheckReport:
    """Check the DBMS the import would use and return the report (CLI --check-dbms)."""
    config_path = Path(config_path)
    only = None if only is None else tuple(only)  # read more than once below
    banner("Polyglot Import CSV", subtitle="mode: check")
    step("Load config", str(config_path))
    config = load_config(config_path, dbms_config_path)
    if not _dbms_targets(config, only):
        raise ConfigError(_no_target_dbms_message(config, only))
    report = _check_dbms_step(config_path, dbms_config_path, config, only)
    if report.ok:
        success("All target DBMS are up")
    return report


def _summary_lines(counts: StreamCounts) -> List[str]:
    """One ``[dbms] partition: N row(s)`` line per partition, relationships as ``:TYPE``."""
    return [
        f"[{dbms}] {partition}: {rows} row(s)"
        for dbms, written in counts.written.items()
        for partition, rows in sorted(written.items())
    ]


def _unused_origins(plan: ImportPlan) -> List[Tuple[str, int]]:
    """``(origin value, rows)`` of every origin of a combined file that no entity of the
    selected DBMS reads."""
    used = {
        name
        for dbms in plan.dbms_names
        for ename, ecfg in (plan.config[dbms].get("entities") or {}).items()
        for name in entity_source_names(ename, ecfg)
    }
    return [
        (name, profile.rows)
        for name, profile in plan.profiles.items()
        if not isinstance(plan.sources_cfg[profile.declared], str) and name not in used
    ]


class _CastWarnings:
    """Shows each cast warning (``casting.cast_frame``) once per column of a source.

    Every DBMS, entity and chunk casts the same rows again, so the validation read would
    log the same warning many times, with a different count in its text each time.
    ``once_per_column`` lets through the first warning of each ``(source, column)`` and
    drops the rest. The write casts the same rows as the validation read:
    ``without_repeats`` drops, there, the warnings of the pairs already shown, and only
    those. A warning with no source and column on its record always prints. Each filter
    stays on ``casting.logger`` only for its block.
    """

    def __init__(self) -> None:
        self._shown: Set[Tuple[Optional[str], str]] = set()

    @staticmethod
    def _key(record: logging.LogRecord) -> Optional[Tuple[Optional[str], str]]:
        column = getattr(record, "cast_column", None)
        if record.levelno < logging.WARNING or column is None:
            return None
        return getattr(record, "cast_source", None), column

    def _first(self, record: logging.LogRecord) -> bool:
        key = self._key(record)
        if key is None:
            return True
        if key in self._shown:
            return False
        self._shown.add(key)
        return True

    def _unseen(self, record: logging.LogRecord) -> bool:
        return self._key(record) not in self._shown

    @contextmanager
    def _filtered(self, check: Callable[[logging.LogRecord], bool]) -> Iterator[None]:
        casting.logger.addFilter(check)
        try:
            yield
        finally:
            casting.logger.removeFilter(check)

    def once_per_column(self) -> ContextManager[None]:
        """Log, inside the block, the first cast warning of each source column only."""
        return self._filtered(self._first)

    def without_repeats(self) -> ContextManager[None]:
        """Drop, inside the block, the cast warnings of the columns already shown."""
        return self._filtered(self._unseen)


def _print_summary(
    lines: List[str],
    collector: metrics.MetricsCollector,
    benchmark: bool,
    config_path: Path,
    plan: ImportPlan,
    sizes: Dict[str, object],
) -> None:
    for line in lines:
        _print_dbms_line(line)
    print_rich(metrics_table(collector.to_records()))
    if benchmark:
        meta = metrics.environment_metadata(
            config_path, {name: profile.rows for name, profile in plan.profiles.items()}
        )
        meta.update(sizes)
        json_path, csv_path = metrics.write_benchmark_files(collector, meta)
        kv("Benchmark JSON", json_path)
        kv("Benchmark CSV", csv_path)


def _resolve_sizes(
    config: Dict[str, object],
    base_dir: Path,
    dbms_names: List[str],
    overrides: Optional[Dict[str, str]],
    chunk_size_mb: Optional[float],
    batch_size: Optional[int],
) -> Dict[str, object]:
    """The read block and write batch of this run, each with why it was chosen.

    A size left at ``None`` is automatic: the block comes from ``auto_chunk_mb`` and
    the free memory, read only then; the batch is ``DEFAULT_BATCH_LINES``.
    """
    free_mb: Optional[float] = None
    if chunk_size_mb is None:
        free_mb = available_mb()
        choice = auto_chunk_mb(config, base_dir, dbms_names, overrides, free_mb)
        chunk_mb, chunk_reason = choice.mb, choice.reason
    else:
        chunk_mb, chunk_reason = chunk_size_mb, "--chunk-size"
    return {
        "chunk_mb": chunk_mb,
        "chunk_reason": chunk_reason,
        "batch_lines": DEFAULT_BATCH_LINES if batch_size is None else batch_size,
        "batch_reason": "auto" if batch_size is None else "--batch-size",
        "free_memory_mb": free_mb,
    }


def _journals() -> Tuple[List[RunJournal], List[RunJournal]]:
    """``find_journals`` of the journal folder; an unreadable folder is a business error."""
    root = journal_root()
    try:
        return find_journals(root)
    except OSError as exc:
        raise ImportExecutionError(
            f"The rollback journal folder {root} cannot be read: {exc}"
        ) from exc


def _running_message(journal: RunJournal) -> str:
    header = journal.header
    if journal.is_rolling_back():
        return f"Another rollback is running (run {header.run_id}, started {header.started_at})"
    return (
        f"Another import is running (run {header.run_id}, started {header.started_at}, "
        f"writing to {', '.join(header.dbms_order)})"
    )


def _refuse_pending_journal(config_path: Path) -> None:
    """Stop a real import while another one runs or an interrupted one still has to be
    rolled back."""
    pending, running = _journals()
    if running:
        raise ImportExecutionError(
            f"{_running_message(running[0])}. Wait for it to finish, then import again."
        )
    if pending:
        oldest = pending[0].header
        raise PendingRollbackError(
            f"An interrupted import is waiting to be rolled back: run {oldest.run_id}, "
            f"started {oldest.started_at}, wrote to {', '.join(oldest.dbms_order)}. "
            f"Roll it back first: polyglotimportcsv --config {config_path.as_posix()} --rollback"
        )


def _open_journal(
    config_path: Path, dbms_config_path: Optional[str | Path], plan: ImportPlan
) -> RunJournal:
    header = JournalHeader(
        new_run_id(),
        datetime.now().isoformat(timespec="seconds"),
        str(config_path.resolve()),
        str(resolve_dbms_config_path(config_path, dbms_config_path).resolve()),
        list(plan.dbms_names),
        {d: target_identity(d, plan.config[d]) for d in plan.dbms_names},
    )
    root = journal_root()
    try:
        return RunJournal.create(root, header)
    except OSError as exc:
        raise ImportExecutionError(
            f"The rollback journal could not be created in {root}: {exc}. Nothing was written; "
            "fix the folder (or set POLYGLOTIMPORTCSV_JOURNAL_DIR), or import with --no-rollback."
        ) from exc


def _finish_journal(journal: RunJournal, collector: metrics.MetricsCollector, sizes: Dict) -> bool:
    """Mark the journal of a successful write as done; True when it had to be removed instead.

    A done marker that cannot be written (a full disk, most likely) must not leave a
    successful import pending: the journal is deleted right away (unlinking needs no
    space). When that fails too, the write counts as failed, so the caller rolls back.
    """
    try:
        journal.mark_done()
        return False
    except OSError as exc:
        sizes["journal_bytes"] = collector.journal_bytes = journal.size_bytes
        if remove_journal(journal):
            warn(f"The rollback journal could not be marked finished ({exc}); it was removed instead.")
            return True
        raise ImportExecutionError(
            f"The rollback journal {journal.path} could not be finalized ({exc})"
        ) from exc


def run_import(
    config_path: str | Path,
    *,
    dbms_config_path: Optional[str | Path] = None,
    dry_run: bool = False,
    only: Optional[Iterable[str]] = None,
    source_overrides: Optional[Dict[str, str]] = None,
    show_data: Optional[bool] = None,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    collector: Optional[metrics.MetricsCollector] = None,
    benchmark: bool = False,
    chunk_size_mb: Optional[float] = None,
    batch_size: Optional[int] = None,
    sink_factories: Optional[Dict[str, SinkFactory]] = None,
    rollback: bool = True,
    schema_factories: Optional[Dict[str, SinkFactory]] = None,
) -> List[str]:
    """
    Check everything, then import, in three reads of the sources.

    Data comes from the config's ``sources`` block (one CSV per entity, or a
    combined CSV with the origin in column 0). ``source_overrides`` remaps a
    source name to another CSV path without editing the config (CLI --source).

    The headers are checked first, then the target DBMS (not in a dry-run). The
    inference read profiles every source the selected DBMS use, in read blocks of
    about ``chunk_size_mb`` (``None``: chosen by ``auto_size``); the validation read checks every row the write would
    send, through the write's own engine. Any problem stops the run before anything
    is written. The write read streams one DBMS at a time through its sink, in
    batches of up to ``batch_size`` rows (``None``: ``DEFAULT_BATCH_LINES``), and its counts are compared with those of
    the validation read. A dry-run stops after the validation read.

    ``show_data`` and ``sample_size`` choose the per-partition data display:
    ``True`` shows every row, ``False`` none, and ``None`` (the default) the
    first ``sample_size`` rows of each partition plus its total; ``benchmark``
    implies ``False``. Returns the summary lines, one per partition.

    A real import first refuses to start while another import is running
    (``ImportExecutionError``) or an interrupted run's journal is pending
    (``PendingRollbackError``). With ``rollback`` (the default) the write is journaled;
    when it fails or is interrupted (Ctrl+C) it is undone from the journal, and the
    error reports what was rolled back and what stays pending. A successful run deletes
    its journal. ``rollback=False`` writes no journal: a failure leaves partial data.

    Before the journal, every existing PostgreSQL and Cassandra table the write will
    touch is compared with the configuration (read-only); a difference stops the run
    with ``TargetSchemaError``. The sinks for that check come from ``schema_factories``;
    when it is None they are the default ones, unless ``sink_factories`` was given
    (injected sinks skip the check unless the caller opts in).
    """
    config_path = Path(config_path)
    only = None if only is None else tuple(only)  # read more than once below
    banner("Polyglot Import CSV", subtitle=f"mode: {'dry-run' if dry_run else 'import'}")
    collector = collector if collector is not None else metrics.MetricsCollector()

    step("Load config", str(config_path))
    config = load_config(config_path, dbms_config_path)
    declared = [b for b in DBMS_NAMES if b in config]
    note(f"{len(declared)} DBMS configured: {', '.join(declared)}")
    dbms_names = _dbms_targets(config, only)
    if not dbms_names:
        raise ConfigError(_no_target_dbms_message(config, only))

    step("Check sources")
    sources_cfg = config.get("sources") or {}
    check_source_overrides(sources_cfg, source_overrides)
    headers = read_source_headers(sources_cfg, config_path.parent, source_overrides)

    step("Validate mappings")
    combined = [name for name, decl in sources_cfg.items() if not isinstance(decl, str)]
    validate_headers(config, headers, combined, dbms_names)

    if not dry_run:
        _require_dbms(config_path, dbms_config_path, config, only, collector)
        _refuse_pending_journal(config_path)

    sizes = _resolve_sizes(config, config_path.parent, dbms_names, source_overrides,
                           chunk_size_mb, batch_size)
    kv("Read block", f"{sizes['chunk_mb']} MB ({sizes['chunk_reason']})")
    kv("Write batch", f"{sizes['batch_lines']} rows ({sizes['batch_reason']})")

    step("Infer types")
    start = time.perf_counter()
    plan = plan_import(
        config, config_path.parent, dbms_names=dbms_names, overrides=source_overrides,
        chunk_mb=sizes["chunk_mb"], batch_size=sizes["batch_lines"],
    )
    rows = sum(profile.rows for profile in plan.profiles.values())
    collector.record("(sources)", "*", "infer", rows=rows, seconds=time.perf_counter() - start)

    step("Validate data")
    preview = StreamDataPreview(False if benchmark else show_data, sample_size)
    cast_warnings = _CastWarnings()
    start = time.perf_counter()
    with cast_warnings.once_per_column():
        report, expected = validate_data(plan, on_batch=preview.observe if dry_run else None)
    collector.record("(all)", "*", "validate", rows=rows, seconds=time.perf_counter() - start)
    if not report.ok():
        print_validation_report(report)
        raise DataValidationError(
            f"Data validation failed: {report.total()} problem(s) in "
            f"{len(report.groups())} group(s); nothing was written."
        )
    for dbms, entities in expected.entity_rows.items():
        for ename, n in entities.items():
            if n == 0:
                logger.warning("entity %s/%s bound to 0 row(s)", dbms, ename)
    for name, n in _unused_origins(plan):
        note(f"origin '{name}' ({n} row(s)) feeds no entity")

    if dry_run:
        preview.finish()
        lines = _summary_lines(expected)
        _print_summary(lines, collector, benchmark, config_path, plan, sizes)
        success("Finished dry-run — nothing was written")
        return lines

    if schema_factories is None and sink_factories is None:
        schema_factories = default_sink_factories()
    if schema_factories is not None and any(d in plan.dbms_names for d in CHECKED_DBMS):
        step("Check target schema")
        start = time.perf_counter()
        try:
            diffs = check_target_schema(report.partitions, plan.config, schema_factories)
        finally:
            collector.record("(targets)", "*", metrics.SCHEMA_PHASE, rows=0,
                             seconds=time.perf_counter() - start)
        if diffs:
            for line in format_differences(diffs):
                error(line)
            raise TargetSchemaError(
                f"Target schema check failed: {sum(len(d.details) for d in diffs)} "
                f"difference(s) in {len(diffs)} table(s); nothing was written."
            )

    journal: Optional[RunJournal] = None
    journal_removed = False
    if not rollback:
        warn("Rollback is off (--no-rollback): a failed write leaves partial data in the DBMS.")
    factories = sink_factories or default_sink_factories()
    try:
        # Inside the try: a Ctrl+C right after the journal exists still rolls back.
        if rollback:
            journal = _open_journal(config_path, dbms_config_path, plan)
            kv("Rollback journal", journal.path)
        step("Write")
        with cast_warnings.without_repeats():
            counts = run_stream_import(
                plan,
                sink_factories=factories,
                on_batch=preview.observe,
                collector=collector,
                journal=journal,
            )
        if journal is not None:
            # First thing after the write: a Ctrl+C from here on must not leave a
            # successful import pending, for --rollback to undo.
            journal_removed = _finish_journal(journal, collector, sizes)
    except (BusinessException, KeyboardInterrupt) as exc:
        if journal is None:
            raise
        reason = "Interrupted" if isinstance(exc, KeyboardInterrupt) else str(exc).rstrip(".")
        warn(f"{reason} — rolling back")
        step("Roll back")
        sizes["journal_bytes"] = collector.journal_bytes = journal.size_bytes
        try:
            result = rollback_run(
                journal, factories, {d: plan.config[d] for d in plan.dbms_names},
                collector=collector,
            )
        except JournalCorruptError as corrupt:
            # Never truncated: the journal stays pending, as the message says.
            raise ImportExecutionError(
                f"{reason}. " + corrupt_journal_message(corrupt, journal, journal_root(), 0, 0)
            ) from corrupt
        finally:
            journal.release()  # the run ends here: what is left is pending, not running
        kept = f"kept in {journal.path}" if journal.path.exists() else "removed"
        kv("Rollback journal", f"{sizes['journal_bytes']} bytes, {kept}")
        _print_summary([], collector, benchmark, config_path, plan, sizes)
        raise ImportExecutionError(f"{reason}. {result.summary(config_path)}") from exc
    preview.finish()
    # Validation and write run the same code over the same rows, so a difference is a
    # defect of the tool. What was written stays written: a warning, not a failure.
    for dbms in plan.dbms_names:
        validated, written = expected.written.get(dbms, {}), counts.written.get(dbms, {})
        for partition in sorted(validated.keys() | written.keys()):
            if validated.get(partition, 0) != written.get(partition, 0):
                warn(
                    f"{dbms} · {partition}: {written.get(partition, 0)} row(s) written, "
                    f"but the validation read counted {validated.get(partition, 0)}"
                )
    if journal is not None:
        if journal_removed:
            kv("Rollback journal", f"{sizes['journal_bytes']} bytes, removed")
        else:
            sizes["journal_bytes"] = collector.journal_bytes = journal.size_bytes
            if remove_journal(journal):
                kv("Rollback journal", f"{sizes['journal_bytes']} bytes, removed")
            else:
                journal.release()  # finished: what is left is for find_journals to clear
    lines = _summary_lines(counts)
    _print_summary(lines, collector, benchmark, config_path, plan, sizes)
    success(f"Finished import — {len(lines)} partition(s) written")
    return lines


def _check_targets(
    config_path: Path, journal: RunJournal, dbms_config_path: Optional[str | Path]
) -> Dict:
    """The connection settings for ``journal``, after checking they point where it wrote.

    The settings come from ``dbms_config_path``, else from the file the run registered
    when that still exists, else from the default next to ``config_path``.
    """
    header = journal.header
    if dbms_config_path is None and Path(header.dbms_config_path).is_file():
        dbms_config_path = header.dbms_config_path
    config = load_config(config_path, dbms_config_path)
    used = resolve_dbms_config_path(config_path, dbms_config_path)
    for dbms in header.dbms_order:
        recorded = header.targets[dbms]
        if dbms not in config:
            raise ConfigError(
                f"{dbms} is not in {config_path.name}, so it is not the one the interrupted "
                f"run wrote to (run {header.run_id}). Nothing was rolled back."
            )
        current = target_identity(dbms, config[dbms])
        if current != recorded:
            raise ConfigError(
                f"The {dbms} target in {used.name} is not the one the interrupted run wrote to "
                f"(run {header.run_id}). It wrote to {recorded}; these settings point to "
                f"{current}. Pass the right --dbms-config. Nothing was rolled back."
            )
    return config


def run_rollback(
    config_path: str | Path,
    *,
    dbms_config_path: Optional[str | Path] = None,
    sink_factories: Optional[Dict[str, SinkFactory]] = None,
) -> List[RollbackResult]:
    """Undo every interrupted import still in the journal folder (CLI --rollback).

    While another import or rollback is running nothing is rolled back
    (``ImportExecutionError``): its journal is not interrupted, and undoing others under
    it would mix their data. Every pending journal is locked first (an import or a second
    ``--rollback`` then sees it as running) and released at the end. Before touching any
    DBMS, every journal is checked against the connection settings (each DBMS it wrote to
    must be configured and point to the server the run recorded, otherwise
    ``ConfigError``) and read whole. Journals are then undone newest first; a DBMS that
    cannot be restored stays pending and ``ImportExecutionError`` says how to retry. A
    corrupt journal stops the command there: the newer ones are undone, it and the older
    ones stay pending, and the message says to move its folder out of the journal folder.
    """
    config_path = Path(config_path)
    banner("Polyglot Import CSV", subtitle="mode: rollback")
    pending, running = _journals()
    if running:
        if running[0].is_rolling_back():
            raise ImportExecutionError(
                f"{_running_message(running[0])}. Wait for it to finish. Nothing was rolled back."
            )
        raise ImportExecutionError(
            f"{_running_message(running[0])}; its journal is not interrupted. Wait for it "
            "to finish, then run --rollback again. Nothing was rolled back."
        )
    journals = _lock_journals(pending)
    if not journals:
        note("Nothing to roll back")
        return []
    try:
        return _roll_back_locked(config_path, journals, dbms_config_path, sink_factories)
    finally:
        for journal in journals:
            _unlock(journal)


def _unlock(journal: RunJournal) -> None:
    """Drop the rollback's hold: what was not deleted is pending again."""
    try:
        (journal.path / ROLLING_BACK).unlink(missing_ok=True)
    except OSError:
        pass  # only read while the journal is locked: a stale marker is harmless
    journal.release()


def _lock_journals(pending: List[RunJournal]) -> List[RunJournal]:
    """Lock every pending journal (oldest first), each marked as being rolled back.

    A journal that vanished meanwhile was finished by another ``--rollback``: skipped.
    One that another process holds stops the command, with every lock taken released.
    """
    locked: List[RunJournal] = []
    for journal in pending:
        try:
            if journal.try_lock():
                locked.append(journal)
                journal.mark_rolling_back()
                continue
            refusal = (f"{_running_message(journal)}. Wait for it to finish. "
                       "Nothing was rolled back.") if journal.exists() else None
        except OSError as exc:
            refusal = (f"The rollback journal {journal.path} cannot be locked: {exc}. "
                       "Nothing was rolled back.")
        if refusal is not None:
            for taken in locked:
                _unlock(taken)
            raise ImportExecutionError(refusal)
    return locked


def _roll_back_locked(
    config_path: Path,
    journals: List[RunJournal],
    dbms_config_path: Optional[str | Path],
    sink_factories: Optional[Dict[str, SinkFactory]],
) -> List[RollbackResult]:
    step("Load config", str(config_path))
    configs = [_check_targets(config_path, journal, dbms_config_path) for journal in journals]
    refs: List[list] = []
    corrupt: Optional[Tuple[int, JournalCorruptError]] = None
    for i, journal in enumerate(journals):
        try:
            refs.append(read_refs(journal))
        except JournalCorruptError as exc:
            refs.append([])
            corrupt = (i, exc)  # oldest first: the last one kept is the newest corrupt
    stop = corrupt[0] if corrupt else -1
    factories = sink_factories or default_sink_factories()
    results: List[RollbackResult] = []
    for i in range(len(journals) - 1, stop, -1):
        journal = journals[i]
        step("Roll back", journal.header.run_id)
        results.append(
            rollback_run(
                journal, factories, {d: configs[i][d] for d in journal.header.dbms_order},
                refs=refs[i],
            )
        )
    failed = [r.summary(config_path) for r in results if not r.ok]
    if corrupt:
        index, exc = corrupt
        message = corrupt_journal_message(
            exc, journals[index], journal_root(),
            newer_done=sum(r.ok for r in results), older_pending=index,
        )
        raise ImportExecutionError("\n".join([message, *failed])) from exc
    if failed:
        raise ImportExecutionError("\n".join(failed))
    success(f"Rolled back {len(results)} interrupted import(s)")
    return results
