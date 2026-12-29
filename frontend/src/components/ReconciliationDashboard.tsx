import { findChequeControl, missingChequeLocations } from "./chequeCustody";
import { unmatchedMovements, unmatchedChequeMovements } from "./unmatchedMovements";
import { type ReactNode, useEffect, useRef, useState } from "react";

type Props = {
  aiHelp?: ReactNode;
  result: Record<string, any>;
  job?: Record<string, any>;
  companyName: string;
  countryCode: "GT" | "SV";
  saved?: boolean;
  onBackToHistory?: () => void;
  onBackLabel?: string;
  onSave?: () => void;
  onDiscard?: () => void;
  onDownloadExcel?: () => void;
  onDownloadPdf?: () => void;
  onPrint?: () => void;
  onRecalculate?: () => void;
  canEdit?: boolean;
  onResolveClosingBalance?: (resolution: { tipo: "confirmar" | "manual"; saldo?: string; motivo?: string }) => Promise<void>;
  onConfirmObservation?: (index: number, code: string) => Promise<void>;
  onRefreshChequeLocations?: () => Promise<void>;
  onChequeLocation?: (chequeId: string, location: string) => Promise<void>;
  onSaveBankOnlyComment?: (comment: string) => Promise<void>;
  onReviewFinding?: (review: { hallazgo_id: string; huella: string; resolucion: string; banco_id?: string; motivo: string }) => Promise<void>;
  onReplaceClosingFile?: (filename?: string) => void;
  onOpenPreviousReconciliation?: (jobId: string, accountId: string) => void;
  onOpenSource?: (filename: string) => void;
  onReadSourceRow?: (source: SourceLocation) => Promise<SourceRow>;
  saving?: boolean;
};

export type SourceLocation = { archivo: string; hoja: string; fila: number };
export type SourceRow = SourceLocation & {
  celdas: { columna: string; encabezado: string | null; valor: string | number | boolean }[];
};

