"""Dataclass-driven options and rendering for commands yielding entry lists.

Entry fields define the available columns and their order. Plain fields are
visible by default; use grouped_column() for tagged fields defaulting to None.
Use field() directly when tagged fields need a required value, a different
default, or a default factory.

Example::

    from dataclasses import dataclass, field
    from typing import ClassVar

    import click
    from lib.cli.output import ColumnGroup, grouped_column, table_output

    @dataclass
    class ExampleEntry:
        default_sort: ClassVar[tuple[str, ...]] = ("hostname",)

        hostname: str
        state: str | None = None
        health: str | None = grouped_column(ColumnGroup.HC)
        diagnostics: str | None = grouped_column(ColumnGroup.HIDDEN, ColumnGroup.HC)
        peers: list[str] = field(default_factory=list, metadata={"hosts": True})

    @click.command()
    @table_output(ExampleEntry)
    def list_examples():
        yield [ExampleEntry(hostname="node01", state="running", health="OK")]

DEFAULT selects every field without HIDDEN; ALL includes every field, and HIDDEN
selects only the fields carrying that tag. Other groups select their explicit
members, including hidden fields: HC above selects health and diagnostics.
SIMPLE works the same way. Group names are case-insensitive; field names are
case-sensitive. Selection supports combinations such as DEFAULT,+diagnostics,-state.

ClassVar settings are excluded from columns. Use default_sort to supply the initial
--sort default values; sort fields need not be displayed.

Commands must yield homogeneous lists of declared Entry types. Wrap a list in
TableEntries(entries, title="...") to give its table a title. For different
schemas, declare @table_output(FirstEntry, SecondEntry) and yield each type in
its own list. detail=True defaults to per-entry tables with all columns.
Each yielded list is rendered immediately, with a separate JSON/YAML/CSV block.
Rendered tables are separated by a blank line in every format.
"""

import csv
import json
from collections.abc import Iterator
from dataclasses import field, fields
from enum import StrEnum
from functools import wraps

import click
import yaml
from click.shell_completion import CompletionItem
from ClusterShell.NodeSet import NodeSet
from rich.console import Console
from rich.table import Table
from rich.text import Text


class ColumnGroup(StrEnum):
    """Named column groups used in Entry field metadata."""

    HIDDEN = "HIDDEN"
    HC = "HC"
    SIMPLE = "SIMPLE"


def grouped_column(*groups: ColumnGroup):
    """Declare column groups for a field defaulting to None."""
    return field(default=None, metadata={"tags": groups})


class TableEntries(list):
    """A yielded list with a title for its table."""

    def __init__(self, entries, title):
        super().__init__(entries)
        self.title = title


def select_columns(schemas, specification):
    """Apply column and group selections to each schema, preserving selection order.

    Return entry types mapped to lists of dataclass fields; omit columns absent
    from each schema.
    """
    groups = {}
    for entry_type, schema in schemas.items():
        tagged = {"ALL": list(schema.values()), ColumnGroup.HIDDEN: []}
        for column in schema.values():
            for tag in column.metadata.get("tags", ()):
                tagged.setdefault(tag, []).append(column)
        tagged["DEFAULT"] = [column for column in schema.values() if ColumnGroup.HIDDEN not in column.metadata.get("tags", ())]
        groups[entry_type] = tagged
    names = list(dict.fromkeys(name for schema in schemas.values() for name in schema))
    tags = set().union(*groups.values())
    selected = {entry_type: [] for entry_type in schemas}
    operation = "+"
    for token in (specification or "DEFAULT").split(","):
        token = token.strip()
        if not token:
            raise click.BadParameter("Column names cannot be empty", param_hint="--columns")
        if token[0] in "+-":
            operation, token = token[0], token[1:]
        if token.upper() in tags:
            columns = {entry_type: tagged.get(token.upper(), []) for entry_type, tagged in groups.items()}
        elif token in names:
            columns = {entry_type: [schema[token]] if token in schema else [] for entry_type, schema in schemas.items()}
        else:
            raise click.BadParameter(
                f"Unknown column or group {token!r}. Columns: {', '.join(names)}; "
                f"groups: {', '.join(sorted(tags))}", param_hint="--columns",
            )
        for entry_type, applicable in columns.items():
            selected_columns = selected[entry_type]
            for column in applicable:
                if operation == "-":
                    if column in selected_columns:
                        selected_columns.remove(column)
                elif column not in selected_columns:
                    selected_columns.append(column)
    if not any(selected.values()):
        raise click.BadParameter("Select at least one column", param_hint="--columns")
    return selected


def _sort_value(value):
    if value is None:
        return (1, 0, "")
    if isinstance(value, (bool, int, float)):
        return (0, 0, value)
    if isinstance(value, (list, dict)):
        return (0, 1, json.dumps(value, sort_keys=True).casefold())
    return (0, 1, str(value).casefold())


def _table_cell(value, column):
    if value is None:
        return Text("")
    if column.metadata.get("hosts"):
        return Text(str(NodeSet.fromlist(value)))
    if isinstance(value, dict):
        return Text("\n".join(f"{key}: {item}" for key, item in value.items()))
    if isinstance(value, list):
        return Text("\n".join(str(item) for item in value))
    return Text(str(value))


