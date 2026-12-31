#!/usr/bin/env python3
import gzip
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(os.environ.get("YUM_SYNC_SCRIPT", REPO_ROOT / "yum-sync.py"))

REPO_SIZE = 2000

PRIMARY_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<metadata xmlns="http://linux.duke.edu/metadata/common">'
    b'<package><size package="1000"/></package>'
    b'<package><size package="1000"/></package>'
    b"</metadata>\n"
)
REPMOD_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<repomd xmlns="http://linux.duke.edu/metadata/repo">'
    b'<data type="primary"><location href="repodata/primary.xml.gz"/></data>'
    b"</repomd>\n"
)
PRIMARY_XML_GZ = gzip.compress(PRIMARY_XML, mtime=0)

FAKE_DNF = """#!/usr/bin/env python3
import configparser
import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

args = sys.argv[1:]
conf_path = args[args.index("-c") + 1]
repo_name = args[args.index("--repo") + 1]
download_path = Path(args[args.index("-p") + 1])
delete = "--delete" in args
arch_arg = args[args.index("--arch") + 1] if "--arch" in args else None

cp = configparser.ConfigParser()
cp.read(conf_path)
baseurl = cp[repo_name]["baseurl"]
repomd_url = baseurl + ("" if baseurl.endswith("/") else "/") + "repodata/repomd.xml"

entry = {"repo": repo_name, "delete": delete, "arch": arch_arg, "argv": args}
log_path = os.environ["FAKE_DNF_LOG"]


def log():
    with open(log_path, "a") as fh:
        fh.write(json.dumps(entry) + "\\n")


force_exit = int(os.environ.get("FAKE_DNF_FORCE_EXIT", "0"))
if force_exit:
    entry["result"] = "forced_failure"
    log()
    sys.exit(force_exit)

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
req = urllib.request.Request(repomd_url, headers={"User-Agent": "dnf/4.20.0"})
try:
    with opener.open(req, timeout=10) as resp:
        body = resp.read()
    root = ET.fromstring(body)
    if not root.tag.endswith("repomd"):
        raise ValueError("bad repomd")
except Exception as e:
    entry["result"] = f"metadata_error:{e}"
    log()
    sys.exit(1)

dst = download_path / repo_name
pkg_dir = dst / "Packages" / "f"
pkg_dir.mkdir(parents=True, exist_ok=True)
expected = []
for fn in ("fake-a.rpm", "fake-b.rpm"):
    p = pkg_dir / fn
    p.write_bytes(f"fake-rpm:{repo_name}:{fn}\\n".encode())
    expected.append(str(p.resolve()))
if delete:
    for p in dst.rglob("*.rpm"):
        if str(p.resolve()) not in expected:
            p.unlink()

entry["result"] = "ok"
log()
"""

FAKE_CREATEREPO = """#!/usr/bin/env python3
import gzip
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = os.environ.get("FAKE_CREATEREPO_LOG")
if log_path:
    with open(log_path, "a") as fh:
        fh.write(json.dumps(args) + "\\n")
exit_code = int(os.environ.get("FAKE_CREATEREPO_EXIT", "0"))
if exit_code:
    sys.exit(exit_code)

out = Path(args[args.index("-o") + 1])
repodata = out / "repodata"
repodata.mkdir(parents=True, exist_ok=True)
primary = (
    b'<?xml version="1.0" encoding="UTF-8"?>\\n'
    b'<metadata xmlns="http://linux.duke.edu/metadata/common">'
    b'<package><size package="1000"/></package>'
    b'<package><size package="1000"/></package>'
    b'</metadata>\\n'
)
(repodata / "primary.xml.gz").write_bytes(gzip.compress(primary, mtime=0))
(repodata / "repomd.xml").write_bytes(
    b'<?xml version="1.0" encoding="UTF-8"?>\\n'
    b'<repomd xmlns="http://linux.duke.edu/metadata/repo">'
    b'<data type="primary"><location href="repodata/primary.xml.gz"/></data>'
    b'</repomd>\\n'
)
"""


