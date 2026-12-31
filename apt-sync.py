#!/usr/bin/env python3
import argparse
import bz2
import gzip
import hashlib
import logging
import lzma
import os
import re
import shutil
import socket
import tempfile
import time
import traceback
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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

APT_SYNC_USER_AGENT = os.getenv("APT_SYNC_USER_AGENT", "APT-Mirror-Tool/1.0")
requests.utils.default_user_agent = lambda: APT_SYNC_USER_AGENT

# set preferred address family
import requests.packages.urllib3.util.connection as urllib3_cn

USE_ADDR_FAMILY = os.getenv("USE_ADDR_FAMILY", "").strip().lower()
if USE_ADDR_FAMILY != "":
    assert USE_ADDR_FAMILY in [
        "ipv4",
        "ipv6",
    ], "USE_ADDR_FAMILY must be either ipv4 or ipv6"
    urllib3_cn.allowed_gai_family = lambda: (
        socket.AF_INET if USE_ADDR_FAMILY == "ipv4" else socket.AF_INET6
    )

OS_TEMPLATE = {
    "ubuntu-lts": ["jammy", "noble", "resolute"],
    "debian-current": ["bullseye", "bookworm", "trixie"],
    "debian-latest2": ["bookworm", "trixie"],
    "debian-latest": ["trixie"],
}
ARCH_NO_PKGIDX = ["dep11", "i18n", "cnf", "neon"]
SUPPORTED_PACKAGES_SUFFIXES = ["", ".gz", ".bz2", ".xz"]
HTTP_NOT_FOUND_STATUSES = {404, 410}
MAX_RETRY = int(os.getenv("MAX_RETRY", "3"))
DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT", "1800"))
CONNECT_TIMEOUT = int(os.getenv("APT_SYNC_CONNECT_TIMEOUT", "30"))
READ_TIMEOUT = int(os.getenv("APT_SYNC_READ_TIMEOUT", "60"))
REPO_SIZE_FILE = os.getenv("REPO_SIZE_FILE", "")
EXCLUDED_PACKAGES = set(os.getenv("APT_SYNC_EXCLUDE", "").split())

pattern_os_template = re.compile(r"@\{(.+)\}")
pattern_package_name = re.compile(r"^Filename: (.+)$", re.MULTILINE)
pattern_package_size = re.compile(r"^Size: (\d+)$", re.MULTILINE)
pattern_package_sha256 = re.compile(r"^SHA256: (\w{64})$", re.MULTILINE)
download_cache = dict()


def check_args(prop: str, lst: List[str]):
    for s in lst:
        if len(s) == 0 or " " in s:
            raise ValueError(f"Invalid item in {prop}: {repr(s)}")


def replace_os_template(os_list: List[str]) -> List[str]:
    ret = []
    for i in os_list:
        matched = pattern_os_template.search(i)
        if matched:
            for os in OS_TEMPLATE[matched.group(1)]:
                ret.append(pattern_os_template.sub(os, i))
        elif i.startswith("@"):
            ret.extend(OS_TEMPLATE[i[1:]])
        else:
            ret.append(i)
    return ret


def _download_with_status(
    url: str, dst_file: Path, caching=False
) -> Tuple[int, Optional[int]]:
    http_status = None
    try:
        if caching:
            if url in download_cache:
                logger.info(f"Using cached content: {url}")
                with dst_file.open("wb") as f:
                    f.write(download_cache[url])
                return 0, 200
            download_cache[url] = bytes()
        start = time.time()
        with requests.get(url, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)) as r:
            http_status = r.status_code
            r.raise_for_status()
            if "last-modified" in r.headers:
                remote_ts = parsedate_to_datetime(
                    r.headers["last-modified"]
                ).timestamp()
            else:
                remote_ts = None

            with dst_file.open("wb") as f:
                for chunk in r.iter_content(chunk_size=1024**2):
                    if time.time() - start > DOWNLOAD_TIMEOUT:
                        raise TimeoutError("Download timeout")
                    if not chunk:
                        continue  # filter out keep-alive new chunks

                    f.write(chunk)
                    if caching:
                        download_cache[url] += chunk
            if remote_ts is not None:
                os.utime(dst_file, (remote_ts, remote_ts))
        return 0, http_status
    except BaseException as e:
        logger.error(f"Error occurred: {e}")
        if dst_file.is_file():
            dst_file.unlink()
        if url in download_cache:
            del download_cache[url]
    return 1, http_status


