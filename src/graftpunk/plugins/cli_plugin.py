"""CLI plugin protocol and base class for extensible commands.

This module provides the infrastructure for defining custom CLI commands
that can be registered via entry points or YAML configuration.

Example Python plugin:
    from graftpunk.plugins import SitePlugin, command

    class MyBankPlugin(SitePlugin):
        site_name = "mybank"
        session_name = "mybank"

        @command(help="List accounts")
        def accounts(self, ctx: CommandContext):
            return ctx.session.get("https://mybank.example.com/api/accounts").json()

Example YAML plugin (in ~/.config/graftpunk/plugins/mybank.yaml):
    site_name: mybank
    session_name: mybank
    commands:
      accounts:
        help: "List accounts"
        url: "https://mybank.example.com/api/accounts"
"""

# TODO(refactor): This file is ~977 lines, exceeding the 800-line project limit.
# Recommended split:
#   1. Extract LoginStep and LoginConfig into src/graftpunk/plugins/login_types.py
#      These are standalone frozen dataclasses with no dependencies on other
#      cli_plugin types. Update imports in login_engine.py, yaml_loader.py,
#      login_fields.py, and __init__.py accordingly.
#   2. Alternatively, extract CommandMeta, command decorator, and introspection
#      utilities into src/graftpunk/plugins/command_meta.py
# The LoginStep/LoginConfig extraction is preferred as it creates a cleaner
# separation between login configuration and plugin infrastructure.
# See: .claude/standards/ENGINEERING_STANDARDS.md (800-line limit)
from __future__ import annotations

import dataclasses
import inspect
import numbers
import sys
import types
import typing
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, TypeGuard, runtime_checkable

import requests

if TYPE_CHECKING:
    from graftpunk.plugins.formatters import OutputFormatter
    from graftpunk.plugins.output_config import OutputConfig
    from graftpunk.tokens import TokenConfig

from graftpunk.cache import (
    cache_session,
    get_session_metadata,
    hold_for_login,
    load_session_for_api,
)
from graftpunk.cookies import BrowserCookieSession
from graftpunk.exceptions import PluginError
from graftpunk.har.naming import registered_name, to_cli_name
from graftpunk.logging import get_logger
from graftpunk.observe import NoOpObservabilityContext, ObservabilityContext
from graftpunk.plugins.names import validate_aliases
from graftpunk.plugins.site_requests import SiteRequests
from graftpunk.session_scope import operating_session_for, resolve_load_target

LOG = get_logger(__name__)

SUPPORTED_API_VERSIONS: frozenset[int] = frozenset({1})


# The annotation types an introspected option keeps; any other annotation falls
# back to str.
_OPTION_TYPES: tuple[type, ...] = (int, float, bool, str)


def _handler_signature(method: Any) -> inspect.Signature:
    """*method*'s signature, with no annotation able to stop it.

    On Python 3.14 a module without the future import evaluates annotations
    lazily, and a plain ``inspect.signature`` evaluates them all, so one name
    imported only under ``TYPE_CHECKING`` would raise ``NameError`` from
    ``get_commands`` and drop every command of the plugin. ``FORWARDREF``
    evaluates every annotation it can, closure names included, and leaves an
    unresolvable one as a ``ForwardRef``, which ``_option_type`` maps to ``str``.
    """
    if sys.version_info >= (3, 14):
        import annotationlib

        return inspect.signature(method, annotation_format=annotationlib.Format.FORWARDREF)
    return inspect.signature(method)


def _annotation_locals(method: Any) -> dict[str, Any]:
    """The body of the class that defines *method*, for names an annotation takes
    from it (``Local = int`` in the class, then ``n: Local``). Empty for a function
    the class only holds a reference to, or one that is not a bound method."""
    owner = getattr(method, "__self__", None)
    func = getattr(method, "__func__", None)
    name = getattr(func, "__name__", None)
    if owner is None or func is None or name is None:
        return {}
    for cls in type(owner).__mro__:
        attr = vars(cls).get(name)
        if attr is not None and inspect.unwrap(getattr(attr, "__func__", attr)) is (
            inspect.unwrap(func)
        ):
            return dict(vars(cls))
    return {}


def _resolve_annotation(annotation: Any, method: Any) -> Any:
    """*annotation* evaluated, or ``None`` when it cannot be.

    A string annotation (every annotation, under ``from __future__ import
    annotations``) is evaluated in the module that defines *method*, with the
    defining class's body as locals, as Python evaluates it without that import.
    A quoted annotation under the import is a string inside a string, so a string
    result is evaluated once more.
    """
    for _ in range(2):
        if not isinstance(annotation, str):
            return annotation
        namespace = getattr(inspect.unwrap(method), "__globals__", {})
        try:
            annotation = eval(annotation, namespace, _annotation_locals(method))  # noqa: S307 -- the plugin's own annotation
        except Exception as exc:  # noqa: BLE001 -- an unresolvable name keeps the str fallback
            LOG.debug(
                "introspected_annotation_unresolved",
                handler=getattr(method, "__qualname__", repr(method)),
                annotation=annotation,
                error=repr(exc),
            )
            return None
    return annotation


def _unwrap_annotation(annotation: Any, method: Any) -> Any:
    """*annotation* without its ``Annotated[...]`` metadata and its ``None`` member,
    in any nesting: ``Optional[Annotated[int, ...]]`` and ``Annotated[int | None,
    ...]`` both give ``int``. A quoted member (``Optional["int"]``), which typing
    keeps as a ``ForwardRef``, is resolved as a string annotation would be. A
    union of two or more types is returned whole, and an alias that refers back
    to itself (``Node = Optional["Node"]``) gives ``None``."""
    seen: set[str] = set()
    while True:
        if isinstance(annotation, typing.ForwardRef):
            name = annotation.__forward_arg__
            if name in seen:
                return None
            seen.add(name)
            annotation = _resolve_annotation(name, method)
            continue
        if typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
            continue
        if typing.get_origin(annotation) in (typing.Union, types.UnionType):
            members = [a for a in typing.get_args(annotation) if a is not type(None)]
            if len(members) == 1:
                annotation = members[0]
                continue
        return annotation


def _option_type(annotation: Any, method: Any, default: Any) -> type:
    """The option type *annotation* names, or ``str`` when it names none.

    A bare ``int``, ``float``, or ``str`` annotation object is kept as it is, as
    it always was. Anything else, which used to give ``str``, is resolved on its
    own (so a name that resolves only under ``TYPE_CHECKING`` costs that parameter
    its type and no other), and keeps ``str`` when its default is one the type
    cannot take (``n: int = "all"``): Click converts the default through the
    option's type, and a command that ran with the ``str`` option would then fail
    on every call without the option. A bare ``bool`` with a default that is not a
    ``bool`` is kept too, so registration refuses it as it always has.
    """
    if any(annotation is t for t in (int, float, str)):
        return annotation
    if annotation is bool and not _flag_default(default):
        return bool
    annotation = _unwrap_annotation(_resolve_annotation(annotation, method), method)
    if not any(annotation is t for t in _OPTION_TYPES):
        return str
    return annotation if _default_fits(annotation, default) else str


def _default_fits(option_type: type, default: Any) -> bool:
    """Whether an option of *option_type* can carry *default*.

    ``None`` always fits. A ``bool`` option is a flag, so only a ``bool`` fits it.
    Any value fits ``str``. For ``int`` and ``float``, a value fits when the type
    converts it (``int("1")``, ``int(1.0)``, ``float(2)``), which is how Click
    converts an ``int`` or ``float`` option's default, and a number fits only when
    the conversion keeps its value (``int(1.5)`` is ``1``, so ``1.5`` does not
    fit ``int``; a NaN keeps its value). Any error from the conversion or the
    comparison (``int(float("inf"))`` overflows) means it does not fit."""
    if default is None or option_type is str:
        return True
    if option_type is bool:
        return _flag_default(default)
    try:
        converted = option_type(default)
        if not isinstance(default, numbers.Number):
            return True
        # NaN equals nothing, itself included, yet converting it changes nothing.
        return bool(converted == default) or bool(converted != converted and default != default)
    except Exception:  # noqa: BLE001 -- whatever the conversion or comparison raises, it does not fit
        return False


