"""管理员准备样本；分析客户端仅能读取冻结快照、提交结果。"""

import hashlib
import hmac
import json
import math
from uuid import uuid4

from flask import Blueprint, Response, g, request
from flask_jwt_extended import verify_jwt_in_request

from bdm import config, db
from bdm import recommendations as rec
from bdm.api.common import ApiError, body, int_arg, ok

admin = Blueprint('admin_recommendations', __name__, url_prefix='/api/admin/recommendations')
worker = Blueprint('analysis', __name__, url_prefix='/api/analysis')


@admin.before_request
def require_admin():
    verify_jwt_in_request()


@admin.get('/inventory')
def inventory():
    return ok(rec.inventory())


@admin.get('/snapshots')
def list_snapshots():
    result = db.query("""SELECT snapshot_id, phase, purpose, seed, counts_json, stale,
            strftime('%Y-%m-%dT%H:%M:%SZ',created_at) AS created_at
            FROM rec_snapshots ORDER BY rowid DESC LIMIT 100""")
    for row in result:
        row['counts'] = json.loads(row.pop('counts_json'))
    return ok({'items': result, 'analysis_enabled': bool(config.ANALYSIS_TOKEN_SHA256)})


@admin.post('/snapshots')
def create_snapshot():
    return ok(rec.snapshot(body()))


@worker.before_request
def authenticate():
    auth = request.authorization
    if not auth or auth.type != 'bearer' or not auth.token:
        raise ApiError('需要分析凭据', 401)
    digest = hashlib.sha256(auth.token.encode()).hexdigest()
    if not hmac.compare_digest(digest, config.ANALYSIS_TOKEN_SHA256):
        raise ApiError('未授权的分析程序', 403)
    g.client = rec.digest('worker', digest)


def get_run(rid):
    run = db.query_one(
        """SELECT r.*,s.purpose,s.seed,s.counts_json FROM rec_runs r
                          JOIN rec_snapshots s USING(snapshot_id) WHERE run_id=? AND client_id=?""",
        (rid, g.client),
    )
    if not run:
        raise ApiError('未知分析批次', 404)
    return run


def summary(run):
    batches = db.query(
        'SELECT batch_no,accepted,failed FROM rec_batches WHERE run_id=? ORDER BY batch_no', (run['run_id'],)
    )
    return ok(
        {
            'run_id': run['run_id'],
            'snapshot_id': run['snapshot_id'],
            'status': run['status'],
            'seed': run['seed'],
            'counts': json.loads(run['counts_json']),
            'queue_size': run['queue_size'],
            'accepted': sum(b['accepted'] for b in batches),
            'failed': sum(b['failed'] for b in batches),
            'received_batches': [b['batch_no'] for b in batches],
        }
    )


def number(v, lo, hi):
    return type(v) in (float, int) and lo <= v <= hi and math.isfinite(v)


@worker.post('/runs')
def create_run():
    data = body()
    for field in ('request_id', 'snapshot_id', 'model', 'revision', 'preprocess'):
        if not isinstance(data.get(field), str) or not 0 < len(data[field]) <= 256:
            raise ApiError(f'{field} 缺失或过长')
    if (
        type(data.get('k')) is not int
        or not 1 <= data['k'] <= 50
        or not number(data.get('author_weight'), 0, 1)
        or type(data.get('seed')) is not int
    ):
        raise ApiError('评分参数错误')
    params = json.dumps(data, sort_keys=True)
    with db.transaction():
        old = db.query_one(
            'SELECT run_id,params_json FROM rec_runs WHERE client_id=? AND request_id=?',
            (g.client, data['request_id']),
        )
        if old:
            if old['params_json'] != params:
                raise ApiError('request_conflict', 409)
            return summary(get_run(old['run_id']))
        snapshot = db.query_one(
            """SELECT seed,revision FROM rec_snapshots JOIN rec_active USING(purpose)
                                   WHERE snapshot_id=? AND phase='frozen' AND stale=0""",
            (data['snapshot_id'],),
        )
        if not snapshot or snapshot['seed'] != data['seed']:
            raise ApiError('快照或种子不可用', 409)
        rid = uuid4().hex
        db.execute(
            """INSERT INTO rec_runs(run_id,snapshot_id,client_id,request_id,params_json,status,base_revision)
                      VALUES(?,?,?,?,?,'collecting',?)""",
            (rid, data['snapshot_id'], g.client, data['request_id'], params, snapshot['revision']),
        )
    return summary(get_run(rid))


