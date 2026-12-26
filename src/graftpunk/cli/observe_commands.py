"""The ``gp observe`` sub-app: every command, and the shared run resolver.

Owns ``observe_app`` and all eight commands (``list``, ``show``, ``clean``,
``go``, ``interactive``, ``digest``, ``fixtures``, ``probe``). ``main.py``
imports the sub-app and attaches it; the browser machinery the capture commands
drive lives in the leaf module ``observe_browser``.
"""

from __future__ import annotations

import asyncio
import fnmatch
import math
import shutil
from pathlib import Path
from typing import Annotated, NoReturn
from urllib.parse import urlparse

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from graftpunk.cli.errors import needs_browser_stack
from graftpunk.cli.observe_browser import run_observe_go, run_observe_interactive
from graftpunk.cli.plugin_commands import resolve_session_name_or_exit
from graftpunk.console import err_console
from graftpunk.devtools.captures import (
    IgnoreFileReadError,
    can_reach,
    ensure_ignored,
    find_repo_root,
    is_existing_directory,
    is_tracked,
    write_sidecar,
)
from graftpunk.devtools.captures_rule import CAPTURES_DIR
from graftpunk.devtools.probe_secrets import plan_for
from graftpunk.har.digest import (
    DigestSource,
    RunDigest,
    body_params,
    digest,
    endpoint_key,
    endpoint_template,
    entry_operations,
    flagged_reasons_of,
    flagged_values_of,
    redacted_names_of,
)
from graftpunk.har.logged_out import LOGGED_OUT_FILE, describe_summary
from graftpunk.har.naming import (
    UNNAMED_CONTENT_TYPE,
    EndpointSpecError,
    capture_filename,
    capture_slug,
    capture_text,
    fixture_order,
    parse_endpoint_key,
)
from graftpunk.har.parser import HAREntry, HARParseError, parse_har_file
from graftpunk.har.probe_select import (
    MissingUserAgentError,
    ProbeItem,
    describe_plan,
    describe_request,
)
from graftpunk.har.report import (
    DEFAULT_ENDPOINT_LIMIT,
    render_endpoints_json,
    render_json,
    render_markdown,
)
from graftpunk.logging import get_logger
from graftpunk.observe import OBSERVE_BASE_DIR
from graftpunk.observe import probe as probe_module  # observe_probe is the command's name
from graftpunk.observe.storage import run_dir_of, session_dirname
from graftpunk.plugins import infer_site_name
from graftpunk.session_context import resolve_session
from graftpunk.session_identity import split_session_name, validate_session_name
from graftpunk.testing.recorded import RunUnreadableError
from graftpunk.testing.sidecar import ObserveRun, SidecarError

console = Console(emoji=False)
LOG = get_logger(__name__)

_DEFAULT_FIXTURE_LIMIT = 5

observe_app = typer.Typer(
    name="observe",
    help="View and manage observability data (HAR, screenshots, logs).",
)


def resolve_run(session_name: str, run_id: str | None) -> Path:
    """The run directory (session[, run]) means: the newest run when *run_id* is omitted.

    Runs are looked up under this module's ``OBSERVE_BASE_DIR`` binding.

    Raises:
        typer.Exit: No runs exist for the session, or the named run is missing.
    """
    session_dir = OBSERVE_BASE_DIR / session_dirname(session_name)
    if not session_dir.is_dir():
        console.print(f"[red]No runs found for session '{escape(session_name)}'[/red]")
        raise typer.Exit(1)

    if run_id is None:
        run_dirs = sorted(d for d in session_dir.iterdir() if d.is_dir())
        if not run_dirs:
            console.print(f"[red]No runs found for session '{escape(session_name)}'[/red]")
            raise typer.Exit(1)
        return run_dirs[-1]

    run_dir = run_dir_of(session_name, run_id, base_dir=OBSERVE_BASE_DIR)
    if not run_dir.exists():
        console.print(
            f"[red]Run '{escape(run_id)}' not found for session '{escape(session_name)}'[/red]"
        )
        raise typer.Exit(1)
    return run_dir


def _refuse_write(path: Path, exc: OSError) -> NoReturn:
    """Report an unwritable *path* as a refusal, not as a Rich traceback.

    Every CLI refusal is a red line and exit 1: an unwritable ``--output`` or
    ``--out`` directory is the user's to correct.
    """
    target = exc.filename or str(path)
    reason = exc.strerror or str(exc)
    console.print(f"[red]Could not write {escape(str(target))}: {escape(reason)}[/red]")
    raise typer.Exit(1) from None


def _refuse_recording(reason: object) -> NoReturn:
    """One line naming the HAR and why it could not be read, then exit 1: the
    words ``gp plugin new --from-run`` and ``gp plugin add-command`` print for
    the same file (#217). *reason* is a parser error, whose text already names
    the file once, or a FileNotFoundError's."""
    console.print(f"[red]Could not read the recording: {escape(str(reason))}[/red]", soft_wrap=True)
    raise typer.Exit(1)


