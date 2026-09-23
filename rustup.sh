#!/bin/bash
set -e

cd "$TUNASYNC_WORKING_DIR"
echo "rustup sync started"

BASE_URL=${MIRROR_BASE_URL:-"https://mirrors.tuna.tsinghua.edu.cn/rustup"}
GC=${RUSTUP_GC:-"30"}

# rustup-mirror has no retry on transient network errors (a single timeout
# fails the whole run); it skips already-mirrored files, so re-running is
# cheap. Retry a few times to ride out flaky connections.
ok=0
for i in 1 2 3; do
	if /usr/local/cargo/bin/rustup-mirror -u "${BASE_URL}" -m "${TUNASYNC_WORKING_DIR}" --gc "${GC}"; then
		ok=1
		break
	fi
	if [[ $i -lt 3 ]]; then
		echo "rustup-mirror attempt $i failed, retrying in 60s"
		sleep 60
	else
		echo "rustup-mirror attempt $i failed, giving up"
	fi
done
[[ $ok == 1 ]]
echo "finished"