@worker.get('/runs/<rid>')
def status(rid):
    return summary(get_run(rid))


@worker.get('/runs/<rid>/feedback')
def feedback(rid):
    run = get_run(rid)
    if run['status'] != 'collecting':
        raise ApiError('批次不可训练', 409)
    offset = int_arg('offset', 0, minimum=0)
    rows = db.query(
        """SELECT instance_id,group_key,author_key,label,cover_hash FROM rec_feedback
                       WHERE snapshot_id=? ORDER BY instance_id LIMIT 200 OFFSET ?""",
        (run['snapshot_id'], offset),
    )
    return ok({'items': rows})


@worker.get('/runs/<rid>/feedback/<instance>/cover')
def feedback_cover(rid, instance):
    from bdm.rec_covers import CoverUnavailable, get_cover

    run = get_run(rid)
    if run['status'] != 'collecting':
        raise ApiError('批次不可训练', 409)
    row = db.query_one(
        """SELECT vid,cover_hash FROM rec_feedback JOIN rec_instances USING(instance_id)
                         WHERE snapshot_id=? AND instance_id=?""",
        (run['snapshot_id'], instance),
    )
    if not row:
        raise ApiError('未找到训练样本', 404)
    try:
        raw, mime, sha, _ = get_cover(db.get_video(row['vid']), row['cover_hash'])
    except CoverUnavailable:
        raise ApiError('训练封面不可用', 404)
    resp = Response(raw, mimetype=mime, headers={'Cache-Control': 'private, no-cache'})
    resp.set_etag(sha)
    return resp


@worker.get('/runs/<rid>/samples')
def samples(rid):
    run = get_run(rid)
    if run['status'] == 'failed':
        raise ApiError('快照已失效', 409)
    limit = int_arg('limit', 200, minimum=1, maximum=200)
    start = 0
    cursor = request.args.get('after')
    if cursor:
        token, _, offset = cursor.partition(':')
        if token != rid or not offset.isdecimal() or len(offset) > 9:
            raise ApiError('游标不匹配')
        start = int(offset)
    items = db.query(
        """SELECT vid,instance_id,role,group_key,author_key,stratum,cover_rev FROM rec_samples
                        WHERE snapshot_id=? ORDER BY role DESC,vid LIMIT ? OFFSET ?""",
        (run['snapshot_id'], limit + 1, start),
    )
    return ok({'items': items[:limit], 'next': f'{rid}:{start + limit}' if len(items) > limit else None})


@worker.get('/runs/<rid>/samples/<vid>/cover')
def cover(rid, vid):
    from bdm.rec_covers import CoverUnavailable, get_cover

    run = get_run(rid)
    if run['status'] != 'collecting':
        raise ApiError('批次不可写', 409)
    sid = run['snapshot_id']
    s = db.query_one('SELECT * FROM rec_samples WHERE snapshot_id=? AND vid=?', (sid, vid))
    if not s:
        raise ApiError('未知样本', 404)
    item = db.get_video(vid)
    if not item or (
        not s['cover_hash'] and rec.digest(item.get('cover'), item.get('cover_fid')) != s['cover_rev']
    ):
        raise ApiError('封面版本已变化', 409)
    try:
        raw, mime, sha, _ = get_cover(item, s['cover_hash'])
    except CoverUnavailable:
        raise ApiError('封面不可用', 409 if s['cover_hash'] else 404)
    updated = db.execute(
        """UPDATE rec_samples SET cover_hash=? WHERE snapshot_id=? AND instance_id=?
                            AND (cover_hash IS NULL OR cover_hash=?)""",
        (sha, sid, s['instance_id'], sha),
    )
    if not updated.rowcount:
        raise ApiError('封面版本冲突', 409)
    resp = Response(raw, mimetype=mime, headers={'Cache-Control': 'private, no-cache'})
    resp.set_etag(sha)
    return resp.make_conditional(request)


