"""仅新拒绝事件入队；任务存在期间冻结稿件及其视频引用。"""

SCHEMA = [
    """CREATE TABLE rec_reject_cleanup (
        event_id TEXT PRIMARY KEY REFERENCES rec_events(event_id),
        vid TEXT NOT NULL UNIQUE REFERENCES videos(vid),
        local_json TEXT NOT NULL CHECK(json_valid(local_json)),
        fid TEXT, stale_fid TEXT
    ) STRICT""",
    """CREATE TRIGGER rec_reject_guard BEFORE UPDATE OF
        vid,ustatus,dstatus,fid,stale_fid,cover_fid,stale_cover_fid,source,local_tag ON videos
        WHEN EXISTS (SELECT 1 FROM rec_reject_cleanup WHERE vid=old.vid)
        BEGIN SELECT RAISE(ABORT, '拒绝清理尚未完成'); END""",
    *[
        f"""CREATE TRIGGER rec_reject_ref_{action.split()[0]} BEFORE {action} ON videos
            WHEN EXISTS (SELECT 1 FROM rec_reject_cleanup c JOIN videos v USING(vid)
                WHERE v.fid IN (new.fid,new.stale_fid,new.cover_fid,new.stale_cover_fid)
                   OR v.stale_fid IN (new.fid,new.stale_fid,new.cover_fid,new.stale_cover_fid))
            BEGIN SELECT RAISE(ABORT, '视频引用正在清理'); END"""
        for action in ('INSERT', 'UPDATE OF fid,stale_fid,cover_fid,stale_cover_fid')
    ],
]
