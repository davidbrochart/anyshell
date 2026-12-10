"""Human-readable output formatting, separate from pipeline values."""

from datetime import datetime, timezone

from .commands import render

LONG_FILE_HEADERS = ("Type", "Bytes", "Modified (UTC)", "Name")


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
