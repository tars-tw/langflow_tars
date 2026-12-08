# ruff: noqa: RUF001 - user-facing Traditional Chinese text uses full-width punctuation
"""Excel 資料分析: the spreadsheets a flow received, queried with SQL in an in-memory DuckDB.

LibreChat sends a chat's attachments with a Workflow tool call; langflow's TARS service stages them in
the flow's storage and Chat Input hands them on as ``Message.files``. Langflow never turns an Excel
workbook into model input, so this module gives the flow's Agent two tools over them instead:
``excel_list_tables`` (tables, columns, a few sample rows) and ``excel_run_query`` (one read-only SQL
query). The Agent's 「Excel 資料分析」 switch equips them when the incoming message carries a
spreadsheet; the standalone 「Excel 資料分析」 component hands the same tools to any flow.

Safety:
- Parsing runs in a child process (``excel_parse.py``) under a deadline and cell / sheet / row /
  uncompressed-size ceilings, so a hostile workbook cannot take the Langflow worker down.
- The DuckDB connection holds only in-memory tables. It cannot read or write files, attach
  databases, install or load extensions or reach the network, a query cannot change that
  (``lock_configuration``), and it runs under a memory limit with no spill directory. It lives as
  long as the run's tools, which nothing closes before garbage collection, so it runs on one thread
  by default: DuckDB then starts no worker thread of its own (``TARS_SPREADSHEET_QUERY_THREADS``
  above 1 adds that many minus one per open workspace).
- One read-only statement per call, checked by DuckDB's own parser (dynamic ``PIVOT`` allowed); a
  timeout interrupts it; a result past ``max_fetch_rows`` is refused, and output is capped at
  ``max_result_rows`` rows and ``max_result_chars`` characters.
- Paths come only from the message's files, each confined to the running flow's storage scope.

Logs carry the ``[tars-excel]`` prefix, the LibreChat ``call`` and each file's ``file_id``. They are
info level by design, so a failure can be reproduced from them: each file's format, sheets, shape and
header row, every skipped sheet and why, the schema handed to the model (names, types, row counts),
every query's SQL, duration and row count, and every failure. SQL and schema text are cut at
``LOG_TEXT_LIMIT`` characters. Cell values, sample rows and query results are never logged, apart from
literals the model writes into its SQL.
"""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from lfx.base.tars.context import LibreChatCall, current_librechat_call
from lfx.base.tars.excel_parse import ParsedFile, ParseLimits
from lfx.log.logger import logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from langchain_core.tools import BaseTool

LOG_PREFIX = "[tars-excel]"
LOG_TEXT_LIMIT = 2000

SPREADSHEET_SUFFIXES = frozenset({".xlsx", ".xls", ".csv"})

LIST_TOOL_NAME = "excel_list_tables"
QUERY_TOOL_NAME = "excel_run_query"
EXCEL_TOOL_NAMES = frozenset({LIST_TOOL_NAME, QUERY_TOOL_NAME})

SAMPLE_ROWS = 3
_EXACT_FLOAT_INT = 2**53
"""DuckDB hands a SUM over integers (HUGEINT) to pandas as float; shown as 2000, not 2000.0."""
PARSE_CACHE_SIZE = 8
PARSE_CACHE_TTL_SECONDS = 600

_IDENT_SAFE_RE = re.compile(r"[^A-Za-z0-9_\u4e00-\u9fff]")
_LEADING_BAD_RE = re.compile(r"^[^A-Za-z\u4e00-\u9fff_]+")
# Langflow's flow upload route (Playground attachments) prefixes every stored file with this.
_UPLOAD_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_(?=.)")
# DuckDB rewrites a dynamic PIVOT into a CREATE of a temporary enum type plus the SELECT, neither with
# query text of its own; that textless CREATE is the only non-SELECT statement allowed.
_INTERNAL_EXPANSION_TYPES = {"CREATE"}

FORMAT_LABELS = {"xlsx": ".xlsx", "xls": ".xls", "csv": ".csv"}

FAILURE_HINTS = {
    "markup": "這個檔案其實是網頁或 XML 格式，請用 Excel 開啟後「另存新檔」為 .xlsx 再上傳。",
    "unknown_format": "這個檔案不是 Excel（.xlsx、.xls）或 CSV 格式。",
    "encrypted": "這個檔案設有密碼保護，請移除密碼後再上傳。",
    "corrupt": "這個檔案已損毀或格式不正確，請用 Excel 開啟並重新儲存後再上傳。",
    "too_large": "這個檔案解壓縮後過大，請只保留需要的工作表或資料後再上傳。",
    "too_many_cells": "這個檔案的資料量超過上限，請只保留需要的資料後再上傳。",
    "too_many_sheets": "這個檔案的工作表過多，請只保留需要的工作表後再上傳。",
    "timeout": "讀取這個檔案的時間過長，請縮小檔案後再上傳。",
    "memory": "讀取這個檔案時記憶體不足，請縮小檔案後再上傳。",
}
UNREADABLE_HINT = "這個檔案無法讀取。"
WORKSPACE_FAILED = "附加的試算表無法載入，請重新上傳後再試。"

