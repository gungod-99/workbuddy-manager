import {AsyncLocalStorage} from 'node:async_hooks';
import {createHash, createHmac, randomUUID, timingSafeEqual} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {homedir} from 'node:os';
import {join} from 'node:path';

const scopes = new AsyncLocalStorage();
const capabilityPath = '/v1/wb-account-scope';
const pools = new WeakMap();
export const routingTtlMs = 30 * 60 * 1000;
export const authCooldownTtlMs = 60 * 1000;
export const credentialCooldownTtlMs = 60 * 1000;
const maxBindings = 10_000;
const maxCursors = 1_000;

function digest(value) {
  return createHash('sha256').update(value).digest('hex');
}

function equal(a, b) {
  const left = Buffer.from(a), right = Buffer.from(b);
  return left.length === right.length && timingSafeEqual(left, right);
}

function readSecret(name, env) {
  const value = process.env[env]?.trim();
  if (value) return value;
  const home = process.env.CODEARTS2API_HOME || join(homedir(), '.codearts2api');
  return readFileSync(join(home, name), 'utf8').trim();
}

function verifyEnvelope(token, path, adminKey, now) {
  if (typeof token !== 'string' || token.length > 15000) throw new Error('invalid scope');
  const parts = token.split('.');
  if (parts.length !== 2 || !parts.every((part) => /^[A-Za-z0-9_-]+$/.test(part))) throw new Error('invalid scope');
  const [encoded, signature] = parts;
  const wanted = createHmac('sha256', adminKey).update('wb-ca-scope-v1.' + encoded).digest('base64url');
  if (!equal(signature, wanted)) throw new Error('invalid scope');
  const value = JSON.parse(Buffer.from(encoded, 'base64url').toString('utf8'));
  if (value.v !== 1 || !Number.isInteger(value.at) || Math.abs(now - value.at) > 90 || value.path !== path
      || !(value.accounts === null || (Array.isArray(value.accounts) && value.accounts.length <= 200
        && value.accounts.every((id) => typeof id === 'string' && /^codearts-[a-zA-Z0-9_-]{1,96}$/.test(id))))) {
    throw new Error('invalid scope');
  }
  if (value.routing !== undefined && (value.routing === null || value.routing.v !== 1
      || typeof value.routing.namespace !== 'string' || !/^[a-f0-9]{64}$/.test(value.routing.namespace)
      || !(value.routing.session === null || (typeof value.routing.session === 'string'
        && /^[a-f0-9]{64}$/.test(value.routing.session))))) throw new Error('invalid routing');
  return value;
}

export function verifyScope(token, path, adminKey, now = Math.floor(Date.now() / 1000)) {
  const value = verifyEnvelope(token, path, adminKey, now);
  return value.accounts === null ? null : new Set(value.accounts);
}

function context(value, active = false) {
  const routing = value.routing;
  const requestId = randomUUID().replaceAll('-', '');
  const conversation = routing ? digest(routing.namespace + ':' + (routing.session || requestId)) : undefined;
  return {accounts: value.accounts === null ? null : new Set(value.accounts), routing,
    ids: {chatId: conversation?.slice(0, 32), sessionId: requestId, cacheKey: conversation},
    reservation: null, done: false, active, modelId: ''};
}

export function scopeAllows(entry) {
  const scope = scopes.getStore();
  return scope === undefined || (entry.provider === 'codearts'
    && (scope.accounts === null || scope.accounts.has(entry.id)));
}

export function withScope(accounts, callback) {
  return scopes.run(context({accounts}), callback);
}

function release(scope) {
  if (!scope?.reservation) return;
  const {state, id} = scope.reservation;
  scope.reservation = null;
  const count = (state.inflight.get(id) || 0) - 1;
  if (count > 0) state.inflight.set(id, count); else state.inflight.delete(id);
}

function finish(scope) {
  scope.done = true;
  release(scope);
}

export function finishRouting() {
  const scope = scopes.getStore();
  if (scope) finish(scope);
}

