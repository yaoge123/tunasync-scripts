#!/usr/bin/env python3
import hashlib
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

UA = 'NJU-Mirror (https://mirror.nju.edu.cn)'
API_URL = 'https://www.php.net/releases/index.php'
DIST_URL = 'https://www.php.net/distributions/'
TIMEOUT = 120
RETRIES = 3

WORKING_DIR = Path(os.environ['TUNASYNC_WORKING_DIR'])

# php.net is behind BunnyCDN; its IPv4 node is unreachable/slow from here,
# so try IPv6 addresses first (IPv4 remains as fallback).
_getaddrinfo = socket.getaddrinfo


def _ipv6_first(*args, **kwargs):
    res = _getaddrinfo(*args, **kwargs)
    res.sort(key=lambda r: r[0] != socket.AF_INET6)
    return res


socket.getaddrinfo = _ipv6_first


def get_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.load(r)


def remote_filelist():
    files = {}
    top = get_json(f'{API_URL}?json&max=1')
    lines = set()
    for rel in top.values():
        lines.update(rel.get('supported_versions') or [])
    for line in sorted(lines):
        rel = get_json(f'{API_URL}?json&version={line}')
        for src in rel.get('source', []):
            if 'sha256' not in src:
                continue
            filename = src['filename']
            # Only accept plain basenames: a name containing '/' or '..'
            # could escape WORKING_DIR when used to build local paths.
            if '/' in filename or '..' in filename:
                print(f'WARN: ignoring suspicious filename {filename!r}',
                      flush=True)
                continue
            files[filename] = src['sha256']
    return files


def download(filename, sha256):
    dst = WORKING_DIR / filename
    tmp = dst.with_name(dst.name + '.tmp')
    for attempt in range(1, RETRIES + 1):
        try:
            req = urllib.request.Request(DIST_URL + filename,
                                         headers={'User-Agent': UA})
            h = hashlib.sha256()
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r, \
                    open(tmp, 'wb') as f:
                while chunk := r.read(1024 ** 2):
                    f.write(chunk)
                    h.update(chunk)
            if h.hexdigest() != sha256:
                raise Exception(f'sha256 mismatch: got {h.hexdigest()}')
            os.rename(tmp, dst)
            return True
        except Exception as e:
            print(f'failed {filename} (attempt {attempt}/{RETRIES}): {e}',
                  flush=True)
            tmp.unlink(missing_ok=True)
    return False


def download_asc(filename):
    # .asc signatures are not in the JSON API; they are optional, so failures
    # (including 404) never affect the run result.
    dst = WORKING_DIR / (filename + '.asc')
    if dst.is_file() and dst.stat().st_size > 0:
        return
    tmp = dst.with_name(dst.name + '.tmp')
    try:
        req = urllib.request.Request(DIST_URL + filename + '.asc',
                                     headers={'User-Agent': UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r, \
                open(tmp, 'wb') as f:
            f.write(r.read())
        os.rename(tmp, dst)
        print(f'downloaded {filename}.asc', flush=True)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f'WARN: {filename}.asc: {e}', flush=True)
        tmp.unlink(missing_ok=True)
    except Exception as e:
        print(f'WARN: {filename}.asc: {e}', flush=True)
        tmp.unlink(missing_ok=True)


def local_ok(dst, sha256):
    # A non-empty local file is only trusted if its hash matches what the
    # API published; truncated/corrupted leftovers get re-downloaded.
    if not dst.is_file() or dst.stat().st_size == 0:
        return False
    h = hashlib.sha256()
    with open(dst, 'rb') as f:
        while chunk := f.read(1024 ** 2):
            h.update(chunk)
    if h.hexdigest() != sha256:
        print(f'WARN: {dst.name} exists but sha256 mismatch, re-downloading',
              flush=True)
        return False
    return True


def main():
    files = remote_filelist()
    downloaded, skipped, failed = 0, 0, 0
    for filename, sha256 in sorted(files.items()):
        dst = WORKING_DIR / filename
        if local_ok(dst, sha256):
            print(f'skipping {filename}', flush=True)
            skipped += 1
        else:
            print(f'downloading {filename}', flush=True)
            if download(filename, sha256):
                downloaded += 1
            else:
                print(f'ERROR: giving up on {filename}', flush=True)
                failed += 1
        if failed == 0 or dst.is_file():
            download_asc(filename)
    print(f'downloaded: {downloaded}, skipped: {skipped}, failed: {failed}',
          flush=True)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
