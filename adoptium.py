#!/usr/bin/env python3
import hashlib
import os
import sys
import subprocess as sp
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Set
from urllib.parse import urlsplit
import requests

DOWNLOAD_TIMEOUT = int(os.getenv('DOWNLOAD_TIMEOUT', '1800'))
BASE_PATH = os.getenv('TUNASYNC_WORKING_DIR')
BASE_URL = os.getenv('TUNASYNC_UPSTREAM_URL', "https://packages.adoptium.net/artifactory")
FEATURE_VERSIONS = [8, 11, 17, 21, 25]
USER_AGENT = 'tunasync-scripts (+https://github.com/tuna/tunasync-scripts)'
ADOPTIUM_PROXY = os.getenv('ADOPTIUM_PROXY', '')
API_RETRIES = 3
MAX_RETRY_DELAY = 30.0

def safe_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ''
    if parts.port:
        host = f"{host}:{parts.port}"
    return f"{parts.scheme}://{host}{parts.path}"

def describe_error(e: BaseException) -> str:
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code} (CF-RAY: {e.response.headers.get('CF-RAY', '-')})"
    return type(e).__name__

def get_proxies(use_proxy: bool):
    if use_proxy and ADOPTIUM_PROXY:
        return {'http': ADOPTIUM_PROXY, 'https': ADOPTIUM_PROXY}
    return None

def retry_delay(attempt: int, retry_after=None) -> float:
    delay = min(2.0 ** (attempt + 1), MAX_RETRY_DELAY)
    if retry_after:
        seconds = None
        try:
            seconds = float(retry_after)
        except (TypeError, ValueError):
            try:
                dt = parsedate_to_datetime(retry_after)
                seconds = (dt - datetime.now(timezone.utc)).total_seconds()
            except Exception:
                pass
        if seconds is not None:
            delay = max(delay, seconds)
    return min(max(delay, 0.0), MAX_RETRY_DELAY)

def fetch_release_list(ver: int, jvm_impl: str):
    url = f"https://api.adoptium.net/v3/assets/latest/{ver}/{jvm_impl}"
    for attempt in range(API_RETRIES + 1):
        use_proxy = attempt > 0
        try:
            r = requests.get(url, timeout=(30, 60),
                    headers={'User-Agent': USER_AGENT},
                    proxies=get_proxies(use_proxy))
            if r.status_code in (403, 429) or r.status_code >= 500:
                if attempt < API_RETRIES:
                    delay = retry_delay(attempt, r.headers.get('Retry-After'))
                    print(f"API {safe_url(url)} -> HTTP {r.status_code} "
                          f"(CF-RAY: {r.headers.get('CF-RAY', '-')}), "
                          f"retry {attempt + 1}/{API_RETRIES} in {delay:.1f}s", flush=True)
                    r.close()
                    time.sleep(delay)
                    continue
            r.raise_for_status()
            rel_list = r.json()
            if not isinstance(rel_list, list):
                raise ValueError(f"Unexpected API response type: {type(rel_list).__name__}")
            return rel_list
        except (requests.Timeout, requests.ConnectionError) as e:
            if attempt >= API_RETRIES:
                raise
            delay = retry_delay(attempt)
            print(f"API {safe_url(url)} failed: {describe_error(e)}, "
                  f"retry {attempt + 1}/{API_RETRIES} in {delay:.1f}s", flush=True)
            time.sleep(delay)
    raise RuntimeError("unreachable")

def download_file(url: str, dst_file: Path, use_proxy: bool = False)->bool:
    try:
        start = time.time()
        with requests.get(url, stream=True, timeout=(30, 60),
                headers={'User-Agent': USER_AGENT},
                proxies=get_proxies(use_proxy)) as r:
            r.raise_for_status()
            if 'last-modified' in r.headers:
                remote_ts = parsedate_to_datetime(
                    r.headers['last-modified']).timestamp()
            else: remote_ts = None

            with dst_file.open('wb') as f:
                for chunk in r.iter_content(chunk_size=1024**2):
                    if time.time() - start > DOWNLOAD_TIMEOUT:
                        raise TimeoutError("Download timeout")
                    if chunk:  # filter out keep-alive new chunks
                        f.write(chunk)
            if remote_ts is not None:
                os.utime(dst_file, (remote_ts, remote_ts))
        return True
    except Exception as e:
        print(f"Download error {safe_url(url)}: {describe_error(e)}", flush=True)
        if dst_file.is_file():
            dst_file.unlink()
    return False

def check_file(dest_filename: Path, pkg_checksum: str, size: int)->bool:
    if dest_filename.stat().st_size != size:
        print(f"Wrong size of {dest_filename}, expected {size}")
        return False
    sha = hashlib.sha256()
    with dest_filename.open("rb") as f:
        for block in iter(lambda: f.read(1024**2), b""):
            sha.update(block)
    if sha.hexdigest() != pkg_checksum:
        print(f"Invalid checksum of {dest_filename}, expected {pkg_checksum}")
        return False
    return True

