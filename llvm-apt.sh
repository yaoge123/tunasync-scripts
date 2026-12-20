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
    local dist_meta_url="${BASE_URL}/${os}/conf/distributions"
    local codenames=$(curl -sSfL $dist_meta_url 2>/dev/null | grep -oP '^Codename: \K.*' | tr '\n' ',' | sed 's/,$//')
    if [ -z "$codenames" ]; then
        echo "Unable to fetch codename from $dist_meta_url, probing defaults" >&2
        local prefix=llvm-toolchain-$os
        local candidate status
        for candidate in "$prefix" "$prefix-20" "$prefix-21"; do
            if ! status=$(curl -sSL --connect-timeout 15 --max-time 60 -o /dev/null -w '%{http_code}' "${BASE_URL}/${os}/dists/${candidate}/Release"); then
                echo "Unable to verify $candidate, refusing to shrink repository set" >&2
                return 1
            fi
            case "$status" in
                2*) codenames+="${codenames:+,}$candidate" ;;
                404) echo "Skipping unavailable repository $candidate (HTTP 404)" >&2 ;;
                *) echo "Unexpected HTTP $status for $candidate" >&2; return 1 ;;
            esac
        done
    fi
    if [ -z "$codenames" ]; then
        echo "No usable codenames for $os" >&2
        return 1
    fi
    echo "Codenames for $os: $codenames" >&2
    echo $codenames
}

for os in "jammy" "noble" "resolute" "bullseye" "bookworm" "trixie"; do
    codenames=$(get_codenames $os)
    "$apt_sync" --delete "$BASE_URL/$os" "$codenames" main amd64,arm64 "$BASE_PATH/$os"
done

echo "APT finished"

"${_here}/helpers/size-sum.sh" $REPO_SIZE_FILE --rm
