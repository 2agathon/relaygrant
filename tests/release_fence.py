"""用两个独立的 SQLite 写者验证切流前后均不能重复签发编号。"""
import contextlib
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"deploy"))
from scoped_release import issuance_fence


def main():
    with tempfile.TemporaryDirectory() as folder:
        path=Path(folder)/"manager.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript("CREATE TABLE grants(id TEXT); CREATE TABLE grant_numbers(last_id INTEGER); INSERT INTO grant_numbers VALUES(8)")
            assert issuance_fence(path,True)==8
            try:
                with db:db.execute("INSERT INTO grants VALUES('fixture')")
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("切流后的旧请求仍能签发")
            assert issuance_fence(path,False,11)==11
            with db:db.execute("INSERT INTO grants VALUES('fixture')")
            try:issuance_fence(path,True)
            except RuntimeError:pass
            else:raise AssertionError("存在新决定时仍允许无人核对的回退")
            assert db.execute("SELECT COUNT(*) FROM grants").fetchone()==(1,)
    print("切流冻结、编号水位和回退保护通过")


if __name__=="__main__":
    main()
