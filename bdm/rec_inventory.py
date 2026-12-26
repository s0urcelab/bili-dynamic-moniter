"""M0: 无需启动 API 或升级数据库，只读盘点 v1/v2。"""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from bdm import config


def inspect(path):
    from bdm.recommendations import inventory

    uri = Path(path).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA query_only=ON')
        return inventory(connection)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=config.DB_PATH)
    args = parser.parse_args()
    print(json.dumps(inspect(args.db), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