def check_and_download(url: str, dst_file: Path, caching=False) -> int:
    return _download_with_status(url, dst_file, caching=caching)[0]


def mkdir_with_dot_tmp(folder: Path) -> Tuple[Path, Path]:
    tmpdir = folder / ".tmp"
    if tmpdir.is_dir():
        shutil.rmtree(str(tmpdir))
    tmpdir.mkdir(parents=True, exist_ok=True)
    return (folder, tmpdir)


def move_files_in(src: Path, dst: Path):
    empty = True
    for file in src.glob("*"):
        empty = False
        logger.info(f"moving {file} to {dst}")
        # shutil.move(str(file), str(dst))
        if file.is_dir():
            (dst / file.name).mkdir(parents=True, exist_ok=True)
            move_files_in(file, dst / file.name)
            file.rmdir()  # rmdir wont fail as all files in it have been moved
        else:
            file.rename(dst / file.name)  # Overwrite files
    if empty:
        logger.info(f"{src} is empty")


def parse_sha256_entries(
    lines: List[str],
) -> Optional[List[Tuple[str, int, str]]]:
    entries = []
    in_sha256 = False
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not in_sha256:
            if line.startswith("SHA256:"):
                in_sha256 = True
            continue
        if not line.strip() or not line.startswith((" ", "\t")):
            break
        fields = line.split()
        if len(fields) != 3 or len(fields[0]) != 64 or not fields[1].isdigit():
            raise ValueError(f"Malformed SHA256 entry: {line}")
        entries.append((fields[0], int(fields[1]), fields[2]))
    if not in_sha256:
        return None
    return entries


def parse_inrelease_sha256_entries(
    content: bytes,
) -> Optional[List[Tuple[str, int, str]]]:
    lines = content.decode("utf-8").splitlines()
    if not lines or not lines[0].startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
        raise ValueError("InRelease is not a clearsigned message")
    if "" not in lines:
        raise ValueError("InRelease has no header separator")
    payload = []
    for line in lines[lines.index("") + 1 :]:
        if line.startswith("-----BEGIN PGP SIGNATURE-----"):
            break
        if line.startswith("- "):
            line = line[2:]
        payload.append(line)
    return parse_sha256_entries(payload)


def snapshot_dist_indexes(dists_dir: Path) -> Path:
    snapshot_dir = Path(
        tempfile.mkdtemp(prefix=".apt-sync-snapshot-", dir=dists_dir.parent)
    )
    if not dists_dir.is_dir():
        return snapshot_dir
    for root, dirs, files in os.walk(dists_dir):
        dirs[:] = [d for d in dirs if d != ".tmp"]
        for name in files:
            src = Path(root) / name
            rel = src.relative_to(dists_dir)
            if ".tmp" in rel.parts or name.endswith(".deb"):
                continue
            dst = snapshot_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)
    return snapshot_dir


def restore_dist_indexes(snapshot_dir: Path, dists_dir: Path):
    snapshot_files = set()
    for root, _, files in os.walk(snapshot_dir):
        for name in files:
            snapshot_files.add((Path(root) / name).relative_to(snapshot_dir))

    if dists_dir.is_dir():
        for root, _, files in os.walk(dists_dir, topdown=False):
            rel_dir = Path(root).relative_to(dists_dir)
            if ".tmp" in rel_dir.parts:
                continue
            for name in files:
                current = Path(root) / name
                rel = current.relative_to(dists_dir)
                if name.endswith(".deb") or rel in snapshot_files:
                    continue
                logger.info(f"Removing index published during failed run: {current}")
                current.unlink()
            if rel_dir.parts:
                try:
                    Path(root).rmdir()
                except OSError:
                    pass

    for rel in snapshot_files:
        snap = snapshot_dir / rel
        dst = dists_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() or dst.is_symlink():
            if dst.exists() and os.path.samefile(snap, dst):
                continue
            dst.unlink()
        try:
            os.link(snap, dst)
        except OSError:
            shutil.copy2(snap, dst)
    try:
        dists_dir.rmdir()
    except OSError:
        pass


