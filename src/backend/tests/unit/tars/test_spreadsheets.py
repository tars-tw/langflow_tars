# ruff: noqa: RUF001 - fixtures carry Traditional Chinese text with full-width punctuation
"""Excel 資料分析: parsing, the locked DuckDB workspace, the tools and the Agent switch."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest
from langflow.utils.schemas import ChatOutputResponse as BackendChatOutputResponse
from lfx.base.tars import spreadsheets
from lfx.base.tars.context import LibreChatCall, librechat_call
from lfx.base.tars.excel_parse import ParseLimits, parse_file, sniff_format
from lfx.base.tars.spreadsheets import (
    LIST_TOOL_NAME,
    QUERY_TOOL_NAME,
    ExcelLimits,
    ExcelWorkspace,
    build_excel_tools,
    check_read_only_sql,
    display_name,
    equip_agent_excel_tools,
    history_spreadsheet_paths,
)
from lfx.components.files_ingestion import ExcelAnalysisComponent, excel_analysis
from lfx.schema.message import Message
from lfx.utils.file_path_security import file_access_scope
from lfx.utils.schemas import ChatOutputResponse

FIXTURES = Path(__file__).parent / "fixtures"
PRIVATE_CELL = "機密客戶甲"


class Recorder:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _record(self, level: str):
        def record(message: str, *_args, **_kwargs) -> None:
            self.lines.append((level, message))

        return record

    def __getattr__(self, level: str):
        return self._record(level)

    def text(self) -> str:
        return "\n".join(message for _, message in self.lines)


@pytest.fixture(autouse=True)
def logs(monkeypatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(spreadsheets, "logger", recorder)
    spreadsheets._parse_cache.clear()
    return recorder


@pytest.fixture
def call():
    token = librechat_call.set(LibreChatCall(call="call_excel_1", file_ids={"業績.xlsx": "book-1"}))
    yield
    librechat_call.reset(token)


@pytest.fixture
def workbook(tmp_path) -> Path:
    """A sales workbook with a title row, a merged header and a second sheet."""
    book = openpyxl.Workbook()
    sales = book.active
    sales.title = "銷售"
    sales.append(["2026 年度業績"])
    sales.append(["地區", "業務", "金額"])
    sales.append(["北區", PRIVATE_CELL, 1200])
    sales.append(["北區", "王小明", 800])
    sales.append(["南區", "李小華", 500])
    sales.merge_cells("A1:C1")
    targets = book.create_sheet("目標")
    targets.append(["地區", "目標"])
    targets.append(["北區", 1500])
    targets.append(["南區", 1000])
    path = tmp_path / "業績.xlsx"
    book.save(path)
    return path


def workspace(*paths: Path, **limits) -> ExcelWorkspace:
    return ExcelWorkspace([str(p) for p in paths], origin="test", limits=ExcelLimits(**{**_defaults(), **limits}))


def _defaults() -> dict:
    return {f: getattr(ExcelLimits.from_env(), f) for f in ExcelLimits.__dataclass_fields__}


# ─────────────── format sniffing and parsing ───────────────


def test_the_format_comes_from_the_bytes_not_the_extension(tmp_path, workbook):
    disguised = tmp_path / "報表.xls"
    shutil.copy(workbook, disguised)
    html = tmp_path / "匯出.xls"
    html.write_text("<html><body><table><tr><td>1</td></tr></table></body></html>", encoding="utf-8")
    old = tmp_path / "舊.xlsx"
    shutil.copy(FIXTURES / "sample.xls", old)

    assert sniff_format(str(disguised)) == "xlsx"
    assert sniff_format(str(old)) == "xls"
    assert sniff_format(str(html)) == "markup"
    assert parse_file(str(disguised), Path(disguised).name, ParseLimits()).tables
    assert parse_file(str(html), Path(html).name, ParseLimits()).error_kind == "markup"


def test_an_xls_workbook_is_read():
    parsed = parse_file(str(FIXTURES / "sample.xls"), Path(FIXTURES / "sample.xls").name, ParseLimits())

    assert parsed.format == "xls"
    assert parsed.error is None
    assert [s.sheet for s in parsed.skipped] == ["Sheet One"]


def test_a_left_out_sheet_is_explained_in_chinese():
    ws = workspace(FIXTURES / "sample.xls")
    try:
        listing = ws.describe()
    finally:
        ws.close()

    assert "「sample.xls」的工作表「Sheet One」未載入：找不到標題列。" in listing


def test_an_html_export_gets_the_save_as_hint(tmp_path):
    html = tmp_path / "匯出.xls"
    html.write_text("<html><body><table><tr><td>1</td></tr></table></body></html>", encoding="utf-8")
    ws = workspace(html)
    try:
        listing = ws.describe()
    finally:
        ws.close()

    assert "「匯出.xls」：這個檔案其實是網頁或 XML 格式，請用 Excel 開啟後「另存新檔」為 .xlsx 再上傳。" in listing


def test_a_title_row_above_a_merged_header_is_skipped(workbook):
    parsed = parse_file(str(workbook), Path(workbook).name, ParseLimits())
    sales = next(t for t in parsed.tables if t.sheet == "銷售")

    assert list(sales.frame.columns) == ["地區", "業務", "金額"]
    assert len(sales.frame) == 3


def test_repeated_headers_stay_distinct_past_an_existing_suffix_and_case(tmp_path):
    exported = tmp_path / "重複.csv"
    exported.write_text("金額_2,金額,金額,Name,name,\n1,2,3,4,5,6\n", encoding="utf-8")
    ws = workspace(exported)
    try:
        listing = ws.describe()
        result = ws.query('SELECT "金額_3" + "name_2" + "column_6" AS total FROM "重複"')
    finally:
        ws.close()

    (table,) = parse_file(str(exported), exported.name, ParseLimits()).tables
    assert list(table.frame.columns) == ["金額_2", "金額", "金額_3", "Name", "name_2", "column_6"]
    assert "Not loaded" not in listing
    assert "| 14 |" in result


def test_a_workbook_over_the_cell_budget_is_refused(workbook):
    parsed = parse_file(str(workbook), Path(workbook).name, ParseLimits(max_cells=4))

    assert parsed.error_kind == "too_many_cells"


def test_a_corrupt_file_is_reported_not_raised(tmp_path):
    broken = tmp_path / "壞掉.xlsx"
    broken.write_bytes(b"PK\x03\x04not really a zip")

    assert parse_file(str(broken), Path(broken).name, ParseLimits()).error_kind == "corrupt"


def test_a_workbook_past_the_sheet_or_size_ceiling_is_refused(workbook):
    assert parse_file(str(workbook), workbook.name, ParseLimits(max_sheets=1)).error_kind == "too_many_sheets"
    assert parse_file(str(workbook), workbook.name, ParseLimits(max_uncompressed_bytes=1024)).error_kind == "too_large"


def test_a_big5_csv_with_semicolons_and_thousands_separators_is_read(tmp_path):
    exported = tmp_path / "業績.csv"
    exported.write_bytes("地區;金額\n北區;1,200\n南區;500\n".encode("cp950"))

    parsed = parse_file(str(exported), exported.name, ParseLimits())

    (table,) = parsed.tables
    assert parsed.format == "csv"
    assert list(table.frame.columns) == ["地區", "金額"]
    assert table.frame["金額"].tolist() == [1200, 500]


@pytest.mark.parametrize(
    ("outcome", "kind", "hint"),
    [
        (subprocess.TimeoutExpired("excel_parse", 1), "timeout", "讀取這個檔案的時間過長"),
        (subprocess.CompletedProcess([], -9, b"", b""), "memory", "讀取這個檔案時記憶體不足"),
        (subprocess.CompletedProcess([], 1, b"", b"Traceback\nRuntimeError: boom"), "crashed", "這個檔案無法讀取。"),
    ],
)
def test_a_parser_that_dies_is_explained_and_only_a_crash_is_retried(workbook, monkeypatch, logs, outcome, kind, hint):
    def run(*_args, **_kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(spreadsheets, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    ws = workspace(workbook)
    try:
        listing = ws.describe()
    finally:
        ws.close()

    assert f"「業績.xlsx」：{hint}" in listing
    assert f"not loaded ({kind})" in logs.text()
    assert len(spreadsheets._parse_cache) == (1 if kind == "memory" else 0), "a timeout or crash is retried next run"


def test_multi_file_oom_kill_does_not_poison_healthy_sibling_in_cache(tmp_path, workbook, monkeypatch):
    (sibling,) = _copies(tmp_path, workbook, "大表.xlsx")
    real_subprocess = spreadsheets.subprocess
    monkeypatch.setattr(
        spreadsheets,
        "subprocess",
        SimpleNamespace(
            run=lambda *_a, **_kw: subprocess.CompletedProcess([], -9, b"", b""),
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )

    batch = spreadsheets.parse_spreadsheets([str(workbook), str(sibling)], ExcelLimits(), LibreChatCall(call="-"))
    assert [item.error_kind for item in batch] == ["memory", "memory"]
    assert not spreadsheets._parse_cache

    monkeypatch.setattr(spreadsheets, "subprocess", real_subprocess)
    (retried,) = spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(), LibreChatCall(call="-"))
    assert retried.error is None
    assert retried.tables


def test_xls_out_of_range_date_falls_back_to_raw_value():
    import xlrd
    from lfx.base.tars.excel_parse import _xls_value

    raw = 1e10
    assert _xls_value(SimpleNamespace(ctype=xlrd.XL_CELL_DATE, value=raw), 0) == raw


def test_unexpected_parse_error_is_not_cached(workbook, monkeypatch):
    from lfx.base.tars.excel_parse import ParsedFile

    monkeypatch.setattr(
        spreadsheets,
        "_run_parser",
        lambda items, _limits: [
            ParsedFile(
                name=items[0]["name"], path=items[0]["path"], format="xlsx", error="RuntimeError", error_kind="error"
            )
        ],
    )
    (failed,) = spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(), LibreChatCall(call="-"))
    assert failed.error_kind == "error"
    assert not spreadsheets._parse_cache


def test_a_parsed_workbook_is_reused_under_its_new_path(tmp_path, workbook, monkeypatch, logs):
    run_parser = spreadsheets._run_parser
    runs: list[list[str]] = []

    def counting(items, limits):
        runs.append([item["path"] for item in items])
        return run_parser(items, limits)

    monkeypatch.setattr(spreadsheets, "_run_parser", counting)
    restaged = tmp_path / "restaged"
    restaged.mkdir()
    again = restaged / workbook.name
    shutil.copy(workbook, again)

    (first,) = spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(), LibreChatCall(call="-"))
    (second,) = spreadsheets.parse_spreadsheets([str(again)], ExcelLimits(), LibreChatCall(call="-"))

    assert runs == [[str(workbook)]]
    assert second.path == str(again)
    assert second.tables is first.tables
    assert "reused the parsed tables" in logs.text()


def test_expired_parses_are_dropped_on_any_access(tmp_path, workbook, monkeypatch):
    (other,) = _copies(tmp_path, workbook, "另一份.xlsx")
    spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(), LibreChatCall(call="-"))
    monkeypatch.setattr(spreadsheets, "PARSE_CACHE_TTL_SECONDS", -1)

    spreadsheets.parse_spreadsheets([str(other)], ExcelLimits(), LibreChatCall(call="-"))

    assert [name for _, name, _ in spreadsheets._parse_cache] == ["另一份.xlsx"]


def test_parse_cache_separates_entries_by_parse_limits(workbook, monkeypatch):
    run_parser = spreadsheets._run_parser
    runs: list[int] = []

    def counting(items, limits):
        runs.append(limits.max_rows)
        return run_parser(items, limits)

    monkeypatch.setattr(spreadsheets, "_run_parser", counting)
    (short,) = spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(max_rows=1), LibreChatCall(call="-"))
    (full,) = spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(max_rows=100), LibreChatCall(call="-"))

    assert runs == [1, 100]
    assert len(short.tables[0].frame) == 1
    assert len(full.tables[0].frame) == 3


def test_trim_grid_charges_the_padded_rectangle_and_ignores_trailing_blanks():
    from lfx.base.tars.excel_parse import SpreadsheetRefused, _CellBudget, trim_grid

    # One value in column 200 across 20 sparse rows pads to 4000 cells, exceeding max_cells=1000.
    wide_row = [None] * 199 + ["x"]
    sparse_rows = [wide_row, *(["a"] for _ in range(19))]
    with pytest.raises(SpreadsheetRefused) as exc_info:
        trim_grid(sparse_rows, _CellBudget(1000))
    assert exc_info.value.kind == "too_many_cells"

    # Trailing empty rows consume neither grid rows nor cell budget.
    budget = _CellBudget(10)
    grid = trim_grid([["a", "b"], [1, 2], *([None, None] for _ in range(1000))], budget)
    assert grid == [["a", "b"], [1, 2]]
    assert budget.remaining == 6


def test_a_spoofed_zip_header_over_the_uncompressed_limit_is_refused(tmp_path, monkeypatch):
    import io
    import zipfile

    from lfx.base.tars.excel_parse import SpreadsheetRefused, _check_zip

    # Real archive with under-reported central-directory size is rejected (either as too_large or Bad CRC-32).
    path = tmp_path / "spoofed.xlsx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sheet1.xml", b"a" * 4096)
    data = bytearray(path.read_bytes())
    data[22:26] = (1).to_bytes(4, "little")
    cd_offset = data.rindex(b"PK\x01\x02")
    data[cd_offset + 24 : cd_offset + 28] = (1).to_bytes(4, "little")
    path.write_bytes(data)

    with pytest.raises(SpreadsheetRefused) as real_exc:
        _check_zip(str(path), ParseLimits(max_uncompressed_bytes=1024))
    assert real_exc.value.kind in {"too_large", "corrupt"}

    # Even if a ZipFile implementation streams past declared file_size (e.g. older Python / data descriptors),
    # the byte counter refuses the archive as too_large.
    class FakeZip:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def infolist(self):
            return [SimpleNamespace(file_size=1)]

        def open(self, _info):
            return io.BytesIO(b"a" * 4096)

    monkeypatch.setattr(zipfile, "ZipFile", lambda _p: FakeZip())
    with pytest.raises(SpreadsheetRefused) as stream_exc:
        _check_zip(str(path), ParseLimits(max_uncompressed_bytes=1024))
    assert stream_exc.value.kind == "too_large"


def _values_workbook(path: Path, rows: int) -> Path:
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["區域", "金額"])
    for i in range(rows):
        sheet.append([f"區{i}", i])
    book.save(path)
    return path


def test_an_xlsx_over_the_cell_budget_is_refused_before_openpyxl_loads_it(tmp_path, monkeypatch):
    path = _values_workbook(tmp_path / "大量.xlsx", rows=10)
    monkeypatch.setattr(
        openpyxl,
        "load_workbook",
        lambda *_a, **_kw: pytest.fail("openpyxl must not load a workbook already over the cell budget"),
    )

    parsed = parse_file(str(path), path.name, ParseLimits(max_cells=5))

    assert parsed.error_kind == "too_many_cells"


def test_an_xlsx_whose_stored_values_meet_the_cell_budget_still_parses(tmp_path):
    path = _values_workbook(tmp_path / "剛好.xlsx", rows=2)

    parsed = parse_file(str(path), path.name, ParseLimits(max_cells=6))

    assert parsed.error is None
    (table,) = parsed.tables
    assert table.frame["金額"].tolist() == [0, 1]


def test_cell_values_split_across_reads_are_counted_once(tmp_path, monkeypatch):
    import zipfile

    from lfx.base.tars.excel_parse import SpreadsheetRefused, _check_zip

    sheet = b"<sheetData><row><c><v>1</v></c><c><v>2</v></c><c><v>3</v></c></row></sheetData>"

    class TwoByteReader:
        def __init__(self, data: bytes) -> None:
            self.data = data

        def read(self, _size: int) -> bytes:
            chunk, self.data = self.data[:2], self.data[2:]
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class FakeZip:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def infolist(self):
            # The chart part repeats the markup; only worksheet parts count toward the budget.
            return [
                SimpleNamespace(filename="xl/worksheets/sheet1.xml", file_size=len(sheet)),
                SimpleNamespace(filename="xl/charts/chart1.xml", file_size=len(sheet)),
            ]

        def open(self, _info):
            return TwoByteReader(sheet)

    monkeypatch.setattr(zipfile, "ZipFile", lambda _p: FakeZip())
    _check_zip(str(tmp_path / "x.xlsx"), ParseLimits(max_cells=3))
    with pytest.raises(SpreadsheetRefused) as exc:
        _check_zip(str(tmp_path / "x.xlsx"), ParseLimits(max_cells=2))
    assert exc.value.kind == "too_many_cells"


def test_inline_strings_trigger_zip_cell_precheck_and_fail_fast(tmp_path, monkeypatch):
    import zipfile

    from lfx.base.tars.excel_parse import SpreadsheetRefused, _check_zip

    sheet = (
        b"<sheetData><row>"
        b'<c t="inlineStr"><is><t>a</t></is></c>'
        b'<c t="inlineStr"><is><t>b</t></is></c>'
        b"<c><v>1</v></c></row></sheetData>"
    )
    opened: list[str] = []

    class TwoByteReader:
        def __init__(self, data: bytes) -> None:
            self.data = data

        def read(self, _size: int) -> bytes:
            chunk, self.data = self.data[:2], self.data[2:]
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class FakeZip:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def infolist(self):
            return [
                SimpleNamespace(filename="XL/worksheets/Sheet1.XML", file_size=len(sheet)),
                SimpleNamespace(filename="xl/worksheets/sheet2.xml", file_size=len(sheet)),
            ]

        def open(self, info):
            opened.append(info.filename)
            return TwoByteReader(sheet)

    monkeypatch.setattr(zipfile, "ZipFile", lambda _p: FakeZip())
    _check_zip(str(tmp_path / "inline.xlsx"), ParseLimits(max_cells=6))
    opened.clear()
    with pytest.raises(SpreadsheetRefused) as exc:
        _check_zip(str(tmp_path / "inline.xlsx"), ParseLimits(max_cells=2))
    assert exc.value.kind == "too_many_cells"
    assert opened == ["XL/worksheets/Sheet1.XML"]


def test_an_encrypted_ooxml_workbook_reports_encrypted(tmp_path, monkeypatch):
    import xlrd
    from lfx.base.tars import excel_parse

    fake = tmp_path / "secret.xlsx"
    fake.write_bytes(excel_parse.XLS_MAGIC + b"\x00" * 64)
    monkeypatch.setattr(
        xlrd,
        "open_workbook",
        lambda *_a, **_kw: (_ for _ in ()).throw(xlrd.XLRDError("Can't find workbook in OLE2 compound document")),
    )
    monkeypatch.setattr(excel_parse, "_is_encrypted_ooxml", lambda _path: True)

    parsed = parse_file(str(fake), fake.name, ParseLimits())
    assert parsed.error_kind == "encrypted"


def test_parse_file_handles_missing_file_without_raising(tmp_path):
    missing = tmp_path / "missing.xlsx"
    parsed = parse_file(str(missing), missing.name, ParseLimits())

    assert parsed.error_kind == "unreadable"


def test_corrupt_parser_stdout_and_short_response_are_reported_as_crashed(tmp_path, workbook, monkeypatch):
    (second,) = _copies(tmp_path, workbook, "第二份.xlsx")

    monkeypatch.setattr(
        spreadsheets,
        "subprocess",
        SimpleNamespace(
            run=lambda *_a, **_kw: subprocess.CompletedProcess([], 0, b"not-a-pickle", b""),
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    (bad,) = spreadsheets.parse_spreadsheets([str(workbook)], ExcelLimits(), LibreChatCall(call="-"))
    assert bad.error_kind == "crashed"
    assert not spreadsheets._parse_cache

    monkeypatch.setattr(spreadsheets, "_run_parser", lambda _items, _limits: [])
    results = spreadsheets.parse_spreadsheets([str(workbook), str(second)], ExcelLimits(), LibreChatCall(call="-"))
    assert [r.error_kind for r in results] == ["crashed", "crashed"]


def test_duplicate_paths_are_parsed_once(workbook, monkeypatch):
    run_parser = spreadsheets._run_parser
    calls: list[list[str]] = []

    def counting(items, limits):
        calls.append([item["path"] for item in items])
        return run_parser(items, limits)

    monkeypatch.setattr(spreadsheets, "_run_parser", counting)
    results = spreadsheets.parse_spreadsheets([str(workbook), str(workbook)], ExcelLimits(), LibreChatCall(call="-"))

    assert len(results) == 1
    assert calls == [[str(workbook)]]


@pytest.mark.parametrize("schema", [ChatOutputResponse, BackendChatOutputResponse])
@pytest.mark.parametrize("name", ["業績.xlsx", "舊報表.XLS", "2026_results.xlsx"])
def test_a_message_carrying_a_workbook_still_validates(name, schema):
    """Chat Input passes its files on; an unrecognized type used to fail the whole flow run.

    Both copies of the schema (lfx and langflow) carry the patch; a rebase that drops either fails here.
    """
    response = schema(message="各區業績？", type="text", files=[{"path": f"/data/flow-1/{name}"}])

    assert response.files[0]["type"] == name.rsplit(".", 1)[-1].lower()


# ─────────────── queries ───────────────


def test_tables_are_listed_and_queried(workbook, call):  # noqa: ARG001
    ws = workspace(workbook)
    try:
        listing = ws.describe()
        result = ws.query(
            'SELECT s."地區", SUM(s."金額") AS total, t."目標" FROM "業績__銷售" s '
            'JOIN "業績__目標" t USING ("地區") GROUP BY ALL ORDER BY 1'
        )
    finally:
        ws.close()

    assert "### 業績__銷售\nsource: 「業績.xlsx」 → sheet「銷售」" in listing
    assert "### 業績__目標" in listing
    assert "| 北區 | 2000 | 1500 |" in result
    assert "| 南區 | 500 | 1000 |" in result


@pytest.mark.parametrize(
    "sql",
    [
        "COPY (SELECT 1) TO '/tmp/out.csv'",
        "ATTACH '/tmp/x.db'",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access = true",
        "CREATE TABLE x AS SELECT 1",
        "SELECT 1; SELECT 2",
        "SELECT 1; PIVOT t ON a USING count(*)",
        "DROP TABLE x",
        "-- only a comment",
        "",
    ],
)
def test_anything_but_one_select_is_refused(sql):
    assert check_read_only_sql(sql) is not None


def test_a_dynamic_pivot_runs(workbook):
    """DuckDB expands a PIVOT without an IN list into statements that carry no query text of their own."""
    sql = 'PIVOT (SELECT "地區", "金額" FROM "業績__銷售") ON "地區" USING SUM("金額")'
    ws = workspace(workbook)
    try:
        result = ws.query(sql)
    finally:
        ws.close()

    assert check_read_only_sql(sql) is None
    assert "| 北區 | 南區 |" in result
    assert "| 2000 | 500 |" in result


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_text('/etc/hosts')",
        "SELECT getenv('HOME')",
        "SELECT * FROM 'https://example.com/a.csv'",
        "SELECT current_setting('lock_configuration')",
    ],
)
def test_a_select_cannot_reach_outside_the_workbook(workbook, sql):
    ws = workspace(workbook)
    try:
        result = ws.query(sql)
    finally:
        ws.close()

    assert "root:" not in result
    assert "localhost" not in result
    if "current_setting" in sql:
        assert "true" in result.lower()
    else:
        assert "error" in result.lower()


def test_a_select_cannot_read_python_objects_in_scope(workbook, monkeypatch):
    """DuckDB's replacement scans read a DataFrame named in SQL from the executing frame's globals.

    ``enable_external_access = false`` is what turns them off; without it this query returns the cell.
    """
    import pandas as pd

    monkeypatch.setattr(spreadsheets, "leaked", pd.DataFrame({"secret": [PRIVATE_CELL]}), raising=False)
    ws = workspace(workbook)
    try:
        result = ws.query("SELECT * FROM leaked")
    finally:
        ws.close()

    assert PRIVATE_CELL not in result
    assert "does not exist" in result


def test_a_slow_query_is_stopped(workbook):
    ws = workspace(workbook, query_timeout_seconds=1)
    try:
        result = ws.query("SELECT SUM(a.range * b.range) FROM range(1000000) a, range(1000000) b")
    finally:
        ws.close()

    assert "stopped after 1 seconds" in result


def test_a_workspace_runs_on_one_thread_by_default(workbook):
    """Nothing closes a run's workspace before garbage collection; one thread starts no DuckDB worker."""
    ws = workspace(workbook, query_threads=ExcelLimits().query_threads)
    try:
        result = ws.query("SELECT current_setting('threads') AS threads")
    finally:
        ws.close()

    assert ExcelLimits().query_threads == 1
    assert "| 1 |" in result


