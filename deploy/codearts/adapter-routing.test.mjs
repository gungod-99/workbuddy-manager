import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {cpSync, mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {test} from 'node:test';
import {pathToFileURL} from 'node:url';
import {patchLibrary} from './patch.mjs';

const hash = (value) => createHash('sha256').update(value).digest('hex');
const testApp = process.env.WB_CA_TEST_APP;

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return {promise, resolve};
}

async function ready(promise, message) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), 2_000);
    })]);
  } finally {
    clearTimeout(timer);
  }
}

function fakeCredential(ref) {
  const suffix = hash(JSON.stringify(ref));
  return {
    access_key_id: 'fixtureAK' + suffix.slice(0, 20),
    secret_access_key: 'fixtureSigningSecret' + suffix,
    security_token: 'fixtureSecurityToken' + suffix,
    expires_at: '2099-01-01T00:00:00Z',
  };
}

function signingIdentity(headers) {
  const authorization = headers.get('authorization') || '';
  const identity = authorization.match(/\bAccess=([^,\s]+)/)?.[1];
  assert.ok(identity, 'the actual Huawei signer must identify the selected account');
  return identity;
}

function success() {
  return new Response([
    'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":null}]}',
    '',
    'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}',
    '',
    'data: [DONE]',
    '',
    '',
  ].join('\n'), {status: 200, headers: {'Content-Type': 'text/event-stream'}});
}

async function collect(adapter, options) {
  const chunks = [];
  for await (const chunk of adapter.stream(options)) chunks.push(chunk);
  return chunks;
}

