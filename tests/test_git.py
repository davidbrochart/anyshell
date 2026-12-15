from pathlib import Path
from threading import Event as ThreadEvent
from threading import get_ident

import anyio
import pytest
from dulwich import porcelain
from rich.columns import Columns
from rich.text import Text

from anyshell import LocalFileSystem, Session


async def test_git_requires_local_filesystem():
    status, events = await run(Session(), "git status")
    assert status == 1
    assert any(
        event.kind == "error" and "requires a local filesystem" in event.value
        for event in events
    )


async def run(session, source, *, is_terminal=False):
    events = []

    async def emit(event):
        events.append(event)

    result = await session.execute(source, emit, is_terminal=is_terminal)
    return result.status, events


async def test_git_restore_staged_preserves_worktree(tmp_path, monkeypatch):
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    (tmp_path / "sub").mkdir()
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        "git init; cd sub; echo original > LICENSE; git add LICENSE; git commit -m initial; "
        "echo modified > LICENSE; echo added > new; git add LICENSE new; "
        "git restore --staged LICENSE new; git status",
    )
    assert status == 0, events
    lines = [event.value for event in events if event.kind == "output"]
    assert "Changes to be committed:" not in lines
    assert "\tmodified:   sub/LICENSE" in lines
    assert "\tsub/new" in lines
    assert (tmp_path / "sub" / "LICENSE").read_text().splitlines() == ["modified"]
    assert (tmp_path / "sub" / "new").read_text().splitlines() == ["added"]

    status, events = await run(session, "git restore LICENSE")
    assert status == 0, events
    assert (tmp_path / "sub" / "LICENSE").read_text().splitlines() == ["original"]


async def test_git_checkout(tmp_path, monkeypatch):
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        "git init; git checkout -b base; echo first > file; git add file; "
        "git commit -m first; git checkout -b work; echo second > file; "
        "echo tracked > collision; git add file collision; git commit -m second",
    )
    assert status == 0, events
    with porcelain.open_repo_closing(tmp_path) as repo:
        work = repo.head()
        assert repo.refs.read_ref(b"HEAD") == b"ref: refs/heads/work"

    status, events = await run(session, "git checkout HEAD~1")
    assert status == 0, events
    assert (tmp_path / "file").read_text().splitlines() == ["first"]
    with porcelain.open_repo_closing(tmp_path) as repo:
        assert repo.refs.read_ref(b"HEAD") == repo.refs[b"refs/heads/base"]

    (tmp_path / "collision").write_text("untracked\n")
    status, events = await run(session, "git checkout work")
    assert status == 1, events
    assert (tmp_path / "collision").read_text() == "untracked\n"
    (tmp_path / "collision").unlink()

    status, events = await run(session, "git checkout -b base work")
    assert status == 1, events
    assert (tmp_path / "file").read_text().splitlines() == ["first"]
    status, events = await run(session, "git checkout work")
    assert status == 0, events
    assert (tmp_path / "file").read_text().splitlines() == ["second"]

    status, events = await run(session, "git checkout --detach work")
    assert status == 0, events
    with porcelain.open_repo_closing(tmp_path) as repo:
        assert repo.refs.read_ref(b"HEAD") == work


