import assert from 'node:assert/strict';
import {AsyncResource} from 'node:async_hooks';
import {createHash} from 'node:crypto';
import {test} from 'node:test';
import {
  defaultWindowCapacity, defaultWindowMs, finishRouting, markRoutingAccountSaturated,
  pickRoutingAccount, routingIds, routingSnapshot, routingTtlMs, routingWaitMs,
  scopeAllows, withRouting, withScope,
} from './account-scope.mjs';

const hash = (value) => createHash('sha256').update(value).digest('hex');
const account = (name, fields = {}) => ({
  id: 'codearts-' + name, provider: 'codearts', enabled: true,
  credentialRef: 'test-' + name, ...fields,
});
const request = (session, {key = 'shared-key', accounts = null} = {}) => ({
  accounts, routing: {v: 1, namespace: hash(key), session: session === null ? null : hash(session)},
});

// Only the pool's public candidate and credential interfaces are substituted.
// The fixture contains no routing cursor, binding, lock, or reservation logic.
function makePool(rows = [account('a'), account('b'), account('c')], resolve = async (entry) => ({entry, credential: {test: entry.id}})) {
  return {
    rows, attempts: [],
    candidateAccounts(provider, modelId, excluded) {
      return this.rows.filter((entry) => entry.provider === provider && entry.enabled
        && !entry.policyBlockedAtMs && (!excluded || !excluded.has(entry.id))
        && (!modelId || !entry.modelRateLimits?.[modelId] || Date.now() >= entry.modelRateLimits[modelId]));
    },
    async resolveFirstCredential(provider, candidates) {
      assert.equal(provider, 'codearts');
      assert.equal(candidates.length, 1);
      this.attempts.push(candidates[0].id);
      return resolve(candidates[0]);
    },
  };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

async function ready(promise, message) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), 1500);
    })]);
  } finally {
    clearTimeout(timer);
  }
}

const active = (pool) => Object.values(routingSnapshot(pool).inflight).reduce((sum, count) => sum + count, 0);
const selectedId = async (pool, session, options = {}, model = 'test-model') => withRouting(
  request(session, options), async () => (await pickRoutingAccount(pool, 'codearts', model))?.entry.id ?? null);

test('routing applies only to signed CA inference and leaves legacy selection and IDs available', async () => {
  const pool = makePool();
  assert.equal(pickRoutingAccount(pool, 'codearts', 'test-model'), undefined);
  assert.deepEqual(routingIds('legacy-chat', 'legacy-session'), {
    chatId: 'legacy-chat', sessionId: 'legacy-session', cacheKey: 'legacy-session',
  });
  assert.equal(withScope(['codearts-a'], () => pickRoutingAccount(pool, 'codearts', 'test-model')), undefined);
  await withRouting(request('ca-session'), async () => {
    assert.equal(pickRoutingAccount(pool, 'other-provider', 'test-model'), undefined);
    assert.equal(active(pool), 0);
  });
  assert.deepEqual(pool.attempts, []);
});

test('new conversations advance round robin while turns in an existing conversation remain sticky', async () => {
  const pool = makePool();
  assert.equal(await selectedId(pool, 'one'), 'codearts-a');
  assert.equal(await selectedId(pool, 'two'), 'codearts-b');
  assert.equal(await selectedId(pool, 'one'), 'codearts-a');
  assert.equal(await selectedId(pool, 'three'), 'codearts-c');
  assert.equal(await selectedId(pool, 'four'), 'codearts-a');
  assert.equal(await selectedId(pool, 'two'), 'codearts-b');
  assert.equal(await selectedId(pool, 'five'), 'codearts-b');
  assert.equal(active(pool), 0);
  assert.equal(routingSnapshot(pool).bindings, 5);
});

test('keys isolate sticky bindings but share a round-robin cursor for the same allowed account pool', async () => {
  const pool = makePool();
  const group = ['codearts-a', 'codearts-b', 'codearts-c'];
  assert.equal(await selectedId(pool, 'same-client-session', {key: 'key-1', accounts: group}), 'codearts-a');
  assert.equal(await selectedId(pool, 'same-client-session', {key: 'key-2', accounts: [...group].reverse()}), 'codearts-b');
  assert.equal(await selectedId(pool, 'same-client-session', {key: 'key-1', accounts: group}), 'codearts-a');
  assert.equal(await selectedId(pool, 'new-session', {key: 'key-3', accounts: group}), 'codearts-c');
  assert.equal(routingSnapshot(pool).cursors, 1);
  assert.equal(active(pool), 0);
});

