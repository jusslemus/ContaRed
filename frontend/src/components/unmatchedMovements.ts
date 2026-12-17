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
  const reviewedIds = new Set<string>(result.movimientos_revisados_ids ?? []);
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
    const resolvedIds = new Set<string>();
    const resolveRow = (item: Data) => {
      const movement = item.movimiento ?? item;
      const id = item.id ?? item.movimiento_id;
      if (id != null) resolvedIds.add(String(id));
      const key = sourceKey(movement, { ...(movement.datos_originales ?? {}), ...(item.evidencia ?? {}) });
      if (key) confirmedSources.add(key);
    };
    for (const group of process.anulaciones_identificadas?.[side] ?? []) {
      if (Number(group.neto) === 0) (group.movimientos ?? []).forEach(resolveRow);
    }
    for (const group of process.agrupaciones_confirmadas ?? []) {
      if (!group.verificado) continue;
      (group[side] ?? []).forEach((movement: Data, index: number) => resolveRow({
        movimiento: movement, id: group[`${side}_ids`]?.[index],
      }));
    }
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
      if (suppliedId != null && reviewedIds.has(String(suppliedId))) return;
      if (suppliedId != null && resolvedIds.has(String(suppliedId))) return;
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
    for (const finding of result.hallazgos_conciliacion ?? []) {
      if (finding.estado !== "por_revisar") continue;
      for (const item of finding.filas ?? []) {
        if (item.lado === (side === "banco" ? "Banco" : "Contabilidad")) add(item, true, `finding:${side}:${rows.size}`, finding.explicacion);
      }
    }
    output[side] = [...rows.values()];
  }
  return output;
}

// A bank cheque here is a recorded collection without a confirmed books partner;
// it must never be added to the outstanding-cheque balance.
export function isChequeMovement(movement: Data): boolean {
  const description = String(movement.descripcion ?? "");
  if (/\b(?:comisi[oó]n|iva|impuesto)\b/i.test(description)) return false;
  const number = String(movement.numero_cheque ?? "").trim();
  return Boolean(number && !/^0+$/.test(number))
    || /^(CQ|CK|CH)$/i.test(String(movement.codigo_tt ?? "").trim())
    || /\b(?:cheques?|chq|chk)\b/i.test(description);
}

export function unmatchedChequeMovements(result: Data, displayed: Data[] = []) {
  const pending = unmatchedMovements(result);
  const covered = new Set(displayed.map(row => {
    const movement = row.movement ?? row.movimiento ?? row;
    return sourceKey(movement, { ...(movement.datos_originales ?? {}), ...(row.evidence ?? row.evidencia ?? {}) });
  }).filter(Boolean));
  return Object.fromEntries((["banco", "contabilidad"] as const).map(side => [side,
    pending[side].filter(row => isChequeMovement(row.movement)
      && !covered.has(sourceKey(row.movement, row.evidence))).map(row => ({...row,
        note: side === "banco"
          ? "Cobro registrado en Banco; falta identificar su contraparte en Contabilidad. No es un cheque en circulación."
          : row.note ?? "Movimiento de cheque sin cruce confirmado en Banco; requiere revisar su emisión y estado."
      }))
  ])) as Record<"banco" | "contabilidad", UnmatchedMovement[]>;
}