def _digest_source(session_name: str | None, run_id: str | None, har: Path | None) -> DigestSource:
    if har is not None and session_name is not None:
        console.print("[red]Pass a session or --har, not both.[/red]")
        raise typer.Exit(1)
    if har is not None:
        return DigestSource.from_har(har)
    if session_name is None:
        console.print("[red]Session name required, or pass --har.[/red]")
        raise typer.Exit(1)
    run_dir = resolve_run(session_name, run_id)
    return DigestSource.from_run_dir(run_dir, session=session_name, run_id=run_dir.name)


def print_ignored_probe(run_digest: RunDigest) -> None:
    """Say on stderr that the run's ``logged-out.json`` was ignored, when it was."""
    if run_digest.logged_out_ignored is not None:
        line = escape(run_digest.logged_out_ignored.line)
        err_console.print(line, soft_wrap=True, highlight=False)


def digest_cmd(
    session: Annotated[str | None, typer.Argument(metavar="SESSION")] = None,
    run: Annotated[str | None, typer.Argument(metavar="RUN_ID")] = None,
    har: Annotated[
        Path | None, typer.Option("--har", help="Digest a bare HAR file instead of a run")
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the complete digest as JSON")
    ] = False,
    endpoints_json: Annotated[
        bool,
        typer.Option(
            "--endpoints-json",
            help="Print the versioned endpoint projection a program reads (uncapped)",
        ),
    ] = False,
    all_hosts: Annotated[
        bool,
        typer.Option("--all-hosts", help="Model every host, not just the primary host's domain"),
    ] = False,
    limit: Annotated[
        int, typer.Option("--limit", min=1, help="Max endpoints in the markdown form")
    ] = DEFAULT_ENDPOINT_LIMIT,
    output: Annotated[
        Path | None, typer.Option("--output", help="Write to a file instead of stdout")
    ] = None,
) -> None:
    """Read a HAR (a run or a bare file) into a readable digest of hosts, endpoints, login, and
    tokens."""
    if as_json and endpoints_json:
        # On stderr: a caller asking for JSON reads stdout as JSON.
        err_console.print("[red]Pass --json or --endpoints-json, not both.[/red]")
        raise typer.Exit(1)
    source = _digest_source(session, run, har)
    try:
        result = digest(source, all_hosts=all_hosts)
    except (FileNotFoundError, HARParseError) as exc:
        _refuse_recording(exc)
    if as_json or endpoints_json:
        # The markdown form has the line in its text; JSON has no place for it.
        print_ignored_probe(result)
    if endpoints_json:
        text = render_endpoints_json(result)
    elif as_json:
        text = render_json(result)
    else:
        text = render_markdown(result, limit=limit)
    if output is not None:
        try:
            output.write_text(text, encoding="utf-8")
        except OSError as exc:
            _refuse_write(output, exc)
        console.print(f"[green]Digest written:[/green] {escape(str(output))}")
    else:
        # soft_wrap=True: Console.print's default wrapping breaks a long
        # unbroken token (e.g. a HAR path) mid-word, corrupting --json output
        # (found running TestDigestCommand.test_digest_json_flag: the printed
        # text failed json.loads because a path was hard-wrapped inside a
        # string value; deviation from the brief, which omitted soft_wrap).
        console.print(text, markup=False, highlight=False, emoji=False, soft_wrap=True)


Pattern = tuple[str, str, str]
"""A ``--match`` value as :func:`graftpunk.har.naming.parse_endpoint_key` reads it:
method, template (a glob), and GraphQL operation (a glob, or empty)."""


def _matches_template(
    entry_method: str, entry_template: str, entry_operation: str, endpoint: Pattern
) -> bool:
    """True when the entry is *endpoint*: the same method, a template equal to the
    pattern's or matching it as a glob, and, for a pattern naming a GraphQL operation,
    an operation equal to it or matching it as a glob; a pattern naming none matches
    only an entry that carries none (#367). *endpoint* is
    :func:`parse_endpoint_key`'s triple; this function never splits a pattern
    itself."""
    method, template, operation = endpoint
    if method != entry_method:
        return False
    if not (entry_template == template or fnmatch.fnmatch(entry_template, template)):
        return False
    if not operation:
        return not entry_operation
    return bool(entry_operation) and (
        entry_operation == operation or fnmatch.fnmatchcase(entry_operation, operation)
    )


def _parsed_matches(patterns: list[str]) -> list[Pattern]:
    """Every ``--match`` value as its triple, refusing the first that does not parse."""
    parsed: list[Pattern] = []
    for pattern in patterns:
        try:
            parsed.append(parse_endpoint_key(pattern))
        except EndpointSpecError as exc:
            console.print(f"[red]--match: {escape(str(exc))}[/red]")
            raise typer.Exit(1) from None
    return parsed


