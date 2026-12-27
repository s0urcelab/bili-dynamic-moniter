"""首轮实验：存量盘点、手选快照与确定性分组。"""

import hashlib
import hmac
import json
import re
from collections import Counter, defaultdict
from uuid import uuid4

from bdm import config, db
from bdm.api.common import ApiError
from bdm.status import DStatus, Source


def digest(*parts):
    data = json.dumps(parts, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(data.encode()).hexdigest()


def inventory(connection=None):
    rows = (connection or db.conn()).execute("""SELECT source, ustatus, dstatus,
        CASE WHEN dstatus=200 AND nullif(fid,'') IS NULL THEN 'local'
             WHEN dstatus=200 THEN 'both'
             WHEN dstatus=201 AND nullif(fid,'') IS NOT NULL THEN 'cloud'
             WHEN dstatus=201 THEN 'missing_fid' ELSE 'other' END AS stratum,
        count(*) AS total, sum(trim(cover)!='') AS cover_urls,
        sum(coalesce(cover_fid,'')!='') AS cloud_covers,
        sum(dstatus=200 AND coalesce(fid,'')='' AND ustatus=0) AS no_auto_upload
        FROM videos GROUP BY source, ustatus, dstatus, stratum ORDER BY source, ustatus, dstatus, stratum""")
    rows = [dict(row) for row in rows]
    return {'total': sum(r['total'] for r in rows), 'groups': rows}


def sample(row):
    src = row['source']
    platform = 'ac' if src == Source.IMPORT_ACFUN else 'bili' if src in (0, 1, 2) else 'unknown'
    pure = row['pure_vid'] or re.sub(r'\[p[0-9]+\]$', '', row['vid'])
    author = None
    if platform != 'unknown' and row['uid'] > 0:
        author = hmac.digest(
            config.JWT_SECRET_KEY.encode(), f'author:{platform}:{row["uid"]}'.encode(), 'sha256'
        ).hex()
    if row['dstatus'] == DStatus.LOCAL:
        storage = 'both' if row['fid'] else 'local'
    else:
        storage = 'cloud' if row['dstatus'] == DStatus.CLOUD and row['fid'] else 'other'
    return {
        'vid': row['vid'],
        'instance_id': row['instance_id'],
        'group_key': digest(platform, pure),
        'author_key': author,
        'stratum': storage,
        'cover_rev': digest(row['cover'], row['cover_fid']),
    }


def frozen_feedback():
    # 取每代稿件最后一次有效决定对应的原图摘要，不从当前文件猜测旧反馈。
    return db.query("""WITH decisions AS (
        SELECT i.instance_id,s.group_key,s.author_key,s.cover_hash,
               CASE WHEN i.disposition='skipped' THEN 'dislike' ELSE i.rating END label,
               row_number() OVER (PARTITION BY i.instance_id ORDER BY e.rowid DESC) n
        FROM rec_events e JOIN rec_sessions t USING(session_id) JOIN rec_items i USING(item_id)
        JOIN rec_runs r USING(run_id) JOIN rec_snapshots p USING(snapshot_id)
        JOIN rec_samples s ON s.snapshot_id=r.snapshot_id AND s.instance_id=i.instance_id
        WHERE e.type IN ('rate','collect','reject','like_delete','skip') AND s.cover_hash IS NOT NULL
        AND (p.purpose='daily' OR r.status='sealed')
        AND (i.disposition='rated' OR (p.purpose='blind' AND i.disposition='skipped'))
    ) SELECT instance_id,group_key,author_key,cover_hash,label FROM decisions WHERE n=1""")


def snapshot(data):
    phase, seed = data.get('phase'), data.get('seed', 42)
    excluded = data.get('exclude_vids', [])
    if (
        phase not in ('baseline', 'frozen')
        or data.get('purpose') not in ('blind', 'daily')
        or type(seed) is not int
        or not 0 <= seed < 2**31
        or not isinstance(excluded, list)
        or not all(isinstance(v, str) and v for v in excluded)
    ):
        raise ApiError('快照参数错误')
    sid, purpose = uuid4().hex, data['purpose']
    with db.transaction() as c:
        rows = db.query("""SELECT vid,instance_id,source,uid,pure_vid,dstatus,ustatus,cover,cover_fid,fid
                           FROM videos JOIN rec_instances USING(vid)""")
        selected = {r['instance_id'] for r in rows if r['ustatus'] > 0}
        counts = Counter(selected=len(selected))
        feedback = []
        if phase == 'baseline':
            items = [dict(sample(r), role='reference') for r in rows if r['ustatus'] > 0]
            counts['reference'] = len(items)
        else:
            base = data.get('baseline_id')
            if not isinstance(base, str) or not db.scalar(
                "SELECT 1 FROM rec_snapshots WHERE snapshot_id=? AND phase='baseline' AND purpose=?",
                (base, purpose),
            ):
                raise ApiError('需要相同用途的清理前快照', 409)
            before = {
                r['instance_id']
                for r in db.query('SELECT instance_id FROM rec_samples WHERE snapshot_id=?', (base,))
            }
            counts.update(removed=len(before - selected), added=len(selected - before))
            states = {
                row['instance_id']: row
                for row in db.query("""SELECT instance_id,rating,watch,
                coalesce(cooldown_until,0)>unixepoch() AS cooling FROM rec_state""")
            }
            in_review = {
                row['instance_id']
                for row in db.query("""SELECT instance_id FROM rec_items
                JOIN rec_active USING(run_id) WHERE purpose='blind' """)
            }
            # 已封存盲评中的跳过表示明确拒绝。只解释历史标签，绝不补删文件。
            rejected = {
                r['instance_id']
                for r in db.query("""SELECT DISTINCT i.instance_id
                FROM rec_items i JOIN rec_runs USING(run_id) JOIN rec_snapshots USING(snapshot_id)
                WHERE purpose='blind' AND status='sealed' AND disposition='skipped'""")
            }
            blocked = set(excluded)
            excluded_groups = {
                sample(r)['group_key'] for r in rows if r['vid'] in blocked or r['instance_id'] in in_review
            }
            feedback = [r for r in frozen_feedback() if r['group_key'] not in excluded_groups]
            if feedback:
                counts['feedback'] = len(feedback)
            forbidden = {r['group_key'] for r in feedback}
            if purpose == 'blind':
                forbidden.update(
                    r['group_key']
                    for r in db.query("""SELECT DISTINCT s.group_key
                    FROM rec_items i JOIN rec_runs r USING(run_id) JOIN rec_snapshots p USING(snapshot_id)
                    JOIN rec_samples s ON s.snapshot_id=r.snapshot_id AND s.instance_id=i.instance_id
                    WHERE p.purpose='blind' AND r.status='sealed'""")
                )
            candidates = defaultdict(list)
            items = []
            for row in rows:
                s = sample(row)
                key = s['instance_id']
                group = s['group_key']
                state = states.get(key, {})
                if key in in_review:
                    forbidden.add(group)
                    continue
                if state.get('rating') == 'pick' and s['vid'] not in blocked:
                    forbidden.add(group)
                    items.append(dict(s, role='reference'))
                elif key in before or key in selected or s['vid'] in blocked:
                    forbidden.add(group)
                    if key in before and key in selected and s['vid'] not in blocked:
                        items.append(dict(s, role='reference'))
                elif (
                    key in rejected
                    or state.get('rating')
                    or state.get('cooling')
                    or state.get('watch') == 'watched'
                    or (purpose == 'blind' and state.get('watch') == 'watching')
                ):
                    forbidden.add(group)
                elif row['ustatus'] == 0 and (
                    s['stratum'] == 'local' or (purpose == 'daily' and s['stratum'] in ('both', 'cloud'))
                ):
                    candidates[group].append(s)
            counts['reference'] = len(items)
            for group, members in candidates.items():
                if group not in forbidden:
                    pick = min(members, key=lambda m: (digest(seed, 'pick', m['vid']), m['vid']))
                    items.append(dict(pick, role='candidate'))
            counts['candidate'] = len(items) - counts['reference']
            if not counts['reference'] or not counts['candidate']:
                raise ApiError('没有有效参考或本地候选', 422)
        c.execute(
            'INSERT INTO rec_snapshots(snapshot_id,phase,purpose,seed,counts_json) VALUES(?,?,?,?,?)',
            (sid, phase, purpose, seed, db.dumps(counts)),
        )
        c.executemany(
            """INSERT INTO rec_feedback(snapshot_id,instance_id,group_key,author_key,cover_hash,label)
                  VALUES(:snapshot_id,:instance_id,:group_key,:author_key,:cover_hash,:label)""",
            (dict(r, snapshot_id=sid) for r in feedback),
        )
        c.executemany(
            """INSERT INTO rec_samples(snapshot_id,instance_id,vid,role,group_key,author_key,stratum,cover_rev)
                         VALUES(:snapshot_id,:instance_id,:vid,:role,:group_key,:author_key,:stratum,:cover_rev)""",
            (dict(s, snapshot_id=sid) for s in items),
        )
    return {'snapshot_id': sid, 'counts': counts, 'seed': seed, 'phase': phase, 'purpose': purpose}


def queue(run):
    rows = db.query(
        """SELECT s.instance_id,vid,role,author_key,visual,fused,preference,author_only,neighbors_json FROM rec_results r
                       JOIN rec_samples s ON s.instance_id=r.instance_id AND s.snapshot_id=?
                       WHERE run_id=? AND status='ok' """,
        (run['snapshot_id'], run['run_id']),
    )
    refs = {r['instance_id']: r for r in rows if r['role'] == 'reference'}
    pool = [r for r in rows if r['role'] == 'candidate']
    if not refs or not pool:
        raise ApiError('有效参考或候选为空', 422)
    for item in pool:
        if not all(n in refs for n in json.loads(item['neighbors_json'])):
            raise ApiError('近邻未成功提取', 422)
    authors = {r['author_key'] for r in refs.values()}
    visual = sorted(pool, key=lambda r: (-r['visual'], r['vid']))
    personalized = any(r['preference'] is not None for r in pool)
    if personalized and any(r['preference'] is None or r['author_only'] is None for r in pool):
        raise ApiError('个人偏好结果不完整', 422)
    if personalized:
        preference = sorted(pool, key=lambda r: (-r['preference'], r['vid']))
    if run['purpose'] == 'daily':
        order = preference if personalized else visual
        name = 'preference' if personalized else 'visual'
        return [(r['instance_id'], {name: i}) for i, r in enumerate(order, 1)]

    def shuffle(items, label):
        return sorted(items, key=lambda r: (digest(run['seed'], label, r['vid']), r['vid']))

    groups = {
        'visual': visual,
        'random': shuffle(pool, 'random'),
        'fused': sorted(pool, key=lambda r: (-r['fused'], r['vid'])),
        'new_author': [r for r in visual if r['author_key'] and r['author_key'] not in authors],
    }
    if personalized:
        del groups['visual'], groups['new_author']
        groups['author_only'] = sorted(shuffle(pool, 'author-tie'), key=lambda r: -r['author_only'])
        groups['preference'] = preference
        groups['low_score'] = shuffle(preference[-max(50, len(pool) // 5) :], 'low-score')
    ranks = defaultdict(dict)
    for name, group in groups.items():
        for rank, r in enumerate(group[:50], 1):
            ranks[r['instance_id']][name] = rank
    return [
        (r['instance_id'], ranks[r['instance_id']]) for r in shuffle(pool, 'blind') if r['instance_id'] in ranks
    ]
