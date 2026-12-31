#!/usr/bin/env python3
import bz2
import hashlib
import json
import logging
import os
import sys
import errno
import random
import shutil
import subprocess as sp
import tempfile
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

from pyquery import PyQuery as pq

import requests


DEFAULT_CONDA_REPO_BASE = "https://repo.continuum.io"
DEFAULT_CONDA_CLOUD_BASE = "https://conda.anaconda.org"

CONDA_REPO_BASE_URL = os.getenv("CONDA_REPO_URL", "https://repo.continuum.io")
CONDA_CLOUD_BASE_URL = os.getenv("CONDA_CLOUD_URL", "https://conda.anaconda.org")

WORKING_DIR = os.getenv("TUNASYNC_WORKING_DIR")

# fmt: off
CONDA_REPOS = ("main", "free", "r", "msys2")
CONDA_ARCHES = (
    "noarch", "linux-64", "linux-32", "linux-aarch64", "linux-armv6l", "linux-armv7l",
    "linux-ppc64le", "osx-64", "osx-32", "osx-arm64", "win-64", "win-32"
)

CONDA_CLOUD_REPOS = (
    "conda-forge/noarch",          "conda-forge/linux-64",        "conda-forge/linux-aarch64",   "conda-forge/win-64",                                         "conda-forge/osx-64",          "conda-forge/osx-arm64",
    "rapidsai/noarch",             "rapidsai/linux-64",           "rapidsai/linux-aarch64",
    "bioconda/noarch",             "bioconda/linux-64",           "bioconda/linux-aarch64",      "bioconda/win-64",                                            "bioconda/osx-64",             "bioconda/osx-arm64",
    "menpo/noarch",                "menpo/linux-64",                                             "menpo/win-64",                "menpo/win-32",                "menpo/osx-64",
    "pytorch/noarch",              "pytorch/linux-64",            "pytorch/linux-aarch64",       "pytorch/win-64",              "pytorch/win-32",              "pytorch/osx-64",              "pytorch/osx-arm64",
    "pytorch-lts/noarch",          "pytorch-lts/linux-64",                                       "pytorch-lts/win-64",
    "pytorch-test/noarch",         "pytorch-test/linux-64",       "pytorch-test/linux-aarch64",  "pytorch-test/win-64",         "pytorch-test/win-32",         "pytorch-test/osx-64",         "pytorch-test/osx-arm64",
    "stackless/noarch",            "stackless/linux-64",                                         "stackless/win-64",            "stackless/win-32",            "stackless/osx-64",
    "fermi/noarch",                "fermi/linux-64",                                             "fermi/win-64",                                               "fermi/osx-64",                "fermi/osx-arm64",
    "fastai/noarch",               "fastai/linux-64",                                            "fastai/win-64",                                              "fastai/osx-64",
    "omnia/noarch",                "omnia/linux-64",                                             "omnia/win-64",                                               "omnia/osx-64",
    "simpleitk/noarch",            "simpleitk/linux-64",                                         "simpleitk/win-64",            "simpleitk/win-32",            "simpleitk/osx-64",
    "caffe2/noarch",               "caffe2/linux-64",                                            "caffe2/win-64",                                              "caffe2/osx-64",
    "plotly/noarch",               "plotly/linux-64",                                            "plotly/win-64",               "plotly/win-32",               "plotly/osx-64",
    "auto/noarch",                 "auto/linux-64",                                              "auto/win-64",                 "auto/win-32",                 "auto/osx-64",
    "ursky/noarch",                "ursky/linux-64",                                                                                                           "ursky/osx-64",
    "matsci/noarch",               "matsci/linux-64",                                            "matsci/win-64",                                              "matsci/osx-64",
    "psi4/noarch",                 "psi4/linux-64",                                              "psi4/win-64",                                                "psi4/osx-64",
    "Paddle/noarch",               "Paddle/linux-64",                                            "Paddle/win-64",               "Paddle/win-32",               "Paddle/osx-64",               "Paddle/osx-arm64",
    "deepmodeling/noarch",         "deepmodeling/linux-64",
    "numba/noarch",                "numba/linux-64",              "numba/linux-aarch64",         "numba/win-64",                "numba/win-32",                "numba/osx-64",                "numba/osx-arm64",
    "numba/label/dev/noarch",                                                                    "numba/label/dev/win-64",
    "pyviz/noarch",                "pyviz/linux-64",                                             "pyviz/win-64",                "pyviz/win-32",                "pyviz/osx-64",
    "dglteam/noarch",              "dglteam/linux-64",            "dglteam/linux-aarch64",       "dglteam/win-64",                                             "dglteam/osx-64",
    "rdkit/noarch",                "rdkit/linux-64",                                             "rdkit/win-64",                                               "rdkit/osx-64",
    "mordred-descriptor/noarch",   "mordred-descriptor/linux-64",                                "mordred-descriptor/win-64",   "mordred-descriptor/win-32",   "mordred-descriptor/osx-64",
    "ohmeta/noarch",               "ohmeta/linux-64",
    "qiime2/noarch",               "qiime2/linux-64",                                                                                                          "qiime2/osx-64",
    "biobakery/noarch",            "biobakery/linux-64",                                                                                                       "biobakery/osx-64",
    "c4aarch64/noarch",                                           "c4aarch64/linux-aarch64",
    "pytorch3d/noarch",            "pytorch3d/linux-64",
    "idaholab/noarch",             "idaholab/linux-64",
)

