import gzip
import contextlib
import hashlib
import http.server
import io
import json
import pathlib
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.request
import urllib.error
import zipfile
from unittest import mock

import server
import updater


class HistoryTests(unittest.TestCase):
    def test_power_gaps_and_previous_nonempty_reading(self):
        history = server.History()
        group = {"CircuitGroupID": 1, "PowerProduction": 100, "PowerConsumed": 80, "PowerCapacity": 120,
                 "PowerMaxConsumed": 90, "BatteryPercent": 0, "BatteryInput": 0, "BatteryOutput": 0}
        now = round(time.time())
        with mock.patch.object(server.time, "time", return_value=now - 20):
            history.add_power([group])
        with mock.patch.object(server.time, "time", return_value=now - 10):
            history.add_power([])
        with mock.patch.object(server.time, "time", return_value=now - 5):
            history.add_power([{**group, "PowerProduction": 0, "PowerConsumed": 0, "PowerCapacity": 0}])
        with mock.patch.object(server.time, "time", return_value=now):
            history.add_power([group])
            result = history.power_json(60)
        self.assertEqual(result["groups"]["1"]["prod"], [100, None, None, 100])
        self.assertEqual(len(result["coverage"]["groups"]["1"]), 2)
        self.assertEqual(len(result["coverage"]["all"]), 2)
        history.db.close()

    def test_import_restart_and_session_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            now = round(time.time())
            legacy = {"session": "old", "power": [[now, {"1": [1, 2, 3, 4, 5, 6, 7, 0]}]],
                      "prod": [[now, {"Iron": [1, 2]}, {"Coal": 3}]],
                      "sink": [[now - 60, 100, 10], [now, 220, 70]]}
            (root / "history.json").write_text(json.dumps(legacy))
            with mock.patch.object(server, "HISTORY_FILE", root / "history.json"), \
                 mock.patch.object(server, "HISTORY_DB", root / "history.sqlite3"):
                history = server.History()
                history.load()
                self.assertEqual(history.power_json(60)["groups"]["1"]["cap"], [3])
                self.assertEqual(history.prod_json(60)["items"]["Iron"]["c"], [2])
                self.assertEqual(history.sink_json(60)["points"], [None, 120])
                history.add_extractors([{"ID": "e", "production": [{"CurrentProd": 12}]}])
                self.assertEqual(history.extractors_json()["e"]["m10"], 12)
                with self.assertRaises(KeyError):
                    history.add_extractors([{}])
                history.add_extractors([{"ID": "e", "production": [{"CurrentProd": 12}]}])
                history.save()
                history.db.close()

                history = server.History()
                history.load()
                self.assertEqual(history.session, "old")
                self.assertEqual(history.extractors_json(), {})
                self.assertEqual(history.prod_json(60)["items"]["Iron"]["p"], [1])
                history.check_session("new")
                history.save()
                history.db.close()
                history = server.History()
                history.load()
                self.assertEqual(history.session, "new")
                self.assertEqual(history.power_json(60)["t"], [])
                history.db.close()

    def test_window_averages_and_expiration(self):
        history = server.History()
        now = round(time.time())
        with history.lock:
            history._insert("power", [now - server.KEEP_S - 10, {"1": [0] * 8}])
            for i in range(1440):
                history._insert("power", [now - 1440 + i, {"1": [i, 2, 3, 4, 5, 6, 7, i % 2, 8]}])
            history.trim()
        result = history.power_json(60)
        self.assertEqual(len(result["t"]), 720)
        self.assertEqual(result["interval"], 10)
        self.assertEqual(result["groups"]["1"]["prod"][:2], [0.5, 2.5])
        self.assertEqual(result["groups"]["1"]["fuse"][:2], [1, 1])
        history.db.close()

    def test_streaming_legacy_parser_crosses_chunk_boundaries(self):
        legacy = {"session": "x" * 140000, "power": [[1, {"long": "z" * 140000}]], "prod": [], "sink": []}
        self.assertEqual(list(server.history_entries(io.StringIO(json.dumps(legacy)))),
                         [("session", legacy["session"]), ("power", legacy["power"][0])])

    def test_bad_legacy_history_is_left_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            legacy = root / "history.json"
            legacy.write_text('{"session":"old","power":[')
            with mock.patch.object(server, "HISTORY_FILE", legacy), \
                 mock.patch.object(server, "HISTORY_DB", root / "history.sqlite3"):
                history = server.History()
                history.load()
                self.assertIsNone(history.session)
                self.assertEqual(history.power_json(60)["t"], [])
                self.assertEqual(legacy.read_text(), '{"session":"old","power":[')
                history.db.close()


class ResponseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.patches = [mock.patch.object(server, "LAST_DIR", root / "laststate"),
                        mock.patch.object(server, "LAST_FILE", root / "laststate.json.gz"),
                        mock.patch.object(server, "_last", {}), mock.patch.object(server, "_cache", {}),
                        mock.patch.object(server, "_retired", set()), mock.patch.object(server, "_saved_paths", set()),
                        mock.patch.object(server, "_net", {"down_since": None, "dirty": False}),
                        mock.patch.object(server, "_snapshot_versions", {})]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def test_streaming_storage_does_not_buffer_response(self):
        class Source:
            remaining = 20 * 1024 * 1024

            def read(self, size):
                count = min(size, self.remaining)
                self.remaining -= count
                return b"x" * count

        tracemalloc.start()
        try:
            path, digest, size = server._store_response(Source(), 20 * 1024 * 1024)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(size, 20 * 1024 * 1024)
        self.assertEqual(digest, hashlib.sha256(b"x" * size).hexdigest())
        self.assertLess(peak, 3 * 1024 * 1024)
        with gzip.open(path, "rb") as f:
            self.assertEqual(len(f.read()), size)

    def test_incomplete_response_does_not_replace_state(self):
        with self.assertRaises(ConnectionError):
            server._store_response(io.BytesIO(b"short"), 100)
        self.assertEqual(list(server.LAST_DIR.iterdir()), [])

    def test_large_snapshots_use_disk_and_unchanged_delta(self):
        body = json.dumps([{"ID": str(i), "value": "a" * 100} for i in range(20)]).encode()
        with mock.patch.object(server, "DELTA_MAX_BYTES", 100):
            packed, version, is_delta = server.snapshot_delta("getFactory", body, "old")
            self.assertFalse(is_delta)
            self.assertEqual(gzip.decompress(packed), body)
            packed, _, is_delta = server.snapshot_delta("getFactory", body, version)
            self.assertTrue(is_delta)
            self.assertEqual(json.loads(gzip.decompress(packed)), {"changed": [], "added": [], "removed": []})
            self.assertEqual(server._snapshot_versions, {})

    def test_derived_json_is_streamed_with_exact_hash(self):
        value = {"entries": [{"name": "é", "value": i} for i in range(1000)]}
        entry = server._write_derived(value)
        try:
            with gzip.open(entry[0], "rb") as f:
                body = f.read()
            self.assertEqual(json.loads(body), value)
            self.assertEqual(entry[1], hashlib.sha256(body).hexdigest())
            self.assertEqual(entry[2], len(body))
        finally:
            server._retire_derived(entry)

    def test_list_and_object_deltas(self):
        before = [{"ID": str(i), "value": i, "extra": True} for i in range(100)]
        after = list(reversed(before))
        after[0] = {"ID": "99", "value": 500}
        body = lambda value: json.dumps(value, separators=(",", ":")).encode()
        _, version, _ = server.snapshot_delta("getFactory", body(before), "none")
        packed, _, is_delta = server.snapshot_delta("getFactory", body(after), version)
        self.assertTrue(is_delta)
        delta = json.loads(gzip.decompress(packed))
        self.assertEqual(delta["changed"], [{"id": "99", "set": {"value": 500}, "unset": ["extra"]}])
        self.assertEqual(delta["order"], [str(i) for i in reversed(range(100))])

        before = {"a": list(range(100)), "remove": 1}
        after = {"a": list(range(100)), "new": 2}
        after["a"][50] = 999
        _, version, _ = server.snapshot_delta("logistics", body(before), "none", True)
        packed, _, is_delta = server.snapshot_delta("logistics", body(after), version, True)
        self.assertTrue(is_delta)
        self.assertEqual(json.loads(gzip.decompress(packed)),
                         {"set": {"new": 2}, "unset": ["remove"], "arrays": {"a": [[50, 999]]}})

    def test_legacy_last_state_migration(self):
        with gzip.open(server.LAST_FILE, "wt", encoding="utf-8") as f:
            json.dump({"getFactory": [123, '[{"ID":"a"}]']}, f)
        server.last_load()
        server.last_save()
        server._last.clear()
        server._saved_paths.clear()
        server.last_load()
        entry, stream = server._open_last("getFactory")
        with stream, gzip.GzipFile(fileobj=stream) as f:
            self.assertEqual(f.read(), b'[{"ID":"a"}]')
        self.assertEqual(entry[0], 123)

    def test_http_deltas_offline_and_restart(self):
        class FRM(http.server.BaseHTTPRequestHandler):
            body = b'[{"ID":"a","value":1},{"ID":"b","value":2}]'
            status = 200
            extra = 0

            def do_GET(self):
                self.send_response(self.status)
                self.send_header("Content-Length", str(len(self.body) + self.extra))
                self.end_headers()
                self.wfile.write(self.body)

            def log_message(self, *args):
                pass

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FRM)
        monitor = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (upstream, monitor)]
        for thread in threads:
            thread.start()
        base = f"http://127.0.0.1:{monitor.server_port}/api/getFactory?delta="

        def fetch(version):
            req = urllib.request.Request(base + version, headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req) as response:
                return response.headers, json.loads(gzip.decompress(response.read()))

        try:
            with mock.patch.object(server, "FRM", f"http://127.0.0.1:{upstream.server_port}"):
                with urllib.request.urlopen(base + "none") as response:
                    self.assertIsNone(response.headers.get("Content-Encoding"))
                    self.assertEqual(json.loads(response.read())[0]["value"], 1)
                    self.assertEqual(response.headers["Vary"], "Accept-Encoding")
                request = urllib.request.Request(base + "none", headers={"Accept-Encoding": "gzip;q=0"})
                with urllib.request.urlopen(request) as response:
                    self.assertIsNone(response.headers.get("Content-Encoding"))
                    self.assertEqual(json.loads(response.read())[0]["value"], 1)
                with urllib.request.urlopen(f"http://127.0.0.1:{monitor.server_port}/") as response:
                    self.assertIsNone(response.headers.get("Content-Encoding"))
                    self.assertIn(b"FICSIT", response.read())
                static = urllib.request.Request(f"http://127.0.0.1:{monitor.server_port}/",
                                                headers={"Accept-Encoding": "gzip"})
                with urllib.request.urlopen(static) as response:
                    self.assertEqual(response.headers["Content-Encoding"], "gzip")
                    self.assertIn(b"FICSIT", gzip.decompress(response.read()))
                refused = urllib.request.Request(base + "none", headers={"Accept-Encoding": "gzip;q=0, identity;q=0"})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(refused)
                self.assertEqual(error.exception.code, 406)
                headers, first = fetch("none")
                version = headers["X-Delta-Version"]
                self.assertEqual(first[0]["value"], 1)
                headers, unchanged = fetch(version)
                self.assertEqual(headers["X-Delta"], "1")
                self.assertEqual(unchanged["changed"], [])
                FRM.body = b'[{"ID":"a","value":9},{"ID":"b","value":2}]'
                server._cache.clear()
                headers, changed = fetch(version)
                if headers.get("X-Delta") == "1":
                    self.assertEqual(changed["changed"][0]["set"]["value"], 9)
                else:
                    self.assertEqual(changed[0]["value"], 9)
                FRM.body = b'[{"ID":"a","value":10}]'
                FRM.extra = 10
                server._cache.clear()
                headers, stale = fetch("none")
                self.assertIsNotNone(headers.get("X-Stale"))
                self.assertEqual(stale[0]["value"], 9)
                FRM.extra = 0
                server._net["down_since"] = None
                server.last_save()
                server._last.clear()
                server._saved_paths.clear()
                server.last_load()
                server._cache.clear()
                FRM.status = 503
                headers, stale = fetch("none")
                self.assertIsNotNone(headers.get("X-Stale"))
                self.assertEqual(stale[0]["value"], 9)

                with mock.patch.object(server, "HYPER", {"json": None, "t": -1e9}), \
                     mock.patch.object(server, "hyper_build", return_value={"tubes": list(range(100))}):
                    url = f"http://127.0.0.1:{monitor.server_port}/hypertubes?delta="
                    request = urllib.request.Request(url + "none", headers={"Accept-Encoding": "gzip"})
                    with urllib.request.urlopen(request) as response:
                        hyper_version = response.headers["X-Delta-Version"]
                        self.assertEqual(json.loads(gzip.decompress(response.read()))["tubes"], list(range(100)))
                    request = urllib.request.Request(url + hyper_version, headers={"Accept-Encoding": "gzip"})
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(response.headers["X-Delta"], "1")
                        self.assertEqual(json.loads(gzip.decompress(response.read())),
                                         {"set": {}, "unset": [], "arrays": {}})
                    server._retire_derived(server.HYPER["json"])
        finally:
            for instance in (monitor, upstream):
                instance.shutdown()
                instance.server_close()
            for thread in threads:
                thread.join()

    def test_power_usage_includes_hoverpack_and_versions_it(self):
        class FRM(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'[]'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FRM)
        monitor = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (upstream, monitor)]
        for thread in threads:
            thread.start()
        location = {"x": 0, "y": 0, "z": 0}
        player = {"ID": "p", "Name": "P", "Online": True, "location": location, "HoverpackActive": True}
        responses = {"getPlayer": [player], "getPower": [{"CircuitGroupID": 1, "AssociatedCircuits": [10]}],
                     "getPowerPoles": [{"location": location, "CircuitID": 10}]}
        url = f"http://127.0.0.1:{monitor.server_port}/api/getPowerUsage?delta=none"
        try:
            with mock.patch.object(server, "FRM", f"http://127.0.0.1:{upstream.server_port}"), \
                 mock.patch.object(server, "frm_json", side_effect=lambda ep, *a, **kw: responses[ep]):
                with urllib.request.urlopen(url) as response:
                    first_version = response.headers["X-Delta-Version"]
                    self.assertEqual(json.load(response)[0]["ID"], "Hoverpack_p")
                player["HoverpackActive"] = False
                with urllib.request.urlopen(url) as response:
                    self.assertNotEqual(response.headers["X-Delta-Version"], first_version)
                    self.assertEqual(json.load(response), [])
        finally:
            for instance in (monitor, upstream):
                instance.shutdown()
                instance.server_close()
            for thread in threads:
                thread.join()


