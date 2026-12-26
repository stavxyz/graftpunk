"""ScaffoldSpec -> relative-path -> file-content.

The rule for every line this module emits: a fact about the site (a URL, a
selector, a parameter name, a header name) or a call into graftpunk's public
API. Never graftpunk's own logic (plugin tooling spec, 2026-09-11, "A rule
for everything the scaffold emits").
"""

from __future__ import annotations

import contextlib
import fnmatch
import glob
import ipaddress
import keyword
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import idna
from packaging.utils import canonicalize_name

import graftpunk
from graftpunk.devtools.captures_rule import CAPTURES_DIR
from graftpunk.devtools.scaffold import policy
from graftpunk.devtools.scaffold.policy import GP_FILL_MARKER
from graftpunk.devtools.scaffold.pysrc import (
    GENERATED_LINE_LENGTH,
    INDENT_STEP,
    L1,
    L2,
    L3,
    URL_PLACEHOLDER_RE,
    call_expression_lines,
    exploded_dict_lines,
    given_entries_dict_lines,
    import_lines,
    literal_dict_entry_lines,
    literal_lines,
    quoted_literal,
    url_expr_lines,
    with_bindings,
    wrapped_comment_lines,
    wrapped_docstring_block,
    wrapped_docstring_lines,
)
from graftpunk.devtools.scaffold.selection import (
    MAX_COMMAND_NAME,
    CommandSelection,
    CommandSelectionError,
    PlannedCommand,
    planned_commands,
)
from graftpunk.har.digest import (
    Endpoint,
    LoginForm,
    LoginObservation,
    RunDigest,
    TokenCandidate,
    TokenPairing,
    body_params_not_shown,
    endpoint_key,
    header_names_not_shown,
    header_spellings,
    held_back_token_count,
    printable_body_params,
    printable_custom_headers,
    printable_query_params,
    printable_token_pairs,
    printable_tokens,
    query_params_not_shown,
)
from graftpunk.har.documents import printable_selectors, printable_unresolved_roles
from graftpunk.har.graphql import (
    ANONYMOUS_OPERATION,
    FilledDocument,
    filled_document,
)
from graftpunk.har.logged_out import (
    GRAPHQL_ERROR_CHECK,
    LoggedOutEntry,
    RuntimeCall,
    emptied_names,
    may_be_for_a_header,
    runtime_catches,
    runtime_raises,
    withheld_names,
)
from graftpunk.har.naming import capture_filename, capture_slug
from graftpunk.har.paths import (
    normal_host,
    template_path,
    templated_url,
    templates_a_segment,
)
from graftpunk.har.report import summarize_shape
from graftpunk.plugins import PLUGINS_GROUP

__all__ = [
    "PLUGIN_NAME_RE",
    "OtherHostCommand",
    "RenderedCommand",
    "RequestTarget",
    "ScaffoldSpec",
    "GRAPHQL_DIR",
    "GRAPHQL_HELPER",
    "base_host",
    "class_name_for",
    "graphql_document_file",
    "graphql_document_stem",
    "graphql_files",
    "fixture_paths",
    "fixtures_root_for",
    "graftpunk_version_floor",
    "other_host_commands",
    "render",
    "render_command",
    "request_target",
    "validate_plugin_name",
]

_MAX_SCAFFOLD_ENDPOINTS = 12
# The scalar labels a stub declares an option for. A label outside these, and
# outside the list labels _declaration accepts, is left undeclared (see there).
_SCALAR_LABELS = ("str", "int", "float", "bool")
# The list element types a repeatable option is typed as; any other element of a
# query or form list is sent as text (str).
_TYPED_LIST_ELEMENTS = ("int", "float")
# A generated stub's docstring is one line: shallower than report.py's own
# default (3), so a wide response shows its top-level keys without spilling
# nested detail into the docstring.
_SCAFFOLD_SHAPE_DEPTH = 1


# The caps that bound every identifier the generator derives from site data or
# from the user's chosen name. Wrapping alone cannot keep a generated line
# inside the generated width when the line is one identifier (a def, a call,
# an assignment target): ruff format never splits an identifier and E501 still
# applies, so the identifiers are bounded at the point they are derived
# instead. MAX_COMMAND_NAME is selection.py's own cap (an explicit selection
# is checked there too), imported back here for _command_name.
_MAX_PLUGIN_NAME = 40
_MAX_PARAM_NAME = 40

# Where a camelCase site name becomes a snake_case Python identifier: after a
# lower or a digit and before an upper, or between the last upper of a run and
# an upper-lower pair. Both are zero-width, so the substitution only inserts.
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

# The methods whose stub carries a JSON body dict.
_MUTATING_METHODS = ("POST", "PUT", "PATCH")

# The package a generated plugin imports its API from: an import path. It is the
# same text as the entry-point group (graftpunk.plugins.PLUGINS_GROUP), but a
# different fact, and the group test counts only the group's own uses.
_PLUGINS_MODULE = "graftpunk.plugins"

# The observed types an explicit PluginParamSpec entry carries, each with the
# keywords its entry adds after the name. A stub with a parameter of one of these
# gets an explicit params= list. The introspector resolves string annotations
# since #208, and it derives a bool's --x/--no-x and --x/--x-false spellings, so
# for most stubs the list only repeats what it would find. The list stays because
# it carries a list's "multiple", which introspection does not derive, and the
# GP-FILL note when no negative is free, and because the generated module then
# keeps its types on a graftpunk older than that fix.
#
# A bool option must be a flag or command_factory refuses the command at
# registration. The stub's bool is a flag with a negative (--archived and
# --no-archived, through the "flag" key command_factory reads), so the handler
# gets True, False, or None when neither is given. ctx.request_json and
# ctx.request_text send True and False in params and data as true and false,
# the only spelling the digest types as bool, and drop None; a JSON body gets a
# JSON boolean. A list is a repeatable option ("multiple"), which passes a list
# or None: requests sends a list in params or data as repeated keys, and a JSON
# body gets a JSON array.
_SPEC_TYPE_BY_OBSERVED: dict[str, tuple[str, ...]] = {
    "int": ("type=int",),
    "float": ("type=float",),
    "bool": ("type=bool",),
}

# The option names every plugin command already carries (command_factory's
# BUILTIN_OPTIONS: --format, --view, --output, --session) and --help. A site
# parameter of one of these names would fail the whole plugin's registration, or
# shadow --help, so its identifier is renamed (format_2, giving --format-2); the
# site's own name stays the dict key. A copy, since devtools does not import
# graftpunk.cli; a test holds it equal to BUILTIN_OPTIONS plus help.
_RESERVED_OPTION_IDENTIFIERS = ("format", "view", "output", "session", "help")

_ENDPOINT_COMMENT = (
    f"{L2}# This request is the endpoint= declared on @command above: change both together."
)

# A plugin's name becomes a Python identifier fragment (the CLI command, the
# entry-point key) in more than one generated file; validated once here so
# render() can never emit a project nothing can import (validation
# Critical 1/2, 2026-09-12).
PLUGIN_NAME_RE = re.compile(rf"[A-Za-z][A-Za-z0-9_-]{{0,{_MAX_PLUGIN_NAME - 1}}}")


# The distributions this repository publishes. A generated project is named
# graftpunk_<module>, so the plugin name "lite" would publish as graftpunk-lite and
# be taken for graftpunk itself by gp version's both-installed check.
_GRAFTPUNK_DISTRIBUTIONS = frozenset({"graftpunk", "graftpunk-lite"})


def plugin_distribution_name(name: str) -> str:
    """The ``[project] name`` a generated project for plugin *name* gets."""
    return f"graftpunk_{policy.module_name_for(name)}"


def validate_plugin_name(name: str) -> None:
    """Raise if *name* cannot become a valid `gp <name>` command and entry-point key,
    would give the project an invalid distribution name, or would give it the name of
    a graftpunk distribution."""
    if not PLUGIN_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Plugin name {name!r} must start with a letter and contain only "
            f"letters, digits, hyphens, and underscores, and be at most "
            f"{_MAX_PLUGIN_NAME} characters"
        )
    # A standalone project is named graftpunk_<module>, and a distribution name
    # cannot end in a separator (PEP 508), so uv refuses to install graftpunk_shop_.
    # This check has no scaffold mode (--check-name calls it with none), so the
    # messages say what a standalone project would be named, true in suite mode too.
    if name[-1] in "-_":
        raise ValueError(
            f"Plugin name {name!r} must not end with a hyphen or underscore: a "
            f"standalone project for it would be named {plugin_distribution_name(name)}, "
            f"which is not a valid distribution name"
        )
    distribution = canonicalize_name(plugin_distribution_name(name))
    if distribution in _GRAFTPUNK_DISTRIBUTIONS:
        raise ValueError(
            f"Plugin name {name!r} is refused: a standalone project for it would be "
            f"named {distribution}, a distribution graftpunk itself publishes; choose "
            f"another name"
        )


@dataclass(frozen=True)
class ScaffoldSpec:
    name: str
    mode: Literal["new_project", "add_to_suite"]
    backend: Literal["nodriver", "selenium"]
    base_url: str
    digest: RunDigest | None = None
    graftpunk_version: str = ""
    commands: tuple[CommandSelection, ...] = ()

    def __post_init__(self) -> None:
        # Cheap shape checks only. Planning the selections (and every refusal it
        # makes) happens once, when render() plans the commands.
        validate_plugin_name(self.name)
        if self.commands and self.digest is None:
            raise CommandSelectionError(
                "An explicit command selection needs a digest to select from."
            )


def class_name_for(name: str) -> str:
    parts = re.split(r"[^a-zA-Z0-9]+", name)
    return "".join(part.capitalize() for part in parts if part) + "Plugin"


def _deduped(base: str, seen: set[str]) -> str:
    """*base* when it is free, else the first of ``{base}_2``, ``{base}_3``, ... that is
    not in *seen*; the result is added to *seen*. The counter starts at 2 because the
    unsuffixed name is the first of the series. The one uniqueness rule for every
    identifier this module derives."""
    name = base
    counter = 1
    while name in seen:
        counter += 1
        name = f"{base}_{counter}"
    seen.add(name)
    return name


def _command_name(template: str, seen: set[str]) -> str:
    """The command method name for *template*, unique within *seen*.

    A placeholder becomes a ``by_<param>`` part rather than being dropped, so
    sibling endpoints read as what they are: ``/api/orders`` is ``api_orders``,
    ``/api/orders/{order_id}`` is ``api_orders_by_order_id``, and
    ``/a/{x}/b/{y}`` is ``a_by_x_b_by_y``. Dropping them named the second
    sibling ``api_orders_2``, which says nothing about what it fetches. The
    counter is left for a true collision: the same
    template under another method, or two names equal after truncation.

    Truncated to ``MAX_COMMAND_NAME`` before the uniqueness counter is applied: the
    name lands in a ``def``, a decorator, and the generated test's own ``def`` and
    call, none of which any wrapping helper can split, so a deep captured path must
    not be able to push those past the generated width.
    """
    parts = [
        f"by_{segment[1:-1]}" if segment.startswith("{") and segment.endswith("}") else segment
        for segment in template.strip("/").split("/")
        if segment
    ]
    base = re.sub(r"[^a-z0-9_]", "_", "_".join(parts).lower())[:MAX_COMMAND_NAME] or "root"
    return _deduped(_safe_identifier(base, digit_prefix="n_"), seen)


def _safe_identifier(base: str, *, digit_prefix: str) -> str:
    """*base*, already in the identifier alphabet, made a Python identifier: a leading
    digit gains *digit_prefix*, and a keyword or soft keyword gains a trailing
    underscore (``import`` gives ``import_``). The one rule for command names, their
    test names, and parameter identifiers."""
    if base and base[0].isdigit():
        base = f"{digit_prefix}{base}"
    if keyword.iskeyword(base) or keyword.issoftkeyword(base):
        base = f"{base}_"
    return base


# The generated test module's fixed tests, whose names a per-command test may not take.
_FIXED_TEST_NAMES = frozenset({"plugin_instantiates"})


def _snake_cased(text: str) -> str:
    """*text* with each camelCase boundary replaced by an underscore, lowercased.

    A boundary is a lower-or-digit followed by an upper (``keywordSearch``), or the
    last upper of a run followed by an upper-lower pair (``HTTPServer`` gives
    ``http_server``). A token that is all upper with no such pair simply lowercases,
    so ``ID`` gives ``id`` rather than ``i_d``.
    """
    return _CAMEL_BOUNDARY_RE.sub("_", text).lower()


def _param_identifier(site_name: str, seen: set[str]) -> str:
    """A Python identifier for the site parameter *site_name*, unique within *seen*.

    The one owner of every parameter identifier a generated stub declares: a path
    placeholder, a query parameter, a body parameter. The site's own name is kept as
    the dict key at the call site, so the sanitisation here is free to rename: every
    character outside the identifier alphabet becomes an underscore, camelCase becomes
    snake_case (``keywordSearch`` gives ``keyword_search``, ``recorded-date-range``
    gives ``recorded_date_range``), a leading digit gains a ``p_`` prefix, the result
    is truncated to ``_MAX_PARAM_NAME``, a Python keyword gains a trailing underscore,
    and ``_deduped`` makes it unique (so two path segments that template to the same
    name, or a query parameter colliding with a path placeholder, cannot emit a
    duplicate argument).

    Keeping the site's spelling verbatim put ``keywordSearch`` and
    ``recordedDateRange`` in a Python signature and on the command line, where
    neither reads as this project's own code.
    """
    # Stripped of leading and trailing underscores, so $filter gives filter and
    # __VIEWSTATE gives viewstate, not an option spelled with leading hyphens.
    base = _snake_cased(re.sub(r"[^A-Za-z0-9_]", "_", site_name)).strip("_")
    base = _safe_identifier(base, digit_prefix="p_")[:_MAX_PARAM_NAME] or "param"
    base = _safe_identifier(base, digit_prefix="p_")
    return _deduped(base, seen)


def _login_landing_path(d: RunDigest) -> tuple[str, str]:
    """The path the login's redirect chain came to rest on, or an empty string, and
    when it is empty, why: the clause the ``success_url`` GP-FILL states.

    Every observation whose own status is a 3xx carries the path it sent the
    client to, the credential post included: a login whose POST answers 302 is
    one observation, not a post plus a redirect, so reading a later observation's
    own URL would name the page that redirected rather than the landing page. Only
    the login's own observations count (``LoginObservation.login_flow``): the
    credential post and each hop that continues its chain, a request to where the
    previous hop sent the client, or a POST submitting an OAuth ``form_post`` page's
    form (hidden inputs only, carrying only those names, to another host than the
    page's). The last such target is the end of the chain, and a later POST
    answering with a redirect is never part of it.

    When the landing is ambiguous, none is taken, and ``success_url`` gets a
    ``GP-FILL``: a missing success signal is visible, and a wrong one would fail
    every login. A credential post that answers 200 (a script login) starts no
    chain, whatever its page holds. A chain that rests on a 200 page holding a
    ``form_post``-shaped form it did not follow (a same-host identity provider's,
    or a hidden-only logout form on the landing page;
    ``LoginObservation.landing_unresolved``) may continue past it or not. A chain
    whose last hop is a ``form_post`` submission answering without a redirect
    leaves the client on that hop, which no redirect named. Each credential post
    starts over: only the last post's own chain decides, so a later post never
    brings back a landing an earlier post's chain refused.

    The digest follows a chain only within its ``_LOGIN_WINDOW`` of classified
    entries after the credential post, so a chain longer than that ends with an
    intermediate hop as its last target, and the pattern rendered from it names a
    page the login passes through rather than the one it rests on. No captured
    login has come close to that limit, so this is stated rather than bounded.
    """
    landing = ""
    last_post: LoginObservation | None = None
    unresolved = ""
    # Only the login the generator uses: a password change's redirect is not it.
    for observation in (o for o in d.login if o.login_flow):
        if observation.kind == "credential_post":
            # Each post starts over: only the last post's own chain decides, so a
            # later post never brings back a landing an earlier one's chain refused.
            last_post = observation
            landing = ""
            unresolved = observation.landing_unresolved
        if last_post is not None and observation.redirect_to:
            landing = observation.redirect_to
    if unresolved:
        return "", f"The login's redirect chain {unresolved}, so where it lands is ambiguous."
    if landing:
        return landing, ""
    # No landing and no refusal: the last post named no redirect target. It
    # answered a page (a SAML POST binding's, say), or a 3xx with no Location, and
    # seeds no chain even when a redirect followed it, so "no redirect" is said
    # only when none did.
    if last_post is not None and any(o.order > last_post.order and o.redirect_to for o in d.login):
        return "", (
            f"The credential post answered {last_post.status}, so no redirect chain follows it."
        )
    return "", "This run observed no redirect after the credential post."