EXCLUDED_PACKAGES = (
    "pytorch-nightly", "pytorch-nightly-cpu", "ignite-nightly",
)
# fmt: on

# connect and read timeout value
TIMEOUT_OPTION = (30, 60)

CURL_CONNECT_TIMEOUT = 30
CURL_MAX_TIME = 3600
CURL_RETRY_MAX_TIME = 120
CURL_RETRIES = int(os.getenv("ANACONDA_CURL_RETRIES", "10"))

# Per subdir cap for confirmed upstream-broken package entries omitted from published repodata
MAX_OMITTED_BROKEN_PACKAGES = 10

# Generate gzip archive for json files, size threshold
GEN_METADATA_JSON_GZIP_THRESHOLD = 1024 * 1024

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
)


def sizeof_fmt(num, suffix="iB"):
    for unit in ["", "K", "M", "G", "T", "P", "E", "Z"]:
        if abs(num) < 1024.0:
            return "%3.2f%s%s" % (num, unit, suffix)
        num /= 1024.0
    return "%.2f%s%s" % (num, "Y", suffix)


def md5_check(file: Path, md5: str = None):
    m = hashlib.md5()
    with file.open("rb") as f:
        while True:
            buf = f.read(1 * 1024 * 1024)
            if not buf:
                break
            m.update(buf)
    return m.hexdigest() == md5


def sha256_check(file: Path, sha256: str = None):
    m = hashlib.sha256()
    with file.open("rb") as f:
        while True:
            buf = f.read(1 * 1024 * 1024)
            if not buf:
                break
            m.update(buf)
    return m.hexdigest() == sha256


class CurlDownloadError(sp.CalledProcessError):
    def __init__(self, returncode, cmd, http_code=None, stderr="", url=""):
        super().__init__(returncode, cmd, stderr=stderr)
        self.http_code = http_code
        self.url = url

    @property
    def is_not_found(self) -> bool:
        return self.returncode == 22 and self.http_code == 404

    def __str__(self) -> str:
        detail = (self.stderr or "").strip().splitlines()
        summary = detail[-1][:200] if detail else ""
        http = "HTTP {}".format(self.http_code) if self.http_code is not None else "no HTTP status"
        return "curl exit {} ({}) for {}: {}".format(
            self.returncode, http, self.url, summary
        ).rstrip(": ")


def validate_package_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or filename in (".", "..")
        or filename.startswith(".")
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename)
        or os.path.basename(filename) != filename
        or Path(filename).name != filename
    ):
        raise ValueError("Unsafe package filename: {!r}".format(filename))
    return filename


