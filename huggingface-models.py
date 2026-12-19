#!/usr/bin/env python3
import argparse
import concurrent.futures
import fnmatch
import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urljoin, urlparse

import requests

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter(
    "%(asctime)s.%(msecs)03d - %(filename)s:%(lineno)d [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
))
logger.addHandler(handler)

BASE_URL = os.getenv("TUNASYNC_UPSTREAM_URL", "https://huggingface.co").rstrip("/")
WORKING_DIR = os.getenv("TUNASYNC_WORKING_DIR")
SCHOLAR_DOH_URL = os.getenv("SCHOLAR_DOH_URL", "https://doh.scholar.work/dns-query")
SCHOLAR_NETWORK = ipaddress.ip_network("205.164.0.0/16")
USER_AGENT = "nju-huggingface-model-mirror/1.0"
MANIFEST_NAME = ".hf-mirror.json"


def sizeof_fmt(num: float) -> str:
    for unit in ("", "K", "M", "G", "T", "P"):
        if abs(num) < 1024:
            return f"{num:.2f}{unit}"
        num /= 1024
    return f"{num:.2f}E"


def metadata_request(method: str, url: str, **kwargs) -> requests.Response:
    kwargs.setdefault("timeout", (30, 120))
    headers = kwargs.setdefault("headers", {})
    headers["User-Agent"] = USER_AGENT
    for attempt in range(5):
        response = requests.request(method, url, **kwargs)
        if response.status_code != 429 and response.status_code < 500:
            return response
        response.close()
        if attempt == 4:
            response.raise_for_status()
        retry_after = response.headers.get("Retry-After")
        delay = min(30, 2 ** attempt)
        if retry_after and retry_after.isdigit():
            delay = min(30, max(delay, int(retry_after)))
        time.sleep(delay)
    raise RuntimeError("unreachable")


def valid_component(value: str) -> bool:
    return bool(value) and value not in (".", "..") and not any(
        char in value for char in ("/", "\\", "\0")
    )


def parse_repo_id(value: str) -> tuple[str, str]:
    parts = value.split("/")
    if len(parts) != 2 or not all(valid_component(part) for part in parts):
        raise ValueError(f"invalid Hugging Face repository ID: {value!r}")
    return parts[0], parts[1]


def validate_patterns(patterns) -> tuple[str, ...]:
    if not isinstance(patterns, list) or not all(isinstance(item, str) for item in patterns):
        raise ValueError("include_patterns must be a list of strings")
    for pattern in patterns:
        if not pattern or pattern.startswith("/") or "\0" in pattern:
            raise ValueError(f"invalid include pattern: {pattern!r}")
        if any(part == ".." for part in PurePosixPath(pattern).parts):
            raise ValueError(f"invalid include pattern: {pattern!r}")
    return tuple(patterns)


