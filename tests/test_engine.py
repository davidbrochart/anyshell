import sys
from pathlib import Path
from shlex import quote

import anyio
import pytest
from rich.text import Text

from anyshell import Command, LocalFileSystem, MemoryFileSystem, Session, ShellError
from anyshell.engine import parse_pipeline


async def execute(session, source):
    events = []

    async def emit(event):
        events.append(event)

    result = await session.execute(source, emit)
    return result, [e.value for e in events if e.kind == "output"], events


async def test_history_lists_numbered_session_entries():
    session = Session()
    session.history.extend(["echo previous", "? question\nwith context"])

    async with session.background():
        result, output, _ = await execute(session, "history | cat")
        assert result.status == 0
        assert output == [
            "    1  echo previous",
            "    2  ? question\nwith context",
            "    3  history | cat",
        ]
        result, output, _ = await execute(session, "history 2")
        assert result.status == 0
        assert output == ["    3  history | cat", "    4  history 2"]
        result, output, _ = await execute(session, "history 0")
        assert result.status == 0
        assert output == []


async def test_external_commands_use_session_directory_and_pipeline(
    tmp_path, monkeypatch
):
    session = Session(LocalFileSystem(tmp_path), allow_external=True)
    (tmp_path / "sub").mkdir()
    python = quote(sys.executable)
    script = quote(
        "import pathlib, sys; "
        "print(pathlib.Path.cwd().name, sys.stdin.readline().strip()); "
        "print(sys.argv[1]); print('diagnostic', file=sys.stderr); sys.exit(7)"
    )
    result, output, events = await execute(
        session, f"cd sub; echo hello | !{python} -c {script} 'two words' > out"
    )
    assert result.status == 7
    assert not output
    assert (tmp_path / "sub" / "out").read_text().splitlines() == [
        "sub hello",
        "two words",
    ]
    assert [event.value for event in events if event.kind == "error"] == ["diagnostic"]

    executable = Path(sys.executable)
    monkeypatch.setenv("PATH", str(executable.parent))
    result, output, _ = await execute(
        session, f"{quote(executable.name)} -c {quote('print(123)')} | count"
    )
    assert result.status == 0
    assert output == [1]
    result, output, _ = await execute(session, f"{quote(executable.name)} --help")
    assert result.status == 0
    assert any("usage:" in line for line in output)

    result, output, _ = await execute(session, f"{quote(executable.name)} | count")
    assert result.status == 0
    assert output == [0]

    session.register(Command(executable.name, "Test command", lambda: "built-in"))
    result, output, _ = await execute(session, quote(executable.name))
    assert result.status == 0
    assert output == ["built-in"]
    result, output, _ = await execute(session, f"!{quote(executable.name)} --help")
    assert result.status == 0
    assert any("usage:" in line for line in output)

    result, _, _ = await execute(session, "anyshell-missing-executable")
    assert result.status == 127
    disabled = Session(LocalFileSystem(tmp_path))
    result, _, _ = await execute(disabled, f"{python} -c {quote('print(123)')}")
    assert result.status == 1


