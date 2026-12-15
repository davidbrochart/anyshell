"""Human-readable output formatting, separate from pipeline values."""

import re
import shlex
from datetime import datetime, timezone

from rich.syntax import Syntax
from rich.text import Text

from .commands import render

LONG_FILE_HEADERS = ("Type", "Bytes", "Modified (UTC)", "Name")

_SHELL_TOKEN = re.compile(
    r"""[|<>]+|(?:\\[\s\S]|'[^']*'|"(?:\\[\s\S]|[^"\\])*"|[^\s|<>'"\\])+"""
)


def _highlight_shell(source, commands) -> Text:
    text = Text(source)
    command = None
    arguments = []
    at_head = True
    for match in _SHELL_TOKEN.finditer(source):
        token = match[0]
        if token.startswith(("|", "<", ">")):
            text.stylize("bold yellow", *match.span())
            if token.startswith("|"):
                command = None
                arguments.clear()
                at_head = True
            continue
        if at_head:
            if token == "!":
                text.stylize("bold yellow", *match.span())
                continue
            text.stylize("bold cyan", *match.span())
            command = commands.get(token)
            at_head = False
        elif token.startswith("-") and token != "-":
            text.stylize(
                "bright_blue", match.start(), match.start() + len(token.split("=")[0])
            )
        elif command is not None:
            words = shlex.split(token)
            if len(words) == 1 and words[0] in command.subcommand_names(arguments):
                text.stylize("bold green", *match.span())
                arguments.append(words[0])
            else:
                command = None
    return text


def command_echo(prefix: str, source: str, session) -> Text:
    """Render the submitted source with the prompt aligned on each line."""
    from rich.cells import cell_len

    python = Syntax("", "python", theme="ansi_dark", tab_size=0)

    def highlight_python(code: str) -> Text:
        highlighted = python.highlight(code)[: len(code)]
        return highlighted if highlighted.plain == code else Text(code)

    code = Text()
    start = 0
    for left, right in session.shell_spans(source):
        code.append(highlight_python(source[start:left]))
        code.append(_highlight_shell(source[left:right], session.commands))
        start = right
    code.append(highlight_python(source[start:]))

    echo = Text.assemble((prefix, "bold cyan"), code)
    lines = echo.split("\n", allow_blank=True)
    padding = " " * cell_len(prefix)
    return Text("\n").join([lines[0], *(Text(padding) + line for line in lines[1:])])


def branch_listing(lines):
    """Build git branch's terminal presentation without changing its output."""
    from rich.columns import Columns
    from rich.text import Text

    entries = []
    for line in lines:
        entry = Text(line)
        if line.startswith("* "):
            entry.stylize("green", 2)
        entries.append(entry)
    return Columns(entries, padding=(0, 2))


def file_listing(rows, *, long=False, human_readable=False):
    """Build ls's terminal presentation without changing its pipeline records."""
    from rich.columns import Columns
    from rich.table import Table
    from rich.text import Text

    def name(row):
        return Text(
            file_name(row), style="bold blue" if row["type"] == "directory" else ""
        )

    if not long:
        return Columns([name(row) for row in rows], padding=(0, 2))
    table = Table(box=None, padding=(0, 2))
    for header in LONG_FILE_HEADERS:
        if header == "Bytes":
            table.add_column("Size" if human_readable else header, justify="right")
        else:
            table.add_column(header)
    for row in rows:
        kind, size, modified, _ = long_file_cells(row)
        if human_readable and row["size"] is not None:
            size = _human_size(row["size"])
        table.add_row(kind, size, modified, name(row))
    return table


def _human_size(size: int) -> str:
    if size < 1024:
        return str(size)
    scaled = float(size)
    for unit in "KMGTPE":
        scaled /= 1024
        if scaled < 1024:
            break
    return f"{scaled:.1f}{unit}" if scaled < 10 else f"{scaled:.0f}{unit}"


def is_file_record(value) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("name"), str)
        and value.get("type") in ("file", "directory", "symlink")
    )


def is_long_file_record(value) -> bool:
    return is_file_record(value) and "size" in value and "modified" in value


def file_name(value) -> str:
    if "path" in value:
        return value["path"]
    return value["name"] + ("/" if value["type"] == "directory" else "")


def long_file_cells(value) -> tuple[str, str, str, str]:
    modified = value["modified"]
    if isinstance(modified, (int, float)):
        try:
            modified = datetime.fromtimestamp(modified, timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except (OSError, OverflowError, ValueError):
            modified = "?"
    return (
        {"directory": "dir", "symlink": "link", "file": "file"}[value["type"]],
        str(value["size"]) if value["size"] is not None else "-",
        str(modified) if modified is not None else "-",
        file_name(value),
    )


def format_long_line(cells) -> str:
    kind, size, modified, name = cells
    return f"{kind:4} {size:>10} {modified:19} {name}"


def format_value(value) -> str:
    if is_long_file_record(value):
        return format_long_line(long_file_cells(value))
    if is_file_record(value):
        return file_name(value)
    return render(value)