test('same-key new sessions reserve different accounts before asynchronous credentials finish', async () => {
  const entered = deferred(), credentialGate = deferred(), finishGate = deferred();
  let started = 0;
  const pool = makePool(undefined, async (entry) => {
    if (++started === 3) entered.resolve();
    await credentialGate.promise;
    return {entry, credential: {test: entry.id}};
  });
  const pending = ['first', 'second', 'third'].map((session) => withRouting(request(session), async () => {
    const selected = await pickRoutingAccount(pool, 'codearts', 'test-model');
    await finishGate.promise;
    return selected?.entry.id;
  }));
  try {
    await ready(entered.promise, 'same-key requests serialized behind a credential lookup');
    assert.deepEqual(pool.attempts, ['codearts-a', 'codearts-b', 'codearts-c']);
    assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-a': 1, 'codearts-b': 1, 'codearts-c': 1});
  } finally {
    credentialGate.resolve();
    finishGate.resolve();
    assert.deepEqual(await Promise.all(pending), ['codearts-a', 'codearts-b', 'codearts-c']);
  }
  assert.equal(active(pool), 0);
});

test('concurrent first turns of the same session share a tentative binding without blocking a second session', async () => {
  const entered = deferred(), gate = deferred();
  let started = 0;
  const pool = makePool(undefined, async (entry) => {
    if (++started === 3) entered.resolve();
    await gate.promise;
    return {entry, credential: {test: entry.id}};
  });
  const pending = ['same-session', 'same-session', 'other-session'].map((session) => withRouting(
    request(session), async () => (await pickRoutingAccount(pool, 'codearts', 'test-model'))?.entry.id));
  try {
    await ready(entered.promise, 'a concurrent same-session request blocked other credentials');
    assert.deepEqual(pool.attempts, ['codearts-a', 'codearts-a', 'codearts-b']);
    assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-a': 2, 'codearts-b': 1});
  } finally {
    gate.resolve();
    assert.deepEqual(await Promise.all(pending), ['codearts-a', 'codearts-a', 'codearts-b']);
  }
  assert.equal(active(pool), 0);
});

test('retry excludes the failed account, releases its reservation, and binds later turns to the successful replacement', async () => {
  const pool = makePool();
  await withRouting(request('retrying'), async () => {
    assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model')).entry.id, 'codearts-a');
    assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-a': 1});
    assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model', new Set(['codearts-a']))).entry.id, 'codearts-b');
    assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-b': 1});
    assert.equal(await pickRoutingAccount(pool, 'codearts', 'test-model', new Set(['codearts-a', 'codearts-b', 'codearts-c'])), null);
    assert.equal(active(pool), 0);
    assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model', new Set(['codearts-a']))).entry.id, 'codearts-c');
  });
  assert.equal(await selectedId(pool, 'retrying'), 'codearts-c');
  assert.equal(active(pool), 0);
});

test('official health filters, bad credentials, exclusions and the allowed group all survive round robin', async () => {
  const rows = [account('outside'), account('disabled', {enabled: false}),
    account('blocked', {policyBlockedAtMs: Date.now()}),
    account('limited', {modelRateLimits: {'test-model': Date.now() + 60_000}}),
    account('broken'), account('a'), account('b'), account('foreign', {provider: 'other-provider'})];
  const pool = makePool(rows, async (entry) => entry.id === 'codearts-broken' ? null
    : {entry, credential: {test: entry.id}});
  const group = rows.filter((entry) => entry.id !== 'codearts-outside').map((entry) => entry.id);
  await withRouting(request('restricted', {accounts: group}), async () => {
    assert.deepEqual(rows.filter(scopeAllows).map((entry) => entry.id), group.filter((id) => id !== 'codearts-foreign'));
    assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model')).entry.id, 'codearts-a');
    assert.deepEqual(pool.attempts, ['codearts-broken', 'codearts-a']);
    assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-a': 1});
    assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model', new Set(['codearts-a']))).entry.id, 'codearts-b');
  });
  assert.ok(!pool.attempts.includes('codearts-outside'));
  assert.equal(await selectedId(pool, 'empty-group', {accounts: []}), null);
  assert.equal(active(pool), 0);
});