async def test_cancel_external_command(tmp_path):
    session = Session(LocalFileSystem(tmp_path), allow_external=True)
    ready = anyio.Event()
    script = quote("import time; print('ready', flush=True); time.sleep(60)")

    async def emit(event):
        if event.kind == "output" and event.value == "ready":
            ready.set()

    async def run():
        result = await session.execute(f"{quote(sys.executable)} -c {script}", emit)
        assert result.cancelled and result.status == 130

    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(run)
            await ready.wait()
            assert session.cancel()


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX PTY")
@pytest.mark.parametrize("prompt_position", ["inline", "bottom"])
@pytest.mark.parametrize("output_count", [2, 50])
async def test_standalone_external_command_uses_pane_terminal(
    tmp_path, prompt_position, output_count
):
    pytest.importorskip("ghostty")
    from anyshell.frontend import CommandInput, ShellApp, ShellScroll
    from anyshell.terminal import TerminalPane

    session = Session(LocalFileSystem(tmp_path), allow_external=True)
    app = ShellApp(session, prompt_position=prompt_position)
    script = quote(
        "import os; "
        "print('\\x1b[31mterminal:\\x1b[0m', all(os.isatty(fd) for fd in range(3)), flush=True); "
        "value = input(); "
        "print('\\x1b[?1049hfull screen', flush=True); input(); "
        "print('size:', *os.get_terminal_size(), flush=True); input(); "
        "print('\\x1b[?1049l' + '\\n'.join('output %d' % i for i in range("
        f"{output_count}))); "
        "print('received:', value, flush=True); input()"
    )
    async with app.run_test(size=(80, 20)) as pilot:
        prompt = app.query_one(CommandInput)
        viewport = app.query_one(ShellScroll)
        scrollbar = viewport.vertical_scrollbar
        if output_count == 50:
            (tmp_path / "history.txt").write_text(
                "oldest-history\n" + "older-history\n" * 50 + "prior-history\n"
            )
            prompt.value = "cat history.txt"
        else:
            prompt.value = "echo prior-history"
        await pilot.press("enter")
        with anyio.fail_after(10):
            while not prompt.has_focus or prompt.shell._busy:
                await anyio.sleep(0.01)
        prompt.value = f"!{quote(sys.executable)} -c {script}"
        await pilot.press("enter")
        with anyio.fail_after(10):
            while (
                not app.query(TerminalPane)
                or "terminal: True" not in app.query_one(TerminalPane).terminal.text()
            ):
                await anyio.sleep(0.01)
            pane = app.query_one(TerminalPane)
            frame = pane.render()
            assert "terminal: True" in frame.plain
            assert any(
                frame.plain[span.start : span.end] == "terminal:"
                for span in frame.spans
            )
            history = app.query_one("#shell-terminal")
            assert history.display and history.region.height > 0
            assert pane.parent is viewport
            above_pane = app.screen._compositor.render_strips()[: pane.region.y]
            while not any("prior-history" in strip.text for strip in above_pane):
                await anyio.sleep(0.01)
                above_pane = app.screen._compositor.render_strips()[: pane.region.y]
            assert all("oldest-history" not in strip.text for strip in above_pane)
            await pilot.press("y", "enter")
            while history.display or "full screen" not in pane.terminal.text():
                await anyio.sleep(0.01)
            await pilot.pause()
            await pilot.press("enter")
            expected_size = f"size: {pane.region.width} {pane.region.height}"
            while expected_size not in pane.terminal.text():
                await anyio.sleep(0.01)
            await pilot.press("enter")
            while "received: y" not in pane.terminal.text():
                await anyio.sleep(0.01)
            await pilot.pause()
            if output_count == 50:
                assert pane.terminal.size[1] == prompt.shell.content_size.height
                assert history.display and pane.parent is viewport
            else:
                assert history.display
            frame = [strip.text for strip in app.screen._compositor.render_strips()]
            live_y, live_row = next(
                (y, row) for y, row in enumerate(frame) if "received: y" in row
            )
            live_column = live_row.index("received: y")
            if output_count == 50:
                assert viewport.vertical_scrollbar is scrollbar
                bottom = scrollbar.position
                assert bottom > 0
                thumb = (0, scrollbar.region.height - 1)
                await pilot.mouse_down(scrollbar, offset=thumb)
                await pilot.hover(scrollbar, offset=(0, 0))
                await pilot.mouse_up(scrollbar, offset=(0, 0))
                await pilot.pause()
                assert scrollbar.position < bottom
                top_frame = app.screen._compositor.render_strips()
                assert any("oldest-history" in strip.text for strip in top_frame)
                assert all("received: y" not in strip.text for strip in top_frame)
                await pilot.press("space", "backspace")
                assert viewport.is_vertical_scroll_end
            await pilot.press("enter")
            while not prompt.has_focus or prompt.shell._busy:
                await anyio.sleep(0.01)
            await pilot.pause()
            final_frame = [
                strip.text for strip in app.screen._compositor.render_strips()
            ]
            matches = [
                (y, row) for y, row in enumerate(final_frame) if "received: y" in row
            ]
            assert matches, (viewport.scroll_y, viewport.max_scroll_y, final_frame)
            final_y, final_row = matches[0]
            assert final_row.index("received: y") == live_column
            if output_count == 2:
                assert final_y == live_y
        shell = prompt.shell
        output = [
            event.value
            for event in shell.output
            if event.kind == "output" and isinstance(event.value, Text)
        ]
        assert any(line.plain == "received: y" for line in output)
        assert any(line.plain == "output 0" for line in output)
        assert any(line.plain == f"output {output_count - 1}" for line in output)
        styled_line = next(line for line in output if line.plain == "terminal: True")
        assert [
            (span.start, span.end, str(span.style)) for span in styled_line.spans
        ] == [(0, 9, "color(1)")]


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX PTY")
async def test_python_prompt_follows_repeated_output(tmp_path, monkeypatch):
    pytest.importorskip("ghostty")
    from anyshell.frontend import CommandInput, ShellApp, ShellScroll
    from anyshell.terminal import TerminalPane

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHON_HISTORY", str(tmp_path / "python_history"))
    session = Session(LocalFileSystem(tmp_path), allow_external=True)
    app = ShellApp(session)
    async with app.run_test(size=(80, 20)) as pilot:
        prompt = app.query_one(CommandInput)
        prompt.value = f"!{quote(sys.executable)} -q"
        await pilot.press("enter")
        with anyio.fail_after(10):
            while (
                not app.query(TerminalPane)
                or ">>>" not in app.query_one(TerminalPane).terminal.text()
            ):
                await anyio.sleep(0.01)
            pane = app.query_one(TerminalPane)
            viewport = app.query_one(ShellScroll)
            for _ in range(2):
                old_end = viewport.max_scroll_y
                await pilot.press(*"print('line\\n'*50)", "enter")
                while (
                    viewport.max_scroll_y <= old_end
                    or not pane.terminal.text().endswith(">>>")
                ):
                    await anyio.sleep(0.01)
                await pilot.pause()
                assert pane.has_focus and viewport.is_vertical_scroll_end
                assert any(
                    strip.text.strip() == ">>>"
                    for strip in app.screen._compositor.render_strips()
                )
            await pilot.press("ctrl+d")
            while not prompt.has_focus or prompt.shell._busy:
                await anyio.sleep(0.01)


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="POSIX PTY")
def test_terminal_frame_preserves_cursor_gaps_and_backgrounds():
    ghostty = pytest.importorskip("ghostty")
    from anyshell.terminal import TerminalPane

    with ghostty.Terminal(cols=20, rows=3) as terminal:
        terminal.feed(b"a\x1b[3Cb\x1b[44m\x1b[4X\x1b[4Cc")
        pane = TerminalPane(terminal, None, None)
        frame = pane.render()
        assert frame.plain.split("\n")[0] == "a   b    c"
        assert any(
            span.start <= 5 and span.end >= 10 and span.style.bgcolor is not None
            for span in frame.spans
        )
        assert pane.allow_select
        terminal.feed(b"\x1b[?1002h")
        assert not pane.allow_select
        terminal.feed(b"\x1b[?1002l")
        assert pane.allow_select


