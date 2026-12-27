import hashlib
import os
from contextlib import contextmanager

from bdm import config


@contextmanager
def video_lock(vid):
    """API 与上传 worker 共用非阻塞文件锁；进程退出即释放，无需超时抢占。"""
    key = hashlib.sha256(vid.encode()).hexdigest()[:3]
    with open(f'{config.DB_PATH}.video-{key}.lock', 'a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True