@pytest.mark.parametrize("operation", ["merge", "rebase"])
@pytest.mark.parametrize("conflict", [False, True])
async def test_git_integrates_diverged_branches(
    tmp_path, monkeypatch, operation, conflict
):
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    session = Session(LocalFileSystem(tmp_path))
    path = "shared" if conflict else "work"
    status, events = await run(
        session,
        "git init; git checkout -b base; echo initial > shared; git add shared; "
        "git commit -m initial; git checkout -b work; "
        f"echo work > {path}; git add {path}; git commit -m work; "
        "git checkout base; echo base > shared; git add shared; git commit -m base; "
        "git checkout work",
    )
    assert status == 0, events
    with porcelain.open_repo_closing(tmp_path) as repo:
        work = repo.head()
        base = repo.refs[b"refs/heads/base"]

    status, events = await run(session, f"git {operation} base")
    with porcelain.open_repo_closing(tmp_path) as repo:
        assert repo.refs.read_ref(b"HEAD") == b"ref: refs/heads/work"
        if conflict:
            assert status == 1, events
            assert any(
                event.kind == "error" and "shared" in event.value for event in events
            ), events
            assert repo.head() == work
            if operation == "merge":
                assert (tmp_path / ".git" / "MERGE_HEAD").exists()
            else:
                assert (tmp_path / "shared").read_text().strip() == "work"
        else:
            assert status == 0, events
            expected_parents = [work, base] if operation == "merge" else [base]
            assert repo[repo.head()].parents == expected_parents
            assert (tmp_path / "shared").read_text().strip() == "base"
            assert (tmp_path / "work").read_text().strip() == "work"
            state = porcelain.status(repo)
            assert not any(state.staged.values()) and not state.unstaged
    if conflict and operation == "merge":
        status, events = await run(
            session, "echo resolved > shared; git add shared; git commit -m resolved"
        )
        assert status == 0, events
        with porcelain.open_repo_closing(tmp_path) as repo:
            assert repo[repo.head()].parents == [work, base]
            assert not (tmp_path / ".git" / "MERGE_HEAD").exists()


@pytest.mark.parametrize("operation", ["merge --ff-only", "rebase"])
async def test_git_integration_preserves_untracked_files(
    tmp_path, monkeypatch, operation
):
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        "git init; git checkout -b base; echo initial > tracked; git add tracked; "
        "git commit -m initial; git checkout -b work; echo new > collision; "
        "git add collision; git commit -m work; git checkout base",
    )
    assert status == 0, events
    collision = tmp_path / "collision"
    collision.write_text("untracked\n")
    status, events = await run(session, f"git {operation} work")
    assert status == 1, events
    assert collision.read_text() == "untracked\n"
    collision.unlink()
    status, events = await run(session, f"git {operation} work")
    assert status == 0, events
    assert collision.read_text() == "new\n"


async def test_git_uses_session_cwd_and_passes_paths_to_porcelain(tmp_path):
    repo = tmp_path / "repo"
    (repo / "subdir").mkdir(parents=True)
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        'cd repo; git init; cd subdir; echo sample > "-my file"; '
        'git add -- "-my file"; git ls-files > /tracked.txt',
    )
    assert status == 0, events
    assert (repo / ".git").is_dir()
    assert (tmp_path / "tracked.txt").read_text().splitlines() == ["subdir/-my file"]

    status, events = await run(session, "git --help | count")
    assert status == 0
    assert any(event.kind == "output" and event.value > 0 for event in events)

    status, events = await run(session, "git unknown-subcommand")
    assert status == 1
    assert any(event.kind == "error" for event in events)


