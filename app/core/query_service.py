from __future__ import annotations

import logging
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import regex  # type: ignore[import-untyped]
from firebird.driver import CancelType, Isolation, TraAccessMode, tpb  # type: ignore[import-untyped]
from firebird.driver.types import ReqInfoCode, StmtInfoCode  # type: ignore[import-untyped]

from .database import get_db_connection, get_firebird_engine
from .settings import DEFAULT_FETCH_SIZE, DEFAULT_MAX_ROWS

logger = logging.getLogger(__name__)
RULE_TIMEOUT_SECONDS = 0.025


@dataclass(slots=True)
class QueryExecutionResult:
    rows: list[dict[str, Any]]
    affected_rows: int
    statement_type: str


class QueryService:
    class QueryExecutionCanceledError(Exception):
        pass

    METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
    TYPES = {"string", "integer", "float", "boolean", "date", "datetime"}
    SOURCES = {"path", "query", "body"}
    RESERVED_PARAMETER_NAMES = {"LIMIT", "OFFSET", "ORDER_BY"}
    FORBIDDEN = {
        "CREATE",
        "ALTER",
        "DROP",
        "TRUNCATE",
        "GRANT",
        "REVOKE",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "CONNECT",
        "DISCONNECT",
    }
    _IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_$]{0,62}"
    _ORDER_ITEM = re.compile(
        rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})?(?:[ \t]+(?:ASC|DESC))?",
        re.IGNORECASE | re.ASCII,
    )
    _BIND = re.compile(r"(?<![\w$:]):([A-Za-z_][A-Za-z0-9_]*)(?![\w$])")

    @staticmethod
    def _bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on", "sim"}:
                return True
            if normalized in {"false", "0", "no", "off", "nao", "não"}:
                return False
        raise ValueError("booleano invalido")

    @staticmethod
    def _normalize_query(row: Any) -> dict[str, Any]:
        result = dict(row)
        result["is_active"] = bool(result["is_active"])
        return result

    @staticmethod
    def _normalize_route_path(route_path: Any) -> str:
        return "".join(
            part.upper() if part.startswith("{") else part.lower()
            for part in re.split(r"(\{[A-Za-z_][A-Za-z0-9_]*\})", str(route_path).strip())
        )

    @staticmethod
    def _canonical_parameter_name(name: Any) -> str:
        return str(name).upper()

    @classmethod
    def get_all_queries(
        cls, *, active_only: bool = False, summary_only: bool = False, include_sql: bool = True
    ) -> list[dict[str, Any]]:
        with get_db_connection() as conn:
            # Both reads must see the same route/parameter snapshot during reload.
            conn.execute("BEGIN")
            if summary_only:
                select = "SELECT id, route_path, method, description, tags, is_active FROM queries"
            elif not include_sql:
                select = (
                    "SELECT id, route_path, method, description, tags, is_active, created_at, "
                    "updated_at FROM queries"
                )
            else:
                select = "SELECT * FROM queries"
            if active_only:
                select += " WHERE is_active = 1"
            rows = conn.execute(select + " ORDER BY route_path, method")
            result = [cls._normalize_query(row) for row in rows]
            if summary_only or not result:
                return result
            grouped: dict[int, list[dict[str, Any]]] = {row["id"]: [] for row in result}
            select = "SELECT p.* FROM parameters p"
            if active_only:
                select += " JOIN queries q ON q.id = p.query_id WHERE q.is_active = 1"
            for item in conn.execute(select + " ORDER BY p.query_id, p.position, p.name"):
                grouped[item["query_id"]].append(cls._normalize_parameter(item))
            for query in result:
                query["parameters"] = grouped[query["id"]]
        return result

    @classmethod
    def _query_with_parameters(
        cls, conn: sqlite3.Connection, row: sqlite3.Row | None
    ) -> dict[str, Any] | None:
        if row is None:
            return None
        result = cls._normalize_query(row)
        result["parameters"] = cls._read_parameters(conn, row["id"])
        return result

    @classmethod
    def get_query_by_id(cls, query_id: int) -> dict[str, Any] | None:
        with get_db_connection() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM queries WHERE id = ?", (query_id,)).fetchone()
            return cls._query_with_parameters(conn, row)

    @classmethod
    def get_query_by_path(cls, route_path: str, method: str = "GET") -> dict[str, Any] | None:
        with get_db_connection() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT * FROM queries WHERE route_path = ? AND method = ? AND is_active = 1",
                (cls._normalize_route_path(route_path), method.upper()),
            ).fetchone()
            return cls._query_with_parameters(conn, row)

    @classmethod
    def create_query(cls, data: dict[str, Any]) -> int:
        validation = cls.validate_query(data["query_sql"], data.get("method", "GET"))
        if not validation["valid"]:
            raise ValueError(validation["error"])
        with get_db_connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO queries
                    (route_path, method, query_sql, description, tags, is_active)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                (
                    cls._normalize_route_path(data["route_path"]),
                    data.get("method", "GET").upper(),
                    data["query_sql"],
                    data.get("description", ""),
                    data.get("tags", ""),
                    int(data.get("is_active", True)),
                ),
            )
            conn.commit()
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite nao retornou o ID da query")
            return int(cursor.lastrowid)

    @classmethod
    def update_query(cls, query_id: int, data: dict[str, Any]) -> bool:
        validation = cls.validate_query(data["query_sql"], data.get("method", "GET"))
        if not validation["valid"]:
            raise ValueError(validation["error"])
        with get_db_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE queries SET route_path = ?, method = ?, query_sql = ?,
                    description = ?, tags = ?, is_active = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """,
                (
                    cls._normalize_route_path(data["route_path"]),
                    data.get("method", "GET").upper(),
                    data["query_sql"],
                    data.get("description", ""),
                    data.get("tags", ""),
                    int(data.get("is_active", True)),
                    query_id,
                ),
            )
            conn.commit()
            return cursor.rowcount > 0

    @staticmethod
    def delete_query(query_id: int) -> bool:
        with get_db_connection() as conn:
            cursor = conn.execute("DELETE FROM queries WHERE id = ?", (query_id,))
            conn.commit()
            return cursor.rowcount > 0

    @classmethod
    def _normalize_parameter(cls, row: Any) -> dict[str, Any]:
        result = dict(row)
        result["name"] = cls._canonical_parameter_name(result["name"])
        result["required"] = bool(result["required"])
        return result

    @classmethod
    def get_query_parameters(cls, query_id: int) -> list[dict[str, Any]]:
        with get_db_connection() as conn:
            return cls._read_parameters(conn, query_id)

    @classmethod
    def _read_parameters(cls, conn: sqlite3.Connection, query_id: int) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM parameters WHERE query_id = ? ORDER BY position, name", (query_id,)
        )
        return [cls._normalize_parameter(row) for row in rows]

    @classmethod
    def get_parameter_by_id(cls, parameter_id: int) -> dict[str, Any] | None:
        with get_db_connection() as conn:
            row = conn.execute("SELECT * FROM parameters WHERE id = ?", (parameter_id,)).fetchone()
        return cls._normalize_parameter(row) if row else None

    @classmethod
    def detect_parameters(
        cls, route_path: str, query_sql: str, method: str = "GET"
    ) -> list[dict[str, Any]]:
        """Detect route placeholders and SQLAlchemy-style named binds without mutating state."""
        method = str(method).upper()
        default_source = "query" if method == "GET" else "body"
        detected: list[dict[str, Any]] = []
        seen: set[str] = set()

        for name in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", str(route_path)):
            name = cls._canonical_parameter_name(name)
            if name in seen:
                continue
            seen.add(name)
            detected.append(
                {
                    "name": name,
                    "source": "path",
                    "param_type": "string",
                    "required": True,
                }
            )

        scrubbed = _sql_code(str(query_sql), draft=True)
        for match in cls._BIND.finditer(scrubbed):
            name = cls._canonical_parameter_name(match.group(1))
            if name in seen or name in cls.RESERVED_PARAMETER_NAMES or name.startswith("__F2A_"):
                continue
            seen.add(name)
            detected.append(
                {
                    "name": name,
                    "source": default_source,
                    "param_type": "string",
                    "required": True,
                }
            )
        return detected

    @classmethod
    def sync_detected_parameters(cls, query_id: int) -> dict[str, Any]:
        """Add missing detected parameters and enforce path semantics without deleting user data."""
        created: list[str] = []
        updated: list[str] = []

        with get_db_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            query = conn.execute("SELECT * FROM queries WHERE id = ?", (query_id,)).fetchone()
            if query is None:
                raise ValueError("Query nao encontrada")
            candidates = cls.detect_parameters(
                query["route_path"], query["query_sql"], query["method"]
            )
            detected_names = [item["name"] for item in candidates]
            existing = {row["name"]: row for row in cls._read_parameters(conn, query_id)}
            position = max((int(row["position"]) for row in existing.values()), default=0)
            for candidate in candidates:
                cls._check_parameter_name(candidate["name"])
                current = existing.get(candidate["name"])
                if current is None:
                    position += 1
                    conn.execute(
                        """
                        INSERT INTO parameters
                            (query_id, name, param_type, source, position, required, description)
                        VALUES (?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            query_id,
                            candidate["name"],
                            candidate["param_type"],
                            candidate["source"],
                            position,
                            "Detectado automaticamente pelo editor",
                        ),
                    )
                    created.append(candidate["name"])
                elif candidate["source"] == "path" and (
                    current["source"] != "path" or not current["required"]
                ):
                    conn.execute(
                        """
                        UPDATE parameters
                        SET source = 'path', required = 1, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND query_id = ?
                        """,
                        (current["id"], query_id),
                    )
                    updated.append(candidate["name"])
            parameters = cls._read_parameters(conn, query_id)
            conn.commit()
        return {
            "created": created,
            "updated": updated,
            "detected_names": detected_names,
            "stale_names": [
                item["name"]
                for item in parameters
                if cls._canonical_parameter_name(item["name"]) not in detected_names
            ],
            "parameters": parameters,
        }

    @classmethod
    def merge_parameter_drafts(
        cls,
        parameters: list[dict[str, Any]],
        detected: list[dict[str, Any]],
        suppressed: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Merge detector results into editable drafts without deleting user state."""
        active_names = {cls._canonical_parameter_name(item["name"]) for item in detected}
        suppressed = {
            cls._canonical_parameter_name(name) for name in (suppressed or ())
        } & active_names
        drafts = [dict(item) for item in parameters]
        by_name = {
            cls._canonical_parameter_name(item.get("name")): item
            for item in drafts
            if item.get("name")
        }
        for candidate in detected:
            name = cls._canonical_parameter_name(candidate["name"])
            current = by_name.get(name)
            if current is None:
                if name in suppressed:
                    continue
                current = {
                    "id": None,
                    "name": name,
                    "param_type": candidate["param_type"],
                    "source": candidate["source"],
                    "default_value": None,
                    "required": candidate["required"],
                    "description": None,
                    "validation_rule": None,
                }
                drafts.append(current)
                by_name[name] = current
            if candidate["source"] == "path":
                current["source"] = "path"
                current["required"] = True
        for position, item in enumerate(drafts, 1):
            if item.get("name"):
                item["name"] = cls._canonical_parameter_name(item["name"])
            item["position"] = position
            item["detected"] = cls._canonical_parameter_name(item.get("name")) in active_names
        return drafts, suppressed

    @classmethod
    def validate_parameter_configuration(
        cls,
        route_path: str,
        query_sql: str,
        method: str,
        parameters: list[dict[str, Any]],
    ) -> None:
        method = str(method).upper()
        validation = cls.validate_query(query_sql, method)
        if not validation["valid"]:
            raise ValueError(validation["error"])

        names: set[str] = set()
        for parameter in parameters:
            cls._validate_parameter_data(parameter)
            name = cls._canonical_parameter_name(parameter["name"])
            if name in names:
                raise ValueError("Nomes de parametros devem ser unicos")
            names.add(name)

        detected = cls.detect_parameters(route_path, query_sql, method)
        missing = [item["name"] for item in detected if item["name"] not in names]
        if missing:
            raise ValueError("Parametros detectados sem configuracao: " + ", ".join(missing))

        path_names = {item["name"] for item in detected if item["source"] == "path"}
        defined_path = {
            cls._canonical_parameter_name(item["name"])
            for item in parameters
            if item.get("source", "query") == "path"
        }
        if path_names != defined_path:
            raise ValueError("Parametros path devem corresponder exatamente ao caminho")
        if any(
            item.get("source") == "path" and not bool(item.get("required")) for item in parameters
        ):
            raise ValueError("Parametros path devem ser obrigatorios")
        if method == "GET" and any(item.get("source") == "body" for item in parameters):
            raise ValueError("GET nao aceita parametros body")

    @classmethod
    def save_query_configuration(
        cls,
        query_id: int | None,
        data: dict[str, Any],
        parameters: list[dict[str, Any]],
    ) -> int:
        """Persist a query and the complete parameter snapshot in one transaction."""
        route_path = cls._normalize_route_path(data["route_path"])
        method = str(data.get("method", "GET")).upper()
        normalized = [dict(item) for item in parameters]
        for position, item in enumerate(normalized, 1):
            item["name"] = cls._canonical_parameter_name(item["name"])
            item["position"] = position
        cls.validate_parameter_configuration(route_path, str(data["query_sql"]), method, normalized)

        with get_db_connection() as conn:
            if query_id is None:
                cursor = conn.execute(
                    """
                    INSERT INTO queries
                        (route_path, method, query_sql, description, tags, is_active)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        route_path,
                        method,
                        data["query_sql"],
                        data.get("description", ""),
                        data.get("tags", ""),
                        int(data.get("is_active", True)),
                    ),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("SQLite nao retornou o ID da query")
                saved_query_id = int(cursor.lastrowid)
            else:
                saved_query_id = int(query_id)
                cursor = conn.execute(
                    """
                    UPDATE queries SET route_path = ?, method = ?, query_sql = ?,
                        description = ?, tags = ?, is_active = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        route_path,
                        method,
                        data["query_sql"],
                        data.get("description", ""),
                        data.get("tags", ""),
                        int(data.get("is_active", True)),
                        saved_query_id,
                    ),
                )
                if cursor.rowcount == 0:
                    raise ValueError("Query nao encontrada")

            existing_ids = {
                int(row[0])
                for row in conn.execute(
                    "SELECT id FROM parameters WHERE query_id = ?", (saved_query_id,)
                ).fetchall()
            }
            retained_ids = [int(item["id"]) for item in normalized if item.get("id") is not None]
            if len(retained_ids) != len(set(retained_ids)) or not set(retained_ids).issubset(
                existing_ids
            ):
                raise ValueError("Parametro existente nao pertence a rota")

            removed_ids = existing_ids - set(retained_ids)
            for parameter_id in removed_ids:
                conn.execute(
                    "DELETE FROM parameters WHERE query_id = ? AND id = ?",
                    (saved_query_id, parameter_id),
                )

            # Temporary unique names make swaps and renames safe in the snapshot.
            for parameter_id in retained_ids:
                conn.execute(
                    "UPDATE parameters SET name = ? WHERE id = ? AND query_id = ?",
                    (f"__f2a_tmp_{parameter_id}", parameter_id, saved_query_id),
                )

            for item in normalized:
                values = (
                    item["name"],
                    item.get("param_type", "string"),
                    item.get("source", "query"),
                    int(item["position"]),
                    item.get("default_value") or None,
                    int(bool(item.get("required", False))),
                    item.get("description") or None,
                    item.get("validation_rule") or None,
                )
                if item.get("id") is None:
                    conn.execute(
                        """
                        INSERT INTO parameters
                            (query_id, name, param_type, source, position,
                             default_value, required, description, validation_rule)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (saved_query_id, *values),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE parameters SET name = ?, param_type = ?, source = ?,
                            position = ?, default_value = ?, required = ?, description = ?,
                            validation_rule = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND query_id = ?
                        """,
                        (*values, int(item["id"]), saved_query_id),
                    )
            conn.commit()
        return saved_query_id

    @classmethod
    def add_parameter(cls, data: dict[str, Any]) -> int:
        cls._validate_parameter_data(data)
        with get_db_connection() as conn:
            position = data.get("position")
            if not position:
                conn.execute("BEGIN IMMEDIATE")
                position = conn.execute(
                    "SELECT COALESCE(MAX(position), 0) + 1 FROM parameters WHERE query_id = ?",
                    (data["query_id"],),
                ).fetchone()[0]
            cursor = conn.execute(
                """
                INSERT INTO parameters
                    (query_id, name, param_type, source, position, default_value,
                     required, description, validation_rule)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    data["query_id"],
                    cls._canonical_parameter_name(data["name"]),
                    data.get("param_type", "string"),
                    data.get("source", "query"),
                    int(position),
                    data.get("default_value"),
                    int(data.get("required", False)),
                    data.get("description"),
                    data.get("validation_rule"),
                ),
            )
            conn.commit()
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite nao retornou o ID do parametro")
            return int(cursor.lastrowid)

    @classmethod
    def update_parameter(cls, parameter_id: int, data: dict[str, Any]) -> bool:
        cls._validate_parameter_data(data)
        with get_db_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE parameters SET name = ?, param_type = ?, source = ?,
                    position = ?, default_value = ?, required = ?, description = ?,
                    validation_rule = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?
            """,
                (
                    cls._canonical_parameter_name(data["name"]),
                    data.get("param_type", "string"),
                    data.get("source", "query"),
                    int(data.get("position") or 1),
                    data.get("default_value"),
                    int(data.get("required", False)),
                    data.get("description"),
                    data.get("validation_rule"),
                    parameter_id,
                ),
            )
            conn.commit()
            return cursor.rowcount > 0

    @classmethod
    def _check_parameter_name(cls, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
            raise ValueError("Nome de parametro invalido")
        name = cls._canonical_parameter_name(name)
        if name in cls.RESERVED_PARAMETER_NAMES or name.startswith("__F2A_"):
            raise ValueError(f"Nome de parametro reservado: {name}")

    @classmethod
    def _validate_parameter_data(cls, data: dict[str, Any]) -> None:
        if data.get("param_type", "string") not in cls.TYPES:
            raise ValueError("Tipo de parametro invalido")
        if data.get("source", "query") not in cls.SOURCES:
            raise ValueError("Origem de parametro invalida")
        cls._check_parameter_name(str(data["name"]))
        name = cls._canonical_parameter_name(data["name"])
        default = data.get("default_value")
        converted = None
        if default not in (None, ""):
            try:
                converted = cls.convert_value(default, data.get("param_type", "string"))
            except ValueError as exc:
                raise ValueError(f"Valor padrao invalido para {name}") from exc
        rule = data.get("validation_rule")
        if rule and not cls._matches_rule(rule, converted):
            raise ValueError(f"Valor padrao de {name} nao atende a regex")

    @staticmethod
    def _matches_rule(rule: str, value: Any) -> bool:
        if len(rule) > 500:
            raise ValueError("validation_rule excede 500 caracteres")
        try:
            pattern = regex.compile(rule, regex.VERSION0)
            return (
                value is None
                or pattern.fullmatch(str(value), timeout=RULE_TIMEOUT_SECONDS) is not None
            )
        except (regex.error, RecursionError, OverflowError) as exc:
            raise ValueError("validation_rule nao e uma expressao regular valida") from exc
        except TimeoutError as exc:
            raise ValueError("Tempo limite de validacao da regex excedido") from exc

    @staticmethod
    def delete_parameter(parameter_id: int) -> bool:
        with get_db_connection() as conn:
            cursor = conn.execute("DELETE FROM parameters WHERE id = ?", (parameter_id,))
            conn.commit()
            return cursor.rowcount > 0

    @staticmethod
    def reorder_parameters(query_id: int, parameter_ids: list[int]) -> bool:
        if not parameter_ids or len(parameter_ids) != len(set(parameter_ids)):
            return False
        with get_db_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = {
                int(row[0])
                for row in conn.execute(
                    "SELECT id FROM parameters WHERE query_id = ?", (query_id,)
                ).fetchall()
            }
            if existing != set(parameter_ids):
                return False
            for position, parameter_id in enumerate(parameter_ids, 1):
                conn.execute(
                    "UPDATE parameters SET position = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (position, parameter_id),
                )
            conn.commit()
        return True

    @classmethod
    def validate_query(cls, query_sql: str, method: str = "GET") -> dict[str, Any]:
        method = method.upper()
        if method not in cls.METHODS:
            return {"valid": False, "error": "Metodo HTTP nao suportado"}
        try:
            code = _sql_code(str(query_sql)).strip().removesuffix(";").strip()
            if not code or ";" in code or "\x00" in query_sql:
                raise ValueError("Apenas uma instrucao SQL e permitida")
            for match in cls._BIND.finditer(code):
                cls._check_parameter_name(match.group(1))
            code = cls._BIND.sub("#", code)
            if ":" in code or "?" in code:
                raise ValueError("Use apenas parametros nomeados no formato :NOME")
            tokens = set(re.findall(r"[\w$]+", code.upper()))
            if "EXECUTE" in tokens and "BLOCK" in tokens:
                raise ValueError("EXECUTE BLOCK nao e permitido")
            forbidden = cls.FORBIDDEN.intersection(tokens)
            if forbidden:
                raise ValueError(f"Comando nao permitido: {sorted(forbidden)[0]}")
            if method == "GET" and re.search(r"\bWITH\s+LOCK\b", code, re.IGNORECASE):
                raise ValueError("WITH LOCK nao e permitido em GET")
            statement_type = cls._statement_type(code)
            allowed = {
                "GET": {"select"},
                "POST": {"insert", "procedure"},
                "PUT": {"update", "merge", "upsert", "procedure"},
                "PATCH": {"update", "merge", "upsert", "procedure"},
                "DELETE": {"delete", "procedure"},
            }[method]
            if statement_type not in allowed:
                raise ValueError(f"Instrucao SQL incompatível com {method}")
            return {"valid": True, "error": None, "statement_type": statement_type}
        except ValueError as exc:
            return {"valid": False, "error": str(exc)}

    @classmethod
    def statement_type(cls, statement: str) -> str:
        return cls._statement_type(_sql_code(statement).strip())

    @staticmethod
    def _statement_type(code: str) -> str:
        top = [word for word, _ in _top_level_tokens(code)]
        if not top or not re.match(r"[A-Za-z]", code):
            return ""
        if top[:2] == ["EXECUTE", "PROCEDURE"]:
            return "procedure"
        if top[:3] == ["UPDATE", "OR", "INSERT"]:
            return "upsert"
        if top[0] == "WITH":
            # Only SELECT is allowed after a CTE. INSERT ... SELECT is still a write.
            for word in top:
                if word in {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"}:
                    return "select" if word == "SELECT" else ""
            return ""
        return top[0].lower()

    @classmethod
    def bind_parameters(
        cls, definitions: list[dict[str, Any]], sources: dict[str, dict[str, Any]]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        normalized_sources: dict[str, dict[str, Any]] = {}
        for source, values in sources.items():
            normalized: dict[str, Any] = {}
            for raw_name, value in values.items():
                if not raw_name.isascii():
                    raise ValueError(f"Nome de parametro invalido em {source}")
                if isinstance(value, (dict, list)):
                    raise ValueError(f"Parametro nao escalar em {source}")
                name = cls._canonical_parameter_name(raw_name)
                if name in normalized:
                    raise ValueError(
                        f"Parametro duplicado ignorando maiusculas/minusculas em {source}"
                    )
                normalized[name] = value
            normalized_sources[source] = normalized

        allowed_by_source = {
            source: {
                cls._canonical_parameter_name(item["name"])
                for item in definitions
                if item["source"] == source
            }
            for source in cls.SOURCES
        }
        for source, values in normalized_sources.items():
            unknown = set(values) - allowed_by_source[source]
            if source == "query":
                unknown -= cls.RESERVED_PARAMETER_NAMES
            if unknown:
                raise ValueError(f"Campos desconhecidos em {source}")

        bound: dict[str, Any] = {}
        for definition in definitions:
            name = cls._canonical_parameter_name(definition["name"])
            values = normalized_sources[definition["source"]]
            if name in values:
                raw = values[name]
            elif definition.get("default_value") is not None:
                raw = definition["default_value"]
            else:
                raw = None
            if raw is None and definition.get("required"):
                raise ValueError(f"Parametro obrigatorio ausente: {name}")
            if raw is not None:
                raw = cls.convert_value(raw, definition["param_type"])
                rule = definition.get("validation_rule")
                if rule and not cls._matches_rule(rule, raw):
                    raise ValueError(f"Parametro invalido: {name}")
            bound[name] = raw
        query_values = normalized_sources["query"]
        options = {
            "limit": query_values.get("LIMIT"),
            "offset": query_values.get("OFFSET"),
            "order_by": query_values.get("ORDER_BY"),
        }
        return bound, options

    @classmethod
    def _execution_bindings(cls, sql: str, params: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
        # firebird-driver uses qmark. SQLAlchemy text() would also bind :names
        # inside literals and comments, so only replace actual bind spans.
        code = _sql_code(sql).rstrip()
        values = {cls._canonical_parameter_name(key): value for key, value in params.items()}
        parts: list[str] = []
        args: list[Any] = []
        index = 0
        for match in cls._BIND.finditer(code):
            name = cls._canonical_parameter_name(match.group(1))
            if name not in values:
                raise ValueError("Parametro SQL sem valor definido")
            parts.extend((sql[index : match.start()], "?"))
            args.append(values[name])
            index = match.end()
        if code.endswith(";"):
            parts.append(sql[index : len(code) - 1])
            index = len(code)
        parts.append(sql[index:])
        return "".join(parts), tuple(args)

    @classmethod
    def convert_value(cls, value: Any, param_type: str) -> Any:
        try:
            if param_type == "string":
                return str(value)
            if param_type == "integer":
                if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                    raise ValueError
                if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+", value):
                    raise ValueError
                return int(value)
            if param_type == "float":
                if isinstance(value, bool):
                    raise ValueError
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError
                return number
            if param_type == "boolean":
                return cls._bool(value)
            if param_type == "date":
                return (
                    value
                    if isinstance(value, date) and not isinstance(value, datetime)
                    else date.fromisoformat(str(value))
                )
            if param_type == "datetime":
                return (
                    value
                    if isinstance(value, datetime)
                    else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                )
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Valor invalido para tipo {param_type}") from exc
        raise ValueError("Tipo de parametro invalido")

    @staticmethod
    def _page_number(raw: Any, default: int) -> int:
        if raw is None:
            return default
        # NiceGUI number controls may supply whole numbers as floats.
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)
        if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,19}", raw):
            raw = int(raw)
        if type(raw) is not int or not 0 <= raw <= 2**63 - 1:
            raise ValueError("LIMIT/OFFSET invalidos")
        return raw

    @classmethod
    def apply_query_options(
        cls, sql: str, params: dict[str, Any], options: dict[str, Any], max_rows: int
    ) -> tuple[str, dict[str, Any]]:
        limit = min(cls._page_number(options.get("limit"), max_rows), max_rows)
        offset = cls._page_number(options.get("offset"), 0)
        if not limit or offset + limit > 2**63 - 1:
            raise ValueError("LIMIT/OFFSET invalidos")

        code = _sql_code(sql).rstrip().removesuffix(";").rstrip()
        tokens = _top_level_tokens(code)
        words = [word for word, _ in tokens]
        clauses = []
        order_by = options.get("order_by")
        if order_by is not None:
            if not isinstance(order_by, str) or order_by.count(",") >= 255:
                raise ValueError("ORDER_BY invalido")
            items = [item.strip(" \t") for item in order_by.split(",")]
            if any(not cls._ORDER_ITEM.fullmatch(item) for item in items):
                raise ValueError("ORDER_BY invalido")
            if any(a == "ORDER" and b == "BY" for a, b in zip(words, words[1:], strict=False)):
                raise ValueError("ORDER_BY extra nao permitido quando o SQL ja possui ordenacao")
            if "UNION" in words:
                raise ValueError("ORDER_BY extra nao permitido em UNION")
            clauses.append("ORDER BY " + ", ".join(items))

        # ORDER BY precedes native ROWS/OFFSET/FETCH. Both generated clauses
        # precede FOR UPDATE, OPTIMIZE FOR, the terminator and trailing comments.
        insert_at = len(code)
        native_page = False
        for i, (word, position) in enumerate(tokens):
            if word in {"ROWS", "OFFSET", "FETCH"}:
                native_page = True
                insert_at = position
                break
            if word in {"FIRST", "SKIP"} and i and words[i - 1] == "SELECT":
                native_page = True
            if words[i : i + 2] in (["FOR", "UPDATE"], ["OPTIMIZE", "FOR"]):
                insert_at = position
                break
        if not native_page:
            params = dict(params)
            if offset:
                params["__f2a_row_start"] = offset + 1
                params["__f2a_row_end"] = offset + limit
                clauses.append("ROWS :__f2a_row_start TO :__f2a_row_end")
            else:
                params["__f2a_row_limit"] = limit
                clauses.append("ROWS :__f2a_row_limit")
        if clauses:
            prefix, suffix = sql[:insert_at], sql[insert_at:]
            if insert_at != len(code):
                suffix = " " + suffix
            if not prefix[-1:].isspace():
                prefix += " "
            sql = prefix + " ".join(clauses) + suffix
        return sql, params

    @classmethod
    def execute_query(
        cls,
        query_sql: str,
        params: dict[str, Any] | None = None,
        *,
        method: str = "GET",
        options: dict[str, Any] | None = None,
        max_rows: int = DEFAULT_MAX_ROWS,
        fetch_chunk_size: int = DEFAULT_FETCH_SIZE,
        timeout_seconds: int | None = None,
        is_canceled: Callable[[], bool] | None = None,
        register_dbapi_connection: Callable[[Any], None] | None = None,
        rollback: bool = False,
    ) -> QueryExecutionResult:
        def check_cancellation() -> None:
            if is_canceled and is_canceled():
                raise cls.QueryExecutionCanceledError("Execucao cancelada")

        check_cancellation()
        method = method.upper()
        validation = cls.validate_query(query_sql, method)
        if not validation["valid"]:
            raise ValueError(validation["error"])
        statement_type = validation["statement_type"]
        params = dict(params or {})
        sql = query_sql
        if method == "GET":
            sql, params = cls.apply_query_options(sql, params, options or {}, max_rows)
        sql, driver_params = cls._execution_bindings(sql, params)
        with get_firebird_engine().connect() as connection:
            check_cancellation()
            transaction = connection.begin()
            try:
                raw = connection.connection.dbapi_connection
                if connection.dialect.driver == "firebird-driver":
                    cls._begin_firebird(connection, raw, method == "GET", timeout_seconds)
                if register_dbapi_connection:
                    register_dbapi_connection(raw)
                try:
                    check_cancellation()
                    # Closing the cursor explicitly also covers a partial fetch at the row cap.
                    with connection.exec_driver_sql(sql, driver_params) as result:
                        outcome = cls._read_result(
                            result, statement_type, max_rows, fetch_chunk_size, check_cancellation
                        )
                finally:
                    # A delayed cancel must never interrupt cleanup or the next pool user.
                    if register_dbapi_connection:
                        register_dbapi_connection(None)
                check_cancellation()
            except BaseException:
                cls._finish_transaction(connection, transaction, commit=False)
                raise
            cls._finish_transaction(
                connection, transaction, commit=method != "GET" and not rollback
            )
            return outcome

    @classmethod
    def _read_result(
        cls,
        result: Any,
        statement_type: str,
        max_rows: int,
        fetch_chunk_size: int,
        check_cancellation: Callable[[], None],
    ) -> QueryExecutionResult:
        rows: list[dict[str, Any]] = []
        affected = 0 if statement_type == "select" else cls._affected_rows(result, statement_type)
        if result.returns_rows:
            mappings = result.mappings()
            while len(rows) < max_rows:
                check_cancellation()
                chunk = mappings.fetchmany(min(fetch_chunk_size, max_rows - len(rows)))
                if not chunk:
                    break
                rows.extend(dict(row) for row in chunk)
            if statement_type not in {"select", "procedure"}:
                if affected == 0 and len(rows) == 1 and all(v is None for v in rows[0].values()):
                    rows.clear()
                affected = max(affected, len(rows))
        return QueryExecutionResult(rows, max(0, affected), statement_type)

    @staticmethod
    def _finish_transaction(connection: Any, transaction: Any, *, commit: bool) -> None:
        try:
            if commit:
                transaction.commit()
            else:
                transaction.rollback()
        except BaseException:
            # A failed commit can leave the native transaction active even when
            # SQLAlchemy has marked its wrapper inactive. Never recycle this attachment.
            connection.invalidate()
            raise

    @staticmethod
    def _affected_rows(result: Any, statement_type: str) -> int:
        count = int(result.rowcount or 0)
        if count < 0 and result.returns_rows and statement_type != "procedure":
            # Firebird 3/4 report singleton RETURNING as EXECUTE PROCEDURE,
            # including one all-NULL record when no row was affected.
            statement = getattr(result.cursor, "statement", None)
            if statement is not None:
                records = statement.info.get_info(StmtInfoCode.RECORDS)
                count = sum(
                    records.get(code, 0)
                    for code in (
                        ReqInfoCode.INSERT_COUNT,
                        ReqInfoCode.UPDATE_COUNT,
                        ReqInfoCode.DELETE_COUNT,
                    )
                )
        return count

    @staticmethod
    def _begin_firebird(connection: Any, raw: Any, read_only: bool, seconds: int | None) -> None:
        # SQLAlchemy begin() is logical. Never inherit a snapshot opened by a pool ping.
        if raw.is_active():
            raw.rollback()
        # firebird-driver 2.1 exposes these native calls on IAttachment.
        if seconds and connection.info.get("f2a_timeout") != seconds:
            setter = getattr(raw._att, "set_statement_timeout", None)
            if setter is not None and raw.info.engine_version >= 4:
                setter(max(1, int(seconds * 1000)))
            connection.info["f2a_timeout"] = seconds
        raw.begin(
            tpb(
                Isolation.SNAPSHOT,
                lock_timeout=min(5, max(1, int(seconds or 5))),
                access_mode=TraAccessMode.READ if read_only else TraAccessMode.WRITE,
            )
        )

    @staticmethod
    def request_cancel(dbapi_connection: Any) -> None:
        if dbapi_connection is None:
            return
        try:
            attachment = getattr(dbapi_connection, "_att", None)
            if attachment is not None:
                attachment.cancel_operation(CancelType.RAISE)
            elif callable(getattr(dbapi_connection, "cancel", None)):
                dbapi_connection.cancel()
        except Exception as exc:
            logger.debug(
                "Driver nao aceitou cancelamento error_type=%s",
                type(exc).__name__,
            )


_SQL_DELIMITER = re.compile(r"""(?<![\w$])[qQ]'|['"]|--[^\r\n]*|/\*""")
_BLOCK_BOUNDARY = re.compile(r"/\*|\*/")
_Q_END = {"(": ")", "[": "]", "{": "}", "<": ">"}


