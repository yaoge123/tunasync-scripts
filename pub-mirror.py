#!/usr/bin/env python3

import concurrent.futures
import hashlib
import http.client
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin
from datetime import datetime

import requests

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
formatter = logging.Formatter(
    "%(asctime)s.%(msecs)03d - %(filename)s:%(lineno)d [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
handler.setFormatter(formatter)
logger.addHandler(handler)

BASE_URL = os.getenv("TUNASYNC_UPSTREAM_URL", "https://pub.dev")
WORKING_DIR = os.getenv("TUNASYNC_WORKING_DIR")
MIRROR_URL = os.getenv(
    "MIRROR_BASE_URL", "https://mirrors.tuna.tsinghua.edu.cn/dart-pub"
)
REPOS = []
UA = "tuna-pub-mirror/0.0 (+https://github.com/tuna/tunasync-scripts)"

# connect and read timeout value
TIMEOUT_OPTION = (30, 60)

PKG_OK = "ok"
PKG_NOT_FOUND = "not_found"
PKG_FAILED = "failed"

# pub.dev has tens of thousands of packages; isolated upstream 404 races stay below
# these limits, while mass 404s from a broken upstream path trip count or ratio caps.
NOT_FOUND_MAX_COUNT = 100
NOT_FOUND_MAX_RATIO = 0.1
NOT_FOUND_RATIO_MIN_COUNT = 5

MAX_ATTEMPTS = 3
RETRY_BACKOFF_BASE = 1.0
RETRYABLE_HTTP_STATUSES = frozenset({500, 502, 503, 504})
RETRYABLE_EXCEPTIONS = (
    requests.exceptions.ProxyError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.SSLError,
    requests.exceptions.ChunkedEncodingError,
    http.client.IncompleteRead,
)


class Sha256MismatchError(Exception):
    pass


# wrap around requests.get to use token if available
def get_with_token(*args, **kwargs):
    headers = dict(kwargs.get("headers") or {})
    if "PUB_TOKEN" in os.environ:
        headers["Authorization"] = "Bearer {}".format(os.environ["PUB_TOKEN"])
    headers["User-Agent"] = UA
    kwargs["headers"] = headers
    kwargs.setdefault("timeout", TIMEOUT_OPTION)
    return requests.get(*args, **kwargs)


def _is_not_found(exc: BaseException) -> bool:
    resp = getattr(exc, "response", None)
    return (
        isinstance(exc, requests.HTTPError)
        and resp is not None
        and getattr(resp, "status_code", None) == 404
    )


def _not_found_limit_exceeded(not_found_count: int, total_count: int) -> bool:
    if total_count == 0 or not_found_count == total_count:
        return True
    return not_found_count > NOT_FOUND_MAX_COUNT or (
        not_found_count > NOT_FOUND_RATIO_MIN_COUNT
        and not_found_count > total_count * NOT_FOUND_MAX_RATIO
    )


def _is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, Sha256MismatchError):
        return False
    if isinstance(exc, requests.HTTPError):
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None) if resp is not None else None
        return status in RETRYABLE_HTTP_STATUSES
    return isinstance(exc, RETRYABLE_EXCEPTIONS)


def _close_response(resp) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _get_json_with_retry(url: str, headers: dict):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        req = None
        try:
            req = get_with_token(url, headers=headers, timeout=TIMEOUT_OPTION)
            req.raise_for_status()
            data = req.json()
        except Exception as e:
            _close_response(req)
            if not _is_retryable_error(e) or attempt == MAX_ATTEMPTS:
                raise
            logger.warning(
                f"Metadata request {url} failed on attempt {attempt}/{MAX_ATTEMPTS}: {type(e).__name__}: {e}, retrying"
            )
            time.sleep(RETRY_BACKOFF_BASE * attempt)
        else:
            _close_response(req)
            return data
    raise RuntimeError("unreachable")


def _download_file_once(remote_url: str, dst_file: Path, mtime: datetime, sha256: str):
    # NOTE the stream=True parameter below
    with get_with_token(remote_url, stream=True, timeout=TIMEOUT_OPTION) as r:
        r.raise_for_status()
        tmp_dst_file = None
        try:
            downloaded_sha256 = hashlib.sha256()
            with tempfile.NamedTemporaryFile(
                prefix="." + dst_file.name + ".",
                suffix=".tmp",
                dir=dst_file.parent,
                delete=False,
            ) as f:
                tmp_dst_file = Path(f.name)
                for chunk in r.iter_content(chunk_size=1024**2):
                    if chunk:  # filter out keep-alive new chunks
                        f.write(chunk)
                        downloaded_sha256.update(chunk)
            # check for downloaded sha256
            if sha256 != downloaded_sha256.hexdigest():
                raise Sha256MismatchError(
                    f"File {dst_file.as_posix()} sha256 mismatch: downloaded {downloaded_sha256.hexdigest()}, expected {sha256}"
                )
            tmp_dst_file.chmod(0o644)
            tmp_dst_file.replace(dst_file)
            os.utime(
                dst_file, (mtime.timestamp(), mtime.timestamp())
            )  # access and modified time
        finally:
            if tmp_dst_file is not None:
                tmp_dst_file.unlink(missing_ok=True)