async def test_git_calls_porcelain_on_the_shell_thread(tmp_path, monkeypatch):
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    original_commit = porcelain.commit
    shell_thread = get_ident()
    commits = []

    def commit(repo, **kwargs):
        assert get_ident() == shell_thread
        commits.append(kwargs["message"])
        return original_commit(repo, **kwargs)

    monkeypatch.setattr(porcelain, "commit", commit)
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        'git init; echo sample > file; git add .; git commit -m "First commit"; '
        "git log -n 1 --oneline; git branch work; git switch work",
    )
    assert status == 0
    assert not [event for event in events if event.kind == "error"]
    assert commits == ["First commit"]
    assert any(
        event.kind == "output" and "First commit" in event.value for event in events
    )
    assert (tmp_path / ".git" / "HEAD").read_text().strip() == "ref: refs/heads/work"

    status, events = await run(session, "git branch other; git branch")
    assert status == 0
    branches = [event.value for event in events if event.kind == "output"]
    assert "* work" in branches
    assert "  other" in branches
    assert sum(line.startswith("* ") for line in branches) == 1

    status, events = await run(session, "git branch", is_terminal=True)
    assert status == 0
    columns = [event.value for event in events if isinstance(event.value, Columns)]
    assert len(columns) == 1
    entries = columns[0].renderables
    assert {"* work", "  other"} <= {entry.plain for entry in entries}
    current = next(entry for entry in entries if entry.plain == "* work")
    assert [(span.start, span.end, span.style) for span in current.spans] == [
        (2, 6, "green")
    ]

    with porcelain.open_repo_closing(tmp_path) as repo:
        config = repo.get_config()
        config.set((b"branch", b"work"), b"remote", b"origin")
        config.set((b"branch", b"work"), b"merge", b"refs/heads/work")
        config.write_to_path()
        repo.refs[b"refs/remotes/origin/work"] = repo.head()

    status, events = await run(session, "git status")
    assert status == 0
    assert [event.value for event in events if event.kind == "output"] == [
        "On branch work",
        "Your branch is up to date with 'origin/work'.",
        "nothing to commit, working tree clean",
    ]

    status, events = await run(
        session, "echo changed > file; echo new > untracked; git status"
    )
    assert status == 0
    lines = [event.value for event in events if event.kind == "output"]
    heading = lines.index("Changes not staged for commit:")
    assert lines[heading + 1 : heading + 3] == [
        '  (use "git add <file>..." to update what will be committed)',
        '  (use "git restore <file>..." to discard changes in working directory)',
    ]
    assert "\tmodified:   file" in lines
    assert "Untracked files:" in lines
    assert "\tuntracked" in lines
    assert lines[-1].startswith("no changes added to commit")

    status, events = await run(session, "git status", is_terminal=True)
    assert status == 0
    colored = [event.value for event in events if isinstance(event.value, Text)]
    assert [line.plain for line in colored] == ["\tmodified:   file", "\tuntracked"]
    for line in colored:
        assert [(span.start, span.end, span.style) for span in line.spans] == [
            (1, len(line.plain), "#d47777")
        ]

    status, events = await run(session, "git add file; git status", is_terminal=True)
    assert status == 0
    lines = [event.value for event in events if event.kind == "output"]
    heading = lines.index("Changes to be committed:")
    assert lines[heading + 1] == '  (use "git restore --staged <file>..." to unstage)'
    staged = next(
        event.value
        for event in events
        if isinstance(event.value, Text) and event.value.plain == "\tmodified:   file"
    )
    assert [(span.start, span.end, span.style) for span in staged.spans] == [
        (1, len(staged.plain), "#85bf85")
    ]

    status, events = await run(session, 'git commit -a -m "Second commit"; git status')
    assert status == 0
    assert any(
        event.kind == "output"
        and event.value == "Your branch is ahead of 'origin/work' by 1 commit."
        for event in events
    )

    pages = []

    async def emit(event):
        if event.kind == "page":
            request = event.value
            assert request.searchable
            pages.append([line async for line in request.lines])
            request.handled = True

    result = await session.execute("git log -n 1 --oneline", emit, is_terminal=True)
    assert result.status == 0
    assert len(pages) == 1 and pages[0][0].endswith("Second commit")

    result = await session.execute(
        "git log -n 1 --oneline > history.txt", emit, is_terminal=True
    )
    assert result.status == 0
    assert len(pages) == 1
    assert (tmp_path / "history.txt").read_text().strip().endswith("Second commit")

    (tmp_path / "file").write_text("+++ replacement\n")
    result = await session.execute("git diff", emit, is_terminal=True)
    assert result.status == 0
    assert len(pages) == 2
    assert {line.plain: line.style for line in pages[-1] if isinstance(line, Text)} == {
        "-changed": "red",
        "++++ replacement": "green",
    }

    result = await session.execute("git diff > patch.txt", emit, is_terminal=True)
    assert result.status == 0
    assert len(pages) == 2
    assert (tmp_path / "patch.txt").read_text().splitlines() == [
        line.plain if isinstance(line, Text) else line for line in pages[-1]
    ]


