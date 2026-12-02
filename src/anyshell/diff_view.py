"""Interactive presentation of Git patches in an AnyShell pane."""

from __future__ import annotations

import anyio
from anytext import on
from anytext.app import ComposeResult
from anytext.binding import Binding
from anytext.containers import Horizontal, HorizontalScroll, Vertical
from anytext.widgets import Button, Checkbox, DiffView, Input, Label, RichLog, Select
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


def _file_label(patch: str) -> str:
    name = "Patch"
    for line in patch.splitlines():
        if line.startswith("@@"):
            break
        if line.startswith("diff --git "):
            name = line.removeprefix("diff --git ")
        if line.startswith("--- ") and line[4:] != "/dev/null":
            name = line[4:].removeprefix("a/")
        if line.startswith("+++ ") and line[4:] != "/dev/null":
            return line[4:].removeprefix("b/")
    return name


class GitDiffView(Vertical, can_focus=True):
    """Select a file and view its text diff or its raw patch."""

    BINDINGS = [
        Binding("escape,q", "close_diff", show=False),
        Binding("ctrl+q", "close_diff", "Close", priority=True),
        Binding("f3", "next_match", show=False),
        Binding("shift+f3", "previous_match", show=False),
    ]

    DEFAULT_CSS = """
    GitDiffView { width: 1fr; height: 1fr; background: $surface; }
    GitDiffView #git-diff-files { height: 3; }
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

    def __init__(self, patch: str) -> None:
        super().__init__()
        self.closed = anyio.Event()
        self._patches = _file_patches(patch)
        self._selected = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="git-diff-files"):
            yield Select(
                [
                    (Text(_file_label(patch)), i)
                    for i, patch in enumerate(self._patches)
                ],
                value=0,
                allow_blank=False,
                id="git-diff-file",
            )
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

    async def on_mount(self) -> None:
        await self._show_file(0)
        self.query_one(Select).focus(scroll_visible=False)

    @on(Select.Changed, "#git-diff-file")
    async def _select_file(self, event: Select.Changed) -> None:
        if isinstance(event.value, int):
            await self._show_file(event.value)

    async def _show_file(self, index: int) -> None:
        if self._selected == index:
            return
        self._selected = index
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
                diff = DiffView.from_unified_diff(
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
        for diff in self.query(DiffView):
            diff.search(event.value)

    @on(Input.Submitted, "#git-diff-search")
    @on(Button.Pressed, "#git-diff-next")
    def action_next_match(self) -> None:
        for diff in self.query(DiffView):
            diff.next_match()

    @on(Button.Pressed, "#git-diff-previous")
    def action_previous_match(self) -> None:
        for diff in self.query(DiffView):
            diff.previous_match()

    @on(DiffView.SearchChanged)
    def _update_matches(self) -> None:
        diff = next(iter(self.query(DiffView)), None)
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
        for diff in self.query(DiffView):
            match event.checkbox.id:
                case "git-diff-split":
                    diff.split = event.value
                case "git-diff-wrap":
                    diff.wrap = event.value
                case "git-diff-markers":
                    diff.annotations = event.value

    @on(Button.Pressed, "#git-diff-close")
    def action_close_diff(self) -> None:
        self.closed.set()
