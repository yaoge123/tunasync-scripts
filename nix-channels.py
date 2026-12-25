#!/usr/bin/env python3
import bz2
import certifi
import hashlib
import http.client
import json
import logging
import lzma
import minio
import os
import pytz
import re
import requests
import ssl
import subprocess
import sys
import tempfile
import time
import urllib3

from pyquery import PyQuery as pq
from datetime import datetime, timedelta
from pathlib import Path
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait

from minio.credentials import Credentials, Static

from urllib3.util.retry import Retry

### Config

if len(sys.argv) > 1 and sys.argv[1] == '--ustc':
    # Mode for https://github.com/ustclug/ustcmirror-images
    UPSTREAM_URL = os.getenv("NIX_MIRROR_UPSTREAM", 'https://nixos.org/channels')
    MIRROR_BASE_URL = os.getenv("NIX_MIRROR_BASE_URL", 'https://mirrors.ustc.edu.cn/nix-channels')
    WORKING_DIR = os.getenv("TO", 'working-channels')
else:
    UPSTREAM_URL = os.getenv("TUNASYNC_UPSTREAM_URL", 'https://nixos.org/channels')
    MIRROR_BASE_URL = os.getenv("MIRROR_BASE_URL", 'https://mirrors.tuna.tsinghua.edu.cn/nix-channels')
    WORKING_DIR = os.getenv("TUNASYNC_WORKING_DIR", 'working-channels')

PATH_BATCH = int(os.getenv('NIX_MIRROR_PATH_BATCH', 8192))
THREADS = int(os.getenv('NIX_MIRROR_THREADS', 10))
GC_THREADS = int(os.getenv('NIX_MIRROR_GC_THREADS', 32))
DELETE_OLD = os.getenv('NIX_MIRROR_DELETE_OLD', '1') == '1'
RETAIN_DAYS = float(os.getenv('NIX_MIRROR_RETAIN_DAYS', 30))
CLONE_SINCE_DAYS = float(os.getenv('NIX_MIRROR_CLONE_SINCE_DAYS', 360))
BACKFILL = os.getenv('NIX_MIRROR_BACKFILL', '0') == '1'
BACKFILL_THREADS = int(os.getenv('NIX_MIRROR_BACKFILL_THREADS', THREADS))

STORE_DIR = 'store'
RELEASES_DIR = 'releases'

# Channels that have not updated since migration to Netlify [1] are assumed to
# be too old and defunct.
#
# [1]: https://discourse.nixos.org/t/announcement-moving-nixos-org-to-netlify/6212
CLONE_SINCE = datetime.now(pytz.utc) - timedelta(days=CLONE_SINCE_DAYS)
TIMEOUT = 60

NIX_CONNECT_TIMEOUT = 15
NIX_STALLED_DOWNLOAD_TIMEOUT = 60
NIX_DOWNLOAD_ATTEMPTS = 3
NIX_PATH_INFO_ATTEMPTS = 3

S3_CONNECT_TIMEOUT = 30
S3_READ_TIMEOUT = 60
S3_ATTEMPTS = 3

S3_TRANSIENT_ERRORS = (
    urllib3.exceptions.HTTPError,
    ConnectionError,
    TimeoutError,
    ssl.SSLError,
    http.client.HTTPException,
)

working_dir = Path(WORKING_DIR)

# `nix copy` uses a cache database
# TODO Should we expose this directory?
os.environ['XDG_CACHE_HOME'] = str((working_dir / '.cache').resolve())

nix_store_dest = f'file://{(working_dir / STORE_DIR).resolve()}'

binary_cache_url = f'{MIRROR_BASE_URL}/{STORE_DIR}'

session = requests.Session()
retries = Retry(total=5, backoff_factor=1, status_forcelist=[ 502, 503, 504 ])
retry_adapter = requests.adapters.HTTPAdapter(max_retries=retries)
session.mount('http://', retry_adapter)
session.mount('https://', retry_adapter)

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)-8s %(message)s'
)

# Set this to True if some sub-process failed
# Don't forget 'global failure'
failure = False

def http_get(*args, **kwargs):
    return session.get(*args, timeout=TIMEOUT, **kwargs)

# Adapted from anaconda.py

def file_sha256(dest):
    m = hashlib.sha256()
    with dest.open('rb') as f:
        while True:
            buf = f.read(1*1024*1024)
            if not buf:
                break
            m.update(buf)
    return m.hexdigest()

