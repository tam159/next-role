"""Unit tests for the AuthFilter→SQL translation (`server.core_server.convert`).

These protos are what the API's ops layer ships after running the custom-auth
handlers; the core must turn them into parameterized predicates without ever
interpolating a key or value into SQL. Filter values arrive as JSON text.
"""

from psycopg.types.json import Jsonb

from server.core_server.convert import auth_filter_sql
from server.grpc_common.proto import core_api_pb2 as pb


def _eq(key: str, match_json: str) -> pb.AuthFilter:
    f = pb.AuthFilter()
    f.eq.CopyFrom(pb.EqAuthFilter(key=key, match=match_json))
    return f


def _contains(key: str, matches: list[str]) -> pb.AuthFilter:
    f = pb.AuthFilter()
    f.contains.CopyFrom(pb.ContainsAuthFilter(key=key, matches=matches))
    return f


def _objs(params: list) -> list:
    return [p.obj if isinstance(p, Jsonb) else p for p in params]


def test_no_filters_is_a_true_predicate() -> None:
    assert auth_filter_sql([]) == ("(1=1)", [])


def test_eq_decodes_json_text_match() -> None:
    sql, params = auth_filter_sql([_eq("owner", '"alice"')])
    assert sql == "((metadata @> %s))"
    # The decoded value, not the quoted JSON text: {"owner": "\"alice\""} matches nothing.
    assert _objs(params) == [{"owner": "alice"}]


def test_eq_keeps_json_scalar_types() -> None:
    _, params = auth_filter_sql([_eq("tier", "3"), _eq("active", "true")])
    assert _objs(params) == [{"tier": 3}, {"active": True}]


def test_eq_non_json_match_binds_raw_text() -> None:
    _, params = auth_filter_sql([_eq("owner", "alice")])
    assert _objs(params) == [{"owner": "alice"}]


def test_contains_requires_all_matches() -> None:
    sql, params = auth_filter_sql([_contains("teams", ['"a"', '"b"'])])
    assert sql == "((metadata -> %s @> %s))"
    assert _objs(params) == ["teams", ["a", "b"]]


def test_multiple_filters_are_anded() -> None:
    sql, params = auth_filter_sql([_eq("owner", '"u1"'), _eq("org", '"o1"')])
    assert sql == "((metadata @> %s) AND (metadata @> %s))"
    assert _objs(params) == [{"owner": "u1"}, {"org": "o1"}]


def test_or_and_nesting() -> None:
    either = pb.AuthFilter()
    either.or_filter.filters.extend([_eq("owner", '"u1"'), _eq("shared", "true")])
    both = pb.AuthFilter()
    both.and_filter.filters.extend([either, _eq("org", '"o1"')])
    sql, params = auth_filter_sql([both])
    assert sql == "((((metadata @> %s) OR (metadata @> %s)) AND (metadata @> %s)))"
    assert _objs(params) == [{"owner": "u1"}, {"shared": True}, {"org": "o1"}]


def test_column_qualification_is_used_verbatim() -> None:
    sql, _ = auth_filter_sql([_eq("owner", '"u1"')], "thread.metadata")
    assert sql == "((thread.metadata @> %s))"


def test_hostile_key_and_value_never_reach_sql_text() -> None:
    hostile = "x'); DROP TABLE thread; --"
    sql, params = auth_filter_sql(
        [_eq(hostile, f'"{hostile}"'), _contains(hostile, [f'"{hostile}"'])],
    )
    assert "DROP" not in sql
    assert sql.count("%s") == len(params)
    assert _objs(params) == [{hostile: hostile}, hostile, [hostile]]