async def test_git_push_updates_remote_and_tracks_renamed_branch(tmp_path, monkeypatch):
    from dulwich.refs import Ref
    from dulwich.repo import Repo

    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")

    (tmp_path / "work").mkdir()
    (tmp_path / "remote").mkdir()
    shell = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        shell,
        "git init --bare remote; cd work; git init; echo first > file; "
        "git add file; git commit -m first; git branch work; git switch work",
    )
    assert status == 0, events
    status, events = await run(
        shell, "git remote add origin ../remote; git push -u origin HEAD:published"
    )
    assert status == 0, events
    with Repo(tmp_path / "work") as local, Repo(tmp_path / "remote") as remote:
        first_commit = local.head()
        assert remote.refs[Ref(b"refs/heads/published")] == first_commit
        assert local.refs[Ref(b"refs/remotes/origin/published")] == first_commit
        config = local.get_config()
        assert config.get((b"branch", b"work"), b"remote") == b"origin"
        assert config.get((b"branch", b"work"), b"merge") == b"refs/heads/published"

    status, events = await run(
        shell, "echo second > file; git add file; git commit -m second; git push"
    )
    assert status == 0, events
    with Repo(tmp_path / "work") as local, Repo(tmp_path / "remote") as remote:
        latest = local.head()
        assert latest != first_commit
        assert remote.refs[Ref(b"refs/heads/published")] == latest
        local.refs[Ref(b"refs/heads/work")] = first_commit

    status, events = await run(shell, "git push")
    assert status == 1
    assert any("non-fast-forward" in event.value for event in events)
    with Repo(tmp_path / "work") as local, Repo(tmp_path / "remote") as remote:
        assert remote.refs[Ref(b"refs/heads/published")] == latest
        assert local.refs[Ref(b"refs/remotes/origin/published")] == latest


async def test_git_remote_configures_fetch_and_push_urls(tmp_path):
    shell = Session(LocalFileSystem(tmp_path))
    status, events = await run(shell, "git init; git remote")
    assert status == 0
    assert not [event for event in events if event.kind == "output"]

    status, events = await run(
        shell,
        "git remote add origin ../upstream; "
        "git remote set-url origin ../fetch; "
        "git remote set-url --push origin ../push; "
        "git remote; git remote -v; git remote get-url origin; "
        "git remote get-url --push origin",
    )
    assert status == 0, events
    assert [event.value for event in events if event.kind == "output"] == [
        "origin",
        "origin\t../fetch (fetch)",
        "origin\t../push (push)",
        "../fetch",
        "../push",
    ]

    status, events = await run(shell, "git remote add origin duplicate")
    assert status == 1
    assert any("already exists" in event.value for event in events)
    status, events = await run(shell, "git remote rm origin; git remote")
    assert status == 0, events
    assert not [event for event in events if event.kind == "output"]


async def test_git_diff_compares_ancestor_to_working_tree_or_commit(
    tmp_path, monkeypatch
):
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")

    shell = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        shell,
        "git init; echo initial > file; git add file; git commit -m initial; "
        "echo committed >> file; git add file; git commit -m second; "
        "echo staged >> file; git add file; echo unstaged >> file",
    )
    assert status == 0, events

    for command, expected, revisions in (
        ("git diff", ["+unstaged"], ("Git index", "Git working tree")),
        ("git diff --staged", ["+staged"], ("Git revision `HEAD`", "Git index")),
        (
            "git diff HEAD~1",
            ["+committed", "+staged", "+unstaged"],
            ("Git revision `HEAD~1`", "Git working tree"),
        ),
        (
            "git diff --cached HEAD^",
            ["+committed", "+staged"],
            ("Git revision `HEAD^`", "Git index"),
        ),
        (
            "git diff HEAD~1 HEAD",
            ["+committed"],
            ("Git revision `HEAD~1`", "Git revision `HEAD`"),
        ),
    ):
        status, events = await run(shell, command)
        assert status == 0, events
        assert [
            event.value
            for event in events
            if event.kind == "output"
            and event.value.startswith("+")
            and not event.value.startswith("+++")
        ] == expected
        status, events = await run(shell, command, is_terminal=True)
        assert status == 0, events
        (page,) = [event.value for event in events if event.kind == "page"]
        assert page.view_factory()._revisions == revisions

    status, events = await run(shell, "git diff HEAD~99")
    assert status == 1
    assert any("unknown or invalid commit revision" in event.value for event in events)


