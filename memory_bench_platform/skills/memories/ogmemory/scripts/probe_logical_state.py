"""Read the dedicated, disposable oGMemory instance. Never mutate storage."""
import hashlib
import json
import os
import socket
from pathlib import Path
from urllib.request import urlopen

MODE = "fresh-instance-v1"
COUNTS = {"vector_rows", "scopes", "usage_rows", "agfs_files", "chroma_files", "pending"}


def unsettled(path):
    if ".outbox-done" in path.parts:
        return json.loads(path.read_text()).get("status") != "DONE"
    return any("outbox" in part for part in path.parts)


def owned_dsn(dsn):
    expected = dict(host="vector", port="5432", user="gaussdb", dbname="postgres")
    return {k: v for k, v in dsn.items() if k != "password"} == expected


def observe():
    if os.environ.get("OGMEM_STATE_MODE") != MODE:
        raise ValueError("unknown_instance")
    import yaml
    import psycopg2
    from psycopg2.extensions import parse_dsn

    config = yaml.safe_load(Path("/tmp/ogmem.resolved.yaml").read_text())
    agfs = yaml.safe_load(Path("/opt/agfs/config.yaml").read_text())
    local = agfs["plugins"]["localfs"]
    vector = config["vector_db"]
    dsn = parse_dsn(vector["connection_string"])
    if (vector["type"] != "opengauss" or vector["table_name"] != "vector_index"
            or not owned_dsn(dsn) or any(k in os.environ for k in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS"))
            or agfs["cachefs"]["enabled"] is not False or local["enabled"] is not True
            or local["config"]["local_dir"] != "/data/agfs" or local["path"] != "/local"
            or config["agfs"]["mount_prefix"] != "/local/plugin"
            or config["agfs"]["base_url"] != "http://127.0.0.1:1833"):
        raise ValueError("unknown_storage")
    port = int(os.environ["BENCH_PORT"])
    with urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=5) as response:
        health = json.load(response)
    if health["status"] != "ok" or health["agfs"] is not True or health["storage_backend"] != "agfs":
        raise ValueError("not_ready")
    with psycopg2.connect(vector["connection_string"], connect_timeout=5) as db:
        with socket.fromfd(db.fileno(), socket.AF_INET, socket.SOCK_STREAM) as connection:
            if connection.getpeername() != (socket.gethostbyname("vector"), 5432):
                raise ValueError("unexpected_database")
        with db.cursor() as cur:
            cur.execute("SELECT current_schema, current_user, current_database()")
            if cur.fetchone() != ("gaussdb", "gaussdb", "postgres"):
                raise ValueError("unexpected_schema")
            cur.execute("SELECT count(*), count(DISTINCT account_id) FROM gaussdb.vector_index")
            rows, scopes = cur.fetchone()
            cur.execute("SELECT count(*) FROM gaussdb.model_usage_events")
            usage, = cur.fetchone()
    counts = dict(vector_rows=rows, scopes=scopes, usage_rows=usage, pending=0)
    for store in ("agfs", "chroma"):
        root = Path("/data") / store
        counts[store + "_files"] = 0
        def fail(error):
            raise error
        for path, dirs, files in os.walk(root, onerror=fail):
            if any((Path(path) / name).is_symlink() for name in dirs + files):
                raise ValueError("unknown_storage")
            counts[store + "_files"] += len(files)
            if any("outbox" in part for part in Path(path).parts):
                counts["pending"] += sum(unsettled(Path(path) / file) for file in files)
    return counts


def digest(counts):
    if (counts.keys() != COUNTS or counts["pending"]
            or any(type(n) is not int or n < 0 for n in counts.values())):
        raise ValueError("incomplete_state")
    payload = dict(contract=MODE, schema="ogmemory-agfs-opengauss/1",
                   seed="empty", ready=True, counts=counts)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def emit(check):
    try:
        print(json.dumps(dict(ok=True, state_digest=check())))
        return 0
    except Exception:
        print(json.dumps(dict(ok=False, reason="state_unverified")))
        return 1


if __name__ == "__main__":
    raise SystemExit(emit(lambda: digest(observe())))
