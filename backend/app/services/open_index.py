"""Índice en memoria de los concursos vigentes: matriz (N × dim) con sus embeddings.

Por qué existe: con ~6 000 vigentes, `perfil @ matriz.T` en numpy tarda ~3 ms, mientras que hacer una búsqueda
HNSW por cada vector del perfil son decenas de viajes a la base. La matriz pesa ~13 MB (float32).

Frescura (stale-while-revalidate): una petición nunca espera la recarga. Si pasó `open_index_ttl_seconds` desde
la última revisión, dispara un hilo que compara una firma barata (conteo, max(updated_at), max(emb_hash)); si cambió,
descarga solo los embeddings de los concursos nuevos o modificados. La petición sigue con la versión anterior.
Nada corre por temporizador: si nadie usa la API, Neon puede seguir suspendido.

En SQLite (demo/pruebas) la primera carga es síncrona; en Postgres corre en segundo plano y, mientras no esté
lista, quien llama usa la búsqueda vectorial en la base (camino lento pero correcto)."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

import numpy as np
import sqlalchemy as sa

from ..config import settings
from ..models import tender
from .search import open_cond
from .vectors import fetch_vectors

log = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class Snapshot:
    ids: list[str]
    pos: dict[str, int]
    mat: np.ndarray  # (N, dim) float32, filas normalizadas
    classes: list[str | None]  # unspsc_main de cada fila
    stamps: dict[str, tuple]  # ocid -> (updated_at, emb_hash): detecta filas cambiadas
    signature: tuple
    loaded_at: float = field(default_factory=time.time)


def _base_where():
    return [open_cond(), tender.c.embedding.is_not(None)]


def _signature(conn: sa.Connection) -> tuple:
    row = conn.execute(sa.select(sa.func.count(), sa.func.max(tender.c.updated_at), sa.func.max(tender.c.emb_hash))
                       .where(*_base_where())).one()
    return tuple(row)


def _build(conn: sa.Connection, prev: Snapshot | None, sig: tuple) -> Snapshot:
    light = conn.execute(sa.select(tender.c.ocid, tender.c.updated_at, tender.c.emb_hash, tender.c.unspsc_main)
                         .where(*_base_where()).order_by(tender.c.ocid)).all()
    ids = [r[0] for r in light]
    stamps = {r[0]: (r[1], r[2]) for r in light}
    classes = [r[3] for r in light]
    reuse = {} if prev is None else {o: i for o, i in prev.pos.items() if prev.stamps.get(o) == stamps.get(o)}
    todo = [o for o in ids if o not in reuse]
    fresh = fetch_vectors(conn, tender, tender.c.ocid, todo) if todo else {}
    dim = prev.mat.shape[1] if prev is not None and prev.mat.shape[0] else (
        len(next(iter(fresh.values()))) if fresh else settings.embedding_dim)
    mat = np.zeros((len(ids), dim), dtype=np.float32)
    keep = np.ones(len(ids), dtype=bool)
    for i, o in enumerate(ids):
        if o in reuse:
            mat[i] = prev.mat[reuse[o]]
        elif o in fresh:
            mat[i] = fresh[o]
        else:  # perdió el embedding entre la firma y la descarga: se omite
            keep[i] = False
    if not keep.all():
        idx = np.flatnonzero(keep)
        mat = mat[idx]
        ids = [ids[i] for i in idx]
        classes = [classes[i] for i in idx]
        stamps = {o: stamps[o] for o in ids}
    return Snapshot(ids=ids, pos={o: i for i, o in enumerate(ids)}, mat=mat, classes=classes, stamps=stamps, signature=sig)


class OpenIndex:
    def __init__(self) -> None:
        self._snap: Snapshot | None = None
        self._checked_at = 0.0
        self._lock = threading.Lock()  # una sola recarga a la vez
        self._bg: threading.Thread | None = None

    # -------------------------------------------------------------- uso
    def get(self, conn: sa.Connection | None = None, block: bool = False) -> Snapshot | None:
        """Devuelve la instantánea vigente o None si aún no hay (el llamador usa el camino lento).
        `block=True` carga de forma síncrona con `conn` si no existe (SQLite, CLI y pruebas)."""
        snap = self._snap
        if snap is None:
            if block and conn is not None:
                return self.refresh(conn)
            self.kick()
            return None
        if time.monotonic() - self._checked_at > settings.open_index_ttl_seconds:
            self.kick()
        return snap

    def refresh(self, conn: sa.Connection) -> Snapshot:
        """Revisa la firma y recarga lo cambiado. Bloquea a quien lo llame."""
        with self._lock:
            prev = self._snap
            sig = _signature(conn)
            if prev is None or sig != prev.signature:
                t0 = time.perf_counter()
                snap = _build(conn, prev, sig)
                self._snap = snap
                log.info("open_index: %d vigentes (%.1f MB) en %.0f ms", len(snap.ids), snap.mat.nbytes / 1e6,
                         (time.perf_counter() - t0) * 1000)
            self._checked_at = time.monotonic()
            return self._snap  # type: ignore[return-value]

    def kick(self) -> None:
        """Lanza (si no hay una) la revisión en segundo plano con su propia conexión."""
        if self._bg is not None and self._bg.is_alive():
            return

        def run() -> None:
            from ..db import engine
            try:
                with engine.connect() as c:
                    self.refresh(c)
            except Exception:  # la base puede estar despertando (Neon): se reintenta en la próxima petición
                log.exception("open_index: no se pudo actualizar")
                self._checked_at = time.monotonic() - settings.open_index_ttl_seconds + 5  # reintento en ~5 s

        self._bg = threading.Thread(target=run, name="open-index", daemon=True)
        self._bg.start()

    def reset(self) -> None:
        with self._lock:
            self._snap = None
            self._checked_at = 0.0

    @property
    def ready(self) -> bool:
        return self._snap is not None


index = OpenIndex()