@pytest.mark.parametrize(
    ("url", "expected_credentials"),
    [
        (
            "https://github.com/example/repo",
            {"username": "x-access-token", "password": "dummy"},
        ),
        ("https://example.test/repo", {}),
        ("http://github.com/example/repo", {}),
        ("https://github.com:8443/example/repo", {}),
    ],
)
async def test_git_push_scopes_github_token_to_https_origin(
    tmp_path, monkeypatch, url, expected_credentials
):
    from dulwich import client

    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    monkeypatch.setenv("GH_TOKEN", "dummy")
    original_transport = client.get_transport_and_path

    def transport(location, *, config, operation, **credentials):
        assert credentials == expected_credentials
        git_client, path = original_transport(
            location, config=config, operation=operation
        )

        def reject(*args):
            raise client.HTTPUnauthorized(None, location)

        monkeypatch.setattr(git_client, "send_pack", reject)
        return git_client, path

    monkeypatch.setattr(client, "get_transport_and_path", transport)
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        f"git init; echo content > file; git add file; git commit -m initial; git push {url}",
    )
    assert status == 1
    assert any(
        "rejected the HTTP credentials" in e.value for e in events if e.kind == "error"
    )
    assert all("dummy" not in str(event.value) for event in events)


@pytest.mark.parametrize(
    ("command", "operation"), [("push", "_push_branch"), ("fetch", "_fetch_branches")]
)
async def test_desktop_git_remote_keeps_shell_event_loop_responsive(
    tmp_path, monkeypatch, command, operation
):
    from anyshell import git

    (tmp_path / "work").mkdir()
    shell = Session(LocalFileSystem(tmp_path))
    status, events = await run(shell, "cd work; git init")
    assert status == 0, events

    entered = anyio.Event()
    release = ThreadEvent()
    finished = anyio.Event()
    shell_thread = get_ident()

    def remote_operation(*args, **kwargs):
        assert get_ident() != shell_thread
        anyio.from_thread.run_sync(entered.set)
        assert release.wait(timeout=5)
        return "Pushed main -> main"

    monkeypatch.setattr(git, operation, remote_operation)

    async def run_in_shell():
        try:
            status, events = await run(shell, f"git {command}")
            assert status == 0, events
        finally:
            finished.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(run_in_shell)
        try:
            with anyio.fail_after(5):
                await entered.wait()
            assert not finished.is_set()
            status, events = await run(Session(), "echo responsive")
            assert status == 0
            assert any(event.value == "responsive" for event in events)
        finally:
            release.set()


async def test_git_fetch_downloads_refs_without_touching_worktree(
    tmp_path, monkeypatch
):
    from dulwich.refs import Ref
    from dulwich.repo import Repo

    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")

    (tmp_path / "source").mkdir()
    (tmp_path / "work").mkdir()
    shell = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        shell,
        "cd source; git init; echo remote > remote.txt; git add remote.txt; "
        "git commit -m initial; git branch work; git branch extra; "
        "cd ../work; git init; echo local > local.txt; "
        "git remote add origin ../missing; git remote set-url --push origin ../missing; "
        "git remote set-url origin ../source; git fetch origin work",
    )
    assert status == 0, events
    with Repo(tmp_path / "work") as local, Repo(tmp_path / "source") as remote:
        commit = remote.head()
        assert local.refs[Ref(b"refs/remotes/origin/work")] == commit
        assert Ref(b"refs/remotes/origin/extra") not in local.refs
        assert (
            (Path(local.controldir()) / "FETCH_HEAD")
            .read_bytes()
            .startswith(commit + b"\t\tbranch 'work' of origin")
        )
    assert (tmp_path / "work" / "local.txt").read_text() == "local\n"
    assert not (tmp_path / "work" / "remote.txt").exists()

    status, events = await run(shell, "git fetch")
    assert status == 0, events
    with Repo(tmp_path / "work") as local:
        assert local.refs[Ref(b"refs/remotes/origin/extra")] == commit

    status, events = await run(shell, "git fetch origin missing")
    assert status == 1
    assert any("no remote branch" in event.value for event in events)


