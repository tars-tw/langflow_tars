"""Spreadsheets turned into tables, in a child process: ``python -m lfx.base.tars.excel_parse``.

The parent (``spreadsheets.py``) writes a JSON request on stdin -- ``{"files": [{"path", "name"}],
"limits": {...}}`` -- and reads a pickled ``list[ParsedFile]`` from stdout. A workbook is untrusted
input: a zip bomb, a sheet declaring a million rows or a malformed BIFF record must cost this child,
which the parent kills at its deadline, never the Langflow worker. The child also caps its own
address space where the OS enforces one (``TARS_SPREADSHEET_PARSE_MEMORY_MB``, off by default),
refuses a workbook past the uncompressed-size ceiling before opening it (and past the sheet
ceiling once opened), and stops at the cell ceiling while building each sheet's grid. openpyxl loads
a whole xlsx before that grid exists, so an xlsx whose worksheets store more values than the cell
ceiling is refused while its archive is checked, before openpyxl opens it.

The format comes from the file's first bytes, never its name: ``PK`` is OOXML (openpyxl, cached
values only, so no formula ever runs), ``D0 CF 11 E0`` is the legacy BIFF ``.xls`` (xlrd, with
formatting info so merged cells survive), markup is an HTML or XML export saved as ``.xls`` (refused
with a clear reason), and anything else named ``.csv`` is text. Every sheet goes through the same
layout steps as pwc_tars's heuristic loader (``agent_tools/excel_normalizer.py``): trim ghost cells,
fill merged ranges with their anchor, pick the header row, build the frame.
"""

from __future__ import annotations

import csv
import io
import json
import pickle
import re
import struct
import sys
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

XLSX_MAGIC = b"PK\x03\x04"
XLS_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")
MARKUP_SNIFF_BYTES = 2048
MARKUP_MARKERS = (b"<html", b"<table", b"<?xml", b"<!doctype", b"<workbook")

CSV_ENCODINGS = ("utf-8-sig", "cp950", "big5", "gb18030")
CSV_DELIMITERS = (",", ";", "\t", "|")
CSV_SNIFF_LINES = 50

EXCEL_ERROR_LITERALS = {"#VALUE!", "#REF!", "#DIV/0!", "#N/A", "#NAME?", "#NULL!", "#NUM!", "#SPILL!", "#CALC!"}
MAX_NUMERIC_DIGITS = 15
_NUMERIC_TEXT_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_LEADING_ZERO_RE = re.compile(r"^[+-]?0\d")
_WORKSHEET_PART_RE = re.compile(r"^xl/worksheets/[^/]+\.xml$", re.IGNORECASE)
_CELL_VALUE_TAGS = (b"<v>", b"<is>")


@dataclass(frozen=True)
class ParseLimits:
    max_cells: int = 2_000_000
    max_sheets: int = 50
    max_rows: int = 200_000
    max_uncompressed_bytes: int = 300 * 1024 * 1024
    memory_mb: int = 0


@dataclass
class ParsedTable:
    sheet: str
    frame: Any
    header_row: int
    source_rows: int
    source_cols: int
    merged: int
    truncated: bool = False


@dataclass
class SkippedSheet:
    sheet: str
    reason: str


@dataclass
class ParsedFile:
    name: str
    path: str
    format: str
    tables: list[ParsedTable] = field(default_factory=list)
    skipped: list[SkippedSheet] = field(default_factory=list)
    error: str | None = None
    error_kind: str | None = None


class SpreadsheetRefused(Exception):  # noqa: N818 - a refusal, not a crash
    """A workbook this parser will not open; ``kind`` is the machine-readable reason."""

    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


class _CellBudget:
    def __init__(self, limit: int) -> None:
        self.remaining = limit

    def take(self, cells: int) -> bool:
        if cells > self.remaining:
            return False
        self.remaining -= cells
        return True


def sniff_format(path: str | Path) -> str:
    """``xlsx`` / ``xls`` / ``markup`` / ``csv`` / ``unknown``, from the content first."""
    with Path(path).open("rb") as f:
        head = f.read(MARKUP_SNIFF_BYTES)
    if head.startswith(XLSX_MAGIC):
        return "xlsx"
    if head.startswith(XLS_MAGIC):
        return "xls"
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if text.startswith(b"<") and any(marker in text for marker in MARKUP_MARKERS):
        return "markup"
    if Path(path).suffix.lower() == ".csv":
        return "csv"
    return "unknown"


