"""Recomendaciones: concursos vigentes parecidos al historial de un proveedor,
ajustados por el feedback (like/dislike) del usuario."""
from __future__ import annotations

from collections import Counter

import numpy as np
import sqlalchemy as sa

from ..db import IS_PG, utcnow
from ..models import award, bid, feedback, inventory_item, tender, tender_item
from . import open_index
from .search import open_cond
from .text import unspsc_class
from .timing import span
from .vectors import fetch_vectors, vector_search

HALF_LIFE_DAYS = 180.0
MAX_PROFILE = 40


def _decay(age_days: float) -> float:
    return 0.5 ** (max(age_days, 0) / HALF_LIFE_DAYS)


def build_profile(conn: sa.Connection, supplier_ids: list[str], user_id: int | None) -> dict:
    """Perfil = vectores de lo que el proveedor ganó (peso 1), cotizó (0.5) y de lo que gustó."""
    now = utcnow()
    weights: dict[str, tuple[float, str]] = {}  # ocid -> (peso, origen)
    if supplier_ids:
        for ocid, d in conn.execute(
            sa.select(award.c.ocid, sa.func.max(award.c.date)).where(award.c.supplier_id.in_(supplier_ids)).group_by(award.c.ocid)
        ):
            age = (now - d).days if d else 90
            weights[ocid] = (1.0 * _decay(age), "ganó")
        for ocid, d in conn.execute(
            sa.select(bid.c.ocid, sa.func.max(bid.c.date)).where(bid.c.supplier_id.in_(supplier_ids)).group_by(bid.c.ocid)
        ):
            if ocid not in weights:
                age = (now - d).days if d else 90
                weights[ocid] = (0.5 * _decay(age), "cotizó")
    negatives: list[str] = []
    if user_id:
        for ocid, sig in conn.execute(sa.select(feedback.c.ocid, feedback.c.signal).where(feedback.c.user_id == user_id)):
            if sig > 0:
                weights[ocid] = (1.0, "te gustó")
            else:
                negatives.append(ocid)
                weights.pop(ocid, None)
    if not weights:
        return {"vectors": [], "negatives": [], "classes": Counter()}

    vecs = fetch_vectors(conn, tender, tender.c.ocid, list(weights))
    ordered = sorted((o for o in weights if o in vecs), key=lambda o: -weights[o][0])
    kept: list[str] = []
    for o in ordered:  # descarta casi-duplicados para diversificar
        if all(float(vecs[o] @ vecs[x]) < 0.92 for x in kept):
            kept.append(o)
        if len(kept) >= MAX_PROFILE:
            break
    meta = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        sa.select(tender.c.ocid, tender.c.title, tender.c.nog, tender.c.unspsc_main).where(tender.c.ocid.in_(list(weights))))}
    classes = Counter(meta[o][2] for o in weights if o in meta and meta[o][2])
    return {
        "vectors": [(vecs[o], weights[o][0], weights[o][1], meta.get(o, ("", 0, ""))) for o in kept],
        "negatives": negatives, "classes": classes,
    }


def recommend_open(
    conn: sa.Connection, profile: dict, k: int = 30, exclude: set[str] | None = None, per_vector: int = 40,
    conds: list | None = None, base=None,
) -> list[dict]:
    """Concursos vigentes parecidos al perfil; el score es la mejor similitud ponderada.
    `conds`: filtros duros adicionales; `base`: condición de vigencia (por defecto Vigente).

    Camino rápido: matriz de vigentes en memoria (exacto, ~ms). Respaldo: una búsqueda vectorial en la base por
    cada vector del perfil (si el índice aún no cargó, o `base` es una condición distinta de «Vigente»)."""
    if base is None and profile["vectors"]:
        snap = open_index.index.get(conn, block=not IS_PG)
        if snap is not None:
            with span("matriz"):
                return _recommend_matrix(conn, snap, profile, k, exclude, conds)
    with span("ann"):
        return _recommend_ann(conn, profile, k, exclude, per_vector, conds, base)


