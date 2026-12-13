import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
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

test('actual patched CA messages preserve model efforts and real assistant reasoning history', {
  skip: !testApp && 'set WB_CA_TEST_APP to a complete installed codearts2api v0.1.12 app',
}, async () => {
  const directory = mkdtempSync(join(tmpdir(), 'wb-ca-messages-'));
  const app = join(directory, 'app');
  try {
    cpSync(testApp, app, {recursive: true, verbatimSymlinks: true});
    const messagesPath = join(app, 'node_modules/dsh-providers-hub/lib/openai-gateway/messages.js');
    writeFileSync(messagesPath, readFileSync(messagesPath, 'utf8').replaceAll(/\r?\n/g, '\r\n'));
    const patched = patchLibrary(app);
    assert.equal(patched.version, 7);
    assert.equal(patchLibrary(app).patched, 0,
      'CRLF patch must be idempotent');
    const messages = await import(pathToFileURL(
      messagesPath).href);
    const {codeartsEffortsFor, codeartsThinkingFields} = await import(pathToFileURL(
      join(patched.library, 'llm-adapter.js')).href);
    const {serializeMessages} = await import(pathToFileURL(
      join(patched.library, 'openai-compat.js')).href);

    const modelInfo = (efforts) => ({reasoning: {efforts: efforts.map((id) => ({id}))}});
    const deepseek = modelInfo(['off', 'none', 'low', 'medium', 'high', 'xhigh', 'max', 'on']);
    for (const effort of ['low', 'medium', 'high', 'xhigh', 'max']) {
      assert.equal(messages.normalizeReasoningEffort(effort, deepseek, 'codearts',
        'deepseek-v4.1-flash-1017'), effort,
      'an explicit CodeArts tier must reach the adapter without collapsing to on');
    }
    for (const effort of ['none', 'off']) {
      assert.equal(messages.normalizeReasoningEffort(effort, deepseek, 'codearts',
        'deepseek-v4.1-flash-1017'), 'off');
    }
    assert.equal(messages.normalizeReasoningEffort('max',
      modelInfo(['off', 'low', 'high', 'max', 'on']), 'codearts', 'glm-5.3'), 'max');
    assert.throws(() => messages.normalizeReasoningEffort('banana', deepseek, 'codearts',
      'deepseek-v4.1-flash-1017'), /not supported/);

    const normalized = (effort, model) => messages.normalizeReasoningEffort(
      effort, {reasoning: {efforts: codeartsEffortsFor(model)}}, 'codearts', model);
    assert.deepEqual(codeartsThinkingFields('deepseek-v4.1-flash-1017',
      normalized('max', 'deepseek-v4.1-flash-1017')),
    {reasoning_effort: 'max'});
    for (const effort of ['low', 'high', 'max']) {
      assert.deepEqual(codeartsThinkingFields('glm-5.3',
        normalized(effort, 'glm-5.3')), {reasoning_effort: effort});
    }
    assert.deepEqual(codeartsThinkingFields('deepseek-v4.1-flash-1017',
      normalized('none', 'deepseek-v4.1-flash-1017')),
    {enable_thinking: false});
    assert.deepEqual(codeartsThinkingFields('glm-5.3',
      normalized('none', 'glm-5.3')), {reasoning_effort: 'low'},
    'models that cannot shut down must fall to their real weakest tier');
    assert.deepEqual(codeartsThinkingFields('GLM-5.2',
      normalized('none', 'GLM-5.2')), {reasoning_effort: 'none'});

    const signal = new AbortController().signal;
    const make = (content, fields = {}) => messages.toGenerateOptions({
      model: 'codearts/reasoning-fixture',
      messages: [{role: 'assistant', content, ...fields}, {role: 'user', content: 'continue'}],
    }, signal, 'max', 16);
    const reasoning = await make('', {reasoning_content: 'real prior thought'});
    assert.deepEqual(reasoning.messages[0].content, [
      {type: 'reasoning', text: 'real prior thought'},
    ]);
    assert.equal(serializeMessages(reasoning.messages)[0].reasoning_content,
      'real prior thought');
    const fallback = await make('', {reasoning: 'fallback thought'});
    assert.deepEqual(fallback.messages[0].content, [
      {type: 'reasoning', text: 'fallback thought'},
    ]);
    const combined = await make('visible answer', {
      reasoning_content: 'real prior thought',
      reasoning: 'stale duplicate',
      tool_calls: [{id: 'call_1', type: 'function',
        function: {name: 'lookup', arguments: '{}'}}],
    });
    assert.deepEqual(combined.messages[0].content, [
      {type: 'reasoning', text: 'real prior thought'},
      {type: 'text', text: 'visible answer'},
      {type: 'tool-call', id: 'call_1', name: 'lookup', arguments: '{}'},
    ]);
    const empty = await make('', {reasoning_content: '', reasoning: '   '});
    assert.equal(empty.messages.some((message) => message.role === 'assistant'), false,
      'empty assistant history must not become an upstream opening message');
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});

test('actual patched CA adapter isolates concurrent tasks and preserves conversation account affinity', {
  skip: !testApp && 'set WB_CA_TEST_APP to a complete installed codearts2api v0.1.12 app',
  timeout: 30_000,
}, async () => {
  const directory = mkdtempSync(join(tmpdir(), 'wb-ca-adapter-routing-'));
  const app = join(directory, 'app');
  // This scenario covers affinity and rotation semantics, not the upstream
  // per-account window, which has its own test below.
  const previousLimit = process.env.WB_CA_ACCOUNT_WINDOW_LIMIT;
  process.env.WB_CA_ACCOUNT_WINDOW_LIMIT = '1000';
  try {
    // A private copy prevents tests from modifying an installed application.
    cpSync(testApp, app, {recursive: true, verbatimSymlinks: true});
    const patched = patchLibrary(app);
    assert.equal(patched.version, 7);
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
    let refreshCount = 0;
    let authFailures = 0;
    let quotaRemaining = 0;
    const adapter = new CodeArtsAdapter({
      accountPool: pool,
      // The pinned app's CA resolver intentionally passes an empty model ID;
      // startRouting must supply the actual inference model to pool filtering.
      resolveCredential: async () => (await pool.getAvailableAccount('codearts', ''))?.credential,
      refresh: async () => { refreshCount += 1; },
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
        if (mode === 'auth' && post.account === 'codearts-a' && authFailures++ < 2) {
          return Response.json({error_code: 'APIG.0602', error_msg: 'Invalid token'}, {status: 401});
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

    delete rows.find((row) => row.id === 'codearts-a').modelRateLimits;
    mode = 'auth';
    authFailures = 0;
    refreshCount = 0;
    const beforeAuth = posts.length;
    await run('conversation-auth');
    assert.deepEqual(posts.slice(beforeAuth).map((post) => post.account),
      ['codearts-a', 'codearts-a', 'codearts-b'],
    'a second 401 after refresh must rotate to another account');
    assert.equal(refreshCount, 1);
    assert.equal(posts.at(-1).headers.get('Session-Id'),
      posts.at(-2).headers.get('Session-Id'));
    mode = 'success';
    await run('conversation-auth');
    assert.equal(posts.at(-1).account, 'codearts-b',
      'the conversation must remain bound to the account that recovered it');
    assert.equal(active(), 0);
  } finally {
    if (previousLimit === undefined) delete process.env.WB_CA_ACCOUNT_WINDOW_LIMIT;
    else process.env.WB_CA_ACCOUNT_WINDOW_LIMIT = previousLimit;
    rmSync(directory, {recursive: true, force: true});
  }
});

test('a dead refresh token and an upstream 502 move the request to another account', {
  skip: !testApp && 'set WB_CA_TEST_APP to a complete installed codearts2api v0.1.12 app',
  timeout: 30_000,
}, async () => {
  const directory = mkdtempSync(join(tmpdir(), 'wb-ca-credential-failover-'));
  const app = join(directory, 'app');
  try {
    cpSync(testApp, app, {recursive: true, verbatimSymlinks: true});
    patchLibrary(app);
    const load = (name) => import(pathToFileURL(join(app, 'node_modules/dsh-providers-hub/lib', name)).href);
    const [{CodeArtsAdapter}, {AccountPool}, {withRouting}] = await Promise.all([
      load('llm-adapter.js'), load('account-pool.js'), load('wb-account-scope.mjs'),
    ]);
    const rows = ['a', 'b'].map((name) => ({
      id: 'codearts-' + name, provider: 'codearts', enabled: true,
      credentialRef: 'fixture_' + name,
    }));
    const pool = Object.create(AccountPool.prototype);
    pool.readAccounts = () => rows;
    const expired = new Date(Date.now() - 3_600_000).toISOString();
    const validExpiry = new Date(Date.now() + 3_600_000).toISOString();
    pool.ctx = {
      credentials: {resolve: async (ref) => {
        const row = rows.find((entry) => entry.credentialRef === ref);
        const credential = fakeCredential(ref);
        credential.expires_at = row.id === 'codearts-a' ? expired : validExpiry;
        return {value: JSON.stringify(credential)};
      }},
      logger: {info() {}, warn() {}},
    };
    const updates = [];
    pool.updateAccount = async (id, patch) => { updates.push({id, patch}); };
    const identities = new Map();
    for (const row of rows) {
      const credential = await pool.resolveCredentialByRef(row.credentialRef);
      identities.set(credential.access_key_id, row.id);
    }
    const posts = [];
    const deadToken = () => Object.assign(new Error('CodeArts token request failed: 400 '
      + '{"error_code":"STS5.1806","error_msg":"invalid refresh token: '
      + "'the refresh token has been used'\"}"), {name: 'RefreshTokenExpiredError'});
    let mode = 'dead-refresh';
    let failNext = 0;
    const refreshed = [];
    const adapter = new CodeArtsAdapter({
      accountPool: pool,
      resolveCredential: async () => (await pool.getAvailableAccount('codearts', ''))?.credential,
      refresh: async () => {
        const current = await pool.getAvailableAccount('codearts', '');
        refreshed.push(current?.entry.id);
        if (mode === 'dead-refresh' && current?.entry.id === 'codearts-a') throw deadToken();
      },
      fetchImpl: async (url, init) => {
        if (init.method === 'GET') return Response.json({status: 'working', queue_position: 0});
        const headers = new Headers(init.headers);
        const account = identities.get(signingIdentity(headers));
        posts.push({account, body: JSON.parse(init.body)});
        if (mode === 'upstream-502' && failNext-- > 0) {
          return Response.json({error: {code: 'bad_gateway', message: 'fixture 502'}}, {status: 502});
        }
        return success();
      },
    });
    const namespace = hash('fixture-credential-failover');
    const run = (session) => withRouting({
      accounts: ['codearts-a', 'codearts-b'],
      routing: {v: 1, namespace, session: hash(session)},
    }, () => collect(adapter, {
      provider: 'codearts', model: 'routing-fixture', maxTokens: 16, tools: [],
      messages: [{role: 'user', content: [{type: 'text', text: 'fixture prompt'}]}],
      signal: new AbortController().signal,
    }));

    const first = await run('dead-login');
    assert.equal(first.filter((chunk) => chunk.type === 'text-delta').map((chunk) => chunk.text).join(''), 'OK');
    assert.equal(posts.at(-1).account, 'codearts-b',
      'a consumed refresh token must not fail the request with 502');
    assert.deepEqual(refreshed, ['codearts-a']);
    assert.deepEqual(updates, [{id: 'codearts-a', patch: {refreshable: false}}]);

    mode = 'upstream-502';
    failNext = 1;
    await new Promise((resolve) => setTimeout(resolve, 5));
    const before = posts.length;
    const second = await run('gateway-502');
    assert.equal(second.filter((chunk) => chunk.type === 'text-delta').map((chunk) => chunk.text).join(''), 'OK');
    const attempts = posts.slice(before).map((post) => post.account);
    assert.equal(attempts.length, 2,
      'an upstream 502 must retry on the next account instead of surfacing to the client');
    assert.notEqual(attempts[0], attempts[1],
      'the retry after 502 must use a different account');
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});

test('an upstream TM.00001041 limit moves the request to an account with room without the fixed queue sleep', {
  skip: !testApp && 'set WB_CA_TEST_APP to a complete installed codearts2api v0.1.12 app',
  timeout: 30_000,
}, async () => {
  const directory = mkdtempSync(join(tmpdir(), 'wb-ca-queue-failover-'));
  const app = join(directory, 'app');
  try {
    cpSync(testApp, app, {recursive: true, verbatimSymlinks: true});
    assert.equal(patchLibrary(app).version, 7);
    assert.equal(patchLibrary(app).patched, 0, 'the queue rotation patch must remain idempotent');
    const load = (name) => import(pathToFileURL(join(app, 'node_modules/dsh-providers-hub/lib', name)).href);
    const [{CodeArtsAdapter}, {AccountPool}, {withRouting, routingSnapshot}] = await Promise.all([
      load('llm-adapter.js'), load('account-pool.js'), load('wb-account-scope.mjs'),
    ]);
    const rows = ['a', 'b', 'c'].map((name) => ({
      id: 'codearts-' + name, provider: 'codearts', enabled: true, credentialRef: 'fixture_' + name,
    }));
    const pool = Object.create(AccountPool.prototype);
    pool.readAccounts = () => rows;
    pool.ctx = {
      credentials: {resolve: async (ref) => ({value: JSON.stringify(fakeCredential(ref))})},
      logger: {info() {}, warn() {}},
    };
    const identities = new Map();
    for (const row of rows) {
      const credential = await pool.resolveCredentialByRef(row.credentialRef);
      identities.set(credential.access_key_id, row.id);
    }
    const posts = [];
    let full = new Set(['codearts-a']);
    const adapter = new CodeArtsAdapter({
      accountPool: pool,
      resolveCredential: async () => (await pool.getAvailableAccount('codearts', ''))?.credential,
      refresh: async () => {},
      fetchImpl: async (url, init) => {
        if (init.method === 'GET') return Response.json({status: 'working', queue_position: 0});
        const account = identities.get(signingIdentity(new Headers(init.headers)));
        posts.push(account);
        if (full.has(account)) {
          return Response.json({error_code: 'TM.00001041',
            error_msg: '并发会话数已达上限(3个)，请关闭部分会话后重试。'}, {status: 400});
        }
        return success();
      },
    });
    const namespace = hash('fixture-queue-failover');
    const run = (session) => withRouting({
      accounts: null,
      routing: {v: 1, namespace, session: hash(session)},
    }, () => collect(adapter, {
      provider: 'codearts', model: 'routing-fixture', maxTokens: 16, tools: [],
      messages: [{role: 'user', content: [{type: 'text', text: 'fixture prompt'}]}],
      signal: new AbortController().signal,
    }));

    const started = Date.now();
    const chunks = await run('saturated-conversation');
    assert.ok(Date.now() - started < 5_000, 'a saturated account must not cost the 10 s queue interval');
    assert.equal(chunks.filter((chunk) => chunk.type === 'text-delta').map((chunk) => chunk.text).join(''), 'OK');
    assert.deepEqual(posts, ['codearts-a', 'codearts-b']);
    assert.ok(routingSnapshot(pool).saturated['codearts-a'] > Date.now());
    assert.equal(routingSnapshot(pool).window['codearts-a'], undefined,
      'the rejected attempt must not occupy a local window slot');

    posts.length = 0;
    await run('another-conversation');
    assert.deepEqual(posts, ['codearts-c'], 'new work skips the saturated account');
    posts.length = 0;
    await run('saturated-conversation');
    assert.deepEqual(posts, ['codearts-b'], 'the conversation follows the account that admitted it');

    full = new Set(['codearts-b', 'codearts-c']);
    posts.length = 0;
    const second = Date.now();
    await run('saturated-conversation');
    assert.ok(Date.now() - second < 15_000);
    assert.equal(posts.at(-1), 'codearts-a', 'the request ends on the account that frees first');
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});
