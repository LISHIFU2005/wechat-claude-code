"""
Claude Code WeChat Bridge - Dashboard Server
Usage: python server.py [port]
"""
import ctypes
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import ssl
import urllib.error
import hashlib
import base64
import hmac
import secrets
import socket
import time
import urllib.request
from http.cookies import SimpleCookie
from datetime import datetime
from pathlib import Path

DATA_DIR = Path.home() / '.wechat-claude-code'
DASHBOARD_DIR = DATA_DIR / 'dashboard'
STREAM_FILE = DATA_DIR / 'stream_output.txt'
SESSION_DIR = DATA_DIR / 'sessions'
PID_FILE = DATA_DIR / 'wechat-claude-code.pid'
LOG_DIR = DATA_DIR / 'logs'
BOTS_JSON = DATA_DIR / 'bots' / 'bots.json'
BOTS_DATA_DIR = DATA_DIR / 'bots'
HANDOFF_LOG = LOG_DIR / 'handoff.log'
PROJECTS_FILE = DATA_DIR / 'projects.json'
INBOX_DIR = DATA_DIR / 'inbox'
LOCAL_PROJECT_ROOTS = [
    Path.home() / 'Documents' / 'ClaudeCode',
    Path.home() / 'Documents' / '抖音收藏转换成obsidian知识库',
    Path.home() / 'Documents',
]
DOCUMENTS_SKIP = {
    'Adobe', 'BaiduNetdiskTmp', 'Blackmagic Design', 'Battlefield V',
    'Euro Truck Simulator 2', 'Inventor Server for AutoCAD', 'KingsoftData',
    'Marvel\'s Spider-Man Remastered', 'MuMu共享文件夹', 'My Games', 'My Music',
    'My Pictures', 'My Videos', 'Road Redemption', 'Square Enix', 'The Crew 2',
    'Tomb Raider', 'WXWork', 'Obsidian Vault', '我的数据源',
}
PURPOSE_HINTS = {
    '抖音': '抖音收藏同步、下载、转写并整理为 Obsidian 知识库',
    '视频知识库': 'Obsidian 视频知识库与知识笔记',
    '微信': '微信桥接、Claude Code 远程控制与自动化',
    'Claude': 'Claude Code 技能、自动化或桥接工具',
    '徒步': '徒步路线、装备或地图相关项目',
    '闲鱼': '闲鱼商品抓取、自动回复或电商自动化',
    '跨境电商': '跨境电商工具与业务项目',
    'CAD': 'CAD 连接、绘图或工程自动化',
    '虚拟机': '虚拟机或操作系统实验项目',
    '桌宠': '桌面宠物或桌面交互工具',
    '网络': '网络连接、代理或网络诊断项目',
    '地图': '地图数据、路线规划或地图自动化项目',
    '优化': '电脑、工具或工作流优化项目',
    '整理电脑': '电脑文件、桌面或系统整理项目',
    '毕业论文': '毕业论文资料与写作项目',
}
# 永久对话归档（不受 session 的 maxHistoryLength 截断影响）
CHAT_ARCHIVE = DATA_DIR / 'chat_archive.jsonl'
CONTROL_URL = 'http://127.0.0.1:8788'
FORCE_STOP_SCRIPT = str(Path.home() / 'Documents' / 'ClaudeCode' / 'force_stop.ps1')
DESKMON_DIR = Path.home() / 'Documents' / 'ClaudeCode' / 'deskmon'
AUTH_FILE = DASHBOARD_DIR / 'auth.json'
AUTH_ITERATIONS = 240000
AUTH_SESSION_TTL = 12 * 3600
_auth_sessions = {}
_auth_lock = threading.Lock()


def _auth_record():
    try:
        data = json.loads(AUTH_FILE.read_text(encoding='utf-8'))
        if data.get('salt') and data.get('digest'):
            return data
    except Exception:
        pass
    return None


def _verify_password(password):
    record = _auth_record()
    if not record:
        return False
    try:
        salt = base64.b64decode(record['salt'])
        expected = base64.b64decode(record['digest'])
        actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt,
                                     int(record.get('iterations', AUTH_ITERATIONS)))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _session_valid(headers):
    try:
        cookie = SimpleCookie()
        cookie.load(headers.get('Cookie', ''))
        token = cookie.get('computer_manager_session')
        if not token:
            return False
        with _auth_lock:
            expires = _auth_sessions.get(token.value, 0)
            if expires <= time.time():
                _auth_sessions.pop(token.value, None)
                return False
            return True
    except Exception:
        return False


# ---- Model provider API key config (added 2026-12-24) ----
# Keys live ONLY in local model-providers.json; GET returns masked keys.
MODEL_PROVIDERS_FILE = DATA_DIR / 'model-providers.json'
CLAUDE_SETTINGS_FILE = Path.home() / '.claude' / 'settings.json'
SWITCHER_FILE = Path.home() / '.claude-model-switcher' / 'selected-session.json'
BRIDGE_DAEMON_SCRIPT = Path.home() / '.claude' / 'skills' / 'wechat-claude-code' / 'scripts' / 'daemon.ps1'

MODEL_PROVIDER_PRESETS = [
    {'id': 'deepseek-official', 'name': 'DeepSeek 官方', 'baseUrl': 'https://api.deepseek.com/anthropic', 'model': 'deepseek-flash'},
    {'id': 'zhipu-bigmodel', 'name': '智谱 BigModel', 'baseUrl': 'https://open.bigmodel.cn/api/anthropic', 'model': 'glm-5.3-flash'},
    {'id': 'ant-maas', 'name': '蚂蚁 MaaS', 'baseUrl': 'https://maas-api.antdigital.com', 'model': 'deepseek-v4.1-flash-1214'},
]


def _load_model_config():
    try:
        cfg = json.loads(MODEL_PROVIDERS_FILE.read_text(encoding='utf-8'))
        if isinstance(cfg.get('providers'), list):
            return cfg
    except Exception:
        pass
    return {'providers': [dict(p, apiKey='') for p in MODEL_PROVIDER_PRESETS], 'activeId': ''}


def _save_model_config(cfg):
    MODEL_PROVIDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    MODEL_PROVIDERS_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        os.chmod(MODEL_PROVIDERS_FILE, 0o600)
    except Exception:
        pass


def _mask_key(k):
    k = k or ''
    if len(k) <= 8:
        return '****' if k else ''
    return k[:4] + '****' + k[-4:]