def _matches_the_login_page(pattern: str, form: LoginForm) -> bool:
    """True when the ``success_url`` glob *pattern* matches the page *form* was read
    from or the page the login opens at (``opened_from``), as the engine matches it
    against a whole URL: a failed login that returns there would pass it. A landing
    on the login page itself (``/login/``) and a prefix of it (``/account`` for a
    login at ``/account/login``) both do.

    fnmatch has no notion of a query string: ``?`` is one of its own wildcards
    (any single character), not an anchor for the one that starts a query, so a
    pattern or a page holding a literal ``?`` is compared by fnmatch's ordinary
    rules, never as a query-string boundary. A wrong call this produces has the
    generated ``GP-FILL`` failure text as its backstop.
    """
    return any(
        fnmatch.fnmatchcase(page, pattern)
        for page in (form.source, form.opened_from)
        if page.startswith(("http://", "https://"))
    )


def _success_url_pattern(redirect_path: str) -> str | None:
    """*redirect_path* as a ``success_url`` glob, or None when it says nothing useful.

    The login engine matches ``success_url`` against the whole URL, so the observed
    path gets a leading wildcard for the host (the login often lands on a different
    one than it started from) and a trailing wildcard for the query the site adds.
    A redirect to the site root is every URL's prefix and would match the login page
    itself, so it yields no pattern and the caller emits a comment instead; so does
    a landing path whose every segment templates, which would match any URL.

    The path is templated first (``template_path``), and each ``{placeholder}``
    becomes ``*``: a landing path such as ``/accounts/12345/dashboard`` holds an
    account id, which a committed file must not spell, and which differs per account
    anyway. The literal parts are escaped: ``[``, ``*`` and ``?`` are glob syntax,
    and a site that puts one in a path (``/a[b]/c``) would otherwise widen or break
    the pattern the engine matches with. ``glob.escape`` leaves a bare ``]`` alone
    and needs to: once the ``[`` before it is escaped, nothing opens a bracket
    expression for it to close, so it is a literal already.
    """
    path = redirect_path.rstrip("/")
    if not path.startswith("/"):
        return None
    template, _ = template_path(path)
    literal_segments = [
        segment for segment in template.split("/") if segment and not segment.startswith("{")
    ]
    if not literal_segments:
        # Every segment is an id (/40912873, /1/2): the glob would be */**, which
        # matches every URL, so a failed login that navigates would count as
        # success. No pattern, as for the root.
        return None
    parts = URL_PLACEHOLDER_RE.split(template)
    # split() with one group alternates literal text and placeholder names.
    return "*" + "".join("*" if i % 2 else glob.escape(part) for i, part in enumerate(parts)) + "*"


def _password_login_form(d: RunDigest) -> LoginForm | None:
    """The first captured login form with a password field, if any. The digest
    lists the form a credential post went to first, so this is the form the
    recording used when there was one.

    The one place that decides "did we capture a usable login form":
    ``_render_login_config`` and the plugin module's import list
    (``_needs_login_import``) both call this instead of repeating the same
    ``"password" in f.fields`` scan, so the two cannot disagree.
    """
    return next((f for f in d.login_forms if "password" in f.fields), None)


def _render_login_config(spec: ScaffoldSpec) -> list[str]:
    if spec.digest is None:
        return [
            f"    # {GP_FILL_MARKER}: no run digest available.",
            '    # login_config = LoginConfig(steps=[LoginStep(fields={...}, submit="...")])',
        ]
    form = _password_login_form(spec.digest)
    if form is None:
        lines = ["    # No login form detected. Observations:"]
        for observation in spec.digest.login:
            # Templated as the projection prints it: the observed path can hold an
            # account id or a one-time token, and this file is committed.
            url = templated_url(observation.url)
            text = f"{observation.order}. {observation.method} {url} ({observation.kind})"
            lines.extend(wrapped_comment_lines(text, indent=len(L1)))
        lines.append(
            '    # login_config = LoginConfig(steps=[LoginStep(fields={...}, submit="...")])'
        )
        return lines
    landing_path, no_landing = _login_landing_path(spec.digest)
    pattern = _success_url_pattern(landing_path) if landing_path else None
    if pattern and _matches_the_login_page(pattern, form):
        # A failed login lands there too, so the pattern would pass it.
        landing_path = ""
        pattern = None
        no_landing = (
            "The recorded landing's glob would match the login page, which a failed "
            "login reaches too."
        )
    lines = ["    login_config = LoginConfig(", "        steps=["]
    lines.extend(_render_opener_suggestion(form, spec.backend, indent=len(L3)))
    lines.extend(
        _render_login_step(
            form,
            indent=len(L3),
            commented_wait_for=_first_field_selector(form)
            if form.opener_candidate and spec.backend == "nodriver"
            else "",
        )
    )
    lines.append("        ],")
    login_url = _login_page_url(form, spec.base_url)
    if login_url is None:
        # LoginConfig.url is the page the engine opens, never the action the form
        # posts to. A GP-FILL literal would be a configured page the engine then
        # opens, so the hint is a comment and the field stays unset.
        lines.extend(
            wrapped_comment_lines(
                f"{GP_FILL_MARKER}: url, the path of the login page, or its full URL when it is "
                "not on base_url's host. "
                + (
                    "The recorded login page path holds an account value."
                    if form.source.startswith(("http://", "https://"))
                    else "The login form was read from a saved page source, not a URL."
                ),
                indent=len(L2),
            )
        )
    else:
        lines.extend(literal_lines(login_url, indent=len(L2), prefix="url="))
    lines.append(f'        failure="{GP_FILL_MARKER}: text on the page indicating login failure",')
    lines.extend(_render_failure_hint(spec.digest.failure_candidates, indent=len(L2)))
    # Nothing observed proves which element marks the landing page (a suggestion
    # may also be on the login page the engine opens), and a GP-FILL literal here
    # would be a configured signal: the engine would poll for that selector until
    # the timeout and fail naming it, as a GP-FILL success_url literal once did.
    # The hint is a comment and the field stays unset, so a fresh
    # scaffold whose success_url was pre-filled has exactly one signal, which is
    # the intended state.
    lines.extend(_render_success_hint(spec.digest.success_candidates, indent=len(L2)))
    if pattern:
        # What the run saw the credential post redirect to: the engine polls for
        # this URL after submit, and an element check is still worth filling in.
        lines.extend(literal_lines(pattern, indent=len(L2), prefix="success_url="))
    else:
        # No landing URL was observed, so there is nothing to copy. A GP-FILL string
        # here would be a configured signal: the engine would poll for that literal
        # until the timeout and fail naming it, even for an author who filled in
        # success instead. The hint is a comment, and the field stays unset.
        lines.extend(
            wrapped_comment_lines(
                f"{GP_FILL_MARKER}: success_url, a glob matched against the whole URL this login "
                "lands on, e.g. */dashboard*. "
                + (
                    "The redirect this run observed after the credential post has no "
                    "literal path segment to match on."
                    if landing_path
                    else no_landing
                ),
                indent=len(L2),
            )
        )
    lines.append("    )")
    return lines


def _render_success_hint(candidates: tuple[str, ...], *, indent: int) -> list[str]:
    """The ``GP-FILL`` for ``success``: with *candidates* (``RunDigest.success_candidates``),
    each as a commented ``success=`` argument for the author to confirm and uncomment,
    since one recording cannot show the element is absent from the login page the
    engine opens; without, the bare hint."""
    if not candidates:
        return wrapped_comment_lines(
            f"{GP_FILL_MARKER}: success, a CSS selector for an element that is on the page this "
            "login lands on and not on the login form itself.",
            indent=indent,
        )
    lines = wrapped_comment_lines(
        f"{GP_FILL_MARKER}: the recording suggests a success selector: an element on the "
        "logged-in page and on no recorded login page. Check that it appears only after "
        "login on a fresh visit to the login URL, and on no code or verification page "
        "after the password, then uncomment one suggestion (all of its lines):",
        indent=indent,
    )
    for selector in candidates:
        lines.extend(_commented_literal_lines(selector, indent=indent, inner=0, prefix="success="))
    return lines


def _render_failure_hint(candidates: tuple[str, ...], *, indent: int) -> list[str]:
    """With *candidates* (``RunDigest.failure_candidates``), a ``GP-FILL`` and each as a
    commented ``failure=`` argument, under the live ``failure`` line, which stays: one
    wrong password cannot show the text is absent after a right one, so the author
    confirms it and replaces that line with one. Without, nothing, so the output is
    as it was."""
    if not candidates:
        return []
    lines = wrapped_comment_lines(
        f"{GP_FILL_MARKER}: the recording suggests failure text: shown after the wrong "
        "password it marked. Confirm it appears after a wrong password and not after a "
        "right one, then replace the failure line above with one suggestion (all of its "
        "lines):",
        indent=indent,
    )
    for text in candidates:
        lines.extend(_commented_literal_lines(text, indent=indent, inner=0, prefix="failure="))
    return lines


def _paired_tokens(d: RunDigest) -> list[TokenPairing]:
    """The ``Token`` pairings the plugin writes: first each header the recording
    paired by value (``RunDigest.token_pairs``, #369), then each other header
    candidate with a meta or cookie candidate of the same name (case aside), unless
    the recording compared that source with the header and it never held the
    header's value (``RunDigest.token_mismatches``). Names as every output prints
    them (:func:`graftpunk.har.digest.printable_token_pairs`,
    :func:`graftpunk.har.digest.printable_tokens`)."""
    spellings = header_spellings(d)
    pairs = list(printable_token_pairs(d, spellings))
    paired_headers = {pair.header.lower() for pair in pairs}
    mismatched = set(d.token_mismatches)
    by_name: dict[str, list[TokenCandidate]] = {}
    for candidate in printable_tokens(d.tokens, spellings):
        by_name.setdefault(candidate.name.lower(), []).append(candidate)
    for lowered, candidates in by_name.items():
        if lowered in paired_headers:
            continue
        headers = [c for c in candidates if c.kind == "header"]
        sources = [
            c
            for c in candidates
            if c.kind in ("meta", "cookie") and (lowered, c.kind, lowered) not in mismatched
        ]
        if headers and sources:
            pairs.append(
                TokenPairing(header=headers[0].name, kind=sources[0].kind, name=sources[0].name)
            )
    return pairs


def _render_token_config(spec: ScaffoldSpec) -> list[str]:
    if spec.digest is None:
        return [
            "    # token_config = TokenConfig(tokens=["
            'Token.from_meta_tag(name="...", header="...")])'
        ]
    pairs = _paired_tokens(spec.digest)
    paired = {("header", pair.header.lower()) for pair in pairs} | {
        (pair.kind, pair.name.lower()) for pair in pairs
    }
    spellings = header_spellings(spec.digest)
    unpaired = [
        c
        for c in printable_tokens(spec.digest.tokens, spellings)
        if (c.kind, c.name.lower()) not in paired
    ]
    lines: list[str] = []
    if pairs:
        lines.append("    token_config = TokenConfig(")
        lines.append("        tokens=[")
        for pair in pairs:
            lines.extend(_render_token_call(pair, indent=len(L3)))
        lines.append("        ]")
        lines.append("    )")
    else:
        lines.append(
            "    # token_config = TokenConfig(tokens=["
            'Token.from_meta_tag(name="...", header="...")])'
        )
    if spec.digest.token_names_dropped_as_ids:
        text = (
            f"{GP_FILL_MARKER}: {spec.digest.token_names_dropped_as_ids} token candidate(s) were "
            "left out because their names held an account value; configure any this plugin "
            "needs by hand."
        )
        lines.extend(wrapped_comment_lines(text, indent=len(L1)))
    unshown = held_back_token_count(spec.digest.tokens, spellings)
    if unshown:
        text = (
            f"{GP_FILL_MARKER}: {unshown} token candidate(s) were left out because their names "
            "read as values; configure any this plugin needs by hand."
        )
        lines.extend(wrapped_comment_lines(text, indent=len(L1)))
    for candidate in unpaired:
        text = f"{GP_FILL_MARKER}: unpaired token candidate: {candidate.kind} '{candidate.name}'"
        lines.extend(wrapped_comment_lines(text, indent=len(L1)))
    return lines


def _is_json_endpoint(endpoint: Endpoint) -> bool:
    """True when *endpoint* answers JSON its command parses: never when every
    recorded response had no body (a 204 declaring ``application/json``), which
    ``request_json`` could not parse."""
    if endpoint.response_body_empty:
        return False
    if endpoint.fixture_content_type:
        # The fixture recording's own type, so the stub reads what its test's
        # fixture holds.
        return "json" in endpoint.fixture_content_type.lower()
    return endpoint.shape is not None or "json" in endpoint.content_type.lower()


def _exploded_literal_dict_lines(entries: list[tuple[str, str]], *, indent: int) -> list[str]:
    """The ``fields={...}`` dict on a generated ``LoginStep``: one ``"role": "selector",``
    entry per line. Unlike a stub's parameter dicts, both halves here are captured site
    facts (a credential role is the form input's own name when it is neither the
    username nor the password field), so both route through
    ``literal_dict_entry_lines``."""
    pad = " " * indent
    lines = [f"{pad}fields={{"]
    for role, selector in entries:
        lines.extend(literal_dict_entry_lines(role, selector, indent=indent + INDENT_STEP))
    lines.append(f"{pad}}},")
    return lines


def _login_page_url(form: LoginForm, base_url: str) -> str | None:
    """What ``LoginConfig.url`` is set to: the page *form* was read from (its
    ``source``), or, for an identity provider's form page an app GET on another host
    redirected to (``opened_from``), that app GET, since the provider's page opened
    directly lacks the state the redirect gave it. A path when it is on *base_url*'s
    host (``_on_base_host``, the comparison ``request_target`` makes for a stub's
    request) and absolute otherwise. None when there is no such page to name (the form
    came from a saved page source) or when its path holds an id or a token
    (``templates_a_segment``)."""
    page = form.opened_from or form.source
    parts = urlsplit(page)
    if parts.scheme not in ("http", "https") or templates_a_segment(page):
        return None
    if _on_base_host(parts.scheme, parts.netloc, _read_base_url(base_url)):
        return parts.path or "/"
    return page


# Selenium refuses a step's wait_for, so a suggested opener step is followed by this
# pause instead (seconds). A modal's open animation takes a fraction of a second,
# and a script that fetches the form's markup on the click a little more; two
# seconds covers both on an ordinary connection and costs little against the
# login's timeout. The comment above the step says to raise it.
_OPENER_DELAY_S = 2.0


