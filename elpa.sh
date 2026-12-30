#!/bin/bash
# requires: rsync curl python3

set -e
set -o pipefail

RSYNC_OPTS="-aHvh --no-o --no-g --stats --exclude .~tmp~/ --delete --delete-excluded --delete-after --delay-updates --safe-links --timeout=120 --contimeout=120"

USE_IPV6=${USE_IPV6:-"0"}
if [[ $USE_IPV6 == "1" ]]; then
	RSYNC_OPTS="-6 ${RSYNC_OPTS}"
fi

UPSTREAMS=(
  "rsync://elpa.gnu.org/elpa/"
  "rsync://elpa.nongnu.org/nongnu/"
  "rsync://melpa.org/packages/"
  "rsync://stable.melpa.org/packages-stable/"
  "rsync://elpa.gnu.org/elpa-devel/"
  "rsync://elpa.nongnu.org/nongnu-devel/"
  )

REPOS=(
  "gnu"
  "nongnu"
  "melpa"
  "stable-melpa"
  "gnu-devel"
  "nongnu-devel"
  )

for I in ${!UPSTREAMS[@]}; do
  upstream=${UPSTREAMS[$I]}
  repo=${REPOS[$I]}

  dest=${TUNASYNC_WORKING_DIR}/${repo}
  [ ! -d "$dest" ] && mkdir -p "$dest"

  rsync ${RSYNC_OPTS} "$upstream" "$dest"
done

org() {
  local dest="${TUNASYNC_WORKING_DIR:?TUNASYNC_WORKING_DIR is required}/org"
  local upstream="${ORG_ELPA_UPSTREAM:-https://orgmode.org/elpa}"
  mkdir -p "$dest"
  python3 - "$dest" "$upstream" <<'PY'
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse

MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_SIG_BYTES = 1024 * 1024
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+_-]{0,63}")
VERSION_RE = re.compile(r"[0-9]+(?:\.[A-Za-z0-9]+)*")
VER_PART_RE = re.compile(r"[0-9A-Za-z]{1,20}")


class SyncError(Exception):
    pass


class Symbol(str):
    pass


class Vector(list):
    pass


class Dotted:
    def __init__(self, car, cdr):
        self.car = car
        self.cdr = cdr


class Parser:
    def __init__(self, text):
        self.text = text
        self.n = len(text)
        self.i = 0
        self.tokens = 0

    def error(self, msg):
        raise SyncError(f"archive-contents parse error at offset {self.i}: {msg}")

    def skip_ws(self):
        s, n = self.text, self.n
        i = self.i
        while i < n:
            ch = s[i]
            if ch in " \t\r\n\f":
                i += 1
            elif ch == ";":
                j = s.find("\n", i + 1)
                i = n if j == -1 else j + 1
            else:
                break
        self.i = i

    def is_dot(self, pos):
        return self.text[pos] == "." and (
            pos + 1 == self.n or self.text[pos + 1] in " \t\r\n\f()[];"
        )

    def parse(self):
        self.skip_ws()
        val = self.expr(0)
        self.skip_ws()
        if self.i != self.n:
            self.error("trailing data after top-level expression")
        return val

    def expr(self, depth):
        self.tokens += 1
        if depth > 50:
            self.error("nesting too deep")
        if self.tokens > 500000:
            self.error("too many tokens")
        self.skip_ws()
        if self.i >= self.n:
            self.error("unexpected EOF")
        ch = self.text[self.i]
        if ch in "([":
            close = ")" if ch == "(" else "]"
            self.i += 1
            items = []
            while True:
                self.skip_ws()
                if self.i >= self.n:
                    self.error("unclosed list or vector")
                if self.text[self.i] == close:
                    self.i += 1
                    return items if ch == "(" else Vector(items)
                if self.text[self.i] == "." and self.is_dot(self.i):
                    if ch != "(" or len(items) != 1:
                        self.error("invalid dotted pair")
                    self.i += 1
                    tail = self.expr(depth + 1)
                    self.skip_ws()
                    if self.i >= self.n or self.text[self.i] != ")":
                        self.error("expected ')' after dotted pair")
                    self.i += 1
                    return Dotted(items[0], tail)
                items.append(self.expr(depth + 1))
                if len(items) > 100000:
                    self.error("too many elements")
        if ch in ")]":
            self.error(f"unexpected '{ch}'")
        if ch == '"':
            return self.string()
        if ch in "'`#,|":
            self.error(f"unsupported reader syntax '{ch}'")
        return self.atom()

    def string(self):
        s, n = self.text, self.n
        self.i += 1
        out = []
        while self.i < n:
            ch = s[self.i]
            self.i += 1
            if ch == '"':
                return "".join(out)
            if ch == "\\":
                if self.i >= n:
                    self.error("unterminated escape in string")
                esc = s[self.i]
                self.i += 1
                out.append({"n": "\n", "t": "\t", "r": "\r"}.get(esc, esc))
            else:
                if ord(ch) < 32 and ch not in "\t\n\r":
                    self.error("control character in string")
                out.append(ch)
        self.error("unterminated string")

    def atom(self):
        s = self.text
        start = self.i
        while self.i < self.n:
            ch = s[self.i]
            if ch in " \t\r\n\f()[]\";" or ch in "'`#,|":
                break
            if ord(ch) < 32 or ord(ch) == 127:
                self.error("control character in atom")
            self.i += 1
        tok = s[start:self.i]
        if not tok:
            self.error("empty atom")
        if re.fullmatch(r"-?[0-9]+", tok):
            return int(tok)
        return Symbol(tok)


