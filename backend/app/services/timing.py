"""Medición de tiempos por petición: encabezado `Server-Timing` (se ve en DevTools → Network → Timing).

- `db`: tiempo total y número de consultas SQL de la petición (un número alto de consultas es la señal
  clásica de latencia de red hacia la base: cada consulta paga un viaje de ida y vuelta).
- Tramos propios con `with span("nombre"):` (p. ej. perfil, búsqueda, hidratación).
- `total`: duración de la petición dentro de la app (sin red del navegador ni arranque en frío de Fly).

Desactivar con SERVER_TIMING=false. El costo es de microsegundos por consulta."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event

from ..config import settings

API_PREFIX = "/api/v1"


class Timings:
    __slots__ = ("spans", "db_n", "db_ms", "t0")

    def __init__(self) -> None:
        self.spans: list[tuple[str, float]] = []
        self.db_n = 0
        self.db_ms = 0.0
        self.t0 = time.perf_counter()

    def header(self) -> str:
        parts = [f"total;dur={(time.perf_counter() - self.t0) * 1000:.1f}",
                 f'db;dur={self.db_ms:.1f};desc="{self.db_n} consultas"']
        parts += [f"{name};dur={ms:.1f}" for name, ms in self.spans]
        return ", ".join(parts)


_current: ContextVar[Timings | None] = ContextVar("gc_timings", default=None)


def current() -> Timings | None:
    return _current.get()


@contextmanager
def span(name: str):
    """Mide un tramo y lo agrega al encabezado. Sin efecto fuera de una petición."""
    t = _current.get()
    t0 = time.perf_counter()
    try:
        yield
    finally:
        if t is not None:
            t.spans.append((name.replace(" ", "_"), (time.perf_counter() - t0) * 1000))


_installed = False


def install(engine) -> None:
    """Cuenta consultas y tiempo de base de datos de la petición en curso (idempotente)."""
    global _installed
    if _installed:
        return
    _installed = True

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        context._gc_t0 = time.perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):
        t = _current.get()
        t0 = getattr(context, "_gc_t0", None)
        if t is not None and t0 is not None:
            t.db_n += 1
            t.db_ms += (time.perf_counter() - t0) * 1000


class TimingMiddleware:
    """ASGI puro (no BaseHTTPMiddleware): añade Server-Timing sin copiar el cuerpo de la respuesta."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(API_PREFIX) or not settings.server_timing:
            return await self.app(scope, receive, send)
        t = Timings()
        token = _current.set(t)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"server-timing", t.header().encode()))
                headers.append((b"timing-allow-origin", b"*"))  # permite leerlo con performance.getEntries() en la web
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _current.reset(token)
