from __future__ import annotations

import sqlite3
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Collapsible, DataTable, Static, TextArea

from paisa.ai import (
    ANSWER_ROW_LIMIT,
    ChatService,
    ChatServiceError,
    OllamaRequestError,
    OllamaUnavailableError,
    QueryResult,
    SqlGuardError,
)
from paisa.tui.common import clip, right, set_status


def _result_table(result: QueryResult) -> DataTable[str | Text]:
    table: DataTable[str | Text] = DataTable(cursor_type="row", zebra_stripes=True, classes="ask-ai-table")
    table.add_columns(*(Text(column) for column in result.columns))
    for row in result.rows:
        table.add_row(*(_result_cell(value) for value in row))
    return table


def _result_cell(value: object) -> str | Text:
    if isinstance(value, float):
        return right(f"{value:,.2f}")
    if isinstance(value, int):
        return right(str(value))
    return "" if value is None else clip(str(value), 40)


class AskAiView(Vertical):
    BINDINGS = [
        Binding("ctrl+enter", "send_message", "Send", show=False),
        Binding("ctrl+j", "send_message", "Send"),
    ]

    def __init__(self, db_path: Path, chat_service: ChatService | None = None, **kwargs) -> None:
        super().__init__(classes="screen-view", **kwargs)
        self.db_path = db_path
        self._chat_service = chat_service or ChatService(db_path)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="ask-ai-messages", can_focus=False):
            yield Static(
                "Ask about balances, merchants, categories or monthly totals.\n"
                "Answers come from your database, through Ollama on this machine.",
                id="ask-ai-empty",
                classes="note",
            )
        yield Static(id="ask-ai-status", classes="status")
        yield TextArea("", id="ask-ai-input", soft_wrap=True, show_line_numbers=False, compact=True)
        with Horizontal(id="ask-ai-actions"):
            yield Static("ctrl+j send · esc leave the box", classes="hint")
            yield Button("Send", id="ask-ai-send", variant="primary", compact=True)

    def on_mount(self) -> None:
        set_status(self.query_one("#ask-ai-status", Static), "")

    def refresh_view(self) -> None:
        """Nothing cached: every question reads the database."""

    def focus_default(self) -> None:
        self.query_one("#ask-ai-input", TextArea).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ask-ai-send":
            self.action_send_message()

    def on_key(self, event: events.Key) -> None:
        composer = self.query_one("#ask-ai-input", TextArea)
        if event.key == "escape" and composer.has_focus:
            self.query_one("#ask-ai-send", Button).focus()
            event.stop()

    def action_send_message(self) -> None:
        self.run_worker(self._send_message(), exclusive=True)

    async def _send_message(self) -> None:
        composer = self.query_one("#ask-ai-input", TextArea)
        status = self.query_one("#ask-ai-status", Static)
        question = composer.text.strip()
        if not question:
            set_status(status, "Type a question first.", error=True)
            return

        self._append_message("You", question)
        composer.load_text("")
        self._set_pending(True)
        set_status(status, "Thinking locally with Ollama…")

        try:
            answer = await self._chat_service.answer_question(question)
        except (OllamaUnavailableError, OllamaRequestError, ChatServiceError, SqlGuardError, ValueError, sqlite3.Error) as exc:
            self._append_message("Paisa could not answer", str(exc), error=True)
            composer.load_text(question)
            set_status(status, "Not answered. Your question is back in the box; ctrl+j retries.", error=True)
        else:
            rows = len(answer.result.rows)
            title = f"SQL ({rows} row{'' if rows == 1 else 's'}{', truncated' if answer.result.truncated else ''})"
            sql = Collapsible(Static(answer.sql, markup=False), title=title, classes="ask-ai-sql")
            table = [_result_table(answer.result)] if rows > ANSWER_ROW_LIMIT else []
            self._append_message("Paisa", answer.answer, *table, sql)
            set_status(status, "")
        finally:
            self._set_pending(False)

    def _append_message(self, who: str, content: str, *extra: Widget, error: bool = False) -> None:
        # The speaker is named in text, so colour is never the only cue.
        messages = self.query_one("#ask-ai-messages", VerticalScroll)
        self.query_one("#ask-ai-empty", Static).display = False
        messages.mount(
            Static(who, classes="ask-ai-who", markup=False),
            Static(content, classes="ask-ai-message ask-ai-error" if error else "ask-ai-message", markup=False),
            *extra,
        )
        self.call_after_refresh(messages.scroll_end, animate=False)

    def _set_pending(self, pending: bool) -> None:
        composer = self.query_one("#ask-ai-input", TextArea)
        composer.disabled = pending
        self.query_one("#ask-ai-send", Button).disabled = pending
        if not pending and self.app.active_view == "ask-ai":
            composer.focus()
