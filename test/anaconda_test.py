#!/usr/bin/env python3
import bz2
import collections
import gzip
import hashlib
import http.server
import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("anaconda", REPO_ROOT / "anaconda.py")
anaconda = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(anaconda)


class MockServerState:
    def __init__(self):
        self.routes = {}
        self.hits = collections.Counter()
        self.raw_requests = []
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            return self.routes.get(key)

    def set(self, key, value):
        with self.lock:
            self.routes[key] = value

    def record(self, raw_path, decoded_path):
        with self.lock:
            self.raw_requests.append(raw_path)
            self.hits[decoded_path] += 1

    def count(self, path):
        with self.lock:
            return self.hits[path]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _serve(self, head_only=False):
        raw_path = self.path.split("?", 1)[0]
        decoded_path = unquote(raw_path)
        state = self.server.state
        state.record(raw_path, decoded_path)
        entry = state.get(raw_path)
        if entry is None:
            entry = state.get(decoded_path)
        if entry is None:
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            return
        if callable(entry):
            entry(self, head_only)
            return
        status, body = entry[0], entry[1]
        headers = entry[2] if len(entry) > 2 else {}
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_GET(self):
        self._serve(head_only=False)

    def do_HEAD(self):
        self._serve(head_only=True)

    def log_message(self, *args):
        pass


class LocalHTTPServer:
    def __enter__(self):
        self.state = MockServerState()
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.state = self.state
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:{}".format(self.httpd.server_address[1])
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def pkg_meta(content, name="pkg", sha256=True, md5=False, size=None):
    meta = {
        "name": name,
        "version": "1.0",
        "size": len(content) if size is None else size,
    }
    if sha256:
        meta["sha256"] = hashlib.sha256(content).hexdigest()
    if md5 or not sha256:
        meta["md5"] = hashlib.md5(content).hexdigest()
    return meta


def repodata_json(conda_pkgs=None, legacy_pkgs=None):
    doc = {
        "info": {"subdir": "test"},
        "packages": legacy_pkgs or {},
        "packages.conda": conda_pkgs or {},
    }
    return json.dumps(doc).encode("utf-8")


def register_repo(server, prefix, rep_bytes, pkg_bodies, bz2_body=b"bz2-body", zst=None, current=None):
    server.state.set(prefix + "/repodata.json", (200, rep_bytes))
    server.state.set(prefix + "/repodata.json.bz2", (200, bz2_body))
    if zst is not None:
        server.state.set(prefix + "/repodata.json.zst", (200, zst))
    if current is not None:
        server.state.set(prefix + "/current_repodata.json", (200, current))
    for fname, body in pkg_bodies.items():
        server.state.set("{}/{}".format(prefix, quote(fname, safe="")), (200, body))


def assert_old_metadata_intact(tc, local_dir, snapshot):
    for name, content in snapshot.items():
        tc.assertTrue((local_dir / name).is_file(), "{} missing".format(name))
        tc.assertEqual((local_dir / name).read_bytes(), content, "{} changed".format(name))


def seed_old_local(local_dir):
    local_dir.mkdir(parents=True, exist_ok=True)
    old = {
        "repodata.json": b'{"old": "repodata"}',
        "repodata.json.bz2": b"OLD-BZ2",
        "repodata.json.gz": b"OLD-GZ",
        "repodata.json.zst": b"OLD-ZST",
        "current_repodata.json": b'{"old": "current"}',
        "current_repodata.json.gz": b"OLD-CURRENT-GZ",
    }
    for name, content in old.items():
        (local_dir / name).write_bytes(content)
    (local_dir / "old-keep-1.0-0.conda").write_bytes(b"OLD-KEEP-PKG")
    return old


def clean_leftovers(tc, local_dir):
    leftovers = [
        p.name for p in local_dir.iterdir()
        if p.name.startswith(".downloading.") or p.name.startswith(".repodata-stage-")
    ]
    tc.assertEqual(leftovers, [], "temporary leftovers: {}".format(leftovers))


class AnacondaSyncRepoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        env_patch = {
            "no_proxy": "*",
            "NO_PROXY": "*",
        }
        self.env_patcher = mock.patch.dict(os.environ, env_patch, clear=False)
        self.env_patcher.start()
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            os.environ.pop(k, None)
        self.retry_patcher = mock.patch.object(anaconda, "CURL_RETRIES", 0)
        self.retry_patcher.start()
        self.server = LocalHTTPServer().__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.addCleanup(self.retry_patcher.stop)
        self.addCleanup(self.env_patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def sync(self, prefix="/r", local_name="pkgs/test/linux-64", delete=False, tmp_sub="t1"):
        tmpdir = self.work / ("tmp-" + tmp_sub)
        tmpdir.mkdir(parents=True, exist_ok=True)
        local_dir = self.work / local_name
        ret = anaconda.sync_repo(
            self.server.base_url + prefix, local_dir, tmpdir, delete, False
        )
        return ret, local_dir


class TestSpecialFilenames(AnacondaSyncRepoTest):
    def test_url_encoded_on_wire_and_basename_preserved_locally(self):
        names = [
            "code-aster-17.3.16-py310* *_cpython_nompi_h76c0163_100.conda",
            "weird * (1)+#%测试-1.0-0.conda",
            "extra*charchter-1.0-0.conda",
        ]
        legacy_name = "legacy * pkg-2.0-0.tar.bz2"
        bodies = {n: ("BODY::" + n).encode("utf-8") for n in names + [legacy_name]}
        conda_meta = {n: pkg_meta(bodies[n], name="pkg" + str(i)) for i, n in enumerate(names)}
        legacy_meta = {legacy_name: pkg_meta(bodies[legacy_name], name="legacypkg")}
        rep_bytes = repodata_json(conda_meta, legacy_meta)
        register_repo(
            self.server, "/r", rep_bytes, bodies,
            bz2_body=b"NEW-BZ2", zst=b"NEW-ZST", current=b'{"current": 1}',
        )

        ret, local_dir = self.sync()
        self.assertEqual(ret, sum(len(b) for b in bodies.values()))
        for fname, body in bodies.items():
            local_file = local_dir / fname
            self.assertTrue(local_file.is_file(), "missing local file {}".format(fname))
            self.assertEqual(local_file.name, fname)
            self.assertEqual(local_file.read_bytes(), body)
            encoded_req = "/r/" + quote(fname, safe="")
            self.assertIn(encoded_req, self.server.state.raw_requests)
            self.assertNotIn("/r/" + fname, self.server.state.raw_requests)
        self.assertEqual((local_dir / "repodata.json").read_bytes(), rep_bytes)
        self.assertEqual((local_dir / "repodata.json.bz2").read_bytes(), b"NEW-BZ2")
        self.assertEqual((local_dir / "repodata.json.zst").read_bytes(), b"NEW-ZST")
        self.assertEqual(json.loads((local_dir / "current_repodata.json").read_text()), {"current": 1})
        clean_leftovers(self, local_dir)

    def test_unsafe_filenames_rejected_without_side_effects(self):
        bad_names = [
            "../evil.conda", "..\\evil.conda", "sub/dir.conda", "sub\\dir.conda",
            "/abs-evil-test.conda", "..", ".", "", ".downloading.x.conda",
            "bad\x00name.conda", "bad\nname.conda",
        ]
        for idx, bad in enumerate(bad_names):
            with self.subTest(filename=bad):
                local_name = "unsafe/{}".format(idx)
                local_dir = self.work / local_name
                seed_old_local(local_dir)
                meta = {bad: pkg_meta(b"payload")}
                rep_bytes = json.dumps({"packages.conda": meta}).encode("utf-8") if "\x00" in bad else repodata_json(meta, {})
                self.server.state.set("/bad/repodata.json", (200, rep_bytes))
                self.server.state.set("/bad/repodata.json.bz2", (200, b"bz2"))
                tmpdir = self.work / ("tmp-unsafe-{}".format(idx))
                tmpdir.mkdir()
                with self.assertRaises(RuntimeError):
                    anaconda.sync_repo(
                        self.server.base_url + "/bad", local_dir, tmpdir, True, False
                    )
                self.assertFalse((self.work / "unsafe" / "evil.conda").exists())
                self.assertFalse((local_dir.parent / "evil.conda").exists())
                self.assertFalse(Path("/abs-evil-test.conda").exists())
                self.assertEqual((local_dir / "repodata.json").read_bytes(), b'{"old": "repodata"}')
                pkg_hits = sum(
                    v for k, v in self.server.state.hits.items()
                    if k.startswith("/bad/") and not k.endswith((".json", ".bz2"))
                )
                self.assertEqual(pkg_hits, 0)
                clean_leftovers(self, local_dir)

    def test_unsafe_keys_omitted_from_index_and_bz2_while_clean_packages_sync(self):
        good_name = "clean-good-1.0-0.conda"
        good_body = b"good-clean-package-body"
        unsafe_names = [r"win-64\assimp-3.0.1270-0.tar.bz2", "../evil.conda", r"win-64\sub.tar.bz2"]
        meta = {good_name: pkg_meta(good_body, "goodpkg")}
        for n in unsafe_names:
            meta[n] = pkg_meta(b"never", "badpkg")
        rep_bytes = repodata_json(meta, {})
        register_repo(self.server, "/mix", rep_bytes, {good_name: good_body}, zst=b"ZST-TRAP")
        local_dir = self.work / "mix-local"
        seed_old_local(local_dir)
        (local_dir / r"win-64\stale.tar.bz2").write_bytes(b"stale-local-backslash-junk")

        ret, _ = self.sync("/mix", str(local_dir.relative_to(self.work)), True, "mix1")
        self.assertEqual(ret, len(good_body))
        self.assertEqual((local_dir / good_name).read_bytes(), good_body)
        for n in unsafe_names:
            self.assertFalse((local_dir / n).exists())
            self.assertFalse((self.work / "mix-local" / n.split("/")[-1]).exists())
        self.assertFalse((self.work / "mix-local" / "evil.conda").exists())

        rd = json.loads((local_dir / "repodata.json").read_text())
        bz2_doc = json.loads(bz2.decompress((local_dir / "repodata.json.bz2").read_bytes()))
        self.assertEqual(rd, bz2_doc)
        expected_keys = {good_name}
        self.assertEqual(set(rd["packages.conda"].keys()), expected_keys)
        self.assertEqual(set(rd["packages"].keys()), set())
        self.assertFalse((local_dir / "repodata.json.zst").exists())
        self.assertFalse((local_dir / "current_repodata.json").exists())
        self.assertFalse((local_dir / r"win-64\stale.tar.bz2").exists())
        self.assertEqual(self.server.state.count("/mix/repodata.json.zst"), 0)
        self.assertEqual(self.server.state.count("/mix/current_repodata.json"), 0)
        clean_leftovers(self, local_dir)

    def test_unsafe_filename_propagates_to_main_exit_1(self):
        meta = {"../evil.conda": pkg_meta(b"payload")}
        register_repo(self.server, "/pkgs/main/linux-64", repodata_json(meta, {}), {})
        self.server.state.set("/pkgs/main/linux-64/repodata.json.bz2", (200, b"bz2"))
        with mock.patch.object(anaconda, "CONDA_REPO_BASE_URL", self.server.base_url), \
             mock.patch.object(anaconda, "CONDA_CLOUD_BASE_URL", self.server.base_url + "/cloud"), \
             mock.patch.object(anaconda, "CONDA_REPOS", ("main",)), \
             mock.patch.object(anaconda, "CONDA_ARCHES", ("linux-64",)), \
             mock.patch.object(anaconda, "CONDA_CLOUD_REPOS", ()), \
             mock.patch.object(anaconda, "sync_installer", lambda *a: None), \
             mock.patch.object(sys, "argv", ["anaconda.py", "--working-dir", str(self.work / "w")]):
            with self.assertRaises(SystemExit) as cm:
                anaconda.main()
        self.assertEqual(cm.exception.code, 1)


class TestEmptyAnd404(AnacondaSyncRepoTest):
    def test_404_and_empty_repodata_quiet_skip_keep_local(self):
        cases = [
            ("404", (404, b"not found")),
            ("literal-empty", (200, b"{}")),
            ("empty-packages", (200, b'{"info": {}, "packages": {}, "packages.conda": {}}')),
        ]
        for idx, (label, resp) in enumerate(cases):
            with self.subTest(case=label):
                prefix = "/skip{}".format(idx)
                local_dir = self.work / ("skip-local-{}".format(idx))
                old = seed_old_local(local_dir)
                fresh_local = self.work / ("skip-fresh-{}".format(idx))
                self.server.state.set(prefix + "/repodata.json", resp)

                ret1, _ = self.sync(prefix, str(local_dir.relative_to(self.work)), True, "a{}".format(idx))
                ret2, _ = self.sync(prefix, str(fresh_local.relative_to(self.work)), True, "b{}".format(idx))
                self.assertEqual(ret1, 0)
                self.assertEqual(ret2, 0)
                assert_old_metadata_intact(self, local_dir, old)
                self.assertTrue((local_dir / "old-keep-1.0-0.conda").is_file())
                self.assertFalse(fresh_local.exists() and any(fresh_local.iterdir()))
                self.assertEqual(self.server.state.count(prefix + "/repodata.json"), 2)
                other_hits = {
                    k: self.server.state.count(prefix + k)
                    for k in ("/repodata.json.bz2", "/repodata.json.zst", "/current_repodata.json")
                }
                self.assertEqual(other_hits, {k: 0 for k in other_hits})

    def test_non_dict_repodata_fails_not_treated_as_empty(self):
        local_dir = self.work / "pkgs/test/linux-64"
        old = seed_old_local(local_dir)
        for idx, body in enumerate([b"[]", b"null", b'"html error"', b"not json"]):
            prefix = "/badjson{}".format(idx)
            self.server.state.set(prefix + "/repodata.json", (200, body))
            with self.assertRaises((ValueError, json.JSONDecodeError)):
                self.sync(prefix, str(local_dir.relative_to(self.work)), False, "bj{}".format(idx))
            assert_old_metadata_intact(self, local_dir, old)


class TestMetadataFailures(AnacondaSyncRepoTest):
    def test_curl_default_timeout_and_low_speed_flags(self):
        created = {}

        def fake_run(cmd, **kwargs):
            dst = Path(cmd[cmd.index("-o") + 1])
            dst.write_bytes(b"abc")
            created["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="\n200", stderr="")

        dst = self.work / "flag-test.bin"
        with mock.patch.object(anaconda.sp, "run", side_effect=fake_run):
            err = anaconda.curl_download("http://127.0.0.1/pkg.conda", dst, size=3)
        self.assertIsNone(err)
        self.assertEqual(dst.read_bytes(), b"abc")
        cmd = created["cmd"]
        self.assertEqual(cmd[cmd.index("--connect-timeout") + 1], "30")
        self.assertEqual(cmd[cmd.index("--max-time") + 1], "3600")
        self.assertEqual(cmd[cmd.index("--speed-time") + 1], "15")
        self.assertEqual(cmd[cmd.index("--speed-limit") + 1], "5000")
        self.assertIn("--fail", cmd)
        self.assertIn("--remote-time", cmd)
        self.assertEqual(cmd[cmd.index("--retry-max-time") + 1], "120")

    def test_repodata_500_fails_and_keeps_old_index(self):
        local_dir = self.work / "pkgs/test/linux-64"
        old = seed_old_local(local_dir)
        self.server.state.set("/e500/repodata.json", (500, b"internal server error"))
        with self.assertRaises(anaconda.CurlDownloadError) as cm:
            self.sync("/e500", str(local_dir.relative_to(self.work)), False, "e500")
        self.assertEqual(cm.exception.http_code, 500)
        self.assertFalse(cm.exception.is_not_found)
        assert_old_metadata_intact(self, local_dir, old)

    def test_repodata_timeout_fails_even_after_200_headers(self):
        local_dir = self.work / "pkgs/test/linux-64"
        old = seed_old_local(local_dir)

        def slow(handler, head_only):
            handler.send_response(200)
            handler.send_header("Content-Length", "1000000")
            handler.send_header("Connection", "close")
            handler.end_headers()
            try:
                handler.wfile.write(b"{" + b" " * 100)
                handler.wfile.flush()
                time.sleep(4)
            except (BrokenPipeError, ConnectionResetError):
                pass

        self.server.state.set("/slow/repodata.json", slow)
        with mock.patch.object(anaconda, "CURL_MAX_TIME", 1), \
             mock.patch.object(anaconda, "CURL_CONNECT_TIMEOUT", 2):
            with self.assertRaises(anaconda.CurlDownloadError) as cm:
                self.sync("/slow", str(local_dir.relative_to(self.work)), False, "slow")
        self.assertNotEqual(cm.exception.returncode, 0)
        self.assertIn(cm.exception.returncode, (28, 22, 18))
        self.assertFalse(cm.exception.is_not_found)
        assert_old_metadata_intact(self, local_dir, old)

    def test_bz2_failure_keeps_old_index(self):
        local_dir = self.work / "pkgs/test/linux-64"
        old = seed_old_local(local_dir)
        content = b"pkg-content"
        meta = {"a-1.0-0.conda": pkg_meta(content)}
        rep_bytes = repodata_json(meta, {})
        self.server.state.set("/bz2fail/repodata.json", (200, rep_bytes))
        self.server.state.set("/bz2fail/repodata.json.bz2", (500, b"boom"))
        with self.assertRaises(anaconda.CurlDownloadError):
            self.sync("/bz2fail", str(local_dir.relative_to(self.work)), False, "bz2")
        assert_old_metadata_intact(self, local_dir, old)


class TestPackageFailuresAndHash(AnacondaSyncRepoTest):
    def test_failed_packages_never_publish_index_and_recover_cleanly(self):
        local_dir = self.work / "pkgs/test/linux-64"
        old_meta_snapshot = seed_old_local(local_dir)
        stale_old_content = b"OLD-STALE-CONTENT-123"
        (local_dir / "stale-keep.conda").write_bytes(stale_old_content)
        (local_dir / "unreferenced-9.9-0.conda").write_bytes(b"extra-old")

        good_content = b"good-package-bytes"
        stale_new_content = b"NEW-STALE-CONTENT-4567"
        badhash_content = b"bad-hash-body"
        meta = {
            "new-good-1.0-0.conda": pkg_meta(good_content, "goodpkg"),
            "stale-keep.conda": pkg_meta(stale_new_content, "stalepkg"),
            "bad-hash-1.0-0.conda": pkg_meta(b"EXPECTED-HASH-CONTENT", "badhash"),
            "bad-md5-1.0-0.conda": pkg_meta(b"EXPECTED-MD5-CONTENT", "badmd5", sha256=False, md5=True),
        }
        rep_bytes = repodata_json(meta, {})
        pkg_bodies = {
            "new-good-1.0-0.conda": good_content,
            "bad-hash-1.0-0.conda": badhash_content,
            "bad-md5-1.0-0.conda": b"WRONG-MD5-CONTENT",
        }
        register_repo(self.server, "/pf", rep_bytes, pkg_bodies)
        self.server.state.set("/pf/stale-keep.conda", (500, b"pkg 500"))

        with self.assertRaises(RuntimeError) as cm:
            self.sync("/pf", str(local_dir.relative_to(self.work)), True, "pf1")
        self.assertIn("Refusing to publish repodata", str(cm.exception))
        assert_old_metadata_intact(self, local_dir, old_meta_snapshot)
        self.assertEqual((local_dir / "stale-keep.conda").read_bytes(), stale_old_content)
        self.assertTrue((local_dir / "unreferenced-9.9-0.conda").is_file())
        self.assertTrue((local_dir / "old-keep-1.0-0.conda").is_file())
        self.assertEqual((local_dir / "new-good-1.0-0.conda").read_bytes(), good_content)
        self.assertFalse((local_dir / "bad-hash-1.0-0.conda").exists())
        self.assertFalse((local_dir / "bad-md5-1.0-0.conda").exists())
        clean_leftovers(self, local_dir)
        for fname in ("stale-keep.conda", "bad-hash-1.0-0.conda", "bad-md5-1.0-0.conda"):
            self.assertEqual(self.server.state.count("/pf/" + fname), 3, fname)

        # Now upstream recovers: only previously failed packages need fetching
        self.server.state.set("/pf/stale-keep.conda", (200, stale_new_content))
        self.server.state.set(
            "/pf/" + quote("bad-hash-1.0-0.conda", safe=""),
            (200, b"EXPECTED-HASH-CONTENT"),
        )
        self.server.state.set(
            "/pf/" + quote("bad-md5-1.0-0.conda", safe=""),
            (200, b"EXPECTED-MD5-CONTENT"),
        )
        before_good_hits = self.server.state.count("/pf/" + quote("new-good-1.0-0.conda", safe=""))
        ret, _ = self.sync("/pf", str(local_dir.relative_to(self.work)), True, "pf2")
        self.assertEqual(ret, sum(len(v) for v in [good_content, stale_new_content, b"EXPECTED-HASH-CONTENT", b"EXPECTED-MD5-CONTENT"]))
        self.assertEqual(
            self.server.state.count("/pf/" + quote("new-good-1.0-0.conda", safe="")),
            before_good_hits,
            "already verified package should be reused",
        )
        self.assertEqual((local_dir / "repodata.json").read_bytes(), rep_bytes)
        self.assertEqual((local_dir / "stale-keep.conda").read_bytes(), stale_new_content)
        self.assertEqual((local_dir / "bad-hash-1.0-0.conda").read_bytes(), b"EXPECTED-HASH-CONTENT")
        self.assertEqual((local_dir / "bad-md5-1.0-0.conda").read_bytes(), b"EXPECTED-MD5-CONTENT")
        self.assertFalse((local_dir / "unreferenced-9.9-0.conda").exists())
        self.assertFalse((local_dir / "old-keep-1.0-0.conda").exists())
        clean_leftovers(self, local_dir)

    def test_size_mismatch_fails_even_with_valid_hash(self):
        local_dir = self.work / "pkgs/test/linux-64"
        old = seed_old_local(local_dir)
        body = b"tiny"
        meta = {"sz.conda": pkg_meta(body, size=999)}
        register_repo(self.server, "/sz", repodata_json(meta, {}), {"sz.conda": body})
        with self.assertRaises(RuntimeError):
            self.sync("/sz", str(local_dir.relative_to(self.work)), False, "sz")
        assert_old_metadata_intact(self, local_dir, old)
        self.assertFalse((local_dir / "sz.conda").exists())

    def test_excluded_packages_remain_intentionally_not_required(self):
        local_dir = self.work / "pkgs/test/linux-64"
        body = b"normal"
        meta = {
            "normal-1.0-0.conda": pkg_meta(body, "normalpkg"),
            "nightly-1.0-0.conda": pkg_meta(b"huge-nightly", "pytorch-nightly"),
        }
        rep_bytes = repodata_json(meta, {})
        register_repo(self.server, "/ex", rep_bytes, {"normal-1.0-0.conda": body})
        ret, _ = self.sync("/ex", str(local_dir.relative_to(self.work)), False, "ex")
        self.assertEqual(ret, len(body))
        self.assertEqual((local_dir / "repodata.json").read_bytes(), rep_bytes)
        self.assertFalse((local_dir / "nightly-1.0-0.conda").exists())
        self.assertEqual(self.server.state.count("/ex/nightly-1.0-0.conda"), 0)


class TestAtomicPublishAndOptionalNoise(AnacondaSyncRepoTest):
    def test_atomic_same_filesystem_replace_order_and_gz(self):
        body = b"atomic-pkg"
        meta = {"atomic-1.0-0.conda": pkg_meta(body)}
        rep_bytes = repodata_json(meta, {})
        current_bytes = json.dumps({"info": {"x": 1}, "packages": {"k" * 50: {"size": 1}}}).encode()
        register_repo(
            self.server, "/at", rep_bytes, {"atomic-1.0-0.conda": body},
            bz2_body=b"AT-BZ2", zst=b"AT-ZST", current=current_bytes,
        )
        local_dir = self.work / "pkgs/test/linux-64"
        real_replace = os.replace
        replacements = []

        def tracking_replace(src, dst):
            replacements.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with mock.patch.object(anaconda, "GEN_METADATA_JSON_GZIP_THRESHOLD", 32), \
             mock.patch("os.replace", side_effect=tracking_replace):
            self.sync("/at", str(local_dir.relative_to(self.work)), False, "at1")

        meta_names = {
            "repodata.json", "repodata.json.bz2", "repodata.json.gz",
            "repodata.json.zst", "current_repodata.json", "current_repodata.json.gz",
        }
        meta_dsts = [
            (src, dst) for src, dst in replacements
            if dst.parent == local_dir and dst.name in meta_names
        ]
        pkg_replaces = [
            (src, dst) for src, dst in replacements
            if dst == local_dir / "atomic-1.0-0.conda"
        ]
        self.assertEqual(len(pkg_replaces), 1)
        self.assertEqual(pkg_replaces[0][0], local_dir / ".downloading.atomic-1.0-0.conda")
        self.assertTrue(meta_dsts)
        for src, dst in meta_dsts:
            self.assertEqual(src.parent.parent, local_dir, "staging not inside local_dir")
            self.assertTrue(src.name.startswith("repodata") or src.name.startswith("current_repodata"))
            self.assertEqual(os.stat(dst).st_dev, os.stat(local_dir).st_dev)
        dst_order = [dst.name for _, dst in meta_dsts]
        self.assertEqual(dst_order[-1], "repodata.json", "repodata.json must go live last")
        self.assertLess(dst_order.index("repodata.json.bz2"), dst_order.index("repodata.json"))
        self.assertEqual(gzip.open(local_dir / "repodata.json.gz", "rb").read(), rep_bytes)
        self.assertEqual(gzip.open(local_dir / "current_repodata.json.gz", "rb").read(), current_bytes)
        self.assertEqual((local_dir / "repodata.json").read_bytes(), rep_bytes)

    def test_optional_404_quiet_and_stale_optional_removed(self):
        local_dir = self.work / "pkgs/test/linux-64"
        seed_old_local(local_dir)
        body = b"pkg"
        meta = {"opt-1.0-0.conda": pkg_meta(body)}
        rep_bytes = repodata_json(meta, {})
        register_repo(self.server, "/opt", rep_bytes, {"opt-1.0-0.conda": body}, zst=None, current=None)

        records = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = ListHandler(level=logging.DEBUG)
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        old_level = root_logger.level
        root_logger.setLevel(logging.DEBUG)
        try:
            self.sync("/opt", str(local_dir.relative_to(self.work)), False, "opt1")
        finally:
            root_logger.removeHandler(handler)
            root_logger.setLevel(old_level)

        self.assertFalse((local_dir / "repodata.json.zst").exists())
        self.assertFalse((local_dir / "current_repodata.json").exists())
        self.assertFalse((local_dir / "current_repodata.json.gz").exists())
        self.assertFalse((local_dir / "repodata.json.gz").exists())
        self.assertEqual((local_dir / "repodata.json").read_bytes(), rep_bytes)
        self.assertEqual(self.server.state.count("/opt/repodata.json.zst"), 1)
        self.assertEqual(self.server.state.count("/opt/current_repodata.json"), 1)

        optional_logs = [
            r for r in records
            if ".zst" in r.getMessage() or "current_repodata" in r.getMessage()
        ]
        for r in optional_logs:
            self.assertLessEqual(r.levelno, logging.DEBUG, "optional 404 logged above DEBUG: {}".format(r.getMessage()))
        all_text = "\n".join(r.getMessage() for r in records)
        self.assertNotIn("curl: (22)", all_text)
        self.assertNotIn("Traceback", all_text)


class TestMainSemantics(AnacondaSyncRepoTest):
    def _run_main(self, work):
        with mock.patch.object(anaconda, "CONDA_REPO_BASE_URL", self.server.base_url), \
             mock.patch.object(anaconda, "CONDA_CLOUD_BASE_URL", self.server.base_url + "/cloud"), \
             mock.patch.object(anaconda, "CONDA_REPOS", ("main",)), \
             mock.patch.object(anaconda, "CONDA_ARCHES", ("linux-64", "missing", "empty", "broken")), \
             mock.patch.object(anaconda, "CONDA_CLOUD_REPOS", ("conda-forge/noarch", "conda-forge/missing")), \
             mock.patch.object(anaconda, "sync_installer", lambda *a: None), \
             mock.patch.object(sys, "argv", ["anaconda.py", "--working-dir", str(work), "--delete"]):
            try:
                anaconda.main()
                return 0
            except SystemExit as e:
                return e.code

    def test_main_404_empty_ok_but_500_and_pkg_failure_fail_for_pkgs_and_cloud(self):
        body1 = b"main-ok"
        fname1 = "ok-1.0-0.conda"
        body2 = b"cloud-special"
        fname2 = "* special pkg-1.0-0.conda"
        register_repo(self.server, "/pkgs/main/linux-64", repodata_json({fname1: pkg_meta(body1)}, {}), {fname1: body1})
        register_repo(
            self.server, "/cloud/conda-forge/noarch",
            repodata_json({fname2: pkg_meta(body2)}, {}), {fname2: body2},
        )
        self.server.state.set("/pkgs/main/missing/repodata.json", (404, b"nf"))
        self.server.state.set("/pkgs/main/empty/repodata.json", (200, b"{}"))
        self.server.state.set("/cloud/conda-forge/missing/repodata.json", (404, b"nf"))

        # pkgs 500 must fail run even though 404/empty neighbors succeed
        self.server.state.set("/pkgs/main/broken/repodata.json", (500, b"boom"))
        w1 = self.work / "w1"
        self.assertEqual(self._run_main(w1), 1)
        self.assertTrue((w1 / "pkgs/main/linux-64/repodata.json").is_file())
        self.assertTrue((w1 / "cloud/conda-forge/noarch" / fname2).is_file())
        self.assertFalse((w1 / "pkgs/main/broken/repodata.json").exists())
        self.assertFalse((w1 / "pkgs/main/missing/repodata.json").exists())

        # turning pkgs broken into explicit 404 makes the run green again
        self.server.state.set("/pkgs/main/broken/repodata.json", (404, b"nf"))
        self.assertEqual(self._run_main(w1), 0)

        # cloud package failure on a fresh mirror dir fails run and publishes no index
        cloud_idx_before = (w1 / "cloud/conda-forge/noarch/repodata.json").read_bytes()
        self.server.state.set("/cloud/conda-forge/noarch/" + quote(fname2, safe=""), (500, b"gone"))
        w2 = self.work / "w2"
        self.assertEqual(self._run_main(w2), 1)
        self.assertFalse((w2 / "cloud/conda-forge/noarch/repodata.json").exists())
        self.assertEqual((w1 / "cloud/conda-forge/noarch/repodata.json").read_bytes(), cloud_idx_before)

    def test_cli_subprocess_end_to_end(self):
        base = self.server.base_url
        special = "code-aster-17.3.16-py310* *_cpython_nompi_h76c0163_100.conda"
        body = b"tiny-real-cli-pkg"
        meta = {special: pkg_meta(body, "code-aster")}
        rep_bytes = repodata_json(meta, {})

        for prefix in ("/pkgs/main/linux-64", "/cloud/conda-forge/linux-64"):
            register_repo(self.server, prefix, rep_bytes, {special: body})
        self.server.state.set("/pkgs/free/linux-aarch64/repodata.json", (200, b"{}"))
        for path in ("/archive", "/miniconda"):
            self.server.state.set(path, (200, b"<html><body><table></table></body></html>"))

        work = self.work / "cli-work"
        env = {
            k: v for k, v in os.environ.items()
            if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
        }
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "CONDA_REPO_URL": base,
            "CONDA_CLOUD_URL": base + "/cloud",
            "NO_PROXY": "*",
            "no_proxy": "*",
            "ANACONDA_CURL_RETRIES": "0",
        })
        script = str(REPO_ROOT / "anaconda.py")
        proc1 = subprocess.run(
            [sys.executable, "-B", script, "--working-dir", str(work), "--delete"],
            env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc1.returncode, 0, "stdout:\n{}\nstderr:\n{}".format(proc1.stdout[-2000:], proc1.stderr[-3000:]))
        self.assertTrue((work / "pkgs/main/linux-64" / special).is_file())
        self.assertEqual((work / "pkgs/main/linux-64" / special).read_bytes(), body)
        self.assertTrue((work / "cloud/conda-forge/linux-64" / special).is_file())
        self.assertFalse((work / "pkgs/free/linux-aarch64/repodata.json").exists())
        self.assertFalse((work / "pkgs/msys2/osx-arm64/repodata.json").exists())
        self.assertNotIn("curl: (22)", proc1.stderr)

        # Bounded confirmed package 404 is omitted from published indexes and exits 0
        extra = "missing-pkg-2.0-0.conda"
        meta2 = dict(meta)
        meta2[extra] = pkg_meta(b"never-served", "missing")
        rep2 = repodata_json(meta2, {})
        for prefix in ("/pkgs/main/linux-64", "/cloud/conda-forge/linux-64"):
            self.server.state.set(prefix + "/repodata.json", (200, rep2))
            self.server.state.set(prefix + "/" + quote(extra, safe=""), (404, b"missing pkg"))

        proc2 = subprocess.run(
            [sys.executable, "-B", script, "--working-dir", str(work), "--delete"],
            env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc2.returncode, 0, "stdout:\n{}\nstderr:\n{}".format(proc2.stdout[-2000:], proc2.stderr[-3000:]))
        self.assertIn("confirmed-bad upstream package", proc2.stderr)
        for sub in ("pkgs/main/linux-64", "cloud/conda-forge/linux-64"):
            d = work / sub
            pub = json.loads((d / "repodata.json").read_text())
            self.assertIn(special, pub["packages.conda"])
            self.assertNotIn(extra, pub["packages.conda"])
            self.assertFalse((d / extra).exists())
            self.assertTrue((d / special).is_file())
            self.assertEqual(json.loads(bz2.decompress((d / "repodata.json.bz2").read_bytes())), pub)
            self.assertFalse((d / "repodata.json.zst").exists())

        # Non-prunable 500 package failure still exits 1 and keeps previous index untouched
        idx_snap = {sub: (work / sub / "repodata.json").read_bytes() for sub in ("pkgs/main/linux-64", "cloud/conda-forge/linux-64")}
        for sub in idx_snap:
            self.server.state.set("/" + sub + "/" + quote(extra, safe=""), (500, b"server error"))
        proc3 = subprocess.run(
            [sys.executable, "-B", script, "--working-dir", str(work), "--delete"],
            env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc3.returncode, 1, "expected non-zero exit on 500, stderr:\n{}".format(proc3.stderr[-2000:]))
        for sub, old_idx in idx_snap.items():
            self.assertEqual((work / sub / "repodata.json").read_bytes(), old_idx)
        clean_leftovers(self, work / "pkgs/main/linux-64")
        clean_leftovers(self, work / "cloud/conda-forge/linux-64")


