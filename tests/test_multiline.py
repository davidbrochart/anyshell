"""Multiline command syntax and the growing interactive command editor."""

import anyio
import pytest
from anytext.scrollbar import ScrollBar
from rich.cells import cell_len

from anyshell import MemoryFileSystem, Session, ShellError
from anyshell.engine import is_complete, parse_commands
from anyshell.frontend import CommandInput, Shell, ShellApp, ShellScroll, Transcript
from anyshell.presentation import command_echo


async def execute(session, source):
    events = []

    async def emit(event):
        events.append(event)

    result = await session.execute(source, emit)
    return result, [event.value for event in events if event.kind == "output"]


def test_command_echo_highlights_mixed_python_and_shell():
    session = Session(MemoryFileSystem())
    prefix = "/ ❯ "
    source = "if True:\n    git log --oneline | head -n 2\n    print('done')"
    text = command_echo(prefix, source, session)
    padding = " " * cell_len(prefix)
    assert text.plain == prefix + source.replace("\n", "\n" + padding)
    styles = {text.plain[span.start : span.end]: span.style for span in text.spans}
    assert styles["if"] != styles["git"]
    assert styles["git"] == styles["head"] == "bold cyan"
    assert styles["log"] == "bold green"
    assert styles["--oneline"] == styles["-n"] == "bright_blue"
    assert styles["|"] == "bold yellow"


def test_multiline_parser_and_completeness():
    assert parse_commands("echo one\necho two") == [
        [["echo", "one"]],
        [["echo", "two"]],
    ]
    assert parse_commands("echo a\\\nb |\n cat") == [[["echo", "ab"], ["cat"]]]
    assert parse_commands("echo 'first\nsecond'") == [[["echo", "first\nsecond"]]]
    assert parse_commands('echo "ab\\\ncd"') == [[["echo", "abcd"]]]
    assert parse_commands("echo 'ab\\\ncd'") == [[["echo", "ab\\\ncd"]]]
    assert parse_commands("echo a\\|\necho b") == [[["echo", "a|"]], [["echo", "b"]]]
    for source in ("echo 'unfinished", 'echo "unfinished', "echo hi |", "echo hi\\"):
        assert not is_complete(source)
        with pytest.raises(ShellError):
            parse_commands(source)
    assert is_complete("echo hi\\\n")
    assert is_complete("echo 'finished'")
    assert is_complete("echo \\\\")


async def test_multiline_sequences_continuations_and_history():
    fs = MemoryFileSystem()
    fs.mkdir("/docs")
    session = Session(fs)
    source = 'cd docs\nwrite hello.txt \\\n "hello world"\ncat hello.txt |\n count\npwd'
    result, output = await execute(session, source)
    assert result.status == 0 and output == [1, "/docs"]
    assert fs.read_text("/docs/hello.txt") == "hello world\n"
    assert session.history == [source]
    result, output = await execute(session, "echo 'first\nsecond'\necho last")
    assert output == ["first\nsecond", "last"]
    assert result.status == 0
    result, output = await execute(session, "echo before\nsleep invalid")
    assert result.status == 1 and output == []  # Validate before executing.
    result, output = await execute(session, "cat missing\necho recovered")
    assert result.status == 0 and output == ["recovered"]
    assert (await execute(session, "echo hi\\\n"))[1] == ["hi"]


async def test_multiline_completion_context():
    session = Session(MemoryFileSystem({"file.txt": ""}))
    assert await session.complete("echo first\nec") == ["echo first\necho "]
    assert "echo first\nls " in await session.complete("echo first\n")
    assert await session.complete("ls \\\n --lo") == ["ls \\\n --long"]
    assert await session.complete("echo hi |\n co") == ["echo hi |\n count "]
    assert await session.complete("ls fi\\\nle") == []


