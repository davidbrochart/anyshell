"""An Anytext frontend for the UI-independent shell session."""

from __future__ import annotations

from collections import deque
from contextlib import AsyncExitStack
from os.path import commonprefix
from typing import Literal

import anyio
from anytext import events, on
from anytext.app import App, ComposeResult
from anytext.binding import Binding
from anytext.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from anytext.message import Message
from anytext.widget import Widget
from anytext.widgets import DiffView, Footer, OptionList, Static, TextArea
from anytext.widgets._footer import FooterKey
from rich.cells import cell_len
from rich.markdown import Markdown
from rich.protocol import is_renderable
from rich.text import Text

from .diff_view import GitDiffView
from .editor import FileEditor
from .engine import DiffOutput, Event, Session, ShellError, is_complete
from .log import SelectableLog
from .pager import Pager
from .presentation import command_echo, format_value
from .scripting import continuation_indent


class CompletionMenu(OptionList, can_focus=False):
    """Completion choices without taking focus from the command editor."""


class CompletionPopup(HorizontalScroll, can_focus=False):
    """Keep long completion rows intact inside a horizontally scrollable popup."""

    def compose(self) -> ComposeResult:
        yield CompletionMenu()


class CommandInput(TextArea):
    BINDINGS = [
        Binding("up", "history_previous", show=False),
        Binding("down", "history_next", show=False),
        Binding("alt+up,ctrl+up", "older_command", show=False),
        Binding("alt+down,ctrl+down", "newer_command", show=False),
        Binding("enter", "submit", show=False),
        Binding("shift+enter,ctrl+o", "newline", show=False),
        Binding("ctrl+enter", "force_submit", show=False),
        Binding("tab", "complete", show=False),
        Binding("escape", "dismiss_completion", show=False),
        Binding("ctrl+c", "cancel_command", show=False),
        Binding("ctrl+d", "end_of_input", show=False),
        Binding("ctrl+z", "suspend_command", show=False),
        Binding("ctrl+r", "search_history", show=False),
        Binding("ctrl+l", "clear_screen", show=False),
    ]

    @property
    def _draw_cursor(self) -> bool:
        return (
            self.has_focus
            and self.show_cursor
            and (not self.cursor_blink or self._cursor_visible)
        )

    async def on_key(self, event: events.Key) -> None:
        if self.shell._busy and not (
            event.key == "ctrl+q" and self.shell.prompt_position == "bottom"
        ):
            event.stop()
            event.prevent_default()
            if event.key == "ctrl+c":
                self.shell.cancel()
            elif event.key == "ctrl+z":
                self.shell.session.suspend()
            return
        if self.shell.history_search_open:
            if event.key in {
                "enter",
                "ctrl+enter",
                "tab",
                "escape",
                "ctrl+c",
                "up",
                "down",
            }:
                event.stop()
                event.prevent_default()
                if event.key in {"escape", "ctrl+c"}:
                    self.shell.finish_history_search(accept=False)
                elif event.key in {"up", "down"}:
                    self.shell.move_history_search(-1 if event.key == "up" else 1)
                else:
                    self.shell.finish_history_search(accept=True)
                return
        # Handle editor shortcuts in the same queue as typed characters. App-level
        # priority bindings could submit before earlier edits have been applied.
        for binding in self.BINDINGS:
            if event.key in binding.key.split(","):
                event.stop()
                event.prevent_default()
                await self.run_action(binding.action)
                return

    class Submitted(Message):
        def __init__(self, command_input: CommandInput, value: str) -> None:
            super().__init__()
            self.input = command_input
            self.value = value

    def __init__(self, **kwargs) -> None:
        super().__init__(show_line_numbers=False, highlight_cursor_line=False, **kwargs)

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, value: str) -> None:
        self.text = value
        self.cursor_position = len(value)

    @property
    def cursor_position(self) -> int:
        return self.document.get_index_from_location(self.cursor_location)

    @cursor_position.setter
    def cursor_position(self, value: int) -> None:
        self.move_cursor(self.document.get_location_from_index(value))

    @property
    def expands_in_scrollback(self) -> bool:
        return (
            self.shell.prompt_position == "inline" and self.wrapped_document.height > 1
        )

    def resize_editor(self) -> None:
        height = max(1, self.wrapped_document.height)
        if self.shell.prompt_position == "bottom":
            height = min(8, height)
        self.styles.height = height
        if self.parent is not None:
            self.parent.styles.height = height + (
                2 if self.shell.prompt_position == "bottom" else 0
            )

    def edit(self, edit):
        # Moving the cursor onto a new line scrolls TextArea before Changed
        # is handled. Grow with the edit so that short-lived scroll isn't painted.
        with self.app.batch_update():
            result = super().edit(edit)
            self.resize_editor()
        return result

    def on_resize(self) -> None:
        self.call_after_refresh(self.resize_editor)
        if self.expands_in_scrollback and self.has_focus:
            # The first scroll request can run before the resized editor
            # contributes to the viewport's scroll range.
            shell = self.shell
            if shell.query_one(ShellScroll)._follow_prompt:
                shell._request_prompt_scroll()

    def render_lines(self, crop):
        if self.has_focus:
            # Paint happens after layout, even when cached lines are reused.
            self.app.cursor_position = self.cursor_screen_offset
        return super().render_lines(crop)

    @property
    def shell(self) -> Shell:
        return self.query_ancestor(Shell)

    def action_history_previous(self) -> None:
        if self.shell.completion_open:
            self.shell.move_completion(-1)
        elif "\n" in self.value and not self._at_recalled_history_end:
            self.action_cursor_up()
        else:
            self.shell.history_move(-1)

    def action_history_next(self) -> None:
        if self.shell.completion_open:
            self.shell.move_completion(1)
        elif "\n" in self.value and not self._at_recalled_history_end:
            self.action_cursor_down()
        else:
            self.shell.history_move(1)

    @property
    def _at_recalled_history_end(self) -> bool:
        shell = self.shell
        history = shell.session.history
        index = shell._history_index
        return (
            self.cursor_position == len(self.value)
            and index < len(history)
            and self.value == history[index]
        )

    def action_older_command(self) -> None:
        self.shell.history_move(-1)

    def action_newer_command(self) -> None:
        self.shell.history_move(1)

    async def action_complete(self) -> None:
        await self.shell.complete()

    def action_search_history(self) -> None:
        self.shell.search_history()

    async def action_clear_screen(self) -> None:
        await self.shell.receive(Event("clear"))

    def action_dismiss_completion(self) -> None:
        self.shell.dismiss_completion()

    async def action_submit(self) -> None:
        if self.shell.completion_open:
            self.shell.accept_completion()
        elif not self.shell._busy:
            if self.value.lstrip().startswith("?") or is_complete(
                self.value, self.shell.session.commands
            ):
                self.action_force_submit()
            else:
                self.action_newline()

    def action_newline(self) -> None:
        before = self.value[: self.cursor_position]
        indent = continuation_indent(before, self.shell.session.commands)
        self.replace("\n" + indent, *self.selection, maintain_selection_offset=False)

    def action_force_submit(self) -> None:
        self.post_message(self.Submitted(self, self.value))

    def action_cancel_command(self) -> None:
        self.shell.dismiss_completion()
        self.shell.cancel()

    def action_suspend_command(self) -> None:
        self.shell.session.suspend()

    def action_end_of_input(self) -> None:
        if not self.value:
            self.post_message(self.Submitted(self, "exit"))
        else:
            self.action_delete_right()


