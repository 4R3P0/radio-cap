/** Small shared UI building blocks. */

export function Pill({ cls, children, pulse }) {
  const dotCls = pulse ? 'dot pulse' : 'dot';
  return (
    <span className={`pill ${cls}`}>
      <span className={dotCls} />
      {children}
    </span>
  );
}

/** KPI card: label + tooltip, big value, sub-line. */
export function Kpi({ label, tip, value, sub, valueCls }) {
  return (
    <div className="card kpi">
      <div className="label">
        {label}
        {tip && <span className="help" data-tip={tip} tabIndex={0} style={helpStyle}>?</span>}
      </div>
      <div className={valueCls || 'value'}>{value}</div>
      {sub && <div className="sub">{sub}</div>}
    </div>
  );
}

const helpStyle = {
  position: 'relative', display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
  width: 15, height: 15, marginLeft: 6, borderRadius: '50%',
  border: '1px solid var(--line)', color: 'var(--muted)', fontSize: 10, cursor: 'help',
};

export function Panel({ title, action, children, className = '' }) {
  return (
    <section className={`card ${className}`}>
      {(title || action) && (
        <div className="panel-head">
          <h2>{title}</h2>
          {action}
        </div>
      )}
      {children}
    </section>
  );
}

export function Empty({ title, hint, children }) {
  return (
    <div className="empty">
      <strong>{title}</strong>
      {hint || children}
    </div>
  );
}