def _entry_operation(entry: HAREntry) -> tuple[str, tuple[str, ...]]:
    """*entry*'s GraphQL operation, empty when it carries none, and, for a batch,
    the operations it carries (it is never written: its response answers them all)."""
    operations = entry_operations(entry)
    if any(operation.batched for operation in operations):
        return "", tuple(dict.fromkeys(operation.name for operation in operations))
    return (operations[0].name if operations else ""), ()


def _capture_text(entry: HAREntry) -> str | None:
    """*entry*'s fixture text, by :func:`graftpunk.har.naming.capture_text`."""
    return capture_text(entry.response.body, entry.response.status)


def _family_patterns(
    run_digest: RunDigest, endpoints: list[Pattern]
) -> dict[tuple[str, str], list[Pattern]]:
    """Each ``(method, member template)`` of a family row whose own template a
    ``--match`` names exactly, to those patterns. The member's recordings are written
    under the member's own template: a generated family command's test passes a
    recorded member's value, so it reads that member's fixture. A glob never names a
    family row, and neither does a pattern naming a GraphQL operation."""
    named = set(endpoints)
    patterns: dict[tuple[str, str], list[Pattern]] = {}
    for endpoint in run_digest.endpoints:
        for method in endpoint.methods:
            pattern = (method, endpoint.template, "")
            if endpoint.family_members and pattern in named:
                for member in endpoint.family_members:
                    patterns.setdefault((method, member), []).append(pattern)
    return patterns


def _hits(
    method: str,
    template: str,
    operation: str,
    endpoints: list[Pattern],
    families: dict[tuple[str, str], list[Pattern]],
) -> list[Pattern]:
    """The ``--match`` patterns an entry filed under *method*, *template* and
    *operation* answers: each one matching it, and each family row it is a member of
    (:func:`_family_patterns`; never for an operation)."""
    hits = [e for e in endpoints if _matches_template(method, template, operation, e)]
    return hits if operation else hits + families.get((method, template), [])


def _colliding_file_names(
    entries: list[HAREntry],
    run_digest: RunDigest,
    endpoints: list[Pattern],
    families: dict[tuple[str, str], list[Pattern]],
) -> dict[str, set[str]]:
    """The capture stems two or more matched endpoints would share (``/a_b`` and
    ``/a/b`` both name ``get_a_b``, whatever each one's extension), each with those
    endpoints: ``FixtureSession`` looks a fixture up by stem."""
    keys_by_name: dict[str, set[str]] = {}
    # Keyed on the folded stem, printed as the first real stem seen under it.
    shown: dict[str, str] = {}
    for entry in entries:
        try:
            path = urlparse(entry.request.url).path or "/"
        except ValueError:
            continue
        template = endpoint_template(run_digest, path)
        method = entry.request.method.upper()
        operation, batch = _entry_operation(entry)
        if batch or _capture_text(entry) is None:
            continue
        if not _hits(method, template, operation, endpoints, families):
            continue
        # Case-folded: on a case-insensitive filesystem get_Users and get_users
        # are one file.
        stem = capture_slug(method, template, operation)
        name = stem.casefold()
        shown.setdefault(name, stem)
        keys_by_name.setdefault(name, set()).add(endpoint_key(method, template, operation))
    return {shown[name]: keys for name, keys in keys_by_name.items() if len(keys) > 1}


