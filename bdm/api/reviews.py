"""管理员单条筛选。盲评不公开；仅显式确认清理的评价可删除本地和云盘视频。"""

import hashlib
import json
import time
from collections import Counter
from itertools import combinations

from flask import Blueprint, Response, request
from flask_jwt_extended import verify_jwt_in_request

from bdm import db, reject_cleanup
from bdm.api.common import ApiError, body, int_arg, ok
from bdm.rec_covers import CoverUnavailable, get_cover
from bdm.reject_lock import video_lock
from bdm.status import UStatus

bp = Blueprint('reviews', __name__, url_prefix='/api/admin/recommendations')
CLEANUP_RATINGS = {'reject': 'dislike', 'like_delete': 'like'}
DECISIONS = {
    'rate': 'rated',
    'collect': 'rated',
    **dict.fromkeys(CLEANUP_RATINGS, 'rated'),
    'skip': 'skipped',
    'already_seen': 'already_seen',
    'playback_error': 'technical_error',
}
RATINGS = ('pick', 'like', 'neutral')


@bp.before_request
def admin():
    verify_jwt_in_request()


@bp.after_request
def private(response):
    response.cache_control.no_store = True
    return response


def purpose():
    value = request.args.get('purpose', 'blind')
    if value not in ('blind', 'daily'):
        raise ApiError('未知队列用途')
    return value


@bp.get('/cleanup')
def pending_cleanup():
    return ok({'items': db.query('SELECT event_id,vid FROM rec_reject_cleanup ORDER BY rowid LIMIT 50')})


@bp.post('/cleanup/retry')
def retry_cleanup():
    eid = body().get('event_id')
    if not isinstance(eid, str) or not eid:
        raise ApiError('需要原拒绝事件')
    vid = db.scalar('SELECT vid FROM rec_reject_cleanup WHERE event_id=?', (eid,))
    if vid:
        with video_lock(vid) as acquired:
            if not acquired:
                raise ApiError('正在清理，请稍后重试', 409)
            reject_cleanup.finish(eid)
    return ok({'pending': False})


@bp.get('/runs')
def runs():
    return ok(
        {
            'items': db.query(
                """SELECT run_id,purpose,status,queue_size,strftime('%Y-%m-%dT%H:%M:%SZ',rec_runs.created_at) AS created_at FROM rec_runs
            JOIN rec_snapshots USING(snapshot_id) WHERE purpose=? AND status IN ('ready','sealed')
            ORDER BY rec_runs.rowid DESC""",
                (purpose(),),
            )
        }
    )


# 按代次隔离：同一 vid 重新入库后不能继承旧批次。盲评名单在日常流不可见。
ITEMS = """ FROM rec_items i JOIN rec_instances n USING(instance_id) JOIN videos v USING(vid)
    JOIN rec_runs r USING(run_id) JOIN rec_snapshots s USING(snapshot_id)
    JOIN rec_active a ON a.run_id=r.run_id AND a.purpose=s.purpose
    LEFT JOIN rec_state t ON t.instance_id=i.instance_id
    WHERE r.status='ready' AND v.ustatus=0 AND (v.dstatus=200 OR (v.dstatus=201 AND coalesce(v.fid,'')!=''))
    AND (s.purpose='blind' OR NOT EXISTS(SELECT 1 FROM rec_active b JOIN rec_items h USING(run_id)
        WHERE b.purpose='blind' AND h.instance_id=i.instance_id)) """


