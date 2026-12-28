"""Tests for YAML plugin loader."""

import re
from pathlib import Path

import pytest

from graftpunk.exceptions import PluginError
from graftpunk.plugins.yaml_loader import (
    discover_yaml_plugins,
    expand_env_vars,
    parse_yaml_plugin,
    validate_yaml_schema,
)


class TestExpandEnvVars:
    """Tests for environment variable expansion."""

    def test_expand_single_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test expanding a single environment variable."""
        monkeypatch.setenv("MY_TOKEN", "secret123")
        result = expand_env_vars("Bearer ${MY_TOKEN}")
        assert result == "Bearer secret123"

    def test_expand_multiple_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test expanding multiple environment variables."""
        monkeypatch.setenv("USER_NAME", "alice")
        monkeypatch.setenv("HOST_NAME", "example.com")
        result = expand_env_vars("${USER_NAME}@${HOST_NAME}")
        assert result == "alice@example.com"

    def test_missing_var_raises(self) -> None:
        """Test that missing env var raises PluginError."""
        with pytest.raises(PluginError, match="MISSING_VAR_12345 is not set"):
            expand_env_vars("${MISSING_VAR_12345}")

    def test_no_vars_unchanged(self) -> None:
        """Test that strings without variables are unchanged."""
        result = expand_env_vars("no variables here")
        assert result == "no variables here"

    def test_empty_string(self) -> None:
        """Test that empty string returns empty string."""
        result = expand_env_vars("")
        assert result == ""

    def test_partial_pattern_not_expanded(self) -> None:
        """Test that partial patterns like $VAR are not expanded."""
        result = expand_env_vars("$NOT_A_PATTERN")
        assert result == "$NOT_A_PATTERN"


