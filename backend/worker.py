import os, time, sqlite3, pathlib, datetime, logging
from sync import sync
logging.basicConfig(level=logging.INFO)
db = pathlib.Path(os.environ.get("VOLTIGO_DB", "/data/voltigo.sqlite3"))
interval = 21600
def backup():
    folder = db.parent / "backups"
    folder.mkdir(exist_ok=True)
    name = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    tmp = folder / (name + ".tmp")
    with sqlite3.connect(db) as source, sqlite3.connect(tmp) as target:
        source.backup(target)
        if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Backup integrity check failed")
    tmp.rename(folder / (name + ".sqlite3"))
    for old in sorted(folder.glob("*.sqlite3"))[:-28]:
        old.unlink()
while True:
    try:
        sync()
        backup()
        logging.info("Synchronization and backup complete")
    except Exception:
        logging.exception("Synchronization or backup failed")
        time.sleep(300)
        continue
    time.sleep(interval)
