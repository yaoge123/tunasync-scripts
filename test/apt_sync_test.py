#!/usr/bin/env python3
import bz2
import collections
import gzip
import hashlib
import http.server
import lzma
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(os.environ.get("APT_SYNC_SCRIPT", REPO_ROOT / "apt-sync.py"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compress_packages(raw: bytes, suffix: str) -> bytes:
    if suffix == ".gz":
        return gzip.compress(raw, mtime=0)
    if suffix == ".bz2":
        return bz2.compress(raw)
    if suffix == ".xz":
        return lzma.compress(raw)
    return raw


class ServerState:
    def __init__(self):
        self.lock = threading.Lock()
        self.routes = {}
        self.overrides = {}
        self.hits = collections.Counter()

    def lookup(self, path):
        with self.lock:
            self.hits[path] += 1
            if path in self.overrides:
                return self.overrides[path]
            return self.routes.get(path)

    def set_routes(self, routes):
        with self.lock:
            self.routes = routes

    def set_override(self, path, value):
        with self.lock:
            self.overrides[path] = value

    def clear_overrides(self):
        with self.lock:
            self.overrides.clear()

    def hit_count(self, path):
        with self.lock:
            return self.hits[path]

    def reset_hits(self):
        with self.lock:
            self.hits.clear()


class MockHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        entry = self.server.state.lookup(path)
        if entry is None:
            status, body = 404, b"not found"
        else:
            status, body = entry
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RepoFixture:
    def __init__(self, state: ServerState, prefix="/repo", dist="stable", repo="main"):
        self.state = state
        self.prefix = prefix
        self.dist = dist
        self.repo = repo
        self.base_url = prefix
        self.port = None
        self.declared = {}
        self.base_missing = set()
        self.sha_overrides = {}
        self.size_overrides = {}
        self.debs = {}
        self.with_inrelease = True
        self.with_gpg = True
        self.inrelease_override = None
        self.release_override = None
        self.gpg_override = None
        self.packages = {}
        self.contents_gz_name = None
        self.contents_uncompressed_name = None

    def url_for(self, rel):
        return f"{self.prefix}/dists/{self.dist}/{rel}"

    def set_version(
        self,
        tag,
        arch_pkgs,
        formats=("", ".gz", ".bz2"),
        arch_meta_release=False,
        include_contents=True,
        uncompressed_contents_404=True,
        top_level_contents=False,
        extra_declared=None,
    ):
        self.declared = {}
        self.debs = {}
        self.packages = arch_pkgs
        for arch, pkg_list in arch_pkgs.items():
            stanzas = []
            for name, version in pkg_list:
                deb_rel = f"pool/{self.repo}/{name[0]}/{name}/{name}_{version}_{arch}.deb"
                payload = (
                    f"fake-deb-{name}-{version}-{arch}-{tag}\n".encode() * 7
                    + tag.encode()
                )
                self.debs[deb_rel] = payload
                stanzas.append(
                    "\n".join(
                        [
                            f"Package: {name}",
                            f"Version: {version}",
                            f"Architecture: {arch}",
                            f"Filename: {deb_rel}",
                            f"Size: {len(payload)}",
                            f"SHA256: {sha256_hex(payload)}",
                        ]
                    )
                )
            raw = ("\n\n".join(stanzas) + "\n\n").encode() if stanzas else b""
            for suffix in formats:
                rel = f"{self.repo}/binary-{arch}/Packages{suffix}"
                self.declared[rel] = compress_packages(raw, suffix)
            if arch_meta_release:
                rel = f"{self.repo}/binary-{arch}/Release"
                self.declared[rel] = (
                    f"Origin: Mock-{tag}\nArchitecture: {arch}\n".encode()
                )

        self.contents_gz_name = None
        self.contents_uncompressed_name = None
        self.base_missing = set()
        if include_contents:
            sample = arch_pkgs.get(next(iter(arch_pkgs), "amd64"), [])
            content_lines = "".join(
                f"{name}\t./pool/{self.repo}/{name[0]}/{name}\n"
                for name, _ in sample
            ).encode() or b""
            prefix_dir = "" if top_level_contents else f"{self.repo}/"
            gz_rel = f"{prefix_dir}Contents-amd64.gz"
            unc_rel = f"{prefix_dir}Contents-amd64"
            self.contents_gz_name = gz_rel
            self.contents_uncompressed_name = unc_rel
            self.declared[gz_rel] = gzip.compress(content_lines, mtime=0)
            self.declared[unc_rel] = content_lines
            if uncompressed_contents_404:
                self.base_missing.add(unc_rel)
        if extra_declared:
            self.declared.update(extra_declared)

    def build(self):
        lines = [
            "Origin: Mock",
            f"Label: Mock {self.dist}",
            "Suite: stable",
            f"Codename: {self.dist}",
            "Architectures: amd64 arm64",
            f"Components: {self.repo}",
            "SHA256:",
        ]
        for name, data in self.declared.items():
            sha = self.sha_overrides.get(name, sha256_hex(data))
            size = self.size_overrides.get(name, len(data))
            lines.append(f" {sha} {size} {name}")
        release_text = "\n".join(lines) + "\n"
        release_bytes = (
            release_text.encode()
            if self.release_override is None
            else self.release_override
        )

        inrelease_text = (
            "-----BEGIN PGP SIGNED MESSAGE-----\n"
            "Hash: SHA256\n\n"
            f"{release_text}\n"
            "-----BEGIN PGP SIGNATURE-----\n"
            "ZmFrZXNpZ25hdHVyZQ==\n\n"
            "-----END PGP SIGNATURE-----\n"
        )
        inrelease_bytes = (
            inrelease_text.encode()
            if self.inrelease_override is None
            else self.inrelease_override
        )
        gpg_bytes = self.gpg_override or (
            b"mock-detached-sig-" + sha256_hex(release_bytes).encode()
        )

        routes = {
            self.url_for("Release"): (200, release_bytes),
            self.url_for("InRelease"): (200, inrelease_bytes),
            self.url_for("Release.gpg"): (200, gpg_bytes),
        }
        if not self.with_inrelease:
            routes.pop(self.url_for("InRelease"))
        if not self.with_gpg:
            routes.pop(self.url_for("Release.gpg"))

        for name, data in self.declared.items():
            routes[self.url_for(name)] = (
                (404, b"upstream 404") if name in self.base_missing else (200, data)
            )
        for deb_rel, payload in self.debs.items():
            routes[f"{self.prefix}/{deb_rel}"] = (200, payload)

        self.release_bytes = release_bytes
        self.inrelease_bytes = inrelease_bytes
        self.gpg_bytes = gpg_bytes
        self.state.set_routes(routes)


class AptSyncMockTest(unittest.TestCase):
    def setUp(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.httpd.daemon_threads = True
        self.httpd.state = ServerState()
        self.state = self.httpd.state
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}/repo"
        self.fixture = RepoFixture(self.state)
        self.tmp = tempfile.TemporaryDirectory(prefix="apt-sync-test-")
        self.work = Path(self.tmp.name) / "mirror"
        self.work.mkdir(parents=True)
        self.size_file = Path(self.tmp.name) / "repo_size.txt"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def dist_dir(self, work=None, dist="stable"):
        return (work or self.work) / "dists" / dist

    def run_sync(
        self,
        arches="amd64",
        dist="stable",
        component="main",
        delete=True,
        work=None,
        base_url=None,
        size_file=None,
    ):
        cmd = [sys.executable, "-B", str(SCRIPT)]
        if delete:
            cmd.append("--delete")
        cmd.extend(
            [
                base_url or self.base_url,
                dist,
                component,
                arches,
                str(work or self.work),
            ]
        )
        env = dict(os.environ)
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["MAX_RETRY"] = "2"
        env["APT_SYNC_CONNECT_TIMEOUT"] = "5"
        env["APT_SYNC_READ_TIMEOUT"] = "10"
        if size_file is not None:
            env["REPO_SIZE_FILE"] = str(size_file)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, env=env)
        return proc

    def assert_rc(self, proc, expected):
        self.assertEqual(
            proc.returncode,
            expected,
            f"expected rc {expected}, got {proc.returncode}\n"
            f"stdout:\n{proc.stdout}\nstderr tail:\n{proc.stderr[-6000:]}",
        )

    def live_tree(self, dist="stable", work=None):
        d = self.dist_dir(work=work, dist=dist)
        result = {}
        if not d.exists():
            return result
        for p in d.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(d)
            if ".tmp" in rel.parts:
                continue
            result[str(rel)] = p.read_bytes()
        return result

    def assert_matches_release(self, dist="stable", work=None, must_have=()):
        d = self.dist_dir(work=work, dist=dist)
        release_bytes = (d / "Release").read_bytes()
        sha_map = {}
        in_sha = False
        for line in release_bytes.decode().splitlines():
            if line.startswith("SHA256:"):
                in_sha = True
                continue
            if in_sha and line.startswith(" "):
                parts = line.split()
                if len(parts) == 3:
                    sha_map[parts[2]] = (parts[0], int(parts[1]))
        for name in must_have:
            self.assertIn(name, sha_map)
            data = (d / name).read_bytes()
            self.assertEqual(len(data), sha_map[name][1], name)
            self.assertEqual(sha256_hex(data), sha_map[name][0], name)
        inrelease = d / "InRelease"
        if inrelease.is_file():
            self.assertEqual(inrelease.read_bytes(), self.fixture.inrelease_bytes)
        return sha_map

    def add_orphan(self):
        orphan = self.work / "pool/main/o/orphan/orphan_0.1_amd64.deb"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan-package-not-in-index\n")
        return orphan

    def test_release_update_and_normal_success_with_delete(self):
        self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
        self.fixture.build()
        self.assert_rc(
            self.run_sync(size_file=self.size_file), 0
        )
        must_have = [
            "main/binary-amd64/Packages",
            "main/binary-amd64/Packages.gz",
            "main/binary-amd64/Packages.bz2",
            self.fixture.contents_gz_name,
        ]
        self.assert_matches_release(must_have=must_have)
        self.assertFalse((self.dist_dir() / "Contents-amd64").exists())
        self.assertTrue((self.dist_dir() / "Release.gpg").is_file())
        self.assertTrue((self.dist_dir() / "InRelease").is_file())
        old_deb = self.work / "pool/main/f/foo/foo_1.0_amd64.deb"
        self.assertEqual(old_deb.read_bytes(), self.fixture.debs["pool/main/f/foo/foo_1.0_amd64.deb"])
        self.assertTrue(self.size_file.read_text().strip())

        orphan = self.add_orphan()
        self.fixture.set_version(
            "v2",
            {"amd64": [("foo", "2.0"), ("bar", "1.0")]},
            arch_meta_release=True,
        )
        self.fixture.build()
        self.assert_rc(
            self.run_sync(size_file=self.size_file), 0
        )
        must_have2 = must_have + ["main/binary-amd64/Release"]
        self.assert_matches_release(must_have=must_have2)
        self.assertEqual((self.dist_dir() / "Release").read_bytes(), self.fixture.release_bytes)
        self.assertEqual((self.dist_dir() / "Release.gpg").read_bytes(), self.fixture.gpg_bytes)
        self.assertFalse(orphan.exists(), "--delete should remove orphan on success")
        self.assertFalse(old_deb.exists(), "--delete should remove superseded deb on success")
        self.assertTrue((self.work / "pool/main/f/foo/foo_2.0_amd64.deb").is_file())

    def test_unselected_format_not_required_and_stale_removed(self):
        self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
        self.fixture.build()
        self.assert_rc(self.run_sync(), 0)

        pkgdir = self.dist_dir() / "main/binary-amd64"
        (pkgdir / "Packages.xz").write_bytes(b"stale xz from previous run")
        (pkgdir / "Packages.lz4").write_bytes(b"stale lz4 from previous run")

        zst_rel = "main/binary-amd64/Packages.zst"
        self.fixture.set_version(
            "v2",
            {"amd64": [("foo", "2.0")]},
            formats=("", ".gz"),
            extra_declared={zst_rel: b"fake zst bytes"},
        )
        self.fixture.build()
        self.fixture.state.set_override(self.fixture.url_for(zst_rel), (404, b"404"))
        self.state.reset_hits()
        self.assert_rc(self.run_sync(), 0)

        self.assertEqual(self.state.hit_count(self.fixture.url_for(zst_rel)), 0)
        self.assertFalse((pkgdir / "Packages.xz").exists())
        self.assertFalse((pkgdir / "Packages.lz4").exists())
        self.assertFalse((pkgdir / "Packages.zst").exists())
        self.assertTrue((pkgdir / "Packages").is_file())
        self.assertTrue((pkgdir / "Packages.gz").is_file())
        self.assert_matches_release(must_have=["main/binary-amd64/Packages.gz"])

    def test_partial_packages_format_download_failure_blocks_publish_and_delete(self):
        for status in (500, 404):
            with self.subTest(status=status):
                work = Path(self.tmp.name) / f"dl-fail-{status}"
                work.mkdir()
                self.state.clear_overrides()
                self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
                self.fixture.build()
                self.assert_rc(self.run_sync(work=work), 0)
                before = self.live_tree(work=work)
                self.assertTrue(before)

                orphan = self.add_orphan_at(work)
                self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
                self.fixture.build()
                self.state.set_override(
                    self.fixture.url_for("main/binary-amd64/Packages.gz"),
                    (status, b"injected download failure"),
                )
                self.state.reset_hits()
                size_file = Path(self.tmp.name) / f"size-{status}.txt"
                self.assert_rc(
                    self.run_sync(work=work, size_file=size_file), 1
                )
                self.assertEqual(self.live_tree(work=work), before)
                self.assertTrue(orphan.is_file())
                self.assertFalse(size_file.exists())
                self.assertEqual(
                    self.state.hit_count(
                        f"{self.fixture.prefix}/pool/main/f/foo/foo_2.0_amd64.deb"
                    ),
                    0,
                    "debs must not be downloaded when a selected Packages format fails",
                )
                self.assertEqual(list(work.glob(".apt-sync-snapshot-*")), [])

    def add_orphan_at(self, work):
        orphan = work / "pool/main/o/orphan/orphan_0.1_amd64.deb"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan-package-not-in-index\n")
        return orphan

    def test_packages_sha256_and_size_mismatch_and_all_failed(self):
        self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
        self.fixture.build()
        self.assert_rc(self.run_sync(), 0)
        before = self.live_tree()
        orphan = self.add_orphan()

        for mode in ("sha", "size"):
            with self.subTest(mode=mode):
                self.state.clear_overrides()
                self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
                target = "main/binary-amd64/Packages.gz"
                self.fixture.sha_overrides = {}
                self.fixture.size_overrides = {}
                if mode == "sha":
                    self.fixture.sha_overrides[target] = "0" * 64
                else:
                    self.fixture.size_overrides[target] = (
                        len(self.fixture.declared[target]) + 5
                    )
                self.fixture.build()
                self.assert_rc(self.run_sync(), 1)
                self.assertEqual(self.live_tree(), before)
                self.assertTrue(orphan.is_file())

        self.fixture.sha_overrides = {}
        self.fixture.size_overrides = {}
        with self.subTest(mode="all_selected_fail_first_time"):
            fresh_work = Path(self.tmp.name) / "all-fail-fresh"
            fresh_work.mkdir()
            self.state.clear_overrides()
            self.fixture.set_version("v3", {"amd64": [("foo", "3.0")]})
            self.fixture.build()
            for name in self.fixture.declared:
                if name.startswith("main/binary-amd64/Packages"):
                    self.state.set_override(
                        self.fixture.url_for(name), (404, b"gone")
                    )
            self.assert_rc(self.run_sync(work=fresh_work), 1)
            self.assertFalse((self.dist_dir(work=fresh_work) / "Release").exists())
            self.assertEqual(self.live_tree(work=fresh_work), {})

    def test_inrelease_and_release_gpg_failures(self):
        self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
        self.fixture.build()
        self.assert_rc(self.run_sync(), 0)
        v1_inrelease = self.fixture.inrelease_bytes
        before = self.live_tree()
        orphan = self.add_orphan()

        with self.subTest(case="inrelease_500"):
            self.state.clear_overrides()
            self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
            self.fixture.build()
            self.state.set_override(
                self.fixture.url_for("InRelease"), (500, b"server error")
            )
            self.assert_rc(self.run_sync(), 1)
            self.assertEqual(self.live_tree(), before)
            self.assertTrue(orphan.is_file())

        with self.subTest(case="release_gpg_500"):
            self.state.clear_overrides()
            self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
            self.fixture.build()
            self.state.set_override(
                self.fixture.url_for("Release.gpg"), (503, b"unavailable")
            )
            self.assert_rc(self.run_sync(), 1)
            self.assertEqual(self.live_tree(), before)
            self.assertTrue(orphan.is_file())

        with self.subTest(case="inrelease_stale_payload"):
            self.state.clear_overrides()
            self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
            self.fixture.build()
            self.state.set_override(
                self.fixture.url_for("InRelease"), (200, v1_inrelease)
            )
            self.assert_rc(self.run_sync(), 1)
            self.assertEqual(self.live_tree(), before)
            self.assertTrue(orphan.is_file())

        with self.subTest(case="inrelease_404_gpg_ok_removes_old_inrelease"):
            self.state.clear_overrides()
            self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
            self.fixture.build()
            self.state.set_override(self.fixture.url_for("InRelease"), (404, b"nf"))
            self.assert_rc(self.run_sync(), 0)
            d = self.dist_dir()
            self.assertFalse((d / "InRelease").exists())
            self.assertEqual((d / "Release.gpg").read_bytes(), self.fixture.gpg_bytes)
            self.assertEqual((d / "Release").read_bytes(), self.fixture.release_bytes)
            self.assert_matches_release(must_have=["main/binary-amd64/Packages.gz"])

        with self.subTest(case="release_gpg_404_inrelease_ok_removes_old_gpg"):
            self.state.clear_overrides()
            self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
            self.fixture.build()
            self.assert_rc(self.run_sync(), 0)
            self.assertTrue((self.dist_dir() / "Release.gpg").is_file())
            self.fixture.set_version("v3", {"amd64": [("foo", "3.0")]})
            self.fixture.build()
            self.state.set_override(self.fixture.url_for("Release.gpg"), (404, b"nf"))
            self.assert_rc(self.run_sync(), 0)
            d = self.dist_dir()
            self.assertFalse((d / "Release.gpg").exists())
            self.assertEqual((d / "InRelease").read_bytes(), self.fixture.inrelease_bytes)
            self.assert_matches_release(must_have=["main/binary-amd64/Packages.gz"])

        with self.subTest(case="both_sigs_404_on_signed_repo_refused"):
            self.state.clear_overrides()
            self.fixture.set_version("v4", {"amd64": [("foo", "4.0")]})
            self.fixture.build()
            before4 = self.live_tree()
            self.state.set_override(self.fixture.url_for("InRelease"), (404, b"nf"))
            self.state.set_override(self.fixture.url_for("Release.gpg"), (404, b"nf"))
            self.assert_rc(self.run_sync(), 1)
            self.assertEqual(self.live_tree(), before4)

        with self.subTest(case="unsigned_repo_supported"):
            self.state.clear_overrides()
            unsigned_work = Path(self.tmp.name) / "unsigned"
            unsigned_work.mkdir()
            self.fixture.with_inrelease = False
            self.fixture.with_gpg = False
            self.fixture.set_version("u1", {"amd64": [("foo", "1.0")]})
            self.fixture.build()
            self.assert_rc(self.run_sync(work=unsigned_work), 0)
            self.assertFalse((self.dist_dir(work=unsigned_work) / "InRelease").exists())
            self.assertFalse((self.dist_dir(work=unsigned_work) / "Release.gpg").exists())
            self.assertTrue((self.dist_dir(work=unsigned_work) / "Release").is_file())
            self.fixture.with_inrelease = True
            self.fixture.with_gpg = True

    def test_contents_404_and_optional_failures_tolerated(self):
        self.fixture.set_version(
            "v1", {"amd64": [("foo", "1.0")]}, top_level_contents=True
        )
        self.fixture.build()
        self.assert_rc(self.run_sync(), 0)
        self.assertTrue((self.dist_dir() / "Contents-amd64.gz").is_file())
        self.assertFalse((self.dist_dir() / "Contents-amd64").exists())

        self.fixture.set_version(
            "v2", {"amd64": [("foo", "2.0")]}, top_level_contents=True
        )
        self.fixture.build()
        self.state.set_override(
            self.fixture.url_for(self.fixture.contents_gz_name), (404, b"nf")
        )
        self.assert_rc(self.run_sync(), 0)
        self.assertEqual(
            (self.dist_dir() / "Release").read_bytes(), self.fixture.release_bytes
        )
        self.assert_matches_release(must_have=["main/binary-amd64/Packages.gz"])

    def test_nonexistent_upstream_dist_arch_and_release_status(self):
        with self.subTest(case="fresh_dist_404_tolerated"):
            work = Path(self.tmp.name) / "dist404"
            work.mkdir()
            self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
            self.fixture.build()
            self.state.set_override(self.fixture.url_for("Release"), (404, b"nf"))
            self.assert_rc(self.run_sync(work=work), 0)
            self.assertFalse((self.dist_dir(work=work) / "Release").exists())

        with self.subTest(case="fresh_dist_500_fails"):
            self.state.clear_overrides()
            work = Path(self.tmp.name) / "dist500"
            work.mkdir()
            self.fixture.build()
            self.state.set_override(self.fixture.url_for("Release"), (500, b"err"))
            self.assert_rc(self.run_sync(work=work), 1)
            self.assertFalse((self.dist_dir(work=work) / "Release").exists())

        with self.subTest(case="existing_dist_404_fails"):
            self.state.clear_overrides()
            work = Path(self.tmp.name) / "existing"
            work.mkdir()
            self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
            self.fixture.build()
            self.assert_rc(self.run_sync(work=work), 0)
            before = self.live_tree(work=work)
            self.state.set_override(self.fixture.url_for("Release"), (404, b"nf"))
            self.assert_rc(self.run_sync(work=work), 1)
            self.assertEqual(self.live_tree(work=work), before)

        with self.subTest(case="arch_not_listed_in_release_tolerated"):
            self.state.clear_overrides()
            work = Path(self.tmp.name) / "arch404"
            work.mkdir()
            self.fixture.set_version("v1", {"arm64": [("foo", "1.0")]})
            self.fixture.build()
            self.assert_rc(self.run_sync(arches="amd64", work=work), 0)
            self.assertFalse((self.dist_dir(work=work) / "Release").exists())

        with self.subTest(case="only_unselected_zst_declared_fails"):
            self.state.clear_overrides()
            work = Path(self.tmp.name) / "onlyzst"
            work.mkdir()
            self.fixture.set_version(
                "v1",
                {"amd64": [("foo", "1.0")]},
                formats=(),
                extra_declared={
                    "main/binary-amd64/Packages.zst": b"fake zst"
                },
            )
            self.fixture.build()
            self.assert_rc(self.run_sync(arches="amd64", work=work), 1)
            self.assertFalse((self.dist_dir(work=work) / "Release").exists())

    def test_multi_arch_failure_rolls_back_published_arch_and_blocks_delete(self):
        self.fixture.set_version(
            "v1",
            {"amd64": [("foo", "1.0")], "arm64": [("foo", "1.0")]},
            formats=("", ".gz"),
        )
        self.fixture.build()
        self.assert_rc(self.run_sync(arches="amd64,arm64"), 0)
        before = self.live_tree()
        orphan = self.add_orphan()

        self.fixture.set_version(
            "v2",
            {"amd64": [("foo", "2.0")], "arm64": [("foo", "2.0")]},
            formats=("", ".gz"),
        )
        self.fixture.build()
        self.state.set_override(
            self.fixture.url_for("main/binary-arm64/Packages.gz"), (500, b"err")
        )
        self.assert_rc(self.run_sync(arches="amd64,arm64"), 1)
        self.assertEqual(self.live_tree(), before)
        self.assertTrue(orphan.is_file())
        self.assertFalse((self.work / "pool/main/f/foo/foo_2.0_arm64.deb").exists())
        self.assertEqual(list(self.work.glob(".apt-sync-snapshot-*")), [])

    def test_deb_download_failure_keeps_previous_index(self):
        self.fixture.set_version("v1", {"amd64": [("foo", "1.0")]})
        self.fixture.build()
        self.assert_rc(self.run_sync(), 0)
        before = self.live_tree()
        orphan = self.add_orphan()

        self.fixture.set_version("v2", {"amd64": [("foo", "2.0")]})
        self.fixture.build()
        self.state.set_override(
            f"{self.fixture.prefix}/pool/main/f/foo/foo_2.0_amd64.deb",
            (500, b"deb download error"),
        )
        self.assert_rc(self.run_sync(), 1)
        self.assertEqual(self.live_tree(), before)
        self.assertTrue(orphan.is_file())

    def test_arch_no_pkgidx_required_files_verified(self):
        self.fixture.set_version(
            "v1",
            {"amd64": [("foo", "1.0")]},
            formats=(),
            include_contents=False,
            extra_declared={"main/dep11/Components-amd64.yml.gz": b"dep11 v1 data"},
        )
        self.fixture.build()
        self.assert_rc(self.run_sync(arches="dep11"), 0)
        target = self.dist_dir() / "main/dep11/Components-amd64.yml.gz"
        self.assertEqual(target.read_bytes(), b"dep11 v1 data")
        before = self.live_tree()

        self.fixture.set_version(
            "v2",
            {"amd64": [("foo", "1.0")]},
            formats=(),
            include_contents=False,
            extra_declared={"main/dep11/Components-amd64.yml.gz": b"dep11 v2 data"},
        )
        self.fixture.build()
        self.state.set_override(
            self.fixture.url_for("main/dep11/Components-amd64.yml.gz"),
            (200, b"corrupted dep11 data"),
        )
        self.assert_rc(self.run_sync(arches="dep11"), 1)
        self.assertEqual(self.live_tree(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