def atomic_write_file(dest, contents):
    tmp_dest = dest.parent / f'.{dest.name}.tmp'
    with tmp_dest.open('w') as f:
        f.write(contents)
    tmp_dest.rename(dest)

class WrongSize(RuntimeError):
    def __init__(self, expected, actual):
        super().__init__(f'Wrong file size: expected {expected}, actual {actual}')
        self.actual = actual
        self.expected = expected

def download(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    download_dest = dest.parent / f'.{dest.name}.tmp'

    retry = retries

    while True:
        with http_get(url, stream=True) as res:
            res.raise_for_status()
            try:
                with download_dest.open('wb') as f:
                    for chunk in res.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
                actual_size = download_dest.stat().st_size
                if 'Content-Length' in res.headers:
                    expected_size = int(res.headers['Content-Length'])
                    if actual_size != expected_size:
                        raise WrongSize(expected=expected_size, actual=actual_size)

                break
            except (requests.exceptions.ConnectionError, WrongSize) as e:
                logging.warning(e)
                next_retry = retry.increment(
                    method='GET',
                    url=url,
                    error=e
                )
                if next_retry is None:
                    global failure
                    failure = True
                    raise e
                else:
                    retry = next_retry
                    logging.warning(f'Retrying download: {retry}')

    download_dest.rename(dest)

credentials = Credentials(provider=Static())
s3_client_class = urllib3.PoolManager
s3_client_args = []
s3_proxy = requests.utils.get_environ_proxies('https://s3.amazonaws.com').get('https')
if s3_proxy:
    s3_client_class = urllib3.ProxyManager
    s3_client_args = [s3_proxy]

s3_http_client = s3_client_class(
    *s3_client_args,
    timeout=urllib3.Timeout(connect=S3_CONNECT_TIMEOUT, read=S3_READ_TIMEOUT),
    retries=Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=frozenset(['GET', 'HEAD']),
    ),
    cert_reqs='CERT_REQUIRED',
    ca_certs=os.environ.get('SSL_CERT_FILE') or certifi.where(),
)
client = minio.Minio(
    's3.amazonaws.com',
    credentials=credentials,
    http_client=s3_http_client,
)

def s3_retry(func, description):
    for attempt in range(1, S3_ATTEMPTS + 1):
        try:
            return func()
        except S3_TRANSIENT_ERRORS as e:
            if attempt == S3_ATTEMPTS:
                raise
            delay = 2 * attempt
            logging.warning(
                f'  - S3 {description} failed ({type(e).__name__}: {str(e)[:200]}), '
                f'retrying in {delay}s ({attempt}/{S3_ATTEMPTS - 1})'
            )
            time.sleep(delay)

def get_channels():
    objects = s3_retry(
        lambda: list(client.list_objects_v2('nix-channels')),
        'list_objects_v2',
    )
    return [
        (x.object_name, x.last_modified)
        for x in objects
        if re.fullmatch(r'(nixos|nixpkgs)-.+[^/]', x.object_name)
    ]

