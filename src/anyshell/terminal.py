"""A POSIX pseudoterminal hosted in an AnyShell pane."""

import errno
import fcntl
import os
import pty
import re
import signal
import struct
import sys
import termios
from contextlib import ExitStack, asynccontextmanager
from math import inf

import anyio
from anytext.strip import Strip
from anytext.visual import Visual, visualize
from anytext.widget import Widget
from ghostty import Terminal, ffi, lib
from ghostty.core import check, init_sized, read_buf
from rich.cells import cell_len
from rich.text import Text

# Acquire the controlling terminal in the child before replacing it with the
# executable. This also avoids running Python in a fork-time preexec callback.
_LAUNCH = """
import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
try:
    os.execv(sys.argv[1], sys.argv[1:])
except OSError as error:
    print(f"{sys.argv[1]}: {error.strerror}", file=sys.stderr)
    sys.exit(127 if isinstance(error, FileNotFoundError) else 126)
"""

_ARROWS = {"up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F"}
_KEYS = {
    "enter": b"\r",
    "escape": b"\x1b",
    "backspace": b"\x7f",
    "tab": b"\t",
    "shift+tab": b"\x1b[Z",
    "insert": b"\x1b[2~",
    "delete": b"\x1b[3~",
    "pageup": b"\x1b[5~",
    "pagedown": b"\x1b[6~",
    "ctrl+slash": b"\x1f",
    "ctrl+/": b"\x1f",
    "ctrl+underscore": b"\x1f",
}
_BLANK_CELLS = re.compile(r"(?:\x1b\[\d+X)?\x1b\[(\d*)C")


def _set_size(fd, columns, rows):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))


def _format_selection(terminal, selection, *, unwrap=False, trim=False):
    """Fetch styled terminal cells in one pass."""
    formatter = ffi.new("GhosttyFormatter*")
    check(
        lib.ghostty_formatter_terminal_new(ffi.NULL, formatter, terminal._t[0]),
        "create screen formatter",
    )
    try:
        for option, value in (
            (lib.GHOSTTY_FORMATTER_OPT_SELECTION, selection),
            (
                lib.GHOSTTY_FORMATTER_OPT_EMIT,
                ffi.new("GhosttyFormatterFormat*", lib.GHOSTTY_FORMATTER_FORMAT_VT),
            ),
            (lib.GHOSTTY_FORMATTER_OPT_TRIM, ffi.new("bool*", trim)),
            (lib.GHOSTTY_FORMATTER_OPT_UNWRAP, ffi.new("bool*", unwrap)),
            (lib.GHOSTTY_FORMATTER_OPT_EXTRAS, ffi.new("GhosttyFormatterExtras*", 0)),
        ):
            check(
                lib.ghostty_formatter_set(formatter[0], option, value), "format screen"
            )
        screen = read_buf(
            lambda buffer, length, size: lib.ghostty_formatter_format_buf(
                formatter[0], buffer, length, size
            )
        )
    finally:
        lib.ghostty_formatter_free(formatter[0])
    # Ghostty compresses blank runs as cursor advances, optionally preceded
    # by an erase in the current background. Rich only decodes the styling.
    screen = _BLANK_CELLS.sub(lambda match: " " * int(match[1] or "1"), screen).replace(
        "\r\n", "\n"
    )
    return Text.from_ansi(
        screen, no_wrap=not unwrap, overflow="crop" if not unwrap else None
    )


def _terminal_output(terminal):
    selection = init_sized("GhosttySelection")
    result = lib.ghostty_terminal_select_all(terminal._t[0], selection)
    if result == lib.GHOSTTY_NO_VALUE:
        return []
    check(result, "select terminal output")
    output = _format_selection(terminal, selection, unwrap=True, trim=True)
    return list(output.split("\n", allow_blank=True)) if output else []


