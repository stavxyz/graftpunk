"""A value that is wholly ``$(...)``: recognizing it and running it."""

import pytest

from graftpunk.command_values import command_in, run_command


@pytest.mark.parametrize(
    ("text", "inner"),
    [
        ("$(op read x)", "op read x"),
        ("$(a)$(b)", "a)$(b"),
        ("$(a\nb)", "a\nb"),
        ("pre$(a)", None),
        (" $(a)", None),
        ("$(a)\n", None),
        ("", None),
        ("'$(a)'", None),
    ],
)
def test_command_in(text, inner):
    assert command_in(text) == inner


def test_run_command_drops_one_trailing_newline():
    assert run_command("printf 'a\\n\\n'").value == "a\n"


def test_run_command_reports_a_failure():
    result = run_command("echo why >&2; exit 9")
    assert (result.value, result.returncode, result.stderr) == (None, 9, "why")


def test_repr_holds_no_output():
    assert "s3cret" not in repr(run_command("echo s3cret; echo s3cret >&2"))