SKIP_REASONS = {
    "empty": "工作表是空白的",
    "no_header": "找不到標題列",
    "no_data_rows": "標題列下方沒有資料",
    "chart_sheet": "這是圖表工作表，沒有儲存格資料",
    "too_many_cells": "資料量超過上限",
}
CSV_SKIP_REASONS = {
    **SKIP_REASONS,
    "empty": "檔案是空白的",
}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


@dataclass(frozen=True)
class ExcelLimits:
    """Every ceiling, overridable per deployment through ``TARS_SPREADSHEET_*``."""

    parse_timeout_seconds: int = 60
    parse_memory_mb: int = 0
    max_cells: int = 2_000_000
    max_sheets: int = 50
    max_rows: int = 200_000
    max_uncompressed_bytes: int = 300 * 1024 * 1024
    query_timeout_seconds: int = 30
    query_memory_limit: str = "1GB"
    query_threads: int = 1
    max_fetch_rows: int = 100_000
    max_result_rows: int = 200
    max_result_chars: int = 50_000
    max_history_files: int = 5

    @classmethod
    def from_env(cls) -> ExcelLimits:
        d = cls()
        return cls(
            parse_timeout_seconds=_env_int("TARS_SPREADSHEET_PARSE_TIMEOUT_SECONDS", d.parse_timeout_seconds),
            parse_memory_mb=_env_int("TARS_SPREADSHEET_PARSE_MEMORY_MB", d.parse_memory_mb, minimum=0),
            max_cells=_env_int("TARS_SPREADSHEET_MAX_CELLS", d.max_cells),
            max_sheets=_env_int("TARS_SPREADSHEET_MAX_SHEETS", d.max_sheets),
            max_rows=_env_int("TARS_SPREADSHEET_MAX_ROWS", d.max_rows),
            max_uncompressed_bytes=_env_int("TARS_SPREADSHEET_MAX_UNCOMPRESSED_BYTES", d.max_uncompressed_bytes),
            query_timeout_seconds=_env_int("TARS_SPREADSHEET_QUERY_TIMEOUT_SECONDS", d.query_timeout_seconds),
            query_memory_limit=os.getenv("TARS_SPREADSHEET_QUERY_MEMORY_LIMIT", "").strip() or d.query_memory_limit,
            query_threads=_env_int("TARS_SPREADSHEET_QUERY_THREADS", d.query_threads),
            max_fetch_rows=_env_int("TARS_SPREADSHEET_MAX_FETCH_ROWS", d.max_fetch_rows),
            max_result_rows=_env_int("TARS_SPREADSHEET_MAX_RESULT_ROWS", d.max_result_rows),
            max_result_chars=_env_int("TARS_SPREADSHEET_MAX_RESULT_CHARS", d.max_result_chars),
            max_history_files=_env_int("TARS_SPREADSHEET_MAX_HISTORY_FILES", d.max_history_files, minimum=0),
        )

    def parse_limits(self) -> ParseLimits:
        return ParseLimits(
            max_cells=self.max_cells,
            max_sheets=self.max_sheets,
            max_rows=self.max_rows,
            max_uncompressed_bytes=self.max_uncompressed_bytes,
            memory_mb=self.parse_memory_mb,
        )