def clone_channels():
    global failure
    logging.info(f'- Fetching channels')

    channels_to_update = []

    working_dir.mkdir(parents=True, exist_ok=True)

    for channel, chan_updated in get_channels():
        chan_path = working_dir / channel

        # Old channels, little value in cloning and format changes
        if chan_updated < CLONE_SINCE:
            continue

        try:
            chan_obj = s3_retry(
                lambda: client.get_object('nix-channels', channel),
                f'get_object {channel}',
            )
        except S3_TRANSIENT_ERRORS as e:
            failure = True
            logging.error(
                f'  - Failed to get {channel} from S3 after {S3_ATTEMPTS} attempts: '
                f'{type(e).__name__}: {str(e)[:200]}'
            )
            continue

        try:
            chan_location = chan_obj.headers['x-amz-website-redirect-location']
        finally:
            if hasattr(chan_obj, 'release_conn'):
                chan_obj.release_conn()

        chan_release = chan_location.split('/')[-1]

        release_target = f'{RELEASES_DIR}/{channel}@{chan_release}'

        release_path = working_dir / release_target

        if chan_path.is_symlink() \
            and os.readlink(str(chan_path)) == release_target:
            continue

        chan_path_update = working_dir / f'.{channel}.update'

        if chan_path_update.is_symlink() \
            and os.readlink(str(chan_path_update)) == release_target:
            channels_to_update.append(channel)
            logging.info(f'  - {channel} ready to update to {chan_release}')
            continue

        logging.info(f'  - {channel} -> {chan_release}')

        release_res = http_get(chan_location)
        if release_res.status_code == 404:
            logging.warning(f'    - Not found')
            continue

        release_res.raise_for_status()
        node = pq(release_res.text)

        tagline = node('p').text()

        # Examples:
        #
        # Released on yyyy-mm-dd hh:mm:ss UTC from Git commit ...
        # Released on yyyy-mm-dd hh:mm:ss from ...
        tagline_res = re.match(r'^Released on (.+?) (?:UTC )?from', tagline)

        if tagline_res is None:
            logging.warning(f'    - Invalid tagline: {tagline}')
            continue

        released_time = tagline_res[1]

        release_path.mkdir(parents=True, exist_ok=True)

        with (release_path / '.released-time').open('w') as f:
            f.write(released_time)

        logging.info(f'    - Downloading files')

        has_hash_fail = False

        for row in node('tr'):
            td = pq(row)('td')
            if len(td) != 3:
                continue
            file_name, _file_size, file_hash = (pq(x).text() for x in td)

            if file_name.endswith('.ova') or file_name.endswith('.iso'):
                # Skip images
                pass
            elif (release_path / file_name).exists() \
                and file_sha256(release_path / file_name) == file_hash:
                logging.info(f'      - {file_name} (existing)')
            else:
                if file_name == 'binary-cache-url':
                    logging.info(f'      - binary-cache-url (redirected)')
                    dest = '.original-binary-cache-url'
                else:
                    logging.info(f'      - {file_name}')
                    dest = file_name

                download(f'{chan_location}/{file_name}', release_path / dest)
                if file_sha256(release_path / dest) != file_hash:
                    failure = True

                    has_hash_fail = True
                    logging.error(f'        Wrong hash!')
                    logging.error(f'        - expected {file_hash}')
                    logging.error(f'        - got      {hash}')

        logging.info('    - Writing binary-cache-url')
        (release_path / 'binary-cache-url').write_text(binary_cache_url)

        if has_hash_fail:
            logging.warning('    - Found bad files. Not updating symlink.')
        else:
            channels_to_update.append(channel)
            if chan_path_update.exists():
                chan_path_update.unlink()
            chan_path_update.symlink_to(release_target)

            logging.info(f'    - Symlink updated')

    return channels_to_update

def hash_part(path):
    return path.split('/')[-1].split('-', 1)[0]

def read_release_paths(release):
    with lzma.open(str(release / 'store-paths.xz')) as f:
        paths = [ path.rstrip() for path in f ]

    # Workaround to temporarily fix https://github.com/tuna/issues/issues/1855
    return [
        path
        for path in paths
        if b'texlive-2022-env-man' not in path
            and b'texlive-2022-env-info' not in path
    ]

def stat_paths_chunk(store_dir_str, chunk):
    present = []
    missing = []
    for path in chunk:
        narinfo_name = f'{hash_part(path.decode())}.narinfo'
        if os.path.isfile(os.path.join(store_dir_str, narinfo_name)):
            present.append(path)
        else:
            missing.append(path)
    return present, missing

def select_alive_releases():
    """Release dirs whose store paths stay mirrored. Shared by backfill
    and garbage_collect so both always cover the same releases."""
    time_threshold = datetime.now(pytz.utc) - timedelta(days=RETAIN_DAYS)

    last_updated = {}
    latest = {}
    alive = set()

    for release in (working_dir / RELEASES_DIR).iterdir():
        # This release never finished downloading
        if not (release / 'binary-cache-url').exists(): continue

        channel = release.name.split('@')[0]
        date_str = (release / '.released-time').read_text()
        date_match = re.match(r'\d+-\d+-\d+ \d+:\d+:\d+', date_str)
        assert date_match is not None, f'Release {release!r} has invalid time {date_str!r}'
        date_str = date_match[0]
        released_date = datetime.strptime(date_str, '%Y-%m-%d %H:%M:%S').replace(tzinfo=pytz.utc)

        # Very old channel version, ignore for GC
        if released_date < CLONE_SINCE:
            continue

        if released_date >= time_threshold:
            alive.add(release)

        if channel not in last_updated \
            or last_updated[channel] < released_date:
            last_updated[channel] = released_date
            latest[channel] = release

    alive.update(latest.values())

    logging.info(f'  - {len(alive)} releases alive')

    return sorted(alive, key=lambda release: release.name)

