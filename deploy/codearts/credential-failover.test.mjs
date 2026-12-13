import assert from 'node:assert/strict';
import {test} from 'node:test';
import {
  acquireCodeArtsCredential, terminalRefreshCooldownMs,
  terminalRefreshFailure, transientRefreshCooldownMs,
} from './credential-failover.mjs';

const expired = () => new Date(Date.now() - 3_600_000).toISOString();
const valid = () => new Date(Date.now() + 3_600_000).toISOString();

function credential(id, expires) {
  return {
    access_key_id: 'AK-' + id, secret_access_key: 'SK-' + id,
    security_token: 'ST-' + id, expires_at: expires,
  };
}

function deadTokenError() {
  const error = new Error('CodeArts token request failed: 400 '
    + '{"error_code":"STS5.1806","error_msg":"invalid refresh token: '
    + "'the refresh token has been used'\"}");
  error.name = 'RefreshTokenExpiredError';
  return error;
}

test('a dead refresh token moves the request to the next account', async () => {
  const order = [credential('a', expired()), credential('b', valid())];
  const deferred = [];
  const updates = [];
  let cursor = 0;
  const pool = {
    findAccountIdByCredential: async (_provider, accessKey) => 'codearts-' + accessKey.slice(3),
    updateAccount: async (id, patch) => updates.push([id, patch]),
  };
  const credentialValue = await acquireCodeArtsCredential({
    accountPool: pool,
    resolveCredential: async () => order[Math.min(cursor++, order.length - 1)],
    refresh: async () => { throw deadTokenError(); },
  }, 'model', 'session', (target, id, ttl) => deferred.push([target === pool, id, ttl]));

  assert.equal(credentialValue.access_key_id, 'AK-b');
  assert.deepEqual(deferred, [[true, 'codearts-a', terminalRefreshCooldownMs]]);
  assert.deepEqual(updates, [['codearts-a', {refreshable: false}]]);
});

test('a transient refresh error cools the account without marking it dead', async () => {
  const order = [credential('a', expired()), credential('b', valid())];
  const deferred = [];
  const updates = [];
  let cursor = 0;
  const pool = {
    findAccountIdByCredential: async (_provider, accessKey) => 'codearts-' + accessKey.slice(3),
    updateAccount: async (id, patch) => updates.push([id, patch]),
  };

  const credentialValue = await acquireCodeArtsCredential({
    accountPool: pool,
    resolveCredential: async () => order[Math.min(cursor++, order.length - 1)],
    refresh: async () => { throw new Error('fetch failed'); },
  }, 'model', 'session', (_pool, id, ttl) => deferred.push([id, ttl]));

  assert.equal(credentialValue.access_key_id, 'AK-b');
  assert.deepEqual(deferred, [['codearts-a', transientRefreshCooldownMs]]);
  assert.deepEqual(updates, []);
});

test('a successful refresh keeps the same account', async () => {
  const refreshed = credential('a', valid());
  let calls = 0;
  let current = credential('a', expired());
  const value = await acquireCodeArtsCredential({
    accountPool: {findAccountIdByCredential: async () => 'codearts-a'},
    resolveCredential: async () => current,
    refresh: async () => { calls += 1; current = refreshed; },
  }, 'model', 'session');

  assert.equal(value, refreshed);
  assert.equal(calls, 1);
});

test('all accounts dead stops after one pass and reports the refresh failure', async () => {
  let resolves = 0;
  const only = credential('a', expired());
  const pool = {findAccountIdByCredential: async () => 'codearts-a',
    updateAccount: async () => {}};

  await assert.rejects(acquireCodeArtsCredential({
    accountPool: pool,
    resolveCredential: async () => { resolves += 1; return only; },
    refresh: async () => { throw deadTokenError(); },
  }, 'model', 'session', () => {}), /refresh token has been used/);
  assert.ok(resolves <= 3, 'a single dead account must not spin the resolver');
});

test('terminal classification distinguishes consumed tokens from transport errors', () => {
  assert.equal(terminalRefreshFailure(deadTokenError()), true);
  assert.equal(terminalRefreshFailure(new Error('fetch failed')), false);
  assert.equal(terminalRefreshFailure(new Error('无 refresh_token，请重新登录')), true);
  assert.equal(terminalRefreshFailure(undefined), false);
});
