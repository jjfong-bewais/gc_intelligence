"""Rendimiento de «Para ti»: el camino por matriz debe dar lo mismo que la búsqueda vectorial, y las piezas de
caché/precálculo no deben servir datos viejos."""
from contextlib import contextmanager

import numpy as np
import pytest
import sqlalchemy as sa

API = "/api/v1"


@pytest.fixture()
def conn(seeded):
    from app.db import engine
    with engine.begin() as c:
        yield c


@pytest.fixture()
def demo_user(conn):
    from app.models import app_user
    r = conn.execute(sa.select(app_user.c.id, app_user.c.org_id).where(app_user.c.email == "demo@gcintelligence.local")).one()
    return {"id": r[0], "org_id": r[1]}


@pytest.fixture()
def profile(conn, demo_user):
    from app.models import org_supplier
    from app.services.recommend import build_profile
    sids = list(conn.execute(sa.select(org_supplier.c.supplier_id).where(org_supplier.c.org_id == demo_user["org_id"])).scalars())
    prof = build_profile(conn, sids, demo_user["id"])
    assert prof["vectors"], "la demo debe tener perfil"
    return prof


@pytest.fixture(autouse=True)
def fresh_index():
    from app.services import open_index
    open_index.index.reset()
    yield
    open_index.index.reset()


def _same(a, b, tol=1e-3):
    """Mismas recomendaciones y puntajes. Tolera lo que cambia entre máquinas: numpy/BLAS suma en otro orden y
    deja diferencias de ~1e-7 que reordenan empates casi exactos, o cambian quién entra en el último lugar."""
    assert len(a) == len(b)
    assert np.allclose([r["score"] for r in a], [r["score"] for r in b], atol=tol)
    da, db = {r["ocid"]: r for r in a}, {r["ocid"]: r for r in b}
    cut = min(r["score"] for r in a) + tol  # solo lo pegado al corte puede diferir
    for o in da.keys() ^ db.keys():
        assert (da.get(o) or db.get(o))["score"] <= cut, f"{o} difiere y no está en el corte"
    for o in da.keys() & db.keys():
        assert da[o]["reason"] == db[o]["reason"] and da[o]["score"] == pytest.approx(db[o]["score"], abs=tol)


def test_matrix_equals_vector_search(conn, profile):
    from app.services.recommend import _recommend_ann, _recommend_matrix
    from app.services import open_index
    snap = open_index.index.refresh(conn)
    assert snap.mat.shape[0] > 0
    fast = _recommend_matrix(conn, snap, profile, 30, None, None)
    slow = _recommend_ann(conn, profile, 30, None, per_vector=10_000, conds=None, base=None)  # SQLite: exacto
    assert fast and len(fast) == len(slow)
    _same(fast, slow)


def test_matrix_respects_filters_and_exclusions(conn, profile):
    from app.models import tender
    from app.services import open_index
    from app.services.recommend import _recommend_ann, _recommend_matrix
    from app.services.search import open_cond
    snap = open_index.index.refresh(conn)
    base = _recommend_matrix(conn, snap, profile, 30, None, None)
    cat = conn.execute(sa.select(tender.c.category).where(tender.c.ocid == base[0]["ocid"])).scalar()
    conds = [tender.c.category == cat]
    allowed = set(conn.execute(sa.select(tender.c.ocid).where(open_cond(), *conds)).scalars())
    drop = {base[0]["ocid"], base[1]["ocid"]}
    fast = _recommend_matrix(conn, snap, profile, 30, drop, conds)
    assert fast and all(r["ocid"] in allowed and r["ocid"] not in drop for r in fast)
    slow = _recommend_ann(conn, profile, 30, drop, 10_000, conds, None)
    _same(fast, slow)
    assert _recommend_matrix(conn, snap, profile, 30, None, [tender.c.category == "no-existe"]) == []


