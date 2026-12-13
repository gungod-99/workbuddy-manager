// A consumed refresh token cannot be renewed without a fresh Huawei login, so
// keep that account out of rotation long enough that it stops absorbing
// conversations. Transient refresh errors only need a short cool-down.
export const terminalRefreshCooldownMs = 60 * 60 * 1000;
export const transientRefreshCooldownMs = 60 * 1000;
const maxAcquireAttempts = 8;
const terminalRefreshPattern = /STS5\.1806|refresh\s+token\s+(has\s+been\s+used|is\s+invalid|invalid)|invalid refresh token|no refresh_token|无 refresh_token/i;

function tokenExpired(credential) {
  const expires = Date.parse(credential?.expires_at ?? '');
  return Number.isFinite(expires) && expires <= Date.now();
}

export function usableCodeArtsCredential(credential) {
  return credential !== undefined && credential !== null
    && Boolean(credential.access_key_id) && Boolean(credential.secret_access_key)
    && Boolean(credential.security_token);
}

export function terminalRefreshFailure(error) {
  if (!error) return false;
  if (error.name === 'RefreshTokenExpiredError') return true;
  const message = typeof error === 'string' ? error : String(error.message ?? error);
  return terminalRefreshPattern.test(message);
}

async function accountIdentity(options, credential) {
  if (!credential?.access_key_id) return undefined;
  const pool = options.accountPool;
  if (!pool || typeof pool.findAccountIdByCredential !== 'function') return undefined;
  try {
    return await pool.findAccountIdByCredential('codearts', credential.access_key_id);
  } catch {
    return undefined;
  }
}

async function retire(options, accountId, error, defer) {
  if (!accountId) return;
  const pool = options.accountPool;
  const terminal = terminalRefreshFailure(error);
  if (pool) {
    try {
      defer(pool, accountId,
        terminal ? terminalRefreshCooldownMs : transientRefreshCooldownMs);
    } catch {
      // Routing bookkeeping must never mask the credential failure itself.
    }
    if (terminal && typeof pool.updateAccount === 'function') {
      try {
        await pool.updateAccount(accountId, {refreshable: false});
      } catch {
        // The pool entry is display state; failing to persist it is not fatal.
      }
    }
  }
}

/**
 * Resolve a credential that can actually be sent upstream.
 *
 * The official adapter refreshes at most once and lets a refresh failure escape
 * `stream()`; the gateway then reports a 502 before any model request happens.
 * A single dead login must instead move the conversation to the next account,
 * so refresh failures are treated as an account-level failure, cooled down and
 * retried with the next routed candidate.
 */
export async function acquireCodeArtsCredential(options, model, sessionId, defer = () => {}) {
  const attempted = new Set();
  let lastError;
  for (let attempt = 0; attempt < maxAcquireAttempts; attempt += 1) {
    let credential = await options.resolveCredential(model, sessionId);
    if (credential === undefined || credential === null) {
      if (lastError) break;
      return undefined;
    }
    if (usableCodeArtsCredential(credential) && !tokenExpired(credential)) return credential;

    let accountId = await accountIdentity(options, credential);
    if (accountId && attempted.has(accountId)) break;

    let refreshError;
    try {
      await options.refresh();
    } catch (error) {
      refreshError = error;
      lastError = error;
    }
    if (refreshError) {
      // Retire before re-resolving: the next candidate is only reachable once
      // the failed account is out of the routing pool.
      if (accountId) {
        attempted.add(accountId);
        await retire(options, accountId, refreshError, defer);
      }
      if (!options.accountPool) break;
      continue;
    }
    credential = await options.resolveCredential(model, sessionId);
    if (usableCodeArtsCredential(credential) && !tokenExpired(credential)) return credential;

    accountId = (await accountIdentity(options, credential)) ?? accountId;
    if (accountId) {
      attempted.add(accountId);
      await retire(options, accountId, undefined, defer);
    }
    if (!options.accountPool) break;
  }
  if (lastError) throw lastError;
  throw new Error('codearts: no usable credential; log in first');
}
