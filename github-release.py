#!/usr/bin/env python3
import concurrent.futures
import hashlib
import json
import logging
import os
import random
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import requests.utils

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
formatter = logging.Formatter(
    "%(asctime)s.%(msecs)03d - %(filename)s:%(lineno)d [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
handler.setFormatter(formatter)
logger.addHandler(handler)

BASE_URL = os.getenv("TUNASYNC_UPSTREAM_URL", "https://api.github.com/repos/")
WORKING_DIR = os.getenv("TUNASYNC_WORKING_DIR")
CONFIG = os.getenv("GITHUB_RELEASE_CONFIG", "github-release.json")
REPOS = []
UA = "tuna-github-release-mirror/0.0 (+https://github.com/tuna/tunasync-scripts)"

# connect and read timeout value
TIMEOUT_OPTION = (30, 60)

SCHOLAR_ENABLED = os.getenv("GITHUB_RELEASE_SCHOLAR") == "1"
SCHOLAR_DOH_URL = os.getenv("SCHOLAR_DOH_URL", "https://doh.scholar.work/dns-query")
SCHOLAR_ASSET_ADDRESSES = [
    address.strip()
    for address in os.getenv("SCHOLAR_ASSET_ADDRESSES", "").split(",")
    if address.strip()
]


def sizeof_fmt(num: float, suffix: str = "iB") -> str:
    for unit in ["", "K", "M", "G", "T", "P", "E", "Z"]:
        if abs(num) < 1024.0:
            return "%3.2f%s%s" % (num, unit, suffix)
        num /= 1024.0
    return "%.2f%s%s" % (num, "Y", suffix)


# Use a token only for GitHub API requests, never for asset hosts.
def github_get(*args, **kwargs) -> requests.Response:
    headers = kwargs["headers"] if "headers" in kwargs else {}
    url = args[0] if args else kwargs.get("url", "")
    if "GITHUB_TOKEN" in os.environ and urlparse(url).hostname == "api.github.com":
        headers["Authorization"] = "token {}".format(os.environ["GITHUB_TOKEN"])
    headers["User-Agent"] = UA
    kwargs["headers"] = headers
    kwargs["timeout"] = TIMEOUT_OPTION
    return requests.get(*args, **kwargs)


def verify_download(path: Path, remote_size: int, remote_sha256: str | None) -> None:
    downloaded_size = path.stat().st_size
    if remote_size != -1 and downloaded_size != remote_size:
        raise Exception(
            f"File {path.as_posix()} size mismatch: downloaded {downloaded_size} bytes, expected {remote_size} bytes"
        )
    if remote_sha256:
        digest = hashlib.sha256()
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(1 << 20), b""):
                digest.update(chunk)
        actual = digest.hexdigest()
        if actual != remote_sha256:
            raise Exception(
                f"File {path.as_posix()} SHA-256 mismatch: downloaded {actual}, expected {remote_sha256}"
            )