def _flag_default(default: Any) -> bool:
    """Whether a bool flag can carry *default*: absent (``None``) or a ``bool``."""
    return default is None or isinstance(default, bool)


def _option_flag(name: str) -> str:
    """The flag an introspected option named *name* registers under."""
    return f"--{name.replace('_', '-')}"


def _bool_negatives(flag: str) -> tuple[str, str]:
    """The negatives a bool *flag* can take, in the order the scaffold's stubs
    try them: ``--no-x``, then ``--x-false``."""
    positive = flag.removeprefix("--")
    return f"--no-{positive}", f"--{positive}-false"


@dataclass(frozen=True)
class PluginParamSpec:
    """Specification for a command parameter.

    Holds the parameter name, whether it is a Click option or argument,
    and a ``click_kwargs`` dict interpreted by ``graftpunk.cli.command_factory``
    into Typer-native parameters.

    For options, supported keys are: ``type``, ``required``, ``default``, ``help``,
    ``is_flag``, ``show_default``, ``envvar``, ``flag``, ``multiple``, ``secret``.
    ``flag`` replaces the option's declared name, e.g. ``"--archived/--no-archived"``
    for a bool flag with a negative, which passes ``True``, ``False``, or ``None``
    when neither is given. ``multiple`` makes the option repeatable (``--id 1 --id 2``)
    and passes a list of ``type``, or ``None`` when it is not given (an empty list
    with ``default=[]``; the handler's own default is never used); a flag cannot
    be multiple. ``secret`` marks a ``str`` option whose value is a secret (an API
    key, a PIN): an observe run is scrubbed of it, ``--help`` never shows its
    default, graftpunk's error messages and log lines do not print it, and a
    required one that is missing is prompted for with hidden input, on stderr,
    when stdin is a terminal. A secret option cannot be a flag, multiple, or
    ``show_default``. An option's ``default`` may be a zero-argument callable,
    called when the command runs and the option is not given.
    For arguments, supported keys are: ``type``, ``required``, ``default``, ``nargs``.
    Unsupported keys raise ``PluginError`` at registration.

    Use the convenience constructors :meth:`option` and :meth:`argument`
    for ergonomic creation with sensible defaults.
    """

    name: str
    is_option: bool = True  # True = --flag, False = positional argument
    click_kwargs: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("PluginParamSpec.name must be non-empty")
        # Defensive copy to prevent external mutation of the kwargs dict
        object.__setattr__(self, "click_kwargs", dict(self.click_kwargs))

    @property
    def secret(self) -> bool:
        """Whether this option's value is a secret (``click_kwargs["secret"]``)."""
        return bool(self.click_kwargs.get("secret"))

    @staticmethod
    def option(
        name: str,
        *,
        type: type = str,  # noqa: A002
        required: bool = False,
        default: Any = None,
        help: str = "",  # noqa: A002
        secret: bool = False,
        click_kwargs: dict[str, Any] | None = None,
    ) -> PluginParamSpec:
        """Create an option (``--flag``) parameter spec with sensible defaults.

        Builds a ``click_kwargs`` dict from the explicit parameters,
        then merges any extra *click_kwargs* on top (overriding explicit
        values on conflict).  The final dict is interpreted by
        ``graftpunk.cli.command_factory`` into Typer-native parameters.

        Supported ``click_kwargs`` keys: ``type``, ``required``, ``default``, ``help``,
        ``is_flag``, ``show_default``, ``envvar``, ``flag``, ``multiple``, ``secret``
        (see the class docstring).
        Unsupported keys raise ``PluginError`` at registration.

        When *type* is ``bool`` and *default* is ``False``, ``is_flag``
        is automatically set to ``True``.  Pass ``click_kwargs={"is_flag": False}``
        to override this auto-detection.

        Args:
            name: Parameter name.
            type: Click type for the parameter (e.g. ``str``, ``int``, ``bool``).
            required: Whether the option is required.
            default: Default value when not provided, or a zero-argument callable
                called for it when the command runs.
            help: Help text for ``--help`` output.
            secret: The value is a secret: scrubbed from an observe run, never
                shown or logged by graftpunk, and prompted for with hidden input
                when required and missing on a terminal. Sets
                ``click_kwargs["secret"]``.
            click_kwargs: Extra kwargs merged into the dict passed to
                Typer's parameter layer.  These override the explicit parameters.

        Returns:
            A new PluginParamSpec configured as a Typer option.
        """
        if required and default is not None:
            raise ValueError(
                f"PluginParamSpec.option({name!r}): required=True conflicts with "
                f"default={default!r}. A required option cannot have a default value."
            )
        kw: dict[str, Any] = {"type": type, "required": required}
        # When required=True, omit default so Click keeps its internal
        # UNSET sentinel as the default and properly enforces the requirement.
        # Passing default=None explicitly satisfies Click's missing-value
        # check, bypassing required enforcement.
        if not required:
            kw["default"] = default
        if help:
            kw["help"] = help
        # Smart default: bool with default=False -> is_flag=True
        if type is bool and default is False:
            kw["is_flag"] = True
        if secret:
            kw["secret"] = True
        if click_kwargs:
            kw.update(click_kwargs)
        return PluginParamSpec(name=name, is_option=True, click_kwargs=kw)

    @staticmethod
    def argument(
        name: str,
        *,
        type: type = str,  # noqa: A002
        required: bool = True,
        default: Any = None,
        click_kwargs: dict[str, Any] | None = None,
    ) -> PluginParamSpec:
        """Create a positional argument parameter spec.

        Supported ``click_kwargs`` keys: ``type``, ``required``, ``default``, ``nargs``.
        Unsupported keys raise ``PluginError`` at registration.

        Args:
            name: Parameter name.
            type: Click type for the parameter (e.g. ``str``, ``int``).
            required: Whether the argument is required (default ``True``).
            default: Default value when not provided.
            click_kwargs: Extra kwargs merged into the dict passed to
                Typer's parameter layer.  These override the explicit parameters.

        Returns:
            A new PluginParamSpec configured as a Typer argument.
        """
        if required and default is not None:
            raise ValueError(
                f"PluginParamSpec.argument({name!r}): required=True conflicts with "
                f"default={default!r}. A required argument cannot have a default value."
            )
        kw: dict[str, Any] = {"type": type, "required": required}
        # When required=True, omit default so Click keeps its internal
        # UNSET sentinel as the default and properly enforces the requirement.
        # Passing default=None explicitly satisfies Click's missing-value
        # check, bypassing required enforcement.
        if not required:
            kw["default"] = default
        if click_kwargs:
            kw.update(click_kwargs)
        return PluginParamSpec(name=name, is_option=False, click_kwargs=kw)


@dataclass(frozen=True)
class CommandGroupMeta:
    """Metadata stored on @command-decorated classes (command groups).

    Unlike :class:`CommandMetadata` and :class:`CommandSpec`, this class
    stores ``help_text`` as a plain field rather than in ``click_kwargs``,
    because command *groups* don't accept arbitrary Click kwargs — only
    individual commands do.
    """

    name: str
    help_text: str
    parent: type | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("CommandGroupMeta.name must be non-empty")


@dataclass(frozen=True)
class CommandMetadata:
    """Metadata stored on @command-decorated methods."""

    name: str
    params: tuple[PluginParamSpec, ...] = ()
    parent: type | None = None
    requires_session: bool | None = None
    saves_session: bool = False
    click_kwargs: dict[str, Any] = field(default_factory=dict)
    # Tooling provenance, not behaviour: the "<METHOD> <template>" this command
    # implements, as gp plugin new declares it. Never consulted at runtime and
    # never shown in help; devtools read it from the plugin's source, never from
    # this object. A recorded exception to the devtools placement rule (graft
    # skill spec, 2026-09-21).
    endpoint: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("CommandMetadata.name must be non-empty")
        # Defensive copy to prevent external mutation of the kwargs dict
        object.__setattr__(self, "click_kwargs", dict(self.click_kwargs))

    @property
    def help_text(self) -> str:
        """Convenience accessor for ``click_kwargs["help"]``."""
        return self.click_kwargs.get("help") or ""


