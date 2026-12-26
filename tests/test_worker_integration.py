"""真实 Flask + Worker HTTP 契约，唯一替身为 GPU 向量生成器。"""

import hashlib
from pathlib import Path

import pytest
from PIL import Image

from bdm import config, db
from bdm.api import create_app


def test_worker_roundtrip(tmp_path, monkeypatch):
    httpx = pytest.importorskip('httpx')
    np = pytest.importorskip('numpy')
    pytest.importorskip('filelock')
    worker = Path(__file__).resolve().parents[2] / 'vid-filter-worker' / 'src'
    if not worker.is_dir():
        pytest.skip('需要同级 vid-filter-worker')
    monkeypatch.syspath_prepend(str(worker))
    from vid_filter_worker.client import Client
    from vid_filter_worker.runner import Runner
    from vid_filter_worker.store import open_store

    class Encoder:
        def __init__(self, revision, batch_size):
            pass

        def encode(self, images):
            return [np.array([1, 0], dtype=np.float32) for _ in images]

    db.close()
    monkeypatch.setattr(config, 'DB_PATH', str(tmp_path / 'test.db'))
    monkeypatch.setattr(config, 'MEDIA_ROOT', str(tmp_path))
    monkeypatch.setenv('REC_COVER_CACHE_DIR', str(tmp_path / 'covers'))
    for key in ('JWT_SECRET_KEY', 'MANAGE_PASSWORD'):
        monkeypatch.setenv(key, 'x' * 40)
        monkeypatch.setattr(config, key, 'x' * 40)
    monkeypatch.setattr(config, 'ANALYSIS_TOKEN_SHA256', hashlib.sha256(b'fixture').hexdigest())
    app = create_app()
    api = Client('https://test/api/analysis', 'fixture', transport=httpx.WSGITransport(app=app))
    try:
        admin = app.test_client()
        admin.post('/api/auth/login', json={'password': 'x' * 40})
        for i in range(201):
            vid = f'V{i}'
            db.insert_video(
                {
                    'vid': vid,
                    'title': 'test',
                    'source': 2,
                    'uid': i + 1,
                    'uname': 'test',
                    'pdate': 1,
                    'ustatus': 100 if i == 0 else 0,
                    'dstatus': 200,
                }
            )
            if i != 200:
                Image.new('RGB', (10, 10), (i, 0, 0)).save(tmp_path / f'test-{vid}.png')
        path = '/api/admin/recommendations/snapshots'
        base = admin.post(path, json={'phase': 'baseline', 'purpose': 'blind'}).json['data']
        snap = admin.post(
            path, json={'phase': 'frozen', 'purpose': 'blind', 'baseline_id': base['snapshot_id']}
        ).json['data']
        history = admin.get(path).json['data']
        assert history['analysis_enabled'] and history['items'][0]['snapshot_id'] == snap['snapshot_id']
        assert history['items'][0]['counts']['candidate'] == 200
        with open_store(tmp_path / 'worker') as store:
            runner = Runner(api, store, factory=Encoder)
            original = api.batch

            def lose_ack(run, number, body):
                original(run, number, body)
                raise ConnectionError('lost response')

            monkeypatch.setattr(api, 'batch', lose_ack)
            with pytest.raises(ConnectionError):
                runner.start(snap['snapshot_id'], 'a' * 40)
            rid = db.scalar('SELECT run_id FROM rec_runs')
            assert api.status(rid)['received_batches'] == [1]
            assert not db.scalar('SELECT count(run_id) FROM rec_active')
            monkeypatch.setattr(api, 'batch', original)
        with open_store(tmp_path / 'worker') as store:
            result = Runner(api, store, factory=Encoder).resume(rid)
            assert result['status'] == 'ready' and result['accepted'] == 201 and result['failed'] == 1
            assert result['received_batches'] == [1, 2]
            assert 50 <= result['queue_size'] <= 100
            root = '/api/admin/recommendations'
            queue = admin.get(root + '/queue?purpose=blind').json['data']
            assert len(queue['items']) == 10 and queue['run_id'] == rid
            item = queue['items'][0]
            poster = admin.get(root + '/items/' + item['item_id'] + '/poster')
            assert poster.status_code == 200 and poster.mimetype == 'image/png'
            event = {
                'event_id': 'e1',
                'item_id': item['item_id'],
                'run_id': rid,
                'session_id': 's1',
                'type': 'rate',
                'revision': 0,
                'payload': {'rating': 'pick'},
            }
            assert admin.post(root + '/events', json=event).json['data']['revision'] == 1
            report = admin.post(root + '/runs/' + rid + '/seal', json={'confirm': True}).json['data']
            assert report['unique_total'] == result['queue_size']
            assert report['picks'][0]['vid'] == item['vid']
            assert db.get_video(item['vid'])['ustatus'] == 0
    finally:
        api.close()
        db.close()
