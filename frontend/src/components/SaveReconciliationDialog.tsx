import { useId, type RefObject } from "react";

type Props = {
  dialogRef: RefObject<HTMLDialogElement | null>;
  name: string;
  saving: boolean;
  error: string;
  onNameChange: (name: string) => void;
  onCancel: () => void;
  onSave: () => void;
};

export default function SaveReconciliationDialog(props: Props) {
  const fieldId = useId();
  return <dialog ref={props.dialogRef} className="account-modal save-reconciliation-dialog" aria-labelledby={`${fieldId}-title`}
    onCancel={event => { event.preventDefault(); if (!props.saving) props.onCancel(); }}>
    <form onSubmit={event => { event.preventDefault(); props.onSave(); }} aria-busy={props.saving}>
      <header className="save-reconciliation-heading"><h2 id={`${fieldId}-title`}>Guardar conciliación</h2><p>Identificá este análisis para encontrarlo en el historial.</p></header>
      <div className="save-reconciliation-body">
        <label htmlFor={fieldId}>Nombre de la conciliación <span>Opcional</span></label>
        <input id={fieldId} autoFocus type="text" maxLength={120} value={props.name} disabled={props.saving}
          onChange={event => props.onNameChange(event.target.value)} placeholder="Ej. BAC 386 · Diciembre 2026" aria-describedby={`${fieldId}-hint`} />
        <p id={`${fieldId}-hint`} className="save-reconciliation-hint">Si lo dejás vacío, se identificará por banco, cuenta y período.</p>
        {props.error && <p className="notice error" role="alert">{props.error}</p>}
      </div>
      <footer className="save-reconciliation-actions"><button type="button" className="quiet-button" disabled={props.saving} onClick={props.onCancel}>Cancelar</button><button type="submit" className="primary-button" disabled={props.saving}>{props.saving ? "Guardando…" : "Guardar conciliación"}</button></footer>
    </form>
  </dialog>;
}