def model_config_get():
    cfg = _load_model_config()
    out = []
    for p in cfg['providers']:
        q = {k: p.get(k, '') for k in ('id', 'name', 'baseUrl', 'model')}
        q['apiKeyMasked'] = _mask_key(p.get('apiKey', ''))
        q['apiKeySet'] = bool(p.get('apiKey'))
        out.append(q)
    return {'ok': True, 'providers': out, 'activeId': cfg.get('activeId', '')}


def model_config_save(data):
    cfg = _load_model_config()
    pid = str(data.get('id') or '').strip() or ('p-' + secrets.token_hex(4))
    name = str(data.get('name') or '').strip()
    baseUrl = str(data.get('baseUrl') or '').strip().rstrip('/')
    model = str(data.get('model') or '').strip()
    apiKey = str(data.get('apiKey') or '').strip()
    if not name or not baseUrl or not model:
        return {'ok': False, 'error': '名称 / Base URL / 模型名 都不能为空'}
    if not (baseUrl.startswith('http://') or baseUrl.startswith('https://')):
        return {'ok': False, 'error': 'Base URL 必须以 http:// 或 https:// 开头'}
    target = None
    for p in cfg['providers']:
        if p['id'] == pid:
            target = p
            break
    if target is None:
        target = {'id': pid}
        cfg['providers'].append(target)
    target.update({'name': name, 'baseUrl': baseUrl, 'model': model})
    if apiKey:  # empty = keep existing key
        target['apiKey'] = apiKey
    _save_model_config(cfg)
    return {'ok': True, 'id': pid}


def model_config_delete(data):
    cfg = _load_model_config()
    pid = str(data.get('id') or '')
    cfg['providers'] = [p for p in cfg['providers'] if p['id'] != pid]
    if cfg.get('activeId') == pid:
        cfg['activeId'] = ''
    _save_model_config(cfg)
    return {'ok': True}


def model_config_test(data):
    baseUrl = str(data.get('baseUrl') or '').strip().rstrip('/')
    apiKey = str(data.get('apiKey') or '').strip()
    model = str(data.get('model') or '').strip()
    if not apiKey:  # fall back to stored key
        for p in _load_model_config()['providers']:
            if p['id'] == str(data.get('id') or ''):
                if not baseUrl:
                    baseUrl = p.get('baseUrl', '')
                if not model:
                    model = p.get('model', '')
                apiKey = p.get('apiKey', '')
                break
    if not (baseUrl and apiKey and model):
        return {'ok': False, 'error': 'Base URL / API Key / 模型名缺一不可'}
    body = json.dumps({'model': model, 'max_tokens': 32,
                       'messages': [{'role': 'user', 'content': 'ping'}]}).encode('utf-8')
    req = urllib.request.Request(baseUrl + '/v1/messages', data=body, method='POST')
    req.add_header('Authorization', 'Bearer ' + apiKey)
    req.add_header('anthropic-version', '2023-06-01')
    req.add_header('Content-Type', 'application/json')
    t0 = time.time()
    try:
        ctx = ssl.create_default_context()
        try:
            ctx.load_default_certs()
        except Exception:
            pass
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            text = r.read().decode('utf-8', 'replace')
            latency = int((time.time() - t0) * 1000)
            sample = ''
            try:
                j = json.loads(text)
                for blk in j.get('content', []):
                    if blk.get('type') in ('text', 'thinking'):
                        sample = (blk.get('text') or blk.get('thinking') or '')[:40]
                        break
            except Exception:
                sample = text[:40]
            return {'ok': True, 'latencyMs': latency, 'status': 200, 'sample': sample}
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'replace')[:160]
        return {'ok': False, 'status': e.code, 'error': 'HTTP ' + str(e.code) + ' ' + detail, 'latencyMs': int((time.time() - t0) * 1000)}
    except Exception as e:
        return {'ok': False, 'error': str(e)[:200], 'latencyMs': int((time.time() - t0) * 1000)}


MODEL_ENV_KEYS = [
    'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_MODEL',
    'ANTHROPIC_DEFAULT_OPUS_MODEL', 'ANTHROPIC_DEFAULT_OPUS_MODEL_NAME',
    'ANTHROPIC_DEFAULT_SONNET_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL_NAME',
    'ANTHROPIC_DEFAULT_FABLE_MODEL', 'ANTHROPIC_DEFAULT_FABLE_MODEL_NAME',
    'ANTHROPIC_DEFAULT_HAIKU_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL',
]