def package_download_url(repo_url: str, filename: str) -> str:
    validate_package_filename(filename)
    return "{}/{}".format(repo_url.rstrip("/"), quote(filename, safe=""))


def curl_download(remote_url: str, dst_file: Path, sha256: str = None, md5: str = None, size: int = None):
    dst_file = Path(dst_file)
    dst_file.unlink(missing_ok=True)
    # fmt: off
    cmd = [
        "curl", "-o", str(dst_file),
        "-sL", "--remote-time", "--show-error",
        "--fail", "--retry", str(CURL_RETRIES),
        "--retry-max-time", str(CURL_RETRY_MAX_TIME),
        "--connect-timeout", str(CURL_CONNECT_TIMEOUT),
        "--max-time", str(CURL_MAX_TIME),
        "--speed-time", "15",
        "--speed-limit", "5000",
        "-w", "\n%{http_code}",
        remote_url,
    ]
    # fmt: on
    proc = sp.run(cmd, stdout=sp.PIPE, stderr=sp.PIPE, text=True)
    http_code = None
    stdout_lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if stdout_lines and stdout_lines[-1].strip().isdigit():
        http_code = int(stdout_lines[-1].strip())

    if proc.returncode != 0:
        dst_file.unlink(missing_ok=True)
        raise CurlDownloadError(
            proc.returncode,
            cmd,
            http_code=http_code,
            stderr=proc.stderr,
            url=remote_url,
        )

    err = None
    if size is not None and dst_file.stat().st_size != size:
        err = "Size mismatch"
    elif sha256 and (not sha256_check(dst_file, sha256)):
        err = "SHA256 mismatch"
    elif md5 and (not md5_check(dst_file, md5)):
        err = "MD5 mismatch"
    if err is not None:
        dst_file.unlink(missing_ok=True)
        return err
    return None


def download_optional_repodata(url: str, dst_file: Path) -> bool:
    try:
        err = curl_download(url, dst_file)
    except CurlDownloadError as e:
        if e.is_not_found:
            logging.debug("Optional metadata not found (404): %s", url)
        else:
            logging.warning("Optional metadata unavailable: %s", e)
        return False
    if err is not None:
        logging.warning("Optional metadata download failed for %s: %s", url, err)
        return False
    return True


