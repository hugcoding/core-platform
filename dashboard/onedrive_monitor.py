"""Daily NAS observation. No actions on documents or Cloud Sync."""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

ROOT = "/volume1/data/Persoonlijk/Actief/"
GRAPH = "https://graph.microsoft.com/v1.0/me/drive"
CACHE = Path("/state/msal.json")


def token(interactive=False):
    import msal

    cache = msal.SerializableTokenCache()
    if CACHE.exists() and not interactive:
        cache.deserialize(CACHE.read_text())
    app = msal.PublicClientApplication(
        os.environ["CLIENT_ID"], authority="https://login.microsoftonline.com/consumers",
        token_cache=cache, timeout=30)
    scopes = ["Files.Read"]
    if interactive:
        flow = app.initiate_device_flow(scopes=scopes)
        print(flow["message"])
        result = app.acquire_token_by_device_flow(flow)
    else:
        result = app.acquire_token_silent(scopes, account=app.get_accounts()[0])
    if not result or "access_token" not in result:
        raise RuntimeError("Graph login required")
    if cache.has_state_changed:
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(cache.serialize())
        tmp.replace(CACHE)
    return result["access_token"]


class DeltaUnsupported(Exception):
    pass


def validate_link(url, seen):
    if urlsplit(url).netloc != "graph.microsoft.com" or not url.startswith("https://") or url in seen:
        raise ValueError
    seen.add(url)


def children(get, base):
    pending = [(base, "")]
    seen, visited, files = set(), set(), {}
    while pending:
        folder, prefix = pending.pop()
        if folder in visited:
            raise ValueError
        visited.add(folder)
        url = GRAPH + "/items/" + quote(folder, safe="") + "/children?$select=id,name,size,folder,file,remoteItem"
        while url:
            validate_link(url, seen)
            page = get(url)
            for item in page["value"]:
                path = prefix + item["name"]
                if "/" in item["name"] or "remoteItem" in item or path in files:
                    raise ValueError
                if "folder" in item:
                    pending.append((item["id"], path + "/"))
                elif "file" in item:
                    files[path] = int(item["size"])
                else:
                    raise ValueError
            url = page.get("@odata.nextLink")
    return files


def graph_snapshot(get):
    # Rebuild the scoped delta snapshot daily. No stale cursor or stored paths.
    root = get(GRAPH + "/root:/Persoonlijk/Actief?$select=id,folder")
    if "folder" not in root:
        raise ValueError
    base = root["id"]
    url = GRAPH + "/items/" + quote(base, safe="") + "/delta?$select=id,name,size,parentReference,folder,file,deleted"
    items = {}
    seen = set()
    while True:
        validate_link(url, seen)
        try:
            page = get(url)
        except DeltaUnsupported:
            return children(get, base)
        for item in page["value"]:
            if "deleted" in item:
                items.pop(item["id"], None)
            else:
                items[item["id"]] = item
        if not page.get("@odata.nextLink"):
            if not page.get("@odata.deltaLink"):
                raise ValueError
            break
        url = page["@odata.nextLink"]
    files = {}
    for key, item in items.items():
        if key == base or "folder" in item:
            continue
        if "file" not in item:
            raise ValueError
        parts = []
        node = item
        visited = set()
        while node["id"] != base:
            if node["id"] in visited or "/" in node["name"]:
                raise ValueError
            visited.add(node["id"])
            parts.append(node["name"])
            parent = node["parentReference"]["id"]
            if parent == base:
                break
            node = items[parent]
        path = "/".join(reversed(parts))
        if path in files:
            raise ValueError
        files[path] = int(item["size"])
    return files


def cloud():
    import requests

    headers = {"Authorization": "Bearer " + token()}

    def get(url):
        response = requests.get(url, headers=headers, timeout=40, allow_redirects=False)
        if response.status_code in (400, 404, 405, 501) and urlsplit(url).path.endswith("/delta"):
            raise DeltaUnsupported
        if response.status_code != 200:
            raise RuntimeError
        return response.json()

    return graph_snapshot(get)


def local(root=Path("/active")):
    files = {}
    def fail(error):
        raise error
    for folder, dirs, names in os.walk(root, onerror=fail):
        if "@eaDir" in dirs:
            dirs.remove("@eaDir")
        for name in dirs + names:
            if (Path(folder) / name).is_symlink():
                raise ValueError
        for name in names:
            path = Path(folder) / name
            files[path.relative_to(root).as_posix()] = path.stat().st_size
    return files


def excluded(path):
    return path.casefold().startswith("te beoordelen/") or path.lower().endswith(".xml")


def compare(nas, remote, index, quarantine):
    expected = {p: n for p, n in nas.items() if not excluded(p)}
    counts = dict(nas=len(nas), expected=len(expected), excluded=len(nas)-len(expected))
    if index is not None:
        counts["index"] = sum(nas.get(p) != index.get(p) for p in nas.keys() | index.keys())
    if remote is not None:
        counts.update(cloud=len(remote), missing=len(expected.keys()-remote.keys()),
                      extra=len(remote.keys()-expected.keys()),
                      size=sum(expected[p] != remote[p] for p in expected.keys() & remote.keys()),
                      leaked=sum(map(excluded, remote)))
    paths = nas.keys() | (remote or {}).keys()
    counts["conflicts"] = sum(bool(re.search(r"conflicted copy|conflictkopie|conflict copy|_conflict", p, re.I)) for p in paths)
    if quarantine is not None:
        counts["returned"] = len(paths & quarantine)
    return counts