def trim_grid(rows: Any, budget: _CellBudget | None = None) -> list[list[Any]]:
    """Trim trailing empty columns and rows; pads rows back to the widest real row."""
    trimmed: list[list[Any]] = []
    max_width = 0
    pending_empty = 0
    charged = 0
    for row in rows:
        width = 0
        for col_idx in range(len(row) - 1, -1, -1):
            cell = row[col_idx]
            if cell is not None and str(cell).strip():
                width = col_idx + 1
                break
        if width == 0:
            # Defer blank rows so trailing empties never consume memory or budget.
            pending_empty += 1
            continue
        new_rows = len(trimmed) + pending_empty + 1
        new_max = max(max_width, width)
        # Charge the padded rectangle (rows * max_width) so a single wide cell cannot amplify RAM later.
        new_charged = new_rows * new_max
        if budget is not None and not budget.take(new_charged - charged):
            msg = "the workbook has more cells than the parser allows"
            raise SpreadsheetRefused(msg, kind="too_many_cells")
        charged = new_charged
        if pending_empty:
            trimmed.extend([] for _ in range(pending_empty))
            pending_empty = 0
        trimmed.append(list(row[:width]))
        max_width = new_max
    if max_width == 0:
        return []
    for row in trimmed:
        if len(row) < max_width:
            row.extend([None] * (max_width - len(row)))
    return trimmed


def fill_ranges(grid: list[list[Any]], ranges: list[tuple[int, int, int, int]]) -> None:
    """Fill each merged range (0-based, inclusive ``r1, c1, r2, c2``) with its anchor value."""
    for r1, c1, r2, c2 in ranges:
        if r1 < 0 or c1 < 0 or r1 >= len(grid) or c1 >= len(grid[r1]):
            continue
        anchor = grid[r1][c1]
        for r in range(r1, min(r2 + 1, len(grid))):
            for c in range(c1, min(c2 + 1, len(grid[r]))):
                if r != r1 or c != c1:
                    grid[r][c] = anchor


