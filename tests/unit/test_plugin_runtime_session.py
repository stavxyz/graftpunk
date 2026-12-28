# tests/unit/test_plugin_runtime_session.py
"""The plugin-command path computes one operating name for load AND store (#151)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import call, patch

import pytest
import requests

from graftpunk.exceptions import SessionNotFoundError
from tests.unit.cli_harness import echo_loaded_session, strip_ansi
from tests.unit.cli_harness import invoke_plugin_app as _invoke


@pytest.fixture(autouse=True)
def _no_ambient_session(monkeypatch, tmp_path):  # noqa: ANN001, ANN201
    """No ambient pin from the developer's shell or a stray .gp-session.

    get_active_session() reads GRAFTPUNK_SESSION and a .gp-session file in the
    CWD (the repo root under pytest), either of which would steer these tests.
    """
    monkeypatch.delenv("GRAFTPUNK_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)


def _plugin():  # noqa: ANN202
    from graftpunk.plugins.cli_plugin import SitePlugin, command

    class ShopPlugin(SitePlugin):
        site_name = "fmtsite"
        base_url = "https://fmt.example.com"
        session_name = "myshop"
        requires_session = True
        saves_session = True

        @command(help="List items", saves_session=True)
        def items(self, ctx):  # noqa: ANN001, ANN202
            ctx._session_dirty = True
            return {"ok": True}

    return ShopPlugin()


class TestOperatingNameOnPluginPath:
    @patch("graftpunk.cli.plugin_runtime.update_session_cookies")
    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions", return_value=["myshop@alice"])
    def test_resolved_name_used_for_load_and_store(self, _ls, mock_load, mock_update) -> None:  # noqa: ANN001
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items"])
        assert result.exit_code == 0, result.output
        assert mock_load.call_args[0][0] == "myshop@alice"
        assert mock_update.call_args[0][1] == "myshop@alice"

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch(
        "graftpunk.cli.plugin_runtime.list_sessions",
        return_value=["myshop@alice", "myshop@bob"],
    )
    def test_session_flag_pins(self, _ls, mock_load) -> None:  # noqa: ANN001
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "myshop@bob"])
        assert result.exit_code == 0, result.output
        assert mock_load.call_args[0][0] == "myshop@bob"

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch(
        "graftpunk.cli.plugin_runtime.list_sessions",
        return_value=["myshop@alice", "myshop@bob"],
    )
    def test_ambiguous_refuses_with_candidates(self, _ls, mock_load) -> None:  # noqa: ANN001
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items"])
        assert result.exit_code != 0
        assert "myshop@alice" in result.output and "GRAFTPUNK_SESSION" in result.output

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions", return_value=["myshop@alice"])
    def test_env_var_pins(self, _ls, mock_load) -> None:  # noqa: ANN001
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items"], GRAFTPUNK_SESSION="myshop@alice")
        assert result.exit_code == 0, result.output
        assert mock_load.call_args[0][0] == "myshop@alice"

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions", return_value=["myshop@alice"])
    def test_foreign_base_env_var_does_not_steer(self, _ls, mock_load) -> None:  # noqa: ANN001
        """A GRAFTPUNK_SESSION for a different base is ignored (#151); the
        plugin resolves normally against its own cached sessions."""
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(
            _plugin(), ["fmtsite", "items"], GRAFTPUNK_SESSION="othersite@someone-else"
        )
        assert result.exit_code == 0, result.output
        # The name came out of the chain's resolution tier, which listed
        # already: the load is exact-only (#182).
        assert mock_load.call_args == call("myshop@alice", resolve=False)

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_session_flag_performs_no_listing(self, mock_list, mock_load) -> None:  # noqa: ANN001
        """A pin skips the resolution tier — a listing is a remote round-trip."""
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "myshop@bob"])
        assert result.exit_code == 0, result.output
        mock_list.assert_not_called()

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_labelled_session_flag_loads_exact_only(self, mock_list, mock_load) -> None:  # noqa: ANN001
        """A LABELLED pin is exact, so the loader is told not to resolve it.

        The bare-base fallback matches on the base, which a labelled miss can
        never reach: resolving one could only list uselessly (#181).
        """
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "myshop@bob"])
        assert result.exit_code == 0, result.output
        assert mock_load.call_args == call("myshop@bob", resolve=False)
        mock_list.assert_not_called()

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_matching_ambient_pin_performs_no_listing(self, mock_list, mock_load) -> None:  # noqa: ANN001
        mock_load.side_effect = echo_loaded_session()
        result = _invoke(_plugin(), ["fmtsite", "items"], GRAFTPUNK_SESSION="myshop@alice")
        assert result.exit_code == 0, result.output
        mock_list.assert_not_called()

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_traversal_pin_is_refused_before_storage(self, mock_list, mock_load) -> None:  # noqa: ANN001
        """A --session that cannot name a session never reaches storage."""
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "../../x"])
        assert result.exit_code != 0
        assert "Invalid session name" in result.output
        mock_load.assert_not_called()
        mock_list.assert_not_called()

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_wrong_charset_pin_is_refused(self, mock_list, mock_load) -> None:  # noqa: ANN001
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "MyShop@Alice"])
        assert result.exit_code != 0
        assert "Invalid session name" in result.output
        assert "[a-z0-9]" in result.output
        mock_load.assert_not_called()
        mock_list.assert_not_called()

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_garbage_ambient_pin_is_refused(self, mock_list, mock_load) -> None:  # noqa: ANN001
        """A garbage GRAFTPUNK_SESSION is a config error, surfaced loudly."""
        result = _invoke(_plugin(), ["fmtsite", "items"], GRAFTPUNK_SESSION="../../x")
        assert result.exit_code != 0
        assert "Invalid session name" in result.output
        mock_load.assert_not_called()
        mock_list.assert_not_called()

    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions", return_value=[])
    def test_not_found_names_the_operating_session(self, _ls, mock_load) -> None:  # noqa: ANN001
        """The not-found error names the flagged/computed operating session
        (myshop@wronglabel), not the plugin's bare base name (#151)."""
        mock_load.side_effect = SessionNotFoundError("Session not found")
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "myshop@wronglabel"])
        assert result.exit_code != 0
        assert "myshop@wronglabel" in result.output

    @patch("graftpunk.cli.plugin_runtime.update_session_cookies")
    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_bare_session_flag_resolves_at_load_and_stores_that_name(  # noqa: ANN201
        self,
        mock_list,  # noqa: ANN001
        mock_load,  # noqa: ANN001
        mock_update,  # noqa: ANN001
    ) -> None:
        """--session myshop names a BASE: the loader resolves it, and the slot
        it reports back is what the write-back keys off (#182)."""
        mock_load.return_value = (requests.Session(), "myshop@alice")
        result = _invoke(_plugin(), ["fmtsite", "items", "--session", "myshop"])
        assert result.exit_code == 0, result.output
        assert mock_load.call_args == call("myshop", resolve=True)
        assert mock_update.call_args[0][1] == "myshop@alice"
        mock_list.assert_not_called()  # the pin still skips the chain's listing

    @patch("graftpunk.cli.plugin_runtime.update_session_cookies")
    @patch("graftpunk.cli.plugin_runtime.load_session_for_api_resolved")
    @patch("graftpunk.cli.plugin_runtime.list_sessions")
    def test_bare_ambient_pin_resolves_at_load_and_stores_that_name(  # noqa: ANN201
        self,
        mock_list,  # noqa: ANN001
        mock_load,  # noqa: ANN001
        mock_update,  # noqa: ANN001
    ) -> None:
        """Same contract through the ambient tier: GRAFTPUNK_SESSION=myshop."""
        mock_load.return_value = (requests.Session(), "myshop@alice")
        result = _invoke(_plugin(), ["fmtsite", "items"], GRAFTPUNK_SESSION="myshop")
        assert result.exit_code == 0, result.output
        assert mock_load.call_args == call("myshop", resolve=True)
        assert mock_update.call_args[0][1] == "myshop@alice"
        mock_list.assert_not_called()


