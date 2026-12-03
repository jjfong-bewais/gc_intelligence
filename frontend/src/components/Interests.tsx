import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { IconX } from "./icons";
import { ErrorBox, Loading } from "./ui";

/** Perfil de intereses: términos calculados de los concursos del NIT, más los que agrega la persona. */
export type InterestTerm = {
  term: string; score: number | null; n_tenders: number; origin: "auto" | "manual"; status: "active" | "excluded";
};
/** Lo que devuelve la búsqueda: qué términos filtraron y cuáles tiene el perfil. */
export type InterestInfo = { source: "profile" | "custom" | "none"; applied: string[]; profile: string[] };
/** Lo que se pide: null = ver todos; "profile" = filtro por defecto; lista = elección para esta búsqueda. */
export type InterestRequest = "profile" | string[] | null;

function useEditProfile() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ action, term }: { action: "add" | "exclude" | "restore" | "delete"; term: string }) =>
      api<{ items: InterestTerm[] }>(`/profile/interests${action === "add" ? "" : `/${action}`}`, { body: { term } }),
    onSuccess: (r) => { qc.setQueryData(["interests"], r); qc.invalidateQueries({ queryKey: ["search"] }); },
  });
}

function AddTerm({ onAdd, label }: { onAdd: (t: string) => void; label: string }) {
  const [text, setText] = useState("");
  const submit = (e: FormEvent) => { e.preventDefault(); if (text.trim()) { onAdd(text.trim()); setText(""); } };
  return (
    <form onSubmit={submit} className="inline-flex items-center gap-1.5">
      <input value={text} onChange={(e) => setText(e.target.value)} maxLength={80} aria-label={label} placeholder={label}
        className="input w-44 text-[13px]" />
      <button className="chip-add" disabled={!text.trim()}>Agregar</button>
    </form>
  );
}

/** Etiquetas del listado. Quitar o agregar aquí solo cambia esta búsqueda (queda en la URL);
 * cambiar el perfil es siempre un botón aparte. */
export function InterestBar({ info, searching, onChange }: {
  info: InterestInfo; searching: boolean; onChange: (r: InterestRequest) => void; // searching: hay texto de búsqueda
}) {
  const edit = useEditProfile();
  const { source, applied, profile } = info;
  const filtering = source !== "none";
  // Solo si la persona partió de su perfil: con una lista totalmente distinta no se enumera lo que falta.
  const removed = source === "custom" && applied.some((t) => profile.includes(t)) ? profile.filter((t) => !applied.includes(t)) : [];
  const extra = source === "custom" ? applied.filter((t) => !profile.includes(t)) : [];
  const add = (t: string) => onChange([...applied, t]);
  const remove = (t: string) => { const next = applied.filter((x) => x !== t); onChange(next.length ? next : null); };

  return (
    <section aria-label="Mis intereses" className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[13px] font-medium text-stone-700">
          {filtering ? (source === "profile" ? "Según tus intereses:" : "Filtrado por:") : "Sin filtro de intereses."}
        </span>
        {applied.map((t) => (
          <span key={t} className="chip">{t}
            <button type="button" aria-label={`Quitar ${t} de esta búsqueda`} title="Quitar solo de esta búsqueda" onClick={() => remove(t)}><IconX size={14} /></button>
          </span>
        ))}
        <AddTerm onAdd={add} label="Otro término" />
        {filtering && <button type="button" className="action-pill" onClick={() => onChange(null)}>Ver todos los concursos</button>}
        {source !== "profile" && profile.length > 0 && (
          // Sobre una búsqueda por texto hay que pedirlos de forma explícita.
          <button type="button" className="action-pill" onClick={() => onChange(searching ? profile : "profile")}>Mis intereses</button>
        )}
        <Link to="/settings" className="text-[13px] font-medium">Gestionar perfil</Link>
      </div>
      {(removed.length > 0 || extra.length > 0) && (
        <div className="flex flex-col gap-1 text-xs text-stone-600">
          {removed.map((t) => (
            <span key={t}>«{t}» no se usa en esta búsqueda.{" "}
              <button type="button" className="font-medium text-red-700" disabled={edit.isPending}
                onClick={() => edit.mutate({ action: "exclude", term: t })}>Excluir de mi perfil</button>
            </span>
          ))}
          {extra.map((t) => (
            <span key={t}>«{t}» solo se usa en esta búsqueda.{" "}
              <button type="button" className="font-medium text-brand-800" disabled={edit.isPending}
                onClick={() => edit.mutate({ action: "add", term: t })}>Guardar en mi perfil</button>
            </span>
          ))}
        </div>
      )}
      {edit.error && <p className="text-xs text-red-700">{(edit.error as Error).message}</p>}
    </section>
  );
}

/** Tarjeta de Ajustes: ver y editar el perfil propio. */
export function InterestsCard() {
  const list = useQuery({ queryKey: ["interests"], queryFn: () => api<{ items: InterestTerm[] }>("/profile/interests"), refetchOnMount: "always" });
  const edit = useEditProfile();
  const items = list.data?.items ?? [];
  const active = items.filter((i) => i.status === "active");
  const excluded = items.filter((i) => i.status === "excluded");
  const hint = (i: InterestTerm) => i.origin === "manual" ? "Agregado por ti" : `En ${i.n_tenders} concurso(s) de tus NIT`;

  return (
    <section className="card flex flex-col gap-4 p-6">
      <div>
        <h2 className="h-section">Perfil de intereses</h2>
        <p className="mt-1 text-[13px] text-stone-600">
          Palabras clave de los concursos donde tus NIT ofertaron o ganaron. Filtran el listado de Concursos por defecto.
          Tras cambiar un NIT o importar datos pueden tardar un poco en actualizarse.
        </p>
      </div>
      {list.isLoading ? <Loading rows={2} /> : list.error ? <ErrorBox error={list.error} /> : (
        <>
          {!active.length && <p className="text-[13px] text-stone-600">Sin términos activos: el listado muestra todos los concursos.</p>}
          <ul className="flex flex-wrap gap-2">
            {active.map((i) => (
              <li key={i.term} className="chip" title={hint(i)}>
                {i.term}{i.origin === "manual" && <span className="text-[11px] text-stone-500">tuyo</span>}
                <button type="button" className="text-[11px] font-semibold text-red-700" disabled={edit.isPending}
                  onClick={() => edit.mutate({ action: i.origin === "manual" ? "delete" : "exclude", term: i.term })}>
                  {i.origin === "manual" ? "Eliminar" : "Excluir"}
                </button>
              </li>
            ))}
          </ul>
          <AddTerm onAdd={(term) => edit.mutate({ action: "add", term })} label="Nuevo término" />
          {excluded.length > 0 && (
            <div className="flex flex-col gap-2">
              <h3 className="eyebrow">Excluidos</h3>
              <ul className="flex flex-wrap gap-2">
                {excluded.map((i) => (
                  <li key={i.term} className="pill">
                    <span className="text-stone-500 line-through">{i.term}</span>
                    <button type="button" className="text-[11px] font-semibold text-brand-800" disabled={edit.isPending}
                      onClick={() => edit.mutate({ action: "restore", term: i.term })}>Restaurar</button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
      {edit.error && <p className="text-[13px] text-red-700">{(edit.error as Error).message}</p>}
    </section>
  );
}
