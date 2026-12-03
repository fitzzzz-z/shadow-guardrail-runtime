"""Verify the packaged fixture, replay it, and optionally serve the local dashboard."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from core.replay import replay
from core.store import connect
from dashboard.server import main as serve
from fixtures.generate import generate

ROOT = Path(__file__).resolve().parent


def ledger_digest(db):
    rows = db.execute("SELECT * FROM ledger WHERE run_id='synthetic' ORDER BY strategy,slot")
    digest = sha256()
    for row in rows:
        digest.update((json.dumps(list(row),separators=(",", ":")) + "\n").encode())
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--port", type=int, default=8876)
    args = parser.parse_args()
    csv = ROOT / "fixtures/synthetic.csv"
    expected = json.loads((ROOT / "fixtures/expected.json").read_text())
    data = csv.read_bytes()
    if generate() != data or sha256(data).hexdigest() != expected["ohlcv_sha256"]:
        raise SystemExit("Synthetic dataset verification failed")
    db_path = ROOT / ".runtime/synthetic.sqlite"
    with closing(connect(db_path)) as db:
        replay(db,csv,json.loads((ROOT/"config.json").read_text()),"sample","synthetic")
        ledger = ledger_digest(db)
        if ledger != expected["ledger_sha256"]:
            raise SystemExit("Ledger verification failed")
        print(f"PASS OHLCV {expected['ohlcv_sha256']}\nPASS ledger {ledger}",flush=True)
    if not args.verify_only:
        serve(["--db",str(db_path),"--host","127.0.0.1","--port",str(args.port)])


if __name__ == "__main__":
    main()
