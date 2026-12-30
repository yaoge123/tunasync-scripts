#!/usr/bin/env python3
import hashlib
import http.server
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ELPA_SCRIPT = os.path.join(REPO_ROOT, "elpa.sh")

REAL_ARCHIVE_CONTENTS = (
    b"(1 (org              . [(20210929) ( ) \"Outline-based notes management and organizer\" tar])\n"
    b"   (org-plus-contrib . [(20210929) ( ) \"Outline-based notes management and organizer\" tar]))\n\n"
)

EXPECTED_RSYNC = [
    ("rsync://elpa.gnu.org/elpa/", "gnu"),
    ("rsync://elpa.nongnu.org/nongnu/", "nongnu"),
    ("rsync://melpa.org/packages/", "melpa"),
    ("rsync://stable.melpa.org/packages-stable/", "stable-melpa"),
    ("rsync://elpa.gnu.org/elpa-devel/", "gnu-devel"),
    ("rsync://elpa.nongnu.org/nongnu-devel/", "nongnu-devel"),
]
EXPECTED_RSYNC_OPTS = [
    "-aHvh", "--no-o", "--no-g", "--stats", "--exclude", ".~tmp~/",
    "--delete", "--delete-excluded", "--delete-after", "--delay-updates",
    "--safe-links", "--timeout=120", "--contimeout=120",
]

OFFICIAL_HTML = (
    b"<!DOCTYPE html><html><head><title>Org mode for Emacs</title></head>"
    b"<body><h1>Org mode</h1><a href='/elpa/'>ELPA</a></body></html>\n"
)