def _comment_safe(selector: str) -> str:
    """*selector* as a comment may hold it: every character that is not printable
    ASCII (a NUL, a line separator, a next-line) as its Python escape, so the
    generated file always compiles and the comment stays one line."""
    return "".join(
        char if " " <= char <= "~" else char.encode("unicode_escape").decode("ascii")
        for char in selector
    )


def _first_field_selector(form: LoginForm) -> str:
    """The printable selector of *form*'s first field, in the form's own role order
    (the username before the password), for the step after its opener to wait for;
    empty when none is printable."""
    printed, _submit = printable_selectors(form)
    return next((printed[role] for role in form.fields if printed.get(role)), "") or ""


def _render_opener_suggestion(form: LoginForm, backend: str, *, indent: int) -> list[str]:
    """The click the recording suggests opened *form* (``LoginForm.opener_candidate``),
    as a ``GP-FILL`` and a click-only ``LoginStep`` commented out: a single recording
    does not tell reliably which click opened a login, so the author confirms it by
    uncommenting the step (and, under nodriver, the form step's ``wait_for``). Under
    Selenium, which refuses a step ``wait_for``, the commented step pauses after the
    click instead, and a comment says why. Nothing when there is no suggestion."""
    if not form.opener_candidate:
        return []
    pad = " " * indent
    waits = backend == "nodriver" and bool(_first_field_selector(form))
    tail = (
        "uncomment the LoginStep below and the commented wait_for in the step after it."
        if waits
        else "uncomment the LoginStep below."
    )
    lines = wrapped_comment_lines(
        f"{GP_FILL_MARKER}: a click recorded before this form's first field was on "
        f'"{_comment_safe(form.opener_candidate)}". If that click opens this form, {tail} '
        "If it does not, find the control that opens it and add a click-only LoginStep "
        "with its selector.",
        indent=indent,
    )
    if backend == "selenium":
        lines.extend(
            wrapped_comment_lines(
                "Selenium runs no step wait_for, so this step pauses after the click "
                "instead; raise the delay if the form takes longer to appear, as one whose "
                "markup the page fetches on the click can.",
                indent=indent,
            )
        )
    lines.append(f"{pad}# LoginStep(")
    lines.extend(
        _commented_literal_lines(
            form.opener_candidate, indent=indent, inner=INDENT_STEP, prefix="submit="
        )
    )
    if backend == "selenium":
        lines.append(f"{pad}# {' ' * INDENT_STEP}delay={_OPENER_DELAY_S},")
    lines.append(f"{pad}# ),")
    return lines


def _escaped_char(char: str) -> str:
    """*char* as it is spelled inside a double-quoted Python string literal, ASCII
    only: printable ASCII as itself (a quote and a backslash escaped), anything else
    as its ``\\x``, ``\\u``, or ``\\U`` escape, which the literal reads back as the
    same character."""
    if char in ('"', "\\"):
        return "\\" + char
    if " " <= char <= "~":
        return char
    code = ord(char)
    if code < 0x100:
        return f"\\x{code:02x}"
    if code < 0x10000:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _commented_literal_lines(value: str, *, indent: int, inner: int, prefix: str) -> list[str]:
    """A ``{prefix}"{value}",`` keyword argument, commented out at *indent* with the
    argument *inner* columns further in, so removing ``# `` from each line gives a
    valid argument back: one line when it fits the generated width, else the value as
    an implicit string concatenation inside parentheses, one chunk a line, as
    :func:`graftpunk.devtools.scaffold.pysrc.literal_lines` wraps a real argument.
    The value is ASCII-escaped (:func:`_escaped_char`), so a commented line holds no
    line separator, and a chunk never splits an escape. A line that still cannot fit
    ends with ``# noqa: E501``."""
    pad = f"{' ' * indent}# {' ' * inner}"
    units = [_escaped_char(char) for char in value]
    single = f'{pad}{prefix}"{"".join(units)}",'
    if len(single) <= GENERATED_LINE_LENGTH:
        return [single]
    chunk_pad = f"{pad}{' ' * INDENT_STEP}"
    budget = GENERATED_LINE_LENGTH - len(chunk_pad) - 2
    chunks: list[str] = []
    chunk = ""
    for unit in units:
        if chunk and len(chunk) + len(unit) > budget:
            chunks.append(chunk)
            chunk = ""
        chunk += unit
    chunks.append(chunk)
    lines = [f"{pad}{prefix}(", *(f'{chunk_pad}"{chunk}"' for chunk in chunks), f"{pad}),"]
    return [
        line if len(line) <= GENERATED_LINE_LENGTH else f"{line}  # noqa: E501" for line in lines
    ]


def _render_login_step(form: LoginForm, *, indent: int, commented_wait_for: str = "") -> list[str]:
    """A generated ``LoginStep(...)``, exploded one keyword argument per line so a
    long selector cannot push the whole call over the generated width. Selectors
    are the ones ``printable_selectors`` allows: unscoped when the form's action
    holds an id, and a ``GP-FILL`` where one cannot be. *commented_wait_for*, when
    given, is a ``wait_for`` line commented out (the form's first field, for the
    suggested opener step above it)."""
    pad = " " * indent
    fields, submit = printable_selectors(form)
    submit_value = submit or f"{GP_FILL_MARKER}: submit selector"
    entries = [
        (role, selector or f"{GP_FILL_MARKER}: {role} selector")
        for role, selector in fields.items()
    ]
    lines: list[str] = []
    # A dialog's login, or a snapshot's group around the password (plain_block).
    group = "login group" if form.plain_block else "login dialog"
    for role in form.neutral_roles:
        if role not in form.fields:
            continue
        cause = (
            "the recorded input had no name"
            if role in form.nameless_roles
            else "the recorded input's name held an account value"
        )
        lines.extend(
            wrapped_comment_lines(
                f"{GP_FILL_MARKER}: {role} is a placeholder role: {cause}; rename it to the "
                "field it is.",
                indent=indent,
            )
        )
    for role in printable_unresolved_roles(form):
        if role in form.absent_roles and form.block_bound == "alone":
            # graftpunk.har.documents._block_login_groups found no small element
            # around the password, other than <html> or <body>, holding a button
            # after it.
            around = (
                "no element holding four text or password inputs or fewer around the "
                "password, other than <html> or <body>, holds a button after it"
            )
            text = (
                f"{GP_FILL_MARKER}: submit has no selector: {around}; write one by hand."
                if role == "submit"
                else f"{GP_FILL_MARKER}: {role} has no selector: {around}, so the login group "
                "is the password alone; write one by hand if the login has one."
            )
        elif role in form.absent_roles and form.formless and role == "submit":
            text = (
                f"{GP_FILL_MARKER}: submit has no selector: the first button after the "
                f"password in the {group} is not an explicit submit (an "
                '<input type="submit"> or <input type="image">, or a <button '
                'type="submit">), and no button between the password and the next field '
                "says it signs in by its class, text, or aria-label, nor is the group's one "
                "button; outside a form a typeless or "
                'type="button" button may be a show-password or a close button, so none '
                "is guessed; write one by hand."
            )
        elif role in form.absent_roles and form.block_bound == "button":
            # A password-only group (graftpunk.har.documents._block_login_groups).
            text = (
                f"{GP_FILL_MARKER}: {role} has no selector: no element holding four text or "
                "password inputs or fewer around the password holds a username-like input "
                "before it with no button between them, so the login group is the password "
                "and the buttons after it; write one by hand if the login has one."
            )
        elif role in form.absent_roles and form.formless:
            text = (
                f"{GP_FILL_MARKER}: {role} has no selector: the {group}'s {role} lookup "
                "ends at the first button-like control after the password and found none "
                "before it; write one by hand if the login has one."
            )
        elif role in form.absent_roles:
            text = (
                f"{GP_FILL_MARKER}: {role} is not on the recorded form: a multi-step login asks "
                "for it on another page; add a LoginStep for that page by hand."
            )
        else:
            control = "the button" if role == "submit" else "it"
            reason = (
                f"{control} sits outside any form and has no stable selector: none of its "
                "id, name, autocomplete, type, placeholder, aria-label, or a class whose "
                "every part reads as a word is unique on the recorded page and free of "
                "account values"
                if role in form.unresolved_roles and form.formless
                else "none picks one input of the recorded form"
                if role in form.unresolved_roles
                else "the form's action holds an id, and without it none picks one input "
                "of the recorded page"
            )
            text = f"{GP_FILL_MARKER}: {role} has no selector: {reason}; write one by hand."
        lines.extend(wrapped_comment_lines(text, indent=indent))
    if form.from_snapshot:
        # No recorded HTML held this form: the page's script rendered it, often
        # after a click the recording does not know.
        lines.extend(
            wrapped_comment_lines(
                f"{GP_FILL_MARKER}: read from the page at the moment of the credential post; "
                "if a click opens this form, add a click-only LoginStep before this one.",
                indent=indent,
            )
        )
    lines.append(f"{pad}LoginStep(")
    lines.extend(_exploded_literal_dict_lines(entries, indent=indent + INDENT_STEP))
    lines.extend(literal_lines(submit_value, indent=indent + INDENT_STEP, prefix="submit="))
    if commented_wait_for:
        lines.extend(
            _commented_literal_lines(
                commented_wait_for, indent=indent + INDENT_STEP, inner=0, prefix="wait_for="
            )
        )
    lines.append(f"{pad}),")
    return lines


def _render_token_call(pair: TokenPairing, *, indent: int) -> list[str]:
    """A generated ``Token.from_meta_tag(...)``, ``Token.from_hidden_input(...)``, or
    ``Token.from_cookie(...)``, exploded one keyword argument per line so a long
    header or source name cannot push the whole call over the generated width. A
    meta tag or hidden input paired by value on a page other than ``/`` names it."""
    pad = " " * indent
    if pair.kind == "meta":
        call_name, value_keyword = "Token.from_meta_tag", "name"
    elif pair.kind == "hidden_input":
        call_name, value_keyword = "Token.from_hidden_input", "name"
    else:
        call_name, value_keyword = "Token.from_cookie", "cookie_name"
    lines = [f"{pad}{call_name}("]
    lines.extend(literal_lines(pair.name, indent=indent + INDENT_STEP, prefix=f"{value_keyword}="))
    lines.extend(literal_lines(pair.header, indent=indent + INDENT_STEP, prefix="header="))
    # "/" is the default page_url of both, so a pairing read there renders as before.
    if pair.page not in ("", "/") and pair.kind != "cookie":
        lines.extend(literal_lines(pair.page, indent=indent + INDENT_STEP, prefix="page_url="))
    lines.append(f"{pad}),")
    return lines


def _templated_url(template: str, seen: set[str]) -> tuple[str, list[str]]:
    """*template* with each ``{placeholder}`` renamed to the bounded identifier the stub
    declares for it, plus those identifiers in the order they appear.

    Renaming is positional, not by name: a path that templates the same placeholder
    twice (``/orders/1/orders/2`` -> ``/orders/{order_id}/orders/{order_id}``) must
    still produce two distinct arguments.
    """
    identifiers: list[str] = []

    def rename(match: re.Match[str]) -> str:
        identifier = _param_identifier(match.group(1), seen)
        identifiers.append(identifier)
        return f"{{{identifier}}}"

    return URL_PLACEHOLDER_RE.sub(rename, template), identifiers


def _emits_body(endpoint: Endpoint) -> bool:
    """Whether the stub sends a request body (``json=``, or ``data=`` for a recorded
    form): only for a mutating method, so a GET that happened to record a body
    declares no body arguments."""
    return bool(printable_body_params(endpoint)) and any(
        m in _MUTATING_METHODS for m in endpoint.methods
    )


@dataclass(frozen=True)
class _Declaration:
    """How a stub declares one query or body parameter: the handler annotation (without
    ``| None``), the ``PluginParamSpec.option`` keywords after the name, and whether
    it is a repeatable option. A bool's flag keywords depend on the other options of
    the stub, so the stub adds them (see ``_negatable_flag``)."""

    label: str
    annotation: str
    keywords: tuple[str, ...]
    multiple: bool = False

    @property
    def needs_spec(self) -> bool:
        """Whether this parameter needs an explicit ``PluginParamSpec`` entry: a
        typed scalar (see ``_SPEC_TYPE_BY_OBSERVED``) or a repeatable option."""
        return self.multiple or self.label in _SPEC_TYPE_BY_OBSERVED


# Why a JSON body label is left undeclared, for the stub's GP-FILL comment.
_UNDECLARED_REASONS = {
    "object": "a JSON object",
    "mixed": "values of more than one JSON type",
    "list[mixed]": "a JSON array whose elements have more than one type",
    "list[object]": "a JSON array of objects",
    "list[unknown]": "only empty JSON arrays",
    "list[bool]": "a JSON array of booleans",
    "list[list]": "a JSON array of arrays",
}


def _declaration(label: str, *, json_body: bool) -> _Declaration | str:
    """How a stub declares a parameter the digest labelled *label*, or, when no
    command-line option can send the recorded type and shape, the reason it is left
    undeclared. Query and form values are text on the wire, so a list of anything
    but numbers is a list of ``str``; a JSON body sends its own types, so an object,
    a mixed value, or an array of anything but text and numbers is undeclared."""
    if label in _SCALAR_LABELS:
        return _Declaration(label, label, _SPEC_TYPE_BY_OBSERVED.get(label, ()))
    element = label[len("list[") : -1] if label.startswith("list[") else None
    if element is not None:
        if element in _TYPED_LIST_ELEMENTS:
            return _Declaration(label, f"list[{element}]", (f"type={element}",), multiple=True)
        if element == "str" or (not json_body and element in _SCALAR_LABELS):
            return _Declaration(label, "list[str]", (), multiple=True)
    return _UNDECLARED_REASONS.get(label, f"a value the digest labelled {label}")


def _body_declarations(endpoint: Endpoint) -> dict[str, _Declaration | str]:
    """Each body field the stub sends, with its declaration or undeclared reason."""
    if not _emits_body(endpoint):
        return {}
    json_body = endpoint.body_kind != "form"
    return {
        name: _declaration(label, json_body=json_body)
        for name, label in printable_body_params(endpoint).items()
    }


def _query_declarations(endpoint: Endpoint) -> dict[str, _Declaration]:
    """Each query parameter's declaration. Every query label is declarable
    (``_declaration`` refuses only JSON shapes); one that is not is a digest the
    generator does not understand, and is refused by name."""
    declared: dict[str, _Declaration] = {}
    for name, label in printable_query_params(endpoint).items():
        found = _declaration(label, json_body=False)
        if not isinstance(found, _Declaration):
            raise ValueError(
                f"query parameter {name!r} is labelled {label!r}, which a query cannot carry"
            )
        declared[name] = found
    return declared


_BODY_KEY_PREFIX = "body_"


def _body_field_keys(endpoint: Endpoint) -> dict[str, str]:
    """For each body field the stub sends, the key of its declaration in
    ``_declared_extras``: the field's own name, or ``body_<name>`` when a query
    parameter of the same name is declared differently, so each is sent with its
    own recorded type (an option ``--body-<name>``), deduped against every query
    and body name of the endpoint (``body_limit_2`` beside a site ``body_limit``).
    A field one option serves for both keeps the shared name."""
    query = _query_declarations(endpoint)
    bodies = _body_declarations(endpoint)
    # A generated key is deduped against every site name on the endpoint, so a
    # site parameter literally named body_<name> keeps its own key.
    taken = set(endpoint.query_params) | set(endpoint.body_params)
    keys: dict[str, str] = {}
    for name in sorted(bodies):
        found = bodies[name]
        if not isinstance(found, _Declaration):
            continue
        if query.get(name, found) == found:
            keys[name] = name
        else:
            keys[name] = _deduped(f"{_BODY_KEY_PREFIX}{name}", taken)
    return keys