def _clip(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= LOG_TEXT_LIMIT else f"{flat[:LOG_TEXT_LIMIT]}…(truncated, {len(flat)} chars)"


def _one_line(text: Any) -> str:
    """Keep untrusted filenames and sheet names on a single log line."""
    return re.sub(r"[\r\n]+", " ", str(text))


def _head(call: LibreChatCall) -> str:
    return f"{LOG_PREFIX} call={call.call}"


def is_spreadsheet_path(path: str | Path) -> bool:
    return Path(str(path)).suffix.lower() in SPREADSHEET_SUFFIXES


def spreadsheet_paths(files: Iterable[Any] | None, *, origin: str) -> list[str]:
    """The spreadsheets among a message's files, as local paths confined to the running flow.

    The same resolution and scope check Message applies before reading an attachment for the model,
    so a path a message names outside this flow's storage is dropped (and logged), never opened.
    """
    from lfx.schema.image import get_file_paths
    from lfx.utils.file_path_security import LocalFileAccessError, enforce_current_file_access

    candidates = [f for f in (files or []) if f]
    if not candidates:
        return []
    call = current_librechat_call()
    try:
        resolved = get_file_paths(candidates)
    except Exception:  # noqa: BLE001 - a malformed file entry (e.g. from stored history) means no spreadsheets
        logger.exception(f"{_head(call)} origin={origin} could not resolve the message's files")
        return []
    paths: list[str] = []
    for path in resolved:
        if not is_spreadsheet_path(path):
            continue
        try:
            paths.append(str(enforce_current_file_access(path)))
        except (LocalFileAccessError, OSError, ValueError) as e:
            logger.warning(
                f"{_head(call)} origin={origin} refused a file outside the flow's storage: "
                f"{_one_line(path)} ({_one_line(e)})"
            )
    return paths


# ─────────────── parsing (child process) + cache ───────────────

_CacheKey = tuple[str, str, ParseLimits]
_parse_cache: OrderedDict[_CacheKey, tuple[float, ParsedFile]] = OrderedDict()
_parse_cache_lock = threading.Lock()


def _digest(path: str) -> str:
    sha = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _drop_expired() -> None:
    """Evicts every entry past the TTL, not only the one looked up, so the next parse frees stale tables.

    The caller holds ``_parse_cache_lock``.
    """
    now = time.monotonic()
    for key in [key for key, (stored, _) in _parse_cache.items() if now - stored > PARSE_CACHE_TTL_SECONDS]:
        del _parse_cache[key]


def _cached(key: _CacheKey) -> ParsedFile | None:
    with _parse_cache_lock:
        _drop_expired()
        entry = _parse_cache.get(key)
        if entry is None:
            return None
        _parse_cache.move_to_end(key)
        return entry[1]


def _remember(key: _CacheKey, parsed: ParsedFile) -> None:
    if parsed.error_kind in {"timeout", "crashed", "unreadable", "error"}:
        return
    with _parse_cache_lock:
        _drop_expired()
        _parse_cache[key] = (time.monotonic(), parsed)
        _parse_cache.move_to_end(key)
        while len(_parse_cache) > PARSE_CACHE_SIZE:
            _parse_cache.popitem(last=False)


def _failed(item: dict[str, str], kind: str, message: str) -> ParsedFile:
    return ParsedFile(name=item["name"], path=item["path"], format="-", error=message, error_kind=kind)


def _run_parser(items: list[dict[str, str]], limits: ExcelLimits) -> list[ParsedFile]:
    request = json.dumps({"files": items, "limits": asdict(limits.parse_limits())}).encode("utf-8")
    env = {**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    try:
        completed = subprocess.run(  # noqa: S603 - our own interpreter and module, no shell
            [sys.executable, "-m", "lfx.base.tars.excel_parse"],
            input=request,
            capture_output=True,
            timeout=limits.parse_timeout_seconds,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        message = f"parsing did not finish within {limits.parse_timeout_seconds}s"
        return [_failed(item, "timeout", message) for item in items]
    except OSError as e:
        message = f"could not start parser: {type(e).__name__}: {e}"
        return [_failed(item, "crashed", message) for item in items]
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        message = f"parser exited with code {completed.returncode}: {_clip(tail[0])}"
        kind = "memory" if "MemoryError" in tail[0] or completed.returncode in (-9, 137) else "crashed"
        return [_failed(item, kind, message) for item in items]
    try:
        loaded = pickle.loads(completed.stdout)  # noqa: S301 - written by our own child process
    except (pickle.UnpicklingError, EOFError, AttributeError, ValueError, TypeError) as e:
        message = f"parser returned unreadable output: {type(e).__name__}"
        return [_failed(item, "crashed", message) for item in items]
    if not isinstance(loaded, list):
        return [_failed(item, "crashed", "parser returned an unexpected payload") for item in items]
    return loaded


def parse_spreadsheets(paths: list[str], limits: ExcelLimits, call: LibreChatCall) -> list[ParsedFile]:
    """Every file parsed once per content and limit set; cached results are reused, the rest go to one child."""
    unique_paths = list(dict.fromkeys(paths))
    parse_limits = limits.parse_limits()
    results: dict[str, ParsedFile] = {}
    pending: list[tuple[_CacheKey, str, str]] = []
    for path in unique_paths:
        name = display_name(path)
        try:
            key: _CacheKey = (_digest(path), name, parse_limits)
        except OSError as e:
            failed = _failed({"path": path, "name": name}, "unreadable", f"{type(e).__name__}: {e}")
            _log_parsed(call, path, failed, 0)
            results[path] = failed
            continue
        cached = _cached(key)
        if cached is not None:
            results[path] = replace(cached, path=path)
            logger.info(f"{_head(call)} file={call.file_id_of(path)} name={_one_line(name)} reused the parsed tables")
        else:
            pending.append((key, path, name))
    if pending:
        started = time.monotonic()
        parsed = _run_parser([{"path": path, "name": name} for _, path, name in pending], limits)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        for idx, (key, path, name) in enumerate(pending):
            result = (
                parsed[idx]
                if idx < len(parsed)
                else _failed({"path": path, "name": name}, "crashed", "parser omitted this file")
            )
            _log_parsed(call, path, result, elapsed_ms)
            # When one shared child process is OOM-killed across multiple files (format == "-"),
            # we cannot tell which file caused it, so do not poison healthy siblings in the cache.
            if not (len(pending) > 1 and result.format == "-" and result.error_kind == "memory"):
                _remember(key, result)
            results[path] = result
    return [results[path] for path in unique_paths if path in results]


def _log_parsed(call: LibreChatCall, path: str, parsed: ParsedFile, elapsed_ms: int) -> None:
    head = f"{_head(call)} file={call.file_id_of(path)} name={_one_line(parsed.name)}"
    expected = Path(parsed.name).suffix.lower()
    if parsed.format in FORMAT_LABELS and FORMAT_LABELS[parsed.format] != expected:
        logger.warning(
            f"{head} extension {expected or '(none)'} but the content is {parsed.format}; read as {parsed.format}"
        )
    if parsed.error:
        log = logger.warning if parsed.error_kind in FAILURE_HINTS else logger.error
        log(
            f"{head} format={parsed.format} not loaded ({parsed.error_kind}): {_one_line(parsed.error)} ms={elapsed_ms}"
        )
        return
    sheets = "; ".join(
        f"「{_one_line(t.sheet)}」{len(t.frame)}x{len(t.frame.columns)} header_row={t.header_row + 1} merged={t.merged}"
        f"{' truncated' if t.truncated else ''}"
        for t in parsed.tables
    )
    logger.info(f"{head} format={parsed.format} tables={len(parsed.tables)} [{sheets}] ms={elapsed_ms}")
    for table in parsed.tables:
        if table.truncated:
            logger.warning(
                f"{head} sheet「{_one_line(table.sheet)}」 cut to the first {len(table.frame)} rows "
                "(TARS_SPREADSHEET_MAX_ROWS)"
            )
    for skipped in parsed.skipped:
        logger.warning(f"{head} sheet「{_one_line(skipped.sheet)}」 skipped ({skipped.reason})")


# ─────────────── SQL ───────────────


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def sanitize_table_name(raw: str, used: set[str]) -> str:
    """Identifier-safe table name, deduplicated ignoring case (DuckDB compares table names case-insensitively)."""
    cleaned = _IDENT_SAFE_RE.sub("_", str(raw).strip())
    cleaned = _LEADING_BAD_RE.sub("", cleaned) or "table"
    candidate, idx = cleaned, 2
    while candidate.casefold() in used:
        candidate = f"{cleaned}_{idx}"
        idx += 1
    used.add(candidate.casefold())
    return candidate


def check_read_only_sql(sql: str) -> str | None:
    """Why the statement is not one read-only query, or None when it is; DuckDB's parser decides."""
    import duckdb

    text = (sql or "").strip()
    if not text:
        return "Empty SQL statement."
    try:
        statements = duckdb.extract_statements(text)
    except Exception as e:  # noqa: BLE001 - any parse failure is a refusal
        return f"SQL syntax error: {e}"
    for st in statements:
        kind = st.type.name
        if kind != "SELECT" and ((st.query or "").strip() or kind not in _INTERNAL_EXPANSION_TYPES):
            return f"Only read-only SELECT statements are allowed (got {kind})."
    selects = sum(1 for st in statements if st.type.name == "SELECT")
    if selects == 0:
        return "Empty SQL statement."
    if selects > 1:
        return "Only one statement per call is allowed."
    return None


def _cell_text(value: Any, *, max_len: int | None = None) -> str:
    if value is None:
        return ""
    try:
        import pandas as pd

        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(value, float) and value.is_integer() and abs(value) < _EXACT_FLOAT_INT:
        value = int(value)
    text = str(value)
    if max_len is not None and len(text) > max_len:
        text = text[: max_len + 1]
    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "<br>")
        .replace("\n", "<br>")
        .replace("\r", "<br>")
    )


def frame_to_markdown(df: Any) -> str:
    header = "| " + " | ".join(_cell_text(c) for c in df.columns) + " |"
    divider = "|" + "|".join(" --- " for _ in df.columns) + "|"
    rows = ["| " + " | ".join(_cell_text(v) for v in row) + " |" for row in df.itertuples(index=False, name=None)]
    return "\n".join([header, divider, *rows])


def _bounded_row(values: Iterable[Any], max_chars: int) -> str:
    """Format one Markdown table row, stopping once its rendered length passes ``max_chars``."""
    parts: list[str] = []
    # After k >= 1 cells, ``used`` equals ``len("| " + " | ".join(parts) + " |")``.
    used = 1
    for value in values:
        if used > max_chars:
            break
        cell = _cell_text(value, max_len=max_chars - used + 1)
        parts.append(cell)
        used += len(cell) + 3
    return "| " + " | ".join(parts) + " |"


def _render_markdown(df: Any, max_chars: int) -> tuple[str, bool]:
    """Render ``df`` as Markdown without materializing large strings past ``max_chars``."""
    header = _bounded_row(df.columns, max_chars)
    divider_cols = min(len(df.columns), max_chars // 6 + 2)
    divider = "|" + " --- |" * divider_cols
    lines = [header, divider]
    used = len(header) + 1 + len(divider)
    if used > max_chars:
        return "\n".join(lines)[:max_chars] + "…", True
    for row in df.itertuples(index=False, name=None):
        line = _bounded_row(row, max_chars - used)
        if used + 1 + len(line) > max_chars:
            lines.append(line)
            return "\n".join(lines)[:max_chars] + "…", True
        lines.append(line)
        used += 1 + len(line)
    return "\n".join(lines), False


@dataclass
class TableInfo:
    name: str
    source: str
    sheet: str | None
    columns: list[tuple[str, str]]
    rows: int
    sample: str


class ExcelWorkspace:
    """The tables of one set of spreadsheets, built on first use and reused by every query of the run."""

    def __init__(self, paths: list[str], *, origin: str, limits: ExcelLimits | None = None) -> None:
        self.paths = list(paths)
        self.origin = origin
        self.limits = limits or ExcelLimits.from_env()
        self.call = current_librechat_call()
        self._lock = threading.Lock()
        self._built = False
        self._con: Any = None
        self._tables: list[TableInfo] = []
        self._problems: list[str] = []

    def _connect(self) -> Any:
        import duckdb

        return duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": "false",
                "autoinstall_known_extensions": "false",
                "autoload_known_extensions": "false",
                "allow_community_extensions": "false",
                "memory_limit": self.limits.query_memory_limit,
                "threads": str(self.limits.query_threads),
                "temp_directory": "",
                "lock_configuration": "true",
            },
        )

    def _ensure_built(self) -> None:
        """Parse and load once per workspace; a failure is recorded, not retried, and never raised."""
        with self._lock:
            if self._built:
                return
            self._built = True
            con = None
            try:
                parsed = parse_spreadsheets(self.paths, self.limits, self.call)
                con = self._connect()
                self._load(con, parsed)
            except Exception:  # noqa: BLE001 - a file gone mid-run, a bad limit or a broken parser: the run goes on
                logger.exception(f"{_head(self.call)} origin={self.origin} could not load the spreadsheets")
                if con is not None:
                    with suppress(Exception):
                        con.close()
                self._tables.clear()
                self._problems = [f"{WORKSPACE_FAILED}（參考編號：call={self.call.call}）"]
                return
            self._con = con
            self._log_schema()

    def _load(self, con: Any, parsed: list[ParsedFile]) -> None:
        used: set[str] = set()
        for result in parsed:
            if result.error:
                hint = FAILURE_HINTS.get(result.error_kind or "", UNREADABLE_HINT)
                self._problems.append(f"「{result.name}」：{hint}")
                continue
            for skipped in result.skipped:
                reasons = CSV_SKIP_REASONS if result.format == "csv" else SKIP_REASONS
                reason = reasons.get(skipped.reason, skipped.reason)
                target = (
                    f"「{result.name}」" if result.format == "csv" else f"「{result.name}」的工作表「{skipped.sheet}」"
                )
                self._problems.append(f"{target}未載入：{reason}。")
            stem = Path(result.name).stem
            for table in result.tables:
                base = stem if result.format == "csv" else f"{stem}__{table.sheet}"
                self._register(con, sanitize_table_name(base, used), table, result, result.path)

    def _register(self, con: Any, name: str, table: Any, result: ParsedFile, path: str) -> None:
        import duckdb

        quoted = quote_ident(name)
        try:
            con.register("__tars_excel_tmp", table.frame)
            try:
                con.execute(f"CREATE TABLE {quoted} AS SELECT * FROM __tars_excel_tmp")  # noqa: S608 - quoted identifier
            finally:
                with suppress(Exception):
                    con.unregister("__tars_excel_tmp")
            columns = [
                (str(c), str(t))
                for c, t in con.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = ? ORDER BY ordinal_position",
                    [name],
                ).fetchall()
            ]
            count_row = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()  # noqa: S608
            rows = int(count_row[0]) if count_row else 0
            sample, sample_truncated = _render_markdown(
                con.execute(f"SELECT * FROM {quoted} LIMIT {SAMPLE_ROWS}").fetchdf(),  # noqa: S608
                self.limits.max_result_chars,
            )
            if sample_truncated:
                sample += f"\n(sample truncated at {self.limits.max_result_chars:,} characters)"
        except duckdb.OutOfMemoryException:
            with suppress(Exception):
                con.execute(f"DROP TABLE IF EXISTS {quoted}")
            logger.warning(
                f"{_head(self.call)} file={self.call.file_id_of(path)} sheet「{_one_line(table.sheet)}」 does not fit "
                f"{self.limits.query_memory_limit} (TARS_SPREADSHEET_QUERY_MEMORY_LIMIT); not loaded"
            )
            target = f"「{result.name}」" if result.format == "csv" else f"「{result.name}」的工作表「{table.sheet}」"
            self._problems.append(f"{target}過大，無法載入查詢。")
            return
        except (duckdb.Error, ValueError, TypeError, OverflowError) as e:
            with suppress(Exception):
                con.execute(f"DROP TABLE IF EXISTS {quoted}")
            # Log only the error type so an unconvertible cell value never enters server logs.
            logger.warning(
                f"{_head(self.call)} file={self.call.file_id_of(path)} sheet「{_one_line(table.sheet)}」 "
                f"could not be loaded ({type(e).__name__})"
            )
            target = f"「{result.name}」" if result.format == "csv" else f"「{result.name}」的工作表「{table.sheet}」"
            self._problems.append(f"{target}無法載入查詢。")
            return
        sheet = None if result.format == "csv" else table.sheet
        self._tables.append(TableInfo(name, result.name, sheet, columns, rows, sample))

    def _log_schema(self) -> None:
        summary = "; ".join(
            f"{t.name}({t.rows} rows: {', '.join(f'{c} {k}' for c, k in t.columns)})" for t in self._tables
        )
        logger.info(f"{_head(self.call)} origin={self.origin} loaded {len(self._tables)} table(s): {_clip(summary)}")

    def describe(self) -> str:
        """What the model reads from ``excel_list_tables``: tables, columns, samples and what was left out."""
        started = time.monotonic()
        self._ensure_built()
        parts: list[str] = []
        for t in self._tables:
            source = f"「{t.source}」" + (f" → sheet「{t.sheet}」" if t.sheet else "")
            columns = "\n".join(f"  - {quote_ident(c)} ({k})" for c, k in t.columns)
            parts.append(
                f"### {t.name}\nsource: {source}\nrows: {t.rows}\ncolumns:\n{columns}\nsample rows:\n{t.sample}"
            )
        if self._problems:
            parts.append(
                f"### Not loaded (reference: call={self.call.call})\n" + "\n".join(f"- {p}" for p in self._problems)
            )
        if not self._tables:
            parts.insert(0, "No table could be loaded from the attached spreadsheets.")
        parts.append(
            "Cells shown as <br> or \\| are line breaks and literal | for display only; "
            "do not write them in SQL. Quote table and column names with double quotes."
        )
        logger.info(
            f"{_head(self.call)} origin={self.origin} listed {len(self._tables)} table(s) "
            f"ms={int((time.monotonic() - started) * 1000)}"
        )
        return "\n\n".join(parts)

    def query(self, sql: str) -> str:
        """Run one read-only query; the markdown result, or a message saying why it did not run."""
        import duckdb

        started = time.monotonic()
        head = f"{_head(self.call)} origin={self.origin} query"
        problem = check_read_only_sql(sql)
        if problem:
            logger.warning(f"{head} refused: {problem} sql={_clip(sql)}")
            return f"Query refused: {problem} (reference: call={self.call.call})"
        self._ensure_built()
        with self._lock:
            # One cursor per call: an Agent may run tool calls in parallel threads, and a DuckDB
            # connection is not thread-safe. Cursors share the in-memory tables and the locked config.
            cursor = self._con.cursor() if self._tables and self._con is not None else None
        if cursor is None:
            logger.warning(f"{head} has no tables to run on sql={_clip(sql)}")
            return "No table could be loaded from the attached spreadsheets; call excel_list_tables to see why."
        cursor_lock = threading.Lock()
        closed = False

        def _interrupt() -> None:
            with cursor_lock:
                if not closed:
                    with suppress(Exception):
                        cursor.interrupt()

        timer = threading.Timer(self.limits.query_timeout_seconds, _interrupt)
        timer.daemon = True
        timer.start()
        try:
            outcome = self._fetch(cursor.execute(sql))
        except duckdb.InterruptException:
            msg = (
                f"The query was stopped after {self.limits.query_timeout_seconds} seconds. "
                "Filter or aggregate earlier and add a LIMIT."
            )
            outcome = ("timeout", msg, msg)
        except duckdb.OutOfMemoryException:
            msg = (
                f"The query ran out of its {self.limits.query_memory_limit} memory budget. "
                "Filter or aggregate earlier and select only the columns you need."
            )
            outcome = ("memory", msg, msg)
        except duckdb.Error as e:
            # Runtime data errors (e.g. ConversionException) can quote a cell value; keep full text for the model
            # but omit the value from server logs.
            schema_error = isinstance(e, (duckdb.ParserException, duckdb.BinderException, duckdb.CatalogException))
            log_msg = f"SQL error: {e}" if schema_error else f"SQL error ({type(e).__name__})"
            outcome = ("sql_error", f"SQL error: {e}", log_msg)
        except Exception as e:  # noqa: BLE001 - reported to the model, logged with the stack
            logger.exception(f"{head} failed unexpectedly sql={_clip(sql)}")
            return f"The query failed: {type(e).__name__} (reference: call={self.call.call})"
        finally:
            timer.cancel()
            with cursor_lock:
                closed = True
                with suppress(Exception):
                    cursor.close()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if isinstance(outcome, tuple):
            kind, message, log_message = outcome
            logger.warning(f"{head} failed ({kind}) ms={elapsed_ms} sql={_clip(sql)} error={_clip(log_message)}")
            return f"{message} (reference: call={self.call.call})"
        total = len(outcome)
        shown = outcome
        truncated = total > self.limits.max_result_rows
        head_rows = (self.limits.max_result_rows + 1) // 2
        tail_rows = self.limits.max_result_rows - head_rows
        if truncated:
            if tail_rows > 0:
                import pandas as pd

                shown = pd.concat([outcome.head(head_rows), outcome.tail(tail_rows)], ignore_index=True)
            else:
                shown = outcome.head(head_rows)
        if total == 0:
            logger.info(f"{head} rows=0 truncated=False ms={elapsed_ms} sql={_clip(sql)}")
            return "(no rows)"
        text, chars_truncated = _render_markdown(shown, self.limits.max_result_chars)
        logger.info(f"{head} rows={total} truncated={truncated or chars_truncated} ms={elapsed_ms} sql={_clip(sql)}")
        notes: list[str] = []
        if truncated:
            if tail_rows == 0:
                notes.append(f"({total} rows in total; the first {head_rows} is shown)")
            elif head_rows == tail_rows:
                notes.append(f"({total} rows in total; the first and last {head_rows} are shown)")
            else:
                notes.append(f"({total} rows in total; the first {head_rows} and last {tail_rows} are shown)")
        if chars_truncated:
            notes.append(
                f"(output truncated at {self.limits.max_result_chars:,} characters; "
                "select fewer columns or add a LIMIT)"
            )
        if notes:
            text += "\n\n" + "\n".join(notes)
        return text

    def _fetch(self, result: Any) -> Any:
        import pandas as pd

        cap = self.limits.max_fetch_rows
        chunks = [result.fetch_df_chunk()]
        total = len(chunks[0])
        while total <= cap and not chunks[-1].empty:
            chunks.append(result.fetch_df_chunk())
            total += len(chunks[-1])
        if total > cap:
            msg = f"The query returns more than {cap:,} rows. Aggregate, filter, or add a LIMIT."
            return ("too_many_rows", msg, msg)
        non_empty = [chunk for chunk in chunks if not chunk.empty]
        if not non_empty:
            return chunks[0]
        return pd.concat(non_empty, ignore_index=True) if len(non_empty) > 1 else non_empty[0]

    def close(self) -> None:
        with self._lock:
            con, self._con = self._con, None
            if con is not None:
                with suppress(Exception):
                    con.close()


