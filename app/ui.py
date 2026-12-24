from __future__ import annotations

import hashlib
import hmac
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from nicegui import app as nicegui_app
from nicegui import ui

from .core.access_key_service import AccessKeyService
from .core.auth_service import AuthService
from .core.execution_service import execution_service
from .core.migrations import current_revision
from .core.query_service import QueryService
from .core.rate_limit import auth_rate_limiter
from .core.settings import get_settings
from .ui_components import (
    PAGE,
    PANEL,
    ROW,
    active_badge,
    alert,
    badge,
    brand,
    button,
    confirm_dialog,
    empty_state,
    form_field,
    format_timestamp,
    glyph,
    heading,
    icon,
    icon_button,
    install_theme,
    method_badge,
    notify,
    page_header,
    record_ui_audit,
    status_badge,
)
from .ui_editor import route_editor
from .ui_test_dialog import show_test

SESSION_SECONDS = 30 * 60
NAV_ITEMS = [
    ("dashboard", "Dashboard", "layout-dashboard"),
    ("routes", "Rotas", "route"),
    ("keys", "Access Keys", "key-round"),
    ("executions", "Execuções", "activity"),
    ("system", "Sistema", "server"),
]

logger = logging.getLogger(__name__)


def install_ui(fastapi_app: FastAPI) -> None:
    settings = get_settings()

    def signature(expiry: int) -> str:
        session_id = nicegui_app.storage.browser["id"]
        digest = hmac.new(
            settings.admin_api_key.encode(),
            f"fire2api-admin:{session_id}:{expiry}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return f"{expiry}.{digest}"

    def authenticated() -> bool:
        marker = str(nicegui_app.storage.user.get("admin_marker", ""))
        if not marker.isascii():
            return False
        try:
            expiry_text, _digest = marker.split(".", 1)
            expiry = int(expiry_text)
        except (ValueError, TypeError):
            return False
        return expiry > time.time() and hmac.compare_digest(signature(expiry), marker)

    def remote_address() -> str:
        try:
            request = ui.context.client.request
            return request.client.host if request.client else "unknown"
        except (AttributeError, RuntimeError):
            return "unknown"

    def audit_login_failure() -> None:
        try:
            record_ui_audit("auth.failure", "admin_ui", outcome="failure")
        except Exception as exc:
            logger.warning(
                "Falha ao registrar auditoria de autenticacao da UI error_type=%s",
                type(exc).__name__,
            )

    def login_page() -> None:
        with ui.element("main").classes("f2-login"):
            with ui.element("section").classes(PANEL + " max-w-sm p-7 sm:p-8 grid gap-5"):
                brand()
                with ui.column().classes("gap-1"):
                    ui.label("Acesse o painel").classes("text-2xl font-semibold tracking-tight")
                    ui.label("Use a chave administrativa configurada nesta instância.").classes(
                        "text-sm text-slate-400"
                    )
                with form_field("Chave administrativa"):
                    key = (
                        ui.input(
                            placeholder="Cole sua ADMIN_API_KEY",
                            password=True,
                            password_toggle_button=True,
                        )
                        .props(
                            "outlined dense autofocus autocomplete=current-password "
                            'aria-label="Chave administrativa"'
                        )
                        .classes("w-full")
                    )
                key.mark("login-key")
                error = (
                    ui.label()
                    .props('role="alert" aria-live="polite"')
                    .classes("text-sm text-red-300 empty:hidden")
                )

                def submit() -> None:
                    error.set_text("")
                    token = key.value
                    key.set_value("")
                    remote = remote_address()
                    retry_after = auth_rate_limiter.retry_after("admin_ui", remote)
                    if retry_after:
                        error.set_text(
                            f"Muitas tentativas. Tente novamente em {retry_after} segundos."
                        )
                        return
                    login_button.disable()
                    login_button.props("loading")
                    if not AuthService.validate_admin_token(token):
                        retry_after = auth_rate_limiter.register_failure("admin_ui", remote)
                        audit_login_failure()
                        error.set_text("A chave administrativa é inválida.")
                        login_button.enable()
                        if retry_after:
                            error.set_text(
                                "Muitas tentativas inválidas. "
                                f"Tente novamente em {retry_after} segundos."
                            )
                        login_button.props(remove="loading")
                        key.run_method("focus")
                        return
                    auth_rate_limiter.register_success("admin_ui", remote)
                    expiry = int(time.time()) + SESSION_SECONDS
                    nicegui_app.storage.user["admin_marker"] = signature(expiry)
                    ui.navigate.to("/")

                key.on("keydown.enter", submit)
                login_button = (
                    ui.button("Entrar", on_click=submit, icon=glyph("chevron-right"))
                    .props("unelevated no-caps size=md")
                    .classes("w-full")
                )
                login_button.mark("login-submit")
                ui.label("A chave não é armazenada na sessão do navegador.").classes(
                    "text-xs text-slate-400 text-center"
                )

    @ui.page("/")
    def admin_page() -> None:
        install_theme()
        if not authenticated():
            login_page()
            return

        page_marker = nicegui_app.storage.user["admin_marker"]
        section = "dashboard"

        def logout() -> None:
            nicegui_app.storage.user.clear()
            ui.navigate.to("/")

        def authorized() -> bool:
            if authenticated() and page_marker == nicegui_app.storage.user["admin_marker"]:
                return True
            notify("Sua sessão expirou. Entre novamente.", type="warning")
            ui.navigate.to("/")
            return False

        def navigate(target: str) -> None:
            nonlocal section
            if authorized():
                section = target
                main_content.refresh()
                ui.run_javascript("window.scrollTo(0, 0)")

        def navigation() -> None:
            def toggle_menu() -> None:
                menu.classes(toggle="open")

            with ui.element("header").classes("f2-topbar"):
                with ui.element("div").classes(PAGE + " h-16 flex items-center gap-4 lg:gap-8"):
                    icon_button("menu", "Navegação", toggle_menu, "lg:hidden -ml-2")
                    brand(compact=True)
                    with ui.element("nav").classes("f2-nav") as menu:
                        for key, label, symbol in NAV_ITEMS:
                            nav = button(
                                label,
                                lambda _, target=key: navigate(target),
                                symbol,
                                kind="link" if section == key else "quiet",
                            ).mark(f"nav-{key}")
                            if section == key:
                                nav.props("aria-current=page")
                    ui.element("div").classes("grow")
                    button("Sair", logout, "log-out", kind="quiet", classes="-mr-2").mark("logout")

        def dashboard_page() -> None:
            queries = QueryService.get_all_queries(summary_only=True)
            if not authorized():
                return
            active_keys = AccessKeyService.count_active_keys()
            if not authorized():
                return
            recent = execution_service.list_executions("admin", is_admin=True, limit=20)
            page_header(
                "Dashboard",
                "Visão geral da API e das últimas execuções.",
                action_label="Gerenciar rotas",
                action_icon="route",
                on_action=lambda: navigate("routes"),
            )
            metrics = [
                ("Rotas cadastradas", len(queries), "route"),
                ("Rotas ativas", sum(q["is_active"] for q in queries), "circle-check"),
                ("Access Keys ativas", active_keys, "key-round"),
                ("Execuções (até 20)", len(recent), "activity"),
            ]
            with ui.element("div").classes(PANEL + " grid grid-cols-2 lg:grid-cols-4 mb-6"):
                for label, count, symbol in metrics:
                    with ui.element("div").classes("f2-metric p-4 sm:p-6"):
                        with ui.element("div").classes(ROW + " text-slate-400 text-xs"):
                            icon(symbol)
                            ui.label(label)
                        ui.label(str(count)).classes("text-3xl font-semibold mt-2 tracking-tight")
            with ui.element("div").classes(PANEL):
                with ui.element("div").classes("f2-card-head"):
                    heading("Últimas execuções", "history")
                    button("Ver histórico", lambda: navigate("executions"), "activity", kind="tool")
                if not recent:
                    ui.label(
                        "As execuções aparecerão aqui quando uma rota for testada ou chamada."
                    ).classes("text-sm text-slate-400 text-center py-10 px-5")
                for row in recent[:5]:
                    execution_row(row, compact=True)

        def routes_page() -> None:
            def manage(query_id: int | None = None) -> None:
                route_editor(fastapi_app, authorized, main_content.refresh, query_id)

            page_header(
                "Rotas",
                "Cadastre e teste os comandos Firebird expostos pela API.",
                action_label="Nova rota",
                on_action=lambda: manage(),
            )
            with ui.element("div").classes(
                "grid grid-cols-2 md:grid-cols-[minmax(0,1fr)_160px_160px] gap-3 mb-5"
            ):
                with form_field("Buscar", "max-md:col-span-2"):
                    search = (
                        ui.input(
                            placeholder="Caminho, método ou tag",
                            on_change=lambda: route_list.refresh(),
                        )
                        .props('outlined dense clearable aria-label="Buscar rotas"')
                        .classes("w-full")
                        .mark("route-search")
                    )
                    with search.add_slot("prepend"):
                        icon("search", "text-slate-400")
                with form_field("Método"):
                    method_filter = (
                        ui.select(
                            ["Todos", "GET", "POST", "PUT", "PATCH", "DELETE"],
                            value="Todos",
                            on_change=lambda: route_list.refresh(),
                        )
                        .props('outlined dense aria-label="Filtrar por método"')
                        .classes("w-full")
                        .mark("route-method-filter")
                    )
                with form_field("Status"):
                    status_filter = (
                        ui.select(
                            ["Todos", "Ativas", "Inativas"],
                            value="Todos",
                            on_change=lambda: route_list.refresh(),
                        )
                        .props('outlined dense aria-label="Filtrar por status"')
                        .classes("w-full")
                        .mark("route-status-filter")
                    )

            @ui.refreshable
            def route_list() -> None:
                if not authorized():
                    return
                term = (search.value or "").strip().casefold()
                items = [
                    item
                    for item in QueryService.get_all_queries(summary_only=True)
                    if any(
                        term in str(item[field]).casefold()
                        for field in ("route_path", "method", "description", "tags")
                    )
                    and (method_filter.value == "Todos" or item["method"] == method_filter.value)
                    and (
                        status_filter.value == "Todos"
                        or item["is_active"] == (status_filter.value == "Ativas")
                    )
                ]
                if not items:
                    empty_state(
                        "Nenhuma rota encontrada",
                        "Ajuste os filtros ou crie uma nova rota.",
                        symbol="route",
                    )
                    return
                with ui.element("section").classes(PANEL):
                    with ui.element("div").classes("f2-card-head"):
                        heading("Endpoints", "route")
                        badge(f"{len(items)} rota{'s' if len(items) != 1 else ''}")
                    for item in items:
                        tags = [t.strip() for t in (item["tags"] or "").split(",") if t.strip()]
                        with ui.element("div").classes("f2-list-row flex-wrap"):
                            with ui.element("div").classes("grow min-w-0 basis-48"):
                                with ui.element("div").classes(ROW):
                                    method_badge(item["method"])
                                    ui.label(item["route_path"]).classes(
                                        "font-mono truncate text-blue-100"
                                    )
                                ui.label(item["description"] or "Sem descrição").classes(
                                    "text-xs text-slate-400 mt-1.5 truncate"
                                )
                            with ui.element("div").classes(ROW):
                                if tags:
                                    badge(tags[0]).classes("max-w-28 truncate")
                                    if len(tags) > 1:
                                        badge(f"+{len(tags) - 1}")
                                active_badge(item["is_active"])
                            with ui.element("div").classes(ROW + " max-sm:w-full"):
                                button(
                                    "Testar",
                                    lambda _, q=item["id"]: show_test(q, authorized),
                                    "play",
                                    kind="tool",
                                    classes="max-sm:grow",
                                ).mark(f"route-test-{item['id']}")
                                button(
                                    "Gerenciar",
                                    lambda _, q=item["id"]: manage(q),
                                    "sliders-horizontal",
                                    kind="accent",
                                    classes="max-sm:grow",
                                ).mark(f"route-manage-{item['id']}")

            route_list()

        def keys_page() -> None:
            items = AccessKeyService.list_keys()

            def show_secret(dialog: ui.dialog, token: str) -> None:
                if not authorized():
                    return

                def copy_key() -> None:
                    if authorized():
                        ui.clipboard.write(token)
                        notify("Chave copiada", type="positive")

                dialog.clear()
                with (
                    dialog.props("persistent"),
                    ui.element("section").classes("f2-dialog w-full max-w-xl p-6 grid gap-5"),
                ):
                    heading("Access Key criada", "key-round")
                    alert(
                        "Copie a chave agora. Ela não poderá ser exibida novamente.", kind="warning"
                    )
                    ui.label(token).classes("font-mono break-all bg-[#090d16] p-4 rounded-lg")
                    with ui.element("div").classes("flex flex-wrap gap-2 justify-end"):
                        button("Copiar chave", copy_key, "copy", kind="tool")

                        def acknowledge() -> None:
                            dialog.close()
                            main_content.refresh()

                        button("Já armazenei a chave", acknowledge, "check")

            def key_dialog(key: dict[str, Any] | None = None) -> None:
                if not authorized():
                    return

                def save() -> None:
                    if not authorized():
                        return
                    submit.disable()
                    try:
                        if key is None:
                            created = AccessKeyService.create_key(description=description.value)
                            record_ui_audit("access_key.create", "access_key", created["id"])
                        else:
                            AccessKeyService.update_key(
                                key["id"], description=description.value, is_active=active.value
                            )
                            record_ui_audit("access_key.update", "access_key", key["id"])
                    except Exception as exc:
                        logger.warning("Falha ao salvar chave error_type=%s", type(exc).__name__)
                        submit.enable()
                        notify("Não foi possível salvar a chave.", type="negative")
                        return
                    if key is None:
                        show_secret(dialog, created["plain_key"])
                    else:
                        dialog.close()
                        notify("Access Key atualizada", type="positive")
                        main_content.refresh()

                with (
                    ui.dialog() as dialog,
                    ui.element("section").classes("f2-dialog w-full max-w-md grid gap-5 p-6"),
                ):
                    heading("Editar Access Key" if key else "Criar Access Key", "key-round")
                    ui.label("Use uma descrição que identifique o consumidor desta chave.").classes(
                        "text-sm text-slate-400"
                    )
                    with form_field("Descrição"):
                        description = (
                            ui.input(
                                value=key["description"] if key else "",
                                placeholder="Ex. Integração do ERP",
                            )
                            .props("outlined dense autofocus maxlength=200 aria-label=Descrição")
                            .classes("w-full")
                            .mark("key-description")
                        )
                    if key:
                        active = ui.switch("Chave ativa", value=key["is_active"])
                    with ui.element("div").classes("flex flex-wrap justify-end gap-2"):
                        button("Cancelar", dialog.close, kind="quiet")
                        submit = button(
                            "Salvar" if key else "Criar chave", save, "save" if key else "plus"
                        )
                        submit.mark("key-create-confirm")
                dialog.on("hide", dialog.delete)
                dialog.open()

            def toggle(key: dict[str, Any]) -> None:
                def update() -> None:
                    if not authorized():
                        return
                    AccessKeyService.update_key(
                        key["id"],
                        description=key["description"],
                        is_active=not key["is_active"],
                    )
                    record_ui_audit("access_key.update", "access_key", key["id"])
                    notify(
                        "Access Key desativada" if key["is_active"] else "Access Key ativada",
                        type="positive",
                    )
                    main_content.refresh()

                if key["is_active"]:
                    confirm_dialog(
                        "Desativar Access Key?",
                        "Esta chave deixará de autenticar imediatamente.",
                        confirm_label="Desativar chave",
                        on_confirm=update,
                    )
                else:
                    update()

            def remove(key_id: int) -> None:
                if authorized():
                    AccessKeyService.delete_key(key_id)
                    record_ui_audit("access_key.delete", "access_key", key_id)
                    notify("Access Key excluída", type="positive")
                    main_content.refresh()

            page_header(
                "Access Keys",
                "Gerencie as credenciais usadas pelos consumidores das APIs.",
                action_label="Criar chave" if items else "Criar primeira chave",
                on_action=lambda: key_dialog(),
            )
            if not items:
                empty_state(
                    "Nenhuma Access Key",
                    "Crie uma chave para liberar o acesso às rotas.",
                    symbol="key-round",
                )
                return
            with ui.element("section").classes(PANEL):
                for key in items:
                    with ui.element("div").classes("f2-list-row flex-wrap"):
                        with ui.element("div").classes("grow min-w-0 basis-48"):
                            with ui.element("div").classes(ROW):
                                ui.label(key["description"] or "Sem descrição").classes(
                                    "truncate font-medium"
                                )
                                active_badge(key["is_active"])
                            ui.label(key["key_prefix"] + "…").classes(
                                "text-xs mt-1 text-slate-400 font-mono"
                            )
                        with ui.element("div").classes("flex flex-wrap gap-5 max-sm:w-full"):
                            for title, value in [
                                ("Requisições", str(key["usage_count"])),
                                ("Último uso", format_timestamp(key["last_used_at"])),
                                ("Criação", format_timestamp(key["created_at"])),
                            ]:
                                with ui.element("div").classes("text-xs"):
                                    ui.label(title).classes("text-slate-400 mb-1")
                                    ui.label(value)
                        with ui.element("div").classes(ROW):
                            button(
                                "Desativar" if key["is_active"] else "Ativar",
                                lambda _, k=key: toggle(k),
                                "lock" if key["is_active"] else "lock-open",
                                kind="tool",
                            )
                            button("Editar", lambda _, k=key: key_dialog(k), "pencil", kind="tool")
                            icon_button(
                                "trash-2",
                                "Excluir Access Key",
                                lambda _, kid=key["id"]: confirm_dialog(
                                    "Excluir Access Key?",
                                    "A chave deixará de funcionar e não poderá ser recuperada.",
                                    confirm_label="Excluir chave",
                                    on_confirm=lambda: remove(kid),
                                ),
                                "f2-remove",
                            )

        def execution_row(row: dict[str, Any], *, compact: bool = False) -> None:
            execution_id = row["execution_id"]

            def cancel() -> None:
                if not authorized():
                    return
                result = execution_service.request_cancel(
                    execution_id, owner_hash="admin-ui", is_admin=True
                )
                if result["ok"]:
                    record_ui_audit("execution.cancel", "execution", execution_id)
                    notify("Cancelamento solicitado", type="positive")
                else:
                    notify("Execução não encontrada ou finalizada", type="warning")
                main_content.refresh()

            with ui.element("div").classes("f2-list-row flex-wrap text-xs"):
                with ui.element("div").classes("grow min-w-0 basis-56"):
                    with ui.element("div").classes(ROW):
                        method_badge(row["http_method"])
                        ui.label(row["route_ref"]).classes("font-mono text-sm truncate")
                    if not compact:
                        ui.label(execution_id).classes("mt-1 text-slate-400 font-mono break-all")
                status_badge(row["status"])
                ui.label(f"Linhas: {row['affected_rows']}").classes("text-slate-300")
                ui.label(format_timestamp(row["created_at"]) + " UTC").classes("text-slate-400")
                if not compact and row["status"] in {"running", "queued"}:
                    button(
                        "Cancelar",
                        lambda: confirm_dialog(
                            "Cancelar execução?",
                            f"Interromper a execução {execution_id}?",
                            confirm_label="Solicitar cancelamento",
                            on_confirm=cancel,
                        ),
                        "circle-stop",
                        kind="remove",
                    ).mark("execution-cancel")

        def executions_page() -> None:
            rows = execution_service.list_executions("admin", is_admin=True, limit=200)
            page_header(
                "Execuções",
                "Acompanhe o histórico e cancele operações em andamento diretamente na lista.",
                action_label="Atualizar",
                action_icon="refresh-cw",
                on_action=main_content.refresh,
            )
            if not rows:
                empty_state(
                    "Nenhuma execução",
                    "O histórico aparecerá aqui após a primeira execução.",
                    symbol="history",
                )
                return

            @ui.refreshable
            def history(page: int = 1) -> None:
                if not authorized():
                    return
                with ui.element("div").classes(PANEL):
                    for row in rows[(page - 1) * 20 : page * 20]:
                        execution_row(row)
                    if len(rows) > 20:
                        with ui.element("div").classes(
                            "flex justify-center py-4 border-t border-slate-800"
                        ):
                            ui.pagination(
                                1,
                                (len(rows) + 19) // 20,
                                value=page,
                                direction_links=True,
                                on_change=lambda e: history.refresh(e.value),
                            ).props("max-pages=5")

            history()

        def system_page() -> None:
            page_header("Sistema", "Informações da instância e documentação da API.")
            with ui.element("section").classes(PANEL):
                for symbol, label, value in (
                    ("info", "Versão do Fire2API", settings.api_version),
                    ("database", "Revisão do metastore", current_revision() or "Não aplicada"),
                    (
                        "server",
                        "Firebird",
                        "Configurado" if settings.firebird_configured else "Não configurado",
                    ),
                ):
                    with ui.element("div").classes("f2-list-row justify-between"):
                        heading(label, symbol)
                        ui.label(value).classes("text-slate-300 text-sm")
                with ui.element("div").classes("f2-list-row justify-between"):
                    heading("Documentação", "book-open")
                    ui.link("Abrir Swagger", "/docs", new_tab=True).classes(
                        "text-blue-400 no-underline"
                    )

        @ui.refreshable
        def main_content() -> None:
            if not authorized():
                return
            navigation()
            with ui.element("main").classes(PAGE + " py-6 sm:py-8"):
                pages = {
                    "dashboard": dashboard_page,
                    "routes": routes_page,
                    "keys": keys_page,
                    "executions": executions_page,
                    "system": system_page,
                }
                pages[section]()

        main_content()

    storage_secret = hashlib.sha256(
        b"fire2api:nicegui:v1\0" + settings.admin_api_key.encode()
    ).hexdigest()
    ui.run_with(
        fastapi_app,
        storage_secret=storage_secret,
        title=settings.api_title,
        favicon=Path(__file__).parent / "assets" / "fire2api-logo.svg",
        language="pt-BR",
        dark=True,
        tailwind=True,
    )