class RunningCursor(TextArea):
    """A blank, read-only cursor line while a foreground command owns input."""

    def __init__(self) -> None:
        super().__init__(
            id="running-cursor",
            read_only=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
        )

    @property
    def _draw_cursor(self) -> bool:
        # TextArea normally renders read-only cursors steadily. Keep its blink
        # timer visible here while retaining read-only input protection.
        return (
            self.has_focus
            and self.show_cursor
            and (not self.cursor_blink or self._cursor_visible)
        )

    def position_cursor(self) -> None:
        if self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset
            self.refresh()

    def on_focus(self) -> None:
        self.call_after_refresh(self.position_cursor)

    def on_resize(self) -> None:
        self.call_after_refresh(self.position_cursor)

    def on_key(self, event: events.Key) -> None:
        event.stop()
        event.prevent_default()
        if event.key == "ctrl+c":
            self.query_ancestor(Shell).cancel()
        elif event.key == "ctrl+z":
            self.query_ancestor(Shell).session.suspend()


class ShellScroll(VerticalScroll, can_focus=False):
    """One scrollback area containing both the transcript and the active prompt."""

    _follow_prompt = True

    def transcript_rows(self) -> int:
        return sum(
            len(child.lines)
            if isinstance(child, Transcript)
            else int(child.styles.height.value)
            for child in self.children
            if isinstance(child, (Transcript, DiffView))
        )

    def show_tail(self, rows: int, height: int) -> None:
        """Position the next layout using its height, before geometry updates."""
        self.anchor(False)
        offset = max(0, rows - height)
        moved = offset != self.scroll_y
        self.set_reactive(Widget.scroll_y, offset)
        self.set_reactive(Widget.scroll_target_y, offset)
        self.vertical_scrollbar.position = offset
        if moved:
            self.refresh(layout=True)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if self.is_mounted:
            shell = self.query_ancestor(Shell)
            if new_value < old_value:
                self._follow_prompt = False
                shell._cancel_prompt_scroll()
            elif self.is_vertical_scroll_end:
                self._follow_prompt = True
            self.call_after_refresh(shell._position_prompt_cursor)

    def on_resize(self) -> None:
        shell = self.query_ancestor(Shell)
        if self._follow_prompt and not shell._busy:
            shell._request_prompt_scroll()


class ShellTerminal(Vertical):
    def on_mouse_up(self, event: events.MouseUp) -> None:
        if event.button != 1:
            return
        shell = self.query_ancestor(Shell)
        if shell._active_view is not None:
            return
        target = shell.query_one(
            RunningCursor
            if shell._busy and shell.prompt_position == "inline"
            else CommandInput
        )
        target.focus(scroll_visible=False)