class TestExpandEnvVarsWorkstationFile:
    """Tests for environment variable expansion through workstation env file."""

    @pytest.fixture(autouse=True)
    def _fresh(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Invalidate workstation env cache before and after each test."""
        from graftpunk import workstation_env

        monkeypatch.setenv("GRAFTPUNK_CONFIG_DIR", str(tmp_path))
        workstation_env._invalidate_cache()
        self.tmp_path = tmp_path
        yield
        workstation_env._invalidate_cache()

    def test_resolves_from_workstation_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test expanding variable from workstation env file."""
        from graftpunk.plugins.yaml_loader import expand_env_vars

        (self.tmp_path / "env").write_text("API_KEY=file-key\n")
        monkeypatch.delenv("API_KEY", raising=False)
        assert expand_env_vars("Bearer ${API_KEY}") == "Bearer file-key"

    def test_env_still_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that environment variable takes precedence over file."""
        from graftpunk.plugins.yaml_loader import expand_env_vars

        (self.tmp_path / "env").write_text("API_KEY=file-key\n")
        monkeypatch.setenv("API_KEY", "env-key")
        assert expand_env_vars("${API_KEY}") == "env-key"

    def test_empty_env_falls_through_to_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that empty-string env counts as a miss and falls through to file.

        Unified semantics with the credential chain (spec § point (c)):
        empty-string env counts as a miss.
        """
        from graftpunk.plugins.yaml_loader import expand_env_vars

        (self.tmp_path / "env").write_text("API_KEY=file-key\n")
        monkeypatch.setenv("API_KEY", "")
        assert expand_env_vars("${API_KEY}") == "file-key"

    def test_both_missing_raises_plugin_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that missing from both env and file raises PluginError."""
        from graftpunk.plugins.yaml_loader import expand_env_vars

        monkeypatch.delenv("TOTALLY_MISSING", raising=False)
        with pytest.raises(PluginError, match="TOTALLY_MISSING"):
            expand_env_vars("${TOTALLY_MISSING}")

    def test_empty_static_in_file_raises_plugin_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty static (`K=`) in the file counts as a miss, not a hit of "".

        Without the fix, this would silently render "Bearer " instead of
        raising -- an opaque 401 downstream rather than a clear error.
        """
        from graftpunk.plugins.yaml_loader import expand_env_vars

        (self.tmp_path / "env").write_text("EMPTY_KEY=\n")
        monkeypatch.delenv("EMPTY_KEY", raising=False)
        with pytest.raises(PluginError, match="EMPTY_KEY"):
            expand_env_vars("Bearer ${EMPTY_KEY}")


class TestValidateYamlSchema:
    """Tests for YAML schema validation."""

    def test_missing_site_name_passes_validation(self) -> None:
        """Test that missing site_name passes schema validation.

        site_name inference is handled by build_plugin_config, not validate_yaml_schema.
        """
        data: dict[str, object] = {"commands": {"test": {"url": "/test"}}}
        # Should not raise -- site_name check is deferred to build_plugin_config
        validate_yaml_schema(data, Path("test.yaml"))

    def test_empty_site_name(self) -> None:
        """Test that empty site_name raises error."""
        data: dict[str, object] = {"site_name": "", "commands": {"test": {"url": "/test"}}}
        with pytest.raises(PluginError, match="must be a non-empty string"):
            validate_yaml_schema(data, Path("test.yaml"))

    def test_missing_commands(self) -> None:
        """Test that missing commands raises error."""
        data: dict[str, object] = {"site_name": "test"}
        with pytest.raises(PluginError, match="has no commands defined"):
            validate_yaml_schema(data, Path("test.yaml"))

    def test_empty_commands(self) -> None:
        """Test that empty commands dict raises error."""
        data: dict[str, object] = {"site_name": "test", "commands": {}}
        with pytest.raises(PluginError, match="has no commands defined"):
            validate_yaml_schema(data, Path("test.yaml"))

    def test_missing_url_in_command(self) -> None:
        """Test that command without url raises error."""
        data: dict[str, object] = {
            "site_name": "test",
            "commands": {"test": {"method": "GET"}},
        }
        with pytest.raises(PluginError, match="missing 'url' field"):
            validate_yaml_schema(data, Path("test.yaml"))

    def test_invalid_method(self) -> None:
        """Test that invalid HTTP method raises error."""
        data: dict[str, object] = {
            "site_name": "test",
            "commands": {"test": {"url": "/test", "method": "INVALID"}},
        }
        with pytest.raises(PluginError, match="invalid method"):
            validate_yaml_schema(data, Path("test.yaml"))

    def test_valid_schema_minimal(self) -> None:
        """Test that minimal valid schema passes."""
        data: dict[str, object] = {"site_name": "test", "commands": {"test": {"url": "/test"}}}
        # Should not raise
        validate_yaml_schema(data, Path("test.yaml"))

    def test_valid_schema_full(self) -> None:
        """Test that full valid schema passes."""
        data: dict[str, object] = {
            "site_name": "test",
            "session_name": "test_session",
            "help": "Test plugin",
            "base_url": "https://api.example.com",
            "headers": {"Authorization": "Bearer token"},
            "commands": {
                "list": {
                    "help": "List items",
                    "method": "GET",
                    "url": "/items",
                    "jmespath": "data",
                },
                "get": {
                    "help": "Get item",
                    "method": "GET",
                    "url": "/items/{id}",
                    "params": [{"name": "id", "type": "int", "required": True, "is_option": False}],
                },
            },
        }
        # Should not raise
        validate_yaml_schema(data, Path("test.yaml"))

    def test_param_without_name(self) -> None:
        """Test that param without name raises error."""
        data: dict[str, object] = {
            "site_name": "test",
            "commands": {"test": {"url": "/test", "params": [{"type": "str"}]}},
        }
        with pytest.raises(PluginError, match="missing 'name' field"):
            validate_yaml_schema(data, Path("test.yaml"))

    def test_invalid_param_type(self) -> None:
        """Test that invalid param type raises error."""
        data: dict[str, object] = {
            "site_name": "test",
            "commands": {"test": {"url": "/test", "params": [{"name": "x", "type": "invalid"}]}},
        }
        with pytest.raises(PluginError, match="invalid type"):
            validate_yaml_schema(data, Path("test.yaml"))


class TestParseYamlPlugin:
    """Tests for parsing YAML plugin files."""

    def test_parse_minimal_plugin(self, tmp_path: Path) -> None:
        """Test parsing a minimal YAML plugin."""
        yaml_content = """
site_name: httpbin
commands:
  ip:
    url: "/ip"
"""
        yaml_file = tmp_path / "httpbin.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.site_name == "httpbin"
        assert config.session_name == "httpbin"  # defaults to site_name
        assert config.help_text == "Commands for httpbin"
        assert config.base_url == ""
        assert headers == {}
        assert len(commands) == 1
        assert commands[0].name == "ip"
        assert commands[0].url == "/ip"
        assert commands[0].method == "GET"  # default
        assert commands[0].jmespath is None

    def test_parse_plugin_infers_site_name_from_filename(self, tmp_path: Path) -> None:
        """Test that site_name is inferred from filename when not specified."""
        yaml_content = """
commands:
  ip:
    url: "/ip"
"""
        yaml_file = tmp_path / "httpbin.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.site_name == "httpbin"
        assert config.session_name == "httpbin"

    def test_parse_full_plugin(self, tmp_path: Path) -> None:
        """Test parsing a full YAML plugin with all options."""
        yaml_content = """
site_name: myapi
session_name: custom_session
help: "My API commands"
base_url: "https://api.example.com"
headers:
  Authorization: "Bearer token"
  X-Custom: "value"
commands:
  users:
    help: "List users"
    method: GET
    url: "/users"
    jmespath: "data"
  user:
    help: "Get user by ID"
    method: GET
    url: "/users/{id}"
    params:
      - name: id
        type: int
        required: true
        help: "User ID"
        is_option: false
  create:
    help: "Create user"
    method: POST
    url: "/users"
"""
        yaml_file = tmp_path / "myapi.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.site_name == "myapi"
        assert config.session_name == "custom_session"
        assert config.help_text == "My API commands"
        assert config.base_url == "https://api.example.com"
        assert headers == {"Authorization": "Bearer token", "X-Custom": "value"}
        assert len(commands) == 3

        # Check user command with params
        user_cmd = next(c for c in commands if c.name == "user")
        assert user_cmd.method == "GET"
        assert user_cmd.url == "/users/{id}"
        assert len(user_cmd.params) == 1
        assert user_cmd.params[0].name == "id"
        assert user_cmd.params[0].type == "int"
        assert user_cmd.params[0].required is True
        assert user_cmd.params[0].is_option is False

        # Check create command
        create_cmd = next(c for c in commands if c.name == "create")
        assert create_cmd.method == "POST"

    def test_parse_empty_session_name_defaults_to_site_name(self, tmp_path: Path) -> None:
        """Test that empty session_name defaults to site_name."""
        yaml_content = """
site_name: httpbin
session_name: ""
commands:
  ip:
    url: "/ip"
"""
        yaml_file = tmp_path / "httpbin.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.site_name == "httpbin"
        assert config.session_name == "httpbin"  # defaults to site_name
        assert config.requires_session is True

    def test_parse_requires_session_false(self, tmp_path: Path) -> None:
        """Test that requires_session: false opts out of session loading."""
        yaml_content = """
site_name: httpbin
requires_session: false
commands:
  ip:
    url: "/ip"
"""
        yaml_file = tmp_path / "httpbin.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.site_name == "httpbin"
        assert config.session_name == "httpbin"  # still defaults
        assert config.requires_session is False

    def test_parse_invalid_yaml(self, tmp_path: Path) -> None:
        """Test that invalid YAML raises PluginError."""
        yaml_file = tmp_path / "invalid.yaml"
        yaml_file.write_text("this: is: not: valid: yaml:")

        with pytest.raises(PluginError, match="Invalid YAML"):
            parse_yaml_plugin(yaml_file)

    def test_parse_empty_file(self, tmp_path: Path) -> None:
        """Test that empty file raises PluginError."""
        yaml_file = tmp_path / "empty.yaml"
        yaml_file.write_text("")

        with pytest.raises(PluginError, match="is empty"):
            parse_yaml_plugin(yaml_file)

    def test_parse_nonexistent_file(self, tmp_path: Path) -> None:
        """Test that nonexistent file raises PluginError."""
        yaml_file = tmp_path / "nonexistent.yaml"

        with pytest.raises(PluginError, match="Cannot read"):
            parse_yaml_plugin(yaml_file)


class TestDiscoverYamlPlugins:
    """Tests for YAML plugin discovery."""

    def test_discover_no_plugins_dir(self, isolated_config: Path) -> None:
        """Test discovery when plugins directory doesn't exist."""
        result = discover_yaml_plugins()
        assert result.plugins == []
        assert result.errors == []

    def test_discover_empty_plugins_dir(self, isolated_config: Path) -> None:
        """Test discovery with empty plugins directory."""
        plugins_dir = isolated_config / "plugins"
        plugins_dir.mkdir()

        result = discover_yaml_plugins()
        assert result.plugins == []
        assert result.errors == []

    def test_discover_single_plugin(self, isolated_config: Path) -> None:
        """Test discovering a single YAML plugin."""
        plugins_dir = isolated_config / "plugins"
        plugins_dir.mkdir()

        yaml_content = """
site_name: testplugin
commands:
  test:
    url: "/test"
"""
        (plugins_dir / "test.yaml").write_text(yaml_content)

        result = discover_yaml_plugins()
        assert len(result.plugins) == 1
        assert result.plugins[0][0].site_name == "testplugin"
        assert result.errors == []

    def test_discover_multiple_plugins(self, isolated_config: Path) -> None:
        """Test discovering multiple YAML plugins."""
        plugins_dir = isolated_config / "plugins"
        plugins_dir.mkdir()

        (plugins_dir / "plugin1.yaml").write_text(
            "site_name: plugin1\ncommands:\n  cmd:\n    url: /a"
        )
        (plugins_dir / "plugin2.yaml").write_text(
            "site_name: plugin2\ncommands:\n  cmd:\n    url: /b"
        )
        (plugins_dir / "plugin3.yml").write_text(
            "site_name: plugin3\ncommands:\n  cmd:\n    url: /c"
        )

        result = discover_yaml_plugins()
        assert len(result.plugins) == 3
        site_names = {p[0].site_name for p in result.plugins}
        assert site_names == {"plugin1", "plugin2", "plugin3"}
        assert result.errors == []

    def test_discover_skips_invalid_plugins(self, isolated_config: Path) -> None:
        """Test that invalid plugins are skipped and error is recorded."""
        plugins_dir = isolated_config / "plugins"
        plugins_dir.mkdir()

        # Valid plugin
        (plugins_dir / "valid.yaml").write_text("site_name: valid\ncommands:\n  cmd:\n    url: /a")
        # Invalid plugin (missing commands)
        (plugins_dir / "invalid.yaml").write_text("site_name: invalid")

        result = discover_yaml_plugins()
        # Only valid plugin should be loaded
        assert len(result.plugins) == 1
        assert result.plugins[0][0].site_name == "valid"
        # Error should be recorded for invalid plugin
        assert result.has_errors
        assert len(result.errors) == 1
        assert "invalid.yaml" in str(result.errors[0].filepath)


class TestYAMLLoginBlock:
    """Tests for YAML login block parsing with steps."""

    def test_parse_login_block_with_single_step(self, isolated_config: Path) -> None:
        """Test parsing a YAML plugin with login block containing one step."""
        yaml_content = """
site_name: hn
session_name: hackernews
base_url: "https://news.ycombinator.com"
backend: nodriver

login:
  url: /login
  failure: "Bad login."
  steps:
    - fields:
        username: "input[name='acct']"
        password: "input[name='pw']"
      submit: "input[value='login']"

commands:
  front:
    help: "Get front page"
    url: "/news"
"""
        plugins_dir = isolated_config / "plugins"
        plugins_dir.mkdir(exist_ok=True)
        yaml_file = plugins_dir / "hn.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.login_config is not None
        assert config.login_config.url == "/login"
        assert len(config.login_config.steps) == 1
        step = config.login_config.steps[0]
        assert step.fields == {
            "username": "input[name='acct']",
            "password": "input[name='pw']",
        }
        assert step.submit == "input[value='login']"
        assert config.login_config.failure == "Bad login."
        assert config.login_config.success == ""
        assert config.backend == "nodriver"

    def test_parse_no_login_block(self, isolated_config: Path) -> None:
        """Test parsing YAML without login block."""
        yaml_content = """
site_name: simple
commands:
  ping:
    url: "/ping"
"""
        plugins_dir = isolated_config / "plugins"
        plugins_dir.mkdir(exist_ok=True)
        yaml_file = plugins_dir / "simple.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert config.login_config is None
        assert config.backend == "selenium"  # default

    def test_parse_multi_step_login(self, tmp_path: Path) -> None:
        """Test parsing a multi-step login configuration."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  wait_for: "#login-form"
  failure: "Invalid credentials"
  success: "Welcome"
  steps:
    - fields:
        username: "input#signInName"
      submit: "button#next"
    - wait_for: "#password-section"
      fields:
        password: "input#password"
      submit: "button#next"
      delay: 0.5
commands:
  cmd:
    url: "/api"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.login_config is not None
        assert config.login_config.url == "/login"
        assert config.login_config.wait_for == "#login-form"
        assert config.login_config.failure == "Invalid credentials"
        assert config.login_config.success == "Welcome"
        assert len(config.login_config.steps) == 2

        # First step: username only
        step1 = config.login_config.steps[0]
        assert step1.fields == {"username": "input#signInName"}
        assert step1.submit == "button#next"
        assert step1.wait_for == ""
        assert step1.delay == 0.0

        # Second step: password with wait_for and delay
        step2 = config.login_config.steps[1]
        assert step2.fields == {"password": "input#password"}
        assert step2.submit == "button#next"
        assert step2.wait_for == "#password-section"
        assert step2.delay == 0.5

    def test_login_with_success_selector(self, tmp_path: Path) -> None:
        """Login block with success selector is parsed correctly."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  failure: "Invalid credentials"
  success: ".dashboard"
  steps:
    - fields:
        username: "input#email"
        password: "input#pass"
      submit: "button[type=submit]"
commands:
  search:
    url: "/api/search"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert config.login_config is not None
        assert config.login_config.url == "/login"
        assert config.login_config.failure == "Invalid credentials"
        assert config.login_config.success == ".dashboard"
        assert len(config.login_config.steps) == 1
        step = config.login_config.steps[0]
        assert step.fields == {"username": "input#email", "password": "input#pass"}
        assert step.submit == "button[type=submit]"

    def test_login_missing_steps_raises_error(self, tmp_path: Path) -> None:
        """Login block without steps raises PluginError."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
commands:
  cmd:
    url: "/api"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        with pytest.raises(PluginError, match="missing required 'steps' field"):
            parse_yaml_plugin(yaml_file)

    def test_login_empty_steps_raises_error(self, tmp_path: Path) -> None:
        """Login block with empty steps list raises PluginError."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  steps: []
commands:
  cmd:
    url: "/api"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        with pytest.raises(PluginError, match="must contain at least one step"):
            parse_yaml_plugin(yaml_file)

    def test_login_step_with_only_submit(self, tmp_path: Path) -> None:
        """Login step with only submit action (no fields) is valid."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  steps:
    - submit: "button#accept-terms"
    - fields:
        username: "#user"
        password: "#pass"
      submit: "#login"
commands:
  cmd:
    url: "/api"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert config.login_config is not None
        assert len(config.login_config.steps) == 2
        assert config.login_config.steps[0].submit == "button#accept-terms"
        assert config.login_config.steps[0].fields == {}

    def test_login_step_invalid_raises_error(self, tmp_path: Path) -> None:
        """Invalid login step (no fields and no submit) raises PluginError."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  steps:
    - wait_for: "#form"
commands:
  cmd:
    url: "/api"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        with pytest.raises(PluginError, match="step #1 is invalid"):
            parse_yaml_plugin(yaml_file)

    def test_login_step_non_dict_raises_error(self, tmp_path: Path) -> None:
        """Login step that is not a dict raises PluginError."""
        yaml_content = """
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  steps:
    - "click #btn"
commands:
  cmd:
    url: "/api"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        with pytest.raises(PluginError, match="step #1 must be a mapping"):
            parse_yaml_plugin(yaml_file)


class TestYAMLLoginSettlePoll:
    """The login block's success_url, timeout, and settle keys."""

    @staticmethod
    def _write(tmp_path: Path, login_keys: str) -> Path:
        yaml_content = f"""
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
{login_keys}  steps:
    - fields:
        username: "input#email"
        password: "input#pass"
      submit: "button[type=submit]"
commands:
  search:
    url: "/api/search"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        return yaml_file

    def test_keys_are_parsed(self, tmp_path: Path) -> None:
        """success_url, timeout, settle, and bot_check reach the LoginConfig."""
        yaml_file = self._write(
            tmp_path,
            '  success_url: "*/dashboard*"\n  timeout: 45\n  settle: 2.5\n'
            '  bot_check: "One more check"\n',
        )
        config, _commands, _headers = parse_yaml_plugin(yaml_file)
        assert config.login_config is not None
        assert config.login_config.success_url == "*/dashboard*"
        assert config.login_config.timeout == 45.0
        assert config.login_config.settle == 2.5
        assert config.login_config.bot_check == "One more check"

    def test_defaults_when_absent(self, tmp_path: Path) -> None:
        """A login block without the three keys keeps the dataclass defaults."""
        config, _commands, _headers = parse_yaml_plugin(self._write(tmp_path, ""))
        assert config.login_config is not None
        assert config.login_config.success_url == ""
        assert config.login_config.timeout == 30.0
        assert config.login_config.settle == 1.0

    def test_non_numeric_timeout_names_the_key(self, tmp_path: Path) -> None:
        """A string timeout is a plugin error naming login.timeout, not a TypeError."""
        yaml_file = self._write(tmp_path, '  timeout: "soon"\n')
        with pytest.raises(PluginError, match=re.escape("login.timeout must be a number")):
            parse_yaml_plugin(yaml_file)

    def test_negative_settle_is_a_plugin_error(self, tmp_path: Path) -> None:
        """LoginConfig's own validation surfaces as a PluginError naming the file."""
        yaml_file = self._write(tmp_path, "  settle: -1\n")
        with pytest.raises(PluginError, match="settle must be non-negative"):
            parse_yaml_plugin(yaml_file)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("success_url", "7"),
            ("url", "42"),
            ("failure", "[a, b]"),
            ("success", "true"),
            ("wait_for", "3.5"),
            ("bot_check", "7"),
        ],
    )
    def test_a_non_string_text_key_names_the_file_and_the_key(
        self, tmp_path: Path, key: str, value: str
    ) -> None:
        """A number or a list where text belongs is a plugin error, not an AttributeError."""
        yaml_content = f"""
site_name: mysite
base_url: "https://example.com"
login:
  {key}: {value}
  steps:
    - fields:
        username: "input#email"
      submit: "button[type=submit]"
commands:
  search:
    url: "/api/search"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        with pytest.raises(PluginError, match=re.escape(f"login.{key} must be a string")):
            parse_yaml_plugin(yaml_file)

    @pytest.mark.parametrize(
        ("step", "message"),
        [
            (
                '    - fields:\n        username: "#user"\n      wait_for: 3.5\n',
                "step #1: 'wait_for' must be a string",
            ),
            ("    - submit: 42\n", "step #1: 'submit' must be a string"),
            ('    - submit: "#go"\n      delay: "soon"\n', "step #1: 'delay' must be a number"),
            ("    - fields: [username, password]\n", "step #1: 'fields' must be a mapping"),
            (
                "    - fields:\n        username: 7\n",
                "step #1: 'fields' must map credential names to CSS selectors",
            ),
        ],
    )
    def test_a_step_key_of_the_wrong_type_names_the_step_and_the_key(
        self, tmp_path: Path, step: str, message: str
    ) -> None:
        """A step key has the same hole the login block's own keys had."""
        yaml_content = f"""
site_name: mysite
base_url: "https://example.com"
login:
  url: "/login"
  steps:
{step}commands:
  search:
    url: "/api/search"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        with pytest.raises(PluginError, match=re.escape(message)):
            parse_yaml_plugin(yaml_file)


class TestYAMLResourceLimits:
    """Tests for resource limit fields on YAML commands."""

    def test_command_with_timeout(self, tmp_path: Path) -> None:
        """Test that timeout is parsed from YAML command definition."""
        yaml_content = """
