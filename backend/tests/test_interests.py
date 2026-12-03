"""Perfil de intereses: extracción, ranking, persistencia, API y filtro por defecto."""
import math

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.config import settings
from app.db import engine, utcnow
from app.models import (app_user, bid, interest_corpus, interest_term, org_supplier, tender, tender_item, tender_match,
                        term_stat)
from app.services import interests as svc
from app.services.text import normalize
from app.services.keywords import (clean_term, count_support, doc_terms, match_text, normalize_kw, parse_stopwords,
                                   rank_terms, DOMAIN_STOPWORDS)
from app.services.users import create_user

STOP = parse_stopwords(DOMAIN_STOPWORDS)


# ------------------------------------------------------------------ extracción (funciones puras)
def test_normalization_keeps_enie_and_drops_accents():
    assert normalize_kw("ADQUISICIÓN de Pañales PEQUEÑOS, pingüino") == "adquisicion de pañales pequeños, pinguino"
    assert normalize_kw("pañal") == "pañal"  # ñ escrita en forma descompuesta
    assert normalize_kw("año") != normalize_kw("ano")


def test_terms_do_not_cross_punctuation_and_trim_stopwords_and_numbers():
    t = doc_terms(["Compra de papel de baño, jumbo 500 hojas", "tinta negra"], STOP)
    assert "papel de baño" in t  # la stopword interna se permite
    assert "baño jumbo" not in t  # cruza una coma
    assert "hojas tinta" not in t  # cruza título y renglón
    assert not any(x.startswith(("compra", "de ", "500")) or x.endswith((" de", " 500")) for x in t)
    assert "jumbo 500 hojas" in t  # número interno
    assert max(len(x.split()) for x in t) == 3


def test_match_text_and_clean_term():
    body = match_text(["Papel bond, carta", "Papel bond", "tóner"])
    assert body == " papel bond | carta | toner "
    assert clean_term("  Tóner  Láser ") == "toner laser"
    assert clean_term("a, b") is None and clean_term("%") is None and clean_term("x") is None


# Corpus pequeño de resultado conocido: el NIT participa en 3 concursos de 10.
NIT_DOCS = [["Pañales desechables"], ["Pañales desechables talla grande"], ["Pañales de adulto"]]
OTHER_DOCS = [["Papel bond"], ["Papel bond carta"], ["Tóner negro"], ["Tóner color"], ["Sillas plásticas"],
              ["Sillas de oficina"], ["Toallas desechables"]]


def _rank(nit, others, **kw):
    docs = [doc_terms(d, STOP) for d in nit + others]
    df = count_support(docs)
    total = sum(c for c in df.values() if c >= 2)
    return rank_terms(count_support(docs[:len(nit)]), len(nit), df, total, **{"a0": 500, **kw}), df, total


def test_ranking_known_result():
    ranked, df, total = _rank(NIT_DOCS, OTHER_DOCS)
    # "desechables talla grande" y similares están en un solo concurso (se ignoran); "papel bond" no es del NIT.
    assert [r.term for r in ranked] == ["pañales", "desechables"]
    assert [r.support for r in ranked] == [3, 2]
    # puntaje contra la fórmula de Monroe et al. escrita aparte
    n_i = sum(c for t, c in count_support([doc_terms(d, STOP) for d in NIT_DOCS]).items() if df[t] >= 2)
    y_i, y_w, a0 = 3, df["pañales"], 500
    alpha = a0 * y_w / total
    y_j, n_j = y_w - y_i, total - n_i
    delta = math.log((y_i + alpha) / (n_i + a0 - y_i - alpha)) - math.log((y_j + alpha) / (n_j + a0 - y_j - alpha))
    assert ranked[0].score == pytest.approx(delta / math.sqrt(1 / (y_i + alpha) + 1 / (y_j + alpha)), abs=1e-6)