def validate(item, known, k):
    s = known.get(item['vid'])
    if not s or s['instance_id'] != item.get('instance_id'):
        raise ApiError('样本不属于快照', 422)
    if item.get('status') == 'error':
        reason = item.get('reason')
        if not isinstance(reason, str) or not 1 <= len(reason) <= 120:
            raise ApiError('需要失败原因', 422)
        return (s['instance_id'], 'error', None, None, None, '{}', reason)
    if item.get('status') != 'ok' or not s['cover_hash'] or s['cover_hash'] != item.get('cover_hash'):
        raise ApiError('封面摘要或状态无效', 422)
    if s['role'] == 'reference':
        return (s['instance_id'], 'ok', None, None, None, '{}', None)
    v, a, f = (item.get(field) for field in ('visual', 'author', 'fused'))
    if not number(v, -1, 1) or not number(a, 0, 100) or not number(f, 0, 1):
        raise ApiError('分数越界', 422)
    neighbors = item.get('neighbors')
    if not isinstance(neighbors, list) or not 1 <= len(neighbors) <= k:
        raise ApiError('近邻数量错误', 422)
    scores, groups = {}, {s['group_key']}
    for n in neighbors:
        ref = known.get(n['vid']) if isinstance(n, dict) and isinstance(n.get('vid'), str) else None
        if (
            not ref
            or ref['role'] != 'reference'
            or ref['group_key'] in groups
            or not number(n.get('similarity'), -1, 1)
        ):
            raise ApiError('无效近邻', 422)
        groups.add(ref['group_key'])
        scores[ref['instance_id']] = n['similarity']
    if abs(sum(scores.values()) / len(scores) - v) > 0.00001:
        raise ApiError('视觉分与近邻不符', 422)
    return (s['instance_id'], 'ok', v, a, f, db.dumps(scores), None)


