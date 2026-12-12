"""Create an independent SQLite backup or restore it into a new directory."""
import argparse
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from .store import Store


@contextmanager
def engine_lock(database):
    import fcntl
    path = Path(database).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".runner.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("已有引擎使用该账户库") from exc
        yield


def copy_database(source, destination):
    source, destination = Path(source).resolve(strict=True), Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=destination.parent, suffix=".sqlite")
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            if not src.execute("SELECT 1 FROM sqlite_master WHERE name='fills' AND type='table'").fetchone():
                raise ValueError("未识别交易数据库")
            with closing(sqlite3.connect(name)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("数据库完整性检查失败")
                dst.execute("PRAGMA journal_mode=DELETE")
        os.link(name, destination)  # Publish complete file, never overwrite an existing ledger.
    finally:
        os.unlink(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("backup", "restore"):
        command = sub.add_parser(action)
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
    migrate = sub.add_parser("migrate")
    migrate.add_argument("database", type=Path)
    args = parser.parse_args()
    if args.action == "migrate":
        with engine_lock(args.database), closing(Store(args.database.resolve(strict=True)).db):
            pass
    else:
        copy_database(args.source, args.destination)


if __name__ == "__main__":
    main()