def sequence_route(items):
    counter = [0]

    def handler(h, head_only):
        idx = min(counter[0], len(items) - 1)
        counter[0] += 1
        item = items[idx]
        status, body = item[0], item[1]
        headers = item[2] if len(item) > 2 else {}
        h.send_response(status)
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Connection", "close")
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        if not head_only:
            h.wfile.write(body)

    handler.calls = lambda: counter[0]
    return handler


class TestBrokenUpstreamPruning(AnacondaSyncRepoTest):
    def assert_published_matches(self, local_dir, expected_doc):
        raw = (local_dir / "repodata.json").read_bytes()
        parsed = json.loads(raw)
        self.assertEqual(parsed, expected_doc)
        bz2_parsed = json.loads(bz2.decompress((local_dir / "repodata.json.bz2").read_bytes()))
        self.assertEqual(bz2_parsed, parsed)
        self.assertFalse((local_dir / "repodata.json.zst").exists())
        self.assertFalse((local_dir / "current_repodata.json").exists())
        self.assertFalse((local_dir / "current_repodata.json.gz").exists())

    def test_confirmed_mismatch_and_404_pruned_everywhere_with_warning(self):
        bodies = {
            "good-a-1.0-0.conda": b"good-A-content",
            "good-b-1.0-0.tar.bz2": b"good-B-content",
        }
        meta = {k: pkg_meta(v, "goodpkg") for k, v in bodies.items()}
        meta["hash-bad-1.0-0.conda"] = pkg_meta(b"expected-hash-body", "hashbad")
        meta["size-bad-1.0-0.tar.bz2"] = pkg_meta(b"x" * 500, "sizebad")
        meta["missing-404-1.0-0.conda"] = pkg_meta(b"never-exists", "missingpkg")

        raw_doc = repodata_json(meta, {})
        register_repo(self.server, "/badpkgs", raw_doc, bodies, zst=b"UNFILTERED-ZST", current=raw_doc)
        self.server.state.set("/badpkgs/hash-bad-1.0-0.conda", (200, b"WRONG-HASH-BYTES"))
        self.server.state.set("/badpkgs/size-bad-1.0-0.tar.bz2", (200, b"tiny"))
        self.server.state.set("/badpkgs/missing-404-1.0-0.conda", (404, b"nf"))

        local_dir = self.work / "bp1"
        seed_old_local(local_dir)
        tmpdir = self.work / "bp1-tmp"
        tmpdir.mkdir()
        with self.assertLogs(level="WARNING") as cm:
            ret = anaconda.sync_repo(self.server.base_url + "/badpkgs", local_dir, tmpdir, False, False)

        self.assertEqual(ret, sum(len(v) for v in bodies.values()))
        expected = json.loads(raw_doc)
        expected["packages.conda"] = {
            k: v for k, v in meta.items() if k in bodies
        }
        self.assert_published_matches(local_dir, expected)
        for bad in ("hash-bad-1.0-0.conda", "size-bad-1.0-0.tar.bz2", "missing-404-1.0-0.conda"):
            self.assertFalse((local_dir / bad).exists())
            self.assertEqual(self.server.state.count("/badpkgs/" + bad), 4, bad)
        for good in bodies:
            self.assertEqual((local_dir / good).read_bytes(), bodies[good])
            self.assertEqual(self.server.state.count("/badpkgs/" + good), 1, good)
        self.assertEqual(self.server.state.count("/badpkgs/repodata.json"), 2)
        self.assertEqual(self.server.state.count("/badpkgs/repodata.json.zst"), 0)
        warn_text = "\n".join(cm.output)
        self.assertIn("Omitting 3 confirmed-bad upstream package(s)", warn_text)
        for bad in ("hash-bad-1.0-0.conda", "size-bad-1.0-0.tar.bz2", "missing-404-1.0-0.conda"):
            self.assertIn(bad, warn_text)
        self.assertIn("Size mismatch", warn_text)
        clean_leftovers(self, local_dir)

        # main() also treats bounded confirmed pruning as success (exit 0)
        with mock.patch.object(anaconda, "CONDA_REPO_BASE_URL", self.server.base_url), \
             mock.patch.object(anaconda, "CONDA_CLOUD_BASE_URL", self.server.base_url), \
             mock.patch.object(anaconda, "CONDA_REPOS", ()), \
             mock.patch.object(anaconda, "CONDA_CLOUD_REPOS", ("badpkgs",)), \
             mock.patch.object(anaconda, "sync_installer", lambda *a: None), \
             mock.patch.object(sys, "argv", ["anaconda.py", "--working-dir", str(self.work / "main-ok")]):
            anaconda.main()

    def test_transient_404_recovers_on_pass1_or_refresh_without_pruning(self):
        good_body = b"eventual-good-content"
        meta = {"lagging-1.0-0.conda": pkg_meta(good_body, "laggingpkg")}
        rep_bytes = repodata_json(meta, {})

        # case A: 404 for first 2 requests, then 200 -> succeeds within pass 1, no refresh needed
        seq_a = sequence_route([(404, b"nf")] * 2 + [(200, good_body)])
        self.server.state.set("/lagA/repodata.json", (200, rep_bytes))
        self.server.state.set("/lagA/repodata.json.bz2", (200, b"ORIG-BZ2-A"))
        self.server.state.set("/lagA/repodata.json.zst", (200, b"ORIG-ZST-A"))
        self.server.state.set("/lagA/lagging-1.0-0.conda", seq_a)
        ret, local_a = self.sync("/lagA", "lagA-local", False, "lagA")
        self.assertEqual(ret, len(good_body))
        self.assertEqual((local_a / "lagging-1.0-0.conda").read_bytes(), good_body)
        self.assertEqual((local_a / "repodata.json").read_bytes(), rep_bytes)
        self.assertEqual((local_a / "repodata.json.bz2").read_bytes(), b"ORIG-BZ2-A")
        self.assertEqual((local_a / "repodata.json.zst").read_bytes(), b"ORIG-ZST-A")
        self.assertEqual(seq_a.calls(), 3)
        self.assertEqual(self.server.state.count("/lagA/repodata.json"), 1)

        # case B: 404 throughout pass 1, then 200 after refresh -> rescued, not pruned
        seq_b = sequence_route([(404, b"nf")] * 3 + [(200, good_body)])
        self.server.state.set("/lagB/repodata.json", (200, rep_bytes))
        self.server.state.set("/lagB/repodata.json.bz2", (200, b"ORIG-BZ2-B"))
        self.server.state.set("/lagB/lagging-1.0-0.conda", seq_b)
        with self.assertLogs(level="INFO") as cm:
            ret, local_b = self.sync("/lagB", "lagB-local", False, "lagB")
        self.assertEqual(ret, len(good_body))
        self.assertEqual((local_b / "lagging-1.0-0.conda").read_bytes(), good_body)
        rd_b = json.loads((local_b / "repodata.json").read_text())
        self.assertIn("lagging-1.0-0.conda", rd_b["packages.conda"])
        self.assertEqual(json.loads(bz2.decompress((local_b / "repodata.json.bz2").read_bytes())), rd_b)
        self.assertEqual(seq_b.calls(), 4)
        self.assertEqual(self.server.state.count("/lagB/repodata.json"), 2)
        self.assertNotIn("confirmed-bad", "\n".join(cm.output))

    def test_refresh_repairs_stale_hash_and_upstream_removal(self):
        good_body = b"correct-content-matching-v2"
        meta_bad = {"pkg-1.0-0.conda": pkg_meta(b"different-old-body", "p")}
        rep_v1 = repodata_json(meta_bad, {})
        meta_ok = {"pkg-1.0-0.conda": pkg_meta(good_body, "p")}
        rep_v2 = repodata_json(meta_ok, {})

        seq_rd = sequence_route([(200, rep_v1), (200, rep_v2)])
        self.server.state.set("/fixh/repodata.json", seq_rd)
        self.server.state.set("/fixh/repodata.json.bz2", (200, b"bz2-v1"))
        self.server.state.set("/fixh/pkg-1.0-0.conda", (200, good_body))
        ret, local_dir = self.sync("/fixh", "fixh-local", False, "fixh")
        self.assertEqual(ret, len(good_body))
        self.assertEqual((local_dir / "pkg-1.0-0.conda").read_bytes(), good_body)
        self.assert_published_matches(local_dir, json.loads(rep_v2))
        self.assertEqual(seq_rd.calls(), 2)

        # Upstream removes broken entry on refresh
        gone_meta = {
            "keep-1.0-0.conda": pkg_meta(good_body, "keeppkg"),
            "gone-1.0-0.conda": pkg_meta(b"gone", "gonepkg"),
        }
        v1 = repodata_json(gone_meta, {})
        v2 = repodata_json({"keep-1.0-0.conda": gone_meta["keep-1.0-0.conda"]}, {})
        seq2 = sequence_route([(200, v1), (200, v2)])
        self.server.state.set("/fixr/repodata.json", seq2)
        self.server.state.set("/fixr/repodata.json.bz2", (200, b"bz2-r1"))
        self.server.state.set("/fixr/keep-1.0-0.conda", (200, good_body))
        self.server.state.set("/fixr/gone-1.0-0.conda", (404, b"nf"))
        ret, local_r = self.sync("/fixr", "fixr-local", False, "fixr")
        self.assertEqual(ret, len(good_body))
        self.assert_published_matches(local_r, json.loads(v2))
        self.assertFalse((local_r / "gone-1.0-0.conda").exists())
        self.assertEqual(self.server.state.count("/fixr/gone-1.0-0.conda"), 3)

    def test_prune_cap_boundary_and_exceeded_keep_old_index(self):
        ok_body = b"ok-pkg"
        meta = {"ok-1.0-0.conda": pkg_meta(ok_body, "okpkg")}
        for i in range(3):
            meta["bad{}-1.0-0.conda".format(i)] = pkg_meta("expect-{}".format(i).encode(), "bad")
        raw_doc = repodata_json(meta, {})
        register_repo(self.server, "/cap", raw_doc, {"ok-1.0-0.conda": ok_body})
        for i in range(3):
            self.server.state.set("/cap/bad{}-1.0-0.conda".format(i), (200, b"wrong"))

        with mock.patch.object(anaconda, "MAX_OMITTED_BROKEN_PACKAGES", 2):
            local_dir = self.work / "cap-fail"
            old = seed_old_local(local_dir)
            with self.assertRaises(RuntimeError):
                self.sync("/cap", str(local_dir.relative_to(self.work)), True, "capf")
            assert_old_metadata_intact(self, local_dir, old)
            self.assertTrue((local_dir / "ok-1.0-0.conda").is_file())
            for i in range(3):
                self.assertFalse((local_dir / "bad{}-1.0-0.conda".format(i)).exists())
            clean_leftovers(self, local_dir)

        with mock.patch.object(anaconda, "MAX_OMITTED_BROKEN_PACKAGES", 3):
            ret, local_ok = self.sync("/cap", "cap-ok", True, "capo")
            self.assertEqual(ret, len(ok_body))
            expected = json.loads(raw_doc)
            expected["packages.conda"] = {"ok-1.0-0.conda": meta["ok-1.0-0.conda"]}
            self.assert_published_matches(local_ok, expected)

    def test_package_500_and_timeout_never_pruned(self):
        ok_body = b"ok-content"
        meta = {
            "ok-1.0-0.conda": pkg_meta(ok_body, "okpkg"),
            "e500-1.0-0.conda": pkg_meta(b"server500", "e500pkg"),
        }
        register_repo(self.server, "/p500", repodata_json(meta, {}), {"ok-1.0-0.conda": ok_body})
        self.server.state.set("/p500/e500-1.0-0.conda", (500, b"boom"))

        local_dir = self.work / "p500-local"
        old = seed_old_local(local_dir)
        with self.assertRaises(RuntimeError) as cm:
            self.sync("/p500", str(local_dir.relative_to(self.work)), True, "p500")
        self.assertIn("5xx/timeout/network", str(cm.exception))
        assert_old_metadata_intact(self, local_dir, old)
        self.assertEqual(self.server.state.count("/p500/repodata.json"), 1)
        self.assertEqual(self.server.state.count("/p500/e500-1.0-0.conda"), 3)

        def trickle(handler, head_only):
            handler.send_response(200)
            handler.send_header("Content-Length", "5000000")
            handler.send_header("Connection", "close")
            handler.end_headers()
            try:
                handler.wfile.write(b"tiny")
                handler.wfile.flush()
                time.sleep(4)
            except (BrokenPipeError, ConnectionResetError):
                pass

        meta2 = {
            "ok-1.0-0.conda": pkg_meta(ok_body, "okpkg"),
            "slow-1.0-0.conda": pkg_meta(b"slow-body", "slowpkg"),
        }
        register_repo(self.server, "/pslow", repodata_json(meta2, {}), {"ok-1.0-0.conda": ok_body})
        self.server.state.set("/pslow/slow-1.0-0.conda", trickle)
        local_dir2 = self.work / "pslow-local"
        old2 = seed_old_local(local_dir2)
        with mock.patch.object(anaconda, "CURL_MAX_TIME", 1):
            with self.assertRaises(RuntimeError) as cm2:
                self.sync("/pslow", str(local_dir2.relative_to(self.work)), False, "pslow")
        self.assertIn("5xx/timeout/network", str(cm2.exception))
        assert_old_metadata_intact(self, local_dir2, old2)
        self.assertFalse((local_dir2 / "slow-1.0-0.conda").exists())
        clean_leftovers(self, local_dir)
        clean_leftovers(self, local_dir2)

    def test_refresh_repodata_http_error_blocks_pruning(self):
        ok_body = b"ok"
        meta = {
            "ok-1.0-0.conda": pkg_meta(ok_body, "okpkg"),
            "bad-1.0-0.conda": pkg_meta(b"expect", "badpkg"),
        }
        raw_doc = repodata_json(meta, {})
        seq = sequence_route([(200, raw_doc), (500, b"refresh 500")])
        self.server.state.set("/rfail/repodata.json", seq)
        self.server.state.set("/rfail/repodata.json.bz2", (200, b"bz2"))
        self.server.state.set("/rfail/ok-1.0-0.conda", (200, ok_body))
        self.server.state.set("/rfail/bad-1.0-0.conda", (200, b"wrong"))

        local_dir = self.work / "rfail-local"
        old = seed_old_local(local_dir)
        with self.assertRaises(anaconda.CurlDownloadError):
            self.sync("/rfail", str(local_dir.relative_to(self.work)), False, "rfail")
        assert_old_metadata_intact(self, local_dir, old)
        self.assertFalse((local_dir / "bad-1.0-0.conda").exists())
        clean_leftovers(self, local_dir)


if __name__ == "__main__":
    unittest.main(verbosity=2)