class _NoArguments(BaseModel):
    pass


class _QueryArguments(BaseModel):
    sql: str = Field(description="One read-only DuckDB SELECT over the tables excel_list_tables lists.")


LIST_DESCRIPTION = (
    "List the tables loaded from the Excel/CSV files attached to this conversation: each table's name, "
    "source file and sheet, row count, columns with types, and a few sample rows. Call this first."
)
QUERY_DESCRIPTION = (
    "Run one read-only SQL SELECT (DuckDB dialect) over the tables from excel_list_tables and get the rows "
    "back as a markdown table. Use it to filter, sum, count, group, sort and compare the spreadsheet data. "
    "Quote table and column names with double quotes."
)


def display_name(path: str) -> str:
    """A spreadsheet's name as the person attached it, without the upload prefix Langflow stores it under."""
    return _UPLOAD_STAMP_RE.sub("", Path(path).name, count=1)


def _naming_files(description: str, workspace: ExcelWorkspace) -> str:
    """The description plus the attached files, so a model asked about "this file" knows one is there.

    The Agent hands a spreadsheet to the model only through these tools (it is not text the prompt can
    carry), so without the names a question like "analyze this file" reads as one with no attachment.
    """
    names = "、".join(f"「{display_name(path)}」" for path in workspace.paths)
    if not names:
        return description
    return f"{description} Spreadsheets in this conversation, newest first: {names}."


