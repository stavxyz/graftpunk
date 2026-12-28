"""A plugin's login fields, their variables, and which credentials are known.

Modules that never run a login need these rules, so importing this one loads
neither the command layer nor the login engine.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from graftpunk import workstation_env
from graftpunk.logging import get_logger
from graftpunk.plugins.cli_plugin import CLIPluginProtocol, LoginConfig
from graftpunk.session_migration import plugin_secret_field

LOG = get_logger(__name__)

# Field-name keywords that mark a credential as secret. Shared policy:
# make_login_body masks prompts with it, and gp config's set guardrail
# (cli/config_commands.py) warns on literal values for such names.
SECRET_KEYWORDS = frozenset({"password", "secret", "token", "key"})


def login_method(plugin: CLIPluginProtocol) -> Callable[..., Any] | None:
    """Return the plugin's user-defined ``login()`` method, or None.

    A plugin's 'login' attribute counts only when it is callable and NOT
    decorated with @command (i.e., not already exposed as a CLI command).
    After the login_config rename, 'login' on a plugin is only ever a method.
    """
    login_attr = getattr(plugin, "login", None)
    if not callable(login_attr) or hasattr(login_attr, "_command_meta"):
        return None
    return login_attr


def has_login_method(plugin: CLIPluginProtocol) -> bool:
    """Check if plugin has a login method that's not a CLI command."""
    return login_method(plugin) is not None


def legacy_secret_field_of(plugin: CLIPluginProtocol) -> str | None:
    """The secret field graftpunk 1.24.0 named *plugin*'s sessions after, if any (#293).

    Worked out from the login field names (:func:`resolve_login_fields`).
    None when 1.24.0 labelled them from an identifier field, or from none.
    """
    return plugin_secret_field(resolve_login_fields(plugin), SECRET_KEYWORDS)


def resolve_login_fields(plugin: CLIPluginProtocol) -> dict[str, str]:
    """Return the login credential fields for a plugin.

    Aggregates fields from all steps in the ``login_config``. Returns a dict
    mapping credential names to CSS selectors. If no login_config exists or
    no fields are defined, defaults to ``{"username": "", "password": ""}``
    with empty selector values (credential names only for prompting).

    Args:
        plugin: Plugin instance to inspect.

    Returns:
        Dictionary mapping credential field names to CSS selectors
        (or empty strings if using default fields).
    """
    login_cfg = getattr(plugin, "login_config", None)
    if isinstance(login_cfg, LoginConfig) and login_cfg.steps:
        all_fields = {k: v for step in login_cfg.steps for k, v in step.fields.items()}
        if all_fields:
            return all_fields
    LOG.info(
        "login_fields_default_assumed",
        plugin=plugin.site_name,
        hint="No login fields configured. Defaulting to username/password.",
    )
    return {"username": "", "password": ""}


def credential_envvar(plugin: CLIPluginProtocol, field_name: str) -> str:
    """The environment variable a login credential field is read from.

    ``username_envvar`` / ``password_envvar`` on the plugin name their own
    variable; every other field (and those two when unset) is
    ``{SITE_PREFIX}_{FIELD}``.
    """
    overrides = {
        "username": getattr(plugin, "username_envvar", ""),
        "password": getattr(plugin, "password_envvar", ""),
    }
    override = overrides.get(field_name)
    if override:
        return override
    site_prefix = plugin.site_name.upper().replace("-", "_").replace(" ", "_")
    return f"{site_prefix}_{field_name.upper()}"


def known_credentials(plugin: CLIPluginProtocol) -> dict[str, str]:
    """The plugin's login credentials gp can read without running anything.

    For each login field (:func:`resolve_login_fields`), the value its
    environment variable holds, else the workstation env file's static value
    for that name; a field with neither is left out. A ``$(...)`` command
    value is not run: outside a login it could ask for a password or a
    biometric approval, so a credential kept that way is not known here. Used
    to scrub a plugin command's observe run as a login run is scrubbed
    (:meth:`graftpunk.observe.run.Redaction.from_credentials`).
    """
    env_file = workstation_env.load()
    values: dict[str, str] = {}
    for field_name in resolve_login_fields(plugin):
        name = credential_envvar(plugin, field_name)
        value = os.environ.get(name)
        if not value:
            entry = env_file.get(name)
            if entry is not None and entry.kind == workstation_env.STATIC:
                value = entry.raw_value
        if value:
            values[field_name] = value
    return values
