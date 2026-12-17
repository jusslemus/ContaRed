import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import AiChangeProposal, { type ChangeProposal } from "./AiChangeProposal";
import "./ReconciliationAiHelp.css";

type Evidence = { id: string; tipo: string; lado?: string; fecha?: string | null; monto?: string | null; fila?: number | null; codigo?: string; archivo?: string; hoja?: string; titulo?: string; ubicacion?: string; numero?: string; verificado?: boolean; banco?: { cantidad: number; suma: string | null }; contabilidad?: { cantidad: number; suma: string | null } };
type Answer = { propuesta?: ChangeProposal; propuesta_rechazada?: string; resumen: string; observaciones: { evidencias: string[]; explicacion: string; revision_sugerida: string }[]; evidencias: Evidence[]; conversacion_id: string; documentos_consultados?: { archivo: string | null; aviso?: string; seleccion_parcial?: boolean }[] };
type Turn = { question: string; answer: Answer };
type Props = { resultVersion: object; apiBaseUrl: string; accessToken: string; companyId: string; countryCode: string; accountId: string; jobId: string; canEdit?: boolean; onApplied?: (jobId: string, accountId: string) => Promise<void>; onOpenSource?: (filename: string) => void };
const starters = ["¿Por qué hay diferencia?", "¿Qué cheques siguen pendientes?", "¿Qué documento debo revisar?", "Revisá los pagos agrupados y proponé recalcular si hace falta."];

function EvidenceLabel({ evidence, onOpenSource }: { evidence: Evidence; onOpenSource?: Props["onOpenSource"] }) {
  if (evidence.tipo === "agrupacion_de_movimientos") return <li><strong>{evidence.verificado ? "Agrupación confirmada" : "Agrupación por revisar"}</strong><span>Banco: {evidence.banco?.cantidad} movimiento(s), suma {evidence.banco?.suma ?? "no disponible"}. Contabilidad: {evidence.contabilidad?.cantidad} movimiento(s), suma {evidence.contabilidad?.suma ?? "no disponible"}.</span></li>;
  if (evidence.tipo === "cheque_pendiente_del_sistema") return <li><strong>Cheque {evidence.numero} · Importe {evidence.monto}</strong><span>{evidence.archivo || "Listado del sistema"}{evidence.hoja ? ` · ${evidence.hoja}` : ""}{evidence.fila ? ` · Fila ${evidence.fila}` : ""}</span></li>;
  if (evidence.tipo === "regla_conciliacion") return <li><strong>{evidence.titulo}</strong><span>{evidence.archivo} · {evidence.ubicacion}</span></li>;
  if (evidence.tipo === "fila_documento") return <li><strong>{evidence.archivo}</strong><span>{evidence.hoja} · Fila {evidence.fila}</span>{onOpenSource && evidence.archivo && <button type="button" onClick={() => onOpenSource(evidence.archivo!)}>Abrir documento</button>}</li>;
  return <li>{evidence.id === "S" ? "Saldos del resumen de esta conciliación" : evidence.codigo ? `Diagnóstico: ${evidence.codigo.replaceAll("_", " ")}` : `${evidence.lado === "banco" ? "Banco" : "Contabilidad"} · ${evidence.fecha ?? "Sin fecha"} · Importe ${evidence.monto ?? "no disponible"}${evidence.fila ? ` · Fila ${evidence.fila}` : ""}`}</li>;
}

