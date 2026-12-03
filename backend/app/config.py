"""Configuración por variables de entorno (o archivo .env en la raíz del repo)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from .services.keywords import DOMAIN_STOPWORDS

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(REPO_ROOT / ".env"), ".env"), extra="ignore"
    )

    # demo | prod. En demo se muestra un aviso de datos sintéticos en la interfaz.
    gc_mode: str = "prod"

    # SQLite para la demo local; en la nube, la cadena de conexión de Neon.
    database_url: str = f"sqlite:///{REPO_ROOT}/demo/demo.db"

    # Sesiones y cookies
    secret_key: str = "dev-insecure-change-me"
    session_days: int = 14
    cookie_secure: bool = False
    cookie_samesite: str = "lax"
    cookie_domain: str | None = None
    cors_origins: str = ""  # lista separada por comas

    # Embeddings: "local" (demo, sin red) u "openai"
    embeddings_provider: str = "local"
    embedding_dim: int = 512
    openai_api_key: str = ""
    openai_embedding_model: str = "text-embedding-3-small"
    # "vector" (float32, probado) o "halfvec" (mitad de espacio, requiere pgvector >= 0.7)
    pgvector_type: str = "vector"

    # Umbrales de coincidencia con inventario (depende del modelo de embeddings)
    match_threshold: float = 0.5

    # Correo: console | file | resend
    mail_provider: str = "console"
    resend_api_key: str = ""
    mail_from: str = "GC Intelligence <alertas@example.com>"
    app_url: str = "http://localhost:8000"
    api_url: str = ""  # URL pública de la API (enlaces del correo). Por defecto app_url.
    outbox_dir: str = str(REPO_ROOT / "demo" / "outbox")

    # Datos
    data_year: int = 2026
    data_from: str = "2024-01"  # primer mes a cargar (AAAA-MM)
    guatecompras_base: str = "https://ocds.guatecompras.gt"

    # Métricas de uso (panel de administración)
    metrics_tz_offset: int = -6  # horas respecto a UTC para agrupar por día/hora (Guatemala no tiene horario de verano)
    usage_retention_days: int = 90  # los eventos de uso más viejos se eliminan (comando prune-usage)

    # Rendimiento
    server_timing: bool = True  # encabezado Server-Timing en /api/v1 (ver docs/RENDIMIENTO.md)
    reference_cache_seconds: int = 600  # caché en memoria de la mediana por clase UNSPSC (0 = sin caché)
    open_index_ttl_seconds: int = 60  # cada cuánto revisar si hay concursos vigentes nuevos para el índice en memoria
    recs_max_age_hours: int = 24  # antigüedad máxima de las recomendaciones precalculadas por usuario
    recs_store_size: int = 200  # cuántas recomendaciones guardar por usuario al precalcular

    # Perfil de intereses (palabras clave calculadas de los concursos del NIT). Apagado por defecto.
    interest_profile_enabled: bool = False
    interest_a0: float = 500.0  # fuerza del prior de Dirichlet
    interest_top_n: int = 10  # términos automáticos por usuario
    interest_min_df: int = 2  # se ignoran los términos presentes en menos concursos
    interest_domain_stopwords: str = DOMAIN_STOPWORDS  # lista separada por comas

    # Frontend compilado servido por la API (útil en la demo local)
    frontend_dist: str = str(REPO_ROOT / "frontend" / "dist")

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url.strip()
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        return url

    @property
    def is_sqlite(self) -> bool:
        return self.sqlalchemy_url.startswith("sqlite")

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def public_api_url(self) -> str:
        return (self.api_url or self.app_url).rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
