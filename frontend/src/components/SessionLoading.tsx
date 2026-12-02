import logoUrl from "../../../backend/img/logo.jpg";

export default function SessionLoading() {
  return <div className="session-loading-card" role="status" aria-live="polite" aria-busy="true" aria-labelledby="session-loading-title">
    <div className="session-loading-mark" aria-hidden="true">
      <span className="session-loading-halo" />
      <span className="session-loading-orbit" />
      <img src={logoUrl} alt="" />
    </div>
    <p className="session-loading-eyebrow">CONTARED</p>
    <h2 id="session-loading-title">Preparando tu espacio</h2>
    <p className="session-loading-description">Estamos validando tu acceso.</p>
    <div className="session-loading-track" aria-hidden="true"><span /></div>
    <p className="session-loading-caption">Un momento, por favor</p>
  </div>;
}
