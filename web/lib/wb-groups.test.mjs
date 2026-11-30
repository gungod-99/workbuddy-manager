import assert from 'node:assert/strict';
import {test} from 'node:test';
import {isDefaultWbRuntime, matchesWbGroup, runWbAccountBatch} from './wb-groups.ts';

const upstreams = [
  {id: null, is_default: true, platform: 'wb', base_url: 'http://127.0.0.1:7863'},
  {id: 77, is_default: false, platform: 'wb', base_url: 'http://127.0.0.1:7863/'},
  {id: 78, is_default: false, platform: 'wb', base_url: 'http://127.0.0.1:7865'},
  {id: 79, is_default: false, platform: 'ca', base_url: 'http://127.0.0.1:7863'},
];

test('logical groups apply only to the default WB runtime and verified aliases', () => {
  assert.equal(isDefaultWbRuntime(null, []), true);
  assert.equal(isDefaultWbRuntime(77, upstreams), true);
  assert.equal(isDefaultWbRuntime(78, upstreams), false);
  assert.equal(isDefaultWbRuntime(79, upstreams), false);
  assert.equal(isDefaultWbRuntime(123, upstreams), false);
  assert.equal(isDefaultWbRuntime(77, []), false);
});

test('group filtering distinguishes all, ungrouped, and exact group IDs', () => {
  const accounts = [{uid: 'a', wb_group_id: null}, {uid: 'b', wb_group_id: 77},
    {uid: 'c', wb_group_id: 2}, {uid: 'd'}];
  const selected = (filter) => accounts.filter((account) => matchesWbGroup(account, filter)).map((account) => account.uid);
  assert.deepEqual(selected('all'), ['a', 'b', 'c', 'd']);
  assert.deepEqual(selected('ungrouped'), ['a', 'd']);
  assert.deepEqual(selected('77'), ['b']);
  assert.deepEqual(selected('99'), []);
});

test('a filtered batch never adds accounts when its source is changed during IO', async () => {
  const first = {uid: 'group-a'}, second = {uid: 'group-b'}, other = {uid: 'outside'};
  const targets = [first, second], received = [];
  let release;
  const gate = new Promise((resolve) => {release = resolve;});
  const pending = runWbAccountBatch(targets, async (account) => {received.push(account.uid); await gate; return {ok: true};});
  targets.splice(0, targets.length, other);
  release();
  const results = await pending;
  assert.deepEqual(received.sort(), ['group-a', 'group-b']);
  assert.equal(results.length, 2);
  assert.ok(results.every((result) => result.ok));
});

test('batch concurrency is bounded and an account failure does not skip later targets', async () => {
  const targets = Array.from({length: 8}, (_, id) => ({uid: String(id)}));
  let active = 0, peak = 0;
  const seen = [];
  const results = await runWbAccountBatch(targets, async (account) => {
    seen.push(account.uid); active++; peak = Math.max(peak, active);
    await new Promise((resolve) => setImmediate(resolve));
    active--;
    if (account.uid === '2') throw new Error('fixture account failure');
    return {ok: account.uid !== '5'};
  });
  assert.equal(peak, 3);
  assert.equal(active, 0);
  assert.equal(new Set(seen).size, 8);
  assert.equal(results.filter((result) => !result.ok).length, 1);
  assert.equal(results.filter((result) => result.ok && result.value.ok).length, 6);
});

test('an empty group sends no account operation', async () => {
  assert.deepEqual(await runWbAccountBatch([], () => {throw new Error('must not run');}), []);
});