def _declared_extras(endpoint: Endpoint) -> dict[str, _Declaration]:
    """The query and body parameters a stub declares as keyword arguments, each with
    its declaration, keyed by the name the stub's identifier is derived from: the
    site's own name, or ``body_<name>`` for a body field whose query namesake is
    declared differently (see ``_body_field_keys``). A body field no option can send
    is not among them (see ``_undeclared_body_fields``)."""
    declared = dict(_query_declarations(endpoint))
    bodies = _body_declarations(endpoint)
    for name, key in _body_field_keys(endpoint).items():
        found = bodies[name]
        if isinstance(found, _Declaration):
            declared[key] = found
    return declared


def _undeclared_body_fields(endpoint: Endpoint) -> dict[str, str]:
    """The body fields the stub leaves out, each with why (a command sends the
    recorded type and shape, or does not declare the field). A field whose query
    namesake is declared says so, since that option sends the query value only."""
    undeclared: dict[str, str] = {}
    for name, found in _body_declarations(endpoint).items():
        if not isinstance(found, str):
            continue
        query_label = printable_query_params(endpoint).get(name)
        if query_label is not None:
            found = (
                f'{found} (the query parameter "{name}" is {query_label}, and its '
                "option sends the query value only)"
            )
        undeclared[name] = found
    return undeclared


def _needs_param_specs(endpoint: Endpoint) -> bool:
    """Whether the stub declares its parameters explicitly (see _Declaration.needs_spec);
    a GraphQL stub also does for a variable with a recorded default."""
    if endpoint.operation:
        declared = {**_body_declarations(endpoint), **_filled_declarations(endpoint)}.values()
        return bool(endpoint.graphql_defaults) or any(
            isinstance(d, _Declaration) and d.needs_spec for d in declared
        )
    return any(d.needs_spec for d in _declared_extras(endpoint).values())


def _option_name(identifier: str) -> str:
    """The option a parameter declares, without its ``--``: the name hyphenated."""
    return identifier.replace("_", "-")


def _negatable_flag(identifier: str, option_names: set[str]) -> str:
    """The option declaration of a bool parameter: ``--name/--no-name``, or
    ``--name/--name-false`` when ``no-name`` is already one of the stub's
    *option_names* (a ``no_cache`` beside a ``cache``), so each option keeps its own
    value. When both are taken, the positive ``--name`` alone: the option can send
    ``true`` or nothing, and the stub says in a ``GP-FILL`` comment why ``false``
    cannot be sent."""
    flag = _option_name(identifier)
    for negative in (f"no-{flag}", f"{flag}-false"):
        if negative not in option_names:
            return f"--{flag}/--{negative}"
    return f"--{flag}"


ClickKwargs = tuple[tuple[str, "bool | str"], ...]


def _click_kwargs_value(value: bool | str) -> str:
    return str(value) if isinstance(value, bool) else quoted_literal(value)


def _param_spec(
    identifier: str, keywords: tuple[str, ...], *, click_kwargs: ClickKwargs = ()
) -> str:
    """One ``PluginParamSpec.option(...)`` entry of a stub's ``params=`` list, as the
    expression ``_decorator_lines`` places at ``L3``: on one line when that line,
    its trailing comma included, fits the generated width, otherwise exploded one
    argument per line with a magic trailing comma, the shape ``ruff format`` gives
    it. The exploded form's continuation lines carry their own indentation.

    *click_kwargs* is ``(key, value)`` pairs, a bool value written as ``True`` or
    ``False`` and a str value as a string literal. A ``click_kwargs`` too wide for
    its line is exploded one key per line, a string value wrapped by
    ``literal_dict_entry_lines``."""
    args = [quoted_literal(identifier), *keywords]
    inline = ", ".join(f"{quoted_literal(k)}: {_click_kwargs_value(v)}" for k, v in click_kwargs)
    click_arg = f"click_kwargs={{{inline}}}"
    single_args = [*args, click_arg] if click_kwargs else args
    single = f"PluginParamSpec.option({', '.join(single_args)})"
    if len(f"{L3}{single},") <= GENERATED_LINE_LENGTH:
        return single
    arg_pad = f"{L3}{' ' * INDENT_STEP}"
    exploded = ["PluginParamSpec.option(", *(f"{arg_pad}{a}," for a in args)]
    if click_kwargs:
        if len(f"{arg_pad}{click_arg},") <= GENERATED_LINE_LENGTH:
            exploded.append(f"{arg_pad}{click_arg},")
        else:
            entry_indent = len(arg_pad) + INDENT_STEP
            exploded.append(f"{arg_pad}click_kwargs={{")
            for key, value in click_kwargs:
                if isinstance(value, bool):
                    exploded.append(f"{' ' * entry_indent}{quoted_literal(key)}: {value},")
                else:
                    exploded.extend(literal_dict_entry_lines(key, value, indent=entry_indent))
            exploded.append(f"{arg_pad}}},")
    return "\n".join([*exploded, f"{L3})"])


def _decorator_lines(command: PlannedCommand, param_specs: list[str]) -> list[str]:
    """A stub's ``@command(...)``, always exploded one keyword per line. The
    ``endpoint=`` keyword starts a line of its own; a value too wide for that line
    wraps as a parenthesised implicit concatenation, which Python reads back as
    one string. ``name=`` appears only when *command* carries a pin. Each
    *param_specs* entry is an expression placed at ``L3`` (see ``_param_spec``)."""
    lines = [f"{L1}@command("]
    lines.extend(
        literal_lines(
            f"{GP_FILL_MARKER}: describe {command.registered_name}",
            indent=len(L2),
            prefix="help=",
        )
    )
    if command.name_pin is not None:
        lines.extend(literal_lines(command.name_pin, indent=len(L2), prefix="name="))
    if param_specs:
        lines.append(f"{L2}params=[")
        lines.extend(f"{L3}{spec}," for spec in param_specs)
        lines.append(f"{L2}],")
    endpoint_literal = endpoint_key(
        command.method, command.endpoint.template, command.endpoint.operation
    )
    lines.extend(literal_lines(endpoint_literal, indent=len(L2), prefix="endpoint="))
    lines.append(f"{L1})")
    return lines


@dataclass(frozen=True)
class _BaseUrl:
    """``base_url`` read once: its scheme, and its host spelled by ``normal_host``
    (lower case, no default port)."""

    scheme: str
    host: str


def _is_hostname(hostname: str | None) -> bool:
    """Whether *hostname* (as ``urlsplit`` reads it) can be a host: an IPv6 literal, or
    a name of letters, digits, ``-``, ``_`` and ``.`` plus any non-ASCII letters (IDNA
    hosts)."""
    if not hostname:
        return False
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
        return True
    return all(ch.isalnum() or ch in "-_." for ch in hostname)


def _read_base_url(base_url: str | None) -> _BaseUrl | None:
    """*base_url*'s scheme and host from one ``urlsplit``, or ``None`` when it is not
    an ``http`` or ``https`` URL with a host: no path resolves against it (``None``,
    empty, a bare ``myshop.example``, a bad port, or whitespace or a character no
    hostname holds). The one place *base_url* is parsed."""
    if base_url is not None and any(ch.isspace() for ch in base_url):
        return None
    try:
        # urlsplit, .hostname and .port each raise ValueError on input they cannot parse
        # (a bracketed host that is no IP address, a port that is not a number).
        base = urlsplit(base_url or "")
        if base.scheme not in ("http", "https") or not _is_hostname(base.hostname):
            return None
        base.port  # noqa: B018
    except ValueError:
        return None
    return _BaseUrl(scheme=base.scheme, host=normal_host(base.scheme, base.netloc))


def base_host(base_url: str | None) -> str | None:
    """*base_url*'s host, spelled by ``normal_host``, or ``None`` when it has none
    (``_read_base_url``)."""
    base = _read_base_url(base_url)
    return None if base is None else base.host


def _on_base_host(scheme: str, netloc: str, base: _BaseUrl | None) -> bool:
    """Whether *netloc*, read under *scheme*, is *base*'s host: both spelled by
    ``normal_host``, and never when ``base_url`` has no host (*base* is ``None``). The
    one comparison behind a stub's request (``request_target``) and the login page's
    ``url`` (``_login_page_url``), so the two cannot disagree."""
    return base is not None and _fold_host(normal_host(scheme, netloc)) == _fold_host(base.host)


def _fold_host(host: str) -> str:
    """*host* (as ``normal_host`` spells it) for comparison only: one trailing dot
    dropped from the name and each label in its IDNA 2008 ASCII form (as ``requests``
    encodes it, so ``faß.de`` and ``fass.de`` stay apart), the lower-cased text when
    it does not encode. The port stays. ``normal_host`` is untouched because the
    digest is built from it."""
    name, sep, port = host.rpartition(":")
    if not sep or "]" in port or not port.isdigit():
        name, port = host, ""
    else:
        port = f":{port}"
    name = name.removesuffix(".")
    with contextlib.suppress(idna.IDNAError, UnicodeError):
        name = idna.encode(name, uts46=True).decode("ascii")
    return name.lower() + port


@dataclass(frozen=True)
class RequestTarget:
    """Where a generated command's request goes. ``origin`` is what the stub puts in
    front of its templated path, or ``None`` when the stub requests the path and
    ``SiteRequests`` joins it to ``base_url``; ``host`` is the endpoint's host and
    ``base_host`` is ``base_url``'s (``None`` when it has none), both spelled by
    ``normal_host``."""

    origin: str | None
    host: str
    base_host: str | None


def request_target(
    endpoint_host: str, base_url: str | None, endpoint_scheme: str = ""
) -> RequestTarget:
    """The one rule for where a generated command's request goes: a path when
    *endpoint_host* is *base_url*'s host (``_on_base_host``), and otherwise an origin
    of the endpoint's host and *endpoint_scheme*, the scheme it was recorded under
    (``Endpoint.scheme``). An endpoint with no recorded scheme (a hand-built one)
    takes *base_url*'s, and ``https`` when *base_url* has no host, where no path
    resolves and every endpoint gets an origin."""
    base = _read_base_url(base_url)
    scheme = endpoint_scheme or ("https" if base is None else base.scheme)
    host = normal_host(scheme, endpoint_host)
    origin = None if _on_base_host(scheme, endpoint_host, base) else f"{scheme}://{host}"
    return RequestTarget(origin=origin, host=host, base_host=None if base is None else base.host)


@dataclass(frozen=True)
class OtherHostCommand:
    """A generated command whose request is an absolute URL: its registered name, the
    host it calls, and ``base_url``'s host (``None`` when the plugin has no
    ``base_url`` with a host to read). A record only: ``graftpunk.cli`` words the
    line a writer prints for it."""

    name: str
    host: str
    base_host: str | None


def _other_host(name: str, target: RequestTarget) -> OtherHostCommand | None:
    """The command registered as *name*, as an ``OtherHostCommand`` when *target*
    gives its request an origin, else ``None``: a projection of the one
    ``request_target`` result its stub was rendered from."""
    if target.origin is None:
        return None
    return OtherHostCommand(name=name, host=target.host, base_host=target.base_host)


def _target_for(command: PlannedCommand, base_url: str | None) -> RequestTarget:
    """Where *command*'s request goes under *base_url*: the one call to
    ``request_target`` behind ``render_command`` (``gp plugin add-command``),
    ``_render_command_stubs``, and ``other_host_commands`` (``gp plugin new``), so
    the two writers agree by construction."""
    return request_target(command.endpoint.host, base_url, command.endpoint.scheme)


GRAPHQL_HELPER = "_graphql"
"""The plugin method every GraphQL command stub calls (#367)."""

GRAPHQL_DIR = "graphql"
"""The directory beside the plugin module that holds the operations' documents."""


def _python_literal(value: object) -> str:
    """A recorded JSON scalar as a one-line Python literal."""
    if isinstance(value, str):
        return quoted_literal(value)
    if value is None or isinstance(value, bool):
        return repr(value)
    if isinstance(value, (int, float)):
        return repr(value)
    raise TypeError(f"not a JSON scalar: {value!r}")


def _value_lines(value: object, *, indent: int, prefix: str, suffix: str) -> list[str]:
    """*value*, a JSON value, as Python source at *indent* spaces after *prefix*:
    an object or array exploded one entry per line with a magic trailing comma
    (the shape ``ruff format`` keeps), a scalar on its own line (a long string
    wrapped by ``literal_lines``)."""
    pad = " " * indent
    if isinstance(value, Mapping):
        if not value:
            return [f"{pad}{prefix}{{}}{suffix}"]
        lines = [f"{pad}{prefix}{{"]
        for key, item in value.items():
            lines.extend(
                _value_lines(
                    item, indent=indent + INDENT_STEP, prefix=f"{quoted_literal(key)}: ", suffix=","
                )
            )
        return [*lines, f"{pad}}}{suffix}"]
    if isinstance(value, list):
        if not value:
            return [f"{pad}{prefix}[]{suffix}"]
        lines = [f"{pad}{prefix}["]
        for item in value:
            lines.extend(_value_lines(item, indent=indent + INDENT_STEP, prefix="", suffix=","))
        return [*lines, f"{pad}]{suffix}"]
    if isinstance(value, str):
        return literal_lines(value, indent=indent, prefix=prefix, trailing_comma=suffix == ",")
    return [f"{pad}{prefix}{_python_literal(value)}{suffix}"]


_FILE_SLUG_RE = re.compile(r"[^0-9A-Za-z]+")


def graphql_document_stem(command: PlannedCommand) -> str | None:
    """The stem of *command*'s GraphQL document file: the path's slug and the
    operation, ``graphql_OrdersByCustomer`` for ``POST /graphql (OrdersByCustomer)``
    (the command's own name in place of the operation for an anonymous one), so
    one operation name on two paths gets two files; None for a command with no
    operation, or one whose recordings sent no document."""
    endpoint = command.endpoint
    if not endpoint.operation or endpoint.graphql_document is None:
        return None
    slug = _FILE_SLUG_RE.sub("_", endpoint.template).strip("_") or "root"
    stem = command.identifier if endpoint.operation == ANONYMOUS_OPERATION else endpoint.operation
    return f"{slug}_{stem}"


def graphql_document_file(command: PlannedCommand) -> str | None:
    """Where *command*'s GraphQL document is written, relative to the plugin
    module's directory: ``graphql/<stem>.graphql`` (:func:`graphql_document_stem`)."""
    stem = graphql_document_stem(command)
    return None if stem is None else f"{GRAPHQL_DIR}/{stem}.graphql"


def _filled(endpoint: Endpoint) -> FilledDocument | None:
    document = endpoint.graphql_document
    return None if document is None else filled_document(document)


def _fill_lines(filled: FilledDocument) -> list[str]:
    """The GP-FILL comment at the top of a document file that lost inline values,
    naming each by where it was, never its value."""
    if not filled.fills:
        return []
    lines = [
        f"# {GP_FILL_MARKER}: the recorded document held these inline values, which are not",
        "# written here (only form state is):",
    ]
    for fill in filled.fills:
        if fill.removed_default:
            lines.append(f"# - the default of ${fill.variable}: removed")
        elif fill.placeholder:
            lines.append(
                f'# - the value of "{fill.name}" in a variable\'s directive: replaced with '
                f'"{GP_FILL_MARKER}"'
            )
        else:
            lines.append(
                f'# - the value of "{fill.name}": now the variable ${fill.variable} '
                f"({fill.type}, guessed from the value; check it against the schema)"
            )
    return lines