@dataclass
class CommandContext:
    """Execution context passed to command handlers."""

    session: requests.Session
    plugin_name: str
    command_name: str
    api_version: int
    base_url: str = ""
    config: PluginConfig | None = None
    observe: ObservabilityContext = field(default_factory=NoOpObservabilityContext)
    # The resolved operating session name (the slot a load landed on, not
    # necessarily the caller's raw pin) -- read back by a command handler
    # that needs to know which slot is in play, and used as a truthiness
    # gate by save_session() below (#178).
    _operating_session_name: str = field(default="", repr=False)
    _session_dirty: bool = field(default=False, repr=False, init=False)

    def __post_init__(self) -> None:
        if self.api_version not in SUPPORTED_API_VERSIONS:
            raise ValueError(
                f"api_version {self.api_version} not supported. "
                f"Supported: {sorted(SUPPORTED_API_VERSIONS)}"
            )
        if not self.plugin_name:
            raise ValueError("plugin_name must be non-empty")
        if not self.command_name:
            raise ValueError("command_name must be non-empty")

    def save_session(self) -> None:
        """Mark the session as dirty so it will be persisted after command execution.

        Raises:
            ValueError: If no session name is configured on this context.
        """
        if not self._operating_session_name:
            raise ValueError("No session name configured on this CommandContext")
        self._session_dirty = True

    @property
    def _session_name(self) -> str:
        """Compatibility alias for ``_operating_session_name`` (#178).

        Read-only: this field was renamed from ``_session_name`` to
        ``_operating_session_name`` to say plainly that it holds the slot a
        load resolved to, not the caller's raw pin. This alias returns the
        same value under the old name for any handler still reading it.
        """
        return self._operating_session_name

    def request_json(self, method: str, url: str, *, role: str = "xhr", **kwargs: Any) -> Any:
        """``SiteRequests(self.session, self.plugin_name, self.base_url).json(...)``.

        See :class:`graftpunk.plugins.site_requests.SiteRequests` for the
        role, rejection, and body-shape policy this delegates to.
        """
        return SiteRequests(self.session, self.plugin_name, self.base_url).json(
            method, url, role=role, **kwargs
        )

    def request_text(
        self, method: str, url: str, *, role: str = "navigation", **kwargs: Any
    ) -> str:
        """``SiteRequests(self.session, self.plugin_name, self.base_url).text(...)``."""
        return SiteRequests(self.session, self.plugin_name, self.base_url).text(
            method, url, role=role, **kwargs
        )