def test_a_result_over_the_fetch_cap_is_refused(workbook):
    ws = workspace(workbook, max_fetch_rows=1000)
    try:
        result = ws.query("SELECT * FROM range(5000)")
    finally:
        ws.close()

    assert "more than 1,000 rows" in result


def test_a_long_result_is_trimmed_to_head_and_tail(workbook):
    ws = workspace(workbook, max_result_rows=10)
    try:
        result = ws.query("SELECT range AS n FROM range(50)")
    finally:
        ws.close()

    assert "| 0 |" in result
    assert "| 49 |" in result
    assert "| 25 |" not in result
    assert "50 rows in total" in result


def test_max_result_rows_one_and_odd_still_show_rows(workbook):
    ws_one = workspace(workbook, max_result_rows=1)
    ws_three = workspace(workbook, max_result_rows=3)
    try:
        one = ws_one.query("SELECT range AS n FROM range(5)")
        three = ws_three.query("SELECT range AS n FROM range(5)")
    finally:
        ws_one.close()
        ws_three.close()

    assert "| 0 |" in one
    assert "the first 1 is shown" in one
    assert "| 0 |" in three
    assert "| 1 |" in three
    assert "| 4 |" in three
    assert "the first 2 and last 1 are shown" in three


def test_case_colliding_table_names_stay_distinct_in_duckdb(tmp_path):
    upper_dir = tmp_path / "u"
    lower_dir = tmp_path / "l"
    upper_dir.mkdir()
    lower_dir.mkdir()
    upper = upper_dir / "Sales.csv"
    lower = lower_dir / "sales.csv"
    upper.write_text("v\n10\n", encoding="utf-8")
    lower.write_text("v\n20\n", encoding="utf-8")

    ws = workspace(upper, lower)
    try:
        listing = ws.describe()
        result = ws.query('SELECT (SELECT v FROM "Sales") + (SELECT v FROM "sales_2") AS total')
    finally:
        ws.close()

    assert "### Sales" in listing
    assert "### sales_2" in listing
    assert "Not loaded" not in listing
    assert "| 30 |" in result