export default function ReconciliationAiHelp(props: Props) {
  const panelId = useId();
  const panel = useRef<HTMLElement | null>(null);
  const [position, setPosition] = useState<{ left: number; top?: number; bottom?: number }>({ left: 12, top: 12 });
  const [open, setOpen] = useState(false);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState("");
  const [pending, setPending] = useState("");
  const [error, setError] = useState("");
  const [conversationId, setConversationId] = useState<string | undefined>();
  const controller = useRef<AbortController | null>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const launcher = useRef<HTMLButtonElement>(null);
  const bottom = useRef<HTMLDivElement>(null);
  useEffect(() => {
    controller.current?.abort(); controller.current = null;
    setTurns([]); setDraft(""); setPending(""); setError(""); setConversationId(undefined);
    return () => { controller.current?.abort(); controller.current = null; };
  }, [props.resultVersion, props.accessToken]);
  useLayoutEffect(() => {
    if (!open) return;
    const place = () => {
      const rect = launcher.current?.getBoundingClientRect();
      if (!rect) return;
      if (window.innerWidth <= 680) setPosition({ left: 12, bottom: 12 });
      else setPosition({ left: Math.max(12, Math.min(rect.right - 420, window.innerWidth - 432)), top: Math.max(12, Math.min(rect.bottom + 12, window.innerHeight - Math.min(560, window.innerHeight * .78) - 16)) });
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    const outside = (event: PointerEvent) => { if (event.target instanceof Node && !panel.current?.contains(event.target) && !launcher.current?.contains(event.target)) setOpen(false); };
    document.addEventListener("pointerdown", outside);
    return () => { window.removeEventListener("resize", place); window.removeEventListener("scroll", place, true); document.removeEventListener("pointerdown", outside); };
  }, [open]);
  useEffect(() => { if (open) input.current?.focus(); }, [open]);
  useEffect(() => { if (open) bottom.current?.scrollIntoView({ block: "nearest" }); }, [open, turns, pending, error]);

  function close() { setOpen(false); launcher.current?.focus(); }
  function reset() {
    controller.current?.abort(); controller.current = null;
    setTurns([]); setPending(""); setError(""); setConversationId(undefined); setDraft("");
    input.current?.focus();
  }
  async function send(value = draft) {
    const question = value.trim();
    if (!question || controller.current || question.length > 1500) return;
    const abort = new AbortController(); controller.current = abort;
    setDraft(""); setPending(question); setError("");
    const timeout = window.setTimeout(() => abort.abort(), 85000);
    try {
      const response = await fetch(`${props.apiBaseUrl}/api/v1/conciliaciones-directas/trabajos/${props.jobId}/ayuda-ia/`, {
        method: "POST", signal: abort.signal,
        headers: { Authorization: `Bearer ${props.accessToken}`, "Content-Type": "application/json" },
        body: JSON.stringify({ empresa_id: props.companyId, pais_codigo: props.countryCode, cuenta_id: props.accountId, confirmar_envio: true, modo_documentos: true, pregunta: question, conversacion_id: conversationId }),
      });
      const data = await response.json();
      if (controller.current !== abort) return;
      if (!response.ok) {
        if (data.reiniciar_conversacion) setConversationId(undefined);
        throw new Error(typeof data.detail === "string" ? data.detail : "No se pudo consultar a MiniMax. Intentá nuevamente.");
      }
      setTurns((current) => [...current, { question, answer: data as Answer }]);
      setConversationId(data.conversacion_id);
    } catch (reason) {
      if (controller.current !== abort) return;
      setDraft(question);
      setError(reason instanceof DOMException && reason.name === "AbortError" ? "MiniMax tardó demasiado. Tu pregunta quedó guardada para reintentar." : reason instanceof Error ? reason.message : "No se pudo consultar a MiniMax.");
    } finally {
      window.clearTimeout(timeout);
      if (controller.current === abort) { controller.current = null; setPending(""); input.current?.focus(); }
    }
  }

  return <div className="ai-bubble" onKeyDown={(event) => { if (event.key === "Escape" && open) { event.stopPropagation(); close(); } }}>
    <button ref={launcher} type="button" className="ai-bubble-launcher" aria-expanded={open} aria-controls={panelId} onClick={() => open ? close() : setOpen(true)}>
      <span className="ai-bubble-icon" aria-hidden="true">✦</span><span>¿Tenés dudas o querés aclarar algo?</span>
    </button>
    {open && createPortal(<section ref={panel} style={position} id={panelId} className="ai-chat" role="region" aria-label="Asistente de conciliación">
      <header className="ai-chat-header"><div><strong>Asistente de conciliación</strong><small>MiniMax · Documentos de esta conciliación</small></div><button type="button" aria-label="Cerrar asistente" onClick={close}>×</button></header>
      <div className="ai-chat-transcript" role="log" aria-live="polite" aria-relevant="additions text">
        {!turns.length && !pending && <div className="ai-chat-welcome"><span aria-hidden="true">✦</span><h3>¿En qué te ayudo?</h3><p>Preguntame por los saldos, los cheques o un movimiento. Revisaré los documentos que subiste y las reglas de conciliación.</p><div className="ai-chat-starters">{starters.map((text) => <button key={text} type="button" onClick={() => void send(text)}>{text}</button>)}</div></div>}
        {turns.map((turn, index) => <div className="ai-chat-turn" key={index}>
          <div className="ai-message ai-message-user"><small>Vos</small><p>{turn.question}</p></div>
          <div className="ai-message ai-message-assistant"><small>MiniMax</small><p>{turn.answer.resumen}</p>
            {turn.answer.observaciones.map((item, itemIndex) => <div className="ai-chat-observation" key={itemIndex}><p>{item.explicacion}</p>{item.revision_sugerida && <p><strong>Qué revisar:</strong> {item.revision_sugerida}</p>}</div>)}
            {turn.answer.propuesta && props.canEdit && <AiChangeProposal proposal={turn.answer.propuesta} apiBaseUrl={props.apiBaseUrl} accessToken={props.accessToken} companyId={props.companyId} countryCode={props.countryCode} accountId={props.accountId} jobId={props.jobId} onApplied={props.onApplied} />}
            {turn.answer.propuesta_rechazada && <p className="ai-chat-note">{turn.answer.propuesta_rechazada}</p>}
            {!!turn.answer.evidencias.length && <details className="ai-chat-sources"><summary>Ver respaldo</summary><ul>{turn.answer.evidencias.map((item) => <EvidenceLabel key={item.id} evidence={item} onOpenSource={props.onOpenSource} />)}</ul></details>}
            {turn.answer.documentos_consultados?.some((document) => document.aviso) && <p className="ai-chat-limit">{turn.answer.documentos_consultados.filter((document) => document.aviso).map((document) => document.aviso).join(" ")}</p>}
          </div>
        </div>)}
        {pending && <><div className="ai-message ai-message-user"><small>Vos</small><p>{pending}</p></div><div className="ai-message ai-message-assistant ai-chat-thinking" role="status"><span className="ai-chat-dots" aria-hidden="true"><i /><i /><i /></span> Revisando tus documentos…</div></>}
        {error && <p role="alert" className="ai-chat-error">{error}</p>}
        <div ref={bottom} />
      </div>
      <form className="ai-chat-compose" onSubmit={(event) => { event.preventDefault(); void send(); }}>
        <label className="ai-chat-input-label" htmlFor={`${panelId}-question`}>Tu pregunta</label>
        <div><textarea id={`${panelId}-question`} ref={input} value={draft} maxLength={1500} rows={2} placeholder="Escribí tu duda…" onChange={(event) => setDraft(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void send(); } }} /><button type="submit" disabled={Boolean(pending) || !draft.trim()} aria-label="Enviar pregunta"><span aria-hidden="true">↑</span></button></div>
        <p>Al enviar, MiniMax consulta contenido de tus documentos. Los cambios solo se aplican después de revisar y confirmar una propuesta.</p>
        {!!turns.length && <button className="ai-chat-reset" type="button" disabled={Boolean(pending)} onClick={reset}>Nueva consulta</button>}
      </form>
    </section>, document.body)}
  </div>;
}
