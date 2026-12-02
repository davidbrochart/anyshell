"""Bridge native processes to AnyShell's line-oriented pipelines."""

import codecs
import os
import shutil
from dataclasses import dataclass, field
from subprocess import PIPE

import anyio

from .engine import Event, ViewRequest, _CommandStatus
from .presentation import format_value


def find_executable(name, cwd):
    if os.path.dirname(name):
        return shutil.which(str(cwd / name))
    path = os.pathsep.join(str(cwd / part) for part in os.get_exec_path())
    return shutil.which(name, path=path)


async def _read_lines(stream):
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    async for chunk in stream:
        *lines, pending = (pending + decoder.decode(chunk)).split("\n")
        for line in lines:
            yield line.removesuffix("\r")
    pending += decoder.decode(b"", final=True)
    if pending:
        yield pending


@dataclass
class ExternalInvocation:
    argv: list[str]
    redirections: list[tuple[str, str]] = field(default_factory=list)

    @property
    def name(self):
        return self.argv[0]

    async def run(self, context, stdin, stdout):
        cwd = context.fs.native_path(context.session.cwd)
        name = self.name
        executable = find_executable(name, cwd)
        if executable is None:
            await context.emit(Event("error", f"command not found: {name}"))
            raise _CommandStatus(127)
        if stdout.allow_pty and os.name == "posix":
            try:
                from .terminal import TerminalRun
            except ImportError:
                pass
            else:
                run = TerminalRun([executable, *self.argv[1:]], cwd)
                request = ViewRequest(
                    run.open, take_output=run.take_output, inline=True
                )
                await context.emit(Event("view", request))
                if request.handled:
                    for line in run.take_output():
                        await stdout.send(line)
                    if run.status:
                        raise _CommandStatus(
                            run.status if run.status > 0 else 128 - run.status
                        )
                    return
        try:
            process = await anyio.open_process(
                [executable, *self.argv[1:]],
                cwd=cwd,
                stdin=PIPE,
                stdout=PIPE,
                stderr=PIPE,
            )
        except FileNotFoundError as error:
            await context.emit(Event("error", f"{name}: {error.strerror}"))
            raise _CommandStatus(127) from error
        except OSError as error:
            await context.emit(Event("error", f"{name}: {error.strerror}"))
            raise _CommandStatus(126) from error

        assert process.stdin and process.stdout and process.stderr
        input_scope = anyio.CancelScope()

        async def feed_input():
            with input_scope:
                try:
                    async for value in stdin:
                        await process.stdin.send((format_value(value) + "\n").encode())
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    pass
                finally:
                    with anyio.CancelScope(shield=True):
                        await process.stdin.aclose()

        async def forward_output():
            try:
                async for line in _read_lines(process.stdout):
                    await stdout.send(line)
            except anyio.BrokenResourceError:
                group.cancel_scope.cancel()

        async def forward_errors():
            async for line in _read_lines(process.stderr):
                await context.checkpoint()
                await context.emit(Event("error", line))

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(feed_input)
                group.start_soon(forward_output)
                group.start_soon(forward_errors)
                status = await process.wait()
                input_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await process.aclose()
        if not group.cancel_scope.cancel_called and status:
            raise _CommandStatus(status if status > 0 else 128 - status)