def fixtures_cmd(
    session: Annotated[str, typer.Argument(metavar="SESSION")],
    run: Annotated[str | None, typer.Argument(metavar="RUN_ID")] = None,
    match: Annotated[
        list[str],
        typer.Option(
            "--match", help='"METHOD template" or "METHOD template (Operation)" (repeatable)'
        ),
    ] = [],  # noqa: B006 - Typer reads this default at decoration time, never mutated per-call
    out: Annotated[Path | None, typer.Option("--out", help=f"Defaults to ./{CAPTURES_DIR}")] = None,
    limit: Annotated[
        int, typer.Option("--limit", min=1, help="Max files per matched template")
    ] = _DEFAULT_FIXTURE_LIMIT,
    allow_tracked: Annotated[
        bool, typer.Option("--allow-tracked", help="Write even onto a tracked path")
    ] = False,
) -> None:
    """Write captured response bodies exactly as recorded, named for deriving test fixtures.

    Only text bodies are written: an entry the capture holds no text for (an image, a
    font, any binary response) is named on stdout and skipped.
    """
    if not match:
        console.print("[red]--match is required (repeatable).[/red]")
        raise typer.Exit(1)
    endpoints = _parsed_matches(match)

    run_dir = resolve_run(session, run)
    har_path = run_dir / "network.har"

    target_dir = out if out is not None else Path.cwd() / CAPTURES_DIR

    # Everything read from the run comes before any write: a digest that fails
    # must not leave an edited .gitignore or an empty target behind.
    try:
        entries = parse_har_file(har_path).entries
        run_digest = digest(
            DigestSource.from_run_dir(run_dir, session=session, run_id=run_dir.name)
        )
    except (FileNotFoundError, HARParseError) as exc:
        _refuse_recording(exc)
    flagged = flagged_reasons_of(run_digest, entries)
    # Held in memory only: the sidecar records names, never these values.
    recorded_values = flagged_values_of(run_digest, entries)
    redacted = redacted_names_of(run_digest, entries)
    # The run as the fixtures check finds it on this machine (the plugin's session
    # directories, then the run id), to compare the fixture with its values.
    try:
        # The plugin part only: an account label is never committed.
        plugin_part, _label = split_session_name(session)
        observe_run: ObserveRun | None = ObserveRun(plugin=plugin_part, run=run_dir.name)
    except SidecarError:
        # A directory gp observe did not name (one made by hand): the sidecars
        # name no run, and the fixtures check compares names only.
        observe_run = None
        console.print(
            f"[yellow]Run '{escape(run_dir.name)}' of session '{escape(session)}' cannot "
            "be named in a sidecar; the sidecars will not name it.[/yellow]",
            soft_wrap=True,
        )

    if not allow_tracked and is_existing_directory(target_dir):
        tracked = [p for p in sorted(target_dir.rglob("*")) if p.is_file() and is_tracked(p)]
        if tracked:
            console.print("[red]Refusing to write: these paths are tracked by git:[/red]")
            for path in tracked:
                console.print(f"  {escape(str(path))}", soft_wrap=True)
            console.print("[dim]Pass --allow-tracked to write anyway.[/dim]")
            raise typer.Exit(1)

    # Below the tracked-path check: the ignore line exists to protect files
    # this command is about to write, so a refusal must not leave an edited
    # .gitignore behind.
    repo_root = find_repo_root(target_dir)
    if repo_root is not None:
        try:
            relative = str(target_dir.resolve().relative_to(repo_root))
        except ValueError:
            relative = CAPTURES_DIR
        gitignore = repo_root / ".gitignore"
        try:
            added = ensure_ignored(repo_root, relative)
        except IsADirectoryError:
            console.print(
                f"[red]Refusing to write {escape(str(gitignore))}: it is a directory, "
                "not a file[/red]",
                soft_wrap=True,
            )
            raise typer.Exit(1) from None
        except UnicodeDecodeError:
            # The same refusal gp plugin new gives this file.
            console.print(
                f"[red]Refusing to write {escape(str(gitignore))}: it is not UTF-8 text[/red]",
                soft_wrap=True,
            )
            raise typer.Exit(1) from None
        except OSError as exc:
            # Which step failed: a read never changed the file; an append may have.
            step = "read" if isinstance(exc, IgnoreFileReadError) else "write"
            reason = exc.strerror or str(exc)
            console.print(
                f"[red]Could not {step} {escape(str(gitignore))}: {escape(reason)}[/red]",
                soft_wrap=True,
            )
            raise typer.Exit(1) from None
        if added:
            console.print(f"[dim]Added '{escape(relative)}/' to .gitignore[/dim]")
    elif not can_reach(target_dir):
        console.print(
            f"[yellow]Cannot reach {escape(str(target_dir))} to check whether it is in a "
            "git work tree.[/yellow]",
            soft_wrap=True,
        )
    else:
        console.print(
            "[yellow]Not inside a git work tree: nothing protects this directory "
            "from being committed.[/yellow]"
        )

    families = _family_patterns(run_digest, endpoints)
    collisions = _colliding_file_names(entries, run_digest, endpoints, families)
    if collisions:
        for filename, keys in sorted(collisions.items()):
            console.print(
                f"[red]Refusing to write {escape(filename)}: "
                f"{escape(' and '.join(sorted(keys)))} would share that fixture name. "
                "Narrow --match to one of them.[/red]",
                soft_wrap=True,
                highlight=False,
            )
        raise typer.Exit(1)

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _refuse_write(target_dir, exc)
    per_template_count: dict[str, int] = {}
    written: list[Path] = []
    matched: set[Pattern] = set()
    # Each row's fixture recording is written first, so it takes the unsuffixed
    # name a generated test reads. fixture_order (content type, then body) orders
    # the rest; fixture_index names the digest's own choice by its exact HAR entry,
    # ahead of that, so an out-of-scope or a static entry sharing the same method
    # and template (fixture_order alone cannot tell those apart from an entry the
    # digest actually kept) never outranks it. The sort is stable. A row is keyed
    # by its GraphQL operation too (#367).
    # FixtureSession templates a request path by the generic rule alone, so each
    # file of a family the digest collapsed further records that family, and a
    # request for any member finds it (#213). Decided per endpoint, from every
    # member the collapse took in, never from the one entry written: an id-shaped
    # member (/products/1001) templates generically on its own.
    families_collapsed = {
        template for raw, template in run_digest.collapsed_templates.items() if raw != template
    }
    fixture_types = {
        (method, endpoint.template, endpoint.operation): endpoint.fixture_content_type
        for endpoint in run_digest.endpoints
        for method in endpoint.methods
    }
    fixture_index = {
        (method, endpoint.template, endpoint.operation): endpoint.fixture_entry_index
        for endpoint in run_digest.endpoints
        for method in endpoint.methods
        if endpoint.fixture_entry_index is not None
    }
    operations = [_entry_operation(entry) for entry in entries]

    def written_first(indexed: tuple[int, HAREntry]) -> tuple[int, int, int, int]:
        entry_index, entry = indexed
        try:
            path = urlparse(entry.request.url).path or "/"
        except ValueError:
            path = "/"
        operation = operations[entry_index][0]
        key = (entry.request.method.upper(), endpoint_template(run_digest, path), operation)
        is_the_fixture = entry_index == fixture_index.get(key)
        type_rank, body_rank = fixture_order(
            _capture_text(entry), entry.response.content_type or "", fixture_types.get(key, "")
        )
        return (0 if is_the_fixture else 1, type_rank, body_rank, entry_index)

    for entry_index, entry in sorted(enumerate(entries), key=written_first):
        try:
            path = urlparse(entry.request.url).path or "/"
        except ValueError:
            # A URL urlparse cannot split: the digest dropped it as an error too.
            continue
        # The digest's own template, collapse included: --match takes the
        # template the digest printed, and a generated test looks for the file
        # named after it.
        template = endpoint_template(run_digest, path)
        method = entry.request.method.upper()
        operation, batch = operations[entry_index]
        if batch:
            batch_hits = [
                pattern
                for name in batch
                for pattern in _hits(method, template, name, endpoints, families)
            ]
            if batch_hits:
                matched.update(batch_hits)
                console.print(
                    f"[dim]Skipped a batch of {escape(', '.join(batch))} on "
                    f"{escape(method)} {escape(template)}: its response answers every "
                    "operation of the batch at once, so it is no operation's fixture[/dim]",
                    soft_wrap=True,
                )
            continue
        hits = _hits(method, template, operation, endpoints, families)
        if not hits:
            continue
        matched.update(hits)
        key = endpoint_key(method, template, operation)
        content_type = entry.response.content_type or UNNAMED_CONTENT_TYPE
        text = _capture_text(entry)
        if text is None:
            # A capture holds no text for a binary response, and writing
            # `body or ""` put a zero-byte file on disk that reads as a real
            # (empty) fixture.
            console.print(
                f"[dim]Skipped {escape(key)}: no text body ({escape(content_type)})[/dim]"
            )
            continue

        seen = per_template_count.get(key, 0)
        if seen >= limit:
            continue
        per_template_count[key] = seen + 1

        filename = capture_filename(method, template, content_type, operation)
        if seen > 0:
            # "#" never occurs in a path (it starts the fragment), so a repeat
            # cannot take the name of a template with a numeric last segment.
            stem, _, ext = filename.rpartition(".")
            filename = f"{stem}#{seen}.{ext}"
        file_path = target_dir / filename
        try:
            file_path.write_text(text, encoding="utf-8")
            write_sidecar(
                file_path,
                status=entry.response.status,
                content_type=content_type,
                body_params=body_params(entry),
                flagged_reasons=flagged,
                flagged_values=recorded_values,
                redacted_names=redacted,
                observe_run=observe_run,
                graphql_operation=operation or None,
                endpoint_family=template if template in families_collapsed else None,
            )
        except OSError as exc:
            _refuse_write(file_path, exc)
        written.append(file_path)
        # soft_wrap: see digest_cmd. A path listing that breaks mid-word at 80
        # columns cannot be copied.
        console.print(f"[green]Wrote:[/green] {escape(str(file_path))}", soft_wrap=True)

    for pattern in endpoints:
        if pattern not in matched:
            method, template, operation = pattern
            console.print(
                f"[yellow]No entries matched --match "
                f"{escape(endpoint_key(method, template, operation))}.[/yellow]",
                soft_wrap=True,
                highlight=False,
            )
            if not operation and _has_operations(run_digest, method, template):
                console.print(
                    f"[yellow]Its GraphQL requests are rows of their own: name one, as in "
                    f'--match "{escape(method)} {escape(template)} (OperationName)", or all '
                    f'of them with --match "{escape(method)} {escape(template)} (*)".[/yellow]',
                    soft_wrap=True,
                    highlight=False,
                )


