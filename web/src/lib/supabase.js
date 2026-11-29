import { createClient } from '@supabase/supabase-js';
import { SUPABASE_URL, SUPABASE_ANON_KEY, HISTORY_CONFIGURED } from './config.js';

// The client is only constructed when the build-time env is present.
// The anon key authorizes the request; row access is enforced by RLS on the
// caller's authenticated JWT (email login), so the service key never ships.
export const supabase = HISTORY_CONFIGURED
  ? createClient(SUPABASE_URL, SUPABASE_ANON_KEY)
  : null;