def test_negative_feedback_penalizes_in_both_paths(conn, profile):
    from app.services import open_index
    from app.services.recommend import _recommend_ann, _recommend_matrix
    snap = open_index.index.refresh(conn)
    first = _recommend_matrix(conn, snap, profile, 5, None, None)[0]["ocid"]
    prof = {**profile, "negatives": [first]}
    fast = _recommend_matrix(conn, snap, prof, 20, None, None)
    assert first not in [r["ocid"] for r in fast]
    _same(fast, _recommend_ann(conn, prof, 20, None, 10_000, None, None))


def test_index_detects_changes_and_reuses_rows(conn):
    from app.models import tender
    from app.db import utcnow
    from app.services import open_index
    snap = open_index.index.refresh(conn)
    assert open_index.index.refresh(conn) is snap  # sin cambios: misma instantánea
    ocid = snap.ids[0]
    row = conn.execute(sa.select(tender.c.status_details).where(tender.c.ocid == ocid)).scalar()
    try:
        conn.execute(sa.update(tender).where(tender.c.ocid == ocid).values(status_details="Adjudicado", updated_at=utcnow()))
        after = open_index.index.refresh(conn)
        assert ocid not in after.pos and len(after.ids) == len(snap.ids) - 1
        # las filas que no cambiaron conservan exactamente su vector
        keep = snap.ids[5]
        assert np.array_equal(snap.mat[snap.pos[keep]], after.mat[after.pos[keep]])
    finally:
        conn.execute(sa.update(tender).where(tender.c.ocid == ocid).values(status_details=row, updated_at=utcnow()))
    assert ocid in open_index.index.refresh(conn).pos


def test_class_reference_single_query_matches_per_class(conn):
    from app.models import tender
    from app.services import search
    classes = {c[:6] for c in conn.execute(sa.select(tender.c.unspsc_main).where(tender.c.unspsc_main.is_not(None)).distinct()).scalars() if c}
    got = search.class_reference(conn, classes)
    want = {c: r for c in classes if (r := search._summarize_reference(search._reference_rows_prefix(conn, c)))}
    assert got.keys() == want.keys() and got, "la demo debe tener clases con referencia"
    for c in got:
        assert got[c]["n"] == want[c]["n"] and got[c]["median"] == pytest.approx(want[c]["median"])


def test_class_reference_cache(conn, monkeypatch):
    from app.config import settings
    from app.models import tender
    from app.services import search
    cls = next(iter(search.class_reference(conn, {c[:6] for c in conn.execute(sa.select(tender.c.unspsc_main).where(tender.c.unspsc_main.is_not(None)).distinct()).scalars() if c})))
    monkeypatch.setattr(settings, "reference_cache_seconds", 600)
    search.reset_reference_cache()
    n = _count_queries(conn, lambda: search.class_reference(conn, {cls}))
    assert n == 1
    assert _count_queries(conn, lambda: search.class_reference(conn, {cls})) == 0
    search.reset_reference_cache()


def _count_queries(conn, fn):
    from sqlalchemy import event
    box = [0]
    def on(*a):  # noqa: ANN002
        box[0] += 1
    event.listen(conn.engine, "before_cursor_execute", on)
    try:
        fn()
    finally:
        event.remove(conn.engine, "before_cursor_execute", on)
    return box[0]


def test_configure_pg_runs_once_per_transaction():
    """No hace falta Postgres: se usa una conexión simulada que cuenta las sentencias."""
    from app.services import vectors

    class Tx: ...

    class FakeConn:
        def __init__(self): self.info, self.sql, self._tx = {}, [], None
        def get_transaction(self): return self._tx
        def new_tx(self): self._tx = Tx()
        @contextmanager
        def begin_nested(self): yield
        def execute(self, stmt, params=None): self.sql.append(str(stmt))

    saved = dict(vectors._GUC_OK)
    vectors._GUC_OK.clear()
    try:
        c = FakeConn(); c.new_tx()
        vectors._configure_pg(c)                    # primera vez: prueba cada parámetro
        assert len(c.sql) == 2
        vectors._configure_pg(c); vectors._configure_pg(c)
        assert len(c.sql) == 2                      # misma transacción: nada más
        c.new_tx(); vectors._configure_pg(c)        # transacción nueva: UNA sentencia con ambos parámetros
        assert len(c.sql) == 3 and c.sql[-1].count("set_config") == 2
        vectors._GUC_OK["hnsw.iterative_scan"] = False  # pgvector < 0.8
        c.new_tx(); vectors._configure_pg(c)
        assert c.sql[-1].count("set_config") == 1
    finally:
        vectors._GUC_OK.clear(); vectors._GUC_OK.update(saved)