test('actual patched CA adapter isolates concurrent tasks and preserves conversation account affinity', {
  skip: !testApp && 'set WB_CA_TEST_APP to a complete installed codearts2api v0.1.12 app',
  timeout: 30_000,
}, async () => {
  const directory = mkdtempSync(join(tmpdir(), 'wb-ca-adapter-routing-'));
  const app = join(directory, 'app');
  try {
    // A private copy prevents tests from modifying an installed application.
    cpSync(testApp, app, {recursive: true, verbatimSymlinks: true});
    const patched = patchLibrary(app);
    assert.equal(patched.version, 3);
    assert.equal(patchLibrary(app).patched, 0, 'the runtime patch must remain idempotent');
    const load = (name) => import(pathToFileURL(join(patched.library, name)).href);
    const [{CodeArtsAdapter}, {AccountPool}, {withRouting, routingSnapshot}] = await Promise.all([
      load('llm-adapter.js'), load('account-pool.js'), load('wb-account-scope.mjs'),
    ]);

    const rows = ['outside', 'a', 'b'].map((name) => ({
      id: 'codearts-' + name, provider: 'codearts', enabled: true, credentialRef: 'fixture_' + name,
    }));
    const pool = Object.create(AccountPool.prototype);
    pool.readAccounts = () => rows;
    pool.ctx = {
      credentials: {resolve: async (ref) => ({value: JSON.stringify(fakeCredential(ref))})},
      logger: {info() {}, warn() {}},
    };
    const rateLimits = [];
    pool.updateModelRateLimit = async (id, model, until) => {
      const row = rows.find((entry) => entry.id === id);
      assert.ok(row, 'only a fixture account can be changed');
      row.modelRateLimits = {...row.modelRateLimits, [model]: until};
      rateLimits.push({id, model, until});
    };
    const identities = new Map();
    for (const row of rows) {
      const credential = await pool.resolveCredentialByRef(row.credentialRef);
      identities.set(credential.access_key_id, row.id);
    }

    const posts = [], queueQueries = [];
    const bothEntered = deferred(), concurrentGate = deferred();
    let mode = 'parallel';
    let quotaRemaining = 0;
    const adapter = new CodeArtsAdapter({
      accountPool: pool,
      // The pinned app's CA resolver intentionally passes an empty model ID;
      // startRouting must supply the actual inference model to pool filtering.
      resolveCredential: async () => (await pool.getAvailableAccount('codearts', ''))?.credential,
      refresh: async () => { throw new Error('fixture credentials must never be refreshed'); },
      fetchImpl: async (url, init) => {
        const headers = new Headers(init.headers);
        if (init.method === 'GET') {
          queueQueries.push({url: new URL(url), account: identities.get(signingIdentity(headers))});
          return Response.json({status: 'working', queue_position: 0});
        }
        assert.equal(init.method, 'POST');
        const post = {headers, body: JSON.parse(init.body), account: identities.get(signingIdentity(headers))};
        assert.ok(post.account, 'the request must use a synthetic fixture credential');
        assert.notEqual(post.account, 'codearts-outside', 'account scope must hold on the actual adapter path');
        posts.push(post);
        if (mode === 'parallel') {
          if (posts.length === 2) bothEntered.resolve();
          await concurrentGate.promise;
        }
        if (mode === 'queue-probe') {
          return Response.json({error_code: 'Fixture.Invalid', error_msg: 'fixture validation failure'}, {status: 400});
        }
        if (mode === 'quota' && quotaRemaining-- > 0) {
          return new Response('data: {"error_code":"InferHub.4291.200","error_msg":"insufficient quota"}\n\n', {
            status: 200, headers: {'Content-Type': 'text/event-stream'},
          });
        }
        return success();
      },
    });
    const namespace = hash('fixture-shared-api-key-and-scope');
    const route = (session) => ({accounts: ['codearts-a', 'codearts-b'],
      routing: {v: 1, namespace, session: hash(session)}});
    const options = () => ({
      provider: 'codearts', model: 'routing-fixture', maxTokens: 16, tools: [],
      messages: [{role: 'user', content: [{type: 'text', text: 'fixture prompt'}]}],
      signal: new AbortController().signal,
    });
    const run = (session) => withRouting(route(session), () => collect(adapter, options()));
    const active = () => Object.values(routingSnapshot(pool).inflight).reduce((sum, count) => sum + count, 0);
    const pending = [run('conversation-a'), run('conversation-b')];
    let completed;
    try {
      await ready(bothEntered.promise, 'two conversations using the same API key failed to enter fetch concurrently');
      assert.deepEqual(posts.map((post) => post.account), ['codearts-a', 'codearts-b']);
      assert.equal(active(), 2, 'both account reservations must coexist while upstream requests are pending');
      assert.deepEqual(routingSnapshot(pool).inflight, {'codearts-a': 1, 'codearts-b': 1});
      assert.notEqual(posts[0].headers.get('Chat-Id'), posts[1].headers.get('Chat-Id'));
      assert.notEqual(posts[0].headers.get('Session-Id'), posts[1].headers.get('Session-Id'));
      assert.notEqual(posts[0].body.prompt_cache_key, posts[1].body.prompt_cache_key);
    } finally {
      concurrentGate.resolve();
      completed = await Promise.all(pending);
    }
    for (const chunks of completed) {
      assert.equal(chunks.filter((chunk) => chunk.type === 'text-delta').map((chunk) => chunk.text).join(''), 'OK');
      assert.ok(chunks.some((chunk) => chunk.type === 'finish'));
    }
    assert.equal(active(), 0, 'completed streams must release both reservations');

    mode = 'success';
    await run('conversation-a');
    const laterA = posts.at(-1);
    assert.equal(laterA.account, posts[0].account);
    assert.equal(laterA.headers.get('Chat-Id'), posts[0].headers.get('Chat-Id'));
    assert.equal(laterA.body.prompt_cache_key, posts[0].body.prompt_cache_key);
    assert.notEqual(laterA.headers.get('Session-Id'), posts[0].headers.get('Session-Id'));
    await run('conversation-c');
    assert.equal(posts.at(-1).account, 'codearts-a', 'a new session must advance the cursor rather than follow the last sticky request');
    assert.equal(active(), 0);

    mode = 'queue-probe';
    const failedRequests = [run('conversation-a'), run('conversation-b')];
    const failures = await Promise.allSettled(failedRequests);
    for (const failure of failures) {
      assert.equal(failure.status, 'rejected');
      assert.match(String(failure.reason), /model request failed with HTTP 400/);
    }
    const failedPosts = posts.slice(-2);
    assert.equal(queueQueries.length, 2, 'the actual adapter must probe queue state for each fixture failure');
    const sessions = new Set(failedPosts.map((post) => post.headers.get('Session-Id')));
    assert.equal(sessions.size, 2, 'concurrent errors must retain distinct queue tasks');
    assert.deepEqual(new Set(queueQueries.map((query) => query.url.searchParams.get('task_id'))), sessions);
    for (const query of queueQueries) {
      const post = failedPosts.find((candidate) => candidate.headers.get('Session-Id') === query.url.searchParams.get('task_id'));
      assert.equal(query.account, post.account, 'queue polling must retain the account used for the corresponding request');
    }
    assert.equal(active(), 0, 'failed requests must release reservations');

    mode = 'quota';
    quotaRemaining = 1;
    const beforeRetry = posts.length;
    await run('conversation-a');
    const retryPosts = posts.slice(beforeRetry);
    assert.deepEqual(retryPosts.map((post) => post.account), ['codearts-a', 'codearts-b']);
    assert.equal(rateLimits.length, 1);
    assert.equal(rateLimits[0].id, 'codearts-a');
    assert.equal(rateLimits[0].model, 'routing-fixture');
    assert.ok(rateLimits[0].until > Date.now());
    assert.equal(retryPosts[0].headers.get('Session-Id'), retryPosts[1].headers.get('Session-Id'));
    assert.equal(retryPosts[0].headers.get('Chat-Id'), retryPosts[1].headers.get('Chat-Id'));
    mode = 'success';
    await run('conversation-a');
    assert.equal(posts.at(-1).account, 'codearts-b', 'the successful replacement must become the conversation binding');
    await run('conversation-c');
    assert.equal(posts.at(-1).account, 'codearts-b', 'an empty-model initial resolver must still reject an account limited for the inference model');
    assert.equal(active(), 0, 'quota rotation must release the old and final reservations');
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});
