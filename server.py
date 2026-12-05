"""FICSIT monitor - serves the page, proxies Ficsit Remote Monitoring (FRM) so the browser has no CORS issues,
and records power/production history so the charts have data from before the page was opened.

  python server.py [--port 8090] [--host 127.0.0.1] [--frm http://localhost:8080] [--no-history] [--auto-update] [--no-update-check]

/api/<endpoint>  ->  <FRM URL>/<endpoint>   (responses cached 1 s, big ones 4 s, so several open pages don't multiply FRM load)
/hist/power?mins=60       power history per grid (sampled every 5 s, kept 24 h)
/hist/production?mins=60  produced/consumed per item and generation per generator type (sampled every 15 s, kept 24 h)
/hist/sink?mins=60        AWESOME Sink points per minute (from the running total, sampled every 15 s, kept 24 h)
/hist/extractors          each extractor's average output over the last 10 and 60 minutes (not saved across restarts)
/sinks                    each AWESOME Sink and the machines whose belts lead into it (worked out at most once a minute)
/hypertubes               tube networks, entrances (power) and the open ends rides shoot out of (at most every 30 s)
/logistics                every belt, conveyor lift and pipe (tier, production / power) and their networks, plus pipe head
                          lift: pumps and pipe runs higher than their source can push (worked out every 60 s while a page
                          shows them, every 5 min for a page in the background, else not at all)
/update/status            this version, and whether a newer GitHub release is out (checked every 6 h; see updater.py)
POST /update              install it and restart (only from this machine); POST /update/check: check GitHub now

By default it only listens on this machine (127.0.0.1). Use --host 0.0.0.0 to reach it from other
devices on your network. The FRM URL can also be set with the FRM_URL environment variable.
History is saved to history.sqlite3 next to this file, so it survives a restart.
When FRM stops answering (game server down, restarting, a session loading), every /api call gets the last answer FRM
gave instead, marked with an X-Stale header (when it's from); the page then says it's showing the last known state.
Those answers are saved in laststate/ with an index in laststate.json.gz, so this works after a restart too.
Run tools/fetch_assets.py once first to get the map tiles, vehicle pictures and icons.
"""
import argparse
import collections
import contextlib
import datetime
import gzip
import hashlib
import http.client
import http.server
import io
import itertools
import json
import math
import os
import pathlib
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import updater
from tools import map_tiles

ROOT = pathlib.Path(__file__).parent
ALLOWED = {"getFactoryCart", "getVehicles", "getTruckStation", "getVehiclePaths", "getTrains", "getTrainStation",
           "getTrainRails", "getDrone", "getDroneStation",
           "getFactory", "getExtractor", "getGenerators", "getPower", "getPowerUsage", "getSwitches", "getSessionInfo",
           "getBelts", "getLifts", "getSplitterMerger", "getStorageInv", "getFluidBuffer", "getCrateInv", "getPipes", "getPipeJunctions", "getPump",
           "getCables", "getPowerPoles",
           "getProdStats", "getSpaceElevator", "getHUBTerminal", "getTradingPost", "getSchematics", "getResearchTrees",
           "getResourceSink", "getPlayer", "getWorldInv", "getCloudInv", "getArtifacts", "getPowerSlug", "getDropPod", "getResourceNode",
           "getRecipes", "getResourceSinkBuilding", "getExplorationSink", "getSinkList",
           "getHypertube", "getHyperEntrance", "getHyperJunctions"}
# Never forwarded to FRM (comma-separated in $FRM_BLOCK): for an endpoint that crashes the game on a mismatched mod build.
BLOCKED = set(filter(None, os.environ.get("FRM_BLOCK", "").split(",")))
FRM = os.environ.get("FRM_URL", "http://localhost:8080").rstrip("/")
CACHE_S = 1.0
# Big replies are kept a little longer, so tabs, other pages and the recorder fetching them at different moments share
# one request. 4 s, not 5: tabs poll these every 5 s and should still get a fresh copy each time.
SLOW_CACHE_S = dict.fromkeys(("getFactory", "getExtractor", "getGenerators", "getPowerUsage", "getCables", "getPowerPoles",
                              "getStorageInv", "getVehiclePaths", "getBelts", "getPipes", "getResourceNode", "getHypertube"), 4.0)
HISTORY_FILE = ROOT / "history.json"
HISTORY_DB = ROOT / "history.sqlite3"
LAST_FILE = ROOT / "laststate.json.gz"   # the last answer FRM gave for each endpoint (served while FRM is down)
LAST_DIR = ROOT / "laststate"
LAST_SAVE_S = 300
OFFLINE_RETRY_S = 5   # while FRM is down: check this often whether it's back (pages get the last answer at once)
KEEP_S = 24 * 3600
POWER_EVERY_S, PROD_EVERY_S, SAVE_EVERY_S = 5, 15, 60
WIKI_IMAGES = json.loads((ROOT / "wiki-images.json").read_text(encoding="utf-8"))


# ---- FRM access with a short cache ------------------------------------------------------------
_cache, _cache_lock = {}, threading.Lock()
_ep_locks = {ep: threading.Lock() for ep in ALLOWED}

# Snapshot bases live on disk; very large changed snapshots are sent whole rather than parsed twice.
_snapshot_versions, _snapshot_lock = {}, threading.Lock()
_snapshot_dir = tempfile.TemporaryDirectory(prefix="ficsit-snapshots-")
DELTA_MAX_BYTES = 8 * 1024 * 1024
_derived_retired, _derived_lock = set(), threading.Lock()


class _HashWriter(io.RawIOBase):
    def __init__(self, target):
        self.target = target
        self.digest = hashlib.sha256()
        self.size = 0

    def writable(self):
        return True

    def write(self, data):
        self.digest.update(data)
        self.size += len(data)
        return self.target.write(data)


def _write_derived(value):
    name = None
    try:
        fd, name = tempfile.mkstemp(dir=_snapshot_dir.name, suffix=".gz")
        with os.fdopen(fd, "wb") as target, gzip.GzipFile(fileobj=target, mode="wb", compresslevel=5, mtime=0) as packed:
            writer = _HashWriter(packed)
            with io.TextIOWrapper(io.BufferedWriter(writer), encoding="utf-8") as text:
                json.dump(value, text, separators=(",", ":"))
        return pathlib.Path(name), writer.digest.hexdigest(), writer.size
    except OSError as e:
        if name:
            os.unlink(name)
        raise StorageError(f"cannot store computed response: {e}") from e
    except BaseException:
        if name:
            os.unlink(name)
        raise


def _retire_derived(entry):
    with _derived_lock:
        if entry:
            _derived_retired.add(entry[0])
        for path in list(_derived_retired):
            try:
                path.unlink(missing_ok=True)
                _derived_retired.discard(path)
            except OSError:
                pass  # A response may still be reading it on Windows.


def snapshot_delta(endpoint, body, since, object_mode=False):
    with _snapshot_lock, _analytics_lock:
        return _snapshot_delta(endpoint, body, since, object_mode)


def _snapshot_delta(endpoint, body, since, object_mode=False):
    version = hashlib.sha256(body).hexdigest()
    full = gzip.compress(body, compresslevel=5, mtime=0)
    if since == version:
        delta = {"set": {}, "unset": [], "arrays": {}} if object_mode else {"changed": [], "added": [], "removed": []}
        packed = gzip.compress(json.dumps(delta, separators=(",", ":")).encode(), compresslevel=5, mtime=0)
        return (packed, version, True) if len(packed) < len(full) else (full, version, False)
    if len(body) > DELTA_MAX_BYTES:
        return full, version, False
    versions = _snapshot_versions.setdefault(endpoint, collections.OrderedDict())
    previous_path = versions.get(since)
    previous = previous_path.read_bytes() if previous_path else None
    if version not in versions:
        fd, name = tempfile.mkstemp(dir=_snapshot_dir.name, suffix=".gz")
        with os.fdopen(fd, "wb") as f:
            f.write(full)
        versions[version] = pathlib.Path(name)
    versions.move_to_end(version)
    while len(versions) > 16:
        versions.popitem(last=False)[1].unlink()
    if previous is None:
        return full, version, False
    def same(a, b):
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            return a.keys() == b.keys() and all(same(v, b[k]) for k, v in a.items())
        if isinstance(a, list):
            return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
        return a == b
    try:
        def index(records):
            if not isinstance(records, list):
                raise ValueError("snapshot is not a list")
            result = {}
            for record in records:
                if not isinstance(record, dict) or not isinstance(record.get("ID"), str) or record["ID"] in result:
                    raise ValueError("records need unique string IDs")
                result[record["ID"]] = record
            return result
        after = json.loads(body)
        before = json.loads(gzip.decompress(previous))
        if object_mode:
            if not isinstance(before, dict) or not isinstance(after, dict):
                raise ValueError("snapshot is not an object")
        else:
            before, after = index(before), index(after)
    except (ValueError, UnicodeDecodeError) as e:
        print(f"{endpoint} delta unavailable: {e}", flush=True)
        return full, version, False
    if object_mode:
        updated, arrays = {}, {}
        for key, value in after.items():
            old = before.get(key)
            if key in before and same(old, value):
                continue
            if isinstance(old, list) and isinstance(value, list) and len(old) == len(value):
                arrays[key] = [[i, entry] for i, entry in enumerate(value) if not same(old[i], entry)]
            else:
                updated[key] = value
        delta = {"set": updated, "unset": [k for k in before if k not in after], "arrays": arrays}
    else:
        changed = []
        for key, b in after.items():
            if key not in before:
                continue
            a = before[key]
            updated = {k: v for k, v in b.items() if k not in a or not same(a[k], v)}
            removed = [k for k in a if k not in b]
            if updated or removed:
                changed.append({"id": key, "set": updated, "unset": removed})
        delta = {"changed": changed, "added": [v for k, v in after.items() if k not in before],
                 "removed": [k for k in before if k not in after]}
        if list(before) != list(after):
            delta["order"] = list(after)
    packed = gzip.compress(json.dumps(delta, separators=(",", ":")).encode(), compresslevel=5, mtime=0)
    return (packed, version, True) if len(packed) < len(full) else (full, version, False)


# ---- last known state: what FRM last answered, for when it's down -----------------------------
_last, _last_lock = {}, threading.Lock()   # endpoint -> (unix time, gzip path, sha256, uncompressed size)
_net = {"down_since": None, "dirty": False}
_save_wake = threading.Event()
_save_lock = threading.Lock()
_retired = set()
_saved_paths = set()


def _clean_retired():
    protected = _saved_paths | {entry[1] for entry in _last.values()}
    for path in list(_retired - protected):
        try:
            path.unlink(missing_ok=True)
            _retired.discard(path)
        except OSError:
            pass  # Windows may still have the file open for a response.


class StorageError(Exception):
    pass


def _store_response(source, expected=None):
    digest, size = hashlib.sha256(), 0
    name = None
    try:
        LAST_DIR.mkdir(exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="response-", suffix=".gz", dir=str(LAST_DIR))
        with os.fdopen(fd, "wb") as target, gzip.GzipFile(fileobj=target, mode="wb", compresslevel=5, mtime=0) as packed:
            while True:
                try:
                    chunk = source.read(65536)
                except (OSError, http.client.HTTPException) as e:
                    raise ConnectionError(f"reading FRM response: {e}") from e
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                packed.write(chunk)
            if expected is not None and size != expected:
                raise ConnectionError(f"incomplete FRM response: expected {expected} bytes, got {size}")
    except ConnectionError:
        if name:
            os.unlink(name)
        raise
    except OSError as e:
        if name:
            os.unlink(name)
        raise StorageError(f"cannot store FRM response: {e}") from e
    except BaseException:
        if name:
            os.unlink(name)
        raise
    return pathlib.Path(name), digest.hexdigest(), size


def _open_last(endpoint):
    with _last_lock:
        entry = _last.get(endpoint)
        if entry:
            return entry, entry[1].open("rb")
    return None, None


def last_load():
    try:
        with gzip.open(LAST_FILE, "rt", encoding="utf-8") as f:
            for ep, value in history_entries(f):
                if ep not in ALLOWED:
                    continue
                if len(value) == 4:
                    t, name, digest, size = value
                    path = LAST_DIR / name
                    if path.parent == LAST_DIR and path.name == name and path.is_file():
                        _last[ep] = (t, path, digest, size)
                        _saved_paths.add(path)
                    else:
                        print(f"Missing saved response for {ep}: {path}", flush=True)
                else:
                    t, body = value
                    path, digest, size = _store_response(io.BytesIO(body.encode()))
                    _last[ep] = (t, path, digest, size)
                    _net["dirty"] = True
    except FileNotFoundError:
        return
    except (OSError, ValueError, TypeError, StorageError) as e:
        print(f"Cannot load last state: {e}", flush=True)


