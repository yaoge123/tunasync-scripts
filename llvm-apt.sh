#!/bin/bash
set -e
set -o pipefail

_here=`dirname $(realpath $0)`
apt_sync="${_here}/apt-sync.py"

BASE_PATH="${TUNASYNC_WORKING_DIR}"
BASE_URL=${TUNASYNC_UPSTREAM_URL:-"https://apt.llvm.org"}

export REPO_SIZE_FILE=/tmp/reposize.$RANDOM

function get_codenames() {
    local os=$1
    local dists_url="${BASE_URL}/${os}/dists/"
    local connect_timeout="${LLVM_APT_CONNECT_TIMEOUT:-15}"
    local max_time="${LLVM_APT_MAX_TIME:-60}"
    local status codenames tmp_html
    tmp_html=$(mktemp) || {
        echo "Unable to create temporary file for $dists_url" >&2
        return 1
    }

    if ! status=$(curl -sSL --connect-timeout "$connect_timeout" --max-time "$max_time" -o "$tmp_html" -w '%{http_code}' "$dists_url"); then
        echo "Unable to fetch directory listing $dists_url, refusing to shrink repository set" >&2
        rm -f "$tmp_html"
        return 1
    fi
    case "$status" in
        2[0-9][0-9]) ;;
        *)
            echo "Unexpected HTTP $status for $dists_url, refusing to shrink repository set" >&2
            rm -f "$tmp_html"
            return 1
            ;;
    esac

    if ! codenames=$(python3 - "$os" "$tmp_html" <<'EOF'
import html.parser
import re
import sys
import urllib.parse

os_name = sys.argv[1]
html_path = sys.argv[2]
prefix = f"llvm-toolchain-{os_name}"
name_re = re.compile(rf"^llvm-toolchain-{re.escape(os_name)}(?:-[0-9]+)?$")


class LinkParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for key, value in attrs:
                if key == "href" and value is not None:
                    self.hrefs.append(value)


try:
    with open(html_path, "rb") as f:
        text = f.read().decode("utf-8")
    parser = LinkParser()
    parser.feed(text)
    parser.close()

    candidates = set()
    for href in parser.hrefs:
        if not href:
            continue
        path = urllib.parse.unquote(urllib.parse.urlsplit(href).path)
        if path.endswith("/"):
            path = path[:-1]
        stem = path[2:] if path.startswith("./") else path
        base = stem.rsplit("/", 1)[-1]
        if not (stem.startswith(prefix) or base.startswith(prefix)):
            continue
        if "/" in stem or not name_re.fullmatch(stem):
            raise ValueError(f"invalid directory name {href!r} (decoded as {path!r})")
        candidates.add(stem)

    if not candidates:
        raise ValueError(f"no candidates matching {prefix}* in HTML listing")
except Exception as exc:
    sys.exit(f"Failed to parse HTML listing from {os_name}/dists/: {exc}")

print(",".join(sorted(candidates)))
EOF
    ); then
        echo "Unable to extract valid codenames from $dists_url, refusing to shrink repository set" >&2
        rm -f "$tmp_html"
        return 1
    fi
    rm -f "$tmp_html"

    if [ -z "$codenames" ]; then
        echo "No candidates found for $os" >&2
        return 1
    fi

    local -a candidate_list=()
    IFS=',' read -r -a candidate_list <<< "$codenames"
    local verified=""
    local candidate
    for candidate in "${candidate_list[@]}"; do
        if ! status=$(curl -sSL --connect-timeout "$connect_timeout" --max-time "$max_time" -o /dev/null -w '%{http_code}' "${BASE_URL}/${os}/dists/${candidate}/Release"); then
            echo "Unable to verify $candidate, refusing to shrink repository set" >&2
            return 1
        fi
        case "$status" in
            2[0-9][0-9]) verified+="${verified:+,}$candidate" ;;
            404) echo "Skipping unavailable repository $candidate (HTTP 404)" >&2 ;;
            *) echo "Unexpected HTTP $status for $candidate, refusing to shrink repository set" >&2; return 1 ;;
        esac
    done
    if [ -z "$verified" ]; then
        echo "No usable codenames for $os" >&2
        return 1
    fi
    echo "Codenames for $os: $verified" >&2
    echo "$verified"
}

for os in "jammy" "noble" "resolute" "bullseye" "bookworm" "trixie"; do
    codenames=$(get_codenames $os)
    "$apt_sync" --delete "$BASE_URL/$os" "$codenames" main amd64,arm64 "$BASE_PATH/$os"
done

echo "APT finished"

"${_here}/helpers/size-sum.sh" $REPO_SIZE_FILE --rm