def test_one_unregistrable_sheet_does_not_drop_other_tables(tmp_path, monkeypatch):
    good = tmp_path / "good.csv"
    good.write_text("a\n1\n", encoding="utf-8")
    bad = tmp_path / "bad.csv"
    bad.write_text("a\n2\n", encoding="utf-8")
    real_register = ExcelWorkspace._register

    class FakeFrame:
        pass

    orig_parse = spreadsheets.parse_spreadsheets

    def inject_bad(paths, limits, call):
        parsed = orig_parse(paths, limits, call)
        for item in parsed:
            if item.name == "bad.csv":
                item.tables[0].frame = FakeFrame()
        return parsed

    monkeypatch.setattr(spreadsheets, "parse_spreadsheets", inject_bad)
    monkeypatch.setattr(ExcelWorkspace, "_register", real_register)
    ws = workspace(good, bad)
    try:
        listing = ws.describe()
        result = ws.query('SELECT a FROM "good"')
    finally:
        ws.close()

    assert "### good" in listing
    assert "「bad.csv」無法載入查詢。" in listing
    assert "| 1 |" in result


def test_empty_csv_skip_message_omits_sheet_label(tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")

    ws = workspace(empty)
    try:
        listing = ws.describe()
    finally:
        ws.close()

    assert "「empty.csv」未載入：檔案是空白的。" in listing
    assert "工作表" not in listing


def test_query_and_sample_truncate_oversized_character_output(tmp_path, monkeypatch, logs):
    monkeypatch.setenv("TARS_SPREADSHEET_MAX_RESULT_CHARS", "1234")
    assert ExcelLimits.from_env().max_result_chars == 1234

    wide = tmp_path / "wide.csv"
    wide.write_text("col\n" + "a" * 300 + "\n", encoding="utf-8")
    ws = workspace(wide, max_result_chars=60)
    try:
        listing = ws.describe()
        result = ws.query("SELECT repeat('x', 1000000) AS huge")
    finally:
        ws.close()

    assert "(sample truncated at 60 characters)" in listing
    assert "…\n\n(output truncated at 60 characters; select fewer columns or add a LIMIT)" in result
    assert len(result) < 200
    assert "truncated=True" in logs.text()


def test_unsupported_or_truncated_zip_reports_corrupt(tmp_path, monkeypatch):
    import struct
    import zipfile

    from lfx.base.tars.excel_parse import SpreadsheetRefused, _check_zip

    for err in (NotImplementedError("compression method 9"), struct.error("unpack"), EOFError("eof")):

        class FailingZip:
            def __init__(self, exc=err) -> None:
                self._exc = exc

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def infolist(self):
                return [SimpleNamespace(filename="xl/worksheets/sheet1.xml", file_size=10)]

            def open(self, _info):
                raise self._exc

        monkeypatch.setattr(zipfile, "ZipFile", lambda _p, cls=FailingZip: cls())
        with pytest.raises(SpreadsheetRefused) as exc_info:
            _check_zip(str(tmp_path / "bad.xlsx"), ParseLimits())
        assert exc_info.value.kind == "corrupt"


def test_malformed_merged_cell_range_with_none_bounds_is_skipped(workbook, monkeypatch):
    import openpyxl as real_openpyxl

    orig_load = real_openpyxl.load_workbook

    def load_with_bad_range(*args, **kwargs):
        book = orig_load(*args, **kwargs)
        sheet = book["銷售"]
        bad_range = SimpleNamespace(min_row=None, min_col=1, max_row=1, max_col=2)
        orig_ranges = list(sheet.merged_cells.ranges)
        monkeypatch.setattr(sheet, "merged_cells", SimpleNamespace(ranges=[*orig_ranges, bad_range]))
        return book

    monkeypatch.setattr(real_openpyxl, "load_workbook", load_with_bad_range)
    parsed = parse_file(str(workbook), workbook.name, ParseLimits())
    assert parsed.error is None
    assert len(parsed.tables) == 2


def test_max_history_files_env_allows_zero(monkeypatch):
    monkeypatch.setenv("TARS_SPREADSHEET_MAX_HISTORY_FILES", "0")
    assert ExcelLimits.from_env().max_history_files == 0


def test_a_path_outside_the_flow_is_never_opened(tmp_path, logs):
    stray = tmp_path / "外部.csv"
    stray.write_text("a\n1\n", encoding="utf-8")

    with file_access_scope(["flow-1"]):
        paths = spreadsheets.spreadsheet_paths([str(stray), "/etc/passwd"], origin="test")

    assert paths == []
    assert "refused a file outside the flow's storage" in logs.text()


def test_refused_out_of_scope_path_is_flattened_to_one_log_line(tmp_path, logs):
    tricky = tmp_path / "bad\r\nname.csv"

    with file_access_scope(["flow-1"]):
        paths = spreadsheets.spreadsheet_paths([str(tricky)], origin="test")

    assert paths == []
    assert all("\n" not in line and "\r" not in line for _, line in logs.lines)


# ─────────────── logs ───────────────


def test_logs_carry_the_call_and_file_but_never_cell_values(workbook, call, logs):  # noqa: ARG001
    ws = workspace(workbook)
    try:
        ws.describe()
        ws.query('SELECT * FROM "業績__銷售"')
        ws.query('SELECT CAST("業務" AS INT) FROM "業績__銷售"')
        ws.query("COPY (SELECT 1) TO 'x'")
    finally:
        ws.close()

    text = logs.text()
    assert "call=call_excel_1" in text
    assert "book-1" in text
    assert "業績.xlsx" in text
    assert 'sql=SELECT * FROM "業績__銷售"' in text
    assert "ConversionException" in text
    assert PRIVATE_CELL not in text
    assert ("warning", next(m for lvl, m in logs.lines if "refused" in m)) in logs.lines


# ─────────────── the Agent switch ───────────────


def test_the_agent_switch_equips_the_tools_once(workbook, monkeypatch):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", lambda files, origin: [str(workbook)])  # noqa: ARG005
    message = Message(text="各區業績？", files=[str(workbook)])

    equipped = equip_agent_excel_tools(enabled=True, input_value=message, tools=[])
    again = equip_agent_excel_tools(enabled=True, input_value=message, tools=equipped)

    assert [t.name for t in equipped] == [LIST_TOOL_NAME, QUERY_TOOL_NAME]
    assert again == equipped


def test_the_agent_switch_stays_off_when_asked_or_without_a_spreadsheet(workbook, monkeypatch, logs):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", lambda files, origin: [str(workbook)])  # noqa: ARG005
    message = Message(text="各區業績？", files=[str(workbook)])

    assert equip_agent_excel_tools(enabled=False, input_value=message, tools=[]) == []
    assert equip_agent_excel_tools(enabled=True, input_value=Message(text="hi"), tools=[]) == []
    assert "switch is off" in logs.text()


def test_a_playground_upload_keeps_the_name_it_was_attached_under(tmp_path, workbook):
    uploaded = tmp_path / "2026-12-08_10-13-28_預算.xlsx"
    shutil.copy(workbook, uploaded)

    assert display_name(str(uploaded)) == "預算.xlsx"
    assert display_name("/x/2026-12-08_10-13-28_") == "2026-12-08_10-13-28_"
    assert display_name("/x/2026_預算.xlsx") == "2026_預算.xlsx"
    ws = workspace(uploaded)
    try:
        listing = ws.describe()
    finally:
        ws.close()
    assert "### 預算__銷售\nsource: 「預算.xlsx」 → sheet「銷售」" in listing
    assert "2026-12-08_10-13-28" not in listing


def test_the_tools_name_the_attached_files(tmp_path, workbook):
    uploaded = tmp_path / "2026-12-08_10-13-28_預算.xlsx"
    shutil.copy(workbook, uploaded)
    ws = workspace(uploaded, workbook)
    try:
        tools = build_excel_tools(ws)
    finally:
        ws.close()

    for tool in tools:
        assert tool.description.endswith(f"in this conversation, newest first: 「預算.xlsx」、「{workbook.name}」.")


def _as_files(files, origin):  # noqa: ARG001
    return [str(f) for f in files or []]


def _copies(tmp_path: Path, workbook: Path, *names: str) -> list[Path]:
    copies = [tmp_path / name for name in names]
    for copy in copies:
        shutil.copy(workbook, copy)
    return copies


def test_a_follow_up_reads_the_spreadsheets_of_earlier_messages(tmp_path, workbook, monkeypatch, logs):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", _as_files)
    old_budget, sales, new_budget = _copies(
        tmp_path, workbook, "2026-12-08_09-00-00_預算.xlsx", "銷售.xlsx", "2026-12-08_10-00-00_預算.xlsx"
    )
    history = [
        Message(text="先看預算", files=[str(old_budget)]),
        Message(text="好的"),
        Message(text="再看銷售", files=[str(sales)]),
        Message(text="改用新版預算", files=[str(new_budget)]),
    ]

    equipped = equip_agent_excel_tools(enabled=True, input_value=Message(text="那南區呢？"), tools=[], history=history)

    assert [t.name for t in equipped] == [LIST_TOOL_NAME, QUERY_TOOL_NAME]
    assert equipped[0].description.endswith("newest first: 「預算.xlsx」、「銷售.xlsx」.")
    assert "(2 from earlier messages)" in logs.text()


def test_earlier_spreadsheets_respect_the_cap_and_skip_missing_files(tmp_path, workbook, monkeypatch):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", _as_files)
    first, second, third = _copies(tmp_path, workbook, "一.xlsx", "二.xlsx", "三.xlsx")
    gone = tmp_path / "已過期.xlsx"
    history = [Message(text="", files=[str(p)]) for p in (first, second, gone, third)]

    assert history_spreadsheet_paths(history, exclude=[], limit=2) == [str(third), str(second)]
    assert history_spreadsheet_paths(history, exclude=[str(tmp_path / "x" / "三.xlsx")], limit=5) == [
        str(second),
        str(first),
    ]
    assert history_spreadsheet_paths(history, exclude=[], limit=0) == []
    assert history_spreadsheet_paths(None, exclude=[], limit=5) == []


def test_history_spreadsheet_paths_handles_scalar_files_and_oserror(tmp_path, workbook, monkeypatch):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", _as_files)
    good, broken = _copies(tmp_path, workbook, "正常.xlsx", "壞路徑.xlsx")
    real_is_file = Path.is_file

    def guarded_is_file(self: Path) -> bool:
        if self == broken:
            msg = "permission denied"
            raise OSError(msg)
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    history = [SimpleNamespace(files=str(good)), SimpleNamespace(files=str(broken))]

    assert history_spreadsheet_paths(history, exclude=[], limit=5) == [str(good)]


def test_logs_flatten_newline_sheet_names_and_cell_text_escapes_cr(tmp_path, logs):
    import pandas as pd
    from lfx.base.tars.excel_parse import ParsedFile, ParsedTable

    fake_path = str(tmp_path / "bad.xlsx")
    parsed = ParsedFile(
        name="bad\r\nfile.xlsx",
        path=fake_path,
        format="xlsx",
        tables=[
            ParsedTable(
                sheet="line1\r\nline2",
                frame=pd.DataFrame({"a": [1]}),
                header_row=0,
                source_rows=2,
                source_cols=1,
                merged=0,
            )
        ],
    )
    spreadsheets._log_parsed(LibreChatCall(call="c1"), fake_path, parsed, 5)
    assert all("\n" not in line and "\r" not in line for _, line in logs.lines)
    assert spreadsheets._cell_text("a\rb\r\nc\nd") == "a<br>b<br>c<br>d"


def test_a_switched_off_agent_says_why_an_attached_spreadsheet_was_not_read(tmp_path, workbook, monkeypatch):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", _as_files)
    (earlier,) = _copies(tmp_path, workbook, "舊.xlsx")
    notices: list[str] = []
    history = [Message(text="", files=[str(earlier)])]

    equip_agent_excel_tools(
        enabled=False,
        input_value=Message(text="分析", files=[str(workbook)]),
        tools=[],
        history=history,
        notify=notices.append,
    )
    equip_agent_excel_tools(
        enabled=False, input_value=Message(text="那南區呢？"), tools=[], history=history, notify=notices.append
    )

    assert notices == [
        f"這則訊息附有「{workbook.name}」，但 Agent 的「Excel 資料分析」開關未開啟，所以不會讀取這些檔案。"
    ]


# ─────────────── failures never stop the run ───────────────


def test_a_file_gone_before_first_use_is_reported_per_file_without_losing_others(tmp_path, workbook, call, logs):  # noqa: ARG001
    (gone,) = _copies(tmp_path, workbook, "銷售.xlsx")
    ws = workspace(gone)
    gone.unlink()
    try:
        listing = ws.describe()
        result = ws.query("SELECT 1")
    finally:
        ws.close()

    assert "「銷售.xlsx」：這個檔案無法讀取。" in listing
    assert "call=call_excel_1" in listing
    assert result.startswith("No table could be loaded")
    assert "not loaded (unreadable)" in logs.text()
    assert not spreadsheets._parse_cache

    # A valid sibling file still loads even when another file disappeared.
    ws_pair = workspace(workbook, gone)
    try:
        pair_listing = ws_pair.describe()
    finally:
        ws_pair.close()
    assert "### 業績__銷售" in pair_listing
    assert "「銷售.xlsx」：這個檔案無法讀取。" in pair_listing


def test_message_files_and_equip_handle_scalar_inputs():
    from lfx.base.tars.spreadsheets import message_files

    assert message_files(SimpleNamespace(files="flow-1/a.xlsx")) == ["flow-1/a.xlsx"]
    single_tool = object()
    assert equip_agent_excel_tools(enabled=True, input_value=Message(text="hi"), tools=single_tool) == [single_tool]


def test_query_timer_firing_after_close_does_not_raise(workbook, monkeypatch):
    import threading

    captured: list = []
    real_timer = threading.Timer

    class ManualTimer:
        daemon = False

        def __init__(self, _interval, fn):
            captured.append(fn)

        def start(self):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(spreadsheets.threading, "Timer", ManualTimer)
    ws = workspace(workbook)
    try:
        assert "| 1 |" in ws.query("SELECT 1 AS x")
        # Simulate the timer callback executing right after cursor.close().
        captured[0]()
    finally:
        monkeypatch.setattr(spreadsheets.threading, "Timer", real_timer)
        ws.close()


def test_a_failed_build_closes_its_connection_and_is_not_retried(workbook, monkeypatch):
    opened = []
    connect = ExcelWorkspace._connect

    def tracking(self):
        con = connect(self)
        opened.append(con)
        return con

    monkeypatch.setattr(ExcelWorkspace, "_connect", tracking)
    monkeypatch.setattr(ExcelWorkspace, "_load", lambda *_: (_ for _ in ()).throw(RuntimeError("boom")))
    ws = workspace(workbook)

    assert "附加的試算表無法載入" in ws.describe()
    assert "附加的試算表無法載入" in ws.describe()
    assert len(opened) == 1, "a failed build is not retried on every call"
    with pytest.raises(Exception, match="closed"):
        opened[0].execute("SELECT 1")


def test_a_bad_memory_limit_setting_is_reported_not_raised(workbook):
    ws = workspace(workbook, query_memory_limit="not-a-size")

    assert "附加的試算表無法載入" in ws.describe()
    assert ws.query("SELECT 1").startswith("No table could be loaded")


async def test_parallel_queries_each_get_their_own_cursor(workbook):
    import asyncio

    ws = workspace(workbook)
    _, query_tool = build_excel_tools(ws)
    sql = 'SELECT "地區", SUM("金額") AS total FROM "業績__銷售" GROUP BY 1 ORDER BY 1'
    try:
        results = await asyncio.gather(*(query_tool.ainvoke({"sql": sql}) for _ in range(8)))
    finally:
        ws.close()

    assert all("| 北區 | 2000 |" in result for result in results)


def test_a_tool_answers_even_when_the_workspace_raises(workbook, monkeypatch, logs):
    ws = workspace(workbook)
    monkeypatch.setattr(ws, "query", lambda _sql: (_ for _ in ()).throw(ImportError("duckdb")))
    _, query_tool = build_excel_tools(ws)

    answer = query_tool.invoke({"sql": "SELECT 1"})

    assert answer == "excel_run_query failed: ImportError (reference: call=-)"
    assert any(level == "exception" for level, _ in logs.lines)


def test_the_agent_runs_without_the_tools_when_equipping_fails(workbook, monkeypatch, logs):
    def broken(files, origin):  # noqa: ARG001
        raise RuntimeError

    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", broken)
    tool = object()

    equipped = equip_agent_excel_tools(enabled=True, input_value=Message(text="?", files=[str(workbook)]), tools=[tool])

    assert equipped == [tool]
    assert any(level == "exception" and "could not equip" in line for level, line in logs.lines)


def test_unresolvable_files_count_as_no_spreadsheet(monkeypatch, logs):
    import lfx.schema.image

    def broken(_files):
        raise AttributeError

    monkeypatch.setattr(lfx.schema.image, "get_file_paths", broken)

    assert spreadsheets.spreadsheet_paths([{"name": "x.xlsx"}], origin="history") == []
    assert any(level == "exception" for level, _ in logs.lines)


# ─────────────── the standalone component ───────────────


async def test_the_component_lists_the_tables_and_hands_out_the_tools(workbook, monkeypatch):
    monkeypatch.setattr(excel_analysis, "spreadsheet_paths", _as_files)
    closed: list[ExcelWorkspace] = []
    close = ExcelWorkspace.close

    def tracking(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(ExcelWorkspace, "close", tracking)
    component = ExcelAnalysisComponent(message=Message(text="各區業績？", files=[str(workbook)]))

    listing = component.list_tables()
    tools = await component._get_tools()
    answer = await tools[1].ainvoke({"sql": 'SELECT "地區", SUM("金額") FROM "業績__銷售" GROUP BY 1 ORDER BY 1'})

    assert "### 業績__銷售" in listing.text
    assert len(closed) == 1, "list_tables closes the workspace it opened"
    assert [t.name for t in tools] == [LIST_TOOL_NAME, QUERY_TOOL_NAME]
    assert "| 北區 | 2000 |" in answer


def test_the_component_says_when_the_message_has_no_spreadsheet(monkeypatch, logs):
    monkeypatch.setattr(excel_analysis, "logger", logs)

    listing = ExcelAnalysisComponent(message=Message(text="hi")).list_tables()

    assert listing.text.startswith("No table could be loaded")
    assert "origin=component found no spreadsheet among 0 file(s)" in logs.text()

    unset = ExcelAnalysisComponent()
    assert unset.list_tables().text.startswith("No table could be loaded")


def test_the_agent_still_wires_the_switch_in():
    """Rebase guard: the Agent's switch input and its equip call live in an upstream file."""
    import inspect

    from lfx.components.models_and_agents.agent import AgentComponent

    switch = next(i for i in AgentComponent.inputs if i.name == "add_excel_analysis_tools")
    source = inspect.getsource(AgentComponent.get_agent_requirements)

    assert switch.value is True
    assert switch.advanced is True
    assert "equip_agent_excel_tools(" in source
    assert "history=self.chat_history" in source


def test_chat_input_file_picker_accepts_excel_workbooks():
    from lfx.components.input_output.chat import ChatInput

    files_input = next(i for i in ChatInput.inputs if i.name == "files")
    assert {"xlsx", "xls"}.issubset(files_input.file_types)


def test_switched_off_agent_with_connected_excel_component_emits_no_notice(workbook, monkeypatch):
    monkeypatch.setattr(spreadsheets, "spreadsheet_paths", _as_files)
    notices: list[str] = []
    existing = [SimpleNamespace(name=LIST_TOOL_NAME), SimpleNamespace(name=QUERY_TOOL_NAME)]

    result = equip_agent_excel_tools(
        enabled=False,
        input_value=Message(text="分析", files=[str(workbook)]),
        tools=existing,
        notify=notices.append,
    )

    assert result == existing
    assert notices == []