def _answering(workspace: ExcelWorkspace, tool_name: str, run: Callable[..., str]) -> Callable[..., str]:
    """``run`` turned into a tool body that always answers: a raised error would end the Agent's run."""

    def answer(*args: Any) -> str:
        try:
            return run(*args)
        except Exception as e:  # noqa: BLE001 - reported to the model, logged with the stack
            logger.exception(f"{_head(workspace.call)} origin={workspace.origin} {tool_name} failed")
            return f"{tool_name} failed: {type(e).__name__} (reference: call={workspace.call.call})"

    return answer


def build_excel_tools(workspace: ExcelWorkspace) -> list[BaseTool]:
    import asyncio

    from langchain_core.tools import StructuredTool

    describe = _answering(workspace, LIST_TOOL_NAME, workspace.describe)
    query = _answering(workspace, QUERY_TOOL_NAME, workspace.query)

    def list_tables() -> str:
        return describe()

    def run_query(sql: str) -> str:
        return query(sql)

    async def alist_tables() -> str:
        return await asyncio.to_thread(describe)

    async def arun_query(sql: str) -> str:
        return await asyncio.to_thread(query, sql)

    return [
        StructuredTool.from_function(
            func=list_tables,
            coroutine=alist_tables,
            name=LIST_TOOL_NAME,
            description=_naming_files(LIST_DESCRIPTION, workspace),
            args_schema=_NoArguments,
        ),
        StructuredTool.from_function(
            func=run_query,
            coroutine=arun_query,
            name=QUERY_TOOL_NAME,
            description=_naming_files(QUERY_DESCRIPTION, workspace),
            args_schema=_QueryArguments,
        ),
    ]