def load_whitelist(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("whitelist must contain a models list")
    official_org = data.get("official_org")
    if not isinstance(official_org, str) or not valid_component(official_org):
        raise ValueError("whitelist must contain a valid official_org")
    models = []
    destinations = set()
    repo_ids = set()
    for item in data["models"]:
        if isinstance(item, str):
            item = {"repo_id": item}
        if not isinstance(item, dict):
            raise ValueError("each whitelist entry must be a string or object")
        repo_id = item.get("repo_id")
        if not isinstance(repo_id, str):
            raise ValueError("whitelist entry is missing repo_id")
        owner, repo_name = parse_repo_id(repo_id)
        destination = item.get("destination", f"{owner}/{repo_name}" if owner != official_org else repo_name)
        if not isinstance(destination, str):
            raise ValueError(f"invalid destination for {repo_id}")
        expected_destination = repo_name if owner == official_org else f"{owner}/{repo_name}"
        if destination != expected_destination:
            raise ValueError(
                f"destination for {repo_id} must be {expected_destination!r}; "
                "third-party repositories must retain their publisher"
            )
        destination_path = PurePosixPath(destination)
        if destination_path.is_absolute() or any(
            not valid_component(part) for part in destination_path.parts
        ):
            raise ValueError(f"unsafe destination for {repo_id}: {destination!r}")
        if destination in destinations or repo_id in repo_ids:
            raise ValueError(f"duplicate whitelist entry: {repo_id}")
        destinations.add(destination)
        repo_ids.add(repo_id)
        max_bytes = item.get("max_bytes")
        if max_bytes is not None and (not isinstance(max_bytes, int) or max_bytes <= 0):
            raise ValueError(f"invalid max_bytes for {repo_id}")
        models.append({
            "repo_id": repo_id,
            "destination": destination,
            "include_patterns": validate_patterns(item.get("include_patterns", [])),
            "max_bytes": max_bytes,
        })
    return models


def safe_remote_path(filename: str) -> PurePosixPath:
    path = PurePosixPath(filename)
    if path.is_absolute() or not path.parts or any(
        not valid_component(part) for part in path.parts
    ):
        raise ValueError(f"unsafe upstream filename: {filename!r}")
    return path


def fetch_model(model: dict) -> tuple[dict, list[dict]]:
    repo_id = model["repo_id"]
    url = f"{BASE_URL}/api/models/{quote(repo_id, safe='/')}"
    with metadata_request("GET", url, params={"blobs": "true"}) as response:
        response.raise_for_status()
        data = response.json()
    if data.get("private") or data.get("gated") or data.get("disabled"):
        raise RuntimeError(f"repository is private, gated, or disabled: {repo_id}")
    commit = data.get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError(f"invalid commit for {repo_id}: {commit!r}")
    patterns = model["include_patterns"]
    entries = []
    for remote_file in data.get("siblings") or []:
        filename = remote_file.get("rfilename", "")
        if patterns and not any(fnmatch.fnmatchcase(filename, pattern) for pattern in patterns):
            continue
        relative = safe_remote_path(filename)
        lfs = remote_file.get("lfs") or {}
        size = remote_file.get("size") if remote_file.get("size") is not None else lfs.get("size")
        if not isinstance(size, int) or size < 0:
            raise RuntimeError(f"missing file size for {repo_id}/{filename}")
        if lfs:
            algorithm = "sha256"
            digest = lfs.get("sha256", "")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise RuntimeError(f"missing LFS SHA-256 for {repo_id}/{filename}")
        else:
            algorithm = "git-sha1"
            digest = remote_file.get("blobId", "")
            if not re.fullmatch(r"[0-9a-f]{40}", digest):
                raise RuntimeError(f"missing Git blob SHA-1 for {repo_id}/{filename}")
        entries.append({
            "path": relative.as_posix(),
            "size": size,
            "algorithm": algorithm,
            "digest": digest,
        })
    if not entries:
        raise RuntimeError(f"whitelist patterns matched no files in {repo_id}")
    total_size = sum(entry["size"] for entry in entries)
    if model["max_bytes"] is not None and total_size > model["max_bytes"]:
        raise RuntimeError(
            f"{repo_id} size {total_size} exceeds configured limit {model['max_bytes']}"
        )
    info = {"repo_id": repo_id, "commit": commit, "total_size": total_size}
    return info, entries


def resolve_download_url(repo_id: str, commit: str, entry: dict) -> str:
    filename = entry["path"]
    route = "raw" if entry["algorithm"] == "git-sha1" else "resolve"
    remote_url = (
        f"{BASE_URL}/{quote(repo_id, safe='/')}/{route}/{commit}/"
        f"{quote(filename, safe='/')}"
    )
    with metadata_request(
        "GET", remote_url, stream=True, allow_redirects=False
    ) as response:
        location = response.headers.get("Location")
        if response.status_code == 200:
            asset_url = remote_url
        elif response.is_redirect and location:
            asset_url = urljoin(remote_url, location)
        else:
            response.raise_for_status()
            raise RuntimeError(f"unable to resolve download URL for {filename}")
    parsed = urlparse(asset_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise RuntimeError(f"unsafe download URL for {filename}")
    return asset_url


def verify_file(path: Path, entry: dict) -> None:
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"not a regular file: {path}")
    actual_size = path.stat().st_size
    if actual_size != entry["size"]:
        raise RuntimeError(
            f"size mismatch for {path.name}: got {actual_size}, expected {entry['size']}"
        )
    digest = hashlib.sha256() if entry["algorithm"] == "sha256" else hashlib.sha1()
    if entry["algorithm"] == "git-sha1":
        digest.update(f"blob {entry['size']}\0".encode("ascii"))
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(4 << 20), b""):
            digest.update(chunk)
    actual_digest = digest.hexdigest()
    if actual_digest != entry["digest"]:
        raise RuntimeError(
            f"{entry['algorithm']} mismatch for {path.name}: "
            f"got {actual_digest}, expected {entry['digest']}"
        )