def _has_operations(run_digest: RunDigest, method: str, template: str) -> bool:
    """True when a row of *run_digest* matching *method* and *template* (a glob) is a
    GraphQL operation's."""
    return any(
        endpoint.operation
        and method in endpoint.methods
        and (endpoint.template == template or fnmatch.fnmatch(endpoint.template, template))
        for endpoint in run_digest.endpoints
    )


# Attached here, above the decorated commands below, because Typer lists
# commands in attachment order and these two led `gp observe --help` when
# main.py called register() before defining the rest.
observe_app.command("digest")(digest_cmd)
observe_app.command("fixtures")(fixtures_cmd)


@observe_app.callback(invoke_without_command=True)
def observe_callback(
    ctx: typer.Context,
    session: Annotated[
        str | None,
        typer.Option(
            "--session",
            "-s",
            help=(
                "Session name to scope observe commands to; with --no-session, the name "
                "a recording is filed under"
            ),
        ),
    ] = None,
    no_session: Annotated[
        bool,
        typer.Option("--no-session", help="Run without loading a cached session"),
    ] = False,
) -> None:
    """View and manage observability data (HAR, screenshots, logs)."""
    obj = ctx.ensure_object(dict)
    obj["observe_no_session"] = no_session

    if no_session:
        # Only an explicit --session names the run: GRAFTPUNK_SESSION and
        # `gp session use` name a session to load, which --no-session turns off.
        if session is not None:
            _check_run_name(session)
        obj["observe_session"] = session
    else:
        resolved = resolve_session(session)
        if resolved and session:
            resolved = resolve_session_name_or_exit(resolved)
        obj["observe_session"] = resolved
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit(0)