def message_files(value: Any) -> list[Any]:
    """The files a message-like input carries (a Message, or a list of them), else none."""
    items = value if isinstance(value, list) else [value]
    files: list[Any] = []
    for item in items:
        raw = getattr(item, "files", None)
        if isinstance(raw, (list, tuple, set)):
            files.extend(raw)
        elif raw:
            files.append(raw)
    return files


def history_spreadsheet_paths(history: Iterable[Any] | None, *, exclude: Iterable[str], limit: int) -> list[str]:
    """Spreadsheets attached earlier in the session, newest first, so a follow-up needs no re-upload.

    A name already attached (to this message or a newer one) keeps its newest copy. Files that are gone
    (a LibreChat staging past its TTL) are skipped. History is what the Agent already read for its memory,
    so it follows the same session, flow and owner scope, and ``n_messages = 0`` turns this off too.
    """
    if limit <= 0 or not history:
        return []
    seen = {display_name(path) for path in exclude}
    found: list[str] = []
    for message in reversed(list(history)):
        for path in spreadsheet_paths(message_files(message), origin="history"):
            name = display_name(path)
            if name in seen:
                continue
            try:
                exists = Path(path).is_file()
            except OSError:
                continue
            if not exists:
                continue
            seen.add(name)
            found.append(path)
            if len(found) >= limit:
                return found
    return found