test('an existing binding cannot escape a changed group or continue using a disabled or model-limited account', async () => {
  const pool = makePool([account('a'), account('b'), account('c'), account('d')]);
  assert.equal(await selectedId(pool, 'moving', {accounts: ['codearts-a', 'codearts-b']}), 'codearts-a');
  assert.equal(await selectedId(pool, 'moving', {accounts: ['codearts-c', 'codearts-d']}), 'codearts-c');
  pool.rows.find((entry) => entry.id === 'codearts-c').enabled = false;
  assert.equal(await selectedId(pool, 'moving', {accounts: ['codearts-c', 'codearts-d']}), 'codearts-d');
  pool.rows.find((entry) => entry.id === 'codearts-c').enabled = true;
  pool.rows.find((entry) => entry.id === 'codearts-d').modelRateLimits = {'test-model': Date.now() + 60_000};
  assert.equal(await selectedId(pool, 'moving', {accounts: ['codearts-c', 'codearts-d']}), 'codearts-c');
  assert.equal(active(pool), 0);
});

test('an account disabled during credential lookup is rechecked and replaced before dispatch', async () => {
  const entered = deferred(), gate = deferred(), keepRequest = deferred();
  const pool = makePool(undefined, async (entry) => {
    if (entry.id === 'codearts-a') { entered.resolve(); await gate.promise; }
    return {entry, credential: {test: entry.id}};
  });
  const pending = withRouting(request('policy-race'), async () => {
    const selected = await pickRoutingAccount(pool, 'codearts', 'test-model');
    assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-b': 1});
    await keepRequest.promise;
    return selected?.entry.id;
  });
  try {
    await ready(entered.promise, 'credential lookup did not start');
    pool.rows[0].enabled = false;
  } finally {
    gate.resolve();
    keepRequest.resolve();
    assert.equal(await pending, 'codearts-b');
  }
  assert.equal(active(pool), 0);
  assert.equal(await selectedId(pool, 'policy-race'), 'codearts-b');
});

test('completion, thrown callbacks and explicit cancellation release reservations idempotently', async () => {
  const pool = makePool();
  await assert.rejects(withRouting(request('callback-error'), async () => {
    await pickRoutingAccount(pool, 'codearts', 'test-model');
    assert.equal(active(pool), 1);
    throw new Error('test request failure');
  }), /test request failure/);
  assert.equal(active(pool), 0);

  const entered = deferred(), gate = deferred();
  let cancel;
  const delayed = makePool(undefined, async (entry) => {
    entered.resolve();
    await gate.promise;
    return {entry, credential: {test: entry.id}};
  });
  const pending = withRouting(request('cancelled'), async () => {
    cancel = AsyncResource.bind(() => { finishRouting(); finishRouting(); });
    const selected = await pickRoutingAccount(delayed, 'codearts', 'test-model');
    assert.equal(await pickRoutingAccount(delayed, 'codearts', 'test-model'), null);
    return selected;
  });
  try {
    await ready(entered.promise, 'cancellable credential lookup did not start');
    assert.equal(active(delayed), 1);
    cancel();
    assert.equal(active(delayed), 0);
  } finally {
    gate.resolve();
    assert.equal(await pending, null);
  }
  assert.equal(active(delayed), 0);
});

test('unexpected credential lookup errors cannot leak reservations or leave the failing tentative binding', async () => {
  const failure = new Error('test storage failure');
  const pool = makePool(undefined, async () => { throw failure; });
  await assert.rejects(withRouting(request('credential-error'), async () => {
    await pickRoutingAccount(pool, 'codearts', 'test-model');
  }), (error) => error === failure);
  assert.equal(active(pool), 0);
  assert.equal(routingSnapshot(pool).bindings, 0);
});

test('chat and cache IDs remain stable per conversation while request session IDs allow concurrent turns', async () => {
  const idsFor = (session, options) => withRouting(request(session, options), () => {
    const queued = {...routingIds('client-fixed-chat', 'client-fixed-session')};
    const outgoing = {...routingIds('other-fallback-chat', 'other-fallback-session')};
    assert.deepEqual(outgoing, queued, 'queue and upstream header must use the same request identity');
    for (const value of Object.values(queued)) assert.ok(typeof value === 'string' && value.length > 0);
    return queued;
  });
  const first = idsFor('conversation'), second = idsFor('conversation');
  assert.equal(first.chatId, second.chatId);
  assert.equal(first.cacheKey, second.cacheKey);
  assert.notEqual(first.sessionId, second.sessionId);
  for (const other of [idsFor('another-conversation'), idsFor('conversation', {key: 'different-key'})]) {
    assert.notEqual(first.chatId, other.chatId);
    assert.notEqual(first.cacheKey, other.cacheKey);
    assert.notEqual(first.sessionId, other.sessionId);
  }
  const noSessionA = idsFor(null), noSessionB = idsFor(null);
  assert.notEqual(noSessionA.chatId, noSessionB.chatId);
  assert.notEqual(noSessionA.cacheKey, noSessionB.cacheKey);
  const pool = makePool();
  assert.equal(await selectedId(pool, null), 'codearts-a');
  assert.equal(await selectedId(pool, null), 'codearts-b');
  assert.equal(routingSnapshot(pool).bindings, 0);
});

