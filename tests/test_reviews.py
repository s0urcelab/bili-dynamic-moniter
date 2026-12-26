import json

import pytest

from bdm import db, rec_schema

ROOT = '/api/admin/recommendations'


def test_migrate_v2(storage):
    for sql in [*db.SCHEMA, *rec_schema.SCHEMA]:
        db.execute(sql)
    db.execute('PRAGMA user_version=2')
    db.init()
    assert db.scalar('PRAGMA user_version') == 3
    assert db.scalar('SELECT count(*) FROM rec_sessions') == 0


def seed(mode, vids):
    sid = 's' + mode
    db.execute(
        "INSERT INTO rec_snapshots(snapshot_id,phase,purpose,seed,counts_json) VALUES(?,'frozen',?,42,'{}')",
        (sid, mode),
    )
    db.execute(
        """INSERT INTO rec_runs(run_id,snapshot_id,client_id,request_id,params_json,status,base_revision,queue_size)
        VALUES(?,?,'client',?,'{}','ready',0,?)""",
        (mode, sid, mode, len(vids)),
    )
    db.execute('UPDATE rec_active SET run_id=? WHERE purpose=?', (mode, mode))
    for seq, vid in enumerate(vids, 1):
        db.insert_video(
            {'vid': vid, 'source': 2, 'uid': 1, 'uname': 'test', 'title': vid, 'pdate': 1, 'dstatus': 200}
        )
        iid = db.scalar('SELECT instance_id FROM rec_instances WHERE vid=?', (vid,))
        ranks = {'visual': seq}
        if mode == 'blind':
            ranks['random'] = seq
        db.execute(
            'INSERT INTO rec_items(item_id,run_id,instance_id,seq,ranks_json) VALUES(?,?,?,?,?)',
            (mode + vid, mode, iid, seq, json.dumps(ranks)),
        )


@pytest.fixture
def page(clients):
    seed('blind', 'ABC')
    return clients[0]


def send(client, kind, num, vid='A', mode='blind', session='s1', revision=0, **payload):
    return client.post(
        ROOT + '/events',
        json={
            'event_id': str(num),
            'item_id': mode + vid,
            'run_id': mode,
            'session_id': session,
            'type': kind,
            'revision': revision,
            'payload': payload,
        },
    )


def test_seal_and_replay(page):
    run = ROOT + '/runs/blind'
    assert page.get(ROOT + '/runs').json['data']['items'][0]['run_id'] == 'blind'
    assert page.get(run + '/report').status_code == 409
    q = page.get(ROOT + '/queue?size=1').json['data']
    assert q['items'][0]['vid'] == 'A' and 'ranks_json' not in q['items'][0]
    assert page.get(ROOT + '/queue', query_string={'after': q['next']}).json['data']['items'][0]['vid'] == 'B'
    for seq, ms in [(1, 8200), (2, 8000), (1, 9999)]:
        assert send(page, 'progress', ms, seq=seq, elapsed_ms=ms, position_ms=15200).status_code == 200
    first = send(page, 'rate', 1, rating='like')
    assert first.json['data']['revision'] == 1
    assert send(page, 'rate', 1, rating='like').json == first.json
    assert send(page, 'rate', 1, rating='pick').status_code == 409
    assert send(page, 'rate', 2, rating='pick').status_code == 409
    assert send(page, 'rate', 2, rating='pick', revision=1).status_code == 200
    assert send(page, 'skip', 3, vid='B', session='s2').status_code == 200
    db.delete_video('C')
    assert send(page, 'play', 4, vid='C').status_code == 410
    assert page.get(ROOT + '/queue').json['data']['items'] == []
    assert page.post(run + '/seal', json={}).status_code == 400
    report = page.post(run + '/seal', json={'confirm': True}).json['data']
    assert report['elapsed_ms'] == 8200 and report['unique_total'] == 3
    assert report['picks'] == [{'vid': 'A', 'title': 'A'}]
    for name in ('random', 'visual'):
        group = report['groups'][name]
        assert group['rated'] == group['skipped'] == group['invalid'] == group['picks'] == 1
    assert send(page, 'rate', 5, revision=2, rating='neutral').status_code == 410
    assert db.get_video('A')['ustatus'] == 0
    db.delete_video('A')
    after = page.get(run + '/report').json['data']
    assert after['picks'] == [] and after['groups'] == report['groups']


