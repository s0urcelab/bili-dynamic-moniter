import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from urllib3 import HTTPResponse

from bdm import rec_covers as covers


def image(color='blue', fmt='PNG', size=(16, 12)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, fmt)
    return buf.getvalue()


def response(data=b'', status=200, **headers):
    return HTTPResponse(body=io.BytesIO(data), status=status, headers=headers, preload_content=False)


class TestCovers(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = root / 'cache'
        self.enterContext(patch.dict(os.environ, REC_COVER_CACHE_DIR=str(self.cache),
                                     REC_COVER_PLACEHOLDER_SHA256=''))
        self.enterContext(patch.object(covers.config, 'MEDIA_ROOT', str(root)))
        self.http = self.enterContext(patch.object(covers._HTTP, 'request', side_effect=[]))
        self.client = self.enterContext(patch.object(covers.cloud, 'client'))
        self.download = self.client.return_value.download
        self.download.return_value = 'https://download.cloud.189.cn/file'
        self.item = dict(vid='BV1', source=2, cover='https://i0.hdslb.com/a.jpg', cover_fid='42')
        self.path = root / 'title-BV1.jpg'
        self.data = image()
        self.digest = hashlib.sha256(self.data).hexdigest()

    def test_local_cache_and_recovery(self):
        self.path.write_bytes(self.data)
        self.assertEqual(covers.get_cover(self.item), (self.data, 'image/png', self.digest, 'local'))
        self.path.write_bytes(image('red'))
        self.assertEqual(covers.get_cover(self.item, self.digest)[-1], 'cache')
        self.http.assert_not_called()
        self.client.assert_not_called()
        cached = self.cache / self.digest
        cached.write_bytes(image('red'))
        self.http.side_effect = [response(image('yellow')), response(self.data)]
        self.assertEqual(covers.get_cover(self.item, self.digest)[-1], 'cloud')
        self.download.assert_called_once_with('42')
        self.assertEqual(cached.read_bytes(), self.data)

    def test_pinned_mismatch_never_changes_version(self):
        self.http.side_effect = [response(image('red')), response(image('green'))]
        with self.assertRaises(covers.CoverUnavailable):
            covers.get_cover(self.item, self.digest)
        self.assertFalse(self.cache.exists())
        with self.assertRaises(covers.CoverUnavailable):
            covers.get_cover(self.item, '../bad')

    def test_corrupt_local_then_redirect(self):
        self.path.write_bytes(image(fmt='JPEG')[:-20])
        self.http.side_effect = [response(status=302, Location='/real'), response(self.data)]
        self.assertEqual(covers.get_cover(self.item)[-1], 'origin')
        self.assertEqual(self.http.call_args.args[1], 'https://i0.hdslb.com/real')
        self.client.assert_not_called()

    def test_origin_https_upgrade(self):
        for prefix in ('http:', ''):
            self.http.side_effect = [response(self.data)]
            self.item['cover'] = prefix + '//i2.hdslb.com/a.jpg?x=1'
            self.assertEqual(covers.get_cover(self.item)[-1], 'origin')
            self.assertEqual(self.http.call_args.args[1], 'https://i2.hdslb.com/a.jpg?x=1')
        self.client.assert_not_called()

    def test_cloud_cdn_redirect(self):
        target = 'https://cloudcube.wuxi.cn/file?sign=redacted'
        self.http.side_effect = [response(status=302, Location=target), response(self.data)]
        self.assertEqual(covers.get_cover(dict(self.item, cover=''))[-1], 'cloud')
        self.assertEqual(self.http.call_args.args[1], target)
        with self.assertRaises(covers.CoverUnavailable):
            covers._fetch(target, covers._CLOUD)
        self.assertEqual(self.http.call_count, 2)

    def test_cloud_redirect_limits_and_logs(self):
        for bad in ('https://other.wuxi.cn', 'https://sub.cloudcube.wuxi.cn',
                    'http://cloudcube.wuxi.cn', 'https://cloudcube.wuxi.cn:8443'):
            self.http.reset_mock()
            self.http.side_effect = [response(status=302, Location=bad + '/private?sign=secret')]
            with self.assertLogs(covers.logger, 'INFO') as logs, self.assertRaises(covers.CoverUnavailable):
                covers.get_cover(dict(self.item, cover=''))
            self.assertIn('untrusted_url hop=1', str(logs.output))
            self.assertNotIn('private', str(logs.output))
            self.assertEqual(self.http.call_count, 1)

    def test_bad_urls_never_requested(self):
        for url in ('http://invalid.example/x', 'https://i0.hdslb.com:444', 'https://evilh dslb.com',
                    'https://evilhdslb.com', 'https://hdslb.com@localhost', 'https://hdslb.com.evil.net',
                    'https://127.0.0.1/x', '//invalid.example/x'):
            with self.subTest(url=url), self.assertRaises(covers.CoverUnavailable):
                covers.get_cover(dict(self.item, cover=url, cover_fid=None))
        self.http.assert_not_called()

    def test_redirect_bounds(self):
        self.http.side_effect = [response(status=302, Location='https://localhost/')] + [
            response(status=302, Location='/loop') for _ in range(3)]
        with self.assertRaises(covers.CoverUnavailable):
            covers.get_cover(self.item)
        self.assertEqual(self.http.call_count, 4)
        self.assertIn('cloud.189.cn', self.http.call_args_list[1].args[1])

    def test_oversize_and_invalid(self):
        os.environ['REC_COVER_PLACEHOLDER_SHA256'] = self.digest
        for bad in (response(self.data), response(b'<html>200</html>'), response(image(size=(1, 1))),
                    response(image('red', size=(32, 32))), response(b'x' * 1025),
                    response(image('red'), **{'Content-Length': '1025'}),
                    response(image('red'), **{'Content-Type': 'text/html'}), response(status=404)):
            self.http.side_effect = [bad]
            with patch.object(covers, '_MAX_BYTES', 1024), patch.object(covers, '_MAX_PIXELS', 256),                     self.assertRaises(covers.CoverUnavailable):
                covers.get_cover(dict(self.item, cover_fid=None))

    def test_cloud_sdk_error_does_not_leak_url(self):
        self.download.side_effect = RuntimeError('signed-url')
        with self.assertLogs(covers.logger, 'INFO') as logs, self.assertRaises(covers.CoverUnavailable):
            covers.get_cover(dict(self.item, cover=''))
        self.assertNotIn('signed-url', str(logs.output))
        self.client.return_value.get_play_url.assert_not_called()
        self.http.assert_not_called()

    def test_cloud_cannot_redirect_to_origin(self):
        self.http.side_effect = [response(status=302, Location=self.item['cover'])]
        with self.assertRaises(covers.CoverUnavailable):
            covers.get_cover(dict(self.item, cover=''))
        self.assertEqual(self.http.call_count, 1)

    def test_timeout_falls_back(self):
        self.http.side_effect = [TimeoutError(), response(self.data)]
        self.assertEqual(covers.get_cover(self.item)[-1], 'cloud')
        self.assertFalse(self.http.call_args.kwargs['redirect'])
        self.assertIsNotNone(self.http.call_args.kwargs['timeout'])

    def test_other_formats(self):
        for fmt in ('JPEG', 'GIF', 'WEBP'):
            self.path.write_bytes(image(fmt=fmt))
            self.assertEqual(covers.get_cover(self.item)[1], 'image/' + fmt.lower())