def nix_path_info(upstream_binary_cache, batch, context):
    cmd = [
        'nix', 'path-info',
        '--store', upstream_binary_cache,
        '--option', 'connect-timeout', str(NIX_CONNECT_TIMEOUT),
        '--option', 'stalled-download-timeout', str(NIX_STALLED_DOWNLOAD_TIMEOUT),
        '--option', 'download-attempts', str(NIX_DOWNLOAD_ATTEMPTS),
        '--recursive', '--json'
    ] + batch

    for attempt in range(1, NIX_PATH_INFO_ATTEMPTS + 1):
        process = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if process.returncode == 0:
            try:
                return json.loads(process.stdout)
            except ValueError as e:
                reason = f'invalid JSON output: {e}'
                stderr_summary = ''
        else:
            reason = f'exit status {process.returncode}'
            stderr_text = process.stderr.decode('utf-8', errors='replace')
            lines = [line for line in stderr_text.splitlines() if line.strip()]
            stderr_summary = '\n'.join(f'      {line}' for line in lines[-10:])[-2000:]

        if attempt < NIX_PATH_INFO_ATTEMPTS:
            delay = 5 * attempt
            logging.warning(
                f'    - nix path-info failed for {context} ({reason}), '
                f'retrying in {delay}s ({attempt}/{NIX_PATH_INFO_ATTEMPTS - 1})'
            )
            if stderr_summary:
                logging.warning(f'    - stderr tail:\n{stderr_summary}')
            time.sleep(delay)
        else:
            logging.error(
                f'    - nix path-info failed for {context} '
                f'after {NIX_PATH_INFO_ATTEMPTS} attempts ({reason})'
            )
            if stderr_summary:
                logging.error(f'    - stderr tail:\n{stderr_summary}')

    return None

def update_channels(channels):
    logging.info(f'- Updating binary cache')

    has_cache_info = False
    all_succeeded = True

    for channel in channels:
        logging.info(f'  - {channel}')

        chan_path = working_dir / channel
        chan_path_update = working_dir / f'.{channel}.update'

        upstream_binary_cache = (chan_path_update / '.original-binary-cache-url').read_text()
        upstream_binary_cache = upstream_binary_cache.rstrip('/')

        # All the channels should have https://cache.nixos.org as binary cache
        # URL. We download nix-cache-info here (once per sync) to avoid
        # hard-coding it, and in case it changes.
        if not has_cache_info:
            info_file = 'nix-cache-info'
            logging.info(f'    - Downloading {info_file}')
            download(
                f'{upstream_binary_cache}/{info_file}',
                working_dir / STORE_DIR / info_file
            )
            has_cache_info = True

        with lzma.open(str(chan_path_update / 'store-paths.xz')) as f:
            paths = [ path.rstrip() for path in f ]

        logging.info(f'    - {len(paths)} paths listed')

        todo = []
        seen_paths = set()
        channel_failure = False

        # Workaround to temporarily fix https://github.com/tuna/issues/issues/1855
        paths = [
            path
            for path in paths
            if b'texlive-2022-env-man' not in path
                and b'texlive-2022-env-info' not in path
        ]

        # Batch paths to avoid E2BIG

        for i in range(0, len(paths), PATH_BATCH):
            batch = paths[i : i + PATH_BATCH]
            infos = nix_path_info(
                upstream_binary_cache,
                batch,
                context=f'{channel} batch {i // PATH_BATCH + 1} ({len(batch)} paths)',
            )
            if infos is None:
                channel_failure = True
                break
            for info in infos:
                ha = hash_part(info['path'])
                one_todo = [
                    name
                    for name in [info['url'], f'{ha}.narinfo']
                    if name not in seen_paths
                ]
                seen_paths.update(one_todo)
                if one_todo:
                    todo.append(one_todo)
        else:
            logging.info(f'    - {len(todo)} paths to download')

            digits = len(str(len(todo)))

            def try_mirror(index, paths):
                index += 1
                prefix = f'[{str(index).rjust(digits)}/{len(todo)}]'
                try:
                    for path in paths:
                        url = f'{upstream_binary_cache}/{path}'
                        dest = working_dir / STORE_DIR / path
                        if dest.exists(): continue
                        download(url, dest)
                        logging.info(f'    - {prefix} {path}')
                    return True
                except (requests.exceptions.ConnectionError, WrongSize):
                    return False

            with ThreadPoolExecutor(max_workers=THREADS) as executor:
                results = executor.map(
                    lambda job: try_mirror(*job),
                    enumerate(todo)
                )
                if not all(results):
                    channel_failure = True

        if channel_failure:
            all_succeeded = False
            logging.info(f'    - Finished with errors, not updating symlink')
        else:
            chan_path_update.rename(chan_path)
            logging.info(f'    - Finished with success, symlink updated')

    return all_succeeded