class TerminalPane(Widget, can_focus=True):
    DEFAULT_CSS = """
    TerminalPane { width: 1fr; height: 1fr; overflow: hidden; }
    """

    def __init__(self, terminal, send, master):
        super().__init__()
        self.terminal = terminal
        self.send = send
        self.master = master
        self.ready = anyio.Event()
        self.closed = anyio.Event()
        self.first_frame = anyio.Event()
        self._shell = None
        self._output_rows = 1
        self._primary_screen = True
        self._prompt_visibility = []
        self._mouse_button = None

    def on_mount(self):
        from .frontend import Shell, ShellScroll, Transcript

        self._shell = self.query_ancestor(Shell)
        self._viewport = self._shell.query_one(ShellScroll)
        self._viewport.add_class("-live-terminal")
        self._shell_terminal = self._shell.query_one("#shell-terminal")
        self._transcript = self._viewport.query_one(Transcript)
        for selector in ("#command-line", "#running-cursor"):
            widget = self._shell_terminal.query_one(selector)
            self._prompt_visibility.append((widget, widget.display))
            widget.display = False
        self.styles.padding = self._transcript.styles.padding
        self.styles.height = 1
        self._resize_terminal()
        self._follow_terminal_output()
        self.focus(scroll_visible=False)

    def on_unmount(self):
        if self._shell is not None:
            self._viewport.remove_class("-live-terminal")
        for widget, display in self._prompt_visibility:
            widget.display = display

    def _switch_screen(self, primary):
        self._primary_screen = primary
        with self.app.batch_update():
            if primary:
                self._shell_terminal.display = True
                self.styles.padding = self._transcript.styles.padding
                self.reparent(self._viewport)
            else:
                self.reparent(self._shell)
                self._shell_terminal.display = False
                self.styles.padding = None
                self.styles.height = "1fr"
            self._resize_terminal()

    def feed(self, chunk):
        follow = self._viewport._follow_prompt
        self.terminal.feed(chunk)
        primary = self.terminal.get("active_screen", "int") == 0
        switched = primary != self._primary_screen
        if switched:
            self._switch_screen(primary)
        if primary:
            self._output_rows = self._scrollback_rows() + max(
                self.terminal.cursor[1] + 1,
                self.terminal.text().count("\n") + 1,
            )
            self.styles.height = self._output_rows
            if follow or switched:
                self._follow_terminal_output()
        self.refresh()
        if not self.first_frame.is_set() and self.terminal.text():
            self.first_frame.set()

    def _scrollback_rows(self):
        return self.terminal.get("scrollback_rows", "size_t")

    def on_resize(self):
        self._resize_terminal()

    def _resize_terminal(self):
        if self._shell is None:
            return
        columns, rows = self._shell.content_size
        if self._primary_screen:
            columns -= (
                self.styles.gutter.width + self._viewport.styles.scrollbar_size_vertical
            )
        if (
            columns > 0
            and rows > 0
            and (not self.ready.is_set() or self.terminal.size != (columns, rows))
        ):
            self.terminal.resize(columns, rows)
            _set_size(self.master, columns, rows)
            self.ready.set()
            self.refresh()

    def _follow_terminal_output(self):
        if self._primary_screen and self._shell is not None:
            self._viewport._follow_prompt = True
            self._viewport.show_tail(
                self._viewport.transcript_rows() + self._output_rows,
                self._shell.content_size.height,
            )

    def on_key(self, event):
        key = event.key
        data = _KEYS.get(key)
        if key in _ARROWS:
            prefix = "\x1bO" if self.terminal.mode(1) else "\x1b["
            data = (prefix + _ARROWS[key]).encode()
        elif key.startswith("ctrl+") and len(key) == 6 and "a" <= key[-1] <= "z":
            data = bytes([ord(key[-1]) - 96])
        elif key.startswith("alt+") and len(key) == 5:
            data = ("\x1b" + key[-1]).encode()
        elif data is None and event.character and event.is_printable:
            data = event.character.encode()
        if data is not None:
            event.stop()
            event.prevent_default()
            self._follow_terminal_output()
            self.send(data)

    def on_paste(self, event):
        event.stop()
        data = event.text.encode()
        if self.terminal.mode(2004):
            data = b"\x1b[200~" + data + b"\x1b[201~"
        self._follow_terminal_output()
        self.send(data)

    def _report_mouse(self, event, button, *, release=False):
        terminal = self.terminal
        columns, rows = terminal.size
        x = max(1, min(columns, event.screen_x - self.content_region.x + 1))
        scrollback = self._scrollback_rows() if self._primary_screen else 0
        y = max(1, min(rows, event.screen_y - self.content_region.y - scrollback + 1))
        modifiers = 4 * event.shift + 8 * event.meta + 16 * event.ctrl
        if terminal.mode(1006):
            suffix = "m" if release else "M"
            data = f"\x1b[<{button + modifiers};{x};{y}{suffix}".encode()
        elif x <= 223 and y <= 223:
            data = b"\x1b[M" + bytes(
                (32 + (3 if release else button) + modifiers, 32 + x, 32 + y)
            )
        else:
            return
        event.stop()
        event.prevent_default()
        self.send(data)

    def _tracks_mouse(self):
        return any(self.terminal.mode(mode) for mode in (1000, 1002, 1003))

    @property
    def allow_select(self) -> bool:
        # Anytext checks this before it dispatches the mouse press to the pane.
        return super().allow_select and not self._tracks_mouse()

    def on_mouse_down(self, event):
        if 1 <= event.button <= 3 and not event.meta and self._tracks_mouse():
            self._mouse_button = event.button - 1
            self.capture_mouse()
            self._report_mouse(event, self._mouse_button)

    def on_mouse_up(self, event):
        if self._mouse_button is not None and event.button == self._mouse_button + 1:
            button, self._mouse_button = self._mouse_button, None
            self.release_mouse()
            if self._tracks_mouse():
                self._report_mouse(event, button, release=True)

    def on_mouse_move(self, event):
        if self.terminal.mode(1003) or (
            self._mouse_button is not None and self.terminal.mode(1002)
        ):
            button = 3 if self._mouse_button is None else self._mouse_button
            self._report_mouse(event, 32 + button)

    def on_mouse_scroll_up(self, event):
        if self._tracks_mouse():
            self._report_mouse(event, 64)

    def on_mouse_scroll_down(self, event):
        if self._tracks_mouse():
            self._report_mouse(event, 65)

    def on_mouse_scroll_left(self, event):
        if self._tracks_mouse():
            self._report_mouse(event, 66)

    def on_mouse_scroll_right(self, event):
        if self._tracks_mouse():
            self._report_mouse(event, 67)

    def _render_rows(self, start_row, end_row):
        terminal = self.terminal
        columns, _ = terminal.size
        selection = init_sized("GhosttySelection")
        selection.start = terminal.ref(0, start_row, tag="screen")[0]
        selection.end = terminal.ref(columns - 1, end_row, tag="screen")[0]
        rendered = _format_selection(terminal, selection)
        scrollback = self._scrollback_rows()
        cursor_row = scrollback + terminal.cursor[1]
        if self.has_focus and terminal.mode(25) and start_row <= cursor_row <= end_row:
            x, y = terminal.cursor
            y += scrollback - start_row
            lines = rendered.plain.split("\n")
            if y >= len(lines):
                rendered.append("\n" * (y - len(lines) + 1))
                lines.extend([""] * (y - len(lines) + 1))
            line = lines[y]
            start = sum(len(line) + 1 for line in lines[:y])
            column = 0
            for index, character in enumerate(line):
                column += cell_len(character)
                if column > x:
                    rendered.stylize("reverse", start + index, start + index + 1)
                    break
            else:
                # The formatter can omit trailing blank cells, including the cursor.
                end = start + len(line)
                rendered = Text.assemble(
                    rendered[:end],
                    " " * (x - column),
                    (" ", "reverse"),
                    rendered[end:],
                    no_wrap=True,
                    overflow="crop",
                )
        return rendered

    def render(self):
        scrollback = self._scrollback_rows()
        return self._render_rows(scrollback, scrollback + self.terminal.size[1] - 1)

    def render_line(self, y):
        if not self._primary_screen:
            return super().render_line(y)
        columns, rows = self.terminal.size
        if y >= self._scrollback_rows() + rows:
            return Strip.blank(columns)
        line = self._render_rows(y, y)
        if self.text_selection is not None and (
            span := self.text_selection.get_span(y)
        ):
            start, end = span
            line.stylize(
                self.screen.get_component_rich_style("screen--selection"),
                start,
                len(line) if end == -1 else end,
            )
        strips = Visual.to_strips(
            self,
            visualize(self, line),
            columns,
            1,
            self.visual_style,
            apply_selection=False,
        )
        return (strips[0] if strips else Strip.blank(columns)).apply_offsets(0, y)

    def get_selection(self, selection):
        if not self._primary_screen:
            return super().get_selection(selection)
        end = (
            min(self._output_rows, self._scrollback_rows() + self.terminal.size[1]) - 1
        )
        return selection.extract(self._render_rows(0, end).plain), "\n"


