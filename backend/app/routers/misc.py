from __future__ import annotations

import time

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from ..config import settings
from ..db import get_conn
from ..models import ingest_file, saved_search, tender, tender_item, party
from ..permissions import Perm, require
from ..security import current_user, read_link
from ..services import usage
from ..services.alerts import run_all
from ..services.embeddings import embed_pending
from ..services.open_index import index
from ..services.search import FACET_COLUMNS, NONE_VALUE, accepting_cond, open_cond
from ..services.text import normalize
from .workspace import save_feedback

router = APIRouter(tags=["misc"])


@router.get("/health")
def health(conn=Depends(get_conn)):
    conn.execute(sa.text("select 1"))
    return {"ok": True, "mode": settings.gc_mode}


@router.get("/warmup")
def warmup(conn=Depends(get_conn)):
    """Sin sesión. Lo llama la pantalla de login: despierta la API y la base (Neon) y arranca la carga del
    índice de vigentes mientras la persona escribe su contraseña, de modo que su primera pantalla ya esté lista."""
    conn.execute(sa.text("select 1"))
    index.get(conn, block=False)
    return {"ok": True, "index_ready": index.ready}


@router.get("/catalogs/classes")
def classes(user=Depends(current_user), conn=Depends(get_conn)):
    rows = conn.execute(
        sa.select(sa.func.substr(tender_item.c.unspsc, 1, 6).label("c"), sa.func.min(tender_item.c.description), sa.func.count().label("n"))
        .where(tender_item.c.unspsc != "").group_by("c").order_by(sa.desc("n")).limit(200)).all()
    return {"items": [{"code": c, "label": (d or "")[:60], "count": n} for c, d, n in rows]}


_FACETS_CACHE: dict = {"t": 0.0, "data": None}
FACETS_TTL = 900


@router.get("/catalogs/facets")
def facets(user=Depends(current_user), conn=Depends(get_conn)):
    """Valores posibles (y conteo total) de cada filtro de selección múltiple. Caché 15 min."""
    if _FACETS_CACHE["data"] is not None and time.time() - _FACETS_CACHE["t"] < FACETS_TTL:
        return _FACETS_CACHE["data"]
    out = {}
    for key, col in FACET_COLUMNS.items():
        rows = conn.execute(sa.select(col, sa.func.count().label("n")).group_by(col).order_by(sa.desc("n")).limit(300)).all()
        out[key] = [{"value": v if v is not None else NONE_VALUE, "count": n} for v, n in rows]
    _FACETS_CACHE.update(t=time.time(), data=out)
    return out


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


@router.get("/data-coverage")
def data_coverage(user=Depends(current_user), conn=Depends(get_conn)):
    """Qué datos hay disponibles: rango de publicación, última actualización y conteos (para la Guía)."""
    first, last = conn.execute(sa.select(sa.func.min(tender.c.published_at), sa.func.max(tender.c.published_at))).one()
    updated = conn.execute(sa.select(sa.func.max(ingest_file.c.processed_at))).scalar()
    return {
        "first_published": _iso(first),
        "last_published": _iso(last),
        "updated_at": _iso(updated),
        "tenders": conn.execute(sa.select(sa.func.count()).select_from(tender)).scalar() or 0,
        "open": conn.execute(sa.select(sa.func.count()).select_from(tender).where(open_cond())).scalar() or 0,
        "accepting": conn.execute(sa.select(sa.func.count()).select_from(tender).where(accepting_cond())).scalar() or 0,
        "awarded": conn.execute(sa.select(sa.func.count()).select_from(tender).where(tender.c.status == "complete")).scalar() or 0,
        "buyers": conn.execute(sa.select(sa.func.count(sa.distinct(tender.c.buyer_name)))).scalar() or 0,
        "demo": settings.gc_mode == "demo",
    }


@router.get("/catalogs/buyers")
def buyers(q: str = "", user=Depends(current_user), conn=Depends(get_conn)):
    stmt = sa.select(tender.c.buyer_name, sa.func.count().label("n")).where(tender.c.buyer_name != "")
    if q.strip():
        stmt = stmt.where(tender.c.buyer_norm.like(f"%{normalize(q)}%"))
    rows = conn.execute(stmt.group_by(tender.c.buyer_name).order_by(sa.desc("n")).limit(20)).all()
    return {"items": [{"name": n, "count": c} for n, c in rows]}


@router.get("/admin/status")
def status(user=Depends(require(Perm.ADMIN)), conn=Depends(get_conn)):
    files = conn.execute(sa.select(ingest_file).order_by(ingest_file.c.key)).mappings().all()
    return {
        "tenders": conn.execute(sa.select(sa.func.count()).select_from(tender)).scalar(),
        "open": conn.execute(sa.select(sa.func.count()).select_from(tender).where(open_cond())).scalar(),
        "without_embedding": conn.execute(sa.select(sa.func.count()).select_from(tender).where(tender.c.embedding.is_(None))).scalar(),
        "files": [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(f).items()} for f in files],
        "embeddings": settings.embeddings_provider, "mail": settings.mail_provider, "mode": settings.gc_mode,
    }


@router.post("/admin/alerts/run")
def admin_alerts(user=Depends(require(Perm.ADMIN)), conn=Depends(get_conn)):
    return run_all(conn, force=True)


@router.post("/admin/embed")
def admin_embed(user=Depends(require(Perm.ADMIN)), conn=Depends(get_conn)):
    return embed_pending(conn)


def _page(msg: str) -> HTMLResponse:
    return HTMLResponse(f'<meta charset="utf-8"><body style="font-family:system-ui;max-width:480px;margin:15vh auto;text-align:center">'
                        f'<h3>{msg}</h3><p><a href="{settings.app_url}">Ir a la plataforma</a></p></body>')


@router.get("/links/{kind}", include_in_schema=False)
def link(kind: str, t: str, request: Request, conn=Depends(get_conn)):
    p = read_link(t)
    if not p or p.get("k") != kind:
        return _page("Enlace inválido o vencido")
    usage.note(request, user_id=p.get("u"), action=f"email_{kind}", signal=p.get("s"), context=p.get("c"))
    if kind == "feedback":
        save_feedback(conn, int(p["u"]), p["o"], int(p["s"]), context=p.get("c", "email"))
        return _page("¡Gracias! Registramos tu opinión." if int(p["s"]) > 0 else "Anotado: te mostraremos menos como este.")
    if kind == "unsubscribe":
        conn.execute(sa.update(saved_search).where(saved_search.c.id == int(p["s"])).values(active=False))
        return _page("Alerta pausada. Puedes reactivarla en la plataforma.")
    return _page("Enlace inválido")