def download_release(ver: int, jvm_impl: str, alive_files: Set[str])->bool:
    try:
        rel_list = fetch_release_list(ver, jvm_impl)
    except Exception as e:
        print(f"Failed to fetch API for {ver}/{jvm_impl}: {describe_error(e)}", flush=True)
        return False
    rel_path = Path(BASE_PATH) / str(ver)
    ok = True
    for rel in rel_list:
        binary = rel['binary']
        if binary['image_type'] not in ('jre', 'jdk'): continue
        dst_dir = rel_path / binary['image_type'] / binary['architecture'] / binary['os']
        dst_dir.mkdir(parents=True, exist_ok=True)
        for f in ('package', 'installer'):
            if f not in binary: continue
            meta = binary[f]
            filename, tmpfile = dst_dir / meta['name'], dst_dir / ('.' + meta['name'])
            alive_files.add(str(filename.relative_to(rel_path)))
            if filename.is_file() and filename.stat().st_size == meta['size']:
                print(f"Skiping {filename}")
                continue

            print(f"Downloading {tmpfile}", flush=True)
            try:
                for retry in range(3):
                    if download_file(meta['link'], tmpfile, use_proxy=retry > 0) and \
                        check_file(tmpfile, meta['checksum'], meta['size']):
                        tmpfile.rename(filename)
                        break
                    print(f"Attempt {retry + 1}/3 failed for {safe_url(meta['link'])}", flush=True)
                else:
                    print(f"Failed to download {safe_url(meta['link'])}", flush=True)
                    ok = False
            except Exception as e:
                print(f"Failed to process {meta.get('name', f)}: {describe_error(e)}", flush=True)
                ok = False
    return ok

def delete_old_files(ver: int, alive_files: Set[str]):
    rel_path = Path(BASE_PATH) / str(ver)
    on_disk = set([
        str(i.relative_to(rel_path)) for i in rel_path.glob('**/*.*')])
    deleting = on_disk - alive_files
    print(f"Deleting {len(deleting)} old files", flush=True)
    for i in deleting:
        print("Deleting", i)
        (rel_path/i).unlink()

def run_step(name: str, cmd)->bool:
    try:
        ret = sp.run(cmd, check=False)
    except Exception as e:
        print(f"{name} failed to run: {describe_error(e)}", flush=True)
        return False
    if ret.returncode != 0:
        print(f"{name} failed with exit code {ret.returncode}", flush=True)
        return False
    return True

def main()->int:
    here = Path(os.path.abspath(__file__)).parent
    failed = False
    # =================== standalone ==========================
    for v in FEATURE_VERSIONS:
        filelist = set()
        try:
            ok = download_release(v, 'hotspot', filelist)
        except Exception as e:
            print(f"Failed to sync version {v}: {describe_error(e)}", flush=True)
            ok = False
        if ok and filelist:
            delete_old_files(v, filelist)
        else:
            failed = True
            print(f"Skipping delete_old_files for {v} (ok={ok}, alive={len(filelist)})", flush=True)
    # =================== APT repos ==========================
    # "$apt_sync" --delete "${BASE_URL}/deb" @ubuntu-lts,@debian-current main amd64,armhf,arm64 "$BASE_PATH/deb"
    if run_step("APT", [str(here/"apt-sync.py"),
        '--delete',
        f'{BASE_URL}/deb',
        '@ubuntu-lts,@debian-current',
        'main',
        'amd64,armhf,arm64',
        f"{BASE_PATH}/deb"
        ]):
        print("APT finished", flush=True)
    else:
        failed = True

    # =================== YUM repos ==========================
    # "$yum_sync" "${BASE_URL}/rpm/rhel/@{os_ver}/@{arch}" 7-9 Adopitum x86_64,aarch64 "rhel@{os_ver}-@{arch}" "$BASE_PATH/rpm"
    yum_ok = True
    for repo in ('rhel', 'fedora'):
        os_list = '@rhel-current' if repo == 'rhel' else '@fedora-current'
        if not run_step(f"YUM ({repo})", [str(here/"yum-sync.py"),
            f'{BASE_URL}/rpm/{repo}/@{{os_ver}}/@{{arch}}',
            "--download-repodata",
            os_list,
            'Adoptium',
            'x86_64,aarch64',
            f"{repo}@{{os_ver}}-@{{arch}}",
            f"{BASE_PATH}/rpm"
            ]):
            yum_ok = False
            failed = True
    if yum_ok:
        print("YUM finished", flush=True)

    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