@pytest.mark.parametrize("prompt_position", ["inline", "bottom"])
@pytest.mark.parametrize(
    "start,end,output",
    [
        ("echo 'first", "second'", "first\nsecond"),
        ("echo hi |", "cat", "hi"),
        ("echo one\\", "two", "onetwo"),
    ],
)
async def test_enter_continues_incomplete_command(prompt_position, start, end, output):
    session = Session()
    app = ShellApp(session, prompt_position=prompt_position)
    async with app.run_test() as pilot:
        editor = app.query_one(CommandInput)
        editor.value = start
        await pilot.press("enter")
        assert editor.value == start + "\n"
        assert not session.history
        with anyio.fail_after(5):
            while editor.size.height < 2:
                await anyio.sleep(0.01)
        assert editor.size.height >= 2
        editor.value += end
        await pilot.press("enter")
        with anyio.fail_after(5):
            while app.query_one(Shell)._busy:
                await anyio.sleep(0.01)
        shell = app.query_one(Shell)
        assert [e.value for e in shell.output if e.kind == "output"] == [output]
        assert session.history == [start + "\n" + end]
        assert editor.value == ""
        # Command completion precedes the layout pass that shrinks the input.
        with anyio.fail_after(5):
            while editor.size.height != 1:
                await anyio.sleep(0.01)
        assert editor.size.height == 1
        await pilot.press("up")
        assert editor.value == session.history[0]
        await pilot.press("ctrl+down")
        assert editor.value == ""


@pytest.mark.parametrize("prompt_position", ["inline", "bottom"])
async def test_shift_enter_sequences_cursor_navigation_and_cancel(prompt_position):
    app = ShellApp(prompt_position=prompt_position)
    async with app.run_test() as pilot:
        editor = app.query_one(CommandInput)
        editor.value = "echo first"
        await pilot.press("shift+enter")
        assert editor.value == "echo first\n"
        editor.value += "echo second"
        await pilot.press("up")
        assert editor.cursor_location[0] == 0
        await pilot.press("down")
        assert editor.cursor_location[0] == 1
        await pilot.press("enter")
        with anyio.fail_after(5):
            while app.query_one(Shell)._busy:
                await anyio.sleep(0.01)
        assert [e.value for e in app.query_one(Shell).output if e.kind == "output"] == [
            "first",
            "second",
        ]
        editor.value = "echo 'unfinished"
        await pilot.press("enter", "ctrl+c")
        assert editor.value == ""


def test_semicolon_parser_and_literals():
    assert parse_commands("sleep 1; sleep 1;") == [[["sleep", "1"]], [["sleep", "1"]]]
    assert is_complete("sleep 1;")
    assert parse_commands("echo 'a;b'; echo \"c;d\"; echo e\\;f") == [
        [["echo", "a;b"]],
        [["echo", "c;d"]],
        [["echo", "e;f"]],
    ]
    assert parse_commands("echo a | cat;\necho b & echo c") == [
        [["echo", "a"], ["cat"]],
        [["echo", "b"]],
        [["echo", "c"]],
    ]
    for source in (
        ";",
        "; echo a",
        "echo a;;echo b",
        "echo a |; echo b",
        "echo a &; echo b",
    ):
        with pytest.raises(ShellError):
            parse_commands(source)


async def test_semicolon_sequences_status_validation_and_completion():
    session = Session()
    result, output = await execute(session, "echo first; sleep 0.01; echo last;")
    assert result.status == 0 and output == ["first", "last"]
    assert session.history == ["echo first; sleep 0.01; echo last;"]
    result, output = await execute(session, "cat missing; echo recovered")
    assert result.status == 0 and output == ["recovered"]
    result, output = await execute(session, "echo before; sleep invalid")
    assert result.status == 1 and output == []
    assert await session.complete("sleep 1; ec") == ["sleep 1; echo "]
    assert await session.complete("echo first;") == [
        "echo first;" + name + " " for name in sorted(session.commands)
    ]


async def test_semicolon_cancellation_stops_remaining_commands():
    session = Session()
    events = []

    async def emit(event):
        events.append(event)

    async with anyio.create_task_group() as group:
        group.start_soon(session.execute, "sleep 30; echo should-not-run", emit)
        with anyio.fail_after(3):
            while not session.running:
                await anyio.lowlevel.checkpoint()
            session.cancel()
    assert session.last_status == 130
    assert not [event for event in events if event.kind == "output"]


