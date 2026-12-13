#!/bin/bash
set -e
set -o pipefail

apt_sync="/home/tunasync-scripts/apt-sync.py"
BASE_URL="${TUNASYNC_UPSTREAM_URL:-"https://pkgs.tailscale.com/stable"}"

if [ -z "${TUNASYNC_WORKING_DIR:-}" ]; then
    echo "ERROR: TUNASYNC_WORKING_DIR is not set" >&2
    exit 2
fi

DEBIAN_CODENAMES="${TAILSCALE_DEBIAN_CODENAMES:-bookworm,bullseye,buster,forky,stretch,trixie}"
UBUNTU_CODENAMES="${TAILSCALE_UBUNTU_CODENAMES:-bionic,focal,jammy,lunar,mantic,noble,oracular,plucky,questing}"
ARCHES="${TAILSCALE_ARCHES:-all,amd64,arm64,armhf,i386,mips,mips64,mips64el,mips64le,mipsel,riscv64}"
REPO_SIZE_FILE=$(mktemp -t tailscale-reposize.XXXXXX)
export REPO_SIZE_FILE

sync_repo() {
    local repo=$1 codenames=$2 dest=$3 log rc=0
    log=$(mktemp -t tailscale-aptsync.XXXXXX)
    "$apt_sync" --delete "${BASE_URL}/${repo}" "$codenames" main "$ARCHES" "$dest" 2>&1 | tee "$log" || rc=$?
    if [ "$rc" -ne 0 ] || grep -q "Failed APT repos" "$log"; then
        rm -f "$log"
        echo "ERROR: apt-sync reported failures for ${repo}" >&2
        return 1
    fi
    rm -f "$log"
    echo "${repo} finished"
}

failed=0
sync_repo debian "$DEBIAN_CODENAMES" "${TUNASYNC_WORKING_DIR}/debian" || failed=1
sync_repo ubuntu "$UBUNTU_CODENAMES" "${TUNASYNC_WORKING_DIR}/ubuntu" || failed=1
if [ "$failed" -ne 0 ]; then
    exit 1
fi

"/home/tunasync-scripts/helpers/size-sum.sh" "$REPO_SIZE_FILE" --rm
