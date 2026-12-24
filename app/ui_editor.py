"""Editor de rota. As alterações vivem no diálogo até o salvamento do snapshot."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from typing import Any, get_args

from fastapi import FastAPI
from nicegui import ui
from pydantic import ValidationError

from .core.dynamic_loader import dynamic_loader
from .core.query_service import QueryService
from .schemas.query import HTTPMethod, ParameterSource, ParameterType, QueryCreateSchema
from .ui_components import (
    METHOD_COLORS,
    PAGE,
    PANEL,
    ROW,
    badge,
    button,
    confirm_dialog,
    form_field,
    heading,
    icon,
    icon_button,
    method_badge,
    notify,
    record_ui_audit,
)

logger = logging.getLogger(__name__)
TYPE_COLORS = {
    "date": "purple",
    "datetime": "purple",
    "integer": "amber",
    "float": "amber",
    "string": "blue",
    "boolean": "emerald",
}


def route_editor(
    app: FastAPI,
    authorized: Callable[[], bool],
    refresh: Callable,
    query_id: int | None = None,
) -> None:
    if not authorized():
        return
    initial = QueryService.get_query_by_id(query_id) if query_id is not None else {}
    if initial is None:
        notify("Rota não encontrada", type="negative")
        return
    params = list(initial.get("parameters", []))
    suppressed: set[str] = set()
    path_names: set[str] = set()
    editing: int | None = None
    dirty = False
    pending: ui.timer | None = None
    method = initial.get("method", "GET")
    route_path = initial.get("route_path", "/")
    statement = initial.get("query_sql", "SELECT ")

    def changed() -> None:
        nonlocal dirty
        dirty = True
        indicator.set_visibility(True)
        error.set_visibility(False)

    def close() -> None:
        if dirty:
            confirm_dialog(
                "Descartar alterações?",
                "As alterações desta rota ainda não foram salvas.",
                confirm_label="Descartar",
                on_confirm=dialog.close,
            )
        else:
            dialog.close()

    def finish(action: str, resource_id: int, message: str) -> None:
        record_ui_audit(action, "query", resource_id)
        dynamic_loader.reload_app(app)
        dialog.close()
        refresh()
        notify(message, type="positive")

    def remove_route() -> None:
        if query_id is not None and authorized():
            QueryService.delete_query(query_id)
            finish("query.delete", query_id, "Rota excluída")

    def save() -> None:
        if not dialog.value or not authorized():
            return
        save_button.disable()
        try:
            refresh_drafts()
            data = QueryCreateSchema(
                method=method_input.value,
                route_path=path.value,
                query_sql=sql.value,
                description=description.value or "",
                tags=tags.value or "",
                is_active=active.value,
            )
            if not authorized():
                return
            saved_id = QueryService.save_query_configuration(query_id, data.model_dump(), params)
        except ValidationError as exc:
            field = exc.errors()[0]["loc"][0]
            message = {
                "route_path": "Informe um caminho válido, como /clientes/{id}.",
                "query_sql": "Informe a consulta SQL.",
                "description": "Use até 2.000 caracteres na descrição.",
                "tags": "Use até 500 caracteres nas tags.",
            }.get(str(field), "Confira os campos da rota.")
        except sqlite3.IntegrityError:
            message = "Já existe uma rota com esse método e caminho."
        except ValueError as exc:
            message = str(exc)
        except Exception as exc:
            logger.warning("Falha ao salvar rota error_type=%s", type(exc).__name__)
            message = "Não foi possível salvar a rota."
        else:
            finish("query.update" if query_id else "query.create", saved_id, "Rota salva")
            return
        error.set_text(message)
        error.set_visibility(True)
        save_button.enable()

    def synchronize() -> None:
        nonlocal suppressed, path_names
        detected = QueryService.detect_parameters(path.value, sql.value, method_input.value)
        path_names = {item["name"] for item in detected if item["source"] == "path"}
        merged, suppressed = QueryService.merge_parameter_drafts(params, detected, suppressed)
        if merged != params:
            params[:] = merged
        count = len(detected)
        suffix = "s" if count != 1 else ""
        tokens = [
            "{" + item["name"] + "}" if item["source"] == "path" else ":" + item["name"]
            for item in detected
        ]
        detection.set_text(f"{count} parâmetro{suffix} detectado{suffix}: {', '.join(tokens)}")
        lines = sql.value.count("\n") + 1
        line_count.set_text(f"{lines} linha{'s' if lines > 1 else ''}")

    def detect() -> None:
        nonlocal pending
        if not authorized():
            return
        changed()
        header_path.set_text(path.value or "/")
        if pending is not None:
            pending.cancel()
        pending = ui.timer(0.24, refresh_drafts, once=True)

    def refresh_drafts() -> None:
        if dialog.is_deleted or not dialog.value or not authorized():
            return
        previous = list(params)
        previous_paths = path_names
        synchronize()
        if previous != params or previous_paths != path_names:
            parameter_list.refresh()

    def change_method() -> None:
        new_method = method_input.value
        header_method.set_text(new_method)
        for element in (method_input, header_method):
            element.classes(
                remove=" ".join(f"tone-{value}" for value in METHOD_COLORS.values()),
                add=f"tone-{METHOD_COLORS[new_method]}",
            )
        detect()

    def add_parameter() -> None:
        nonlocal editing
        if not authorized():
            return
        params.append(
            {
                "name": "",
                "param_type": "string",
                "required": True,
                "source": "query" if method_input.value == "GET" else "body",
            }
        )
        editing = len(params) - 1
        changed()
        parameter_list.refresh()

    def edit(index: int | None) -> None:
        nonlocal editing
        if not authorized():
            return
        editing = index
        synchronize()
        parameter_list.refresh()

    def remove(index: int) -> None:
        if not authorized():
            return
        item = params.pop(index)
        if item.get("detected"):
            suppressed.add(item["name"].upper())
        changed()
        edit(None)

    def move(index: int, delta: int) -> None:
        target = index + delta
        if authorized() and 0 <= target < len(params):
            params[index], params[target] = params[target], params[index]
            changed()
            edit(None)

    def parameter_form(index: int, item: dict[str, Any]) -> None:
        def update(key: str, value: Any) -> None:
            if authorized():
                item[key] = value
                changed()

        def text_field(label: str, key: str) -> None:
            with form_field(label):
                ui.input(
                    value=item.get(key) or "",
                    on_change=lambda e: update(key, e.value if key == "name" else e.value or None),
                ).props(f'outlined dense aria-label="{label}"').classes(
                    "w-full font-mono" if key == "name" else "w-full"
                ).mark(f"parameter-{key}")

        with ui.element("div").classes("bg-slate-900/50 p-5 border-b border-slate-800"):
            with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-4 gap-3"):
                text_field("Nome", "name")
                with form_field("Origem"):
                    source = (
                        ui.select(
                            list(get_args(ParameterSource)),
                            value=item["source"],
                            on_change=lambda e: update("source", e.value),
                        )
                        .props("outlined dense aria-label=Origem")
                        .classes("w-full")
                    )
                with form_field("Tipo"):
                    ui.select(
                        list(get_args(ParameterType)),
                        value=item["param_type"],
                        on_change=lambda e: update("param_type", e.value),
                    ).props("outlined dense aria-label=Tipo").classes("w-full").mark(
                        "parameter-type"
                    )
                text_field("Padrão", "default_value")
            with ui.element("div").classes("grid sm:grid-cols-2 gap-3 mt-3"):
                text_field("Descrição", "description")
                text_field("Regra de validação (regex)", "validation_rule")
            with ui.element("div").classes(
                "flex flex-wrap items-center justify-between mt-4 gap-2"
            ):
                required = ui.switch(
                    "Obrigatório",
                    value=bool(item["required"]),
                    on_change=lambda e: update("required", e.value),
                ).classes("text-xs")
                if item["name"] in path_names:
                    source.disable()
                    required.disable()
                with ui.element("div").classes(ROW):
                    icon_button("trash-2", "Remover parâmetro", lambda: remove(index), "f2-remove")
                    button("Concluir", lambda: edit(None), "check", classes="f2-small").mark(
                        "parameter-done"
                    )

    @ui.refreshable
    def parameter_list() -> None:
        if not authorized():
            return
        if editing is not None:
            parameter_form(editing, params[editing])
        if not params:
            ui.label("Nenhum parâmetro configurado para esta rota.").classes(
                "text-center text-sm text-slate-400 px-4 py-9"
            )
            return
        with ui.element("div").classes("f2-param-row f2-column-names"):
            for title in ("#", "Parâmetro", "Tipo", "Padrão", "Descrição", "Ações"):
                ui.label(title)
        for index, item in enumerate(params):
            with ui.element("div").classes(
                "f2-param-row text-sm" + (" bg-blue-500/5" if editing == index else "")
            ):
                ui.label(str(index + 1)).classes("text-xs text-slate-400")
                with ui.element("div").classes("min-w-0"):
                    with ui.element("div").classes("flex items-center gap-1"):
                        ui.label(item["name"] or "Sem nome").classes(
                            "font-mono text-[13px] text-blue-100 truncate"
                        )
                        if item.get("required"):
                            ui.label("*").classes("text-red-400").props('title="Obrigatório"')
                    ui.label(item["source"]).classes("text-[11px] text-slate-400")
                badge(item["param_type"], TYPE_COLORS[item["param_type"]])
                ui.label(item.get("default_value") or "–").classes("font-mono text-xs truncate")
                ui.label(item.get("description") or "–").classes("text-xs text-slate-400 truncate")
                with ui.element("div").classes("flex justify-end"):
                    up = icon_button(
                        "chevron-up", "Mover para cima", lambda _, i=index: move(i, -1)
                    )
                    down = icon_button(
                        "chevron-down", "Mover para baixo", lambda _, i=index: move(i, 1)
                    )
                    up.set_enabled(index > 0)
                    down.set_enabled(index + 1 < len(params))
                    icon_button("pencil", "Editar parâmetro", lambda _, i=index: edit(i)).mark(
                        f"parameter-edit-{index}"
                    )
                    icon_button(
                        "trash-2", "Remover parâmetro", lambda _, i=index: remove(i), "f2-remove"
                    ).mark(f"parameter-remove-{index}")

    def copy_sql() -> None:
        if authorized():
            ui.clipboard.write(sql.value)
            notify("SQL copiado", type="positive")

    def wrap_lines() -> None:
        if authorized():
            sql.set_line_wrapping(not sql.line_wrapping)
            wrap.props(f'aria-pressed="{str(sql.line_wrapping).lower()}"')

    with ui.dialog().props("maximized persistent no-shake") as dialog:
        with ui.element("div").classes("f2-workspace"):
            with ui.element("header").classes("f2-topbar"):
                with ui.element("div").classes(PAGE + " flex items-center h-16 gap-3"):
                    icon_button("arrow-left", "Voltar para rotas", close, "-ml-2").mark(
                        "route-back"
                    )
                    ui.element("div").classes("h-5 w-px bg-slate-800 max-sm:hidden")
                    with ui.element("div").classes("f2-symbol flex max-sm:hidden"):
                        icon("database")
                    ui.label("Editar rota" if query_id else "Nova rota").classes(
                        "text-sm sm:text-base font-semibold text-white shrink-0"
                    )
                    header_method = method_badge(method).classes("f2-header-method")
                    header_path = ui.label(route_path).classes(
                        "max-md:hidden text-slate-400 text-xs font-mono truncate"
                    )
                    ui.element("div").classes("grow")
                    indicator = ui.label("Não salvo").classes("f2-unsaved")
                    indicator.set_visibility(False)
                    save_button = button(
                        "Salvar alterações" if query_id else "Salvar rota",
                        save,
                        "save",
                        classes="f2-save shrink-0",
                    ).mark("route-save")
                error = ui.label().props("role=alert").classes(PAGE + " text-red-300 pb-3")
                error.set_visibility(False)
            with ui.element("main").classes(
                PAGE + " grid grid-cols-1 lg:grid-cols-12 gap-6 lg:gap-8 items-start py-6 sm:py-8"
            ):
                with ui.element("div").classes("lg:col-span-8 min-w-0 grid gap-6"):
                    with ui.element("section").classes(PANEL):
                        with ui.element("div").classes("f2-card-head bg-slate-900/40"):
                            heading("Consulta SQL", "code-xml")
                            with ui.element("div").classes(ROW):
                                wrap = button(
                                    "Ajustar linhas", wrap_lines, "wrap-text", kind="tool"
                                )
                                wrap.props('aria-pressed="true"')
                                button("Copiar", copy_sql, "copy", kind="tool")
                        sql = (
                            ui.codemirror(
                                value=statement,
                                language="SQL",
                                theme="githubDark",
                                line_wrapping=True,
                                on_change=detect,
                            )
                            .classes("f2-editor w-full")
                            .mark("route-sql")
                        )
                        with ui.element("div").classes(
                            "flex flex-nowrap items-center justify-between gap-4 px-5 py-2 bg-[#0b101b] "
                            "border-t border-slate-800/60 font-mono text-[11px] text-slate-400"
                        ):
                            with ui.element("div").classes("flex flex-wrap gap-x-1"):
                                ui.label("Use")
                                ui.label(":NOME_PARAMETRO").classes("text-blue-400")
                                ui.label("para vincular variáveis dinâmicas")
                            line_count = ui.label().classes("shrink-0")
                        detection = (
                            ui.label().props("role=status aria-live=polite").classes("sr-only")
                        )
                    with ui.element("section").classes(PANEL):
                        with ui.element("div").classes("f2-card-head py-4"):
                            with ui.element("div"):
                                heading("Parâmetros da rota", "sliders-horizontal")
                                ui.label("Gerencie as entradas esperadas pela API.").classes(
                                    "text-xs text-slate-400 mt-0.5"
                                )
                            button("Novo parâmetro", add_parameter, "plus", kind="accent").mark(
                                "parameter-add"
                            )
                        parameter_slot = ui.element("div")
                with ui.element("aside").classes("lg:col-span-4 min-w-0 grid gap-6"):
                    with ui.element("section").classes(PANEL + " p-5 grid gap-4"):
                        with ui.element("div").classes("pb-3 border-b border-slate-800"):
                            heading("Configuração da rota", "route")
                        with form_field("Endpoint da API"):
                            with ui.element("div").classes("f2-endpoint flex"):
                                method_input = (
                                    ui.select(
                                        list(get_args(HTTPMethod)),
                                        value=method,
                                        on_change=change_method,
                                    )
                                    .props('borderless dense aria-label="Método"')
                                    .classes(f"tone-{METHOD_COLORS[method]} shrink-0")
                                    .mark("route-method")
                                )
                                path = (
                                    ui.input(
                                        value=route_path,
                                        placeholder="/minha-rota",
                                        on_change=detect,
                                    )
                                    .props('borderless dense aria-label="Caminho"')
                                    .classes("font-mono min-w-0 grow")
                                    .mark("route-path")
                                )
                        with form_field("Descrição"):
                            description = (
                                ui.textarea(
                                    value=initial.get("description", ""),
                                    placeholder="O que esta rota faz?",
                                    on_change=changed,
                                )
                                .props("outlined dense rows=3 aria-label=Descrição")
                                .classes("w-full")
                            )
                        with form_field("Tags"):
                            tags = (
                                ui.input(
                                    value=initial.get("tags", ""),
                                    placeholder="Ex. agenda, vendas",
                                    on_change=changed,
                                )
                                .props("outlined dense aria-label=Tags")
                                .classes("w-full")
                            )
                            ui.label("Separe as tags com vírgulas.").classes(
                                "mt-1.5 text-[11px] text-slate-400"
                            )
                        with ui.element("div").classes(
                            "flex justify-between gap-3 pt-4 border-t border-slate-800"
                        ):
                            with ui.element("div"):
                                ui.label("Rota ativa").classes(
                                    "text-xs font-semibold text-slate-200"
                                )
                                ui.label("Disponível na API e no Swagger.").classes(
                                    "text-[11px] text-slate-400 mt-0.5"
                                )
                            active = (
                                ui.switch(
                                    value=bool(initial.get("is_active", True)),
                                    on_change=changed,
                                )
                                .props('aria-label="Rota ativa"')
                                .mark("route-active")
                            )
                    if query_id is not None:
                        with ui.element("section").classes(
                            "p-5 rounded-2xl border border-red-900/40 bg-red-950/15 grid gap-3"
                        ):
                            with ui.element("div").classes(ROW + " text-red-400"):
                                icon("triangle-alert", "text-red-400")
                                ui.label("Zona de perigo").classes("text-sm font-semibold")
                            ui.label(
                                "A exclusão remove permanentemente a rota e todos os seus parâmetros."
                            ).classes("text-xs text-slate-400 leading-relaxed")
                            button(
                                "Excluir rota",
                                lambda: confirm_dialog(
                                    "Excluir rota?",
                                    f"A rota {initial['method']} {initial['route_path']} e seus "
                                    "parâmetros serão removidos permanentemente.",
                                    confirm_label="Excluir rota",
                                    on_confirm=remove_route,
                                ),
                                "trash-2",
                                kind="remove",
                            ).mark("route-delete")
            synchronize()
            with parameter_slot:
                parameter_list()
    dialog.on("hide", dialog.delete)
    dialog.open()