def model_config_activate(data):
    pid = str(data.get('id') or '')
    cfg = _load_model_config()
    provider = next((p for p in cfg['providers'] if p['id'] == pid), None)
    if not provider:
        return {'ok': False, 'error': '找不到该供应商，先保存再启用'}
    if not provider.get('apiKey'):
        return {'ok': False, 'error': '该供应商还没填 API Key'}
    model = provider['model']
    vals = {
        'ANTHROPIC_BASE_URL': provider['baseUrl'],
        'ANTHROPIC_AUTH_TOKEN': provider['apiKey'],
        'ANTHROPIC_MODEL': model,
        'ANTHROPIC_DEFAULT_OPUS_MODEL': model,
        'ANTHROPIC_DEFAULT_OPUS_MODEL_NAME': model,
        'ANTHROPIC_DEFAULT_SONNET_MODEL': model,
        'ANTHROPIC_DEFAULT_SONNET_MODEL_NAME': model,
        'ANTHROPIC_DEFAULT_FABLE_MODEL': model,
        'ANTHROPIC_DEFAULT_FABLE_MODEL_NAME': model,
        'ANTHROPIC_DEFAULT_HAIKU_MODEL': model,
        'CLAUDE_CODE_SUBAGENT_MODEL': model,
    }
    # 0) backup current settings + switcher before overwriting
    try:
        bk_dir = Path.home() / '.claude' / 'provider-switch-backup' / ('dashboard-' + time.strftime('%Y%m%d-%H%M%S'))
        bk_dir.mkdir(parents=True, exist_ok=True)
        if CLAUDE_SETTINGS_FILE.exists():
            shutil.copy2(CLAUDE_SETTINGS_FILE, bk_dir / 'settings.json')
        if SWITCHER_FILE.exists():
            shutil.copy2(SWITCHER_FILE, bk_dir / 'selected-session.json')
    except Exception:
        pass
    # 1) ~/.claude/settings.json env block
    try:
        settings = json.loads(CLAUDE_SETTINGS_FILE.read_text(encoding='utf-8'))
    except Exception:
        settings = {}
    env = settings.setdefault('env', {})
    env.update(vals)
    CLAUDE_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    CLAUDE_SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
    # 2) Windows user env vars (setx); skipped in sandbox
    if not os.environ.get('MK_SANDBOX'):
        for k, v in vals.items():
            try:
                subprocess.Popen(['setx', k, v], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
    # 3) model-switcher
    try:
        sw = json.loads(SWITCHER_FILE.read_text(encoding='utf-8'))
    except Exception:
        sw = {}
    sw.update({'Provider': 'Custom', 'Label': provider['name'] + ' / ' + model,
               'BaseUrl': provider['baseUrl'], 'Model': model, 'SmallModel': model})
    SWITCHER_FILE.parent.mkdir(parents=True, exist_ok=True)
    SWITCHER_FILE.write_text(json.dumps(sw, ensure_ascii=False, indent=2), encoding='utf-8')
    # 4) mark active
    cfg['activeId'] = pid
    _save_model_config(cfg)
    return {'ok': True, 'label': provider['name'] + ' / ' + model,
            'needsRestart': True, 'hint': '已写入配置，点「重启微信桥接」后生效'}


def restart_bridge(data=None):
    """Schedule a delayed bridge restart (runs 2s later in a hidden PowerShell so the HTTP response returns first)."""
    if not BRIDGE_DAEMON_SCRIPT.exists():
        return {'ok': False, 'error': '找不到 daemon.ps1'}
    log_file = LOG_DIR / 'update-restart.log'
    ps = ("Start-Sleep -Seconds 2; & '" + str(BRIDGE_DAEMON_SCRIPT).replace("'", "''")
          + "' restart *> '" + str(log_file).replace("'", "''") + "'")
    try:
        subprocess.Popen(
            ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-Command', ps],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except Exception as exc:
        return {'ok': False, 'error': str(exc)}
    return {'ok': True, 'hint': '2 秒后重启微信桥接，等 5~10 秒再发消息'}

# ---- end model provider config ----


def _deskmon_module():
    try:
        import importlib.util
        path = DESKMON_DIR / 'dashboard.py'
        spec = importlib.util.spec_from_file_location('deskmon_dashboard', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def read_stream():
    try:
        return STREAM_FILE.read_text(encoding='utf-8')
    except Exception:
        return None


def read_session():
    try:
        files = sorted(SESSION_DIR.glob('*.json'),
                       key=lambda f: f.stat().st_mtime, reverse=True)
        if files:
            return json.loads(files[0].read_text(encoding='utf-8'))
    except Exception:
        pass
    return None


# ===== 永久对话归档 =====
# session.json 里的 chatHistory 会被 maxHistoryLength 截断（默认 100 条），
# 这里每来一条新消息就追加写入归档文件，保证历史永不丢失。

_archive_lock = threading.Lock()
_archive_seen = None
_archive_count = None  # 归档总条数缓存，避免每秒全量读文件


def _msg_fingerprint(msg):
    raw = '|'.join([
        str(msg.get('timestamp', '')),
        str(msg.get('role', '')),
        str(msg.get('content', '')),
    ])
    return hashlib.md5(raw.encode('utf-8', 'replace')).hexdigest()


def _load_archive_index():
    global _archive_seen, _archive_count
    if _archive_seen is None:
        seen = set()
        try:
            if CHAT_ARCHIVE.exists():
                with CHAT_ARCHIVE.open('r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            fp = json.loads(line).get('_fp')
                            if fp:
                                seen.add(fp)
                        except Exception:
                            pass
        except Exception:
            pass
        _archive_seen = seen
        _archive_count = len(seen)
    return _archive_seen


def archive_total():
    _load_archive_index()
    return _archive_count or 0


def archive_chat_history(session):
    """把 session 里的对话增量追加到永久归档，返回新增条数"""
    global _archive_count
    if not session:
        return 0
    history = session.get('chatHistory') or []
    if not history:
        return 0
    seen = _load_archive_index()
    added = 0
    try:
        with _archive_lock:
            with CHAT_ARCHIVE.open('a', encoding='utf-8') as f:
                for m in history:
                    if not isinstance(m, dict):
                        continue
                    fp = _msg_fingerprint(m)
                    if fp in seen:
                        continue
                    seen.add(fp)
                    f.write(json.dumps({
                        '_fp': fp,
                        'timestamp': m.get('timestamp'),
                        'role': m.get('role'),
                        'content': m.get('content'),
                        'archived_at': datetime.now().isoformat(),
                    }, ensure_ascii=False) + '\n')
                    added += 1
        if added:
            _archive_count = (_archive_count or 0) + added
    except Exception:
        return 0
    return added


def read_chat_archive(offset=0, limit=None, search=None):
    items = []
    try:
        if CHAT_ARCHIVE.exists():
            with CHAT_ARCHIVE.open('r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if search and search.lower() not in str(obj.get('content', '')).lower():
                        continue
                    items.append({
                        'timestamp': obj.get('timestamp'),
                        'role': obj.get('role'),
                        'content': obj.get('content'),
                    })
    except Exception:
        pass
    items.sort(key=lambda x: str(x.get('timestamp') or ''))
    total = len(items)
    if limit is not None:
        items = items[offset:offset + limit]
    elif offset:
        items = items[offset:]
    return {'total': total, 'count': len(items), 'messages': items}


def export_chat_archive():
    """导出全部归档为可读文本，返回保存路径"""
    data = read_chat_archive()
    out = DATA_DIR / ('chat_history_full_%s.txt' % datetime.now().strftime('%Y%m%d_%H%M%S'))
    try:
        with out.open('w', encoding='utf-8') as f:
            f.write('微信桥接 · 完整对话归档（共 %d 条）\n' % data['total'])
            f.write('导出时间: %s\n' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
            f.write('=' * 60 + '\n\n')
            for m in data['messages']:
                role = '👤 你' if m.get('role') == 'user' else '🤖 Claude'
                f.write('[%s] %s\n%s\n%s\n\n' % (
                    m.get('timestamp') or '', role, m.get('content') or '', '-' * 40))
        return str(out)
    except Exception:
        return None


def pid_alive(pid):
    """用 OpenProcess 判断进程是否活着（比每次起 tasklist 快 100 倍）"""
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def check_pid_file(pid_path):
    try:
        if not pid_path.exists():
            return (False, None)
        raw = pid_path.read_bytes()
        bom = b'\xef\xbb\xbf'
        if raw.startswith(bom):
            raw = raw[len(bom):]
        pid = int(raw.decode('ascii').strip())
        # 先走快速的 OpenProcess；拿不到句柄再用 tasklist 复核一次
        if pid_alive(pid):
            return (True, pid)
        result = subprocess.run(
            ['tasklist', '/FI', 'PID eq ' + str(pid), '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=5, shell=True,
            errors='ignore'
        )
        if str(pid) in (result.stdout or ''):
            return (True, pid)
    except Exception:
        pass
    return (False, None)


def check_daemon():
    running, pid = check_pid_file(PID_FILE)
    return {'running': running, 'pid': pid}


def get_process_info(pid):
    """Get detailed process info for a PID (Windows, without psutil)."""
    if not pid:
        return None
    try:
        result = subprocess.run(
            ['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH', '/V'],
            capture_output=True, text=True, timeout=5, shell=True, errors='ignore'
        )
        if str(pid) in result.stdout:
            parts = result.stdout.strip().strip('"').split('","')
            if len(parts) >= 6:
                mem_kb = parts[4].replace(' K', '').replace(',', '').strip()
                try:
                    mem_mb = round(int(mem_kb) / 1024, 1)
                except ValueError:
                    mem_mb = 0
                return {
                    'pid': pid,
                    'name': parts[0],
                    'memory_mb': mem_mb,
                    'status': parts[5] if len(parts) > 5 else 'Running',
                }
    except Exception:
        pass
    return None


_disk_cache = {'ts': 0, 'data': []}


def get_disk_info():
    """磁盘容量：纯 Python 实现（原来每次启一个 powershell，要 0.8 秒）"""
    now = time.time()
    if _disk_cache['data'] and now - _disk_cache['ts'] < 60:
        return _disk_cache['data']
    disks = []
    try:
        kernel32 = ctypes.windll.kernel32
        mask = kernel32.GetLogicalDrives()
        gb = 1024 ** 3
        for i in range(26):
            if not (mask & (1 << i)):
                continue
            drive = '%s:\\' % chr(65 + i)
            try:
                if kernel32.GetDriveTypeW(drive) != 3:  # 3 = DRIVE_FIXED
                    continue
                total, used, free = shutil.disk_usage(drive)
            except Exception:
                continue
            if total <= 0:
                continue
            disks.append({
                'mount': '%s:' % chr(65 + i),
                'total_gb': round(total / gb, 1),
                'free_gb': round(free / gb, 1),
                'used_gb': round(used / gb, 1),
                'percent': round(used / total * 100, 1),
            })
    except Exception:
        pass
    if disks:
        _disk_cache['ts'] = now
        _disk_cache['data'] = disks
    return disks or _disk_cache['data']


def count_errors_today(log_file):
    """Count ERROR lines in a log file from today."""
    try:
        today = datetime.now().strftime('%Y-%m-%d')
        pattern = re.compile(rf'{re.escape(today)}.*ERROR')
        count = 0
        with open(log_file, 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                if pattern.search(line):
                    count += 1
        return count
    except Exception:
        return None


def get_last_message_time(log_file):
    """Get timestamp of last message (sent or received) from bridge log."""
    try:
        # Read log backwards to find last message line
        with open(log_file, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            chunk_size = 8192
            pos = max(0, size - 1024 * 1024)  # last 1MB
            f.seek(pos)
            data = f.read().decode('utf-8', errors='ignore')
            lines = data.split('\n')
            # Find last line with 'Sending' or 'received' or 'message'
            for line in reversed(lines):
                if any(kw in line for kw in ['Sending text', 'Text message sent', 'API response', 'message_id']):
                    match = re.match(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})', line)
                    if match:
                        return match.group(1)
            # Fallback: any line with timestamp
            for line in reversed(lines):
                match = re.match(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})', line)
                if match:
                    return match.group(1)
    except Exception:
        pass
    return None


def get_today_log():
    """Get today's bridge log filename."""
    today = datetime.now().strftime('%Y-%m-%d')
    log_file = LOG_DIR / f'bridge-{today}.log'
    if log_file.exists():
        return log_file
    return None


# 项目管理数据缓存：
# projects.json 可能正被桥接进程改写（写到一半是半截 JSON），
# 以前的实现一读失败就返回空列表，前端于是闪一下"未读到项目数据"。
# 现在改为：解析失败先重试，仍失败就用上一次成功的结果兜底，前端不会闪。
_projects_cache = {'mtime': None, 'size': None, 'data': None}


def _load_projects_once():
    raw = PROJECTS_FILE.read_text(encoding='utf-8')
    return json.loads(raw)


def _write_projects(data):
    """Atomically update the tracker so a dashboard click cannot corrupt projects.json."""
    PROJECTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = PROJECTS_FILE.with_suffix('.json.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, PROJECTS_FILE)


def discover_local_projects():
    """Find real local project folders without pretending they are active tasks."""
    discovered = []
    skip = {'.git', 'node_modules', '__pycache__', 'backups', 'logs', 'shots', 'recordings'} | DOCUMENTS_SKIP

    def purpose(path):
        for key, value in PURPOSE_HINTS.items():
            if key.lower() in path.name.lower():
                return value
        for marker in ('README.md', 'CLAUDE.md', 'AGENTS.md'):
            marker_path = path / marker
            try:
                if marker_path.exists():
                    first = marker_path.read_text(encoding='utf-8', errors='ignore')[:1200]
                    heading = next((line.strip('# ').strip() for line in first.splitlines() if line.strip()), '')
                    if heading:
                        return heading[:100]
            except OSError:
                pass
        return '本地项目目录，建议先检查 README、日志和最近修改文件'

    def looks_like_project(path):
        try:
            names = {p.name.lower() for p in path.iterdir() if p.is_file()}
        except OSError:
            return False
        markers = {'readme.md', 'claude.md', 'agents.md', 'package.json', 'pyproject.toml',
                   'requirements.txt', 'cargo.toml', 'pom.xml', '.gitignore'}
        if names & markers:
            return True
        return any(name.endswith(('.py', '.ps1', '.ts', '.js', '.md', '.json')) for name in names)

    for root in LOCAL_PROJECT_ROOTS:
        try:
            if not root.exists() or not root.is_dir():
                continue
            for child in root.iterdir():
                if not child.is_dir() or child.name.startswith('.') or child.name in skip:
                    continue
                if root.name == 'Documents' and not looks_like_project(child):
                    continue
                try:
                    stat = child.stat()
                    discovered.append({
                        'name': child.name,
                        'path': str(child),
                        'root': str(root),
                        'purpose': purpose(child),
                        'created': datetime.fromtimestamp(stat.st_ctime).isoformat(),
                        'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                        'kind': 'local-folder',
                    })
                except OSError:
                    continue
        except OSError:
            continue
    unique = {item['path'].lower(): item for item in discovered}
    return sorted(unique.values(), key=lambda x: x.get('modified', ''), reverse=True)


def get_projects():
    """Load projects from projects.json, sorted by tokens desc.（带缓存 / 重试 / 兜底）"""
    if not PROJECTS_FILE.exists():
        # 文件还没生成：如果之前读到过，继续用缓存；否则明确告知前端
        if _projects_cache['data'] is not None:
            out = dict(_projects_cache['data'])
            out.update({'ok': True, 'stale': True, 'reason': 'missing'})
            return out
        return {'ok': False, 'projects': [], 'totalTokens': 0,
                'reason': 'missing', 'detail': 'projects.json 不存在'}

    try:
        stat = PROJECTS_FILE.stat()
        ckey = (stat.st_mtime, stat.st_size)
    except Exception:
        ckey = None

    if (ckey is not None and ckey == _projects_cache['mtime'] and
            _projects_cache['data'] is not None and
            time.time() - _projects_cache['data'].get('_localScanAt', 0) < 5):
        return dict(_projects_cache['data'])

    last_error = None
    for attempt in range(3):
        try:
            data = _load_projects_once()
            projects = data.get('projects') or []
            if not isinstance(projects, list):
                raise ValueError('projects 字段不是数组')
            projects = [p for p in projects if isinstance(p, dict)]
            projects.sort(key=lambda p: p.get('tokens', 0) or 0, reverse=True)
            result = {
                'ok': True,
                'stale': False,
                'projects': projects,
                'localProjects': discover_local_projects(),
                'trackedCount': len(projects),
                'totalTokens': sum((p.get('tokens', 0) or 0) for p in projects),
                'updated': datetime.fromtimestamp(stat.st_mtime).isoformat() if ckey else None,
                '_localScanAt': time.time(),
            }
            _projects_cache.update({'mtime': ckey, 'data': result})
            return dict(result)
        except Exception as e:
            last_error = e
            time.sleep(0.03 * (attempt + 1))

    # 三次都失败：优先用上次成功的数据，前端保持原样不闪烁
    if _projects_cache['data'] is not None:
        out = dict(_projects_cache['data'])
        out.update({'ok': True, 'stale': True, 'reason': 'parse_failed'})
        return out
    return {'ok': False, 'projects': [], 'totalTokens': 0,
            'reason': 'parse_failed', 'detail': str(last_error)}


def enqueue_dashboard_task(data, action):
    """Write a task for the bridge watcher and return a durable queue id."""
    try:
        project = data.get('project', 'unknown')
        prompt = data.get('prompt', '')
        if not prompt:
            return {'ok': False, 'error': '提示词不能为空'}
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        inbox_file = INBOX_DIR / f'dashboard_task_{timestamp}.json'
        temp_file = inbox_file.with_suffix('.tmp')
        temp_file.write_text(json.dumps({
            'type': 'dashboard_task',
            'action': action,
            'project': project,
            'prompt': prompt,
            'timestamp': datetime.now().isoformat(),
        }, ensure_ascii=False), encoding='utf-8')
        os.replace(temp_file, inbox_file)
        return {'ok': True, 'queued': True, 'file': inbox_file.name,
                'message': '已进入桥接任务队列'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


def push_optimize(data):
    return enqueue_dashboard_task(data, 'optimize')


def register_project(data):
    path_text = str(data.get('path', '')).strip()
    if not path_text:
        return {'ok': False, 'error': '项目路径不能为空'}
    try:
        path = Path(path_text).resolve()
    except Exception:
        return {'ok': False, 'error': '项目路径无效'}
    allowed = False
    for root in LOCAL_PROJECT_ROOTS:
        try:
            path.relative_to(root.resolve())
            allowed = True
            break
        except ValueError:
            pass
    if not allowed or not path.is_dir():
        return {'ok': False, 'error': '只能追踪允许目录下的本地项目文件夹'}
    try:
        data_file = json.loads(PROJECTS_FILE.read_text(encoding='utf-8')) if PROJECTS_FILE.exists() else {'projects': []}
        projects = data_file.setdefault('projects', [])
        existing = next((p for p in projects if str(p.get('path', '')).lower() == str(path).lower()), None)
        if existing:
            return {'ok': True, 'created': False, 'project': existing}
        project_id = 'local-' + hashlib.sha1(str(path).encode('utf-8')).hexdigest()[:10]
        project = {
            'id': project_id,
            'name': str(data.get('name') or path.name),
            'description': '从本地项目目录加入追踪',
            'status': 'pending',
            'tokens': 0,
            'lastPrompt': '请先检查项目当前真实状态，再继续未完成工作。',
            'path': str(path),
            'source': 'local-discovery',
            'updated': datetime.now().isoformat(),
        }
        projects.append(project)
        _write_projects(data_file)
        _projects_cache.update({'mtime': None, 'data': None})
        return {'ok': True, 'created': True, 'project': project}
    except Exception as exc:
        return {'ok': False, 'error': str(exc)}


def update_project_status(data):
    allowed = {'completed', 'in_progress', 'pending', 'paused'}
    project_id = str(data.get('id', '')).strip()
    status = str(data.get('status', '')).strip()
    if not project_id or status not in allowed:
        return {'ok': False, 'error': '项目或状态无效'}
    try:
        payload = json.loads(PROJECTS_FILE.read_text(encoding='utf-8'))
        for project in payload.get('projects', []):
            if str(project.get('id')) == project_id:
                project['status'] = status
                project['updated'] = datetime.now().isoformat()
                _write_projects(payload)
                _projects_cache.update({'mtime': None, 'data': None})
                return {'ok': True, 'project': project}
        return {'ok': False, 'error': '项目不存在'}
    except Exception as exc:
        return {'ok': False, 'error': str(exc)}


_health_cache = {'ts': 0, 'data': None}
_system_cache = {'ts': 0, 'data': None}
_cpu_sample = None


def _filetime_value(value):
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _cpu_percent():
    global _cpu_sample
    try:
        class FILETIME(ctypes.Structure):
            _fields_ = [('dwLowDateTime', ctypes.c_uint32), ('dwHighDateTime', ctypes.c_uint32)]
        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        current = (_filetime_value(idle), _filetime_value(kernel), _filetime_value(user))
        if _cpu_sample is None:
            _cpu_sample = current
            return None
        old = _cpu_sample
        _cpu_sample = current
        idle_delta = current[0] - old[0]
        total_delta = (current[1] + current[2]) - (old[1] + old[2])
        return round(max(0.0, min(100.0, 100.0 * (1 - idle_delta / total_delta))), 1) if total_delta else None
    except Exception:
        return None


def _memory_info():
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return {}
        gb = 1024 ** 3
        return {'percent': int(status.dwMemoryLoad), 'total_gb': round(status.ullTotalPhys / gb, 1), 'free_gb': round(status.ullAvailPhys / gb, 1), 'used_gb': round((status.ullTotalPhys - status.ullAvailPhys) / gb, 1)}
    except Exception:
        return {}


def _port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.15):
            return True
    except OSError:
        return False


def _service_ports():
    # 8788（桥接控制口）可能落在 Windows 保留端口段里起不来，改用守护进程 PID 判断桥接是否在线
    return {
        '18765': _port_open(18765),
        '8788': bool(check_daemon().get('running')),
        '8798': _port_open(8798),
        '8766': _port_open(8766),
    }


def get_system_snapshot():
    now = time.time()
    if _system_cache['data'] and now - _system_cache['ts'] < 3:
        return dict(_system_cache['data'])
    try:
        process_result = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'], capture_output=True, text=True, timeout=5, shell=True, errors='ignore')
        process_count = len([line for line in (process_result.stdout or '').splitlines() if line.strip() and not line.startswith('INFO:')])
    except Exception:
        process_count = None
    uptime_seconds = None
    try:
        uptime_seconds = int(ctypes.windll.kernel32.GetTickCount64() / 1000)
    except Exception:
        pass
    data = {'timestamp': datetime.now().isoformat(), 'cpu_percent': _cpu_percent(), 'memory': _memory_info(), 'process_count': process_count, 'uptime_seconds': uptime_seconds, 'ports': _service_ports(), 'disks': get_disk_info()}
    _system_cache.update({'ts': now, 'data': data})
    return data


def get_health():
    """Comprehensive health check.（3 秒缓存：前端 5 秒刷一次，不必每次都真算）"""
    now = time.time()
    if _health_cache['data'] and now - _health_cache['ts'] < 3:
        cached = dict(_health_cache['data'])
        cached['timestamp'] = datetime.now().isoformat()
        return cached

    health = {'timestamp': datetime.now().isoformat(), 'checks': {}}

    # 1. Daemon
    running, pid = check_pid_file(PID_FILE)
    pinfo = get_process_info(pid) if (running and pid) else None
    health['checks']['daemon'] = {
        'running': running,
        'pid': pid,
        'info': pinfo,
    }

    # 2. Disk
    health['checks']['disks'] = get_disk_info()

    # 3. Bridge log health (today)
    today_log = get_today_log()
    if today_log:
        errors = count_errors_today(today_log)
        last_msg = get_last_message_time(today_log)
        # Count total lines and size
        try:
            total_lines = sum(1 for _ in open(today_log, 'r', encoding='utf-8', errors='ignore'))
            size_bytes = today_log.stat().st_size
        except Exception:
            total_lines = None
            size_bytes = None
        health['checks']['log'] = {
            'file': str(today_log),
            'name': today_log.name,
            'size_kb': round(size_bytes / 1024, 1) if size_bytes else None,
            'total_lines': total_lines,
            'errors_today': errors,
            'last_message_time': last_msg,
        }
    else:
        health['checks']['log'] = {'error': 'no log file for today'}

    # 4. Session
    session = read_session()
    if session:
        history = session.get('chatHistory', [])
        health['checks']['session'] = {
            'state': session.get('state', 'unknown'),
            'message_count': len(history),
            'last_user_msg': None,
        }
        for msg in reversed(history):
            if msg.get('role') == 'user':
                content = msg.get('content', '')
                health['checks']['session']['last_user_msg'] = content[:100]
                break

    # 5. Handoff log (last 15 lines)
    if HANDOFF_LOG.exists():
        try:
            lines = HANDOFF_LOG.read_text(encoding='utf-8').strip().split('\n')
            health['checks']['handoff'] = {
                'last_lines': lines[-15:],
                'total_lines': len(lines),
            }
        except Exception:
            health['checks']['handoff'] = {'error': 'read failed'}

    # Overall status
    if running and health['checks'].get('log', {}).get('last_message_time'):
        health['status'] = 'healthy'
    elif running:
        health['status'] = 'degraded'
    else:
        health['status'] = 'down'

    _health_cache['ts'] = now
    _health_cache['data'] = health
    return health


_log_lines_cache = {}


def list_logs():
    """List all bridge log files with metadata.（行数按 mtime+size 缓存，避免每次逐行数几千行）"""
    logs = []
    if LOG_DIR.exists():
        for f in sorted(LOG_DIR.glob('bridge-*.log'), reverse=True):
            try:
                stat = f.stat()
                ckey = (str(f), stat.st_mtime, stat.st_size)
                if ckey in _log_lines_cache:
                    lines = _log_lines_cache[ckey]
                else:
                    lines = None
                    try:
                        with open(f, 'r', encoding='utf-8', errors='ignore') as lf:
                            lines = sum(1 for _ in lf)
                    except Exception:
                        pass
                    _log_lines_cache[ckey] = lines
                logs.append({
                    'name': f.name,
                    'size_kb': round(stat.st_size / 1024, 1),
                    'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    'lines': lines,
                })
            except Exception:
                logs.append({'name': f.name, 'error': 'stat failed'})
    return logs


def read_log_tail(filename, lines=500, search=None):
    """Read tail of a log file, optionally filtered by search string."""
    # Security: only allow files in LOG_DIR
    filepath = (LOG_DIR / filename).resolve()
    if not str(filepath).startswith(str(LOG_DIR.resolve())):
        return {'error': 'Access denied'}
    if not filepath.exists():
        return {'error': 'File not found'}

    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            all_lines = f.readlines()

        if search:
            all_lines = [l for l in all_lines if search.lower() in l.lower()]

        result_lines = all_lines[-lines:] if len(all_lines) > lines else all_lines

        return {
            'name': filepath.name,
            'total_lines': len(all_lines),
            'shown_lines': len(result_lines),
            'search': search,
            'content': ''.join(result_lines),
        }
    except Exception as e:
        return {'error': str(e)}


def list_bots():
    bots = {}
    try:
        if BOTS_JSON.exists():
            bots = json.loads(BOTS_JSON.read_text(encoding='utf-8'))
    except Exception:
        pass

    result = []
    for name, info in bots.items():
        bot_dir = BOTS_DATA_DIR / name
        pid_file = bot_dir / 'daemon.pid'
        running, pid = check_pid_file(pid_file)

        session = None
        try:
            session_dir = bot_dir / 'sessions'
            files = sorted(session_dir.glob('*.json'),
                           key=lambda f: f.stat().st_mtime, reverse=True)
            if files:
                session = json.loads(files[0].read_text(encoding='utf-8'))
        except Exception:
            pass

        result.append({
            'name': name,
            'description': info.get('description', ''),
            'icon': info.get('icon', ''),
            'running': running,
            'pid': pid,
            'state': session.get('state', 'unknown') if session else 'unknown',
            'historyCount': len(session.get('chatHistory', [])) if session else 0,
        })
    return result


LINK_INGEST_PROMPT_HEAD = (
    "[链接入库·电脑管家] 用户刚从电脑管家面板提交了要存进 Obsidian 的链接，请解析并写成知识笔记，"
    "完成后用一条简短微信消息回复（笔记标题、主题、路径）："
)
LINK_INGEST_PROMPT_FLOW = "\n".join([
    r"平台流程（项目根目录 <项目根目录>，Vault <Obsidian Vault>）：",
    r'1) YouTube（youtube.com / youtu.be）→ 跑 .agents\skills\youtube-to-obsidian\scripts\fetch_youtube.py "<url>"（会自动用 .youtube-cache\youtube_cookies.txt 和 --js-runtimes node 拿字幕）→ 按方案 B 写 知识库\<主题>\<对象>｜<结论>【YouTube】.md → node scripts\rebuild_topic_nav_20261220.js → 断链检查。',
    r"2) 抖音（v.douyin.com / douyin.com）→ 单条链接流程：curl -sIL 短链取 aweme_id → .downloads\TikTokDownloader-src\.venv\Scripts\python.exe scripts\douyin_signed_download.py <id> → D:\Python312\python.exe scripts\transcribe_media.py 转写 → 方案 B 笔记【抖音】→ rebuild_topic_nav → 删 media 的 mp4。",
    r"3) 微信公众号（mp.weixin.qq.com）→ 按 ~/.claude/skills/wechat-to-obsidian 抓原文，图片放 附件\微信公众号\，写方案 B 笔记（type: wechat-knowledge，标题带【微信】）→ rebuild_topic_nav。",
    r'4) X/Twitter（x.com / twitter.com）→ 跑 D:\Python312\python.exe scripts\x_fetch.py "<url>" 抓推文正文（结果在 .x-cache\<id>\result.json）→ 写方案 B 笔记（标题带【推特】）→ rebuild_topic_nav。',
    r"5) 其他平台 → 如实回复暂不支持该平台，不要编内容。",
    r"写之前先查重：source（或 douyin_id）已在知识库里的不要重复写。笔记格式参考 知识库 里最近的【抖音】/【YouTube】/【微信】笔记（方案 B）。",
])


def _extract_links(text):
    return re.findall(r'https?://[^\s<>"\')）]+', text or '')


def build_link_ingest_prompt(links):
    return "\n".join([LINK_INGEST_PROMPT_HEAD, "", "\n".join(links), "", LINK_INGEST_PROMPT_FLOW])


def ingest_links(data):
    text = str(data.get('links') or data.get('text') or '').strip()
    if not text:
        return {'ok': False, 'error': '请先把链接粘进来'}
    links = _extract_links(text)
    if not links:
        return {'ok': False, 'error': '没有识别到 http(s) 链接'}
    prompt = build_link_ingest_prompt(links)
    return enqueue_dashboard_task({'project': '视频知识库', 'prompt': prompt}, 'link_ingest')


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DASHBOARD_DIR), **kwargs)

    def _is_public(self, path):
        return path in ('/login.html', '/api/login', '/favicon.ico')

    def _require_auth(self, path):
        if self._is_public(path) or _session_valid(self.headers):
            return True
        if path.startswith('/api/'):
            self.serve_json({'ok': False, 'error': 'unauthorized'}, status=401)
        else:
            self.send_response(302)
            self.send_header('Location', '/login.html')
            self.end_headers()
        return False

    def handle_login(self):
        try:
            length = min(int(self.headers.get('Content-Length', 0)), 8192)
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            password = str(data.get('password', ''))
        except Exception:
            password = ''
        if not _verify_password(password):
            self.serve_json({'ok': False, 'error': '密码错误'}, status=401)
            return
        token = secrets.token_urlsafe(32)
        with _auth_lock:
            _auth_sessions[token] = time.time() + AUTH_SESSION_TTL
        body = json.dumps({'ok': True}, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Set-Cookie', f'computer_manager_session={token}; HttpOnly; SameSite=Strict; Max-Age={AUTH_SESSION_TTL}; Path=/')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?')[0]
        if not self._require_auth(path):
            return
        params = {}
        if '?' in self.path:
            from urllib.parse import parse_qs, urlparse
            params = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

        if path == '/api/stream':
            self.serve_stream()
        elif path == '/api/session':
            session = read_session()
            # 每次读取都做一次增量归档，保证历史永久留存
            try:
                new = archive_chat_history(session)
                if session is not None:
                    session = dict(session)
                    session['_archivedNew'] = new
                    session['_archiveTotal'] = archive_total()
            except Exception:
                pass
            self.serve_json(session)
        elif path == '/api/daemon':
            self.serve_json(check_daemon())
        elif path == '/api/bots':
            self.serve_json(list_bots())
        elif path == '/api/health':
            self.serve_json(get_health())
        elif path == '/api/system':
            self.serve_json(get_system_snapshot())
        elif path == '/api/projects':
            self.serve_json(get_projects())
        elif path == '/api/model-config':
            self.serve_json(model_config_get())
        elif path == '/api/chat-archive':
            limit = params.get('limit', None)
            limit = int(limit) if limit else None
            offset = int(params.get('offset', 0))
            self.serve_json(read_chat_archive(offset=offset, limit=limit,
                                              search=params.get('search', None)))
        elif path == '/api/chat-export':
            out = export_chat_archive()
            self.serve_json({'ok': bool(out), 'file': out})
        elif path == '/api/logs':
            self.serve_json(list_logs())
        elif path.startswith('/api/logs/'):
            filename = path[len('/api/logs/'):]
            lines = int(params.get('lines', 500))
            search = params.get('search', None)
            self.serve_json(read_log_tail(filename, lines=lines, search=search))
        elif path == '/api/deskmon':
            module = _deskmon_module()
            self.serve_json(module.snapshot() if module else {'ok': False, 'error': 'deskmon unavailable'})
        elif path == '/api/deskmon/latest-shot':
            module = _deskmon_module()
            files = sorted(module.SHOT_DIR.rglob('*.jpg'), key=lambda p: p.stat().st_mtime, reverse=True) if module else []
            if not files:
                self.serve_json({'ok': False, 'error': '暂无截图'}, status=404)
            else:
                data = files[0].read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        else:
            super().do_GET()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def do_POST(self):
        path = self.path.split('?')[0]
        if path == '/api/login':
            self.handle_login()
        elif not self._require_auth(path):
            return
        elif path == '/api/stop':
            self.handle_stop()
        elif path == '/api/optimize':
            self.handle_optimize()
        elif path == '/api/projects/continue':
            self.handle_project_task('continue')
        elif path == '/api/projects/register':
            self.handle_project_register()
        elif path == '/api/projects/status':
            self.handle_project_status()
        elif path == '/api/deskmon/action':
            self.handle_deskmon_action()
        elif path == '/api/links/ingest':
            self.handle_link_ingest()
        elif path == '/api/model-config/save':
            self._mk('model_config_save')
        elif path == '/api/model-config/delete':
            self._mk('model_config_delete')
        elif path == '/api/model-config/test':
            self._mk('model_config_test')
        elif path == '/api/model-config/activate':
            self._mk('model_config_activate')
        elif path == '/api/bridge/restart':
            self._mk('restart_bridge')
        else:
            self.send_response(404)
            self.end_headers()

    def _mk(self, fn):
        try:
            self._write_result(globals()[fn](self._read_json_body(65536)))
        except Exception as exc:
            self._write_result({'ok': False, 'error': str(exc)})

    def handle_deskmon_action(self):
        try:
            length = min(int(self.headers.get('Content-Length', 0)), 8192)
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            action = str(data.get('action', ''))
            module = _deskmon_module()
            if not module:
                raise RuntimeError('deskmon unavailable')
            if action == 'repair':
                result = module.repair_stale()
            elif action in {'start', 'stop', 'cleanup', 'start-controller'}:
                result = module.run_script(action)
            else:
                raise ValueError('不允许的操作')
            self.serve_json(result, status=200 if result.get('ok') else 500)
        except Exception as exc:
            self.serve_json({'ok': False, 'error': str(exc)}, status=400)

    def handle_optimize(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length)
            data = json.loads(raw.decode('utf-8'))
        except Exception:
            data = {}
        result = push_optimize(data)
        body = json.dumps(result, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, limit=32768):
        length = min(int(self.headers.get('Content-Length', 0)), limit)
        return json.loads(self.rfile.read(length).decode('utf-8'))

    def _write_result(self, result):
        body = json.dumps(result, ensure_ascii=False).encode('utf-8')
        self.send_response(200 if result.get('ok') else 400)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def handle_project_task(self, action):
        try:
            data = self._read_json_body()
            self._write_result(enqueue_dashboard_task(data, action))
        except Exception as exc:
            self._write_result({'ok': False, 'error': str(exc)})

    def handle_project_register(self):
        try:
            self._write_result(register_project(self._read_json_body()))
        except Exception as exc:
            self._write_result({'ok': False, 'error': str(exc)})

    def handle_link_ingest(self):
        try:
            self._write_result(ingest_links(self._read_json_body()))
        except Exception as exc:
            self._write_result({'ok': False, 'error': str(exc)})

    def handle_project_status(self):
        try:
            self._write_result(update_project_status(self._read_json_body()))
        except Exception as exc:
            self._write_result({'ok': False, 'error': str(exc)})

    def handle_stop(self):
        result = {'ok': False}
        # 1) graceful stop via the bridge control server
        try:
            with urllib.request.urlopen(CONTROL_URL + '/stop', timeout=4) as r:
                payload = json.loads(r.read().decode('utf-8'))
                result = {'ok': True, 'method': 'control'}
                result.update(payload)
        except Exception as e:
            # 2) hard fallback: kill the bridge process tree and restart it
            try:
                subprocess.Popen(
                    ['powershell.exe', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
                     '-File', FORCE_STOP_SCRIPT],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                result = {'ok': True, 'method': 'kill-restart', 'detail': str(e)}
            except Exception as e2:
                result = {'ok': False, 'error': str(e2)}

        body = json.dumps(result, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def serve_stream(self):
        text = read_stream()
        if text:
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(text.encode('utf-8'))
        else:
            self.send_response(204)
            self.end_headers()

    def serve_json(self, data, status=200):
        if data is not None:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(json.dumps(data, ensure_ascii=False).encode('utf-8'))
        else:
            self.send_response(204)
            self.end_headers()

    def log_message(self, format, *args):
        if '/api/' in str(args[0]):
            return
        super().log_message(format, *args)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18765

    if not STREAM_FILE.exists():
        STREAM_FILE.write_text(
            'Waiting for messages...',
            encoding='utf-8'
        )

    # 多线程：浏览器每秒并发好几个请求，单线程会把请求排成队，
    # 一旦某个请求在读大日志，其余请求全部卡住（表现为页面卡死 / ECONNREFUSED）
    server = http.server.ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    # 默认 listen backlog 只有 5，前端每秒 4~6 个请求很容易把队列挤爆，
    # 溢出时 Windows 直接 RST 连接，浏览器那边就是 fetch 失败（"未读到项目数据"）。
    server.request_queue_size = 128
    print(f'Dashboard: http://127.0.0.1:{port}')
    sys.stdout.flush()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == '__main__':
    main()