export function withRouting(value, callback) {
  const scope = context(value, true);
  return scopes.run(scope, () => {
    try {
      const result = callback();
      if (result && typeof result.then === 'function') return Promise.resolve(result).finally(() => finish(scope));
      finish(scope);
      return result;
    } catch (error) {
      finish(scope);
      throw error;
    }
  });
}

export function routingIds(fallbackChat, fallbackSession) {
  const scope = scopes.getStore();
  return scope?.routing ? scope.ids
    : {chatId: fallbackChat, sessionId: fallbackSession, cacheKey: fallbackSession};
}

export function startRouting(modelId) {
  const scope = scopes.getStore();
  if (!scope?.routing) return;
  scope.active = true;
  scope.modelId = typeof modelId === 'string' ? modelId : '';
}

function poolState(pool) {
  let state = pools.get(pool);
  if (!state) {
    state = {bindings: new Map(), cursors: new Map(), inflight: new Map(), cooldowns: new Map()};
    pools.set(pool, state);
  }
  return state;
}

function prune(state, now) {
  for (const [key, binding] of state.bindings) if (binding.until <= now) state.bindings.delete(key);
  for (const [id, until] of state.cooldowns) if (until <= now) state.cooldowns.delete(id);
  while (state.bindings.size > maxBindings) state.bindings.delete(state.bindings.keys().next().value);
  while (state.cursors.size > maxCursors) state.cursors.delete(state.cursors.keys().next().value);
}

function bind(state, key, id, now) {
  if (!key) return;
  state.bindings.delete(key);
  state.bindings.set(key, {id, until: now + routingTtlMs});
  prune(state, now);
}

export function routingSnapshot(pool) {
  const state = poolState(pool);
  prune(state, Date.now());
  return {bindings: state.bindings.size, inflight: Object.fromEntries(state.inflight),
    cursors: state.cursors.size, cooldowns: Object.fromEntries(state.cooldowns)};
}

export function deferRoutingAccount(pool, accountId, ttlMs = authCooldownTtlMs) {
  if (typeof accountId !== 'string' || accountId.length === 0) return;
  const state = poolState(pool);
  const now = Date.now();
  prune(state, now);
  state.cooldowns.set(accountId,
    now + Math.max(1, Number.isFinite(ttlMs) ? ttlMs : authCooldownTtlMs));
}

// An access token that has expired cannot be used, and an account whose refresh
// token was already consumed cannot renew it. Keeping such an entry as a
// candidate makes every new conversation pay a failed token request before any
// upstream call, so exclude it rather than let it absorb traffic.
export function unusableRoutingAccount(entry, now = Date.now()) {
  const expiresAt = Number(entry?.expiresAt);
  return Number.isFinite(expiresAt) && expiresAt > 0 && expiresAt <= now
    && entry?.refreshable === false;
}

// This returns undefined outside a signed inference request, preserving the
// official pool's model/management behavior. No lock spans credential or model IO.
export function pickRoutingAccount(pool, provider, modelId, excludeIds) {
  const scope = scopes.getStore();
  if (provider !== 'codearts' || !scope?.routing || !scope.active) return undefined;
  return choose(pool, scope, modelId || scope.modelId, excludeIds);
}