def apt_mirror(
    base_url: str,
    dist: str,
    repo: str,
    arch: str,
    dest_base_dir: Path,
    deb_set: Dict[str, int],
    excluded_packages: Optional[List[str]] = None,
) -> int:
    if excluded_packages is None:
        excluded_packages = []
    if not dest_base_dir.is_dir():
        logger.error("Destination directory is empty, cannot continue")
        return 1
    logger.info(f"Started mirroring {base_url} {dist}, {repo}, {arch}!")

    # download Release files
    dist_dir, dist_tmp_dir = mkdir_with_dot_tmp(dest_base_dir / "dists" / dist)
    inrelease_rc, inrelease_status = _download_with_status(
        f"{base_url}/dists/{dist}/InRelease", dist_tmp_dir / "InRelease", caching=True
    )
    release_rc, release_status = _download_with_status(
        f"{base_url}/dists/{dist}/Release", dist_tmp_dir / "Release", caching=True
    )
    if release_rc != 0:
        logger.error("Invalid Repository")
        if (
            release_status in HTTP_NOT_FOUND_STATUSES
            and not (dist_dir / "Release").is_file()
        ):
            logger.warning(
                f"{dist_dir/'Release'} never existed and upstream returns {release_status}, ignore this nonexistent dist"
            )
            return 0
        return 1
    gpg_rc, gpg_status = _download_with_status(
        f"{base_url}/dists/{dist}/Release.gpg",
        dist_tmp_dir / "Release.gpg",
        caching=True,
    )

    # Currently only support SHA-256 checksum, because
    # "Clients may not use the MD5Sum and SHA1 fields for security purposes, and must require a SHA256 or a SHA512 field."
    # from https://wiki.debian.org/DebianRepository/Format#A.22Release.22_files
    release_file = dist_tmp_dir / "Release"
    try:
        with open(release_file, "r", encoding="utf-8") as fd:
            release_entries = parse_sha256_entries(fd.readlines())
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.error(f"Failed to parse Release: {e}")
        return 1
    if not release_entries:
        logger.error("Cannot find SHA-256 checksum")
        return 1

    has_fresh_inrelease = inrelease_rc == 0
    has_fresh_gpg = gpg_rc == 0
    if has_fresh_inrelease:
        try:
            inrelease_entries = parse_inrelease_sha256_entries(
                (dist_tmp_dir / "InRelease").read_bytes()
            )
        except (OSError, UnicodeDecodeError, ValueError) as e:
            logger.error(f"Failed to parse InRelease: {e}")
            return 1
        release_sha_map = {fn: (sha, size) for sha, size, fn in release_entries}
        inrelease_sha_map = (
            {fn: (sha, size) for sha, size, fn in inrelease_entries}
            if inrelease_entries is not None
            else None
        )
        if inrelease_sha_map != release_sha_map:
            logger.error("InRelease checksums do not match Release")
            return 1

    if not has_fresh_inrelease and inrelease_status not in HTTP_NOT_FOUND_STATUSES:
        logger.error(f"Failed to download InRelease (status {inrelease_status})")
        return 1
    if not has_fresh_gpg and gpg_status not in HTTP_NOT_FOUND_STATUSES:
        logger.error(f"Failed to download Release.gpg (status {gpg_status})")
        return 1
    if not has_fresh_inrelease and not has_fresh_gpg:
        if (dist_dir / "InRelease").is_file() or (dist_dir / "Release.gpg").is_file():
            logger.error(
                "Upstream provides neither InRelease nor Release.gpg, refusing to drop existing signatures"
            )
            return 1
        logger.warning(
            "Upstream provides neither InRelease nor Release.gpg, syncing unsigned repository"
        )

    comp_dir, comp_tmp_dir = mkdir_with_dot_tmp(dist_dir / repo)

    # load Package Index URLs from the Release file
    arch_dir = arch if arch in ARCH_NO_PKGIDX else f"binary-{arch}"
    pkgidx_dir, pkgidx_tmp_dir = mkdir_with_dot_tmp(comp_dir / arch_dir)
    arch_base = Path(repo) / arch_dir
    expected_pkg_names = set()
    packages_to_parse = []
    declared_packages_for_arch = False

    for checksum, filesize, filename in release_entries:
        fn = Path(filename)
        if fn.is_absolute() or ".." in fn.parts or not fn.parts:
            logger.error(f"Unsafe filename in Release: {filename}")
            return 1
        pkglist_url = f"{base_url}/dists/{dist}/{filename}"
        try:
            rel_to_arch = fn.relative_to(arch_base)
        except ValueError:
            rel_to_arch = None

        if rel_to_arch is not None and rel_to_arch.parts:
            name = rel_to_arch.name
            if len(rel_to_arch.parts) == 1 and name.startswith("Packages"):
                declared_packages_for_arch = True
            if len(rel_to_arch.parts) == 1 and (
                name == "Packages"
                or (
                    name.startswith("Packages.")
                    and fn.suffix in SUPPORTED_PACKAGES_SUFFIXES
                )
            ):
                kind = "packages"
            elif len(rel_to_arch.parts) == 1 and name.startswith("Packages."):
                logger.info(f"Skipping unselected package index format {filename}")
                continue
            else:
                kind = "index"
            pkgidx_file = pkgidx_tmp_dir / rel_to_arch
        else:
            name = fn.name
            is_contents = name == f"Contents-{arch}" or name.startswith(
                f"Contents-{arch}."
            )
            if is_contents and fn.parent == Path(repo):
                kind = "contents"
                pkgidx_file = comp_tmp_dir / name
            elif is_contents and fn.parent == Path("."):
                kind = "contents"
                pkgidx_file = dist_tmp_dir / name
            else:
                logger.warning(f"Ignore the file {filename}")
                continue

        required = kind in ("packages", "index")
        pkgidx_file.parent.mkdir(parents=True, exist_ok=True)
        if check_and_download(pkglist_url, pkgidx_file) != 0:
            logger.error(f"Failed to download: {pkglist_url}")
            if required:
                return 1
            logger.warning(f"Optional index failed, skipped: {filename}")
            continue

        try:
            with pkgidx_file.open("rb") as t:
                content = t.read()
        except OSError as e:
            logger.error(f"Failed to read {pkgidx_file}: {e}")
            if required:
                return 1
            continue

        if len(content) != filesize:
            logger.error(f"Invalid size of {pkgidx_file}, expected {filesize}, skipped")
            pkgidx_file.unlink()
            if required:
                return 1
            continue
        if hashlib.sha256(content).hexdigest() != checksum:
            logger.error(
                f"Invalid checksum of {pkgidx_file}, expected {checksum}, skipped"
            )
            pkgidx_file.unlink()
            if required:
                return 1
            continue
        if kind == "packages":
            expected_pkg_names.add(pkgidx_file.name)
            packages_to_parse.append((fn.suffix, pkgidx_file))

    def collect_tmp_dir():
        try:
            move_files_in(pkgidx_tmp_dir, pkgidx_dir)
            move_files_in(comp_tmp_dir, comp_dir)
            if arch not in ARCH_NO_PKGIDX:
                for stale in pkgidx_dir.glob("Packages*"):
                    if stale.name not in expected_pkg_names and (
                        stale.is_file() or stale.is_symlink()
                    ):
                        logger.info(f"Removing stale package index {stale}")
                        stale.unlink()
            for sig_name in ("InRelease", "Release.gpg"):
                if not (dist_tmp_dir / sig_name).is_file() and (
                    dist_dir / sig_name
                ).is_file():
                    logger.info(f"Removing stale signature {dist_dir / sig_name}")
                    (dist_dir / sig_name).unlink()
            move_files_in(dist_tmp_dir, dist_dir)

            for tmp_dir in (pkgidx_tmp_dir, comp_tmp_dir, dist_tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return 0
        except Exception:
            traceback.print_exc()
            return 1

    if arch in ARCH_NO_PKGIDX:
        if collect_tmp_dir() == 1:
            return 1
        logger.info(f"Mirroring {base_url} {dist}, {repo}, {arch} done!")
        return 0

    if not packages_to_parse:
        if declared_packages_for_arch:
            logger.error("No supported Packages index format declared for required arch")
            return 1
        logger.warning(
            f"Release does not list Packages for {dist}/{repo}/{arch}, upstream combination may not exist, ignore this error"
        )
        return 0

    suffix, selected_pkgidx_file = packages_to_parse[0]
    logger.info(f"getting packages index content from {selected_pkgidx_file.name}")
    try:
        content = selected_pkgidx_file.read_bytes()
        if suffix == ".xz":
            pkgidx_content = lzma.decompress(content).decode("utf-8")
        elif suffix == ".bz2":
            pkgidx_content = bz2.decompress(content).decode("utf-8")
        elif suffix == ".gz":
            pkgidx_content = gzip.decompress(content).decode("utf-8")
        else:
            pkgidx_content = content.decode("utf-8")
    except Exception as e:
        logger.error(f"Failed to decompress Packages index {selected_pkgidx_file}: {e}")
        return 1

    # Download packages
    err = 0
    deb_count = 0
    deb_size = 0
    for pkg in pkgidx_content.split("\n\n"):
        if len(pkg) < 10:  # ignore blanks
            continue
        try:
            pkg_filename = pattern_package_name.search(pkg).group(1)
            pkg_size = int(pattern_package_size.search(pkg).group(1))
            pkg_checksum = pattern_package_sha256.search(pkg).group(1)
        except:
            logger.error("Failed to parse one package description")
            traceback.print_exc()
            err = 1
            continue
        deb_count += 1
        deb_size += pkg_size

        dest_filename = dest_base_dir / pkg_filename
        dest_dir = dest_filename.parent
        if not dest_dir.is_dir():
            dest_dir.mkdir(parents=True, exist_ok=True)
        if dest_filename.suffix == ".deb":
            deb_set[str(dest_filename.relative_to(dest_base_dir))] = pkg_size
        if pkg_filename in EXCLUDED_PACKAGES:
            logger.warning(f"Explicitly excluding {pkg_filename}")
            excluded_packages.append(pkg_filename)
            continue
        if dest_filename.is_file() and dest_filename.stat().st_size == pkg_size:
            logger.info(f"Skipping {pkg_filename}, size {pkg_size}")
            continue

        pkg_url = f"{base_url}/{pkg_filename}"
        dest_tmp_filename = dest_filename.with_name("._syncing_." + dest_filename.name)
        for retry in range(MAX_RETRY):
            logger.info(f"downloading {pkg_url} to {dest_filename}")
            # break # dry run
            if check_and_download(pkg_url, dest_tmp_filename) != 0:
                continue

            sha = hashlib.sha256()
            with dest_tmp_filename.open("rb") as f:
                for block in iter(lambda: f.read(1024**2), b""):
                    sha.update(block)
            if sha.hexdigest() != pkg_checksum:
                logger.error(f"Invalid checksum of {dest_filename}, expected {pkg_checksum}")
                dest_tmp_filename.unlink()
                continue
            dest_tmp_filename.rename(dest_filename)
            break
        else:
            logger.error(f"Failed to download {dest_filename}")
            err = 1

    if err != 0:
        logger.error("Some packages failed to download, keep previous index")
        return 1
    if collect_tmp_dir() == 1:
        return 1
    logger.info(f"Mirroring {base_url} {dist}, {repo}, {arch} done!")
    logger.info(f"{deb_count} packages, {deb_size} bytes in total")
    return err


def apt_delete_old_debs(dest_base_dir: Path, remote_set: Dict[str, int], dry_run: bool):
    on_disk = set(
        [str(i.relative_to(dest_base_dir)) for i in dest_base_dir.glob("**/*.deb")]
    )
    deleting = on_disk - remote_set.keys()
    # print(on_disk)
    # print(remote_set)
    logger.info(f"Deleting {len(deleting)} packages not in the index{' (dry run)' if dry_run else ''}")
    for i in deleting:
        if dry_run:
            logger.info(f"Will delete {i}")
        else:
            logger.info(f"Deleting {i}")
            (dest_base_dir / i).unlink()


def main():

    parser = argparse.ArgumentParser()
    parser.add_argument("base_url", type=str, help="base URL")
    parser.add_argument("os_version", type=str, help="e.g. buster,@ubuntu-lts")
    parser.add_argument("component", type=str, help="e.g. multiverse,contrib")
    parser.add_argument("arch", type=str, help="e.g. i386,amd64")
    parser.add_argument("working_dir", type=Path, help="working directory")
    parser.add_argument(
        "--delete", action="store_true", help="delete unreferenced package files"
    )
    parser.add_argument(
        "--delete-dry-run",
        action="store_true",
        help="print package files to be deleted only",
    )
    args = parser.parse_args()

    # generate lists of os codenames
    os_list = args.os_version.split(",")
    check_args("os_version", os_list)
    os_list = replace_os_template(os_list)

    # generate a list of components and archs for each os codename
    def generate_list_for_oses(raw: str, name: str) -> List[List[str]]:
        n_os = len(os_list)
        if ":" in raw:
            # specify os codenames for each component
            lists = []
            for l in raw.split(":"):
                list_for_os = l.split(",")
                check_args(name, list_for_os)
                lists.append(list_for_os)
            assert len(lists) == n_os, f"{name} must be specified for each component"
        else:
            # use same os codenames for all components
            l = raw.split(",")
            check_args(name, l)
            lists = [l] * n_os
        return lists

    component_lists = generate_list_for_oses(args.component, "component")
    arch_lists = generate_list_for_oses(args.arch, "arch")

    logger.info(f"Configuration: {os_list=}, {component_lists=}, {arch_lists=}")

    args.working_dir.mkdir(parents=True, exist_ok=True)
    failed = []
    excluded = []
    deb_set = {}

    dists_dir = args.working_dir / "dists"
    snapshot_dir = snapshot_dist_indexes(dists_dir)
    try:
        for os, arch_list, comp_list in zip(os_list, arch_lists, component_lists):
            for comp in comp_list:
                for arch in arch_list:
                    if (
                        apt_mirror(
                            args.base_url, os, comp, arch, args.working_dir, deb_set=deb_set,
                            excluded_packages=excluded,
                        )
                        != 0
                    ):
                        failed.append((os, comp, arch))
        if excluded:
            logger.warning(f"Explicitly excluded package entries: {excluded}")
        if len(failed) > 0:
            restore_dist_indexes(snapshot_dir, dists_dir)
            logger.error(f"Failed APT repos of {args.base_url}: {failed}")
            return 1
    except BaseException:
        restore_dist_indexes(snapshot_dir, dists_dir)
        raise
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    if args.delete or args.delete_dry_run:
        apt_delete_old_debs(args.working_dir, deb_set, args.delete_dry_run)

    if len(REPO_SIZE_FILE) > 0:
        with open(REPO_SIZE_FILE, "a") as fd:
            total_size = sum(deb_set.values())
            fd.write(f"+{total_size}")


if __name__ == "__main__":
    raise SystemExit(main())
