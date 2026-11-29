import { useEffect, useState } from 'react';
import { supabase } from './lib/supabase.js';
import Login from './components/Login.jsx';
import RadioPage from './pages/RadioPage.jsx';
import { setAccessToken } from './lib/api.js';
import ErrorBoundary from './components/ErrorBoundary.jsx';

/**
 * Stage 5 auth gate:
 *  - no session  -> full-page Login (email + password, Supabase GoTrue)
 *  - with session-> RadioPage; the header shows who is signed in + sign out
 * The Supabase session access-token is registered with the bridge API client
 * so control calls (inject/macro/press) carry the JWT — the bridge verifies
 * it against the shared Supabase secret and stamps the actor on injection.
 */
export default function App() {
  const [session, setSession] = useState(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    if (!supabase) {
      // Build without Supabase env: history plane off, no auth gate.
      setReady(true);
      return;
    }
    let unsub = null;
    supabase.auth.getSession().then(({ data }) => {
      if (!unsub) unsub = supabase.auth.onAuthStateChange((_e, s) => setSession(s));
      setSession(data.session);
      setReady(true);
    });
    return () => { if (unsub && unsub.data) unsub.data.subscription.unsubscribe(); };
  }, []);

  // Keep the API client's Bearer in sync with the (auto-refreshing) session.
  const token = session ? session.access_token : null;
  useEffect(() => { setAccessToken(token); }, [token]);

  if (!ready) {
    return (
      <div className="empty" style={{ paddingTop: 80 }}>
        <strong>Loading…</strong>
      </div>
    );
  }

  if (!supabase || !session) {
    // !supabase: history not configured, but the bridge still requires a
    // session on control calls -> gate anyway (the token would just be null).
    return <Login />;
  }

  const email = session.user?.email || '';

  return (
    <>
      <header className="topbar">
        <div className="brand">
          ICOM ID-5100 <span>WEB HEAD</span>
        </div>
        <div className="meta">
          <span className="who" title={email}>{email}</span>
          <button className="logout" onClick={() => supabase.auth.signOut()} title="Sign out">
            Sign out
          </button>
        </div>
      </header>
      <main>
        <ErrorBoundary><RadioPage /></ErrorBoundary>
      </main>
    </>
  );
}
