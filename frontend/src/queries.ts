import { QueryClient, queryOptions } from "@tanstack/react-query";
import { api, Tender } from "./api";
import { filterQuery, loadViewFilters } from "./filters";
import { readCache, writeCache } from "./persist";
import type { Me } from "./auth";

export type RecsResponse = { items: Tender[]; profile_size: number };

export const RECS_LIMIT = 40;

/** «Para ti». Sin filtros se recuerda en el navegador (por persona) para mostrarse al instante. */
export function recsQuery(fq: string, who?: string) {
  const ck = who && !fq ? `recs:${who}` : null;
  return queryOptions({
    queryKey: ["recs", fq],
    queryFn: async () => {
      const d = await api<RecsResponse>(`/recommendations?limit=${RECS_LIMIT}${fq ? `&${fq}` : ""}`);
      if (ck) writeCache(ck, d);
      return d;
    },
    initialData: () => (ck ? readCache<RecsResponse>(ck)?.data : undefined),
    initialDataUpdatedAt: () => (ck ? readCache<RecsResponse>(ck)?.at : undefined),
  });
}

/** Los 5 recomendados del tablero (aparte del resto del tablero para que los indicadores no esperen). */
export function dashRecsQuery(fq: string, who?: string) {
  const ck = who && !fq ? `dash-recs:${who}` : null;
  return queryOptions({
    queryKey: ["dashboard-recs", fq],
    queryFn: async () => {
      const d = await api<{ items: Tender[] }>(`/dashboard/recommended${fq ? `?${fq}` : ""}`);
      if (ck) writeCache(ck, d);
      return d;
    },
    initialData: () => (ck ? readCache<{ items: Tender[] }>(ck)?.data : undefined),
    initialDataUpdatedAt: () => (ck ? readCache<{ items: Tender[] }>(ck)?.at : undefined),
  });
}

export const dashInventoryQuery = (fq: string) => queryOptions({
  queryKey: ["dashboard-inv", fq],
  queryFn: () => api<{ items: Tender[]; count: number; inventory_items: number }>(`/dashboard/inventory${fq ? `?${fq}` : ""}`),
});

/** Pide por adelantado lo que la persona probablemente abrirá (pasar el cursor por la pestaña, o estar en el tablero). */
export function prefetchRoute(qc: QueryClient, to: string): void {
  if (to !== "/recommendations") return;
  const who = qc.getQueryData<Me>(["me"])?.email;
  void qc.prefetchQuery(recsQuery(filterQuery(loadViewFilters("recommendations")), who));
}