class TestAdviceForARejectedSession:
    """It names the account when a login with ``--as`` signs in to it again: a plain
    login takes the variables, which can be another account's."""

    HAS_IT = '[fmtsite.store2]\nusername = "bob"\npassword = "$(touch ran)"\n'

    @staticmethod
    def _said(how: str, name: str, accounts: str | None, config: Path) -> str:
        from graftpunk.exceptions import SessionInvalidatedError, SessionRejectedError
        from graftpunk.plugins.cli_plugin import SitePlugin, command
        from graftpunk.tokens import Token, TokenConfig

        class ShopPlugin(SitePlugin):
            site_name = "fmtsite"
            base_url = "https://fmt.example.com"
            session_name = "myshop"
            if how == "token":
                token_config = TokenConfig(tokens=(Token.from_cookie("xsrf", "X-XSRF"),))

            @command(help="List items", requires_session=True)
            def items(self, ctx):  # noqa: ANN001, ANN202
                if how == "rejected":
                    raise SessionRejectedError("fmtsite", "GET", "/items", 401)
                response = requests.Response()
                response.status_code = 401
                response.url = "https://fmt.example.com/items"
                response.request = requests.Request("GET", response.url).prepare()
                response.raise_for_status()

        if accounts is not None:
            path = config / "accounts.toml"
            path.write_text(accounts)
            path.chmod(0o600)
        plugin = ShopPlugin()
        with (
            patch("graftpunk.plugins.discover_all_plugins", return_value=(plugin,)),
            patch(
                "graftpunk.cli.plugin_runtime.load_session_for_api_resolved",
                side_effect=echo_loaded_session(),
            ),
            patch(
                "graftpunk.tokens.prepare_session", side_effect=SessionInvalidatedError("no cookie")
            ),
        ):
            result = _invoke(plugin, ["fmtsite", "items", "--session", name])
        assert result.exit_code == 1
        return " ".join(strip_ansi(result.output).split())

    @pytest.mark.parametrize("how", ["rejected", "http-error", "token"])
    @pytest.mark.parametrize(
        ("name", "accounts", "login"),
        [
            ("myshop@store2", HAS_IT, "gp fmtsite login --as store2"),
            ("myshop@store3", HAS_IT, "gp fmtsite login"),
            ("myshop", HAS_IT, "gp fmtsite login"),
            ("myshop@store2", None, "gp fmtsite login"),
            ("myshop@store2", "[broken", "gp fmtsite login"),
            ("other@store2", HAS_IT, "gp fmtsite login"),
        ],
        ids=["account", "no-such-account", "bare", "no-file", "broken-file", "another-base"],
    )
    def test_it_names_the_login_of_the_account(
        self, how: str, name: str, accounts: str | None, login: str, isolated_config: Path
    ) -> None:
        said = self._said(how, name, accounts, isolated_config)
        assert said.endswith(f"un: {login}")
        if how != "token":
            assert "The site rejected the cached session (401 on GET /items)." in said
        assert not Path("ran").exists()

    def test_an_error_while_looking_does_not_hide_the_rejection(
        self, isolated_config: Path
    ) -> None:
        with patch("graftpunk.accounts.has_account", side_effect=RuntimeError("odd")):
            said = self._said("rejected", "myshop@store2", self.HAS_IT, isolated_config)
        assert said.endswith("(401 on GET /items). Run: gp fmtsite login")