def download_file(remote_url: str, dst_file: Path, mtime: datetime, sha256: str):
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            _download_file_once(remote_url, dst_file, mtime, sha256)
            return
        except Sha256MismatchError:
            logger.error(
                f"Sha256 mismatch for {remote_url}, not retrying network download"
            )
            raise
        except Exception as e:
            if not _is_retryable_error(e) or attempt == MAX_ATTEMPTS:
                raise
            logger.warning(
                f"Download {remote_url} failed on attempt {attempt}/{MAX_ATTEMPTS}: {type(e).__name__}: {e}, retrying"
            )
            time.sleep(RETRY_BACKOFF_BASE * attempt)


def download_pkg_ver(
    pkg_name: str,
    working_dir: Path,
    ver: str,
    url: str,
    time: datetime,
    sha256: str,
    verify: bool,
) -> bool:
    # download archive file to /packages/<pkg>/versions/<version>.tar.gz
    dst_file = working_dir / "packages" / pkg_name / "versions" / f"{ver}.tar.gz"
    try:
        if not dst_file.is_file():
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            logger.info(f"Downloading {url} to {dst_file.as_posix()}")
            download_file(url, dst_file, time, sha256)
            return True
        if verify:
            # first check sha256
            with open(dst_file, "rb") as f:
                existing_sha256 = hashlib.sha256(f.read()).hexdigest()
            if existing_sha256 != sha256:
                logger.warning(
                    f"File {dst_file.as_posix()} sha256 mismatch: existing {existing_sha256}, expected {sha256}, re-downloading"
                )
                download_file(url, dst_file, time, sha256)
                return True
            # update access and modified time anyway
            os.utime(dst_file, (time.timestamp(), time.timestamp()))
        logger.info(f"File {dst_file.as_posix()} already exists, skipping download")
        return True
    except Exception as e:
        if _is_not_found(e):
            logger.warning(
                f"Archive {url} not found upstream (HTTP 404), skipping {dst_file.as_posix()}"
            )
            raise
        logger.error(f"Failed to download {url} to {dst_file.as_posix()}: {e}")
        return False


def _from_published_time(published: Optional[str]) -> datetime:
    if published:
        return datetime.fromisoformat(published.replace("Z", "+00:00"))
    else:
        return datetime.now()


def _write_meta_atomic(meta_on_disk: Path, content: str) -> None:
    meta_on_disk.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="." + meta_on_disk.name + ".",
            suffix=".tmp",
            dir=meta_on_disk.parent,
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(content)
            f.flush()
        tmp_path.chmod(0o644)
        tmp_path.replace(meta_on_disk)
    finally:
        if tmp_path is not None and tmp_path.is_file():
            tmp_path.unlink(missing_ok=True)