def test_server_timing_header(client):
    r = client.get(f"{API}/recommendations")
    st = r.headers["server-timing"]
    assert "total;dur=" in st and 'db;dur=' in st and "consultas" in st


def test_recs_store_roundtrip_and_invalidation(client, conn, demo_user):
    from app.models import user_rec_meta, user_recommendation
    client.get(f"{API}/recommendations")  # calcula y guarda
    n = conn.execute(sa.select(sa.func.count()).select_from(user_recommendation).where(user_recommendation.c.user_id == demo_user["id"])).scalar()
    assert n > 0
    first = client.get(f"{API}/recommendations?limit=10").json()
    again = client.get(f"{API}/recommendations?limit=10").json()
    assert [i["ocid"] for i in first["items"]] == [i["ocid"] for i in again["items"]] and first["profile_size"] > 0
    target = first["items"][0]["ocid"]
    client.put(f"{API}/feedback/{target}", json={"signal": -1})
    with conn.engine.connect() as c2:  # el 👎 invalidó lo guardado
        assert c2.execute(sa.select(sa.func.count()).select_from(user_rec_meta).where(user_rec_meta.c.user_id == demo_user["id"])).scalar() == 0
    after = [i["ocid"] for i in client.get(f"{API}/recommendations?limit=10").json()["items"]]
    assert target not in after
    client.put(f"{API}/feedback/{target}", json={"signal": 0})


def test_recs_store_hides_closed_and_favorites(client, conn, demo_user):
    from app.db import utcnow
    from app.models import tender
    client.get(f"{API}/recommendations")
    items = client.get(f"{API}/recommendations?limit=10").json()["items"]
    gone, fav = items[0]["ocid"], items[1]["ocid"]
    old = conn.execute(sa.select(tender.c.status_details).where(tender.c.ocid == gone)).scalar()
    try:
        client.put(f"{API}/favorites/{fav}", json={"status": "por_cotizar"})
        with conn.engine.begin() as c2:
            c2.execute(sa.update(tender).where(tender.c.ocid == gone).values(status_details="Adjudicado", updated_at=utcnow()))
        now = [i["ocid"] for i in client.get(f"{API}/recommendations?limit=10").json()["items"]]
        assert gone not in now and fav not in now and len(now) >= 8
    finally:
        client.delete(f"{API}/favorites/{fav}")
        with conn.engine.begin() as c2:
            c2.execute(sa.update(tender).where(tender.c.ocid == gone).values(status_details=old, updated_at=utcnow()))


def test_precompute_all(seeded, client):
    from app.services.rec_store import precompute_all
    r = precompute_all(log_fn=lambda *_: None)
    assert r["ok"] >= 1 and r["failed"] == 0


def test_dashboard_split(client):
    full = client.get(f"{API}/dashboard").json()
    lite = client.get(f"{API}/dashboard?lite=1").json()
    assert lite["lite"] and lite["recommended"] == [] and lite["kpis"]["inventory_matches"] is None
    assert lite["kpis"]["open"] == full["kpis"]["open"]
    recs = client.get(f"{API}/dashboard/recommended").json()["items"]
    assert [r["ocid"] for r in recs] == [r["ocid"] for r in full["recommended"]]
    inv = client.get(f"{API}/dashboard/inventory").json()
    assert inv["count"] == full["kpis"]["inventory_matches"] and len(inv["items"]) == len(full["inventory_matches"])


def test_warmup_is_public(seeded):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        assert c.get(f"{API}/warmup").json()["ok"] is True