def equip_agent_excel_tools(
    *,
    enabled: bool,
    input_value: Any,
    tools: list[Any] | None,
    history: Iterable[Any] | None = None,
    notify: Callable[[str], None] | None = None,
) -> list[Any]:
    """The Agent's tools plus the Excel 資料分析 pair when the conversation carries a spreadsheet.

    Called from the Agent's ``get_agent_requirements`` beside its date and calculator tools. The
    spreadsheets are this message's plus the newest earlier ones in ``history``. Logs the decision
    whenever there is one, and ``notify`` tells the canvas when a spreadsheet just attached goes unread,
    so "the Agent did not see my Excel" has an answer without the server log. Never raises: on any
    failure the Agent runs with the tools it was given.
    """
    current: list[Any] = []
    try:
        if isinstance(tools, list):
            current = list(tools)
        elif tools is None or tools == "":
            current = []
        elif isinstance(tools, (tuple, set)):
            current = list(tools)
        else:
            current = [tools]
        return _equip(enabled=enabled, input_value=input_value, current=current, history=history, notify=notify)
    except Exception:  # noqa: BLE001 - a spreadsheet problem must not stop the Agent
        logger.exception(f"{_head(current_librechat_call())} origin=agent could not equip the Excel tools")
        return current


def _equip(
    *,
    enabled: bool,
    input_value: Any,
    current: list[Any],
    history: Iterable[Any] | None,
    notify: Callable[[str], None] | None,
) -> list[Any]:
    files = message_files(input_value)
    call = current_librechat_call()
    head = f"{_head(call)} origin=agent"
    attached = spreadsheet_paths(files, origin="agent") if files else []
    if files and not attached:
        logger.info(f"{head} not equipped: the message's {len(files)} file(s) include no spreadsheet")
    limit = ExcelLimits.from_env().max_history_files
    earlier = history_spreadsheet_paths(history, exclude=attached, limit=limit) if enabled else []
    paths = [*attached, *earlier]
    if not paths:
        return current
    names = ", ".join(f"{call.file_id_of(p)}:{_one_line(display_name(p))}" for p in paths)
    if any(getattr(tool, "name", None) in EXCEL_TOOL_NAMES for tool in current):
        logger.info(
            f"{head} not equipped: the Agent already has the Excel tools "
            f"(a connected Excel 資料分析 component, or an earlier attempt of this run) ({names})"
        )
        return current
    if not enabled:
        logger.info(f"{head} not equipped: the Agent's Excel 資料分析 switch is off ({names})")
        if notify is not None:
            listed = "、".join(f"「{display_name(p)}」" for p in attached)
            notify(f"這則訊息附有{listed}，但 Agent 的「Excel 資料分析」開關未開啟，所以不會讀取這些檔案。")
        return current
    from_history = f" ({len(earlier)} from earlier messages)" if earlier else ""
    logger.info(f"{head} equipped {LIST_TOOL_NAME}, {QUERY_TOOL_NAME} for {names}{from_history}")
    return [*current, *build_excel_tools(ExcelWorkspace(paths, origin="agent"))]