class UpdaterMemoryTests(unittest.TestCase):
    def test_zip_install_streams_and_can_undo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            sha = "a" * 40
            archive = root / "release.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("top/VERSION", sha)
                with zf.open("top/large.dat", "w") as f:
                    for _ in range(320):
                        f.write(b"x" * 65536)
                zf.writestr("top/existing.txt", "new")
            (root / "existing.txt").write_text("old")
            with mock.patch.object(updater, "ROOT", root), \
                 mock.patch.object(updater, "MANIFEST", root / ".update-files"), \
                 mock.patch.object(updater, "TAG_FILE", root / ".update-tag"), \
                 mock.patch.object(updater, "BACKUP", root / ".update-backup"), \
                 mock.patch.object(updater, "urlopen", side_effect=lambda *args, **kwargs: archive.open("rb")):
                tracemalloc.start()
                try:
                    undo = updater._apply_zip("http://example.invalid/release.zip", sha, "v1")
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 3 * 1024 * 1024)
                self.assertEqual((root / "large.dat").stat().st_size, 20 * 1024 * 1024)
                self.assertEqual((root / "existing.txt").read_text(), "new")
                undo()
                self.assertFalse((root / "large.dat").exists())
                self.assertEqual((root / "existing.txt").read_text(), "old")

    def test_zip_download_limit(self):
        with mock.patch.object(updater, "MAX_ZIP", 10), \
             mock.patch.object(updater, "urlopen", return_value=io.BytesIO(b"x" * 11)):
            with self.assertRaises(updater.UpdateError):
                updater._download("http://example.invalid/release.zip")