def _check_run_name(name: str) -> None:
    """Exit 1 unless *name* can file a ``--no-session`` recording: a session
    name without an account label (#210). ``myshop@alice`` names an account to load,
    which ``--no-session`` turns off, so which run it means is ambiguous."""
    try:
        validate_session_name(name)
    except ValueError as exc:
        console.print(f"[red]--session {escape(name)}: {escape(str(exc))}[/red]", soft_wrap=True)
        raise typer.Exit(1) from None
    base, label = split_session_name(name)
    if label is not None:
        console.print(
            f"[red]--session {escape(name)} names an account, and --no-session loads "
            f"none. To file the recording under the plugin's name, use "
            f"--session {escape(base)} --no-session; to record as that account, "
            f"drop --no-session.[/red]",
            soft_wrap=True,
        )
        raise typer.Exit(1)


@observe_app.command("list")
def observe_list(ctx: typer.Context) -> None:
    """List all observability runs."""
    if not OBSERVE_BASE_DIR.exists():
        console.print("[dim]No observe data found.[/dim]")
        return

    observe_session = ctx.ensure_object(dict).get("observe_session")

    runs: list[tuple[str, str]] = []
    if observe_session:
        # The writer (opt-in login capture) slugifies the session name into
        # its run-dir name (e.g. "myshop@alice" -> "myshop-alice"); the
        # lookup must apply the identical transformation or labelled runs
        # are undiscoverable (#151).
        session_dir = OBSERVE_BASE_DIR / session_dirname(observe_session)
        if session_dir.is_dir():
            for run_dir in sorted(session_dir.iterdir()):
                if run_dir.is_dir():
                    runs.append((session_dir.name, run_dir.name))
    else:
        for session_dir in sorted(OBSERVE_BASE_DIR.iterdir()):
            if not session_dir.is_dir():
                continue
            for run_dir in sorted(session_dir.iterdir()):
                if run_dir.is_dir():
                    runs.append((session_dir.name, run_dir.name))

    if not runs:
        console.print("[dim]No observe runs found.[/dim]")
        return

    table = Table(
        title="Observe Runs",
        title_style="bold",
        header_style="bold cyan",
        border_style="dim",
    )
    table.add_column("Session", style="cyan")
    table.add_column("Run ID", style="white")

    for session_name, run_id in runs:
        table.add_row(escape(session_name), escape(run_id))

    console.print(table)
    console.print(f"\n[dim]{len(runs)} run(s)[/dim]")


@observe_app.command("show")
def observe_show(
    ctx: typer.Context,
    session_name: Annotated[
        str | None,
        typer.Argument(help="Session name to show runs for", metavar="SESSION"),
    ] = None,
    run_id: Annotated[
        str | None,
        typer.Argument(help="Specific run ID (default: latest)", metavar="RUN_ID"),
    ] = None,
) -> None:
    """Show details of an observability run."""
    if session_name is None:
        session_name = ctx.ensure_object(dict).get("observe_session")
    if session_name is None:
        console.print("[red]Session name required. Use --session or pass SESSION argument.[/red]")
        raise typer.Exit(1)
    run_dir = resolve_run(session_name, run_id)

    info = f"[bold]{escape(session_name)}[/bold] / {escape(run_dir.name)}\n"
    info += f"[dim]Path:[/dim] {escape(str(run_dir))}\n"

    # List files in the run directory
    files = sorted(run_dir.iterdir())
    file_list = []
    for f in files:
        if f.is_dir():
            subfiles = list(f.iterdir())
            file_list.append(f"  {escape(f.name)}/ ({len(subfiles)} files)")
        else:
            size = f.stat().st_size
            file_list.append(f"  {escape(f.name)} ({size} bytes)")

    if file_list:
        info += "[dim]Contents:[/dim]\n" + "\n".join(file_list)

    console.print(Panel(info.strip(), border_style="cyan"))


