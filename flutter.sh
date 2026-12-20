#!/bin/bash
# requires: curl, unzip, gsutil, jq

DEST_DIR="${TUNASYNC_WORKING_DIR}"
SYNC_FLUTTER_ENGINES="${SYNC_FLUTTER_ENGINES:-latest_tags}"
FLUTTER_INFRA_BUCKET=flutter_infra_release

CURL_RETRY_ATTEMPTS="${FLUTTER_CURL_RETRY_ATTEMPTS:-3}"
CURL_RETRY_DELAY="${FLUTTER_CURL_RETRY_DELAY:-5}"
cur_engine_list="${FLUTTER_CUR_ENGINE_LIST:-/tmp/cur_engine_list.txt}"

mkdir "${DEST_DIR}/dart-archive/channels/stable/release" \
    "${DEST_DIR}/${FLUTTER_INFRA_BUCKET}/releases" \
    2>/dev/null || true

gsutil rsync -d -C -r -x '(1\..+/|\d{5}/|.+/api-docs)' gs://dart-archive/channels/stable/release \
    "${DEST_DIR}/dart-archive/channels/stable/release"
gsutil rsync -d -C -r -x '(dev|beta)' gs://${FLUTTER_INFRA_BUCKET}/releases \
    "${DEST_DIR}/${FLUTTER_INFRA_BUCKET}/releases"

: > "$cur_engine_list"
declare -A ENGINE_LISTED=()
declare -A ENGINE_SYNCED=()
declare -A ENGINE_FAILED=()

function curl_fetch() {
    local attempt
    for attempt in $(seq 1 "$CURL_RETRY_ATTEMPTS"); do
        if curl -fsSL "$@"; then
            return 0
        fi
        echo "WARN: metadata fetch attempt ${attempt}/${CURL_RETRY_ATTEMPTS} failed, retrying in ${CURL_RETRY_DELAY}s" >&2
        sleep "$CURL_RETRY_DELAY"
    done
    echo "ERROR: metadata fetch failed after ${CURL_RETRY_ATTEMPTS} attempts" >&2
    return 1
}

# valid engines are appended to cur_engine_list before the first rsync attempt (protected from cleanup);
# only successful rsyncs set ENGINE_SYNCED to skip duplicate rsyncs;
# return 0: already synced / newly synced, 1: invalid engine (abort before cleanup), 2: rsync failed (recorded, duplicates may retry)
function sync_engine() {
    local engine="$1"
    if [[ ! "$engine" =~ ^[0-9a-f]{40}$ ]]; then
        echo "ERROR: invalid engine version (expect 40 hex chars), got: '$engine'" >&2
        return 1
    fi
    if [[ -n "${ENGINE_SYNCED[$engine]:-}" ]]; then
        echo "======== engine $engine already synced, skipping duplicate ========"
        return 0
    fi
    if [[ -z "${ENGINE_LISTED[$engine]:-}" ]]; then
        ENGINE_LISTED[$engine]=1
        echo "$engine" >> "$cur_engine_list"
    fi
    local path="${FLUTTER_INFRA_BUCKET}/flutter/$engine"
    mkdir -p "${DEST_DIR}/$path" 2>/dev/null || true
    if gsutil -m rsync -d -C -r "gs://$path" "${DEST_DIR}/$path"; then
        ENGINE_SYNCED[$engine]=1
        unset "ENGINE_FAILED[$engine]"
        return 0
    fi
    echo "ERROR: rsync failed for engine $engine" >&2
    ENGINE_FAILED[$engine]=1
    return 2
}

engine_sync_failed=0