class ScholarResolver:
    def __init__(self, endpoint: str, fallback_addresses: list[str] | None = None):
        self.endpoint = endpoint
        self.fallback_addresses = fallback_addresses or []
        self.cache = {}
        self.lock = threading.Lock()
        self.session = requests.Session()
        self.session.trust_env = False

    @staticmethod
    def _skip_name(body: bytes, offset: int) -> int:
        while True:
            if offset >= len(body):
                raise ValueError("truncated DNS name")
            length = body[offset]
            if length == 0:
                return offset + 1
            if length & 0xC0 == 0xC0:
                if offset + 1 >= len(body):
                    raise ValueError("truncated DNS pointer")
                return offset + 2
            offset += length + 1

    def _query(self, hostname: str) -> list[str]:
        query_id = random.randint(1, 65535)
        header = struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
        question = b"".join(
            bytes([len(part)]) + part.encode("ascii") for part in hostname.split(".")
        ) + b"\0" + struct.pack("!HH", 1, 1)
        for attempt in range(3):
            try:
                response = self.session.post(
                    self.endpoint,
                    data=header + question,
                    headers={
                        "Content-Type": "application/dns-message",
                        "Accept": "application/dns-message",
                    },
                    timeout=(10, 15),
                )
                response.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(0.2 * (attempt + 1))
        body = response.content
        if len(body) < 12 or struct.unpack_from("!H", body, 0)[0] != query_id:
            raise ValueError("invalid DoH response")
        flags = struct.unpack_from("!H", body, 2)[0]
        rcode = flags & 15
        if rcode:
            raise ValueError(f"DoH rcode {rcode}")
        question_count, answer_count = struct.unpack_from("!HH", body, 4)
        offset = 12
        for _ in range(question_count):
            offset = self._skip_name(body, offset) + 4
        addresses = []
        for _ in range(answer_count):
            offset = self._skip_name(body, offset)
            if offset + 10 > len(body):
                raise ValueError("truncated DNS answer")
            record_type, _, _, length = struct.unpack_from("!HHIH", body, offset)
            offset += 10
            if offset + length > len(body):
                raise ValueError("truncated DNS record")
            if record_type == 1 and length == 4:
                address = socket.inet_ntoa(body[offset:offset + length])
                if address.startswith("205.164."):
                    addresses.append(address)
            offset += length
        return addresses

    def addresses(self, hostname: str) -> list[str]:
        with self.lock:
            now = time.monotonic()
            cached = self.cache.get(hostname)
            if cached and cached[0] > now:
                return cached[1]
            try:
                addresses = self._query(hostname)
            except requests.RequestException:
                if hostname == "release-assets.githubusercontent.com" and self.fallback_addresses:
                    addresses = self.fallback_addresses
                    self.cache[hostname] = (now + 300, addresses)
                    logger.warning(f"Scholar DoH transport failed for {hostname}; using configured addresses")
                    return addresses
                self.cache[hostname] = (now + 2, [])
                raise
            except Exception:
                self.cache[hostname] = (now + 60, [])
                raise
            ttl = 300 if addresses else 60
            self.cache[hostname] = (now + ttl, addresses)
            return addresses


def scholar_download(
    remote_url: str,
    dst_file: Path,
    remote_ts: float,
    remote_size: int,
    remote_sha256: str,
    resolver: ScholarResolver,
) -> bool:
    with github_get(remote_url, stream=True, allow_redirects=False) as response:
        location = response.headers.get("Location")
        if response.is_redirect and location:
            asset_url = urljoin(remote_url, location)
        elif response.status_code == 200:
            asset_url = remote_url
        else:
            response.raise_for_status()
            return False

    parsed = urlparse(asset_url)
    hostname = parsed.hostname
    if parsed.scheme != "https" or not hostname:
        raise ValueError("Scholar asset URL must use HTTPS")
    addresses = resolver.addresses(hostname)
    if not addresses:
        return False

    attempts = min(3, len(addresses))
    for attempt in range(attempts):
        address = addresses[attempt]
        resolve_args = ["--resolve", f"{hostname}:443:{address}"]
        with tempfile.NamedTemporaryFile(
            prefix="." + dst_file.name + ".",
            suffix=".scholar.tmp",
            dir=dst_file.parent,
            delete=False,
        ) as file:
            tmp_path = Path(file.name)
        try:
            command = [
                "curl",
                "--location",
                "--fail",
                "--silent",
                "--show-error",
                # Only digest-pinned public assets may use this unverified TLS path.
                "--insecure",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--max-redirs",
                "5",
                "--connect-timeout",
                "10",
                "--speed-time",
                "60",
                "--speed-limit",
                "1024",
                "--output",
                str(tmp_path),
                *resolve_args,
                asset_url,
            ]
            environment = os.environ.copy()
            for key in (
                "GITHUB_TOKEN",
                "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
                "all_proxy", "ALL_PROXY",
            ):
                environment.pop(key, None)
            environment["NO_PROXY"] = "*"
            environment["no_proxy"] = "*"
            result = subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=environment,
                check=False,
            )
            if result.returncode != 0:
                logger.warning(
                    f"Scholar download attempt {attempt + 1} failed for {dst_file.name} with curl code {result.returncode}"
                )
                continue
            verify_download(tmp_path, remote_size, remote_sha256)
            os.utime(tmp_path, (remote_ts, remote_ts))
            tmp_path.chmod(0o644)
            tmp_path.replace(dst_file)
            logger.info(f"Scholar download verified for {dst_file.name}")
            return True
        except Exception as error:
            logger.warning(f"Scholar verification failed for {dst_file.name}: {error}")
        finally:
            if tmp_path.is_file():
                tmp_path.unlink()
    return False


