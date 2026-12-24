from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal

from nicegui import ui

from .core.audit import record_admin_audit

PAGE = "w-full max-w-7xl mx-auto px-4 sm:px-6 lg:px-8"
PANEL = "w-full min-w-0 overflow-hidden rounded-2xl border border-slate-800/80 bg-[#111827]"
ROW = "flex items-center gap-2 min-w-0"
METHOD_COLORS = {
    "GET": "emerald",
    "POST": "blue",
    "PUT": "amber",
    "PATCH": "purple",
    "DELETE": "red",
}
STATUS = {
    "queued": ("Na fila", "slate"),
    "running": ("Em execução", "blue"),
    "cancel_requested": ("Cancelamento solicitado", "amber"),
    "completed": ("Concluída", "emerald"),
    "failed": ("Falhou", "red"),
    "canceled": ("Cancelada", "slate"),
    "timeout": ("Tempo esgotado", "amber"),
}


def record_ui_audit(
    action: str, resource: str, resource_id: object | None = None, *, outcome: str = "success"
) -> None:
    """Correlate WebSocket actions with the initial page request, without storing its data."""
    request = ui.context.client.request
    remote = request.client.host if request and request.client else "unknown"
    request_id = getattr(request.state, "request_id", None) if request else None
    record_admin_audit(
        action,
        resource,
        resource_id,
        request_id=request_id or uuid.uuid4().hex,
        remote_addr_hash="sha256:" + hashlib.sha256(remote.encode()).hexdigest(),
        outcome=outcome,
    )


def install_theme() -> None:
    ui.add_head_html('<link rel="stylesheet" href="/assets/panel.css">')
    ui.colors(
        primary="#2563eb",
        secondary="#94a3b8",
        positive="#34d399",
        negative="#f87171",
        warning="#fbbf24",
    )


def notify(message: str, *, type: Literal["positive", "negative", "warning"]) -> None:
    ui.notify(message, type=type, position="bottom-right", timeout=3000, classes=f"f2-toast-{type}")


def glyph(name: str) -> str:
    return f"svguse:/assets/icons.svg#{name}|0 0 24 24"


def icon(name: str, classes: str = "text-blue-400") -> None:
    ui.icon(glyph(name)).classes(f"shrink-0 text-base {classes}").props("aria-hidden=true")


def button(
    label: str,
    on_click: Callable,
    symbol: str | None = None,
    *,
    kind: str = "primary",
    classes: str = "",
) -> ui.button:
    return (
        ui.button(
            label,
            icon=glyph(symbol) if symbol else None,
            color=None,
            on_click=on_click,
        )
        .props("unelevated no-caps")
        .classes(f"f2-btn f2-{kind} {classes}")
    )


def icon_button(
    symbol: str,
    label: str,
    on_click: Callable,
    classes: str = "",
) -> ui.button:
    return (
        ui.button(
            icon=glyph(symbol),
            color=None,
            on_click=on_click,
        )
        .props(f'flat dense aria-label="{label}" title="{label}"')
        .classes(f"f2-icon {classes}")
    )


def brand(*, compact: bool = False) -> None:
    with ui.element("div").classes(ROW + " shrink-0"):
        ui.image("/assets/fire2api-logo.svg").props('alt="" fit=contain').classes("w-8 h-8")
        with ui.element("div"):
            ui.label("Fire2API").classes("text-lg font-semibold tracking-tight text-white")
            if not compact:
                ui.link("By Markware", "https://markware.com.br", new_tab=True).classes(
                    "text-xs text-slate-400 no-underline hover:text-blue-400"
                )


@contextmanager
def form_field(label: str, classes: str = "") -> Iterator[None]:
    with ui.element("div").classes(f"w-full min-w-0 {classes}"):
        ui.label(label).classes("text-xs font-medium text-slate-300 mb-1.5")
        yield


def page_header(
    title: str,
    subtitle: str,
    *,
    action_label: str | None = None,
    action_icon: str = "plus",
    on_action: Callable | None = None,
) -> None:
    with ui.element("div").classes("flex items-center justify-between gap-4 flex-wrap mb-6"):
        with ui.element("div").classes("min-w-0"):
            ui.label(title).classes("text-2xl font-semibold tracking-tight text-white").props(
                "role=heading aria-level=1"
            )
            ui.label(subtitle).classes("text-sm text-slate-400 mt-1")
        if action_label and on_action:
            button(action_label, on_action, action_icon)


def heading(title: str, symbol: str) -> None:
    with ui.element("div").classes(ROW):
        icon(symbol)
        ui.label(title).classes("text-sm font-semibold text-white").props(
            "role=heading aria-level=2"
        )


def empty_state(title: str, description: str, *, symbol: str = "inbox") -> None:
    with ui.element("div").classes(PANEL + " text-center py-12 px-5"):
        ui.icon(glyph(symbol)).classes("text-3xl text-slate-400")
        ui.label(title).classes("mt-3 text-base font-semibold")
        ui.label(description).classes("mt-1 text-sm text-slate-400")


def alert(message: str, *, kind: str = "info") -> None:
    symbols = {"success": "shield-check", "warning": "key-round", "error": "triangle-alert"}
    with ui.element("div").classes(f"f2-alert f2-alert-{kind} w-full flex gap-3 px-4 py-3"):
        ui.icon(glyph(symbols.get(kind, "info"))).classes("text-lg shrink-0")
        ui.label(message).classes("text-sm whitespace-normal break-words min-w-0")


def badge(text: str, tone: str = "slate") -> ui.label:
    return ui.label(text).classes(f"f2-badge tone-{tone}")


def method_badge(method: str) -> ui.label:
    return badge(method, METHOD_COLORS[method])


def status_badge(status: str) -> None:
    badge(*STATUS.get(status, (status, "slate")))


def active_badge(active: bool) -> None:
    badge("Ativa" if active else "Inativa", "emerald" if active else "slate")


def confirm_dialog(
    title: str,
    message: str,
    *,
    confirm_label: str,
    on_confirm: Callable[[], Any],
) -> None:
    with ui.dialog() as dialog, ui.element("section").classes("f2-dialog w-full max-w-md p-6"):
        with ui.element("div").classes(
            "flex w-11 h-11 items-center justify-center rounded-full bg-red-500/10 mb-4"
        ):
            icon("triangle-alert", "text-red-400")
        ui.label(title).classes("text-lg font-semibold text-white")
        ui.label(message).classes("text-sm text-slate-400 mt-2 break-words")
        with ui.element("div").classes("flex justify-end flex-wrap gap-2 mt-6"):
            button("Cancelar", dialog.close, kind="quiet").mark("confirm-cancel")

            def apply() -> None:
                dialog.close()
                on_confirm()

            button(confirm_label, apply, kind="danger").mark("confirm-apply")
    dialog.on("hide", dialog.delete)
    dialog.open()


def format_timestamp(value: Any) -> str:
    if value in (None, ""):
        return "Nunca"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return str(value)
