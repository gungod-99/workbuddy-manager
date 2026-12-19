"""Tests for WB international unified subscription egress & region-aware failover."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from server import config, db
from server.services import wb_global_proxy as svc


SAMPLE_CLASH_YAML = """
proxies:
  - name: "🇭🇰HK-CoreNet"
    type: vless
    server: hk1.example.com
    port: 443
    uuid: 11111111-1111-1111-1111-111111111111
    tls: true
    flow: xtls-rprx-vision
    servername: www.cloudflare.com
    client-fingerprint: edge
    reality-opts:
      public-key: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
      short-id: "abcd"
  - name: "🇯🇵JP-Bitsflow"
    type: vless
    server: jp1.example.com
    port: 443
    uuid: 22222222-2222-2222-2222-222222222222
    tls: true
    network: ws
    servername: ws.example.com
    client-fingerprint: chrome
    ws-opts:
      path: /ws
      headers:
        Host: ws.example.com
  - name: "🇸🇬SG-AWS-Muzi"
    type: vless
    server: sg1.example.com
    port: 443
    uuid: 33333333-3333-3333-3333-333333333333
    tls: true
    flow: xtls-rprx-vision
    servername: www.microsoft.com
    reality-opts:
      public-key: BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB
      short-id: "1234"
  - name: "🇺🇸US2-PPFGlobal-yi"
    type: hysteria2
    server: us2.example.com
    port: 8443
    password: secret-password
    sni: us2.example.com
    skip-cert-verify: true
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    upstream_cfg = tmp_path / 'config.json'
    upstream_cfg.write_text(json.dumps({
        'listen': '127.0.0.1:7863',
        'global': {'enabled': True, 'chat_base': '', 'billing_base': ''},
        'proxies': {'HK-Old': 'socks5h://127.0.0.1:17890'},
    }), encoding='utf-8')
    if db._conn is not None:
        db._conn.close()
    db._conn = None
    monkeypatch.setattr(config, 'DATA_DIR', data_dir)
    monkeypatch.setattr(config, 'DB_PATH', data_dir / 'manager.db')
    monkeypatch.setattr(config, 'UPSTREAM_CONFIG', upstream_cfg)
    db.connect()
    svc._runtime['delays'] = {}
    svc._clear_failover()
    svc._runtime['active_node'] = ''
    svc._runtime['auto_now'] = ''
    svc._runtime['api_reachable'] = False
    yield {'data_dir': data_dir, 'upstream_cfg': upstream_cfg}
    if db._conn is not None:
        db._conn.close()
    db._conn = None


def test_region_classification_and_singbox_conversion():
    nodes = svc.parse_subscription_payload(SAMPLE_CLASH_YAML)
    assert len(nodes) == 4
    regions = [svc.classify_region(n['name'])[0] for n in nodes]
    assert regions == ['HK', 'JP', 'SG', 'US']

    pool_all, fb_all = svc.failover_candidates(nodes, [])
    assert len(pool_all) == 4 and fb_all is False

    pool_asia, fb_asia = svc.failover_candidates(nodes, ['HK', 'SG'])
    assert pool_asia == ['🇭🇰HK-CoreNet', '🇸🇬SG-AWS-Muzi']
    assert fb_asia is False

    pool_missing, fb_missing = svc.failover_candidates(nodes, ['DE'])
    assert len(pool_missing) == 4 and fb_missing is True

    sb = svc.build_singbox_config({
        **svc._default_state(),
        'nodes': nodes,
        'mode': 'manual',
        'selected_node': '🇭🇰HK-CoreNet',
        'failover_regions': ['HK', 'SG'],
    })
    sel = next(o for o in sb['outbounds'] if o['tag'] == svc.SELECTOR_TAG)
    auto = next(o for o in sb['outbounds'] if o['tag'] == svc.AUTO_TAG)
    assert sel['default'] == '🇭🇰HK-CoreNet'
    assert auto['outbounds'] == ['🇭🇰HK-CoreNet', '🇸🇬SG-AWS-Muzi']
    hy2 = next(o for o in sb['outbounds'] if o['tag'] == '🇺🇸US2-PPFGlobal-yi')
    assert hy2['type'] == 'hysteria2' and hy2['tls']['insecure'] is True