def do_download(
    remote_url: str,
    dst_file: Path,
    remote_ts: float,
    remote_size: int,
    remote_sha256: str | None = None,
) -> None:
    # NOTE the stream=True parameter below
    with github_get(remote_url, stream=True) as r:
        r.raise_for_status()
        tmp_dst_file = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix="." + dst_file.name + ".",
                suffix=".tmp",
                dir=dst_file.parent,
                delete=False,
            ) as f:
                tmp_dst_file = Path(f.name)
                # download in 1MB chunks
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if chunk:  # filter out keep-alive new chunks
                        f.write(chunk)
            verify_download(tmp_dst_file, remote_size, remote_sha256)
            os.utime(tmp_dst_file, (remote_ts, remote_ts))
            tmp_dst_file.chmod(0o644)
            tmp_dst_file.replace(dst_file)
        finally:
            if not tmp_dst_file is None:
                if tmp_dst_file.is_file():
                    tmp_dst_file.unlink()


def ensure_safe_name(filename: str) -> str:
    filename = filename.replace("\0", " ")
    if filename == ".":
        return " ."
    elif filename == "..":
        return ". ."
    else:
        return filename.replace("/", "\\").replace("\\", "_")


scholar_resolver = (
    ScholarResolver(SCHOLAR_DOH_URL, SCHOLAR_ASSET_ADDRESSES) if SCHOLAR_ENABLED else None
)


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--working-dir", default=WORKING_DIR)
    parser.add_argument(
        "--workers", default=1, type=int, help="number of concurrent downloading jobs"
    )
    parser.add_argument(
        "--fast-skip",
        action="store_true",
        help="do not verify size and timestamp of existing files",
    )
    parser.add_argument("--config", default=CONFIG)
    args = parser.parse_args()

    if args.working_dir is None:
        raise Exception("Working Directory is None")

    working_dir = Path(args.working_dir)
    remote_filelist = []
    cleaning = False

    with open(args.config, "r") as f:
        REPOS = json.load(f)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)
    futures = []

    def process_release(
        release: dict,
        release_dir: Path,
        tarball: bool,
        exclude_regexes: list[str],
    ) -> int:

        release_size = 0
        exclude_re = re.compile("|".join(exclude_regexes)) if exclude_regexes else None

        if tarball:
            url = release["tarball_url"]
            updated = datetime.strptime(
                release["published_at"], "%Y-%m-%dT%H:%M:%SZ"
            ).timestamp()
            dst_file = release_dir / "repo-snapshot.tar.gz"
            remote_filelist.append(dst_file.relative_to(working_dir))

            if dst_file.is_file():
                logger.info(f"skipping {dst_file.relative_to(working_dir)}")
            else:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                # tarball has no size information, use -1 to skip size check
                logger.info(f"queueing download of {url} to {dst_file.relative_to(working_dir)}")
                futures.append(
                    executor.submit(
                        download_file, url, dst_file, working_dir, updated, -1
                    )
                )

        for asset in release["assets"]:
            if exclude_re and exclude_re.search(asset["name"]):
                logger.info(f"excluding {asset['name']} by regex")
                continue

            url = asset["browser_download_url"]
            updated = datetime.strptime(
                asset["updated_at"], "%Y-%m-%dT%H:%M:%SZ"
            ).timestamp()
            dst_file = release_dir / ensure_safe_name(asset["name"])
            remote_filelist.append(dst_file.relative_to(working_dir))
            remote_size = asset["size"]
            release_size += remote_size
            digest = asset.get("digest") or ""
            remote_sha256 = digest.removeprefix("sha256:") if digest.startswith("sha256:") else None

            if dst_file.is_file():
                if args.fast_skip:
                    logger.info(f"fast skipping {dst_file.relative_to(working_dir)}")
                    continue
                else:
                    stat = dst_file.stat()
                    local_filesize = stat.st_size
                    local_mtime = stat.st_mtime
                    if (
                        local_mtime > updated
                        or remote_size == local_filesize
                        and local_mtime == updated
                    ):
                        logger.info(f"skipping {dst_file.relative_to(working_dir)}")
                        continue
            else:
                dst_file.parent.mkdir(parents=True, exist_ok=True)

            logger.info(f"queueing download of {url} to {dst_file.relative_to(working_dir)}")
            futures.append(
                executor.submit(
                    download_file, url, dst_file, working_dir, updated, remote_size, remote_sha256
                )
            )

        return release_size

    def download_file(
        url: str,
        dst_file: Path,
        working_dir: Path,
        updated: float,
        remote_size: int,
        remote_sha256: str | None = None,
    ) -> bool:
        logger.info(f"downloading {url} to {dst_file.relative_to(working_dir)} ({remote_size} bytes)")
        if scholar_resolver is not None and remote_sha256:
            try:
                if scholar_download(
                    url, dst_file, updated, remote_size, remote_sha256, scholar_resolver
                ):
                    return True
                logger.error(f"Scholar download failed for {dst_file.name}; no fallback is allowed")
            except Exception as error:
                logger.error(f"Scholar download failed for {dst_file.name}: {error}")
            return False
        try:
            do_download(url, dst_file, updated, remote_size, remote_sha256)
            return True
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}")
            if dst_file.is_file():
                dst_file.unlink()
            return False

    def link_latest(name: str, repo_dir: Path) -> None:
        try:
            os.unlink(repo_dir / "LatestRelease")
        except OSError:
            pass
        try:
            os.symlink(name, repo_dir / "LatestRelease")
        except OSError:
            pass

    total_size = 0

    for cfg in REPOS:
        if isinstance(cfg, str):
            cfg = {"repo": cfg}
        repo = cfg["repo"]
        versions = cfg.get("versions", 1)  # keep # of latest releases (mixed)
        release_versions = cfg.get("release_versions")  # # of stable releases only
        pre_release_versions = cfg.get("pre_release_versions")  # # of pre-releases only
        flat = cfg.get("flat", False)  # build a folder for each release
        tarball = cfg.get("tarball", False)  # download source tarball
        prerelease = cfg.get("pre_release", False)  # include pre-releases
        perpage = cfg.get("per_page", 0)  # number of releases per page
        exclude_regexes = cfg.get("exclude", [])  # list of file name regexes to exclude
        # target of the LatestRelease symlink:
        # "any" - the latest synced version (may be a pre-release)
        # "release" - prefer the latest stable release, fall back to the latest synced version
        latest_link = cfg.get("latest_link", "any")

        if latest_link not in ("any", "release"):
            logger.error(
                f"Invalid latest_link value for {repo}: {latest_link!r} (expected 'any' or 'release')"
            )
            # keep this repository's existing files on disk, otherwise the
            # cleanup step below would treat them as obsolete and remove them
            for local_file in (working_dir / Path(repo)).glob("**/*"):
                if local_file.is_file():
                    remote_filelist.append(local_file.relative_to(working_dir))
            continue

        # Determine mode: new fields take priority over versions
        use_separate_limits = release_versions is not None or pre_release_versions is not None
        if use_separate_limits:
            max_release = release_versions if release_versions is not None else 1
            max_prerelease = pre_release_versions if pre_release_versions is not None else 0
            # When using separate limits, always include pre-releases
            prerelease = True
        else:
            max_release = versions
            max_prerelease = 0

        repo_dir = working_dir / Path(repo)
        logger.info(f"syncing {repo} to {repo_dir}")

        def release_generator():
            url = ""
            if perpage > 0:
                url = f"{args.base_url}{repo}/releases?per_page={perpage}"
            else:
                url = f"{args.base_url}{repo}/releases"
            while True:
                try:
                    r = github_get(url)
                    r.raise_for_status()
                    releases = r.json()
                except Exception as e:
                    logger.error(
                        f"Failed to download metadata for {repo}: {e}",
                    )
                    raise

                for release in releases:
                    yield release

                # check if there is a next page
                if "Link" in r.headers:
                    links = requests.utils.parse_header_links(r.headers["Link"])
                    next_link = next((link for link in links if link["rel"] == "next"), None)
                    if next_link:
                        url = next_link["url"]
                    else:
                        break
                else:
                    break

        n_downloaded = 0
        n_release = 0
        n_prerelease = 0
        first_name = None  # the latest synced version, used as fallback for latest_link
        linked_latest = False
        try:
            for release in release_generator():
                if release["draft"]:
                    continue
                is_prerelease = release["prerelease"]
                if is_prerelease and not prerelease:
                    continue

                # Check version limits
                if use_separate_limits:
                    # Separate limits mode: skip if respective cap is 0 or reached
                    # -1 means unlimited
                    if is_prerelease:
                        if max_prerelease == 0:
                            continue
                        if max_prerelease > 0 and n_prerelease >= max_prerelease:
                            continue
                    else:
                        if max_release == 0:
                            continue
                        if max_release > 0 and n_release >= max_release:
                            continue
                else:
                    # Legacy mode: single counter against versions
                    if versions > 0 and n_downloaded >= versions:
                        continue

                name = ensure_safe_name(release["name"] or release["tag_name"])
                if len(name) == 0:
                    logger.error("Unnamed release")
                    continue
                total_size += process_release(
                    release,
                    (repo_dir if flat else repo_dir / name),
                    tarball,
                    exclude_regexes,
                )
                if n_downloaded == 0:
                    first_name = name
                if not flat and not linked_latest:
                    if latest_link == "any" or not is_prerelease:
                        # create a symbolic link to the latest release folder
                        link_latest(name, repo_dir)
                        linked_latest = True
                n_downloaded += 1
                if is_prerelease:
                    n_prerelease += 1
                else:
                    n_release += 1

                # Check if done
                if use_separate_limits:
                    release_done = max_release == 0 or (max_release > 0 and n_release >= max_release)
                    prerelease_done = max_prerelease == 0 or (max_prerelease > 0 and n_prerelease >= max_prerelease)
                    if release_done and prerelease_done:
                        break
                else:
                    if versions > 0 and n_downloaded >= versions:
                        break
            if n_downloaded == 0:
                logger.error(f"No release version found for {repo}")
                continue
            if latest_link == "release" and not linked_latest and not flat:
                # no stable release was synced, fall back to the latest version
                link_latest(first_name, repo_dir)
        except Exception:
            logger.exception(f"Failed to process releases for {repo}")
    else:
        cleaning = True

    # 等待所有下载任务完成
    results, _ = concurrent.futures.wait(futures)
    executor.shutdown()
    all_success = all([r.result() for r in results])

    # XXX: this does not work because `cleaning` is always False when `REPO`` is not empty
    if cleaning:
        local_filelist: list[Path] = []
        for local_file in working_dir.glob("**/*"):
            if local_file.is_file():
                local_filelist.append(local_file.relative_to(working_dir))

        for old_file in set(local_filelist) - set(remote_filelist):
            logger.info(f"deleting {old_file}")
            old_file = working_dir / old_file
            old_file.unlink()

        for local_dir in working_dir.glob("*/*/*"):
            # remove empty dirs only
            if local_dir.is_dir():
                try:
                    local_dir.rmdir()
                    logger.info(f"Removing empty directory {local_dir}")
                except Exception:
                    pass

    logger.info(f"Total size is {sizeof_fmt(total_size, suffix='')}")
    if not all_success:
        logger.error("Some files failed to download")
        exit(1)

if __name__ == "__main__":
    main()


# vim: ts=4 sw=4 sts=4 expandtab