def pulse(data, now):
    scan = data["full_scans"][0]
    age = now - datetime.fromisoformat(scan["finished_at"])
    metrics = data["metrics"]
    counts = {k: int(metrics[k]) for k in ("polling_queue", "realtime_queue", "dlq")}
    services = {s["name"]: s["state"] for s in data["services"]}
    counts["workers"] = sum(services.get(k) != "healthy" for k in set(services) | {"scanner", "metadata_worker", "watcher"})
    counts["scan"] = int(bool(data["errors"] or scan["status"] != "finished"
                              or not timedelta(0) <= age <= timedelta(hours=36)
                              or scan["jobs_enqueued"] or scan["jobs_processed"]
                              or any(scan["counts"][key] for key in
                                     ("new", "changed", "cache_only", "evicted", "unverified", "absent", "deletes"))))
    return counts


def log_errors(now, directory=Path("/cloudlog")):
    import lzma

    cutoff = now - timedelta(days=1)
    total = 0
    covered = False
    latest = None
    for i in range(10):
        path = directory / ("synocloudsync.log" + (f".{i}" if i else ""))
        if not path.exists():
            path = Path(str(path) + ".xz")
        opener = lzma.open if path.suffix == ".xz" else open
        with opener(path, "rt", errors="replace") as stream:
            for line in stream:
                if not re.match(r"^\d{4}-\d\d-\d\dT", line):
                    continue
                stamp = datetime.fromisoformat(line.split()[0])
                latest = max(latest or stamp, stamp)
                if stamp < cutoff:
                    covered = True
                elif "[ERROR]" in line or "conflict copy" in line.lower():
                    total += 1
        if covered:
            break
    if not covered or latest < cutoff:
        raise ValueError
    return total


def inventory(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT path, size_bytes FROM files WHERE deleted_at IS NULL AND path LIKE %s", (ROOT+"%",))
        index = {p[len(ROOT):]: n for p, n in cur}
        cur.execute("""SELECT source_path FROM v_duplicate_cleanup_item_status
                       WHERE current_status IN ('quarantined','verified') AND source_path LIKE %s""", (ROOT+"%",))
        return index, {row[0][len(ROOT):] for row in cur}


def observe(conn, now):
    import requests

    gaps = []
    def read(label, fn):
        try:
            return fn()
        except Exception:
            gaps.append(label)
            return None

    remote = read("Graph", cloud)
    nas = read("NAS", local)
    index, quarantine = read("CORE", lambda: inventory(conn)) or (None, None)
    counts = compare(nas, remote, index, quarantine) if nas is not None else {}
    health = read("Pulse", lambda: pulse(requests.get(
        "http://dashboard:8080/api/v1/overview", timeout=30).json(), now))
    counts.update(health or {})
    errors = read("Cloud Sync-log", lambda: log_errors(now))
    if errors is not None:
        counts["log"] = errors
    warnings = [key for key, value in counts.items()
                if value and key not in {"nas", "cloud", "expected", "excluded"}]
    if not counts.get("expected"):
        warnings.append("lege selectie")
    status = "incomplete" if gaps else "warning" if warnings else "ok"
    return status, counts, gaps + warnings


def due(now):
    return (now.hour, now.minute) >= (13, 20)


def run():
    import psycopg2

    zone = ZoneInfo("Europe/Amsterdam")
    now = datetime.now(zone)
    if not due(now):
        return
    conn = psycopg2.connect(host=os.environ["DB_HOST"], port=os.environ["DB_PORT"],
                            user=os.environ["DB_USER"], password=os.environ["DB_PASS"],
                            dbname=os.environ["DB_NAME"], connect_timeout=5,
                            options="-c statement_timeout=30000")
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(215, 180)")
            if not cur.fetchone()[0]:
                return
            cur.execute("SELECT 1 FROM core_onedrive_checks WHERE day=%s", (now.date(),))
            if cur.fetchone():
                return
            status, counts, issues = observe(conn, now)
            if status != "ok":
                time.sleep(120)
                status, counts, issues = observe(conn, datetime.now(zone))
            cur.execute("""INSERT INTO core_onedrive_checks(day,status,counts,issues)
                           VALUES (%s,%s,%s,%s) ON CONFLICT(day) DO NOTHING""",
                        (now.date(), status, json.dumps(counts), issues))
            print(now.date(), status, issues)
    finally:
        conn.close()


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["login"]:
        token(True)
        print("Graph aangemeld")
    elif sys.argv[1:] == ["check"]:
        print("Graph-bestanden", len(cloud()))
    else:
        while True:
            try:
                run()
            except Exception as exc:
                print("Meting niet opgeslagen", type(exc).__name__)
            time.sleep(60)
