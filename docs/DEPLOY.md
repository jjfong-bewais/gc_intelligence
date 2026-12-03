# Despliegue en la nube (MVP)

Orden recomendado. Todo el código viene del repo en GitHub.

## 1. Base de datos — Neon
1. Crea un proyecto Postgres 16 en neon.tech y copia la cadena **pooled** (`...-pooler...?sslmode=require`).
2. pgvector viene disponible; la app ejecuta `CREATE EXTENSION vector` al iniciar (`python -m app.cli init-db` también).

## 2. API — Fly.io
```bash
fly launch --no-deploy --copy-config      # cambia `app` en fly.toml por un nombre único
fly secrets set DATABASE_URL='postgresql://…' SECRET_KEY="$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')" \
  OPENAI_API_KEY=sk-… RESEND_API_KEY=re_…
fly secrets set MAIL_FROM='GC Intelligence <alertas@tudominio.com>' APP_URL=https://app.tudominio.com \
  API_URL=https://api.tudominio.com CORS_ORIGINS=https://app.tudominio.com COOKIE_DOMAIN=.tudominio.com
fly deploy
fly certs add api.tudominio.com
```
Web y API deben estar en subdominios del **mismo sitio** (`app.` y `api.`) para que la cookie de sesión httpOnly funcione.

Primer administrador (el único alta por consola; los demás usuarios se crean desde la plataforma):
```bash
fly ssh console -C "python -m app.cli create-user tu@correo.com 'contraseña-larga' --role admin --org 'Tu Empresa'"
```
Después entra a **Usuarios** (menú, solo administradores) y usa *Nuevo usuario*: el cliente recibe por correo una contraseña temporal y debe cambiarla en su primer acceso. No existe registro público.

**Al actualizar desde una versión anterior:** las columnas nuevas (`active`, `must_change_password`, `perm_overrides`) se agregan solas al arrancar. Los usuarios que ya existían con rol `admin` conservan ese rol (puede ver y administrar todos los usuarios); revisa cuáles son clientes y pásalos a usuario normal:
```bash
fly ssh console -C "python -m app.cli set-role cliente@empresa.com member"
```

**Métricas de uso:** las tablas `usage_session` y `usage_event` se crean solas al arrancar. No hay datos históricos: empiezan a llenarse desde el primer despliegue. Los eventos de más de 90 días se borran en el workflow diario (`prune-usage`); también puedes correrlo a mano con `fly ssh console -C "python -m app.cli prune-usage"`.

## 3. Web — Cloudflare Pages
Proyecto conectado al repo: root `frontend`, build `npm run build`, salida `dist`, variable `VITE_API_URL=https://api.tudominio.com`. Dominio `app.tudominio.com`. `public/_redirects` ya incluye el fallback SPA.

## 4. Ingesta y alertas — GitHub Actions
En *Settings → Secrets*: `DATABASE_URL`, `OPENAI_API_KEY`, `RESEND_API_KEY`, `SECRET_KEY` (el mismo que la API: firma los enlaces de los correos), `FLY_API_TOKEN`. En *Variables*: `MAIL_FROM`, `APP_URL`, `API_URL`.
Primera carga: Actions → "Ingesta y alertas" → Run workflow con `months_back = 0` (todo 2026; descarga ~230 MB por mes). Luego corre solo cada día.
> No verificado: que los servidores de GitHub puedan descargar de `ocds.guatecompras.gt`. Si los bloquea, ejecuta `python -m app.cli ingest` desde otra máquina (misma `DATABASE_URL`) o en un cron propio.

## 5. Correo — Resend
Verifica tu dominio y usa un remitente de ese dominio en `MAIL_FROM`.

## Notas
- **Región de Neon = región de Fly.** `fly.toml` usa `primary_region = 'iad'` (Virginia): crea el proyecto Neon en `AWS US East 1 (N. Virginia)`. Con regiones distintas cada consulta paga 10–15 ms de red. Se cambia al crear el proyecto (o migrando con `pg_dump`); no se puede mover después.
- **Arranque en frío:** `fly.toml` mantiene `min_machines_running = 1` (~US$2–4/mes) para que la primera visita no espere el arranque de la máquina. Si prefieres ahorrar, ponlo en 0 y acepta que la primera petición tarde varios segundos.
- **Neon suspende tras ~5 min sin uso** (plan gratuito). La pantalla de login llama a `GET /api/v1/warmup`, que despierta la base mientras la persona escribe su contraseña. No pongas un chequeo de salud que toque la base cada 30 s: mantendría a Neon despierto todo el día y consumiría horas de cómputo.
- **Recomendaciones precalculadas:** el workflow diario corre `python -m app.cli precompute-recs` tras la ingesta. Las tablas nuevas (`user_recommendation`, `user_rec_meta`) se crean solas al arrancar.
- **Medir:** ver [RENDIMIENTO.md](RENDIMIENTO.md). `fly ssh console -C "python -m app.cli bench-recs"` mide dentro de Fly.
- Neon duerme tras inactividad: la primera petición puede tardar ~1 s (la app usa `pool_pre_ping`).
- `PGVECTOR_TYPE=halfvec` (mitad de espacio) requiere pgvector ≥ 0.7 y **no está probado**; el predeterminado `vector` sí.
- Cambiar de proveedor/dimensión de embeddings requiere recalcularlos (`EMBEDDING_DIM`; vaciar columnas y `python -m app.cli embed`).

## Perfil de intereses (opcional, apagado por defecto)
Palabras clave por usuario, calculadas de los concursos donde sus NIT ofertaron o ganaron, usadas como filtro por defecto en «Concursos». Sin LLM ni APIs externas (`services/keywords.py`, `services/interests.py`).

**Encender, en este orden:**
1. Revisa el espacio libre en Neon: las tablas nuevas pueden pesar tanto como `tender` + `tender_item` juntas, o más.
2. Variable del repositorio `INTEREST_PROFILE_ENABLED=true` (Settings → Variables) y ejecuta el workflow «Ingesta y alertas»: la ingesta hace el backfill al terminar e imprime filas y tamaño de las tablas. A mano: `python -m app.cli profiles` (no lo corras dentro de Fly: recorre todo el corpus y 512 MB no alcanzan).
3. En `fly.toml`, `INTEREST_PROFILE_ENABLED = 'true'` y despliega.

**Apagar:** el mismo interruptor en ambos lugares. **Revertir la migración:** apaga, despliega la versión anterior y ejecuta `python -m app.cli profile-tables down` con la versión nueva (borra también los términos manuales y excluidos). Con la versión nueva en marcha, la API vuelve a crear las tablas vacías al arrancar.

**Cuándo se recalcula:** tras cada `ingest`; al agregar, cambiar o quitar un NIT (en segundo plano, con las estadísticas del último lote); y con `python -m app.cli profiles [--user correo] [--force]`.

**Costo a vigilar:** cada lote con datos nuevos vuelve a leer el texto de todos los concursos desde Neon (transferencia de salida).

**Límites conocidos:** no unifica singular y plural («pañal» ≠ «pañales»); un concurso importado no aparece en el filtro hasta que termina el cálculo posterior a la ingesta; las combinaciones guardadas y las alertas no usan el perfil.