# https://github.com/dart-lang/pub/blob/master/doc/repository-spec-v2.md#list-all-versions-of-a-package
def handle_pkg(
    executor: concurrent.futures.ThreadPoolExecutor,
    base_url: str,
    pkg_name: str,
    working_dir: Path,
    mirror_url: str,
    verify: bool,
) -> str:

    logger.info(f"Handling package {pkg_name}...")
    # fetch metadata from upstream
    pkgUrl = base_url + "/api/packages/" + pkg_name
    try:
        pkg_meta = _get_json_with_retry(
            pkgUrl, headers={"Accept": "application/vnd.pub.v2+json"}
        )
    except requests.HTTPError as e:
        if _is_not_found(e):
            logger.warning(
                f"Package metadata {pkgUrl} not found upstream (HTTP 404), skipping package"
            )
            return PKG_NOT_FOUND
        raise

    download_tasks = []
    retracted_files = []
    latest_ver = pkg_meta["latest"]["version"]

    # modify metadata and prepare download tasks; defer all deletions until downloads succeed
    for ver in pkg_meta["versions"]:
        logger.debug(f'Checking {pkg_name}=={ver["version"]}')
        ver_time = _from_published_time(ver.get("published"))
        if "advisoriesUpdated" in ver:
            del ver["advisoriesUpdated"]  # not supported
        if ver.get("retracted", False):
            dst_file = (
                working_dir
                / "packages"
                / pkg_name
                / "versions"
                / f'{ver["version"]}.tar.gz'
            )
            retracted_files.append(dst_file)
            continue
        download_tasks.append(
            (
                pkg_name,
                working_dir,
                ver["version"],
                ver["archive_url"],
                ver_time,
                ver["archive_sha256"],
                verify,
            )
        )
        # replace URL in metadata with our mirror URL
        cur_ver = ver["version"]
        serving_url = f"{mirror_url}/packages/{pkg_name}/versions/{cur_ver}.tar.gz"
        ver["archive_url"] = serving_url
        if cur_ver == latest_ver:
            pkg_meta["latest"] = ver

    modified_meta_str = json.dumps(pkg_meta)
    modified_meta_bytes = modified_meta_str.encode("utf-8")
    meta_on_disk = working_dir / "api" / "packages" / pkg_name / "meta.json"
    meta_up_to_date = (
        meta_on_disk.is_file() and meta_on_disk.read_bytes() == modified_meta_bytes
    )

    if download_tasks and (not meta_up_to_date or verify):
        logger.info(
            f"Syncing versions for package {pkg_name} (metadata outdated: {not meta_up_to_date})"
        )
        futures = [
            (task, executor.submit(download_pkg_ver, *task))
            for task in download_tasks
        ]
        download_failed = False
        download_not_found = False
        for task, future in futures:
            try:
                if not future.result():
                    download_failed = True
            except Exception as e:
                if _is_not_found(e):
                    download_not_found = True
                    logger.warning(
                        f"Archive for {pkg_name}=={task[2]} returned HTTP 404 upstream"
                    )
                else:
                    download_failed = True
                    logger.error(
                        f"Error downloading {pkg_name}=={task[2]} ({task[3]}): {e}"
                    )
        if download_failed:
            logger.error(
                f"Failed to download some versions of package {pkg_name}, skipping metadata update and cleanup"
            )
            return PKG_FAILED
        if download_not_found:
            logger.warning(
                f"Skipping metadata update and cleanup for package {pkg_name} due to upstream HTTP 404"
            )
            return PKG_NOT_FOUND

    if not meta_up_to_date:
        logger.info(f"Updating metadata for package {pkg_name} (latest {latest_ver})")
        _write_meta_atomic(meta_on_disk, modified_meta_str)
    else:
        logger.info(
            f"Metadata for package {pkg_name} looks up to date (latest {latest_ver})"
        )

    cleanup_failed = False
    for dst_file in retracted_files:
        try:
            if dst_file.is_file():
                logger.info(f"Deleting retracted pkg file {dst_file.as_posix()}")
            dst_file.unlink(missing_ok=True)
        except OSError as e:
            logger.error(f"Failed to delete retracted pkg file {dst_file}: {e}")
            cleanup_failed = True

    # clean up obsolete versions if needed
    if verify:
        all_versions = {
            ver["version"]
            for ver in pkg_meta["versions"]
            if not ver.get("retracted", False)
        }
        versions_dir = working_dir / "packages" / pkg_name / "versions"
        if versions_dir.is_dir():
            for f in versions_dir.iterdir():
                if f.is_file() and f.suffix == ".gz":
                    local_ver = f.name.removesuffix(".tar.gz")
                    if local_ver not in all_versions:
                        logger.info(f"Removing obsolete pkg file {f.as_posix()}")
                        try:
                            f.unlink(missing_ok=True)
                        except OSError as e:
                            logger.error(f"Failed to remove obsolete pkg file {f}: {e}")
                            cleanup_failed = True

    return PKG_FAILED if cleanup_failed else PKG_OK


def _fetch_remote_pkgs(base_url: str) -> set:
    pkgs_url = base_url + "/api/package-names"
    remote_pkgs = set()
    while True:
        resp = _get_json_with_retry(
            pkgs_url, headers={"Accept-Encoding": "gzip"}
        )
        if (
            not isinstance(resp, dict)
            or not isinstance(resp.get("packages"), list)
            or "nextUrl" not in resp
        ):
            raise ValueError(f"Unexpected package list response from {pkgs_url}")

        for pkg in resp["packages"]:
            if not isinstance(pkg, str) or not pkg:
                raise ValueError(f"Invalid package name in response from {pkgs_url}")
            remote_pkgs.add(pkg)

        # null means no more pages
        next_url = resp["nextUrl"]
        if not next_url:
            break
        pkgs_url = urljoin(pkgs_url, next_url)
    return remote_pkgs