@pytest.fixture(params=["memory", "local"])
def filesystem(request, tmp_path):
    if request.param == "memory":
        return MemoryFileSystem(
            {"notes.txt": "zebra\napple\napricot\n", "docs/hello.txt": "hello\n"}
        )
    (tmp_path / "notes.txt").write_text("zebra\napple\napricot\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/hello.txt").write_text("hello\n")
    return LocalFileSystem(tmp_path)


async def test_text_and_structured_pipelines(filesystem):
    session = Session(filesystem)
    result, values, _ = await execute(session, "cat notes.txt | grep '^a' | sort")
    assert result.status == 0
    assert values == ["apple", "apricot"]
    _, values, _ = await execute(session, "ls | where type file | select name | sort")
    assert values == ["notes.txt"]
    _, values, _ = await execute(session, "cat notes.txt | count")
    assert values == [3]


async def test_rg_searches_files_and_stdin(filesystem):
    filesystem.write_text("/.gitignore", "*.skip\n")
    filesystem.write_text("/docs/ignored.skip", "HELLO\n")
    filesystem.write_text("/docs/.hidden", "HELLO\n")
    session = Session(filesystem)

    result, values, _ = await execute(session, "rg -i -n HELLO")
    assert result.status == 0
    assert values == ["docs/hello.txt:1:hello"]

    result, values, _ = await execute(session, "rg --hidden --no-ignore -i hello docs")
    assert result.status == 0
    assert values == [
        "docs/.hidden:HELLO",
        "docs/hello.txt:hello",
        "docs/ignored.skip:HELLO",
    ]

    result, values, _ = await execute(session, "echo 'a.b' | rg -F -n 'a.b'")
    assert result.status == 0
    assert values == ["1:a.b"]

    result, values, _ = await execute(session, "rg '^a' < notes.txt")
    assert result.status == 0
    assert values == ["apple", "apricot"]

    result, values, _ = await execute(session, "echo missing | rg hello")
    assert result.status == 1
    assert values == []


