from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.jira.guard import (
    JqlRejected,
    is_readable,
    is_writable_project,
    quote_jql,
    scope_jql,
)

CFG: LockkeeperConfig = load_config(Path("lockkeeper.example.toml"))
S = (
    "project in (API, WEB) AND project not in (HR) "
    'AND (labels is EMPTY OR labels not in ("confidential"))'
)


def test_scope_plain() -> None:
    assert scope_jql("status = Open", CFG) == f"(status = Open) AND {S}"


def test_scope_keeps_order_by_last() -> None:
    got = scope_jql("status = Open ORDER BY updated DESC", CFG)
    assert got == f"(status = Open) AND {S} ORDER BY updated DESC"


def test_scope_empty_and_order_only() -> None:
    assert scope_jql("", CFG) == S
    assert scope_jql("ORDER BY created", CFG) == f"{S} ORDER BY created"


def test_quoted_paren_is_kept() -> None:
    assert scope_jql('summary ~ "a (b"', CFG).startswith('(summary ~ "a (b")')


@pytest.mark.parametrize(
    "jql",
    [
        "x = 1) OR (project = HR",
        'summary ~ "open',
        "status = Open ORDER BY a ORDER BY b",
        "(status = Open",
        "ORDER BY a) OR (project = HR",
        "ORDER BY a OR project = HR",
    ],
)
def test_rejected(jql: str) -> None:
    with pytest.raises(JqlRejected):
        scope_jql(jql, CFG)


def test_order_by_inside_string_is_not_the_clause() -> None:
    assert scope_jql('summary ~ "order by me"', CFG).endswith(S)


@given(st.text(alphabet="abc =~()\"'\\,ORDERBYorderby\n", max_size=40))
def test_scope_property(t: str) -> None:
    try:
        got = scope_jql(t, CFG)
    except JqlRejected:
        return
    assert got.endswith(S) or f"{S} ORDER BY " in got


def test_is_readable() -> None:
    assert is_readable("WEB", ["confidential"], CFG) is False
    assert is_readable("HR", [], CFG) is False
    assert is_readable("OPS", [], CFG) is False
    assert is_readable("WEB", ["ui"], CFG) is True


def test_is_writable_project() -> None:
    assert is_writable_project("WEB", CFG) is True
    assert is_writable_project("HR", CFG) is False
    assert is_writable_project("OPS", CFG) is False


def test_quote_jql() -> None:
    assert quote_jql('a"b\\c') == '"a\\"b\\\\c"'


def test_same_status_ignores_case() -> None:
    from lockkeeper.jira.guard import same_status

    assert same_status("Done", "DONE")
    assert not same_status("Done", "Closed")