@bp.get('/queue')
def queue():
    mode = purpose()
    rid = db.scalar('SELECT run_id FROM rec_active WHERE purpose=?', (mode,))
    if request.args.get('run_id') and request.args['run_id'] != rid:
        raise ApiError('活动批次已更新', 409)
    size = int_arg('size', 10, minimum=1, maximum=50)
    view = request.args.get('view', '')
    if view and (mode != 'daily' or view != 'continue'):
        raise ApiError('无效的续播队列')
    after = request.args.get('after')
    seq, updated = 0, 2**63 - 1
    if after:
        parts = after.split(':')
        if (
            len(parts) != 4
            or parts[:2] != [rid, view]
            or not all(x.isdecimal() and len(x) <= 18 for x in parts[2:])
        ):
            raise ApiError('游标失效')
        updated, seq = map(int, parts[2:])
    sql = (
        """SELECT i.item_id,n.vid,i.seq,i.disposition,coalesce(t.revision,0) revision,
             coalesce(t.position_ms,0) position_ms,coalesce(t.watch,'unknown') watch,t.rating,
             coalesce(t.updated,0) stamp"""
        + ITEMS
        + " AND r.run_id=? AND i.disposition='pending' "
    )
    args = [rid]
    if mode == 'daily':
        sql += ' AND t.rating IS NULL AND coalesce(t.cooldown_until,0)<=unixepoch() '
        if view:
            sql += " AND t.watch='watching' "
        else:
            sql += " AND coalesce(t.watch,'unknown') NOT IN ('watching','watched') "
    else:
        # 生成排名期间若已在别处评价或看过，则不再发放；本批中途退出仍可续评。
        sql += """ AND (EXISTS(SELECT 1 FROM rec_sessions z WHERE z.item_id=i.item_id)
                  OR (t.rating IS NULL AND coalesce(t.cooldown_until,0)<=unixepoch()
                      AND coalesce(t.watch,'unknown')='unknown')) """
    if view:
        sql += ' AND (t.updated<? OR (t.updated=? AND i.seq>?)) ORDER BY t.updated DESC,i.seq'
        args.extend([updated, updated, seq])
    else:
        sql += ' AND i.seq>? ORDER BY i.seq'
        args.append(seq)
    rows = db.query(sql + ' LIMIT ?', (*args, size + 1))
    cursor = None
    if len(rows) > size:
        last = rows[size - 1]
        cursor = f'{rid}:{view}:{last["stamp"]}:{last["seq"]}'
    for row in rows:
        del row['stamp']
    return ok({'run_id': rid, 'purpose': mode, 'items': rows[:size], 'next': cursor})


@bp.get('/items/<item_id>/poster')
def poster(item_id):
    row = db.query_one('SELECT n.vid, r.snapshot_id, i.instance_id' + ITEMS + ' AND i.item_id=?', (item_id,))
    if not row:
        raise ApiError('条目失效', 410)
    sha = db.scalar(
        'SELECT cover_hash FROM rec_samples WHERE snapshot_id=? AND instance_id=?',
        (row['snapshot_id'], row['instance_id']),
    )
    doc = db.get_video(row['vid'])
    if not sha or not doc:
        raise ApiError('缺少封面', 404)
    try:
        data, mime, _, _ = get_cover(doc, sha)
    except CoverUnavailable:
        raise ApiError('封面不可用', 404)
    return Response(data, mimetype=mime)


def progress(payload, session, state):
    seq, elapsed, position = (payload.get(k) for k in ('seq', 'elapsed_ms', 'position_ms'))
    if any(type(v) is not int or not 0 <= v <= 2**53 - 1 for v in (seq, elapsed, position)) or seq == 0:
        raise ApiError('无效进度')
    if seq <= session['last_seq'] or session['session_id'] != state['last_session']:
        return
    db.execute(
        'UPDATE rec_sessions SET elapsed_ms=max(elapsed_ms,?),last_seq=? WHERE session_id=?',
        (elapsed, seq, session['session_id']),
    )
    if state['watch'] != 'watched':
        state['position_ms'] = position
        if elapsed:
            state['watch'] = 'watching'


def validate_cleanup(item, state, session, event):
    payload = event['payload']
    if payload.get('delete_local') is not True or payload.get('delete_cloud') is not True:
        raise ApiError('需要明确确认删除本地和云盘视频')
    if (
        item['disposition'] != 'pending'
        or state['rating'] is not None
        or state['last_session'] != session['session_id']
        or session['elapsed_ms'] < 400
    ):
        raise ApiError('只能清理本次已播放的待评视频', 409)


def decision(event, item, state, session):
    kind = event['type']
    if type(event.get('revision')) is not int or event['revision'] != state['revision']:
        raise ApiError('评价版本冲突', 409)
    if item['disposition'] == 'rated' and kind not in ('rate', 'collect'):
        raise ApiError('已评价条目只能改评', 409)
    if kind == 'collect':
        if item['purpose'] != 'daily' or event['payload'].get('publish') is not True:
            raise ApiError('仅日常模式可确认公开收藏', 422)
        db.execute(
            'UPDATE videos SET ustatus=?,cloud_retry=0,cloud_error=NULL WHERE vid=?',
            (UStatus.SELECTED, item['vid']),
        )
        state.update(rating='pick', cooldown_until=None)
    elif kind in CLEANUP_RATINGS:
        validate_cleanup(item, state, session, event)
        state.update(rating=CLEANUP_RATINGS[kind], cooldown_until=None)
    elif kind == 'rate':
        rating = event['payload'].get('rating')
        if rating not in RATINGS:
            raise ApiError('评价无效')
        state['rating'] = rating
        state['cooldown_until'] = None
    elif kind == 'skip':
        state['cooldown_until'] = int(time.time()) + 7 * 86400
    elif kind == 'already_seen':
        state['watch'] = 'watched'
    state['revision'] += 1
    item['disposition'] = DECISIONS[kind]
    db.execute(
        'UPDATE rec_items SET disposition=?,rating=? WHERE item_id=?',
        (item['disposition'], state['rating'] if item['disposition'] == 'rated' else None, event['item_id']),
    )


