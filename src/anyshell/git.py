"""In-process Git commands backed by Dulwich porcelain."""

import os
import sys
import time
from collections.abc import Callable
from contextlib import aclosing, contextmanager
from functools import partial
from io import BytesIO, StringIO
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import anyio
from cyclopts import App, Parameter
from rich.text import Text

from .engine import Command, Context, Event, PageRequest, ShellError
from .filesystem import LocalFileSystem

_DESCRIPTION = "Work with Git repositories."
_app = App(name="git", help=_DESCRIPTION, version_flags=())
GitContext = Annotated[Context, Parameter(parse=False)]
GitOutput = Annotated[object, Parameter(parse=False)]


def _local(ctx: Context) -> LocalFileSystem:
    if not isinstance(ctx.fs, LocalFileSystem):
        raise ShellError("requires a local filesystem")
    return ctx.fs


def _run(ctx: Context, command: str | Callable, *args, **kwargs):
    fs = _local(ctx)

    from dulwich import porcelain
    from dulwich.errors import NotGitRepository
    from dulwich.repo import Repo

    operation = getattr(porcelain, command) if isinstance(command, str) else command
    if command == "init":
        with operation(*args, **kwargs):
            return
    cwd = fs._path(ctx.session.cwd)
    ceilings = [fs.root.parent] if fs.root.parent != fs.root else []
    try:
        with Repo.discover(cwd, ceiling_dirs=ceilings) as repo:
            if sys.platform == "emscripten" and command == "commit":
                # Dulwich registers shell hooks even for a newly initialized repo.
                repo.hooks.clear()
            return operation(repo, *args, **kwargs)
    except NotGitRepository as error:
        raise ShellError(
            "no Git repository at or above the current directory"
        ) from error


@_app.command(name="init")
async def init(path: str = ".", *, bare: bool = False, ctx: GitContext):
    """Initialize a repository."""
    _run(ctx, "init", _local(ctx)._path(ctx.resolve(path)), bare=bare)


def _git_paths(ctx, names):
    fs = _local(ctx)
    for name in names:
        logical = ctx.resolve(name)
        parent, _, basename = logical.rpartition("/")
        # Resolve the parent so Git commands can address the symlink itself.
        yield fs.native_path(parent) / basename


@_app.command(name="add")
async def add(path: str, *paths: str, ctx: GitContext):
    """Stage files or directories."""
    _run(ctx, "add", list(_git_paths(ctx, (path, *paths))))


def _restore_paths(repo, targets, *, staged):
    from dulwich import porcelain
    from dulwich.index import index_entry_from_tree_entry
    from dulwich.object_store import iter_tree_contents

    index = repo.open_index()
    source = {}
    if staged:
        try:
            tree = repo[repo.head()].tree
        except KeyError:
            raise ShellError("could not resolve HEAD") from None
        source = {
            entry.path: entry for entry in iter_tree_contents(repo.object_store, tree)
        }

    available = set(index) | source.keys()
    selected = set()
    for target in targets:
        try:
            relative = target.relative_to(Path(repo.path))
        except ValueError:
            raise ShellError(
                f"path is outside the Git repository: {target.name}"
            ) from None
        key = os.fsencode(relative.as_posix())
        matches = (
            available
            if relative == Path(".")
            else {
                entry
                for entry in available
                if entry == key or entry.startswith(key + b"/")
            }
        )
        if not matches:
            raise ShellError(
                f"pathspec '{relative.as_posix()}' did not match any files"
            )
        selected.update(matches)

    if not staged:
        porcelain.restore(repo, sorted(selected))
        return
    for path in selected:
        if (entry := source.get(path)) is not None:
            index[path] = index_entry_from_tree_entry(entry.mode, entry.sha)
        else:
            del index[path]
    index.write()


@_app.command(name="restore")
async def restore(path: str, *paths: str, staged: bool = False, ctx: GitContext):
    """Restore working tree files or unstage changes with --staged."""
    _run(ctx, _restore_paths, list(_git_paths(ctx, (path, *paths))), staged=staged)


def _current_branch(repo):
    from dulwich.refs import HEADREF, LOCAL_BRANCH_PREFIX, SYMREF

    head = repo.refs.read_ref(HEADREF) or b""
    prefix = SYMREF + LOCAL_BRANCH_PREFIX
    return head[len(prefix) :] if head.startswith(prefix) else None


