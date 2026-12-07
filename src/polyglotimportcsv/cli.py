"""Command-line interface for PolyglotImportCSV."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

import click

from polyglotimportcsv.business_exception import BusinessException
from polyglotimportcsv.dbms_check import not_ready_message
from polyglotimportcsv.import_plan import DEFAULT_BATCH_LINES, MAX_BATCH_LINES, MIN_BATCH_LINES
from polyglotimportcsv.reporting import DEFAULT_SAMPLE_SIZE, error, kv, setup_reporting
from polyglotimportcsv.runner import run_check, run_import, run_rollback
from polyglotimportcsv.stream_source import MAX_CHUNK_MB, MIN_CHUNK_MB

logger = logging.getLogger(__name__)


def _ensure_utf8_output() -> None:
    """Write UTF-8 when stdout/stderr are a pipe or file in a legacy code page.

    A redirected stream on Windows uses the ANSI code page (cp1252 on a
    Brazilian machine), which cannot encode the box-drawing characters rich
    draws its banner and tables with, so ``polyglotimportcsv ... > saida.txt``
    died with UnicodeEncodeError before importing anything. A real console is
    already UTF-8 (PEP 528) and is left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _parse_source_overrides(pairs: Tuple[str, ...]) -> Dict[str, str]:
    overrides: Dict[str, str] = {}
    for pair in pairs:
        name, sep, path = pair.partition("=")
        if not sep or not name.strip() or not path.strip():
            raise click.UsageError(
                f"--source expects NAME=PATH, got: {pair!r}"
            )
        overrides[name.strip()] = path.strip()
    return overrides


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON import (mapping) configuration with the 'sources' block.",
)
@click.option(
    "--dbms-config",
    "dbms_config_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON DBMS connection configuration. Defaults to dbms_config.json next to --config.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Run every check, on headers and on the data rows, and print the row counts; "
    "do not connect to databases.",
)
@click.option(
    "--check-dbms",
    "check_dbms_only",
    is_flag=True,
    help="Only check that the target DBMS answer, show how to start the ones "
    "that do not, and exit (0 when all are up). Imports nothing.",
)
@click.option(
    "--rollback",
    "rollback_only",
    is_flag=True,
    help="Undo the interrupted import recorded in the rollback journal, then exit.",
)
@click.option(
    "--no-rollback",
    "no_rollback",
    is_flag=True,
    help="Write without the rollback journal: a failed write leaves partial data.",
)
@click.option(
    "--only",
    default="",
    help="Comma-separated DBMS to run (postgres,redis,mongodb,cassandra,neo4j). Empty = all configured.",
)
@click.option(
    "--chunk-size",
    "chunk_size_mb",
    type=click.IntRange(MIN_CHUNK_MB, MAX_CHUNK_MB),
    default=None,
    show_default=False,
    metavar="MB",
    help="Memory budget of each read chunk, in MB (16-256). Default: chosen for each run "
    "from the largest source and the free memory. Rows per chunk follow each file's "
    "row width.",
)
@click.option(
    "--batch-size",
    "batch_size",
    type=click.IntRange(MIN_BATCH_LINES, MAX_BATCH_LINES),
    default=None,
    show_default=False,
    metavar="N",
    help="Rows per write batch (512-8192), capped at the rows of one read chunk. "
    f"Default: {DEFAULT_BATCH_LINES}.",
)
@click.option(
    "--source",
    "source_pairs",
    multiple=True,
    metavar="NAME=PATH",
    help="Override the CSV path of a source declared in the config (repeatable).",
)
@click.option(
    "--log-level",
    "log_level",
    default="INFO",
    show_default=True,
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"], case_sensitive=False),
    help="Terminal log level; the session log file always records DEBUG.",
)
@click.option(
    "--show-data/--no-data",
    "show_data",
    default=None,
    help="Show every row (--show-data) or none (--no-data) of each entity. "
    "Default: a sample of the first rows (see --sample).",
)
@click.option(
    "--sample",
    "sample_size",
    default=None,
    type=click.IntRange(min=1),
    metavar="N",
    help=f"Rows shown per entity by the default sample display (default: {DEFAULT_SAMPLE_SIZE}).",
)
@click.option(
    "--benchmark",
    is_flag=True,
    help="Record per-phase metrics to benchmarks/ after the run (implies --no-data).",
)
def main(
    config_path: Path,
    dbms_config_path: Path,
    dry_run: bool,
    check_dbms_only: bool,
    rollback_only: bool,
    no_rollback: bool,
    only: str,
    chunk_size_mb: Optional[int],
    batch_size: Optional[int],
    source_pairs: Tuple[str, ...],
    log_level: str,
    show_data: Optional[bool],
    sample_size: Optional[int],
    benchmark: bool,
) -> None:
    """Import CSV sources into multiple databases according to --config."""
    _ensure_utf8_output()
    if check_dbms_only and (dry_run or benchmark):
        raise click.UsageError("--check-dbms cannot be combined with --dry-run or --benchmark.")
    if rollback_only:
        # --rollback undoes every interrupted import as it was recorded: these options
        # would be ignored, so they are refused rather than silently dropped.
        used = [
            name
            for name, given in (
                ("--dry-run", dry_run),
                ("--no-rollback", no_rollback),
                ("--benchmark", benchmark),
                ("--check-dbms", check_dbms_only),
                ("--only", bool(only)),
                ("--source", bool(source_pairs)),
                ("--chunk-size", chunk_size_mb is not None),
                ("--batch-size", batch_size is not None),
                ("--show-data/--no-data", show_data is not None),
                ("--sample", sample_size is not None),
            )
            if given
        ]
        if used:
            raise click.UsageError(
                f"--rollback cannot be combined with {', '.join(used)}; "
                "it only takes --config, --dbms-config and --log-level."
            )
    if sample_size is not None and show_data is not None:
        raise click.UsageError(
            "--sample only applies to the sample display; "
            "do not combine it with --show-data or --no-data."
        )
    log_path = setup_reporting(getattr(logging, log_level.upper()))
    if log_path is not None:
        kv("Log file", log_path)
    only_list = [x.strip() for x in only.split(",") if x.strip()] if only else None
    overrides = _parse_source_overrides(source_pairs)
    try:
        if rollback_only:
            run_rollback(config_path, dbms_config_path=dbms_config_path)
            return
        if check_dbms_only:
            report = run_check(config_path, dbms_config_path=dbms_config_path, only=only_list)
            if not report.ok:
                error(not_ready_message(report))
                sys.exit(1)
            return
        run_import(
            config_path,
            dbms_config_path=dbms_config_path,
            dry_run=dry_run,
            only=only_list,
            source_overrides=overrides or None,
            show_data=show_data,
            sample_size=sample_size if sample_size is not None else DEFAULT_SAMPLE_SIZE,
            benchmark=benchmark,
            chunk_size_mb=chunk_size_mb,
            batch_size=batch_size,
            rollback=not no_rollback,
        )
    except KeyboardInterrupt:
        error(
            "Interrupted. If the import had started writing, run: "
            f"polyglotimportcsv --config {config_path.as_posix()} --rollback"
        )
        sys.exit(130)
    except BusinessException as e:
        error(str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