def test_redundancy_both_directions_ties_and_top_n():
    nit = [["Guantes de látex"], ["Guantes de látex"]]
    ranked, _, _ = _rank(nit, OTHER_DOCS)
    # guantes, latex y "guantes de latex" empatan: gana el más largo y absorbe los otros dos
    assert [r.term for r in ranked] == ["guantes de latex"]
    two = [["Zeta, alfa"], ["Zeta, alfa"]]  # empate total salvo el orden alfabético
    assert [r.term for r in _rank(two, OTHER_DOCS)[0]] == ["alfa", "zeta"]
    assert [r.term for r in _rank(two, OTHER_DOCS, top_n=1)[0]] == ["alfa"]


def test_deterministic_and_single_tender_and_empty():
    assert _rank(NIT_DOCS, OTHER_DOCS)[0] == _rank(list(reversed(NIT_DOCS)), list(reversed(OTHER_DOCS)))[0]
    one, _, _ = _rank([["Tóner negro"]], OTHER_DOCS + [["Tóner negro"]])
    assert one and all(r.support == 1 for r in one)
    assert _rank([], OTHER_DOCS)[0] == []
    assert _rank([["Texto irrepetible"]], OTHER_DOCS)[0] == []  # nada aparece en 2 concursos


# ------------------------------------------------------------------ base de datos y API
NIT, NIT_ONE, NIT_NONE = "GT-NIT-900001", "GT-NIT-900002", "GT-NIT-900003"
TENDERS = [  # (sufijo, título, renglones, NIT participante)
    ("a", "Compra de pañales desechables", ["Pañal desechable talla grande"], NIT),
    ("b", "Pañales desechables para hospital", ["Toallas húmedas, paquete"], NIT),
    ("c", "Pañales desechables", ["Toallas húmedas"], None),
    ("d", "Zanahorias frescas", ["Zanahoria fresca en caja"], NIT_ONE),
    ("e", "Compra de verduras", ["Zanahoria fresca, libra"], None),
    ("f", "Material de curación", ["Gasa estéril"], None),
    ("g", "Aceite 5W30 para motor", ["Tóner CE285A 85a, filtro 1x4"], None),
]


@pytest.fixture(scope="module")
def world(seeded):
    """Datos propios del módulo; se eliminan al terminar para no alterar las demás pruebas."""
    previous = settings.interest_profile_enabled
    settings.interest_profile_enabled = True
    now = utcnow()
    ocids = [f"test-int-{s}" for s, *_ in TENDERS]
    with engine.begin() as c:
        for i, (s, title, items, nit) in enumerate(TENDERS):
            o = f"test-int-{s}"
            c.execute(sa.insert(tender).values(ocid=o, nog=990000 + i, title=title, status="active",
                                               status_details="Vigente", published_at=now, updated_at=now,
                                               search_text=normalize(" ".join([title, *items]))))
            for j, desc in enumerate(items):
                c.execute(sa.insert(tender_item).values(id=f"{o}:{j}", ocid=o, idx=j, description=desc))
            if nit:
                c.execute(sa.insert(bid).values(id=f"{o}:bid", ocid=o, supplier_id=nit))
        users = {}
        for name, nit in (("hist", NIT), ("one", NIT_ONE), ("none", NIT_NONE), ("nonit", None)):
            uid, _ = create_user(c, email=f"{name}@int.test", password="clave-larga-1", nits=(nit,) if nit else ())
            users[name] = uid
    yield users
    settings.interest_profile_enabled = previous
    with engine.begin() as c:
        for t, col in ((tender, tender.c.ocid), (tender_item, tender_item.c.ocid), (bid, bid.c.ocid),
                       (tender_match, tender_match.c.ocid)):
            c.execute(sa.delete(t).where(col.in_(ocids)))
        ids = list(users.values())
        orgs = list(c.execute(sa.select(app_user.c.org_id).where(app_user.c.id.in_(ids))).scalars())
        c.execute(sa.delete(org_supplier).where(org_supplier.c.org_id.in_(orgs)))
        c.execute(sa.delete(interest_term))
        c.execute(sa.delete(app_user).where(app_user.c.id.in_(ids)))
        c.execute(sa.delete(term_stat))
        c.execute(sa.delete(interest_corpus))