def parse_narinfo(narinfo):
    res = {}
    for line in narinfo.splitlines():
        key, value = line.split(': ', 1)
        res[key] = value
    return res

NIX_BASE32 = '0123456789abcdfghijklmnpqrsvwxyz'

def nix_base32_decode(value):
    # nix base32 prints the digest least-significant byte first
    decoded = 0
    for char in value:
        decoded = decoded * 32 + NIX_BASE32.index(char)
    return decoded.to_bytes(32, 'big')[::-1]

class WrongFileHash(RuntimeError):
    pass


def check_file_hash(dest, narinfo):
    # The narinfo publishes the hash of the compressed NAR as served;
    # verify it before the narinfo referencing the NAR is published.
    file_hash = narinfo.get('FileHash')
    if file_hash is None:
        return
    algo, _, expected = file_hash.partition(':')
    if algo != 'sha256':
        raise RuntimeError(f'unsupported FileHash algorithm for {dest.name}: {file_hash}')
    actual = file_sha256(dest)
    if actual != nix_base32_decode(expected).hex():
        raise WrongFileHash(f'Wrong hash for {dest.name}: expected {file_hash}, got sha256:{actual}')


def nar_digest(dest, compression):
    digest = hashlib.sha256()
    size = 0

    def consume(stream):
        nonlocal size
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)

    if compression == 'none':
        with dest.open('rb') as f:
            consume(f)
    elif compression == 'xz':
        with lzma.open(dest, 'rb') as f:
            consume(f)
    elif compression == 'bzip2':
        with bz2.open(dest, 'rb') as f:
            consume(f)
    elif compression == 'zstd':
        try:
            process = subprocess.Popen(
                ['zstd', '-q', '-d', '-c', str(dest)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except FileNotFoundError:
            raise RuntimeError('zstd command is required to verify recompressed zstd NARs')
        consume(process.stdout)
        _, stderr = process.communicate()
        if process.returncode != 0:
            raise RuntimeError(f'cannot decompress {dest.name}: {stderr.decode().strip()}')
    else:
        raise RuntimeError(f'unsupported NAR compression for {dest.name}: {compression}')
    return digest.hexdigest(), size


def check_nar(dest, narinfo):
    if narinfo.get('FileHash'):
        try:
            check_file_hash(dest, narinfo)
            return
        except WrongFileHash:
            pass

    nar_hash = narinfo.get('NarHash')
    if not nar_hash:
        raise RuntimeError(f'{dest.name} has neither a matching FileHash nor a NarHash')
    algo, _, expected = nar_hash.partition(':')
    if algo != 'sha256':
        raise RuntimeError(f'unsupported NarHash algorithm for {dest.name}: {nar_hash}')
    compression = narinfo.get('Compression') or 'bzip2'
    actual, size = nar_digest(dest, compression)
    expected_size = int(narinfo['NarSize'])
    if actual != nix_base32_decode(expected).hex() or size != expected_size:
        raise WrongFileHash(
            f'Wrong NAR hash/size for {dest.name}: expected {nar_hash}/{expected_size}, '
            f'got sha256:{actual}/{size}'
        )


def ensure_nar(url, dest, narinfo):
    if dest.exists():
        try:
            check_nar(dest, narinfo)
            return False
        except WrongFileHash:
            logging.warning(f'  - replacing corrupt existing NAR {dest.name}')

    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        fd, tmp_name = tempfile.mkstemp(prefix=f'.{dest.name}.backfill-', dir=dest.parent)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            download(url, tmp)
            check_nar(tmp, narinfo)
            tmp.replace(dest)
            return True
        except WrongFileHash:
            if attempt == 2:
                raise
            logging.warning(f'  - NAR hash mismatch for {dest.name}, retrying ({attempt + 1}/3)')
        finally:
            tmp.unlink(missing_ok=True)
            tmp.with_name(f'.{tmp.name}.tmp').unlink(missing_ok=True)
    raise AssertionError('unreachable')

def read_source_cache(release):
    # Like update_channels, the upstream cache is taken from the release
    # metadata recorded at clone time; there is deliberately no fallback:
    # a release without a usable source cache must fail instead of
    # silently guessing one.
    cache_file = release / '.original-binary-cache-url'
    if not cache_file.exists():
        raise RuntimeError(f'{release.name}: missing .original-binary-cache-url, cannot backfill')
    cache = cache_file.read_text().strip().rstrip('/')
    if not cache.startswith(('http://', 'https://')):
        raise RuntimeError(f'{release.name}: invalid .original-binary-cache-url: {cache!r}')
    return cache

def backfill():
    logging.info('- Backfilling missing narinfos from upstream caches')

    started = time.monotonic()
    alive = select_alive_releases()
    store_dir_str = str(working_dir / STORE_DIR)
    store_root = (working_dir / STORE_DIR).resolve()

    seen = set()
    queue = deque()

    # Find the store paths of all alive releases whose narinfo is not
    # mirrored yet, using the same release set, path filter and bounded
    # pool as garbage_collect.
    with ThreadPoolExecutor(max_workers=GC_THREADS) as executor:
        future_releases = {
            executor.submit(read_release_paths, release): release
            for release in alive
        }
        release_paths = {}
        for future in as_completed(future_releases):
            release_paths[future_releases[future]] = future.result()

        for release in alive:
            paths = release_paths[release]
            chunks = (
                paths[i : i + PATH_BATCH]
                for i in range(0, len(paths), PATH_BATCH)
            )
            release_new = []
            for _, chunk_missing in executor.map(
                lambda chunk: stat_paths_chunk(store_dir_str, chunk), chunks):
                for path in chunk_missing:
                    hash = hash_part(path.decode())
                    if hash not in seen:
                        seen.add(hash)
                        release_new.append((hash, path.decode()))

            if not release_new:
                continue

            cache = read_source_cache(release)
            for hash, path in release_new:
                queue.append((hash, cache, path))

    logging.info(f'  - {len(queue)} alive store paths missing local narinfo')

    processed = 0
    backfilled = 0
    nars_downloaded = 0
    nars_existing = 0
    refs_added = 0
    upstream_missing = 0
    upstream_missing_samples = []
    upstream_invalid = 0
    upstream_invalid_samples = []

    def backfill_one(hash, cache):
        res = http_get(f'{cache}/{hash}.narinfo')
        if res.status_code == 404:
            return None, None
        res.raise_for_status()
        narinfo = parse_narinfo(res.text)
        if 'URL' not in narinfo:
            raise RuntimeError(f'{cache}/{hash}.narinfo has no URL field')
        dest = (store_root / narinfo['URL']).resolve()
        try:
            dest.relative_to(store_root)
        except ValueError:
            raise RuntimeError(f'{cache}/{hash}.narinfo has unsafe URL: {narinfo["URL"]!r}')
        try:
            downloaded = ensure_nar(f'{cache}/{narinfo["URL"]}', dest, narinfo)
        except WrongFileHash:
            logging.warning(f'  - skipping {hash}.narinfo after repeated NAR hash mismatch')
            return None, 'hash_mismatch'
        nar_status = 'downloaded' if downloaded else None
        # Publish the narinfo only after its NAR is mirrored locally, so a
        # crash can never leave a narinfo whose NAR is absent.
        atomic_write_file(working_dir / STORE_DIR / f'{hash}.narinfo', res.text)
        return narinfo, nar_status

    # A path is queued at most once (seen); each task fetches its narinfo,
    # downloads the NAR if needed, then publishes the narinfo and returns
    # its References for the closure walk. Upstream 404s and isolated repeated
    # hash mismatches stay local-absent; network and other errors abort before
    # garbage_collect is reached. A mismatch cap catches systematic failures.
    pending = {}
    with ThreadPoolExecutor(max_workers=BACKFILL_THREADS) as executor:
        while queue or pending:
            while queue and len(pending) < BACKFILL_THREADS * 4:
                hash, cache, path = queue.popleft()
                future = executor.submit(backfill_one, hash, cache)
                pending[future] = (hash, cache, path)

            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                hash, cache, origin = pending.pop(future)
                narinfo, nar_status = future.result()
                processed += 1
                if narinfo is None:
                    if nar_status == 'hash_mismatch':
                        upstream_invalid += 1
                        if len(upstream_invalid_samples) < 10:
                            upstream_invalid_samples.append(origin)
                        if upstream_invalid > max(100, processed // 100):
                            raise RuntimeError('upstream NAR hash mismatches exceed 1%; aborting before GC')
                    else:
                        upstream_missing += 1
                        if len(upstream_missing_samples) < 10:
                            upstream_missing_samples.append(origin)
                else:
                    backfilled += 1
                    if nar_status == 'downloaded':
                        nars_downloaded += 1
                    else:
                        nars_existing += 1
                    for ref in narinfo.get('References', '').split():
                        ref_hash = hash_part(ref)
                        if ref_hash in seen:
                            continue
                        if os.path.isfile(os.path.join(store_dir_str, f'{ref_hash}.narinfo')):
                            continue
                        seen.add(ref_hash)
                        refs_added += 1
                        queue.append((ref_hash, cache, f'/nix/store/{ref}'))

                if processed % 2000 == 0:
                    logging.info(
                        f'  - backfill progress: {processed} processed, '
                        f'{backfilled} backfilled, {upstream_missing} missing '
                        f'upstream, {upstream_invalid} hash mismatches, queue {len(queue)}'
                    )

    if upstream_missing:
        logging.warning(f'  - {upstream_missing} store paths missing upstream, kept local-absent')
        for path in upstream_missing_samples:
            logging.warning(f'    - missing upstream: {path}')

    if upstream_invalid:
        logging.warning(f'  - {upstream_invalid} store paths have inconsistent upstream NAR hashes')
        for path in upstream_invalid_samples:
            logging.warning(f'    - hash mismatch upstream: {path}')

    logging.info(
        f'  - backfilled {backfilled} narinfos ({nars_downloaded} NARs '
        f'downloaded, {nars_existing} already present), {refs_added} '
        f'referenced paths queued, {upstream_invalid} upstream hash mismatches, '
        f'in {time.monotonic() - started:.1f}s'
    )

def garbage_collect():
    logging.info(f'- Collecting garbage')

    sorted_alive = select_alive_releases()

    store_dir_str = str(working_dir / STORE_DIR)

    releases_paths = []
    missing_narinfo = set()

    # Reading and parsing millions of tiny narinfos is the bottleneck of
    # the collection, so all reads and existence checks run in a bounded
    # pool of worker threads. Every result is applied on this thread; any
    # read or parse failure therefore aborts the run before the deletion
    # sweeps below are reached.
    with ThreadPoolExecutor(max_workers=GC_THREADS) as executor:

        # Decompress the store path lists of all alive releases at once;
        # lzma decompression releases the GIL.
        release_paths = {}
        future_releases = {
            executor.submit(read_release_paths, release): release
            for release in sorted_alive
        }
        for future in as_completed(future_releases):
            release_paths[future_releases[future]] = future.result()

        # Store paths whose narinfo has never been mirrored (or was already
        # collected) cannot take part in the closure computation: nix
        # path-info aborts a batch when any queried path is invalid. Drop
        # them up-front so they only affect their own files, never the
        # files of paths that are present locally.
        for release in sorted_alive:
            paths = release_paths[release]
            chunks = (
                paths[i : i + PATH_BATCH]
                for i in range(0, len(paths), PATH_BATCH)
            )
            present = []
            for chunk_present, chunk_missing in executor.map(
                lambda chunk: stat_paths_chunk(store_dir_str, chunk), chunks):
                present.extend(chunk_present)
                for path in chunk_missing:
                    missing_narinfo.add(path.decode())
            releases_paths.append((release, present))

        if missing_narinfo:
            logging.warning(
                f'  - {len(missing_narinfo)} alive store paths have no local '
                'narinfo; excluded from the closure, their nar files may be '
                'garbage collected'
            )
            for path in sorted(missing_narinfo)[:10]:
                logging.warning(f'    - missing narinfo: {path}')

        present_paths = sum(len(paths) for _, paths in releases_paths)
        logging.info(f'  - {present_paths} alive store paths with local narinfo')

        # The closure is computed by walking the References of the local
        # narinfos. nix path-info cannot be used here: it aborts the whole
        # invocation, printing nothing, as soon as any store path (even a
        # mere dependency) has no local narinfo, so it would either fail
        # this job forever or, if its errors were ignored, silently
        # undercount the closure and delete files that are still needed.
        closure = set()
        closure_nar = set()
        checked_refs = set()

        def read_closure_narinfo(hash):
            narinfo_file = f'{hash}.narinfo'
            try:
                with open(os.path.join(store_dir_str, narinfo_file)) as f:
                    narinfo = parse_narinfo(f.read())
            except Exception as e:
                logging.error(f'  - cannot read local narinfo {narinfo_file}: {e}')
                raise RuntimeError(f'cannot read local narinfo {narinfo_file}; aborting garbage collection')
            if 'URL' not in narinfo:
                logging.error(f'  - local narinfo {narinfo_file} has no URL field')
                raise RuntimeError(f'local narinfo {narinfo_file} is unusable; aborting garbage collection')
            return narinfo['URL'], narinfo.get('References', '').split()

        def narinfo_exists(hash):
            return os.path.isfile(os.path.join(store_dir_str, f'{hash}.narinfo'))

        for release, paths in releases_paths:
            started = time.monotonic()
            before = len(closure)

            queue = deque()
            for path in paths:
                hash = hash_part(path.decode())
                if hash not in closure:
                    closure.add(hash)
                    queue.append(hash)

            done = 0
            while queue:
                chunk = []
                while queue and len(chunk) < PATH_BATCH:
                    chunk.append(queue.popleft())
                done += len(chunk)

                future_hashes = {
                    executor.submit(read_closure_narinfo, hash): hash
                    for hash in chunk
                }
                candidates = []
                candidate_hashes = set()
                for future in as_completed(future_hashes):
                    url, refs = future.result()
                    closure_nar.add(url)
                    for ref in refs:
                        ref_hash = hash_part(ref)
                        if ref_hash in closure \
                            or ref_hash in checked_refs \
                            or ref_hash in candidate_hashes:
                            continue
                        candidate_hashes.add(ref_hash)
                        candidates.append((ref_hash, ref, future_hashes[future]))

                if candidates:
                    future_refs = {
                        executor.submit(narinfo_exists, ref_hash): (ref_hash, ref, referrer)
                        for ref_hash, ref, referrer in candidates
                    }
                    for future in as_completed(future_refs):
                        ref_hash, ref, referrer = future_refs[future]
                        if future.result():
                            closure.add(ref_hash)
                            queue.append(ref_hash)
                        else:
                            checked_refs.add(ref_hash)
                            full_path = f'/nix/store/{ref}'
                            if full_path not in missing_narinfo:
                                missing_narinfo.add(full_path)
                                logging.warning(f'    - missing narinfo: {full_path} (referenced by {referrer}.narinfo)')

                logging.info(f'    - closure of {release.name}: {done} processed, queue {len(queue)}, closure {len(closure)}')

            logging.info(f'  - {release.name}: closure {len(closure)} (+{len(closure) - before}) in {time.monotonic() - started:.1f}s')

        if not closure and sorted_alive:
            raise RuntimeError(
                f'closure of {len(sorted_alive)} alive releases is empty; '
                'aborting garbage collection to avoid deleting the whole store'
            )

        if missing_narinfo:
            logging.warning(
                f'  - total {len(missing_narinfo)} alive store paths without '
                'local narinfo were excluded from the closure'
            )

        logging.info(f'  - {len(closure)} narinfo files in closure')
        logging.info(f'  - {len(closure_nar)} nar files in closure')

        deleted_narinfo = 0
        deleted_nar = 0

        # Delete files that are not in the closure. The narinfo sweep reads
        # the URLs of unreachable files with the same bounded pool; the
        # deletions themselves are cheap unlinks and stay on this thread.
        def read_narinfo_url(narinfo_path):
            with open(narinfo_path) as f:
                return parse_narinfo(f.read())['URL']

        def delete_unreachable(future, narinfo_path):
            url = future.result()
            try:
                os.unlink(narinfo_path)
            except OSError:
                pass
            try:
                os.unlink(os.path.join(store_dir_str, url))
            except OSError:
                pass

        pending = deque()

        with os.scandir(store_dir_str) as entries:
            for entry in entries:
                if not entry.name.endswith('.narinfo'):
                    continue

                hash = entry.name.split('.narinfo', 1)[0]
                if hash in closure:
                    continue

                deleted_narinfo += 1

                if not DELETE_OLD:
                    continue

                pending.append(
                    (executor.submit(read_narinfo_url, entry.path), entry.path)
                )

                if len(pending) >= GC_THREADS * 4:
                    delete_unreachable(*pending.popleft())

        while pending:
            delete_unreachable(*pending.popleft())

        with os.scandir(os.path.join(store_dir_str, 'nar')) as entries:
            for entry in entries:
                if f'nar/{entry.name}' in closure_nar:
                    continue

                deleted_nar += 1

                if DELETE_OLD:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass

        if DELETE_OLD:
            logging.info(f'  - {deleted_narinfo} narinfo files deleted')
            logging.info(f'  - {deleted_nar} nar files deleted')
        else:
            logging.info(f'  - {deleted_narinfo} narinfo files unreachable')
            logging.info(f'  - {deleted_nar} nar files unreachable')

if __name__ == '__main__':
    if BACKFILL:
        backfill()
    garbage_collect()
    channels = clone_channels()
    channels_succeeded = update_channels(channels)
    if failure or not channels_succeeded:
        sys.exit(1)