_MAX_PROBE_DELAY = 3600


def _check_delay(value: float) -> float:
    """Refuse a ``--delay`` that ``time.sleep`` would raise on after the first request had
    already gone out. A callback because ``min`` and ``max`` let ``nan`` through."""
    if not (math.isfinite(value) and 0 <= value <= _MAX_PROBE_DELAY):
        raise typer.BadParameter(f"must be between 0 and {_MAX_PROBE_DELAY} seconds")
    return value


@observe_app.command("probe")
def observe_probe(
    ctx: typer.Context,
    session_name: Annotated[
        str | None,
        typer.Argument(help="Session name whose run to probe", metavar="SESSION"),
    ] = None,
    run_id: Annotated[
        str | None,
        typer.Argument(help="Specific run ID (default: latest)", metavar="RUN_ID"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Send without asking first")] = False,
    limit: Annotated[int, typer.Option("--limit", min=1, help="Max endpoints to probe")] = 50,
    delay: Annotated[
        float,
        typer.Option(
            "--delay",
            callback=_check_delay,
            help=f"Seconds to wait between requests (0 to {_MAX_PROBE_DELAY})",
        ),
    ] = 1.0,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the plan and send nothing")
    ] = False,
) -> None:
    """Replay the run's safe requests without the session and record what each endpoint answers
    logged out."""
    if session_name is None:
        session_name = ctx.ensure_object(dict).get("observe_session")
    if session_name is None:
        console.print("[red]Session name required. Use --session or pass SESSION argument.[/red]")
        raise typer.Exit(1)
    run_dir = resolve_run(session_name, run_id)
    source = DigestSource.from_run_dir(run_dir, session=session_name, run_id=run_dir.name)
    try:
        har = parse_har_file(source.har_path).entries
        run_digest = digest(source)
    except (FileNotFoundError, HARParseError) as exc:
        _refuse_recording(exc)
    try:
        plan = plan_for(run_digest, har, limit=limit)
    except RunUnreadableError as exc:
        console.print(f"[red]Could not read the run: {escape(str(exc))}[/red]", soft_wrap=True)
        raise typer.Exit(1) from None
    except MissingUserAgentError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]", soft_wrap=True)
        raise typer.Exit(1) from None

    for line in describe_plan(plan):
        console.print(escape(line), soft_wrap=True, highlight=False)
    if dry_run:
        raise typer.Exit(0)
    if plan.items and not yes:
        typer.confirm("Send these requests?", default=False, abort=True)

    def announce(number: int, item: ProbeItem) -> None:
        line = describe_request(plan, number, item)
        console.print(escape(line), soft_wrap=True, highlight=False)

    try:
        outcomes = probe_module.send(plan, delay=delay, on_request=announce)
    except KeyboardInterrupt:
        console.print("Interrupted: nothing was written.")
        raise typer.Exit(130) from None
    entries, facts = probe_module.finish(plan, outcomes)
    try:
        path = probe_module.write_logged_out(run_dir, entries, facts)
    except OSError as exc:
        # Named here: the error's own filename may be the writer's temporary file.
        target = run_dir / LOGGED_OUT_FILE
        console.print(
            f"[red]Could not write {escape(str(target))}: {escape(exc.strerror or str(exc))}[/red]",
            soft_wrap=True,
            highlight=False,
        )
        raise typer.Exit(1) from None
    console.print(f"Written: {escape(str(path))}", soft_wrap=True, highlight=False)

    written = digest(DigestSource.from_run_dir(run_dir, session=session_name, run_id=run_dir.name))
    if written.logged_out_ignored is not None:
        lines = [written.logged_out_ignored.line]
    elif written.logged_out_summary is not None:
        lines = describe_summary(written.logged_out_summary)
    else:
        console.print(
            f"[red]The file just written could not be read back: {escape(str(path))}[/red]",
            soft_wrap=True,
            highlight=False,
        )
        raise typer.Exit(1)
    for line in lines:
        console.print(escape(line), soft_wrap=True, highlight=False)


@observe_app.command("clean")
def observe_clean(
    ctx: typer.Context,
    session_name: Annotated[
        str | None,
        typer.Argument(help="Session to clean (omit to clean all)", metavar="SESSION"),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Skip confirmation prompt"),
    ] = False,
) -> None:
    """Remove observability data."""
    if session_name is None:
        session_name = ctx.ensure_object(dict).get("observe_session")
    if not OBSERVE_BASE_DIR.exists():
        console.print("[dim]No observe data to clean.[/dim]")
        return

    if session_name:
        # See observe_list: the lookup dir must match the writer's slugified name.
        target = OBSERVE_BASE_DIR / session_dirname(session_name)
        if not target.exists():
            console.print(f"[dim]No data for session '{escape(session_name)}'[/dim]")
            return
        if not force:
            confirm = typer.confirm(f"Remove observe data for '{session_name}'?")
            if not confirm:
                console.print("[dim]Cancelled[/dim]")
                return
        shutil.rmtree(target)
        console.print(f"[green]Removed observe data for '{escape(session_name)}'[/green]")
    else:
        if not force:
            confirm = typer.confirm("Remove all observe data?")
            if not confirm:
                console.print("[dim]Cancelled[/dim]")
                return
        shutil.rmtree(OBSERVE_BASE_DIR)
        console.print("[green]Removed all observe data[/green]")


