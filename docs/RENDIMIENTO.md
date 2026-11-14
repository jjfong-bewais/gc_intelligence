# Rendimiento de «Para ti»: cómo medir e interpretar

Guía para saber **dónde se va el tiempo** cuando las recomendaciones tardan, y para comprobar que un cambio
realmente ayudó. Hay cuatro mediciones; la primera sirve el día a día y las demás para investigar.

| # | Qué mide | Dónde se corre | Cuándo usarla |
|---|---|---|---|
| 1 | Una petición real, por tramos | Navegador (DevTools) | Siempre: «¿tardó mucho y por qué?» |
| 2 | Fases del cálculo, con conteo de consultas | `python -m app.cli bench-recs` | Antes y después de cambiar código |
| 3 | El plan de una búsqueda vectorial | `bench-recs --explain` (Postgres) | Si la búsqueda en la base sigue lenta |
| 4 | Arranque en frío | `curl` + `fly logs` | Si solo la **primera** visita es lenta |

## Por qué importa el número de consultas

Cada consulta SQL paga un viaje de ida y vuelta entre Fly y Neon. Si están en regiones distintas (p. ej. Fly en
`iad` y Neon en Ohio) cada viaje cuesta ~10–15 ms aunque la consulta tarde 1 ms. **Una petición con 300 consultas
pierde ~3 s solo en red.** Por eso la mayoría de las mejoras reducen consultas, no «aceleran» el SQL.

## 1. Server-Timing en el navegador

Toda respuesta de `/api/v1/*` trae el encabezado `Server-Timing` (se apaga con `SERVER_TIMING=false`).

1. Abre la app, DevTools (F12) → **Network** → recarga «Para ti».
2. Haz clic en la petición `recommendations?limit=40` → pestaña **Timing** → «Server Timing».

Ejemplo y cómo leerlo:

```
total   412 ms     ← lo que tardó DENTRO de la API
db      301 ms  (38 consultas)   ← tiempo y número de consultas SQL
perfil   95 ms     ← construir el perfil del usuario (ganó/cotizó/👍)
matriz   14 ms     ← similitud contra los concursos vigentes (en memoria)
hidratar 160 ms    ← completar datos de cada concurso
```

Tramos que puedes ver: `leer` (recomendaciones guardadas), `vigentes`, `perfil`, `recomendar`, `matriz` o `ann`
(búsqueda en la base), `guardar`, `exacto`, `hidratar`.

**Para comparar contra lo que ve la persona**, mira también la barra «Waiting for server response» (TTFB) de la
misma pestaña. Si `TTFB − total` es grande (> 500 ms), el tiempo se fue **fuera** de la API: arranque en frío de Fly,
red o TLS → ve a la medición 4.

Desde la consola del navegador, sin abrir el panel:

```js
performance.getEntriesByType("resource").filter(e => e.name.includes("/recommendations"))
  .map(e => ({ ttfb: Math.round(e.responseStart - e.requestStart), server: e.serverTiming.map(s => `${s.name}=${Math.round(s.duration)}`).join(" ") }))
```

## 2. Medir las fases con `bench-recs`

```bash
# Local (demo o la base que apunte DATABASE_URL)
cd backend && ../.venv/bin/python -m app.cli bench-recs -n 5

# En producción — corre DENTRO de Fly para medir la red real hacia Neon
fly ssh console -C "python -m app.cli bench-recs -n 5 --explain"
```

> **No lo corras desde tu laptop contra Neon**: mediría la red laptop↔Neon, que no es la que usa la API.

Opciones: `--user correo` (por defecto el primero con NIT), `-n` repeticiones (se reporta la mediana), `-k` cuántas
recomendaciones, `--explain` (plan de una búsqueda vectorial), `--store` (mide además lo guardado por usuario;
**escribe** en `user_recommendation`, que es exactamente lo que hace la API, pero avisa).

Salida de ejemplo (demo con 6 200 vigentes):

```
Ida y vuelta a la base: 0.2 ms (si es > 5 ms, cada consulta cuesta)
  1. perfil (build_profile)                1.5 ms        5 consultas
  2a. búsqueda en la base (ANTES)        451.8 ms       32 consultas
  2b. cargar matriz (1ª vez / recarga)    41.0 ms       15 consultas
  2c. matriz en memoria (AHORA)            2.0 ms        0 consultas
  3. hidratar (hydrate)                    2.8 ms        6 consultas
  3b. hidratar con caché de referencias    1.0 ms        5 consultas
  4a. endpoint, 1ª vez (calcula y guarda) 12.6 ms       15 consultas
  4b. endpoint con lo guardado             7.3 ms        4 consultas
```

Cómo leerlo:

- **«Ida y vuelta»** es el dato clave. En SQLite es ~0.2 ms; en Neon desde Fly debería ser < 5 ms si están en la misma
  región, y 10–20 ms si no. Multiplícalo por el número de consultas de cada fase para saber cuánto es pura red.
- **Columna «en la base»** vs. el tiempo total: si el total es mucho mayor que «en la base», el tiempo se va en Python
  (numpy, parseo de vectores) o en red; si son parecidos, la base es el cuello.
- **2a «ANTES»** en SQLite es fuerza bruta (no hay HNSW), así que su tiempo en ms **no** representa a Postgres; lo útil
  es el número de consultas. En Postgres cuenta además ~7 viajes por vector del perfil antes de la corrección de HNSW.
- **2b** se paga una vez por proceso (y de forma incremental después de cada ingesta). Si tarda segundos en Neon, es la
  descarga de embeddings (~40 MB como texto): es lo esperado y ocurre en segundo plano.
- **4a vs 4b**: la diferencia es lo que ahorra tener las recomendaciones guardadas.

