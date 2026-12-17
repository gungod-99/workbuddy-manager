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