@pytest.mark.parametrize("prompt_position", ["inline", "bottom"])
@pytest.mark.parametrize("scrollback", [False, True])
async def test_block_continuation_keeps_header_visible_in_every_frame(
    monkeypatch, prompt_position, scrollback
):
    frames = []
    original = CommandInput.render_lines

    def render_lines(editor, crop):
        strips = original(editor, crop)
        if editor.value == "if True:\n    ":
            frames.append((editor.size.height, editor.scroll_y))
        return strips

    monkeypatch.setattr(CommandInput, "render_lines", render_lines)
    session = Session()
    app = ShellApp(session, prompt_position=prompt_position)
    async with app.run_test(size=(60, 12)) as pilot:
        editor = app.query_one(CommandInput)
        if scrollback:
            editor.value = "for i in range(40): echo {i}"
            await pilot.press("enter")
            with anyio.fail_after(5):
                while app.query_one(Shell)._busy:
                    await anyio.sleep(0.01)
        editor.value = "if True:"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert editor.value == "if True:\n    "
        assert frames
        assert all(height == 2 and scroll_y == 0 for height, scroll_y in frames)
        assert editor.has_focus
        assert not session.running


@pytest.mark.parametrize("prompt_position", ["inline", "bottom"])
async def test_growing_editor_does_not_paint_scrollbar(monkeypatch, prompt_position):
    scrollbar_frames = []
    original = ScrollBar.render_lines

    def render_lines(scrollbar, crop):
        if isinstance(scrollbar.parent, CommandInput) and crop.width:
            scrollbar_frames.append(crop)
        return original(scrollbar, crop)

    monkeypatch.setattr(ScrollBar, "render_lines", render_lines)
    app = ShellApp(prompt_position=prompt_position)
    async with app.run_test(size=(60, 20)) as pilot:
        editor = app.query_one(CommandInput)
        editor.value = "if True:"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert not scrollbar_frames

        # Both layouts must allow cursor navigation through the entire draft.
        for _ in range(10):
            await pilot.press("shift+enter")
        await pilot.pause()
        assert editor.size.height == (12 if prompt_position == "inline" else 8)
        assert (editor.scroll_y > 0) == (prompt_position == "bottom")
        await pilot.press(*(["up"] * 11))
        await pilot.pause()
        assert editor.cursor_location[0] == 0
        assert editor.scroll_y == 0
        assert not scrollbar_frames


@pytest.mark.parametrize("line", ["? draft line", "echo draft line"])
async def test_inline_multiline_draft_scrolls_with_shell(line):
    app = ShellApp(prompt_position="inline")
    async with app.run_test(size=(60, 16)) as pilot:
        editor = app.query_one(CommandInput)
        viewport = app.query_one(ShellScroll)

        async def wait_for_cursor(row):
            with anyio.fail_after(5):
                while True:
                    region = viewport.scrollable_content_region
                    if (
                        editor.size.height == 22
                        and editor.cursor_location[0] == row
                        and region.y <= editor.cursor_screen_offset.y < region.bottom
                        and (row == 0 or viewport.scroll_y > 0)
                    ):
                        return
                    await pilot.pause()

        editor.value = "\n".join([line] * 22)
        await wait_for_cursor(21)
        assert editor.scroll_y == 0

        for key, row in (("up", 0), ("down", 21)):
            await pilot.press(*([key] * 21))
            await wait_for_cursor(row)
            assert editor.scroll_y == 0


@pytest.mark.parametrize("prompt_position", ["inline", "bottom"])
@pytest.mark.parametrize("cwd", ["/", "/目录"])
async def test_submitted_block_keeps_indentation_relative_to_prompt(
    prompt_position, cwd
):
    fs = MemoryFileSystem()
    if cwd != "/":
        fs.mkdir(cwd)
    session = Session(fs)
    session.cwd = cwd
    app = ShellApp(session, prompt_position=prompt_position)
    source = "if True:\n    if True:\n        echo hello"
    async with app.run_test(size=(80, 20)) as pilot:
        editor = app.query_one(CommandInput)
        editor.value = source
        await pilot.press("ctrl+enter")
        with anyio.fail_after(5):
            while app.query_one(Shell)._busy:
                await anyio.sleep(0.01)
        await pilot.pause()
        prefix = f"{cwd} ❯ "
        padding = " " * cell_len(prefix)
        lines = [line.text.rstrip() for line in app.query_one(Transcript).lines]
        assert lines[:3] == [
            prefix + "if True:",
            padding + "    if True:",
            padding + "        echo hello",
        ]
        assert session.history == [source]