def last_save():
    with _save_lock:
        with _last_lock:
            if not _net["dirty"]:
                return
            data = {ep: [t, path.name, digest, size] for ep, (t, path, digest, size) in _last.items()}
            _net["dirty"] = False
        tmp = LAST_FILE.with_suffix(".tmp")
        try:
            with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(tmp, LAST_FILE)
        except OSError:
            with _last_lock:
                _net["dirty"] = True
            raise
        with _last_lock:
            _saved_paths.clear()
            _saved_paths.update(LAST_DIR / value[1] for value in data.values())
            _clean_retired()


def last_saver():
    while True:
        _save_wake.wait(LAST_SAVE_S)   # every few minutes, and at once when FRM goes down
        _save_wake.clear()
        try:
            last_save()
        except OSError as e:
            print(f"Cannot save last state: {e}", flush=True)


def last_snapshot():
    """While FRM is up: every few minutes, fetch whatever no page has asked for lately, so the saved last state covers
    every tab (not only the ones that happened to be open when the game server went down)."""
    while True:
        time.sleep(LAST_SAVE_S)
        if _net["down_since"] is not None:
            continue
        for ep in sorted(ALLOWED - BLOCKED):
            with _last_lock:
                t = _last.get(ep, (0,))[0]
            if time.time() - t >= LAST_SAVE_S:
                _, stream, _, _, _ = frm_file(ep, 60)
                stream.close()
                if _net["down_since"] is not None:
                    break
                time.sleep(0.2)   # spread the load on the game thread


def frm_down(why):
    if _net["down_since"] is None:
        with _last_lock:   # when FRM last answered (also right after this server restarts with FRM already down)
            _net["down_since"] = max((entry[0] for entry in _last.values()), default=time.time())
        print(f"FRM not answering ({why}) - serving the last known state")
        _save_wake.set()


def frm_prober():
    """While FRM is down, check every few seconds whether it's back (in the background, so no page waits on it)."""
    while True:
        time.sleep(OFFLINE_RETRY_S)
        if _net["down_since"] is None:
            continue
        try:
            with urllib.request.urlopen(f"{FRM}/getPower", timeout=10) as r:
                while r.read(65536):
                    pass
        except (urllib.error.URLError, OSError):   # HTTPError too: a 503 while a session loads isn't "back" yet
            continue
        with _cache_lock:
            _cache.clear()   # nothing from before the gap counts as fresh
        _net["down_since"] = None
        print("FRM is answering again")


def frm_file(endpoint, max_age=None):
    """Return status, an open gzip stream, stale timestamp, hash and uncompressed size."""
    if endpoint in BLOCKED:
        return _frm_error(503, b'{"error":"endpoint blocked (FRM_BLOCK)"}')
    if max_age is None:
        max_age = SLOW_CACHE_S.get(endpoint, CACHE_S)
    with _ep_locks[endpoint]:
        with _cache_lock:
            hit = _cache.get(endpoint)
        if hit and time.monotonic() - hit < max_age:
            entry, stream = _open_last(endpoint)
            if entry:
                return 200, stream, None, entry[2], entry[3]
        # FRM is down: never wait on it (a refused connection to "localhost" alone takes Windows ~2 s): hand out the
        # last answer, or fail at once if there isn't one. frm_prober() notices when it's back.
        if _net["down_since"] is not None:
            entry, stream = _open_last(endpoint)
            if entry:
                return 200, stream, entry[0], entry[2], entry[3]
            return _frm_error(502, b'{"error":"FRM not answering, and there is no earlier answer for this yet"}')
        unreachable = None
        try:
            with urllib.request.urlopen(f"{FRM}/{endpoint}", timeout=15) as r:
                length = r.headers.get("Content-Length")
                path, digest, size = _store_response(r, int(length) if length and length.isdigit() else None)
            try:
                with _last_lock:
                    old = _last.get(endpoint)
                    if old and old[2] == digest and old[3] == size:
                        path.unlink()
                        path = old[1]
                    elif old:
                        _retired.add(old[1])
                    stream = path.open("rb")
                    _last[endpoint] = (time.time(), path, digest, size)
                    _net["dirty"] = True
                    _clean_retired()
            except OSError as e:
                raise StorageError(f"cannot store FRM response: {e}") from e
            with _cache_lock:
                _cache[endpoint] = time.monotonic()
            return 200, stream, None, digest, size
        except urllib.error.HTTPError as e:   # e.g. FRM's 503 while a session loads
            body, status = e.read(65536) or b'{"error":"FRM error"}', e.code
            if status == 503:
                unreachable = "HTTP 503"
        except (urllib.error.URLError, OSError) as e:
            body, status = (b'{"error":"FRM not reachable - is the game/server up and its web server started (/frm http start)?","detail":"'
                            + str(e).replace('"', "'").encode() + b'"}'), 502
            unreachable = str(e)
        except StorageError as e:
            print(str(e), flush=True)
            return _frm_error(500, json.dumps({"error": str(e)}).encode())
        if unreachable:
            frm_down(unreachable)
        entry, stream = _open_last(endpoint)
        if entry:   # FRM down, or this one endpoint failing: the last answer it gave
            return 200, stream, entry[0], entry[2], entry[3]
        return _frm_error(status, body)


def _frm_error(status, body):
    return status, io.BytesIO(gzip.compress(body, compresslevel=5, mtime=0)), None, None, len(body)


def frm_json(endpoint, max_age=None, live=False):
    """the endpoint's JSON; the last known answer while FRM is down, unless live (the history recorder: no fake samples)"""
    status, stream, stale, _, _ = frm_file(endpoint, max_age)
    with stream:
        if status != 200:
            raise OSError(f"{endpoint}: HTTP {status}")
        if live and stale:
            raise OSError(f"{endpoint}: FRM not answering")
        with gzip.GzipFile(fileobj=stream) as packed, io.TextIOWrapper(packed, encoding="utf-8") as text:
            return json.load(text)


def json_array_items(stream):
    """Decode an array of records without retaining the complete JSON document."""
    decoder = json.JSONDecoder()
    buf, pos, eof = "", 0, False

    def fill():
        nonlocal buf, pos, eof
        buf = buf[pos:]
        pos = 0
        chunk = stream.read(65536)
        buf += chunk
        eof = not chunk

    def whitespace():
        nonlocal pos
        while True:
            while pos < len(buf) and buf[pos].isspace():
                pos += 1
            if pos < len(buf) or eof:
                return
            fill()

    def token(ch):
        nonlocal pos
        whitespace()
        if pos >= len(buf) or buf[pos] != ch:
            raise ValueError(f"invalid JSON array: expected {ch}")
        pos += 1

    token("[")
    whitespace()
    if pos < len(buf) and buf[pos] == "]":
        token("]")
    else:
        while True:
            whitespace()
            while True:
                try:
                    value, end = decoder.raw_decode(buf, pos)
                    if end == len(buf) and not eof:
                        fill()
                        continue
                    pos = end
                    break
                except json.JSONDecodeError:
                    if eof:
                        raise
                    fill()
            if not isinstance(value, dict):
                raise ValueError("FRM array contains a non-object record")
            yield value
            whitespace()
            if pos < len(buf) and buf[pos] == ",":
                token(",")
            else:
                token("]")
                break
    whitespace()
    if pos != len(buf) or not eof and stream.read(1):
        raise ValueError("invalid trailing JSON data")