def _resolve_observe_context(ctx: typer.Context, url: str) -> tuple[str, str | None]:
    """Resolve observe namespace and session name from context.

    Returns:
        Tuple of (namespace, session_name). ``session_name`` is ``None``
        when ``--no-session`` is set or no session is available. With
        ``--no-session``, the namespace is ``--session``'s name when one was given
        and otherwise inferred from *url*.

    Raises:
        typer.Exit: If no session is specified and ``--no-session`` is not set.
    """
    obj = ctx.ensure_object(dict)
    no_session = obj.get("observe_no_session", False)
    session_name: str | None = obj.get("observe_session")

    if no_session:
        if session_name:
            return session_name, None
        inferred = infer_site_name(url)
        if not inferred:
            LOG.warning("namespace_inference_failed", url=url, fallback="unknown")
            inferred = "unknown"
        return inferred, None

    if session_name:
        return session_name, session_name

    # No session and no --no-session: require a session (original behavior)
    console.print(
        "[red]No session specified. Use --session, GRAFTPUNK_SESSION, "
        "gp session use, or --no-session.[/red]"
    )
    raise typer.Exit(1)


@observe_app.command("go")
@needs_browser_stack
def observe_go(
    ctx: typer.Context,
    url: Annotated[
        str,
        typer.Argument(help="The URL to navigate to and capture"),
    ],
    wait: Annotated[
        float,
        typer.Option("--wait", "-w", help="Seconds to wait after page load"),
    ] = 3.0,
    max_body_size: Annotated[
        int,
        typer.Option(
            "--max-body-size",
            help=(
                "Largest request or response body in bytes kept in the HAR (default 5MB); "
                "a larger one is written to the run's bodies/ directory"
            ),
        ),
    ] = 5 * 1024 * 1024,
    interactive: Annotated[
        bool,
        typer.Option("--interactive", "-i", help="Keep browser open for manual exploration"),
    ] = False,
) -> None:
    """Open a URL in a browser and capture observability data.

    Opens a nodriver browser, injects cached session cookies (if available),
    navigates to the URL, and captures screenshots, page source, and HAR data.

    Use --no-session to open the browser without cookies. The run is then filed
    under the name inferred from the URL, or under NAME with --session NAME.
    """
    namespace, session_name = _resolve_observe_context(ctx, url)

    if interactive:
        from graftpunk.logging import suppress_asyncio_noise

        with suppress_asyncio_noise():
            asyncio.run(
                run_observe_interactive(namespace, url, max_body_size, session_name=session_name)
            )
        return

    asyncio.run(run_observe_go(namespace, url, wait, max_body_size, session_name=session_name))


@observe_app.command("interactive")
@needs_browser_stack
def observe_interactive(
    ctx: typer.Context,
    url: Annotated[
        str,
        typer.Argument(help="The starting URL to navigate to"),
    ],
    max_body_size: Annotated[
        int,
        typer.Option(
            "--max-body-size",
            help=(
                "Largest request or response body in bytes kept in the HAR (default 5MB); "
                "a larger one is written to the run's bodies/ directory"
            ),
        ),
    ] = 5 * 1024 * 1024,
    wrong_password_first: Annotated[
        bool,
        typer.Option(
            "--wrong-password-first",
            help=(
                "Start with a wrong-password attempt: submit the throwaway wrong password "
                "it prints, press Enter here, then log in for real. The page after it gives "
                "suggested failure text for gp plugin new. That password is scrubbed "
                "only from the attempt's own request body and a 307 or 308 resend of it, "
                "not from page-source.html or response bodies, so never use your real "
                "one with a typo"
            ),
        ),
    ] = False,
) -> None:
    """Record an interactive browser session into a HAR file.

    Opens a browser, navigates to the URL, and records all network traffic
    while you click around. Press Ctrl+C to stop and save.

    Use --no-session to open the browser without cookies. The run is then filed
    under the name inferred from the URL, or under NAME with --session NAME.
    """
    namespace, session_name = _resolve_observe_context(ctx, url)

    from graftpunk.logging import suppress_asyncio_noise

    with suppress_asyncio_noise():
        asyncio.run(
            run_observe_interactive(
                namespace,
                url,
                max_body_size,
                session_name=session_name,
                wrong_password_first=wrong_password_first,
            )
        )