def render_table(entries, columns, output_format, *, style=None, no_header=False, width=None):
    console = Console(file=click.get_text_stream("stdout"), width=width)
    if style is None:
        style = "box" if console.is_terminal else "none"
    options = {"show_lines": style == "lines", "title": getattr(entries, "title", None)}
    if style == "none":
        options["box"] = None
    if output_format == "node":
        for entry in entries:
            table = Table(show_header=False, **options)
            for column in columns:
                table.add_row(Text(column.name), _table_cell(getattr(entry, column.name), column))
            console.print(table)
    else:
        table = Table(show_header=not no_header, **options)
        for column in columns:
            table.add_column(column.name)
        for entry in entries:
            table.add_row(*[
                _table_cell(getattr(entry, column.name), column) for column in columns
            ])
        console.print(table)


def table_output(entry_type, *other_entry_types, detail=False):
    """Render each yielded list using its declared Entry schema; titles are optional.

    Pass one or more dataclass types defining the available columns. The decorated
    function must yield lists containing instances of one declared type per list.
    Wrap a list in TableEntries to provide a title. See the module docstring for
    an example.
    """
    schemas = {
        registered: {column.name: column for column in fields(registered)}
        for registered in (entry_type, *other_entry_types)
    }
    names = list(dict.fromkeys(name for schema in schemas.values() for name in schema))
    groups = sorted({tag for schema in schemas.values() for column in schema.values() for tag in column.metadata.get("tags", ())})

    def complete_columns(ctx, param, incomplete):
        prefix, separator, current = incomplete.rpartition(",")
        choices = names if param.name == "sort" else list(dict.fromkeys(["ALL", "DEFAULT", ColumnGroup.HIDDEN, "LIST", *groups, *names]))
        operation = current[:1] if current.startswith(("+", "-")) else ""
        current = current[len(operation):]
        return [
            CompletionItem(f"{prefix}{separator}{operation}{name}")
            for name in choices
            if name.startswith(current)
        ]

    def columns_callback(ctx, param, value):
        if ctx.resilient_parsing:
            return []
        if value.upper() == "LIST":
            click.echo("\n".join(names))
            ctx.exit()
        return select_columns(schemas, value)

    def sort_callback(ctx, param, value):
        selected = list(dict.fromkeys(name.strip() for name in value.split(","))) if value else []
        for name in selected:
            if name not in names:
                raise click.BadParameter(f"Unknown sort column {name!r}")
        return selected

    def decorator(command):
        @click.option("--format", "output_format", type=click.Choice(["tabular", "node", "csv", "json", "yaml"]),
                      default="node" if detail else "tabular", show_default=True, help="Output format.")
        @click.option("--columns", default="ALL" if detail else "DEFAULT", show_default=True,
                      callback=columns_callback, shell_complete=complete_columns, is_eager=True,
                      help="Comma-separated columns or tagged groups; ALL, DEFAULT, HIDDEN, LIST; +/- to add/remove.")
        @click.option("--sort", callback=sort_callback, shell_complete=complete_columns,
                      default=",".join(getattr(entry_type, "default_sort", ())) or None,
                      help="Comma-separated sort columns (ascending; nulls last).")
        @click.option("--style", type=click.Choice(["lines", "box", "none"]), help="Table border style.")
        @click.option("--no-header", is_flag=True, help="Omit table/CSV headers.")
        @click.option("--width", type=click.IntRange(min=1), help="Table width; defaults to terminal width.")
        @wraps(command)
        def wrapper(*args, output_format, columns, sort, style, no_header, width, **kwargs):
            tables = command(*args, **kwargs)
            if not isinstance(tables, Iterator):
                raise TypeError(f"{command.__name__} must yield lists of entries")
            first_table = True
            for entries in tables:
                if not isinstance(entries, list):
                    raise TypeError(f"{command.__name__} must yield lists of entries")
                batch_type = type(entries[0]) if entries else entry_type
                if batch_type not in columns or any(type(entry) is not batch_type for entry in entries):
                    raise TypeError(f"{command.__name__} must yield homogeneous lists of declared Entry types")
                selected = columns[batch_type]
                if not selected:
                    continue
                if not first_table:
                    click.echo()
                first_table = False
                if sort:
                    entries.sort(key=lambda entry: tuple(_sort_value(getattr(entry, name, None)) for name in sort))
                if output_format in ("json", "yaml", "csv"):
                    records = [{column.name: getattr(entry, column.name) for column in selected} for entry in entries]
                    if output_format == "json":
                        click.echo(json.dumps(records, indent=2))
                    elif output_format == "yaml":
                        click.echo(yaml.safe_dump(records, sort_keys=False, explicit_start=True), nl=False)
                    elif output_format == "csv":
                        stream = click.get_text_stream("stdout")
                        writer = csv.DictWriter(stream, fieldnames=[column.name for column in selected], dialect="unix")
                        if not no_header:
                            writer.writeheader()
                        writer.writerows({
                            name: json.dumps(value) if isinstance(value, (list, dict)) else value
                            for name, value in record.items()
                        } for record in records)
                        stream.flush()
                else:
                    render_table(entries, selected, output_format, style=style, no_header=no_header, width=width)

        return wrapper
    return decorator