def test_global_realm_proxy_overrides_per_account_route_and_keeps_cn_direct(env):
    svc.sync_upstream_global_proxy(True, 17892)
    assert config.wb_global_proxy_url() == 'socks5h://127.0.0.1:17892'

    # Global accounts ignore per-account binding (including missing routes or __direct__)
    for acct in (
        {'realm': 'global'},
        {'realm': 'global', 'proxy': 'HK-Old'},
        {'realm': 'global', 'proxy': 'deleted-route'},
        {'realm': 'global', 'proxy': '__direct__'},
        {'domain': 'www.workbuddy.ai'},
    ):
        assert config.resolve_account_proxy(acct) == 'socks5h://127.0.0.1:17892'

    # CN accounts remain completely unaffected
    assert config.resolve_account_proxy({'realm': 'cn'}) is None
    assert config.resolve_account_proxy({'realm': 'cn', 'proxy': '__direct__'}) == ''
    assert config.resolve_account_proxy({'realm': 'cn', 'proxy': 'HK-Old'}) == 'socks5h://127.0.0.1:17890'

    # Turning off clears global.proxy cleanly without touching other keys
    svc.sync_upstream_global_proxy(False, 17892)
    assert config.wb_global_proxy_url() == ''
    saved = json.loads(env['upstream_cfg'].read_text(encoding='utf-8'))
    assert saved['listen'] == '127.0.0.1:7863'
    assert saved['proxies']['HK-Old'] == 'socks5h://127.0.0.1:17890'


def test_manual_mode_failover_respects_selected_regions_and_auto_failback(env, monkeypatch):
    nodes = svc.parse_subscription_payload(SAMPLE_CLASH_YAML)
    state = {
        **svc._default_state(),
        'enabled': True,
        'subscription_url': 'https://sub.example.com/path/secret-token',
        'mode': 'manual',
        'selected_node': '🇭🇰HK-CoreNet',
        'failover_enabled': True,
        'auto_failback': True,
        'failover_regions': ['HK', 'SG'],  # JP & US excluded from failover pool!
        'nodes': nodes,
    }
    svc._save_state(state)
    svc.write_singbox_config(state)
    svc.sync_upstream_global_proxy(True, state['socks_port'])

    selected = ['🇭🇰HK-CoreNet']
    node_delays: dict[str, int | None] = {
        '🇭🇰HK-CoreNet': None,       # primary DOWN
        '🇸🇬SG-AWS-Muzi': 85,        # in selected region -> MUST be chosen
        '🇯🇵JP-Bitsflow': 40,        # faster, but NOT in selected regions!
        '🇺🇸US2-PPFGlobal-yi': 120,  # NOT in selected regions
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == '/proxies' and request.method == 'GET':
            return httpx.Response(200, json={'proxies': {
                svc.SELECTOR_TAG: {'now': selected[0]},
                svc.AUTO_TAG: {'now': '🇸🇬SG-AWS-Muzi'},
            }})
        if path == f'/proxies/{svc.SELECTOR_TAG}' and request.method == 'PUT':
            selected[0] = json.loads(request.content)['name']
            return httpx.Response(204)
        if path.endswith('/delay'):
            from urllib.parse import unquote
            node = unquote(path.split('/proxies/')[1][:-len('/delay')])
            ms = node_delays.get(node)
            if ms is None:
                return httpx.Response(504, json={'message': 'timeout'})
            return httpx.Response(200, json={'delay': ms})
        return httpx.Response(404)

    monkeypatch.setattr(config, 'http_client', lambda *a, **kw:
                        httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))

    # First check: streak=1, does not flip yet
    st1 = asyncio.run(svc.check_and_failover())
    assert st1['runtime']['failover_active'] is False
    assert selected[0] == '🇭🇰HK-CoreNet'

    # Second consecutive failure -> fails over to SG (respecting region filter, ignoring faster JP!)
    st2 = asyncio.run(svc.check_and_failover())
    assert st2['runtime']['failover_active'] is True
    assert st2['runtime']['failover_from'] == '🇭🇰HK-CoreNet'
    assert st2['runtime']['failover_to'] == '🇸🇬SG-AWS-Muzi'
    assert selected[0] == '🇸🇬SG-AWS-Muzi'
    assert st2['subscription_url'] == 'https://sub.example.com/path/***'

    # Primary recovers -> after 2 healthy checks, fails back to primary
    node_delays['🇭🇰HK-CoreNet'] = 42
    asyncio.run(svc.check_and_failover())
    assert selected[0] == '🇸🇬SG-AWS-Muzi'
    st3 = asyncio.run(svc.check_and_failover())
    assert st3['runtime']['failover_active'] is False
    assert selected[0] == '🇭🇰HK-CoreNet'