def parse_archive_contents(data):
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_INDEX_BYTES:
        raise SyncError("archive-contents is empty or oversized")
    if not data.strip():
        raise SyncError("archive-contents is blank")
    try:
        text = bytes(data).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SyncError(f"archive-contents is not valid UTF-8: {exc}") from exc
    if not text.lstrip().startswith("("):
        raise SyncError("archive-contents does not start with an S-expression list")
    top = Parser(text).parse()
    if not isinstance(top, list) or isinstance(top, Vector):
        raise SyncError("archive-contents top level must be a proper list")
    if len(top) < 2 or type(top[0]) is not int or top[0] != 1:
        raise SyncError("archive-contents must start with (1 ...)")
    if len(top) - 1 > 100000:
        raise SyncError("too many packages in archive-contents")

    packages = {}
    for entry in top[1:]:
        if not isinstance(entry, Dotted):
            raise SyncError("each archive-contents entry must be a dotted pair")
        raw_name = entry.car
        if not isinstance(raw_name, Symbol) and type(raw_name) is not str:
            raise SyncError("package name must be a symbol")
        name = str(raw_name)
        if not NAME_RE.fullmatch(name):
            raise SyncError(f"invalid package name: {name!r}")
        if name in packages:
            raise SyncError(f"duplicate package entry: {name}")

        desc = entry.cdr
        if not isinstance(desc, list) or len(desc) < 4:
            raise SyncError(f"malformed descriptor for package {name}")
        ver_list = desc[0]
        if not isinstance(ver_list, list) or isinstance(ver_list, Vector) or not (1 <= len(ver_list) <= 16):
            raise SyncError(f"malformed version for package {name}")
        parts = []
        for part in ver_list:
            if type(part) is int and 0 <= part <= 10**9:
                parts.append(str(part))
            elif isinstance(part, Symbol) and VER_PART_RE.fullmatch(str(part)):
                parts.append(str(part))
            else:
                raise SyncError(f"invalid version component for package {name}: {part!r}")
        version = ".".join(parts)
        if not VERSION_RE.fullmatch(version):
            raise SyncError(f"unsafe version string for package {name}: {version!r}")

        kind = desc[3]
        if not isinstance(kind, Symbol) or str(kind) != "tar":
            raise SyncError(f"unsupported package kind for {name}: {kind!r}")

        tar_name = f"{name}-{version}.tar"
        packages[name] = (version, tar_name)

    tar_files = [v[1] for v in packages.values() if v[1].endswith(".tar")]
    if not packages or not tar_files:
        raise SyncError("archive-contents lists no .tar packages")
    return packages