def _upstream_status(repo, branch, head):
    from dulwich.refs import LOCAL_BRANCH_PREFIX, Ref

    config = repo.get_config_stack()
    section = (b"branch", branch)
    try:
        remote = config.get(section, b"remote")
        merge = config.get(section, b"merge")
    except KeyError:
        return None
    if remote == b".":
        upstream = merge
        name = merge.removeprefix(LOCAL_BRANCH_PREFIX)
    else:
        name = remote + b"/" + merge.removeprefix(LOCAL_BRANCH_PREFIX)
        upstream = b"refs/remotes/" + name
    display = os.fsdecode(name)
    try:
        target = repo.refs[Ref(upstream)]
    except KeyError:
        return f"Your branch is based on '{display}', but the upstream is gone."
    if target == head:
        return f"Your branch is up to date with '{display}'."
    ahead = sum(1 for _ in repo.get_walker(include=[head], exclude=[target]))
    behind = sum(1 for _ in repo.get_walker(include=[target], exclude=[head]))
    if ahead and behind:
        return (
            f"Your branch and '{display}' have diverged, and have "
            f"{ahead} and {behind} different commits each, respectively."
        )
    count, direction = (ahead, "ahead of") if ahead else (behind, "behind")
    return f"Your branch is {direction} '{display}' by {count} commit{'s' if count != 1 else ''}."


def _status_lines(repo, *, color=False):
    from dulwich import porcelain

    def display_path(path):
        return os.fsdecode(path).replace(os.sep, "/")

    def file_entry(entry, style):
        if color:
            return Text.assemble("\t", (entry, style))
        return f"\t{entry}"

    result = porcelain.status(repo)
    branch = _current_branch(repo)
    try:
        head = repo.head()
    except KeyError:
        head = None
    lines = []
    if branch is not None:
        lines.append(f"On branch {os.fsdecode(branch)}")
        if head is not None and (upstream := _upstream_status(repo, branch, head)):
            lines.append(upstream)
    elif head is not None:
        lines.append(f"HEAD detached at {head[:7].decode('ascii')}")
    if head is None:
        lines.extend(["", "No commits yet"])

    staged = any(result.staged.values())
    if staged:
        lines.extend(
            [
                "",
                "Changes to be committed:",
                '  (use "git restore --staged <file>..." to unstage)',
            ]
        )
        for kind, label in (
            ("add", "new file"),
            ("modify", "modified"),
            ("delete", "deleted"),
        ):
            for path in sorted(map(display_path, result.staged[kind])):
                lines.append(file_entry(f"{label}:   {path}", "#85bf85"))
    if result.unstaged:
        lines.extend(
            [
                "",
                "Changes not staged for commit:",
                '  (use "git add <file>..." to update what will be committed)',
                '  (use "git restore <file>..." to discard changes in working directory)',
            ]
        )
        for path in sorted(map(display_path, result.unstaged)):
            label = (
                "modified"
                if os.path.lexists(os.path.join(repo.path, path))
                else "deleted"
            )
            lines.append(file_entry(f"{label}:   {path}", "#d47777"))
    if result.untracked:
        lines.extend(
            [
                "",
                "Untracked files:",
                '  (use "git add <file>..." to include in what will be committed)',
            ]
        )
        lines.extend(
            file_entry(path, "#d47777")
            for path in sorted(map(display_path, result.untracked))
        )
    if not staged:
        if result.unstaged:
            lines.extend(
                [
                    "",
                    'no changes added to commit (use "git add" and/or "git commit -a")',
                ]
            )
        elif result.untracked:
            lines.extend(
                [
                    "",
                    'nothing added to commit but untracked files present (use "git add" to track)',
                ]
            )
        elif head is None:
            lines.extend(
                ["", 'nothing to commit (create/copy files and use "git add" to track)']
            )
        else:
            lines.append("nothing to commit, working tree clean")
    return lines


@_app.command(name="status")
async def status(*, ctx: GitContext, stdout: GitOutput):
    """Show the current branch, upstream and working tree changes."""
    for line in _run(ctx, _status_lines, color=stdout.is_terminal):
        await stdout.send(line)


