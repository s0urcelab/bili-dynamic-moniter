import hashlib
import json
import sqlite3

import pytest

from bdm import cloud, db, rec_schema

ROOT = '/api/admin/recommendations'


def test_upgrade_sealed_v3(storage):
    for sql in [*db.SCHEMA, *rec_schema.SCHEMA, *rec_schema.REVIEW_SCHEMA]:
        db.execute(sql)
    db.execute('PRAGMA user_version=3')
    seed('blind', 'A')
    db.execute("UPDATE rec_runs SET status='sealed', report_json='{}'")
    db.init()
    db.init()
    assert db.scalar('PRAGMA user_version') == 4
    assert db.scalar("SELECT report_json FROM rec_runs WHERE status='sealed'") == '{}'
    assert db.scalar('SELECT count(*) FROM rec_items') == 1
    assert not db.scalar('SELECT count(*) FROM rec_reject_cleanup')
    assert not db.scalar('SELECT count(*) FROM rec_feedback')


def test_migrate_v2(storage):
    for sql in [*db.SCHEMA, *rec_schema.SCHEMA]:
        db.execute(sql)
    db.execute('PRAGMA user_version=2')
    db.init()
    assert db.scalar('PRAGMA user_version') == db.SCHEMA_VERSION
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
def page(clients, monkeypatch):
    monkeypatch.setattr(cloud, 'client', lambda: pytest.fail('禁止访问真实云盘'))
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


def played(page):
    assert send(page, 'progress', 100, seq=1, elapsed_ms=800, position_ms=1000).status_code == 200


def test_reject_preserves_feedback_and_siblings(page, storage):
    video = storage / 'test-A.mp4'
    video.write_bytes(b'test')
    keep = [storage / name for name in ('test-A.jpg', 'test-A[p2].mp4', 'test-B.mp4')]
    for path in keep:
        path.write_bytes(b'keep')
    assert send(page, 'reject', 1, delete_local=True, delete_cloud=True).status_code == 409
    played(page)
    assert send(page, 'reject', 2, delete_local=1, delete_cloud=True).status_code == 400
    assert send(page, 'reject', 3, delete_local=True, delete_cloud=True, revision=1).status_code == 409
    assert video.exists()
    response = send(page, 'reject', 4, delete_local=True, delete_cloud=True)
    assert response.json['data']['rating'] == 'dislike'
    assert not video.exists() and all(p.exists() for p in keep)
    assert db.get_video('A')['dstatus'] == 150
    assert send(page, 'reject', 4, delete_local=True, delete_cloud=True).json == response.json
    assert send(page, 'reject', 5, delete_local=True, delete_cloud=True).status_code == 410
    group = page.post(ROOT + '/runs/blind/seal', json={'confirm': True}).json['data']['groups']['visual']
    assert group['rated'] == 1 and group['invalid'] == group['picks'] == 0


@pytest.mark.parametrize('reason', ['selected', 'stale', 'ambiguous', 'legacy', 'old_skip', 'rated'])
def test_no_destructive_fallback(page, storage, reason):
    video = storage / 'test-A.mp4'
    video.write_bytes(b'test')
    played(page)
    if reason == 'selected':
        db.execute("UPDATE videos SET ustatus=100 WHERE vid='A'")
    elif reason == 'stale':
        send(page, 'play', 3, session='new')
    elif reason == 'ambiguous':
        (storage / 'other-A.mp4').write_bytes(b'test')
    elif reason == 'legacy':
        db.execute("UPDATE videos SET source=0 WHERE vid='A'")
    elif reason == 'old_skip':
        assert send(page, 'skip', 3).status_code == 200
    else:
        assert send(page, 'rate', 3, rating='like').status_code == 200
    assert send(
        page, 'reject', 4, revision=int(reason in ('old_skip', 'rated')), delete_local=True, delete_cloud=True
    ).status_code in (409, 410, 422)
    assert video.exists() and db.get_video('A')['dstatus'] == 200
    assert not db.scalar("SELECT count(*) FROM rec_events WHERE type='reject'")


def reject(page):
    return send(page, 'reject', 2, delete_local=True, delete_cloud=True)


@pytest.mark.parametrize(
    'payload', [dict(delete_local=True), dict(delete_cloud=True), dict(delete_cloud=1, delete_local=True)]
)
def test_confirm_both(page, storage, payload):
    (storage / 'test-A.mp4').write_bytes(b'test')
    played(page)
    assert send(page, 'reject', 2, **payload).status_code == 400
    assert db.get_video('A')['dstatus'] == 200