def fetch(url, out_path, max_bytes, redir_proto, allow_missing=False):
    cmd = [
        "curl", "-q", "--fail", "--globoff", "--silent", "--show-error",
        "--location", "--max-redirs", "5",
        "--proto", "=http,https", "--proto-redir", redir_proto,
        "--connect-timeout", "20", "--max-time", "120",
        "--max-filesize", str(max_bytes),
        "--output", out_path,
        "--write-out", "%{http_code}",
        url,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    code = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode == 0 and code == "200":
        if not os.path.isfile(out_path):
            raise SyncError(f"download missing output file: {url}")
        size = os.path.getsize(out_path)
        if size == 0 or size > max_bytes:
            raise SyncError(f"download bad size {size}: {url}")
        return True
    if allow_missing and code in ("404", "410") and proc.returncode in (0, 22):
        if os.path.lexists(out_path):
            os.unlink(out_path)
        return False
    detail = proc.stderr.decode("utf-8", "replace").strip()
    raise SyncError(f"fetch failed ({url}): curl rc={proc.returncode} http={code} {detail}")


def validate_tar(path):
    name = os.path.basename(path)
    if os.path.getsize(path) < 512:
        raise SyncError(f"tar archive too small: {name}")
    with open(path, "rb") as fh:
        if fh.read(512) == b"\0" * 512:
            raise SyncError(f"tar archive starts with zero block: {name}")
    try:
        with tarfile.open(path, mode="r:*") as tf:
            if tf.next() is None:
                raise SyncError(f"tar archive has no members: {name}")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise SyncError(f"invalid tar archive {name}: {exc}") from exc


def validate_sig(path):
    size = os.path.getsize(path)
    if size <= 0 or size > MAX_SIG_BYTES:
        raise SyncError(f"bad signature size: {os.path.basename(path)}")
    with open(path, "rb") as fh:
        head = fh.read(1024)
    if not head.strip() or head.lstrip().startswith(b"<"):
        raise SyncError(f"signature looks like HTML or blank: {os.path.basename(path)}")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def install_atomic(src, dst):
    if os.path.isfile(dst) and not os.path.islink(dst):
        if os.path.getsize(dst) == os.path.getsize(src) and sha256_file(dst) == sha256_file(src):
            return False
    fd, tmp = tempfile.mkstemp(prefix=".~org-inst-", dir=os.path.dirname(dst))
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return True


def old_local_package_names(dest):
    path = os.path.join(dest, "archive-contents")
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_INDEX_BYTES:
            with open(path, "rb") as fh:
                data = fh.read(MAX_INDEX_BYTES + 1)
            return set(parse_archive_contents(data).keys())
    except (SyncError, OSError):
        pass
    return set()


def main():
    dest, upstream = sys.argv[1], sys.argv[2].rstrip("/")
    dest = os.path.abspath(dest)
    if dest in ("/", "") or os.path.islink(dest):
        raise SyncError(f"unsafe working directory: {dest}")
    parts = urllib.parse.urlsplit(upstream)
    if (
        parts.scheme not in ("http", "https")
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise SyncError(f"invalid upstream URL: {upstream!r}")
    redir_proto = "=https" if parts.scheme == "https" else "=http,https"

    max_tar_bytes = int(os.environ.get("ORG_ELPA_MAX_TAR_BYTES") or 64 * 1024 * 1024)
    if max_tar_bytes < 1024:
        raise SyncError("ORG_ELPA_MAX_TAR_BYTES too small")

    os.makedirs(dest, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".~org-stage-", dir=dest)
    try:
        index_path = os.path.join(stage, "archive-contents")
        fetch(f"{upstream}/archive-contents", index_path, MAX_INDEX_BYTES, redir_proto)
        with open(index_path, "rb") as fh:
            index_bytes = fh.read(MAX_INDEX_BYTES + 1)
        new_pkgs = parse_archive_contents(index_bytes)
        new_tar_names = sorted(v[1] for v in new_pkgs.values())
        if not new_tar_names:
            raise SyncError("index has no .tar files")

        staged = {"archive-contents": index_path}
        if fetch(f"{upstream}/archive-contents.sig", os.path.join(stage, "archive-contents.sig"), MAX_SIG_BYTES, redir_proto, allow_missing=True):
            sig_path = os.path.join(stage, "archive-contents.sig")
            validate_sig(sig_path)
            staged["archive-contents.sig"] = sig_path

        for tar_name in new_tar_names:
            tar_dst = os.path.join(stage, tar_name)
            fetch(f"{upstream}/{tar_name}", tar_dst, max_tar_bytes, redir_proto)
            validate_tar(tar_dst)
            staged[tar_name] = tar_dst

            sig_name = f"{tar_name}.sig"
            sig_dst = os.path.join(stage, sig_name)
            if fetch(f"{upstream}/{sig_name}", sig_dst, MAX_SIG_BYTES, redir_proto, allow_missing=True):
                validate_sig(sig_dst)
                staged[sig_name] = sig_dst

        staged_hashes = {name: sha256_file(path) for name, path in staged.items()}
        managed_names = set(new_pkgs.keys()) | old_local_package_names(dest)
        managed_names = {n for n in managed_names if NAME_RE.fullmatch(n)}
        expected_names = set(staged.keys())

        order = sorted(staged.keys(), key=lambda n: (n == "archive-contents", n))
        for name in order:
            install_atomic(staged[name], os.path.join(dest, name))

        stale_patterns = [
            re.compile(r"^" + re.escape(n) + r"-[0-9]+(?:\.[A-Za-z0-9]+)*\.tar(?:\.sig)?$")
            for n in sorted(managed_names)
        ]
        removed = []
        for entry in os.scandir(dest):
            name = entry.name
            if name in expected_names or name.startswith(".~org-"):
                continue
            if not (entry.is_file(follow_symlinks=False) or entry.is_symlink()):
                continue
            if name == "archive-contents.sig" or any(p.match(name) for p in stale_patterns):
                os.unlink(os.path.join(dest, name))
                removed.append(name)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    with open(os.path.join(dest, "archive-contents"), "rb") as fh:
        final_bytes = fh.read(MAX_INDEX_BYTES + 1)
    if hashlib.sha256(final_bytes).hexdigest() != hashlib.sha256(index_bytes).hexdigest():
        raise SyncError("installed archive-contents checksum mismatch")
    final_pkgs = parse_archive_contents(final_bytes)
    final_tars = [v[1] for v in final_pkgs.values() if v[1].endswith(".tar")]
    if not final_tars:
        raise SyncError("final archive-contents has no .tar files")
    for tar_name in final_tars:
        path = os.path.join(dest, tar_name)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
            raise SyncError(f"final .tar missing or invalid: {tar_name}")
        if sha256_file(path) != staged_hashes[tar_name]:
            raise SyncError(f"final .tar checksum mismatch: {tar_name}")

    print(f"org: synced {len(final_tars)} .tar packages ({', '.join(final_tars)}), removed {len(removed)} stale files")


try:
    main()
except SyncError as exc:
    print(f"org sync error: {exc}", file=sys.stderr)
    sys.exit(1)
PY
}
org
