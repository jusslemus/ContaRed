type Data = Record<string, any>;
export type UnmatchedMovement = {
  id: string; side: "banco" | "contabilidad"; movement: Data; evidence: Data;
  status: "Sin coincidencia" | "Por confirmar"; note?: string; followUp?: Data;
};

function sourceKey(movement: Data, evidence: Data) {
  const row = evidence.fila ?? movement.fila_origen;
  return evidence.archivo && evidence.hoja && row != null
    ? JSON.stringify([evidence.archivo, evidence.hoja, String(row)]) : null;
}

export function unmatchedMovements(result: Data): Record<"banco" | "contabilidad", UnmatchedMovement[]> {
  const process = result.proceso_conciliacion ?? {};
  const summary = result.resumen ?? {};
  const difference = summary.explicacion_diferencia ?? {};
  const paidIds = new Set<string>();
  for (const cut of result.cheques ?? []) for (const record of cut.registros ?? []) {
    for (const payment of record.cobro_identificado ?? []) if (payment.movimiento_id != null) paidIds.add(String(payment.movimiento_id));
  }
  for (const item of [...(summary.partidas_conciliatorias ?? []), ...(difference.partidas_explicativas ?? [])]) {
    if (item.tipo === "cheque_historico_cobrado" && (item.verificado || item.verificada)) {
      const id = item.movimiento_id ?? item.id;
      if (id != null) paidIds.add(String(id));
    }
  }
  const output = { banco: [] as UnmatchedMovement[], contabilidad: [] as UnmatchedMovement[] };
  for (const side of ["banco", "contabilidad"] as const) {
    const prefix = side === "banco" ? "bank" : "books";
    const confirmedSources = new Set<string>();
    for (const match of process.coincidencias_confirmadas ?? []) {
      const movement = match[side] ?? {};
      const evidence = { ...(movement.datos_originales ?? {}), ...(match[`evidencia_${side}`] ?? {}) };
      const key = sourceKey(movement, evidence);
      if (key) confirmedSources.add(key);
    }
    const rows = new Map<string, UnmatchedMovement>();
    const sourceIds = new Map<string, string>();
    const add = (item: Data, review: boolean, fallback: string, note?: string) => {
      const movement = item.movimiento ?? item;
      const evidence = { ...(movement.datos_originales ?? {}), ...(item.evidencia ?? {}) };
      const source = sourceKey(movement, evidence);
      const suppliedId = item.movimiento_id ?? item.id ?? (item.indice != null ? `${prefix}:${item.indice}` : null);
      if (source && confirmedSources.has(source)) return;
      if (side === "banco" && suppliedId != null && paidIds.has(String(suppliedId))) return;
      const id = source && sourceIds.has(source) ? sourceIds.get(source)! : String(suppliedId ?? source ?? fallback);
      const previous = rows.get(id);
      rows.set(id, {
        id, side, movement: previous?.movement ?? movement, evidence: { ...evidence, ...(previous?.evidence ?? {}) },
        status: review || previous?.status === "Por confirmar" ? "Por confirmar" : "Sin coincidencia",
        note: note ?? item.estado_al_cierre ?? item.situacion ?? previous?.note,
        followUp: item.reflejado_en_periodo_posterior ?? previous?.followUp,
      });
      if (source) sourceIds.set(source, id);
    };
    (process.movimientos_sin_contraparte?.[side] ?? []).forEach((item: Data, i: number) => add(item, false, `raw:${side}:${i}`));
    (difference.pendientes?.[side]?.movimientos ?? []).forEach((item: Data, i: number) => add(item, false, `explained:${side}:${i}`));
    for (const group of [...(process.alternativas_ambiguas ?? []), ...(process.diferencias_importe ?? [])]) {
      (group[side] ?? []).forEach((movement: Data, i: number) => {
        const index = group[`${side}_indices`]?.[i];
        add({ movimiento: movement, id: group[`${side}_ids`]?.[i] ?? (index != null ? `${prefix}:${index}` : undefined) }, true, `group:${side}:${rows.size}`, group.explicacion ?? group.criterio);
      });
    }
    for (const candidate of difference.candidatos ?? []) {
      (candidate[side] ?? []).forEach((item: Data, i: number) => add(item, true, `candidate:${side}:${rows.size}:${i}`, candidate.explicacion ?? candidate.criterio));
    }
    output[side] = [...rows.values()];
  }
  return output;
}