def _login(name: str) -> TestClient:
    from app.main import app
    c = TestClient(app)
    r = c.post("/api/v1/auth/login", json={"email": f"{name}@int.test", "password": "clave-larga-1"})
    assert r.status_code == 200
    return c


def _terms(uid: int) -> list[dict]:
    with engine.connect() as c:
        return svc.list_terms(c, uid)


def _search(c: TestClient, interests="profile", q="", **extra) -> dict:
    r = c.post("/api/v1/tenders/search", json={"interests": interests, "q": q, "limit": 100, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _mine(res: dict) -> set[str]:
    return {i["ocid"].removeprefix("test-int-") for i in res["items"] if i["ocid"].startswith("test-int-")}


def test_before_first_batch_shows_everything(world):
    c = _login("hist")
    c.post("/api/v1/profile/interests", json={"term": "pañales"})
    res = _search(c)
    assert res["interests"]["source"] == "none" and res["total"] == _search(c, None)["total"]
    c.post("/api/v1/profile/interests/delete", json={"term": "pañales"})


def test_backfill_history_single_tender_and_no_history(world):
    r = svc.run_batch(log_fn=lambda *_: None)
    assert r["failed"] == 0 and r["stats"]["rebuilt"]
    hist = {t["term"]: t for t in _terms(world["hist"])}
    assert "pañales desechables" in hist and hist["pañales desechables"]["n_tenders"] == 2
    assert all(t["score"] > 0 and t["origin"] == "auto" and t["algo_version"] for t in hist.values())
    assert all(t["n_tenders"] >= 2 for t in hist.values())
    one = _terms(world["one"])
    assert any("zanahoria" in t["term"] for t in one) and all(t["n_tenders"] == 1 for t in one)
    assert _terms(world["none"]) == [] and _terms(world["nonit"]) == []


def test_recompute_is_idempotent(world):
    before = _terms(world["hist"])
    again = svc.run_batch(force_stats=True, log_fn=lambda *_: None)
    assert again["matched"] == 0 and again["stats"]["added"] == again["stats"]["changed"] == 0
    assert _terms(world["hist"]) == before  # mismos términos, puntajes y fechas
    assert svc.run_batch(log_fn=lambda *_: None)["stats"]["rebuilt"] is False


def test_manual_and_excluded_survive_recompute(world):
    c = _login("hist")
    auto = _terms(world["hist"])[0]["term"]
    assert c.post("/api/v1/profile/interests/exclude", json={"term": auto}).status_code == 200
    assert c.post("/api/v1/profile/interests", json={"term": "Gasa Estéril"}).status_code == 200
    svc.run_batch(force_stats=True, log_fn=lambda *_: None)
    after = {t["term"]: t for t in _terms(world["hist"])}
    assert after[auto]["status"] == "excluded"
    assert after["gasa esteril"]["origin"] == "manual" and after["gasa esteril"]["status"] == "active"
    # sin NIT los automáticos desaparecen, lo hecho por la persona se queda
    with engine.begin() as conn:
        org = conn.execute(sa.select(app_user.c.org_id).where(app_user.c.id == world["hist"])).scalar()
        conn.execute(sa.delete(org_supplier).where(org_supplier.c.org_id == org))
        svc.compute_user(conn, world["hist"])
    assert {t["term"] for t in _terms(world["hist"])} == {auto, "gasa esteril"}
    with engine.begin() as conn:
        conn.execute(sa.insert(org_supplier).values(org_id=org, supplier_id=NIT))
        svc.compute_user(conn, world["hist"])
    c.post("/api/v1/profile/interests/restore", json={"term": auto})
    c.post("/api/v1/profile/interests/delete", json={"term": "gasa esteril"})
    assert c.post("/api/v1/profile/interests/delete", json={"term": auto}).status_code == 404  # automático


def test_default_filter(world):
    c = _login("hist")
    res = _search(c)
    assert res["interests"]["source"] == "profile" and res["interests"]["applied"]
    assert {"a", "b", "c"} <= _mine(res) and not _mine(res) & {"d", "e", "f"}
    assert res["total"] < _search(c, None)["total"]  # «ver todos»
    # una búsqueda por texto tiene prioridad sobre el filtro por defecto…
    typed = _search(c, q="zanahoria", mode="keyword")
    assert typed["interests"]["source"] == "none" and _mine(typed) == {"d", "e"}
    # …y una selección explícita (URL) tiene prioridad sobre el perfil
    custom = _search(c, ["Zanahoria"])
    assert custom["interests"] | {"profile": []} == {"source": "custom", "applied": ["zanahoria"], "profile": []}
    assert _mine(custom) == {"d", "e"}
    assert _search(c, [])["interests"]["source"] == "none"
    # palabras completas, sin cruzar puntuación, con ñ
    assert _mine(_search(c, ["panal"])) == set()
    assert _mine(_search(c, ["pañal"])) == {"a"}
    assert _mine(_search(c, ["humedas paquete"])) == set()
    # términos con números y letras (el índice de Postgres no debe perderlos)
    for term in ("aceite 5w30", "toner ce285a 85a", "filtro 1x4"):
        assert _mine(_search(c, [term])) == {"g"}, term
    assert _mine(_search(c, ["aceite para"])) == set()
    # coincide con título o renglón, y se combina con los demás filtros
    assert _mine(_search(c, ["toallas humedas"])) == {"b", "c"}
    assert _mine(_search(c, ["toallas humedas"], filters={"status_details": {"op": "out", "values": ["Vigente"]}})) == set()
    # quitar una etiqueta en una búsqueda no toca el perfil
    assert [t["status"] for t in _terms(world["hist"])].count("excluded") == 0


@pytest.mark.parametrize("name", ["none", "nonit"])
def test_without_terms_shows_everything(world, name):
    c = _login(name)
    res = _search(c)
    assert res["interests"] == {"source": "none", "applied": [], "profile": []}
    assert res["total"] == _search(c, None)["total"]


def test_each_user_only_sees_and_edits_own_profile(world):
    hist, other = _login("hist"), _login("nonit")
    term = _terms(world["hist"])[0]["term"]
    assert other.get("/api/v1/profile/interests").json()["items"] == []
    assert other.post("/api/v1/profile/interests/exclude", json={"term": term}).status_code == 404
    other.post("/api/v1/profile/interests", json={"term": "gasa", "user_id": world["hist"]})
    assert "gasa" not in {t["term"] for t in hist.get("/api/v1/profile/interests").json()["items"]}
    assert other.post("/api/v1/profile/interests", json={"term": "a; drop"}).status_code == 400
    other.post("/api/v1/profile/interests/delete", json={"term": "gasa"})


def test_nit_change_recomputes_in_background(world):
    c = _login("nonit")
    assert c.post("/api/v1/org/suppliers", json={"nit": "900002", "label": "x"}).status_code == 200
    svc.wait_idle()
    assert any("zanahoria" in t["term"] for t in _terms(world["nonit"]))
    c.delete("/api/v1/org/suppliers/900002")
    svc.wait_idle()
    assert _terms(world["nonit"]) == []


def test_feature_flag_off(world, monkeypatch):
    c = _login("hist")
    monkeypatch.setattr(settings, "interest_profile_enabled", False)
    assert c.get("/api/v1/profile/interests").status_code == 404
    assert c.get("/api/v1/auth/me").json()["interest_profile"] is False
    res = _search(c)
    assert res["interests"] is None and res["total"] == _search(c, None)["total"]
    svc.schedule([world["hist"]])  # no hace nada


def test_cli_backfill(world, capsys):
    from app.cli import main
    assert main(["profiles", "--user", "hist@int.test"]) == 0
    assert "pañales" in capsys.readouterr().out


def test_tables_are_reversible(seeded):
    from app.schema import INTEREST_TABLES, interest_tables
    names = {t.name for t in INTEREST_TABLES}
    interest_tables("down")
    assert not names & set(sa.inspect(engine).get_table_names())
    assert "tender" in sa.inspect(engine).get_table_names()
    interest_tables("up")
    assert names <= set(sa.inspect(engine).get_table_names())