async def test_navigation_and_mutation(filesystem):
    session = Session(filesystem)
    original_cwd = Path.cwd()
    assert (await execute(session, "cd docs"))[0].status == 0
    assert session.cwd == "/docs"
    assert Path.cwd() == original_cwd
    assert (await execute(session, "pwd"))[1] == ["/docs"]
    assert (await execute(session, "write greeting.txt 'hello world'"))[0].status == 0
    assert (await execute(session, "cat greeting.txt"))[1] == ["hello world"]
    await execute(session, "rm greeting.txt")
    assert (await execute(session, "cat greeting.txt"))[0].status == 1
    await execute(session, "mkdir nested")
    assert filesystem.is_dir("/docs/nested")
    result, _, events = await execute(session, "rm nested")
    assert result.status == 1
    assert [event.value for event in events if event.kind == "error"] == [
        "rm: 'nested' is a directory; use rmdir to remove an empty directory"
    ]
    assert filesystem.is_dir("/docs/nested")
    assert (await execute(session, "rm /docs"))[0].status == 1
    assert filesystem.is_dir("/docs")
    assert (await execute(session, "rmdir nested"))[0].status == 0
    assert not filesystem.is_dir("/docs/nested")
    await execute(session, "cd /")
    assert session.cwd == "/"


async def test_errors_and_recovery(filesystem):
    session = Session(filesystem)
    for command in (
        "missing",
        "echo a |",
        "cat absent | count",
        "cd absent",
        "echo a | cd docs",
        "grep '['",
    ):
        result, _, events = await execute(session, command)
        assert result.status == 1
        assert any(event.kind == "error" for event in events)
        assert not session.running
    assert (await execute(session, "echo recovered"))[1] == ["recovered"]


async def test_completion_and_history(filesystem):
    session = Session(filesystem)
    assert await session.complete("ec") == ["echo "]
    assert await session.complete("cat not") == ["cat notes.txt"]
    assert await session.complete("cd do") == ["cd docs/"]
    assert await session.complete("cd ") == ["cd docs/"]
    assert await session.complete("cd not") == []
    assert await session.complete("cd docs/") == []
    assert await session.complete("cat docs/") == ["cat docs/hello.txt"]
    filesystem.mkdir("/docs/nested")
    assert await session.complete("cd docs/") == ["cd docs/nested/"]
    await execute(session, "cd docs")
    assert await session.complete("cd ") == ["cd nested/"]
    assert await session.complete("cd /not") == []
    await execute(session, "cd /")
    session.history.clear()
    assert await session.complete("cat notes.txt | co") == ["cat notes.txt | count "]
    await execute(session, "echo first")
    await execute(session, "echo first")
    await execute(session, "pwd")
    assert session.history == ["echo first", "pwd"]


async def test_cancel_busy_and_custom_commands():
    session = Session()
    started = anyio.Event()
    finished = anyio.Event()
    events = []
    results = []

    async def hold(*, ctx, stdin, stdout):
        started.set()
        await anyio.sleep_forever()

    async def emit(event):
        events.append(event)

    async def run():
        results.append(await session.execute("hold | count", emit))
        finished.set()

    session.register(Command("hold", "A cancellable Python command", hold))
    async with anyio.create_task_group() as group:
        group.start_soon(run)
        with anyio.fail_after(3):
            await started.wait()
            with pytest.raises(ShellError, match="already running"):
                await session.execute("echo overlap", emit)
            assert session.cancel()
            await finished.wait()
    assert results[0].cancelled
    assert results[0].status == 130
    assert not session.running
    assert (await execute(session, "echo after"))[1] == ["after"]