def _document_text(endpoint: Endpoint) -> str | None:
    """The text of *endpoint*'s document file: the recorded document byte for byte,
    or, when it held inline values that are not form state, the document
    :func:`graftpunk.har.graphql.filled_document` writes under a GP-FILL comment
    naming each."""
    filled = _filled(endpoint)
    if filled is None:
        return None
    header = _fill_lines(filled)
    return "\n".join(header) + "\n" + filled.text if header else filled.text


def graphql_files(planned: list[PlannedCommand]) -> dict[str, str]:
    """Each GraphQL command's document file, relative to the plugin module's
    directory (:func:`_document_text`).

    Raises:
        CommandSelectionError: two commands would write different documents to one
            file, compared without regard to case as a case-insensitive filesystem
            compares names.
    """
    files: dict[str, str] = {}
    owners: dict[str, tuple[str, PlannedCommand]] = {}
    for command in planned:
        where = graphql_document_file(command)
        text = _document_text(command.endpoint)
        if where is None or text is None:
            continue
        seen = owners.get(where.casefold())
        if seen is not None:
            other_where, other = seen
            if other_where == where and files[where] == text:
                continue
            raise CommandSelectionError(
                f"Commands {other.identifier} ({other.endpoint.key}) and "
                f"{command.identifier} ({command.endpoint.key}) would write their GraphQL "
                f"documents to one file, {other_where} and {where} compared without regard "
                "to case; select one of them, and write the other's document by hand under "
                "another name."
            )
        owners[where.casefold()] = (where, command)
        files[where] = text
    return files


def _graphql_path(command: PlannedCommand, base_url: str | None) -> str:
    """The URL *command*'s GraphQL request goes to, as the stub writes it."""
    return (_target_for(command, base_url).origin or "") + command.endpoint.template


def _shared_extensions(endpoints: list[Endpoint]) -> dict[str, object]:
    """The constant extensions every one of *endpoints* that recorded any recorded
    with one value. A row with none (a persisted query, an anonymous probe) does not
    empty the set: the helper sends what the site's client sends alongside."""
    recorded = [endpoint for endpoint in endpoints if endpoint.graphql_extensions]
    if not recorded:
        return {}
    shared = dict(recorded[0].graphql_extensions)
    for endpoint in recorded[1:]:
        shared = {
            k: v
            for k, v in shared.items()
            if k in endpoint.graphql_extensions and endpoint.graphql_extensions[k] == v
        }
    return shared


def _shared_headers(endpoints: list[Endpoint], spellings: Mapping[str, str]) -> list[str]:
    """The printable custom header names every one of *endpoints* recorded."""
    if not endpoints:
        return []
    names = list(printable_custom_headers(endpoints[0], spellings))
    for endpoint in endpoints[1:]:
        others = {h.casefold() for h in printable_custom_headers(endpoint, spellings)}
        names = [name for name in names if name.casefold() in others]
    return names


def _render_graphql_helper(
    endpoints: list[Endpoint], path: str, spellings: Mapping[str, str]
) -> list[str]:
    """The plugin's one GraphQL transport, ``_graphql``, at class-body indentation:
    every GraphQL stub calls it with its operation and variables. It sends what
    every recorded GraphQL request of *endpoints* carried: ``operationName``, the
    document read from ``graphql/`` beside the module (or a persisted query's
    hash), the variables (``None`` left out), the constant extensions, and the
    custom header names, whose values are left to fill as every stub's are."""
    extensions = _shared_extensions(endpoints)
    headers = _shared_headers(endpoints, spellings)
    lines = [
        f"{L1}def {GRAPHQL_HELPER}(",
        f"{L2}self,",
        f"{L2}ctx: CommandContext,",
        f"{L2}operation: str | None,",
        f"{L2}variables: dict[str, object],",
        f"{L2}*,",
        f"{L2}document: str | None = None,",
        f"{L2}persisted_query: dict[str, object] | None = None,",
        *literal_lines(path, indent=len(L2), prefix="path: str = "),
        f"{L1}) -> dict:",
    ]
    lines.extend(
        wrapped_docstring_block(
            "Send one GraphQL operation as the recording sent it: its name, its document "
            f"from {GRAPHQL_DIR}/<document>.graphql beside this module (or the persisted "
            "query, sent by hash), the variables given (None left out), and the "
            "extensions and headers every recorded GraphQL request carried.",
            indent=len(L2),
        )
    )
    held = sorted({key for e in endpoints for key in e.graphql_held_extensions})
    if held:
        lines.extend(
            wrapped_comment_lines(
                f"{GP_FILL_MARKER}: the recording also sent extension values that are not "
                f"written here, only form state is: {'; '.join(held)}. Add them to "
                "extensions below if the site needs them.",
                indent=len(L2),
            )
        )
    lines.append(f"{L2}body: dict[str, object] = {{")
    lines.append(f"{L3}" + '"variables": {k: v for k, v in variables.items() if v is not None},')
    lines.append(f"{L2}}}")
    lines.append(f"{L2}if operation is not None:")
    lines.append(f'{L3}body["operationName"] = operation')
    lines.extend(_value_lines(extensions, indent=len(L2), prefix="extensions: dict = ", suffix=""))
    lines.append(f"{L2}if persisted_query is not None:")
    lines.append(f'{L3}extensions = {{**extensions, "persistedQuery": persisted_query}}')
    lines.append(f"{L2}elif document is not None:")
    lines.append(f'{L3}source = Path(__file__).parent / "{GRAPHQL_DIR}" / f"{{document}}.graphql"')
    lines.append(f'{L3}body["query"] = source.read_text(encoding="utf-8")')
    lines.append(f"{L2}if extensions:")
    lines.append(f'{L3}body["extensions"] = extensions')
    call = [
        f"{L2}return ctx.request_json(",
        f'{L3}"POST",',
        f"{L3}path,",
        f'{L3}role="xhr",',
        f"{L3}json=body,",
    ]
    if headers:
        call.extend(exploded_dict_lines("headers", [(h, f'"{GP_FILL_MARKER}"') for h in headers]))
    lines.extend([*call, f"{L2})"])
    return lines


def _graphql_operation_notes(endpoint: Endpoint) -> list[str]:
    """The GP-FILL notes a GraphQL stub carries about what it did not copy."""
    notes: list[str] = []
    filled = _filled(endpoint)
    if filled is not None and filled.fills:
        notes.append(
            f"{GP_FILL_MARKER}: the recorded document held {len(filled.fills)} inline "
            "value(s) that are not form state, which its .graphql file does not hold (its "
            "first lines say where each was). A value now passed as a variable is an "
            "option here with no default; check the variable's type there against the "
            "site's schema."
        )
    if _persisted_without_hash(endpoint):
        notes.append(
            f"{GP_FILL_MARKER}: every recording sent this operation as a persisted query "
            "with no sha256Hash and no document, so neither was recorded and this command "
            f"raises until you add one: write the document to {GRAPHQL_DIR}/<name>.graphql "
            "and pass document=<name>, or pass persisted_query= with the hash."
        )
    for name in endpoint.graphql_held_variables:
        label = endpoint.body_params.get(name, "a value")
        notes.append(
            f'{GP_FILL_MARKER}: variable "{name}" ({label}) has a recorded value, which is '
            "not written here: only form state (a bool, a small number under a paging name, "
            "an enum value under a setting name) becomes a default. Pass it as an option, or "
            "give the option a default "
            "of your own; gp observe digest's Shared values says which response returns it."
        )
    if endpoint.operation_batched == endpoint.count:
        notes.append(
            f"{GP_FILL_MARKER}: every recording sent this operation in a batch, so gp "
            "observe fixtures writes no fixture for it."
        )
    if printable_query_params(endpoint):
        notes.append(
            f"{GP_FILL_MARKER}: the recording also sent query parameters "
            f"({', '.join(sorted(printable_query_params(endpoint)))}), which {GRAPHQL_HELPER} "
            "does not "
            "send; add them by hand if this operation needs them."
        )
    return notes


def _persisted_without_hash(endpoint: Endpoint) -> bool:
    """True for an operation row whose recordings sent neither a document nor a
    persisted query's hash, so a stub has nothing to send it with."""
    return (
        bool(endpoint.operation)
        and endpoint.graphql_document is None
        and not endpoint.graphql_persisted_hash
    )


_LABEL_BY_GRAPHQL_TYPE = {"Int": "int", "Float": "float", "Boolean": "bool"}


def _filled_declarations(endpoint: Endpoint) -> dict[str, _Declaration | str]:
    """A declaration for each variable the document file gained in place of an inline
    value, or lost a default of, that the recordings did not send: the option the
    stub needs to send it. A list type is left to the author, with why."""
    filled = _filled(endpoint)
    found: dict[str, _Declaration | str] = {}
    for fill in () if filled is None else filled.fills:
        if fill.placeholder or fill.variable in endpoint.body_params or fill.variable in found:
            continue
        base = fill.type.rstrip("!")
        if base.startswith("["):
            found[fill.variable] = "a list value written in the document"
            continue
        declared = _declaration(_LABEL_BY_GRAPHQL_TYPE.get(base, "str"), json_body=True)
        found[fill.variable] = declared
    return found


def _render_graphql_stub(
    command: PlannedCommand,
    run_label: str,
    path: str,
    spellings: Mapping[str, str],
    *,
    helper_path: str | None,
) -> list[str]:
    """A GraphQL operation's command stub: each variable an option, its recorded
    value the default when :func:`graftpunk.har.digest`'s gate passed it, and a
    call to ``_graphql`` with the operation and the variables. *helper_path* is
    the path the helper defaults to; the stub passes its own when it differs."""
    endpoint = command.endpoint
    seen_params = {"self", "ctx", *_RESERVED_OPTION_IDENTIFIERS}
    declarations = {**_body_declarations(endpoint), **_filled_declarations(endpoint)}
    declared = {n: d for n, d in declarations.items() if isinstance(d, _Declaration)}
    identifier_for = {name: _param_identifier(name, seen_params) for name in sorted(declared)}
    option_names = {_option_name(i) for i in identifier_for.values()}
    params = ["self", "ctx: CommandContext"]
    param_specs: list[str] = []
    flag_notes: list[str] = []
    for name in sorted(declared):
        declaration = declared[name]
        identifier = identifier_for[name]
        default = endpoint.graphql_defaults.get(name)
        literal = "None" if default is None else _python_literal(default)
        params.append(f"{identifier}: {declaration.annotation} | None = {literal}")
        click_kwargs: ClickKwargs = ()
        if declaration.multiple:
            click_kwargs = (("multiple", True),)
        elif declaration.label == "bool":
            flag = _negatable_flag(identifier, option_names)
            click_kwargs = (("is_flag", True), ("flag", flag))
            if "/" not in flag:
                positive = flag.removeprefix("--")
                flag_notes.append(
                    f'{GP_FILL_MARKER}: "{name}" can send true but not false: --no-{positive} '
                    f"and --{positive}-false are both other options of this command."
                )
        keywords = declaration.keywords
        if default is not None:
            keywords = (*keywords, f"default={literal}")
        param_specs.append(_param_spec(identifier, keywords, click_kwargs=click_kwargs))
    needs_specs = _needs_param_specs(endpoint)
    summary = f"{command.method} {endpoint.key.partition(' ')[2]}: seen {endpoint.count} time(s) "
    summary += f"in run {run_label}."
    lines = _decorator_lines(command, param_specs if needs_specs else [])
    lines.append(f"{L1}def {command.identifier}(")
    lines.extend(f"{L2}{p}," for p in params)
    lines.append(f"{L1}) -> dict:")
    lines.append(f'{L2}"""')
    lines.extend(wrapped_docstring_lines(summary))
    if endpoint.shape is not None and endpoint.shape.kind != "unavailable":
        shape_line = f"Shape: {summarize_shape(endpoint.shape, depth=_SCAFFOLD_SHAPE_DEPTH)}."
        lines.append("")
        lines.extend(wrapped_docstring_lines(shape_line))
    lines.append(f'{L2}"""')
    notes = [
        *_graphql_operation_notes(endpoint),
        *_recording_gap_notes(endpoint, "", spellings),
        *flag_notes,
        *_logged_out_notes(endpoint, "request_json"),
    ]
    for note in notes:
        lines.extend(wrapped_comment_lines(note, indent=len(L2)))
    for field_name, reason in sorted(
        (n, d) for n, d in declarations.items() if not isinstance(d, _Declaration)
    ):
        lines.extend(
            wrapped_comment_lines(
                f'{GP_FILL_MARKER}: variable "{field_name}" is not an option: the recording '
                f"sent {reason}, which no command-line option sends as recorded. Add it to the "
                "variables by hand if this command needs it.",
                indent=len(L2),
            )
        )
    named = endpoint.operation != ANONYMOUS_OPERATION
    if _persisted_without_hash(endpoint):
        lines.append(f"{L2}raise NotImplementedError(")
        lines.append(f'{L3}"No GraphQL document or persisted query hash was recorded for this "')
        lines.append(f'{L3}"operation: see the {GP_FILL_MARKER} note above."')
        lines.append(f"{L2})")
        lines.append("")
        return lines
    lines.append(f"{L2}return self.{GRAPHQL_HELPER}(")
    lines.append(f"{L3}ctx,")
    lines.append(f"{L3}{quoted_literal(endpoint.operation) if named else 'None'},")
    if identifier_for:
        lines.append(f"{L3}{{")
        for name in sorted(identifier_for):
            entry = (
                f"{' ' * (len(L3) + INDENT_STEP)}{quoted_literal(name)}: {identifier_for[name]},"
            )
            lines.append(entry)
        lines.append(f"{L3}}},")
    else:
        lines.append(f"{L3}{{}},")
    document_stem = graphql_document_stem(command)
    if document_stem is not None:
        lines.append(f"{L3}document={quoted_literal(document_stem)},")
    if endpoint.graphql_document is None and endpoint.graphql_persisted_hash:
        persisted = {
            "version": endpoint.graphql_persisted_version or 1,
            "sha256Hash": endpoint.graphql_persisted_hash,
        }
        lines.extend(_value_lines(persisted, indent=len(L3), prefix="persisted_query=", suffix=","))
    if path != helper_path:
        lines.extend(literal_lines(path, indent=len(L3), prefix="path="))
    lines.append(f"{L2})")
    lines.append("")
    return lines


