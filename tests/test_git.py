from threading import get_ident

import pytest
from dulwich import porcelain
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
    colored = [event.value for event in events if isinstance(event.value, Text)]
    assert len(colored) == 1
    assert colored[0].plain == "* work"
    assert [(span.start, span.end, span.style) for span in colored[0].spans] == [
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
    assert "Changes not staged for commit:" in lines
    assert "\tmodified:   file" in lines
    assert "Untracked files:" in lines
    assert "\tuntracked" in lines
    assert lines[-1].startswith("no changes added to commit")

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

    for command, expected in (
        ("git diff HEAD~1", ["+committed", "+staged", "+unstaged"]),
        ("git diff --cached HEAD^", ["+committed", "+staged"]),
        ("git diff HEAD~1 HEAD", ["+committed"]),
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