FAKE_RSYNC = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["RSYNC_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("FAKE_RSYNC_EXIT", "0")))
"""

CURL_WRAPPER = """#!/usr/bin/env python3
import json, os, subprocess, sys
with open(os.environ["CURL_URL_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
base = os.environ["MOCK_BASE"]
args = [a.replace("https://orgmode.org/elpa", base, 1) if a.startswith("https://orgmode.org/elpa") else a for a in sys.argv[1:]]
sys.exit(subprocess.call([os.environ["REAL_CURL"]] + args))
"""


def make_tar(name, version):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        payload = f";;; {name}.el --- mock {version}\n".encode("utf-8")
        info = tarfile.TarInfo(f"{name}-{version}/{name}.el")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def make_index(entries):
    lines = ["(1"]
    for name, version, kind in entries:
        ver_parts = " ".join(version.split("."))
        lines.append(f'   ({name} . [({ver_parts}) ( ) "Mock package" {kind}])')
    if len(lines) == 1:
        return b"(1)\n"
    lines[-1] = lines[-1] + ")"
    return ("\n".join(lines) + "\n").encode("utf-8")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def snapshot_tree(root):
    snap = {}
    if not os.path.lexists(root):
        return snap
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            st = os.lstat(full)
            mode = stat.S_IMODE(st.st_mode)
            mt = st.st_mtime_ns
            if stat.S_ISLNK(st.st_mode):
                snap[rel] = ("symlink", os.readlink(full), mode, mt)
            elif stat.S_ISDIR(st.st_mode):
                snap[rel] = ("dir", mode)
            elif stat.S_ISREG(st.st_mode):
                with open(full, "rb") as fh:
                    digest = sha256_bytes(fh.read())
                snap[rel] = ("file", st.st_size, digest, mode, mt)
            else:
                snap[rel] = ("other", mode, mt)
    return snap


class MockHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr):
        super().__init__(addr, MockHandler)
        self.lock = threading.Lock()
        self.requests = []
        self.bytes_by_path = {}
        self.routes = {}

    def route(self, path):
        clean = path.split("?", 1)[0]
        if clean in self.routes:
            val = self.routes[clean]
            if callable(val):
                return val(path)
            if len(val) == 2:
                return val[0], val[1], {}
            return val
        if clean.startswith("/elpa/"):
            fname = clean[len("/elpa/"):]
            if "/" not in fname and fname in self.files:
                return 200, self.files[fname], {}
            return 404, b"not found\n", {}
        return 403, OFFICIAL_HTML, {}


class MockHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        srv = self.server
        with srv.lock:
            srv.requests.append(self.path)
        status, body, headers = srv.route(self.path)
        skip_body = headers.get("X-Mock-Skip-Body") == "1"
        try:
            self.send_response(status)
            for key, val in headers.items():
                if key != "X-Mock-Skip-Body":
                    self.send_header(key, val)
            if "Content-Length" not in headers:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if skip_body:
                return
            sent = 0
            view = memoryview(body)
            while sent < len(view):
                chunk = view[sent:sent + 65536]
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
                with srv.lock:
                    srv.bytes_by_path[self.path] = srv.bytes_by_path.get(self.path, 0) + len(chunk)
                sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, *args):
        pass


class ElpaOrgSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = MockHTTPServer(("127.0.0.1", 0))
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.srv.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/elpa"
        cls.real_curl = shutil.which("curl")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self.srv.routes = {}
        self.srv.files = {}
        with self.srv.lock:
            self.srv.requests.clear()
            self.srv.bytes_by_path.clear()
        self.tmp = tempfile.TemporaryDirectory(prefix="elpa-org-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.work_dir = os.path.join(self.root, "work")
        os.makedirs(self.work_dir)
        for _, repo in EXPECTED_RSYNC:
            os.makedirs(os.path.join(self.work_dir, repo), exist_ok=True)
        self.org_dir = os.path.join(self.work_dir, "org")
        os.makedirs(self.org_dir, exist_ok=True)
        self.cwd_dir = os.path.join(self.root, "cwd")
        os.makedirs(self.cwd_dir)
        self.fake_bin = os.path.join(self.root, "fake-bin")
        os.makedirs(self.fake_bin)
        self._write_exe(os.path.join(self.fake_bin, "rsync"), FAKE_RSYNC)
        self.rsync_log = os.path.join(self.root, "rsync.log")
        self.curl_url_log = os.path.join(self.root, "curl-url.log")

    def _write_exe(self, path, content):
        with open(path, "w") as fh:
            fh.write(content)
        os.chmod(path, 0o755)

    def reset_server_log(self):
        with self.srv.lock:
            self.srv.requests.clear()
            self.srv.bytes_by_path.clear()

    def set_default_files(self, sigs=False, extra_index=REAL_ARCHIVE_CONTENTS):
        self.srv.routes = {}
        self.srv.routes["/elpa/archive-contents"] = (200, extra_index, {"Content-Type": "application/octet-stream"})
        self.srv.files = {
            "org-20210929.tar": make_tar("org", "20210929"),
            "org-plus-contrib-20210929.tar": make_tar("org-plus-contrib", "20210929"),
        }
        if sigs:
            self.srv.files["archive-contents.sig"] = b"\x89\x5f\x04\x00binary-sig-ac\n"
            self.srv.files["org-20210929.tar.sig"] = b"\x89\x5f\x04\x00binary-sig-org\n"
            self.srv.files["org-plus-contrib-20210929.tar.sig"] = b"\x89\x5f\x04\x00binary-sig-opc\n"
        return self.srv.files

    def run_elpa(self, upstream=None, use_default_upstream=False, extra_env=None):
        env = os.environ.copy()
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy", "ORG_ELPA_UPSTREAM", "ORG_ELPA_MAX_TAR_BYTES", "USE_IPV6"):
            env.pop(key, None)
        env["TUNASYNC_WORKING_DIR"] = self.work_dir
        env["RSYNC_LOG"] = self.rsync_log
        env["PATH"] = self.fake_bin + os.pathsep + env["PATH"]

        if use_default_upstream:
            self._write_exe(os.path.join(self.fake_bin, "curl"), CURL_WRAPPER)
            env["CURL_URL_LOG"] = self.curl_url_log
            env["MOCK_BASE"] = self.base_url
            env["REAL_CURL"] = self.real_curl
        elif upstream is not None:
            env["ORG_ELPA_UPSTREAM"] = upstream

        if extra_env:
            env.update(extra_env)

        proc = subprocess.run(
            ["bash", ELPA_SCRIPT],
            cwd=self.cwd_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        rsync_calls = []
        if os.path.exists(self.rsync_log):
            with open(self.rsync_log) as fh:
                rsync_calls = [json.loads(line) for line in fh if line.strip()]
            os.unlink(self.rsync_log)
        return proc, rsync_calls

    def assert_rsync_unchanged(self, rsync_calls):
        self.assertEqual(len(rsync_calls), len(EXPECTED_RSYNC), rsync_calls)
        for call, (upstream, repo) in zip(rsync_calls, EXPECTED_RSYNC):
            self.assertEqual(call, EXPECTED_RSYNC_OPTS + [upstream, os.path.join(self.work_dir, repo)])

    def assert_no_temp_left(self):
        for name in os.listdir(self.org_dir):
            self.assertFalse(name.startswith(".~org-"), f"leftover temp entry: {name}")

    def assert_failure_untouched(self, proc, rsync_calls, before_work, before_cwd, before_parent_sentinel):
        self.assertNotEqual(proc.returncode, 0, f"expected failure but exit 0: {proc.stdout}\n{proc.stderr}")
        self.assert_rsync_unchanged(rsync_calls)
        self.assertEqual(snapshot_tree(self.work_dir), before_work, "work_dir changed on failed sync")
        self.assertEqual(snapshot_tree(self.cwd_dir), before_cwd, "cwd changed on failed sync")
        self.assert_no_temp_left()
        sentinel_path, sentinel_hash = before_parent_sentinel
        with open(sentinel_path, "rb") as fh:
            self.assertEqual(sha256_bytes(fh.read()), sentinel_hash, "outside sentinel file modified")

    def seed_old_dest_and_snapshots(self):
        outside_sentinel = os.path.join(self.root, "outside-sentinel.txt")
        with open(outside_sentinel, "wb") as fh:
            fh.write(b"do-not-touch-outside")
        outside_hash = sha256_bytes(b"do-not-touch-outside")

        old_index = make_index([("org", "20200101", "tar"), ("org-oldpkg", "0.9", "tar")])
        with open(os.path.join(self.org_dir, "archive-contents"), "wb") as fh:
            fh.write(old_index)
        with open(os.path.join(self.org_dir, "org-20200101.tar"), "wb") as fh:
            fh.write(make_tar("org", "20200101"))
        with open(os.path.join(self.org_dir, "org-oldpkg-0.9.tar"), "wb") as fh:
            fh.write(make_tar("org-oldpkg", "0.9"))

        snap_work = snapshot_tree(self.work_dir)
        snap_cwd = snapshot_tree(self.cwd_dir)
        return (outside_sentinel, outside_hash), (snap_work, snap_cwd)

    def test_01_two_packages_normal_with_signatures(self):
        files = self.set_default_files(sigs=True)
        old_index = make_index([("org", "20200101", "tar"), ("org-oldpkg", "0.9", "tar")])
        with open(os.path.join(self.org_dir, "archive-contents"), "wb") as fh:
            fh.write(old_index)
        for stale in ("org-20200101.tar", "org-20200101.tar.sig", "org-oldpkg-0.9.tar", "org-oldpkg-0.9.tar.sig"):
            with open(os.path.join(self.org_dir, stale), "wb") as fh:
                fh.write(b"old")

        outside_target = os.path.join(self.root, "keep-target.bin")
        with open(outside_target, "wb") as fh:
            fh.write(b"outside-target")
        os.symlink(outside_target, os.path.join(self.org_dir, "org-plus-contrib-20190101.tar"))
        # Symlink at current target path must be replaced itself, never written through.
        os.symlink(outside_target, os.path.join(self.org_dir, "org-20210929.tar"))

        for keep in ("keep-unrelated-1.0.tar", "index.html", "manual.html", "notes.txt"):
            with open(os.path.join(self.org_dir, keep), "wb") as fh:
                fh.write(b"keep-me")
        subdir = os.path.join(self.org_dir, "subdir")
        os.makedirs(subdir)
        with open(os.path.join(subdir, "org-20200101.tar"), "wb") as fh:
            fh.write(b"nested-keep")

        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_rsync_unchanged(rsync_calls)
        self.assert_no_temp_left()

        with open(os.path.join(self.org_dir, "archive-contents"), "rb") as fh:
            self.assertEqual(fh.read(), REAL_ARCHIVE_CONTENTS)
        for fname, content in files.items():
            path = os.path.join(self.org_dir, fname)
            st = os.lstat(path)
            self.assertTrue(stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode), fname)
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o644)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), content, fname)

        for stale in ("org-20200101.tar", "org-20200101.tar.sig", "org-oldpkg-0.9.tar", "org-oldpkg-0.9.tar.sig", "org-plus-contrib-20190101.tar"):
            self.assertFalse(os.path.lexists(os.path.join(self.org_dir, stale)), f"stale not removed: {stale}")
        for keep in ("keep-unrelated-1.0.tar", "index.html", "manual.html", "notes.txt"):
            self.assertTrue(os.path.isfile(os.path.join(self.org_dir, keep)), f"unmanaged file deleted: {keep}")
        self.assertTrue(os.path.isfile(os.path.join(subdir, "org-20200101.tar")))
        with open(outside_target, "rb") as fh:
            self.assertEqual(fh.read(), b"outside-target")

        requested = set(self.srv.requests)
        expected_req = {
            "/elpa/archive-contents", "/elpa/archive-contents.sig",
            "/elpa/org-20210929.tar", "/elpa/org-20210929.tar.sig",
            "/elpa/org-plus-contrib-20210929.tar", "/elpa/org-plus-contrib-20210929.tar.sig",
        }
        self.assertEqual(requested, expected_req, self.srv.requests)
        self.assertNotIn("/elpa/", requested)
        self.assertNotIn("/", requested)

    def test_02_two_packages_sigs_404_and_stale_sig_removed(self):
        files = self.set_default_files(sigs=False)
        with open(os.path.join(self.org_dir, "archive-contents.sig"), "wb") as fh:
            fh.write(b"stale-ac-sig")
        with open(os.path.join(self.org_dir, "org-20210929.tar.sig"), "wb") as fh:
            fh.write(b"stale-tar-sig")

        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_rsync_unchanged(rsync_calls)
        self.assert_no_temp_left()
        for name in ("archive-contents.sig", "org-20210929.tar.sig", "org-plus-contrib-20210929.tar.sig"):
            self.assertFalse(os.path.lexists(os.path.join(self.org_dir, name)), name)
        self.assertEqual(sorted(os.listdir(self.org_dir)), sorted(["archive-contents"] + list(files.keys())))

    def test_03_archive_contents_403_no_fallback_old_files_kept(self):
        self.set_default_files()
        self.srv.routes["/elpa/archive-contents"] = (403, OFFICIAL_HTML, {"Content-Type": "text/html"})
        self.srv.routes["/elpa/"] = (403, OFFICIAL_HTML, {"Content-Type": "text/html"})
        self.srv.routes["/"] = (200, OFFICIAL_HTML, {"Content-Type": "text/html"})

        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
        self.assertEqual(self.srv.requests, ["/elpa/archive-contents"], self.srv.requests)

    def test_04_directory_403_but_exact_files_200_never_requests_directory(self):
        self.set_default_files()
        self.srv.routes["/elpa/"] = (403, OFFICIAL_HTML, {})
        self.srv.routes["/elpa"] = (403, OFFICIAL_HTML, {})
        self.srv.routes["/"] = (200, OFFICIAL_HTML, {})

        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_rsync_unchanged(rsync_calls)
        self.assertNotIn("/elpa/", self.srv.requests)
        self.assertNotIn("/elpa", self.srv.requests)
        self.assertNotIn("/", self.srv.requests)
        self.assertIn("/elpa/archive-contents", self.srv.requests)

    def test_05_redirect_to_root_html_rejected(self):
        self.set_default_files()
        self.srv.routes["/elpa/archive-contents"] = (302, b"", {"Location": "/", "Content-Length": "0"})
        self.srv.routes["/"] = (200, OFFICIAL_HTML, {"Content-Type": "text/html"})

        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
        self.assertEqual(self.srv.requests, ["/elpa/archive-contents", "/"], self.srv.requests)

    def test_06_html_and_invalid_fake_indexes_rejected(self):
        bad_payloads = [
            (b"<!DOCTYPE html><html><body>org</body></html>\n", "text/html"),
            (b"<html><body>(1 (org . [(1) () \"x\" tar]))</body></html>", "text/html"),
            (REAL_ARCHIVE_CONTENTS + b"<script>alert(1)</script>", "application/octet-stream"),
            (b"(1)\n", "application/octet-stream"),
            (b"(1 (org . [(20210929) ( ) \"x\" tar]) trailing", "application/octet-stream"),
            (b"", "application/octet-stream"),
            (b"   \n\t ", "application/octet-stream"),
            (b"(2 (org . [(20210929) ( ) \"x\" tar]))", "application/octet-stream"),
            (b"() ", "application/octet-stream"),
            (b"\xff\xfe\x00binary", "application/octet-stream"),
            (b"(1 (org . [(20210929) ( ) \"x\"]))", "application/octet-stream"),
        ]
        for idx, (payload, ctype) in enumerate(bad_payloads):
            with self.subTest(idx=idx):
                self.set_default_files()
                self.srv.routes["/elpa/archive-contents"] = (200, payload, {"Content-Type": ctype})
                self.reset_server_log()
                sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
                proc, rsync_calls = self.run_elpa(upstream=self.base_url)
                self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
                self.assertEqual(self.srv.requests, ["/elpa/archive-contents"], f"idx={idx} {self.srv.requests}")

    def test_07_download_failures_preserve_old_files(self):
        # (a) second tar HTTP 500 after first tar succeeded
        self.set_default_files()
        self.srv.routes["/elpa/org-plus-contrib-20210929.tar"] = (500, b"internal error", {})
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
        self.assertIn("/elpa/org-20210929.tar", self.srv.requests)
        self.assertFalse(os.path.lexists(os.path.join(self.org_dir, "org-plus-contrib-20210929.tar")))

        # (b) tar URL returns 200 HTML instead of tar
        self.set_default_files()
        self.srv.routes["/elpa/org-20210929.tar"] = (200, OFFICIAL_HTML, {"Content-Type": "text/html"})
        self.reset_server_log()
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
        self.assertNotIn("/elpa/org-plus-contrib-20210929.tar", self.srv.requests)

        # (c) tar 404
        self.set_default_files()
        self.srv.routes["/elpa/org-20210929.tar"] = (404, b"missing", {})
        self.reset_server_log()
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)

        # (d) .sig probe returns 500 (server error must NOT be treated as absent signature)
        self.set_default_files(sigs=True)
        self.srv.routes["/elpa/org-plus-contrib-20210929.tar.sig"] = (500, b"boom", {})
        self.reset_server_log()
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)

        # (d2) .tar.sig probe returns 403 -> must fail, not treat as absent signature
        self.set_default_files(sigs=True)
        self.srv.routes["/elpa/org-20210929.tar.sig"] = (403, OFFICIAL_HTML, {"Content-Type": "text/html"})
        self.reset_server_log()
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)

        # (d3) archive-contents.sig probe returns 403 -> must fail
        self.set_default_files(sigs=True)
        self.srv.routes["/elpa/archive-contents.sig"] = (403, b"forbidden", {})
        self.reset_server_log()
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)

        # (e) network connection refused (nothing listening on port)
        self.set_default_files()
        probe = http.server.HTTPServer(("127.0.0.1", 0), MockHandler)
        closed_port = probe.server_address[1]
        probe.server_close()
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=f"http://127.0.0.1:{closed_port}/elpa")
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)

    def test_08_abnormal_names_versions_and_paths_rejected(self):
        payloads = [
            b'(1 (../../evil . [(1 0) ( ) "d" tar]))',
            b'(1 (.. . [(1) ( ) "d" tar]))',
            b'(1 (.hidden . [(1) ( ) "d" tar]))',
            b'(1 (-rf . [(1) ( ) "d" tar]))',
            b'(1 ("a/b" . [(1) ( ) "d" tar]))',
            b'(1 ("/tmp/elpa_pwn_abs" . [(1) ( ) "d" tar]))',
            b'(1 ("../../elpa_pwn_rel" . [(1) ( ) "d" tar]))',
            b'(1 (org . [(1/2) ( ) "d" tar]))',
            b'(1 (org . [(..) ( ) "d" tar]))',
            b'(1 (org . [(-1) ( ) "d" tar]))',
            b'(1 (org . [() ( ) "d" tar]))',
            b'(1 (org . [(20210929) ( ) "d" single]))',
            b'(1 (org . [(1) ( ) "d" tar]) (org . [(2) ( ) "d" tar]))',
            b"'(1 (org . [(1) ( ) \"d\" tar]))",
            b'(1 ("$(touch elpa_pwn_cmd)" . [(1) ( ) "d" tar]))',
            b'(1 (org . [(1) ( ) "d" tar] . extra))',
            b"(1 (a . [ ( ( ( ( ( ( ( ( ( 1",
            b"(" * 120 + b"1" + b")" * 120,
            b'(1 (org\x00bad . [(1) ( ) "d" tar]))',
            b'(1 (|a b| . [(1) ( ) "d" tar]))',
            b'(1 (foo#bar . [(1) ( ) "d" tar]))',
        ]
        for idx, payload in enumerate(payloads):
            with self.subTest(idx=idx, payload=payload[:60]):
                self.set_default_files()
                self.srv.routes["/elpa/archive-contents"] = (200, payload, {"Content-Type": "application/octet-stream"})
                self.reset_server_log()
                sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
                proc, rsync_calls = self.run_elpa(upstream=self.base_url)
                self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
                self.assertEqual(self.srv.requests, ["/elpa/archive-contents"], f"idx={idx}")

        for pwn in ("elpa_pwn_abs", "elpa_pwn_rel", "elpa_pwn_cmd"):
            self.assertFalse(os.path.exists(os.path.join("/", "tmp", pwn)), pwn)
            self.assertFalse(os.path.exists(os.path.join(self.cwd_dir, pwn)), pwn)
            self.assertFalse(os.path.exists(os.path.join(self.root, pwn)), pwn)

    def test_09_does_not_fetch_unlisted_large_files_and_rejects_oversized_tar(self):
        files = self.set_default_files()
        big_payload = b"x" * (8 * 1024 * 1024)
        self.srv.routes["/elpa/unlisted-big-100.0.tar"] = (200, big_payload, {"Content-Type": "application/octet-stream"})
        self.srv.routes["/big-asset.bin"] = (200, big_payload, {})

        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_rsync_unchanged(rsync_calls)
        self.assertNotIn("/elpa/unlisted-big-100.0.tar", self.srv.requests)
        self.assertNotIn("/big-asset.bin", self.srv.requests)
        total_served = sum(self.srv.bytes_by_path.values())
        self.assertLess(total_served, 1024 * 1024, f"served too many bytes: {total_served}")

        # Listed oversized tar: Content-Length 8 MiB > limit 64 KiB; curl must abort on headers with zero body bytes sent.
        self.set_default_files()
        self.reset_server_log()
        idx = make_index([("org", "20210929", "tar"), ("bigpkg", "1.0", "tar")])
        self.srv.routes["/elpa/archive-contents"] = (200, idx, {})
        self.srv.routes["/elpa/bigpkg-1.0.tar"] = (
            200, b"", {"Content-Length": str(len(big_payload)), "X-Mock-Skip-Body": "1"},
        )
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url, extra_env={"ORG_ELPA_MAX_TAR_BYTES": "65536"})
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)
        self.assertIn("rc=63", proc.stderr, proc.stderr)
        big_sent = self.srv.bytes_by_path.get("/elpa/bigpkg-1.0.tar", 0)
        self.assertEqual(big_sent, 0, f"server sent body bytes for oversized tar: {big_sent}")

    def test_10_default_upstream_is_official_https(self):
        self.set_default_files(sigs=False)
        self.reset_server_log()
        proc, rsync_calls = self.run_elpa(use_default_upstream=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_rsync_unchanged(rsync_calls)
        with open(self.curl_url_log) as fh:
            curl_calls = [json.loads(line) for line in fh if line.strip()]
        urls = sorted(args[-1] for args in curl_calls)
        self.assertEqual(urls, sorted([
            "https://orgmode.org/elpa/archive-contents",
            "https://orgmode.org/elpa/archive-contents.sig",
            "https://orgmode.org/elpa/org-20210929.tar",
            "https://orgmode.org/elpa/org-20210929.tar.sig",
            "https://orgmode.org/elpa/org-plus-contrib-20210929.tar",
            "https://orgmode.org/elpa/org-plus-contrib-20210929.tar.sig",
        ]), urls)
        for args in curl_calls:
            self.assertIn("--fail", args)
            self.assertIn("--globoff", args)
            self.assertEqual(args[args.index("--proto-redir") + 1], "=https")

    def test_11_sig_soft404_html_rejected(self):
        self.set_default_files(sigs=True)
        # Server claims sig exists (200) but returns HTML error page -> must fail, not save HTML as .sig
        self.srv.routes["/elpa/org-20210929.tar.sig"] = (200, OFFICIAL_HTML, {"Content-Type": "text/html"})
        sentinel, (sw, sc) = self.seed_old_dest_and_snapshots()
        proc, rsync_calls = self.run_elpa(upstream=self.base_url)
        self.assert_failure_untouched(proc, rsync_calls, sw, sc, sentinel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
