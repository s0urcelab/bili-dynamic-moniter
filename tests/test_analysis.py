import hashlib
import json

import pytest
from PIL import Image

from bdm import config, db, rec_schema


def video(vid, selected=False, **kw):
    return dict(
        vid=vid,
        title='test',
        source=2,
        uid=42,
        uname='test',
        pdate=1,
        ustatus=100 if selected else 0,
        dstatus=200,
        **kw,
    )


def test_upgrade_and_delete(storage, monkeypatch):
    for sql in db.SCHEMA:
        db.execute(sql)
    db.execute('PRAGMA user_version=1')
    db.insert_video(video('A'))
    with monkeypatch.context() as m:
        m.setattr(rec_schema, 'SCHEMA', [*rec_schema.SCHEMA, 'invalid'])
        with pytest.raises(db.sqlite3.OperationalError):
            db.init()
        assert db.scalar('PRAGMA user_version') == 1
        assert not db.scalar("SELECT count(*) FROM sqlite_master WHERE name LIKE 'rec_%'")
    db.init()
    db.init()
    old = db.scalar('SELECT instance_id FROM rec_instances')
    db.delete_video('A')
    db.insert_video(video('A'))
    assert old and old != db.scalar('SELECT instance_id FROM rec_instances')
    assert not db.query('PRAGMA foreign_key_check')


ADMIN = '/api/admin/recommendations'
RUNS = '/api/analysis/runs'


def prepare(clients):
    admin, worker = clients
    db.insert_videos(
        [
            video('A', True),
            video('A[p2]'),
            video('B'),
            video('C', True),
            video('D'),
            video('E', fid='on-cloud'),
            video('F'),
        ]
    )
    assert admin.get(ADMIN + '/inventory').json['data']['total'] == 7
    path = ADMIN + '/snapshots'
    base = admin.post(path, json={'phase': 'baseline', 'purpose': 'blind'}).json['data']
    db.update_videos('vid=?', ('C',), set={'ustatus': 0})
    db.update_videos('vid=?', ('D',), set={'ustatus': 100})
    snap = admin.post(
        path,
        json={'phase': 'frozen', 'purpose': 'blind', 'baseline_id': base['snapshot_id'], 'exclude_vids': ['F']},
    ).json['data']
    assert snap['counts'] == {'selected': 2, 'reference': 1, 'candidate': 1, 'removed': 1, 'added': 1}
    req = {
        'request_id': 'Q1',
        'snapshot_id': snap['snapshot_id'],
        'seed': 42,
        'k': 5,
        'author_weight': 0.15,
        'model': 'fixture',
        'revision': 'v1',
        'preprocess': 'rgb',
    }
    res = worker.post(RUNS, json=req)
    assert res.status_code == 200, res.json
    assert res.json == worker.post(RUNS, json=req).json
    assert worker.post(RUNS, json=dict(req, k=1)).status_code == 409
    return RUNS + '/' + res.json['data']['run_id']


def test_analysis_roundtrip(storage, clients):
    _, worker = clients
    url = prepare(clients)
    page = worker.get(url + '/samples?limit=1').json['data']
    page2 = worker.get(url + '/samples', query_string={'after': page['next']}).json['data']
    samples = page['items'] + page2['items']
    assert [s['vid'] for s in samples] == ['A', 'B'] and page2['next'] is None
    items = []
    for s in samples:
        path = url + '/samples/' + s['vid'] + '/cover'
        Image.new('RGB', (20, 20), 'red').save(storage / ('test-' + s['vid'] + '.png'))
        r = worker.get(path)
        assert r.status_code == 200, r.json
        assert worker.get(path, headers={'If-None-Match': r.headers['ETag']}).status_code == 304
        items.append(
            {
                'vid': s['vid'],
                'instance_id': s['instance_id'],
                'status': 'ok',
                'cover_hash': hashlib.sha256(r.data).hexdigest(),
            }
        )
    items[1].update(visual=0.8, author=0.69314718, fused=1.0, neighbors=[{'vid': 'A', 'similarity': 0.8}])
    batch = url + '/batches/'
    assert worker.put(batch + '1', json={'items': [items[0], dict(items[1], visual=2)]}).status_code == 422
    assert worker.get(url).json['data']['accepted'] == 0
    payload = {'items': items[:1]}
    ack = worker.put(batch + '1', json=payload)
    assert ack.status_code == 200, ack.json
    assert ack.json == worker.put(batch + '1', json=payload).json
    assert worker.put(batch + '1', json={'items': items}).status_code == 409
    assert worker.put(batch + '2', json=payload).status_code == 409
    assert worker.post(url + '/complete').status_code == 409
    assert not db.scalar('SELECT count(run_id) FROM rec_active')
    assert worker.put(batch + '2', json={'items': items[1:]}).status_code == 200
    done = worker.post(url + '/complete')
    assert done.status_code == 200, done.json
    assert done.json['data']['queue_size'] == 1
    assert done.json == worker.post(url + '/complete').json
    assert json.loads(db.scalar('SELECT ranks_json FROM rec_items')) == {'visual': 1, 'random': 1, 'fused': 1}
    assert db.get_video('B')['ustatus'] == 0


def test_deleted_snapshot_invalidated(clients):
    _, worker = clients
    url = prepare(clients)
    db.delete_video('B')
    db.insert_video(video('B'))
    assert worker.get(url).json['data']['status'] == 'failed'
    assert worker.get(url + '/samples').status_code == 409
    assert worker.post(url + '/complete').status_code == 409


def test_inventory_without_migration(storage):
    from bdm.rec_inventory import inspect

    for sql in db.SCHEMA:
        db.execute(sql)
    db.execute('PRAGMA user_version=1')
    db.insert_video(video('A'))
    report = inspect(config.DB_PATH)
    assert report['groups'][0]['no_auto_upload'] == 1
    assert db.scalar('PRAGMA user_version') == 1
    assert not db.scalar("SELECT count(*) FROM sqlite_master WHERE name LIKE 'rec_%'")
    with pytest.raises(FileNotFoundError):
        inspect(storage / 'missing.db')


def test_part_group_only_strips_suffix(storage):
    from bdm import recommendations

    db.init()
    db.insert_videos([video(v) for v in ['A', 'A[p2]', 'Ap2]', 'A[p2]x']])
    rows = db.query('SELECT * FROM videos JOIN rec_instances USING(vid)')
    groups = {r['vid']: recommendations.sample(r)['group_key'] for r in rows}
    assert groups['A'] == groups['A[p2]']
    assert len(set(groups.values())) == 3
