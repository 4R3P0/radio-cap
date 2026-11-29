import { useState } from 'react';
import { supabase } from '../lib/supabase.js';

/**
 * Email + password login screen (spec M3).
 * The radio control surface is auth-gated end to end: the SPA gate, the
 * Supabase RLS on the radio schema, AND the bridge's control endpoints
 * (Supabase JWT on /json/press|inject|macro) — nothing renders or acts
 * until a session exists.
 * GOTRUE_MAILER_AUTOCONFIRM=true on the cluster means sign-in works
 * immediately with no confirmation email.
 */
export default function Login() {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  async function submit(e) {
    e.preventDefault();
    if (!email.trim() || !password) return;
    setBusy(true);
    setError(null);
    const { error: err } = await supabase.auth.signInWithPassword({
      email: email.trim(),
      password,
    });
    if (err) {
      setError(err.message);
      setBusy(false);
    }
    // On success, App's onAuthStateChange flips the session and renders the dashboard.
  }

  return (
    <div className="login-wrap" style={{
      minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center',
      padding: 24,
      background: 'radial-gradient(1200px 600px at 50% -10%, rgba(56,189,248,.08), transparent 60%), var(--bg)',
    }}>
      <form className="card login-form" onSubmit={submit}>
        <h1>Icom ID-5100 Web Head</h1>
        <p className="muted">Remote head — live bridge, head emulation, history.</p>
        <label className="field">
          <span>Email</span>
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="you@company.com"
            required
            autoFocus
            autoComplete="username"
          />
        </label>
        <label className="field">
          <span>Password</span>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="••••••••"
            required
            autoComplete="current-password"
            onKeyDown={(e) => e.key === 'Enter' && submit(e)}
          />
        </label>
        {error && <div className="login-err" role="alert">{error}</div>}
        <button type="submit" className="btn primary" style={{ width: '100%' }} disabled={busy}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
        <p className="small muted" style={{ marginTop: 14 }}>
          Accounts are provisioned by the radio team. If you are locked out,
          ask an admin to create your login.
        </p>
      </form>
    </div>
  );
}