class TerminalRun:
    def __init__(self, argv, cwd):
        self.argv = argv
        self.cwd = cwd
        self.status = 0
        self._output: list[Text] = []

    def take_output(self) -> list[Text]:
        output, self._output = self._output, []
        return output

    @asynccontextmanager
    async def open(self, app):
        with ExitStack() as stack:
            master, slave = pty.openpty()
            stack.callback(os.close, master)
            slave_fd = stack.enter_context(os.fdopen(slave, "rb", buffering=0))
            os.set_blocking(master, False)
            terminal = stack.enter_context(Terminal(cols=80, rows=24))
            outgoing, incoming = anyio.create_memory_object_stream[bytes](inf)
            async with outgoing, incoming, anyio.create_task_group() as group:
                terminal.on_reply(outgoing.send_nowait)
                pane = TerminalPane(terminal, outgoing.send_nowait, master)
                group.start_soon(self._run, pane, slave_fd, incoming)
                try:
                    yield pane
                finally:
                    group.cancel_scope.cancel()

    async def _run(self, pane, slave, incoming):
        await pane.ready.wait()
        process = await anyio.open_process(
            [sys.executable, "-c", _LAUNCH, *self.argv],
            cwd=self.cwd,
            env={**os.environ, "TERM": "xterm-256color"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        slave.close()
        try:
            async with anyio.create_task_group() as writers:
                writers.start_soon(self._write, pane.master, incoming)
                eof = False
                while not eof:
                    await anyio.wait_readable(pane.master)
                    chunks, eof = self._read_available(pane.master)
                    if chunks:
                        if eof:
                            # The transcript is the next paint. Keep the final
                            # bytes but skip repainting a pane about to close.
                            pane.terminal.feed(chunks)
                        else:
                            pane.feed(chunks)
                writers.cancel_scope.cancel()
            self.status = await process.wait()
            self._output = _terminal_output(pane.terminal)
        finally:
            with anyio.CancelScope(shield=True):
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                await process.aclose()
            pane.closed.set()
            pane.first_frame.set()

    @staticmethod
    def _read_available(master):
        chunks = []
        # Bound each batch so a chatty child cannot monopolize the event loop.
        for _ in range(4):
            try:
                chunk = os.read(master, 65536)
            except BlockingIOError:
                break
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                return b"".join(chunks), True
            chunks.append(chunk)
        return b"".join(chunks), False

    @staticmethod
    async def _write(master, incoming):
        async for data in incoming:
            pending = memoryview(data)
            while pending:
                await anyio.wait_writable(master)
                try:
                    sent = os.write(master, pending)
                except BlockingIOError:
                    continue
                except OSError as error:
                    if error.errno == errno.EIO:
                        return
                    raise
                pending = pending[sent:]