def _render_command_stub(
    command: PlannedCommand,
    run_label: str,
    target: RequestTarget,
    bodies_where: str,
    spellings: Mapping[str, str],
    *,
    graphql_helper_path: str | None = None,
) -> list[str]:
    endpoint = command.endpoint
    if endpoint.operation:
        path = (target.origin or "") + endpoint.template
        return _render_graphql_stub(
            command, run_label, path, spellings, helper_path=graphql_helper_path
        )
    method = command.method
    name = command.identifier
    # "self" and "ctx" are taken before any site parameter is named, so a site
    # parameter called either cannot shadow the stub's own arguments; so are the
    # CLI's own option names (_RESERVED_OPTION_IDENTIFIERS).
    seen_params = {"self", "ctx", *_RESERVED_OPTION_IDENTIFIERS}
    url_text, path_params = _templated_url(endpoint.template, seen_params)
    url_text = (target.origin or "") + url_text
    is_json = _is_json_endpoint(endpoint)
    call, role, return_type = (
        ("request_json", "xhr", "dict") if is_json else ("request_text", "navigation", "str")
    )
    extras = _declared_extras(endpoint)
    undeclared = _undeclared_body_fields(endpoint)
    body_keys = _body_field_keys(endpoint)

    params = ["self", "ctx: CommandContext"] + [f"{p}: str" for p in path_params]
    param_specs = [_param_spec(p, ("required=True",)) for p in path_params]
    identifier_for = {extra: _param_identifier(extra, seen_params) for extra in sorted(extras)}
    option_names = {_option_name(i) for i in [*path_params, *identifier_for.values()]}
    flag_notes: list[str] = []
    for extra in sorted(extras):
        declaration = extras[extra]
        params.append(f"{identifier_for[extra]}: {declaration.annotation} | None = None")
        click_kwargs: ClickKwargs = ()
        if declaration.multiple:
            click_kwargs = (("multiple", True),)
        elif declaration.label == "bool":
            flag = _negatable_flag(identifier_for[extra], option_names)
            click_kwargs = (("is_flag", True), ("flag", flag))
            if "/" not in flag:
                positive = flag.removeprefix("--")
                flag_notes.append(
                    f'{GP_FILL_MARKER}: "{extra}" can send true but not false: --no-{positive} '
                    f"and --{positive}-false are both other options of this command."
                )
        param_specs.append(
            _param_spec(identifier_for[extra], declaration.keywords, click_kwargs=click_kwargs)
        )

    # Through quoted_literal like every other captured value: the method comes from
    # the capture, so it is not this module's to assume is quote-free.
    call_lines = [f"{L3}{quoted_literal(method)},"]
    call_lines.extend(url_expr_lines(url_text, is_fstring=bool(path_params), indent=len(L3)))
    call_lines.append(f"{L3}role={quoted_literal(role)},")
    if printable_query_params(endpoint):
        entries = [(p, identifier_for[p]) for p in sorted(printable_query_params(endpoint))]
        call_lines.extend(exploded_dict_lines("params", entries))
    if body_keys:
        entries = [(p, identifier_for[body_keys[p]]) for p in sorted(body_keys)]
        if endpoint.body_kind == "form":
            # Sent as the recording sent it. ctx.request_* drops a None value
            # from data= and spells a bool true/false, as it does for params=.
            call_lines.extend(exploded_dict_lines("data", entries))
        else:
            # json= is sent as given, so an option left off is left out here,
            # rather than sent as null.
            call_lines.extend(given_entries_dict_lines("json", entries))
    custom_headers = printable_custom_headers(endpoint, spellings)
    if custom_headers:
        entries = [(h, f'"{GP_FILL_MARKER}"') for h in custom_headers]
        call_lines.extend(exploded_dict_lines("headers", entries))

    summary = f"{method} {endpoint.template}: seen {endpoint.count} time(s) in run {run_label}."
    # endpoint.shape is the fixture recording's own shape (None when that
    # recording is not JSON), so the line only ever describes what the
    # generated test's fixture actually holds. An unavailable shape (a JSON
    # body too large to have been captured whole, or nested too deep to parse)
    # is not a fact about the site either, so the docstring says nothing rather
    # than guessing.
    shape_known = endpoint.shape is not None and endpoint.shape.kind != "unavailable"

    lines = _decorator_lines(command, param_specs if _needs_param_specs(endpoint) else [])
    lines.append(f"{L1}def {name}(")
    lines.extend(f"{L2}{p}," for p in params)
    lines.append(f"{L1}) -> {return_type}:")
    lines.append(f'{L2}"""')
    lines.extend(wrapped_docstring_lines(summary))
    if shape_known:
        shape_line = f"Shape: {summarize_shape(endpoint.shape, depth=_SCAFFOLD_SHAPE_DEPTH)}."
        lines.append("")
        lines.extend(wrapped_docstring_lines(shape_line))
    lines.append(f'{L2}"""')
    family_identifier = _family_identifier(endpoint, path_params)
    if family_identifier is not None:
        lines.extend(
            wrapped_comment_lines(
                f"{endpoint.template} stands for {len(endpoint.family_members)} recorded "
                f"templates that differ only in the segment {family_identifier} fills (gp "
                f"observe digest lists them); {family_identifier} is a neutral name: rename it "
                "here and in its test to what that segment names.",
                indent=len(L2),
            )
        )
    for note in [
        *_recording_gap_notes(endpoint, bodies_where, spellings),
        *flag_notes,
        *_logged_out_notes(endpoint, call),
    ]:
        lines.extend(wrapped_comment_lines(note, indent=len(L2)))
    for field_name, reason in sorted(undeclared.items()):
        lines.extend(
            wrapped_comment_lines(
                f'{GP_FILL_MARKER}: body field "{field_name}" is not an option: the recording '
                f"sent {reason}, which no command-line option sends as recorded. Add it to the "
                "body by hand if this command needs it.",
                indent=len(L2),
            )
        )
    if path_params:
        lines.append(
            f"{L2}# Each path value is percent-encoded, so a / ? or # in it stays in its segment."
        )
        lines.extend(f'{L2}{p} = _quote_path({p}, safe="")' for p in path_params)
    if not is_json:
        lines.extend(_inline_json_example(endpoint))
    lines.append(_ENDPOINT_COMMENT)
    lines.append(f"{L2}return ctx.{call}(")
    lines.extend(call_lines)
    lines.append(f"{L2})")
    lines.append("")
    return lines


_INLINE_STATE_READER = (
    "def inline_state(page: str) -> dict:",
    "    from graftpunk.har.inline_state import read_inline_json",
    "",
    "    state = read_inline_json(",
    "        page,",
)
_INLINE_STATE_READER_END = (
    "    )",
    "    if state is None:",
    '        raise ValueError("the inline JSON state is not on the page")',
    "    return state",
)


def _ascii_literal(value: str) -> str:
    """*value* as :func:`pysrc.quoted_literal` quotes a captured literal (the quote
    ``ruff format`` settles on), with every character that is not printable ASCII as
    its escape (:func:`_escaped_char`), so the literal holds no line separator."""
    return "".join(
        char if " " <= char <= "~" else _escaped_char(char) for char in quoted_literal(value)
    )


def _commented_quoted_lines(value: str, *, indent: int, inner: int) -> list[str]:
    """*value* as a ``"value",`` argument commented out at *indent* with the argument
    *inner* columns further in, quoted by :func:`_ascii_literal`: one line when it
    fits the generated width, else an implicit string concatenation inside
    parentheses, one chunk a line, each chunk quoted on its own and never split
    inside an escape. Removing ``# `` from each line gives the argument back, ruff
    clean."""
    pad = f"{' ' * indent}# {' ' * inner}"
    single = f"{pad}{_ascii_literal(value)},"
    if len(single) <= GENERATED_LINE_LENGTH:
        return [single]
    chunk_pad = f"{pad}{' ' * INDENT_STEP}"
    budget = GENERATED_LINE_LENGTH - len(chunk_pad)
    chunks: list[str] = []
    chunk = ""
    for char in value:
        if chunk and len(_ascii_literal(chunk + char)) > budget:
            chunks.append(chunk)
            chunk = ""
        chunk += char
    chunks.append(chunk)
    return [f"{pad}(", *(f"{chunk_pad}{_ascii_literal(c)}" for c in chunks), f"{pad}),"]


def _inline_json_example(endpoint: Endpoint) -> list[str]:
    """For an HTML page that holds inline JSON state (``Endpoint.inline_json``): a
    comment naming its target and shape, then a commented function that reads the
    object from the page's text with
    :func:`graftpunk.har.inline_state.read_inline_json`, the digest's own scan, so it
    returns the object the digest reported. It is set apart by a blank line before
    and after, as ``ruff format`` sets apart a nested function. Removing each ``# ``
    gives a function that compiles and is ruff clean, and so does leaving it
    commented. Nothing when the page holds none. The request is never changed."""
    state = endpoint.inline_json
    if state is None:
        return []
    shape = summarize_shape(state.shape, depth=_SCAFFOLD_SHAPE_DEPTH)
    lines = [""]
    lines.extend(
        wrapped_comment_lines(
            f"The page carries its data as inline JSON state: {_comment_safe(state.target)}, "
            f"shaped {shape} (gp observe digest). To return that object instead of the "
            "page, uncomment inline_state below, return "
            "inline_state(ctx.request_text(...)) with the request's own arguments, and set "
            "the return annotation to dict.",
            indent=len(L2),
        )
    )
    lines.extend(f"{L2}# {line}".rstrip() for line in _INLINE_STATE_READER)
    lines.extend(_commented_quoted_lines(state.target, indent=len(L2), inner=2 * INDENT_STEP))
    lines.extend(f"{L2}# {line}" for line in _INLINE_STATE_READER_END)
    lines.append("")
    return lines


def _family_identifier(endpoint: Endpoint, path_params: list[str]) -> str | None:
    """The stub's identifier for *endpoint*'s family placeholder, among *path_params*
    (``_templated_url``'s, in template order); None for an endpoint that is no
    family."""
    if not endpoint.family_members:
        return None
    names = [match.group(1) for match in URL_PLACEHOLDER_RE.finditer(endpoint.template)]
    return path_params[names.index(endpoint.family_placeholder)]


def _fixture_template(endpoint: Endpoint) -> str:
    """The template *endpoint*'s generated test reads a fixture for: its own, or for a
    family row the member its fixture recording came from. That test passes the
    member's value (``Endpoint.family_fixture_value``), so the request it issues is
    one the run recorded, answered by the fixture ``gp observe fixtures`` writes for
    that member."""
    if not endpoint.family_members:
        return endpoint.template
    return endpoint.template.replace(
        "{" + endpoint.family_placeholder + "}", endpoint.family_fixture_value
    )


def _ordered_endpoints(d: RunDigest) -> list[Endpoint]:
    """The endpoints the scaffold renders a stub for, most useful first. The login
    flow's own endpoints are skipped by the digest's ``login_flow`` flag, and a family
    row is only a suggestion: it is rendered when a ``--command`` names it, never by
    default, so a run renders the same stubs whether or not it holds a family."""
    kept = [e for e in d.endpoints if not e.login_flow and not e.family_members]
    return sorted(kept, key=lambda e: (not _is_json_endpoint(e), -e.count, e.template))


def _run_label(d: RunDigest) -> str:
    return f"{d.source.session}/{d.source.run_id}" if d.source.session else "the supplied HAR"


def _bodies_location(d: RunDigest) -> str:
    """Where a stub says a body file in bodies/ is: in the named run, or beside the
    HAR the digest was given. The stub outlives the session that read the recording."""
    if d.source.session:
        return f"in run {d.source.session}/{d.source.run_id}"
    return "beside the supplied HAR"


@dataclass(frozen=True)
class RenderedCommand:
    """One stub, at class-body indentation with no trailing blank line; every
    ``(module, name)`` import the stub references, which an inserter merges as it is
    handed them; the fixture filename its test looks for, or ``None`` when
    ``_no_fixture_is_written`` says ``gp observe fixtures`` writes no fixture for
    this endpoint (its test needs a fixture of its own instead); and, when its
    request is an absolute URL on a host other than ``base_url``'s, which one."""

    lines: tuple[str, ...]
    imports: tuple[tuple[str, str], ...]
    fixture: str | None
    other_host: OtherHostCommand | None = None
    # A GraphQL command's document file, relative to the plugin module's directory,
    # and its text; and the ``_graphql`` helper's lines (class-body indentation, no
    # trailing blank line) when the stub needs the class to gain one (#367).
    files: tuple[tuple[str, str], ...] = ()
    helper: tuple[str, ...] = ()


def _default_commands(d: RunDigest) -> list[PlannedCommand]:
    """Every eligible endpoint up to ``_MAX_SCAFFOLD_ENDPOINTS``, under generated names:
    what a render produces when the spec selects nothing."""
    seen_names: set[str] = set(policy.RESERVED_COMMAND_NAMES) | set(policy.GENERATED_MODULE_NAMES)
    seen_names.add(GRAPHQL_HELPER)
    return [
        PlannedCommand(_default_name(e, seen_names), None, e.methods[0], e)
        for e in _ordered_endpoints(d)[:_MAX_SCAFFOLD_ENDPOINTS]
    ]


def _default_name(endpoint: Endpoint, seen: set[str]) -> str:
    """A default command's method name: a named GraphQL operation's own name snake
    cased (``OrdersByCustomer`` gives ``orders_by_customer``, #367), else the
    template's (:func:`_command_name`)."""
    if not endpoint.operation or endpoint.operation == ANONYMOUS_OPERATION:
        return _command_name(endpoint.template, seen)
    base = _snake_cased(endpoint.operation).strip("_")[:MAX_COMMAND_NAME] or "operation"
    return _deduped(_safe_identifier(base, digit_prefix="n_"), seen)


def _planned(spec: ScaffoldSpec) -> list[PlannedCommand]:
    """The stubs a render produces: the spec's explicit selections, planned by
    ``selection.py``, or else the default choice. The renderer makes that choice;
    ``selection.py`` owns only the explicit case."""
    if spec.digest is None:
        return []
    if spec.commands:
        return planned_commands(spec.digest, spec.commands)
    return _default_commands(spec.digest)


def render_command(
    command: PlannedCommand, d: RunDigest, base_url: str | None, *, has_helper: bool = False
) -> RenderedCommand:
    """The single-command entry point: the stub ``gp plugin new`` writes for *command*,
    which ``gp plugin add-command`` inserts on its own. *base_url* is the plugin's, or
    ``None`` when it has none to read; ``_target_for`` is evaluated once, and both
    the stub's request and ``other_host`` read that one result.

    For a GraphQL command, *has_helper* says whether the plugin class already
    defines ``_graphql``: when it does, the stub passes its own path, since the
    helper's default is not known here; when it does not, the result carries the
    helper, defaulting to this command's path, for the inserter to add."""
    target = _target_for(command, base_url)
    spellings = header_spellings(d)
    graphql = bool(command.endpoint.operation)
    path = _graphql_path(command, base_url) if graphql else None
    helper_path = None if has_helper else path
    lines = _render_command_stub(
        command,
        _run_label(d),
        target,
        _bodies_location(d),
        spellings,
        graphql_helper_path=helper_path,
    )
    imports = [(_PLUGINS_MODULE, "CommandContext"), (_PLUGINS_MODULE, "command")]
    if _needs_param_specs(command.endpoint):
        imports.append((_PLUGINS_MODULE, "PluginParamSpec"))
    if URL_PLACEHOLDER_RE.search(command.endpoint.template) and not graphql:
        # Under a private alias, the same reason _render_plugin_module gives one:
        # a site parameter may be named quote. The stub always calls it when the
        # endpoint templates a path segment (see _render_command_stub above).
        imports.append(("urllib.parse", "quote as _quote_path"))
    helper: tuple[str, ...] = ()
    if graphql and helper_path is not None:
        helper = tuple(_render_graphql_helper([command.endpoint], helper_path, spellings))
        imports.append(("pathlib", "Path"))
    fixture = (
        None
        if _no_fixture_is_written(command.endpoint)
        else capture_filename(
            command.method,
            _fixture_template(command.endpoint),
            _fixture_type(command.endpoint),
            command.endpoint.operation,
        )
    )
    return RenderedCommand(
        lines=tuple(lines[:-1] if lines[-1] == "" else lines),
        imports=tuple(imports),
        fixture=fixture,
        other_host=_other_host(command.registered_name, target),
        files=tuple(graphql_files([command]).items()),
        helper=helper,
    )


def _logged_out_notes(endpoint: Endpoint, call: RuntimeCall) -> list[str]:
    """The note a stub carries about what its endpoint answered logged out (``gp
    observe probe``), for a stub that sends with *call*; empty when the endpoint was
    not probed or its class calls for no advice. The exception a note names is
    :func:`runtime_raises`'s answer. Paths and key names come from the run's files,
    so each is made safe to sit in a comment."""
    if endpoint.logged_out is None:
        return []
    notes = _logged_out_advice(endpoint.logged_out, call)
    if notes and endpoint.logged_out.recorded_status is None:
        notes.append(
            "The run holds no answer from this endpoint known to come from a live session, "
            "so a live session may be answered the same way."
        )
    return notes