class MockHandler(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.endswith("/repodata/primary.xml.gz"):
            prefix = path[: -len("/repodata/primary.xml.gz")]
            entry = self.server.state.get(prefix)
            if entry is None:
                self._reply(404, b"missing", 0)
                return
            self._reply(200, PRIMARY_XML_GZ, 0)
            return

        if not path.endswith("/repodata/repomd.xml"):
            self._reply(404, b"missing", 0)
            return

        prefix = path[: -len("/repodata/repomd.xml")]
        entry = self.server.state.get(prefix)
        if entry is None:
            self._reply(404, b"missing", 0)
            return

        status = entry.get("status", 200)
        body = entry.get("body", REPMOD_XML)
        if entry.get("ua_403") and "python-requests" in self.headers.get(
            "User-Agent", ""
        ):
            status, body = 403, b"probe ua forbidden"
        self._reply(status, body, entry.get("delay", 0))

    def _reply(self, status, body, delay):
        try:
            if delay:
                time.sleep(delay)
            self.send_response(status)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, *args):
        pass


class MockState:
    def __init__(self):
        self.lock = threading.Lock()
        self.routes = {}

    def set(self, prefix, **kwargs):
        with self.lock:
            self.routes[prefix] = kwargs

    def get(self, prefix):
        with self.lock:
            return self.routes.get(prefix)