class Transcript(SelectableLog, can_focus=False):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._last_output_width = 0

    def write(
        self,
        content,
        width=None,
        expand=True,
        shrink=True,
        scroll_end=None,
        animate=False,
    ):
        available = self.scrollable_content_region.width
        if available > 0:
            self._last_output_width = available
        elif width is None and self._last_output_width > 0:
            # Pager/editor teardown can emit before the restored pane is laid out.
            width = self._last_output_width
        follow = self.parent is not None and self.parent.is_vertical_scroll_end
        result = super().write(
            content,
            width,
            expand,
            shrink,
            False,
            animate,
        )
        self.styles.height = len(self.lines)
        if follow and self.is_mounted:
            self.query_ancestor(Shell)._request_prompt_scroll()
        return result

    def clear(self):
        result = super().clear()
        self.styles.height = 0
        return result


class TranscriptDiff(DiffView):
    """Fit the frame to the rendered diff, with scrolling for longer patches."""

    def on_mount(self) -> None:
        for pane in (self._original, self._modified, self._unified):
            self.watch(pane, "show_horizontal_scrollbar", self._fit_height, init=False)

    def _rebuild(self) -> None:
        super()._rebuild()
        self._fit_height()

    def _fit_height(self) -> None:
        panes = (
            (self._original, self._modified)
            if self._panes.display
            else (self._unified,)
        )
        rows = max(pane.virtual_size.height for pane in panes)
        scrollbar = max(pane.scrollbar_size_horizontal for pane in panes)
        height = min(12, max(1, rows) + scrollbar) + self.styles.gutter.height
        if self.styles.height.value != height:
            self.styles.height = height