## 3. EXPLAIN de la búsqueda vectorial (solo Postgres)

`bench-recs --explain` imprime `EXPLAIN (ANALYZE, BUFFERS)` de **una** búsqueda de 40 vecinos filtrada a «Vigente».
Qué buscar:

| Línea del plan | Significa | Qué hacer |
|---|---|---|
| `Index Scan using ix_tender_emb_hnsw` | Usa el índice HNSW ✔ | Nada |
| `Seq Scan on tender` + `Sort` | No usa el índice: compara contra todo | Revisa que el índice exista (`\d tender`) y que `PGVECTOR_TYPE` coincida con el índice |
| `Rows Removed by Filter` muy grande | El filtro «Vigente» descarta casi todo lo que el índice devuelve | Es el caso que motiva la matriz en memoria; confirma que `hnsw.iterative_scan` esté activo |
| `Execution Time` > 100 ms por búsqueda | Multiplícalo por el nº de vectores del perfil (hasta 40) | Usar la matriz en memoria / lo guardado |
| `Buffers: read=` alto | Datos fuera de caché de Neon (frío) | Normal tras suspensión; la 2ª ejecución debe bajar |

## 4. Arranque en frío

Síntoma: la **primera** visita tarda varios segundos y las siguientes son rápidas.

```bash
# Tiempo total de una petición simple. Espera 10+ min sin tráfico antes de la 1ª medida.
curl -s -o /dev/null -w "dns=%{time_namelookup}s tls=%{time_appconnect}s ttfb=%{time_starttransfer}s total=%{time_total}s\n" \
  https://api.TUDOMINIO.com/api/v1/warmup
# Repite de inmediato: si baja de ~0.3 s, lo lento era el arranque.

fly status          # ¿la máquina está 'started' o 'stopped'?
fly logs            # busca 'init_db listo' y 'open_index: N vigentes' con su hora: el tiempo entre el arranque
                    # de la máquina y esas líneas es lo que espera la primera persona
```

Interpretación: `ttfb` ≫ `tls` en la primera medida y no en la segunda ⇒ máquina de Fly dormida o Neon despertando.
Con `min_machines_running = 1` (ya en `fly.toml`) el primer caso desaparece; el segundo (Neon) cuesta ~1 s tras 5 min
de inactividad y el endpoint `/warmup` lo despierta desde la pantalla de login.

## Objetivos razonables (MVP, < 100 usuarios)

| Medida | Objetivo | Revisar si... |
|---|---|---|
| `total` de `/recommendations` (con lo guardado) | < 150 ms | > 400 ms |
| Consultas por petición de «Para ti» | < 15 | > 40 |
| `/recommendations` con cálculo en vivo (1ª vez del día) | < 500 ms | > 1.5 s |
| Primera visita del día (con máquina encendida) | < 1.5 s hasta ver la lista | > 3 s |
| Memoria del índice de vigentes | < 50 MB | > 150 MB (ver abajo) |

## Procedimiento para comprobar un cambio

1. Corre `bench-recs -n 5` **antes** (en Fly) y guarda la salida.
2. Despliega el cambio y corre otra vez.
3. En el navegador, con caché desactivada (DevTools → Network → «Disable cache»), compara `total`, `db` y número de
   consultas de `recommendations`.
4. Anota los resultados aquí abajo para no depender de la memoria.

| Fecha | Cambio | `total` | Consultas | Notas |
|---|---|---|---|---|
| | línea base | | | |

## Qué se implementó y cómo ajustarlo

| Pieza | Dónde | Ajuste |
|---|---|---|
| Parámetros HNSW una vez por transacción | `services/vectors.py` | — |
| Matriz de vigentes en memoria (exacta) | `services/open_index.py`, `recommend.py` | `OPEN_INDEX_TTL_SECONDS` (60): cada cuánto revisar si hay cambios |
| Referencias por clase en 1 consulta + caché | `services/search.py` (`class_reference`) | `REFERENCE_CACHE_SECONDS` (600; 0 = sin caché) |
| Recomendaciones guardadas por usuario | `services/rec_store.py`, tablas `user_recommendation`/`user_rec_meta` | `RECS_STORE_SIZE` (200), `RECS_MAX_AGE_HOURS` (24) |
| Recálculo diario | workflow «Ingesta y alertas» → `python -m app.cli precompute-recs` | — |
| Calentamiento | `GET /api/v1/warmup` (público), llamado desde el login | — |
| Máquina siempre encendida | `fly.toml` (`min_machines_running = 1`) | ~US$2–4/mes |

Notas operativas:

- **Frescura.** Un concurso nuevo aparece en «Para ti» tras la ingesta y el paso `precompute-recs` (o, a más tardar,
  `RECS_MAX_AGE_HOURS`). Un concurso que deja de estar vigente desaparece de inmediato (se verifica en cada petición).
  Un 👍/👎 o un cambio de NIT invalida lo guardado de inmediato.
- **Memoria.** La matriz ocupa `vigentes × 512 × 4` bytes: 6 221 ⇒ 12.7 MB; 100 000 ⇒ 205 MB (no cabe holgado en la
  máquina de 512 MB). Antes de llegar ahí: pasar la matriz a `float16` (mitad) o dejar solo lo guardado por usuario.
- **Primera carga tras un despliegue.** La matriz se descarga en segundo plano al arrancar. Mientras no esté lista, «Para
  ti» usa el camino anterior (búsqueda en la base): correcto pero más lento. El log lo marca con `open_index: N vigentes`.
- **Cobertura.** Las coincidencias con el **inventario** siguen siendo una búsqueda vectorial por producto (los ítems de
  los concursos son muchos más que los concursos y no caben en memoria con el mismo criterio); por eso se separó del
  tablero (`/dashboard/inventory`) para que no retrase lo demás.
