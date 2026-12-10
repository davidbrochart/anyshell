"""Interactive presentation of Git patches in an AnyShell pane."""

from __future__ import annotations

import posixpath
import re
from dataclasses import replace

from anytext import events, on
from anytext.app import ComposeResult
from anytext.binding import Binding
from anytext.containers import Horizontal, HorizontalScroll, Vertical
from anytext.message import Message
from anytext.strip import Strip
from anytext.widgets import (
    Button,
    Checkbox,
    DiffView,
    Input,
    Label,
    RichLog,
    Select,
    SplitPane,
)
from rich.segment import Segment
from rich.style import Style
from rich.text import Text


def _file_patches(patch: str) -> list[str]:
    files = []
    lines = []
    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git ") and lines:
            files.append("".join(lines))
            lines.clear()
        lines.append(line)
    if lines:
        files.append("".join(lines))
    return files


def _file_label(patch: str, side: int = 1) -> str:
    name = "Patch"
    old = new = None
    for line in patch.splitlines():
        if line.startswith("@@"):
            break
        if line.startswith("diff --git "):
            name = line.removeprefix("diff --git ")
        if line.startswith("--- ") and line[4:] != "/dev/null":
            old = line[4:].removeprefix("a/")
        if line.startswith("+++ ") and line[4:] != "/dev/null":
            new = line[4:].removeprefix("b/")
    return ((old or new) if side == 0 else (new or old)) or name


class ChatDiff(DiffView):
    _line_selection: tuple[int, int, int] | None = None

    class LineClicked(Message):
        def __init__(self, source: tuple[int, int] | None, extend: bool) -> None:
            super().__init__()
            self.source = source
            self.extend = extend

    def _column(self, line, styles, width, prefix, *, side, **kwargs):
        rows = super()._column(line, styles, width, prefix, side=side, **kwargs)
        selected = self._line_selection
        if (
            selected
            and side == selected[0]
            and selected[1] <= line.number <= selected[2]
        ):
            highlight = self.screen.get_component_rich_style("screen--selection")
            style = Style(bgcolor=highlight.bgcolor)
            for index, row in enumerate(rows):
                gutter = row.strip.crop(0, row.gutter_width)
                body = row.strip.crop(row.gutter_width)
                highlighted = Strip(
                    Segment.apply_style(body, post_style=style), body.cell_length
                )
                rows[index] = replace(row, strip=Strip.join([gutter, highlighted]))
        return rows

    def select_lines(self, selection: tuple[int, int, int] | None) -> None:
        if selection != self._line_selection:
            self._line_selection = selection
            self._queue_rebuild()

    def source_text(self, side: int, first: int, last: int) -> str:
        return "\n".join(
            line.content.plain
            for row in self._split_rows
            if (line := row[side]) is not None and first <= line.number <= last
        )

    def on_click(self, event: events.Click) -> None:
        pane = event.widget
        if event.button != 1 or pane not in (
            self._original,
            self._modified,
            self._unified,
        ):
            return
        if pane.text_selection is not None:
            return
        offset = event.get_content_offset(pane)
        if offset is None:
            return
        index = pane.scroll_offset.y + offset.y
        if 0 <= index < len(pane._lines):
            row = pane._lines[index]
            column = pane.scroll_offset.x + offset.x
            if (
                row.source is not None
                and column < row.gutter_width
                and row.strip.crop(column, column + 1).text.isdecimal()
            ):
                self.post_message(self.LineClicked(row.source, event.shift))
                return
        self.post_message(self.LineClicked(None, False))

    def selected_context(self, selections):
        pieces = []
        numbers = {0: [], 1: []}
        for pane in (self._original, self._modified, self._unified):
            selection = selections.get(pane)
            if selection is None:
                continue
            result = pane.get_selection(selection)
            if result is None or not result[0]:
                continue
            pieces.append(result[0])
            for row, _ in pane._selected_rows(selection):
                side, number = row.source
                numbers[side].append(number)
        ranges = [
            (side, min(lines), max(lines)) for side, lines in numbers.items() if lines
        ]
        return "\n".join(pieces), ranges


