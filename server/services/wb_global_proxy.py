"""WB 国际版（global realm）订阅代理出口 + 按地区自动故障转移服务。

架构分工：
  1. 订阅解析：支持标准 Clash YAML 与 Base64 V2Ray 链接，提取节点并按名称自动归类地区
     （香港 HK / 新加坡 SG / 日本 JP / 台湾 TW / 美国 US / 德国 DE / 英国 GB / 韩国 KR 等）。
  2. sing-box 配置生成：写入 `<DATA_DIR>/global-proxy/sing-box.json`（0600），
     由 `workbuddy-global-proxy.service` 守护进程自动校验并热重载。
     - 本地 SOCKS5 入口：127.0.0.1:<socks_port>（默认 17892）
     - 本地 Clash API：127.0.0.1:<api_port>（默认 19090，带本地随机密钥）
     - `wb-global` selector + `auto` urltest（按所选故障转移地区构建候选池）
  3. 上游同步：启用时将 `global.proxy = "socks5h://127.0.0.1:<socks_port>"` 原子写入
     上游 `config.json`（wb2api 每 5 秒热重载，Manager 立即生效）；所有 global 域账号
     （聊天、搜索、模型目录、登录、续期、积分）统一走此出口，CN 账号不受影响。
  4. 主动故障转移：后台每 30 秒探测当前出口节点对 `www.workbuddy.ai` 的连通性。
     - 自动模式（auto）：由 sing-box urltest + 主动补测保证在所选地区内自动择优和故障切换；
     - 指定主节点模式（manual）：主节点连续失败 2 次自动切换到所选地区中最快健康备用节点，
       开启自动切回时在主节点连续恢复 2 次后切回。

凭据边界：订阅链接脱敏展示、原始节点凭据仅存服务端，前端仅获取节点名/类型/地区/延迟。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import yaml

from .. import config, db

logger = logging.getLogger(__name__)

SETTING_KEY = 'wb_global_proxy'
DEFAULT_SOCKS_PORT = 17892
DEFAULT_API_PORT = 19090
DEFAULT_PROBE_URL = 'https://www.workbuddy.ai'
DEFAULT_SYNC_MINUTES = 360
MONITOR_INTERVAL_SECONDS = 30
FAILOVER_THRESHOLD = 2
FAILBACK_THRESHOLD = 2
SELECTOR_TAG = 'wb-global'
AUTO_TAG = 'auto'
URL_MASK = '***'
CN_BASE_PORT = 17900
CN_MAX_ROUTES = 80
CN_ROUTE_MODES = ('regions', 'nodes', 'both')
CN_AUTO_OUTBOUND = 'cn-sub-auto'
_CN_TOKEN_RE = re.compile(r'[A-Za-z0-9._-]+')

# 地区匹配规则（按精确度排序；既识别国旗 emoji，也识别英文缩写和中文地名）
REGION_SPECS: list[tuple[str, str, re.Pattern[str]]] = [
    ('HK', '香港', re.compile(r'🇭🇰|香港|hong\s*kong|(?:^|[^a-zA-Z])hk(?:[^a-zA-Z]|$|\d)', re.I)),
    ('SG', '新加坡', re.compile(r'🇸🇬|新加坡|狮城|singapore|(?:^|[^a-zA-Z])sg(?:[^a-zA-Z]|$|\d)', re.I)),
    ('JP', '日本', re.compile(r'🇯🇵|日本|东京|大阪|japan|tokyo|osaka|(?:^|[^a-zA-Z])jp(?:[^a-zA-Z]|$|\d)', re.I)),
    ('TW', '台湾', re.compile(r'🇹🇼|台湾|臺灣|台北|taiwan|taipei|(?:^|[^a-zA-Z])tw(?:[^a-zA-Z]|$|\d)', re.I)),
    ('US', '美国', re.compile(r'🇺🇸|美国|美國|洛杉矶|圣何塞|硅谷|西雅图|united\s*states|usa|(?:^|[^a-zA-Z])us(?:[^a-zA-Z]|$|\d)', re.I)),
    ('DE', '德国', re.compile(r'🇩🇪|德国|德國|法兰克福|germany|frankfurt|(?:^|[^a-zA-Z])de(?:[^a-zA-Z]|$|\d)', re.I)),
    ('GB', '英国', re.compile(r'🇬🇧|英国|英國|伦敦|london|united\s*kingdom|(?:^|[^a-zA-Z])(?:uk|gb)(?:[^a-zA-Z]|$|\d)', re.I)),
    ('KR', '韩国', re.compile(r'🇰🇷|韩国|韓國|首尔|korea|seoul|(?:^|[^a-zA-Z])kr(?:[^a-zA-Z]|$|\d)', re.I)),
    ('CA', '加拿大', re.compile(r'🇨🇦|加拿大|canada|toronto|vancouver|(?:^|[^a-zA-Z])ca(?:[^a-zA-Z]|$|\d)', re.I)),
    ('AU', '澳大利亚', re.compile(r'🇦🇺|澳大利亚|澳洲|australia|sydney|(?:^|[^a-zA-Z])au(?:[^a-zA-Z]|$|\d)', re.I)),
    ('FR', '法国', re.compile(r'🇫🇷|法国|法國|巴黎|france|paris|(?:^|[^a-zA-Z])fr(?:[^a-zA-Z]|$|\d)', re.I)),
    ('NL', '荷兰', re.compile(r'🇳🇱|荷兰|荷蘭|阿姆斯特丹|netherlands|amsterdam|(?:^|[^a-zA-Z])nl(?:[^a-zA-Z]|$|\d)', re.I)),
]
REGION_LABELS: dict[str, str] = {code: label for code, label, _ in REGION_SPECS}
REGION_LABELS['OTHER'] = '其他'

# 运行态（进程内存）：测速缓存、当前生效节点、故障转移记录
_runtime: dict[str, Any] = {
    'delays': {},            # node_name -> {'delay_ms': int|None, 'alive': bool, 'checked_at': int}
    'active_node': '',
    'auto_now': '',
    'api_reachable': False,
    'failover_active': False,
    'failover_from': '',
    'failover_to': '',
    'failover_at': 0,
    'failover_reason': '',
    'fail_streak': 0,
    'recover_streak': 0,
    'last_check_at': 0,
    'cn_failovers': {},      # route_name -> {'primary': str, 'backup_now': str, 'fail_streak': int, 'failover_active': bool}
}
_monitor_task: asyncio.Task | None = None


class GlobalProxyError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def classify_region(name: str) -> tuple[str, str]:
    text = str(name or '')
    for code, label, pattern in REGION_SPECS:
        if pattern.search(text):
            return code, label
    return 'OTHER', REGION_LABELS['OTHER']


def mask_subscription_url(raw: str) -> str:
    """脱敏订阅链接：保留协议、域名与路径首段，隐藏订阅令牌。"""
    s = str(raw or '').strip()
    if not s:
        return ''
    try:
        u = urlparse(s)
        if not u.scheme or not u.netloc:
            return URL_MASK
        parts = [p for p in u.path.split('/') if p]
        if len(parts) >= 2:
            masked_path = '/' + parts[0] + '/' + URL_MASK
        elif len(parts) == 1:
            masked_path = '/' + URL_MASK
        else:
            masked_path = ''
        return f'{u.scheme}://{u.netloc}{masked_path}'
    except Exception:  # noqa: BLE001
        return URL_MASK


def _runtime_dir() -> Path:
    d = config.DATA_DIR / 'global-proxy'
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def singbox_config_path() -> Path:
    return _runtime_dir() / 'sing-box.json'


def clash_secret() -> str:
    path = _runtime_dir() / 'clash-secret'
    if path.is_file():
        val = path.read_text(encoding='utf-8').strip()
        if val:
            return val
    token = secrets.token_urlsafe(24)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(token + '\n', encoding='utf-8')
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return token


def _default_state() -> dict[str, Any]:
    return {
        'enabled': False,
        'subscription_url': '',
        'socks_port': DEFAULT_SOCKS_PORT,
        'api_port': DEFAULT_API_PORT,
        'mode': 'auto',
        'selected_node': '',
        'failover_enabled': True,
        'auto_failback': True,
        'failover_regions': [],
        'sync_interval_minutes': DEFAULT_SYNC_MINUTES,
        'probe_url': DEFAULT_PROBE_URL,
        'last_sync_at': 0,
        'last_sync_error': '',
        'sub_userinfo': {},
        'nodes': [],
        'skipped': {},
        'cn_routes_enabled': False,
        'cn_routes_mode': 'regions',
        'cn_route_ports': {},
        'managed_cn_routes': [],
    }


def _load_state() -> dict[str, Any]:
    base = _default_state()
    raw = db.get_setting(SETTING_KEY)
    if isinstance(raw, dict):
        for key in base:
            if key in raw and raw[key] is not None:
                base[key] = raw[key]
    if base['mode'] not in ('auto', 'manual'):
        base['mode'] = 'auto'
    if not isinstance(base['failover_regions'], list):
        base['failover_regions'] = []
    base['failover_regions'] = sorted({
        str(r).strip().upper() for r in base['failover_regions'] if str(r).strip()
    })
    try:
        base['socks_port'] = max(1024, min(65535, int(base['socks_port'])))
    except (TypeError, ValueError):
        base['socks_port'] = DEFAULT_SOCKS_PORT
    try:
        base['api_port'] = max(1024, min(65535, int(base['api_port'])))
    except (TypeError, ValueError):
        base['api_port'] = DEFAULT_API_PORT
    try:
        base['sync_interval_minutes'] = max(0, min(10080, int(base['sync_interval_minutes'])))
    except (TypeError, ValueError):
        base['sync_interval_minutes'] = DEFAULT_SYNC_MINUTES
    if not isinstance(base['nodes'], list):
        base['nodes'] = []
    base['cn_routes_enabled'] = bool(base.get('cn_routes_enabled', False))
    if base.get('cn_routes_mode') not in CN_ROUTE_MODES:
        base['cn_routes_mode'] = 'regions'
    if not isinstance(base.get('cn_route_ports'), dict):
        base['cn_route_ports'] = {}
    if not isinstance(base.get('managed_cn_routes'), list):
        base['managed_cn_routes'] = []
    else:
        base['managed_cn_routes'] = [str(x).strip() for x in base['managed_cn_routes'] if str(x).strip()]
    return base


def _save_state(state: dict[str, Any]) -> None:
    db.set_setting(SETTING_KEY, state)


def socks_proxy_url(state: dict[str, Any] | None = None) -> str:
    st = state if state is not None else _load_state()
    return f"socks5h://127.0.0.1:{st['socks_port']}"


def is_active() -> bool:
    """国际版统一出口是否已启用且生效（优先看上游 config.json global.proxy）。"""
    if config.wb_global_proxy_url():
        return True
    st = _load_state()
    return bool(st['enabled'] and st['nodes'])


# ── 上游 config.json global.proxy 同步 ─────────────────────────────────

def sync_upstream_global_proxy(enabled: bool, socks_port: int = DEFAULT_SOCKS_PORT) -> None:
    """原子更新上游 config.json 的 global.proxy 字段，供 wb2api 与 Manager 共用。"""
    path = config.UPSTREAM_CONFIG
    if not path.parent.exists():
        return
    cfg: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError) as exc:
            raise GlobalProxyError(f'无法读取上游配置文件：{exc}', status=500) from exc

    global_sec = cfg.get('global')
    if not isinstance(global_sec, dict):
        global_sec = {'enabled': True, 'chat_base': '', 'billing_base': ''}
    want = f'socks5h://127.0.0.1:{socks_port}' if enabled else ''
    if global_sec.get('proxy', '') == want and 'global' in cfg:
        return
    global_sec['proxy'] = want
    cfg['global'] = global_sec

    tmp = path.with_name(path.name + '.wb-global-proxy.tmp')
    try:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise GlobalProxyError(f'写入上游配置失败：{exc}', status=500) from exc


# ── 订阅解析与 sing-box 1.14.4 配置转换 ────────────────────────────────

def parse_sub_userinfo(header: str | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not header:
        return out
    for part in str(header).split(';'):
        if '=' not in part:
            continue
        k, v = part.split('=', 1)
        k = k.strip().lower()
        if k in ('upload', 'download', 'total', 'expire'):
            try:
                out[k] = int(v.strip())
            except ValueError:
                pass
    return out


def _parse_uri_line(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line or '://' not in line:
        return None
    if line.startswith('vless://'):
        u = urlparse(line)
        q = parse_qs(u.query)
        g = lambda k, d='': (q.get(k) or [d])[0]
        p: dict[str, Any] = {
            'type': 'vless',
            'name': unquote(u.fragment or f'{u.hostname}:{u.port}'),
            'server': u.hostname or '',
            'port': u.port or 443,
            'uuid': unquote(u.username or ''),
            'network': g('type', 'tcp'),
            'tls': g('security') in ('tls', 'reality'),
            'servername': g('sni'),
            'client-fingerprint': g('fp'),
            'flow': g('flow'),
            'skip-cert-verify': g('allowInsecure') in ('1', 'true'),
        }
        if g('security') == 'reality':
            p['reality-opts'] = {'public-key': g('pbk'), 'short-id': g('sid')}
        if p['network'] == 'ws':
            p['ws-opts'] = {'path': g('path', '/'), 'headers': {'Host': g('host')} if g('host') else {}}
        elif p['network'] == 'grpc':
            p['grpc-opts'] = {'grpc-service-name': g('serviceName')}
        return p
    if line.startswith('trojan://'):
        u = urlparse(line)
        q = parse_qs(u.query)
        g = lambda k, d='': (q.get(k) or [d])[0]
        return {
            'type': 'trojan',
            'name': unquote(u.fragment or f'{u.hostname}:{u.port}'),
            'server': u.hostname or '',
            'port': u.port or 443,
            'password': unquote(u.username or ''),
            'sni': g('sni'),
            'skip-cert-verify': g('allowInsecure') in ('1', 'true'),
            'network': g('type', 'tcp'),
        }
    if line.startswith(('hysteria2://', 'hy2://')):
        u = urlparse(line)
        q = parse_qs(u.query)
        g = lambda k, d='': (q.get(k) or [d])[0]
        return {
            'type': 'hysteria2',
            'name': unquote(u.fragment or f'{u.hostname}:{u.port}'),
            'server': u.hostname or '',
            'port': u.port or 443,
            'password': unquote(u.username or ''),
            'sni': g('sni'),
            'skip-cert-verify': g('insecure') in ('1', 'true'),
        }
    if line.startswith('vmess://'):
        try:
            body = line[8:].strip()
            body += '=' * (-len(body) % 4)
            d = json.loads(base64.b64decode(body).decode('utf-8', 'replace'))
        except Exception:  # noqa: BLE001
            return None
        p = {
            'type': 'vmess',
            'name': str(d.get('ps') or f"{d.get('add')}:{d.get('port')}"),
            'server': str(d.get('add') or ''),
            'port': int(d.get('port') or 443),
            'uuid': str(d.get('id') or ''),
            'alterId': int(d.get('aid') or 0),
            'cipher': str(d.get('scy') or 'auto'),
            'network': str(d.get('net') or 'tcp'),
            'tls': str(d.get('tls') or '').lower() == 'tls',
            'servername': str(d.get('sni') or d.get('host') or ''),
            'client-fingerprint': str(d.get('fp') or ''),
        }
        if p['network'] == 'ws':
            p['ws-opts'] = {'path': str(d.get('path') or '/'),
                            'headers': {'Host': str(d.get('host'))} if d.get('host') else {}}
        return p
    return None


def parse_subscription_payload(raw_text: str) -> list[dict[str, Any]]:
    """解析 Clash YAML 或 Base64/纯文本节点列表，返回标准化的 Clash proxy 字典列表。"""
    text = (raw_text or '').strip()
    if not text:
        raise GlobalProxyError('订阅内容为空')

    # 1. 尝试 Clash YAML
    try:
        doc = yaml.safe_load(text)
    except Exception:  # noqa: BLE001
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get('proxies'), list):
        raw_nodes = [p for p in doc['proxies'] if isinstance(p, dict)]
        if raw_nodes:
            return _dedupe_node_names(raw_nodes)

    # 2. 尝试纯文本或 Base64 链接列表
    lines = text.splitlines()
    if not any('://' in ln for ln in lines[:5]):
        try:
            padded = text.replace('\n', '').replace('\r', '').strip()
            padded += '=' * (-len(padded) % 4)
            decoded = base64.b64decode(padded).decode('utf-8', 'replace')
            lines = decoded.splitlines()
        except Exception:  # noqa: BLE001
            pass
    parsed = [node for ln in lines if (node := _parse_uri_line(ln)) is not None]
    if not parsed:
        raise GlobalProxyError('无法解析订阅内容：未发现有效 Clash YAML 或代理链接')
    return _dedupe_node_names(parsed)


def _dedupe_node_names(proxies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    reserved = {SELECTOR_TAG, AUTO_TAG, 'direct', 'block'}
    for item in proxies:
        node = dict(item)
        base_name = str(node.get('name') or f"{node.get('server')}:{node.get('port')}").strip()
        if not base_name or base_name in reserved:
            base_name = f'node-{len(out) + 1}'
        count = seen.get(base_name, 0) + 1
        seen[base_name] = count
        node['name'] = base_name if count == 1 else f'{base_name} #{count}'
        out.append(node)
    return out


def _build_tls(proxy: dict[str, Any], *, force_tls: bool = False) -> dict[str, Any] | None:
    reality = proxy.get('reality-opts') if isinstance(proxy.get('reality-opts'), dict) else None
    enabled = bool(force_tls or proxy.get('tls') or reality)
    if not enabled:
        return None
    sni = str(proxy.get('servername') or proxy.get('sni') or '').strip()
    tls: dict[str, Any] = {'enabled': True}
    if sni:
        tls['server_name'] = sni
    if proxy.get('skip-cert-verify'):
        tls['insecure'] = True
    alpn = proxy.get('alpn')
    if isinstance(alpn, list) and alpn:
        tls['alpn'] = [str(a) for a in alpn]
    fp = str(proxy.get('client-fingerprint') or '').strip()
    if fp and str(proxy.get('type') or '').lower() != 'hysteria2':
        tls['utls'] = {'enabled': True, 'fingerprint': fp}
    if reality:
        pub = str(reality.get('public-key') or '').strip()
        sid = str(reality.get('short-id') or '').strip()
        if pub:
            tls['reality'] = {'enabled': True, 'public_key': pub, 'short_id': sid}
            if 'utls' not in tls:
                tls['utls'] = {'enabled': True, 'fingerprint': 'chrome'}
    return tls


def _build_transport(proxy: dict[str, Any]) -> dict[str, Any] | None:
    net = str(proxy.get('network') or 'tcp').strip().lower()
    if net == 'ws':
        ws = proxy.get('ws-opts') if isinstance(proxy.get('ws-opts'), dict) else {}
        tr: dict[str, Any] = {'type': 'ws'}
        path = str(ws.get('path') or '/').strip()
        if path:
            tr['path'] = path
        headers = ws.get('headers') if isinstance(ws.get('headers'), dict) else {}
        if headers:
            tr['headers'] = {str(k): str(v) for k, v in headers.items() if v is not None}
        return tr
    if net == 'grpc':
        gr = proxy.get('grpc-opts') if isinstance(proxy.get('grpc-opts'), dict) else {}
        tr = {'type': 'grpc'}
        svc = str(gr.get('grpc-service-name') or '').strip()
        if svc:
            tr['service_name'] = svc
        return tr
    return None


def convert_clash_proxy(proxy: dict[str, Any]) -> dict[str, Any] | None:
    """将单个 Clash 节点转为 sing-box 1.14.4 outbound 对象；不支持则返回 None。"""
    ptype = str(proxy.get('type') or '').strip().lower()
    name = str(proxy.get('name') or '').strip()
    server = str(proxy.get('server') or '').strip()
    try:
        port = int(proxy.get('port') or 0)
    except (TypeError, ValueError):
        return None
    if not name or not server or not (1 <= port <= 65535):
        return None

    if ptype == 'vless':
        uuid = str(proxy.get('uuid') or '').strip()
        if not uuid:
            return None
        ob: dict[str, Any] = {
            'type': 'vless', 'tag': name, 'server': server, 'server_port': port, 'uuid': uuid,
        }
        flow = str(proxy.get('flow') or '').strip()
        if flow:
            ob['flow'] = flow
        tls = _build_tls(proxy)
        if tls:
            ob['tls'] = tls
        tr = _build_transport(proxy)
        if tr:
            ob['transport'] = tr
        return ob

    if ptype == 'hysteria2':
        password = str(proxy.get('password') or '').strip()
        if not password:
            return None
        ob = {
            'type': 'hysteria2', 'tag': name, 'server': server, 'server_port': port,
            'password': password,
            'tls': _build_tls(proxy, force_tls=True),
        }
        obfs_type = str(proxy.get('obfs') or '').strip()
        if obfs_type:
            ob['obfs'] = {'type': obfs_type, 'password': str(proxy.get('obfs-password') or '')}
        return ob

    if ptype == 'vmess':
        uuid = str(proxy.get('uuid') or '').strip()
        if not uuid:
            return None
        ob = {
            'type': 'vmess', 'tag': name, 'server': server, 'server_port': port,
            'uuid': uuid,
            'security': str(proxy.get('cipher') or 'auto'),
            'alter_id': int(proxy.get('alterId') or 0),
        }
        tls = _build_tls(proxy)
        if tls:
            ob['tls'] = tls
        tr = _build_transport(proxy)
        if tr:
            ob['transport'] = tr
        return ob

    if ptype == 'trojan':
        password = str(proxy.get('password') or '').strip()
        if not password:
            return None
        ob = {
            'type': 'trojan', 'tag': name, 'server': server, 'server_port': port,
            'password': password,
            'tls': _build_tls(proxy, force_tls=True),
        }
        tr = _build_transport(proxy)
        if tr:
            ob['transport'] = tr
        return ob

    if ptype in ('ss', 'shadowsocks'):
        cipher = str(proxy.get('cipher') or '').strip()
        password = str(proxy.get('password') or '').strip()
        if not cipher or not password:
            return None
        return {
            'type': 'shadowsocks', 'tag': name, 'server': server, 'server_port': port,
            'method': cipher, 'password': password,
        }

    if ptype == 'anytls':
        password = str(proxy.get('password') or '').strip()
        if not password:
            return None
        return {
            'type': 'anytls', 'tag': name, 'server': server, 'server_port': port,
            'password': password,
            'tls': _build_tls(proxy, force_tls=True),
        }

    return None


def failover_candidates(nodes: list[dict[str, Any]], regions: list[str]) -> tuple[list[str], bool]:
    """根据所选地区过滤故障转移候选节点名列表。

    regions 为空 = 全部地区。若所选地区在当前订阅中匹配不到任何节点，
    回退到全部节点（并返回 fallback=True 以便前端提示），避免生成非法配置。
    """
    all_names = [str(n['name']) for n in nodes if n.get('name')]
    if not regions:
        return all_names, False
    want = {r.upper() for r in regions}
    matched = [str(n['name']) for n in nodes if n.get('name') and classify_region(str(n['name']))[0] in want]
    if matched:
        return matched, False
    return all_names, True


def _slugify_cn_route(raw_name: str, used: set[str], region_code: str = '') -> str:
    """将任意订阅节点名转为符合 proxyroutes 命名规则（^[A-Za-z0-9._-]{1,32}$）的唯一线路名。"""
    tokens = _CN_TOKEN_RE.findall(str(raw_name or ''))
    cleaned = '-'.join(t.strip('._-') for t in tokens if t.strip('._-')).lower()
    cleaned = re.sub(r'-{2,}', '-', cleaned).strip('._-')
    reg = str(region_code or '').strip().lower()
    if reg and reg != 'other':
        if cleaned == reg or cleaned.startswith(reg + '-'):
            stem = f'sub-{cleaned}' if cleaned else f'sub-{reg}'
        else:
            stem = f'sub-{reg}-{cleaned}' if cleaned else f'sub-{reg}-node'
    else:
        stem = f'sub-{cleaned}' if cleaned else 'sub-node'
    stem = stem[:28].rstrip('._-') or 'sub-node'
    candidate = stem
    idx = 2
    while candidate in used:
        suffix = f'-{idx}'
        candidate = stem[:32 - len(suffix)].rstrip('._-') + suffix
        idx += 1
    used.add(candidate)
    return candidate


def _allocate_cn_port(name: str, stored_ports: dict[str, Any], used_ports: set[int]) -> int:
    raw = stored_ports.get(name)
    if isinstance(raw, int) and CN_BASE_PORT <= raw <= CN_BASE_PORT + 199 and raw not in used_ports:
        used_ports.add(raw)
        return raw
    for port in range(CN_BASE_PORT, CN_BASE_PORT + 200):
        if port not in used_ports:
            used_ports.add(port)
            return port
    raise GlobalProxyError('国内版代理本地端口池已满（17900~18099）', status=400)


def plan_cn_routes(state: dict[str, Any], valid_nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """根据订阅节点与生成模式，规划供国内版选用的 SOCKS5 代理线路与稳定本地端口。"""
    if not state.get('cn_routes_enabled') or not valid_nodes:
        return []

    mode = str(state.get('cn_routes_mode') or 'regions')
    if mode not in CN_ROUTE_MODES:
        mode = 'regions'

    all_tags = [str(n['name']) for n in valid_nodes if n.get('name')]
    if not all_tags:
        return []

    by_region: dict[str, list[str]] = {}
    for raw in valid_nodes:
        tag = str(raw.get('name') or '')
        if not tag:
            continue
        code, _ = classify_region(tag)
        by_region.setdefault(code, []).append(tag)

    specs: list[dict[str, Any]] = []
    used_names: set[str] = set()

    if mode in ('regions', 'both'):
        used_names.add('sub-auto')
        specs.append({
            'name': 'sub-auto',
            'kind': 'auto',
            'region': 'ALL',
            'label': '全区自动择优与故障转移',
            'outbound_tag': CN_AUTO_OUTBOUND,
            'targets': all_tags,
            'node_count': len(all_tags),
        })
        order = [c for c, _, _ in REGION_SPECS] + ['OTHER']
        for code in order:
            tags = by_region.get(code)
            if not tags:
                continue
            rname = f'sub-{code.lower()}'
            used_names.add(rname)
            rlabel = REGION_LABELS.get(code, code)
            specs.append({
                'name': rname,
                'kind': 'region',
                'region': code,
                'label': f'{rlabel}地区自动故障转移',
                'outbound_tag': f'cn-sub-{code.lower()}',
                'targets': tags,
                'node_count': len(tags),
            })

    if mode in ('nodes', 'both'):
        for raw in valid_nodes:
            if len(specs) >= CN_MAX_ROUTES:
                break
            tag = str(raw.get('name') or '')
            if not tag:
                continue
            code, _ = classify_region(tag)
            rname = _slugify_cn_route(tag, used_names, code)
            peers = [t for t in by_region.get(code, []) if t != tag]
            if peers:
                specs.append({
                    'name': rname,
                    'kind': 'node',
                    'region': code,
                    'label': f'{tag}（同区容灾）',
                    'outbound_tag': f'cn-pin-{rname}',
                    'backup_tag': f'cn-bak-{rname}',
                    'primary_tag': tag,
                    'failover_peers': peers,
                    'targets': [tag, *peers],
                    'node_count': 1 + len(peers),
                })
            else:
                specs.append({
                    'name': rname,
                    'kind': 'node',
                    'region': code,
                    'label': tag,
                    'outbound_tag': tag,
                    'backup_tag': '',
                    'primary_tag': tag,
                    'failover_peers': [],
                    'targets': [tag],
                    'node_count': 1,
                })

    stored_ports = state.get('cn_route_ports') if isinstance(state.get('cn_route_ports'), dict) else {}
    used_ports: set[int] = {int(state.get('socks_port') or DEFAULT_SOCKS_PORT),
                            int(state.get('api_port') or DEFAULT_API_PORT)}
    new_port_map: dict[str, int] = {}
    for item in specs:
        port = _allocate_cn_port(item['name'], stored_ports, used_ports)
        item['port'] = port
        new_port_map[item['name']] = port
    # Preserve existing port bindings cleanly; overwrite map with active allocations
    state['cn_route_ports'] = new_port_map
    return specs


def sync_upstream_cn_routes(state: dict[str, Any], planned: list[dict[str, Any]]) -> None:
    """将订阅生成的 CN 代理线路同步写入上游 config.json 的 proxies 段。

    只维护本次/之前由订阅托管的 `sub-*` 线路，绝不覆盖用户手动配置的其他线路；
    若某条已生成的线路在面板上被修改了 weight 或 enabled，更新地址时保留其权重与开关。
    """
    path = config.UPSTREAM_CONFIG
    old_managed = set(state.get('managed_cn_routes') or [])
    new_names = [str(r['name']) for r in planned]
    state['managed_cn_routes'] = new_names
    if not path.parent.exists() or not path.exists():
        return

    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise GlobalProxyError(f'无法读取上游配置文件：{exc}', status=500) from exc
    if not isinstance(loaded, dict):
        return

    proxies = loaded.get('proxies')
    table: dict[str, Any] = dict(proxies) if isinstance(proxies, dict) else {}
    before = json.dumps(table, ensure_ascii=False, sort_keys=True)

    keep_new = set(new_names)
    for stale in old_managed - keep_new:
        table.pop(stale, None)

    for item in planned:
        name = item['name']
        url = f"socks5h://127.0.0.1:{item['port']}"
        cur = table.get(name)
        if isinstance(cur, dict):
            updated = dict(cur)
            updated['url'] = url
            table[name] = updated
        else:
            table[name] = url

    after = json.dumps(table, ensure_ascii=False, sort_keys=True)
    if before == after:
        return

    if table:
        loaded['proxies'] = table
    else:
        loaded.pop('proxies', None)

    tmp = path.with_name(path.name + '.wb-cn-routes.tmp')
    try:
        mode = path.stat().st_mode & 0o777
        tmp.write_text(json.dumps(loaded, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise GlobalProxyError(f'写入上游代理线路失败：{exc}', status=500) from exc


def build_singbox_config(state: dict[str, Any]) -> dict[str, Any]:
    """构造 sing-box 1.14.4 配置对象（含国际版统一入口与可选的国内版线路入口）。"""
    outbounds_nodes: list[dict[str, Any]] = []
    valid_nodes: list[dict[str, Any]] = []
    for raw in state.get('nodes') or []:
        ob = convert_clash_proxy(raw)
        if ob is not None:
            outbounds_nodes.append(ob)
            valid_nodes.append(raw)
    if not outbounds_nodes:
        raise GlobalProxyError('当前订阅中没有可用的节点，请先同步订阅')

    all_tags = [ob['tag'] for ob in outbounds_nodes]
    pool_tags, _ = failover_candidates(valid_nodes, state.get('failover_regions') or [])
    default_choice = AUTO_TAG
    if state.get('mode') == 'manual' and state.get('selected_node') in all_tags:
        default_choice = state['selected_node']

    probe_url = str(state.get('probe_url') or DEFAULT_PROBE_URL).strip() or DEFAULT_PROBE_URL
    cn_planned = plan_cn_routes(state, valid_nodes)

    inbounds: list[dict[str, Any]] = [
        {
            'type': 'socks',
            'tag': 'wb-global-in',
            'listen': '127.0.0.1',
            'listen_port': int(state['socks_port']),
        },
    ]
    cn_outbounds: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    for item in cn_planned:
        in_tag = f"cn-in-{item['name']}"
        inbounds.append({
            'type': 'socks',
            'tag': in_tag,
            'listen': '127.0.0.1',
            'listen_port': int(item['port']),
        })
        if item['kind'] in ('auto', 'region'):
            cn_outbounds.append({
                'type': 'urltest',
                'tag': item['outbound_tag'],
                'outbounds': item['targets'],
                'url': probe_url,
                'interval': '1m',
                'tolerance': 50,
                'idle_timeout': '30m',
                'interrupt_exist_connections': False,
            })
        elif item['kind'] == 'node' and item.get('failover_peers'):
            bak_tag = str(item['backup_tag'])
            primary = str(item['primary_tag'])
            cn_outbounds.append({
                'type': 'urltest',
                'tag': bak_tag,
                'outbounds': item['failover_peers'],
                'url': probe_url,
                'interval': '1m',
                'tolerance': 50,
                'idle_timeout': '30m',
                'interrupt_exist_connections': False,
            })
            cn_outbounds.append({
                'type': 'selector',
                'tag': item['outbound_tag'],
                'outbounds': [primary, bak_tag],
                'default': primary,
                'interrupt_exist_connections': False,
            })
        rules.append({
            'inbound': [in_tag],
            'outbound': item['outbound_tag'],
        })

    route_cfg: dict[str, Any] = {
        'final': SELECTOR_TAG,
        'default_domain_resolver': 'local',
    }
    if rules:
        route_cfg['rules'] = rules

    return {
        'log': {'level': 'warn', 'timestamp': True},
        'dns': {
            'servers': [{'tag': 'local', 'type': 'local'}],
            'final': 'local',
        },
        'experimental': {
            'clash_api': {
                'external_controller': f"127.0.0.1:{state['api_port']}",
                'secret': clash_secret(),
            },
        },
        'inbounds': inbounds,
        'outbounds': [
            {
                'type': 'selector',
                'tag': SELECTOR_TAG,
                'outbounds': [AUTO_TAG, *all_tags],
                'default': default_choice,
                'interrupt_exist_connections': False,
            },
            {
                'type': 'urltest',
                'tag': AUTO_TAG,
                'outbounds': pool_tags,
                'url': probe_url,
                'interval': '1m',
                'tolerance': 50,
                'idle_timeout': '30m',
                'interrupt_exist_connections': False,
            },
            *cn_outbounds,
            *outbounds_nodes,
            {'type': 'direct', 'tag': 'direct'},
        ],
        'route': route_cfg,
    }


def write_singbox_config(state: dict[str, Any]) -> Path:
    cfg = build_singbox_config(state)
    path = singbox_config_path()
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


# ── Clash API 交互（127.0.0.1:<api_port>）───────────────────────────────

def _api_base(state: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{state['api_port']}"


def _api_headers() -> dict[str, str]:
    return {'Authorization': 'Bearer ' + clash_secret()}


async def clash_proxies(state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    st = state if state is not None else _load_state()
    try:
        async with config.http_client(4, connect=2, proxy='', lane='wb-global-proxy-api') as client:
            resp = await client.get(_api_base(st) + '/proxies', headers=_api_headers())
        if resp.status_code != 200:
            _runtime['api_reachable'] = False
            return None
        data = resp.json().get('proxies')
        if not isinstance(data, dict):
            _runtime['api_reachable'] = False
            return None
        _runtime['api_reachable'] = True
        sel = data.get(SELECTOR_TAG) or {}
        auto = data.get(AUTO_TAG) or {}
        auto_now = str(auto.get('now') or '')
        sel_now = str(sel.get('now') or '')
        _runtime['auto_now'] = auto_now
        _runtime['active_node'] = auto_now if sel_now == AUTO_TAG else sel_now
        return data
    except Exception:  # noqa: BLE001
        _runtime['api_reachable'] = False
        return None


async def _clash_select_group(group_tag: str, target: str, state: dict[str, Any] | None = None) -> bool:
    st = state if state is not None else _load_state()
    try:
        async with config.http_client(4, connect=2, proxy='', lane='wb-global-proxy-api') as client:
            resp = await client.put(
                f'{_api_base(st)}/proxies/{quote(group_tag, safe="")}',
                json={'name': target},
                headers=_api_headers(),
            )
        if resp.status_code in (200, 204):
            _runtime['api_reachable'] = True
            return True
        return False
    except Exception:  # noqa: BLE001
        return False


async def clash_select(target: str, state: dict[str, Any] | None = None) -> bool:
    ok = await _clash_select_group(SELECTOR_TAG, target, state)
    if ok and target != AUTO_TAG:
        _runtime['active_node'] = target
    return ok


async def clash_probe_node(name: str, state: dict[str, Any] | None = None,
                           *, timeout_ms: int = 5000) -> int | None:
    st = state if state is not None else _load_state()
    probe_url = str(st.get('probe_url') or DEFAULT_PROBE_URL).strip() or DEFAULT_PROBE_URL
    try:
        async with config.http_client((timeout_ms / 1000.0) + 3, connect=2, proxy='',
                                      lane='wb-global-proxy-probe') as client:
            resp = await client.get(
                f'{_api_base(st)}/proxies/{quote(name, safe="")}/delay',
                params={'url': probe_url, 'timeout': timeout_ms},
                headers=_api_headers(),
            )
        now = int(time.time())
        if resp.status_code == 200:
            delay = resp.json().get('delay')
            if isinstance(delay, (int, float)) and delay > 0:
                ms = int(delay)
                _runtime['delays'][name] = {'delay_ms': ms, 'alive': True, 'checked_at': now}
                return ms
        _runtime['delays'][name] = {'delay_ms': None, 'alive': False, 'checked_at': now}
        return None
    except Exception:  # noqa: BLE001
        _runtime['delays'][name] = {'delay_ms': None, 'alive': False, 'checked_at': int(time.time())}
        return None


async def probe_nodes(names: list[str] | None = None, *, timeout_ms: int = 5000) -> dict[str, int | None]:
    st = _load_state()
    targets = names if names is not None else [str(n['name']) for n in st['nodes'] if n.get('name')]
    sem = asyncio.Semaphore(8)

    async def _one(node_name: str) -> tuple[str, int | None]:
        async with sem:
            return node_name, await clash_probe_node(node_name, st, timeout_ms=timeout_ms)

    results = await asyncio.gather(*[_one(n) for n in targets])
    await clash_proxies(st)
    return dict(results)


# ── 订阅同步与配置更新 ──────────────────────────────────────────────────

async def sync_subscription(url: str | None = None) -> dict[str, Any]:
    """拉取订阅、解析并重写 sing-box.json。失败时保留旧节点与旧配置。"""
    st = _load_state()
    target_url = (url if url is not None else st['subscription_url']).strip()
    if not target_url:
        raise GlobalProxyError('请先填写订阅链接')
    parsed_u = urlparse(target_url)
    if parsed_u.scheme not in ('http', 'https') or not parsed_u.netloc:
        raise GlobalProxyError('订阅链接必须为有效的 http:// 或 https:// 地址')

    try:
        async with config.http_client(25, connect=8, proxy='', lane='wb-global-sub') as client:
            resp = await client.get(
                target_url,
                headers={'User-Agent': 'clash-verge/v2.0.3'},
                follow_redirects=True,
            )
    except Exception as exc:  # noqa: BLE001
        err = f'拉取订阅失败：{type(exc).__name__}: {exc}'[:240]
        st['last_sync_error'] = err
        _save_state(st)
        raise GlobalProxyError(err, status=502) from exc

    if resp.status_code != 200:
        err = f'订阅地址返回 HTTP {resp.status_code}'
        st['last_sync_error'] = err
        _save_state(st)
        raise GlobalProxyError(err, status=502)

    try:
        raw_nodes = parse_subscription_payload(resp.text)
    except GlobalProxyError as exc:
        st['last_sync_error'] = str(exc)
        _save_state(st)
        raise

    usable: list[dict[str, Any]] = []
    skipped: dict[str, int] = {}
    for node in raw_nodes:
        if convert_clash_proxy(node) is not None:
            usable.append(node)
        else:
            t = str(node.get('type') or 'unknown')
            skipped[t] = skipped.get(t, 0) + 1

    if not usable:
        err = '订阅中没有 sing-box 支持的可用节点'
        st['last_sync_error'] = err
        _save_state(st)
        raise GlobalProxyError(err, status=400)

    st['subscription_url'] = target_url
    st['nodes'] = usable
    st['skipped'] = skipped
    st['last_sync_at'] = int(time.time())
    st['last_sync_error'] = ''
    st['sub_userinfo'] = parse_sub_userinfo(resp.headers.get('subscription-userinfo'))
    # 若原手动节点已从订阅中移除，回退到自动选优
    names = {str(n['name']) for n in usable}
    if st['mode'] == 'manual' and st['selected_node'] not in names:
        st['mode'] = 'auto'
        st['selected_node'] = ''

    write_singbox_config(st)
    cn_planned = plan_cn_routes(st, usable)
    sync_upstream_cn_routes(st, cn_planned)
    _save_state(st)
    if st['enabled']:
        sync_upstream_global_proxy(True, st['socks_port'])
    return await get_public_status()


async def update_settings(body: dict[str, Any]) -> dict[str, Any]:
    """保存国际版订阅出口配置（开关、订阅链接、模式、主节点、故障转移地区等）。"""
    st = _load_state()
    need_rewrite_sb = False
    need_sync_sub = False
    want_select: str | None = None

    if 'subscription_url' in body:
        raw_url = str(body.get('subscription_url') or '').strip()
        if raw_url and URL_MASK not in raw_url:
            u = urlparse(raw_url)
            if u.scheme not in ('http', 'https') or not u.netloc:
                raise GlobalProxyError('订阅链接必须为有效的 http:// 或 https:// 地址')
            if raw_url != st['subscription_url']:
                st['subscription_url'] = raw_url
                need_sync_sub = True
        elif not raw_url:
            st['subscription_url'] = ''

    if 'enabled' in body:
        st['enabled'] = bool(body['enabled'])

    if 'mode' in body:
        mode = str(body['mode'] or 'auto').strip().lower()
        if mode not in ('auto', 'manual'):
            raise GlobalProxyError('mode 必须是 auto 或 manual')
        if mode != st['mode']:
            st['mode'] = mode
            need_rewrite_sb = True
            if mode == 'auto':
                _clear_failover()
                want_select = AUTO_TAG

    if 'selected_node' in body:
        node_name = str(body.get('selected_node') or '').strip()
        if node_name:
            valid = {str(n['name']) for n in st['nodes']}
            if valid and node_name not in valid:
                raise GlobalProxyError(f'节点 {node_name!r} 不在当前订阅列表中')
            if node_name != st['selected_node']:
                st['selected_node'] = node_name
                need_rewrite_sb = True
                _clear_failover()
            if st['mode'] == 'manual':
                want_select = node_name
        else:
            st['selected_node'] = ''
            if st['mode'] == 'manual':
                st['mode'] = 'auto'
                want_select = AUTO_TAG
                need_rewrite_sb = True

    if 'failover_enabled' in body:
        st['failover_enabled'] = bool(body['failover_enabled'])
        if not st['failover_enabled']:
            _clear_failover()

    if 'auto_failback' in body:
        st['auto_failback'] = bool(body['auto_failback'])

    if 'failover_regions' in body:
        raw_regions = body['failover_regions']
        if not isinstance(raw_regions, list):
            raise GlobalProxyError('failover_regions 必须是地区代码数组')
        cleaned = sorted({str(r).strip().upper() for r in raw_regions if str(r).strip()})
        if cleaned != st['failover_regions']:
            st['failover_regions'] = cleaned
            need_rewrite_sb = True

    if 'sync_interval_minutes' in body:
        try:
            minutes = int(body['sync_interval_minutes'])
        except (TypeError, ValueError) as exc:
            raise GlobalProxyError('同步间隔必须是整数分钟') from exc
        if minutes < 0 or minutes > 10080:
            raise GlobalProxyError('同步间隔需在 0~10080 分钟之间')
        st['sync_interval_minutes'] = minutes

    if 'probe_url' in body:
        probe_url = str(body.get('probe_url') or '').strip() or DEFAULT_PROBE_URL
        u = urlparse(probe_url)
        if u.scheme not in ('http', 'https') or not u.netloc:
            raise GlobalProxyError('探测地址必须为有效的 http:// 或 https:// 地址')
        if probe_url != st['probe_url']:
            st['probe_url'] = probe_url
            need_rewrite_sb = True

    if 'cn_routes_enabled' in body:
        next_cn = bool(body['cn_routes_enabled'])
        if next_cn != st['cn_routes_enabled']:
            st['cn_routes_enabled'] = next_cn
            need_rewrite_sb = True

    if 'cn_routes_mode' in body:
        cn_mode = str(body.get('cn_routes_mode') or 'regions').strip().lower()
        if cn_mode not in CN_ROUTE_MODES:
            raise GlobalProxyError('cn_routes_mode 必须是 regions、nodes 或 both')
        if cn_mode != st['cn_routes_mode']:
            st['cn_routes_mode'] = cn_mode
            need_rewrite_sb = True

    if need_sync_sub and st['subscription_url']:
        _save_state(st)
        return await sync_subscription(st['subscription_url'])

    if st['nodes'] and (need_rewrite_sb or not singbox_config_path().exists()):
        write_singbox_config(st)
    cn_planned = plan_cn_routes(st, st['nodes'])
    sync_upstream_cn_routes(st, cn_planned)
    _save_state(st)

    if want_select:
        await clash_select(want_select, st)

    sync_upstream_global_proxy(bool(st['enabled'] and st['nodes']), st['socks_port'])
    return await get_public_status()


def _clear_failover() -> None:
    _runtime['failover_active'] = False
    _runtime['failover_from'] = ''
    _runtime['failover_to'] = ''
    _runtime['failover_at'] = 0
    _runtime['failover_reason'] = ''
    _runtime['fail_streak'] = 0
    _runtime['recover_streak'] = 0


# ── 主动故障转移引擎 ────────────────────────────────────────────────────

async def _check_cn_node_failovers(st: dict[str, Any], proxies: dict[str, Any], *, force: bool = False) -> None:
    """对 CN 单节点线路（cn-pin-*）执行同区域自动故障转移与主节点恢复回切。"""
    cn_planned = plan_cn_routes(st, st['nodes'])
    pin_routes = [r for r in cn_planned if r.get('kind') == 'node' and r.get('failover_peers')]
    if not pin_routes:
        _runtime['cn_failovers'] = {}
        return

    primaries = list(dict.fromkeys(str(r['primary_tag']) for r in pin_routes))
    await probe_nodes(primaries)

    failed_peers: list[str] = []
    for r in pin_routes:
        primary = str(r['primary_tag'])
        if not (_runtime['delays'].get(primary) or {}).get('alive'):
            for peer in r['failover_peers']:
                if peer not in failed_peers:
                    failed_peers.append(peer)
    if failed_peers:
        await probe_nodes(failed_peers)

    cn_state: dict[str, dict[str, Any]] = _runtime.setdefault('cn_failovers', {})
    active_names = {r['name'] for r in pin_routes}
    for stale in list(cn_state):
        if stale not in active_names:
            cn_state.pop(stale, None)

    for r in pin_routes:
        rname = str(r['name'])
        sel_tag = str(r['outbound_tag'])
        bak_tag = str(r['backup_tag'])
        primary = str(r['primary_tag'])
        peers = list(r['failover_peers'])

        rec = cn_state.setdefault(rname, {
            'primary': primary,
            'fail_streak': 0,
            'recover_streak': 0,
            'failover_active': False,
            'backup_now': '',
        })
        rec['primary'] = primary
        sel_now = str((proxies.get(sel_tag) or {}).get('now') or primary)
        p_alive = bool((_runtime['delays'].get(primary) or {}).get('alive'))
        bak_now = str((proxies.get(bak_tag) or {}).get('now') or '')

        if sel_now == bak_tag:
            rec['failover_active'] = True
            rec['backup_now'] = bak_now
            if p_alive:
                rec['recover_streak'] = int(rec.get('recover_streak') or 0) + 1
                if force or rec['recover_streak'] >= FAILBACK_THRESHOLD:
                    if await _clash_select_group(sel_tag, primary, st):
                        rec['failover_active'] = False
                        rec['fail_streak'] = 0
                        rec['recover_streak'] = 0
                        rec['backup_now'] = ''
                        logger.info('CN 线路 %s 主节点 %s 已恢复，自动切回原 IP', rname, primary)
            else:
                rec['recover_streak'] = 0
        else:
            rec['failover_active'] = False
            rec['backup_now'] = ''
            rec['recover_streak'] = 0
            if p_alive:
                rec['fail_streak'] = 0
            else:
                rec['fail_streak'] = int(rec.get('fail_streak') or 0) + 1
                if force or rec['fail_streak'] >= FAILOVER_THRESHOLD:
                    healthy_peers = [
                        p for p in peers if (_runtime['delays'].get(p) or {}).get('alive')
                    ]
                    if healthy_peers:
                        await clash_probe_node(bak_tag, st)
                        if await _clash_select_group(sel_tag, bak_tag, st):
                            refreshed = await clash_proxies(st) or proxies
                            bak_now = str((refreshed.get(bak_tag) or {}).get('now') or healthy_peers[0])
                            rec['failover_active'] = True
                            rec['fail_streak'] = 0
                            rec['recover_streak'] = 0
                            rec['backup_now'] = bak_now
                            logger.warning('CN 线路 %s 主节点 %s 故障，自动切换同区备用 %s', rname, primary, bak_now)


async def check_and_failover(*, force: bool = False) -> dict[str, Any]:
    """执行一次健康检查与必要时的自动故障转移。"""
    st = _load_state()
    _runtime['last_check_at'] = int(time.time())
    if not st['enabled'] or not st['nodes']:
        return await get_public_status()

    # 定时自动同步订阅
    interval = st['sync_interval_minutes'] * 60
    if not force and interval > 0 and st['subscription_url'] and time.time() - st['last_sync_at'] >= interval:
        try:
            await sync_subscription()
            st = _load_state()
        except Exception as exc:  # noqa: BLE001
            logger.warning('国际版订阅定时同步失败（继续沿用旧节点）：%s', exc)

    proxies = await clash_proxies(st)
    if proxies is None:
        return await get_public_status()

    pool_tags, _ = failover_candidates(st['nodes'], st['failover_regions'])
    sel_now = str((proxies.get(SELECTOR_TAG) or {}).get('now') or '')

    try:
        if st['mode'] == 'auto':
            if sel_now != AUTO_TAG:
                await clash_select(AUTO_TAG, st)
            current = str((proxies.get(AUTO_TAG) or {}).get('now') or '')
            if current:
                delay = await clash_probe_node(current, st)
                if delay is None:
                    _runtime['fail_streak'] += 1
                    if force or _runtime['fail_streak'] >= FAILOVER_THRESHOLD:
                        delays = await probe_nodes(pool_tags)
                        healthy = sorted(
                            [(ms, n) for n, ms in delays.items() if ms is not None and n != current],
                            key=lambda x: x[0],
                        )
                        if healthy:
                            best_ms, best_node = healthy[0]
                            await clash_probe_node(AUTO_TAG, st)
                            await clash_proxies(st)
                            if _runtime['active_node'] == current or not _runtime['active_node']:
                                await clash_select(best_node, st)
                                _runtime['failover_active'] = True
                                _runtime['failover_from'] = current
                                _runtime['failover_to'] = best_node
                                _runtime['failover_at'] = int(time.time())
                                _runtime['failover_reason'] = f'节点 {current} 不可达，已切至 {best_node}（{best_ms}ms）'
                            logger.warning('国际版代理自动故障转移：%s -> %s (%dms)', current, best_node, best_ms)
                            _runtime['fail_streak'] = 0
                else:
                    _runtime['fail_streak'] = 0
            else:
                await probe_nodes(pool_tags)
        else:
            primary = st['selected_node']
            if primary:
                effective = _runtime['failover_to'] if _runtime['failover_active'] and _runtime['failover_to'] else primary
                if sel_now != effective:
                    await clash_select(effective, st)

                switched_back = False
                if _runtime['failover_active'] and st['auto_failback']:
                    p_delay = await clash_probe_node(primary, st)
                    if p_delay is not None:
                        _runtime['recover_streak'] += 1
                        if force or _runtime['recover_streak'] >= FAILBACK_THRESHOLD:
                            if await clash_select(primary, st):
                                logger.info('国际版代理主节点恢复，已自动切回 %s (%dms)', primary, p_delay)
                                _clear_failover()
                                await clash_proxies(st)
                                switched_back = True
                    else:
                        _runtime['recover_streak'] = 0

                if not switched_back:
                    cur_delay = await clash_probe_node(effective, st)
                    if cur_delay is not None:
                        _runtime['fail_streak'] = 0
                    else:
                        _runtime['fail_streak'] += 1
                        if st['failover_enabled'] and (force or _runtime['fail_streak'] >= FAILOVER_THRESHOLD):
                            candidates = [n for n in pool_tags if n != effective]
                            if candidates:
                                delays = await probe_nodes(candidates)
                                healthy = sorted([(ms, n) for n, ms in delays.items() if ms is not None], key=lambda x: x[0])
                                if not healthy:
                                    _runtime['failover_reason'] = '所选地区内所有备用节点均不可达'
                                else:
                                    best_ms, best_node = healthy[0]
                                    if await clash_select(best_node, st):
                                        _runtime['failover_active'] = True
                                        _runtime['failover_from'] = primary
                                        _runtime['failover_to'] = best_node
                                        _runtime['failover_at'] = int(time.time())
                                        _runtime['failover_reason'] = f'主节点 {effective} 不可达，已自动切换至 {best_node}（{best_ms}ms）'
                                        _runtime['fail_streak'] = 0
                                        _runtime['recover_streak'] = 0
                                        logger.warning('国际版代理自动故障转移：%s -> %s (%dms)', effective, best_node, best_ms)
    finally:
        await _check_cn_node_failovers(st, proxies, force=force)
    return await get_public_status()


async def _monitor_loop() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            await check_and_failover()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug('国际版代理健康检查异常：%s', exc)
        await asyncio.sleep(MONITOR_INTERVAL_SECONDS)


def start_monitor() -> None:
    global _monitor_task
    if _monitor_task is not None and not _monitor_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _monitor_task = loop.create_task(_monitor_loop(), name='wb-global-proxy-monitor')


async def stop_monitor() -> None:
    global _monitor_task
    if _monitor_task is not None:
        _monitor_task.cancel()
        try:
            await _monitor_task
        except asyncio.CancelledError:
            pass
        _monitor_task = None


# ── 对外脱敏视图 ────────────────────────────────────────────────────────

async def get_public_status(*, refresh_clash: bool = True) -> dict[str, Any]:
    st = _load_state()
    if refresh_clash and st['enabled'] and st['nodes']:
        await clash_proxies(st)

    pool_tags, region_fallback = failover_candidates(st['nodes'], st['failover_regions'])
    pool_set = set(pool_tags)

    region_counts: dict[str, int] = {}
    nodes_view: list[dict[str, Any]] = []
    for raw in st['nodes']:
        name = str(raw.get('name') or '')
        if not name:
            continue
        code, label = classify_region(name)
        region_counts[code] = region_counts.get(code, 0) + 1
        d = _runtime['delays'].get(name) or {}
        nodes_view.append({
            'name': name,
            'type': str(raw.get('type') or ''),
            'region': code,
            'region_label': label,
            'in_failover_pool': name in pool_set,
            'delay_ms': d.get('delay_ms'),
            'alive': d.get('alive'),
            'checked_at': d.get('checked_at'),
        })

    order = [c for c, _, _ in REGION_SPECS] + ['OTHER']
    available_regions = [
        {'code': code, 'label': REGION_LABELS.get(code, code), 'count': region_counts[code]}
        for code in order if code in region_counts
    ]

    cn_planned = plan_cn_routes(st, st['nodes'])
    cn_routes_view = [
        {
            'name': item['name'],
            'kind': item['kind'],
            'region': item['region'],
            'label': item['label'],
            'port': item['port'],
            'node_count': item['node_count'],
        }
        for item in cn_planned
    ]

    return {
        'enabled': bool(st['enabled']),
        'active_egress': config.wb_global_proxy_url(),
        'cn_routes_enabled': bool(st['cn_routes_enabled']),
        'cn_routes_mode': st['cn_routes_mode'],
        'cn_routes': cn_routes_view,
        'subscription_configured': bool(st['subscription_url']),
        'subscription_url': mask_subscription_url(st['subscription_url']),
        'socks_port': st['socks_port'],
        'api_port': st['api_port'],
        'mode': st['mode'],
        'selected_node': st['selected_node'],
        'failover_enabled': bool(st['failover_enabled']),
        'auto_failback': bool(st['auto_failback']),
        'failover_regions': st['failover_regions'],
        'region_fallback': region_fallback,
        'available_regions': available_regions,
        'sync_interval_minutes': st['sync_interval_minutes'],
        'probe_url': st['probe_url'],
        'last_sync_at': st['last_sync_at'],
        'last_sync_error': st['last_sync_error'],
        'sub_userinfo': st['sub_userinfo'],
        'node_count': len(nodes_view),
        'failover_pool_count': len(pool_tags),
        'skipped': st['skipped'],
        'nodes': nodes_view,
        'runtime': {
            'api_reachable': bool(_runtime['api_reachable']),
            'active_node': _runtime['active_node'],
            'auto_now': _runtime['auto_now'],
            'failover_active': bool(_runtime['failover_active']),
            'failover_from': _runtime['failover_from'],
            'failover_to': _runtime['failover_to'],
            'failover_at': _runtime['failover_at'],
            'failover_reason': _runtime['failover_reason'],
            'last_check_at': _runtime['last_check_at'],
            'cn_failovers': _runtime.get('cn_failovers') or {},
        },
    }