async function withClock(callback) {
  const originalNow = Date.now;
  const clock = {now: 1_900_000_000_000};
  Date.now = () => clock.now;
  try {
    return await callback(clock);
  } finally {
    Date.now = originalNow;
  }
}

test('a conversation spills to an account with room once its upstream window is full', {concurrency: false}, async () => {
  assert.equal(defaultWindowCapacity, 3);
  assert.ok(defaultWindowMs >= 60_000);
  await withClock(async (clock) => {
    const pool = makePool();
    for (let turn = 0; turn < defaultWindowCapacity; turn += 1) {
      assert.equal(await selectedId(pool, 'busy'), 'codearts-a');
      clock.now += 5_000;
    }
    assert.equal(routingSnapshot(pool).window['codearts-a'], 3);
    assert.equal(await selectedId(pool, 'busy'), 'codearts-b',
      'a fourth request inside the window must not queue behind the full account');
    assert.equal(await selectedId(pool, 'busy'), 'codearts-b', 'the spill account becomes the binding');
    assert.equal(await selectedId(pool, 'other'), 'codearts-c');
    clock.now += defaultWindowMs;
    assert.equal(await selectedId(pool, 'busy'), 'codearts-b');
    assert.deepEqual(routingSnapshot(pool).window, {'codearts-b': 1});
    assert.equal(active(pool), 0);
  });
});

test('an upstream concurrency rejection skips the account without counting the rejected attempt', {concurrency: false}, async () => {
  await withClock(async (clock) => {
    const pool = makePool();
    await withRouting(request('rejected'), async () => {
      assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model')).entry.id, 'codearts-a');
      assert.equal(routingSnapshot(pool).window['codearts-a'], 1);
      const cooling = markRoutingAccountSaturated(pool, 'codearts-a');
      assert.ok(cooling >= 2_000 && cooling <= defaultWindowMs);
      assert.equal(routingSnapshot(pool).window['codearts-a'], undefined,
        'a rejected attempt took no upstream slot');
      assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model', new Set())).entry.id, 'codearts-b');
      assert.equal(routingWaitMs(pool, 'codearts-b'), 0, 'the replacement can be used immediately');
      assert.ok(routingWaitMs(pool, 'codearts-a') > 0);
    });
    assert.equal(await selectedId(pool, 'fresh'), 'codearts-c', 'new work also avoids the saturated account');
    clock.now += defaultWindowMs + 1;
    assert.equal(routingWaitMs(pool, 'codearts-a'), 0);
    assert.equal(active(pool), 0);
  });
});

test('when every account is saturated the earliest free account is chosen with a bounded wait', {concurrency: false}, async () => {
  await withClock(async (clock) => {
    const pool = makePool([account('a'), account('b')]);
    const start = clock.now;
    for (let turn = 0; turn < 3; turn += 1) assert.equal(await selectedId(pool, 'first'), 'codearts-a');
    clock.now += 10_000;
    for (let turn = 0; turn < 3; turn += 1) assert.equal(await selectedId(pool, 'second'), 'codearts-b');
    clock.now += 10_000;
    await withRouting(request('third'), async () => {
      assert.equal((await pickRoutingAccount(pool, 'codearts', 'test-model')).entry.id, 'codearts-a');
      assert.equal(routingWaitMs(pool, 'codearts-a'), start + defaultWindowMs - clock.now,
        'the wait ends when the oldest start leaves the window, ignoring the caller itself');
    });
  });
});

test('a sticky lease rolls on activity and expires after thirty minutes idle', {concurrency: false}, async () => {
  const originalNow = Date.now;
  let now = 1_800_000_000_000;
  Date.now = () => now;
  try {
    assert.equal(routingTtlMs, 30 * 60 * 1000);
    const pool = makePool();
    assert.equal(await selectedId(pool, 'long-conversation'), 'codearts-a');
    now += 25 * 60 * 1000;
    assert.equal(await selectedId(pool, 'long-conversation'), 'codearts-a');
    assert.equal(await selectedId(pool, 'other-conversation'), 'codearts-b');
    now += 25 * 60 * 1000;
    assert.equal(await selectedId(pool, 'long-conversation'), 'codearts-a');
    now += routingTtlMs + 1;
    assert.equal(await selectedId(pool, 'long-conversation'), 'codearts-c');
    assert.equal(active(pool), 0);
  } finally {
    Date.now = originalNow;
  }
});
