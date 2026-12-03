"""Perfil de intereses por usuario: estadísticas globales por lote, cálculo, persistencia y filtro.

- El lote (`run_batch`, comando `profiles`) corre fuera de la API (GitHub Actions): actualiza el texto de
  coincidencia de los concursos nuevos o cambiados, calcula UNA vez las estadísticas globales y luego cada usuario.
- Al cambiar un NIT, la API recalcula solo a ese usuario en un hilo, leyendo las estadísticas ya guardadas
  (la máquina de la API no tiene memoria para recorrer todo el corpus).
- Los NIT son de la organización; el perfil es de cada usuario."""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import Counter
from typing import Iterator

import sqlalchemy as sa

from ..config import settings
from ..db import IS_PG, engine, utcnow
from ..models import (app_user, award, bid, interest_corpus, interest_term, org_supplier, tender, tender_item,
                      tender_match, term_stat)
from .keywords import (ALGO_VERSION, clean_term, count_support, doc_terms, match_text, parse_stopwords, rank_terms)

log = logging.getLogger("uvicorn.error")

READ_BATCH = 2000
WRITE_BATCH = 5000
MAX_MANUAL = 50
MAX_SEARCH_TERMS = 30


def stopwords() -> frozenset[str]:
    return parse_stopwords(settings.interest_domain_stopwords)


def _signature() -> str:
    """Cambia si cambia algo que altera las estadísticas."""
    import hashlib
    words = ",".join(sorted(stopwords()))
    return f"{ALGO_VERSION}:{settings.interest_min_df}:{hashlib.sha1(words.encode()).hexdigest()[:12]}"


