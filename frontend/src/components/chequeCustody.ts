type Data = Record<string, any>;

export function findChequeControl(result: Data | undefined, movement: Data, evidence?: Data) {
  const original = movement.datos_originales ?? {};
  const source = {
    archivo: evidence?.archivo || original.archivo,
    hoja: evidence?.hoja || original.hoja,
    fila: evidence?.fila || movement.fila_origen || movement.fila,
  };
  if (!source.archivo || !source.hoja || !source.fila) return undefined;
  return result?.control_cheques_fisicos?.find((item: Data) =>
    item.evidencia?.archivo === source.archivo && item.evidencia?.hoja === source.hoja
    && String(item.evidencia?.fila) === String(source.fila));
}


export function missingChequeLocations(result: Data, rows: Data[], countryCode: "GT" | "SV") {
  const allowed = countryCode === "SV" ? ["en_oficina", "en_recepcion", "entregado"] : ["en_oficina", "entregado"];
  return rows.filter(row => !allowed.includes(findChequeControl(result, row.movement, row.evidence)?.ubicacion?.estado));
}