def test_daily_overlap_and_resume(page, clients):
    seed('daily', 'ABD')
    url = ROOT + '/queue?purpose=daily'
    assert clients[1].get(url).status_code == 401
    assert [i['vid'] for i in page.get(url).json['data']['items']] == ['D']
    assert send(page, 'play', 1, 'A', 'daily').status_code == 410
    assert send(page, 'progress', 2, 'D', 'daily', seq=1, elapsed_ms=800, position_ms=900).status_code == 200
    assert page.get(url).json['data']['items'] == []
    assert page.get(url + '&view=continue').json['data']['items'][0]['position_ms'] == 900
    assert send(page, 'ended', 3, 'D', 'daily', session='new').status_code == 200
    assert send(page, 'progress', 4, 'D', 'daily', seq=2, elapsed_ms=900, position_ms=1000).status_code == 200
    assert page.get(url + '&view=continue').json['data']['items'] == []
    assert db.scalar('SELECT position_ms FROM rec_state') == 0


def test_feedback_next_snapshot(page):
    assert send(page, 'rate', 1, rating='pick').status_code == 200
    assert send(page, 'skip', 2, vid='B', session='s2').status_code == 200
    assert send(page, 'already_seen', 3, vid='C', session='s3').status_code == 200
    report = page.post(ROOT + '/runs/blind/seal', json={'confirm': True}).json['data']
    counts = report['groups']['visual']
    assert counts['lift'] == 1 and counts['coverage'] == pytest.approx(1 / 3)
    assert counts['ms_per_pick'] == 0 and report['overlaps'] == {'random+visual': 3}
    assert report['groups']['new_author']['rate'] is None
    db.insert_video(
        {'vid': 'X', 'source': 2, 'uid': 2, 'uname': 'x', 'title': 'X', 'pdate': 1, 'dstatus': 201, 'fid': 'fid'}
    )
    base = page.post(ROOT + '/snapshots', json={'phase': 'baseline', 'purpose': 'daily'}).json['data']
    result = page.post(
        ROOT + '/snapshots', json={'phase': 'frozen', 'purpose': 'daily', 'baseline_id': base['snapshot_id']}
    ).json['data']
    assert db.query(
        'SELECT vid,role FROM rec_samples WHERE snapshot_id=? ORDER BY vid', (result['snapshot_id'],)
    ) == [{'vid': 'A', 'role': 'reference'}, {'vid': 'X', 'role': 'candidate'}]
    assert db.count_videos('ustatus>0') == 0


def test_queue_and_event_boundaries(page):
    assert page.get(ROOT + '/queue?view=continue').status_code == 400
    assert page.get(ROOT + '/queue?run_id=wrong').status_code == 409
    assert send(page, 'rate', 1, rating='bad').status_code == 400
    assert send(page, 'progress', 2, seq=1, elapsed_ms=-1, position_ms=0).status_code == 400
    assert db.scalar('SELECT count(*) FROM rec_sessions') == 0
    assert send(page, 'exposure', 3).status_code == 200
    assert send(page, 'exposure', 4, vid='B').status_code == 409
    assert send(page, 'ended', 5).status_code == 200
    assert page.get(ROOT + '/queue').json['data']['items'][0]['vid'] == 'A'
    assert send(page, 'playback_error', 6).json['data']['disposition'] == 'technical_error'
    assert page.get(ROOT + '/queue').json['data']['items'][0]['vid'] == 'B'
    result = page.post(ROOT + '/runs/blind/seal', json={'confirm': True}).json['data']
    group = result['groups']['random']
    assert group['technical_error'] == 1 and group['pending'] == 2 and group['ms_per_pick'] is None
    assert group['lift'] is None and not result['picks']