async function choose(pool, scope, modelId, excludeIds) {
  release(scope);
  if (scope.done) return null;
  const state = poolState(pool);
  const now = Date.now();
  prune(state, now);
  const bindingKey = scope.routing.session ? scope.routing.namespace + ':' + scope.routing.session : null;
  const cursorKey = scope.accounts === null ? '*' : digest([...scope.accounts].sort().join('\0'));
  const excluded = new Set(excludeIds || []);
  let lastError;
  for (;;) {
    if (scope.done) return null;
    const allowed = pool.candidateAccounts('codearts', modelId, excluded)
      .filter(scopeAllows)
      .filter((candidate) => !unusableRoutingAccount(candidate, now));
    const healthy = allowed.filter((candidate) => !state.cooldowns.has(candidate.id));
    const candidates = healthy.length > 0 ? healthy : allowed;
    if (!candidates.length) {
      if (bindingKey) state.bindings.delete(bindingKey);
      if (lastError) throw lastError;
      return null;
    }
    const binding = bindingKey && state.bindings.get(bindingKey);
    let entry = binding && candidates.find((candidate) => candidate.id === binding.id);
    const reason = entry ? 'sticky' : 'round-robin';
    if (!entry) {
      if (bindingKey) state.bindings.delete(bindingKey);
      const lastId = state.cursors.get(cursorKey);
      const position = candidates.findIndex((candidate) => candidate.id === lastId);
      entry = candidates[(position + 1) % candidates.length];
      state.cursors.delete(cursorKey);
      state.cursors.set(cursorKey, entry.id);
    }
    // Publish the tentative binding and reserve before the first await, so two
    // new sessions cannot both observe the old cursor during credential lookup.
    bind(state, bindingKey, entry.id, Date.now());
    state.inflight.set(entry.id, (state.inflight.get(entry.id) || 0) + 1);
    const reservation = {state, id: entry.id};
    scope.reservation = reservation;
    let selected;
    try {
      selected = await pool.resolveFirstCredential('codearts', [entry]);
    } catch (error) {
      release(scope);
      if (bindingKey && state.bindings.get(bindingKey)?.id === entry.id) state.bindings.delete(bindingKey);
      // A broken credential is an account-level failure. Cooling this entry and
      // trying the next candidate keeps one dead login from failing the whole
      // request with a gateway 502.
      lastError = error;
      excluded.add(entry.id);
      state.cooldowns.set(entry.id, Date.now() + credentialCooldownTtlMs);
      continue;
    }
    if (scope.done || scope.reservation !== reservation) return null;
    // Account policy can change while an asynchronous credential is resolved.
    const stillAllowed = pool.candidateAccounts('codearts', modelId, excluded)
      .filter(scopeAllows).some((candidate) => candidate.id === entry.id);
    if (selected?.entry.id === entry.id && stillAllowed) {
      bind(state, bindingKey, entry.id, Date.now());
      pool.ctx?.logger?.info?.(`[wb-ca-routing] request=${scope.ids.sessionId} key=${scope.routing.namespace.slice(0, 12)} session=${scope.ids.chatId} account=${digest(entry.id).slice(0, 12)} reason=${reason} inflight=${state.inflight.get(entry.id) || 0}`);
      return selected;
    }
    release(scope);
    if (bindingKey && state.bindings.get(bindingKey)?.id === entry.id) state.bindings.delete(bindingKey);
    excluded.add(entry.id);
  }
}

export function scopeHandler(handler) {
  return (request, response) => {
    const path = new URL(request.url || '/', 'http://localhost').pathname;
    const token = request.headers['x-wb-ca-scope'];
    if (token === undefined && path !== capabilityPath) return handler(request, response);
    let scope;
    try {
      const gatewayKey = readSecret('openai-gateway/api-key', 'DSH_OPENAI_GATEWAY_API_KEY');
      if (!gatewayKey || !equal(request.headers.authorization || '', 'Bearer ' + gatewayKey)) throw new Error('invalid authorization');
      scope = context(verifyEnvelope(token, path, readSecret('admin-key', 'CODEARTS2API_ADMIN_KEY'),
        Math.floor(Date.now() / 1000)));
      response.setHeader('X-WB-CA-Scope', 'v1');
      if (path === capabilityPath) {
        response.writeHead(200, {'Content-Type': 'application/json'});
        response.end(JSON.stringify({version: 1, balancing: 1}));
        return;
      }
    } catch {
      response.writeHead(403, {'Content-Type': 'application/json'});
      response.end(JSON.stringify({error: {message: 'CA account scope is invalid or expired', code: 'invalid_account_scope', type: 'permission_error'}}));
      return;
    }
    const cleanup = () => {
      finish(scope);
      request.removeListener('aborted', cleanup);
      response.removeListener('finish', cleanup);
      response.removeListener('close', cleanup);
    };
    request.once('aborted', cleanup);
    response.once('finish', cleanup);
    response.once('close', cleanup);
    try {
      const result = scopes.run(scope, () => handler(request, response));
      if (result && typeof result.catch === 'function') return result.catch((error) => {
        cleanup();
        throw error;
      });
      return result;
    } catch (error) {
      cleanup();
      throw error;
    }
  };
}