def _chunks(seq: list, n: int) -> Iterator[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def tender_fields(conn: sa.Connection, ocids: list[str]) -> dict[str, list[str]]:
    """{ocid: [título, descripción de cada renglón…]} (el concurso no tiene otra descripción)."""
    out: dict[str, list[str]] = {}
    for chunk in _chunks(ocids, READ_BATCH):
        for ocid, title in conn.execute(sa.select(tender.c.ocid, tender.c.title).where(tender.c.ocid.in_(chunk))):
            out[ocid] = [title]
        for ocid, desc in conn.execute(
                sa.select(tender_item.c.ocid, tender_item.c.description).where(tender_item.c.ocid.in_(chunk))
                .order_by(tender_item.c.ocid, tender_item.c.idx, tender_item.c.id)):
            if ocid in out:
                out[ocid].append(desc)
    return out


# ------------------------------------------------------------------ lote: texto de coincidencia y estadísticas
def refresh_match_text(eng: sa.Engine = engine) -> int:
    """Crea o rehace el texto de coincidencia de los concursos nuevos, cambiados o de una versión anterior."""
    stale = (sa.select(tender.c.ocid, tender.c.updated_at)
             .select_from(tender.outerjoin(tender_match, tender_match.c.ocid == tender.c.ocid))
             .where(sa.or_(tender_match.c.ocid.is_(None), tender_match.c.version != ALGO_VERSION,
                           tender_match.c.src_updated_at.is_distinct_from(tender.c.updated_at)))
             .order_by(tender.c.ocid).limit(READ_BATCH))
    total, last = 0, ""
    while True:
        with eng.begin() as conn:  # una transacción por lote
            rows = conn.execute(stale.where(tender.c.ocid > last)).all()
            if not rows:
                return total
            ocids = [r[0] for r in rows]
            fields = tender_fields(conn, ocids)
            conn.execute(sa.delete(tender_match).where(tender_match.c.ocid.in_(ocids)))
            conn.execute(sa.insert(tender_match), [
                {"ocid": o, "body": match_text(fields.get(o, [])), "src_updated_at": u, "version": ALGO_VERSION}
                for o, u in rows])
        total += len(rows)
        last = rows[-1][0]


def _corpus_state(conn: sa.Connection) -> tuple[int, object]:
    return tuple(conn.execute(sa.select(sa.func.count(), sa.func.max(tender.c.updated_at)).select_from(tender)).one())


def corpus_meta(conn: sa.Connection):
    return conn.execute(sa.select(interest_corpus).where(interest_corpus.c.id == 1)).mappings().first()


def build_term_stats(eng: sa.Engine = engine, force: bool = False) -> dict:
    """Frecuencia de cada término en TODOS los concursos. Se omite si no hay datos nuevos.
    Solo escribe las diferencias contra lo guardado (menos escritura en Neon)."""
    with eng.connect() as conn:
        n_docs, watermark = _corpus_state(conn)
        meta = corpus_meta(conn)
    if (not force and meta and meta["signature"] == _signature()
            and meta["n_docs"] == n_docs and meta["watermark"] == watermark):
        return {"rebuilt": False, "docs": n_docs}

    stop = stopwords()
    df: Counter = Counter()
    last = ""
    with eng.connect() as conn:
        while True:
            ocids = list(conn.execute(sa.select(tender.c.ocid).where(tender.c.ocid > last)
                                      .order_by(tender.c.ocid).limit(READ_BATCH)).scalars())
            if not ocids:
                break
            for fields in tender_fields(conn, ocids).values():
                df.update(doc_terms(fields, stop))
            last = ocids[-1]
    new = {t: c for t, c in df.items() if c >= settings.interest_min_df}
    total = sum(new.values())
    del df

    with eng.begin() as conn:  # estadísticas y metadatos cambian juntos
        old = dict(conn.execute(sa.select(term_stat.c.term, term_stat.c.df)).all())
        gone = [t for t in old if t not in new]
        changed = [{"t": t, "d": c} for t, c in new.items() if t in old and old[t] != c]
        added = [{"term": t, "df": c} for t, c in new.items() if t not in old]
        for chunk in _chunks(gone, WRITE_BATCH):
            conn.execute(sa.delete(term_stat).where(term_stat.c.term.in_(chunk)))
        upd = sa.update(term_stat).where(term_stat.c.term == sa.bindparam("t")).values(df=sa.bindparam("d"))
        for chunk in _chunks(changed, WRITE_BATCH):
            conn.execute(upd, chunk)
        for chunk in _chunks(added, WRITE_BATCH):
            conn.execute(sa.insert(term_stat), chunk)
        conn.execute(sa.delete(interest_corpus))
        conn.execute(sa.insert(interest_corpus).values(
            id=1, n_docs=n_docs, total_count=total, watermark=watermark, signature=_signature(), built_at=utcnow()))
    return {"rebuilt": True, "docs": n_docs, "terms": len(new), "added": len(added), "changed": len(changed),
            "removed": len(gone)}


# ------------------------------------------------------------------ cálculo y persistencia por usuario
def _org_tenders(conn: sa.Connection, user_id: int) -> list[str]:
    """Concursos donde algún NIT de la organización del usuario ofertó o fue adjudicado."""
    sids = (sa.select(org_supplier.c.supplier_id)
            .select_from(org_supplier.join(app_user, app_user.c.org_id == org_supplier.c.org_id))
            .where(app_user.c.id == user_id))
    part = sa.union(sa.select(bid.c.ocid).where(bid.c.supplier_id.in_(sids)),
                    sa.select(award.c.ocid).where(award.c.supplier_id.in_(sids)))
    return sorted(conn.execute(part).scalars())


def compute_user(conn: sa.Connection, user_id: int) -> list[dict] | None:
    """Recalcula los términos automáticos de un usuario. No toca los manuales ni los excluidos.
    Devuelve los términos calculados, o None si aún no hay estadísticas globales (no cambia nada)."""
    lock = sa.select(app_user.c.id).where(app_user.c.id == user_id)
    if conn.execute(lock.with_for_update() if IS_PG else lock).first() is None:  # evita dos cálculos a la vez
        return []
    ocids = _org_tenders(conn, user_id)
    current = {r["term"]: dict(r) for r in conn.execute(
        sa.select(interest_term).where(interest_term.c.user_id == user_id)).mappings()}
    protected = {t for t, r in current.items() if r["origin"] == "manual" or r["status"] == "excluded"}

    ranked = []
    if ocids:
        meta = corpus_meta(conn)
        if not meta:
            return None
        stop = stopwords()
        support: Counter = Counter()
        n_docs = 0
        for chunk in _chunks(ocids, READ_BATCH):  # por lotes: memoria acotada con historiales grandes
            fields = tender_fields(conn, chunk)
            support.update(count_support(doc_terms(f, stop) for f in fields.values()))
            n_docs += len(fields)
        df: dict[str, int] = {}
        for chunk in _chunks(sorted(support), WRITE_BATCH):
            df.update(conn.execute(sa.select(term_stat.c.term, term_stat.c.df).where(term_stat.c.term.in_(chunk))).all())
        ranked = rank_terms(support, n_docs, df, meta["total_count"], a0=settings.interest_a0,
                            top_n=settings.interest_top_n, min_df=settings.interest_min_df, skip=protected)

    keep = {r.term for r in ranked}
    drop = [t for t in current if t not in keep and t not in protected]
    if drop:
        conn.execute(sa.delete(interest_term).where(interest_term.c.user_id == user_id, interest_term.c.term.in_(drop)))
    now = utcnow()
    for r in ranked:
        vals = {"score": r.score, "n_tenders": r.support, "algo_version": ALGO_VERSION}
        old = current.get(r.term)
        if old is None:
            conn.execute(sa.insert(interest_term).values(
                user_id=user_id, term=r.term, origin="auto", status="active", computed_at=now, **vals))
        elif any(old[k] != v for k, v in vals.items()):  # sin cambios: conserva la fecha (idempotente)
            conn.execute(sa.update(interest_term)
                         .where(interest_term.c.user_id == user_id, interest_term.c.term == r.term)
                         .values(computed_at=now, **vals))
    return [{"term": r.term, "score": r.score, "n_tenders": r.support} for r in ranked]


def run_batch(user_ids: list[int] | None = None, force_stats: bool = False, log_fn=print,
              eng: sa.Engine = engine) -> dict:
    """Texto de coincidencia + estadísticas globales (una vez) + perfiles. Es el backfill y el paso diario."""
    t0 = time.perf_counter()
    matched = refresh_match_text(eng)
    t1 = time.perf_counter()
    log_fn(f"texto de coincidencia: {matched} concursos actualizados ({t1 - t0:.1f}s)")
    stats = build_term_stats(eng, force_stats)
    t2 = time.perf_counter()
    log_fn(f"estadísticas de términos: {stats} ({t2 - t1:.1f}s)")
    if user_ids is None:
        with eng.connect() as conn:
            user_ids = list(conn.execute(sa.select(app_user.c.id).where(app_user.c.active.is_(True))
                                         .order_by(app_user.c.id)).scalars())
    ok = failed = 0
    for uid in user_ids:
        try:
            with eng.begin() as conn:
                compute_user(conn, uid)
            ok += 1
        except Exception:
            failed += 1
            log.exception("intereses: falló el usuario %s", uid)
    t3 = time.perf_counter()
    log_fn(f"perfiles: {ok} usuarios, {failed} con error ({t3 - t2:.1f}s); total {t3 - t0:.1f}s")
    return {"matched": matched, "stats": stats, "users": ok, "failed": failed,
            "seconds": {"match": t1 - t0, "stats": t2 - t1, "users": t3 - t2, "total": t3 - t0}}


def table_sizes(eng: sa.Engine = engine) -> dict[str, str]:
    """Filas y espacio de las tablas nuevas (para vigilar el plan de Neon)."""
    out = {}
    with eng.connect() as conn:
        for t in (tender_match, term_stat, interest_term):
            n = conn.execute(sa.select(sa.func.count()).select_from(t)).scalar()
            size = ""
            if conn.dialect.name == "postgresql":
                size = ", " + conn.execute(sa.text("SELECT pg_size_pretty(pg_total_relation_size(:t))"), {"t": t.name}).scalar()
            out[t.name] = f"{n} filas{size}"
    return out


# ------------------------------------------------------------------ segundo plano (API)
_queue: queue.Queue = queue.Queue()
_pending: set[int] = set()
_lock = threading.Lock()
_thread: threading.Thread | None = None


def _worker() -> None:
    while True:
        uid = _queue.get()
        with _lock:
            _pending.discard(uid)
        try:
            with engine.begin() as conn:
                compute_user(conn, uid)
        except Exception:  # se reintenta en el lote diario
            log.exception("intereses: falló el recálculo del usuario %s", uid)
        finally:
            _queue.task_done()


def schedule(user_ids: list[int]) -> None:
    """Encola el recálculo; no bloquea. Sin efecto si la función está apagada."""
    global _thread
    if not settings.interest_profile_enabled:
        return
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_worker, name="interests", daemon=True)
            _thread.start()
        for uid in user_ids:
            if uid not in _pending:
                _pending.add(uid)
                _queue.put(uid)