class AnalyticsMemoryTests(unittest.TestCase):
    def test_large_production_and_logistics_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            endpoints = {}

            def write(endpoint, records):
                path = root / (endpoint + ".gz")
                with gzip.open(path, "wt", encoding="utf-8") as f:
                    f.write("[")
                    for i, record in enumerate(records):
                        if i:
                            f.write(",")
                        json.dump(record, f, separators=(",", ":"))
                    f.write("]")
                endpoints[endpoint] = path

            count = 1500
            padding = "x" * 8192
            write("getFactory", ({"ID": f"f{i}", "Name": "Factory", "location": {"x": i, "y": 0, "z": 0},
                                  "padding": padding, "production": [{"Name": "Iron", "CurrentProd": 1}]}
                                 for i in range(count)))
            write("getExtractor", ({"ID": f"e{i}", "Name": "Extractor", "location": {"x": i, "y": 1, "z": 0},
                                    "padding": padding, "production": [{"Name": "Iron", "CurrentProd": 2}]}
                                   for i in range(count)))
            write("getGenerators", ({"ID": f"g{i}", "Name": "Generator", "location": {"x": i, "y": 2, "z": 0},
                                     "padding": padding, "RegulatedDemandProd": 1}
                                    for i in range(count)))
            for endpoint in ("getProdStats", "getFluidBuffer", "getStorageInv", "getPowerUsage", "getSplitterMerger",
                             "getLifts", "getPump", "getPipeJunctions"):
                write(endpoint, [])
            p0 = {"x": 0, "y": 0, "z": 0}
            p1 = {"x": 0, "y": 0, "z": 2000}
            p2 = {"x": 0, "y": 0, "z": 2500}
            pipes = [{"ID": "pipe1", "Name": "Pipeline Mk.1", "location0": p0, "location1": p1,
                      "ConnectedTo0": "Build_Source_C_1", "ConnectedType0": "Producer", "ConnectedTo1": "pipe2",
                      "Connected0": True, "Connected1": True, "Fluid": "Water", "Capacity": 100, "Content": 20},
                     {"ID": "pipe2", "Name": "Pipeline Mk.1", "location0": p1, "location1": p2,
                      "ConnectedTo0": "pipe1", "ConnectedTo1": None, "Connected0": True, "Connected1": False,
                      "Fluid": "Water", "Capacity": 100, "Content": 20}]
            write("getPipes", pipes)
            write("getBelts", [{"ID": "belt", "Name": "Conveyor Belt Mk.1", "location0": p0, "location1": p1,
                                "ConnectedTo0": "f0", "ConnectedTo1": "sink", "Connected0": True, "Connected1": True}])
            write("getResourceSinkBuilding", [{"ID": "sink", "location": p0}])
            write("getSinkList", [])
            write("getTruckStation", [])
            write("getTrainStation", [])
            write("getHypertube", [{"ID": "tube", "location0": p0, "location1": p1, "SplineData": [p0, p1]}])
            write("getHyperEntrance", [{"ID": "entrance", "location": p0}])
            write("getHyperJunctions", [])
            write("getExplorationSink", [{"TotalPoints": 0}])
            write("getResourceSink", [{"TotalPoints": 0}])

            def frm_file(endpoint, max_age=None):
                return 200, endpoints[endpoint].open("rb"), None, "", 0

            history = server.History()
            logi = {"json": None, "t": -1e9, "tried": -1e9, "fg": -1e9, "bg": -1e9}
            with mock.patch.object(server, "frm_file", side_effect=frm_file), \
                 mock.patch.object(server, "HIST", history), mock.patch.object(server, "LOGI", logi):
                tracemalloc.start()
                try:
                    server.record_production()
                    _, production_peak = tracemalloc.get_traced_memory()
                    tracemalloc.reset_peak()
                    server.build_logistics()
                    _, logistics_peak = tracemalloc.get_traced_memory()
                    tracemalloc.reset_peak()
                    sinks = server.sink_feeds()
                    _, sinks_peak = tracemalloc.get_traced_memory()
                    tubes = server.hyper_build()
                finally:
                    tracemalloc.stop()
                self.assertLess(production_peak, 6 * 1024 * 1024)
                self.assertLess(logistics_peak, 8 * 1024 * 1024)
                self.assertLess(sinks_peak, 8 * 1024 * 1024)
                self.assertEqual(history.prod_json(60)["items"]["Iron"]["p"], [count * 3])
                self.assertEqual(sinks["sinks"][0]["feeds"][0]["src"], "f0")
                self.assertEqual(sinks["sinks"][0]["feeds"][0]["rate"], 1)
                self.assertEqual(tubes["networks"][0]["ents"], ["entrance"])
                self.assertEqual(len(tubes["networks"][0]["exits"]), 1)
                with gzip.open(logi["json"][0], "rt", encoding="utf-8") as f:
                    result = json.load(f)
                self.assertEqual(len(result["belts"]), 1)
                self.assertEqual(len(result["pipes"]), 2)
                self.assertEqual(result["headlift"]["runs"][0]["sev"], "bad")
                self.assertEqual(result["headlift"]["runs"][0]["flagged"], ["pipe1", "pipe2"])
                server._retire_derived(logi["json"])
            history.db.close()

    def test_disk_backed_production_preserves_fuel_scaling(self):
        data = {
            "getFactory": [{"ID": "f", "production": [{"Name": "Iron", "CurrentProd": 10}],
                            "ingredients": [{"Name": "Coal", "CurrentConsumed": 2}]}],
            "getExtractor": [],
            "getGenerators": [{"ID": "g", "Name": "Coal Generator", "FuelInventory": [{"Name": "Coal", "Amount": 5}],
                               "RegulatedDemandProd": 60, "ProductionCapacity": 100}],
            "getProdStats": [{"Name": "Coal", "Type": "Liquid", "CurrentConsumed": 15}],
        }

        def frm_file(endpoint, max_age=None):
            packed = gzip.compress(json.dumps(data[endpoint]).encode())
            return 200, io.BytesIO(packed), None, "", 0

        with mock.patch.object(server, "frm_file", side_effect=frm_file), \
             mock.patch.object(server, "ITEMS", {"Coal": {"energy": 300}}), contextlib.ExitStack() as stack:
            fac, ext, gens, stats = [server.frm_records(stack, ep) for ep in data]
            actual = server.production_totals(fac, ext, gens, stats)
            self.assertEqual(actual, {"Iron": [10.0, 0.0], "Coal": [0.0, 15.0]})

    def test_legacy_geometry_with_disk_backed_segments(self):
        points = [{"x": 0, "y": 0, "z": 0}, {"x": 100, "y": 0, "z": 0},
                  {"x": 100, "y": 0, "z": 500}]
        segments = [
            {"ID": "belt", "Name": "Conveyor Belt Mk.1", "location0": points[0], "location1": points[1],
             "Connected0": True, "Connected1": True},
            {"ID": "lift", "Name": "Conveyor Lift Mk.1", "location0": points[1], "location1": points[2],
             "Connected0": True, "Connected1": True},
        ]
        packed = gzip.compress(json.dumps(segments).encode())
        with mock.patch.object(server, "frm_file", return_value=(200, io.BytesIO(packed), None, "", 0)), \
             contextlib.ExitStack() as stack:
            records = server.frm_records(stack, "getBelts")
            self.assertEqual(server.networks("belt", records, [], []), server.networks("belt", segments, [], []))

    def test_large_pipe_geometry_stays_disk_backed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "pipes.gz"
            count, padding = 1200, "x" * 8192
            with gzip.open(path, "wt", encoding="utf-8") as f:
                f.write("[")
                for i in range(count):
                    if i:
                        f.write(",")
                    p = {"x": i * 1000, "y": 0, "z": 0}
                    json.dump({"ID": f"p{i}", "Name": "Pipeline Mk.1", "location0": p, "location1": p,
                               "ConnectedTo0": None, "ConnectedTo1": None, "ConnectedType0": "None",
                               "Connected0": False, "Connected1": False, "padding": padding}, f)
                f.write("]")
            with mock.patch.object(server, "frm_file", side_effect=lambda *a, **k: (200, path.open("rb"), None, "", 0)), \
                 contextlib.ExitStack() as stack:
                tracemalloc.start()
                try:
                    pipes = server.frm_records(stack, "getPipes")
                    segments, _, networks = server.networks("pipe", pipes, [], [])
                    runs, _, per_pipe = server.head_lift(pipes, [], [], [], lambda _: None)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertEqual((len(segments), len(networks), len(runs), len(per_pipe)), (count,) * 4)
                self.assertLess(peak, 12 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