@pytest.mark.parametrize("strategy", ["--rebase", "--no-rebase"])
async def test_git_pull_integrates_remote_branch(tmp_path, monkeypatch, strategy):
    from dulwich.repo import Repo

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")
    (tmp_path / "source").mkdir()
    (tmp_path / "work").mkdir()
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        "cd source; git init; git checkout -b main; echo initial > common; "
        "git add common; git commit -m initial; "
        "cd ../work; git init; git checkout -b local; git remote add origin ../source; "
        "git pull origin main",
    )
    assert status == 0, events
    assert (tmp_path / "work" / "common").read_text().strip() == "initial"
    with Repo(tmp_path / "work") as local:
        assert local.refs.read_ref(b"HEAD") == b"ref: refs/heads/local"
        section = (b"branch", b"local")
        config = local.get_config()
        config.set(section, b"remote", b"origin")
        config.set(section, b"merge", b"refs/heads/main")
        config.write_to_path()

    status, events = await run(
        session,
        "echo local > local.txt; git add local.txt; git commit -m local; "
        "cd ../source; echo remote > remote.txt; git add remote.txt; git commit -m remote; "
        "cd ../work",
    )
    assert status == 0, events
    with Repo(tmp_path / "work") as local, Repo(tmp_path / "source") as remote:
        original, upstream = local.head(), remote.head()
        status, events = await run(session, "git pull")
        assert status == 1, events
        assert any("cannot fast-forward" in event.value for event in events)
        assert local.head() == original
        status, events = await run(session, f"git pull {strategy}")
        assert status == 0, events
        parents = [upstream] if strategy == "--rebase" else [original, upstream]
        assert local[local.head()].parents == parents
    assert (tmp_path / "work" / "remote.txt").read_text().strip() == "remote"
    assert (tmp_path / "work" / "local.txt").read_text().strip() == "local"


