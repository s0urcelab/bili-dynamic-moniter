"""评价后只清理视频。持久化原始目标，同一事件可在部分失败后继续。"""

import json
import os
from pathlib import Path

from bdm import cloud, config, db, media
from bdm.api.common import ApiError
from bdm.status import DStatus, Source


def check_reference(vid, fid):
    if (
        not fid
        or fid != fid.strip()
        or db.scalar(
            """SELECT 1 FROM videos WHERE ? IN (cover_fid,stale_cover_fid)
           OR (vid<>? AND ? IN (fid,stale_fid)) LIMIT 1""",
            (fid, vid, fid),
        )
    ):
        raise ApiError('云盘文件标识无效或存在其他引用，已停止删除', 409)


def local_target(video, required):
    vid = video['vid']
    if not vid or any(c in vid for c in ('/', chr(92), ':', chr(0))):
        raise ApiError('稿件标识不安全', 422)
    # glob 会吞掉目录读取错误，不能把不可读当作已清空。
    modern = video['source'] in (Source.DYNAMIC, Source.IMPORT_BILI, Source.IMPORT_ACFUN)
    root = Path(config.MEDIA_ROOT)
    if modern:
        suffix = os.path.normcase(f'-{vid}.mp4')
        files = [p for p in root.iterdir() if os.path.normcase(p.name).endswith(suffix)]
    else:
        files = media.video_files(video)
    if not files and not required:
        return None
    if len(files) != 1 or not modern:
        raise ApiError('无法唯一定位本地视频，已停止删除', 422)
    path = Path(files[0])
    if (
        path.parent.resolve() != root.resolve()
        or path.is_symlink()
        or not path.is_file()
        or not path.name.endswith(f'-{vid}.mp4')
    ):
        raise ApiError('本地文件路径不符合要求，已停止删除', 422)
    stat = path.stat()
    return [str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def prepare(eid, vid):
    video = db.get_video(vid)
    try:
        local = local_target(video, video['dstatus'] == DStatus.LOCAL)
    except OSError as exc:
        raise ApiError('无法核对本地视频，已停止删除', 422) from exc
    fid, stale = video.get('fid'), video.get('stale_fid')
    for target in {fid, stale} - {None}:
        check_reference(vid, target)
    db.execute('UPDATE videos SET dstatus=? WHERE vid=?', (DStatus.REJECTING, vid))
    db.execute(
        'INSERT INTO rec_reject_cleanup(event_id,vid,local_json,fid,stale_fid) VALUES(?,?,?,?,?)',
        (eid, vid, db.dumps(local), fid, stale),
    )


def finish(eid):
    """持有稿件锁。每个已确认删除的 fid 单独提交，最后才移除本地文件。"""
    task = db.query_one(
        'SELECT c.*,e.type FROM rec_reject_cleanup c JOIN rec_events e USING(event_id) WHERE event_id=?', (eid,)
    )
    if not task:
        return  # 已完成或旧版回执，不从历史反馈推断清理意图
    vid = task['vid']
    for fid in dict.fromkeys((task['fid'], task['stale_fid'])):
        if fid is None:
            continue
        check_reference(vid, fid)
        try:
            cloud.delete_rejected_video(vid, fid)
        except Exception as exc:
            cloud.reset()
            raise ApiError('评价已记录，云盘删除未确认，请重试原事件', 502) from exc
        db.execute(
            """UPDATE rec_reject_cleanup SET fid=nullif(fid,?),stale_fid=nullif(stale_fid,?)
                      WHERE event_id=?""",
            (fid, fid, eid),
        )
    with db.transaction():
        original = json.loads(task['local_json'])
        try:
            current = local_target(db.get_video(vid), False)
            if current is not None:
                if current != original:
                    raise ApiError('本地视频已变化，清理未完成', 409)
                Path(current[0]).unlink()
            elif original and os.path.lexists(original[0]):
                raise ApiError('本地路径已变化，清理未完成', 409)
        except OSError as exc:
            raise ApiError('评价已记录，本地删除未完成，请重试原事件', 422) from exc
        db.execute('DELETE FROM rec_reject_cleanup WHERE event_id=?', (eid,))
        db.execute(
            'UPDATE videos SET dstatus=?,fid=NULL,stale_fid=NULL,uploaded_at=NULL WHERE vid=?',
            (DStatus.LIKED_REMOVED if task['type'] == 'like_delete' else DStatus.REJECTED, vid),
        )
