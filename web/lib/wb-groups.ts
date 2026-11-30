import type {Account, UpstreamEndpoint} from './types';

export type WorkBuddyGroupFilter = 'all' | 'ungrouped' | `${number}`;

const address = (value: string) => value.trim().replace(/\/+$/, '');

export function isDefaultWbRuntime(id: number | null | undefined, upstreams: readonly UpstreamEndpoint[]): boolean {
  if (id == null) return true;
  const current = upstreams.find((item) => item.id === id);
  const runtime = upstreams.find((item) => item.is_default && (item.platform || 'wb') === 'wb');
  return !!current && (current.platform || 'wb') === 'wb' && !!runtime
    && address(current.base_url) !== '' && address(current.base_url) === address(runtime.base_url);
}

export function matchesWbGroup(account: Pick<Account, 'wb_group_id'>, filter: WorkBuddyGroupFilter): boolean {
  return filter === 'all' || (filter === 'ungrouped' ? account.wb_group_id == null
    : account.wb_group_id === Number(filter));
}

// Take the target snapshot before starting IO. A user changing the filter while
// an action is pending must not add accounts to an already confirmed operation.
export async function runWbAccountBatch<T, R>(accounts: readonly T[], action: (account: T) => Promise<R>) {
  const targets = [...accounts];
  const results: ({ok: true; account: T; value: R} | {ok: false; account: T; error: unknown})[] = [];
  let next = 0;
  await Promise.all(Array.from({length: Math.min(3, targets.length)}, async () => {
    while (next < targets.length) {
      const account = targets[next++];
      try {results.push({ok: true, account, value: await action(account)});}
      catch (error) {results.push({ok: false, account, error});}
    }
  }));
  return results;
}