class Shell(Vertical, can_focus=True):
    """Embeddable shell UI. Supply a session to retain state across remounts."""

    class Exited(Message):
        """The session exited; its host may now remove this shell safely."""

        def __init__(self, shell: Shell, status: int) -> None:
            super().__init__()
            self.shell = shell
            self.status = status

    BINDINGS = [
        Binding("ctrl+c", "cancel", show=False),
        Binding("ctrl+shift+c,super+c", "copy_selection", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    Shell CompletionPopup {
        display: none; overlay: screen; position: absolute;
        constrain: inside inside; width: 40; height: auto; max-height: 10;
        border: round $primary; background: $surface;
        overflow-x: auto; overflow-y: hidden;
    }
    Shell CompletionMenu {
        border: none; padding: 0; height: 1fr; min-width: 100%;
        overflow-x: hidden; overflow-y: auto;
    }
    Shell CompletionMenu > .option-list--option { padding: 0 1; }
    Shell { height: 1fr; border: round $primary; }
    Shell #shell-terminal { height: 1fr; }
    Shell RichLog { height: 1fr; padding: 0 1; }
    Shell #running-cursor, Shell #running-cursor:focus {
        display: none; height: 1; min-height: 1;
        border: none; padding: 0 1; margin: 0; background: $surface;
    }
    Shell #command-line { height: 3; }
    Shell #prompt { width: auto; padding: 1 0 0 1; margin-right: 1; }
    Shell CommandInput, Shell CommandInput:focus {
        width: 1fr; height: 1; border: none; padding: 0; margin: 1 0;
        scrollbar-size-vertical: 0;
    }
    Shell CommandInput.-read-only:dark .text-area--cursor,
    Shell RunningCursor.-read-only:dark .text-area--cursor {
        background: $input-cursor-background;
    }
    Shell CommandInput.-read-only:light .text-area--cursor,
    Shell RunningCursor.-read-only:light .text-area--cursor {
        background: $foreground 70%;
    }
    Shell #shell-scroll { height: 1fr; background: $surface; scrollbar-gutter: stable; }
    Shell Transcript { height: 0; min-height: 0; overflow: hidden hidden; }
    Shell.bottom-prompt ShellScroll > Transcript { min-height: 100%; }
    Shell.bottom-prompt ShellScroll.-has-diffs > Transcript { min-height: 0; }
    Shell.bottom-prompt ShellScroll.-chat-streaming > Transcript { min-height: 0; }
    Shell.bottom-prompt ShellScroll.-live-terminal > Transcript { min-height: 0; }
    ShellScroll > DiffView.transcript-extra {
        border: solid $surface-lighten-2;
        margin: 0 1;
    }
    Shell PagerLog, Shell.inline-prompt PagerLog {
        height: 1fr; min-height: 0; padding: 0 1; overflow: auto auto;
    }
    Shell.inline-prompt #command-line { height: 1; }
    Shell.inline-prompt #prompt { padding: 0 0 0 1; }
    Shell.inline-prompt CommandInput, Shell.inline-prompt CommandInput:focus {
        height: 1; border: none; padding: 0; margin: 0; background: $surface;
    }
    """

    def __init__(
        self,
        session: Session | None = None,
        *,
        prompt_position: Literal["inline", "bottom"] = "inline",
        focus_on_mount: bool = True,
        **kwargs,
    ) -> None:
        if prompt_position not in {"inline", "bottom"}:
            raise ValueError("prompt_position must be 'inline' or 'bottom'")
        super().__init__(**kwargs)
        self._focus_on_mount = focus_on_mount
        self._prompt_position = prompt_position
        self.set_class(prompt_position == "inline", "inline-prompt")
        self.set_class(prompt_position == "bottom", "bottom-prompt")
        self._prompt_scroll_pending = False
        self._prompt_scroll_generation = 0
        self.session = session if session is not None else Session()
        self._history_index = len(self.session.history)
        self._draft = ""
        self.output: deque[Event] = deque(maxlen=5000)
        self._chat_preview: Transcript | None = None
        self._chat_markdown = ""
        self._chat_refresh_pending = False
        self._busy = False
        self._restore_prompt_focus = False
        self._active_view = None
        self._git_diff: GitDiffView | None = None
        self._pending_view = None
        self._completions: list[str] = []
        self._completion_source: str | None = None
        self.history_search_open = False
        self._search_index: int | None = None
        self._search_query = ""
        self._search_draft = ""
        self._search_cursor = 0
        self._search_matches: list[int] = []

    def focus_on_click(self) -> bool:
        # Blank space and non-focusable output must not steal the active cursor.
        return False

    @property
    def prompt_position(self) -> Literal["inline", "bottom"]:
        return self._prompt_position

    def _compose_prompt(self) -> ComposeResult:
        with Horizontal(id="command-line"):
            yield Static(f"{self.session.cwd} ❯", id="prompt")
            yield CommandInput()
        yield RunningCursor()

    def _transcript(self) -> Transcript:
        return next(
            log
            for log in reversed(list(self.query(Transcript)))
            if log is not self._chat_preview
        )

    def compose(self) -> ComposeResult:
        with ShellTerminal(id="shell-terminal"):
            with ShellScroll(id="shell-scroll"):
                yield Transcript(
                    id="transcript",
                    wrap=True,
                    markup=False,
                    max_lines=5000,
                    min_width=1,
                )
                if self.prompt_position == "inline":
                    yield from self._compose_prompt()
            if self.prompt_position == "bottom":
                yield from self._compose_prompt()
            yield CompletionPopup()

    def _cancel_prompt_scroll(self) -> None:
        self._prompt_scroll_generation += 1
        self._prompt_scroll_pending = False

    def _request_prompt_scroll(self) -> None:
        if not self.is_attached or self._pruning:
            return
        self.query_one(ShellScroll)._follow_prompt = True
        if not self._prompt_scroll_pending:
            self._prompt_scroll_pending = True
            self.call_after_refresh(self._show_prompt, self._prompt_scroll_generation)

    def _show_prompt(self, generation: int) -> None:
        if not self.is_attached or self._pruning:
            return
        if generation != self._prompt_scroll_generation:
            return
        self._prompt_scroll_pending = False
        if self.is_mounted:
            if self._busy:
                self.query_one(ShellScroll).scroll_end(animate=False, immediate=True)
                self.query_one(RunningCursor).position_cursor()
            else:
                if self.prompt_position == "inline":
                    viewport = self.query_one(ShellScroll)
                    editor = self.query_one(CommandInput)
                    if editor.expands_in_scrollback:
                        viewport.anchor(False)
                        region = viewport.scrollable_content_region
                        if region.height:
                            cursor_y = editor.cursor_screen_offset.y
                            visible_y = max(region.y, min(cursor_y, region.bottom - 1))
                            viewport.scroll_to(
                                y=viewport.scroll_y + cursor_y - visible_y,
                                animate=False,
                                force=True,
                                immediate=True,
                            )
                        self.call_after_refresh(self._position_prompt_cursor)
                        return
                    viewport.anchor(
                        viewport.transcript_rows() + 1
                        > viewport.scrollable_content_region.height
                    )
                    viewport.scroll_end(
                        animate=False,
                        force=True,
                        immediate=True,
                        on_complete=self._position_prompt_cursor,
                    )
                else:
                    viewport = self.query_one(ShellScroll)
                    viewport.anchor(
                        viewport.transcript_rows()
                        > viewport.scrollable_content_region.height
                    )
                    viewport.scroll_end(animate=False, force=True, immediate=True)
                    self.query_one(CommandInput).scroll_visible(
                        animate=False, immediate=True
                    )
                    self.call_after_refresh(self._position_prompt_cursor)

    def _position_prompt_cursor(self) -> None:
        if (
            self.is_mounted
            and self.is_attached
            and not self._pruning
            and not self._busy
        ):
            editor = self.query_one(CommandInput)
            if editor.has_focus:
                self.app.cursor_position = editor.cursor_screen_offset
                editor.refresh()

    @on(TextArea.Changed)
    def input_changed(self, event: TextArea.Changed) -> None:
        if isinstance(event.text_area, CommandInput):
            event.stop()
            event.text_area.resize_editor()
            if self.history_search_open and event.text_area.value != self._search_query:
                self._search_query = event.text_area.value
                self._search_index = None
                self._find_history_match()
            if (
                self.completion_open
                and event.text_area.value != self._completion_source
            ):
                self.dismiss_completion()
            self._request_prompt_scroll()

    @on(TextArea.SelectionChanged)
    def input_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        editor = event.text_area
        if isinstance(editor, CommandInput) and editor.expands_in_scrollback:
            self._request_prompt_scroll()

    def on_resize(self) -> None:
        if not self.is_attached or self._pruning:
            return
        self.call_after_refresh(self.query_one(CommandInput).resize_editor)
        if self.history_search_open:
            self.call_after_refresh(self._reposition_history_popup)
        else:
            self.dismiss_completion()
        self._request_prompt_scroll()

    def on_mount(self) -> None:
        self._jobs_ready = anyio.Event()
        self.run_worker(self._background_jobs(), name="shell-jobs")
        if self._focus_on_mount:
            self.query_one(CommandInput).focus(scroll_visible=False)
        self._request_prompt_scroll()

    async def _background_jobs(self) -> None:
        async with self.session.background():
            self._jobs_ready.set()
            await anyio.sleep_forever()

    @on(CommandInput.Submitted)
    def submitted(self, event: CommandInput.Submitted) -> None:
        event.stop()
        if self._busy:
            return
        if not event.value.strip():
            self.dismiss_completion()
            event.input.value = ""
            self._history_index = len(self.session.history)
            self._draft = ""
            self._transcript().write(Text(f"{self.session.cwd} ❯", style="bold cyan"))
            self._request_prompt_scroll()
            return
        self._busy = True
        self.dismiss_completion()
        if self.prompt_position == "inline":
            self.query_one("#command-line").display = False
            cursor = self.query_one(RunningCursor)
            cursor.display = True
            cursor.focus(scroll_visible=False)
        else:
            event.input.read_only = True
        source = event.value
        event.input.value = ""
        prefix = f"{self.session.cwd} ❯ "
        transcript = self._transcript()
        if source.lstrip().startswith("?"):
            transcript.write(Text(prefix + "?", style="bold cyan"))
            question = source.lstrip()[1:].strip()
            if question:
                transcript.write(Markdown(question))
        else:
            transcript.write(command_echo(prefix, source, self.session))
        self.run_worker(
            self._execute(source), name="shell-command", exit_on_error=False
        )

    async def _execute(self, source: str) -> None:
        try:
            await self._jobs_ready.wait()
            width = max(1, self._transcript().scrollable_content_region.width)
            await self.session.execute(
                source, self.receive, output_width=width, is_terminal=True
            )
        finally:
            request, self._pending_view = self._pending_view, None
            self._busy = False
            self._restore_prompt()
        if request is not None and self.session.exit_status is None:
            try:
                async with request.open(self.app) as view:
                    await self._show_view(view)
            except Exception as error:
                self.session.last_status = 1
                await self.receive(Event("error", str(error)))
            finally:
                self._restore_prompt()
        if self.session.exit_status is not None:
            self.post_message(self.Exited(self, self.session.exit_status))

    def _restore_prompt(self) -> None:
        restore_focus = self.has_focus_within or self._restore_prompt_focus
        self._restore_prompt_focus = False
        if self.session.exit_status is None and self.is_attached and not self._pruning:
            self._history_index = len(self.session.history)
            self._draft = ""
            self.query_one("#prompt", Static).update(f"{self.session.cwd} ❯")
            self.query_one(RunningCursor).display = False
            self.query_one("#command-line").display = True
            self.query_one(CommandInput).read_only = False
            if restore_focus and (
                self._git_diff is None or self._git_diff.terminal_visible
            ):
                self.query_one(CommandInput).focus(scroll_visible=False)
            self._request_prompt_scroll()

    async def _show_view(self, view, *, take_output=None, inline=False) -> None:
        terminal = self.query_one("#shell-terminal")
        git_diff = self._git_diff
        owned_focus = self.has_focus_within
        self.dismiss_completion()
        try:
            with self.app.batch_update():
                if not inline:
                    terminal.display = False
                    terminal.disabled = True
                    if git_diff is not None:
                        git_diff.display = False
                self._active_view = view
                await (self.query_one(ShellScroll) if inline else self).mount(view)
                if (first_frame := getattr(view, "first_frame", None)) is not None:
                    # Keep the previous frame during a quick startup. A silent
                    # process still gets a visible, interactive pane promptly.
                    with anyio.move_on_after(0.1):
                        await first_frame.wait()
            if isinstance(view, Pager):
                async with anyio.create_task_group() as group:
                    group.start_soon(view.load)
                    await view.closed.wait()
                    group.cancel_scope.cancel()
                if view.error is not None:
                    raise view.error
            else:
                await view.closed.wait()
        finally:
            restore_focus = self.has_focus_within or (
                owned_focus and self.app.focused is None
            )
            if restore_focus:
                # Removing a focused view can otherwise move focus to an
                # unrelated widget while the prompt is still hidden.
                self.app.set_focus(None)
            with anyio.CancelScope(shield=True), self.app.batch_update():
                await view.remove()
                self._active_view = None
                terminal.disabled = False
                terminal.display = True
                if git_diff is not None:
                    git_diff.display = True
                if take_output is not None and self.is_attached and not self._pruning:
                    for line in take_output():
                        await self.receive(Event("output", line))
                    viewport = self.query_one(ShellScroll)
                    rows = viewport.transcript_rows()
                    prompt_rows = self.query_one("#command-line").styles.height.value
                    if self.prompt_position == "inline":
                        viewport.show_tail(rows + 1, self.content_size.height)
                    else:
                        viewport.show_tail(
                            rows,
                            self.content_size.height - int(prompt_rows),
                        )
                if restore_focus:
                    self._restore_prompt_focus = True
                    if not self._busy and self.is_attached and not self._pruning:
                        self.query_one(CommandInput).focus(scroll_visible=False)
                self._request_prompt_scroll()

    async def _open_git_diff(self, view: GitDiffView) -> None:
        visible = self._git_diff is not None and self._git_diff.terminal_visible
        if self._git_diff is not None:
            await self._close_git_diff()
        terminal = self.query_one("#shell-terminal")
        await self.mount(view)
        self._git_diff = view
        terminal.reparent(view.query_one("#git-diff-terminal"))
        view.show_terminal(visible)

    @on(GitDiffView.Closed)
    async def _close_git_diff(self) -> None:
        view = self._git_diff
        if view is not None:
            self._git_diff = None
            self.query_one("#shell-terminal").reparent(self)
            await view.remove()
            target = (
                self.query_one(RunningCursor)
                if self._busy and self.prompt_position == "inline"
                else self.query_one(CommandInput)
            )
            target.focus(scroll_visible=False)
            self._request_prompt_scroll()

    @on(GitDiffView.TerminalRequested)
    def _diff_terminal_requested(self, event: GitDiffView.TerminalRequested) -> None:
        view = self._git_diff
        if view is None:
            return
        visible = event.draft is not None or not view.terminal_visible
        view.show_terminal(visible)
        if event.draft is not None:
            editor = self.query_one(CommandInput)
            editor.value = event.draft
            editor.cursor_position = len(event.draft)
        if visible:
            target = (
                self.query_one(RunningCursor)
                if self._busy and self.prompt_position == "inline"
                else self.query_one(CommandInput)
            )
            target.focus(scroll_visible=False)
            self._request_prompt_scroll()

    async def _append_chat_delta(self, delta: str) -> None:
        self._chat_markdown += delta
        if self._chat_preview is None:
            viewport = self.query_one(ShellScroll)
            viewport.add_class("-chat-streaming")
            self._chat_preview = Transcript(wrap=True, markup=False, min_width=1)
            await viewport.mount(self._chat_preview, after=self._transcript())
            self._render_chat_preview()
        elif not self._chat_refresh_pending:
            self._chat_refresh_pending = True
            self.set_timer(1 / 30, self._render_chat_preview)

    def _render_chat_preview(self) -> None:
        self._chat_refresh_pending = False
        if self._chat_preview is not None:
            self._chat_preview.clear()
            self._chat_preview.write(Markdown(self._chat_markdown))

    async def _remove_chat_preview(self) -> str:
        preview, self._chat_preview = self._chat_preview, None
        markdown, self._chat_markdown = self._chat_markdown, ""
        if preview is not None:
            await preview.remove()
            self.query_one(ShellScroll).remove_class("-chat-streaming")
        return markdown

    async def receive(self, event: Event) -> None:
        if event.kind == "chat_delta":
            if self.is_attached and not self._pruning:
                await self._append_chat_delta(event.value)
            return
        self.output.append(event)
        if not self.is_attached or self._pruning:
            return
        if self._chat_preview is not None:
            if event.kind == "output" and isinstance(event.value, Markdown):
                await self._remove_chat_preview()
            elif event.kind == "status":
                partial = await self._remove_chat_preview()
                if partial.strip():
                    self._transcript().write(Markdown(partial))
        if event.kind == "view" and event.value.after_command:
            if self._pending_view is not None:
                raise ShellError("a view is already waiting to open")
            self._pending_view = event.value
            event.value.handled = True
            return
        transcript = self._transcript()
        if event.kind in {"edit", "page", "view"}:
            event.value.handled = True
            take_output = None
            inline = False
            async with AsyncExitStack() as stack:
                if event.kind == "view":
                    view = await stack.enter_async_context(event.value.open(self.app))
                    take_output = event.value.take_output
                    inline = event.value.inline
                elif event.kind == "edit":
                    view = FileEditor(self.session.filesystem, event.value.path)
                else:
                    request = event.value
                    view = request.view_factory() if request.view_factory else None
                    if view is None:
                        view = Pager(request)
                if isinstance(view, GitDiffView):
                    await self._open_git_diff(view)
                else:
                    await self._show_view(view, take_output=take_output, inline=inline)
        elif event.kind == "clear":
            await self._remove_chat_preview()
            viewport = self.query_one(ShellScroll)
            await viewport.query(".transcript-extra").remove()
            viewport.remove_class("-has-diffs")
            self._transcript().clear()
            self.output.clear()
        elif event.kind == "output" and isinstance(event.value, DiffOutput):
            patch = event.value
            try:
                diff = TranscriptDiff.from_unified_diff(
                    patch.patch,
                    split=True,
                    wrap=False,
                    annotations=False,
                    classes="transcript-extra",
                )
            except ValueError:
                transcript.write(Text(str(patch)))
            else:
                if patch.path:
                    diff.border_title = Text(patch.path)
                diff.styles.height = 3
                viewport = self.query_one(ShellScroll)
                follow = viewport._follow_prompt
                viewport.add_class("-has-diffs")
                await viewport.mount(
                    diff,
                    Transcript(
                        wrap=True,
                        markup=False,
                        max_lines=5000,
                        min_width=1,
                        classes="transcript-extra",
                    ),
                    after=transcript,
                )
                if follow:
                    self._request_prompt_scroll()
        else:
            if event.kind == "job":
                job = event.value
                transcript.write(Text(f"[{job.id}] {job.state}  {job.source}"))
            if event.kind in {"output", "error"}:
                if (
                    event.kind == "output"
                    and not isinstance(event.value, str)
                    and is_renderable(event.value)
                ):
                    transcript.write(event.value)
                else:
                    value = format_value(event.value)
                    style = "red" if event.kind == "error" else ""
                    # Measure terminal escapes as styling instead of visible cells.
                    text = (
                        Text.from_ansi(value, style=style)
                        if "\x1b" in value
                        else Text(value, style=style)
                    )
                    transcript.write(text)

    def action_cancel(self) -> None:
        self.cancel()

    def action_copy_selection(self) -> None:
        self.screen.action_copy_text()

    def cancel(self) -> None:
        if not self.session.cancel():
            if self.screen.get_selected_text():
                self.screen.action_copy_text()
            else:
                self.query_one(CommandInput).value = ""

    def search_history(self) -> None:
        editor = self.query_one(CommandInput)
        if not self.history_search_open:
            self.dismiss_completion()
            self.history_search_open = True
            self._search_draft = editor.value
            self._search_cursor = editor.cursor_position
            self._search_query = editor.value
            self._find_history_match()
        elif editor.value != self._search_query:
            self._search_query = editor.value
            self._find_history_match()
        else:
            self.move_history_search(1)

    def _find_history_match(self) -> None:
        if not self.history_search_open or not self.is_attached or self._pruning:
            return
        seen = set()
        self._search_matches = []
        history = self.session.history
        for index in range(len(history) - 1, -1, -1):
            command = history[index]
            if self._search_query in command and command not in seen:
                seen.add(command)
                self._search_matches.append(index)
        self._search_index = self._search_matches[0] if self._search_matches else None
        labels = [history[index].replace("\n", "\\n") for index in self._search_matches]
        self._show_candidates(labels or ["No matching history"])
        self.query_one(CompletionPopup).border_title = "History search"

    def _reposition_history_popup(self) -> None:
        """Move an existing search without replacing its selectable options."""
        if not self.history_search_open or not self.is_attached or self._pruning:
            return
        labels = [
            self.session.history[index].replace("\n", "\\n")
            for index in self._search_matches
        ]
        self._position_candidates(labels or ["No matching history"])

    def move_history_search(self, delta: int) -> None:
        if not self._search_matches:
            return
        menu = self.query_one(CompletionMenu)
        menu.highlighted = ((menu.highlighted or 0) + delta) % len(self._search_matches)
        self._search_index = self._search_matches[menu.highlighted]

    def finish_history_search(self, *, accept: bool) -> None:
        if accept and self._search_index is None:
            return
        editor = self.query_one(CommandInput)
        match = self._search_index
        self.history_search_open = False
        self.dismiss_completion()
        editor.value = self.session.history[match] if accept else self._search_draft
        editor.cursor_position = len(editor.value) if accept else self._search_cursor
        self._history_index = len(self.session.history)
        self._request_prompt_scroll()

    def history_move(self, delta: int) -> None:
        command_input = self.query_one(CommandInput)
        if self._history_index == len(self.session.history):
            self._draft = command_input.value
        self._history_index = max(
            0, min(len(self.session.history), self._history_index + delta)
        )
        command_input.value = (
            self._draft
            if self._history_index == len(self.session.history)
            else self.session.history[self._history_index]
        )
        command_input.cursor_position = len(command_input.value)

    async def complete(self) -> None:
        command_input = self.query_one(CommandInput)
        if self.completion_open:
            self.move_completion(1)
            return
        if command_input.cursor_position != len(command_input.value):
            return
        candidates = await self.session.complete(command_input.value)
        if len(candidates) == 1:
            command_input.value = candidates[0]
            command_input.cursor_position = len(command_input.value)
        elif candidates:
            shared = commonprefix(candidates)
            if shared.startswith(command_input.value) and len(shared) > len(
                command_input.value
            ):
                command_input.value = shared
                command_input.cursor_position = len(shared)
                return
            self._completions = candidates
            self._completion_source = command_input.value
            self._show_candidates(candidates)

    def _show_candidates(self, candidates: list[str]) -> None:
        menu = self.query_one(CompletionMenu)
        menu.clear_options()
        menu.add_options(Text(candidate) for candidate in candidates)
        popup = self.query_one(CompletionPopup)
        popup.border_title = ""
        self._position_candidates(candidates)
        popup.display = True
        popup.scroll_to(x=0, animate=False, force=True)
        menu.highlighted = 0

    def _position_candidates(self, candidates: list[str]) -> None:
        """Size and position a popup without changing options or selection."""
        command_input = self.query_one(CommandInput)
        menu = self.query_one(CompletionMenu)
        popup = self.query_one(CompletionPopup)
        cursor = command_input.cursor_screen_offset
        content_width = max(cell_len(candidate) for candidate in candidates) + 4
        width = min(self.screen.size.width, max(16, content_width + 2))
        popup.styles.width = width
        menu.styles.width = max(width - 2, content_width)
        height = min(10, len(candidates) + 2 + (content_width > width - 2))
        popup.styles.height = height
        y = cursor.y + 1
        if y + height > self.content_region.bottom:
            y = max(0, cursor.y - height)
        popup.styles.offset = (
            cursor.x - self.content_region.x,
            y - self.content_region.y,
        )

    @property
    def completion_open(self) -> bool:
        return bool(self._completions)

    def dismiss_completion(self) -> None:
        self._completions = []
        self._completion_source = None
        self.query_one(CompletionPopup).display = False

    def move_completion(self, delta: int) -> None:
        menu = self.query_one(CompletionMenu)
        menu.highlighted = ((menu.highlighted or 0) + delta) % len(self._completions)

    def accept_completion(self) -> None:
        menu = self.query_one(CompletionMenu)
        replacement = self._completions[menu.highlighted or 0]
        self.dismiss_completion()
        command_input = self.query_one(CommandInput)
        command_input.value = replacement
        command_input.cursor_position = len(replacement)

    @on(OptionList.OptionSelected)
    def completion_selected(self, event: OptionList.OptionSelected) -> None:
        if isinstance(event.option_list, CompletionMenu):
            event.stop()
            if self.history_search_open:
                if self._search_matches:
                    menu = self.query_one(CompletionMenu)
                    if not (
                        0 <= event.option_index < len(self._search_matches)
                        and menu.get_option_at_index(event.option_index) is event.option
                    ):
                        return
                    self._search_index = self._search_matches[event.option_index]
                    self.finish_history_search(accept=True)
            else:
                self.accept_completion()
            self.query_one(CommandInput).focus(scroll_visible=False)


class ShellFooter(Footer):
    """Keep host shortcuts separate when a pane supplies its own footer."""

    def compose(self) -> ComposeResult:
        focused = self.app.focused
        pane = (
            next((node for node in focused.ancestors if isinstance(node, Shell)), None)
            if focused is not None
            else None
        )
        local_footer = pane is not None and bool(pane.query(Footer))
        allowed = {
            key
            for key, active in self.screen.active_bindings.items()
            if not local_footer or active[0] is self.app or isinstance(active[0], Shell)
        }
        for widget in super().compose():
            if not isinstance(widget, FooterKey) or widget.key in allowed:
                yield widget


class ShellApp(App, inherit_bindings=False):
    TITLE = "Anyshell"
    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit"),
        Binding("alt+v", "split_pane('horizontal')", "Split right", priority=True),
        Binding("alt+h", "split_pane('vertical')", "Split below", priority=True),
        Binding("alt+right", "focus_pane('right')", "Focus pane", priority=True),
        Binding("alt+left", "focus_pane('left')", show=False, priority=True),
        Binding("alt+up", "focus_pane('up')", show=False, priority=True),
        Binding("alt+down", "focus_pane('down')", show=False, priority=True),
        Binding("alt+w", "close_pane", "Close pane", priority=True),
        Binding("alt+d", "toggle_dividers", "Dividers", priority=True),
        Binding("alt+o", "toggle_borders", "Borders", priority=True),
    ]

    def __init__(
        self,
        session: Session | None = None,
        *,
        prompt_position: Literal["inline", "bottom"] = "inline",
        **kwargs,
    ) -> None:
        if prompt_position not in {"inline", "bottom"}:
            raise ValueError("prompt_position must be 'inline' or 'bottom'")
        super().__init__(**kwargs)
        self.session = session if session is not None else Session()
        self.prompt_position = prompt_position

    def compose(self) -> ComposeResult:
        from .panes import ShellWorkspace

        yield ShellWorkspace(self.session, prompt_position=self.prompt_position)
        yield ShellFooter()

    async def action_split_pane(self, orientation: str) -> None:
        from .panes import ShellWorkspace

        await self.query_one(ShellWorkspace).split_active(orientation)

    def action_focus_pane(self, direction: str) -> None:
        from .panes import ShellWorkspace

        self.query_one(ShellWorkspace).focus_pane(direction)

    async def action_close_pane(self) -> None:
        from .panes import ShellWorkspace

        await self.query_one(ShellWorkspace).close_active()

    def action_toggle_dividers(self) -> None:
        from .panes import ShellWorkspace

        self.query_one(ShellWorkspace).toggle_dividers()

    def action_toggle_borders(self) -> None:
        from .panes import ShellWorkspace

        self.query_one(ShellWorkspace).toggle_borders()

    @on(Shell.Exited)
    async def shell_exited(self, event: Shell.Exited) -> None:
        from .panes import ShellWorkspace

        event.stop()
        workspace = self.query_one(ShellWorkspace)
        if event.shell not in workspace.panes:
            return
        if len(workspace.panes) == 1:
            self.exit(event.status)
        else:
            await workspace.close_pane(event.shell)
