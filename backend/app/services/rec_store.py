"""Recomendaciones precalculadas por usuario.

Calcular el perfil (ganó/cotizó/👍 → vectores) es lo más pesado de una petición de «Para ti». Como solo cambia con
la ingesta diaria, un 👍/👎 o un cambio de NIT, se guarda el top-N por usuario y la petición se reduce a leerlo,
quitar lo que ya no está vigente / no cumple los filtros / ya es favorito, e hidratar.

- Se llena: (a) al vuelo en la primera petición (o si pasaron `recs_max_age_hours`), (b) por el workflow diario
  con `python -m app.cli precompute-recs`, para que el usuario llegue y ya esté listo.
- Se invalida: al dar 👍/👎 (`invalidate_user`) y al cambiar los NIT de la organización (`invalidate_org`).
- Guardar es «mejor esfuerzo»: si dos peticiones calculan a la vez, gana una y la otra usa su resultado en memoria."""
from __future__ import annotations

import logging
from datetime import timedelta

import sqlalchemy as sa

from ..config import settings
from ..db import utcnow
from ..models import app_user, favorite, org_supplier, tender, user_rec_meta, user_recommendation
from .recommend import build_profile, recommend_open
from .search import open_cond
from .timing import span

log = logging.getLogger("uvicorn.error")


def invalidate_user(conn: sa.Connection, user_id: int) -> None:
    conn.execute(sa.delete(user_recommendation).where(user_recommendation.c.user_id == user_id))
    conn.execute(sa.delete(user_rec_meta).where(user_rec_meta.c.user_id == user_id))


def invalidate_org(conn: sa.Connection, org_id: int) -> None:
    ids = list(conn.execute(sa.select(app_user.c.id).where(app_user.c.org_id == org_id)).scalars())
    for uid in ids:
        invalidate_user(conn, uid)


def _supplier_ids(conn: sa.Connection, org_id: int) -> list[str]:
    return list(conn.execute(sa.select(org_supplier.c.supplier_id).where(org_supplier.c.org_id == org_id)).scalars())


def compute_and_store(conn: sa.Connection, user_id: int, org_id: int, n: int | None = None) -> tuple[list[dict], int]:
    """Calcula el top-N sin filtros ni favoritos y lo guarda. Devuelve (recomendaciones, tamaño del perfil)."""
    n = n or settings.recs_store_size
    with span("perfil"):
        prof = build_profile(conn, _supplier_ids(conn, org_id), user_id)
    with span("recomendar"):
        recs = recommend_open(conn, prof, k=n, exclude=set())
    size = len(prof["vectors"])
    try:
        with span("guardar"), conn.begin_nested():
            invalidate_user(conn, user_id)
            if recs:
                conn.execute(sa.insert(user_recommendation), [
                    {"user_id": user_id, "ocid": r["ocid"], "rank": i, "score": r["score"], "reason": r["reason"]}
                    for i, r in enumerate(recs)])
            conn.execute(sa.insert(user_rec_meta).values(user_id=user_id, profile_size=size, n_stored=len(recs), computed_at=utcnow()))
    except sa.exc.IntegrityError:  # otra petición guardó primero: sirve igual
        log.info("rec_store: guardado concurrente para el usuario %s", user_id)
    return recs, size


def _stored(conn: sa.Connection, user_id: int) -> tuple[list[dict], int, int] | None:
    meta = conn.execute(sa.select(user_rec_meta).where(user_rec_meta.c.user_id == user_id)).mappings().first()
    if not meta or utcnow() - meta["computed_at"] > timedelta(hours=settings.recs_max_age_hours):
        return None
    rows = conn.execute(sa.select(user_recommendation.c.ocid, user_recommendation.c.score, user_recommendation.c.reason)
                        .where(user_recommendation.c.user_id == user_id).order_by(user_recommendation.c.rank)).all()
    return [{"ocid": o, "score": sc, "reason": rs} for o, sc, rs in rows], meta["profile_size"], meta["n_stored"]


def get_recommendations(conn: sa.Connection, user: dict, limit: int, conds: list | None = None) -> tuple[list[dict], int]:
    """Recomendaciones del usuario para la petición: (lista, tamaño del perfil)."""
    with span("leer"):
        stored = _stored(conn, user["id"])
    if stored is None:
        recs, size = compute_and_store(conn, user["id"], user["org_id"])
        n_stored = len(recs)
    else:
        recs, size, n_stored = stored
    favs = set(conn.execute(sa.select(favorite.c.ocid).where(favorite.c.user_id == user["id"])).scalars())
    with span("vigentes"):
        ocids = [r["ocid"] for r in recs]
        still = set(conn.execute(sa.select(tender.c.ocid).where(open_cond(), *(conds or []), tender.c.ocid.in_(ocids))).scalars()) if ocids else set()
    items = [r for r in recs if r["ocid"] in still and r["ocid"] not in favs]
    if len(items) < limit and n_stored >= settings.recs_store_size and (conds or favs or len(still) < len(ocids)):
        # La lista guardada se truncó y los filtros/favoritos/cierres se comieron lo que había: cálculo exacto.
        with span("exacto"):
            prof = build_profile(conn, _supplier_ids(conn, user["org_id"]), user["id"])
            return recommend_open(conn, prof, k=limit, exclude=favs, conds=conds), len(prof["vectors"])
    items = items[:limit]
    top = max((r["score"] for r in items), default=0) or 1.0
    return [{**r, "score": round(r["score"] / top, 3)} for r in items], size


def precompute_all(log_fn=print) -> dict:
    """Recalcula el top-N de todos los usuarios activos (una transacción por usuario). Lo corre el workflow diario."""
    from ..db import engine
    from . import open_index
    with engine.begin() as c:
        users = [(r[0], r[1]) for r in c.execute(sa.select(app_user.c.id, app_user.c.org_id).where(app_user.c.active.is_(True)))]
        open_index.index.refresh(c)  # carga la matriz una vez para todos
    done = failed = 0
    for uid, oid in users:
        try:
            with engine.begin() as c:
                compute_and_store(c, uid, oid)
            done += 1
        except Exception:
            failed += 1
            log.exception("rec_store: falló el usuario %s", uid)
    log_fn(f"recomendaciones precalculadas: {done} usuarios, {failed} con error")
    return {"ok": done, "failed": failed}