def _sql_code(sql: str, *, draft: bool = False) -> str:
    """Mask comments and quoted regions without changing offsets into the original SQL."""
    parts: list[str] = []
    index = 0
    while match := _SQL_DELIMITER.search(sql, index):
        parts.append(sql[index : match.start()])
        delimiter = match.group()
        end = match.end()
        mask = " "
        if delimiter == "/*":
            depth = 1
            for boundary in _BLOCK_BOUNDARY.finditer(sql, end):
                depth += 1 if boundary.group() == "/*" else -1
                if not depth:
                    end = boundary.end()
                    break
            else:
                end = -1
        elif not delimiter.startswith("--"):
            mask = "#"
            if delimiter in ("q'", "Q'"):
                opening = sql[end : end + 1]
                closing = _Q_END.get(opening, opening) + "'"
                end = sql.find(closing, end + 1)
                if end != -1:
                    end += len(closing)
            else:
                while (end := sql.find(delimiter, end)) != -1:
                    end += 1
                    if not sql.startswith(delimiter, end):
                        break
                    end += 1
        if end == -1:
            if not draft:
                raise ValueError("Aspas ou comentario SQL nao finalizado")
            end = len(sql)
        parts.append(mask * (end - match.start()))
        index = end
    parts.append(sql[index:])
    return "".join(parts)


def _top_level_tokens(code: str) -> list[tuple[str, int]]:
    """Return top-level tokens and insertion offsets, ignoring subqueries and bind names."""
    tokens = []
    depth = 0
    for match in re.finditer(r"[()]|:[\w$]+|[\w$]+|#+", code):
        word = match.group()
        if word == "(":
            depth += 1
        elif word == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("Parenteses nao balanceados")
        elif not depth:
            tokens.append((word.upper(), match.start()))
    if depth:
        raise ValueError("Parenteses nao balanceados")
    return tokens