def _withheld_sentence(entry: LoggedOutEntry) -> str:
    names = _comment_safe(withheld_names(entry))
    answer = "the refusal" if entry.probe_class == "rejected" else "this answer"
    return (
        f"The probe did not send {names}, which the recording did, so {answer} may be for "
        "the missing header rather than the missing session."
    )


def _logged_out_advice(entry: LoggedOutEntry, call: RuntimeCall) -> list[str]:
    """What :func:`_logged_out_notes` says about *entry*'s answer itself."""
    # Both calls raise a status error before reading the body, so advice about the
    # answer would never run; a rejection is the one status they read as a session.
    status = entry.final_status
    if entry.probe_class != "rejected" and status is not None and status >= 400:
        return []
    if runtime_catches(entry, call):
        if may_be_for_a_header(entry):
            return [
                f"Logged out, this endpoint answered HTTP {status}: {call} raises "
                f"SessionRejectedError then (gp observe probe). {_withheld_sentence(entry)}"
            ]
        # A page with a form that is not classed by it: the recorded page holds one too.
        if entry.probe_class != "rejected" and entry.login_signal != "login_form":
            return [
                f"Logged out, this endpoint answered a login form: {call} raises "
                "SessionRejectedError then (gp observe probe). The page recorded logged in "
                f"holds a login form too, so {call} raises it on that page as well."
            ]
        answered = f"HTTP {status}" if entry.probe_class == "rejected" else "a login form"
        return [
            f"Logged out, this endpoint answered {answered}: {call} raises "
            "SessionRejectedError then, so it needs no session check of its own (gp observe "
            "probe)."
        ]
    raised = runtime_raises(entry, call)
    lead = f"{GP_FILL_MARKER}: logged out,"
    if entry.probe_class == "login_page":
        if call == "request_text":
            return [
                f"{lead} this endpoint answers a login page, and request_text decides by "
                "status alone, so it returns that page on a dead session; check the text and "
                "raise SessionRejectedError(...)."
            ]
        if entry.login_signal == "auth_path" and raised == "UnexpectedResponseError":
            where = f", {_comment_safe(entry.final_path)}," if entry.final_path else ""
            return [
                f"{lead} this endpoint ends on an auth path{where} with a page that holds no "
                f"password form, so {call} raises {raised} there, not SessionRejectedError; "
                "catch it and raise SessionRejectedError(...) for a dead session."
            ]
    withheld = [_withheld_sentence(entry)] if withheld_names(entry) else []
    # request_text hands a JSON answer back unparsed.
    as_text = "request_text returns as text, deciding by status alone; parse what it returns"
    if entry.probe_class == "empty_data":
        paths, lists = entry.emptied_paths, entry.emptied_lists
        shown = _comment_safe(emptied_names(entry)) or f"{entry.emptied_count} unnamed field(s)"
        if not paths and lists and len(lists) == entry.emptied_count:
            one = len(lists) == 1
            return [
                f"Logged out, this endpoint answers {status} with "
                f"{'an empty list' if one else 'empty lists'} at {shown}. "
                f"The {'list' if one else 'lists'} may also be empty with a live session, so "
                f"{'it' if one else 'they'} cannot tell a dead session (gp observe probe)."
            ]
        condition = ""
        if paths and entry.emptied_check:
            *parents, last = (quoted_literal(key) for key in paths[0].split("."))
            holder = "body" + "".join(f"[{key}]" for key in parents)
            # .get(), because a key the logged-out answer lacks is one it emptied.
            value = f"{holder}.get({last})"
            condition = _comment_safe(
                f"{value} is None" if entry.emptied_check == "null" else f"not {value}"
            )
        check = f"if {condition}: raise SessionRejectedError(...)"
        fallback = (
            "check the field that is empty logged out, unless it is a list, which may also be "
            "empty with a live session"
        )
        opening = f"{lead} this endpoint answers {status} with {shown} empty, which"
        if call == "request_json":
            advice = f"check it, for example: {check}" if condition else fallback
            return [f"{opening} no status check sees; {advice}"]
        advice = (
            f"and check it, for example: body = json.loads(text), then {check}"
            if condition
            else f"(body = json.loads(text)) and {fallback}"
        )
        return [f"{opening} {as_text} {advice}"]
    if entry.probe_class == "graphql_error":
        errors = "GraphQL errors" if entry.graphql else "errors"
        if call == "request_json":
            what = "operation" if entry.graphql else "endpoint"
            return [
                f"{lead} this {what} answers with {errors} and no data, which "
                f"request_json returns as JSON; check it, for example: {GRAPHQL_ERROR_CHECK}"
            ]
        return [
            f"{lead} this endpoint answers with {errors} and no data, which {as_text} "
            f"and check it, for example: body = json.loads(text), then {GRAPHQL_ERROR_CHECK}"
        ]
    if entry.probe_class == "html_for_non_html":
        if call == "request_text":
            return [
                f"{lead} this endpoint answers an HTML page where the recording held another "
                "type, and status alone will not catch a dead session here; check the text and "
                "raise SessionRejectedError(...).",
                *withheld,
            ]
        if raised == "UnexpectedResponseError":
            return [
                f"{lead} this endpoint answers an HTML page that is not a login form, so "
                f"{call} raises {raised}, not SessionRejectedError, on a dead session; catch "
                "it and raise SessionRejectedError(...) for a dead session.",
                *withheld,
            ]
    if entry.probe_class == "same_as_logged_in":
        return [
            "Logged out, this endpoint answers the same shape as logged in, so its shape cannot "
            "tell a dead session; it may be public, or a value in it may differ (gp observe "
            "probe)."
        ]
    return []


def _recording_gap_notes(
    endpoint: Endpoint, bodies_where: str, spellings: Mapping[str, str]
) -> list[str]:
    """The GP-FILL notes for what the recording holds and the stub cannot use: names
    the digest dropped, one note per cause, and a request body the recorder could
    not capture. A stub never loses a recorded field without saying so and why."""
    notes: list[str] = []
    ids = (endpoint.query_keys_dropped_as_ids, endpoint.body_keys_dropped_as_ids)
    if any(ids):
        notes.append(
            f"{GP_FILL_MARKER}: {ids[0]} recorded query field(s) and {ids[1]} body field(s) were "
            "left out because their names held an account value; add any this command needs "
            "by hand."
        )
    non_names = (endpoint.query_keys_dropped_as_non_names, endpoint.body_keys_dropped_as_non_names)
    if any(non_names):
        notes.append(
            f"{GP_FILL_MARKER}: {non_names[0]} recorded query field(s) and {non_names[1]} body "
            "field(s) were left out because their names are not field names (a name starting "
            "with a digit, holding a character a field name does not, or longer than 64 "
            "characters); add any this command needs by hand."
        )
    if endpoint.header_names_dropped_as_ids:
        notes.append(
            f"{GP_FILL_MARKER}: {endpoint.header_names_dropped_as_ids} recorded header name(s) "
            "were left out because they held an account value; add any this command needs "
            "by hand."
        )
    unshown_headers = header_names_not_shown(endpoint.custom_headers, spellings)
    if unshown_headers:
        notes.append(
            f"{GP_FILL_MARKER}: {unshown_headers} recorded header name(s) were left out "
            "because they read as values; add any this command needs by hand."
        )
    unshown_query = query_params_not_shown(endpoint)
    if unshown_query:
        notes.append(
            f"{GP_FILL_MARKER}: {unshown_query} recorded query parameter(s) were left out "
            "because their names read as values; add any this command needs by hand."
        )
    unshown_body = body_params_not_shown(endpoint)
    if unshown_body:
        notes.append(
            f"{GP_FILL_MARKER}: {unshown_body} recorded body field(s) were left out because "
            "their names read as values; add any this command needs by hand."
        )
    sent_body = printable_body_params(endpoint)
    if endpoint.body_not_captured:
        recorded = f"{endpoint.body_not_captured} of {endpoint.count} recording(s)"
        if sent_body:
            notes.append(
                f"{GP_FILL_MARKER}: the request body was not captured in {recorded}, so the "
                "body fields below come from the others and may be incomplete; add any this "
                "command needs by hand."
            )
        else:
            notes.append(
                f"{GP_FILL_MARKER}: the request body was not captured ({recorded} sent one "
                "the recorder could not get), so this stub sends no body; add the body this "
                "command needs by hand."
            )
    if endpoint.body_omitted:
        recorded = f"{endpoint.body_omitted} of {endpoint.count} recording(s)"
        if sent_body:
            notes.append(
                f"{GP_FILL_MARKER}: the request body was left out of {recorded} (over the "
                "capture's max body size, or not text, with no bodies/ directory to keep "
                "it), so the body fields below come from the others and may be incomplete; "
                "add any this command needs by hand."
            )
        else:
            notes.append(
                f"{GP_FILL_MARKER}: the request body was left out of the recording "
                f"({recorded} sent one over the capture's max body size, or not text, and "
                "the capture that recorded it had no bodies/ directory to keep it in), so "
                "this stub sends no body; record the flow again with `gp observe go` or "
                "`gp observe interactive`, which keep such a body in the run's bodies/ "
                "directory, or add the body by hand."
            )
    if endpoint.body_binary:
        size = "" if endpoint.body_binary_size is None else f" ({endpoint.body_binary_size} bytes)"
        stored = f"{bodies_where} as `{endpoint.body_binary_file}`{size}"
        recorded = f"{endpoint.body_binary} of {endpoint.count} recording(s)"
        if sent_body:
            notes.append(
                f"{GP_FILL_MARKER}: {recorded} sent a request body that is not text, kept "
                f"{stored}, so the body fields below come from the others; read that file "
                "and add what this command needs by hand."
            )
        else:
            notes.append(
                f"{GP_FILL_MARKER}: the request body is not text ({recorded} sent a binary "
                f"body, kept {stored}), so this stub sends no body; read that file to see "
                "what the site sends, and build the body this command needs by hand."
            )
    return notes


def _render_command_stubs(spec: ScaffoldSpec, planned: list[PlannedCommand]) -> list[str]:
    if spec.digest is None or not planned:
        return [
            f'    @command(help="{GP_FILL_MARKER}: describe this command")',
            "    def example(self, ctx: CommandContext) -> dict:",
            f'        """{GP_FILL_MARKER}: what this command does."""',
            f'        return ctx.request_json("GET", "/{GP_FILL_MARKER}/path")',
        ]
    lines: list[str] = []
    spellings = header_spellings(spec.digest)
    graphql = [command for command in planned if command.endpoint.operation]
    helper_path = _graphql_path(graphql[0], spec.base_url) if graphql else None
    if graphql and helper_path is not None:
        lines.extend(_render_graphql_helper([c.endpoint for c in graphql], helper_path, spellings))
        lines.append("")
    for command in planned:
        target = _target_for(command, spec.base_url)
        lines.extend(
            _render_command_stub(
                command,
                _run_label(spec.digest),
                target,
                _bodies_location(spec.digest),
                spellings,
                graphql_helper_path=helper_path,
            )
        )
    return lines


def _needs_login_import(spec: ScaffoldSpec) -> bool:
    return spec.digest is not None and _password_login_form(spec.digest) is not None


def _plugins_import_names(*, needs_login_import: bool, needs_param_spec: bool) -> list[str]:
    """The names to import from ``graftpunk.plugins``, ordered the way this project's
    own isort setting (classes, then functions, each alphabetical) expects, so the
    generated line never needs a second reformatting pass."""
    classes = ["CommandContext", "SitePlugin"]
    if needs_login_import:
        classes += ["LoginConfig", "LoginStep"]
    if needs_param_spec:
        classes.append("PluginParamSpec")
    return sorted(classes) + ["command"]


def _render_plugin_module(spec: ScaffoldSpec, planned: list[PlannedCommand]) -> str:
    klass = class_name_for(spec.name)
    needs_login_import = _needs_login_import(spec)
    needs_token_import = spec.digest is not None and bool(_paired_tokens(spec.digest))
    needs_param_spec = any(_needs_param_specs(c.endpoint) for c in planned)
    needs_quote = any(
        URL_PLACEHOLDER_RE.search(c.endpoint.template) and not c.endpoint.operation for c in planned
    )
    needs_path = spec.digest is not None and any(c.endpoint.operation for c in planned)
    plugins_names = _plugins_import_names(
        needs_login_import=needs_login_import, needs_param_spec=needs_param_spec
    )
    lines = [
        f'"""{spec.name} plugin.',
        "",
        "Verified against a real account on: (none yet)",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        # The GraphQL helper reads each operation's document beside the module.
        *(["from pathlib import Path"] if needs_path else []),
        # Under a private alias: a site parameter may be named quote.
        *(["from urllib.parse import quote as _quote_path"] if needs_quote else []),
        *([""] if needs_path or needs_quote else []),
        *import_lines(_PLUGINS_MODULE, *plugins_names),
    ]
    if needs_token_import:
        lines.append("from graftpunk.tokens import Token, TokenConfig")
    lines += ["", "", f"class {klass}(SitePlugin):"]
    class_docstring = f"Commands for {spec.base_url or f'{GP_FILL_MARKER}: base_url'}."
    lines.extend(wrapped_docstring_block(class_docstring, indent=len(L1)))
    lines.append("")
    lines.append(f'    site_name = "{spec.name}"')
    lines.append(f'    session_name = "{spec.name}"')
    lines.append(f'    help_text = "Commands for {spec.name}"')
    base_url_lines = literal_lines(
        spec.base_url, indent=len(L1), prefix="base_url = ", trailing_comma=False
    )
    if not spec.base_url:
        # Neither --url nor --from-run: the class docstring already says
        # GP-FILL, but the attribute the author has to edit carried no marker,
        # so a grep for GP-FILL missed the one line that matters (final fix
        # wave, 2026-09-12).
        base_url_lines[-1] += f"  # {GP_FILL_MARKER}: base URL"
    lines.extend(base_url_lines)
    lines.append(f'    backend = "{spec.backend}"')
    lines.append("    api_version = 1")
    lines.append("")
    lines.extend(_render_login_config(spec))
    lines.append("")
    lines.extend(_render_token_config(spec))
    lines.append("")
    lines.extend(_render_command_stubs(spec, planned))
    return "\n".join(lines).rstrip() + "\n"


_PRERELEASE_SUFFIX_RE = re.compile(r"(a|b|rc|dev)\d*$")


def graftpunk_version_floor() -> str:
    """The running graftpunk's release, floored to ``major.minor.0``: the lower
    bound ``gp plugin new`` writes for a generated project, and the one
    ``gp plugin upgrade`` and ``gp plugin add-command`` raise a project to.

    A pre-release or local checkout (``1.17.0.dev3+g1234abc``) floors at its
    base release (``1.17.0``), per the spec.
    """
    version = re.split(r"[-+]", graftpunk.__version__)[0]
    version = _PRERELEASE_SUFFIX_RE.sub("", version)
    parts = (version.split(".") + ["0", "0"])[:2]
    return f"{parts[0]}.{parts[1]}.0"


