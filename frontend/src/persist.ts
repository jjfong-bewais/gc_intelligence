/** Caché local de las pantallas más pesadas: al volver (o recargar) se ve la última lista al instante y se
 * actualiza en segundo plano. Está ligada al correo de la persona y se borra al cerrar sesión. */
const PREFIX = "gc.cache.v1:";
const MAX_AGE_MS = 24 * 3600_000;

export function readCache<T>(key: string): { data: T; at: number } | undefined {
  try {
    const raw = localStorage.getItem(PREFIX + key);
    if (!raw) return undefined;
    const { data, at } = JSON.parse(raw) as { data: T; at: number };
    if (!at || Date.now() - at > MAX_AGE_MS) return undefined;
    return { data, at };
  } catch { return undefined; }
}

export function writeCache(key: string, data: unknown): void {
  try { localStorage.setItem(PREFIX + key, JSON.stringify({ data, at: Date.now() })); }
  catch { /* sin almacenamiento o lleno: no pasa nada, solo se pierde la ayuda */ }
}

export function clearCache(): void {
  try {
    for (const k of Object.keys(localStorage)) if (k.startsWith(PREFIX)) localStorage.removeItem(k);
  } catch { /* sin almacenamiento */ }
}