async def test_stream_backpressure_and_early_consumer():
    session = Session()
    sent = []

    async def produce(*, ctx, stdin, stdout):
        for number in range(1000):
            await stdout.send(number)
            sent.append(number)

    async def take_one(*, ctx, stdin, stdout):
        await stdout.send(await stdin.receive())

    session.register(Command("produce", "Produce values", produce))
    session.register(Command("one", "Take a value", take_one))
    with anyio.fail_after(3):
        result, values, _ = await execute(session, "produce | one")
    assert result.status == 0
    assert values == [0]
    assert len(sent) < 1000


async def test_engine_does_not_import_anytext_or_use_workers(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("Engine attempted to start a thread")

    monkeypatch.setattr(anyio.to_thread, "run_sync", forbidden)
    before = set(sys.modules)
    assert (await execute(Session(), "echo browser | cat | count"))[1] == [1]
    assert not any(name.startswith("anytext") for name in set(sys.modules) - before)


def test_quoting_and_parser_errors():
    assert parse_pipeline("echo 'a|b' | grep 'a|b'") == [
        ["echo", "a|b"],
        ["grep", "a|b"],
    ]
    assert parse_pipeline(r"echo a\|b") == [["echo", "a|b"]]
    with pytest.raises(ShellError):
        parse_pipeline("echo 'unfinished")
    with pytest.raises(ShellError):
        parse_pipeline("echo a || cat")


def test_local_filesystem_workspace_boundary(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    fs = LocalFileSystem(root)
    with pytest.raises(PermissionError):
        fs.write_text("/../outside", "no")
    with pytest.raises(PermissionError):
        fs.remove("/")
    assert not (tmp_path / "outside").exists()


async def test_session_stays_busy_until_status_delivery_finishes():
    session = Session()
    blocked = anyio.Event()
    finish = anyio.Event()

    async def emit(event):
        if event.kind == "status":
            blocked.set()
            await finish.wait()

    async with anyio.create_task_group() as group:
        group.start_soon(session.execute, "echo first", emit)
        with anyio.fail_after(3):
            await blocked.wait()
            assert session.running
            with pytest.raises(ShellError):
                await session.execute("echo second", emit)
            finish.set()
    assert not session.running


async def test_newline_behavior_matches_filesystems(filesystem):
    filesystem.write_text("/unicode.txt", "a\r\nb\rc\nd\u2028e\n")
    assert list(filesystem.read_lines("/unicode.txt")) == ["a", "b", "c", "d\u2028e"]


def test_remove_symlink_preserves_target(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("keep")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are unavailable")
    LocalFileSystem(tmp_path).remove("/link.txt")
    assert target.read_text() == "keep"
    assert not link.exists()


def test_engine_import_is_independent():
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import anyshell; assert 'anytext' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_headless_cli(backend, tmp_path):
    import subprocess

    (tmp_path / "input.txt").write_text("hello\nworld\n")
    command = [sys.executable, "-m", "anyshell", "--backend", backend, "-c"]
    result = subprocess.run(
        command + ["cat input.txt | count"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "2\n"
    result = subprocess.run(
        command + ["not-a-command"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 127
    assert "command not found" in result.stderr


def test_headless_listing_is_readable(tmp_path):
    import subprocess

    (tmp_path / "file.txt").write_text("data")
    (tmp_path / "folder").mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "anyshell", "--root", str(tmp_path), "-c", "ls"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["file.txt", "folder/"]


async def test_touch_and_rmdir(filesystem):
    session = Session(filesystem)
    result, _, _ = await execute(session, "touch new.txt another.txt")
    assert result.status == 0
    assert list(filesystem.read_lines("/new.txt")) == []
    assert filesystem.stat("/another.txt")["size"] == 0
    if isinstance(filesystem, MemoryFileSystem):
        filesystem._modified["/notes.txt"] = 1.0
    else:
        import os

        os.utime(filesystem.root / "notes.txt", (1, 1))
    before = filesystem.stat("/notes.txt")["modified"]
    assert (await execute(session, "touch notes.txt docs"))[0].status == 0
    assert list(filesystem.read_lines("/notes.txt")) == ["zebra", "apple", "apricot"]
    assert filesystem.stat("/notes.txt")["modified"] > before
    assert filesystem.is_dir("/docs")
    assert (await execute(session, "touch missing/child.txt"))[0].status == 1
    assert (await execute(session, "rmdir new.txt"))[0].status == 1
    assert list(filesystem.read_lines("/new.txt")) == []
    assert (await execute(session, "rmdir docs"))[0].status == 1
    assert filesystem.is_dir("/docs")
    for path in ("/", "missing"):
        assert (await execute(session, f"rmdir {path}"))[0].status == 1
    await execute(session, "mkdir empty")
    await execute(session, "mkdir other")
    assert await session.complete("rmdir ") == [
        "rmdir docs/",
        "rmdir empty/",
        "rmdir other/",
    ]
    assert (await execute(session, "rmdir empty other"))[0].status == 0
    assert not filesystem.is_dir("/empty")
    assert not filesystem.is_dir("/other")
    await execute(session, "cd docs")
    assert (await execute(session, "touch relative.txt"))[0].status == 0
    assert filesystem.stat("/docs/relative.txt")["size"] == 0
    for command in ("touch", "rmdir"):
        assert (await execute(session, command))[0].status == 1
        assert (await execute(session, f"{command} unused | count"))[0].status == 1


def test_local_rmdir_rejects_directory_symlink(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(NotADirectoryError):
        LocalFileSystem(tmp_path).rmdir("/link")
    assert target.is_dir() and link.is_symlink()


async def test_mkdir_reports_existing_path_type(filesystem):
    session = Session(filesystem)
    for path, kind in (("docs", "directory"), ("notes.txt", "file")):
        result, _, events = await execute(session, f"mkdir {path}")
        assert result.status == 1
        assert [event.value for event in events if event.kind == "error"] == [
            f"mkdir: {path!r}: {kind} already exists"
        ]
    assert filesystem.is_dir("/docs")
    assert list(filesystem.read_lines("/notes.txt")) == ["zebra", "apple", "apricot"]


async def test_rm_multiple_paths_and_continues_after_errors(filesystem):
    session = Session(filesystem)
    await execute(session, "touch foo bar 'with spaces' ./-dash")
    result, _, _ = await execute(session, "rm foo bar 'with spaces'")
    assert result.status == 0
    for path in ("/foo", "/bar", "/with spaces"):
        with pytest.raises(FileNotFoundError):
            filesystem.stat(path)
    assert (await execute(session, "rm -- -dash"))[0].status == 0
    result, _, events = await execute(session, "rm missing docs notes.txt")
    assert result.status == 1
    errors = [event.value for event in events if event.kind == "error"]
    assert any(
        "'missing': no such file" in error and "'docs' is a directory" in error
        for error in errors
    )
    assert filesystem.is_dir("/docs")
    with pytest.raises(FileNotFoundError):
        filesystem.stat("/notes.txt")
    assert (await execute(session, "rm"))[0].status == 1


@pytest.mark.parametrize("flags", ["-r", "-R", "--recursive", "-rf", "-fr", "-r -f"])
async def test_rm_recursive(filesystem, flags):
    filesystem.mkdir("/docs/nested")
    filesystem.write_text("/docs/nested/.hidden", "keep no files")
    filesystem.mkdir("/docs-other")
    session = Session(filesystem)
    assert (await execute(session, f"rm {flags} docs"))[0].status == 0
    assert not filesystem.is_dir("/docs")
    assert filesystem.is_dir("/docs-other")
    assert filesystem.read_text("/notes.txt").startswith("zebra")


async def test_rm_force_only_ignores_missing_paths(filesystem):
    session = Session(filesystem)
    assert (await execute(session, "rm -f"))[0].status == 0
    assert (await execute(session, "rm -rf missing"))[0].status == 0
    assert (await execute(session, "rm -f missing notes.txt"))[0].status == 0
    assert (await execute(session, "rm -f docs"))[0].status == 1
    assert (await execute(session, "rm -rf /"))[0].status == 1
    assert filesystem.is_dir("/docs")
    assert filesystem.is_dir("/")


def test_recursive_remove_does_not_follow_symlinks(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    tree = tmp_path / "tree"
    tree.mkdir()
    try:
        (tree / "link").symlink_to(target, target_is_directory=True)
        (tmp_path / "link").symlink_to(target, target_is_directory=True)
        (tmp_path / "broken").symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    fs = LocalFileSystem(tmp_path)
    for path in ("/tree", "/link", "/broken"):
        fs.remove(path, recursive=True)
    assert (target / "keep.txt").read_text() == "keep"
    assert not tree.exists()
    assert not (tmp_path / "link").is_symlink()
    assert not (tmp_path / "broken").is_symlink()


async def test_sleep_is_silent():
    result, values, _ = await execute(Session(), "sleep 0.01")
    assert result.status == 0
    assert values == []


@pytest.mark.parametrize(
    "source",
    [
        "ls absent",
        "ls -l absent",
        "cat absent",
        "rmdir absent",
        "cp absent target",
        "mv absent target",
    ],
)
async def test_missing_path_errors_are_portable(filesystem, source):
    result, _, events = await execute(Session(filesystem), source)
    assert result.status == 1
    assert [e.value for e in events if e.kind == "error"] == [
        f"{source.split()[0]}: '/absent': no such file or directory"
    ]


@pytest.mark.parametrize("directory", ["docs", "/"])
async def test_file_errors_preserve_custom_context_and_use_workspace_paths(
    filesystem, directory
):
    session = Session(filesystem)
    result, _, events = await execute(session, f"cat {directory}")
    assert result.status == 1
    assert [e.value for e in events if e.kind == "error"] == [
        f"cat: {('/docs' if directory == 'docs' else '/')!r}: is a directory"
    ]
    result, _, events = await execute(session, "rm /")
    assert result.status == 1
    assert any(
        "cannot remove the workspace root" in e.value
        for e in events
        if e.kind == "error"
    )


async def test_two_path_os_errors_keep_workspace_paths(filesystem):
    import errno

    from anyshell.filesystem import format_filesystem_error

    source = (
        str(filesystem.root / "notes.txt")
        if isinstance(filesystem, LocalFileSystem)
        else "/notes.txt"
    )
    target = (
        str(filesystem.root / "missing" / "new.txt")
        if isinstance(filesystem, LocalFileSystem)
        else "/missing/new.txt"
    )
    error = FileNotFoundError(errno.ENOENT, "No such file or directory", source)
    error.filename2 = target
    assert (
        format_filesystem_error(error, filesystem)
        == "'/notes.txt' -> '/missing/new.txt': no such file or directory"
    )


@pytest.mark.parametrize("operation", ["read_text", "read_lines", "write_text"])
@pytest.mark.parametrize("path", ["/", "/docs"])
def test_directory_text_io_is_portable_on_windows(
    tmp_path, monkeypatch, operation, path
):
    import errno

    (tmp_path / "docs").mkdir()
    fs = LocalFileSystem(tmp_path)
    original_open = Path.open

    def windows_open(candidate, *args, **kwargs):
        if candidate.is_dir():
            raise PermissionError(errno.EACCES, "Permission denied", str(candidate))
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", windows_open)
    with pytest.raises(IsADirectoryError):
        if operation == "write_text":
            fs.write_text(path, "contents")
        elif operation == "read_lines":
            list(fs.read_lines(path))
        else:
            fs.read_text(path)


@pytest.mark.parametrize("operation", ["read_text", "read_lines", "write_text"])
def test_genuine_file_permission_errors_are_preserved(tmp_path, monkeypatch, operation):
    import errno

    (tmp_path / "file.txt").write_text("contents")
    fs = LocalFileSystem(tmp_path)

    def denied_open(candidate, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(candidate))

    monkeypatch.setattr(Path, "open", denied_open)
    with pytest.raises(PermissionError) as caught:
        if operation == "write_text":
            fs.write_text("/file.txt", "contents")
        elif operation == "read_lines":
            list(fs.read_lines("/file.txt"))
        else:
            fs.read_text("/file.txt")
    assert caught.value.errno == errno.EACCES