site_name: test-site
base_url: "https://example.com"
commands:
  slow:
    url: "/api/slow"
    timeout: 30
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert commands[0].timeout == 30

    def test_command_with_all_limits(self, tmp_path: Path) -> None:
        """Test that all resource limit fields are parsed."""
        yaml_content = """
site_name: test-site
base_url: "https://example.com"
commands:
  limited:
    url: "/api/limited"
    timeout: 60
    max_retries: 3
    rate_limit: 2.0
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert commands[0].timeout == 60
        assert commands[0].max_retries == 3
        assert commands[0].rate_limit == 2.0

    def test_command_defaults_no_limits(self, tmp_path: Path) -> None:
        """Test that resource limits default correctly when not specified."""
        yaml_content = """
site_name: test-site
base_url: "https://example.com"
commands:
  basic:
    url: "/api/basic"
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert commands[0].timeout is None
        assert commands[0].max_retries == 0
        assert commands[0].rate_limit is None

    def test_mixed_commands_some_with_limits(self, tmp_path: Path) -> None:
        """Test that commands with and without limits coexist correctly."""
        yaml_content = """
site_name: test-site
base_url: "https://example.com"
commands:
  fast:
    url: "/api/fast"
  slow:
    url: "/api/slow"
    timeout: 120
    max_retries: 5
    rate_limit: 0.5
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)
        config, commands, headers = parse_yaml_plugin(yaml_file)

        fast_cmd = next(c for c in commands if c.name == "fast")
        assert fast_cmd.timeout is None
        assert fast_cmd.max_retries == 0
        assert fast_cmd.rate_limit is None

        slow_cmd = next(c for c in commands if c.name == "slow")
        assert slow_cmd.timeout == 120
        assert slow_cmd.max_retries == 5
        assert slow_cmd.rate_limit == 0.5


class TestYAMLTokenConfig:
    """Tests for YAML token config parsing."""

    def test_parse_tokens_from_yaml(self, tmp_path: Path) -> None:
        """tokens: block in YAML produces TokenConfig on PluginConfig."""
        yaml_content = """