def test_cn_routes_generation_preserves_manual_routes_and_applies_only_to_cn_accounts(env, monkeypatch):
    from server.services import proxyroutes

    auth_dir = env['data_dir'] / 'auths'
    auth_dir.mkdir()
    monkeypatch.setattr(config, 'AUTH_DIR', auth_dir)

    cn_file = auth_dir / 'workbuddy-cn-1.json'
    gl_file = auth_dir / 'workbuddy-gl-1.json'
    cn_file.write_text(json.dumps({'uid': 'cn-1', 'realm': 'cn', 'proxy': '__direct__'}), encoding='utf-8')
    gl_file.write_text(json.dumps({'uid': 'gl-1', 'realm': 'global', 'domain': 'www.workbuddy.ai', 'proxy': ''}), encoding='utf-8')

    nodes = svc.parse_subscription_payload(SAMPLE_CLASH_YAML)
    state = {
        **svc._default_state(),
        'enabled': True,
        'subscription_url': 'https://sub.example.com/path/token',
        'nodes': nodes,
        'cn_routes_enabled': True,
        'cn_routes_mode': 'both',
    }
    svc._save_state(state)
    sb = svc.build_singbox_config(state)
    planned = svc.plan_cn_routes(state, nodes)
    svc.sync_upstream_cn_routes(state, planned)
    svc._save_state(state)

    names = [r['name'] for r in planned]
    assert 'sub-auto' in names
    assert {'sub-hk', 'sub-jp', 'sub-sg', 'sub-us'} <= set(names)
    assert any(r['kind'] == 'node' and 'corenet' in r['name'] for r in planned)

    # sing-box has separate local socks5 inbounds + routing rules + region urltest groups
    in_tags = {ib['tag'] for ib in sb['inbounds']}
    assert 'wb-global-in' in in_tags
    for r in planned:
        assert f"cn-in-{r['name']}" in in_tags
    assert len(sb['route']['rules']) == len(planned)

    # Upstream config.json gets sub-* routes while preserving HK-Old manual route
    saved_cfg = json.loads(env['upstream_cfg'].read_text(encoding='utf-8'))
    assert saved_cfg['proxies']['HK-Old'] == 'socks5h://127.0.0.1:17890'
    for r in planned:
        assert saved_cfg['proxies'][r['name']] == f"socks5h://127.0.0.1:{r['port']}"

    # Batch-applying CN proxy affects ONLY CN accounts and updates cn_default_proxy
    res = proxyroutes.apply_cn_realm_proxy('sub-hk', auth_dir=auth_dir, also_set_default=True)
    assert res['total_cn'] == 1 and res['updated'] == 1
    assert res['cn_default'] == 'sub-hk'
    assert json.loads(cn_file.read_text(encoding='utf-8'))['proxy'] == 'sub-hk'
    assert json.loads(gl_file.read_text(encoding='utf-8'))['proxy'] == ''

    # Disabling cn_routes cleans managed sub-* routes while keeping manual HK-Old intact
    asyncio.run(svc.update_settings({'cn_routes_enabled': False}))
    saved_after = json.loads(env['upstream_cfg'].read_text(encoding='utf-8'))
    assert list(saved_after['proxies'].keys()) == ['HK-Old']