def sync_repo(
    repo_url: str, local_dir: Path, tmpdir: Path, delete: bool = False, remove_legacy: bool = False
):
    repo_url = repo_url.rstrip("/")
    local_dir = Path(local_dir)
    tmpdir = Path(tmpdir)
    logging.info("Start syncing {}".format(repo_url))

    repodata_url = repo_url + "/repodata.json"
    bz2_repodata_url = repo_url + "/repodata.json.bz2"
    # https://github.com/conda/conda/issues/13256, from conda 24.1.x
    zst_repodata_url = repo_url + "/repodata.json.zst"
    # https://docs.conda.io/projects/conda-build/en/latest/release-notes.html
    # "current_repodata.json" - like repodata.json, but only has the newest version of each file
    current_repodata_url = repo_url + "/current_repodata.json"

    tmp_repodata = tmpdir / "repodata.json"
    tmp_bz2_repodata = tmpdir / "repodata.json.bz2"
    tmp_zst_repodata = tmpdir / "repodata.json.zst"
    tmp_current_repodata = tmpdir / "current_repodata.json"

    try:
        curl_download(repodata_url, tmp_repodata)
    except CurlDownloadError as e:
        if e.is_not_found:
            logging.info("Skipping %s: repodata.json not found (404)", repo_url)
            return 0
        raise

    with tmp_repodata.open() as f:
        repodata = json.load(f)
    if not isinstance(repodata, dict):
        raise ValueError("Unexpected repodata type from {}: {}".format(repodata_url, type(repodata).__name__))

    legacy_packages = repodata.get("packages") or {}
    conda_packages = repodata.get("packages.conda") or {}
    if not isinstance(legacy_packages, dict) or not isinstance(conda_packages, dict):
        raise ValueError("Invalid packages mapping in {}".format(repodata_url))
    if not repodata or (not legacy_packages and not conda_packages):
        logging.info("Skipping %s: empty repodata", repo_url)
        return 0

    local_dir.mkdir(parents=True, exist_ok=True)
    curl_download(bz2_repodata_url, tmp_bz2_repodata)

    def select_packages(legacy_pkgs, conda_pkgs):
        if remove_legacy:
            # https://github.com/anaconda/conda/blob/0dbf85e0546e0b0dc060c8265ec936591ccbe980/conda/core/subdir_data.py#L440-L442
            use_legacy = set(legacy_pkgs.keys()) - set(
                k[:-6] + ".tar.bz2" for k in conda_pkgs.keys()
            )
            legacy_pkgs = {k: legacy_pkgs[k] for k in use_legacy}
        return {**legacy_pkgs, **conda_pkgs}

    def build_plan(pkgs):
        plan = []
        unsafe = set()
        for filename, meta in pkgs.items():
            try:
                validate_package_filename(filename)
            except ValueError:
                unsafe.add(filename)
                continue
            if not isinstance(meta, dict):
                raise ValueError("Invalid package metadata for {!r}".format(filename))
            if meta.get("name") in EXCLUDED_PACKAGES:
                continue
            file_size = meta.get("size")
            # prefer sha256 over md5
            sha256 = meta.get("sha256") or None
            md5 = None if sha256 else (meta.get("md5") or None)
            plan.append((
                filename,
                package_download_url(repo_url, filename),
                local_dir / filename,
                local_dir / (".downloading." + filename),
                file_size,
                sha256,
                md5,
            ))
        return plan, unsafe

    def run_pass(plan, attempts):
        failures = {}
        for filename, pkg_url, dst_file, dst_file_wip, file_size, sha256, md5 in plan:
            if dst_file.is_file():
                local_filesize = dst_file.stat().st_size
                if file_size is None or file_size == local_filesize:
                    logging.debug("Skipping {}".format(filename))
                    continue

            last_err = None
            last_kind = None
            for retry in range(attempts):
                logging.info("Downloading {} (attempt {}/{})".format(filename, retry + 1, attempts))
                try:
                    err = curl_download(pkg_url, dst_file_wip, sha256=sha256, md5=md5, size=file_size)
                    kind = "mismatch" if err is not None else None
                except sp.CalledProcessError as e:
                    err = str(e)
                    kind = "http_404" if isinstance(e, CurlDownloadError) and e.is_not_found else "fatal"
                if err is None:
                    dst_file_wip.replace(dst_file)
                    break
                last_err, last_kind = err, kind
                logging.error("Failed to download {}: {}".format(filename, err))
            else:
                dst_file_wip.unlink(missing_ok=True)
                failures[filename] = (last_kind, last_err)
        return failures

    def format_failures(mapping):
        items = sorted(mapping.items())
        preview = ", ".join(
            "{} ({})".format(k, v[1] if isinstance(v, tuple) else v) for k, v in items[:10]
        )
        if len(items) > 10:
            preview += ", ... ({} total)".format(len(items))
        return preview

    packages = select_packages(legacy_packages, conda_packages)
    download_plan, unsafe_names = build_plan(packages)
    failures = run_pass(download_plan, 3)

    metadata_rewritten = False
    confirmed_pruned = {}

    if failures:
        fatal = {fn: v for fn, v in failures.items() if v[0] == "fatal"}
        if fatal:
            raise RuntimeError(
                "Refusing to publish repodata for {}: {} package(s) failed with 5xx/timeout/network errors: {}".format(
                    repo_url, len(fatal), format_failures(fatal)
                )
            )

        logging.warning(
            "%s: %d package(s) failed hash/size or got 404; refreshing repodata.json to re-check: %s",
            repo_url, len(failures), format_failures(failures),
        )
        tmp_refresh_repodata = tmpdir / "repodata.refresh.json"
        curl_download(repodata_url, tmp_refresh_repodata)
        with tmp_refresh_repodata.open() as f:
            refreshed = json.load(f)
        if not isinstance(refreshed, dict):
            raise ValueError("Unexpected refreshed repodata type from {}: {}".format(repodata_url, type(refreshed).__name__))
        r_legacy = refreshed.get("packages") or {}
        r_conda = refreshed.get("packages.conda") or {}
        if not isinstance(r_legacy, dict) or not isinstance(r_conda, dict):
            raise ValueError("Invalid packages mapping in refreshed {}".format(repodata_url))
        if not refreshed or (not r_legacy and not r_conda):
            raise ValueError("Refreshed repodata from {} is unexpectedly empty".format(repodata_url))

        tmp_refresh_repodata.replace(tmp_repodata)
        repodata = refreshed
        packages = select_packages(r_legacy, r_conda)
        plan2, unsafe_names = build_plan(packages)
        plan1_map = {item[0]: item for item in download_plan}
        retry_plan = [item for item in plan2 if item[0] in failures or plan1_map.get(item[0]) != item]
        fail2 = run_pass(retry_plan, 1)

        fatal2 = {fn: v for fn, v in fail2.items() if v[0] == "fatal"}
        if fatal2:
            raise RuntimeError(
                "Refusing to publish repodata for {}: {} package(s) failed with 5xx/timeout/network errors after refresh: {}".format(
                    repo_url, len(fatal2), format_failures(fatal2)
                )
            )

        kept_non_excluded = sum(
            1 for k, m in packages.items()
            if k not in fail2 and k not in unsafe_names and m.get("name") not in EXCLUDED_PACKAGES
        )
        if len(fail2) > MAX_OMITTED_BROKEN_PACKAGES or not kept_non_excluded:
            raise RuntimeError(
                "Refusing to publish repodata for {}: {} broken package(s) exceed cap {} or leave no valid packages: {}".format(
                    repo_url, len(fail2), MAX_OMITTED_BROKEN_PACKAGES, format_failures(fail2)
                )
            )
        confirmed_pruned = {fn: fail2[fn][1] for fn in sorted(fail2)}
        download_plan = plan2
        metadata_rewritten = True

    all_removed_keys = set(unsafe_names) | set(confirmed_pruned.keys())
    if all_removed_keys:
        metadata_rewritten = True
    kept_plan = [item for item in download_plan if item[0] not in all_removed_keys]
    if all_removed_keys and not kept_plan:
        raise RuntimeError(
            "Refusing to publish repodata for {}: no valid non-excluded packages remain after omitting {} bad entries".format(
                repo_url, len(all_removed_keys)
            )
        )

    if unsafe_names:
        unsafe_preview = ", ".join(sorted(unsafe_names)[:10])
        if len(unsafe_names) > 10:
            unsafe_preview += ", ... ({} total)".format(len(unsafe_names))
        logging.warning(
            "Omitting %d unsafe package filename(s) from published repodata for %s: %s",
            len(unsafe_names), repo_url, unsafe_preview,
        )
    if confirmed_pruned:
        logging.warning(
            "Omitting %d confirmed-bad upstream package(s) from published repodata for %s (cap %d): %s",
            len(confirmed_pruned), repo_url, MAX_OMITTED_BROKEN_PACKAGES, format_failures(confirmed_pruned),
        )

    remote_names = {item[0] for item in kept_plan}
    total_size = sum((item[4] or 0) for item in kept_plan)

    if metadata_rewritten or all_removed_keys:
        if all_removed_keys:
            published_doc = dict(repodata)
            for field in ("packages", "packages.conda"):
                if field in published_doc and isinstance(published_doc[field], dict):
                    published_doc[field] = {
                        k: v for k, v in published_doc[field].items() if k not in all_removed_keys
                    }
        else:
            published_doc = repodata
        json_bytes = json.dumps(published_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
        tmp_repodata.write_bytes(json_bytes)
        tmp_bz2_repodata.write_bytes(bz2.compress(json_bytes))

    has_zst = False if metadata_rewritten else download_optional_repodata(zst_repodata_url, tmp_zst_repodata)
    has_current = False if metadata_rewritten else download_optional_repodata(current_repodata_url, tmp_current_repodata)

    tmp_repodata_gz = None
    if os.path.getsize(tmp_repodata) > GEN_METADATA_JSON_GZIP_THRESHOLD:
        sp.check_call(["gzip", "--no-name", "--keep", "--", str(tmp_repodata)])
        tmp_repodata_gz = Path(str(tmp_repodata) + ".gz")

    tmp_current_repodata_gz = None
    if has_current and os.path.getsize(tmp_current_repodata) > GEN_METADATA_JSON_GZIP_THRESHOLD:
        sp.check_call(["gzip", "--no-name", "--keep", "--", str(tmp_current_repodata)])
        tmp_current_repodata_gz = Path(str(tmp_current_repodata) + ".gz")

    staging_dir = Path(tempfile.mkdtemp(prefix=".repodata-stage-", dir=str(local_dir)))
    try:
        to_stage = [tmp_repodata, tmp_bz2_repodata]
        if has_zst:
            to_stage.append(tmp_zst_repodata)
        if tmp_repodata_gz is not None:
            to_stage.append(tmp_repodata_gz)
        if has_current:
            to_stage.append(tmp_current_repodata)
            if tmp_current_repodata_gz is not None:
                to_stage.append(tmp_current_repodata_gz)
        for src in to_stage:
            shutil.copy2(str(src), str(staging_dir / src.name))

        os.replace(staging_dir / tmp_bz2_repodata.name, local_dir / "repodata.json.bz2")
        if has_zst:
            os.replace(staging_dir / tmp_zst_repodata.name, local_dir / "repodata.json.zst")
        else:
            (local_dir / "repodata.json.zst").unlink(missing_ok=True)

        if has_current:
            os.replace(staging_dir / tmp_current_repodata.name, local_dir / "current_repodata.json")
        else:
            (local_dir / "current_repodata.json").unlink(missing_ok=True)
        if tmp_current_repodata_gz is not None:
            os.replace(staging_dir / tmp_current_repodata_gz.name, local_dir / "current_repodata.json.gz")
        else:
            (local_dir / "current_repodata.json.gz").unlink(missing_ok=True)

        if tmp_repodata_gz is not None:
            os.replace(staging_dir / tmp_repodata_gz.name, local_dir / "repodata.json.gz")
        else:
            (local_dir / "repodata.json.gz").unlink(missing_ok=True)

        os.replace(staging_dir / tmp_repodata.name, local_dir / "repodata.json")
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    if delete:
        local_filelist = []
        for pattern in ("*.tar.bz2", "*.conda"):
            for i in local_dir.glob(pattern):
                if i.name not in remote_names:
                    local_filelist.append(i)
        delete_count = 0
        for i in local_filelist:
            logging.info("Deleting {}".format(i))
            i.unlink()
            delete_count += 1
        logging.info("{} files deleted".format(delete_count))

    logging.info(
        "{}: {} files, {} in total".format(
            repodata_url, len(remote_names), sizeof_fmt(total_size)
        )
    )
    return total_size


def sync_installer(repo_url, local_dir: Path):
    logging.info("Start syncing {}".format(repo_url))
    local_dir.mkdir(parents=True, exist_ok=True)
    full_scan = random.random() < 0.1  # Do full version check less frequently
    scan_futher = True

    def remote_list():
        r = requests.get(repo_url, timeout=TIMEOUT_OPTION)
        d = pq(r.content)
        for tr in d("table").find("tr"):
            tds = pq(tr).find("td")
            if len(tds) != 4:
                continue
            fname = tds[0].find("a").text
            sha256 = tds[3].text
            if sha256 == "<directory>" or len(sha256) != 64:
                continue
            yield (fname, sha256)

    for filename, sha256 in remote_list():
        pkg_url = "/".join([repo_url, filename])
        dst_file = local_dir / filename
        dst_file_wip = local_dir / (".downloading." + filename)

        if dst_file.is_file():
            if not scan_futher:
                logging.info("Skipping {} without checking".format(filename))
                continue
            r = requests.head(pkg_url, allow_redirects=True, timeout=TIMEOUT_OPTION)
            len_avail = "content-length" in r.headers
            if len_avail:
                remote_filesize = int(r.headers["content-length"])
            remote_date = parsedate_to_datetime(r.headers["last-modified"])
            stat = dst_file.stat()
            local_filesize = stat.st_size
            local_mtime = stat.st_mtime

            # Do content verification on ~5% of files (see issue #25)
            if (
                (not len_avail or remote_filesize == local_filesize)
                and remote_date.timestamp() == local_mtime
                and (random.random() < 0.95 or sha256_check(dst_file, sha256))
            ):
                logging.info("Skipping {}".format(filename))

                # Stop the scanning if the most recent version is present
                if not full_scan:
                    logging.info("Stop the scanning")
                    scan_futher = False

                continue

            logging.info("Removing {}".format(filename))
            dst_file.unlink()

        for retry in range(3):
            logging.info("Downloading {}".format(filename))
            err = ""
            try:
                err = curl_download(pkg_url, dst_file_wip, sha256=sha256)
                if err is None:
                    dst_file_wip.rename(dst_file)
            except sp.CalledProcessError:
                err = "CalledProcessError"
            if err is None:
                break
            logging.error("Failed to download {}: {}".format(filename, err))


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--working-dir", default=WORKING_DIR)
    parser.add_argument(
        "--delete", action="store_true", help="delete unreferenced package files"
    )
    parser.add_argument(
        "--remove-legacy",
        action="store_true",
        help="delete legacy packages which have conda counterpart. Requires client conda >= 4.7.0",
    )
    args = parser.parse_args()

    if args.working_dir is None:
        raise Exception("Working Directory is None")

    working_dir = Path(args.working_dir)
    size_statistics = 0
    random.seed()

    success = True

    logging.info("Syncing installers...")
    for dist in ("archive", "miniconda"):
        remote_url = "{}/{}".format(CONDA_REPO_BASE_URL, dist)
        local_dir = working_dir / dist
        try:
            sync_installer(remote_url, local_dir)
            size_statistics += sum(
                f.stat().st_size for f in local_dir.glob("*") if f.is_file()
            )
        except Exception:
            logging.exception("Failed to sync conda installers: {}".format(dist))
            success = False

    for repo in CONDA_REPOS:
        for arch in CONDA_ARCHES:
            remote_url = "{}/pkgs/{}/{}".format(CONDA_REPO_BASE_URL, repo, arch)
            local_dir = working_dir / "pkgs" / repo / arch

            try:
                with tempfile.TemporaryDirectory() as tmpdir:
                    size_statistics += sync_repo(
                        remote_url, local_dir, Path(tmpdir), args.delete, args.remove_legacy
                    )
            except Exception:
                logging.exception("Failed to sync conda repo: {}/{}".format(repo, arch))
                # Nonexistent arches return 404 or empty repodata and skip inside sync_repo
                success = False

    for repo in CONDA_CLOUD_REPOS:
        remote_url = "{}/{}".format(CONDA_CLOUD_BASE_URL, repo)
        local_dir = working_dir / "cloud" / repo

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                size_statistics += sync_repo(
                    remote_url, local_dir, Path(tmpdir), args.delete, args.remove_legacy
                )
        except Exception:
            logging.exception("Failed to sync conda cloud repo: {}".format(repo))
            success = False

    print("Total size is", sizeof_fmt(size_statistics, suffix=""))
    if not success:
        sys.exit(1)


if __name__ == "__main__":
    main()

# vim: ts=4 sw=4 sts=4 expandtab
