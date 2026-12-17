"""华视界（tvzb99 全量清单）provider —— 港澳台 / 海外 / 体育 / 电影 等扩展频道。

数据源是一个带 token 的纯文本清单（`#genre#` 分组 + `频道名,播放地址`）：
    http://<host>:1230/hsj_live.php?token=<token>

行为要点（均为实测结论）：
- 清单里约 1000 条线路，但**并发请求上游会被降级**：同时打太多，p3.php 会把 302 指向
  占位视频 d.jsy777.top/1119/jsy.mp4（16MB 的公告 mp4，不是直播）。串行请求时命中率正常。
  所以 resolve() 对占位跳转做有限次重试，并在网关侧做短缓存，避免播放器并发打爆上游。
- 真正的直播地址是 `http://23.237.228.134/stream/s_xxx/index.m3u8`：标准明文 HLS，无 EXT-X-KEY，
  分片是普通 MPEG-TS，不需要 Referer/UA，任何 IPTV 播放器可直接播。
- token 属于用户凭据，不写进代码：通过环境变量 YSP_HSJ_URL（完整地址）或
  YSP_HSJ_TOKEN（配合默认地址）注入，也可放到 providers/huashijie.json（已 gitignore）。

对外接口：
    enabled()            -> bool
    catalog(force=False) -> [{'name': 分类名, 'channels': [{'slug','name','url'}, ...]}, ...]
    resolve(slug)        -> str   可直接播放的 m3u8 地址
    status()             -> dict
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

DEFAULT_ENDPOINT = 'http://39.103.61.252:1230/hsj_live.php'
UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36'
)
TIMEOUT = 12.0
CATALOG_TTL = 600.0          # 清单缓存 10 分钟
CATALOG_FAIL_COOLDOWN = 60.0
PLAY_TTL = 40.0              # 解析结果缓存 40 秒（减少上游压力，也让占位重试有兜底）
PLACEHOLDER_HOST = 'jsy777'  # 占位/失效视频的跳转域名特征
RESOLVE_ATTEMPTS = 4         # 遇到占位跳转时的重试次数
RESOLVE_BACKOFF = 0.35
# 与现有央视频主线路重复（51 路）或纯测试用的分组，默认不输出到订阅里
SKIP_GROUPS = {'中国/China', '測試頻道_0799'}
# 分组名包含以下任一关键词时整组丢弃（防上游把成人/测试分组改名后混进来）
GROUP_BLOCK_KEYWORDS = ('測試', '测试', '成人', '情色', '色情', '福利', '午夜', '寫真', '写真', '18禁', '限制級')
# 频道名包含以下任一关键词时丢弃（兜底：上游把成人频道混进普通分组时也能拦掉）
# 注意：不用 "AV"、"SM"、"直播" 这类短词，避免误伤 Travel Channel / HitsMovies / NOW 直播台
ADULT_KEYWORDS = (
    '成人', '情色', '色情', '倫理', '伦理', '無碼', '无码', '女優', '女优', '寫真', '写真',
    '午夜', '福利', '偷拍', '18+', '18禁', '約炮', '约炮', '探花', '裸', '激情', '私房',
    'brazzers', 'hustler', 'playboy', 'penthouse', 'dorcel', 'fap tv', 'porn', 'xxx',
    'hentai', 'vivid red', 'redlight', 'babes tv', 'barely legal', 'erox', 'extasy',
    '松視', '香蕉台', '驚豔台', '彩虹e台', '潘朵啦',
)
DEAD_TTL = 1800.0            # 解析失败（占位视频）后从订阅隐藏的秒数，到期自动恢复重试
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'huashijie.json')

_lock = threading.Lock()
_catalog = []            # [{'name','channels':[{'slug','name','url'}]}]
_catalog_at = 0.0
_catalog_failed_at = 0.0
_play_cache = {}         # slug -> (url, fetched_at)
_dead = {}               # slug -> 过期时间戳（无信号/占位，暂时从订阅隐藏）
_refreshing = False      # 后台刷新目录中的标记
_slug_index = {}         # slug -> (channel_name, group_name, url)
_last_error = ''
_loaded_source = ''
_filtered_stats = {'groups': 0, 'channels': 0}


class HsjError(RuntimeError):
    pass


def _config():
    """返回 (清单地址, token)；未配置时返回 (None, '')。"""
    full = os.environ.get('YSP_HSJ_URL', '').strip()
    token = os.environ.get('YSP_HSJ_TOKEN', '').strip()
    if not full and os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding='utf-8') as stream:
                data = json.load(stream)
            full = str(data.get('url') or '').strip()
            token = token or str(data.get('token') or '').strip()
        except (OSError, ValueError):
            pass
    if full:
        return full, token
    if token:
        return DEFAULT_ENDPOINT + '?token=' + urllib.parse.quote(token), token
    return None, ''


def enabled():
    url, _ = _config()
    return bool(url)


def _slug(group, name):
    digest = hashlib.md5(('{}|{}'.format(group, name)).encode('utf-8')).hexdigest()
    return 'hsj_' + digest[:10]


def _fetch_list(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
    except Exception as exc:
        raise HsjError('%s: %s' % (type(exc).__name__, exc)) from None
    text = None
    for encoding in ('utf-8', 'gb18030'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        raise HsjError('list decode failed')
    if '#genre#' not in text:
        raise HsjError('list format unexpected')
    return text


def _env_list(name):
    return [x.strip().lower() for x in os.environ.get(name, '').split(',') if x.strip()]


def _group_blocked(group_name):
    """分组是否应整组丢弃：内置黑名单 + 关键词 + 环境变量白名单 YSP_HSJ_GROUPS。"""
    allow = _env_list('YSP_HSJ_GROUPS')
    if allow:
        return group_name.lower() not in allow
    if group_name in SKIP_GROUPS:
        return True
    return any(k in group_name for k in GROUP_BLOCK_KEYWORDS)


def _channel_blocked(channel_name):
    """频道名是否命中成人/敏感关键词（内置词表 + 环境变量 YSP_HSJ_BLOCK 追加）。"""
    low = channel_name.lower()
    for kw in ADULT_KEYWORDS:
        if kw in low:
            return True
    for kw in _env_list('YSP_HSJ_BLOCK'):
        if kw in low:
            return True
    return False


def _parse_list(text):
    groups, current = [], None
    skipped = {'groups': 0, 'channels': 0}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.endswith(',#genre#'):
            name = line[:-len(',#genre#')].strip()
            if not name or _group_blocked(name):
                current = None
                skipped['groups'] += 1
                continue
            current = {'name': name, 'channels': []}
            groups.append(current)
            continue
        if current is None or ',' not in line:
            continue
        name, url = line.split(',', 1)
        name, url = name.strip(), url.strip()
        if not name or not url.startswith(('http://', 'https://')):
            continue
        if _channel_blocked(name):
            skipped['channels'] += 1
            continue
        # 分类内同名去重，保留第一条
        if any(ch['name'] == name for ch in current['channels']):
            continue
        current['channels'].append({'slug': _slug(current['name'], name), 'name': name, 'url': url})
    groups = [g for g in groups if g['channels']]
    if not groups:
        raise HsjError('no channels parsed')
    global _filtered_stats
    _filtered_stats = skipped
    return groups


def _refresh_now(url, now):
    global _catalog, _catalog_at, _catalog_failed_at, _last_error, _slug_index, _refreshing
    try:
        groups = _parse_list(_fetch_list(url))
    except HsjError as exc:
        with _lock:
            _catalog_failed_at = now
            _last_error = str(exc)
            _refreshing = False
        return _catalog
    index = {}
    for group in groups:
        for ch in group['channels']:
            index[ch['slug']] = (ch['name'], group['name'], ch['url'])
    with _lock:
        _catalog = groups
        _catalog_at = now
        _catalog_failed_at = 0.0
        _last_error = ''
        _slug_index = index
        _refreshing = False
    return _catalog


def catalog(force=False):
    """返回分组后的频道目录。

    - 有缓存且未过期：直接返回；
    - 有缓存但已过期：立即返回旧目录，同时后台线程刷新（请求路径永不阻塞）；
    - 无缓存（首次/启动预热）：同步拉取一次，失败返回空列表。
    """
    global _refreshing
    url, _ = _config()
    if not url:
        return []
    now = time.time()
    with _lock:
        cached = _catalog
        fresh = bool(cached) and (now - _catalog_at < CATALOG_TTL)
        cooling = bool(_catalog_failed_at) and (now - _catalog_failed_at < CATALOG_FAIL_COOLDOWN)
        need_refresh = force or not fresh
    if cached and not force:
        if need_refresh and not cooling:
            with _lock:
                if not _refreshing:
                    _refreshing = True
                    threading.Thread(target=_refresh_now, args=(url, now), daemon=True, name='hsj-refresh').start()
        return cached
    with _lock:
        if _refreshing and not force:
            return _catalog
        _refreshing = True
    return _refresh_now(url, now)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _resolve_once(channel_url):
    """请求一次播放地址，返回 302 Location；遇到占位视频或失败返回空串。"""
    try:
        resp = _opener.open(urllib.request.Request(channel_url, headers={'User-Agent': UA}), timeout=TIMEOUT)
        location = resp.headers.get('Location') or ''
    except urllib.error.HTTPError as exc:
        location = exc.headers.get('Location') or ''
    except Exception:
        return ''
    host = (urllib.parse.urlsplit(location).hostname or '').lower()
    if not host or PLACEHOLDER_HOST in host:
        return ''
    return location


def is_dead(slug):
    """该频道是否处于“无信号”隐藏期（到期自动恢复）。"""
    with _lock:
        expiry = _dead.get(slug)
        if not expiry:
            return False
        if expiry <= time.time():
            _dead.pop(slug, None)
            return False
        return True


def resolve(slug):
    """把 hsj_ 频道解析成真实 m3u8；占位跳转时自动重试，失败则标记无信号并回退旧地址。"""
    global _last_error
    if not _slug_index:
        catalog()
    with _lock:
        entry = _slug_index.get(slug)
        cached = _play_cache.get(slug)
    if not entry:
        raise HsjError('unknown channel')
    now = time.time()
    if cached and now - cached[1] < PLAY_TTL:
        return cached[0]
    _, _, channel_url = entry
    for attempt in range(RESOLVE_ATTEMPTS):
        location = _resolve_once(channel_url)
        if location:
            with _lock:
                _play_cache[slug] = (location, now)
                _dead.pop(slug, None)
                _last_error = ''
            return location
        if attempt + 1 < RESOLVE_ATTEMPTS:
            time.sleep(RESOLVE_BACKOFF)
    ttl = DEAD_TTL
    try:
        ttl = max(60.0, float(os.environ.get('YSP_HSJ_DEAD_TTL', '') or DEAD_TTL))
    except ValueError:
        ttl = DEAD_TTL
    with _lock:
        _dead[slug] = now + ttl
        _last_error = 'no signal (placeholder), hidden for %ds' % int(ttl)
    if cached:
        return cached[0]
    raise HsjError('上游无信号（占位视频），已从订阅隐藏 %d 分钟' % int(ttl // 60))


def status():
    url, _ = _config()
    now = time.time()
    with _lock:
        dead_now = sum(1 for v in _dead.values() if v > now)
        groups = len(_catalog)
        channels = sum(len(g['channels']) for g in _catalog)
        return {
            'provider': 'huashijie',
            'enabled': bool(url),
            'groups': groups,
            'channels': channels,
            'dead_hidden': dead_now,
            'filtered_groups': _filtered_stats.get('groups', 0),
            'filtered_channels': _filtered_stats.get('channels', 0),
            'cached_play_urls': len(_play_cache),
            'last_error': _last_error,
        }