class GitDiffView(Vertical, can_focus=True):
    """Select a file and view its text diff or its raw patch."""

    class Closed(Message):
        pass

    class TerminalRequested(Message):
        def __init__(self, draft: str | None = None) -> None:
            super().__init__()
            self.draft = draft

    BINDINGS = [
        Binding("escape,q", "close_diff", show=False),
        Binding("ctrl+q", "close_diff", "Close", priority=True),
        Binding("f3", "next_match", show=False),
        Binding("shift+f3", "previous_match", show=False),
    ]

    DEFAULT_CSS = """
    GitDiffView { width: 1fr; height: 1fr; background: $surface; }
    GitDiffView #git-diff-toolbar { height: 3; }
    GitDiffView #git-diff-chat { margin-right: 1; }
    GitDiffView #git-diff-terminal-toggle { margin-right: 1; }
    GitDiffView #git-diff-columns, GitDiffView #git-diff-content { height: 1fr; }
    GitDiffView #git-diff-file, GitDiffView #git-diff-search { width: 1fr; }
    GitDiffView #git-diff-controls { height: 3; scrollbar-size-horizontal: 0; }
    GitDiffView #git-diff-controls Input { min-width: 16; padding: 0 1; }
    GitDiffView #git-diff-controls Button { min-width: 5; }
    GitDiffView #git-diff-controls > * { height: 100%; }
    GitDiffView #git-diff-match-count {
        width: auto;
        margin: 0 1;
        content-align: center middle;
    }
    GitDiffView #git-diff-patch { height: 1fr; }
    GitDiffView #git-diff-patch > * { height: 1fr; }
    """

    def __init__(
        self,
        patch: str,
        *,
        chat: bool = False,
        repo_root: str = "/",
        revisions: tuple[str, str] = ("Git index", "Git working tree"),
    ) -> None:
        super().__init__()
        self._patches = _file_patches(patch)
        self._selected = None
        self._chat = chat
        self._repo_root = repo_root
        self._revisions = revisions
        self._selection: tuple[int, int, int] | None = None
        self._selected_text: tuple[str, list[tuple[int, int, int]]] | None = None

    def compose(self) -> ComposeResult:
        columns = SplitPane(
            Vertical(),
            Vertical(id="git-diff-terminal"),
            min_first=16,
            min_second=16,
            swappable=False,
            id="git-diff-columns",
        )
        columns.display = False
        yield columns
        with Vertical(id="git-diff-content"):
            yield from self._compose_diff()

    def _compose_diff(self) -> ComposeResult:
        with Horizontal(id="git-diff-toolbar"):
            yield Select(
                [
                    (Text(_file_label(patch)), i)
                    for i, patch in enumerate(self._patches)
                ],
                value=0,
                allow_blank=False,
                id="git-diff-file",
            )
            if self._chat:
                yield Button("Ask Tau", id="git-diff-chat")
            terminal_toggle = Button("Terminal", id="git-diff-terminal-toggle")
            terminal_toggle.active_effect_duration = 0
            yield terminal_toggle
            yield Button("Close", id="git-diff-close")
        with HorizontalScroll(id="git-diff-controls"):
            yield Input(placeholder="Find in diff", id="git-diff-search")
            yield Label("", id="git-diff-match-count")
            yield Button(
                "↑",
                id="git-diff-previous",
                tooltip="Previous match (Shift+F3)",
                disabled=True,
            )
            yield Button(
                "↓",
                id="git-diff-next",
                tooltip="Next match (F3)",
                disabled=True,
            )
            yield Checkbox("Side by side", value=True, id="git-diff-split")
            yield Checkbox("Wrap lines", id="git-diff-wrap")
            yield Checkbox("Show markers", id="git-diff-markers")
        yield Vertical(id="git-diff-patch")

    @property
    def terminal_visible(self) -> bool:
        return self.query_one("#git-diff-columns", SplitPane).display

    def show_terminal(self, visible: bool) -> None:
        columns = self.query_one("#git-diff-columns", SplitPane)
        if columns.display == visible:
            return
        content = self.query_one("#git-diff-content")
        if visible:
            columns.display = True
            content.reparent(columns.first)
        else:
            content.reparent(self)
            columns.display = False
        toggle = self.query_one("#git-diff-terminal-toggle", Button)
        toggle.variant = "primary" if visible else "default"

    async def on_mount(self) -> None:
        await self._show_file(0)
        if self._chat:
            self.watch(
                self.screen, "selections", self._capture_selected_text, init=False
            )
        self.query_one(Select).focus(scroll_visible=False)

    @on(Select.Changed, "#git-diff-file")
    async def _select_file(self, event: Select.Changed) -> None:
        if isinstance(event.value, int):
            await self._show_file(event.value)

    async def _show_file(self, index: int) -> None:
        if self._selected == index:
            return
        self._selected = index
        self._selection = None
        self._selected_text = None
        panel = self.query_one("#git-diff-patch")
        await panel.remove_children()
        patch = self._patches[index]
        search = self.query_one(Input)
        split = self.query_one("#git-diff-split", Checkbox)
        wrap = self.query_one("#git-diff-wrap", Checkbox)
        markers = self.query_one("#git-diff-markers", Checkbox)
        diff = None
        if "\0" not in patch:
            try:
                diff_type = ChatDiff if self._chat else DiffView
                diff = diff_type.from_unified_diff(
                    patch, split=split.value, wrap=wrap.value, annotations=markers.value
                )
            except ValueError:
                pass  # Some patches have metadata or binary changes but no text hunks.
        if diff is None and any(
            control.has_focus for control in (search, split, wrap, markers)
        ):
            self.query_one(Select).focus(scroll_visible=False)
        search.disabled = split.disabled = wrap.disabled = markers.disabled = (
            diff is None
        )
        if diff is not None:
            await panel.mount(diff)
            diff.search(search.value)
        else:
            log = RichLog(wrap=True, markup=False, min_width=1, auto_scroll=False)
            await panel.mount(log)
            for line in patch.splitlines():
                log.write(Text(line.replace("\0", r"\0")), scroll_end=False)
        self._update_matches()

    @on(Input.Changed, "#git-diff-search")
    def _search(self, event: Input.Changed) -> None:
        for diff in self.query_one("#git-diff-patch").query(DiffView):
            diff.search(event.value)

    @on(Input.Submitted, "#git-diff-search")
    @on(Button.Pressed, "#git-diff-next")
    def action_next_match(self) -> None:
        for diff in self.query_one("#git-diff-patch").query(DiffView):
            diff.next_match()

    @on(Button.Pressed, "#git-diff-previous")
    def action_previous_match(self) -> None:
        for diff in self.query_one("#git-diff-patch").query(DiffView):
            diff.previous_match()

    @on(DiffView.SearchChanged)
    def _update_matches(self) -> None:
        diff = next(iter(self.query_one("#git-diff-patch").query(DiffView)), None)
        count = diff.match_count if diff is not None else 0
        label = self.query_one("#git-diff-match-count", Label)
        query = self.query_one(Input).value
        label.update(
            f"{diff.match_index}/{count}" if diff is not None and query else ""
        )
        previous = self.query_one("#git-diff-previous", Button)
        following = self.query_one("#git-diff-next", Button)
        if not count and (previous.has_focus or following.has_focus):
            target = self.query_one(Select) if diff is None else self.query_one(Input)
            target.focus(scroll_visible=False)
        previous.disabled = following.disabled = count == 0

    @on(Checkbox.Changed, "#git-diff-split, #git-diff-wrap, #git-diff-markers")
    def _set_display_option(self, event: Checkbox.Changed) -> None:
        for diff in self.query_one("#git-diff-patch").query(DiffView):
            match event.checkbox.id:
                case "git-diff-split":
                    diff.split = event.value
                case "git-diff-wrap":
                    diff.wrap = event.value
                case "git-diff-markers":
                    diff.annotations = event.value

    @on(Button.Pressed, "#git-diff-close")
    def action_close_diff(self) -> None:
        self.post_message(self.Closed())

    @on(Button.Pressed, "#git-diff-terminal-toggle")
    def _toggle_terminal(self) -> None:
        self.post_message(self.TerminalRequested())

    @on(ChatDiff.LineClicked)
    def _select_diff_line(self, event: ChatDiff.LineClicked) -> None:
        self._selected_text = None
        diff = self.query_one(ChatDiff)
        if event.source is None:
            self._selection = None
            diff.select_lines(None)
            return
        side, line = event.source
        selected = self._selection
        anchor = (
            selected[1] if event.extend and selected and selected[0] == side else line
        )
        self._selection = (side, anchor, line)
        first, last = sorted((anchor, line))
        diff.select_lines((side, first, last))

    def _capture_selected_text(self, selections) -> None:
        if not self.is_attached or not selections:
            return
        diff = next(iter(self.query(ChatDiff)), None)
        if diff is None:
            return
        text, ranges = diff.selected_context(selections)
        if text and ranges:
            self._selected_text = (text, ranges)
            self._selection = None
            diff.select_lines(None)

    @on(Button.Pressed, "#git-diff-chat")
    def _ask_tau(self) -> None:
        if self._selected is None:
            return
        if self._selected_text is not None:
            text, ranges = self._selected_text
        elif self._selection is not None:
            side, anchor, line = self._selection
            first, last = sorted((anchor, line))
            text = self.query_one(ChatDiff).source_text(side, first, last)
            ranges = [(side, first, last)]
        else:
            text, ranges = "", []
        patch = self._patches[self._selected]

        def file_reference(side: int) -> str:
            return f"`{posixpath.join(self._repo_root, _file_label(patch, side))}`"

        references = []
        for side, anchor, line in ranges:
            first, last = sorted((anchor, line))
            location = f"L{first}" if first == last else f"L{first}-L{last}"
            revision = self._revisions[side]
            references.append(f"in file {file_reference(side)} {location} ({revision})")
        reference = " and ".join(references) or f"in file {file_reference(1)}"
        draft = f"? {reference}: "
        if ranges:
            longest = max(map(len, re.findall(r"`+", text)), default=0)
            fence = "`" * max(3, longest + 1)
            draft = f"? {reference}:\n{fence}\n{text}\n{fence}\n"
        self.post_message(self.TerminalRequested(draft))
