from __future__ import annotations

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine

from app.core.database import get_db_connection
from app.core.migrations import upgrade_metastore
from app.core.query_service import QueryService


def test_reload_and_lists_read_only_the_required_snapshot(monkeypatch):
    upgrade_metastore()
    ids = [
        QueryService.save_query_configuration(
            None,
            {
                "route_path": f"/snapshot-{index}",
                "query_sql": "select :b, :A from rdb$database",
                "is_active": index != 2,
            },
            [{"name": "b"}, {"name": "a"}],
        )
        for index in range(3)
    ]
    queries: list[str] = []

    @contextmanager
    def tracked_connection():
        with get_db_connection() as conn:
            conn.set_trace_callback(queries.append)
            yield conn

    monkeypatch.setattr("app.core.query_service.get_db_connection", tracked_connection)
    active = QueryService.get_all_queries(active_only=True)
    assert [q["id"] for q in active if q["id"] in ids] == ids[:2]
    assert queries[0] == "BEGIN"
    assert len([sql for sql in queries if sql.startswith("SELECT")]) == 2
    for query in active:
        if query["id"] in ids:
            assert [p["name"] for p in query["parameters"]] == ["B", "A"]
            assert all(p["query_id"] == query["id"] for p in query["parameters"])

    queries.clear()
    summary = QueryService.get_all_queries(summary_only=True)
    assert len([sql for sql in queries if sql.startswith("SELECT")]) == 1
    assert all("query_sql" not in q and "parameters" not in q for q in summary)
    admin = QueryService.get_all_queries(include_sql=False)
    assert all("query_sql" not in q and "parameters" in q for q in admin)
    assert [q["id"] for q in admin if q["id"] in ids] == ids
    queries.clear()
    assert QueryService.get_query_by_path("/SNAPSHOT-0")["id"] == ids[0]
    assert queries.count("BEGIN") == 1
    assert QueryService.get_query_by_path("/snapshot-2") is None


def test_firebird_quote_and_comment_rules_are_shared_by_policy_detection_and_binding():
    sql = """
        SELECT :iD, :ID, q'{D'Ávila; drop :fake}', Q'!O'Brien :fake!',
            'it''s :fake', "Escaped"";:fake --", "ROWS"
        FROM items /* outer /* :ignored */ :ignored */ where ref=:Ref; -- :fake
    """
    assert QueryService.validate_query(sql)["valid"]
    detected = QueryService.detect_parameters("/items/{id}", sql)
    assert [(d["name"], d["source"]) for d in detected] == [("ID", "path"), ("REF", "query")]
    paged, params = QueryService.apply_query_options(
        sql, {"ID": 4, "REF": "bound value"}, {"limit": "7"}, 100
    )
    actual, values = QueryService._execution_bindings(paged, params)
    assert values == (4, 4, "bound value", 7)
    assert "SELECT ?, ?, q'{D'Ávila; drop :fake}'" in actual
    assert "where ref=? ROWS ? -- :fake" in actual
    assert "bound value" not in actual
    assert QueryService.detect_parameters("/", "select :ok, 'unfinished :ignore")[0]["name"] == "OK"


def test_real_driver_bind_positions_do_not_include_literal_or_comment(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr("app.core.query_service.get_firebird_engine", lambda: engine)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE sample (label TEXT, id INTEGER)")
        result = QueryService.execute_query(
            "insert into sample values (':literal', :iD) /* :ignored */ returning label, id;",
            {"ID": 9},
            method="POST",
        )
        assert result.rows == [{"label": ":literal", "id": 9}]
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM items WITH /* no locks */ LOCK",
        "SELECT * FROM items FOR UPDATE WITH LOCK SKIP LOCKED",
        "WITH c AS (SELECT id FROM items) INSERT INTO archive SELECT * FROM c",
        "SELECT * FROM items /* unclosed",
        "SELECT 'unterminated",
        'SELECT "unterminated',
        "SELECT q'{unterminated'",
        "SELECT :__f2a_row_limit FROM items",
        "SELECT * FROM items ROWS :LIMIT",
        "SELECT ? FROM items",
        "SELECT :1 FROM items",
        "SELECT :id FROM items; /* outer /* inner */ */ DELETE FROM items",
        "SELECT id FROM items -- end\r; DELETE FROM items",
        "SELECT id FROM items;;",
        "SELECT id FROM items\x00",
    ],
)
def test_policy_rejects_locking_or_ambiguous_sql(sql):
    assert QueryService.validate_query(sql)["valid"] is False