def main() -> int:

    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--mirror-url", default=MIRROR_URL)
    parser.add_argument("--working-dir", default=WORKING_DIR)
    parser.add_argument(
        "--workers", default=1, type=int, help="number of concurrent downloading jobs"
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="remove obsolete package versions, touch the mtime of package files",
    )
    args = parser.parse_args()

    if args.working_dir is None:
        raise Exception("Working Directory is None")
    if args.workers < 1:
        parser.error("--workers must be a positive integer")

    working_dir = Path(args.working_dir)
    base_url = args.base_url
    mirror_url = args.mirror_url
    verify = args.verify

    logger.info(f"Using upstream URL: {base_url}")
    logger.info(f"Using mirror URL: {mirror_url}")
    logger.info(f"Using working directory: {working_dir.as_posix()}")
    logger.info(f"Using {args.workers} workers")
    logger.info(f"Verify existing files: {'Yes' if verify else 'No'}")

    # Fetch the complete package list before touching local state or starting workers.
    try:
        remote_pkgs = _fetch_remote_pkgs(base_url)
    except Exception as e:
        logger.error(f"Failed to fetch upstream package list: {e}")
        return 1

    if not remote_pkgs:
        logger.error("Upstream package list is empty, aborting before sync and cleanup")
        return 1

    configured_exclusions = {
        name.strip()
        for name in os.getenv("PUB_EXCLUDED_PACKAGES", "").split(",")
        if name.strip()
    }
    excluded_pkgs = remote_pkgs & configured_exclusions
    target_pkgs = remote_pkgs - excluded_pkgs
    if excluded_pkgs:
        logger.info(
            f"Excluding {len(excluded_pkgs)} packages from sync (PUB_EXCLUDED_PACKAGES): {sorted(excluded_pkgs)}"
        )

    pkg_executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)
    download_executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)
    try:
        pkg_futures = {
            pkg_executor.submit(
                handle_pkg,
                download_executor,
                base_url,
                pkg,
                working_dir,
                mirror_url,
                verify,
            ): pkg
            for pkg in sorted(target_pkgs)
        }

        failed_pkgs = set()
        not_found_pkgs = set()
        for f in concurrent.futures.as_completed(pkg_futures):
            pkg_name = pkg_futures[f]
            try:
                status = f.result()
            except Exception as e:
                logger.error(f"Error handling package {pkg_name}: {e}")
                status = PKG_FAILED
            if status is True:
                status = PKG_OK
            elif status is False:
                status = PKG_FAILED
            if status == PKG_NOT_FOUND:
                not_found_pkgs.add(pkg_name)
            elif status != PKG_OK:
                failed_pkgs.add(pkg_name)
                logger.error(f"Sync incomplete for package {pkg_name}")
    finally:
        pkg_executor.shutdown(wait=True)
        download_executor.shutdown(wait=True)

    total_pkgs = len(pkg_futures)
    not_found_count = len(not_found_pkgs)
    not_found_limit_exceeded = (
        total_pkgs > 0 and _not_found_limit_exceeded(not_found_count, total_pkgs)
    )
    logger.info(
        f"Package results: ok={total_pkgs - len(failed_pkgs) - not_found_count}, not_found={not_found_count}, failed={len(failed_pkgs)}, total={total_pkgs}"
    )
    if not_found_limit_exceeded:
        logger.error(
            f"Batch 404 protection triggered: not_found={not_found_count}/{total_pkgs} "
            f"(all not_found, or count>{NOT_FOUND_MAX_COUNT}, or count>{NOT_FOUND_RATIO_MIN_COUNT} and ratio>{NOT_FOUND_MAX_RATIO:.0%})"
        )

    cleanup_failed = False
    # clean up packages that are no longer in upstream only after a complete sync
    if verify:
        if failed_pkgs or not_found_limit_exceeded or total_pkgs == 0:
            logger.error(
                f"Skipping obsolete package cleanup: failed_packages={len(failed_pkgs)}, batch_not_found={not_found_limit_exceeded}, no_target_packages={total_pkgs == 0}"
            )
        else:
            pkgs_dir = working_dir / "packages"
            try:
                local_pkgs = (
                    {p.name for p in pkgs_dir.iterdir() if p.is_dir()}
                    if pkgs_dir.is_dir()
                    else set()
                )
                pkgs_to_clean = local_pkgs - remote_pkgs - not_found_pkgs
                logger.info(f"{len(pkgs_to_clean)} packages not in upstream")
                for pkg_name in sorted(pkgs_to_clean):
                    p = pkgs_dir / pkg_name
                    logger.info(f"Removing obsolete package dir {pkg_name}")
                    try:
                        shutil.rmtree(p)
                    except Exception as e:
                        logger.error(f"Failed to remove obsolete package dir {p}: {e}")
                        cleanup_failed = True
            except Exception as e:
                logger.error(f"Failed to scan local packages for cleanup: {e}")
                cleanup_failed = True

    if failed_pkgs or not_found_limit_exceeded or cleanup_failed:
        logger.error(
            f"Mirror sync failed: failed_packages={len(failed_pkgs)}, not_found_packages={not_found_count}, not_found_limit_exceeded={not_found_limit_exceeded}, cleanup_failed={cleanup_failed}"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