@pytest.mark.parametrize('status,local', [(200, True), (201, False), (201, True)])
def test_cloud_cleanup(page, storage, status, local, monkeypatch):
    path = storage / 'test-A.mp4'
    if local:
        path.write_bytes(b'test')
    db.execute(
        """UPDATE videos SET dstatus=?,fid='cloud',stale_fid='cloud',cover_fid='cover',
               stale_cover_fid='old-cover' WHERE vid='A'""",
        (status,),
    )
    calls = []
    monkeypatch.setattr(cloud, 'delete_rejected_video', lambda vid, fid: calls.append((vid, fid)))
    played(page)
    response = reject(page)
    assert response.status_code == 200 and reject(page).json == response.json
    video = db.get_video('A')
    assert video['dstatus'] == 150 and 'fid' not in video and 'stale_fid' not in video
    assert video['cover_fid'] == 'cover' and video['stale_cover_fid'] == 'old-cover'
    assert calls == [('A', 'cloud')] and not path.exists()


@pytest.mark.parametrize('column', ['fid', 'stale_fid', 'cover_fid', 'stale_cover_fid'])
def test_shared_cloud_reference(page, storage, column):
    path = storage / 'test-A.mp4'
    path.write_bytes(b'test')
    db.execute("UPDATE videos SET fid='first',stale_fid='shared' WHERE vid='A'")
    db.execute(f"UPDATE videos SET {column}='shared',ustatus=100 WHERE vid='B'")
    played(page)
    assert reject(page).status_code == 409
    assert path.exists() and db.get_video('A')['dstatus'] == 200
    assert not db.scalar('SELECT count(*) FROM rec_reject_cleanup')


def test_resume_partial_cleanup(page, storage, monkeypatch):
    path = storage / 'test-A.mp4'
    path.write_bytes(b'test')
    db.execute("UPDATE videos SET fid='new',stale_fid='old' WHERE vid='A'")
    calls = []

    def delete(vid, fid):
        assert not db.conn().in_transaction
        calls.append(fid)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE videos SET ustatus=100 WHERE vid='A'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE videos SET fid='old' WHERE vid='B'")
        if len(calls) == 2:
            raise TimeoutError()

    monkeypatch.setattr(cloud, 'delete_rejected_video', delete)
    played(page)
    assert reject(page).status_code == 502 and path.exists()
    assert db.get_video('A')['dstatus'] == 149
    assert send(page, 'reject', 2, delete_local=True).status_code == 409
    with monkeypatch.context() as patch:

        def fail(path):
            raise PermissionError()

        patch.setattr(type(path), 'unlink', fail)
        assert reject(page).status_code == 422
    pending = page.get(ROOT + '/cleanup').json['data']['items']
    assert path.exists() and pending == [{'event_id': '2', 'vid': 'A'}]
    assert page.post(ROOT + '/cleanup/retry', json={'event_id': '2'}).status_code == 200
    assert not page.get(ROOT + '/cleanup').json['data']['items']
    assert reject(page).status_code == 200
    assert not path.exists() and calls == ['new', 'old', 'old']
    assert db.scalar('SELECT revision FROM rec_state') == 1


def test_only_selected_uploads(page, storage, monkeypatch):
    from bdm.tasks import upload

    db.execute("UPDATE videos SET downloaded_at='2026-12-26T00:00:00+00:00' WHERE vid='A'")
    (storage / 'test-A.mp4').write_bytes(b'test')
    played(page)

    def uploading(path, name):
        assert not db.conn().in_transaction
        assert reject(page).status_code == 409
        return 'uploaded'

    calls = []
    monkeypatch.setattr(cloud, 'upload', uploading)
    monkeypatch.setattr(cloud, 'delete_rejected_video', lambda vid, fid: calls.append(fid))
    assert not upload.candidates(10)
    assert not upload.upload_one(db.get_video('A'))
    db.execute("UPDATE videos SET ustatus=100 WHERE vid='A'")
    assert [v['vid'] for v in upload.candidates(10)] == ['A']
    assert upload.upload_one(db.get_video('A'))
    assert reject(page).status_code == 410 and calls == []
    db.execute("UPDATE videos SET ustatus=0 WHERE vid='A'")
    assert reject(page).status_code == 200 and calls == ['uploaded']


def test_like_cleanup_keeps_training_label(page, storage, monkeypatch):
    from bdm.recommendations import frozen_feedback

    path = storage / 'test-A.mp4'
    path.write_bytes(b'video')
    db.execute("UPDATE videos SET fid='cloud',cover_fid='cover' WHERE vid='A'")
    db.execute("""INSERT INTO rec_samples(snapshot_id,instance_id,vid,role,group_key,stratum,cover_rev,cover_hash)
                  SELECT 'sblind',instance_id,vid,'candidate','group','both','rev','hash'
                  FROM rec_instances WHERE vid='A'""")
    calls = []

    def delete(vid, fid):
        calls.append(fid)
        if len(calls) == 1:
            raise TimeoutError()

    monkeypatch.setattr(cloud, 'delete_rejected_video', delete)
    payload = {'delete_local': True, 'delete_cloud': True}
    assert send(page, 'like_delete', 2, **payload).status_code == 409
    played(page)
    assert send(page, 'like_delete', 2, delete_local=True).status_code == 400
    assert not calls and path.exists()
    assert send(page, 'like_delete', 2, **payload).status_code == 502
    assert path.exists() and db.scalar('SELECT rating FROM rec_state') == 'like'
    assert page.post(ROOT + '/cleanup/retry', json={'event_id': '2'}).status_code == 200
    assert send(page, 'like_delete', 2, **payload).json['data']['rating'] == 'like'
    video = db.get_video('A')
    assert not path.exists() and calls == ['cloud', 'cloud']
    assert video['dstatus'] == 151 and video['cover_fid'] == 'cover' and not video.get('fid')
    assert not frozen_feedback()
    report = page.post(ROOT + '/runs/blind/seal', json={'confirm': True}).json['data']
    assert not report['picks'] and report['groups']['visual']['rated'] == 1
    assert [r['label'] for r in frozen_feedback()] == ['like']