@pytest.mark.parametrize(
    "options",
    [
        {"order_by": "name\nDESC"},
        {"order_by": "x" * 64},
        {"order_by": "Key"},
        {"order_by": "a, "},
        {"order_by": ""},
        {"limit": "1_000"},
        {"limit": "１０"},
        {"limit": " 1"},
        {"limit": True},
        {"limit": 1.5},
        {"offset": ""},
        {"offset": "-1"},
        {"offset": str(2**63 - 1)},
    ],
)
def test_strict_query_options(options):
    with pytest.raises(ValueError):
        QueryService.apply_query_options("select id from items", {}, options, 100)


@pytest.mark.parametrize(
    "native",
    [
        "select t.id from items t ROWS 3;",
        "select t.id from items t OFFSET 4 ROWS FETCH NEXT 2 ROWS ONLY;",
    ],
)
def test_order_before_native_pagination(native):
    sql, params = QueryService.apply_query_options(
        native, {}, {"order_by": "t.id DESC"}, 25
    )
    assert " ".join(sql.split()) == native.replace("items t ", "items t ORDER BY t.id DESC ")
    assert params == {}


def test_pagination_ignores_quoted_nested_and_non_pagination_keywords():
    sql = (
        'select "FIRST", :rows from (select first 1 id from items) t '
        "order by id nulls first optimize for first rows; -- note"
    )
    paged, params = QueryService.apply_query_options(sql, {"ROWS": 7}, {"limit": 3.0}, 40)
    assert "ROWS :__f2a_row_limit optimize for first rows;" in paged
    assert params == {"ROWS": 7, "__f2a_row_limit": 3}
    with pytest.raises(ValueError, match="ORDER_BY"):
        QueryService.apply_query_options(sql, {}, {"order_by": "id"}, 40)
    with pytest.raises(ValueError, match="ORDER_BY"):
        QueryService.apply_query_options(
            "select id from a union all select id from b", {}, {"order_by": "id"}, 40
        )


@pytest.mark.parametrize(
    ("kind", "value"),
    [("integer", 2.9), ("integer", "2_0"), ("float", "NaN"), ("float", "1e500")],
)
def test_unsafe_numbers_do_not_reach_driver(kind, value):
    with pytest.raises(ValueError, match="Valor invalido"):
        QueryService.convert_value(value, kind)


@pytest.mark.parametrize("value", [None, ["nested"], {"nested": True}])
def test_required_parameter_must_be_a_non_null_scalar(value):
    definitions = [{"name": "V", "source": "body", "param_type": "string", "required": True}]
    with pytest.raises(ValueError):
        QueryService.bind_parameters(definitions, {"body": {"v": value}, "query": {}, "path": {}})


def test_rule_timeout_is_sanitized_during_default_validation_and_binding(monkeypatch):
    field = {"name": "V", "source": "body", "param_type": "string", "validation_rule": r".+"}
    source = {"body": {"v": "sensitive-sentinel"}, "query": {}, "path": {}}
    assert QueryService.bind_parameters([field], source)[0]["V"] == "sensitive-sentinel"
    monkeypatch.setattr("app.core.query_service.RULE_TIMEOUT_SECONDS", 0)
    with pytest.raises(ValueError, match="Tempo limite") as caught:
        QueryService.bind_parameters([field], source)
    assert "sensitive-sentinel" not in str(caught.value)
    with pytest.raises(ValueError, match="Tempo limite"):
        QueryService.add_parameter({**field, "default_value": "synthetic"})
