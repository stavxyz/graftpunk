"""YAML plugin loader for declarative command definitions.

This module handles loading, validating, and converting YAML plugin
definitions into data structures used to create SitePlugin instances.

YAML plugins are discovered from ~/.config/graftpunk/plugins/*.yaml (and *.yml)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

import yaml

if TYPE_CHECKING:
    from graftpunk.plugins.cli_plugin import PluginConfig

from graftpunk.config import get_settings
from graftpunk.exceptions import PluginError
from graftpunk.logging import get_logger
from graftpunk.plugins.cli_plugin import LoginConfig, LoginStep
from graftpunk.plugins.output_config import ColumnFilter, OutputConfig, ViewConfig
from graftpunk.tokens import Token, TokenConfig

LOG = get_logger(__name__)

# Environment variable pattern: ${VAR_NAME}, or ${VAR_NAME:default} with a
# default used when VAR_NAME is not set.
ENV_VAR_PATTERN = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::([^}]*))?\}")

# Valid HTTP methods for YAML commands
VALID_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}


@dataclass(frozen=True)
class YAMLParamDef:
    """Parsed YAML parameter definition."""

    name: str
    type: Literal["str", "string", "int", "integer", "float", "bool", "boolean"] = "str"
    required: bool = False
    default: Any = None
    help: str = ""
    is_option: bool = True
    secret: bool = False
    envvar: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Parameter name cannot be empty")


@dataclass(frozen=True)
class YAMLCommandDef:
    """Parsed YAML command definition."""

    name: str
    help_text: str
    method: Literal["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
    url: str
    params: tuple[YAMLParamDef, ...] = ()
    jmespath: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    raise_for_status: bool = True
    timeout: float | None = None
    max_retries: int = 0
    rate_limit: float | None = None
    output_config: OutputConfig | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Command name cannot be empty")
        if self.max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {self.max_retries}")
        if self.timeout is not None and self.timeout <= 0:
            raise ValueError(f"timeout must be positive, got {self.timeout}")
        if self.rate_limit is not None and self.rate_limit <= 0:
            raise ValueError(f"rate_limit must be positive, got {self.rate_limit}")


@dataclass(frozen=True)
class YAMLDiscoveryError:
    """Error encountered while loading a YAML plugin file.

    Attributes:
        filepath: Path to the YAML file that failed to load.
        error: Human-readable error message describing the failure.
    """

    filepath: Path
    error: str


class YAMLPluginBundle(NamedTuple):
    """A successfully loaded YAML plugin with its config, commands, and headers."""

    config: PluginConfig
    commands: list[YAMLCommandDef]
    headers: dict[str, str]


@dataclass
class YAMLDiscoveryResult:
    """Result of YAML plugin discovery.

    Supports partial success: plugins that fail to load are recorded as
    errors while valid plugins are still returned.

    Attributes:
        plugins: Successfully loaded plugin bundles.
        errors: Errors for plugins that could not be loaded.
    """

    plugins: list[YAMLPluginBundle] = field(default_factory=list)
    errors: list[YAMLDiscoveryError] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        """Return True if any load errors occurred."""
        return bool(self.errors)


def expand_env_vars(value: str) -> str:
    """Expand ``${VAR}`` and ``${VAR:default}`` patterns in a string.

    Resolves variables through workstation env lookup, which checks the
    environment first, then the workstation env file. ``${VAR:default}``
    gives *default* (which may be empty) when ``VAR`` is not set, as
    pyaml_env's syntax does.

    Args:
        value: String potentially containing ${VAR} patterns.

    Returns:
        String with environment variables expanded.

    Raises:
        PluginError: if a variable with no default is neither in the
            environment nor resolvable from the workstation env file.
    """

    def replacer(match: re.Match[str]) -> str:
        from graftpunk import workstation_env

        var_name, fallback = match.group(1), match.group(2)
        var_value = workstation_env.load().lookup(var_name)
        if var_value is not None:
            return var_value
        if fallback is not None:
            return fallback
        raise PluginError(
            f"Environment variable ${var_name} is not set. Set it before using this plugin."
        )

    return ENV_VAR_PATTERN.sub(replacer, value)


def _parse_output_config(config_dict: dict[str, Any] | None) -> OutputConfig | None:
    """Parse output_config from YAML dict to OutputConfig dataclass.

    Supports shorthand column syntax (list of column names) and explicit
    mode syntax (dict with mode and columns).

    Args:
        config_dict: The output_config dict from YAML, or None.

    Returns:
        OutputConfig instance or None if config_dict is None.
    """
    if config_dict is None:
        return None

    views = []
    for view_dict in config_dict.get("views", []):
        columns = None
        if "columns" in view_dict:
            cols = view_dict["columns"]
            if isinstance(cols, list):
                # Shorthand: just a list means include mode
                columns = ColumnFilter(mode="include", columns=cols)
            elif isinstance(cols, dict):
                columns = ColumnFilter(
                    mode=cols.get("mode", "include"),
                    columns=cols.get("columns", []),
                )

        views.append(
            ViewConfig(
                name=view_dict.get("name", "default"),
                path=view_dict.get("path", ""),
                title=view_dict.get("title", ""),
                columns=columns,
            )
        )

    return OutputConfig(
        views=tuple(views),
        default_view=config_dict.get("default_view", ""),
    )


def validate_yaml_schema(data: dict[str, Any], filepath: Path) -> None:
    """Validate YAML plugin schema with helpful error messages.

    Args:
        data: Parsed YAML data.
        filepath: Path to YAML file (for error messages).

    Raises:
        PluginError: If schema validation fails.
    """
    # site_name: optional here -- build_plugin_config handles inference and required check.
    # But if present, it must be a non-empty string.
    if "site_name" in data:
        site_name = data["site_name"]
        if not isinstance(site_name, str) or not site_name.strip():
            raise PluginError(f"Plugin '{filepath}': 'site_name' must be a non-empty string.")

    # Required: commands
    if "commands" not in data or not data["commands"]:
        raise PluginError(
            f"Plugin '{filepath}' has no commands defined. "
            f"Add a 'commands:' section with at least one command."
        )

    if not isinstance(data["commands"], dict):
        raise PluginError(
            f"Plugin '{filepath}': 'commands' must be a mapping of command names "
            f"to command definitions."
        )

    # Validate each command
    for cmd_name, cmd_def in data["commands"].items():
        if not isinstance(cmd_def, dict):
            raise PluginError(
                f"Plugin '{filepath}': command '{cmd_name}' must be a mapping, "
                f"not {type(cmd_def).__name__}."
            )

        # url is required
        if "url" not in cmd_def:
            raise PluginError(f"Plugin '{filepath}': command '{cmd_name}' missing 'url' field.")

        # Validate method
        method = cmd_def.get("method", "GET").upper()
        if method not in VALID_METHODS:
            raise PluginError(
                f"Plugin '{filepath}': command '{cmd_name}' has invalid method "
                f"'{method}'. Valid methods: {', '.join(sorted(VALID_METHODS))}"
            )

        # Validate params if present
        params = cmd_def.get("params", [])
        if not isinstance(params, list):
            raise PluginError(f"Plugin '{filepath}': command '{cmd_name}' params must be a list.")

        for i, param in enumerate(params):
            if not isinstance(param, dict):
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param #{i + 1} must be a mapping."
                )
            if "name" not in param:
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param #{i + 1} "
                    f"missing 'name' field."
                )

            # Validate param type if specified
            param_type = param.get("type", "str").lower()  # type: ignore[no-matching-overload]
            valid_types = {"str", "string", "int", "integer", "float", "bool", "boolean"}
            if param_type not in valid_types:
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param "
                    f"'{param['name']}' has invalid type '{param_type}'. "  # type: ignore[index]
                    f"Valid types: str, int, float, bool"
                )

            secret = param.get("secret", False)
            if not isinstance(secret, bool):
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param "
                    f"'{param['name']}': 'secret' must be true or false, got {secret!r}."
                )
            if secret and (not param.get("is_option", True) or param_type not in ("str", "string")):
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param "
                    f"'{param['name']}': a secret param must be a str option."
                )
            default = param.get("default")
            if param.get("required") and default is not None:
                reason = (
                    "A ${NAME} default already supplies the value; drop 'required'."
                    if ENV_VAR_PATTERN.search(str(default))
                    else "Drop 'required' or the default."
                )
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param "
                    f"'{param['name']}': a required param cannot have a default. {reason}"
                )
            envvar = param.get("envvar")
            if envvar is not None and (
                not isinstance(envvar, str) or not envvar or not param.get("is_option", True)
            ):
                raise PluginError(
                    f"Plugin '{filepath}': command '{cmd_name}' param "
                    f"'{param['name']}': 'envvar' must name an environment variable, "
                    f"on an option, got {envvar!r}."
                )


def _check_login_step_types(step_dict: dict[str, Any], *, filepath: Path, number: int) -> None:
    """Settle one login step's key types here, where the file and the step are known.

    LoginStep validates with ``.strip()`` and iterates ``fields``, so a number, a
    list, or a mapping of the wrong shape escapes as an AttributeError naming
    neither the file nor the key. The login block's own keys are checked the same
    way a few lines below (tidy round, 2026-09-13).
    """
    where = f"Plugin '{filepath}': login step #{number}"
    for key in ("submit", "wait_for"):
        if key in step_dict and not isinstance(step_dict[key], str):
            raise PluginError(f"{where}: '{key}' must be a string, got {step_dict[key]!r}.")
    if "delay" in step_dict:
        delay = step_dict["delay"]
        if isinstance(delay, bool) or not isinstance(delay, (int, float)):
            raise PluginError(f"{where}: 'delay' must be a number, got {delay!r}.")
    if "fields" not in step_dict:
        return
    fields = step_dict["fields"]
    if not isinstance(fields, dict):
        raise PluginError(
            f"{where}: 'fields' must be a mapping of credential name to CSS "
            f"selector, got {fields!r}."
        )
    for name, selector in fields.items():
        if not isinstance(name, str) or not isinstance(selector, str):
            raise PluginError(
                f"{where}: 'fields' must map credential names to CSS selectors as "
                f"strings, got {name!r}: {selector!r}."
            )


def parse_yaml_plugin(
    filepath: Path,
) -> YAMLPluginBundle:
    """Parse and validate a YAML plugin file.

    Args:
        filepath: Path to YAML plugin file.

    Returns:
        YAMLPluginBundle containing PluginConfig, commands, and
        plugin-level HTTP headers for request handlers.

    Raises:
        PluginError: If parsing or validation fails.
    """
    from graftpunk.plugins.cli_plugin import build_plugin_config

    try:
        with open(filepath, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise PluginError(f"Invalid YAML in '{filepath}': {exc}") from exc
    except OSError as exc:
        raise PluginError(f"Cannot read plugin file '{filepath}': {exc}") from exc

    if data is None:
        raise PluginError(f"Plugin '{filepath}' is empty.")

    if not isinstance(data, dict):
        raise PluginError(f"Plugin '{filepath}' must be a YAML mapping, not {type(data).__name__}")

    validate_yaml_schema(data, filepath)

    # Parse headers (plugin-level, for request handlers)
    headers: dict[str, str] = {}
    for key, value in data.get("headers", {}).items():
        headers[str(key)] = str(value)

    # Parse commands
    commands: list[YAMLCommandDef] = []
    for cmd_name, cmd_def in data["commands"].items():
        params = []
        for param in cmd_def.get("params", []):
            params.append(
                YAMLParamDef(
                    name=param["name"],
                    type=param.get("type", "str"),
                    required=param.get("required", False),
                    default=param.get("default"),
                    help=param.get("help", ""),
                    is_option=param.get("is_option", True),
                    secret=param.get("secret", False),
                    envvar=param.get("envvar") or "",
                )
            )

        commands.append(
            YAMLCommandDef(
                name=str(cmd_name),
                help_text=cmd_def.get("help", ""),
                method=cmd_def.get("method", "GET").upper(),
                url=cmd_def["url"],
                params=tuple(params),
                jmespath=cmd_def.get("jmespath"),
                headers=cmd_def.get("headers", {}),
                raise_for_status=cmd_def.get("raise_for_status", True),
                timeout=cmd_def.get("timeout"),
                max_retries=cmd_def.get("max_retries", 0),
                rate_limit=cmd_def.get("rate_limit"),
                output_config=_parse_output_config(cmd_def.get("output_config")),
            )
        )

    # Build LoginConfig from nested login: block with steps
    login_block = data.get("login")
    login_config: LoginConfig | None = None
    if login_block is not None:
        if not isinstance(login_block, dict):
            raise PluginError(
                f"Plugin '{filepath}': 'login' must be a mapping, not {type(login_block).__name__}."
            )

        # Parse steps (required)
        steps_data = login_block.get("steps")
        if steps_data is None:
            raise PluginError(
                f"Plugin '{filepath}': login block missing required 'steps' field. "
                f"A login block requires 'steps' as a list of step definitions."
            )
        if not isinstance(steps_data, list):
            raise PluginError(
                f"Plugin '{filepath}': login 'steps' must be a list, "
                f"not {type(steps_data).__name__}."
            )
        if len(steps_data) == 0:
            raise PluginError(f"Plugin '{filepath}': login 'steps' must contain at least one step.")

        # Convert each step dict to LoginStep
        steps: list[LoginStep] = []
        for i, step_dict in enumerate(steps_data):
            if not isinstance(step_dict, dict):
                raise PluginError(
                    f"Plugin '{filepath}': login step #{i + 1} must be a mapping, "
                    f"not {type(step_dict).__name__}."
                )
            _check_login_step_types(step_dict, filepath=filepath, number=i + 1)
            try:
                step = LoginStep(
                    fields=step_dict.get("fields", {}),  # type: ignore[no-matching-overload]
                    submit=step_dict.get("submit", ""),  # type: ignore[no-matching-overload]
                    wait_for=step_dict.get("wait_for", ""),  # type: ignore[no-matching-overload]
                    delay=step_dict.get("delay", 0.0),  # type: ignore[no-matching-overload]
                )
                steps.append(step)
            except ValueError as exc:
                raise PluginError(
                    f"Plugin '{filepath}': login step #{i + 1} is invalid: {exc}"
                ) from exc

        headless = login_block.get("headless", False)
        if not isinstance(headless, bool):
            raise PluginError(
                f"Plugin '{filepath}': login.headless must be true or false, got {headless!r}."
            )

        # The text keys have the same hole the numbers do: LoginConfig checks them
        # with .strip(), which a number or a list answers with an AttributeError
        # naming neither the file nor the key.
        for key in ("url", "failure", "success", "success_url", "wait_for", "bot_check"):
            if key in login_block and not isinstance(login_block[key], str):
                raise PluginError(
                    f"Plugin '{filepath}': login.{key} must be a string, got {login_block[key]!r}."
                )

        # timeout and settle are passed only when the file sets them, so their
        # defaults live in LoginConfig alone and cannot drift from it here.
        numbers: dict[str, float] = {}
        for key in ("timeout", "settle"):
            if key not in login_block:
                continue
            raw = login_block[key]
            # YAML hands back whatever the document holds, and a comparison against
            # a string inside LoginConfig raises a TypeError with no file name in
            # it, so the type is settled here where the file is known.
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise PluginError(
                    f"Plugin '{filepath}': login.{key} must be a number, got {raw!r}."
                )
            numbers[key] = float(raw)

        try:
            login_config = LoginConfig(
                steps=steps,
                url=login_block.get("url", ""),
                wait_for=login_block.get("wait_for", ""),
                failure=login_block.get("failure", ""),
                success=login_block.get("success", ""),
                success_url=login_block.get("success_url", ""),
                bot_check=login_block.get("bot_check", ""),
                headless=headless,
                **numbers,
            )
        except ValueError as exc:
            raise PluginError(f"Plugin '{filepath}': login block is invalid: {exc}") from exc

    # Parse token config
    tokens_block = data.get("tokens")
    token_config: TokenConfig | None = None
    if tokens_block is not None:
        if not isinstance(tokens_block, list):
            raise PluginError(f"Plugin '{filepath}': 'tokens' must be a list of token definitions.")
        tokens = []
        for i, token_def in enumerate(tokens_block):
            if not isinstance(token_def, dict):
                raise PluginError(f"Plugin '{filepath}': token #{i + 1} must be a mapping.")
            if "name" not in token_def or "source" not in token_def:
                raise PluginError(
                    f"Plugin '{filepath}': token #{i + 1} missing required "
                    f"field(s) 'name' and/or 'source'."
                )
            # extraction and wait are passed only when the file sets them, so
            # their defaults live in Token alone.
            optional = {key: token_def[key] for key in ("extraction", "wait") if key in token_def}
            try:
                tokens.append(
                    Token(
                        name=token_def["name"],  # type: ignore[index]
                        source=token_def["source"],  # type: ignore[index]
                        pattern=token_def.get("pattern"),  # type: ignore[arg-type]
                        cookie_name=token_def.get("cookie_name"),  # type: ignore[arg-type]
                        response_header=token_def.get("response_header"),  # type: ignore[arg-type]
                        page_url=token_def.get("page_url", "/"),  # type: ignore[no-matching-overload]
                        cache_duration=token_def.get("cache_duration", 300),  # type: ignore[no-matching-overload]
                        **optional,  # type: ignore[arg-type]
                    )
                )
            except ValueError as exc:
                raise PluginError(f"Plugin '{filepath}': token #{i + 1} is invalid: {exc}") from exc
        token_config = TokenConfig(tokens=tuple(tokens))

    # Build PluginConfig via shared factory (without mutating data dict)
    config = build_plugin_config(
        site_name=data.get("site_name", ""),
        session_name=data.get("session_name", ""),
        help_text=data.get("help", ""),
        base_url=data.get("base_url", ""),
        requires_session=data.get("requires_session", True),
        backend=data.get("backend", "selenium"),
        username_envvar=data.get("username_envvar", ""),
        password_envvar=data.get("password_envvar", ""),
        api_version=data.get("api_version", 1),
        aliases=data.get("aliases", ()),
        login_config=login_config,
        token_config=token_config,
        source_filepath=filepath,
    )

    return YAMLPluginBundle(config=config, commands=commands, headers=headers)


def discover_yaml_plugins() -> YAMLDiscoveryResult:
    """Discover all YAML plugins in the config directory.

    Looks for *.yaml and *.yml files in ~/.config/graftpunk/plugins/

    Supports partial success: valid plugins are returned even if some files
    fail to load. Check result.has_errors to see if any failures occurred.

    Returns:
        YAMLDiscoveryResult containing loaded plugins and any errors.
    """
    settings = get_settings()
    plugins_dir = settings.config_dir / "plugins"

    if not plugins_dir.exists():
        LOG.debug("yaml_plugins_dir_not_found", path=str(plugins_dir))
        return YAMLDiscoveryResult()

    result = YAMLDiscoveryResult()

    # Support both .yaml and .yml extensions
    yaml_files = list(plugins_dir.glob("*.yaml")) + list(plugins_dir.glob("*.yml"))

    for yaml_file in yaml_files:
        try:
            bundle = parse_yaml_plugin(yaml_file)
            result.plugins.append(bundle)
            LOG.info(
                "yaml_plugin_loaded",
                site_name=bundle.config.site_name,
                path=str(yaml_file),
            )
        except (PluginError, yaml.YAMLError, ValueError, TypeError) as exc:
            LOG.warning("yaml_plugin_load_failed", path=str(yaml_file), error=str(exc))
            result.errors.append(YAMLDiscoveryError(filepath=yaml_file, error=str(exc)))

    return result
