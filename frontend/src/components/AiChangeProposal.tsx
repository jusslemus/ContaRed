import { useState } from "react";

export type ChangeProposal = { id: string; motivo: string; cambios: { tipo: string; archivo?: string; hoja?: string; fila?: number; columna?: string; fila_encabezados?: number; mapping?: Record<string, string | number>; date_format?: string; origen?: string }[] };
type MatchChange = { referencia?: string; monto_banco?: string; monto_contabilidad?: string; archivo_banco?: string; fila_banco?: number | string; archivo_contabilidad?: string; fila_contabilidad?: number | string };
type Preview = { movimientos_antes: Record<string, number>; movimientos_despues: Record<string, number>; cambios_cruces: { agregados: MatchChange[]; retirados: MatchChange[]; total_agregados: number; total_retirados: number }; moneda: string; antes: Record<string, string | null>; despues: Record<string, string | null>; huella_preview: string; diagnosticos: { codigo?: string; mensaje?: string }[]; confirmable: boolean };
type Props = { proposal: ChangeProposal; apiBaseUrl: string; accessToken: string; companyId: string; countryCode: string; accountId: string; jobId: string; onApplied?: (jobId: string, accountId: string) => Promise<void> };
const labels: Record<string, string> = { saldo_final_banco: "Saldo Banco", saldo_final_contabilidad: "Saldo Contabilidad", diferencia_original: "Diferencia original", diferencia_residual_pendiente: "Diferencia pendiente" };

function money(value: string | null | undefined, currency: string) {
  if (value == null || value === "" || !Number.isFinite(Number(value))) return "No disponible";
  return new Intl.NumberFormat("es-GT", { style: "currency", currency: currency === "GTQ" ? "GTQ" : "USD" }).format(Number(value));
}

export default function AiChangeProposal(props: Props) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [applied, setApplied] = useState<{ id: string; cuenta_id: string } | null>(null);
  const [cancelled, setCancelled] = useState(false);
  async function action(confirm: boolean) {
    if (busy || applied) return;
    setBusy(true); setError("");
    try {
      const response = await fetch(`${props.apiBaseUrl}/api/v1/conciliaciones-directas/trabajos/${props.jobId}/ayuda-ia/propuestas/${props.proposal.id}/${confirm ? "confirmar" : "previsualizar"}/`, {
        method: "POST", headers: { Authorization: `Bearer ${props.accessToken}`, "Content-Type": "application/json" },
        body: JSON.stringify({ empresa_id: props.companyId, pais_codigo: props.countryCode, cuenta_id: props.accountId, confirmar: confirm, huella_preview: confirm ? preview?.huella_preview : undefined }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : Object.values(data).flat().join(" ") || "No se pudo procesar la propuesta.");
      if (!confirm) setPreview(data as Preview);
      else {
        setApplied({ id: data.id, cuenta_id: data.cuenta_id });
        await props.onApplied?.(data.id, data.cuenta_id);
      }
    } catch (reason) { setError(reason instanceof Error ? reason.message : "No se pudo completar la operación. Podés reintentar esta misma propuesta sin crear otra versión."); }
    finally { setBusy(false); }
  }
  if (cancelled) return <p className="ai-chat-note">Propuesta descartada. No se aplicó ningún cambio.</p>;
  return <section className="ai-change-proposal" aria-label="Propuesta de cambio">
    <strong>Cambio propuesto · Requiere tu confirmación</strong><p>{props.proposal.motivo}</p>
    <ul>{props.proposal.cambios.map((change, index) => <li key={index}>{change.tipo === "recalcular" ? "Recalcular con los documentos originales y las reglas de ContaRed." : change.tipo === "saldo_desde_documento" ? `Tomar el saldo de ${change.archivo}, hoja ${change.hoja}, celda ${change.columna}${change.fila}.` : `Releer ${change.archivo}, hoja ${change.hoja}, con encabezados en fila ${change.fila_encabezados}.`}{change.mapping && <small>{Object.entries(change.mapping).map(([field, column]) => `${field.replaceAll("_", " ")}: columna ${column}`).join(" · ")}</small>}</li>)}</ul>
    {!applied && !preview && <button type="button" disabled={busy} onClick={() => void action(false)}>{busy ? "Calculando vista previa…" : "Revisar antes y después"}</button>}
    {preview && !applied && <>
      <table><thead><tr><th>Concepto</th><th>Actual</th><th>Propuesto</th></tr></thead><tbody>{Object.entries(labels).map(([key, label]) => <tr key={key}><th>{label}</th><td>{money(preview.antes[key], preview.moneda)}</td><td>{money(preview.despues[key], preview.moneda)}</td></tr>)}</tbody></table>
      <table><thead><tr><th>Movimientos</th><th>Actual</th><th>Propuesto</th></tr></thead><tbody>{Object.entries({ cruces_confirmados: "Cruces confirmados", pendientes_banco: "Sin pareja en Banco", pendientes_contabilidad: "Sin pareja en Contabilidad" }).map(([key, label]) => <tr key={key}><th>{label}</th><td>{preview.movimientos_antes[key]}</td><td>{preview.movimientos_despues[key]}</td></tr>)}</tbody></table>
      {(preview.cambios_cruces.total_agregados > 0 || preview.cambios_cruces.total_retirados > 0) && <details><summary>Revisar cruces que cambiarían</summary>{(["agregados", "retirados"] as const).map((kind) => <div key={kind}><strong>{kind === "agregados" ? "Nuevos" : "Retirados"}: {kind === "agregados" ? preview.cambios_cruces.total_agregados : preview.cambios_cruces.total_retirados}</strong><ul>{preview.cambios_cruces[kind].map((item, index) => <li key={index}>Referencia {item.referencia || "sin referencia"} · Banco {money(item.monto_banco, preview.moneda)} / Contabilidad {money(item.monto_contabilidad, preview.moneda)}<small>{item.archivo_banco} fila {item.fila_banco} / {item.archivo_contabilidad} fila {item.fila_contabilidad}</small></li>)}</ul></div>)}<small>Se muestran hasta veinte cruces por grupo.</small></details>}
      {!!preview.diagnosticos.length && <details><summary>Observaciones para revisar</summary><ul>{preview.diagnosticos.map((item, index) => <li key={index}>{item.mensaje || item.codigo?.replaceAll("_", " ")}</li>)}</ul></details>}
      {!!preview.diagnosticos.length && <p>La nueva versión conserva {preview.diagnosticos.length} observación(es) para revisar. Aplicar la propuesta no significa que la conciliación esté resuelta.</p>}
      <p>Se guardará una versión nueva. Los documentos y la conciliación anterior se conservarán.</p>
      <button type="button" disabled={busy || !preview.confirmable} onClick={() => void action(true)}>{busy ? "Guardando versión…" : "Confirmar y guardar nueva versión"}</button>
    </>}
    {!applied && <button type="button" className="ai-change-cancel" disabled={busy} onClick={() => setCancelled(true)}>Descartar propuesta</button>}
    {busy && <p role="status">{preview ? "Guardando con tu confirmación…" : "ContaRed está recalculando la vista previa…"}</p>}
    {applied && <p role="status">Nueva versión guardada. <button type="button" onClick={() => void props.onApplied?.(applied.id, applied.cuenta_id)}>Abrir versión</button></p>}
    {error && <p role="alert" className="ai-chat-error">{error}</p>}
  </section>;
}
