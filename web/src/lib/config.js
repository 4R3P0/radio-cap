// Build-time config. The history plane needs the Supabase project URL + anon
// key (the anon key authenticates the PostgREST request; the SESSION comes
// from email login in HistoryPanel — radio.* tables are read-RLS for
// `authenticated` only, anon is revoked). The live plane needs NO key: it
// talks to the bridge through the same-origin /bridge-api/ reverse proxy.
export const SUPABASE_URL = import.meta.env.VITE_SUPABASE_URL || '';
export const SUPABASE_ANON_KEY = import.meta.env.VITE_SUPABASE_ANON_KEY || '';

export const HISTORY_CONFIGURED = Boolean(SUPABASE_URL && SUPABASE_ANON_KEY);