def test_async_cloud_delete_is_not_success(page, monkeypatch):
    from unittest.mock import Mock

    db.execute("UPDATE videos SET dstatus=201,fid='cloud' WHERE vid='A'")
    drive = Mock()
    checks = iter([True, True, False])
    monkeypatch.setattr(cloud, 'client', lambda: drive)
    monkeypatch.setattr(cloud, '_video_exists', lambda d, fid: next(checks))
    played(page)
    assert reject(page).status_code == 502
    assert reject(page).status_code == 200
    drive.delete.assert_called_once_with('cloud', 'A.mp4')


def test_collect_is_daily_only(page):
    seed('daily', 'D')
    assert send(page, 'collect', 1, publish=True).status_code == 422
    assert send(page, 'collect', 2, 'D', 'daily', publish=False).status_code == 422
    assert db.count_videos('ustatus>0') == 0
    first = send(page, 'collect', 3, 'D', 'daily', publish=True)
    assert first.json['data']['rating'] == 'pick' and db.get_video('D')['ustatus'] == 100
    assert send(page, 'collect', 3, 'D', 'daily', publish=True).json == first.json
    assert page.get(ROOT + '/queue?purpose=daily').json['data']['items'] == []


def test_rejected_file_not_requeued_by_stale_upload(page, storage):
    from bdm.tasks import upload

    db.execute("UPDATE videos SET downloaded_at='2026-12-26T00:00:00+00:00' WHERE vid='A'")
    item = db.get_video('A')
    (storage / 'test-A.mp4').write_bytes(b'test')
    played(page)
    assert send(page, 'reject', 4, delete_local=True, delete_cloud=True).status_code == 200
    assert not upload.upload_one(item)
    assert db.get_video('A')['dstatus'] == 150


def test_sealed_skip_excluded_after_expiry(page, storage):
    path = storage / 'test-B.mp4'
    path.write_bytes(b'keep')
    send(page, 'rate', 1, rating='pick')
    send(page, 'skip', 2, vid='B', session='s2')
    page.post(ROOT + '/runs/blind/seal', json={'confirm': True})
    db.execute('UPDATE rec_state SET cooldown_until=0')
    base = page.post(ROOT + '/snapshots', json={'phase': 'baseline', 'purpose': 'daily'}).json['data']
    snap = page.post(
        ROOT + '/snapshots', json={'phase': 'frozen', 'purpose': 'daily', 'baseline_id': base['snapshot_id']}
    ).json['data']
    assert (
        db.scalar("SELECT vid FROM rec_samples WHERE snapshot_id=? AND role='candidate'", (snap['snapshot_id'],))
        == 'C'
    )
    assert snap['counts']['candidate'] == 1 and path.exists()


def test_legacy_receipt_never_schedules_cleanup(page, storage):
    played(page)
    event = dict(
        event_id='old',
        session_id='s1',
        item_id='blindA',
        run_id='blind',
        type='reject',
        revision=0,
        payload={'delete_local': True},
    )
    digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    db.execute(
        """INSERT INTO rec_events(event_id,session_id,type,digest,payload_json,response_json)
               VALUES('old','s1','reject',?,?,'{}')""",
        (digest, db.dumps(event['payload'])),
    )
    db.execute("UPDATE videos SET fid='legacy',dstatus=201 WHERE vid='A'")
    path = storage / 'test-A.mp4'
    path.write_bytes(b'old')
    assert page.post(ROOT + '/events', json=event).status_code == 200
    assert send(page, 'reject', 'old', delete_cloud=True, delete_local=True).status_code == 409
    assert db.get_video('A')['fid'] == 'legacy' and path.exists()
    assert not db.scalar('SELECT count(*) FROM rec_reject_cleanup')


def test_replacement_not_deleted_on_retry(page, storage, monkeypatch):
    path = storage / 'test-A.mp4'
    path.write_bytes(b'old')
    played(page)
    db.execute("UPDATE videos SET stale_fid='old' WHERE vid='A'")
    monkeypatch.setattr(cloud, 'delete_rejected_video', lambda vid, fid: path.write_bytes(b'replaced'))
    assert reject(page).status_code == 409
    assert reject(page).status_code == 409 and path.read_bytes() == b'replaced'
    path.unlink()
    assert reject(page).status_code == 200