@worker.put('/runs/<rid>/batches/<int:batch>')
def submit(rid, batch):
    payload = body()
    items = payload.get('items')
    if (
        not 1 <= batch < 2**31
        or not isinstance(items, list)
        or not 1 <= len(items) <= 200
        or not all(isinstance(i, dict) and isinstance(i.get('vid'), str) for i in items)
    ):
        raise ApiError('批次格式错误')
    vids = {i['vid'] for i in items}
    if len(vids) != len(items):
        raise ApiError('重复稿件', 409)
    digest = hashlib.sha256(request.get_data()).hexdigest()
    with db.transaction() as c:
        run = get_run(rid)
        old = db.query_one(
            'SELECT digest,accepted,failed FROM rec_batches WHERE run_id=? AND batch_no=?', (rid, batch)
        )
        if old:
            if old['digest'] != digest:
                raise ApiError('batch_conflict', 409)
            return ok({'run_id': rid, 'batch_no': batch, 'accepted': old['accepted'], 'failed': old['failed']})
        if run['status'] != 'collecting':
            raise ApiError('批次不可写', 409)
        k = json.loads(run['params_json'])['k']
        for item in items:
            neighbors = item.get('neighbors', [])
            if isinstance(neighbors, list) and len(neighbors) <= k:
                vids.update(n['vid'] for n in neighbors if isinstance(n, dict) and isinstance(n.get('vid'), str))
        known = {
            s['vid']: s
            for s in db.query(
                f"""SELECT * FROM rec_samples WHERE snapshot_id=?
                                                AND vid IN ({db.marks(vids)})""",
                [run['snapshot_id'], *vids],
            )
        }
        meta = payload.get('preference_model')
        if meta is not None:
            if (
                not isinstance(meta, dict)
                or meta.get('version') != 'lr-v1'
                or not json.loads(run['counts_json']).get('feedback')
                or not isinstance(meta.get('training_sha256'), str)
                or len(meta['training_sha256']) != 64
                or len(db.dumps(meta)) > 4096
            ):
                raise ApiError('偏好模型参数无效', 422)
            encoded = json.dumps(meta, sort_keys=True)
            if run['preference_json'] is None and not db.scalar(
                'SELECT 1 FROM rec_batches WHERE run_id=?', (rid,)
            ):
                c.execute('UPDATE rec_runs SET preference_json=? WHERE run_id=?', (encoded, rid))
            elif run['preference_json'] != encoded:
                raise ApiError('偏好模型批次冲突', 409)
        elif run['preference_json']:
            raise ApiError('缺少偏好模型参数', 409)
        values = []
        for i in items:
            value = validate(i, known, k)
            scores = (None, None)
            if meta and i['status'] == 'ok' and known[i['vid']]['role'] == 'candidate':
                scores = (i.get('preference'), i.get('author_only'))
                if not all(number(x, 0, 1) for x in scores):
                    raise ApiError('个人偏好分数无效', 422)
            values.append((*value, *scores))
        ids = [v[0] for v in values]
        if db.scalar(
            f'SELECT 1 FROM rec_results WHERE run_id=? AND instance_id IN ({db.marks(ids)})', [rid, *ids]
        ):
            raise ApiError('重复提交样本', 409)
        failed = sum(v[1] == 'error' for v in values)
        c.execute('INSERT INTO rec_batches VALUES(?,?,?,?,?)', (rid, batch, digest, len(items), failed))
        c.executemany(
            """INSERT INTO rec_results(run_id,batch_no,instance_id,status,visual,author,fused,neighbors_json,reason,preference,author_only)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ((rid, batch, *v) for v in values),
        )
    return ok({'run_id': rid, 'batch_no': batch, 'accepted': len(items), 'failed': failed})


@worker.post('/runs/<rid>/complete')
def complete(rid):
    run = get_run(rid)
    if run['status'] == 'ready':
        return summary(run)
    counts = json.loads(run['counts_json'])
    if (
        run['status'] != 'collecting'
        or db.scalar('SELECT count(*) FROM rec_results WHERE run_id=?', (rid,))
        != counts['reference'] + counts['candidate']
    ):
        raise ApiError('快照失效或还有未处理项', 409)
    queue = rec.queue(run)
    with db.transaction() as c:
        current = get_run(rid)
        if current['status'] == 'ready':
            return summary(current)
        if current['status'] != 'collecting':
            raise ApiError('批次失效', 409)
        active = db.query_one('SELECT * FROM rec_active WHERE purpose=?', (run['purpose'],))
        if active['revision'] != run['base_revision'] or (run['purpose'] == 'blind' and active['run_id']):
            raise ApiError('已有其他活动批次', 409)
        if active['run_id']:
            # 日常排名可被新版替代；盲评只能管理员显式封存。
            c.execute("UPDATE rec_runs SET status='superseded' WHERE run_id=?", (active['run_id'],))
        c.executemany(
            'INSERT INTO rec_items(item_id,run_id,instance_id,seq,ranks_json) VALUES(?,?,?,?,?)',
            ((uuid4().hex, rid, i, seq, db.dumps(ranks)) for seq, (i, ranks) in enumerate(queue, 1)),
        )
        c.execute("UPDATE rec_runs SET status='ready',queue_size=? WHERE run_id=?", (len(queue), rid))
        c.execute('UPDATE rec_active SET run_id=?,revision=revision+1 WHERE purpose=?', (rid, run['purpose']))
    return summary(get_run(rid))