def detect_header_row(grid: list[list[Any]]) -> int | None:
    """The row that most plausibly holds column headers (pwc_tars's scoring, unchanged)."""
    if not grid:
        return None
    scores: list[int] = []
    unique_counts: list[int] = []
    for row in grid:
        non_empty = [v for v in row if v is not None and str(v).strip() != ""]
        if not non_empty:
            scores.append(-1)
            unique_counts.append(0)
            continue
        unique = len({str(v).strip() for v in non_empty})
        long_cells = sum(1 for v in non_empty if len(str(v)) > 80)  # noqa: PLR2004
        short_only = all(len(str(v)) <= 40 for v in non_empty)  # noqa: PLR2004
        scores.append(unique - 2 * long_cells + (1 if short_only else 0))
        unique_counts.append(unique)
    if max(scores) < 3:  # noqa: PLR2004
        return 0
    threshold = max(scores) - 1
    for idx, score in enumerate(scores):
        if score < threshold:
            continue
        min_data_cells = max(2, max(unique_counts[idx], 1) // 3)
        for nxt in range(idx + 1, len(grid)):
            filled = [v for v in grid[nxt] if v is not None and str(v).strip() != ""]
            if not filled:
                continue
            if len(filled) >= min_data_cells:
                return idx
            break
    return 0


def _clean_cell(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped in EXCEL_ERROR_LITERALS:
            return None
        return stripped or None
    return value


def _column_names(header: list[Any]) -> list[str]:
    """Header cells as column names, unique ignoring case as DuckDB compares identifiers.

    A repeat gets the next free ``_<n>``, skipping a suffixed name the header already holds
    (``a_2, a, a`` -> ``a_2, a, a_3``): a duplicate would make ``df[col]`` a frame and lose the file.
    """
    columns: list[str] = []
    taken: set[str] = set()
    last_suffix: dict[str, int] = {}
    for i, raw in enumerate(header):
        base = "" if raw is None else re.sub(r"\s+", " ", str(raw).strip())
        base = base or f"column_{i + 1}"
        key = base.casefold()
        name, suffix = base, last_suffix.get(key, 1)
        while name.casefold() in taken:
            suffix += 1
            name = f"{base}_{suffix}"
        last_suffix[key] = suffix
        taken.add(name.casefold())
        columns.append(name)
    return columns


def _coerce_numeric_text(df: Any) -> Any:
    """Text columns holding only plain numbers become numeric; codes with leading zeros stay text."""
    import pandas as pd

    for col in df.columns:
        if not (pd.api.types.is_object_dtype(df[col]) or pd.api.types.is_string_dtype(df[col])):
            continue
        values = df[col].dropna()
        if values.empty or not all(isinstance(v, str) for v in values):
            continue
        values = values.astype(str).str.strip()
        if not values.str.match(_NUMERIC_TEXT_RE).all() or values.str.match(_LEADING_ZERO_RE).any():
            continue
        if values.str.count(r"\d").max() > MAX_NUMERIC_DIGITS:
            continue
        df[col] = pd.to_numeric(df[col].map(lambda v: None if pd.isna(v) else str(v).replace(",", "")), errors="coerce")
    return df


def grid_to_table(sheet: str, grid: list[list[Any]], merged: int, limits: ParseLimits) -> ParsedTable | SkippedSheet:
    import pandas as pd

    if not grid:
        return SkippedSheet(sheet, "empty")
    header_row = detect_header_row(grid)
    if header_row is None or header_row + 1 >= len(grid):
        return SkippedSheet(sheet, "no_header")
    columns = _column_names(grid[header_row])
    width = len(columns)
    body = [[_clean_cell(v) for v in (row + [None] * (width - len(row)))[:width]] for row in grid[header_row + 1 :]]
    df = pd.DataFrame(body, columns=pd.Index(columns)).dropna(how="all")
    df = df.loc[:, df.notna().any()].reset_index(drop=True)
    if df.empty:
        return SkippedSheet(sheet, "no_data_rows")
    truncated = len(df) > limits.max_rows
    if truncated:
        df = df.head(limits.max_rows)
    df = _coerce_numeric_text(df)
    return ParsedTable(sheet, df, header_row, len(grid), len(grid[0]), merged, truncated)


def _check_zip(path: str, limits: ParseLimits) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            declared = sum(info.file_size for info in infos)
            if declared > limits.max_uncompressed_bytes:
                msg = f"expands to {declared} bytes, over the {limits.max_uncompressed_bytes}-byte limit"
                raise SpreadsheetRefused(msg, kind="too_large")
            # Stream-count actual bytes so a spoofed central-directory file_size cannot bypass the cap.
            actual = 0
            values = 0
            for info in infos:
                counts_values = _WORKSHEET_PART_RE.match(getattr(info, "filename", "")) is not None
                tails = [b""] * len(_CELL_VALUE_TAGS)
                with archive.open(info) as member:
                    while chunk := member.read(min(1024 * 1024, limits.max_uncompressed_bytes - actual + 1)):
                        actual += len(chunk)
                        if actual > limits.max_uncompressed_bytes:
                            msg = f"expands past the {limits.max_uncompressed_bytes}-byte limit"
                            raise SpreadsheetRefused(msg, kind="too_large")
                        if counts_values:
                            # Count stored values (<v>) and inline strings (<is>) with per-tag tails so a
                            # split tag is counted once and never double-counted across chunks.
                            for idx, tag in enumerate(_CELL_VALUE_TAGS):
                                window = tails[idx] + chunk
                                values += window.count(tag)
                                tails[idx] = window[-(len(tag) - 1) :]
                            # Fail fast before decompressing the rest of the archive or opening openpyxl
                            # (a 5M-cell workbook of 11 MB peaks near 2 GB). A lower bound: prefixed markup
                            # (e.g. ``<x:v>``) is not counted here and still meets the budget in trim_grid.
                            if values > limits.max_cells:
                                msg = "the workbook has more cells than the parser allows"
                                raise SpreadsheetRefused(msg, kind="too_many_cells")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, struct.error, NotImplementedError) as e:
        msg = f"not a readable xlsx archive: {e}"
        raise SpreadsheetRefused(msg, kind="corrupt") from e
    except RuntimeError as e:
        kind = "encrypted" if "encrypt" in str(e).lower() or "password" in str(e).lower() else "corrupt"
        msg = f"not a readable xlsx archive: {e}"
        raise SpreadsheetRefused(msg, kind=kind) from e


def _xlsx_sheets(path: str, limits: ParseLimits, budget: _CellBudget):
    import openpyxl
    from openpyxl.chartsheet import Chartsheet

    _check_zip(path, limits)
    try:
        # A file handle, not the path: openpyxl refuses by extension, and a sniffed xlsx may be named .xls.
        with Path(path).open("rb") as handle:
            workbook = openpyxl.load_workbook(handle, data_only=True)
    except Exception as e:
        msg = f"openpyxl could not open the workbook: {type(e).__name__}: {e}"
        raise SpreadsheetRefused(msg, kind="corrupt") from e
    try:
        if len(workbook.sheetnames) > limits.max_sheets:
            msg = f"{len(workbook.sheetnames)} sheets, over the {limits.max_sheets}-sheet limit"
            raise SpreadsheetRefused(msg, kind="too_many_sheets")
        for name in workbook.sheetnames:
            sheet = workbook[name]
            if isinstance(sheet, Chartsheet) or not hasattr(sheet, "iter_rows"):
                yield name, None, 0, "chart_sheet"
                continue
            grid = trim_grid(sheet.iter_rows(values_only=True), budget)
            merged_ranges = getattr(getattr(sheet, "merged_cells", None), "ranges", ())
            ranges = [
                (r.min_row - 1, r.min_col - 1, r.max_row - 1, r.max_col - 1)
                for r in merged_ranges
                if None not in (r.min_row, r.min_col, r.max_row, r.max_col)
            ]
            fill_ranges(grid, ranges)
            yield name, grid, len(ranges), None
    finally:
        workbook.close()


def _xls_value(cell: Any, datemode: int) -> Any:
    import xlrd

    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate.xldate_as_datetime(cell.value, datemode)
        except (ValueError, OverflowError, xlrd.xldate.XLDateError):
            return cell.value
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype == xlrd.XL_CELL_NUMBER and float(cell.value).is_integer():
        return int(cell.value)
    return cell.value


def _is_encrypted_ooxml(path: str) -> bool:
    """Password-protected .xlsx files use an OLE2 wrapper holding EncryptionInfo + EncryptedPackage."""
    import mmap

    from xlrd.compdoc import CompDoc

    try:
        with Path(path).open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mem:
            doc = CompDoc(mem, logfile=io.StringIO())
            return (
                doc.locate_named_stream("EncryptionInfo")[0] is not None
                and doc.locate_named_stream("EncryptedPackage")[0] is not None
            )
    except Exception:  # noqa: BLE001 - treat unparseable OLE2 as corrupt
        return False


def _xls_sheets(path: str, limits: ParseLimits, budget: _CellBudget):
    import xlrd

    try:
        # Send xlrd diagnostics to stderr so stdout stays strictly binary pickle data.
        book = xlrd.open_workbook(path, logfile=sys.stderr, formatting_info=True, on_demand=True)
    except xlrd.XLRDError as e:
        lower = str(e).lower()
        encrypted = "encrypt" in lower or ("can't find workbook" in lower and _is_encrypted_ooxml(path))
        kind = "encrypted" if encrypted else "corrupt"
        msg = f"xlrd could not open the workbook: {e}"
        raise SpreadsheetRefused(msg, kind=kind) from e
    except Exception as e:
        msg = f"xlrd could not open the workbook: {type(e).__name__}: {e}"
        raise SpreadsheetRefused(msg, kind="corrupt") from e
    try:
        if book.nsheets > limits.max_sheets:
            msg = f"{book.nsheets} sheets, over the {limits.max_sheets}-sheet limit"
            raise SpreadsheetRefused(msg, kind="too_many_sheets")
        for index in range(book.nsheets):
            sheet = book.sheet_by_index(index)
            if sheet.nrows * sheet.ncols > budget.remaining:
                yield sheet.name, None, 0, "too_many_cells"
                book.unload_sheet(index)
                continue
            rows = ([_xls_value(cell, book.datemode) for cell in sheet.row(r)] for r in range(sheet.nrows))
            grid = trim_grid(rows, budget)
            ranges = [(rlo, clo, rhi - 1, chi - 1) for rlo, rhi, clo, chi in sheet.merged_cells]
            fill_ranges(grid, ranges)
            yield sheet.name, grid, len(ranges), None
            book.unload_sheet(index)
    finally:
        book.release_resources()


def _decode_text(raw: bytes) -> str:
    for encoding in CSV_ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin1", errors="replace")


def _detect_delimiter(lines: list[str]) -> str:
    best, best_score = ",", (0, 0)
    for delimiter in CSV_DELIMITERS:
        widths = [len(row) for row in csv.reader(lines, delimiter=delimiter) if len(row) > 1]
        if not widths:
            continue
        width, count = Counter(widths).most_common(1)[0]
        if (count, width) > best_score:
            best, best_score = delimiter, (count, width)
    return best


def _csv_sheets(path: str, name: str, budget: _CellBudget):
    text = _decode_text(Path(path).read_bytes())
    delimiter = _detect_delimiter(text.splitlines()[:CSV_SNIFF_LINES])
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    yield Path(name).stem, trim_grid(([cell.strip() or None for cell in row] for row in rows), budget), 0, None


def parse_file(path: str, name: str, limits: ParseLimits) -> ParsedFile:
    """One file's tables, skipped sheets and, when it cannot be read at all, why."""
    result = ParsedFile(name=name, path=path, format="unknown")
    budget = _CellBudget(limits.max_cells)
    try:
        fmt = sniff_format(path)
        result.format = fmt
        if fmt == "xlsx":
            sheets = _xlsx_sheets(path, limits, budget)
        elif fmt == "xls":
            sheets = _xls_sheets(path, limits, budget)
        elif fmt == "csv":
            sheets = _csv_sheets(path, name, budget)
        elif fmt == "markup":
            msg = "an HTML/XML export saved with a spreadsheet extension; save it as .xlsx and upload again"
            raise SpreadsheetRefused(msg, kind="markup")
        else:
            msg = "neither an xlsx, an xls nor a csv file"
            raise SpreadsheetRefused(msg, kind="unknown_format")
        for sheet, grid, merged, skip_reason in sheets:
            if skip_reason:
                result.skipped.append(SkippedSheet(sheet, skip_reason))
                continue
            outcome = grid_to_table(sheet, grid, merged, limits)
            if isinstance(outcome, SkippedSheet):
                result.skipped.append(outcome)
            else:
                result.tables.append(outcome)
    except SpreadsheetRefused as e:
        result.error, result.error_kind = str(e), e.kind
    except OSError as e:
        result.error, result.error_kind = f"{type(e).__name__}: {e}", "unreadable"
    except MemoryError:
        result.error, result.error_kind = "ran out of memory while parsing", "memory"
    except Exception as e:  # noqa: BLE001 - one unreadable file must not lose the others
        result.error, result.error_kind = type(e).__name__, "error"
    return result


def _cap_memory(memory_mb: int) -> None:
    if memory_mb <= 0:
        return
    try:
        import resource

        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ImportError, ValueError, OSError):
        pass


def main() -> None:
    # Run as ``-m`` this file is ``__main__``; the results must pickle under the importable module
    # name, or the parent could not load them. Keep stdout strictly for the binary pickle payload.
    stdout = sys.stdout.buffer
    sys.stdout = sys.stderr
    from lfx.base.tars import excel_parse  # noqa: PLW0406 - the importable twin of __main__

    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    limits = excel_parse.ParseLimits(**request.get("limits", {}))
    _cap_memory(limits.memory_mb)
    results = [excel_parse.parse_file(item["path"], item["name"], limits) for item in request.get("files", [])]
    stdout.write(pickle.dumps(results, protocol=pickle.HIGHEST_PROTOCOL))
    stdout.flush()


if __name__ == "__main__":
    main()