site_name: testsite
base_url: https://example.com
commands:
  test:
    url: /api/test
    help: "Test command"
tokens:
  - name: X-CSRF-Token
    source: page
    pattern: 'csrf_token\\s*=\\s*"([^"]+)"'
    page_url: /
    cache_duration: 600
  - name: X-CSRFToken
    source: cookie
    cookie_name: csrftoken
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.token_config is not None
        assert len(config.token_config.tokens) == 2

        csrf_token = config.token_config.tokens[0]
        assert csrf_token.name == "X-CSRF-Token"
        assert csrf_token.source == "page"
        assert csrf_token.pattern == 'csrf_token\\s*=\\s*"([^"]+)"'
        assert csrf_token.page_url == "/"
        assert csrf_token.cache_duration == 600

        cookie_token = config.token_config.tokens[1]
        assert cookie_token.name == "X-CSRFToken"
        assert cookie_token.source == "cookie"
        assert cookie_token.cookie_name == "csrftoken"

    def test_parse_tokens_page_source(self, tmp_path: Path) -> None:
        """Token with source=page and pattern is parsed correctly."""
        yaml_content = """
site_name: testsite
base_url: https://example.com
commands:
  test:
    url: /api/test
tokens:
  - name: X-Token
    source: page
    pattern: 'token="([^"]+)"'
    page_url: /dashboard
    cache_duration: 120
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.token_config is not None
        token = config.token_config.tokens[0]
        assert token.name == "X-Token"
        assert token.source == "page"
        assert token.pattern == 'token="([^"]+)"'
        assert token.page_url == "/dashboard"
        assert token.cache_duration == 120

    def test_parse_tokens_cookie_source(self, tmp_path: Path) -> None:
        """Token with source=cookie and cookie_name is parsed correctly."""
        yaml_content = """