async def test_git_diff_opens_anytext_view_and_switches_files(tmp_path, monkeypatch):
    from anytext import widgets
    from anytext.widgets import SplitPane

    from anyshell.diff_view import GitDiffView
    from anyshell.frontend import CommandInput, ShellApp

    for variable in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{variable}_NAME", "AnyShell Test")
        monkeypatch.setenv(f"{variable}_EMAIL", "test@example.org")

    project = tmp_path / ".project"
    project.mkdir()
    (project / "binary.dat").write_bytes(b"\x00before")
    session = Session(LocalFileSystem(tmp_path))
    status, events = await run(
        session,
        "cd .project; git init; echo before-a > a.txt; echo shared >> a.txt; "
        "echo before-b > b.txt; "
        "git add .; git commit -m before; "
        "echo after-a > a.txt; echo shared >> a.txt; echo after-b > b.txt",
    )
    assert status == 0, events
    (project / "binary.dat").write_bytes(b"\x00after")

    async def wait_for(predicate):
        with anyio.fail_after(5):
            while not predicate():
                await anyio.sleep(0.01)

    app = ShellApp(session)
    async with app.run_test(size=(110, 30)) as pilot:
        prompt = app.query_one(CommandInput)
        prompt.value = "git diff"
        await pilot.press("enter")
        await wait_for(lambda: bool(app.query(widgets.DiffView)))
        view = app.query_one(GitDiffView)
        first = view.query_one(widgets.DiffView)
        assert first.split
        assert not first.wrap and not first.annotations
        search = view.query_one("#git-diff-search", widgets.Input)
        previous = view.query_one("#git-diff-previous", widgets.Button)
        next_match = view.query_one("#git-diff-next", widgets.Button)
        assert previous.disabled and next_match.disabled
        search.value = "-a"
        await wait_for(lambda: first.match_count == 2 and not next_match.disabled)
        await pilot.pause()
        assert search.region.height == 3
        row = app.screen._compositor.render_strips()[search.content_region.y].text
        assert "-a" in row and "1/2" in row and "↑" in row and "↓" in row
        assert all(
            label in row for label in ("Side by side", "Wrap lines", "Show markers")
        )
        count = view.query_one("#git-diff-match-count", widgets.Label)
        assert (
            search.region.right
            <= count.region.x
            < previous.region.x
            < next_match.region.x
        )
        assert all(
            (control.region.y, control.region.height)
            == (search.region.y, search.region.height)
            for control in (count, previous, next_match)
        )
        await pilot.click("#git-diff-next")
        await wait_for(lambda: first.match_index == 2)
        await pilot.click("#git-diff-previous")
        await wait_for(lambda: first.match_index == 1)

        view.query_one("#git-diff-split", widgets.Checkbox).value = False
        view.query_one("#git-diff-wrap", widgets.Checkbox).value = True
        view.query_one("#git-diff-markers", widgets.Checkbox).value = True
        await wait_for(lambda: not first.split and first.wrap and first.annotations)

        view.query_one(widgets.Select).value = 1
        await wait_for(
            lambda: (
                bool(view.query(widgets.DiffView))
                and view.query_one(widgets.DiffView) is not first
            )
        )
        second = view.query_one(widgets.DiffView)
        assert search.value == "-a"
        assert not second.split and second.wrap and second.annotations
        assert second.match_count == 0

        view.query_one(widgets.Select).value = 2
        await wait_for(lambda: bool(view.query("#git-diff-patch RichLog")))
        assert not view.query(widgets.DiffView)
        assert search.disabled and previous.disabled and next_match.disabled

        await pilot.press("escape")
        await wait_for(lambda: not app.query(GitDiffView) and prompt.has_focus)

        questions = []

        class Chat:
            async def prompt(self, session, text, emit, **kwargs):
                questions.append(text)

            async def aclose(self):
                pass

        session.chat_factory = Chat
        prompt.value = "git diff HEAD"
        await pilot.press("enter")
        await wait_for(lambda: bool(app.query(widgets.DiffView)))
        view = app.query_one(GitDiffView)
        diff = view.query_one(widgets.DiffView)
        ask = view.query_one("#git-diff-chat", widgets.Button)
        await pilot.pause()
        assert not view.terminal_visible
        toggle = view.query_one("#git-diff-terminal-toggle", widgets.Button)
        await pilot.click(ask)
        await wait_for(lambda: view.terminal_visible and prompt.has_focus)
        assert prompt.value == "? in file `/.project/a.txt`: "
        assert questions == []
        await pilot.pause()
        terminal = view.query_one("#git-diff-terminal")
        picker = view.query_one("#git-diff-file", widgets.Select)
        close = view.query_one("#git-diff-close", widgets.Button)
        assert picker.region.y == ask.region.y == toggle.region.y == close.region.y
        assert picker.region.right <= ask.region.x < toggle.region.x < close.region.x
        assert terminal.region.x >= diff.region.right
        assert close.region.right <= terminal.region.x
        assert toggle.region.y == terminal.region.y
        split_toggle_x = toggle.region.x
        assert await pilot.click(toggle)
        await wait_for(
            lambda: not view.terminal_visible and toggle.region.x > split_toggle_x
        )
        assert view.query_one(widgets.DiffView) is diff
        assert await pilot.click(toggle)
        await wait_for(lambda: view.terminal_visible and prompt.has_focus)
        assert prompt.value == "? in file `/.project/a.txt`: "
        divider = view.query_one("#git-diff-columns", SplitPane).divider
        x, y = divider.region.offset
        assert await pilot.mouse_down(divider)
        await pilot.mouse_up(offset=(x - 4, y))
        await wait_for(lambda: divider.region.x == x - 4 and divider.has_focus)
        scroll = terminal.query_one("#shell-scroll")
        assert await pilot.click(scroll, offset=(2, scroll.size.height - 2))
        await wait_for(lambda: prompt.has_focus)
        await pilot.press("q")
        assert prompt.value.endswith("q")
        prompt.value = "echo side panel"
        await pilot.press("enter")
        await wait_for(
            lambda: any(
                event.kind == "output" and event.value == "side panel"
                for event in prompt.shell.output
            )
        )
        assert view.query_one(widgets.DiffView) is diff
        await pilot.click("#git-diff-close")
        await wait_for(lambda: not app.query(GitDiffView) and prompt.has_focus)

        prompt.value = "git diff HEAD"
        await pilot.press("enter")
        await wait_for(lambda: bool(app.query(widgets.DiffView)))
        view = app.query_one(GitDiffView)
        diff = view.query_one(widgets.DiffView)
        ask = view.query_one("#git-diff-chat", widgets.Button)

        async def click_diff_text(pane, row, text, *, shift=False):
            def text_is_clickable():
                rendered = pane.render_line(row).text
                if text not in rendered:
                    return False
                origin = pane.content_region.offset
                point = origin + (rendered.index(text), row)
                if point not in pane.scrollable_content_region:
                    return False
                widget, _ = app.screen.get_widget_at(*point)
                return widget is pane

            await wait_for(text_is_clickable)
            gutter = pane.content_region.offset - pane.region.offset
            assert await pilot.click(
                pane,
                offset=(
                    gutter.x + pane.render_line(row).text.index(text),
                    gutter.y + row,
                ),
                shift=shift,
            )

        await click_diff_text(diff._original, 0, "before-a")
        assert str(ask.label) == "Ask Tau"
        view.query_one("#git-diff-markers", widgets.Checkbox).value = True
        await wait_for(
            lambda: (
                "1 - " in diff._original.render_line(0).text
                and "1 + " in diff._modified.render_line(0).text
            )
        )

        body_column = diff._modified.render_line(0).text.index("after-a")
        await click_diff_text(diff._original, 0, "1")
        await wait_for(lambda: view._selection == (0, 1, 1))
        await click_diff_text(diff._modified, 0, "1")
        await wait_for(lambda: view._selection == (1, 1, 1))
        assert str(ask.label) == "Ask Tau"
        selection_color = app.screen.get_component_rich_style(
            "screen--selection"
        ).bgcolor

        def diff_background(column):
            cell = diff._modified.render_line(0).crop(column, column + 1)
            return next(iter(cell)).style.bgcolor

        await wait_for(lambda: diff_background(body_column) == selection_color)
        assert diff_background(12) != selection_color
        await click_diff_text(diff._modified, 0, "after-a")
        await wait_for(lambda: view._selection is None)
        await wait_for(lambda: diff_background(body_column) != selection_color)
        await click_diff_text(diff._modified, 0, "1")
        await wait_for(lambda: view._selection == (1, 1, 1))
        await click_diff_text(diff._modified, 1, "2", shift=True)
        await wait_for(lambda: view._selection == (1, 1, 2))
        assert str(ask.label) == "Ask Tau"
        await pilot.click(ask)
        await wait_for(lambda: view.terminal_visible and prompt.has_focus)
        excerpt = "in file `/.project/a.txt` L1-L2 (Git working tree):\n```\nafter-a\nshared\n```\n"
        assert prompt.value == f"? {excerpt}"
        assert questions == []
        await pilot.press("w", "h", "y", "?")
        await pilot.press("enter")
        await wait_for(lambda: bool(questions))
        assert questions == [f"{excerpt}why?"]
        assert view.query_one(widgets.DiffView) is diff

        await wait_for(lambda: not prompt.shell._busy)
        await pilot.click("#git-diff-close")
        await wait_for(lambda: not app.query(GitDiffView) and prompt.has_focus)
        prompt.value = "git diff"
        await pilot.press("enter")
        await wait_for(lambda: bool(app.query(widgets.DiffView)))
        view = app.query_one(GitDiffView)
        diff = view.query_one(widgets.DiffView)
        ask = view.query_one("#git-diff-chat", widgets.Button)

        def diff_text_is_selectable():
            origin = diff._modified.content_region.offset
            widget, offset = app.screen.get_widget_and_offset_at(origin.x + 4, origin.y)
            return widget is diff._modified and offset is not None

        await wait_for(diff_text_is_selectable)
        await pilot.mouse_down(diff._modified, offset=(4, 0))
        await pilot.hover(diff._modified, offset=(4, 1))
        await wait_for(lambda: app.screen.get_selected_text() == "ter-a\nsha")
        await pilot.mouse_up(diff._modified, offset=(4, 1))
        await wait_for(lambda: view._selected_text is not None)
        assert str(ask.label) == "Ask Tau"
        selected = app.screen.get_selected_text()
        assert selected == "ter-a\nsha"
        await pilot.click(ask)
        await wait_for(lambda: view.terminal_visible and prompt.has_focus)
        assert prompt.value == (
            "? in file `/.project/a.txt` L1-L2 (Git working tree):\n```\nter-a\nsha\n```\n"
        )
        assert len(questions) == 1
        await pilot.press("w", "h", "y", "enter")
        await wait_for(lambda: len(questions) == 2)
        assert (
            questions[-1]
            == "in file `/.project/a.txt` L1-L2 (Git working tree):\n```\nter-a\nsha\n```\nwhy"
        )