@_app.command(name="commit")
async def commit(
    *,
    message: Annotated[str, Parameter(name=["--message", "-m"])],
    all: Annotated[bool, Parameter(name=["--all", "-a"])] = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Commit staged changes with a message."""
    oid = _run(ctx, "commit", message=message, all=all)
    await stdout.send(oid.decode("ascii"))


async def _page_output(ctx, stdout, title, output, *, styled=None, view_factory=None):
    job = ctx.session._control
    if output and stdout.is_terminal and (job is None or job.foreground):

        async def lines():
            for line in output if styled is None else styled:
                yield line

        async with aclosing(lines()) as stream:
            request = PageRequest(
                title, stream, searchable=True, view_factory=view_factory
            )
            await ctx.emit(Event("page", request))
        if request.handled:
            return
    for line in output:
        await stdout.send(line)


@_app.command(name="log")
async def log(
    *,
    max_count: Annotated[int | None, Parameter(name=["--max-count", "-n"])] = None,
    oneline: bool = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Show commit history."""
    output = StringIO()
    _run(ctx, "log", outstream=output, max_entries=max_count, oneline=oneline)
    await _page_output(ctx, stdout, "git log", output.getvalue().splitlines())


def _color_diff(lines):
    in_hunk = False
    for line in lines:
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        if in_hunk and line.startswith("+"):
            yield Text(line, style="green")
        elif in_hunk and line.startswith("-"):
            yield Text(line, style="red")
        else:
            yield line


def _diff_revisions(repo, revision, revision2, *, staged, outstream):
    from dulwich import porcelain
    from dulwich.objectspec import parse_commit, parse_object

    def resolve(value):
        if value is None:
            return None
        try:
            if "~" in value or "^" in value:
                value_object = parse_object(repo, value)
                return parse_commit(repo, value_object.id)
            return parse_commit(repo, value)
        except (KeyError, ValueError):
            raise ShellError(f"unknown or invalid commit revision {value!r}") from None

    porcelain.diff(
        repo, resolve(revision), resolve(revision2), staged=staged, outstream=outstream
    )
    if revision2 is not None:
        revisions = (
            f"Git revision `{revision}`" if revision is not None else "Git empty tree",
            f"Git revision `{revision2}`",
        )
    elif staged:
        baseline = revision or ("HEAD" if repo.refs.follow(b"HEAD")[1] else None)
        revisions = (
            f"Git revision `{baseline}`" if baseline is not None else "Git empty tree",
            "Git index",
        )
    else:
        revisions = (
            f"Git revision `{revision}`" if revision is not None else "Git index",
            "Git working tree",
        )
    return Path(repo.path), revisions


def _make_diff_view(patch, **options):
    from .diff_view import GitDiffView

    return GitDiffView(patch, **options)


@_app.command(name="diff")
async def diff(
    revision: str | None = None,
    revision2: str | None = None,
    *,
    staged: Annotated[bool, Parameter(name=["--staged", "--cached"])] = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Compare the working tree, index, or two commit revisions."""
    output = BytesIO()
    repo, revisions = _run(
        ctx, _diff_revisions, revision, revision2, staged=staged, outstream=output
    )
    patch = output.getvalue().decode("utf-8", errors="replace")
    lines = patch.splitlines()
    await _page_output(
        ctx,
        stdout,
        "git diff",
        lines,
        styled=_color_diff(lines),
        view_factory=partial(
            _make_diff_view,
            patch,
            chat=ctx.shell_session.chat_factory is not None,
            repo_root="/" + "/".join(repo.relative_to(_local(ctx).root).parts),
            revisions=revisions,
        ),
    )


@_app.command(name="ls-files")
async def ls_files(*, ctx: GitContext, stdout: GitOutput):
    """List tracked files."""
    for path in _run(ctx, "ls_files"):
        await stdout.send(os.fsdecode(path))


def _branch_listing(repo):
    from dulwich import porcelain

    branch = _current_branch(repo)
    return [
        ("* " if branch == ref else "  ") + os.fsdecode(ref)
        for ref in porcelain.branch_list(repo)
    ]


@_app.command(name="branch")
async def branch(name: str | None = None, *, ctx: GitContext, stdout: GitOutput):
    """List branches or create a branch at HEAD."""
    if name is None:
        lines = _run(ctx, _branch_listing)
        if stdout.is_terminal:
            from .presentation import branch_listing

            if lines:
                await stdout.send(branch_listing(lines))
        else:
            for line in lines:
                await stdout.send(line)
    else:
        _run(ctx, "branch_create", name)


@_app.command(name="switch")
async def switch(target: str, *, ctx: GitContext):
    """Switch to an existing branch."""
    _run(ctx, "switch", target)


def _checkout(repo, target, *, new_branch, detach):
    from dulwich import porcelain
    from dulwich.diff_tree import tree_changes
    from dulwich.objectspec import parse_commit, parse_object
    from dulwich.refs import HEADREF, LOCAL_BRANCH_PREFIX, Ref, check_ref_format

    branch_ref = None
    if new_branch is not None:
        branch_ref = Ref(LOCAL_BRANCH_PREFIX + os.fsencode(new_branch))
        if not check_ref_format(branch_ref) or new_branch.startswith("-"):
            raise ShellError(f"invalid branch name {new_branch!r}")
        if branch_ref in repo.refs:
            raise ShellError(f"branch {new_branch!r} already exists")

    try:
        head = parse_commit(repo, HEADREF)
    except KeyError:
        head = None
    if target is None and branch_ref is not None and head is None:
        repo.refs.set_symbolic_ref(HEADREF, branch_ref)
        return

    target = target if target is not None else "HEAD"
    local_ref = Ref(LOCAL_BRANCH_PREFIX + os.fsencode(target))
    if local_ref in repo.refs:
        target = os.fsdecode(local_ref)
    try:
        commit = parse_commit(repo, target)
    except KeyError:
        try:
            commit = parse_commit(repo, parse_object(repo, target).id)
        except KeyError:
            raise ShellError(f"could not resolve {target!r}") from None
        target = commit

    if head is not None and head.tree == commit.tree:
        # A ref-only checkout can keep the index and local edits as they are.
        if new_branch is not None:
            porcelain.branch_create(
                repo,
                new_branch,
                objectish=target if isinstance(target, str) else commit.id,
            )
            repo.refs.set_symbolic_ref(HEADREF, branch_ref)
        elif not detach and target == "HEAD":
            return
        elif (
            not detach
            and isinstance(target, str)
            and target.startswith(os.fsdecode(LOCAL_BRANCH_PREFIX))
        ):
            repo.refs.set_symbolic_ref(HEADREF, Ref(os.fsencode(target)))
        else:
            porcelain.update_head(repo, commit.id, detached=True)
        return

    # Dulwich's tree update can overwrite an untracked file at an added path.
    index = repo.open_index()
    root = Path(repo.path)
    for change in tree_changes(
        repo.object_store, head.tree if head else None, commit.tree
    ):
        if change.old is not None or change.new is None:
            continue
        path = Path(os.fsdecode(change.new.path))
        for relative_path in (path, *path.parents[:-1]):
            candidate = root / relative_path
            relative = os.fsencode(relative_path.as_posix())
            if relative not in index and (
                candidate.is_symlink() or candidate.is_file()
            ):
                raise ShellError(
                    f"untracked file {os.fsdecode(relative)!r} would be overwritten"
                )

    porcelain.checkout(repo, commit if detach else target, new_branch=new_branch)


@_app.command(name="checkout")
async def checkout(
    target: str | None = None,
    *,
    new_branch: Annotated[str | None, Parameter(name="-b")] = None,
    detach: bool = False,
    ctx: GitContext,
):
    """Check out a branch, tag, or commit, or create a branch with -b."""
    if new_branch is not None and detach:
        raise ShellError("cannot combine -b and --detach")
    if target is None and new_branch is None and not detach:
        raise ShellError("specify a branch, tag, or commit")
    _run(ctx, _checkout, target, new_branch=new_branch, detach=detach)


def _integration_untracked(repo):
    from dulwich import porcelain

    control = Path(repo.controldir())
    if any(
        (control / name).exists()
        for name in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-merge",
            "rebase-apply",
        )
    ):
        raise ShellError("finish the Git operation already in progress first")
    status = porcelain.status(repo, ignored=True, untracked_files="all")
    if any(status.staged.values()) or status.unstaged:
        raise ShellError("commit or restore tracked changes before proceeding")
    return status.untracked


def _integration_state(repo, revision):
    from dulwich.graph import find_merge_base
    from dulwich.objectspec import parse_commit, parse_object

    untracked = _integration_untracked(repo)
    try:
        target = parse_commit(repo, revision)
    except KeyError:
        try:
            target = parse_commit(repo, parse_object(repo, revision).id)
        except KeyError:
            raise ShellError(f"could not resolve {revision!r}") from None
    try:
        head = parse_commit(repo, "HEAD")
    except KeyError:
        return None, target, [], untracked
    bases = find_merge_base(repo, [head.id, target.id])
    if not bases:
        raise ShellError("no common ancestor found")
    return head, target, bases, untracked


def _protect_untracked(repo, old_tree, new_tree, untracked):
    from dulwich.diff_tree import tree_changes

    files = {path.rstrip(b"/") for path in untracked}
    directories = {
        os.fsencode(parent.as_posix())
        for path in files
        for parent in Path(os.fsdecode(path)).parents
    }
    for change in tree_changes(repo.object_store, old_tree, new_tree):
        if change.new is None:
            continue
        path = change.new.path
        parents = Path(os.fsdecode(path)).parents
        if (
            path in directories
            or path in files
            or any(os.fsencode(parent.as_posix()) in files for parent in parents)
        ):
            raise ShellError(
                f"untracked files would be overwritten at {os.fsdecode(path)!r}"
            )


def _merge(repo, revision, *, ff_only, message):
    from dulwich import porcelain

    head, target, bases, untracked = _integration_state(repo, revision)
    if target.id in bases:
        return "Already up to date."
    if head is None or head.id in bases:
        _protect_untracked(repo, head.tree if head else None, target.tree, untracked)
        porcelain.reset(repo, "hard", target.id)
        return f"Fast-forward to {target.id.decode('ascii')}"
    if ff_only:
        raise ShellError("cannot fast-forward")
    for base in bases:
        _protect_untracked(repo, repo[base].tree, target.tree, untracked)
    oid, conflicts = porcelain.merge(
        repo, target, message=message.encode() if message is not None else None
    )
    if conflicts:
        paths = ", ".join(os.fsdecode(path) for path in conflicts)
        raise ShellError(
            f"merge conflicts in {paths}. Resolve them, then git add and git commit."
        )
    return f"Merged as {oid.decode('ascii')}"


@_app.command(name="merge")
async def merge(
    revision: str,
    *,
    ff_only: bool = False,
    message: Annotated[str | None, Parameter(name=["--message", "-m"])] = None,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Merge a revision into the current branch."""
    await stdout.send(_run(ctx, _merge, revision, ff_only=ff_only, message=message))


def _rebase(repo, upstream):
    from dulwich import porcelain
    from dulwich.merge import three_way_merge
    from dulwich.repo import get_user_identity

    head, target, bases, untracked = _integration_state(repo, upstream)
    if head is None:
        _protect_untracked(repo, None, target.tree, untracked)
        porcelain.reset(repo, "hard", target.id)
        return f"Fast-forward to {target.id.decode('ascii')}"
    if target.id in bases:
        return "Already up to date."
    store = repo.object_store
    original = head
    pending = []
    while original.id not in bases:
        if len(original.parents) != 1:
            raise ShellError("rebase requires linear history since the merge base")
        pending.append(original)
        original = store[original.parents[0]]

    config = repo.get_config_stack()
    attributes = repo.get_gitattributes()
    tip = target
    for commit in reversed(pending):
        tree, conflicts = three_way_merge(
            store, store[commit.parents[0]], tip, commit, attributes, config
        )
        if conflicts:
            paths = ", ".join(os.fsdecode(path) for path in conflicts)
            raise ShellError(
                f"rebase stopped before applying changes due to conflicts in {paths}"
            )
        if tree.id == tip.tree:
            continue
        rewritten = commit.copy()
        rewritten.tree = tree.id
        rewritten.parents = [tip.id]
        rewritten.committer = get_user_identity(config, kind="COMMITTER")
        rewritten.commit_time = int(time.time())
        rewritten.commit_timezone = 0
        rewritten.gpgsig = None
        store.add_object(tree)
        store.add_object(rewritten)
        tip = rewritten

    _protect_untracked(repo, head.tree, tip.tree, untracked)
    porcelain.reset(repo, "hard", tip.id)
    return f"Rebased onto {target.id.decode('ascii')}"


@_app.command(name="rebase")
async def rebase(upstream: str, *, ctx: GitContext, stdout: GitOutput):
    """Replay the current branch's linear commits onto an upstream revision."""
    await stdout.send(_run(ctx, _rebase, upstream))


_remote_app = App(name="remote", help="Manage remote repositories.", version_flags=())
_app.command(_remote_app)


def _remote_section(name):
    from dulwich.refs import Ref, check_ref_format

    encoded = os.fsencode(name)
    if name.startswith("-") or not check_ref_format(
        Ref(b"refs/remotes/" + encoded + b"/HEAD")
    ):
        raise ShellError(f"invalid remote name {name!r}")
    return b"remote", encoded


def _config_values(config, section, key):
    try:
        return list(config.get_multivar(section, key))
    except KeyError:
        return []


def _remote_urls(config, section, *, push=False):
    urls = _config_values(config, section, b"pushurl") if push else []
    return urls or _config_values(config, section, b"url")


def _remote_listing(repo, verbose):
    config = repo.get_config_stack()
    lines = []
    for section in sorted(config.sections()):
        if len(section) != 2 or section[0] != b"remote":
            continue
        name = os.fsdecode(section[1])
        if not verbose:
            lines.append(name)
            continue
        for direction in ("fetch", "push"):
            for url in _remote_urls(config, section, push=direction == "push"):
                lines.append(f"{name}\t{os.fsdecode(url)} ({direction})")
    return lines


@_remote_app.default
async def list_remotes(
    *,
    verbose: Annotated[bool, Parameter(name=["--verbose", "-v"])] = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """List configured remotes and optionally their URLs."""
    for line in _run(ctx, _remote_listing, verbose):
        await stdout.send(line)


def _add_remote(repo, name, url):
    section = _remote_section(name)
    if repo.get_config_stack().has_section(section):
        raise ShellError(f"remote {name!r} already exists")
    config = repo.get_config()
    config.set(section, b"url", os.fsencode(url))
    config.set(section, b"fetch", b"+refs/heads/*:refs/remotes/" + section[1] + b"/*")
    config.write_to_path()


@_remote_app.command(name="add")
async def remote_add(name: str, url: str, *, ctx: GitContext):
    """Add a remote with the given URL."""
    _run(ctx, _add_remote, name, url)


def _remove_remote(repo, name):
    from dulwich.refs import Ref

    section = _remote_section(name)
    config = repo.get_config()
    if not config.has_section(section):
        raise ShellError(f"no local remote named {name!r}")
    del config[section]
    for branch in list(config.sections()):
        if len(branch) == 2 and branch[0] == b"branch":
            for key in (b"remote", b"pushRemote"):
                if _config_values(config, branch, key) == [section[1]]:
                    config.remove(branch, key)
                    if key == b"remote" and _config_values(config, branch, b"merge"):
                        config.remove(branch, b"merge")
    config.write_to_path()
    prefix = b"refs/remotes/" + section[1] + b"/"
    other_prefixes = tuple(
        b"refs/remotes/" + other[1] + b"/"
        for other in repo.get_config_stack().sections()
        if len(other) == 2
        and other[0] == b"remote"
        and other[1] != section[1]
        and other[1].startswith(section[1] + b"/")
    )
    for ref in list(repo.refs.keys()):
        if ref.startswith(prefix) and not ref.startswith(other_prefixes):
            repo.refs.remove_if_equals(Ref(ref), None)


@_remote_app.command(name="remove", alias="rm")
async def remote_remove(name: str, *, ctx: GitContext):
    """Remove a remote and its tracking refs."""
    _run(ctx, _remove_remote, name)


def _get_remote_urls(repo, name, push, all_urls):
    from dulwich.config import apply_instead_of

    section = _remote_section(name)
    config = repo.get_config_stack()
    urls = _remote_urls(config, section, push=push)
    if not urls:
        raise ShellError(f"remote {name!r} has no URL")
    return [
        apply_instead_of(config, os.fsdecode(url), push=push)
        for url in (urls if all_urls else urls[:1])
    ]


@_remote_app.command(name="get-url")
async def remote_get_url(
    name: str,
    *,
    push: bool = False,
    all: bool = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Show the fetch URL, or the push URL with --push."""
    for url in _run(ctx, _get_remote_urls, name, push, all):
        await stdout.send(url)


def _set_remote_url(repo, name, url, push):
    section = _remote_section(name)
    config = repo.get_config()
    if not config.has_section(section):
        raise ShellError(f"no local remote named {name!r}")
    key = b"pushurl" if push else b"url"
    remaining = _config_values(config, section, key)[1:]
    config.set(section, key, os.fsencode(url))
    for value in remaining:
        config.add(section, key, value)
    config.write_to_path()


@_remote_app.command(name="set-url")
async def remote_set_url(name: str, url: str, *, push: bool = False, ctx: GitContext):
    """Replace the fetch URL, or the push URL with --push."""
    _run(ctx, _set_remote_url, name, url, push)


@contextmanager
def _remote_transport(repo, ctx, remote, *, operation):
    from dulwich.client import (
        AbstractHttpGitClient,
        HTTPUnauthorized,
        LocalGitClient,
        get_transport_and_path,
    )
    from dulwich.config import apply_instead_of
    from dulwich.errors import NotGitRepository

    config = repo.get_config_stack()
    remote_section = (b"remote", os.fsencode(remote))
    named_remote = config.has_section(remote_section)
    if named_remote:
        urls = _remote_urls(config, remote_section, push=operation == "push")
        if not urls:
            raise ShellError(f"remote {remote!r} has no URL")
        location = os.fsdecode(urls[0])
    else:
        location = remote
        if not any(char in remote for char in "/\\:") and remote != ".":
            raise ShellError(f"no configured remote named {remote!r}")

    parsed = urlsplit(apply_instead_of(config, location, push=operation == "push"))
    github_https = (
        parsed.scheme == "https"
        and parsed.hostname == "github.com"
        and parsed.port in (None, 443)
    )
    credentials = {}
    if github_https and parsed.password is None:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            credentials = {
                "username": parsed.username or "x-access-token",
                "password": token,
            }
    client, path = get_transport_and_path(
        location, config=config, operation=operation, **credentials
    )
    try:
        if isinstance(client, LocalGitClient):
            fs = _local(ctx)
            if remote == "." and operation == "fetch":
                target = Path(repo.path)
            elif named_remote or parsed.scheme == "file":
                target = (Path(repo.path) / path).resolve()
                if not target.is_relative_to(fs.root):
                    raise ShellError("remote path leaves the workspace")
            else:
                target = fs.native_path(ctx.resolve(path))
            path = os.fspath(target)
        elif (
            not isinstance(client, AbstractHttpGitClient)
            or sys.platform == "emscripten"
        ):
            raise ShellError(
                f"{operation} requires a local repository or desktop HTTP(S) remote"
            )

        yield client, path, named_remote
    except HTTPUnauthorized:
        if github_https and not credentials and parsed.password is None:
            raise ShellError(
                "GitHub authentication required; launch AnyShell with GH_TOKEN set"
            ) from None
        raise ShellError("the remote rejected the HTTP credentials") from None
    except NotGitRepository:
        raise ShellError("no Git repository at the remote path") from None
    finally:
        client.close()


def _push_branch(repo, ctx, remote, branch, *, set_upstream):
    from dulwich.client import LocalGitClient
    from dulwich.porcelain import DivergedBranches, check_diverged
    from dulwich.refs import LOCAL_BRANCH_PREFIX, Ref, check_ref_format
    from dulwich.repo import Repo

    config = repo.get_config_stack()
    source, separator, destination = (branch or "HEAD").partition(":")
    if source == "HEAD":
        current = _current_branch(repo)
        if current is None:
            raise ShellError("HEAD is detached; specify a branch to push")
        source = os.fsdecode(current)
    source = source.removeprefix("refs/heads/")
    branch_section = (b"branch", os.fsencode(source))
    try:
        tracking_remote = os.fsdecode(config.get(branch_section, b"remote"))
    except KeyError:
        tracking_remote = None
    remote = remote or tracking_remote or "origin"
    if not separator:
        destination = source
        if branch is None and remote == tracking_remote:
            try:
                destination = os.fsdecode(
                    config.get(branch_section, b"merge").removeprefix(
                        LOCAL_BRANCH_PREFIX
                    )
                )
            except KeyError:
                pass
    destination = destination.removeprefix("refs/heads/")
    local_ref = Ref(LOCAL_BRANCH_PREFIX + os.fsencode(source))
    remote_ref = Ref(LOCAL_BRANCH_PREFIX + os.fsencode(destination))
    if not check_ref_format(local_ref) or not check_ref_format(remote_ref):
        raise ShellError("specify a local branch or SOURCE:DESTINATION")
    try:
        commit_id = repo.refs[local_ref]
    except KeyError:
        raise ShellError(f"no commits on local branch {source!r}") from None

    with _remote_transport(repo, ctx, remote, operation="push") as (
        client,
        path,
        named_remote,
    ):
        if set_upstream and not named_remote:
            raise ShellError("--set-upstream requires a configured remote name")
        if isinstance(client, LocalGitClient):
            with Repo(path) as target_repo:
                if not target_repo.bare and _current_branch(target_repo) == os.fsencode(
                    destination
                ):
                    raise ShellError(f"remote branch {destination!r} is checked out")

        def update_refs(refs):
            if remote_ref in refs:
                try:
                    check_diverged(repo, refs[remote_ref], commit_id)
                except DivergedBranches:
                    raise ShellError(
                        f"push rejected for {destination!r} (non-fast-forward)"
                    ) from None
            return {remote_ref: commit_id}

        result = client.send_pack(
            os.fsencode(path), update_refs, repo.generate_pack_data
        )
    rejection = (result.ref_status or {}).get(remote_ref)
    if rejection is not None:
        raise ShellError(f"push rejected for {destination!r}: {rejection}")

    if named_remote:
        repo.refs[
            Ref(
                b"refs/remotes/" + os.fsencode(remote) + b"/" + os.fsencode(destination)
            )
        ] = commit_id
        if set_upstream:
            local_config = repo.get_config()
            local_config.set(branch_section, b"remote", os.fsencode(remote))
            local_config.set(branch_section, b"merge", remote_ref)
            local_config.write_to_path()
    return f"Pushed {source} -> {destination}"


async def _run_remote(ctx, operation, *args, **kwargs):
    await ctx.checkpoint()
    perform = partial(_run, ctx, operation, ctx, *args, **kwargs)
    if sys.platform == "emscripten":
        return perform()
    # Keep the command attached until incoming objects and ref updates finish.
    return await anyio.to_thread.run_sync(perform)


@_app.command(name="push")
async def push(
    remote: str | None = None,
    branch: str | None = None,
    *,
    set_upstream: Annotated[
        bool, Parameter(name=["--set-upstream", "-u"], help="Track the pushed branch.")
    ] = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Push a branch to a configured remote or repository path."""
    await stdout.send(
        await _run_remote(ctx, _push_branch, remote, branch, set_upstream=set_upstream)
    )


def _fetch_branches(repo, ctx, remote, branch, *, for_pull=False):
    from dulwich.file import GitFile
    from dulwich.refs import HEADREF, LOCAL_BRANCH_PREFIX, Ref, check_ref_format

    config = repo.get_config_stack()
    current = _current_branch(repo)
    section = (b"branch", current) if current is not None else None
    tracking_remote = _config_values(config, section, b"remote") if section else []
    remote = remote or (
        os.fsdecode(tracking_remote[0]) if tracking_remote else "origin"
    )
    merge = (
        _config_values(config, section, b"merge")
        if section and tracking_remote == [os.fsencode(remote)]
        else []
    )
    selected = None
    if branch is not None:
        selected = Ref(
            LOCAL_BRANCH_PREFIX + os.fsencode(branch.removeprefix("refs/heads/"))
        )
        if not check_ref_format(selected):
            raise ShellError(f"invalid remote branch {branch!r}")

    def wanted_branches(refs, depth=None):
        if selected is not None and not refs.get(selected):
            raise ShellError(f"no remote branch named {branch!r}")
        heads = {
            ref: sha
            for ref, sha in refs.items()
            if sha is not None
            and ref.startswith(LOCAL_BRANCH_PREFIX)
            and (selected is None or ref == selected)
        }
        return repo.object_store.determine_wants_all(heads, depth=depth)

    with _remote_transport(repo, ctx, remote, operation="fetch") as (
        client,
        path,
        named_remote,
    ):
        fetched = client.fetch(
            os.fsencode(path),
            repo,
            determine_wants=wanted_branches,
            ref_prefix=[selected] if selected else [HEADREF, LOCAL_BRANCH_PREFIX],
        )

    heads = {
        Ref(ref.removeprefix(LOCAL_BRANCH_PREFIX)): sha
        for ref, sha in fetched.refs.items()
        if sha is not None
        and ref.startswith(LOCAL_BRANCH_PREFIX)
        and (selected is None or ref == selected)
    }
    label = os.fsencode(remote) if named_remote else b"remote repository"
    upstream = selected or (merge[0] if merge else (fetched.symrefs or {}).get(HEADREF))
    merge_name = (
        upstream.removeprefix(LOCAL_BRANCH_PREFIX) if upstream is not None else None
    )
    contents = b"".join(
        sha
        + b"\t"
        + (b"" if name == merge_name else b"not-for-merge")
        + b"\tbranch '"
        + name
        + b"' of "
        + label
        + b"\n"
        for name, sha in sorted(
            heads.items(), key=lambda item: (item[0] != merge_name, item[0])
        )
    )
    if named_remote:
        repo.refs.import_refs(Ref(b"refs/remotes/" + os.fsencode(remote)), heads)
    with GitFile(Path(repo.controldir()) / "FETCH_HEAD", "wb") as stream:
        stream.write(contents)
    if for_pull:
        if merge_name not in heads:
            raise ShellError(
                "could not identify a branch to pull; specify a remote and branch"
            )
        return heads[merge_name]
    count = len(heads)
    return f"Fetched {count} {'branch' if count == 1 else 'branches'}"


@_app.command(name="fetch")
async def fetch(
    remote: str | None = None,
    branch: str | None = None,
    *,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Fetch remote branches without changing the working tree."""
    await stdout.send(await _run_remote(ctx, _fetch_branches, remote, branch))


def _pull_branch(repo, ctx, remote, branch, *, rebase, ff_only):
    config = repo.get_config_stack()
    current = _current_branch(repo)
    section = (b"branch", current) if current is not None else None
    if (
        remote is None
        and branch is None
        and (
            section is None
            or not _config_values(config, section, b"remote")
            or not _config_values(config, section, b"merge")
        )
    ):
        raise ShellError("no upstream is configured; specify a remote and branch")

    if rebase is None:
        if section is not None:
            rebase = config.get_boolean(section, b"rebase", None)
        if rebase is None:
            rebase = config.get_boolean((b"pull",), b"rebase", None)

    # Integrate the exact commit returned by this fetch, even if FETCH_HEAD
    # or a remote-tracking ref is updated by another process.
    target = _fetch_branches(repo, ctx, remote, branch, for_pull=True)
    if rebase and not ff_only:
        return _rebase(repo, target)
    return _merge(repo, target, ff_only=ff_only or rebase is None, message=None)


@_app.command(name="pull")
async def pull(
    remote: str | None = None,
    branch: str | None = None,
    *,
    rebase: bool | None = None,
    ff_only: bool = False,
    ctx: GitContext,
    stdout: GitOutput,
):
    """Fetch and integrate the configured upstream or a named remote branch."""
    await stdout.send(
        await _run_remote(
            ctx, _pull_branch, remote, branch, rebase=rebase, ff_only=ff_only
        )
    )


GIT_COMMAND = Command("git", _DESCRIPTION, _app)