if [[ "$SYNC_FLUTTER_ENGINES" == "recent_tags" ]]; then
    tags_json=$(mktemp /tmp/flutter_tags_json.XXXXXX)
    tags_list=$(mktemp /tmp/flutter_tags_list.XXXXXX)
    if ! curl_fetch -H "Authorization: token $GITHUB_TOKEN" \
            "https://api.github.com/repos/flutter/flutter/tags" > "$tags_json"; then
        echo "ERROR: failed to fetch flutter tags, aborting before cleanup" >&2
        rm -f "$tags_json" "$tags_list"
        exit 1
    fi
    if ! jq -r '.[]| [.name]| @tsv' "$tags_json" > "$tags_list"; then
        echo "ERROR: failed to parse flutter tags, aborting before cleanup" >&2
        rm -f "$tags_json" "$tags_list"
        exit 1
    fi
    while IFS=$'\t' read -r name; do
        [[ -z "$name" ]] && continue
        if ! engine_version=$(curl_fetch "https://raw.githubusercontent.com/flutter/flutter/$name/bin/internal/engine.version"); then
            echo "ERROR: failed to fetch engine version for tag $name, aborting before cleanup" >&2
            engine_sync_failed=1
            break
        fi
        echo "======== tag $name, engine version ($engine_version) ========"
        sync_engine "$engine_version"
        rc=$?
        if [[ $rc -eq 1 ]]; then
            engine_sync_failed=1
            break
        fi
    done < "$tags_list"
    rm -f "$tags_json" "$tags_list"
elif [[ "$SYNC_FLUTTER_ENGINES" == "latest_tags" ]]; then
    for branch in stable beta dev; do
        if ! engine_version=$(curl_fetch "https://raw.githubusercontent.com/flutter/flutter/$branch/bin/internal/engine.version"); then
            echo "ERROR: failed to fetch engine version for branch $branch, aborting before cleanup" >&2
            engine_sync_failed=1
            break
        fi
        echo "======== branch ${branch}, engine version ($engine_version) ========"
        sync_engine "$engine_version"
        rc=$?
        if [[ $rc -eq 1 ]]; then
            engine_sync_failed=1
            break
        fi

        for i in "${DEST_DIR}/${FLUTTER_INFRA_BUCKET}/releases/${branch}/macos/"*.zip; do
            [[ -f "$i" ]] || continue
            engine_version=$(unzip -p "$i" flutter/bin/internal/engine.version)
            echo "======== installer name ${i##*/}, engine version ($engine_version) ========"
            sync_engine "$engine_version"
            rc=$?
            if [[ $rc -eq 1 ]]; then
                engine_sync_failed=1
                break 2
            fi
        done
    done
else
    echo "ERROR: unknown SYNC_FLUTTER_ENGINES mode: $SYNC_FLUTTER_ENGINES, aborting before cleanup" >&2
    exit 1
fi

if [[ ${#ENGINE_FAILED[@]} -gt 0 ]]; then
    echo "ERROR: rsync failed for engines: ${!ENGINE_FAILED[*]}" >&2
fi
if [[ "$engine_sync_failed" -ne 0 || ${#ENGINE_FAILED[@]} -gt 0 ]]; then
    echo "ERROR: engine sync incomplete, aborting before cleanup to avoid accidental deletion" >&2
    exit 1
fi

find "${DEST_DIR}/${FLUTTER_INFRA_BUCKET}/flutter" -maxdepth 1 -mindepth 1 -mtime +90 | while IFS= read -r line; do
    # $line looks like '/xxx/flutter/flutter_infra_release/flutter/ca7623eb39d74a8cbdd095fcc7db398267b6928f'
    version=${line##*/}
    if grep -qxF -- "$version" "$cur_engine_list"; then
        continue
    fi
    echo "Removing $line"
    rm -rf "$line"
done

for path in "${FLUTTER_INFRA_BUCKET}/ios-usb-dependencies" \
            "${FLUTTER_INFRA_BUCKET}/flutter/fonts" \
            "${FLUTTER_INFRA_BUCKET}/gradle-wrapper" \
            "download.flutter.io"
do
    mkdir -p "${DEST_DIR}/$path" 2>/dev/null || true
    gsutil rsync -d -C -r "gs://$path" "${DEST_DIR}/$path"
done