def _render_pyproject(spec: ScaffoldSpec) -> str:
    package = plugin_distribution_name(spec.name)
    klass = class_name_for(spec.name)
    floor = spec.graftpunk_version or "0.0.0"
    return (
        "[build-system]\n"
        'requires = ["hatchling"]\n'
        'build-backend = "hatchling.build"\n'
        "\n"
        "[project]\n"
        f'name = "{package}"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n'
        "dependencies = [\n"
        f'    "graftpunk[browser]>={floor}",\n'
        "]\n"
        "\n"
        "[project.optional-dependencies]\n"
        'dev = ["pytest>=8.0.0", "ruff>=0.5.0"]\n'
        "\n"
        f'[project.entry-points."{PLUGINS_GROUP}"]\n'
        f'{spec.name} = "{package}.plugin:{klass}"\n'
        "\n"
        "[tool.hatch.build.targets.wheel]\n"
        f'packages = ["src/{package}"]\n'
        "\n"
        "[tool.ruff]\n"
        f"line-length = {GENERATED_LINE_LENGTH}\n"
        "\n"
        "[tool.ruff.lint]\n"
        'select = ["E", "F", "I", "UP", "B"]\n'
        "\n"
        # pytest run at the project root collects only the project's own tests, so a
        # project generated in a subdirectory (a sibling plugin, a --new under a
        # suite) cannot fail its collection with a second tests/test_plugin.py.
        "[tool.pytest.ini_options]\n"
        'testpaths = ["tests"]\n'
    )


def _render_conftest(spec: ScaffoldSpec) -> str:
    """The site-environment scrubber, then every ``PROJECT_REQUIREMENTS`` statement for
    the conftest, added by ``pysrc.with_bindings`` exactly as ``gp plugin upgrade``
    adds them to an existing conftest, so the two outputs are byte-identical.

    The imports alone plus assignments: naming the module in ``pytest_plugins`` as
    well would make pytest try to rewrite assertions in a module the import has
    already loaded, which it reports as a warning on every run. Each assignment
    is what registers its fixture.
    """
    scrubber = [
        *import_lines("graftpunk.testing.plugin", "site_env_scrubber"),
        "",
        f'scrub_site_env = site_env_scrubber("{policy.env_prefix_for(spec.name)}")',
    ]
    requirements = [r for r in policy.PROJECT_REQUIREMENTS if r.path == policy.CONFTEST_PATH]
    return with_bindings("\n".join(scrubber) + "\n", requirements)


def fixtures_root_for(spec: ScaffoldSpec) -> str:
    """Where *spec*'s generated tests look for fixtures: the policy's rule, from the
    spec's name, in either mode. Also the directory ``gp plugin new``'s ``Next:`` line
    names."""
    return policy.fixtures_root(policy.module_name_for(spec.name))


def _no_fixture_is_written(endpoint: Endpoint) -> bool:
    """True when ``gp observe fixtures`` writes no fixture for *endpoint*: no
    recording kept any text, and none was a 3xx or a 204
    (``Endpoint.fixture_written``, by :func:`graftpunk.har.naming.capture_text`).
    Such an endpoint gets no generated test."""
    return not endpoint.fixture_written


def _fixture_type(endpoint: Endpoint) -> str:
    """The content type *endpoint*'s fixture is named by: its fixture recording's,
    or, for an endpoint the digest did not build, its majority type."""
    return endpoint.fixture_content_type or endpoint.content_type


def fixture_paths(spec: ScaffoldSpec) -> list[str]:
    """The fixture file each generated endpoint test looks for, project-relative.

    One per rendered stub, named by ``har.naming`` from the same method,
    template, and content type the stub's own request carries, so the list the
    CLI prints is the list ``FixtureSession`` will go looking for.
    """
    paths: list[str] = []
    stems: set[str] = set()
    for command in _planned(spec):
        endpoint = command.endpoint
        if _no_fixture_is_written(endpoint) or _persisted_without_hash(endpoint):
            continue  # no generated test reads one (see _render_test_module)
        # Case-folded, as a case-insensitive filesystem compares them.
        template = _fixture_template(endpoint)
        stem = capture_slug(command.method, template, endpoint.operation).casefold()
        if stem in stems:
            # Either the file another test already reads (a family and its fixture
            # member) or one no generated test reads (see _render_test_module).
            continue
        stems.add(stem)
        name = capture_filename(
            command.method, template, _fixture_type(endpoint), endpoint.operation
        )
        paths.append(f"{fixtures_root_for(spec)}{name}")
    return paths


def other_host_commands(spec: ScaffoldSpec) -> list[OtherHostCommand]:
    """Every stub *spec* renders whose request is an absolute URL, in render order:
    what ``gp plugin new`` reports after it writes, from the same ``_target_for``
    the render used, as ``fixture_paths`` plans from the same commands."""
    found = (
        _other_host(command.registered_name, _target_for(command, spec.base_url))
        for command in _planned(spec)
    )
    return [other for other in found if other is not None]


def _fixtures_dir_expression(spec: ScaffoldSpec) -> str:
    """The generated ``FIXTURES_DIR`` assignment's right-hand side: the fixtures root,
    relative to the test module, which lives in ``policy.TESTS_DIR``. Every root
    lies under that directory by the policy's own rule, which its tests pin."""
    return policy.path_from_tests(fixtures_root_for(spec))


def _render_test_module(spec: ScaffoldSpec, planned: list[PlannedCommand], *, package: str) -> str:
    klass = class_name_for(spec.name)
    # fixture_context is only used by the per-endpoint tests below: importing
    # it when there is nothing to call it with is an unused import in the
    # generated file's own ruff run (F401).
    has_endpoint_tests = any(
        not _no_fixture_is_written(c.endpoint) and not _persisted_without_hash(c.endpoint)
        for c in planned
    )
    lines = [
        f'"""Tests for the {spec.name} plugin."""',
        "",
        "from __future__ import annotations",
        "",
        "from pathlib import Path",
        "",
    ]
    if has_endpoint_tests:
        # graftpunk.testing (third-party) sorts before the generated package
        # (first-party, "src" layout) under the generated project's own isort
        # settings.
        lines.append("from graftpunk.testing import fixture_context")
    suite_member = spec.mode == "add_to_suite"
    if suite_member:
        lines += import_lines(
            "graftpunk.testing.plugin", "fixtures_are_sanitised", "site_env_scrubber"
        )
    if has_endpoint_tests or suite_member:
        lines.append("")
    lines += [
        *import_lines(f"{package}.plugin", klass),
        "",
        f"FIXTURES_DIR = {_fixtures_dir_expression(spec)}",
    ]
    if suite_member:
        # The three names policy.member_requirements holds every test module of a
        # suite member to (#370).
        lines += [
            "# This plugin's own env scrubber and fixtures check: the suite's shared",
            "# conftest serves another plugin, and these serve this module's tests only.",
            f'scrub_site_env = site_env_scrubber("{policy.env_prefix_for(spec.name)}")',
            "FIXTURES_TREE = FIXTURES_DIR",
            "sanitised_fixtures = fixtures_are_sanitised(FIXTURES_TREE)",
        ]
    lines += [
        "",
        "",
        "def test_plugin_instantiates() -> None:",
        f"    plugin = {klass}()",
        f'    assert plugin.site_name == "{spec.name}"',
        "",
        "",
    ]
    if not has_endpoint_tests:
        marker = (
            f"# {GP_FILL_MARKER}: add a test per command, against a fixture in "
            f"{fixtures_root_for(spec)}"
        )
        lines.append(marker)
        return "\n".join(lines).rstrip() + "\n"
    # Names are already unique on their own terms; seen_tests only has to guard
    # the collisions this module can still create: a command named the same as
    # the fixed plugin_instantiates test, or as one of SitePlugin's own attributes.
    seen_tests: set[str] = set(_FIXED_TEST_NAMES) | set(policy.RESERVED_COMMAND_NAMES)
    # Each stem taken so far: the request its fixture answers, whether a family
    # command took it, and the label the collision note names.
    # Per stem: the recorded request its fixture holds, whether a literal command's
    # test already reads it, and the first command's label for the note.
    stems: dict[str, list[object]] = {}
    for command in planned:
        endpoint = command.endpoint
        method = command.method
        name = command.identifier
        label = endpoint_key(method, endpoint.template, endpoint.operation)
        if _persisted_without_hash(endpoint):
            note = (
                f"{GP_FILL_MARKER}: no test for {name} ({label}): no document and no "
                "persisted query hash was recorded, so the command raises until you add "
                "one; write its test then."
            )
            lines.extend(wrapped_comment_lines(note, indent=0))
            lines.append("")
            lines.append("")
            continue
        if _no_fixture_is_written(endpoint):
            note = (
                f"{GP_FILL_MARKER}: no test for {name} ({label}): no "
                "recording kept any text, and none was a redirect or a 204, so gp observe "
                "fixtures writes no fixture for it; write its test against a fixture of your "
                "own."
            )
            lines.extend(wrapped_comment_lines(note, indent=0))
            lines.append("")
            lines.append("")
            continue
        fixture_request = (method, _fixture_template(endpoint), endpoint.operation)
        stem = capture_slug(*fixture_request)
        family = bool(endpoint.family_members)
        taken = stems.get(stem.casefold())
        # A family command and a literal command for its fixture member issue the
        # same recorded request, so both tests read that member's own fixture and
        # both stay; a second literal command on that member gets the note, as it did
        # before families, whatever the order. Any other shared stem means
        # FixtureSession, which looks a fixture up by stem, would hand this test the
        # other endpoint's fixture.
        if taken is not None and not (taken[0] == fixture_request and (family or not taken[1])):
            note = (
                f"{GP_FILL_MARKER}: no test for {name} ({label}): its "
                f"fixture would share the stem {stem} with {taken[2]}; write its "
                "test against a fixture of its own."
            )
            lines.extend(wrapped_comment_lines(note, indent=0))
            lines.append("")
            lines.append("")
            continue
        if taken is None:
            stems[stem.casefold()] = [fixture_request, not family, label]
        elif not family:
            taken[1] = True
        test_name = _deduped(name, seen_tests)
        # The same seeding as _render_command_stub, so the identifiers here are
        # the ones the stub actually declares.
        _, path_params = _templated_url(
            endpoint.template, {"self", "ctx", *_RESERVED_OPTION_IDENTIFIERS}
        )
        if endpoint.operation:
            # A GraphQL stub declares its variables only (_render_graphql_stub).
            path_params = []
        # A family's placeholder gets the value its fixture recording sent, so the
        # request is one the run recorded, answered from that member's own fixture
        # (_fixture_template).
        family_identifier = _family_identifier(endpoint, path_params)
        arguments = [
            f"{p}={quoted_literal(endpoint.family_fixture_value)}"
            if p == family_identifier
            else f'{p}="1001"'
            for p in path_params
        ]
        # "1001" round-trips through the naming rule (paths.looks_dynamic
        # treats a digit run of 3 or more as dynamic; "1" stays literal, like
        # /page/1): the request this test issues
        # renames back to the endpoint's own template, so it finds the
        # fixture named for it. A literal "GP-FILL" would not: it stays a
        # literal segment and the fixture lookup would 404.
        lines.append(f"def test_{test_name}() -> None:")
        # base_url is a captured site fact and plugin_name is the user's own
        # name, so this call is exploded one keyword argument per line with
        # both values through literal_lines.
        lines.append(f"{L1}ctx = fixture_context(")
        lines.append(f"{L2}FIXTURES_DIR,")
        lines.extend(literal_lines(spec.name, indent=len(L2), prefix="plugin_name="))
        lines.extend(literal_lines(spec.base_url, indent=len(L2), prefix="base_url="))
        lines.append(f"{L1})")
        lines.append(f"{L1}plugin = {klass}()")
        lines.extend(
            call_expression_lines(
                f"result = plugin.{name}",
                ["ctx", *arguments],
                indent=len(L1),
            )
        )
        if endpoint.operation:
            # FixtureSession records what each command sent (#367).
            sent = quoted_literal(endpoint.operation)
            lines.append(f"{L1}assert ctx.session.requests[-1].operation == {sent}")
        falsy = endpoint.falsy_first_response
        if endpoint.response_body_empty:
            # The fixture is empty, and the command reads it as text.
            lines.extend(
                wrapped_comment_lines(
                    f"{GP_FILL_MARKER}: every recorded response had no body (a redirect or a "
                    "204): assert on what the call should return.",
                    indent=len(L1),
                )
            )
            lines.append('    assert result == ""')
        elif falsy is not None and _is_json_endpoint(endpoint):
            # The fixture holds this falsy value, which `assert result` would fail on.
            lines.extend(
                wrapped_comment_lines(
                    f"{GP_FILL_MARKER}: the recorded response was the falsy JSON value {falsy}: "
                    "assert on the shape you expect.",
                    indent=len(L1),
                )
            )
            lines.append(f"    assert {_falsy_assertion(falsy)}")
        else:
            lines.append(f"    assert result  # {GP_FILL_MARKER}: assert on the shape you expect")
        lines.append("")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _falsy_assertion(falsy: str) -> str:
    """The generated test's assertion that ``result`` is *falsy*, a falsy JSON value
    as canonical JSON: an identity check for ``false`` and ``null``, and equality
    otherwise, since ``{}``, ``[]``, ``""``, and a zero are spelled the same in
    Python."""
    identity = {"false": "False", "null": "None"}
    if falsy in identity:
        return f"result is {identity[falsy]}"
    return f"result == {falsy}"


def _render_gitignore() -> str:
    return f"{CAPTURES_DIR}/\n__pycache__/\n*.egg-info/\n.venv/\n"


def _render_readme(spec: ScaffoldSpec) -> str:
    checks = "\n".join(policy.PROJECT_GATE)
    return (
        f"# {spec.name}\n\n"
        "A graftpunk plugin.\n\n"
        "## Install\n\n"
        '```bash\npip install -e ".[dev]"\n```\n\n'
        "## Log in\n\n"
        f"```bash\ngp {spec.name} login\n```\n\n"
        "## Run a command\n\n"
        f"```bash\ngp {spec.name} --help\n```\n\n"
        "## Checks\n\n"
        "Run all of these before every commit:\n\n"
        f"```bash\n{checks}\n```\n\n"
        f"Fixtures under `{policy.FIXTURES_TREE}` are hand-derived from captures in "
        f"`{CAPTURES_DIR}/` (captures are never committed; a fixture copies the "
        "structure and invents the content). See `gp observe fixtures --help`.\n"
    )


def render(spec: ScaffoldSpec) -> dict[str, str]:
    """Render *spec* into relative-path -> file-content, per its ``mode``."""
    planned = _planned(spec)
    package = f"graftpunk_{policy.module_name_for(spec.name)}"
    plugin_module = _render_plugin_module(spec, planned)
    documents = {f"src/{package}/{where}": text for where, text in graphql_files(planned).items()}
    return {**_rendered_files(spec, planned, package, plugin_module), **documents}


def _rendered_files(
    spec: ScaffoldSpec, planned: list[PlannedCommand], package: str, plugin_module: str
) -> dict[str, str]:
    """Every file of :func:`render` but the GraphQL documents."""
    if spec.mode == "new_project":
        return {
            "pyproject.toml": _render_pyproject(spec),
            f"src/{package}/__init__.py": f'"""{spec.name}: a graftpunk plugin."""\n',
            f"src/{package}/plugin.py": plugin_module,
            policy.CONFTEST_PATH: _render_conftest(spec),
            f"{policy.TESTS_DIR}test_plugin.py": _render_test_module(
                spec, planned, package=package
            ),
            f"{fixtures_root_for(spec)}{policy.FIXTURES_PLACEHOLDER}": "",
            ".gitignore": _render_gitignore(),
            "README.md": _render_readme(spec),
        }
    return {
        f"src/{package}/__init__.py": f'"""{spec.name}: a graftpunk plugin."""\n',
        f"src/{package}/plugin.py": plugin_module,
        policy.suite_test_module(policy.module_name_for(spec.name)): _render_test_module(
            spec, planned, package=package
        ),
        f"{fixtures_root_for(spec)}{policy.FIXTURES_PLACEHOLDER}": "",
    }
