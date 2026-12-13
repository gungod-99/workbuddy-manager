import {copyFileSync, existsSync, readFileSync, realpathSync, renameSync, statSync, writeFileSync} from 'node:fs';
import {dirname, isAbsolute, join, relative, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

export const hubRevision = 'a1bd1124d6a16ef50aa8a3b2ad99e39330beb215';

function write(path, content) {
  const temp = path + '.wb-new';
  writeFileSync(temp, content, {mode: existsSync(path) ? statSync(path).mode & 0o777 : 0o644});
  renameSync(temp, path);
}

function replaceOnce(source, before, after, label) {
  // Compiled dependencies are normally LF, but source archives and local
  // rebuilds can preserve CRLF. Match and write with the file's existing line
  // ending instead of treating the same code as a changed contract.
  const eol = source.includes('\r\n') ? '\r\n' : '\n';
  const targetBefore = before.replaceAll('\n', eol);
  const targetAfter = after.replaceAll('\n', eol);
  if (source.includes(targetAfter)) {
    if (source.split(targetAfter).length !== 2) throw new Error('Existing CA ' + label + ' patch is inconsistent');
    return source;
  }
  if (source.split(targetBefore).length !== 2) throw new Error('CA ' + label + ' contract changed');
  return source.replace(targetBefore, targetAfter);
}

function importOnce(source, statement) {
  const actual = statement.replaceAll('\n', source.includes('\r\n') ? '\r\n' : '\n');
  if (source.includes(actual)) {
    if (source.split(actual).length !== 2) throw new Error('Duplicate CA patch import');
    return source;
  }
  return actual + source;
}

export function patchLibrary(app) {
  app = realpathSync(app);
  const metadata = JSON.parse(readFileSync(join(app, 'package.json'), 'utf8'));
  if (!metadata.dependencies?.['dsh-providers-hub']?.endsWith('#' + hubRevision)) {
    throw new Error('Unsupported codearts2api dependency; expected the pinned v0.1.12 release');
  }
  const library = realpathSync(join(app, 'node_modules/dsh-providers-hub/lib'));
  const rel = relative(app, library);
  if (rel.startsWith('..') || isAbsolute(rel)) throw new Error('CodeArts dependency escaped its application directory');
  const targets = [
    {path: join(library, 'openai-gateway/server.js'), transform(original) {
      let result = replaceOnce(original, 'createServer(requestHandler)', 'createServer(wbScopeHandler(requestHandler))', 'gateway scope');
      result = importOnce(result, "import {scopeHandler as wbScopeHandler} from '../wb-account-scope.mjs';\n");
      const marker = '        wbStartSseKeepalive(response);';
      if (result.includes(marker)) {
        if (result.split(marker).length !== 2) throw new Error('Existing CA SSE patch is inconsistent');
      } else {
        const pattern = /(const writeSseHead = \(response\) => \{\s*response\.writeHead\(200, \{[\s\S]*?\}\);)(\s*\};)/g;
        if ([...result.matchAll(pattern)].length !== 1) throw new Error('CA SSE header contract changed');
        result = result.replace(pattern, '$1\n' + marker + '$2');
      }
      return importOnce(result, "import {startSseKeepalive as wbStartSseKeepalive} from '../wb-sse-keepalive.mjs';\n");
    }},
    {path: join(library, 'openai-gateway/messages.js'), transform(original) {
      let result = replaceOnce(original,
        "    if (provider === 'codearts' && model !== undefined) {\n"
        + "        return isThinkingOffEffort(value) ? 'off' : 'on';\n"
        + "    }",
        "    if (provider === 'codearts' && model !== undefined && isThinkingOffEffort(value))\n"
        + "        return 'off';\n"
        + "    // Non-off CodeArts efforts continue through the declared-model ladder below.\n"
        + "    // The adapter's internal off/on switch is a wire concern, not an OpenAI-level\n"
        + "    // collapse of every supported model effort to on.",
        'CodeArts reasoning ladder');
      result = replaceOnce(result,
        "        const content = text.length > 0 ? [{ type: 'text', text }] : [];",
        "        const content = text.length > 0 ? [{ type: 'text', text }] : [];\n"
        + "        if (provider === 'codearts' && (typeof value.reasoning_content === 'string'\n"
        + "            || typeof value.reasoning === 'string')) {\n"
        + "            const reasoning = typeof value.reasoning_content === 'string'\n"
        + "                ? value.reasoning_content : value.reasoning;\n"
        + "            if (reasoning.length > 0)\n"
        + "                content.unshift({ type: 'reasoning', text: reasoning });\n"
        + "        }",
        'CodeArts assistant reasoning history');
      result = replaceOnce(result,
        "        if (provider === 'codearts' && (typeof value.reasoning_content === 'string'\n"
        + "            || typeof value.reasoning === 'string')) {\n"
        + "            const reasoning = typeof value.reasoning_content === 'string'\n"
        + "                ? value.reasoning_content : value.reasoning;\n"
        + "            if (reasoning.length > 0)\n"
        + "                content.unshift({ type: 'reasoning', text: reasoning });\n"
        + "        }",
        "        if (provider === 'codearts' && (typeof value.reasoning_content === 'string'\n"
        + "            || typeof value.reasoning === 'string')) {\n"
        + "            const reasoning = typeof value.reasoning_content === 'string'\n"
        + "                ? value.reasoning_content : value.reasoning;\n"
        + "            if (reasoning.length > 0)\n"
        + "                content.unshift({ type: 'reasoning', text: reasoning });\n"
        + "        }\n"
        + "        if (provider === 'codearts' && content.length === 0\n"
        + "            && value.tool_calls === undefined)\n"
        + "            return undefined;",
        'CodeArts empty assistant history');
      return result;
    }},
    {path: join(library, 'account-pool.js'), transform(original) {
      let result = original;
      if (result.includes('.filter(wbScopeAllows)')) {
        if (result.split('.filter(wbScopeAllows)').length !== 2) throw new Error('Existing CA account scope patch is inconsistent');
      } else {
        const pattern = /(candidateAccounts\(provider, modelId, excludeAccountIds\)\s*\{\s*return this\.readAccounts\(\))/g;
        if ([...result.matchAll(pattern)].length !== 1) throw new Error('CA account candidate contract changed');
        result = result.replace(pattern, '$1\n            .filter(wbScopeAllows)');
      }
      result = replaceOnce(result,
        '    rotationStartId) {\n        const candidates = this.candidateAccounts(provider, modelId, excludeAccountIds);',
        '    rotationStartId) {\n        const wbRouted = wbPickRoutingAccount(this, provider, modelId, excludeAccountIds);\n        if (wbRouted !== undefined) return await wbRouted;\n        const candidates = this.candidateAccounts(provider, modelId, excludeAccountIds);', 'account routing');
      result = importOnce(result, "import {pickRoutingAccount as wbPickRoutingAccount} from './wb-account-scope.mjs';\n");
      return importOnce(result, "import {scopeAllows as wbScopeAllows} from './wb-account-scope.mjs';\n");
    }},
    {path: join(library, 'llm-adapter.js'), transform(original) {
      let result = original;
      const identityMarker = '        const wbIds = wbRoutingIds(this.chatId, this.sessionId);';
      if (!result.includes(identityMarker)) {
        result = replaceOnce(result,
          '    async *stream(options) {\n        let credential',
          '    async *stream(options) {\n        wbStartRouting(options.model);\n        const wbIds = wbRoutingIds(this.chatId, this.sessionId);\n        let credential',
          'adapter request identities');
      }
      result = replaceOnce(result,
        '        let credential = await this.options.resolveCredential(options.model, options.sessionId);\n'
        + '        if (credential === undefined || Date.parse(credential.expires_at) <= Date.now()) {\n'
        + '            await this.options.refresh();\n'
        + '            credential = await this.options.resolveCredential(options.model, options.sessionId);\n'
        + '        }\n'
        + '        if (credential === undefined || !credential.access_key_id || !credential.secret_access_key || !credential.security_token) {\n'
        + "            throw new LlmError('codearts: no usable credential; log in first', 'MISSING_CREDENTIAL');\n"
        + '        }\n',
        '        let credential;\n'
        + '        try {\n'
        + '            credential = await wbAcquireCredential(this.options, options.model, options.sessionId, wbDeferRoutingAccount);\n'
        + '        }\n'
        + '        catch (error) {\n'
        + "            throw new LlmError(error?.message || 'codearts: no usable credential; log in first', 'MISSING_CREDENTIAL');\n"
        + '        }\n'
        + '        if (credential === undefined || !credential.access_key_id || !credential.secret_access_key || !credential.security_token) {\n'
        + "            throw new LlmError('codearts: no usable credential; log in first', 'MISSING_CREDENTIAL');\n"
        + '        }\n',
        'adapter credential failover');
      result = replaceOnce(result,
        '        const rateLimitTried = new Set();\n',
        '        const rateLimitTried = new Set();\n'
        + '        let wbServerRetryCount = 0;\n'
        + '        const wbServerCooldownMs = 30_000;\n',
        'adapter server retry counter');
      result = replaceOnce(result,
        '                        const code = httpErrorCode(response.status, errorText);\n'
        + '                        throw new LlmError(`codearts: model request failed with HTTP ${response.status}`, code, { status: response.status });',
        '                        const code = httpErrorCode(response.status, errorText);\n'
        + '                        // A gateway 502/503/504 is frequently account-specific. Retrying the\n'
        + '                        // same credential turns one bad account into a retry storm, so move\n'
        + '                        // the request to the next candidate before surfacing the failure.\n'
        + '                        if (this.options.accountPool && currentAccountId\n'
        + '                            && response.status >= 500 && wbServerRetryCount < 2) {\n'
        + '                            wbServerRetryCount += 1;\n'
        + '                            wbDeferRoutingAccount(this.options.accountPool, currentAccountId, wbServerCooldownMs);\n'
        + '                            rateLimitTried.add(currentAccountId);\n'
        + '                            const wbNext = await this.options.accountPool.getAvailableAccount('
        + "'codearts', options.model, rateLimitTried);\n"
        + '                            if (wbNext && !rateLimitTried.has(wbNext.entry.id)) {\n'
        + '                                rateLimitTried.add(wbNext.entry.id);\n'
        + '                                credential = wbNext.credential;\n'
        + '                                currentAccountId = wbNext.entry.id;\n'
        + '                                authRefreshed = false;\n'
        + '                                continue;\n'
        + '                            }\n'
        + '                        }\n'
        + '                        throw new LlmError(`codearts: model request failed with HTTP ${response.status}`, code, { status: response.status });',
        'adapter server account rotation');
      result = replaceOnce(result, '            prompt_cache_key: this.sessionId,',
        '            prompt_cache_key: wbIds.cacheKey,', 'adapter cache identity');
      result = replaceOnce(result, "            headers.set('Chat-Id', this.chatId);",
        "            headers.set('Chat-Id', wbIds.chatId);", 'adapter chat identity');
      result = replaceOnce(result, "            headers.set('Session-Id', this.sessionId);",
        "            headers.set('Session-Id', wbIds.sessionId);", 'adapter task identity');
      result = replaceOnce(result,
        '    async queryQueueStatus(credential, model, signal) {\n        const url = `${QUEUE_STATUS_BASE}?model=${encodeURIComponent(model)}&task_id=${encodeURIComponent(this.sessionId)}`;',
        '    async queryQueueStatus(credential, model, signal) {\n        const wbIds = wbRoutingIds(this.chatId, this.sessionId);\n        const url = `${QUEUE_STATUS_BASE}?model=${encodeURIComponent(model)}&task_id=${encodeURIComponent(wbIds.sessionId)}`;', 'adapter queue identity');
      result = replaceOnce(result,
        '                if (isAuthError(response.status, errorText) && !authRefreshed) {\n'
        + '                    authRefreshed = true;\n'
        + '                    await this.options.refresh();\n'
        + '                    credential = await this.options.resolveCredential(options.model, options.sessionId);\n'
        + '                    if (credential === undefined || !credential.access_key_id || !credential.secret_access_key || !credential.security_token) {\n'
        + "                        throw new LlmError('codearts: credential missing after refresh; log in again', 'MISSING_CREDENTIAL');\n"
        + '                    }\n'
        + '                    continue;\n'
        + '                }\n',
        '                if (isAuthError(response.status, errorText) && !authRefreshed) {\n'
        + '                    authRefreshed = true;\n'
        + '                    await this.options.refresh();\n'
        + '                    credential = await this.options.resolveCredential(options.model, options.sessionId);\n'
        + '                    if (credential === undefined || !credential.access_key_id || !credential.secret_access_key || !credential.security_token) {\n'
        + "                        throw new LlmError('codearts: credential missing after refresh; log in again', 'MISSING_CREDENTIAL');\n"
        + '                    }\n'
        + '                    continue;\n'
        + '                }\n'
        + '                if (isAuthError(response.status, errorText) && authRefreshed) {\n'
        + '                    if (this.options.accountPool && currentAccountId)\n'
        + '                        wbDeferRoutingAccount(this.options.accountPool, currentAccountId);\n'
        + '                    if (this.options.accountPool) {\n'
        + '                        const next = await this.options.accountPool.getAvailableAccount('
        + "'codearts', options.model, rateLimitTried);\n"
        + '                        if (next && !rateLimitTried.has(next.entry.id)) {\n'
        + '                            rateLimitTried.add(next.entry.id);\n'
        + '                            credential = next.credential;\n'
        + '                            currentAccountId = next.entry.id;\n'
        + '                            authRefreshed = false;\n'
        + '                            continue;\n'
        + '                        }\n'
        + '                    }\n'
        + "                    throw new LlmError('codearts: all available accounts failed authentication after credential refresh', 'AUTH', { status: response.status });\n"
        + '                }\n',
        'adapter auth account rotation');
      result = replaceOnce(result,
        '        let queueAttempts = 0;\n',
        '        let queueAttempts = 0;\n'
        + '        let wbQueueSwitches = 0;\n',
        'adapter queue switch counter');
      result = replaceOnce(result,
        '            queueAttempts += 1;\n'
        + '            if (queueAttempts > QUEUE_MAX_ATTEMPTS) {\n'
        + "                throw new LlmError('codearts: queue wait timed out after 30 minutes', 'QUEUE');\n"
        + '            }\n'
        + '            if (options.signal?.aborted)\n'
        + "                throw new LlmError('codearts: request aborted while waiting in queue', 'QUEUE');\n"
        + '            const status = await this.queryQueueStatus(credential, options.model, options.signal);\n'
        + "            if (status?.status === 'error' || status?.status === 'queue_full') {\n"
        + "                throw new LlmError(`codearts: ${status.message || `queue status: ${status.status}`}`, 'QUEUE');\n"
        + '            }\n'
        + '            await delay(QUEUE_RETRY_DELAY_MS, options.signal);\n',
        '            // TM.00001041: this account already admitted its three requests for the\n'
        + '            // current upstream window. Another account usually has room and the\n'
        + '            // prompt cache is shared across accounts, so move now instead of\n'
        + '            // sleeping a fixed interval on the saturated account.\n'
        + '            let wbQueueDelayMs = QUEUE_RETRY_DELAY_MS;\n'
        + '            if (this.options.accountPool && currentAccountId && wbQueueSwitches < 48) {\n'
        + '                if (options.signal?.aborted)\n'
        + "                    throw new LlmError('codearts: request aborted while waiting in queue', 'QUEUE');\n"
        + '                wbQueueSwitches += 1;\n'
        + '                wbMarkRoutingAccountSaturated(this.options.accountPool, currentAccountId);\n'
        + "                const wbNext = await this.options.accountPool.getAvailableAccount('codearts', options.model, new Set());\n"
        + '                if (wbNext?.credential) {\n'
        + '                    const wbWaitMs = wbRoutingWaitMs(this.options.accountPool, wbNext.entry.id);\n'
        + '                    if (wbNext.entry.id !== currentAccountId) {\n'
        + '                        credential = wbNext.credential;\n'
        + '                        currentAccountId = wbNext.entry.id;\n'
        + '                        rateLimitTried.add(currentAccountId);\n'
        + '                        authRefreshed = false;\n'
        + '                        if (wbWaitMs === 0)\n'
        + '                            continue;\n'
        + '                    }\n'
        + '                    wbQueueDelayMs = Math.min(QUEUE_RETRY_DELAY_MS, Math.max(1_000, wbWaitMs));\n'
        + '                }\n'
        + '            }\n'
        + '            queueAttempts += 1;\n'
        + '            if (queueAttempts > QUEUE_MAX_ATTEMPTS) {\n'
        + "                throw new LlmError('codearts: queue wait timed out after 30 minutes', 'QUEUE');\n"
        + '            }\n'
        + '            if (options.signal?.aborted)\n'
        + "                throw new LlmError('codearts: request aborted while waiting in queue', 'QUEUE');\n"
        + '            const status = await this.queryQueueStatus(credential, options.model, options.signal);\n'
        + "            if (status?.status === 'error' || status?.status === 'queue_full') {\n"
        + "                throw new LlmError(`codearts: ${status.message || `queue status: ${status.status}`}`, 'QUEUE');\n"
        + '            }\n'
        + '            await delay(wbQueueDelayMs, options.signal);\n',
        'adapter queue account rotation');
      const oldImport = "import {routingIds as wbRoutingIds, startRouting as wbStartRouting} from './wb-account-scope.mjs';\n";
      const newImport = "import {deferRoutingAccount as wbDeferRoutingAccount, routingIds as wbRoutingIds, startRouting as wbStartRouting} from './wb-account-scope.mjs';\n";
      if (result.includes(oldImport)) result = replaceOnce(result, oldImport, newImport, 'adapter routing import');
      result = importOnce(result, newImport);
      result = importOnce(result,
        "import {markRoutingAccountSaturated as wbMarkRoutingAccountSaturated, routingWaitMs as wbRoutingWaitMs} from './wb-account-scope.mjs';\n");
      return importOnce(result,
        "import {acquireCodeArtsCredential as wbAcquireCredential} from './wb-ca-credential.mjs';\n");
    }},
    {path: join(app, 'dist-server/modules/gateway/gateway.controller.js'), transform(original) {
      let result = replaceOnce(original, '        let upstream;\n        try {',
        '        const wbLifecycle = wbProxyRequestLifecycle(request, response, upstreamTimeoutMs ?? 600_000);\n        let upstream;\n        try {', 'proxy lifecycle');
      result = replaceOnce(result, 'signal: AbortSignal.timeout(upstreamTimeoutMs ?? 600_000),', 'signal: wbLifecycle.signal,', 'proxy signal');
      result = replaceOnce(result,
        '            logger?.warn?.(`[proxy] 网关不可达（${target.host}:${target.port}）：${String(error)}`);',
        '            if (wbLifecycle.clientDisconnected()) {\n                wbLifecycle.cleanup();\n                return;\n            }\n            wbLifecycle.cleanup();\n            logger?.warn?.(`[proxy] 网关请求失败（${target.host}:${target.port}）：${wbProxyFailureDetail(error)} after ${Date.now() - startedAt}ms`);',
        'proxy error detail');
      return importOnce(result, "import {proxyRequestLifecycle as wbProxyRequestLifecycle, proxyFailureDetail as wbProxyFailureDetail} from './wb-proxy-lifecycle.mjs';\n");
    }},
  ];
  const staged = targets.map((target) => {
    const actual = realpathSync(target.path);
    const targetRel = relative(app, actual);
    if (targetRel.startsWith('..') || isAbsolute(targetRel)) throw new Error('CA patch target escaped its application directory');
    target.path = actual;
    const original = readFileSync(target.path, 'utf8');
    return {...target, original, result: target.transform(original)};
  });
  const here = dirname(fileURLToPath(import.meta.url));
  const helpers = [
    [join(library, 'wb-account-scope.mjs'), readFileSync(join(here, 'account-scope.mjs'))],
    [join(library, 'wb-ca-credential.mjs'), readFileSync(join(here, 'credential-failover.mjs'))],
    [join(library, 'wb-sse-keepalive.mjs'), readFileSync(join(here, 'sse-keepalive.mjs'))],
    [join(app, 'dist-server/modules/gateway/wb-proxy-lifecycle.mjs'), readFileSync(join(here, 'proxy-lifecycle.mjs'))],
  ];
  for (const target of staged) {
    if (target.result !== target.original && !existsSync(target.path + '.wb-original')) copyFileSync(target.path, target.path + '.wb-original');
  }
  for (const [path, content] of helpers) write(path, content);
  for (const target of staged) if (target.result !== target.original) write(target.path, target.result);
  return {version: 7, patched: staged.filter((target) => target.result !== target.original).length, library};
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const result = patchLibrary(process.argv[2] || '/app');
  console.log(JSON.stringify(result));
}
