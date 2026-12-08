from __future__ import annotations

from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..db import get_conn
from ..models import award, bid, contract, document, favorite, feedback, tender, tender_item
from ..permissions import Perm, require
from ..services import interests, usage
from ..services.comparables import price_comparables
from ..services.search import Filters, build_conds, hydrate, iso, search_tenders
from ..services.vectors import vector_search

router = APIRouter(prefix="/tenders", tags=["tenders"])


class SearchBody(BaseModel):
    q: str = ""
    mode: str = "hybrid"
    filters: dict = {}
    sort: str = "recent"
    limit: int = 25
    offset: int = 0
    # Perfil de intereses: null = sin filtro, "profile" = el filtro por defecto, o la lista elegida.
    interests: Literal["profile"] | list[str] | None = None


@router.post("/search")
def search(body: SearchBody, request: Request, user=Depends(require(Perm.SEARCH)), conn=Depends(get_conn)):
    f = Filters.from_dict(body.filters)
    info, cond = interests.resolve_filter(conn, user["id"], body.interests, body.q)
    extra = [*build_conds(f), cond] if cond is not None else None
    hits, total = search_tenders(conn, body.q, body.mode, f, min(body.limit, 100), body.offset, body.sort,
                                 extra_conds=extra)
    usage.note(request, q=body.q.strip()[:300], mode=body.mode, sort=body.sort, offset=body.offset, total=total,
               filters={k: v for k, v in body.filters.items() if v not in (None, "", [], {}, False)},
               used_embedding=bool(body.q.strip()) and body.mode in ("semantic", "hybrid"),
               interests=info["source"] if info else None)
    return {"total": total, "items": hydrate(conn, hits, user["id"]), "interests": info}


def _by_nog(conn, nog: str) -> str:
    # También acepta el OCID: los correos enviados antes enlazaban a /tenders/<ocid>.
    cond = tender.c.nog == int(nog) if nog.isdecimal() else tender.c.ocid == nog
    ocid = conn.execute(sa.select(tender.c.ocid).where(cond)).scalar()
    if not ocid:
        raise HTTPException(404, "Concurso no encontrado")
    return ocid


@router.get("/{nog}")
def detail(nog: str, request: Request, user=Depends(require(Perm.SEARCH)), conn=Depends(get_conn)):
    ocid = _by_nog(conn, nog)
    base = hydrate(conn, [{"ocid": ocid}], user["id"])[0]
    usage.note(request, nog=base["nog"])
    items = conn.execute(sa.select(tender_item).where(tender_item.c.ocid == ocid).order_by(tender_item.c.idx)).mappings().all()
    return {
        **base,
        "items": [{"id": i["id"], "description": i["description"], "unspsc": i["unspsc"],
                   "quantity": i["quantity"], "unit": i["unit"]} for i in items],
        "bids": [dict(r) | {"date": iso(r.get("date"))} for r in conn.execute(
            sa.select(bid.c.supplier_id, bid.c.supplier_name, bid.c.amount, bid.c.status, bid.c.date).where(bid.c.ocid == ocid)).mappings()],
        "awards": [dict(r) | {"date": iso(r.get("date"))} for r in conn.execute(
            sa.select(award.c.supplier_id, award.c.supplier_name, award.c.amount, award.c.status_details, award.c.date).where(award.c.ocid == ocid)).mappings()],
        "contracts": [dict(r) for r in conn.execute(sa.select(contract.c.number, contract.c.amount).where(contract.c.ocid == ocid)).mappings()],
        "documents": [dict(r) for r in conn.execute(sa.select(document.c.doc_type, document.c.title, document.c.url).where(document.c.ocid == ocid)).mappings()],
    }


@router.get("/{nog}/similar")
def similar(nog: str, status: str = Query("awarded"), limit: int = 12, user=Depends(require(Perm.SEARCH)), conn=Depends(get_conn)):
    ocid = _by_nog(conn, nog)
    vec = conn.execute(sa.select(tender.c.embedding).where(tender.c.ocid == ocid)).scalar()
    if vec is None:
        return {"items": []}
    conds = [tender.c.ocid != ocid]
    f = Filters(status=status if status in ("open", "awarded", "evaluation", "unsuccessful") else "all")
    hits = vector_search(conn, tender, tender.c.ocid, vec, limit, conds + build_conds(f))
    return {"items": hydrate(conn, [{"ocid": o, "score": s, "reason": f"similitud {s:.2f}"} for o, s in hits], user["id"])}


@router.get("/{nog}/price-comparables")
def comparables(nog: str, user=Depends(require(Perm.SEARCH)), conn=Depends(get_conn)):
    return price_comparables(conn, _by_nog(conn, nog))


@router.get("/{nog}/competitors")
def competitors(nog: str, user=Depends(require(Perm.SEARCH)), conn=Depends(get_conn)):
    """Quién suele ganar en la misma clase UNSPSC y con la misma entidad compradora."""
    ocid = _by_nog(conn, nog)
    t = conn.execute(sa.select(tender.c.unspsc_main, tender.c.buyer_name).where(tender.c.ocid == ocid)).first()
    cls = (t[0] or "")[:6]

    def top(extra) -> list[dict]:
        rows = conn.execute(
            sa.select(award.c.supplier_id, award.c.supplier_name, sa.func.count(sa.distinct(award.c.ocid)), sa.func.sum(award.c.amount))
            .select_from(award.join(tender, tender.c.ocid == award.c.ocid))
            .where(award.c.ocid != ocid, award.c.supplier_id.is_not(None), extra)
            .group_by(award.c.supplier_id, award.c.supplier_name)
            .order_by(sa.desc(sa.func.count(sa.distinct(award.c.ocid))), sa.desc(sa.func.sum(award.c.amount))).limit(8)).all()
        return [{"id": r[0], "name": r[1], "n": r[2], "amount": float(r[3] or 0)} for r in rows]

    return {
        "unspsc_class": cls or None,
        "in_class": top(tender.c.unspsc_main.like(f"{cls}%")) if cls else [],
        "with_buyer": top(tender.c.buyer_name == t[1]) if t[1] else [],
    }
