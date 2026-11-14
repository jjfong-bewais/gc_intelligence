import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useMe } from "../auth";
import FilterPanel, { WithFilters } from "../components/FilterPanel";
import TenderCard from "../components/TenderCard";
import { CONCURSOS_TABS, Empty, ErrorBox, Loading, Page, TabNav } from "../components/ui";
import { countActive, filterQuery, useViewFilters } from "../filters";
import { recsQuery } from "../queries";
import { HelpLink } from "./Guide";

const PAGE = 10; // se muestran de 10 en 10: la lista aparece de inmediato y el resto está a un clic

export default function Recommendations() {
  const [filters, setFilters] = useViewFilters("recommendations");
  const fq = filterQuery(filters);
  const me = useMe();
  const q = useQuery({ ...recsQuery(fq, me.data?.email), placeholderData: (p) => p });
  const [shown, setShown] = useState(PAGE);
  useEffect(() => setShown(PAGE), [fq]);
  const filtered = countActive(filters) > 0;
  return (
    <Page title={<span className="inline-flex items-center gap-2">Para ti <HelpLink section="para-ti" /></span>} subtitle={<>Concursos vigentes parecidos a lo que tus NIT han ganado o cotizado y a lo que marcaste como “Me interesa”. Lo que marcas como “No me interesa” baja concursos similares.
      {q.data && q.data.profile_size > 0 && ` Perfil construido con ${q.data.profile_size} concursos.`}</>}>
      <TabNav tabs={CONCURSOS_TABS} />
      <WithFilters f={filters} panel={<FilterPanel value={filters} onChange={setFilters} lockOpen />}>
        {q.isLoading ? <Loading rows={6} /> : q.error ? <ErrorBox error={q.error} /> : q.data!.items.length
          ? <>
              <div className={`list transition-opacity ${q.isFetching ? "opacity-60" : ""}`}>{q.data!.items.slice(0, shown).map((t) => <TenderCard key={t.ocid} t={t} context="recommendation" />)}</div>
              {q.data!.items.length > shown && (
                <div className="flex justify-center pt-2">
                  <button type="button" className="btn" onClick={() => setShown((n) => n + PAGE)}>Ver más ({q.data!.items.length - shown} restantes)</button>
                </div>
              )}
            </>
          : filtered && q.data!.profile_size > 0
            ? <Empty action={<button className="btn mt-2" onClick={() => setFilters({})}>Quitar filtros</button>}>Ningún concurso recomendado cumple estos filtros.</Empty>
            : <Empty action={<Link to="/settings" className="btn mt-2">Configurar NIT</Link>}>Aún no hay perfil. Agrega tus NIT en Ajustes o marca concursos que te interesen.</Empty>}
      </WithFilters>
    </Page>
  );
}
