"""央视官网（tv.cctv.com）备用线路 provider。

定位：央视频主线路（device / jce / bk / engine）之外的一条独立线路。
- 上游是 tv.cctv.com 自己的 vdnx 接口，鉴权方式是 md5(auth-key)，与央视频完全无关；
- 返回的是标准 HLS（master m3u8 -> variant m3u8 -> 明文 MPEG-TS），无 EXT-X-KEY 加密，
  也不需要 Referer / 特殊 UA，任何 IPTV 播放器都能直接播；
- 只使用 Python 标准库（无 lxml、无 requests），可直接跑在 python:3.12-alpine 上。

对外只暴露两个函数：
    resolve(channel_id) -> str      返回可直接播放的 m3u8 地址
    catalog() -> list[dict]         返回 [{'id': 'cctv1', 'name': 'CCTV-1 综合'}, ...]
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

HOST = 'https://tv.cctv.com'
CATALOG_URL = HOST + '/live/'
PLAY_URL = 'https://vdnx.live.cntv.cn/api/v3/vdn/live'
PLAY_SECRET = 'a4220a71b31746908fa3e7fdd7a6852a'
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36'
)
REQUEST_TIMEOUT = 8.0
PLAY_CACHE_TTL = 45.0          # 播放地址缓存秒数（上游地址本身是长效的，这里只是减少请求）
CATALOG_CACHE_TTL = 1800.0     # 频道目录缓存秒数
CATALOG_FAIL_COOLDOWN = 60.0   # 目录拉取失败后的冷却秒数
MIN_CHANNELS = 18
SNAPSHOT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cctv_web.json')
CHANNEL_PATTERN = re.compile(
    r'^https?://tv\.cctv\.com/live/(cctv(?:\d+|5plus|jilu|child|europe|america))/',
    re.IGNORECASE,
)

_lock = threading.Lock()
_ssl_ctx = None
_uid = ''
_play_cache = {}       # channel_id -> (url, fetched_at)
_catalog_cache = []    # [{'id','name'}]
_catalog_at = 0.0
_catalog_failed_at = 0.0
_last_error = ''


class CctvWebError(RuntimeError):
    pass


def _context():
    """vdnx 服务器只支持旧式 TLS 重协商，标准 ssl 默认会直接拒绝握手。"""
    global _ssl_ctx
    with _lock:
        if _ssl_ctx is None:
            ctx = ssl.create_default_context()
            ctx.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)
            _ssl_ctx = ctx
        return _ssl_ctx


def _uid_value():
    global _uid
    with _lock:
        if not _uid:
            _uid = base64.b64encode(secrets.token_bytes(18)).decode('ascii')
        return _uid


def _http_get(url, headers=None, timeout=REQUEST_TIMEOUT):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_context()) as resp:
            return resp.read().decode('utf-8', 'ignore')
    except Exception as exc:
        raise CctvWebError('%s: %s' % (type(exc).__name__, exc)) from None


class _AnchorParser(HTMLParser):
    """从 tv.cctv.com/live/ 页面里提取频道链接（替代原爬虫的 lxml）。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        href = dict(attrs).get('href') or ''
        self._href = href
        self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self._href is not None:
            self.links.append((self._href, ' '.join(''.join(self._text).split())))
            self._href = None
            self._text = []


def _load_snapshot():
    try:
        with open(SNAPSHOT_FILE, encoding='utf-8') as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return []
    channels = data.get('channels') if isinstance(data, dict) else None
    if not isinstance(channels, list):
        return []
    return [c for c in channels if isinstance(c, dict) and c.get('id') and c.get('name')]


def _fetch_catalog():
    page = _http_get(CATALOG_URL, headers={'Referer': HOST + '/'})
    parser = _AnchorParser()
    parser.feed(page)
    channels, seen = [], set()
    for href, text in parser.links:
        match = CHANNEL_PATTERN.match(urllib.parse.urljoin(CATALOG_URL, href))
        if not match:
            continue
        channel_id = match.group(1).lower()
        if channel_id in seen or not text:
            continue
        seen.add(channel_id)
        channels.append({'id': channel_id, 'name': text})
    if len(channels) < MIN_CHANNELS:
        raise CctvWebError('catalog incomplete (%d channels)' % len(channels))
    return channels


def catalog(force=False):
    """频道目录：在线抓取 -> 失败时回退内置快照，结果缓存 30 分钟。"""
    global _catalog_cache, _catalog_at, _catalog_failed_at, _last_error
    now = time.time()
    with _lock:
        if not force and _catalog_cache and now - _catalog_at < CATALOG_CACHE_TTL:
            return list(_catalog_cache)
        if not force and _catalog_failed_at and now - _catalog_failed_at < CATALOG_FAIL_COOLDOWN:
            return list(_catalog_cache)
    try:
        channels = _fetch_catalog()
    except CctvWebError as exc:
        with _lock:
            _catalog_failed_at = now
            _last_error = str(exc)
            if not _catalog_cache:
                _catalog_cache = _load_snapshot()
        return list(_catalog_cache)
    with _lock:
        _catalog_cache = channels
        _catalog_at = now
        _catalog_failed_at = 0.0
        _last_error = ''
    return list(channels)


def _resolve_once(channel_id):
    timestamp = int(time.time() * 1000)
    nonce = secrets.randbelow(901) + 100
    digest = hashlib.md5(
        '{}{}{}{}'.format(channel_id, timestamp, nonce, PLAY_SECRET).encode('utf-8')
    ).hexdigest()
    auth_key = '{}-{}-{}'.format(timestamp, nonce, digest)
    query = urllib.parse.urlencode({
        'channel': channel_id,
        'vn': '1',
        'pdrm': '1',
        'uid': _uid_value(),
        'hbss': str(timestamp),
    })
    body = _http_get(PLAY_URL + '?' + query, headers={
        'auth-key': auth_key,
        'Origin': HOST,
        'Referer': HOST + '/',
        'X-Requested-With': 'XMLHttpRequest',
    })
    try:
        result = json.loads(body)
    except ValueError:
        raise CctvWebError('play api returned non-json') from None
    if not isinstance(result, dict) or result.get('ack') != 'yes':
        raise CctvWebError('play api rejected channel')
    manifest = result.get('manifest') or {}
    backup = result.get('backup') or {}
    location = manifest.get('hls_cdrm') or backup.get('hls_cdrm')
    if not isinstance(location, str) or not location.startswith(('http://', 'https://')):
        raise CctvWebError('missing hls manifest')
    return location


def resolve(channel_id):
    """返回标准 HLS 地址；45 秒内复用缓存，刷新失败时回退旧地址。"""
    global _last_error
    if not isinstance(channel_id, str) or not channel_id:
        raise CctvWebError('invalid channel id')
    now = time.time()
    with _lock:
        cached = _play_cache.get(channel_id)
    if cached and now - cached[1] < PLAY_CACHE_TTL:
        return cached[0]
    try:
        url = _resolve_once(channel_id)
    except CctvWebError as exc:
        with _lock:
            _last_error = str(exc)
        if cached:
            return cached[0]
        raise
    with _lock:
        _play_cache[channel_id] = (url, now)
        _last_error = ''
    return url


def status():
    with _lock:
        return {
            'provider': 'cctv-web',
            'catalog_channels': len(_catalog_cache),
            'cached_play_urls': len(_play_cache),
            'last_error': _last_error,
        }