def wait_idle() -> None:
    """Para pruebas."""
    _queue.join()


# ------------------------------------------------------------------ lectura, edición y filtro
def list_terms(conn: sa.Connection, user_id: int) -> list[dict]:
    rows = conn.execute(sa.select(interest_term).where(interest_term.c.user_id == user_id)).mappings().all()
    out = [{k: r[k] for k in ("term", "score", "n_tenders", "origin", "status", "algo_version")}
           | {"computed_at": r["computed_at"].isoformat() + "Z" if r["computed_at"] else None} for r in rows]
    # manuales primero; luego automáticos por puntaje
    out.sort(key=lambda r: (r["origin"] != "manual", -(r["score"] or 0), -len(r["term"]), r["term"]))
    return out


def active_terms(conn: sa.Connection, user_id: int) -> list[str]:
    return [r["term"] for r in list_terms(conn, user_id) if r["status"] == "active"]


def _where(user_id: int, term: str):
    return interest_term.c.user_id == user_id, interest_term.c.term == term


def add_manual(conn: sa.Connection, user_id: int, raw: str) -> str:
    """Agrega un término propio (o convierte en manual uno existente y lo reactiva)."""
    term = clean_term(raw)
    if not term:
        raise ValueError("Escribe una palabra o frase corta, sin signos de puntuación")
    exists = conn.execute(sa.select(interest_term.c.origin).where(*_where(user_id, term))).first()
    n_manual = conn.execute(sa.select(sa.func.count()).select_from(interest_term).where(
        interest_term.c.user_id == user_id, interest_term.c.origin == "manual")).scalar()
    if (not exists or exists[0] != "manual") and n_manual >= MAX_MANUAL:
        raise ValueError(f"Puedes tener hasta {MAX_MANUAL} términos propios")
    if exists:
        conn.execute(sa.update(interest_term).where(*_where(user_id, term)).values(origin="manual", status="active"))
    else:
        conn.execute(sa.insert(interest_term).values(
            user_id=user_id, term=term, score=None, n_tenders=0, origin="manual", status="active",
            computed_at=utcnow(), algo_version=ALGO_VERSION))
    return term