def _recommend_matrix(conn: sa.Connection, snap: open_index.Snapshot, profile: dict, k: int,
                      exclude: set[str] | None, conds: list | None) -> list[dict]:
    n = len(snap.ids)
    if n == 0 or not profile["vectors"]:
        return []
    exclude = (exclude or set()) | set(profile["negatives"])
    wmax = max((w for _, w, _, _ in profile["vectors"]), default=1.0) or 1.0
    pv = np.stack([v for v, _, _, _ in profile["vectors"]]).astype(np.float32, copy=False)
    factor = np.array([0.7 + 0.3 * (w / wmax) for _, w, _, _ in profile["vectors"]], dtype=np.float32)
    sims = snap.mat @ pv.T  # (N, perfil)
    weighted = sims * factor
    best_j = weighted.argmax(axis=1)
    rows = np.arange(n)
    score = weighted[rows, best_j]
    sim = sims[rows, best_j]
    if profile["negatives"]:
        neg = fetch_vectors(conn, tender, tender.c.ocid, profile["negatives"])
        if neg:
            pen = (snap.mat @ np.stack(list(neg.values())).T).max(axis=1)
            score = score - 0.4 * np.maximum(0.0, pen - 0.4)  # penaliza vecindad de lo descartado
    my_classes = profile["classes"]
    if my_classes:
        score = score + 0.03 * np.fromiter((1.0 if c and my_classes.get(c) else 0.0 for c in snap.classes), dtype=np.float32, count=n)
    allowed = np.ones(n, dtype=bool)
    if conds:
        allowed[:] = False
        ok = [snap.pos[o] for o in conn.execute(sa.select(tender.c.ocid).where(open_cond(), *conds)).scalars() if o in snap.pos]
        allowed[ok] = True
    for o in exclude:
        i = snap.pos.get(o)
        if i is not None:
            allowed[i] = False
    cand = np.flatnonzero(allowed)
    if cand.size == 0:
        return []
    top = cand[np.argsort(-score[cand])[:k]]
    top_score = float(score[top[0]])
    out = []
    for i in top:
        _, _, origin, (title, nog, _cls) = profile["vectors"][int(best_j[i])]
        s = float(score[i])
        out.append({"ocid": snap.ids[i], "score": round(max(s, 0.0) / top_score, 3) if top_score > 0 else 0.0,
                    "sim": float(sim[i]), "reason": f"Parecido a «{title[:70]}» (NOG {nog}) que {origin}"})
    return out


def _recommend_ann(
    conn: sa.Connection, profile: dict, k: int, exclude: set[str] | None, per_vector: int,
    conds: list | None, base,
) -> list[dict]:
    exclude = (exclude or set()) | set(profile["negatives"])
    wmax = max((w for _, w, _, _ in profile["vectors"]), default=1.0) or 1.0
    where = [open_cond() if base is None else base, *(conds or [])]
    if exclude and len(exclude) <= 500:
        where.append(tender.c.ocid.not_in(list(exclude)))
    best: dict[str, dict] = {}
    for vec, w, origin, (title, nog, _cls) in profile["vectors"]:
        for ocid, sim in vector_search(conn, tender, tender.c.ocid, vec, per_vector, where):
            if ocid in exclude:
                continue
            score = sim * (0.7 + 0.3 * (w / wmax))
            if ocid not in best or score > best[ocid]["score"]:
                best[ocid] = {"ocid": ocid, "score": score, "sim": sim,
                              "reason": f"Parecido a «{title[:70]}» (NOG {nog}) que {origin}"}
    if not best:
        return []
    ids = list(best)
    classes = {r[0]: r[1] for r in conn.execute(
        sa.select(tender.c.ocid, tender.c.unspsc_main).where(tender.c.ocid.in_(ids)))}
    neg_vecs = fetch_vectors(conn, tender, tender.c.ocid, profile["negatives"]) if profile["negatives"] else {}
    if neg_vecs:
        cand_vecs = fetch_vectors(conn, tender, tender.c.ocid, ids)
        neg = np.stack(list(neg_vecs.values()))
        for o, v in cand_vecs.items():
            pen = float((neg @ v).max())
            best[o]["score"] -= 0.4 * max(0.0, pen - 0.4)  # penaliza vecindad de lo descartado
    for o, c in classes.items():
        if c and profile["classes"].get(c):
            best[o]["score"] += 0.03  # misma clase UNSPSC que su historial
    ranked = sorted(best.values(), key=lambda x: -x["score"])[:k]
    top = ranked[0]["score"] if ranked else 1.0
    for r in ranked:
        r["score"] = round(max(r["score"], 0.0) / (top or 1.0), 3) if top > 0 else 0.0
    return ranked