function SourceRowPreview({ source, label, onRead }: {
  source: SourceLocation; label?: string; onRead?: Props["onReadSourceRow"];
}) {
  const [data, setData] = useState<SourceRow | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function load() {
    if (!onRead || loading) return;
    setLoading(true);
    setError("");
    try {
      setData(await onRead(source));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "No se pudo leer la fila.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="observation-source-row">
      {label && <strong>{label}</strong>}
      <small>{source.archivo} · Hoja {source.hoja} · Fila {source.fila}</small>
      {onRead && (
        <details onToggle={(event) => {
          if (event.currentTarget.open && !data && !error) void load();
        }}>
          <summary>Ver contenido de la fila</summary>
          {loading && <small role="status">Cargando fila…</small>}
          {error && <><small role="alert">{error}</small><button type="button" className="quiet-button" onClick={() => void load()}>Reintentar</button></>}
          {data && (data.celdas.length
            ? <dl>{data.celdas.map((cell) => (
              <div key={cell.columna}>
                <dt>{cell.columna}{cell.encabezado ? ` · ${cell.encabezado}` : ""}</dt>
                <dd>{String(cell.valor)}</dd>
              </div>
            ))}</dl>
            : <small>La fila está vacía.</small>)}
        </details>
      )}
    </div>
  );
}

function formatMoney(value: unknown, currency = "") {
  if (value === null || value === undefined || value === "") return "No disponible";
  const number = Number(String(value).replace(/,/g, ""));
  if (!Number.isFinite(number)) return String(value);
  const formatted = new Intl.NumberFormat("es-GT", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(number);
  return currency === "GTQ" ? `Q${formatted}` : currency === "USD" ? `$${formatted}` : formatted;
}

function formatPeriod(value: unknown) {
  if (!value) return "No disponible";
  const text = String(value);
  const match = text.match(/^(\d{4})-(\d{2})(?:-|$)/);
  if (!match) return text;
  const names = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"];
  const month = Number(match[2]);
  return month >= 1 && month <= 12 ? `${names[month - 1]} de ${match[1]}` : text;
}

function formatLocalDate(value: unknown) {
  if (!value) return "No disponible";
  const date = new Date(String(value));
  if (Number.isNaN(date.getTime())) return "No disponible";
  return new Intl.DateTimeFormat("es-SV", {
    timeZone: "America/El_Salvador",
    day: "2-digit",
    month: "long",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function Evidence({ evidence, movement, onOpenSource, label = "Ver evidencia" }: { evidence?: Record<string, any>; movement?: Record<string, any>; onOpenSource?: (filename: string) => void; label?: string }) {
  const source = evidence ?? movement?.datos_originales ?? {};
  const sourceText = [source.archivo, source.hoja, (source.fila ?? movement?.fila_origen) && `Fila ${source.fila ?? movement?.fila_origen}`].filter(Boolean).join(" · ");
  return (
    <><span className="printed-evidence">{sourceText || "Origen no disponible"}</span><details className="evidence-detail">
      <summary>{label}</summary>
      <dl>
        <div><dt>Archivo</dt><dd>{source.archivo ?? "No disponible"}</dd></div>
        <div><dt>Hoja</dt><dd>{source.hoja ?? "No disponible"}</dd></div>
        <div><dt>Fila</dt><dd>{source.fila ?? movement?.fila_origen ?? "No disponible"}</dd></div>
      </dl>
      {source.archivo && onOpenSource && <button type="button" className="quiet-button source-button" onClick={() => onOpenSource(String(source.archivo))}>Abrir documento de origen</button>}
    </details></>
  );
}

type RowData = Record<string, any>;
type Side = "Banco" | "Contabilidad" | "Corte histórico";
type DetailRow = { side: Side; movement: RowData; evidence?: RowData; followUp?: RowData };
type DetailCase = { kind: string; status: string; rows: DetailRow[]; note?: string; amount?: number };

const CHEQUE_INTEGRATION_NOTE = "El listado integra los cheques pendientes del mes y del corte anterior. Cada partida incluye su origen. Los cobros bancarios sin cruce aparecen arriba como cheques sin contraparte.";
const CHEQUE_PENDING_NOTE = "Los cheques pendientes incluyen el corte histórico reconocido y los candidatos de este período. Los cobros bancarios sin cruce aparecen arriba como cheques sin contraparte.";
const detailTabs = { resumen: "Resumen", movimientos: "Movimientos", depositos: "Depósitos", cheques: "Cheques" };

function bankOnlyDeposits(result: RowData) {
  return (result.hallazgos_conciliacion ?? []).filter((finding: RowData) => finding.tipo === "deposito_solo_banco");
}
function bankOnlyComment(result: RowData) {
  return String(result.comentario_depositos_solo_banco ?? "").trim();
}

function BankOnlyDepositComment({ result, canEdit, compact = false, saving, onSave }: {
  result: RowData; canEdit?: boolean; compact?: boolean; saving?: boolean;
  onSave?: Props["onSaveBankOnlyComment"];
}) {
  const pending = bankOnlyDeposits(result).filter((finding: RowData) => finding.estado === "por_revisar");
  const stored = bankOnlyComment(result);
  const [text, setText] = useState(stored);
  const [error, setError] = useState("");
  useEffect(() => { setText(stored); }, [stored]);
  if (!pending.length && !stored) return null;
  async function save() {
    if (!onSave || saving || text.trim() === stored) return;
    setError("");
    try { await onSave(text); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "No se pudo guardar el comentario."); }
  }
  const editor = canEdit && onSave
    ? <textarea className="bank-only-comment-input" maxLength={1000} value={text} disabled={saving}
        aria-label="Comentario de depósitos solo banco por revisar"
        onChange={(event) => setText(event.target.value)}
        onBlur={() => void save()}
        placeholder="Escribí el comentario para el informe." />
    : <p className="bank-only-comment-text">{stored || "Sin comentario"}</p>;
  return <div className={`bank-only-comment${compact ? " compact" : ""}`}>
    {!compact && <h4>Depósitos solo banco por revisar{pending.length ? ` (${pending.length})` : ""}</h4>}
    {editor}
    <p className="bank-only-comment-print">{text.trim() || stored || "Sin comentario"}</p>
    {error && <p className="error-copy" role="alert">{error}</p>}
  </div>;
}
type DetailTab = keyof typeof detailTabs;
type ProcessSide = "banco" | "contabilidad";
type ProcessStatusLabel = "Conciliado" | "Por confirmar" | "Sin coincidencia" | "Cheque cobrado";
const movementGlossary = {
  "Conciliado": "El sistema encontró y confirmó el cruce entre Banco y Contabilidad.",
  "Diferencia en monto": "La referencia coincide, pero los importes son distintos. Hay que revisar ambos registros.",
  "Diferencia por centavos": "Los importes difieren por menos de una unidad de la moneda, por ejemplo Q0.25 o $0.25.",
  "Cheque cobrado": "Hay una salida en Banco asociada a un cheque. El caso indica si el cobro se identificó o sigue por confirmar.",
  "Cheque en circulación": "El cheque viene de este mes o de un corte anterior y todavía no se ha identificado su cobro.",
  "Depósito en circulación": "Es un depósito registrado en Contabilidad que aún no se ha encontrado en Banco.",
  "Anulación en el sistema": "Un cargo y un abono de la misma cuenta, referencia e importe se compensan. Su efecto es cero; la evidencia queda disponible.",
  "Traslado de fondos": "Movimiento entre cuentas propias. Cada cuenta concilia su movimiento con su banco; los saldos de cuentas distintas no se compensan entre sí.",
  "Cheque rechazado": "La descripción indica un posible rechazo o devolución. Revisá la evidencia del caso.",
  "Agrupación de movimientos": "Varias partidas podrían corresponder a un solo registro. Por ejemplo, dos depósitos del mismo día que suman el importe registrado en Contabilidad.",
  "Sin contraparte": "El movimiento aparece de un lado y el sistema todavía no encontró con qué cruzarlo del otro lado.",
};

function processPendingRows(result: RowData, side: ProcessSide) {
  return unmatchedMovements(result)[side];
}

function ProcessStatus({ status }: { status: ProcessStatusLabel }) {
  const color = status === "Por confirmar" ? "process-status-review"
    : status === "Sin coincidencia" ? "status-muted" : "status-ready";
  return <span className={`process-status ${color}`}>{status}</span>;
}

function detailRow(side: Side, item: RowData): DetailRow {
  return {
    side, movement: item.movimiento ?? item, evidence: item.evidencia,
    followUp: item.reflejado_en_periodo_posterior,
  };
}

function isDeposit(movement: RowData) {
  return Number(movement.monto) > 0 && /\bdep[oó]sitos?\b/i.test(movement.descripcion ?? "");
}

function isCheck(movement: RowData, countryCode: Props["countryCode"]) {
  const number = String(movement.numero_cheque ?? "").trim();
  return (number !== "" && !/^0+$/.test(number))
    || /\bcheques?\b/i.test(movement.descripcion ?? "")
    || (countryCode === "GT" && String(movement.codigo_tt ?? "").trim().toUpperCase() === "CQ");
}

function isRejectedCheck(row: DetailRow, countryCode: Props["countryCode"]) {
  return isCheck(row.movement, countryCode) && /\b(rechaz\w*|devuelt\w*|rechazo|devoluci[oó]n)\b/i.test(row.movement.descripcion ?? "");
}

function resolvedCases(result: RowData, countryCode: Props["countryCode"]): DetailCase[] {
  const process = result.proceso_conciliacion ?? {};
  const entries: DetailCase[] = [];
  for (const [side, label] of [["banco", "Banco"], ["contabilidad", "Contabilidad"]] as const) {
    for (const group of process.anulaciones_identificadas?.[side] ?? []) {
      if (Number(group.neto) !== 0) continue;
      entries.push({ kind: "Anulación en el sistema", status: "Compensada · neto cero",
        note: group.motivo, rows: (group.movimientos ?? []).map((item: RowData) => detailRow(label, item)) });
    }
  }
  for (const group of process.agrupaciones_confirmadas ?? []) {
    if (!group.verificado) continue;
    const rows = (["banco", "contabilidad"] as const).flatMap(side => (group[side] ?? []).map((movement: RowData) =>
      detailRow(side === "banco" ? "Banco" : "Contabilidad", { movimiento: movement })));
    if (rows.some((row: DetailRow) => row.side === "Banco" && Number(row.movement.monto) < 0 && isCheck(row.movement, countryCode))) continue;
    entries.push({ kind: "Agrupación de movimientos", status: "Cruce confirmado", note: group.criterio, rows });
  }
  return entries;
}

function classifyDetail(result: RowData, countryCode: Props["countryCode"]) {
  const process = result.proceso_conciliacion ?? {};
  const difference = result.resumen?.explicacion_diferencia ?? {};
  const cases: DetailCase[] = [];
  const deposits: DetailCase[] = [];
  const checks: DetailCase[] = [];
  const classified = new Set<string>();
  const checkKeys = new Set<string>();
  const integration = result.integracion_cheques as RowData[] | undefined;
  const integratedIds = new Set((integration ?? []).map((item) => item.filas[0].id).filter(Boolean));
  const checkKey = (number: unknown, amount: unknown) => {
    const key = String(number ?? "").trim().replace(/\.0+$/, "").replace(/^0+/, "");
    return key && amount != null && Number.isFinite(Number(amount)) ? `${key}:${Math.abs(Number(amount))}` : "";
  };

  for (const cut of result.cheques ?? []) {
    for (const record of cut.registros ?? []) {
      const collected = record.estado_al_corte === "cobrado_identificado_en_banco";
      const kind = collected ? "Cheque cobrado" : "Cheque en circulación";
      const key = checkKey(record.numero_documento, record.monto);
      if (key) checkKeys.add(key);
      if (collected || record.exclusion_revision || integration) continue;
      const historical = detailRow("Corte histórico", {
        movimiento: { ...record, referencia: record.numero_cero ? "Sin número" : record.numero_documento },
        evidencia: { archivo: record.archivo ?? cut.nombre, hoja: record.hoja, fila: record.fila },
      });
      const entry = {
        kind,
        status: collected ? "Identificado en Banco" : record.estado_al_corte === "pendiente_identificacion" ? "Pendiente de identificación" : "Pendiente al corte",
        note: cut.periodo_corte ? `Corte de origen · ${formatPeriod(cut.periodo_corte)}` : undefined,
        rows: [historical, ...(record.cobro_identificado ?? []).map((item: RowData) => detailRow("Banco", item))],
      };
      checks.push(entry);
      cases.push(entry);
    }
  }

  for (const item of integration ?? []) {
    const rows = item.filas.map((row: RowData) => detailRow(row.lado, row)) as DetailRow[];
    const primary = item.filas[0];
    if (primary.id) classified.add(primary.id);
    const entry = {
      kind: "Cheque en circulación",
      status: item.numero ? "Pendiente de cobro" : "Pendiente de identificación",
      note: item.motivo,
      rows,
    };
    checks.push(entry);
    cases.push(entry);
  }

  for (const match of process.coincidencias_confirmadas ?? []) {
    const rows = [
      detailRow("Banco", { movimiento: match.banco ?? { fecha: match.fecha_banco, referencia: match.referencia, descripcion: match.descripcion_banco, monto: match.monto_banco }, evidencia: match.evidencia_banco }),
      detailRow("Contabilidad", { movimiento: match.contabilidad ?? { fecha: match.fecha_contabilidad, referencia: match.referencia, descripcion: match.descripcion_contabilidad, monto: match.monto_contabilidad }, evidencia: match.evidencia_contabilidad }),
    ];
    const rejected = rows.some((row) => isRejectedCheck(row, countryCode));
    const collected = !rejected && Number(rows[0].movement.monto) < 0 && rows.some((row) => isCheck(row.movement, countryCode));
    if (collected) continue;
    const kind = rejected ? "Cheque rechazado" : match.naturaleza === "traslado_fondos" ? "Traslado de fondos" : "Conciliado";
    const entry = { kind, status: rejected ? "Cruce confirmado · revisar devolución" : "Cruce confirmado", rows, note: match.criterio };
    cases.push(entry);

  }

  cases.push(...resolvedCases(result, countryCode));
  for (const side of ["banco", "contabilidad"]) for (const group of process.anulaciones_identificadas?.[side] ?? []) {
    for (const item of group.movimientos ?? []) if (item.id) classified.add(item.id);
  }
  for (const group of process.agrupaciones_confirmadas ?? []) {
    if (group.verificado) for (const side of ["banco", "contabilidad"]) for (const id of group[`${side}_ids`] ?? []) classified.add(id);
  }
  for (const group of (process.anulaciones_identificadas ? [] : difference.pendientes?.contabilidad?.reversiones_identificadas ?? [])) {
    if ((group.movimientos ?? []).some((item: RowData) => integratedIds.has(item.id))) continue;
    const rows = (group.movimientos ?? []).map((item: RowData) => {
      if (item.id) classified.add(item.id);
      return detailRow("Contabilidad", item);
    });
    cases.push({ kind: "Anulación en el sistema", status: "Reversión identificada", rows, note: group.motivo });
  }

  for (const candidate of difference.candidatos ?? []) {
    if ((candidate.contabilidad ?? []).some((item: RowData) => integratedIds.has(item.id))) continue;
    const bank = (candidate.banco ?? []).map((item: RowData) => detailRow("Banco", item)) as DetailRow[];
    const books = (candidate.contabilidad ?? []).map((item: RowData) => detailRow("Contabilidad", item)) as DetailRow[];
    for (const item of [...(candidate.banco ?? []), ...(candidate.contabilidad ?? [])]) {
      if (item.id) classified.add(item.id);
    }
    const rows = [...bank, ...books];
    const note = candidate.explicacion ?? candidate.criterio;
    if (candidate.tipo === "diferencia_de_importe") {
      const bankAmount = bank[0]?.movement.monto;
      const booksAmount = books[0]?.movement.monto;
      const cents = bank.length === 1 && books.length === 1 && bankAmount != null && booksAmount != null
        ? Math.round(Number(bankAmount) * 100) - Math.round(Number(booksAmount) * 100) : NaN;
      const byCents = Math.abs(cents) > 0 && Math.abs(cents) < 100;
      const entry = { kind: byCents ? "Diferencia por centavos" : "Diferencia en monto", status: "Por verificar", rows, note, amount: Number.isFinite(cents) ? cents / 100 : undefined };
      cases.push(entry);
      if (byCents || (bank.length === 1 && books.length === 1 && rows.every((row) => Number(row.movement.monto) > 0) && rows.some((row) => isDeposit(row.movement)))) {
        deposits.push({ ...entry, kind: byCents ? entry.kind : "Depósito mal operado" });
      }
    } else {
      const kind = candidate.tipo === "reversion_ambigua" ? "Anulación en el sistema" : "Agrupación de movimientos";
      cases.push({ kind, status: "Por verificar", rows, note });
    }
  }

  for (const [side, label] of [["banco", "Banco"], ["contabilidad", "Contabilidad"]] as const) {
    const pending = difference.pendientes?.[side]?.movimientos ?? process.movimientos_sin_contraparte?.[side] ?? [];
    for (const item of pending) {
      if (classified.has(item.id ?? item.movimiento_id)) continue;
      const row = detailRow(label, item);
      const movement = row.movement;
      const amount = Number(movement.monto);
      const rejected = isRejectedCheck(row, countryCode);
      const check = amount < 0 && isCheck(movement, countryCode);
      const deposit = side === "contabilidad" && isDeposit(movement);
      const kind = rejected ? "Cheque rechazado" : check ? side === "banco" ? "Cheque cobrado" : "Cheque en circulación" : deposit ? "Depósito en circulación" : "Sin contraparte";
      if (kind === "Cheque cobrado") continue;
      const entry = { kind, status: "Por verificar", rows: [row], note: item.estado_al_cierre ?? item.situacion };
      cases.push(entry);
      if (deposit) deposits.push(entry);
      const key = checkKey(movement.numero_cheque || movement.referencia, movement.monto);
      if (check && !rejected && (!key || !checkKeys.has(key)) && (!integration || side === "banco")) checks.push(entry);
    }
  }

  return { cases, deposits, checks };
}

function ChequeLocation({ control, countryCode, onChange }: { control: RowData; countryCode?: "GT" | "SV"; onChange?: Props["onChequeLocation"] }) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const labels: Record<string, string> = { en_oficina: "En oficina", en_recepcion: "En recepción", entregado: "Entregado" };
  const choices = countryCode === "SV" ? ["en_oficina", "en_recepcion", "entregado"] : ["en_oficina", "entregado"];
  const value = control.ubicacion?.estado ?? "";
  async function change(location: string) {
    if (!onChange || saving) return;
    setSaving(true); setError(""); setSaved(false);
    try { await onChange(control.id, location); setSaved(true); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "No se pudo guardar. Volvé a intentarlo."); }
    finally { setSaving(false); }
  }
  return <div className="cheque-location">
    <span className="cheque-unpaid">No cobrado</span>
    <span className="cheque-location-label">Ubicación física:</span>
    {onChange ? <select className="cheque-location-select" aria-label={`Ubicación física del cheque ${control.numero ?? "sin número"}`}
      value={value} disabled={saving} onChange={event => void change(event.target.value)}>
      <option value="" disabled>Seleccionar ubicación</option>
      {choices.map(choice => <option key={choice} value={choice}>{labels[choice]}</option>)}
    </select> : <span>{labels[value] ?? "Sin registrar"}</span>}
    {onChange && <span className="cheque-location-print">{labels[value] ?? "Sin registrar"}</span>}
    <small className="cheque-location-feedback" role="status">{saving ? "Guardando…" : saved ? "Ubicación guardada" : control.ubicacion?.fecha ? `Actualizado: ${new Date(control.ubicacion.fecha).toLocaleString("es")}` : "Control físico manual"}</small>
    {error && <small className="cheque-location-error" role="alert">{error}</small>}
  </div>;
}

function DetailCaseList({ entries, currency, onOpenSource, result, countryCode, onChequeLocation }: { entries: DetailCase[]; currency: string; onOpenSource?: Props["onOpenSource"]; result?: RowData; countryCode?: "GT" | "SV"; onChequeLocation?: Props["onChequeLocation"] }) {
  return <div className="detail-cases">
    {entries.map((entry, index) => <article className="detail-case" key={index}>
      <div className="detail-case-title">
        <strong>{entry.kind}{entry.amount !== undefined && ` · ${formatMoney(entry.amount, currency)} (Banco menos Contabilidad)`}</strong>
        <span>{entry.status}</span>
      </div>
      {entry.kind === "Cheque en circulación" && (() => {
        const row = entry.rows[0];
        const source = row?.evidence ?? {};
        const control = row ? findChequeControl(result, row.movement, source) : undefined;
        return <div className="cheque-ui-chrome">{control ? <ChequeLocation control={control} countryCode={countryCode} onChange={control.editable ? onChequeLocation : undefined} /> : <p className="empty-copy">No cobrado · Ubicación sin registrar</p>}</div>;
      })()}
      {entry.note && <p className="empty-copy">{entry.note}</p>}
      <div className="difference-table-scroll"><table className="difference-table">
        <thead><tr><th>Origen</th><th>Fecha</th><th>Referencia / cheque</th><th>Descripción</th><th className="money">Importe</th><th>Evidencia</th></tr></thead>
        <tbody>{entry.rows.map(({ side, movement, evidence, followUp }, rowIndex) => <tr key={rowIndex}>
          <td>{side}</td><td>{movement.fecha ?? "—"}</td>
          <td>{movement.numero_cheque || movement.referencia || movement.numero_transaccion || "—"}</td>
          <td>{[...new Set([movement.beneficiario, movement.descripcion].filter(Boolean))].join(" · ") || "—"}</td>
          <td className="money">{formatMoney(movement.monto, currency)}</td>
          <td><Evidence evidence={evidence} movement={movement} onOpenSource={onOpenSource} />
            {followUp && <><small>{followUp.estado} · {followUp.fecha}</small><Evidence evidence={followUp.evidencia} onOpenSource={onOpenSource} label="Evidencia posterior" /></>}
          </td>
        </tr>)}</tbody>
      </table></div>
    </article>)}
  </div>;
}

function UnmatchedMovementList({ result, currency, onOpenSource, onReadSourceRow, chequesOnly = false, displayed = [] }: {
  chequesOnly?: boolean; displayed?: DetailRow[];
  result: RowData; currency: string; onOpenSource?: Props["onOpenSource"]; onReadSourceRow?: Props["onReadSourceRow"];
}) {
  const pending = chequesOnly ? unmatchedChequeMovements(result, displayed) : unmatchedMovements(result);
  const count = pending.banco.length + pending.contabilidad.length;
  if (chequesOnly && !count) return null;
  const titleId = chequesOnly ? "unmatched-cheques-title" : "unmatched-title";
  return <section className="unmatched-section" aria-labelledby={titleId}>
    <div className="unmatched-heading"><h4 id={titleId}>{chequesOnly ? "Cheques sin contraparte" : "Movimientos sin conciliar"} ({count})</h4><span className={count ? "process-status process-status-review" : "process-status status-ready"}>{count ? "Pendientes de cruce" : "Sin pendientes"}</span></div>
    <p className="empty-copy">{chequesOnly ? "Cheques identificados por su concepto, número o código. Los cobros del banco se muestran separados de los cheques en circulación." : "Movimientos que no tienen un cruce confirmado entre Banco y Contabilidad."}</p>
    {!count ? <p className="empty-copy">No hay movimientos sin conciliar en este resultado.</p> : (["banco", "contabilidad"] as const).map((side) => <div className="unmatched-side" key={side}>
      <h5>{side === "banco" ? "Banco" : "Contabilidad"} ({pending[side].length})</h5>
      {!pending[side].length ? <p className="empty-copy">Sin movimientos pendientes en este lado.</p> : <div className="difference-table-scroll"><table className="difference-table unmatched-table">
        <thead><tr><th>Fecha</th><th>Referencia / cheque</th><th>Descripción</th><th className="money">Importe</th><th>Estado</th><th>Detalle de origen</th></tr></thead>
        <tbody>{pending[side].map(({ id, movement, evidence, status, note }) => {
          const row = Number(evidence.fila ?? movement.fila_origen);
          const canRead = evidence.archivo && evidence.hoja && Number.isInteger(row) && row > 0;
          return <tr key={id}>
            <td>{movement.fecha ?? "No disponible"}</td><td>{movement.numero_cheque || movement.referencia || movement.numero_transaccion || "Sin referencia"}</td>
            <td>{movement.descripcion || movement.beneficiario || "Sin descripción"}</td><td className="money">{formatMoney(movement.monto, currency)}</td>
            <td><ProcessStatus status={status} />{note && <small className="unmatched-note">{note}</small>}</td>
            <td><Evidence evidence={evidence} movement={movement} onOpenSource={onOpenSource} />{canRead && onReadSourceRow && <SourceRowPreview source={{ archivo: String(evidence.archivo), hoja: String(evidence.hoja), fila: row }} onRead={onReadSourceRow} />}</td>
          </tr>;
        })}</tbody>
      </table></div>}
    </div>)}
  </section>;
}

const findingLabels: Record<string, string> = {
  cheque_por_revisar: "Cheque con datos por verificar", cheque_historico_por_revisar: "Cheque del arrastre sin identificar",
  diferencia_por_centavos: "Diferencia por centavos", deposito_fecha_distinta: "Depósito con fecha distinta",
  deposito_agrupado: "Posible depósito agrupado", deposito_cruce_probable: "Posible cruce de ingresos",
  deposito_solo_banco: "Ingreso solo en banco", deposito_solo_libros: "Ingreso solo en libros",
  deposito_importe_por_revisar: "Depósito con importe distinto",
  traslado_fondos_por_revisar: "Traslado de fondos por verificar", traslado_no_habilitado: "Traslado de Promerica por verificar",
};

function FindingCard({ finding, currency, onOpenSource, onReadSourceRow, onReview }: {
  finding: RowData; currency: string; onOpenSource?: Props["onOpenSource"];
  onReadSourceRow?: Props["onReadSourceRow"]; onReview?: Props["onReviewFinding"];
}) {
  const [reason, setReason] = useState("");
  const [bankId, setBankId] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const cheque = String(finding.tipo).startsWith("cheque_");
  const needsDocument = String(finding.tipo).startsWith("traslado_") || finding.tipo === "deposito_importe_por_revisar";
  async function resolve(resolucion: string) {
    if (!onReview || saving) return;
    setError(""); setSaving(true);
    try {
      await onReview({ hallazgo_id: finding.id, huella: finding.huella, resolucion, banco_id: bankId, motivo: reason });
      setReason("");
    } catch (failure) { setError(failure instanceof Error ? failure.message : "No se pudo guardar la revisión."); }
    finally { setSaving(false); }
  }
  return <details className="reconciliation-finding">
    <summary>{findingLabels[finding.tipo] ?? "Movimiento por revisar"}<span>{finding.estado === "por_revisar" ? "Por revisar" : finding.estado === "confirmado" ? "Confirmado" : "Observación descartada"}</span></summary>
    <p>{finding.explicacion}</p><p>{finding.accion_sugerida}</p>
    {finding.importe != null && <p><strong>Efecto en {finding.lado_ajuste}: {formatMoney(finding.importe, currency)}</strong>{finding.estado === "por_revisar" && " · Provisional"}</p>}
    <div className="difference-table-scroll"><table className="difference-table"><thead><tr><th>Lado</th><th>Fecha</th><th>Referencia</th><th>Descripción</th><th>Importe</th><th>Origen</th></tr></thead>
      <tbody>{(finding.filas ?? []).map((item: RowData) => {
        const m = item.movimiento ?? {}; const e = item.evidencia ?? {}; const sourceRow = Number(e.fila);
        return <tr key={`${item.lado}:${item.id}`}><td>{item.lado}</td><td>{m.fecha ?? "Sin fecha"}</td><td>{m.numero_documento || m.numero_cheque || m.datos_originales?.["Referencia 2"] || m.referencia || "Sin número"}</td><td>{m.descripcion}</td><td className="money">{formatMoney(m.monto, currency)}</td><td><Evidence evidence={e} onOpenSource={onOpenSource} />{e.archivo && e.hoja && Number.isInteger(sourceRow) && sourceRow > 0 && onReadSourceRow && <SourceRowPreview source={{ archivo: e.archivo, hoja: e.hoja, fila: sourceRow }} onRead={onReadSourceRow} />}</td></tr>;
      })}</tbody></table></div>
    {finding.revision && <p className="muted">{finding.revision.usuario_nombre ?? "Usuario"} · {formatLocalDate(finding.revision.fecha)} · {finding.revision.motivo}</p>}
    {onReview && <div className="finding-review-form">
      {cheque && <label>Cobro que se verificó<select value={bankId} onChange={e => setBankId(e.target.value)} disabled={saving}><option value="">Seleccionar cobro</option>{(finding.filas ?? []).filter((r: RowData) => r.lado === "Banco").map((r: RowData) => <option key={r.id} value={r.id}>{r.movimiento.referencia} · {formatMoney(r.movimiento.monto, currency)} · {r.movimiento.fecha}</option>)}</select></label>}
      <label>Motivo y comprobante revisado<textarea maxLength={1000} value={reason} onChange={e => setReason(e.target.value)} disabled={saving} /></label>
      <p className="muted">La revisión conserva los documentos originales. Si corregís el mayor, cargá el archivo actualizado y recalculá.</p>
      {needsDocument && <p className="muted">Para confirmar el cruce, completá o corregí los documentos y recalculá.</p>}
      <div className="finding-actions">{!needsDocument && <button type="button" disabled={saving || !reason.trim() || (cheque && !bankId)} onClick={() => void resolve("confirmado")}>{saving ? "Guardando…" : cheque ? "Confirmar cobro verificado" : "Confirmar observación"}</button>}<button type="button" className="quiet-button" disabled={saving || !reason.trim()} onClick={() => void resolve("descartado")}>No corresponde</button></div>
      {error && <p role="alert" className="error-copy">{error}</p>}
    </div>}
  </details>;
}

function FindingList({ result, currency, filter, onOpenSource, onReadSourceRow, onReview }: {
  result: RowData; currency: string; filter?: "cheques" | "depositos"; onOpenSource?: Props["onOpenSource"];
  onReadSourceRow?: Props["onReadSourceRow"]; onReview?: Props["onReviewFinding"];
}) {
  const entries = (result.hallazgos_conciliacion ?? []).filter((f: RowData) => {
    const cheque = String(f.tipo).startsWith("cheque_");
    return !(cheque && f.estado === "confirmado") && (!filter || (filter === "cheques" ? cheque : !cheque && !String(f.tipo).startsWith("traslado_")));
  });
  return entries.length ? <section className="reconciliation-findings"><h4>Revisión de partidas ({entries.length})</h4><p>Estos casos muestran por qué hay diferencias. Los cruces propuestos necesitan comprobación.</p>{entries.map((finding: RowData) => <FindingCard key={finding.id} finding={finding} currency={currency} onOpenSource={onOpenSource} onReadSourceRow={onReadSourceRow} onReview={onReview} />)}</section> : null;
}

function ReconciliationDetail({ result, currency, countryCode, context, initialTab, onClose, onPrint, onOpenSource, onOpenPrevious, onReadSourceRow, onReviewFinding, onChequeLocation, onSaveBankOnlyComment, onRefreshChequeLocations, reportWarning, locationsRequired = 0, canEdit = false, saving = false }: {
  result: RowData; currency: string; countryCode: Props["countryCode"]; context: string;
  initialTab: DetailTab;
  onClose: () => void; onPrint?: Props["onPrint"]; onOpenSource?: Props["onOpenSource"];
  onOpenPrevious?: (jobId: string) => void; onReadSourceRow?: Props["onReadSourceRow"];
  onReviewFinding?: Props["onReviewFinding"]; onChequeLocation?: Props["onChequeLocation"];
  onSaveBankOnlyComment?: Props["onSaveBankOnlyComment"];
  onRefreshChequeLocations?: Props["onRefreshChequeLocations"];
  reportWarning?: string; locationsRequired?: number; canEdit?: boolean; saving?: boolean;
}) {
  const [tab, setTab] = useState(initialTab);
  const [showProposed, setShowProposed] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const locationRefreshAttempted = useRef(false);
  const [locationsLoading, setLocationsLoading] = useState(false);
  const [locationsError, setLocationsError] = useState("");
  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);
  const summary = result.resumen ?? {};
  const difference = summary.explicacion_diferencia ?? {};
  const { cases, deposits, checks } = classifyDetail(result, countryCode);
  const applied = difference.residual?.partidas_aplicadas ?? [];
  const adjustments = [
    { label: "Depósitos en circulación aplicados", types: ["deposito_transito", "deposito_en_circulacion"], banco: 0, contabilidad: 0 },
    { label: "Cheques en circulación aplicados", types: ["cheque_en_circulacion", "cheque_circulacion"], banco: 0, contabilidad: 0 },
    { label: "Depósitos mal operados y centavos aplicados", types: ["deposito_mal_operado", "diferencia_por_centavos"], banco: 0, contabilidad: 0 },
    { label: "Otros movimientos verificados para el cuadre", types: [], banco: 0, contabilidad: 0 },
  ];
  for (const item of applied) {
    const effect = Number(item.impacto_residual);
    if (!Number.isFinite(effect) || item.impacto_residual == null) continue;
    const adjustment = adjustments.find(({ types }) => types.includes(item.tipo)) ?? adjustments[3];
    if (String(item.lado).toLowerCase() === "banco") adjustment.banco += Math.round(effect * 100);
    if (String(item.lado).toLowerCase() === "contabilidad") adjustment.contabilidad -= Math.round(effect * 100);
  }
  const displayedComparison = showProposed && summary.cuadro_conciliacion?.comparacion_propuesta
    ? summary.cuadro_conciliacion.comparacion_propuesta : summary.cuadro_conciliacion;
  const sharedGroups = displayedComparison?.grupos;
  if (Array.isArray(sharedGroups) && sharedGroups.length >= adjustments.length) {
    sharedGroups.forEach((group: RowData, index: number) => {
      const value = { label: String(group.concepto), types: [] as string[], banco: Math.round(Number(group.banco) * 100), contabilidad: Math.round(Number(group.contabilidad) * 100) };
      if (index < adjustments.length) adjustments[index] = value;
      else adjustments.push(value);
    });
  }
  const amounts = adjustments.reduce((total, item) => ({ banco: total.banco + item.banco, contabilidad: total.contabilidad + item.contabilidad }), { banco: 0, contabilidad: 0 });
  const explainedCents = amounts.contabilidad - amounts.banco;
  const unexplainedCents = Math.round(Number(summary.diferencia_original) * 100) - explainedCents;
  const explained = applied.filter((item: RowData) => item.tipo !== "cheque_historico_cobrado");
  const pendingChecks = checks.filter((entry) => entry.kind === "Cheque en circulación");
  const missingLocations = pendingChecks.some(entry => {
    const row = entry.rows[0];
    return row && !findChequeControl(result, row.movement, row.evidence);
  });
  async function refreshLocations() {
    if (!onRefreshChequeLocations || locationsLoading) return;
    locationRefreshAttempted.current = true;
    setLocationsLoading(true); setLocationsError("");
    try { await onRefreshChequeLocations(); }
    catch (reason) { setLocationsError(reason instanceof Error ? reason.message : "No se pudieron cargar las ubicaciones."); }
    finally { setLocationsLoading(false); }
  }
  useEffect(() => {
    if (tab === "cheques" && missingLocations && onRefreshChequeLocations && !locationRefreshAttempted.current) void refreshLocations();
  }, [tab, missingLocations, onRefreshChequeLocations]);

  const formatAdjustment = (cents: number) =>
    `${cents < 0 ? "(-)" : "(+)"} ${formatMoney(Math.abs(cents) / 100, currency)}`;
  const adjusted = (value: unknown, cents: number) => value == null || value === "" || !Number.isFinite(Number(value))
    ? null : (Math.round(Number(value) * 100) + cents) / 100;
  const selectedCases = tab === "depositos" ? deposits : checks;
  const reportGroups = tab === "depositos"
    ? ["Depósito mal operado", "Diferencia por centavos", "Depósito en circulación"]
    : ["Cheque en circulación"];
  const reportTotalCents = (entries: DetailCase[]) =>
    entries.reduce((total, entry) => total + Math.round(Math.abs(entry.amount ?? Number(entry.rows[0]?.movement.monto)) * 100), 0);
  const formatReportTotal = (cents: number) => formatMoney(Number.isFinite(cents) ? cents / 100 : null, currency);
  const listedCheckCents = reportTotalCents(pendingChecks);

  return <dialog ref={dialog} className="difference-modal" aria-labelledby="difference-modal-title" onCancel={(event) => { event.preventDefault(); onClose(); }}>
    {locationsRequired > 0 && <p className="cheque-print-warning">No se puede imprimir el reporte: falta seleccionar la ubicación física de {locationsRequired} cheque(s) en el apartado Cheques.</p>}
    {reportWarning && <div className="notice error cheque-report-warning" role="alert">{reportWarning}</div>}
    <header>
      <div><p className="eyebrow">{context}</p><h2 id="difference-modal-title">Detalle de conciliación</h2></div>
      <div className="detail-header-actions">
        <details className="movement-glossary">
          <summary><span aria-hidden="true">?</span> ¿Qué significa cada categoría?</summary>
          <div className="movement-glossary-panel">
            <p>El número entre paréntesis indica cuántos casos hay. Cada caso puede incluir varias filas.</p>
            <dl>
              {Object.entries(movementGlossary).map(([kind, description]) => (
                <div key={kind}><dt>{kind}</dt><dd>{description}</dd></div>
              ))}
            </dl>
          </div>
        </details>
        <button type="button" className="quiet-button" onClick={onClose} autoFocus>Cerrar</button>
      </div>
    </header>
    <nav className="dashboard-tabs" aria-label="Apartados del detalle">
      {(Object.keys(detailTabs) as DetailTab[]).map((item) => (
        <button type="button" key={item} className={tab === item ? "active" : ""} aria-pressed={tab === item} onClick={() => setTab(item)}>{detailTabs[item]}</button>
      ))}
    </nav>
    <section className="difference-section">
      <div className="detail-section-title"><h3>{detailTabs[tab]}</h3>
        {onPrint && tab !== "movimientos" && <button type="button" className="secondary-button" onClick={() => { if (locationsRequired) setTab("cheques"); onPrint?.(); }}>Imprimir {detailTabs[tab].toLowerCase()}</button>}
      </div>
      {tab === "resumen" && <>
        {summary.cuadro_conciliacion?.comparacion_propuesta && <label className="finding-preview-toggle"><input type="checkbox" checked={showProposed} onChange={event => setShowProposed(event.target.checked)} /> Ver comparación incluyendo partidas por revisar</label>}
        <div className="difference-table-scroll"><table className="difference-table">
          <thead><tr><th>Concepto</th><th className="money">Contabilidad</th><th className="money">Banco</th><th>Observación</th></tr></thead>
          <tbody>
            <tr><th scope="row">Saldos finales</th><td className="money">{formatMoney(summary.saldo_final_contabilidad, currency)}</td><td className="money">{formatMoney(summary.saldo_final_banco, currency)}</td><td></td></tr>
            <tr><th scope="row">{adjustments[0].label}</th><td className="money">{formatAdjustment(adjustments[0].contabilidad)}</td><td className="money">{formatAdjustment(adjustments[0].banco)}</td>
              <td><BankOnlyDepositComment result={result} canEdit={canEdit} compact saving={saving} onSave={onSaveBankOnlyComment} /></td></tr>
            <tr><th scope="row">Subtotal</th><td className="money">{formatMoney(adjusted(summary.saldo_final_contabilidad, adjustments[0].contabilidad), currency)}</td><td className="money">{formatMoney(adjusted(summary.saldo_final_banco, adjustments[0].banco), currency)}</td><td></td></tr>
            {adjustments.slice(1).map((item) => {
              const isCheckRow = item === adjustments[1] && pendingChecks.length > 0;
              const showListedTotal = isCheckRow && listedCheckCents !== item.contabilidad;
              return <tr key={item.label}>
                <th scope="row">{item.label}{isCheckRow && <div>
                  <button type="button" className="detail-button" onClick={() => setTab("cheques")}>Ver integración de cheques ({pendingChecks.length})</button>
                </div>}</th>
                <td className="money">{showListedTotal ? <>
                  <div>Total listado <strong>{formatReportTotal(listedCheckCents)}</strong></div>
                  <div>Aplicado {formatAdjustment(item.contabilidad)}</div>
                </> : formatAdjustment(item.contabilidad)}</td>
                <td className="money">{formatAdjustment(item.banco)}</td>
                <td></td>
              </tr>;
            })}
            <tr><th scope="row">{displayedComparison?.incluye_partidas_por_revisar ? "Saldos comparados" : "Saldos ajustados"}</th><td className="money">{formatMoney(adjusted(summary.saldo_final_contabilidad, amounts.contabilidad), currency)}</td><td className="money">{formatMoney(adjusted(summary.saldo_final_banco, amounts.banco), currency)}</td><td></td></tr>
            <tr><th scope="row" colSpan={2}>Total de partidas</th><td className="money">{formatMoney(explainedCents / 100, currency)}</td><td></td></tr>
            <tr><th scope="row" colSpan={2}>{displayedComparison?.incluye_partidas_por_revisar ? "Diferencia con partidas por revisar" : "Diferencia pendiente"}</th><td className="money">{formatMoney(unexplainedCents / 100, currency)}</td><td></td></tr>
            <tr><th scope="row" colSpan={2}>Diferencia original entre Banco y Contabilidad</th><td className="money"><strong>{formatMoney(summary.diferencia_original, currency)}</strong></td><td></td></tr>
          </tbody>
        </table></div>
        {summary.cuadro_conciliacion?.cantidad_hallazgos_pendientes > 0 && <p className="difference-note">Hay {summary.cuadro_conciliacion.cantidad_hallazgos_pendientes} partidas por revisar. Los importes provisionales permiten comparar los saldos; no confirman cobros ni correcciones. <button type="button" className="detail-button" onClick={() => setTab("movimientos")}>Revisar partidas</button></p>}
        <p>{result.hallazgos_conciliacion ? result.hallazgos_conciliacion.filter((f: RowData) => !String(f.tipo).startsWith("cheque_") && !String(f.tipo).startsWith("traslado_") && f.estado !== "descartado").length : deposits.length} casos en Depósitos{pendingChecks.length > 0 && <>
          {" · "}<button type="button" className="detail-button" onClick={() => setTab("cheques")}>Ver cheques en circulación ({pendingChecks.length})</button>
          {pendingChecks.some((entry) => entry.status === "Pendiente de identificación") && " · Incluye registros sin número de cheque"}
        </>}</p>
        {explained.length > 0 && <div className="difference-table-scroll"><table className="difference-table">
          <thead><tr><th>Concepto</th><th>Lado</th><th className="money">Importe</th><th>Origen</th></tr></thead>
          <tbody>{explained.map((item: RowData, index: number) => <tr key={index}>
            <td>{item.concepto}</td><td>{item.lado}</td><td className="money">{formatMoney(item.importe_con_signo, currency)}</td>
            <td>{item.evidencia?.banco && <Evidence evidence={item.evidencia.banco} onOpenSource={onOpenSource} label="Evidencia bancaria" />}{item.evidencia?.contabilidad && <Evidence evidence={item.evidencia.contabilidad} onOpenSource={onOpenSource} label="Mayor contable" />}{item.evidencia?.historico && <Evidence evidence={item.evidencia.historico} onOpenSource={onOpenSource} label="Corte histórico" />}</td>
          </tr>)}</tbody>
        </table></div>}
        {applied.length === 0 && <p className="empty-copy">No hay partidas verificadas aplicadas.</p>}
        {difference.diferencia_inicial?.evidencia_banco && <Evidence evidence={difference.diferencia_inicial.evidencia_banco} onOpenSource={onOpenSource} label="Origen del saldo inicial de Banco" />}
        {difference.diferencia_inicial?.evidencia_contabilidad && <Evidence evidence={difference.diferencia_inicial.evidencia_contabilidad} onOpenSource={onOpenSource} label="Origen del saldo inicial de Contabilidad" />}
        {difference.conciliacion_anterior?.id && onOpenPrevious && <button type="button" className="quiet-button" onClick={() => { onClose(); onOpenPrevious(String(difference.conciliacion_anterior.id)); }}>Ver conciliación anterior</button>}
      </>}
      {tab === "movimientos" && <>
        <FindingList result={result} currency={currency} onOpenSource={onOpenSource} onReadSourceRow={onReadSourceRow} onReview={onReviewFinding} />
        <UnmatchedMovementList result={result} currency={currency} onOpenSource={onOpenSource} onReadSourceRow={onReadSourceRow} />
        {cases.length ? Object.keys(movementGlossary).map((kind) => {
        const entries = cases.filter((entry) => entry.kind === kind);
        return entries.length > 0 && <details key={kind} className="detail-case-group">
          <summary>{kind} ({entries.length})</summary>
          <DetailCaseList entries={entries} currency={currency} onOpenSource={onOpenSource} result={result} countryCode={countryCode} onChequeLocation={onChequeLocation} />
        </details>;
      }) : null}
      </>}
      {(tab === "depositos" || tab === "cheques") && <>
        {tab === "depositos" && <BankOnlyDepositComment result={result} canEdit={canEdit} saving={saving} onSave={onSaveBankOnlyComment} />}
        <FindingList result={result} currency={currency} filter={tab} onOpenSource={onOpenSource} onReadSourceRow={onReadSourceRow} onReview={onReviewFinding} />
        {tab === "cheques" && locationsLoading && <p className="notice" role="status">Actualizando ubicaciones de los cheques…</p>}
        {tab === "cheques" && locationsError && <div className="notice error" role="alert">{locationsError} <button type="button" className="secondary-button" disabled={locationsLoading} onClick={() => void refreshLocations()}>Reintentar</button></div>}
        {tab === "cheques" && <UnmatchedMovementList result={result} currency={currency} onOpenSource={onOpenSource} onReadSourceRow={onReadSourceRow} chequesOnly displayed={checks.flatMap(entry => entry.rows)} />}
        <div className={tab === "cheques" ? "cheque-report-print" : undefined}>
        {tab === "cheques" && <p className="difference-note">{result.integracion_cheques ? CHEQUE_INTEGRATION_NOTE : CHEQUE_PENDING_NOTE}</p>}
        {(tab === "depositos" && result.hallazgos_conciliacion?.length ? [] : reportGroups).map((kind) => {
          const entries = selectedCases.filter((entry) => entry.kind === kind);
          return <section key={kind} className="detail-report-group"><h4>{kind} ({entries.length}){entries.length > 0 && ` · Total listado ${formatReportTotal(reportTotalCents(entries))}`}</h4>
            {entries.length ? <DetailCaseList entries={entries} currency={currency} onOpenSource={onOpenSource} result={result} countryCode={countryCode} onChequeLocation={onChequeLocation} /> : <p className="empty-copy">Sin casos identificados.</p>}
          </section>;
        })}
        </div>
      </>}
    </section>
  </dialog>;
}

function ReconciliationObservations({ diagnostics, lastBankDate, reviewRequired, currency, canEdit = false, onResolveClosingBalance, onReplaceClosingFile, onConfirmObservation, result, selectedNumber, onReadSourceRow }: {
  diagnostics: Record<string, any>[];
  lastBankDate?: string;
  reviewRequired: boolean;
  currency?: string;
  canEdit?: boolean;
  onResolveClosingBalance?: Props["onResolveClosingBalance"];
  onReplaceClosingFile?: Props["onReplaceClosingFile"];
  onConfirmObservation?: Props["onConfirmObservation"];
  result: Props["result"];
  selectedNumber?: string;
  onReadSourceRow?: Props["onReadSourceRow"];
}) {
  const [manualOpen, setManualOpen] = useState(false);
  const [manualBalance, setManualBalance] = useState("");
  const [manualReason, setManualReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  if (!diagnostics.length && !reviewRequired) return null;
  const pendingCount = diagnostics.filter((item) => !item.resuelto && !item.revision_confirmada).length;
  const documents: { nombre: string; reconocimiento?: Record<string, any> }[] = result.archivos ?? [];
  const summary = result.resumen ?? {};
  const ledgerMovements = result.libros?.movimientos ?? [];
  const lastLedgerMovement = ledgerMovements[ledgerMovements.length - 1];
  const closingSources = [
    {
      label: summary.saldo_final_banco_fuente?.columna ?? "Saldo final detectado en Banco",
      evidence: summary.saldo_final_banco_fuente ?? result.banco?.reconocimiento?.contexto?.saldo_final_observado_evidencia,
    },
    {
      label: "Saldo final de Contabilidad",
      evidence: lastLedgerMovement && { ...lastLedgerMovement.datos_originales, fila: lastLedgerMovement.fila_origen },
    },
  ];

  const descriptions: Record<string, { title: string; explanation?: string; confirmLabel?: string }> = {
    exclusiones_requeridas: {
      title: "Filas fuera del período o del corte",
      explanation: "Estas filas quedaron fuera del análisis. Revisá sus fechas para comprobar si corresponden a este mes.",
      confirmLabel: "Confirmar exclusión",
    },
    cuenta_numero_incompatible: {
      title: "Verificá el número de cuenta",
    },
    errores_estado_bancario: {
      title: "Filas del banco que requieren revisión",
      explanation: "Algunas filas del estado de cuenta tienen datos que el sistema no pudo leer o validar.",
    },
    errores_mayor_contable: {
      title: "Filas de Contabilidad que requieren revisión",
      explanation: "Algunas filas del mayor tienen datos que el sistema no pudo leer o validar.",
    },
    cobertura_bancaria_incierta: {
      title: "Cierre bancario sin confirmar",
      explanation: lastBankDate
        ? `El saldo bancario mostrado corresponde al último Saldo Real del archivo (${lastBankDate}). Verificá que la descarga cubra todo el mes.`
        : "Verificá que el estado de cuenta cubra todo el mes.",
    },
  };

  return (
    <details className="reconciliation-observations">
      <summary>
        <span aria-hidden="true" className="observations-icon">i</span>
        {pendingCount ? `Observaciones (${pendingCount})` : "Observaciones"}
        {reviewRequired && <span className="observations-status">Revisión pendiente</span>}
        {!reviewRequired && <span className="observations-status observations-status-confirmed">Revisión registrada</span>}
      </summary>
      {diagnostics.length ? (
        <ul className="observations-list">
          {diagnostics.map((item, index) => {
            const description = descriptions[item.codigo];
            const namedSource = item.archivo ?? item.origen;
            const section = item.codigo === "errores_estado_bancario" ? result.banco
              : item.codigo === "errores_mayor_contable" ? result.libros : undefined;
            const sourceName = namedSource ?? section?.nombre;
            const document = documents.find((entry) => entry.nombre === sourceName)
              ?? documents.find((entry) => entry.nombre.replace(/\.xls[x]?$/i, "") === sourceName?.replace(/\.xls[x]?$/i, ""));
            const source = document?.nombre ?? sourceName;
            const sheet = document?.reconocimiento?.hoja ?? section?.reconocimiento?.hoja;
            const rowOffset = document?.reconocimiento?.encabezado_sintetico ? 1 : 0;
            const isClosing = item.codigo === "cobertura_bancaria_incierta";
            const resolved = isClosing && item.resuelto;
            const review = item.revision_confirmada;
            const rows: { fila: number; fecha?: string; motivo?: string; errores?: { mensaje?: string }[] }[] =
              Array.isArray(item.detalle) ? item.detalle.filter((row) => row?.fila != null) : [];
            return (
              <li key={index}>
                {description && <strong>{description.title}</strong>}
                {resolved ? <p className="observation-resolved">Saldo verificado</p> : <p>{description?.explanation || item.mensaje || "Revisá los documentos cargados."}</p>}
                {typeof source === "string" && source && <small>{source}</small>}
                {item.codigo === "cuenta_numero_incompatible" && (
                  <dl className="observation-account-numbers">
                    <div><dt>Cuenta seleccionada</dt><dd>{selectedNumber || "No disponible"}</dd></div>
                    {documents.map((entry) => {
                      const context = entry.reconocimiento?.contexto ?? {};
                      const detected = context.cuenta_bancaria ?? context.numero_cuenta ?? context.cuenta ?? context.terminacion;
                      if (!detected) return null;
                      const label = entry.reconocimiento?.origen_sugerido === "libros" ? "Número leído en Contabilidad" : "Número leído en Banco";
                      return <div key={entry.nombre}><dt>{label}</dt><dd>{String(detected)} <small>{entry.nombre}</small></dd></div>;
                    })}
                  </dl>
                )}
                {isClosing && (
                  <div className="observation-closing-sources">
                    {closingSources.map(({ label, evidence }) => (
                      evidence?.archivo && evidence.hoja && Number.isInteger(evidence.fila) && (
                        <SourceRowPreview key={label} source={evidence} label={label} onRead={onReadSourceRow} />
                      )
                    ))}
                  </div>
                )}
                {resolved && item.resolucion && <small className="observation-resolution">
                  Saldo confirmado: {formatMoney(item.resolucion.saldo_confirmado, currency)} · {formatLocalDate(item.resolucion.resuelto_en)}
                  {item.resolucion.usuario_nombre ? ` · ${item.resolucion.usuario_nombre}` : ""}
                </small>}
                {review && <small className="observation-resolution">
                  {description?.confirmLabel === "Confirmar exclusión" ? "Exclusión confirmada" : "Revisión confirmada"}
                  {review.usuario_nombre ? ` · ${review.usuario_nombre}` : ""} · {formatLocalDate(review.confirmado_en)}
                </small>}
                {isClosing && !resolved && canEdit && onResolveClosingBalance && (
                  <div className="closing-observation-actions">
                    <button type="button" className="secondary-button" disabled={submitting} onClick={() => {
                      setSubmitting(true);
                      void onResolveClosingBalance({ tipo: "confirmar" }).finally(() => setSubmitting(false));
                    }}>Confirmar saldo</button>
                    <button type="button" className="quiet-button" disabled={submitting} onClick={() => setManualOpen((value) => !value)}>Ingresar saldo manual</button>
                    <button type="button" className="quiet-button" disabled={submitting} onClick={() => onReplaceClosingFile?.(typeof source === "string" ? source : undefined)}>Reemplazar archivo</button>
                    {manualOpen && <form className="manual-closing-form" onSubmit={(event) => {
                      event.preventDefault();
                      setSubmitting(true);
                      void onResolveClosingBalance({ tipo: "manual", saldo: manualBalance, motivo: manualReason })
                        .then(() => { setManualOpen(false); setManualBalance(""); setManualReason(""); })
                        .finally(() => setSubmitting(false));
                    }}>
                      <label>Saldo correcto ({currency || "moneda de la cuenta"})
                        <input required inputMode="decimal" type="number" step="0.01" value={manualBalance} onChange={(event) => setManualBalance(event.target.value)} />
                      </label>
                      <label>Motivo obligatorio
                        <textarea required maxLength={1000} value={manualReason} onChange={(event) => setManualReason(event.target.value)} />
                      </label>
                      <button type="submit" className="primary-button" disabled={submitting}>Guardar saldo</button>
                    </form>}
                  </div>
                )}
                {rows.length > 0 && (
                  <details className="observations-rows">
                    <summary>Ver filas ({rows.length})</summary>
                    <ul>
                      {rows.map((row, rowIndex) => (
                        <li key={rowIndex}>
                          {(!source || !sheet) && <>Fila {row.fila}</>}
                          {row.fecha && <div>Fecha interpretada: {row.fecha}</div>}
                          {row.motivo === "fuera_periodo" && <div>Fuera del mes seleccionado</div>}
                          {row.motivo === "posterior_fecha_corte" && <div>Posterior a la fecha de corte</div>}
                          {Array.isArray(row.errores) && row.errores.map((error) => error.mensaje).filter(Boolean).map((message, messageIndex) => (
                            <div key={messageIndex}>{message?.includes("use date_format") ? "El sistema no pudo interpretar la fecha de esta fila." : message}</div>
                          ))}
                          {source && sheet && <SourceRowPreview key={`${source}:${sheet}:${row.fila}`}
                            source={{ archivo: source, hoja: sheet, fila: row.fila - rowOffset }} onRead={onReadSourceRow} />}
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
                {description && !isClosing && !review && canEdit && onConfirmObservation && (
                  <div className="closing-observation-actions">
                    <button type="button" className="secondary-button" disabled={submitting} onClick={() => {
                      const confirmation = item.codigo === "exclusiones_requeridas"
                        ? "¿Confirmás que las filas indicadas deben quedar fuera de este análisis?"
                        : "¿Confirmás que revisaste esta observación? Si hay un dato incorrecto, aún debe corregirse en el documento o en la cuenta.";
                      if (!window.confirm(confirmation)) return;
                      setSubmitting(true);
                      void onConfirmObservation(index, item.codigo).finally(() => setSubmitting(false));
                    }}>{description.confirmLabel ?? "Confirmar revisión"}</button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      ) : <p>El análisis requiere revisar los documentos cargados.</p>}
    </details>
  );
}

export default function ReconciliationDashboard({
  result, job, companyName, countryCode, saved = false, onBackToHistory, aiHelp,
  onBackLabel = "Volver al historial",
  onSave, onDiscard, onDownloadExcel, onDownloadPdf, onPrint, onRecalculate, onOpenSource, saving = false,
  onOpenPreviousReconciliation, canEdit = false, onResolveClosingBalance, onReplaceClosingFile, onConfirmObservation, onReadSourceRow, onReviewFinding, onChequeLocation, onSaveBankOnlyComment, onRefreshChequeLocations,
}: Props) {
  const [tab, setTab] = useState<"resumen" | "proceso">("resumen");
  const [detailTab, setDetailTab] = useState<DetailTab | null>(null);
  const [reportAttempted, setReportAttempted] = useState(false);
  const pendingCheckRows = classifyDetail(result, countryCode).checks.filter(entry => entry.kind === "Cheque en circulación").map(entry => entry.rows[0]).filter(Boolean);
  const missingLocationCount = missingChequeLocations(result, pendingCheckRows, countryCode).length;
  const reportWarning = reportAttempted && missingLocationCount > 0
    ? `Falta seleccionar la ubicación física de ${missingLocationCount} cheque(s). ${canEdit ? "Elegí una opción para cada cheque y volvé a imprimir o descargar el reporte." : "Pedile a un usuario con permisos de edición que registre las ubicaciones antes de imprimir o descargar el reporte."}`
    : "";
  function requestReport(action?: () => void) {
    if (saving) return;
    if (missingLocationCount > 0) {
      setReportAttempted(true);
      setDetailTab("cheques");
      return;
    }
    setReportAttempted(false);
    action?.();
  }

  const resumen = result.resumen ?? {};
  const proceso = result.proceso_conciliacion ?? {};
  const contexto = result.contexto_resultado ?? {};
  const bankContext = result.banco?.reconocimiento?.contexto ?? {};
  const currency = contexto.moneda || contexto.moneda_codigo || (countryCode === "GT" ? "GTQ" : "USD");
  const diagnostics: Record<string, any>[] = Array.isArray(result.diagnosticos) ? result.diagnosticos : [];
  const selectedAccount = job?.cuenta_seleccionada ?? {};
  const coverageWarning = resumen.cobertura_periodo_bancario && resumen.cobertura_periodo_bancario !== "completa";
  const observations = coverageWarning && !diagnostics.some((item) => item.codigo === "cobertura_bancaria_incierta")
    ? [...diagnostics, { codigo: "cobertura_bancaria_incierta", archivo: result.banco?.nombre }]
    : diagnostics;
  const observationPanel = (
    <ReconciliationObservations
      key={job?.id}
      diagnostics={observations}
      result={result}
      selectedNumber={selectedAccount.numero_completo ?? selectedAccount.numero ?? contexto.cuenta_operativa}
      onReadSourceRow={onReadSourceRow}
      lastBankDate={bankContext.saldo_final_observado_evidencia?.fecha}
      reviewRequired={observations.length
        ? observations.some((item) => !item.resuelto && !item.revision_confirmada)
        : job?.estado === "requiere_aclaraciones"}
      currency={currency}
      canEdit={canEdit}
      onResolveClosingBalance={onResolveClosingBalance}
      onConfirmObservation={onConfirmObservation}
      onReplaceClosingFile={onReplaceClosingFile}
    />
  );
  const openingEvidence = resumen.saldo_inicial_banco_evidencia ?? {};
  const matches = proceso.coincidencias_confirmadas ?? [];
  const pendingBySide = tab === "proceso"
    ? (["banco", "contabilidad"] as const).map((side) => ({
        side,
        rows: processPendingRows(result, side),
      }))
    : [];
  const period = formatPeriod(contexto.periodo || contexto.periodo_declarado || job?.periodo_sugerido);
  const bankName = selectedAccount.banco || contexto.banco || "Banco no disponible";
  const accountName = selectedAccount.alias
    ? [selectedAccount.alias, selectedAccount.numero_completo ?? selectedAccount.numero].filter(Boolean).join(" · ")
    : contexto.cuenta || contexto.numero_cuenta || "Cuenta no disponible";
  const heading = `${bankName} · ${accountName}`;
  const missingResult = !resumen || typeof resumen !== "object" || (!resumen.saldo_final_banco && !resumen.saldo_final_contabilidad && !proceso.coincidencias_confirmadas);

  return (
    <div className={`reconciliation-dashboard${missingLocationCount ? " cheque-report-incomplete" : ""}`}>
      {missingLocationCount > 0 && <p className="cheque-print-warning">No se puede imprimir el reporte: falta seleccionar la ubicación física de {missingLocationCount} cheque(s) en el apartado Cheques.</p>}
      <div className="dashboard-heading">
        <div>
          <p className="eyebrow">{companyName}</p>
          <h2>{heading}</h2>
          <p className="dashboard-subtitle">{period} · {currency}</p>
        </div>
        {(aiHelp || onBackToHistory) && <div className="dashboard-heading-actions">
          {aiHelp}
          {onBackToHistory && <button type="button" className="quiet-button" onClick={onBackToHistory}>{onBackLabel}</button>}
        </div>}
      </div>

      <nav className="dashboard-tabs" aria-label="Apartados de conciliación">
        {(["resumen", "proceso"] as const).map((item) => (
          <button key={item} type="button" className={tab === item ? "active" : ""} onClick={() => setTab(item)}>
            {item === "resumen" ? "Resumen" : "Proceso"}
          </button>
        ))}
      </nav>

      {missingResult ? (
        <div className="dashboard-missing">
          <h3>Resultado completo no disponible</h3>
          <p>Faltan los datos persistidos necesarios para mostrar el resultado completo.</p>
          {observationPanel}
          {onRecalculate && <button type="button" className="secondary-button" onClick={onRecalculate}>Recalcular conciliación</button>}
        </div>
      ) : (
        <>
          {tab === "resumen" && (
            <div className="dashboard-panel">
              <div className="summary-grid summary-primary">
                <article><span>Saldo final Banco</span><strong>{formatMoney(resumen.saldo_final_banco, currency)}</strong></article>
                <article><span>Saldo final Contabilidad</span><strong>{formatMoney(resumen.saldo_final_contabilidad, currency)}</strong></article>
                <article className="residual-card"><div className="residual-title"><span>Diferencia original</span><button type="button" className="detail-button" aria-haspopup="dialog" onClick={() => setDetailTab("resumen")}>Ver detalle</button></div><strong>{formatMoney(resumen.diferencia_original, currency)}</strong></article>
              </div>
              {resumen.cobertura_periodo_bancario && <section className="dashboard-section">
                <h3>Saldo inicial y cobertura bancaria</h3>
                <p><strong>Saldo inicial Banco:</strong> {formatMoney(resumen.saldo_inicial_banco, currency)}
                  {openingEvidence.fecha && <> · movimiento del {openingEvidence.fecha}</>}
                  {openingEvidence.archivo && <> · {openingEvidence.archivo}</>}
                  {openingEvidence.hoja && <> · {openingEvidence.hoja}</>}
                  {openingEvidence.fila && <> · fila {openingEvidence.fila}</>}
                </p>
              </section>}
              <div className="summary-grid summary-secondary">
                <article><span>Cruces confirmados</span><strong>{proceso.conteos?.cruces_confirmados ?? 0}</strong></article>
                <article><span>Banco consumido</span><strong>{proceso.conteos?.movimientos_banco_consumidos ?? 0}</strong></article>
                <article><span>Contabilidad consumida</span><strong>{proceso.conteos?.movimientos_contabilidad_consumidos ?? 0}</strong></article>
              </div>

              {observationPanel}
              <BankOnlyDepositComment result={result} canEdit={canEdit} saving={saving} onSave={onSaveBankOnlyComment} />
              <div className="responsible-line">
                <span><strong>Estado:</strong> {job?.estado === "finalizado_con_pendientes" ? "Guardada con pendientes" : job?.estado === "finalizado" ? "Guardada" : job?.estado === "aprobado" ? "Aprobada" : "Sin guardar"}</span>
                <span><strong>Responsable:</strong> {job?.responsable_nombre || (saved ? "No disponible" : "No disponible")}</span>
                <span><strong>Fecha:</strong> {job?.finalizado_en || job?.actualizado_en ? formatLocalDate(job.finalizado_en || job.actualizado_en) : "No disponible"}</span>
              </div>
            </div>
          )}

          {tab === "proceso" && (
            <div className="dashboard-panel process-table-wrap">
              <button type="button" className="detail-button process-evidence-button" aria-haspopup="dialog" onClick={() => setDetailTab("movimientos")}>Ver motivos y evidencia</button>
              <div className="process-table-scroll">
                <table className="dashboard-table"><thead><tr>
                  <th>Fecha Banco</th><th>Referencia</th><th>Descripción Banco</th><th className="money">Monto Banco</th>
                  <th>Fecha Contabilidad</th><th>Referencia Cont.</th><th>Descripción Contabilidad</th><th className="money">Monto Cont.</th><th className="money">Diferencia</th><th>Estado</th>
                </tr></thead><tbody>
                  {matches.map((match: Record<string, any>, index: number) => (
                    <tr key={`m${index}`}>
                      <td>{match.fecha_banco ?? "—"}</td><td>{match.referencia || ((match.referencias_alternativas ?? []).join(", ")) || "—"}</td><td>{match.descripcion_banco ?? "—"}</td><td className="money">{formatMoney(match.monto_banco, currency)}</td>
                      <td>{match.fecha_contabilidad ?? "—"}</td><td>{((match.referencias_alternativas ?? []).join(", ")) || match.referencia || "—"}</td><td>{match.descripcion_contabilidad ?? "—"}</td><td className="money">{formatMoney(match.monto_contabilidad, currency)}</td><td className="money">{formatMoney(match.diferencia ?? "0", currency)}</td>
                      <td><ProcessStatus status="Conciliado" /></td>
                    </tr>
                  ))}
                  {pendingBySide.flatMap(({ side, rows }) => rows.map(({ id, movement, status }) => {
                    const cells = <>
                      <td>{movement.fecha ?? "—"}</td>
                      <td>{movement.referencia || (movement.referencias_alternativas ?? []).join(", ") || movement.numero_transaccion || movement.numero_cheque || "—"}</td>
                      <td>{movement.descripcion ?? "—"}</td>
                      <td className="money">{formatMoney(movement.monto, currency)}</td>
                    </>;
                    const emptyCells = <><td>—</td><td>—</td><td>—</td><td>—</td></>;
                    return <tr key={`${side}-${id}`} className="exception-row">
                      {side === "banco" ? cells : emptyCells}
                      {side === "contabilidad" ? cells : emptyCells}
                      <td>—</td><td><ProcessStatus status={status} /></td>
                    </tr>;
                  }))}
                  {!matches.length && !resolvedCases(result, countryCode).length && pendingBySide.every(({ rows }) => rows.length === 0) && <tr><td colSpan={10} className="empty-copy">No hay movimientos evaluables con los documentos reconocidos.</td></tr>}
                </tbody></table>
              </div>
              <DetailCaseList entries={resolvedCases(result, countryCode)} currency={currency} onOpenSource={onOpenSource} />
            </div>
          )}

        </>
      )}

      {detailTab && (
        <ReconciliationDetail
          result={result} currency={currency} countryCode={countryCode}
          context={`${companyName} · ${heading} · ${period}`}
          initialTab={detailTab} onClose={() => setDetailTab(null)} onPrint={onPrint ? () => requestReport(onPrint) : undefined}
          reportWarning={reportWarning} locationsRequired={missingLocationCount} onOpenSource={onOpenSource} onReadSourceRow={onReadSourceRow}
          onRefreshChequeLocations={canEdit ? onRefreshChequeLocations : undefined}
          onChequeLocation={canEdit ? onChequeLocation : undefined}
          onSaveBankOnlyComment={canEdit ? onSaveBankOnlyComment : undefined}
          onReviewFinding={canEdit ? onReviewFinding : undefined}
          canEdit={canEdit} saving={saving}
          onOpenPrevious={onOpenPreviousReconciliation && ((id) =>
            onOpenPreviousReconciliation(id, String(job?.cuenta_id ?? selectedAccount.id ?? "")))}
        />
      )}

      <div className="dashboard-actions" aria-label="Acciones de conciliación">
        {!saved && onSave && <button type="button" className="primary-button" disabled={saving} onClick={onSave}>{saving ? "Guardando…" : "Guardar conciliación"}</button>}
        {onDownloadExcel && <button type="button" className="secondary-button" disabled={saving} onClick={() => requestReport(onDownloadExcel)}>Descargar Excel</button>}
        {onDownloadPdf && <button type="button" className="secondary-button" disabled={saving} onClick={() => requestReport(onDownloadPdf)}>Descargar resumen PDF</button>}
        {onPrint && <button type="button" className="quiet-button" disabled={saving} onClick={() => requestReport(onPrint)}>Imprimir</button>}
        {onRecalculate && <button type="button" className="quiet-button" onClick={onRecalculate}>Recalcular</button>}
        {!saved && onDiscard && <button type="button" className="danger-button" onClick={onDiscard}>Descartar análisis</button>}
      </div>
    </div>
  );
}