def set_status(conn: sa.Connection, user_id: int, term: str, status: str) -> bool:
    return bool(conn.execute(sa.update(interest_term).where(*_where(user_id, term)).values(status=status)).rowcount)


def delete_manual(conn: sa.Connection, user_id: int, term: str) -> bool:
    return bool(conn.execute(sa.delete(interest_term).where(
        *_where(user_id, term), interest_term.c.origin == "manual")).rowcount)


# Misma expresión que el índice ix_tender_match_fts (schema.py): si cambia una, cambia la otra.
TSVECTOR_SQL = "to_tsvector('simple'::regconfig, left(body, 600000))"


def match_cond(terms: list[str]):
    """Concursos que contienen al menos uno de los términos (ya normalizados): palabras completas y seguidas,
    sin cruzar puntuación. Los términos solo tienen letras, números y espacios (no hay comodines que escapar).

    En Postgres el índice de texto preselecciona los concursos que tienen las palabras y LIKE confirma la frase.
    (Se midió: con varios LIKE y un índice de trigramas, el planificador recorría toda la tabla.)"""
    cond = sa.or_(*[tender_match.c.body.like(f"% {t} %") for t in terms])
    if IS_PG:
        query = " | ".join("(" + " & ".join(t.split()) + ")" for t in terms)
        candidates = sa.literal_column(TSVECTOR_SQL).op("@@")(
            sa.func.to_tsquery(sa.literal_column("'simple'::regconfig"), query))
        cond = sa.and_(candidates, cond)
    return tender.c.ocid.in_(sa.select(tender_match.c.ocid).where(cond))


def resolve_filter(conn: sa.Connection, user_id: int, requested, q: str) -> tuple[dict | None, object]:
    """Decide qué términos filtran el listado. `requested`: None (ver todos), "profile" (por defecto) o una
    lista elegida por la persona. Devuelve (información para la interfaz, condición o None)."""
    if not settings.interest_profile_enabled:
        return None, None
    profile = active_terms(conn, user_id)
    applied: list[str] = []
    source = "none"
    if corpus_meta(conn):  # antes del primer lote no hay texto de coincidencia: mostrar todo
        if isinstance(requested, list):
            applied = list(dict.fromkeys(t for raw in requested[:MAX_SEARCH_TERMS] if (t := clean_term(raw))))
            source = "custom" if applied else "none"
        elif requested == "profile" and not q.strip() and profile:  # una búsqueda por texto no se recorta
            applied, source = profile, "profile"
    return {"source": source, "applied": applied, "profile": profile}, match_cond(applied) if applied else None