site_name: testsite
base_url: https://example.com
commands:
  test:
    url: /api/test
tokens:
  - name: X-CSRFToken
    source: cookie
    cookie_name: csrftoken
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert config.token_config is not None
        token = config.token_config.tokens[0]
        assert token.name == "X-CSRFToken"
        assert token.source == "cookie"
        assert token.cookie_name == "csrftoken"
        assert token.cache_duration == 300  # default

    def test_parse_tokens_invalid_not_list(self, tmp_path: Path) -> None:
        """tokens: as non-list raises PluginError."""
        yaml_content = """
site_name: testsite
base_url: https://example.com
commands:
  test:
    url: /api/test
tokens:
  name: X-Token
  source: page
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        with pytest.raises(PluginError, match="'tokens' must be a list"):
            parse_yaml_plugin(yaml_file)

    def test_parse_tokens_missing_name(self, tmp_path: Path) -> None:
        """Token without name field raises PluginError."""
        yaml_content = """
site_name: testsite
base_url: https://example.com
commands:
  test:
    url: /api/test
tokens:
  - source: cookie
    cookie_name: csrftoken
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        with pytest.raises(PluginError, match="missing required field"):
            parse_yaml_plugin(yaml_file)

    def test_no_tokens_block_is_none(self, tmp_path: Path) -> None:
        """No tokens: block means token_config is None."""
        yaml_content = """
site_name: testsite
base_url: https://example.com
commands:
  test:
    url: /api/test
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)
        assert config.token_config is None


class TestYAMLOutputConfig:
    """Tests for YAML output_config parsing."""

    def test_parse_output_config_none(self) -> None:
        """Test that None input returns None."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        assert _parse_output_config(None) is None

    def test_parse_output_config_simple_column_list(self) -> None:
        """Test parsing output_config with simple column list (shorthand)."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config(
            {"views": [{"name": "items", "path": "results.items", "columns": ["id", "name"]}]}
        )
        assert config is not None
        assert len(config.views) == 1
        assert config.views[0].name == "items"
        assert config.views[0].path == "results.items"
        assert config.views[0].columns is not None
        assert config.views[0].columns.mode == "include"
        assert config.views[0].columns.columns == ("id", "name")

    def test_parse_output_config_explicit_include_mode(self) -> None:
        """Test parsing output_config with explicit include mode."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config(
            {
                "views": [
                    {
                        "name": "items",
                        "columns": {"mode": "include", "columns": ["id", "name", "price"]},
                    }
                ]
            }
        )
        assert config is not None
        assert config.views[0].columns is not None
        assert config.views[0].columns.mode == "include"
        assert config.views[0].columns.columns == ("id", "name", "price")

    def test_parse_output_config_exclude_mode(self) -> None:
        """Test parsing output_config with exclude mode."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config(
            {
                "views": [
                    {
                        "name": "items",
                        "columns": {"mode": "exclude", "columns": ["description", "metadata"]},
                    }
                ]
            }
        )
        assert config is not None
        assert config.views[0].columns is not None
        assert config.views[0].columns.mode == "exclude"
        assert config.views[0].columns.columns == ("description", "metadata")

    def test_parse_output_config_default_view(self) -> None:
        """Test parsing output_config with default_view."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config(
            {
                "default_view": "summary",
                "views": [
                    {"name": "summary", "columns": ["id", "name"]},
                    {"name": "full", "columns": ["id", "name", "description"]},
                ],
            }
        )
        assert config is not None
        assert config.default_view == "summary"
        assert len(config.views) == 2

    def test_parse_output_config_view_with_title(self) -> None:
        """Test parsing output_config with view title."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config(
            {"views": [{"name": "items", "title": "Search Results", "columns": ["id", "name"]}]}
        )
        assert config is not None
        assert config.views[0].title == "Search Results"

    def test_parse_output_config_no_columns(self) -> None:
        """Test parsing output_config with view without columns."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config({"views": [{"name": "items", "path": "results"}]})
        assert config is not None
        assert config.views[0].columns is None

    def test_parse_output_config_empty_views(self) -> None:
        """Test parsing output_config with empty views list."""
        from graftpunk.plugins.yaml_loader import _parse_output_config

        config = _parse_output_config({"views": []})
        assert config is not None
        assert config.views == ()

    def test_yaml_command_with_output_config(self, tmp_path: Path) -> None:
        """Test that YAML command includes output_config in parsed result."""
        yaml_content = """
site_name: testsite
base_url: https://api.example.com
commands:
  search:
    url: /api/search
    output_config:
      views:
        - name: items
          path: results.items
          columns: [id, name, price]
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert len(commands) == 1
        cmd = commands[0]
        assert cmd.name == "search"
        assert cmd.output_config is not None
        assert len(cmd.output_config.views) == 1
        assert cmd.output_config.views[0].name == "items"
        assert cmd.output_config.views[0].path == "results.items"
        assert cmd.output_config.views[0].columns is not None
        assert cmd.output_config.views[0].columns.columns == ("id", "name", "price")

    def test_yaml_command_with_explicit_exclude_mode(self, tmp_path: Path) -> None:
        """Test YAML command with explicit exclude mode in output_config."""
        yaml_content = """
site_name: testsite
base_url: https://api.example.com
commands:
  list:
    url: /api/items
    output_config:
      views:
        - name: items
          columns:
            mode: exclude
            columns: [internal_id, metadata]
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert commands[0].output_config is not None
        assert commands[0].output_config.views[0].columns is not None
        assert commands[0].output_config.views[0].columns.mode == "exclude"
        assert commands[0].output_config.views[0].columns.columns == ("internal_id", "metadata")

    def test_yaml_command_without_output_config(self, tmp_path: Path) -> None:
        """Test that YAML command without output_config has None."""
        yaml_content = """
site_name: testsite
base_url: https://api.example.com
commands:
  ping:
    url: /api/ping
"""
        yaml_file = tmp_path / "test.yaml"
        yaml_file.write_text(yaml_content)

        config, commands, headers = parse_yaml_plugin(yaml_file)

        assert commands[0].output_config is None