class ScholarResolver:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint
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
        if flags & 15:
            raise ValueError(f"DoH rcode {flags & 15}")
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
                if ipaddress.ip_address(address) in SCHOLAR_NETWORK:
                    addresses.append(address)
            offset += length
        return list(dict.fromkeys(addresses))

    def addresses(self, hostname: str) -> list[str]:
        with self.lock:
            now = time.monotonic()
            cached = self.cache.get(hostname)
            if cached and cached[0] > now:
                return cached[1]
            addresses = self._query(hostname)
            ttl = 300 if addresses else 60
            self.cache[hostname] = (now + ttl, addresses)
            return addresses


def scholar_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for key in list(environment):
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy") or key in (
            "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "GITHUB_TOKEN"
        ):
            environment.pop(key, None)
    environment["NO_PROXY"] = "*"
    environment["no_proxy"] = "*"
    return environment


def download_file(
    repo_id: str,
    commit: str,
    entry: dict,
    destination: Path,
    resolver: ScholarResolver,
) -> None:
    filename = entry["path"]
    if destination.exists():
        if destination.stat().st_size == entry["size"] and destination.is_file() and not destination.is_symlink():
            logger.info(f"keeping verified partial-run file {repo_id}/{filename}")
            return
        destination.unlink()
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f".{destination.name}.part")
    if partial.exists() and partial.stat().st_size > entry["size"]:
        partial.unlink()
    if partial.exists() and partial.stat().st_size == entry["size"]:
        verify_file(partial, entry)
        partial.chmod(0o644)
        partial.replace(destination)
        return
    errors = []
    attempt = 0
    stalled_attempts = 0
    address_offset = random.randrange(16)
    while stalled_attempts < 6:
        if partial.exists() and partial.stat().st_size == entry["size"]:
            verify_file(partial, entry)
            partial.chmod(0o644)
            partial.replace(destination)
            logger.info(f"Scholar verified {repo_id}/{filename}")
            return
        try:
            asset_url = resolve_download_url(repo_id, commit, entry)
            hostname = urlparse(asset_url).hostname
            addresses = resolver.addresses(hostname)
            if not addresses:
                raise RuntimeError(f"Scholar has no route for {hostname}; no fallback is allowed")
        except Exception as error:
            stalled_attempts += 1
            attempt += 1
            errors = (errors + [str(error)])[-12:]
            time.sleep(min(5, stalled_attempts))
            continue
        address = addresses[(address_offset + attempt) % len(addresses)]
        command = [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--insecure",
            "--proto",
            "=https",
            "--connect-timeout",
            "15",
            "--speed-time",
            "60",
            "--speed-limit",
            "1024",
            "--output",
            str(partial),
            "--resolve",
            f"{hostname}:443:{address}",
        ]
        before = partial.stat().st_size if partial.exists() else 0
        if before:
            command.extend(["--continue-at", "-"])
        command.append(asset_url)
        logger.info(
            f"Scholar downloading {repo_id}/{filename} "
            f"({before}/{entry['size']} bytes) via {address}"
        )
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=scholar_environment(),
            check=False,
        )
        after = partial.stat().st_size if partial.exists() else 0
        attempt += 1
        if after > entry["size"]:
            partial.unlink()
            stalled_attempts += 1
            errors = (errors + [f"downloaded {after} bytes, expected {entry['size']}"])[-12:]
            continue
        if result.returncode == 0:
            try:
                verify_file(partial, entry)
                partial.chmod(0o644)
                partial.replace(destination)
                logger.info(f"Scholar verified {repo_id}/{filename}")
                return
            except Exception as error:
                stalled_attempts += 1
                errors = (errors + [str(error)])[-12:]
                partial.unlink(missing_ok=True)
        else:
            if after > before:
                stalled_attempts = 0
            else:
                stalled_attempts += 1
            errors = (errors + [f"curl {result.returncode} at {address}"])[-12:]
            logger.warning(
                f"Scholar attempt failed for {repo_id}/{filename}: "
                f"curl {result.returncode} at {address}; "
                f"partial {after}/{entry['size']}; stalled {stalled_attempts}/6"
            )
    raise RuntimeError(
        f"Scholar download failed for {repo_id}/{filename}; no fallback: {'; '.join(errors)}"
    )


def current_snapshot(public_link: Path, snapshots_dir: Path) -> Path | None:
    if not public_link.is_symlink():
        return None
    target = public_link.resolve()
    if target.parent != snapshots_dir.resolve():
        raise RuntimeError(f"unexpected public symlink target: {public_link} -> {target}")
    return target


