import csv, io, os, sqlite3, json, urllib.request, datetime
from urllib.parse import urlparse

def sync():
    url = os.environ["HOMESCREEN_CSV_URL"]
    if urlparse(url).scheme != "https" or urlparse(url).hostname != "b2b.homescreen.pl":
        raise ValueError("Invalid supplier URL")
    with urllib.request.urlopen(url, timeout=180) as response:
        raw = response.read(150_000_001)
    if len(raw) > 150_000_000:
        raise ValueError("Feed too large")
    text = raw.decode("utf-8-sig")
    dialect = csv.Sniffer().sniff(text[:65536], delimiters=";,\t")
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    key = os.environ["HOMESCREEN_ID_COLUMN"]
    if key not in (reader.fieldnames or []):
        raise ValueError("ID column missing; inspect feed headers")
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with sqlite3.connect(os.environ.get("VOLTIGO_DB", "voltigo.sqlite3")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS products (id TEXT PRIMARY KEY, payload TEXT NOT NULL, active INTEGER NOT NULL, updated TEXT NOT NULL)")
        db.execute("CREATE TEMP TABLE incoming (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        count = 0
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise ValueError("Malformed CSV row")
            ident = row[key].strip()
            if not ident:
                raise ValueError("Missing product ID")
            db.execute("INSERT INTO incoming VALUES (?,?)", (ident, json.dumps(row, ensure_ascii=False)))
            count += 1
        if not count:
            raise ValueError("Empty feed")
        db.execute("UPDATE products SET active=0 WHERE id NOT IN (SELECT id FROM incoming)")
        db.execute("INSERT INTO products SELECT id,payload,1,? FROM incoming WHERE 1 ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, active=1, updated=excluded.updated", (stamp,))
    print("Imported", count, "products")

if __name__ == "__main__":
    sync()
