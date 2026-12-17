'use client';

import {useCallback, useEffect, useState} from 'react';
import {
  Activity,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronUp,
  Globe,
  Loader2,
  RefreshCw,
  ShieldCheck,
} from 'lucide-react';
import {errText, proxyApi} from '@/lib/api';
import {notify} from '@/lib/toast';
import type {WbGlobalProxyStatus} from '@/lib/types';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

function formatBytes(value?: number): string {
  if (!value || value <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let n = value;
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i += 1;
  }
  return `${n >= 100 ? n.toFixed(0) : n.toFixed(1)} ${units[i]}`;
}

function formatTime(ts?: number): string {
  if (!ts) return '—';
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return String(ts);
  }
}

export function WbGlobalProxyCard({onRoutesChanged}: {onRoutesChanged?: () => void} = {}) {
  const [status, setStatus] = useState<WbGlobalProxyStatus | null>(null);
  const [subUrl, setSubUrl] = useState('');
  const [syncMinutes, setSyncMinutes] = useState('360');
  const [saving, setSaving] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [probing, setProbing] = useState(false);
  const [nodesExpanded, setNodesExpanded] = useState(false);

  const applyStatus = useCallback((next: WbGlobalProxyStatus) => {
    setStatus(next);
    setSubUrl(next.subscription_configured ? next.subscription_url : '');
    setSyncMinutes(String(next.sync_interval_minutes ?? 360));
  }, []);

  const load = useCallback(async () => {
    try {
      applyStatus(await proxyApi.wbGlobal());
    } catch (e) {
      notify.err(errText(e));
    }
  }, [applyStatus]);

  useEffect(() => {
    void load();
  }, [load]);

  async function save(patch: Parameters<typeof proxyApi.saveWbGlobal>[0]) {
    setSaving(true);
    try {
      applyStatus(await proxyApi.saveWbGlobal(patch));
      if ('cn_routes_enabled' in patch || 'cn_routes_mode' in patch || 'subscription_url' in patch) {
        onRoutesChanged?.();
      }
      notify.ok('WB 订阅与出口配置已保存');
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function syncSub() {
    setSyncing(true);
    try {
      const next = await proxyApi.syncWbGlobal(subUrl.trim() || undefined);
      applyStatus(next);
      onRoutesChanged?.();
      notify.ok(`订阅已同步，共 ${next.node_count} 个可用节点`);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSyncing(false);
    }
  }

  async function probeAll() {
    setProbing(true);
    try {
      applyStatus(await proxyApi.probeWbGlobal());
      notify.ok('节点测速完成');
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setProbing(false);
    }
  }

  async function checkFailover() {
    setProbing(true);
    try {
      applyStatus(await proxyApi.checkWbGlobalFailover());
      notify.ok('健康检查完成');
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setProbing(false);
    }
  }

  function toggleRegion(code: string) {
    if (!status) return;
    const current = new Set(status.failover_regions);
    if (current.has(code)) current.delete(code);
    else current.add(code);
    void save({failover_regions: Array.from(current).sort()});
  }

  if (!status) {
    return (
      <div className="rounded-[20px] border border-border/60 bg-card p-5 text-xs text-muted-foreground">
        <Loader2 className="mr-2 inline size-3.5 animate-spin" />
        加载 WB 国际版订阅出口…
      </div>
    );
  }

  const allRegions = status.failover_regions.length === 0;
  const usedBytes = (status.sub_userinfo.upload || 0) + (status.sub_userinfo.download || 0);
  const totalBytes = status.sub_userinfo.total || 0;
  const activeNodeInfo = status.nodes.find((n) => n.name === status.runtime.active_node);

  return (
    <div className="rounded-[20px] border border-border/60 bg-card p-5 space-y-4">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Globe className="size-4 text-primary" />
            <h3 className="text-sm font-semibold">WB 国际版订阅出口（自动故障转移）</h3>
            {status.enabled ? (
              status.runtime.api_reachable ? (
                <Badge variant="default" className="text-[11px]">已启用 · 运行中</Badge>
              ) : (
                <Badge variant="secondary" className="text-[11px]">已启用 · 代理服务未连接</Badge>
              )
            ) : (
              <Badge variant="outline" className="text-[11px]">未启用</Badge>
            )}
            {status.runtime.active_node && (
              <Badge variant="secondary" className="font-mono text-[11px]">
                当前出口：{status.runtime.active_node}
                {activeNodeInfo?.delay_ms != null ? ` (${activeNodeInfo.delay_ms}ms)` : ''}
              </Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">
            启用后，整个 WB 国际版（登录、聊天、搜索、续期、积分与模型目录）统一走订阅出口，不再按单个账号绑定线路；国内版账号保持直连不受影响。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Label htmlFor="wb-global-enabled" className="text-xs text-muted-foreground">启用统一出口</Label>
          <Switch
            id="wb-global-enabled"
            checked={status.enabled}
            disabled={saving || status.node_count === 0}
            onCheckedChange={(checked) => void save({enabled: checked})}
          />
        </div>
      </div>

      {/* Failover banner */}
      {status.runtime.failover_active && (
        <div className="flex items-start gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
          <AlertTriangle className="mt-0.5 size-4 shrink-0" />
          <div className="space-y-0.5">
            <div className="font-medium">
              已自动故障转移：{status.runtime.failover_from} → {status.runtime.failover_to}
            </div>
            {status.runtime.failover_reason && (
              <div className="opacity-90">{status.runtime.failover_reason}</div>
            )}
          </div>
        </div>
      )}

      {status.last_sync_error && (
        <div className="rounded-xl border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          上次同步失败：{status.last_sync_error}
        </div>
      )}

      {/* Subscription URL & Sync */}
      <div className="grid gap-3 md:grid-cols-[1fr_140px_auto]">
        <div className="space-y-1">
          <Label className="text-xs">订阅地址（Clash YAML / V2Ray 订阅）</Label>
          <Input
            value={subUrl}
            onChange={(e) => setSubUrl(e.target.value)}
            placeholder="https://example.com/sub/..."
            className="h-9 font-mono text-xs"
          />
        </div>
        <div className="space-y-1">
          <Label className="text-xs">自动同步间隔</Label>
          <Select value={syncMinutes} onValueChange={(val) => {
            setSyncMinutes(val);
            void save({sync_interval_minutes: Number(val)});
          }}>
            <SelectTrigger aria-label="自动同步间隔" className="h-9 text-xs">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="0">仅手动</SelectItem>
              <SelectItem value="60">每 1 小时</SelectItem>
              <SelectItem value="360">每 6 小时</SelectItem>
              <SelectItem value="720">每 12 小时</SelectItem>
              <SelectItem value="1440">每 24 小时</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="flex items-end gap-2">
          <Button size="sm" className="h-9" disabled={syncing || !subUrl.trim()} onClick={() => void syncSub()}>
            {syncing ? <Loader2 className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
            同步节点
          </Button>
        </div>
      </div>

      {/* Subscription meta */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
        <span>已同步节点：<strong className="text-foreground">{status.node_count}</strong></span>
        <span>故障转移候选池：<strong className="text-foreground">{status.failover_pool_count}</strong></span>
        <span>本地出口：<code className="font-mono">{status.active_egress || `socks5h://127.0.0.1:${status.socks_port}`}</code></span>
        {totalBytes > 0 && (
          <span>订阅流量：{formatBytes(usedBytes)} / {formatBytes(totalBytes)}</span>
        )}
        <span>上次同步：{formatTime(status.last_sync_at)}</span>
      </div>

      {/* Region failover filter */}
      {status.available_regions.length > 0 && (
        <div className="space-y-2 rounded-xl bg-muted/50 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="text-xs font-medium">故障转移地区范围</div>
            <span className="text-[11px] text-muted-foreground">
              {allRegions ? '当前：全部可用地区' : `已选 ${status.failover_regions.length} 个地区（点击可多选或取消）`}
            </span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            <Button
              type="button"
              size="sm"
              variant={allRegions ? 'default' : 'outline'}
              className="h-7 rounded-full px-3 text-xs"
              disabled={saving}
              onClick={() => void save({failover_regions: []})}
            >
              {allRegions && <Check className="mr-1 size-3" />}
              全部地区 ({status.node_count})
            </Button>
            {status.available_regions.map((region) => {
              const active = status.failover_regions.includes(region.code);
              return (
                <Button
                  key={region.code}
                  type="button"
                  size="sm"
                  variant={active ? 'default' : 'outline'}
                  className="h-7 rounded-full px-3 text-xs"
                  disabled={saving}
                  onClick={() => toggleRegion(region.code)}
                >
                  {active && <Check className="mr-1 size-3" />}
                  {region.label} {region.code} ({region.count})
                </Button>
              );
            })}
          </div>
          {status.region_fallback && (
            <div className="text-[11px] text-amber-600 dark:text-amber-400">
              所选地区在当前订阅中无匹配节点，已临时回退到全部地区。
            </div>
          )}
        </div>
      )}

      {/* Mode & Primary node & Failover switches */}
      {status.node_count > 0 && (
        <div className="grid gap-3 md:grid-cols-[200px_1fr_auto]">
          <div className="space-y-1">
            <Label className="text-xs">出口模式</Label>
            <Select
              value={status.mode}
              disabled={saving}
              onValueChange={(val) => {
                const nextMode = val as 'auto' | 'manual';
                const patch: Parameters<typeof proxyApi.saveWbGlobal>[0] = {mode: nextMode};
                if (nextMode === 'manual' && !status.selected_node && status.nodes[0]) {
                  patch.selected_node = status.runtime.active_node || status.nodes[0].name;
                }
                void save(patch);
              }}
            >
              <SelectTrigger aria-label="出口模式" className="h-9 text-xs">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="auto">自动选优（按延迟与健康）</SelectItem>
                <SelectItem value="manual">指定主节点 + 故障转移</SelectItem>
              </SelectContent>
            </Select>
          </div>

          {status.mode === 'manual' ? (
            <div className="space-y-1">
              <Label className="text-xs">主节点</Label>
              <Select
                value={status.selected_node || ''}
                disabled={saving}
                onValueChange={(val) => void save({mode: 'manual', selected_node: val})}
              >
                <SelectTrigger aria-label="主节点" className="h-9 text-xs">
                  <SelectValue placeholder="选择一个主节点" />
                </SelectTrigger>
                <SelectContent>
                  {status.nodes.map((node) => (
                    <SelectItem key={node.name} value={node.name}>
                      [{node.region_label}] {node.name}
                      {node.delay_ms != null ? ` · ${node.delay_ms}ms` : node.alive === false ? ' · 不可达' : ''}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          ) : (
            <div className="flex items-end pb-2 text-xs text-muted-foreground">
              自动在所选地区的健康节点中优先选择低延迟节点，节点异常时自动切换。
            </div>
          )}

          <div className="flex items-end gap-2">
            <Button size="sm" variant="outline" className="h-9 text-xs" disabled={probing} onClick={() => void probeAll()}>
              {probing ? <Loader2 className="mr-1.5 size-3.5 animate-spin" /> : <Activity className="mr-1.5 size-3.5" />}
              全量测速
            </Button>
            <Button size="sm" variant="outline" className="h-9 text-xs" disabled={probing} onClick={() => void checkFailover()}>
              <ShieldCheck className="mr-1.5 size-3.5" />
              故障检测
            </Button>
          </div>
        </div>
      )}

      {/* Failover options */}
      {status.node_count > 0 && status.mode === 'manual' && (
        <div className="flex flex-wrap items-center gap-6 text-xs">
          <label className="flex items-center gap-2">
            <Switch
              aria-label="主节点连续失败时自动切换备用节点"
              checked={status.failover_enabled}
              disabled={saving}
              onCheckedChange={(checked) => void save({failover_enabled: checked})}
            />
            <span>主节点连续失败时自动切换备用节点</span>
          </label>
          <label className="flex items-center gap-2">
            <Switch
              aria-label="主节点恢复后自动切回"
              checked={status.auto_failback}
              disabled={saving || !status.failover_enabled}
              onCheckedChange={(checked) => void save({auto_failback: checked})}
            />
            <span>主节点恢复后自动切回</span>
          </label>
        </div>
      )}

      {/* CN routes generation from subscription */}
      <div className="space-y-2.5 rounded-xl bg-muted/50 p-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-0.5">
            <div className="text-xs font-medium">同步生成国内版可选代理线路</div>
            <div className="text-[11px] text-muted-foreground">
              开启后将订阅节点映射为本地 SOCKS5 线路写入下方「代理线路表」（前缀 <code className="font-mono">sub-</code>），国内版添加账号或整域批绑时可直接选用。
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2.5">
            <Select
              value={status.cn_routes_mode || 'regions'}
              disabled={saving}
              onValueChange={(val) =>
                void save({cn_routes_mode: val as 'regions' | 'nodes' | 'both'})
              }
            >
              <SelectTrigger aria-label="国内版线路生成方式" className="h-8 w-[220px] bg-background text-xs">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="regions">按地区自动容灾（sub-auto / sub-hk…）</SelectItem>
                <SelectItem value="nodes">逐节点生成独立线路</SelectItem>
                <SelectItem value="both">地区容灾 + 逐节点全部生成</SelectItem>
              </SelectContent>
            </Select>
            <Switch
              aria-label="生成国内版可选代理线路"
              checked={status.cn_routes_enabled}
              disabled={saving}
              onCheckedChange={(checked) => void save({cn_routes_enabled: checked})}
            />
          </div>
        </div>
        {status.cn_routes_enabled && (
          status.cn_routes.length > 0 ? (
            <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
              {status.cn_routes.slice(0, 14).map((r) => (
                <Badge key={r.name} variant="secondary" className="font-mono text-[10px]" title={`${r.label} (127.0.0.1:${r.port})`}>
                  {r.name} · {r.region === 'ALL' ? `${r.node_count}节点` : r.label}
                </Badge>
              ))}
              {status.cn_routes.length > 14 && (
                <span className="text-muted-foreground">等共 {status.cn_routes.length} 条</span>
              )}
            </div>
          ) : (
            <div className="text-[11px] text-muted-foreground">
              {status.node_count === 0 ? '请先在上方填写并同步订阅节点。' : '保存后将写入可用线路。'}
            </div>
          )
        )}
      </div>

      {/* Node list */}
      {status.node_count > 0 && (
        <div className="border-t border-border/50 pt-2">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs text-muted-foreground"
            onClick={() => setNodesExpanded((v) => !v)}
          >
            {nodesExpanded ? <ChevronUp className="mr-1 size-3.5" /> : <ChevronDown className="mr-1 size-3.5" />}
            {nodesExpanded ? '收起节点列表' : `展开全部 ${status.node_count} 个订阅节点`}
          </Button>
          {nodesExpanded && (
            <div className="mt-2 max-h-72 overflow-y-auto rounded-xl border border-border/50">
              <div className="divide-y divide-border/40 text-xs">
                {status.nodes.map((node) => {
                  const isActive = status.runtime.active_node === node.name;
                  return (
                    <div key={node.name} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                      <div className="flex flex-wrap items-center gap-2 min-w-0">
                        <Badge variant="outline" className="text-[10px]">{node.region_label}</Badge>
                        <span className="truncate font-medium">{node.name}</span>
                        <span className="text-[10px] uppercase text-muted-foreground">{node.type}</span>
                        {node.in_failover_pool && (
                          <Badge variant="secondary" className="text-[10px]">故障转移池</Badge>
                        )}
                        {isActive && (
                          <Badge variant="default" className="text-[10px]">当前生效</Badge>
                        )}
                      </div>
                      <div className="flex items-center gap-2">
                        {node.delay_ms != null ? (
                          <span className="font-mono text-[11px] text-emerald-600 dark:text-emerald-400">
                            {node.delay_ms}ms
                          </span>
                        ) : node.alive === false ? (
                          <span className="text-[11px] text-destructive">不可达</span>
                        ) : (
                          <span className="text-[11px] text-muted-foreground">未测</span>
                        )}
                        <Button
                          type="button"
                          size="sm"
                          variant={status.mode === 'manual' && status.selected_node === node.name ? 'default' : 'ghost'}
                          className="h-6 px-2 text-[11px]"
                          disabled={saving}
                          onClick={() => void save({mode: 'manual', selected_node: node.name})}
                        >
                          选为主节点
                        </Button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