class YumSyncMockTest(unittest.TestCase):
    def setUp(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False
        self.httpd.state = MockState()
        self.state = self.httpd.state
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.port}"

        self.tmp = tempfile.TemporaryDirectory(prefix="yum-sync-test-")
        root = Path(self.tmp.name)
        self.work = root / "mirror"
        self.work.mkdir()
        self.size_file = root / "repo_size.txt"
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        for name, content in (("dnf", FAKE_DNF), ("createrepo_c", FAKE_CREATEREPO)):
            p = self.bin_dir / name
            p.write_text(content)
            p.chmod(0o755)
        self.run_seq = 0

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def repo_prefix(self, comp, os_ver, arch):
        return f"/up/{comp}/{os_ver}/{arch}"

    def seed_local(self, work, name):
        d = work / name
        (d / "Packages").mkdir(parents=True, exist_ok=True)
        (d / "Packages" / "old.rpm").write_bytes(f"old-rpm:{name}".encode())
        (d / "Packages" / "orphan.rpm").write_bytes(f"orphan-rpm:{name}".encode())
        (d / "repodata").mkdir(parents=True, exist_ok=True)
        (d / "repodata" / "repomd.xml").write_bytes(b"<repomd>previous</repomd>\n")
        (d / "repodata" / "stale.xml.gz").write_bytes(b"stale-metadata")
        return self.snapshot(d)

    def snapshot(self, d):
        if not d.exists():
            return {}
        return {
            str(p.relative_to(d)): p.read_bytes()
            for p in sorted(d.rglob("*"))
            if p.is_file()
        }

    def run_sync(
        self,
        os_version="9",
        component="gitlab",
        arches="x86_64",
        repo_name="el@{os_ver}-@{arch}",
        base_url=None,
        work=None,
        download_repodata=False,
        pass_arch=False,
        size_file="default",
        connect_timeout="3",
        read_timeout="3",
        extra_env=None,
    ):
        self.run_seq += 1
        dnf_log = Path(self.tmp.name) / f"dnf-{self.run_seq}.jsonl"
        createrepo_log = Path(self.tmp.name) / f"createrepo-{self.run_seq}.jsonl"

        cmd = [
            sys.executable,
            "-B",
            str(SCRIPT),
            base_url or f"{self.origin}/up/@{{comp}}/@{{os_ver}}/@{{arch}}",
            os_version,
            component,
            arches,
            repo_name,
            str(work or self.work),
        ]
        if download_repodata:
            cmd.append("--download-repodata")
        if pass_arch:
            cmd.append("--pass-arch-to-reposync")

        env = dict(os.environ)
        for key in (
            "http_proxy",
            "https_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "all_proxy",
            "ALL_PROXY",
        ):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PATH"] = str(self.bin_dir) + os.pathsep + env.get("PATH", "")
        env["FAKE_DNF_LOG"] = str(dnf_log)
        env["FAKE_CREATEREPO_LOG"] = str(createrepo_log)
        env["YUM_SYNC_PROBE_CONNECT_TIMEOUT"] = str(connect_timeout)
        env["YUM_SYNC_PROBE_READ_TIMEOUT"] = str(read_timeout)
        if size_file == "default":
            size_file = self.size_file
        if size_file is not None:
            env["REPO_SIZE_FILE"] = str(size_file)
        else:
            env.pop("REPO_SIZE_FILE", None)
        if extra_env:
            env.update(extra_env)

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
        dnf_calls = (
            [json.loads(line) for line in dnf_log.read_text().splitlines()]
            if dnf_log.exists()
            else []
        )
        createrepo_calls = (
            [json.loads(line) for line in createrepo_log.read_text().splitlines()]
            if createrepo_log.exists()
            else []
        )
        return SimpleNamespace(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            dnf_calls=dnf_calls,
            createrepo_calls=createrepo_calls,
        )

    def assert_rc(self, res, expected):
        self.assertEqual(
            res.returncode,
            expected,
            f"expected rc {expected}, got {res.returncode}\n"
            f"stdout:\n{res.stdout}\nstderr:\n{res.stderr[-6000:]}",
        )

    def test_all_success_template_dnf_delete_and_size_file(self):
        for comp in ("app", "tool"):
            for os_ver in ("8", "9"):
                self.state.set(self.repo_prefix(comp, os_ver, "x86_64"), status=200)

        res = self.run_sync(
            os_version="8,9",
            component="app,tool",
            arches="x86_64",
            repo_name="custom-@{comp}-el@{os_ver}-@{arch}",
            pass_arch=True,
            extra_env={"YUM_SYNC_EXCLUDE": "kernel* debuginfo"},
        )
        self.assert_rc(res, 0)
        self.assertEqual(len(res.dnf_calls), 4)
        self.assertEqual(len(res.createrepo_calls), 4)
        expected_names = {
            f"custom-{comp}-el{os_ver}-x86_64"
            for comp in ("app", "tool")
            for os_ver in ("8", "9")
        }
        self.assertEqual({c["repo"] for c in res.dnf_calls}, expected_names)
        for call in res.dnf_calls:
            self.assertTrue(call["delete"], "--delete must still be passed to reposync")
            self.assertEqual(call["arch"], "x86_64")
            self.assertEqual(call["result"], "ok")
            argv = call["argv"]
            self.assertIn("--exclude", argv)
            self.assertIn("kernel*", argv)
        for name in expected_names:
            d = self.work / name
            self.assertTrue((d / "Packages/f/fake-a.rpm").is_file())
            self.assertTrue((d / "Packages/f/fake-b.rpm").is_file())
            self.assertTrue((d / "repodata/repomd.xml").is_file())
        self.assertEqual(self.size_file.read_text(), f"+{REPO_SIZE * 4}")
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), sorted(expected_names))

    def test_download_repodata_mode_still_works(self):
        for os_ver in ("8", "9"):
            self.state.set(self.repo_prefix("gitlab", os_ver, "x86_64"), status=200)
        stale_dir = self.work / "el9-x86_64" / "repodata"
        stale_dir.mkdir(parents=True)
        (stale_dir / "stale.xml.gz").write_bytes(b"old metadata")

        res = self.run_sync(os_version="8,9", download_repodata=True)
        self.assert_rc(res, 0)
        self.assertEqual(res.createrepo_calls, [])
        self.assertFalse((stale_dir / "stale.xml.gz").exists())
        self.assertEqual((stale_dir / "primary.xml.gz").read_bytes(), PRIMARY_XML_GZ)
        self.assertEqual((stale_dir / "repomd.xml").read_bytes(), REPMOD_XML)
        self.assertEqual(self.size_file.read_text(), f"+{REPO_SIZE * 2}")

    def test_single_repo_timeout_fails_and_blocks_delete(self):
        self.state.set(self.repo_prefix("gitlab", "9", "x86_64"), status=200, delay=2.5)
        before = self.seed_local(self.work, "el9-x86_64")
        self.size_file.write_text("123")

        res = self.run_sync(read_timeout="0.6", size_file=self.size_file)
        self.assert_rc(res, 1)
        self.assertEqual(self.snapshot(self.work / "el9-x86_64"), before)
        self.assertEqual(res.dnf_calls, [])
        self.assertEqual(res.createrepo_calls, [])
        self.assertEqual(self.size_file.read_text(), "123")

    def test_single_repo_connect_refused_and_5xx_and_invalid_xml_fail(self):
        for label, kwargs in (
            ("http500", {"status": 500, "body": b"server error"}),
            ("http502", {"status": 502, "body": b"bad gateway"}),
            ("http503", {"status": 503, "body": b"unavailable"}),
            ("html200", {"status": 200, "body": b"<html><body>oops</body></html>"}),
            ("garbage200", {"status": 200, "body": b"not xml at all"}),
            ("empty200", {"status": 200, "body": b""}),
            ("errorxml200", {"status": 200, "body": b"<Error><Code>InternalError</Code></Error>"}),
        ):
            with self.subTest(case=label):
                work = Path(self.tmp.name) / f"case-{label}"
                work.mkdir()
                self.state.set(
                    self.repo_prefix("gitlab", "9", "x86_64"), **kwargs
                )
                before = self.seed_local(work, "el9-x86_64")
                size_file = Path(self.tmp.name) / f"size-{label}.txt"
                size_file.write_text("77")

                res = self.run_sync(work=work, size_file=size_file)
                self.assert_rc(res, 1)
                self.assertEqual(self.snapshot(work / "el9-x86_64"), before)
                self.assertEqual(res.dnf_calls, [])
                self.assertEqual(res.createrepo_calls, [])
                self.assertEqual(size_file.read_text(), "77")

        with self.subTest(case="connect_refused"):
            closed_port = 1
            before = self.seed_local(self.work, "el9-x86_64")
            res = self.run_sync(
                base_url=f"http://127.0.0.1:{closed_port}/up/gitlab/@{{os_ver}}/@{{arch}}",
                connect_timeout="2",
                read_timeout="2",
            )
            self.assert_rc(res, 1)
            self.assertEqual(self.snapshot(self.work / "el9-x86_64"), before)

    def test_dns_and_tls_errors_fail(self):
        with self.subTest(case="dns_failure"):
            before = self.seed_local(self.work, "el9-x86_64")
            res = self.run_sync(
                base_url="http://yum-probe-nonexistent.invalid/@{os_ver}/@{arch}",
                connect_timeout="3",
                read_timeout="3",
            )
            self.assert_rc(res, 1)
            self.assertEqual(self.snapshot(self.work / "el9-x86_64"), before)
            self.assertFalse(self.size_file.exists())

        with self.subTest(case="tls_failure"):
            work = Path(self.tmp.name) / "tls-fail"
            work.mkdir()
            before = self.seed_local(work, "el9-x86_64")
            self.state.set(self.repo_prefix("gitlab", "9", "x86_64"), status=200)
            res = self.run_sync(
                base_url=f"https://127.0.0.1:{self.port}/up/@{{comp}}/@{{os_ver}}/@{{arch}}",
                work=work,
                connect_timeout="3",
                read_timeout="3",
            )
            self.assert_rc(res, 1)
            self.assertEqual(self.snapshot(work / "el9-x86_64"), before)
            self.assertFalse(self.size_file.exists())

    def test_404_and_410_skip_partial_and_unsupported_arch(self):
        self.state.set(self.repo_prefix("gitlab", "8", "x86_64"), status=200)
        self.state.set(self.repo_prefix("gitlab", "9", "x86_64"), status=404)
        self.state.set(self.repo_prefix("gitlab", "10", "x86_64"), status=410)
        for os_ver in ("8", "9", "10"):
            self.state.set(
                self.repo_prefix("gitlab", os_ver, "aarch64"), status=404
            )

        res = self.run_sync(os_version="8,9,10", arches="x86_64,aarch64")
        self.assert_rc(res, 0)
        self.assertEqual([c["repo"] for c in res.dnf_calls], ["el8-x86_64"])
        self.assertTrue((self.work / "el8-x86_64").is_dir())
        self.assertFalse((self.work / "el9-x86_64").exists())
        self.assertFalse((self.work / "el10-x86_64").exists())
        self.assertFalse((self.work / "el8-aarch64").exists())
        self.assertEqual(self.size_file.read_text(), f"+{REPO_SIZE}")

    def test_single_repo_404_and_410_skip_with_zero_exit(self):
        for status in (404, 410):
            with self.subTest(status=status):
                work = Path(self.tmp.name) / f"nf-{status}"
                work.mkdir()
                self.state.set(
                    self.repo_prefix("gitlab", "9", "x86_64"), status=status
                )
                size_file = Path(self.tmp.name) / f"nf-size-{status}.txt"
                res = self.run_sync(work=work, size_file=size_file)
                self.assert_rc(res, 0)
                self.assertEqual(res.dnf_calls, [])
                self.assertEqual(res.createrepo_calls, [])
                self.assertEqual(list(work.iterdir()), [])
                self.assertEqual(size_file.read_text(), "+0")

    def test_403_probe_restriction_vs_genuine_forbidden(self):
        with self.subTest(case="403_for_probe_ua_but_get_for_dnf_ok"):
            work = Path(self.tmp.name) / "ua403"
            work.mkdir()
            self.state.set(
                self.repo_prefix("gitlab", "9", "x86_64"), status=200, ua_403=True
            )
            size_file = Path(self.tmp.name) / "ua403-size.txt"
            res = self.run_sync(work=work, size_file=size_file)
            self.assert_rc(res, 0)
            self.assertEqual(len(res.dnf_calls), 1)
            self.assertEqual(res.dnf_calls[0]["result"], "ok")
            self.assertTrue((work / "el9-x86_64/Packages/f/fake-a.rpm").is_file())
            self.assertEqual(size_file.read_text(), f"+{REPO_SIZE}")

        with self.subTest(case="genuine_403_fails_in_reposync_and_blocks_delete"):
            work = Path(self.tmp.name) / "real403"
            work.mkdir()
            self.state.set(self.repo_prefix("gitlab", "9", "x86_64"), status=403)
            before = self.seed_local(work, "el9-x86_64")
            size_file = Path(self.tmp.name) / "real403-size.txt"
            size_file.write_text("55")
            res = self.run_sync(work=work, size_file=size_file)
            self.assert_rc(res, 1)
            self.assertEqual(len(res.dnf_calls), 1)
            self.assertNotEqual(res.dnf_calls[0].get("result"), "ok")
            self.assertEqual(res.createrepo_calls, [])
            self.assertEqual(self.snapshot(work / "el9-x86_64"), before)
            self.assertEqual(size_file.read_text(), "55")

    def test_multiple_repos_partial_failure_blocks_only_failed_repo_delete(self):
        self.state.set(self.repo_prefix("gitlab", "8", "x86_64"), status=200)
        self.state.set(self.repo_prefix("gitlab", "9", "x86_64"), status=500)
        self.state.set(self.repo_prefix("gitlab", "10", "x86_64"), status=200)

        before8 = self.seed_local(self.work, "el8-x86_64")
        before9 = self.seed_local(self.work, "el9-x86_64")
        self.seed_local(self.work, "el10-x86_64")
        self.size_file.write_text("999")

        res = self.run_sync(os_version="8,9,10")
        self.assert_rc(res, 1)
        self.assertEqual(
            [c["repo"] for c in res.dnf_calls], ["el8-x86_64", "el10-x86_64"]
        )
        for call in res.dnf_calls:
            self.assertTrue(call["delete"])
            self.assertEqual(call["result"], "ok")
        self.assertEqual(len(res.createrepo_calls), 2)

        self.assertEqual(self.snapshot(self.work / "el9-x86_64"), before9)
        after8 = self.snapshot(self.work / "el8-x86_64")
        self.assertNotEqual(after8, before8)
        self.assertNotIn("Packages/orphan.rpm", after8)
        self.assertIn("Packages/f/fake-a.rpm", after8)
        self.assertEqual(self.size_file.read_text(), "999")

    def test_downstream_reposync_and_createrepo_failures_still_fail(self):
        self.state.set(self.repo_prefix("gitlab", "9", "x86_64"), status=200)
        before = self.seed_local(self.work, "el9-x86_64")

        res = self.run_sync(extra_env={"FAKE_DNF_FORCE_EXIT": "2"})
        self.assert_rc(res, 1)
        self.assertEqual(res.createrepo_calls, [])
        self.assertEqual(self.snapshot(self.work / "el9-x86_64"), before)
        self.assertFalse(self.size_file.exists())

        res = self.run_sync(extra_env={"FAKE_CREATEREPO_EXIT": "1"})
        self.assert_rc(res, 1)
        self.assertFalse(self.size_file.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
