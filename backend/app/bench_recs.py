"""Mide «Para ti» por fases: cuántas consultas SQL dispara y cuánto tarda cada fase.

    python -m app.cli bench-recs                        # DATABASE_URL del entorno; primer usuario con NIT
    python -m app.cli bench-recs --user a@b.com -n 5    # un usuario concreto, 5 repeticiones
    python -m app.cli bench-recs --explain              # además EXPLAIN ANALYZE de una búsqueda vectorial (Postgres)
    python -m app.cli bench-recs --store                # además el endpoint con recomendaciones guardadas (ESCRIBE en la base)

En la nube, corre dentro de Fly para medir la red real hacia Neon:  fly ssh console -C "python -m app.cli bench-recs"
Solo lee de la base (salvo --store). Cómo interpretar la salida: docs/RENDIMIENTO.md."""
from __future__ import annotations

import statistics
import time

import sqlalchemy as sa

from .config import settings
from .db import IS_PG, engine
from .models import app_user, org_supplier, tender
from .services import open_index, rec_store, search
from .services.recommend import _recommend_ann, _recommend_matrix, build_profile
from .services.search import open_cond

_phase = ["-"]
_n: dict[str, int] = {}
_ms: dict[str, float] = {}


@sa.event.listens_for(engine, "before_cursor_execute")
def _b(conn, cur, st, p, ctx, many):
    ctx._t = time.perf_counter()


@sa.event.listens_for(engine, "after_cursor_execute")
def _a(conn, cur, st, p, ctx, many):
    _n[_phase[0]] = _n.get(_phase[0], 0) + 1
    _ms[_phase[0]] = _ms.get(_phase[0], 0.0) + (time.perf_counter() - ctx._t) * 1000


def run(name: str, fn, repeat: int):
    """Ejecuta `fn` `repeat` veces; devuelve (resultado, mediana de ms, consultas por ejecución, ms en base)."""
    walls, qs, dbs = [], [], []
    out = None
    for _ in range(repeat):
        _phase[0] = name
        _n[name], _ms[name] = 0, 0.0
        t = time.perf_counter()
        out = fn()
        walls.append((time.perf_counter() - t) * 1000)
        qs.append(_n[name]); dbs.append(_ms[name])
    row = (name, statistics.median(walls), int(statistics.median(qs)), statistics.median(dbs))
    print(f"  {row[0]:<34s} {row[1]:9.1f} ms   {row[2]:5d} consultas   {row[3]:9.1f} ms en la base")
    return out, row


def main(a) -> int:
    """`a`: argumentos con user, repeat, k, explain, store (los define app.cli)."""
    print(f"Base: {'Postgres' if IS_PG else 'SQLite'}  ·  dim={settings.embedding_dim}  ·  tipo={settings.pgvector_type}")
    with engine.begin() as conn:
        t0 = time.perf_counter()
        conn.execute(sa.text("select 1"))
        print(f"Ida y vuelta a la base: {(time.perf_counter() - t0) * 1000:.1f} ms (si es > 5 ms, cada consulta cuesta)")
        total = conn.execute(sa.select(sa.func.count()).select_from(tender)).scalar()
        vig = conn.execute(sa.select(sa.func.count()).select_from(tender).where(open_cond())).scalar()
        print(f"Concursos: {total:,} · vigentes: {vig:,}")
        q = sa.select(app_user.c.id, app_user.c.org_id, app_user.c.email).where(app_user.c.org_id.in_(sa.select(org_supplier.c.org_id)))
        if a.user:
            q = q.where(app_user.c.email == a.user.lower())
        u = conn.execute(q).first()
        if not u:
            print("No hay usuario con NIT configurados."); return 1
        sids = list(conn.execute(sa.select(org_supplier.c.supplier_id).where(org_supplier.c.org_id == u[1])).scalars())
        print(f"Usuario: {u[2]} · NIT: {len(sids)}\n")

        print("Fases (mediana de", a.repeat, "ejecuciones)")
        prof, r_prof = run("1. perfil (build_profile)", lambda: build_profile(conn, sids, u[0]), a.repeat)
        print(f"     perfil: {len(prof['vectors'])} vectores, {len(prof['negatives'])} descartes")
        if not prof["vectors"]:
            print("Perfil vacío: no hay nada que recomendar."); return 0

        _, r_ann = run("2a. búsqueda en la base (ANTES)", lambda: _recommend_ann(conn, prof, a.k, set(), 40, None, None), a.repeat)
        snap, r_load = run("2b. cargar matriz (1ª vez / recarga)", lambda: (open_index.index.reset(), open_index.index.refresh(conn))[1], 1)
        _, r_mat = run("2c. matriz en memoria (AHORA)", lambda: _recommend_matrix(conn, snap, prof, a.k, set(), None), a.repeat)
        recs = _recommend_matrix(conn, snap, prof, a.k, set(), None)
        _, r_hyd = run("3. hidratar (hydrate)", lambda: (search.reset_reference_cache(), search.hydrate(conn, recs, u[0])), a.repeat)
        old_ttl = settings.reference_cache_seconds
        settings.reference_cache_seconds = 600
        search.reset_reference_cache(); search.hydrate(conn, recs, u[0])
        _, r_hyd2 = run("3b. hidratar con caché de referencias", lambda: search.hydrate(conn, recs, u[0]), a.repeat)
        settings.reference_cache_seconds = old_ttl

        if a.store:
            user = {"id": u[0], "org_id": u[1]}
            rec_store.invalidate_user(conn, u[0])
            run("4a. endpoint, 1ª vez (calcula y guarda)", lambda: rec_store.get_recommendations(conn, user, a.k), 1)
            run("4b. endpoint con lo guardado", lambda: rec_store.get_recommendations(conn, user, a.k), a.repeat)

        antes = r_prof[1] + r_ann[1] + r_hyd[1]
        ahora = r_prof[1] + r_mat[1] + r_hyd2[1]
        print(f"\nResumen: antes ≈ {antes:,.0f} ms ({r_prof[2] + r_ann[2] + r_hyd[2]} consultas) → ahora ≈ {ahora:,.0f} ms "
              f"({r_prof[2] + r_mat[2] + r_hyd2[2]} consultas). Sin contar red del navegador ni arranque en frío.")

        if a.explain:
            if not IS_PG:
                print("\n--explain solo aplica a Postgres."); return 0
            from .services.vectors import _qvec
            vec = prof["vectors"][0][0]
            stmt = sa.select(tender.c.ocid, tender.c.embedding.op("<=>", return_type=sa.Float)(_qvec(vec))).where(
                tender.c.embedding.is_not(None), open_cond()).order_by(tender.c.embedding.op("<=>")(_qvec(vec))).limit(40)
            compiled = stmt.compile(dialect=conn.dialect, compile_kwargs={"render_postcompile": True})
            print("\nEXPLAIN (ANALYZE, BUFFERS) de UNA búsqueda vectorial filtrada a «Vigente»:")
            for (line,) in conn.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS) " + str(compiled), compiled.params if compiled.params else None):
                print("  " + line)
    return 0