@dataclass(frozen=True)
class CommandResult:
    """Structured return type for command handlers.

    Allows handlers to return data with optional metadata (pagination, status),
    format hints, and output configuration for structured display.
    Handlers can still return raw data -- this is not required.

    Attributes:
        data: The command response data.
        metadata: Optional metadata dict (pagination, status info, etc.).
        format_hint: Preferred output format: a built-in formatter name
            (``"json"``, ``"table"``, ``"raw"``, ``"csv"``, ``"xlsx"``,
            ``"pdf"``), a name the plugin registered in ``format_overrides``,
            or an entry-point formatter's name. An explicit ``--format``
            always wins. A built-in name the plugin did not override applies
            only to a terminal, never to a pipe or an ``--output`` file. Any
            other name applies everywhere, and its formatter decides from
            ``output_path`` and the console it is handed (#284).
        output_config: Configuration for column filtering and view extraction.
        format_overrides: Per-command formatter overrides. Keys are format
            names, values are OutputFormatter instances. These take highest
            priority in the three-level override hierarchy.
        _plugin_formatters: Internal field populated during result
            normalization. Carries plugin-wide formatter overrides so
            ``export()`` can resolve them without needing a plugin reference.
            Not included in ``repr()`` or equality comparisons.
    """

    data: Any
    metadata: dict[str, Any] = field(default_factory=dict)
    format_hint: str | None = None
    output_config: OutputConfig | None = None
    format_overrides: dict[str, OutputFormatter] | None = None
    _plugin_formatters: dict[str, OutputFormatter] | None = field(
        default=None, repr=False, compare=False
    )

    def export(
        self,
        format: str,  # noqa: A002
        output: str | Path = "",
        *,
        views: tuple[str, ...] = (),
    ) -> str | bytes | Path:
        """Export the result data in the specified format.

        Args:
            format: Formatter name (e.g. ``"json"``, ``"csv"``, ``"pdf"``).
            output: If non-empty, write to this file path instead of
                returning the formatted content.
            views: Tuple of view specifiers for filtering output sections.
                Each element is either a view name (``"items"``) or
                ``"name:col1,col2,..."`` to restrict columns.

        Returns:
            ``str`` for text formats without output path, ``bytes`` for
            binary formats without output path, or ``Path`` when an
            output path is given.

        Raises:
            ValueError: If the format name is not recognised.
        """
        import io
        import tempfile

        from rich.console import Console

        from graftpunk.plugins.formatters import discover_formatters
        from graftpunk.plugins.output_config import select_views

        # Resolve formatters using the 3-level hierarchy
        formatters = discover_formatters()
        if self._plugin_formatters:
            formatters.update(self._plugin_formatters)
        if self.format_overrides:
            formatters.update(self.format_overrides)

        formatter = formatters.get(format)
        if formatter is None:
            available = ", ".join(sorted(formatters.keys()))
            raise ValueError(f"Unknown output format {format!r}. Available: {available}")

        # Apply view filtering
        output_config = self.output_config
        if views and output_config is not None:
            output_config = select_views(output_config, views)

        output_path = str(output) if output else ""

        # --- Output path given: write to file, return Path ---
        if output_path:
            buf_console = Console(file=io.StringIO(), width=200, emoji=False)
            formatter.format(
                self.data,
                buf_console,
                output_config=output_config,
                output_path=output_path,
            )
            return Path(output_path)

        # --- Binary format, no output path: return bytes ---
        if getattr(formatter, "binary", False):
            with tempfile.NamedTemporaryFile(
                suffix=f".{format}",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
            try:
                buf_console = Console(file=io.StringIO(), width=200, emoji=False)
                formatter.format(
                    self.data,
                    buf_console,
                    output_config=output_config,
                    output_path=tmp_path,
                )
                return Path(tmp_path).read_bytes()
            finally:
                Path(tmp_path).unlink(missing_ok=True)

        # --- Text format, no output path: return str ---
        buf = io.StringIO()
        buf_console = Console(
            file=buf, width=200, emoji=False, color_system=None, force_terminal=False
        )
        formatter.format(
            self.data,
            buf_console,
            output_config=output_config,
            output_path="",
        )
        return buf.getvalue()


@dataclass(frozen=True)
class CommandSpec:
    """Specification for a single CLI command.

    ``click_kwargs`` is a documented, closed contract interpreted by
    ``graftpunk.cli.plugin_commands`` into Typer-native command configuration.
    Supported keys: ``help``, ``short_help``, ``hidden``, ``deprecated``, ``epilog``.
    Unsupported keys raise ``PluginError`` at registration.
    Per-parameter Click kwargs are stored on each :class:`PluginParamSpec` in ``params``.
    """

    name: str
    handler: Callable[..., Any]
    params: tuple[PluginParamSpec, ...] = ()
    timeout: float | None = None
    max_retries: int = 0
    rate_limit: float | None = None
    requires_session: bool | None = None
    group: str | None = None
    saves_session: bool = False
    click_kwargs: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("CommandSpec.name must be non-empty")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if self.timeout is not None and self.timeout <= 0:
            raise ValueError("timeout must be positive when set")
        if self.rate_limit is not None and self.rate_limit <= 0:
            raise ValueError("rate_limit must be positive when set")
        # Defensive copy to prevent external mutation of the kwargs dict
        object.__setattr__(self, "click_kwargs", dict(self.click_kwargs))

    @property
    def help_text(self) -> str:
        """Convenience accessor for ``click_kwargs["help"]``."""
        return self.click_kwargs.get("help") or ""

    def secret_values(self, kwargs: Mapping[str, Any]) -> tuple[str, ...]:
        """The values *kwargs* gives this command's ``secret`` options, from the
        command line, an environment variable, a prompt or a default."""
        return tuple(
            str(kwargs[spec.name])
            for spec in self.params
            if spec.secret and kwargs.get(spec.name) not in (None, "")
        )


@dataclass(frozen=True)
class LoginStep:
    """A single step in a multi-step login flow.

    Each step can fill form fields, click a submit button, wait for elements,
    and pause after submission. Steps are executed in sequence by the login
    engine.

    Attributes:
        fields: Maps credential names to CSS selectors for form inputs.
            Empty dict means no fields to fill in this step.
        submit: CSS selector for the button to click after filling fields.
            Empty string means no click action.
        wait_for: CSS selector to wait for before this step executes.
            Empty string (default) means no explicit wait.
        delay: Seconds to pause after clicking submit.
            Zero (default) means no pause.
    """

    fields: dict[str, str] = field(default_factory=dict)
    submit: str = ""
    wait_for: str = ""
    delay: float = 0.0

    def __post_init__(self) -> None:
        # At least one of fields or submit must be non-empty
        if not self.fields and not self.submit:
            raise ValueError("LoginStep must have non-empty fields or submit")
        # Validate submit if non-empty
        if self.submit and not self.submit.strip():
            raise ValueError("LoginStep.submit must not be whitespace")
        # Validate wait_for if non-empty
        if self.wait_for and not self.wait_for.strip():
            raise ValueError("LoginStep.wait_for must not be whitespace")
        # Validate each field selector
        for name, selector in self.fields.items():
            if not selector or not selector.strip():
                raise ValueError(f"LoginStep.fields['{name}'] selector must be non-empty")
        # Validate delay is non-negative
        if self.delay < 0:
            raise ValueError("LoginStep.delay must be non-negative")
        # Defensive copy: prevent external mutation of fields dict
        object.__setattr__(self, "fields", dict(self.fields))


@dataclass(frozen=True)
class LoginConfig:
    """Declarative browser-automated login configuration using steps.

    A login configuration consists of one or more LoginStep objects that are
    executed in sequence. Each step can fill form fields, click buttons, and
    wait for elements.

    Attributes:
        steps: Sequence of LoginStep objects to execute (list or tuple accepted).
            Required and non-empty. Input is converted to tuple for immutability.
        url: Login page path (appended to base_url), or an absolute URL (used
            as-is) when the login form is on a different host than base_url.
            Empty string (default) means use base_url directly.
        failure: Text on the page indicating login failure.
        success: CSS selector for an element indicating login success.
        wait_for: CSS selector to wait for before any steps execute.
            Empty string (default) means no explicit wait.
        headless: Run the login browser headless. Defaults to False (a visible
            window) so a human can solve a CAPTCHA or 2FA prompt; set True for
            sites that need neither. ``gp <plugin> login --headless`` overrides
            this per invocation.
        success_url: Glob matched against the whole browser URL after the last
            step, e.g. ``https://app.example.com/*`` or ``*/dashboard*``. It
            counts only once the URL differs from the one the last submit was
            clicked from. Empty string (default) leaves the URL out of the
            success signal. With both this and ``success`` set, both have to hold.
        timeout: Seconds to wait after the last step for the configured success
            or failure signal. Defaults to 30.0. Raise it for a login that
            finishes through a slow identity-provider redirect chain. It is the
            budget for the whole post-submit wait, not for the poll alone: the
            wait for the document to finish loading spends what the poll left,
            so a signal that arrives at the deadline is followed by no readiness
            wait at all. On nodriver the wait ends at most one poll interval
            (0.5 seconds) past it; on selenium a read already running at the
            deadline finishes first. It also caps each step's readiness wait
            before the step acts, at whichever is smaller of it and 5 seconds.
        settle: Seconds to wait after the success signal, once the document has
            finished loading, before cookies are captured. Defaults to 1.0.
        bot_check: Text the site shows when it checks for bots, such as in place of
            its sign-in form. When the login raises and the page or one of its
            same-origin frames shows the text (case and line breaks do not matter),
            the login fails with a ``PluginError`` that says so, raised from the
            login's own error, and logs ``login_blocked_by_bot_check``. graftpunk does
            not answer the check. A login that returns False is not looked at. A
            hand-written ``login()`` that uses ``browser_session()`` gets this too.
            Empty string (default) looks for nothing.
    """

    steps: tuple[LoginStep, ...] | list[LoginStep]  # Always tuple after __post_init__
    url: str = ""
    failure: str = ""
    success: str = ""
    wait_for: str = ""
    headless: bool = False
    # The post-submit wait's own fields come last, after headless, so adding them
    # left every existing positional argument where it was (tidy round, 2026-09-13).
    success_url: str = ""
    timeout: float = 30.0
    settle: float = 1.0
    bot_check: str = ""

    def __post_init__(self) -> None:
        # Convert list to tuple for immutability and validate each element
        steps_list = list(self.steps)
        for i, step in enumerate(steps_list):
            if not isinstance(step, LoginStep):
                raise TypeError(
                    f"LoginConfig.steps[{i}] must be LoginStep, got {type(step).__name__}"
                )
        object.__setattr__(self, "steps", tuple(steps_list))
        # Validate steps is non-empty
        if not self.steps:
            raise ValueError("LoginConfig.steps must be non-empty")
        # Validate url non-whitespace when non-empty
        if self.url and not self.url.strip():
            raise ValueError("LoginConfig.url must not be whitespace")
        # Validate wait_for non-whitespace when non-empty
        if self.wait_for and not self.wait_for.strip():
            raise ValueError("LoginConfig.wait_for must not be whitespace")
        # Validate failure non-whitespace when non-empty
        if self.failure and not self.failure.strip():
            raise ValueError("LoginConfig.failure must not be whitespace")
        # Validate success non-whitespace when non-empty
        if self.success and not self.success.strip():
            raise ValueError("LoginConfig.success must not be whitespace")
        # Validate success_url non-whitespace when non-empty
        if self.success_url and not self.success_url.strip():
            raise ValueError("LoginConfig.success_url must not be whitespace")
        # Validate bot_check non-whitespace when non-empty
        if self.bot_check and not self.bot_check.strip():
            raise ValueError("LoginConfig.bot_check must not be whitespace")
        # Validate the post-submit poll budget and the settle pause. The type check
        # comes first: a string reached the comparison below as a raw TypeError from
        # the interpreter, and True passed it as the number 1, which is a one second
        # budget nobody asked for.
        for name in ("timeout", "settle"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"LoginConfig.{name} must be a number, got {type(value).__name__}")
        if self.timeout <= 0:
            raise ValueError(f"LoginConfig.timeout must be positive, got {self.timeout}")
        if self.settle < 0:
            raise ValueError(f"LoginConfig.settle must be non-negative, got {self.settle}")
        if not isinstance(self.headless, bool):
            raise TypeError(
                f"LoginConfig.headless must be bool, got {type(self.headless).__name__}"
            )


@dataclass(frozen=True)
class PluginConfig:
    """Canonical plugin configuration produced by both YAML and Python paths.

    Use build_plugin_config() to create instances with proper defaulting
    and validation instead of constructing directly.
    """

    site_name: str
    session_name: str
    help_text: str
    base_url: str = ""
    requires_session: bool = True
    backend: Literal["selenium", "nodriver"] = "selenium"
    api_version: int = 1
    username_envvar: str = ""
    password_envvar: str = ""
    login_config: LoginConfig | None = None
    token_config: TokenConfig | None = None
    plugin_version: str = ""
    plugin_author: str = ""
    plugin_url: str = ""
    aliases: tuple[str, ...] = ()
    # The validator's message when the declared aliases were refused: the plugin
    # still loads, with none, and the name table reports this once (#374).
    aliases_error: str = ""

    def __post_init__(self) -> None:
        if not self.site_name:
            raise ValueError("site_name must be non-empty")
        if not self.session_name:
            raise ValueError("session_name must be non-empty")
        if self.api_version not in SUPPORTED_API_VERSIONS:
            raise ValueError(
                f"api_version {self.api_version} not supported. "
                f"Supported: {sorted(SUPPORTED_API_VERSIONS)}"
            )


def build_plugin_config(**raw: Any) -> PluginConfig:
    """Build a PluginConfig with shared defaulting and validation.

    Accepts arbitrary kwargs, filters to known PluginConfig fields,
    applies defaults (site_name inference, session_name, help_text),
    and validates.

    Args:
        **raw: Plugin configuration values. Unknown keys are ignored.

    Returns:
        Validated PluginConfig.

    Raises:
        PluginError: If site_name cannot be determined.
    """
    from graftpunk.plugins import infer_site_name

    # Extract login_config (supports both "login_config" and "login" keys for YAML)
    login_config = raw.pop("login_config", raw.pop("login", None))

    # Filter to known fields
    known_fields = {f.name for f in dataclasses.fields(PluginConfig)}
    filtered = {k: v for k, v in raw.items() if k in known_fields}

    filtered["login_config"] = login_config

    # Infer site_name: explicit → base_url domain → filename stem
    source_filepath = raw.pop("source_filepath", None)
    site_name = filtered.get("site_name")
    if not site_name:
        base_url = filtered.get("base_url")
        if base_url:
            site_name = infer_site_name(base_url)
    if not site_name and source_filepath:
        site_name = Path(source_filepath).stem.strip()
    if not site_name:
        raise PluginError(
            "Plugin missing 'site_name'. Set site_name explicitly, "
            "provide base_url to auto-infer from domain, "
            "or name the YAML file after the site."
        )
    filtered["site_name"] = site_name

    # Default session_name to site_name
    if not filtered.get("session_name"):
        filtered["session_name"] = site_name

    # Default help_text
    if not filtered.get("help_text"):
        filtered["help_text"] = f"Commands for {site_name}"

    # A refused value never costs the plugin its load: a plugin may have had an
    # unrelated attribute named aliases before 1.42.0. It loads with none, and the
    # message is kept for the name table to report.
    try:
        filtered["aliases"] = validate_aliases(filtered.get("aliases", ()), site_name)
    except PluginError as exc:
        filtered["aliases"] = ()
        filtered["aliases_error"] = str(exc)

    return PluginConfig(**filtered)


@runtime_checkable
class CLIPluginProtocol(Protocol):
    """Structural typing contract for CLI plugin implementations.

    This protocol defines the interface that all plugin implementations
    (both Python subclasses and YAML-based plugins) must satisfy.
    Use isinstance(obj, CLIPluginProtocol) for runtime type checking.

    Plugins must provide:
        - Identification properties (site_name, session_name, help_text)
        - Configuration properties (api_version, backend, login_config, etc.)
        - Command discovery via get_commands()
        - Session management via get_session()
        - Lifecycle hooks (setup, teardown)
    """

    @property
    def site_name(self) -> str:
        """Plugin identifier used as CLI subcommand group name."""
        ...

    @property
    def session_name(self) -> str:
        """graftpunk session name to load for API calls."""
        ...

    @property
    def help_text(self) -> str:
        """Help text for the plugin's command group."""
        ...

    @property
    def api_version(self) -> int: ...

    @property
    def backend(self) -> Literal["selenium", "nodriver"]: ...

    @property
    def login_config(self) -> LoginConfig | None: ...

    @property
    def username_envvar(self) -> str: ...

    @property
    def password_envvar(self) -> str: ...

    @property
    def token_config(self) -> TokenConfig | None: ...

    @property
    def requires_session(self) -> bool: ...

    def get_commands(self) -> list[CommandSpec]:
        """Return all commands defined by this plugin."""
        ...

    def get_session(self, session_name: str | None = None) -> requests.Session:
        """Load the graftpunk session for API calls."""
        ...

    def setup(self) -> None: ...

    def teardown(self) -> None: ...


def command(
    help: str = "",  # noqa: A002 - shadows builtin but matches typer convention
    params: list[PluginParamSpec] | None = None,
    parent: type | None = None,
    requires_session: bool | None = None,
    saves_session: bool = False,
    name: str | None = None,
    endpoint: str | None = None,
) -> Callable[..., Any]:
    """Decorator to mark a function as a CLI command or a class as a command group.

    When applied to a function, stores CommandMetadata on the function.
    When applied to a class, stores CommandGroupMeta on the class and
    auto-discovers non-underscore methods as subcommands.

    Args:
        help: Help text for the command or group.
        params: Optional list of parameter specifications (functions only).
            If omitted, parameters are auto-discovered from function signature.
        parent: Parent command group class for nesting (optional).
        requires_session: Override plugin-level requires_session (functions only).
            None means inherit from the plugin's requires_session attribute.
        saves_session: If True, mark session dirty after execution to persist cookies.
        name: Explicit CLI name. By default the Python name is kebab-cased
            (``by_parcel`` -> ``by-parcel``, ``AccountStatements`` ->
            ``account-statements``); pass ``name="by_parcel"`` to pin a
            different spelling. ``GraftpunkClient`` accepts either spelling
            (``client.by_parcel()`` and ``execute("by-parcel")`` both work).
        endpoint: Tooling provenance (functions only): the ``"<METHOD> <template>"``
            this command implements, as ``gp plugin new`` writes it. Stored on the
            metadata, never consulted at runtime, and never shown in help. It is a
            claim the author keeps true by hand: change it with the request. This
            is the one recorded exception to the rule that tooling state stays in
            ``graftpunk.devtools``: tooling provenance carried on a runtime object
            (graft skill spec, 2026-09-21).

    Returns:
        Decorated function or class with _command_meta or _command_group_meta attached.

    Example (function):
        @command(help="List all accounts")
        def accounts(self, ctx: CommandContext) -> dict:
            return ctx.session.get("https://api.example.com/accounts").json()

        @command(help="Look up by parcel", name="parcel")  # CLI: gp <site> parcel
        def by_parcel(self, ctx: CommandContext, parcel_id: str) -> dict:
            ...

    Note: runs of capitals are not split (``getHTTPStatus`` -> ``get-httpstatus``);
    use ``name=`` when the default spelling is not what you want.

    Example (class / command group):
        @command(help="Account management")
        class Accounts:
            @command(help="List statements")
            def statements(self, ctx: CommandContext) -> dict:
                ...
    """

    if name is not None and (not name.strip() or any(ch.isspace() for ch in name)):
        raise ValueError(f"@command(name=...) must be a single non-blank word, got {name!r}")

    def decorator(target: Any) -> Any:
        if isinstance(target, type):
            # Class -> command group
            target._command_group_meta = CommandGroupMeta(
                name=registered_name(name, target.__name__),
                help_text=help,
                parent=parent,
            )
            # Auto-discover methods: attach default metadata to non-underscore callables
            for attr_name in list(vars(target)):
                if attr_name.startswith("_"):
                    continue
                attr = getattr(target, attr_name, None)
                if callable(attr) and not hasattr(attr, "_command_meta"):
                    attr._command_meta = CommandMetadata(
                        name=to_cli_name(attr_name),
                        params=(),
                        parent=None,
                        requires_session=None,
                    )
            return target
        else:
            # Function -> command
            click_kw: dict[str, Any] = {}
            if help:
                click_kw["help"] = help
            target._command_meta = CommandMetadata(
                name=registered_name(name, target.__name__),
                params=tuple(params) if params else (),
                parent=parent,
                requires_session=requires_session,
                saves_session=saves_session,
                click_kwargs=click_kw,
                endpoint=endpoint,
            )
            return target

    return decorator


class SitePlugin:
    """Base class for Python-based site plugins.

    Subclass this and use the @command decorator to define commands.
    Commands receive a CommandContext with a requests.Session (cookies/headers
    pre-loaded from the cached graftpunk session) plus plugin metadata.

    Example:
        class MyBankPlugin(SitePlugin):
            site_name = "mybank"
            session_name = "mybank"
            help_text = "Commands for MyBank API"

            @command(help="List accounts")
            def accounts(self, ctx: CommandContext) -> dict:
                return ctx.session.get("https://mybank.example.com/api/accounts").json()

            @command(help="Get statements")
            def statements(self, ctx: CommandContext, month: str) -> dict:
                return ctx.session.get(f"https://mybank.example.com/api/statements/{month}").json()
    """

    site_name: str = ""
    session_name: str = ""
    help_text: str = ""
    requires_session: bool = True
    api_version: int = 1
    username_envvar: str = ""
    password_envvar: str = ""
    # What ``--observe`` was set to for this run, so a hand-written ``login()``
    # through :meth:`browser_session` records a run like a generated one does
    # (#411). The login command sets it; it is NOT passed to ``login()`` as a
    # keyword, because a hand-written signature does not declare it (see
    # ``_accepted_login_kwargs``).
    observe_mode: str = "off"
    # More names the CLI runs this plugin by (`gp <alias> ...`), each the same
    # plugin, session slot and credential variables as site_name. Read from the
    # class's own body, as the rest of the configuration is: never inherited.
    aliases: tuple[str, ...] = ()

    # Declarative login configuration
    base_url: str = ""
    backend: Literal["selenium", "nodriver"] = "selenium"
    login_config: LoginConfig | None = None
    token_config: TokenConfig | None = None

    # Plugin-wide format overrides: keys are format names, values are
    # OutputFormatter instances.  Overrides core formatters for all
    # commands in this plugin.
    format_overrides: ClassVar[dict[str, OutputFormatter]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Apply shared defaults and store canonical config via metaclass behavior.

        Automatically called when a subclass of SitePlugin is defined.
        Calls build_plugin_config() to handle site_name inference,
        session_name defaulting, help_text generation, and validation.
        Writes inferred values back to class attributes.

        If configuration is incomplete (no site_name or base_url),
        the error is suppressed -- validation occurs at registration time.

        Args:
            **kwargs: Keyword arguments passed to super().__init_subclass__().
        """
        super().__init_subclass__(**kwargs)

        # Extract non-private, non-callable class attributes
        raw = {
            k: v
            for k, v in cls.__dict__.items()
            if not k.startswith("_")
            and not callable(v)
            and not isinstance(v, (classmethod, staticmethod, property))
        }

        # Build config (may fail for incomplete plugins -- that's OK,
        # they'll be caught at registration time)
        try:
            cls._plugin_config = build_plugin_config(**raw)
            # Write back inferred/defaulted values
            cls.site_name = cls._plugin_config.site_name
            cls.session_name = cls._plugin_config.session_name
            cls.help_text = cls._plugin_config.help_text
            # Not inherited: a subclass that does not declare aliases has none, as
            # it has none of its parent's other configuration, so an inherited
            # sequence of names is shadowed with (). Nothing else is ever written:
            # a class's own value (a plugin from before 1.42.0 may read its own
            # list, dict or None under this name) and an inherited value that is
            # not a sequence of names (a method, descriptor or a parent's dict)
            # stay as they are; the config holds the aliases gp uses.
            inherited = inspect.getattr_static(cls, "aliases", None)
            if (
                "aliases" not in cls.__dict__
                and isinstance(inherited, (tuple, list))
                and all(isinstance(name, str) for name in inherited)
            ):
                cls.aliases = ()
            cls._aliases_error = cls._plugin_config.aliases_error
        except PluginError as exc:
            cls._plugin_config_error = exc
            LOG.warning("plugin_config_deferred", class_name=cls.__name__, error=str(exc))

    def setup(self) -> None:
        """Called once after the plugin is registered successfully.

        Override to perform initialization (validate config, open connections,
        warm caches). Exceptions here are caught and reported as registration
        errors — the plugin is skipped but other plugins continue.
        """

    def teardown(self) -> None:
        """Called during application shutdown.

        Override to clean up resources (close connections, flush buffers).
        Exceptions here are logged but do not propagate — all plugins
        get their teardown called regardless of individual failures.
        """

    def _resolve_params(self, meta: CommandMetadata, handler: Any) -> tuple[PluginParamSpec, ...]:
        """Return explicit params from metadata, or auto-discover from handler signature."""
        return meta.params if meta.params else tuple(self._introspect_params(handler))

    def _build_command_spec(
        self,
        meta: CommandMetadata,
        handler: Any,
        group: str | None = None,
    ) -> CommandSpec:
        """Build a CommandSpec from metadata and a handler callable."""
        return CommandSpec(
            name=meta.name,
            handler=handler,
            params=self._resolve_params(meta, handler),
            requires_session=meta.requires_session,
            group=group,
            saves_session=meta.saves_session,
            click_kwargs=dict(meta.click_kwargs),
        )

    def get_commands(self) -> list[CommandSpec]:
        """Discover all @command decorated methods and command groups.

        Scans the plugin instance for:
        1. Methods decorated with @command (top-level commands)
        2. Classes decorated with @command in the plugin's module (command groups)

        Returns:
            List of CommandSpec objects representing all available commands.
        """
        commands: list[CommandSpec] = []

        # 1. Discover @command-decorated methods on self (group=None, no parent)
        for attr_name in dir(self):
            if attr_name.startswith("_"):
                continue
            attr = getattr(self, attr_name)
            meta: CommandMetadata | None = getattr(attr, "_command_meta", None)
            if callable(attr) and meta is not None and meta.parent is None:
                commands.append(self._build_command_spec(meta, attr))

        # 2. Discover command groups from the module where this plugin is defined
        commands.extend(self._discover_command_groups())

        return commands

    def _discover_command_groups(self) -> list[CommandSpec]:
        """Walk @command-decorated classes in this plugin's module and produce CommandSpecs."""
        plugin_module = sys.modules.get(type(self).__module__)
        if plugin_module is None:
            return []

        # Find all command group classes in the module
        group_classes: dict[type, CommandGroupMeta] = {}
        for _name, obj in inspect.getmembers(plugin_module, inspect.isclass):
            meta = getattr(obj, "_command_group_meta", None)
            if meta is not None:
                group_classes[obj] = meta

        if not group_classes:
            return []

        # Build group path map: class -> dotted path
        group_paths: dict[type, str] = {}

        def resolve_path(cls: type) -> str:
            if cls in group_paths:
                return group_paths[cls]
            meta = group_classes[cls]
            if meta.parent is not None and meta.parent in group_classes:
                parent_path = resolve_path(meta.parent)
                group_paths[cls] = f"{parent_path}.{meta.name}"
            else:
                group_paths[cls] = meta.name
            return group_paths[cls]

        for cls in group_classes:
            resolve_path(cls)

        # Produce CommandSpecs from group methods
        commands: list[CommandSpec] = []
        for cls in group_classes:
            instance = cls()
            group_path = group_paths[cls]
            for method_name in vars(cls):
                if method_name.startswith("_"):
                    continue
                method = getattr(instance, method_name, None)
                if method is None or not callable(method):
                    continue
                method_meta: CommandMetadata | None = getattr(method, "_command_meta", None)
                if method_meta is None:
                    continue
                commands.append(self._build_command_spec(method_meta, method, group=group_path))

        # Also handle functions with parent= references
        for _name, obj in inspect.getmembers(plugin_module, inspect.isfunction):
            func_meta: CommandMetadata | None = getattr(obj, "_command_meta", None)
            if (
                func_meta is not None
                and func_meta.parent is not None
                and func_meta.parent in group_classes
            ):
                parent_path = group_paths[func_meta.parent]
                commands.append(self._build_command_spec(func_meta, obj, group=parent_path))

        return commands

    def _introspect_params(self, method: Any) -> list[PluginParamSpec]:
        """Extract CLI options from method signature and type hints.

        All introspected parameters become **options** (``--flag`` style).
        Use explicit ``params=`` on the ``@command`` decorator to declare
        positional arguments.

        Uses :meth:`PluginParamSpec.option` so that bool-flag detection
        and other defaults are defined in exactly one place.

        Args:
            method: The method to introspect.

        Returns:
            List of PluginParamSpec from the method's parameters.
        """
        params: list[PluginParamSpec] = []
        sig = _handler_signature(method)
        flags = {_option_flag(name) for name in sig.parameters}

        for name, param in sig.parameters.items():
            # Skip self and ctx (injected by framework)
            if name in ("self", "ctx"):
                continue

            # Determine if required and default
            has_default = param.default is not inspect.Parameter.empty
            default = param.default if has_default else None
            required = not has_default

            param_type = _option_type(param.annotation, method, default)
            click_kwargs: dict[str, Any] | None = None
            # A bool option is a flag. PluginParamSpec.option makes the bare flag a
            # False default needs; any other default needs a negative to reach
            # every value the handler accepts.
            # A bare bool with a default that is not a bool stays unflagged, so
            # registration refuses it as it always has.
            if param_type is bool and default is not False and _flag_default(default):
                flag = _option_flag(name)
                negatives = _bool_negatives(flag)
                free = [n for n in negatives if n not in flags]
                if free:
                    click_kwargs = {"is_flag": True, "flag": f"{flag}/{free[0]}"}
                else:
                    LOG.warning(
                        "introspected_bool_option_kept_as_str",
                        handler=getattr(method, "__qualname__", repr(method)),
                        option=flag,
                        reason=f"{' and '.join(negatives)} are other options of the command",
                        effect="the handler receives text, and any non-empty text is truthy",
                        advice="declare params= on @command to spell the flag",
                    )
                    param_type = str

            params.append(
                PluginParamSpec.option(
                    name,
                    type=param_type,
                    required=required,
                    default=default,
                    click_kwargs=click_kwargs,
                )
            )

        return params

    @asynccontextmanager
    async def browser_session(self) -> AsyncIterator[tuple[Any, Any]]:
        """Async context manager for nodriver browser sessions.

        Handles browser creation, startup, cookie transfer, caching, and cleanup.
        On success (no exception), transfers cookies and caches session. Under
        ``gp <plugin> login`` it is stored only once ``login()`` succeeds.
        On exception, quits browser without caching. When the page then shows the
        text of ``login_config.bot_check``, the exception leaves as the ``__cause__``
        of a ``PluginError`` that says so.

        The session it caches carries the header roles (User-Agent, client
        hints and the other headers the browser sent) captured from the
        requests made on the yielded tab, as a generated login's does; roles
        the block put on the session itself are kept.

        Yields:
            tuple[BrowserSession, Tab]: The browser session and active tab.
                Tab is already navigated to self.base_url/.

        Usage:
            async with self.browser_session() as (session, tab):
                # tab is already at self.base_url/
                await tab.get(f"{self.base_url}/login")
                # ... custom login logic ...
        """
        from graftpunk import BrowserSession
        from graftpunk.plugins.login_bot_check import bot_check_named_nodriver
        from graftpunk.plugins.login_capture import emulate_focus, start_login_capture

        session = BrowserSession(backend="nodriver", headless=False)
        await session.start_async()
        tab = await session.driver.get(f"{self.base_url}/")
        observe_storage = None
        try:
            # Chrome can drop the key events a login types into a hidden page, so
            # the same call a generated login makes is made here: a hand-written
            # login types into the same page (#411, and the hidden-page fix).
            await emulate_focus(tab, self.site_name)
            # Started after the first navigation, on that tab, as the generated
            # nodriver login starts its capture; inside the try, so an interrupt
            # during its DevTools calls still stops Chrome. Under
            # ``--observe full`` this is the FULL capture, whose HAR, bodies,
            # screenshot and page source are written by the save below; with
            # observe off it is the header-only capture this path always used,
            # which records no console (the roles do not need it).
            # Built INSIDE the factory, not before it: _start_header_capture_async
            # guards construction as well as the start, and an opt-in capture
            # that cannot be built must not fail the login.
            made: dict[str, Any] = {}

            def _make_capture() -> Any:
                capture, made["storage"] = start_login_capture(
                    self,
                    "nodriver",
                    session.driver,
                    self.observe_mode,
                    get_tab=lambda: tab,
                    session_name=self.session_name,
                    record_console=False,
                )
                return capture

            header_capture = await _start_header_capture_async(self, _make_capture)
            # None means it never started, so there is nothing to write and
            # ``save_observe_run`` would be handed a dead backend.
            observe_storage = made.get("storage") if header_capture is not None else None
            async with bot_check_named_nodriver(self, tab):
                yield session, tab
            # Capture current URL before caching: the session's recorded domain
            # comes from it. nodriver's Tab.url is a copy that may predate the
            # login's last navigation, so only the page's own answer is used.
            from graftpunk.plugins.login_settle import page_url_nodriver

            page = await page_url_nodriver(tab)
            session.current_url = page.url if page.live else f"{self.base_url}/"
            _keep_header_roles(self, session, header_capture)
            # Success path: transfer cookies and cache
            await session.transfer_nodriver_cookies_to_session()
            # No explicit name/identifier: the operating session scope, set by
            # the login command around the login callable, IS this path's input.
            with hold_for_login():
                cache_login_session(self, session)
        finally:
            # Before the quit: the save stops the capture and fetches late
            # bodies, which needs Chrome alive. In the finally so a login that
            # RAISED is recorded too, which is the run worth reading.
            if observe_storage is not None:
                from graftpunk import console as gp_console
                from graftpunk.observe.run import save_observe_run

                try:
                    await save_observe_run(
                        observe_storage,
                        header_capture,
                        "login",
                        console=gp_console.err_console,
                        # This path is not handed the credentials -- they go to
                        # the plugin's own ``login()`` -- so the values cannot
                        # be scrubbed by equality the way a generated login
                        # scrubs them. The structural scrub is what covers it:
                        # it finds each credential post by its shape and
                        # overwrites the value. Without this the HAR would
                        # carry the typed password in plaintext.
                        scrub_credential_posts=True,
                    )
                except Exception as exc:  # broad by design: diagnostics are best-effort
                    LOG.error(
                        "browser_session_observe_save_failed",
                        plugin=self.site_name,
                        run_dir=str(observe_storage.run_dir),
                        error=str(exc),
                        exc_type=type(exc).__name__,
                    )
            try:
                # The backend's stop, as ``async with BrowserSession`` uses: it waits
                # for Chrome to exit and closes its subprocess transport while this
                # loop runs, so nothing is collected on a closed loop afterwards.
                await session._quit_async()
            except Exception as cleanup_exc:
                LOG.exception("browser_session_cleanup_failed", error=str(cleanup_exc))

    @contextmanager
    def browser_session_sync(self) -> Iterator[tuple[Any, Any]]:
        """Sync context manager for selenium browser sessions.

        Handles browser creation, cookie transfer, caching, and cleanup.
        On success (no exception), transfers cookies and caches session. Under
        ``gp <plugin> login`` it is stored only once ``login()`` succeeds.
        On exception, quits browser without caching. When the page then shows the
        text of ``login_config.bot_check``, the exception leaves as the ``__cause__``
        of a ``PluginError`` that says so.

        Note: Unlike browser_session(), this does not navigate to base_url
        before yielding. The caller must navigate manually.

        Chrome is launched keeping its performance log, from which the session
        it caches gets the header roles of the requests the block made, as with
        browser_session(); roles the block put on the session itself are kept.

        Yields:
            tuple[BrowserSession, WebDriver]: The browser session and selenium driver.
                Caller must navigate to the target URL.

        Usage:
            with self.browser_session_sync() as (session, driver):
                driver.get(f"{self.base_url}/login")
                # ... custom login logic ...
        """
        from graftpunk import BrowserSession
        from graftpunk.plugins.login_bot_check import bot_check_named_selenium
        from graftpunk.plugins.login_capture import header_only_capture

        session = BrowserSession(backend="selenium", headless=False, performance_log=True)
        try:
            header_capture = _start_header_capture(
                self,
                lambda: header_only_capture("selenium", session.driver, None, record_console=False),
            )
            with bot_check_named_selenium(self, session.driver):
                yield session, session.driver
            # Capture current URL before caching (used for domain display)
            try:
                session.current_url = session.driver.current_url
            except Exception:  # noqa: BLE001
                session.current_url = f"{self.base_url}/"
            _keep_header_roles(self, session, header_capture, drain=True)
            # Success path: transfer cookies and cache
            session.transfer_driver_cookies_to_session()
            # Scope fallback by contract -- see browser_session() above.
            with hold_for_login():
                cache_login_session(self, session)
        finally:
            try:
                session.quit()
            except Exception as cleanup_exc:
                LOG.exception("browser_session_cleanup_failed", error=str(cleanup_exc))

    def get_session(self, session_name: str | None = None) -> requests.Session:
        """Load the graftpunk session for API calls.

        If ``requires_session`` is False, returns a plain session with the
        browser's cookie rules (:class:`graftpunk.cookies.BrowserCookieSession`).

        The plain-session short-circuit applies only when no name is given:
        an explicit *session_name* names a slot to load, and is honoured even
        on a ``requires_session=False`` plugin.

        Which slot is loaded is decided by
        :func:`graftpunk.session_scope.resolve_load_target`: *session_name*
        when given (a labelled name is exact, a bare one is a base the loader
        resolves), else the operating session scope when one is set for this
        plugin's base name (a labelled scope name is exact, a bare one
        resolves), else the bare ``self.session_name``, resolving. A scope
        set for another plugin's base is ignored, so one plugin's dispatch
        never steers another's load.

        This returns a SECOND ``requests.Session``, not ``ctx.session``.

        Args:
            session_name: An explicit slot or base name, overriding the scope
                and the plugin's base name. This is the channel for callers
                outside a dispatch: scripts, tests, and library code that
                already holds a name.

        Raises:
            SessionNotFoundError: Nothing is cached under the name that was
                loaded. On an exact load (a labelled name, from either tier) a
                miss is a miss.
            AmbiguousSessionError: A resolving load (any bare name, whether
                explicit, from the scope, or the plugin's own) found several
                cached sessions sharing the base and nothing selected one; the
                error names every candidate.
            ValueError: The name reaching the loader is not a legal session
                name.
        """
        if session_name is None and not self.requires_session:
            return BrowserCookieSession()
        name, resolve = resolve_load_target(self.session_name, session_name)
        return load_session_for_api(name, resolve=resolve)


def _header_capture_failed(plugin: SitePlugin, exc: Exception) -> None:
    LOG.warning(
        "login_header_capture_unavailable",
        plugin=plugin.site_name,
        error=str(exc),
        exc_type=type(exc).__name__,
    )


def _start_header_capture(plugin: SitePlugin, make: Callable[[], Any]) -> Any:
    """Start the header capture of a hand-written login, or None if it cannot
    start. Header roles are an addition to such a login (#401), and a capture
    that fails must not fail a login that worked without one."""
    try:
        capture = make()
        capture.start_capture()
    except Exception as exc:  # broad by design: see the docstring
        _header_capture_failed(plugin, exc)
        return None
    return capture


async def _start_header_capture_async(plugin: SitePlugin, make: Callable[[], Any]) -> Any:
    """:func:`_start_header_capture` for nodriver, whose capture starts on the tab."""
    try:
        capture = make()
        await capture.start_capture_async()
    except Exception as exc:  # broad by design: see _start_header_capture
        _header_capture_failed(plugin, exc)
        return None
    return capture


def _keep_header_roles(
    plugin: SitePlugin, session: Any, header_capture: Any, *, drain: bool = False
) -> None:
    """Store the roles *header_capture* saw on *session*, unless the login put
    roles there itself. *drain* stops a Selenium capture first, which is when
    it reads the performance log the roles come from."""
    from graftpunk.plugins.login_capture import plugin_set_header_roles, store_header_roles

    if header_capture is None or plugin_set_header_roles(session):
        return
    try:
        if drain:
            header_capture.stop_capture()
        store_header_roles(session, header_capture, plugin.base_url.rstrip("/"))
    except Exception as exc:  # broad by design: see _start_header_capture
        _header_capture_failed(plugin, exc)


def cache_login_session(
    plugin: SitePlugin,
    session: Any,
    *,
    name: str | None = None,
    identifier: str | None = None,
    key: bytes | None = None,
) -> str:
    """The one login-flow cache funnel. Explicit arguments first.

    *name* when given wins outright: the generated login flows pass it, and so
    does any caller that already knows the slot. Otherwise the operating
    session scope supplies both the slot and the account, and failing that the
    plugin's bare base name does. The scope is base-scoped, so another
    plugin's dispatch can never rename this write. That is how a hand-written
    ``login()`` caching through ``browser_session`` or ``browser_session_sync``
    lands on the account-qualified slot with nothing mutating the plugin
    instance (#174).

    The scope may have been set by any dispatch, not only by the login
    command. It is read only when *name* is None. Explicit arguments always
    win individually, and a missing identifier is carried forward from the
    slot's stored metadata when that slot already records one, so a write
    under a command scope refreshes cookies without erasing the account the
    slot was recorded for. A storage failure on that read is logged and the
    write goes ahead recording no account.

    The identifier rides the session object so ``_extract_session_metadata``
    records it. *key*, when given, is the raw Fernet key the session is
    encrypted with instead of the configured one (see ``cache_session``).
    Returns the session name used.
    """
    from graftpunk.session_identity import ACCOUNT_RULE, GP_ACCOUNT_ATTR

    scope = operating_session_for(plugin.session_name) if name is None else None
    session_name = name if name is not None else (scope.name if scope else plugin.session_name)
    account = identifier if identifier is not None else (scope.identifier if scope else None)
    account_rule: int | None = ACCOUNT_RULE
    if account is None:
        # The one read in the funnel; cache_session itself stays read-free. A
        # storage failure here costs the carried-forward account, never the
        # write: this runs on the login path, where the session in hand is the
        # thing worth keeping.
        try:
            stored = get_session_metadata(session_name)
        except Exception as exc:  # noqa: BLE001 (advisory read: never blocks a cache write)
            LOG.warning(
                "login_identity_carry_forward_failed",
                session=session_name,
                error=str(exc),
                exc_type=type(exc).__name__,
            )
            stored = None
        account = stored.get("account_identifier") if stored else None
        # The carried-forward account keeps the rule that recorded it, so a
        # refresh never makes a slot graftpunk 1.24.0 named look current (#293).
        if account is not None:
            account_rule = stored.get("account_rule") if stored else None
        if (
            account is not None
            and account_rule is None
            and _records_legacy_secret(plugin, session_name, stored)
        ):
            # 1.24.0 recorded this plugin's secret field (a PIN, a code) as the
            # account; it is not carried into a slot this release writes.
            account, account_rule = None, ACCOUNT_RULE
    if account is not None:
        setattr(session, GP_ACCOUNT_ATTR, account)
    cache_session(session, session_name, account_rule=account_rule, key=key)
    return session_name


def _records_legacy_secret(
    plugin: CLIPluginProtocol, session_name: str, stored: dict[str, Any] | None
) -> bool:
    """Whether *stored* is a 1.24.0 record of *plugin*'s secret label field (#293).

    False for a slot whose own name is that secret: its record is how gp
    recognises and masks it. A failure to tell is answered False, which
    carries the record forward as before.
    """
    try:
        from graftpunk.plugins.login_fields import legacy_secret_field_of
        from graftpunk.session_migration import is_legacy_secret_slot, records_legacy_secret

        return (
            legacy_secret_field_of(plugin) is not None
            and records_legacy_secret(stored)
            and not is_legacy_secret_slot(session_name, stored)
        )
    except Exception as exc:  # noqa: BLE001 (advisory: never blocks a cache write)
        LOG.warning("legacy_record_check_failed", exc_type=type(exc).__name__)
        return False


def has_declarative_login(plugin: CLIPluginProtocol) -> TypeGuard[SitePlugin]:
    """Check if a plugin has declarative login configuration.

    Args:
        plugin: Plugin instance to check.

    Returns:
        True if the plugin has a valid LoginConfig, False otherwise.
    """
    login = getattr(plugin, "login_config", None)
    return isinstance(plugin, SitePlugin) and isinstance(login, LoginConfig)