def test_cn_per_node_same_region_failover_and_balanced_distribution(env, monkeypatch):
    from server.services import proxyroutes, wb_global_proxy as svc

    auth_dir = env['data_dir'] / 'auths'
    auth_dir.mkdir()
    monkeypatch.setattr(config, 'AUTH_DIR', auth_dir)

    sample_yaml = """proxies:
  - {name: "🇭🇰HK-CoreNet", type: vless, server: 1.1.1.1, port: 443, uuid: "11111111-1111-1111-1111-111111111111", tls: true, network: tcp}
  - {name: "🇯🇵JP-A", type: vless, server: 2.2.2.1, port: 443, uuid: "22222222-2222-2222-2222-222222222221", tls: true, network: tcp}
  - {name: "🇯🇵JP-B", type: vless, server: 2.2.2.2, port: 443, uuid: "22222222-2222-2222-2222-222222222222", tls: true, network: tcp}
  - {name: "🇺🇸US-A", type: vless, server: 3.3.3.1, port: 443, uuid: "33333333-3333-3333-3333-333333333331", tls: true, network: tcp}
  - {name: "🇺🇸US-B", type: vless, server: 3.3.3.2, port: 443, uuid: "33333333-3333-3333-3333-333333333332", tls: true, network: tcp}
"""
    nodes = svc.parse_subscription_payload(sample_yaml)
    state = {
        **svc._default_state(),
        'enabled': True,
        'subscription_url': 'https://sub.example.com/path/token',
        'nodes': nodes,
        'cn_routes_enabled': True,
        'cn_routes_mode': 'both',
    }
    svc._save_state(state)
    sb = svc.build_singbox_config(state)
    planned = svc.plan_cn_routes(state, nodes)
    svc.sync_upstream_cn_routes(state, planned)
    svc._save_state(state)

    outbounds = {ob['tag']: ob for ob in sb['outbounds']}
    jp_a = next(r for r in planned if r['kind'] == 'node' and r.get('primary_tag') == '🇯🇵JP-A')
    assert jp_a['outbound_tag'] == f"cn-pin-{jp_a['name']}"
    assert outbounds[jp_a['outbound_tag']]['type'] == 'selector'
    assert outbounds[jp_a['outbound_tag']]['default'] == '🇯🇵JP-A'
    assert outbounds[jp_a['backup_tag']]['type'] == 'urltest'
    assert outbounds[jp_a['backup_tag']]['outbounds'] == ['🇯🇵JP-B']

    hk = next(r for r in planned if r['kind'] == 'node' and r.get('primary_tag') == '🇭🇰HK-CoreNet')
    assert hk['outbound_tag'] == '🇭🇰HK-CoreNet'

    # Failover & failback via mock Clash API
    selected = {}
    alive_map = {'🇯🇵JP-A': False, '🇯🇵JP-B': True, '🇺🇸US-A': True, '🇺🇸US-B': True, '🇭🇰HK-CoreNet': True}

    def fake_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == 'GET' and path == '/proxies':
            return httpx.Response(200, json={'proxies': {
                svc.SELECTOR_TAG: {'now': svc.AUTO_TAG},
                svc.AUTO_TAG: {'now': '🇯🇵JP-B'},
                jp_a['outbound_tag']: {'now': selected.get(jp_a['outbound_tag'], '🇯🇵JP-A')},
                jp_a['backup_tag']: {'now': '🇯🇵JP-B'},
            }})
        if request.method == 'GET' and path.endswith('/delay'):
            raw_tag = path.split('/')[2]
            import urllib.parse
            tag = urllib.parse.unquote(raw_tag)
            if alive_map.get(tag, True):
                return httpx.Response(200, json={'delay': 120})
            return httpx.Response(503, json={'message': 'unreachable'})
        if request.method == 'PUT' and path.startswith('/proxies/'):
            import urllib.parse
            grp = urllib.parse.unquote(path.split('/')[2])
            body = json.loads(request.content)
            selected[grp] = body['name']
            return httpx.Response(204)
        return httpx.Response(404)

    monkeypatch.setattr(config, 'http_client', lambda *a, **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(fake_handler), trust_env=False))

    asyncio.run(svc.check_and_failover(force=True))
    assert selected[jp_a['outbound_tag']] == jp_a['backup_tag']

    # Recover primary node -> should fail back cleanly
    alive_map['🇯🇵JP-A'] = True
    asyncio.run(svc.check_and_failover(force=True))
    assert selected[jp_a['outbound_tag']] == '🇯🇵JP-A'

    # Balanced distribution across reachable single-node routes
    svc._runtime['delays'] = {
        '🇭🇰HK-CoreNet': {'delay_ms': 100, 'alive': True},
        '🇯🇵JP-A': {'delay_ms': 80, 'alive': True},
        '🇯🇵JP-B': {'delay_ms': 90, 'alive': True},
        '🇺🇸US-A': {'delay_ms': 200, 'alive': True},
        '🇺🇸US-B': {'delay_ms': None, 'alive': False},  # unreachable -> excluded!
    }
    cn_files = []
    for idx in range(5):
        p = auth_dir / f'workbuddy-cn-{idx}.json'
        p.write_text(json.dumps({'uid': f'cn-{idx}', 'realm': 'cn', 'proxy': 'sub-hk'}), encoding='utf-8')
        cn_files.append(p)
    gl_file = auth_dir / 'workbuddy-gl-1.json'
    gl_file.write_text(json.dumps({'uid': 'gl-1', 'realm': 'global', 'domain': 'www.workbuddy.ai', 'proxy': ''}), encoding='utf-8')

    # Proxy-only balancing excludes unreachable nodes (US-B)
    bal_proxy_only = proxyroutes.balance_cn_realm_proxies(
        auth_dir=auth_dir, include_direct=False, also_set_default=True,
    )
    assert bal_proxy_only['total_cn'] == 5
    assert bal_proxy_only['updated'] == 5
    assert bal_proxy_only['eligible_routes'] == 4  # US-B excluded because alive=False
    assert all(k != 'sub-us-b' for k in bal_proxy_only['distribution'])
    assert sorted(bal_proxy_only['distribution'].values(), reverse=True) == [2, 1, 1, 1]
    assert bal_proxy_only['cn_default'] == proxyroutes.CN_BALANCED_ROUTE
    assert json.loads(gl_file.read_text(encoding='utf-8'))['proxy'] == ''

    # Including server __direct__ expands eligible pool to 5 (1 account each)
    bal = proxyroutes.balance_cn_realm_proxies(
        auth_dir=auth_dir, include_direct=True, also_set_default=True,
    )
    assert bal['eligible_routes'] == 5
    assert config.DIRECT_ROUTE in bal['distribution']
    assert sorted(bal['distribution'].values()) == [1, 1, 1, 1, 1]

    # Re-running when already balanced moves 0 accounts
    bal2 = proxyroutes.balance_cn_realm_proxies(auth_dir=auth_dir, include_direct=True, also_set_default=False)
    assert bal2['updated'] == 0

    # New account default resolution picks least-loaded route
    picked = proxyroutes.get_cn_default_proxy(auth_dir=auth_dir, resolve_balanced=True)
    assert bal['distribution'][picked] == 1
