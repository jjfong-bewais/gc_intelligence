"""Palabras clave del perfil de intereses: cálculo local y determinista (sin LLM ni APIs externas).

Solo biblioteca estándar y funciones puras. La normalización es distinta de `services/text.normalize`
(la de la búsqueda): aquí se conserva la ñ, no se expanden abreviaturas y la puntuación separa términos.

Ranking: z-score de log-odds con prior de Dirichlet informativo (Monroe, Colaresi y Quinn, 2008),
comparando los concursos del NIT contra el resto. Cada término cuenta una sola vez por concurso."""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from typing import Iterable, Mapping, NamedTuple

# Subir este número cuando cambie cualquier regla: fuerza a rehacer estadísticas y textos de coincidencia.
ALGO_VERSION = "kw-1"
MAX_NGRAM = 3
MAX_TOKEN = 40  # «palabras» más largas son códigos o texto pegado

SPANISH_STOPWORDS = frozenset("""
a al algo algunas algunos ante antes aquel aquella aquellas aquellos aqui asi aun aunque bajo bien cada casi como con
contra cual cuales cualquier cuando cuanto de del desde donde dos durante e el ella ellas ellos en entre era eran es esa
esas ese eso esos esta estaba estaban estan estar estas este esto estos fin fue fueron ha habia han hasta hay la las le les
lo los mas me mediante mi mientras mismo mucho muy ni no nos o os otra otras otro otros para pero poco por porque pues que
quien quienes se sea sean segun ser si sido sin sino sobre son su sus tal tambien tan tanto te tener tiene tienen toda todas
todo todos tras tres tu u un una uno unos unas usted ustedes y ya yo
""".split())

# Palabras del dominio que aparecen en casi cualquier concurso. Configurable con INTEREST_DOMAIN_STOPWORDS.
DOMAIN_STOPWORDS = (
    "adquisicion,adquisiciones,adq,compra,compras,contratacion,contrataciones,suministro,suministros,entrega,"
    "municipalidad,municipalidades,municipal,municipio,departamento,guatemala,ministerio,direccion,renglon,renglones,"
    "solicitud,pedido,uso,utilizado,utilizados,utilizara,necesario,necesarios,diferentes,distintos,varios,varias,"
    "nog,año,años"
)


class Ranked(NamedTuple):
    term: str
    score: float
    support: int  # concursos del NIT que contienen el término


def normalize_kw(text: str | None) -> str:
    """minúsculas, sin tildes ni diéresis, conservando la ñ. La puntuación se mantiene."""
    out: list[str] = []
    for ch in unicodedata.normalize("NFD", (text or "").lower()):
        if unicodedata.combining(ch):
            if ch == "̃" and out and out[-1] == "n":  # virgulilla sobre n -> ñ
                out[-1] = "ñ"
            continue
        out.append(ch)
    return "".join(out)


_BOUNDARY = re.compile(r"[^a-zñ0-9 \t\xa0]+")


def segments(text: str | None) -> list[list[str]]:
    """Tramos de palabras sin puntuación ni saltos de línea entre ellas."""
    return [words for part in _BOUNDARY.split(normalize_kw(text)) if (words := part.split())]


def parse_stopwords(domain: str) -> frozenset[str]:
    """Español + lista del dominio (separada por comas), con la misma normalización."""
    return SPANISH_STOPWORDS | frozenset(w for part in domain.split(",") for seg in segments(part) for w in seg)


def _edge_ok(word: str, stop: frozenset[str]) -> bool:
    return len(word) > 1 and not word.isdigit() and word not in stop


def doc_terms(fields: Iterable[str | None], stop: frozenset[str]) -> set[str]:
    """Términos (n-gramas de 1 a 3) de un concurso. `fields`: título y descripciones; un término no cruza campos."""
    out: set[str] = set()
    for text in fields:
        for words in segments(text):
            ok = [_edge_ok(w, stop) for w in words]
            short = [len(w) <= MAX_TOKEN for w in words]
            for i in range(len(words)):
                if not ok[i]:
                    continue
                for j in range(i, min(i + MAX_NGRAM, len(words))):
                    if not short[j]:
                        break
                    if ok[j]:
                        out.add(" ".join(words[i:j + 1]))
    return out


def match_text(fields: Iterable[str | None]) -> str:
    """Texto sobre el que filtra el listado: ' tramo | tramo | '. Un término coincide si aparece como
    ' término ' (palabras completas, sin cruzar puntuación). Los tramos repetidos se guardan una vez."""
    seen: dict[str, None] = {}
    for text in fields:
        for words in segments(text):
            seen[" ".join(words)] = None
    return f" {' | '.join(seen)} " if seen else ""


def clean_term(raw: str | None) -> str | None:
    """Término escrito por una persona -> forma normalizada, o None si no sirve."""
    segs = segments(raw)
    if len(segs) != 1:
        return None
    term = " ".join(segs[0])
    return term if 2 <= len(term) <= 80 else None


def _contains(longer: str, shorter: str) -> bool:
    return f" {shorter} " in f" {longer} "


def rank_terms(
    support: Mapping[str, int], n_tenders: int, df: Mapping[str, int], total: int, *,
    a0: float = 500.0, top_n: int = 10, min_df: int = 2, skip: frozenset[str] | set[str] = frozenset(),
) -> list[Ranked]:
    """`support`: concursos del NIT que contienen cada término. `df`: concursos de TODO el corpus (incluidos
    los del NIT) que lo contienen. `total`: suma de `df` sobre los términos con df >= min_df.
    `skip`: términos que no deben ocupar lugar (manuales y excluidos)."""
    # Si las estadísticas son más viejas que los datos del NIT, el apoyo no puede superar al total.
    y = {t: min(c, df[t]) for t, c in support.items() if df.get(t, 0) >= min_df}
    n_i = sum(y.values())
    n_j = total - n_i
    if not y or n_j <= 0 or a0 <= 0:
        return []
    need = min(2, n_tenders)
    scored: list[Ranked] = []
    for term, y_i in y.items():
        if y_i < need or term in skip:
            continue
        alpha = a0 * df[term] / total
        y_j = df[term] - y_i
        rest_i = n_i + a0 - y_i - alpha
        rest_j = n_j + a0 - y_j - alpha
        if rest_i <= 0 or rest_j <= 0:
            continue
        delta = math.log((y_i + alpha) / rest_i) - math.log((y_j + alpha) / rest_j)
        z = delta / math.sqrt(1 / (y_i + alpha) + 1 / (y_j + alpha))
        if z > 0:
            scored.append(Ranked(term, round(z, 6), y_i))
    scored.sort(key=lambda r: (-r.score, -len(r.term), r.term))
    chosen: list[Ranked] = []
    for r in scored:
        if len(chosen) >= top_n:
            break
        if not any(_contains(c.term, r.term) or _contains(r.term, c.term) for c in chosen):
            chosen.append(r)
    return chosen


def count_support(docs: Iterable[set[str]]) -> Counter:
    c: Counter = Counter()
    for terms in docs:
        c.update(terms)
    return c