def publish_snapshot(public_link: Path, snapshot: Path) -> None:
    public_link.parent.mkdir(parents=True, exist_ok=True)
    temporary = public_link.parent / f".{public_link.name}.{os.getpid()}.tmp"
    temporary.unlink(missing_ok=True)
    relative_target = os.path.relpath(snapshot, public_link.parent)
    try:
        os.symlink(relative_target, temporary)
        os.replace(temporary, public_link)
    finally:
        if temporary.is_symlink():
            temporary.unlink()
    logger.info(f"published {public_link} -> {snapshot}")


def cleanup_snapshots(snapshots_dir: Path, current: Path, retain: int) -> None:
    old = [path for path in snapshots_dir.iterdir() if path.is_dir() and path != current]
    old.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    for path in old[max(0, retain - 1):]:
        logger.info(f"removing old snapshot {path}")
        shutil.rmtree(path)


def sync_model(
    model: dict,
    working_dir: Path,
    resolver: ScholarResolver,
    workers: int,
    retain: int,
    dry_run: bool,
) -> int:
    info, entries = fetch_model(model)
    repo_id = info["repo_id"]
    commit = info["commit"]
    total_size = info["total_size"]
    logger.info(
        f"planned {repo_id} at {commit[:12]}: {len(entries)} files, {total_size} bytes"
    )
    if dry_run:
        return total_size
    destination = PurePosixPath(model["destination"])
    public_link = working_dir.joinpath(*destination.parts)
    snapshots_dir = working_dir / ".snapshots" / Path(*destination.parts)
    staging_dir = working_dir / ".tmp" / Path(*destination.parts) / commit
    snapshot = snapshots_dir / commit
    previous_snapshot = current_snapshot(public_link, snapshots_dir)
    if previous_snapshot == snapshot and (snapshot / MANIFEST_NAME).is_file():
        logger.info(f"unchanged {repo_id} at {commit[:12]}")
        return total_size
    if snapshot.exists():
        if not (snapshot / MANIFEST_NAME).is_file():
            raise RuntimeError(f"incomplete snapshot has no manifest: {snapshot}")
        publish_snapshot(public_link, snapshot)
        cleanup_snapshots(snapshots_dir, snapshot, retain)
        return total_size
    previous_files = {}
    if previous_snapshot:
        try:
            with (previous_snapshot / MANIFEST_NAME).open(encoding="utf-8") as file:
                previous_manifest = json.load(file)
            previous_files = {entry["path"]: entry for entry in previous_manifest["files"]}
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning(f"cannot reuse previous snapshot for {repo_id}: {error}")
    staging_dir.mkdir(parents=True, exist_ok=True)
    pending = []
    for entry in entries:
        staged_file = staging_dir / Path(*PurePosixPath(entry["path"]).parts)
        if staged_file.exists():
            if staged_file.is_file() and not staged_file.is_symlink() and staged_file.stat().st_size == entry["size"]:
                continue
            staged_file.unlink()
        previous_entry = previous_files.get(entry["path"])
        if previous_snapshot and previous_entry and all(
            previous_entry.get(key) == entry[key] for key in ("size", "algorithm", "digest")
        ):
            previous_file = previous_snapshot / Path(*PurePosixPath(entry["path"]).parts)
            if previous_file.is_file() and not previous_file.is_symlink() and previous_file.stat().st_size == entry["size"]:
                staged_file.parent.mkdir(parents=True, exist_ok=True)
                os.link(previous_file, staged_file)
                continue
        pending.append((entry, staged_file))
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(download_file, repo_id, commit, entry, path, resolver): (entry, path)
            for entry, path in pending
        }
        for future in concurrent.futures.as_completed(futures):
            entry, _ = futures[future]
            try:
                future.result()
            except Exception as error:
                failures.append((entry["path"], str(error)))
                logger.error(f"download failed for {repo_id}/{entry['path']}: {error}")
    if failures:
        raise RuntimeError(
            f"{repo_id} failed with {len(failures)} file errors; snapshot was not published"
        )
    for entry in entries:
        staged_file = staging_dir / Path(*PurePosixPath(entry["path"]).parts)
        if not staged_file.is_file() or staged_file.stat().st_size != entry["size"]:
            raise RuntimeError(f"staged file is missing or has wrong size: {staged_file}")
    manifest = {**info, "files": entries}
    manifest_path = staging_dir / MANIFEST_NAME
    manifest_tmp = staging_dir / f".{MANIFEST_NAME}.tmp"
    with manifest_tmp.open("w", encoding="utf-8") as file:
        json.dump(manifest, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")
    manifest_tmp.chmod(0o644)
    manifest_tmp.replace(manifest_path)
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.replace(snapshot)
    publish_snapshot(public_link, snapshot)
    cleanup_snapshots(snapshots_dir, snapshot, retain)
    logger.info(f"completed {repo_id}: {len(entries)} files, {total_size} bytes")
    return total_size


def load_state(working_dir: Path) -> list[dict]:
    state_path = working_dir / ".hf-mirror-state.json"
    if not state_path.exists():
        return []
    with state_path.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError(f"invalid sync state: {state_path}")
    models = []
    for item in data["models"]:
        if not isinstance(item, dict):
            raise ValueError(f"invalid sync state entry in {state_path}")
        repo_id = item.get("repo_id")
        destination = item.get("destination")
        if not isinstance(repo_id, str) or not isinstance(destination, str):
            raise ValueError(f"invalid sync state entry in {state_path}")
        parse_repo_id(repo_id)
        path = PurePosixPath(destination)
        if (
            path.is_absolute()
            or len(path.parts) not in (1, 2)
            or any(not valid_component(part) for part in path.parts)
        ):
            raise ValueError(f"unsafe destination in sync state: {destination!r}")
        models.append({"repo_id": repo_id, "destination": destination})
    return models


def remove_empty_parents(path: Path, stop: Path) -> None:
    while path != stop and path.is_dir():
        try:
            path.rmdir()
        except OSError:
            break
        path = path.parent


def remove_managed_model(model: dict, working_dir: Path) -> None:
    destination = PurePosixPath(model["destination"])
    public_link = working_dir.joinpath(*destination.parts)
    snapshots_dir = working_dir / ".snapshots" / Path(*destination.parts)
    staging_dir = working_dir / ".tmp" / Path(*destination.parts)
    if public_link.is_symlink():
        target = public_link.resolve()
        if target.parent != snapshots_dir.resolve():
            raise RuntimeError(
                f"refusing to remove unexpected symlink: {public_link} -> {target}"
            )
        public_link.unlink()
    elif public_link.exists():
        raise RuntimeError(f"refusing to remove non-symlink public path: {public_link}")
    for path in (snapshots_dir, staging_dir):
        if path.is_symlink():
            raise RuntimeError(f"refusing to remove symlinked managed directory: {path}")
        if path.exists():
            shutil.rmtree(path)
    remove_empty_parents(public_link.parent, working_dir)
    remove_empty_parents(snapshots_dir.parent, working_dir / ".snapshots")
    remove_empty_parents(staging_dir.parent, working_dir / ".tmp")
    logger.info(f"removed delisted model {model['repo_id']} at {model['destination']}")


def removed_models(previous: list[dict], current: list[dict]) -> list[dict]:
    destinations = {model["destination"] for model in current}
    return [model for model in previous if model["destination"] not in destinations]


def write_state(working_dir: Path, models: list[dict]) -> None:
    state_path = working_dir / ".hf-mirror-state.json"
    temporary = working_dir / ".hf-mirror-state.json.tmp"
    data = {
        "models": [
            {"repo_id": model["repo_id"], "destination": model["destination"]}
            for model in models
        ]
    }
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")
    temporary.chmod(0o644)
    temporary.replace(state_path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--whitelist", required=True)
    parser.add_argument("--working-dir", default=WORKING_DIR)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--retain", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.working_dir:
        parser.error("working directory is required")
    if args.workers < 1 or args.retain < 1:
        parser.error("workers and retain must be positive")
    models = load_whitelist(Path(args.whitelist))
    working_dir = Path(args.working_dir)
    previous_models = load_state(working_dir)
    stale_models = removed_models(previous_models, models)
    if not args.dry_run:
        working_dir.mkdir(parents=True, exist_ok=True)
    os.umask(0o022)
    resolver = ScholarResolver(SCHOLAR_DOH_URL)
    total_size = 0
    failures = []
    for model in models:
        try:
            total_size += sync_model(
                model, working_dir, resolver, args.workers, args.retain, args.dry_run
            )
        except Exception as error:
            failures.append((model["repo_id"], str(error)))
            logger.error(f"model failed: {model['repo_id']}: {error}")
    if failures:
        if stale_models:
            logger.error("delisted model cleanup deferred because this sync had failures")
        logger.error(f"failed models: {failures}")
        return 1
    if not args.dry_run:
        try:
            for model in stale_models:
                remove_managed_model(model, working_dir)
            write_state(working_dir, models)
        except Exception as error:
            logger.error(f"failed to finalize whitelist changes: {error}")
            return 1
    elif stale_models:
        logger.info(
            f"would remove delisted models: {[model['repo_id'] for model in stale_models]}"
        )
    logger.info(f"Total size is {sizeof_fmt(total_size)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