@bp.post('/events')
def events():
    event = body()
    for field in ('event_id', 'session_id', 'item_id', 'run_id', 'type'):
        if not isinstance(event.get(field), str) or not 0 < len(event[field]) <= 128:
            raise ApiError(f'{field} 无效')
    kind, eid = event['type'], event['event_id']
    payload = event.setdefault('payload', {})
    if not isinstance(payload, dict) or kind not in (
        *DECISIONS,
        'exposure',
        'play',
        'progress',
        'ended',
        'confirm_seen',
    ):
        raise ApiError('事件无效')
    digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    if kind not in CLEANUP_RATINGS:
        return record_event(event, digest)
    vid = db.scalar(
        'SELECT vid FROM rec_items JOIN rec_instances USING(instance_id) WHERE item_id=?', (event['item_id'],)
    )
    if vid is None:
        raise ApiError('条目已失效', 410)
    with video_lock(vid) as acquired:
        if not acquired:
            raise ApiError('正在上传或清理，请稍后重试', 409)
        response = record_event(event, digest, vid)
        reject_cleanup.finish(eid)
        return response


def record_event(event, digest, locked_vid=None):
    kind, sid, eid = event['type'], event['session_id'], event['event_id']
    payload = event['payload']
    with db.transaction():
        old = db.query_one('SELECT digest,response_json FROM rec_events WHERE event_id=?', (eid,))
        if old:
            if old['digest'] != digest:
                raise ApiError('事件冲突', 409)
            return ok(json.loads(old['response_json']))
        item = db.query_one(
            'SELECT i.instance_id,i.disposition,n.vid,s.purpose' + ITEMS + ' AND i.item_id=? AND i.run_id=?',
            (event['item_id'], event['run_id']),
        )
        if not item or (locked_vid is not None and item['vid'] != locked_vid):
            raise ApiError('条目已失效', 410)
        iid = item['instance_id']
        db.execute('INSERT OR IGNORE INTO rec_state(instance_id) VALUES(?)', (iid,))
        state = db.query_one('SELECT * FROM rec_state WHERE instance_id=?', (iid,))
        new = db.execute(
            'INSERT OR IGNORE INTO rec_sessions(session_id,item_id) VALUES(?,?)', (sid, event['item_id'])
        )
        session = db.query_one('SELECT * FROM rec_sessions WHERE session_id=?', (sid,))
        if session['item_id'] != event['item_id']:
            raise ApiError('会话与条目不匹配', 409)
        if new.rowcount:
            state['last_session'] = sid
        if kind in DECISIONS:
            decision(event, item, state, session)
        elif kind == 'progress':
            progress(payload, session, state)
        elif state['last_session'] == sid:
            if kind == 'play' and state['watch'] == 'unknown':
                state['watch'] = 'watching'
            elif kind in ('ended', 'confirm_seen'):
                state.update(watch='watched', position_ms=0)
        db.execute(
            """UPDATE rec_state SET watch=:watch,position_ms=:position_ms,rating=:rating,
                      revision=:revision,cooldown_until=:cooldown_until,last_session=:last_session,
                      updated=:updated WHERE instance_id=:instance_id""",
            {**state, 'updated': time.time_ns() // 1000000 if state['last_session'] == sid else state['updated']},
        )
        result = {
            'event_id': eid,
            'item_id': event['item_id'],
            'disposition': item['disposition'],
            'revision': state['revision'],
            'watch': state['watch'],
            'rating': state['rating'],
        }
        db.execute(
            """INSERT INTO rec_events(event_id,session_id,type,digest,payload_json,response_json)
                      VALUES(?,?,?,?,?,?)""",
            (eid, sid, kind, digest, db.dumps(payload), db.dumps(result)),
        )
        if kind in CLEANUP_RATINGS:
            reject_cleanup.prepare(eid, item['vid'])
    return ok(result)


def aggregate(rid, mode):
    names = ['visual', 'random', 'fused', 'new_author'] if mode == 'blind' else ['visual']
    if db.scalar('SELECT preference_json FROM rec_runs WHERE run_id=?', (rid,)):
        names = (
            ['random', 'author_only', 'fused', 'preference', 'low_score'] if mode == 'blind' else ['preference']
        )
    fields = (
        'total',
        'rated',
        'picks',
        'skipped',
        'already_seen',
        'technical_error',
        'invalid',
        'pending',
        'elapsed_ms',
    )
    groups = {name: Counter(dict.fromkeys(fields, 0)) for name in names}
    authors = {name: Counter() for name in names}
    overlaps = Counter()
    rows = db.query(
        """SELECT ranks_json,i.rating, samples.author_key,
        CASE WHEN disposition='pending' AND (ustatus>0 OR dstatus NOT IN (200,201)
            OR (dstatus=201 AND coalesce(fid,'')='')) THEN 'invalid' ELSE disposition END AS outcome,
        coalesce((SELECT sum(elapsed_ms) FROM rec_sessions WHERE item_id=i.item_id),0) elapsed_ms
        FROM rec_items i JOIN rec_instances USING(instance_id) JOIN videos USING(vid)
        JOIN rec_runs r ON r.run_id=i.run_id
        LEFT JOIN rec_samples samples ON samples.instance_id=i.instance_id AND samples.snapshot_id=r.snapshot_id
        WHERE i.run_id=?
        UNION ALL SELECT ranks_json,NULL,NULL,'invalid',elapsed_ms FROM rec_removed WHERE run_id=?""",
        (rid, rid),
    )
    for row in rows:
        names_for_row = sorted(json.loads(row['ranks_json']))
        overlaps.update('+'.join(pair) for pair in combinations(names_for_row, 2))
        for name in names_for_row:
            authors[name][row['author_key']] += 1
            counts = groups[name]
            counts['total'] += 1
            counts[row['outcome']] += 1
            counts['picks'] += int(row['rating'] == 'pick')
            counts['elapsed_ms'] += row['elapsed_ms']
    for name, counts in groups.items():
        total, rated, picks = counts['total'], counts['rated'], counts['picks']
        counts['rate'] = picks / rated if rated else None
        counts['coverage'] = rated / total if total else None
        counts['hit_lower_bound'] = picks / total if total else None
        counts['ms_per_pick'] = counts['elapsed_ms'] / picks if picks else None
        counts['unknown_authors'] = authors[name].pop(None, 0)
        counts['distinct_authors'] = len(authors[name])
        counts['max_author_share'] = max(authors[name].values(), default=0) / total if total else None
    baseline = groups.get('random', {}).get('rate')
    for counts in groups.values():
        counts['lift'] = counts['rate'] / baseline if baseline and counts['rate'] is not None else None
    return {
        'run_id': rid,
        'overlaps': overlaps,
        'groups': groups,
        'unique_total': len(rows),
        'elapsed_ms': sum(r['elapsed_ms'] for r in rows),
    }


def get_report(rid):
    raw = db.scalar("SELECT report_json FROM rec_runs WHERE run_id=? AND status='sealed'", (rid,))
    if not raw:
        raise ApiError('批次尚未封存', 409)
    result = json.loads(raw)
    # 报告指标冻结；待发布列表只返回仍然存在、未公开、未撤回的稿件。
    result['picks'] = db.query(
        """SELECT vid,title FROM rec_items i JOIN rec_instances USING(instance_id)
        JOIN videos USING(vid) JOIN rec_state t USING(instance_id)
        WHERE i.run_id=? AND i.rating='pick' AND t.rating='pick' AND ustatus=0 ORDER BY i.seq""",
        (rid,),
    )
    return ok(result)


@bp.get('/runs/<rid>/report')
def report(rid):
    return get_report(rid)


@bp.post('/runs/<rid>/seal')
def seal(rid):
    if body().get('confirm') is not True:
        raise ApiError('请明确确认封存')
    with db.transaction():
        mode = db.scalar('SELECT purpose FROM rec_active WHERE run_id=?', (rid,))
        if mode:
            summary = aggregate(rid, mode)
            db.execute(
                "UPDATE rec_runs SET status='sealed', report_json=? WHERE run_id=?", (db.dumps(summary), rid)
            )
            db.execute('UPDATE rec_active SET run_id=NULL,revision=revision+1 WHERE run_id=?', (rid,))
    return get_report(rid)