class DiskRecords:
    """A replayable FRM record array backed by a temporary SQLite database."""

    def __init__(self):
        try:
            self.directory = tempfile.TemporaryDirectory(prefix="ficsit-records-")
        except OSError as e:
            raise StorageError(f"cannot create analytics storage: {e}") from e
        try:
            self.db = sqlite3.connect(str(pathlib.Path(self.directory.name) / "records.sqlite3"))
            self.db.execute("PRAGMA cache_size=-1024")
            self.db.execute("PRAGMA journal_mode=OFF")
            self.db.execute("CREATE TABLE records (record_id TEXT, data TEXT)")
            self.db.execute("CREATE INDEX records_id ON records(record_id)")
            self.count = 0
        except BaseException:
            self.directory.cleanup()
            raise

    def add_endpoint(self, endpoint, max_age=None, live=False):
        status, stream, stale, _, _ = frm_file(endpoint, max_age)
        with stream:
            if status != 200:
                raise OSError(f"{endpoint}: HTTP {status}")
            if live and stale:
                raise OSError(f"{endpoint}: FRM not answering")
            with gzip.GzipFile(fileobj=stream) as packed, io.TextIOWrapper(packed, encoding="utf-8") as text:
                for record in json_array_items(text):
                    self.db.execute("INSERT INTO records VALUES (?, ?)",
                                    (record.get("ID"), json.dumps(record, separators=(",", ":"))))
                    self.count += 1
        self.db.commit()

    def __len__(self):
        return self.count

    def __iter__(self):
        return (json.loads(row[0]) for row in self.db.execute("SELECT data FROM records ORDER BY rowid"))

    def __getitem__(self, index):
        if index < 0:
            index += self.count
        row = self.db.execute("SELECT data FROM records WHERE rowid=?", (index + 1,)).fetchone()
        if row is None:
            raise IndexError(index)
        return json.loads(row[0])

    def by_id(self, record_id):
        row = self.db.execute("SELECT data FROM records WHERE record_id=? ORDER BY rowid DESC LIMIT 1", (record_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def replace(self, index, record):
        self.db.execute("UPDATE records SET record_id=?, data=? WHERE rowid=?",
                        (record.get("ID"), json.dumps(record, separators=(",", ":")), index + 1))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()
        self.directory.cleanup()


def frm_records(stack, *endpoints, max_age=None, live=False):
    records = stack.enter_context(DiskRecords())
    for endpoint in endpoints:
        records.add_endpoint(endpoint, max_age, live)
    return records


def hoverpack_active(player):
    """Some FRM builds report active equipment; otherwise infer use from the grid's unexplained draw."""
    if not player.get("Online"):
        return False
    for key, value in player.items():
        kl = str(key).lower()
        if "hoverpack" in kl and ("active" in kl or "equipped" in kl or "inuse" in kl or "using" in kl):
            return bool(value)
    for key in ("Equipment", "EquipmentSlots", "HandEquipment"):
        value = player.get(key)
        items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            text = ((item.get("Name") or "") + " " + (item.get("ClassName") or "")).lower()
            if "hoverpack" not in text:
                continue
            if any(bool(item.get(k)) for k in ("Active", "InUse", "IsActive", "Equipped", "IsEquipped", "Enabled")):
                return True
    return False


def add_hoverpack_usage(usage):
    """Add one 100 MW usage row per online player matching an explicit Hoverpack or grid draw."""
    if not isinstance(usage, list):
        return usage
    existing_players = set()
    for row in usage:
        if not isinstance(row, dict) or "hoverpack" not in ((row.get("Name") or "") + " " + (row.get("ClassName") or "")).lower():
            continue
        player_id = row.get("PlayerID")
        row_id = row.get("ID")
        if player_id is None and isinstance(row_id, str) and row_id.startswith("Hoverpack_"):
            player_id = row_id[len("Hoverpack_"):]
        if player_id is not None:
            existing_players.add(str(player_id))
    try:
        players = frm_json("getPlayer", 4)
        grids = frm_json("getPower", 4)
    except (OSError, ValueError, TypeError):
        return usage
    try:
        poles = frm_json("getPowerPoles", 4)
    except (OSError, ValueError, TypeError):
        poles = []
    if not isinstance(players, list) or not isinstance(grids, list):
        return usage

    poles = poles if isinstance(poles, list) else []
    poles = [p for p in poles if isinstance(p, dict) and all(
        isinstance((p.get("location") or {}).get(k), (int, float)) for k in ("x", "y", "z"))]
    players_on_circuits = []
    for player in players:
        if (not isinstance(player, dict) or not player.get("Online")
                or str(player.get("ID")) in existing_players):
            continue
        loc = player.get("location") or {}
        if not all(isinstance(loc.get(k), (int, float)) for k in ("x", "y", "z")) or not poles:
            continue
        pole = min(poles, key=lambda p: sum(
            (loc[k] - p["location"][k]) ** 2 for k in ("x", "y", "z")))
        circuit = pole.get("CircuitID")
        if isinstance(circuit, int):
            players_on_circuits.append((player, loc, circuit))

    deficits = {}
    for grid in grids:
        group = grid.get("CircuitGroupID")
        accounted = sum((u.get("PowerInfo") or {}).get("PowerConsumed") or 0
                        for u in usage if isinstance(u, dict)
                        and (u.get("PowerInfo") or {}).get("CircuitGroupID") == group)
        deficits[group] = max(0, (grid.get("PowerConsumed") or 0) - accounted)

    result = list(usage)
    for player, loc, circuit in players_on_circuits:
        grid = next((g for g in grids if circuit in (g.get("AssociatedCircuits") or [])), None)
        if grid is None:
            continue
        group = grid.get("CircuitGroupID")
        deficit = deficits[group]
        if not hoverpack_active(player) and deficit < 95:
            continue
        result.append({
            "ID": f"Hoverpack_{player.get('ID')}",
            "Name": "Hoverpack",
            "ClassName": "BP_EquipmentDescriptorHoverPack_C",
            "PlayerName": player.get("Name"),
            "PlayerID": player.get("ID"),
            "location": loc,
            "PowerInfo": {"CircuitGroupID": group, "CircuitID": circuit, "FuseTriggered": False,
                          "PowerConsumed": 100, "MaxPowerConsumed": 100},
        })
        deficits[group] = max(0, deficit - 100)
    return result


# ---- history ---------------------------------------------------------------------------------
def load_items():
    try:
        return {i["name"]: i for i in json.loads((ROOT / "items.json").read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return {}


ITEMS = load_items()
# spent fuel rods: waste per rod burned (wiki)
WASTE = {"Uranium Fuel Rod": ("Uranium Waste", 50), "Plutonium Fuel Rod": ("Plutonium Waste", 10)}


def production_totals(factories, extractors, generators, prod_stats=None):
    """{item: [produced/min, consumed/min]} over every machine, including what generators burn."""
    tot = {}
    fuel_of = fuel_picker(generators)
    scale = fuel_scale(prod_stats, factories, generators, fuel_of)

    def add(name, i, v):
        if v:
            tot.setdefault(name, [0.0, 0.0])[i] += v
    for m in itertools.chain(factories, extractors):
        for p in m.get("production") or []:
            add(p["Name"], 0, p.get("CurrentProd", 0))
        for c in m.get("ingredients") or []:
            add(c["Name"], 1, c.get("CurrentConsumed", 0))
    for g in generators:
        for name, rate in generator_burn(g, fuel_of, scale):
            add(name, 1 if rate > 0 else 0, abs(rate))
    return tot


def loaded_fuel(g):
    return next((f for f in g.get("FuelInventory") or [] if f.get("Amount", 0) > 0
                 and ITEMS.get(f["Name"], {}).get("energy")), None)


def fuel_picker(generators):
    """g -> fuel it burns. FuelInventory is empty while a generator burns its last piece, so a running
    generator with an empty tank is taken to burn what most generators of its type have loaded."""
    counts = {}
    for g in generators:
        f = loaded_fuel(g)
        if f:
            n = counts.setdefault(g.get("Name"), {})
            n[f["Name"]] = n.get(f["Name"], 0) + 1
    common = {t: max(n, key=n.get) for t, n in counts.items()}

    def pick(g):
        f = loaded_fuel(g)
        if f or not (g.get("RegulatedDemandProd") or 0) > 0 or g.get("Name") not in common:
            return f
        return {"Name": common[g["Name"]], "Amount": 0}
    return pick


def fuel_scale(prod_stats, factories, generators, fuel_of):
    """{fuel: 0..1}. A generator short on fuel stalls on and off, which one snapshot of RegulatedDemandProd
    can't see. FRM's getProdStats averages that over time once it lists fluids (FRM #324; older builds get
    fuel use wrong), so each fuel's generator total becomes FRM's figure minus what machines use, at most
    what those generators burn at full power. Returns the factor to apply to each generator's snapshot rate."""
    ps = {p.get("Name"): p for p in prod_stats or []}
    if not any(p.get("Type") in ("Liquid", "Gas") for p in ps.values()):
        return {}
    own, full = {}, {}
    for g in generators:
        f = fuel_of(g)
        if f:   # stalled generators with fuel count toward full power, not toward the snapshot rate
            e = ITEMS[f["Name"]]["energy"]
            own[f["Name"]] = own.get(f["Name"], 0) + (g.get("RegulatedDemandProd") or 0) * 60 / e
            full[f["Name"]] = full.get(f["Name"], 0) + (g.get("ProductionCapacity") or 0) * 60 / e
    scale = {}
    machine_use = {}
    needed = {fuel for fuel, rate in own.items() if rate > 0 and fuel in ps}
    if needed:
        for m in factories:
            for c in m.get("ingredients") or []:
                name = c.get("Name")
                if name in needed:
                    machine_use[name] = machine_use.get(name, 0) + c.get("CurrentConsumed", 0)
    for fuel, rate in own.items():
        if rate > 0 and fuel in ps:
            scale[fuel] = min(full[fuel], max(0.0, ps[fuel].get("CurrentConsumed", 0) - machine_use.get(fuel, 0))) / rate
    return scale


def generator_burn(g, fuel_of=loaded_fuel, scale=None):
    """[(item, per min)] a generator uses right now; negative = produced (nuclear waste)."""
    out = []
    fuel = fuel_of(g)
    mw = (g.get("RegulatedDemandProd") or 0) * ((scale or {}).get(fuel["Name"], 1) if fuel else 1)
    if mw > 0 and fuel:
        rate = mw * 60 / ITEMS[fuel["Name"]]["energy"]
        out.append((fuel["Name"], rate))
        if fuel["Name"] in WASTE:
            waste, per_rod = WASTE[fuel["Name"]]
            out.append((waste, -rate * per_rod))
    sup = g.get("Supplement") or {}
    if sup.get("CurrentConsumed") and sup.get("Name") not in (None, "", "N/A"):
        out.append((sup["Name"], sup["CurrentConsumed"]))
    return out


def history_entries(f):
    """Read the legacy history object one sample at a time."""
    decoder = json.JSONDecoder()
    buf, pos, eof = "", 0, False

    def fill():
        nonlocal buf, pos, eof
        buf = buf[pos:]
        pos = 0
        chunk = f.read(65536)
        buf += chunk
        eof = not chunk

    def whitespace():
        nonlocal pos
        while True:
            while pos < len(buf) and buf[pos].isspace():
                pos += 1
            if pos < len(buf) or eof:
                return
            fill()

    def token(ch):
        nonlocal pos
        whitespace()
        if pos >= len(buf) or buf[pos] != ch:
            raise ValueError(f"invalid history: expected {ch}")
        pos += 1

    def value():
        nonlocal pos
        whitespace()
        while True:
            try:
                result, end = decoder.raw_decode(buf, pos)
                # A number can end at a chunk boundary and continue in the next chunk.
                if end == len(buf) and not eof:
                    fill()
                    continue
                pos = end
                return result
            except json.JSONDecodeError:
                if eof:
                    raise
                fill()

    token("{")
    while True:
        whitespace()
        if pos < len(buf) and buf[pos] == "}":
            token("}")
            break
        key = value()
        token(":")
        if key in ("power", "prod", "sink"):
            token("[")
            while True:
                whitespace()
                if pos < len(buf) and buf[pos] == "]":
                    token("]")
                    break
                yield key, value()
                whitespace()
                if pos < len(buf) and buf[pos] == ",":
                    token(",")
                else:
                    token("]")
                    break
        else:
            yield key, value()
        whitespace()
        if pos < len(buf) and buf[pos] == ",":
            token(",")
        else:
            token("}")
            break
    whitespace()
    if pos != len(buf) or not eof and f.read(1):
        raise ValueError("invalid trailing history data")


class History:
    """Rolling history on disk; chart responses only materialize the requested buckets."""

    def __init__(self):
        self.lock = threading.Lock()
        self.session = None
        self.db = self._open(":memory:")

    @staticmethod
    def _open(path):
        db = sqlite3.connect(str(path), check_same_thread=False)
        db.execute("PRAGMA cache_size=-2048")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("CREATE TABLE IF NOT EXISTS samples (kind TEXT, t REAL, data TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS samples_time ON samples(kind, t)")
        db.execute("CREATE INDEX IF NOT EXISTS samples_expiry ON samples(t)")
        db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TEMP TABLE extractors (id TEXT, t REAL, rate REAL)")
        db.execute("CREATE INDEX extractor_time ON extractors(id, t)")
        db.execute("CREATE TEMP TABLE seen_extractors (id TEXT PRIMARY KEY)")
        return db

    def load(self):
        with self.lock:
            self.db.close()
            self.db = self._open(HISTORY_DB)
            migrated = self.db.execute("SELECT value FROM metadata WHERE key='migrated'").fetchone()
            if not migrated:
                if HISTORY_FILE.exists():
                    # The old format is imported once. Keep the original as a backup.
                    try:
                        with HISTORY_FILE.open(encoding="utf-8") as f:
                            for key, value in history_entries(f):
                                if key == "session":
                                    self.session = value
                                elif key in ("power", "prod", "sink") and value[0] >= time.time() - KEEP_S:
                                    self._insert(key, value)
                    except (OSError, ValueError, TypeError, IndexError) as e:
                        self.db.rollback()
                        self.session = None
                        print(f"Cannot import {HISTORY_FILE}; original left untouched: {e}", flush=True)
                self.db.execute("INSERT INTO metadata VALUES ('migrated', '1')")
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('session', ?)", (self.session,))
                self.db.commit()
            row = self.db.execute("SELECT value FROM metadata WHERE key='session'").fetchone()
            self.session = row[0] if row else None
            self.trim()
            self.db.commit()

    def save(self):
        with self.lock:
            self.db.commit()

    def trim(self):
        cut = time.time() - KEEP_S
        self.db.execute("DELETE FROM samples WHERE t < ?", (cut,))

    def _insert(self, kind, row):
        self.db.execute("INSERT INTO samples VALUES (?, ?, ?)",
                        (kind, row[0], json.dumps(row, separators=(",", ":"))))

    def _rows(self, kind, cut):
        return (json.loads(row[0]) for row in self.db.execute(
            "SELECT data FROM samples WHERE kind=? AND t>=? ORDER BY t, rowid", (kind, cut)))

    def check_session(self, name):
        """A different save was loaded: its history doesn't belong on the same chart."""
        with self.lock:
            if name and name != self.session:
                self.db.execute("SAVEPOINT change_session")
                try:
                    self.db.execute("DELETE FROM samples")
                    self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('session', ?)", (name,))
                    self.db.execute("RELEASE change_session")
                except sqlite3.Error:
                    self.db.execute("ROLLBACK TO change_session")
                    self.db.execute("RELEASE change_session")
                    raise
                self.session = name

    def add_power(self, groups):
        r = lambda v: round(v or 0, 2)
        with self.lock:
            samples = self.db.execute("SELECT data FROM samples WHERE kind='power' ORDER BY t DESC, rowid DESC")
            last = next((row for (data,) in samples if (row := json.loads(data)[1])), {})
        # a grid that was producing a moment ago and now reads all zeros (no fuse) is a glitch - FRM sometimes
        # returns an empty reading while the server is busy; a real outage shows as a tripped fuse instead
        groups = [g for g in groups if not (str(g["CircuitGroupID"]) in last and last[str(g["CircuitGroupID"])][2] > 0
                  and not g.get("FuseTriggered") and not any(g.get(k) for k in ("PowerProduction", "PowerConsumed", "PowerCapacity")))]
        if not groups:
            with self.lock:
                self._insert("power", [round(time.time()), {}])
                self.trim()
            return
        row = {str(g["CircuitGroupID"]): [r(g["PowerProduction"]), r(g["PowerConsumed"]), r(g["PowerCapacity"]),
                                          r(g["PowerMaxConsumed"]), r(g["BatteryPercent"]), r(g["BatteryInput"]),
                                          r(g["BatteryOutput"]), 1 if g.get("FuseTriggered") else 0,
                                          r(g.get("BatteryCapacity"))] for g in groups}   # MWh, so stored charge = % x this
        # one value reading 0 for a grid that's running (no fuse) is a glitch too: keep its previous value
        # (production, consumption, capacity, max consumption, battery %)
        for k, v in row.items():
            prev = last.get(k)
            if prev and not v[7]:
                for i in range(5):
                    if v[i] == 0 and prev[i] > 0:
                        v[i] = prev[i]
        with self.lock:
            self._insert("power", [round(time.time()), row])
            self.trim()

    def add_prod(self, totals, gen):
        with self.lock:
            self._insert("prod", [round(time.time()), {k: [round(p, 3), round(c, 3)] for k, (p, c) in totals.items()},
                                  {k: round(v, 2) for k, v in gen.items()}])

    def add_sink(self, total, dna):
        with self.lock:
            self._insert("sink", [round(time.time()), total, dna])

    def add_extractors(self, extractors):
        now, cut = round(time.time()), time.time() - 3600
        with self.lock:
            self.db.execute("DELETE FROM seen_extractors")
            for m in extractors:
                rate = sum(p.get("CurrentProd") or 0 for p in m.get("production") or [])
                self.db.execute("INSERT INTO extractors VALUES (?, ?, ?)", (m["ID"], now, round(rate, 3)))
                self.db.execute("INSERT OR IGNORE INTO seen_extractors VALUES (?)", (m["ID"],))
            self.db.execute("DELETE FROM extractors WHERE t < ? OR id NOT IN (SELECT id FROM seen_extractors)", (cut,))

    def extractors_json(self):
        """per extractor: average output per minute over the last 10 and 60 minutes, and how many minutes it has"""
        now = time.time()
        with self.lock:
            rows = self.db.execute("""SELECT id, AVG(CASE WHEN t >= ? THEN rate END),
                                      AVG(CASE WHEN t >= ? THEN rate END), MIN(t)
                                      FROM extractors GROUP BY id""", (now - 600, now - 3600))
            return {k: {"m10": round(a, 2) if a is not None else None,
                        "m60": round(b, 2) if b is not None else None,
                        "mins": round((now - first) / 60, 1)} for k, a, b, first in rows}

    def sink_json(self, mins):
        """points/min over the minute before each sample (the sink takes items in bursts: a 15 s step is too jumpy)"""
        with self.lock:
            rows = list(self._rows("sink", 0))
            session = self.session
        out, j = [], 0
        for i, (t, p, d) in enumerate(rows):
            while j < i - 1 and t - rows[j + 1][0] >= 60:
                j += 1
            t0, p0, d0 = rows[j]
            # a gap (server down) or the total going back (save reloaded): no reading
            ok = j < i and 50 <= t - t0 <= 180 and p >= p0 and d >= d0
            out.append([t, round((p - p0) / (t - t0) * 60) if ok else None, round((d - d0) / (t - t0) * 60) if ok else None])
        rows, step = self.window(out, mins)
        if step != 1:
            avg = lambda vs: round(sum(vs) / len(vs)) if vs else None
            rows = [[b[-1][0], avg([s[1] for s in b if s[1] is not None]), avg([s[2] for s in b if s[2] is not None])] for b in rows]
        return {"session": session, "interval": PROD_EVERY_S * step, "t": [r[0] for r in rows],
                "points": [r[1] for r in rows], "dna": [r[2] for r in rows]}

    @staticmethod
    def window(rows, mins, max_points=720):
        """Rows from the last `mins` minutes, averaged into at most max_points buckets."""
        cut = time.time() - mins * 60
        rows = [s for s in rows if s[0] >= cut]
        if len(rows) <= max_points:
            return rows, 1
        step = len(rows) / max_points
        return [rows[int(i * step):int((i + 1) * step)] for i in range(max_points)], step

    def _window(self, kind, mins, max_points=720):
        cut = time.time() - mins * 60
        count = self.db.execute("SELECT COUNT(*) FROM samples WHERE kind=? AND t>=?", (kind, cut)).fetchone()[0]
        rows = self._rows(kind, cut)
        if count <= max_points:
            return list(rows), 1
        step = count / max_points
        def buckets():
            for i in range(max_points):
                yield [next(rows) for _ in range(int((i + 1) * step) - int(i * step))]
        return buckets(), step

    def power_json(self, mins):
        now = time.time()
        cut = now - mins * 60 - POWER_EVERY_S * 4
        coverage = {"all": [], "groups": {}}
        def extend(spans, t, connected=True):
            if connected and spans and t - spans[-1][1] <= POWER_EVERY_S * 3.5:
                spans[-1][1] = t
            else:
                spans.append([t, t])
        previous, last_row = {}, None
        with self.lock:
            for t, row in self._rows("power", cut):
                if row:
                    extend(coverage["all"], t, bool(previous))
                for k in row:
                    extend(coverage["groups"].setdefault(k, []), t, k in previous)
                previous = last_row = row
            rows, step = self._window("power", mins)
            if step != 1:
                merged = []
                for bucket in rows:
                    buckets = [[]]
                    for sample in bucket:
                        if (buckets[-1] and (sample[0] - buckets[-1][-1][0] > POWER_EVERY_S * 3.5 or
                                             sample[1].keys() != buckets[-1][-1][1].keys() or
                                             not sample[1] or not buckets[-1][-1][1])):
                            buckets.append([])
                        buckets[-1].append(sample)
                    merged.extend(self._merge_power(buckets))
                rows = merged
            session = self.session
        for spans in [coverage["all"], *coverage["groups"].values()]:
            for span in spans:
                span[0] -= POWER_EVERY_S / 2
                span[1] += POWER_EVERY_S / 2
        if last_row and coverage["all"] and now - coverage["all"][-1][1] <= POWER_EVERY_S * 3.5:
            coverage["all"][-1][1] = max(coverage["all"][-1][1], now + POWER_EVERY_S)
        if last_row:
            for k, spans in coverage["groups"].items():
                if k in last_row and spans and now - spans[-1][1] <= POWER_EVERY_S * 3.5:
                    spans[-1][1] = max(spans[-1][1], now + POWER_EVERY_S)
        groups = {}
        for i, (t, row) in enumerate(rows):
            for k, v in row.items():
                g = groups.setdefault(k, {f: [None] * len(rows) for f in
                                          ("prod", "cons", "cap", "max", "batt", "battIn", "battOut", "fuse", "battCap")})
                for f, x in zip(g, v):
                    g[f][i] = x
        return {"session": session, "interval": POWER_EVERY_S * step, "t": [r[0] for r in rows], "groups": groups,
                "coverage": coverage}

    @staticmethod
    def _merge_power(rows):
        merged = []
        for b in rows:
            keys = set().union(*(s[1].keys() for s in b))
            row = {}
            for k in keys:
                vals = [s[1][k] for s in b if k in s[1]]
                caps = [v[8] for v in vals if len(v) > 8]   # older samples have no battery capacity
                row[k] = ([round(sum(v[i] for v in vals) / len(vals), 2) for i in range(7)] + [max(v[7] for v in vals)]
                          + ([round(sum(caps) / len(caps), 2)] if caps else []))
            merged.append([b[-1][0], row])
        return merged

    def prod_json(self, mins):
        with self.lock:
            rows, step = self._window("prod", mins)
            if step != 1:
                rows = self._merge_prod(rows)
            session = self.session
        items, gen = {}, {}
        for i, (_, it, gn) in enumerate(rows):
            for k, (p, c) in it.items():
                a = items.setdefault(k, {"p": [0] * len(rows), "c": [0] * len(rows)})
                a["p"][i], a["c"][i] = p, c
            for k, v in gn.items():
                gen.setdefault(k, [0] * len(rows))[i] = v
        return {"session": session, "interval": PROD_EVERY_S * step, "t": [r[0] for r in rows], "items": items, "gen": gen}

    @staticmethod
    def _merge_prod(rows):
        merged = []
        for b in rows:
            items, gen = {}, {}
            for s in b:
                for k, (p, c) in s[1].items():
                    a = items.setdefault(k, [0, 0]); a[0] += p; a[1] += c
                for k, v in s[2].items():
                    gen[k] = gen.get(k, 0) + v
            n = len(b)
            merged.append([b[-1][0], {k: [round(p / n, 3), round(c / n, 3)] for k, (p, c) in items.items()},
                           {k: round(v / n, 2) for k, v in gen.items()}])
        return merged


HIST = History()
_analytics_lock = threading.Lock()


# ---- logistics: conveyor belts and pipes --------------------------------------------------------
# FRM lists belts and pipes (curve, both ends, whether each end is connected) but not what they connect to, so
# networks are worked out from geometry: segments whose ends meet, segments touching the same joiner (splitter,
# merger, pipe junction, pump, valve) and, for belts, connected ends straight above each other (a conveyor lift,
# which FRM doesn't list) form one network. A network feeds "production" if any end sits at a machine or
# extractor and "power" if at a generator; other buildings it reaches are listed by name.
# Only while someone is looking: getBelts / getPipes are big and FRM answers them on the game thread (a short hitch
# on the server), so it's every minute for a page showing them, every 5 minutes for one in the background, else never.
LOGI = {"json": None, "t": -1e9, "tried": -1e9, "fg": -1e9, "bg": -1e9}   # monotonic: last result, last try, last asked (in view / background)
LOGI_EVERY_S, LOGI_BG_EVERY_S, LOGI_IDLE_S = 60, 300, 180
_logi_wake = threading.Event()
_logi_lock = threading.Lock()


def logistics_due():
    now = time.monotonic()
    if now - LOGI["tried"] < 30:   # working on it, or FRM just failed: don't hammer it
        return False
    age = now - LOGI["t"]
    return ((now - LOGI["fg"] < LOGI_IDLE_S and age >= LOGI_EVERY_S - 5) or
            (now - LOGI["bg"] < LOGI_IDLE_S and age >= LOGI_BG_EVERY_S - 5))
PIPE_FLOW = {1: 300, 2: 600}   # m³/min per pipe tier (wiki)


def _box(b, pad):
    bb = b.get("BoundingBox") or {}
    mn, mx = bb.get("min"), bb.get("max")
    if not mn or mn == mx:   # no size reported: a box around its location
        l = b["location"]
        return (l["x"] - 600 - pad, l["y"] - 600 - pad, l["z"] - 200 - pad, l["x"] + 600 + pad, l["y"] + 600 + pad, l["z"] + 1200 + pad)
    return (mn["x"] - pad, mn["y"] - pad, mn["z"] - pad, mx["x"] + pad, mx["y"] + pad, mx["z"] + pad)


class _BoxGrid:
    """boxes bucketed on a 20 m grid so 'which boxes contain this point' is quick"""
    S = 2000

    def __init__(self, boxes):
        self.cells = {}
        for tag, b in boxes:
            item = (tag, b)
            for gx in range(int(b[0] // self.S), int(b[3] // self.S) + 1):
                for gy in range(int(b[1] // self.S), int(b[4] // self.S) + 1):
                    self.cells.setdefault((gx, gy), []).append(item)

    def hits(self, p):
        for tag, b in self.cells.get((int(p["x"] // self.S), int(p["y"] // self.S)), ()):
            if b[0] <= p["x"] <= b[3] and b[1] <= p["y"] <= b[4] and b[2] <= p["z"] <= b[5]:
                yield tag


def _tier(name):
    name = name or ""
    return int(name.rsplit(".", 1)[-1]) if "Mk." in name and name.rsplit(".", 1)[-1].isdigit() else 1


def networks(kind, segs, joiners, buildings, storage=frozenset()):
    """segs: belts (conveyor lifts included: they're belt pieces that go up) or pipes; joiners: splitters/mergers or junctions/pumps/valves;
    buildings: [(category 'p'|'w'|'o', name, id, box)]; storage: IDs of storage buildings, listed per network
    as "st" so the page can link a network to its storage. Returns (segments, lifts, networks)."""
    parent = list(range(len(segs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        parent[find(a)] = find(b)

    touch = {}   # network root -> {(cat, name, id)}
    if segs and all("ConnectedTo0" in s for s in segs):
        # newer FRM says what each end is plugged into: follow that (exact; lifts, splitters, machines…)
        seg_at = {s.get("ID"): i for i, s in enumerate(segs)}
        joiner_ids = {x.get("ID") for x in joiners}
        by_id = {bid: (cat, name, bid) for cat, name, bid, _ in buildings}
        first, ends_to = {}, []
        for i, s in enumerate(segs):
            for k in ("ConnectedTo0", "ConnectedTo1"):
                to = s.get(k)
                if not to:
                    continue
                if to in seg_at:
                    union(i, seg_at[to])
                elif to in by_id:
                    ends_to.append((i, by_id[to]))
                elif to in joiner_ids or "Passthrough" in to or "Hole" in to:
                    # a splitter / merger / junction / pump / valve, or a floor or wall hole: the pieces on it are one network
                    if to in first:
                        union(first[to], i)
                    else:
                        first[to] = i
                # anything else (a building this page doesn't list) ends the line, like a machine does
        for i, tag in ends_to:
            touch.setdefault(find(i), set()).add(tag)
    else:   # older FRM: work it out from where the ends are
        ends = [(i, s[k], s.get(c)) for i, s in enumerate(segs) for k, c in (("location0", "Connected0"), ("location1", "Connected1"))]
        grid = {}   # ends at the same spot (within 20 cm)
        for i, q, _ in ends:
            grid.setdefault((round(q["x"] / 50), round(q["y"] / 50), round(q["z"] / 50)), []).append((i, q))
        for i, q, _ in ends:
            gx, gy, gz = round(q["x"] / 50), round(q["y"] / 50), round(q["z"] / 50)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for j, r in grid.get((gx + dx, gy + dy, gz + dz), ()):
                            if j != i and abs(q["x"] - r["x"]) < 20 and abs(q["y"] - r["y"]) < 20 and abs(q["z"] - r["z"]) < 20:
                                union(i, j)
        jgrid, first = _BoxGrid([(n, _box(x, 60)) for n, x in enumerate(joiners)]), {}
        for i, q, _ in ends:   # segments touching the same joiner
            for n in jgrid.hits(q):
                if n in first:
                    union(first[n], i)
                else:
                    first[n] = i
        # lifts: FRM reports their ends on the lift's centre line, so join each to the nearest belt end at that height
        lift_ends = [(i, q) for i, q, c in ends if c and _is_lift(segs[i])]
        belt_ends = [(i, q) for i, q, c in ends if c and not _is_lift(segs[i])]
        for i, q in lift_ends:
            nearest = min(((math.hypot(q["x"] - r["x"], q["y"] - r["y"]), j) for j, r in belt_ends
                           if abs(q["z"] - r["z"]) < 50 and abs(q["x"] - r["x"]) < 450 and abs(q["y"] - r["y"]) < 450),
                          default=None)
            if nearest:
                union(i, nearest[1])
        bgrid = _BoxGrid([((cat, name, bid), box) for cat, name, bid, box in buildings])
        for i, q, _ in ends:
            for tag in bgrid.hits(q):
                touch.setdefault(find(i), set()).add(tag)
    # per-network summary
    nets = {}
    for i, s in enumerate(segs):
        r = find(i)
        n = nets.setdefault(r, {"id": f"{kind[0]}{r}", "kind": kind, "segs": 0, "lifts": 0, "len": 0.0, "tiers": {}, "open": 0,
                                "x0": 1e12, "y0": 1e12, "x1": -1e12, "y1": -1e12})
        t = _tier(s.get("Name"))
        if _is_lift(s):
            n["lifts"] += 1
        else:
            n["segs"] += 1
        n["len"] += (s.get("Length") or 0) / 100   # metres
        n["tiers"][t] = n["tiers"].get(t, 0) + 1
        n["open"] += (not s.get("Connected0")) + (not s.get("Connected1"))
        for q in (s["location0"], s["location1"]):
            n["x0"], n["y0"] = min(n["x0"], q["x"]), min(n["y0"], q["y"])
            n["x1"], n["y1"] = max(n["x1"], q["x"]), max(n["y1"], q["y"])
    out_nets = []
    for r, n in nets.items():
        t = touch.get(r, set())
        names = {}
        for cat, name, bid in t:
            names[name] = names.get(name, 0) + 1
        slowest = min(n["tiers"])
        n.update({"p": any(c == "p" for c, _, _ in t), "w": any(c == "w" for c, _, _ in t), "len": round(n["len"]),
                  "touches": dict(sorted(names.items(), key=lambda kv: -kv[1])),
                  "st": sorted(bid for _, _, bid in t if bid in storage),
                  "cap": (BELT_IPM.get(slowest) if kind == "belt" else PIPE_FLOW.get(slowest)),
                  "box": [round(n.pop("x0")), round(n.pop("y0")), round(n.pop("x1")), round(n.pop("y1"))]})
        out_nets.append(n)
    out, lifts = [], []
    for i, s in enumerate(segs):
        n = nets[find(i)]
        if _is_lift(s):   # drawn as a marker on the map, not a line
            at = s.get("location") or s["location0"]
            lifts.append({"id": s.get("ID"), "t": _tier(s.get("Name")), "x": round(at["x"]), "y": round(at["y"]),
                          "h": round(abs(s["location1"]["z"] - s["location0"]["z"]) / 100, 1),
                          "up": s["location1"]["z"] > s["location0"]["z"],   # items go from end 0 to end 1
                          "p": n["p"], "w": n["w"], "n": n["id"]})
            continue
        pts = s.get("SplineData") or [s["location0"], s["location1"]]
        out.append({"t": _tier(s.get("Name")), "pts": [[round(q["x"]), round(q["y"])] for q in pts],
                    "p": n["p"], "w": n["w"], "n": n["id"], **({"id": s.get("ID")} if kind == "pipe" else {})})
    return out, lifts, out_nets


def _is_lift(s):
    return "Lift" in (s.get("ClassName") or s.get("Name") or "")


BELT_IPM = {1: 60, 2: 120, 3: 270, 4: 480, 5: 780, 6: 1200}   # items/min per belt tier (wiki)


# ---- pipes: head lift ---------------------------------------------------------------------------
# Liquids only climb so far above whatever pushes them: a pump (Mk.1 20 m, Mk.2 50 m), an extractor, a machine's
# output or a fluid buffer. A little past that ("recommended") the flow slows; a few metres more and it stops (wiki
# "Head lift": recommended / actual / max, measured from the source's pipe connector; where sources join, the highest
# one counts). A powered pump starts the count again from itself; an unpowered one passes nothing on. Head lift only
# passes through completely filled segments, and a buffer counts as one (wiki): one that isn't full starts the count
# again with its own head lift scaled by how full it is (8 / 12 m when full); once it's full, the push carries through (seen
# in-game: Mk.2 pump -> Industrial Fluid Buffer -> pipe 25 m up past it: empty, pump gauge 3 m, while the buffer filled;
# full, gauge 29 m, once the buffer was). Gases don't need head lift.
# So the pipes are split at pumps and filling buffers into runs; each run's ceiling is its best source's height + lift, and pipe pieces
# reaching above it are flagged. The live content of those pieces then says how sure that is: fluid can't fill a
# pipe above its head lift. Needs FRM with ConnectedType0/1 on getPipes (what's at each end).
HEAD_LIFT = {   # ClassName -> (recommended, actual, max) m (wiki)
    "Build_WaterPump_C": (10, 12, 13), "Build_OilPump_C": (10, 12, 13),
    "Build_FrackingExtractor_C": (10, 11, 13), "Build_OilRefinery_C": (10, 11, 13), "Build_Packager_C": (10, 11, 13),
    "Build_Blender_C": (10, 11, 13), "Build_TrainDockingStationLiquid_C": (10, 11, 13),
    "Build_PipeStorageTank_C": (8, 8, 8), "Build_IndustrialTank_C": (12, 12, 12),
}
HEAD_LIFT_DEFAULT = (10, 11, 13)   # any other building with a fluid output


def _cls(bid):
    return re.sub(r"_\d+$", "", bid or "")


def _is_valve(p):
    return not (p.get("DesignHeadLift") or 0) and "Valve" in (p.get("ClassName") or p.get("Name") or p.get("ID") or "")


def head_lift(pipes, pumps, junctions, buffers, name_of):
    """pipes / pumps / junctions / buffers: FRM lists; name_of(id) -> building name or None.
    Returns (runs, pumps, {pipe id: info}) or None when FRM is too old to say what's at the end of a pipe."""
    if not pipes or "ConnectedType0" not in pipes[0]:
        return None
    pipe_ids = {p["ID"] for p in pipes}
    pump_by = {p["ID"]: p for p in pumps if not _is_valve(p)}
    buf_by = {b["ID"]: b for b in buffers}
    # what doesn't split a run: junctions, valves, floor / wall holes
    merge_ids = {j["ID"] for j in junctions} | {p["ID"] for p in pumps if _is_valve(p)}
    parent = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    sources, pump_sides = [], []   # sources: (pipe id, kind, z m, (rec, act, max), name, building id, location)
    for p in pipes:
        find(p["ID"])
        for k in (0, 1):
            to, loc = p.get(f"ConnectedTo{k}"), p[f"location{k}"]
            if not to:
                continue
            if to in pipe_ids or to in merge_ids or "Passthrough" in to or "Hole" in to:
                parent[find(p["ID"])] = find(to)
            elif to in buf_by:   # a buffer pushes each pipe on it with its own head lift (once it has fluid in it)
                b = buf_by[to]
                if (b.get("Capacity") or 0) and (b.get("Content") or 0) >= b["Capacity"] * 0.98:
                    parent[find(p["ID"])] = find(to)   # full: whatever pushes into it pushes on through
                frac = min(1, (b.get("Content") or 0) / b["Capacity"]) if b.get("Capacity") else 1
                if (b.get("Content") or 0) > 0.5:   # "buffers propagate head lift proportional to their fill height" (wiki)
                    lift = tuple(round(x * frac, 1) for x in HEAD_LIFT.get(_cls(to), (8, 8, 8)))
                    sources.append((p["ID"], "buffer", loc["z"] / 100, lift, name_of(to) or "Fluid Buffer", to, loc))
            elif to in pump_by:
                pump_sides.append((to, p["ID"], loc))
            elif p.get(f"ConnectedType{k}") == "Producer":   # an extractor's or machine's fluid output
                sources.append((p["ID"], "building", loc["z"] / 100, HEAD_LIFT.get(_cls(to), HEAD_LIFT_DEFAULT), name_of(to) or _cls(to), to, loc))
    # pumps: the pipe on the pump's output starts a fresh count from the pump
    pump_out, pump_in = {}, {}
    for pid, pipe_id, loc in pump_sides:
        pm = pump_by[pid]
        side = 0 if pm.get("ConnectedTo0") == pipe_id else 1 if pm.get("ConnectedTo1") == pipe_id else None
        out = side is not None and pm.get(f"ConnectionType{side}") == "Producer"
        (pump_out if out else pump_in)[pid] = pipe_id
        if out:
            on = (pm.get("PowerInfo") or {}).get("CircuitID", -1) >= 0
            d, m = pm.get("DesignHeadLift") or 0, pm.get("MaxHeadLift") or 0
            lift = (d, (d + m) / 2, m) if on else (0, 0, 0)   # the game's design / max (Mk.1 20 / 22 m, Mk.2 50 / 55 m)
            sources.append((pipe_id, "pump", loc["z"] / 100, lift, pm.get("Name") or "Pipeline Pump", pid, loc))
    # runs: the pipes in each, and its best source (the highest ceiling)
    runs = {}
    for i, p in enumerate(pipes):
        runs.setdefault(find(p["ID"]), {"pipes": [], "src": None})["pipes"].append(i)
    for pipe_id, kind, z, lift, name, bid, loc in sources:
        r = runs[find(pipe_id)]
        if r["src"] is None or z + lift[0] > r["src"]["z"] + r["src"]["lift"][0]:
            r["src"] = {"kind": kind, "z": round(z, 1), "lift": lift, "name": name, "id": bid,
                        "x": round(loc["x"]), "y": round(loc["y"]), "on": lift[2] > 0}
    out_runs, per_pipe = [], {}
    for n, (root, r) in enumerate(runs.items()):
        rid = f"h{n}"
        fluids = [fluid for i in r["pipes"] if (fluid := pipes[i].get("Fluid"))]
        fluid = max(set(fluids), key=fluids.count) if fluids else ""
        gas = bool(ITEMS.get(fluid, {}).get("gas"))
        src, flagged = r["src"], []
        for i in r["pipes"]:
            p = pipes[i]
            pts = (p.get("SplineData") or []) + [p["location0"], p["location1"]]
            top = max(pts, key=lambda q: q["z"])
            cap = p.get("Capacity") or 0
            fill = min((p.get("Content") or 0) / cap, 1) if cap else None
            info = {"run": rid, "top": round(top["z"] / 100, 1), "fill": None if fill is None else round(fill, 2),
                    "flow": round(p.get("Flow") or 0, 1), "fluid": p.get("Fluid") or ""}
            if src and not gas:
                # centre to centre, like the game: pumps stacked every 20 m work. A metre or two past the recommended
                # head lift still flows; past "actual" the flow drops, at max it stops
                need = top["z"] / 100 - src["z"]
                info["need"] = round(need, 1)
                slack = 1 if src["kind"] == "buffer" else 0.05   # a filling buffer's lift (scaled by its fill) is only an estimate
                info["hl"] = "bad" if need > src["lift"][2] + slack else "warn" if need > src["lift"][1] + slack else None
                if info["hl"]:
                    flagged.append((p["ID"], top, need, fill, info))
            per_pipe[p["ID"]] = info
        run = {"id": rid, "pipes": len(r["pipes"]), "fluid": fluid, "gas": gas, "src": src,
               "ceil": round(src["z"] + src["lift"][0], 1) if src else None, "sev": "ok"}
        if flagged:
            worst = max(flagged, key=lambda x: x[2])
            run.update({"sev": "bad" if any(i["hl"] == "bad" for *_, i in flagged) else "warn",
                        "need": round(worst[2], 1), "over": round(worst[2] - src["lift"][0], 1),
                        "top": {"x": round(worst[1]["x"]), "y": round(worst[1]["y"]), "z": round(worst[1]["z"] / 100, 1)},
                        "flagged": [pid for pid, *_ in flagged]})
            # the live readings say how sure that is: fluid can't fill pipes above its head lift
            ff = [f for *_, f, _ in flagged if f is not None]
            rest = [info["fill"] for i in r["pipes"] if not (info := per_pipe[pipes[i]["ID"]]).get("hl") and info["fill"] is not None]
            if ff:
                run["fill"] = round(sum(ff) / len(ff), 2)
                run["fed"] = round(sum(rest) / len(rest), 2) if rest else None
                if min(ff) >= 0.9 or run["fill"] >= 0.85:   # full after all: something else lifts it (or the estimate is off): not a problem
                    run["sev"], run["live"] = "ok", "full"
                    for *_, i in flagged:
                        i["hl"] = None
                elif run["fill"] < 0.35 and (run["fed"] or 0) > max(0.3, run["fill"] * 2):
                    # the rest of the run has fluid, these pieces hardly any (a sloped piece keeps a little at its low
                    # end even when the fluid stops partway up): very likely head lift
                    run["live"] = "starved"
                elif run["fill"] < 0.15:
                    run["live"] = "empty"     # nothing in the whole run: can't tell yet
                else:
                    run["live"] = "partly"
        out_runs.append(run)
    out_pumps = []
    for pm in pumps:
        d, m, hl = pm.get("DesignHeadLift"), pm.get("MaxHeadLift"), pm.get("HeadLift")
        l, pi = pm.get("location") or {}, pm.get("PowerInfo") or {}
        valve = _is_valve(pm)
        out_pumps.append({"id": pm["ID"], "name": pm.get("Name"), "x": round(l.get("x", 0)), "y": round(l.get("y", 0)), "z": round(l.get("z", 0) / 100, 1),
                          "valve": valve, "design": d, "max": m, "hl": None if hl is None else round(hl, 1),
                          "flow": None if pm.get("Flow") is None else round(abs(pm["Flow"]), 1), "maxFlow": pm.get("MaxFlow"), "limit": pm.get("FlowLimit"),
                          "fluid": pm.get("Fluid") or "", "on": pi.get("CircuitID", -1) >= 0, "mw": pi.get("PowerConsumed") or 0,
                          # its gauge = the height of fluid pushing back on it. That sits at the max whenever the line is
                          # full and backed up too (seen at full flow), so on its own it's no sign of trouble; the pipes
                          # above it are (the run checks). An unpowered pump passes nothing on.
                          "over": bool(d and hl is not None and hl > d + 0.05),
                          "sev": "bad" if not valve and pi.get("CircuitID", -1) < 0 and pm.get("Fluid") else "ok",
                          # which run it takes from / feeds (a valve sits inside one run: its two pipes)
                          "in": per_pipe.get(pm.get("ConnectedTo0") if valve else pump_in.get(pm["ID"]), {}).get("run"),
                          "out": per_pipe.get(pm.get("ConnectedTo1") if valve else pump_out.get(pm["ID"]), {}).get("run")})
    return out_runs, out_pumps, per_pipe


def logistics_worker():
    while True:
        _logi_wake.wait(LOGI_EVERY_S)
        _logi_wake.clear()
        if not logistics_due():
            continue
        if _net["down_since"] is not None and LOGI["json"]:
            continue
        LOGI["tried"] = time.monotonic()
        try:
            with _analytics_lock:
                build_logistics()
        except (StorageError, sqlite3.Error) as e:
            print(f"Cannot compute logistics: {e}", flush=True)
        except Exception:
            pass   # FRM down or loading: keep the last result


def build_logistics():
    with contextlib.ExitStack() as stack:
        _build_logistics(stack)


def _build_logistics(stack):
    fac = frm_records(stack, "getFactory", max_age=30)
    ext = frm_records(stack, "getExtractor", max_age=30)
    gens = frm_records(stack, "getGenerators", max_age=30)
    seen = {m["ID"] for m in itertools.chain(fac, ext, gens)}
    # other buildings a network can reach (storage, stations, sinks…), not the belt/pipe parts themselves
    parts = ("Pipeline", "Pipe", "Junction", "Pump", "Valve", "Conveyor", "Splitter", "Merger", "Lift")
    try:
        buffers = frm_records(stack, "getFluidBuffer", max_age=30)   # needs a newer FRM build
    except (OSError, ValueError):
        buffers = []
    store = frm_records(stack, "getStorageInv", max_age=30)
    usage = frm_records(stack, "getPowerUsage", max_age=30)
    storage = frozenset(b["ID"] for b in itertools.chain(store, buffers) if b.get("ID"))
    def other():
        return (b for b in itertools.chain(usage, store, buffers)
                if b.get("ID") not in seen and not any(w in (b.get("Name") or "") for w in parts))
    buildings = ([("p", m["Name"], m["ID"], _box(m, 80)) for m in itertools.chain(fac, ext)] +
                 [("w", g["Name"], g["ID"], _box(g, 80)) for g in gens] +
                 [("o", b["Name"], b["ID"], _box(b, 80)) for b in other() if b.get("location") and b.get("Name")])
    joiners = frm_records(stack, "getSplitterMerger", max_age=30)
    belt_records = frm_records(stack, "getBelts", "getLifts", max_age=30)
    belts, lifts, bnets = networks("belt", belt_records, joiners, buildings, storage)
    pump_like = frm_records(stack, "getPump", max_age=30)
    raw_pipes = frm_records(stack, "getPipes", max_age=30)
    junctions = frm_records(stack, "getPipeJunctions", max_age=30)
    pipes, _, pnets = networks("pipe", raw_pipes, itertools.chain(junctions, pump_like), buildings, storage)
    names = {b["ID"]: b.get("Name") for b in itertools.chain(fac, ext, gens, other()) if b.get("ID")}
    hl = head_lift(raw_pipes, pump_like, junctions, buffers, names.get)
    if hl:
        runs, hl_pumps, per_pipe = hl
        net_of = {}
        for seg in pipes:   # each piece: top height, fill, flow, fluid, its run and whether it's above the head lift
            i = per_pipe.get(seg.get("id"))
            if i:
                seg.update({"z": i["top"], "c": i["fill"], "f": i["flow"], "fl": i["fluid"], "r": i["run"]})
                if i.get("need") is not None:
                    seg["nd"] = i["need"]
                if i.get("hl"):
                    seg["hl"] = i["hl"]
                net_of.setdefault(i["run"], seg["n"])
        for r in runs:
            r["n"] = net_of.get(r["id"])
        for pm in hl_pumps:
            pm["n"] = net_of.get(pm["out"] or pm["in"])
        worst = {}
        for r in runs:   # per network: its worst run
            if r["sev"] != "ok" and r["n"]:
                worst[r["n"]] = "bad" if r["sev"] == "bad" or worst.get(r["n"]) == "bad" else "warn"
        for pm in hl_pumps:
            if pm["sev"] != "ok" and pm["n"]:
                worst[pm["n"]] = "bad" if pm["sev"] == "bad" or worst.get(pm["n"]) == "bad" else "warn"
        for n in pnets:
            n["hl"] = worst.get(n["id"], "ok")
        headlift = {"runs": runs, "pumps": hl_pumps}
        del per_pipe, net_of, worst
    else:
        headlift = None
    counts = {"splitters": sum("Splitter" in (x.get("Name") or "") for x in joiners),
              "mergers": sum("Merger" in (x.get("Name") or "") for x in joiners),
              "junctions": len(junctions),
              "pumps": sum("Pump" in (x.get("Name") or "") for x in pump_like),
              "valves": sum("Valve" in (x.get("Name") or "") for x in pump_like)}
    del fac, ext, gens, buffers, store, buildings, joiners, pump_like, raw_pipes, junctions, names, hl
    result = _write_derived({"belts": belts, "lifts": lifts, "pipes": pipes, "networks": bnets + pnets, "counts": counts, "headlift": headlift})
    with _logi_lock:
        old = LOGI["json"]
        LOGI["json"] = result
        LOGI["t"] = time.monotonic()
        _retire_derived(old)


# ---- AWESOME Sinks: what feeds each one --------------------------------------------------------
# Newer FRM says what each belt end is plugged into, so from each sink the belts are followed back (through
# splitters, mergers, lifts and floor holes) to the machines, storage and stations they start at. Belts don't report
# their flow, so a machine's output is what it could send: anything split off on the way goes elsewhere too.
SINKS = {"json": None, "t": -1e9}
_sinks_lock = threading.Lock()
SINK_EVERY_S = 60
PASS_THROUGH = ("Splitter", "Merger", "Passthrough", "Hole")


def sink_feeds():
    with contextlib.ExitStack() as stack:
        return _sink_feeds(stack)


def _sink_feeds(stack):
    sinks = frm_records(stack, "getResourceSinkBuilding", max_age=30)
    belts = frm_records(stack, "getBelts", "getLifts", max_age=30)
    base = lambda s: {"id": s["ID"], "x": round(s["location"]["x"]), "y": round(s["location"]["y"]),
                      "on": bool((s.get("PowerInfo") or {}).get("PowerConsumed"))}
    if belts and "ConnectedTo0" not in belts[0]:   # older FRM: no way to tell what a belt is plugged into
        return {"sinks": [{**base(s), "inputs": 0, "feeds": [], "other": [], "loose": 0} for s in sinks], "traced": False}
    fac = frm_records(stack, "getFactory", "getExtractor", max_age=30)
    points = {i["ClassName"]: i["Points"] for i in frm_records(stack, "getSinkList", max_age=300)}
    named = []   # storage / stations a belt can start at: name and what's in them
    for ep in ("getStorageInv", "getTruckStation", "getTrainStation"):
        try:
            named.append(frm_records(stack, ep, max_age=30))
        except (OSError, ValueError):
            pass
    into = {}   # building -> belts whose output end is plugged into it
    for b in belts:
        if b.get("ConnectedTo1"):
            into.setdefault(b["ConnectedTo1"], []).append(b["ID"])
    out = []
    for s in sinks:
        seen, sources, loose = set(), {}, 0
        stack = [(i, False) for i in into.get(s["ID"], [])]
        while stack:
            bid, via = stack.pop()
            if bid in seen:
                continue
            seen.add(bid)
            belt = belts.by_id(bid)
            if belt is not None:
                up = belt.get("ConnectedTo0")
                if up:
                    stack.append((up, via))
                else:
                    loose += 1
            elif any(w in bid for w in PASS_THROUGH):   # via = some of it is split off to somewhere else on the way
                stack += [(i, via or "Splitter" in bid) for i in into.get(bid, [])]
            else:
                sources[bid] = sources.get(bid, False) or via
        feeds, other = [], []
        for src, via in sources.items():
            m = fac.by_id(src)
            if m:
                for p in m.get("production") or []:
                    if ITEMS.get(p["Name"], {}).get("kind") == "fluid":   # a refinery's fluid output goes down a pipe, not this belt
                        continue
                    feeds.append({"src": src, "building": m.get("Name"), "recipe": m.get("Recipe"), "item": p["Name"],
                                  "rate": round(p.get("CurrentProd") or 0, 3), "max": round(p.get("MaxProd") or 0, 3),
                                  "pts": points.get(p.get("ClassName"), 0), "split": via,
                                  "x": round(m["location"]["x"]), "y": round(m["location"]["y"])})
            else:
                building = next((b for records in reversed(named) if (b := records.by_id(src)) is not None), None)
                name = building.get("Name") if building else re.sub(r"^Build_|_C_\d+$", "", src).replace("_", " ")
                inv = (building.get("Inventory") or [i for p in building.get("CargoInventory") or []
                                                     for i in p.get("Inventory") or []]) if building else []
                top = sorted((i for i in inv if i.get("Amount")), key=lambda i: -i["Amount"])[:3]
                other.append({"src": src, "name": name,
                              "holds": [{"item": i["Name"], "n": i["Amount"], "pts": points.get(i.get("ClassName"), 0)} for i in top]})
        out.append({**base(s), "inputs": len(into.get(s["ID"], [])), "feeds": feeds, "other": other, "loose": loose})
    return {"sinks": out, "traced": True}


def sinks_json():
    with _sinks_lock:
        if not SINKS["json"] or time.monotonic() - SINKS["t"] >= SINK_EVERY_S:
            with _analytics_lock:
                result = _write_derived(sink_feeds())
            old = SINKS["json"]
            SINKS["json"] = result
            SINKS["t"] = time.monotonic()
            _retire_derived(old)
        return SINKS["json"][0].open("rb")


# ---- hypertubes: networks, entrances, launch points --------------------------------------------
# FRM lists tubes (curve + both ends), entrances (with power) and junctions, but not what connects to what, so
# networks come from geometry like the belts: tube ends that meet, ends at the same entrance or junction, and ends
# a few metres apart with nothing else near (a wall / floor hole between them). A tube end touching nothing is where
# a ride shoots you out - the muzzle of a hypertube cannon - so those are listed with the angle they point at.
HYPER = {"json": None, "t": -1e9}
_hyper_lock = threading.Lock()
HYPER_EVERY_S = 30


def _d3(a, b):
    return math.sqrt((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2 + (a["z"] - b["z"]) ** 2)


def hyper_build():
    with contextlib.ExitStack() as stack:
        return _hyper_build(stack)


def _hyper_build(stack):
    tubes = frm_records(stack, "getHypertube", max_age=30)
    ents = frm_records(stack, "getHyperEntrance", max_age=30)
    try:
        juncs = frm_records(stack, "getHyperJunctions", max_age=30)
    except (OSError, ValueError):
        juncs = []
    T, E = len(tubes), len(ents)
    parent = list(range(T + E + len(juncs)))   # tubes, then entrances, then junctions

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        parent[find(a)] = find(b)
    ends = [(i, k, t[k]) for i, t in enumerate(tubes) for k in ("location0", "location1")]
    grid = {}
    for n, (i, k, q) in enumerate(ends):
        grid.setdefault((int(q["x"] // 500), int(q["y"] // 500)), []).append(n)

    def near(q, r):   # end indexes within r cm of q (r <= 500)
        gx, gy = int(q["x"] // 500), int(q["y"] // 500)
        return [n for dx in (-1, 0, 1) for dy in (-1, 0, 1) for n in grid.get((gx + dx, gy + dy), ()) if _d3(ends[n][2], q) <= r]
    used = [False] * len(ends)
    for n, (i, k, q) in enumerate(ends):   # ends that meet
        for m in near(q, 60):
            if m != n:
                union(i, ends[m][0]); used[n] = used[m] = True
    for e, x in enumerate(ents):   # the tube plugged into an entrance
        for m in near(x["location"], 300):
            union(T + e, ends[m][0]); used[m] = True
    for j, x in enumerate(juncs):
        spots = [x["location"]] + [x[k] for k in ("location0", "location1") if x.get(k)]
        for m in {m for s in spots for m in near(s, 200)}:
            union(T + E + j, ends[m][0]); used[m] = True
    # two loose ends a few metres apart: a floor or wall hole between them
    for n, (i, k, q) in enumerate(ends):
        if used[n]:
            continue
        cand = [(_d3(ends[m][2], q), m) for m in near(q, 500) if m != n and not used[m] and ends[m][0] != i]
        if cand:
            m = min(cand)[1]
            union(i, ends[m][0]); used[n] = used[m] = True
    nets, out_tubes = {}, []
    for i in range(T):
        t = tubes[i]
        pts = list(t.get("SplineData") or [t["location0"], t["location1"]])
        # FRM samples the curve every 75 cm and can stop short of the far end: put both ends on
        a, b = (t["location0"], t["location1"]) if _d3(pts[0], t["location0"]) <= _d3(pts[0], t["location1"]) else (t["location1"], t["location0"])
        if _d3(pts[0], a) > 5:
            pts.insert(0, a)
        if _d3(pts[-1], b) > 5:
            pts.append(b)
        t["SplineData"] = pts   # the open-end direction below uses the same points
        tubes.replace(i, t)
        length = sum(_d3(pts[j - 1], pts[j]) for j in range(1, len(pts))) / 100
        r = find(i)
        n = nets.setdefault(r, {"id": f"h{r}", "tubes": 0, "len": 0.0, "ents": [], "juncs": 0, "exits": [],
                                "z0": 1e12, "z1": -1e12, "box": [1e12, 1e12, -1e12, -1e12]})
        n["tubes"] += 1
        n["len"] += length
        for q in pts:
            n["z0"], n["z1"] = min(n["z0"], q["z"]), max(n["z1"], q["z"])
            b = n["box"]
            b[0], b[1], b[2], b[3] = min(b[0], q["x"]), min(b[1], q["y"]), max(b[2], q["x"]), max(b[3], q["y"])
        out_tubes.append({"n": n["id"], "len": round(length, 1), "pts": [[round(q["x"]), round(q["y"]), round(q["z"])] for q in pts]})
    for n, (i, k, q) in enumerate(ends):   # open ends: which way a ride leaves (outwards along the tube's last bit)
        if used[n]:
            continue
        tube = tubes[i]
        pts = tube.get("SplineData") or [tube["location0"], tube["location1"]]
        if len(pts) < 2:
            continue
        a, b = (pts[1], pts[0]) if _d3(pts[0], q) <= _d3(pts[-1], q) else (pts[-2], pts[-1])
        dx, dy, dz = b["x"] - a["x"], b["y"] - a["y"], b["z"] - a["z"]
        nets[find(i)]["exits"].append({"x": round(q["x"]), "y": round(q["y"]), "z": round(q["z"]),
                                       "pitch": round(math.degrees(math.atan2(dz, math.hypot(dx, dy) or 1e-9)), 1),
                                       "heading": round((math.degrees(math.atan2(dy, dx)) + 90) % 360)})   # compass, like FRM
    out_ents = []
    for e, x in enumerate(ents):
        r = find(T + e)
        p = x.get("PowerInfo") or {}
        l = x["location"]
        out_ents.append({"id": x["ID"], "x": round(l["x"]), "y": round(l["y"]), "z": round(l["z"]),
                         "n": nets[r]["id"] if r in nets else None, "mw": p.get("PowerConsumed") or 0,
                         "max": p.get("MaxPowerConsumed") or 0, "fuse": bool(p.get("FuseTriggered")), "circuit": p.get("CircuitID")})
        if r in nets:
            nets[r]["ents"].append(x["ID"])
    for j in range(len(juncs)):
        r = find(T + E + j)
        if r in nets:
            nets[r]["juncs"] += 1
    for n in nets.values():
        n.update({"len": round(n["len"]), "z0": round(n["z0"] / 100, 1), "z1": round(n["z1"] / 100, 1), "box": [round(v) for v in n["box"]]})
    return {"tubes": out_tubes, "entrances": out_ents, "networks": list(nets.values()), "junctions": len(juncs)}


def hyper_data():
    with _hyper_lock:
        if not HYPER["json"] or time.monotonic() - HYPER["t"] >= HYPER_EVERY_S:
            with _analytics_lock:
                result = _write_derived(hyper_build())
            old = HYPER["json"]
            HYPER["json"] = result
            HYPER["t"] = time.monotonic()
            _retire_derived(old)
        entry = HYPER["json"]
        return entry, entry[0].open("rb")


def record_production():
    with contextlib.ExitStack() as stack:
        fac = frm_records(stack, "getFactory", live=True)
        ext = frm_records(stack, "getExtractor", live=True)
        gens = frm_records(stack, "getGenerators", live=True)
        gen = {}
        for g in gens:
            gen[g["Name"]] = gen.get(g["Name"], 0) + (g.get("RegulatedDemandProd") or 0)
        try:
            ps = frm_records(stack, "getProdStats", live=True)
        except (OSError, ValueError):
            ps = None
        HIST.add_prod(production_totals(fac, ext, gens, ps), gen)
        HIST.add_extractors(ext)
    try:
        dna = frm_json("getExplorationSink", live=True)[0].get("TotalPoints", 0)
    except (OSError, ValueError, IndexError):
        dna = 0
    HIST.add_sink(frm_json("getResourceSink", live=True)[0]["TotalPoints"], dna)


def recorder():
    last_prod = last_save = 0
    while True:
        t0 = time.monotonic()
        try:
            try:
                if "getSessionInfo" not in BLOCKED:
                    HIST.check_session(frm_json("getSessionInfo", 30, live=True).get("SessionName"))
                with _analytics_lock:
                    HIST.add_power(frm_json("getPower", live=True))
            except Exception:
                HIST.add_power([])
                raise
            if t0 - last_prod >= PROD_EVERY_S:
                last_prod = t0
                with _analytics_lock:
                    record_production()
        except (StorageError, sqlite3.Error) as e:
            print(f"Cannot record history: {e}", flush=True)
        except Exception:   # FRM down, a session loading, a cut-off or odd reply: just a gap in the chart
            pass
        if t0 - last_save >= SAVE_EVERY_S:
            last_save = t0
            try:
                HIST.save()
            except (OSError, sqlite3.Error) as e:
                print(f"Cannot save history: {e}", flush=True)
        time.sleep(max(0.5, POWER_EVERY_S - (time.monotonic() - t0)))


# ---- HTTP ------------------------------------------------------------------------------------
class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def content_encoding(self):
        header = self.headers.get("Accept-Encoding")
        if not header:
            return "identity"
        qualities = {}
        for item in header.split(","):
            parts = item.strip().split(";")
            name, quality = parts[0].strip().lower(), 1.0
            for param in parts[1:]:
                key, sep, value = param.strip().partition("=")
                if key.lower() == "q" and sep:
                    try:
                        quality = float(value)
                        if not 0 <= quality <= 1:
                            quality = 0
                    except ValueError:
                        quality = 0
            qualities[name] = quality
        gzip_q = qualities.get("gzip", qualities.get("*", 0))
        identity_q = qualities.get("identity", 0 if qualities.get("*") == 0 else 1)
        if gzip_q > 0 and gzip_q >= identity_q:
            return "gzip"
        if identity_q > 0:
            return "identity"
        return None

    def send_head(self):
        path = urllib.parse.urlsplit(self.path).path
        if not (path in ("/", "/index.html", "/items.json") or re.fullmatch(r"/js/[a-z0-9-]+\.js", path)):
            return super().send_head()
        filename = ROOT / ("index.html" if path == "/" else path.lstrip("/"))
        try:
            f = filename.open("rb")
        except OSError:
            self.send_error(404, "File not found")
            return None
        with f:
            modified = os.fstat(f.fileno()).st_mtime
            if "If-Modified-Since" in self.headers and "If-None-Match" not in self.headers:
                for fmt in ("%a, %d %b %Y %H:%M:%S GMT", "%A, %d-%b-%y %H:%M:%S GMT",
                            "%a %b %d %H:%M:%S %Y", "%a, %d %b %Y %H:%M:%S %z",
                            "%a, %d %b %Y %H:%M:%S"):
                    try:
                        since = datetime.datetime.strptime(self.headers["If-Modified-Since"], fmt)
                    except ValueError:
                        continue
                    if since.tzinfo is None:
                        since = since.replace(tzinfo=datetime.timezone.utc)
                    last = datetime.datetime.fromtimestamp(modified, datetime.timezone.utc).replace(microsecond=0)
                    if since.tzinfo is datetime.timezone.utc and last <= since:
                        self.send_response(304)
                        self.send_header("Vary", "Accept-Encoding")
                        self.end_headers()
                        return None
                    break
            encoding = self.content_encoding()
            if encoding is None:
                self.send_error(406, "No acceptable content encoding")
                return None
            body = f.read()
            if encoding == "gzip":
                body = gzip.compress(body, compresslevel=5, mtime=0)
        self.send_response(200)
        self.send_header("Content-Type", self.guess_type(str(filename)))
        self.send_header("Vary", "Accept-Encoding")
        if encoding == "gzip":
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Last-Modified", self.date_time_string(modified))
        self.end_headers()
        return io.BytesIO(body)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path.startswith("/api/"):
            return self.proxy(path[5:], query)
        if re.fullmatch(r"/img/(icons/)?[a-z0-9-]+\.png", path):
            if not (ROOT / path.lstrip("/")).is_file():
                url = WIKI_IMAGES.get(path)
                if url:
                    self.send_response(302)
                    self.send_header("Location", url)
                    self.end_headers()
                    return
                return self.send_icon_fallback()
            return super().do_GET()
        if path == "/logistics":
            LOGI["bg" if "bg=1" in query else "fg"] = time.monotonic()
            if logistics_due():
                _logi_wake.set()
            with _logi_lock:
                entry = LOGI["json"]
                if not entry:
                    return self.send_body(503, b'{"error":"belts and pipes not ready yet"}')
                stream = entry[0].open("rb")
                age = str(int(time.monotonic() - LOGI["t"]))
            with stream:
                return self.send_file_snapshot("logistics", stream, entry[1], entry[2], query, {"X-Age": age}, True)
        if path == "/sinks":
            try:
                with sinks_json() as stream:
                    return self.send_gzip_file(200, stream)
            except Exception as e:   # FRM down or loading
                return self.send_body(502, json.dumps({"error": str(e)}).encode())
        if path == "/hypertubes":
            try:
                entry, stream = hyper_data()
                with stream:
                    return self.send_file_snapshot("hypertubes", stream, entry[1], entry[2], query, object_mode=True)
            except Exception as e:   # FRM down or loading
                return self.send_body(502, json.dumps({"error": str(e)}).encode())
        if path == "/hist/extractors":
            return self.send_json_result(HIST.extractors_json)
        if path in ("/hist/power", "/hist/production", "/hist/sink"):
            try:
                mins = max(1, min(KEEP_S // 60, int(urllib.parse.parse_qs(query).get("mins", ["60"])[0])))
            except ValueError:
                mins = 60
            fn = HIST.power_json if path == "/hist/power" else HIST.prod_json if path == "/hist/production" else HIST.sink_json
            return self.send_json_result(lambda: fn(mins))
        if path == "/update/status":
            return self.send_body(200, json.dumps(updater.status(self.is_local())).encode())
        tile = re.fullmatch(r"/map-tiles/([A-Za-z0-9._~-]+)/([1-6])/([0-9]{1,2})/([0-9]{1,2})\.webp", path)
        if tile:
            texture, zoom, row, column = tile.groups()
            z, y, x = map(int, (zoom, row, column))
            url = map_tiles.tile_url(texture, z, x, y)
            if url is None:
                return self.send_error(404)
            try:
                (ROOT / path.lstrip("/")).stat()
            except FileNotFoundError:
                self.send_response(302)
                self.send_header("Location", url)
                self.end_headers()
                return
            return super().do_GET()
        if (path in ("/", "/index.html", "/items.json") or re.fullmatch(r"/js/[a-z0-9-]+\.js", path)
                or re.fullmatch(r"/img/(icons/)?[a-z0-9-]+\.png", path)):
            return super().do_GET()
        self.send_error(404)

    def send_icon_fallback(self):
        body = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="12" fill="#8993a4" fill-opacity=".12" stroke="#8993a4" stroke-width="1.5"/><text x="16" y="24" fill="#8993a4" font-family="Arial,sans-serif" font-size="23" font-weight="600" text-anchor="middle">?</text></svg>'
        encoding = self.content_encoding()
        if encoding is None:
            return self.send_error(406, "No acceptable content encoding")
        if encoding == "gzip":
            body = gzip.compress(body, compresslevel=5, mtime=0)
        self._icon_fallback = True
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml")
        self.send_header("Vary", "Accept-Encoding")
        if encoding == "gzip":
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def do_POST(self):
        path = self.path.partition("?")[0]
        if path not in ("/update", "/update/check"):
            return self.send_error(404)
        remaining = int(self.headers.get("Content-Length") or 0)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return self.send_error(400, "Incomplete request body")
            remaining -= len(chunk)
        # Only from this machine. The custom header can't be sent by another website's page without a CORS preflight
        # (which this server never allows), so a site you visit can't start one either.
        if not self.is_local():
            return self.send_body(403, b'{"error":"updates can only be started on the computer running the monitor"}')
        if self.headers.get("X-Ficsit-Update") != "1":
            return self.send_body(403, b'{"error":"missing X-Ficsit-Update header"}')
        if path == "/update/check":
            updater.check()
            return self.send_body(200, json.dumps(updater.status(True)).encode())
        ok, reason = updater.start_apply()
        self.send_body(202 if ok else 409, json.dumps({"started": ok, "error": reason}).encode())

    def proxy(self, endpoint, query=""):
        if endpoint not in ALLOWED:
            return self.send_error(404)
        params = urllib.parse.parse_qs(query)
        try:   # ?max_age=N: an older copy is fine (e.g. the Overview reusing what the history recorder fetched)
            max_age = min(60.0, float(params["max_age"][0]))
        except (KeyError, ValueError):
            max_age = None
        status, stream, stale, version, size = frm_file(endpoint, max_age)
        # X-Stale: FRM isn't answering and this is what it last said (unix time); X-Down-Since: when it stopped
        headers = {"X-Stale": f"{stale:.0f}", "X-Down-Since": f"{_net['down_since'] or stale:.0f}"} if stale else {}
        with stream:
            if status != 200:
                return self.send_gzip_file(status, stream, headers)
            if endpoint == "getPowerUsage":
                try:
                    with _analytics_lock:
                        with gzip.GzipFile(fileobj=stream) as f:
                            usage = add_hoverpack_usage(json.load(f))
                        entry = _write_derived(usage)
                        del usage
                except (ValueError, TypeError):
                    stream.seek(0)
                else:
                    try:
                        with entry[0].open("rb") as transformed:
                            return self.send_file_snapshot(endpoint, transformed, entry[1], entry[2], query, headers)
                    finally:
                        _retire_derived(entry)
            return self.send_file_snapshot(endpoint, stream, version, size, query, headers)

    def send_file_snapshot(self, endpoint, stream, version, size, query, headers=None, object_mode=False):
        params = urllib.parse.parse_qs(query)
        headers = dict(headers or {})
        if "delta" not in params:
            return self.send_gzip_file(200, stream, headers)
        since = params["delta"][0]
        headers["X-Delta-Version"] = version
        if endpoint == "getFactory":
            headers["X-Factory-Version"] = version
        is_delta = False
        packed = None
        if since == version:
            empty = (b'{"set":{},"unset":[],"arrays":{}}' if object_mode
                     else b'{"changed":[],"added":[],"removed":[]}')
            candidate = gzip.compress(empty, compresslevel=5, mtime=0)
            stream.seek(0, os.SEEK_END)
            if len(candidate) < stream.tell():
                packed, is_delta = candidate, True
        elif size <= DELTA_MAX_BYTES:
            with _snapshot_lock, _analytics_lock:
                with gzip.GzipFile(fileobj=stream) as f:
                    body = f.read()
                packed, _, is_delta = _snapshot_delta(endpoint, body, since, object_mode)
                del body
        if is_delta:
            headers["X-Delta"] = "1"
            if endpoint == "getFactory":
                headers["X-Factory-Delta"] = "1"
        if packed is not None:
            return self.send_body(200, packed, headers, compressed=True)
        return self.send_gzip_file(200, stream, headers)

    def send_body(self, status, body, headers=None, *, compressed=False):
        encoding = self.content_encoding()
        if encoding is None:
            return self.send_error(406, "No acceptable content encoding")
        if compressed and encoding == "identity":
            return self.send_gzip_file(status, io.BytesIO(body), headers)
        if not compressed and encoding == "gzip":
            body = gzip.compress(body, compresslevel=5, mtime=0)
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Vary", "Accept-Encoding")
        if encoding == "gzip":
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json_result(self, make_data):
        with _analytics_lock:
            entry = _write_derived(make_data())
        try:
            with entry[0].open("rb") as stream:
                self.send_gzip_file(200, stream)
        finally:
            _retire_derived(entry)

    def send_gzip_file(self, status, stream, headers=None):
        encoding = self.content_encoding()
        if encoding is None:
            return self.send_error(406, "No acceptable content encoding")
        if encoding == "gzip":
            stream.seek(0, os.SEEK_END)
            length = stream.tell()
            stream.seek(0)
        else:
            stream.seek(0)
            with gzip.GzipFile(fileobj=stream) as f:
                length = 0
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    length += len(chunk)
            stream.seek(0)
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Vary", "Accept-Encoding")
        if encoding == "gzip":
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if encoding == "gzip":
            shutil.copyfileobj(stream, self.wfile, length=65536)
        else:
            with gzip.GzipFile(fileobj=stream) as f:
                shutil.copyfileobj(f, self.wfile, length=65536)

    def send_response(self, code, message=None):
        self._status = code
        super().send_response(code, message)

    def send_header(self, keyword, value):
        if keyword.lower() == "cache-control" and getattr(self, "_icon_fallback", False):
            value = "no-store"
        super().send_header(keyword, value)

    def end_headers(self):
        if getattr(self, "_status", 200) >= 400:   # never let the browser cache an error (e.g. an icon fetched later)
            self.send_header("Cache-Control", "no-store")
        elif self.path.startswith(("/img/", "/map-tiles/")):
            self.send_header("Cache-Control", "max-age=86400")
        elif not self.path.startswith(("/api/", "/hist/")):   # page, scripts, items.json: always revalidate so edits show up
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, fmt, *args):
        if not self.path.startswith(("/api/", "/hist/", "/sinks", "/hypertubes", "/update/status")):  # polling would flood the console
            super().log_message(fmt, *args)


class BoundedHTTPServer(http.server.ThreadingHTTPServer):
    request_queue_size = 128
    allow_reuse_address = os.name != "nt"
    max_workers = 12

    def __init__(self, *args, **kwargs):
        self._workers = threading.BoundedSemaphore(self.max_workers)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        self._workers.acquire()
        try:
            request.settimeout(30)
            super().process_request(request, client_address)
        except BaseException:
            self._workers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._workers.release()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1", help="interface to listen on (0.0.0.0 = all, for LAN access)")
    ap.add_argument("--frm", help="FRM base URL (default: $FRM_URL or http://localhost:8080)")
    ap.add_argument("--no-history", action="store_true", help="don't record power/production history")
    ap.add_argument("--auto-update", action="store_true", help="install new GitHub releases by itself (default: the page offers them)")
    ap.add_argument("--no-update-check", action="store_true", help="never ask GitHub whether there's a newer release")
    args = ap.parse_args()
    if args.frm:
        FRM = args.frm.rstrip("/")
    last_load()
    threading.Thread(target=last_saver, daemon=True).start()
    threading.Thread(target=last_snapshot, daemon=True).start()
    threading.Thread(target=frm_prober, daemon=True).start()
    if not args.no_history:
        HIST.load()
        threading.Thread(target=recorder, daemon=True).start()
    threading.Thread(target=logistics_worker, daemon=True).start()

    def save_state():   # before an update restarts the server: the new one loads these
        with _last_lock:
            _net["dirty"] = True
        last_save()
        if not args.no_history:
            HIST.save()

    httpd = None
    local = "127.0.0.1" if args.host in ("0.0.0.0", "", "::") else args.host
    updater.configure(lambda: httpd, save_state, f"http://{'[' + local + ']' if ':' in local else local}:{args.port}")
    updater.run(enabled=not args.no_update_check, auto=args.auto_update)
    try:
        version = updater.local()["version"]
    except Exception:
        version = "(version unknown)"
    print(f"FICSIT monitor {version} on http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}  (FRM: {FRM})")
    # a page opening a tab fires a burst of requests at once: queue them instead of refusing (the default backlog is 5)
    while True:
        # started by an update, or serving again after one was undone: the old server may still be letting go of the port
        for tries in range(60 if updater.RESTARTED or updater.RESUME.is_set() else 1, 0, -1):
            try:
                httpd = BoundedHTTPServer((args.host, args.port), Handler)
                break
            except OSError:
                if tries == 1:
                    raise
                time.sleep(0.5)
        updater.RESUME.clear()
        httpd.serve_forever()   # returns when an update hands over to the new version
        updater.RESUME.wait()   # ... which only comes back here when the update was undone
