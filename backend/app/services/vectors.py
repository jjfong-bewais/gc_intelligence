"""Búsqueda por vecinos más cercanos: pgvector en Postgres, fuerza bruta (numpy) en SQLite."""
from __future__ import annotations

import weakref

import numpy as np
import sqlalchemy as sa

from ..config import settings
from ..db import Vec

MAX_BRUTE_ROWS = 200_000

# Parámetros de pgvector para búsquedas filtradas (iterative_scan existe desde pgvector 0.8).
_PG_SETTINGS = (("hnsw.iterative_scan", "relaxed_order"), ("hnsw.ef_search", "100"))
_GUC_OK: dict[str, bool] = {}
_CFG_KEY = "_gc_vec_cfg"


def _probe_guc(conn: sa.Connection, name: str, value: str) -> None:
    """Primera vez: prueba si esta versión de pgvector conoce el parámetro (y lo deja aplicado)."""
    try:
        with conn.begin_nested():
            conn.execute(sa.text("SELECT set_config(:n, :v, true)"), {"n": name, "v": value})
        _GUC_OK[name] = True
    except Exception:
        _GUC_OK[name] = False


def _configure_pg(conn: sa.Connection) -> None:
    """Aplica los parámetros HNSW UNA vez por transacción (antes: 2 SAVEPOINT + set_config por búsqueda,
    ~7 viajes a la base por cada vector del perfil). `set_config(..., true)` dura lo que la transacción."""
    tx = conn.get_transaction()
    ref = conn.info.get(_CFG_KEY)
    if tx is not None and ref is not None and ref() is tx:
        return
    unknown = [(n, v) for n, v in _PG_SETTINGS if n not in _GUC_OK]
    for n, v in unknown:
        _probe_guc(conn, n, v)
    if not unknown:
        ok = [(n, v) for n, v in _PG_SETTINGS if _GUC_OK.get(n)]
        if ok:
            sql = "SELECT " + ", ".join(f"set_config(:n{i}, :v{i}, true)" for i in range(len(ok)))
            conn.execute(sa.text(sql), {k: x for i, (n, v) in enumerate(ok) for k, x in ((f"n{i}", n), (f"v{i}", v))})
    tx = conn.get_transaction()
    if tx is not None:
        conn.info[_CFG_KEY] = weakref.ref(tx)


def _qvec(vec: np.ndarray):
    return sa.cast(np.asarray(vec, dtype=np.float32), Vec(settings.embedding_dim, settings.pgvector_type))


def vector_search(
    conn: sa.Connection, table: sa.Table, key: sa.ColumnElement, q: np.ndarray, k: int,
    conds: tuple | list = (),
) -> list[tuple[str, float]]:
    """Devuelve [(clave, similitud coseno)] de mayor a menor."""
    emb = table.c.embedding
    if conn.dialect.name == "postgresql":
        dist = emb.op("<=>", return_type=sa.Float)(_qvec(q))
        _configure_pg(conn)
        rows = conn.execute(
            sa.select(key, dist.label("d")).where(emb.is_not(None), *conds).order_by(dist).limit(k)
        ).all()
        return [(r[0], 1.0 - float(r[1])) for r in rows]
    rows = conn.execute(
        sa.select(key, emb).where(emb.is_not(None), *conds).limit(MAX_BRUTE_ROWS)
    ).all()
    if not rows:
        return []
    mat = np.stack([r[1] for r in rows])
    sims = mat @ np.asarray(q, dtype=np.float32)
    order = np.argsort(-sims)[:k]
    return [(rows[i][0], float(sims[i])) for i in order]


def fetch_vectors(
    conn: sa.Connection, table: sa.Table, key: sa.ColumnElement, ids: list[str]
) -> dict[str, np.ndarray]:
    out: dict[str, np.ndarray] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for k, v in conn.execute(
            sa.select(key, table.c.embedding).where(key.in_(chunk), table.c.embedding.is_not(None))
        ):
            out[k] = v
    return out


def cosine_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Similitud coseno entre filas ya normalizadas."""
    return a @ b.T
