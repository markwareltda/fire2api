"""Typed route tests. Administrative executions always request rollback."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from nicegui import ui

from .core.execution_service import execution_service
from .core.query_service import QueryExecutionResult, QueryService
from .core.settings import get_settings
from .ui_components import (
    ROW,
    alert,
    badge,
    button,
    empty_state,
    form_field,
    heading,
    icon_button,
    method_badge,
    notify,
    record_ui_audit,
)

logger = logging.getLogger(__name__)


def _parameter_input(item: dict[str, Any]) -> Any:
    label = item["name"] + (" *" if item["required"] else "")
    value = item.get("default_value")
    kind = item["param_type"]
    if kind == "boolean":
        return ui.switch(label, value=QueryService._bool(value) if value else False)
    with form_field(label):
        control: Any
        if kind in {"integer", "float"}:
            control = ui.number(
                value=float(value) if value else None, step=1 if kind == "integer" else None
            )
        else:
            control = ui.input(value=value or "")
            if kind in {"date", "datetime"}:
                control.props("type=date" if kind == "date" else "type=datetime-local")
        return control.props(f'outlined dense aria-label="{label}"').classes("w-full")


def show_test(query_id: int, authorized: Callable[[], bool]) -> None:
    if not authorized():
        return
    current = QueryService.get_query_by_id(query_id)
    if current is None:
        notify("Rota não encontrada", type="negative")
        return
    query = current
    controls: dict[str, Any] = {}
    options: dict[str, Any] = {}
    max_rows = get_settings().query_max_rows_hard

    def inputs():
        sources: dict[str, dict[str, Any]] = {"path": {}, "query": {}, "body": {}}
        for item in query["parameters"]:
            name = item["name"]
            value = controls[name].value
            if value not in (None, ""):
                sources[item["source"]][name] = value
            elif item["required"]:
                raise ValueError(f"Preencha o parâmetro {name}.")
        for name, field in options.items():
            if field.value in (None, ""):
                continue
            if name in {"LIMIT", "OFFSET"} and not float(field.value).is_integer():
                raise ValueError(f"{name} deve ser inteiro.")
            sources["query"][name] = field.value
        if sources["query"].get("LIMIT", 0) > max_rows:
            raise ValueError(f"O limite desta instância é de {max_rows} linhas.")
        params, extras = QueryService.bind_parameters(query["parameters"], sources)
        if query["method"] == "GET":
            QueryService.apply_query_options(query["query_sql"], params, extras, max_rows)
        return params, extras

    @ui.refreshable
    def results(
        result: QueryExecutionResult | None = None,
        execution_id: str = "",
        error: str = "",
    ) -> None:
        if not authorized():
            return
        with ui.element("div").classes("grid gap-4 min-w-0"):
            heading("Resultado", "rows-3")
            if error:
                alert(error, kind="error")
            elif result is None:
                empty_state(
                    "Aguardando execução", "Execute o teste para ver o resultado.", symbol="play"
                )
            else:
                ui.label(f"ID {execution_id}").classes("text-xs text-slate-400 font-mono break-all")
                with ui.element("div").classes(ROW + " flex-wrap"):
                    badge(f"Linhas retornadas: {len(result.rows)}", "emerald")
                    badge(f"Linhas afetadas: {result.affected_rows}")
                    for key in ("LIMIT", "OFFSET"):
                        if key in options and options[key].value is not None:
                            badge(f"{key} {int(options[key].value)}")
                if result.rows:
                    rows = json.loads(json.dumps(result.rows, default=str))
                    columns = [
                        {"name": key, "label": key, "field": key, "align": "left"}
                        for key in rows[0]
                    ]
                    ui.table(
                        columns=columns, rows=rows, row_key=columns[0]["name"], pagination=10
                    ).props("flat dense").classes("w-full min-w-0")

    async def run() -> None:
        if not authorized():
            return
        run_button.disable()
        run_button.props("loading")
        try:
            try:
                params, extras = inputs()
            except ValueError as exc:
                results.refresh(None, "", str(exc))
                return
            if not authorized():
                return
            execution_id, result = await execution_service.execute(
                owner_hash="admin-ui",
                route_type="admin_test",
                route_ref=query["route_path"],
                http_method=query["method"],
                query_sql=query["query_sql"],
                params=params,
                options=extras,
                rollback=True,
            )
            if not authorized():
                return
            record_ui_audit("query.test", "query", query_id)
            if not dialog.is_deleted:
                results.refresh(result, execution_id, "")
        except Exception as exc:
            logger.warning("Falha no teste administrativo error_type=%s", type(exc).__name__)
            if not dialog.is_deleted and authorized():
                results.refresh(None, "", "Não foi possível executar o teste.")
        finally:
            if not run_button.is_deleted:
                run_button.enable()
                run_button.props(remove="loading")

    with ui.dialog() as dialog, ui.element("section").classes("f2-dialog w-full max-w-6xl"):
        with ui.element("div").classes("f2-card-head"):
            with ui.element("div").classes("min-w-0 flex-1"):
                heading("Testar rota", "play")
                with ui.element("div").classes(ROW + " mt-2"):
                    method_badge(query["method"])
                    ui.label(f"/api{query['route_path']}").classes(
                        "font-mono text-slate-300 truncate"
                    )
            icon_button("x", "Fechar teste", dialog.close).mark("route-test-close")
        with ui.element("div").classes("p-5 grid gap-6"):
            alert(
                "Teste com rollback da transação. Sequências e transações autônomas "
                "podem produzir efeitos permanentes.",
                kind="warning",
            )
            with ui.element("div").classes("grid lg:grid-cols-2 gap-6 items-start"):
                with ui.element("div").classes("grid gap-4 min-w-0"):
                    for source, label in (
                        ("path", "Caminho"),
                        ("query", "Query string"),
                        ("body", "Body"),
                    ):
                        definitions = [
                            item for item in query["parameters"] if item["source"] == source
                        ]
                        if definitions:
                            heading(label, "sliders-horizontal")
                            with ui.element("div").classes("grid sm:grid-cols-2 gap-3"):
                                for item in definitions:
                                    controls[item["name"]] = _parameter_input(item)
                    if query["method"] == "GET":
                        heading("Opções GET", "list-filter")
                        with ui.element("div").classes("grid grid-cols-2 gap-3"):
                            for name, value, minimum in (("LIMIT", max_rows, 1), ("OFFSET", 0, 0)):
                                with form_field(name):
                                    options[name] = (
                                        ui.number(value=value, min=minimum, step=1)
                                        .props(f"outlined dense aria-label={name}")
                                        .classes("w-full")
                                    )
                        with form_field("ORDER_BY"):
                            options["ORDER_BY"] = (
                                ui.input(placeholder="NOME ASC, ID DESC")
                                .props("outlined dense aria-label=ORDER_BY")
                                .classes("w-full")
                                .mark("test-order-by")
                            )
                    run_button = button(
                        "Executar teste", run, "play", classes="justify-self-start"
                    ).mark("run-test")
                results()
    dialog.on("hide", dialog.delete)
    dialog.open()
