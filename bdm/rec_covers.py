"""读取推荐样本的原始封面。摘要归属和并发首次固定由调用方负责。"""
import hashlib
import io
import logging
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import urljoin, urlsplit

import urllib3
from PIL import Image

from bdm import cloud, config, media
from bdm.status import Source

logger = logging.getLogger(__name__)
_MAX_BYTES = 8 * 1024 * 1024
_MAX_PIXELS = 16_000_000
_ORIGIN = ('hdslb.com', 'aixifan.com', 'acfun.cn')
_CLOUD = ('cloud.189.cn', 'ctyun.cn')
_HTTP = urllib3.PoolManager()
# SDK 的默认超时远长于接口预算；限制在途任务，避免超时后积压。
_POOL = ThreadPoolExecutor(max_workers=2)
_SLOTS = BoundedSemaphore(2)


class CoverUnavailable(Exception):
    """没有可用封面，或已固定的版本无法恢复。"""


def _fetch(url, domains):
    deadline = time.monotonic() + 12
    for hop in range(3):
        if not url.isascii() or not url.isprintable() or url != url.strip():
            raise CoverUnavailable('invalid_url')
        # 历史稿件保存的原图地址可能是 HTTP 或协议相对地址，实际请求始终走 HTTPS。
        if hop == 0 and domains == _ORIGIN:
            if url.startswith('//'):
                url = 'https:' + url
            elif url[:7].lower() == 'http://':
                url = 'https://' + url[7:]
        parts = urlsplit(url)
        host = parts.hostname or ''
        trusted = any(host == d or host.endswith('.' + d) for d in domains)
        if domains == _CLOUD and hop > 0 and host == 'cloudcube.wuxi.cn':
            trusted = True
        if (parts.scheme != 'https' or parts.username is not None or parts.port not in (None, 443)
                or parts.netloc.lower() not in (host, host + ':443')
                or not trusted
                or not re.fullmatch('[a-z0-9.-]+', host)):
            # 不记录路径、签名参数或用户信息。
            safe_host = host if re.fullmatch('[a-z0-9.-]+', host) else 'invalid'
            raise CoverUnavailable(
                f'untrusted_url hop={hop} scheme={parts.scheme} host={safe_host} port={parts.port}'
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CoverUnavailable('timeout')
        # 不自动跟随跳转，也不预读跳转响应或解压不受限的压缩流。
        with _HTTP.request('GET', url, redirect=False, retries=False, preload_content=False,
                           headers={'Accept-Encoding': 'identity'},
                           timeout=urllib3.Timeout(total=remaining, connect=3, read=5)) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                if hop == 2 or not resp.headers.get('Location'):
                    raise CoverUnavailable('redirect_limit')
                url = urljoin(url, resp.headers['Location'])
                continue
            if resp.status != 200:
                raise CoverUnavailable(f'http_{resp.status}')
            if (resp.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                    or 'html' in resp.headers.get('Content-Type', '').lower()):
                raise CoverUnavailable('unexpected_content')
            if int(resp.headers.get('Content-Length', '0')) > _MAX_BYTES:
                raise CoverUnavailable('too_large')
            data = bytearray()
            while chunk := resp.read1(65536, decode_content=False):
                if time.monotonic() > deadline:
                    raise CoverUnavailable('timeout')
                data.extend(chunk)
                if len(data) > _MAX_BYTES:
                    raise CoverUnavailable('too_large')
            return bytes(data)


def _cloud_cover(fid):
    if not _SLOTS.acquire(blocking=False):
        raise CoverUnavailable('cloud_busy')
    try:
        task = _POOL.submit(lambda: cloud.client().download(fid))
    except Exception:
        _SLOTS.release()
        raise
    task.add_done_callback(lambda _: _SLOTS.release())
    return _fetch(task.result(timeout=8), _CLOUD)


def _read(path, root):
    if path.resolve().parent != root.resolve() or not path.is_file():
        raise CoverUnavailable('invalid_path')
    with path.open('rb') as f:
        return f.read(_MAX_BYTES + 1)


def _local_files(item):
    source = item.get('source')
    if source == Source.BILIX and not media._clean(item.get('title', '')[:30]):
        return []
    if source is None or source == '' or any(c in str(source) + item['vid'] for c in '/\\'):
        return []
    return sorted(media.cover_files(item))


def _validate(data, expected):
    if len(data) > _MAX_BYTES:
        raise CoverUnavailable('too_large')
    digest = hashlib.sha256(data).hexdigest()
    if expected and expected != digest:
        raise CoverUnavailable('hash_mismatch')
    placeholders = os.getenv('REC_COVER_PLACEHOLDER_SHA256', '').lower().split(',')
    if any(digest == h.strip() for h in placeholders):
        raise CoverUnavailable('placeholder')
    stream = io.BytesIO(data)
    with Image.open(stream, formats=('JPEG', 'PNG', 'WEBP', 'GIF')) as im:
        if im.width * im.height > _MAX_PIXELS:
            raise CoverUnavailable('too_many_pixels')
        if min(im.size) <= 1:
            raise CoverUnavailable('placeholder')
        fmt = im.format
        mime = Image.MIME[fmt]
        im.verify()
    # verify 不保证像素可解码；重开并解码 worker 使用的首帧，不重编码。
    with Image.open(stream, formats=(fmt,)) as im:
        im.load()
        return mime, digest, im.size


def _store(root, digest, data):
    root.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=root, delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        path.replace(root / digest)
    finally:
        path.unlink(missing_ok=True)


def get_cover(item, expected_hash=None) -> tuple[bytes, str, str, str]:
    """返回原始字节、解码所得 MIME、SHA-256 十六进制摘要和来源。"""
    expected = (expected_hash or '').lower()
    if expected and not re.fullmatch('[0-9a-f]{64}', expected):
        raise CoverUnavailable('invalid_hash')
    root = Path(os.getenv('REC_COVER_CACHE_DIR') or Path(config.DB_PATH).parent / 'rec_covers')
    vid = item['vid']

    def candidates():
        if expected:
            yield 'cache', lambda: _read(root / expected, root)
        for path in _local_files(item):
            yield 'local', lambda p=path: _read(Path(p), Path(config.MEDIA_ROOT))
        if item.get('cover'):
            yield 'origin', lambda: _fetch(item['cover'], _ORIGIN)
        if item.get('cover_fid'):
            yield 'cloud', lambda: _cloud_cover(item['cover_fid'])

    for source, load in candidates():
        try:
            data = load()
            mime, digest, size = _validate(data, expected)
        except Exception as exc:
            # SDK 异常可能包含临时签名地址，不能原样记录。
            reason = str(exc) if isinstance(exc, CoverUnavailable) else type(exc).__name__
            logger.info('cover miss vid=%s source=%s reason=%s', vid, source, reason)
            continue
        if source != 'cache':
            try:
                _store(root, digest, data)
            except OSError:
                logger.exception('cover cache write failed vid=%s', vid)
                raise
        logger.info('cover hit vid=%s source=%s size=%sx%s sha256=%s', vid, source, *size, digest)
        return data, mime, digest, source
    raise CoverUnavailable('cover_missing')