def profile_scores(conn: sa.Connection, profile: dict, ocids: list[str]) -> dict[str, dict]:
    """Afinidad de concursos dados con el perfil (misma escala que recommend_open, sin normalizar)."""
    if not profile["vectors"] or not ocids:
        return {}
    cand = fetch_vectors(conn, tender, tender.c.ocid, ocids)
    if not cand:
        return {}
    wmax = max((w for _, w, _, _ in profile["vectors"]), default=1.0) or 1.0
    pv = np.stack([v for v, _, _, _ in profile["vectors"]])
    factor = np.array([0.7 + 0.3 * (w / wmax) for _, w, _, _ in profile["vectors"]], dtype=np.float32)
    ids = list(cand)
    sims = np.stack([cand[o] for o in ids]) @ pv.T  # candidatos x perfil
    weighted = sims * factor
    best = weighted.argmax(axis=1)
    neg = fetch_vectors(conn, tender, tender.c.ocid, profile["negatives"]) if profile["negatives"] else {}
    negm = np.stack(list(neg.values())) if neg else None
    out = {}
    for i, o in enumerate(ids):
        j = int(best[i])
        score = float(weighted[i, j])
        if negm is not None:
            score -= 0.4 * max(0.0, float((negm @ cand[o]).max()) - 0.4)
        _, _, origin, (title, nog, _cls) = profile["vectors"][j]
        out[o] = {"score": score, "sim": float(sims[i, j]),
                  "reason": f"Parecido a «{title[:70]}» (NOG {nog}) que {origin}"}
    return out


def inventory_matches(
    conn: sa.Connection, org_id: int, threshold: float, since=None, limit: int = 60, exclude: set[str] | None = None,
    conds: list | None = None,
) -> list[dict]:
    """Concursos vigentes con ítems que coinciden con productos del inventario."""
    inv = conn.execute(select_inv(org_id)).mappings().all()
    if not inv:
        return []
    conds = [open_cond(), *(conds or [])]
    if since is not None:
        conds.append(tender.c.first_seen_at > since)
    if exclude:
        conds.append(tender.c.ocid.not_in(list(exclude)))
    open_ids = sa.select(tender.c.ocid).where(*conds)
    by_tender: dict[str, dict] = {}
    for row in inv:
        hits = vector_search(conn, tender_item, tender_item.c.id, row["embedding"], 15, [tender_item.c.ocid.in_(open_ids)])
        if not hits:
            continue
        item_rows = {r["id"]: r for r in conn.execute(
            sa.select(tender_item).where(tender_item.c.id.in_([h[0] for h in hits]))).mappings()}
        for item_id, sim in hits:
            it = item_rows[item_id]
            bonus = 0.08 if row["unspsc"] and unspsc_class(row["unspsc"]) == unspsc_class(it["unspsc"]) else 0.0
            score = sim + bonus
            if score < threshold:
                continue
            d = by_tender.setdefault(it["ocid"], {"ocid": it["ocid"], "score": 0.0, "matches": [], "n_items": 0})
            d["score"] = max(d["score"], score)
            d["matches"].append({
                "inventory_id": row["id"], "sku": row["sku"], "inventory_description": row["description"],
                "item_description": it["description"], "similarity": round(sim, 3),
                "quantity": it["quantity"], "unit": it["unit"],
            })
    out = sorted(by_tender.values(), key=lambda d: -d["score"])[:limit]
    for d in out:
        d["score"] = round(min(d["score"], 1.0), 3)
        d["reason"] = f"{len(d['matches'])} producto(s) de tu inventario coinciden"
    return out


def select_inv(org_id: int):
    return sa.select(inventory_item).where(inventory_item.c.org_id == org_id, inventory_item.c.embedding.is_not(None))
