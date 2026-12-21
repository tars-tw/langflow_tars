# ruff: noqa: RUF001 - user-facing Traditional Chinese text uses full-width punctuation
"""Excel 資料分析: SQL tools over the spreadsheets a chat message carries, for any flow.

The Agent's own 「Excel 資料分析」 switch covers the usual Chat Input -> Agent flow. This component is
for the rest: a flow where something sits between Chat Input and the Agent (the files would not reach
it), a flow without an Agent, or one that hands the tools to a specific Agent only. Both share
``lfx.base.tars.spreadsheets``; when this component's tools reach an Agent, the Agent's switch stands
down rather than add a second pair with the same names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from lfx.base.tars.spreadsheets import (
    LIST_TOOL_NAME,
    QUERY_TOOL_NAME,
    ExcelWorkspace,
    build_excel_tools,
    current_librechat_call,
    message_files,
    spreadsheet_paths,
)
from lfx.custom.custom_component.component import Component
from lfx.io import HandleInput, Output, StrInput
from lfx.log.logger import logger
from lfx.schema.message import Message

if TYPE_CHECKING:
    from lfx.field_typing import Tool


class ExcelAnalysisComponent(Component):
    display_name = "Excel 資料分析"
    description = (
        "讀取聊天訊息附加的 Excel（.xlsx、.xls）或 CSV 檔，提供「查看表格內容」（excel_list_tables）"
        "與「查詢表格資料」（excel_run_query）工具，讓 Agent 用 SQL 查詢、篩選、加總與比較資料。"
        "開啟「工具模式」（Tool Mode）後，連接到 Agent 的「工具」（Tools）。"
        "若聊天輸入（Chat Input）直接連接 Agent，用 Agent 的「Excel 資料分析」開關即可，不需要這個元件。"
    )
    icon = "file-spreadsheet"
    name = "ExcelAnalysis"

    add_tool_output = True

    inputs = [
        HandleInput(
            name="message",
            display_name="聊天訊息",
            input_types=["Message"],
            required=True,
            info=(
                "連接聊天輸入（Chat Input）的輸出，只讀取這則訊息附加的試算表。"
                "須在聊天輸入的「參數」（Parameters）開啟「檔案」（Files）欄位，"
                "聊天輸入位在元件側邊欄的「輸入與輸出」（Input & Output）。"
            ),
        ),
        StrInput(
            name="tool_mode_trigger",
            display_name="",
            show=False,
            tool_mode=True,
            required=False,
        ),
    ]

    outputs = [
        Output(display_name="表格內容", name="tables", method="list_tables", types=["Message"]),
    ]

    def _workspace(self) -> ExcelWorkspace:
        files = message_files(getattr(self, "message", None))
        paths = spreadsheet_paths(files, origin="component")
        call = current_librechat_call()
        if not paths:
            logger.info(
                f"[tars-excel] call={call.call} origin=component found no spreadsheet among {len(files)} file(s)"
            )
        return ExcelWorkspace(paths, origin="component")

    def list_tables(self) -> Message:
        """The tables, columns and sample rows, for flows that read them without an Agent."""
        workspace = self._workspace()
        try:
            text = workspace.describe()
        finally:
            workspace.close()
        self.status = text
        return Message(data={"text": text})

    async def _get_tools(self) -> list[Tool]:
        """Tool Mode entrypoint: ``excel_list_tables`` (查看表格內容) and ``excel_run_query`` (查詢表格資料)."""
        tools = build_excel_tools(self._workspace())
        self.status = f"{LIST_TOOL_NAME}, {QUERY_TOOL_NAME}"
        return tools
