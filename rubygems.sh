#!/bin/bash
GEM=${GEM:-"gem"}
export HOME="/tmp/rubygems"
CONF="$HOME/.gem/.mirrorrc"

mkdir -p "$HOME/.gem"

INIT=${INIT:-"0"}
BUSYBOX=${BUSYBOX:-"0"}

if [ ! -d "$TUNASYNC_WORKING_DIR" ]; then
	mkdir -p $TUNASYNC_WORKING_DIR
	INIT="1"
fi

echo "Syncing to $TUNASYNC_WORKING_DIR"

cat > $CONF << EOF
---
- from: https://rubygems.org
  to: ${TUNASYNC_WORKING_DIR}
  parallelism: 10
  retries: 2
  delete: true
  skiperror: true
EOF

if [[ -n "${RUBYGEMS_FALLBACK_PROXY:-}" ]]; then
	if ! curl --noproxy '*' -fsSI --connect-timeout 10 --max-time 20 https://rubygems.org/specs.4.8.gz >/dev/null 2>&1; then
		echo "Direct connection check failed, using fallback proxy"
		export http_proxy="$RUBYGEMS_FALLBACK_PROXY"
		export https_proxy="$RUBYGEMS_FALLBACK_PROXY"
	fi
fi

SPEC_FILES=("specs.4.8" "prerelease_specs.4.8" "latest_specs.4.8")
BACKUP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/rubygems-specs.XXXXXX")
if [[ -z "$BACKUP_DIR" || ! -d "$BACKUP_DIR" ]]; then
	echo "Failed to create index backup directory" >&2
	exit 1
fi
trap 'rm -rf "$BACKUP_DIR"' EXIT

for f in "${SPEC_FILES[@]}"; do
	for suffix in "" ".gz"; do
		if [[ -s "$TUNASYNC_WORKING_DIR/$f$suffix" ]]; then
			cp -p "$TUNASYNC_WORKING_DIR/$f$suffix" "$BACKUP_DIR/$f$suffix"
		fi
	done
done

if [[ $INIT == "0" ]]; then
	if [[ $BUSYBOX == "0" ]]; then
		timeout -s INT 7200 $GEM mirror -V
	else
		timeout -t 7200 -s INT $GEM mirror -V
	fi
else
	$GEM mirror -V
fi

ret=$?
if [[ $ret == 124 ]]; then
	echo 'Sync timeout (/_\\)'
fi

if [[ $INIT != "1" ]]; then
	index_broken=0
	for f in "${SPEC_FILES[@]}"; do
		if [[ ! -s "$TUNASYNC_WORKING_DIR/$f" || ! -s "$TUNASYNC_WORKING_DIR/$f.gz" ]]; then
			echo "Index $f or $f.gz is missing or empty, restoring from backup"
			if [[ -f "$BACKUP_DIR/$f" && -f "$BACKUP_DIR/$f.gz" ]]; then
				cp -p "$BACKUP_DIR/$f" "$TUNASYNC_WORKING_DIR/$f"
				cp -p "$BACKUP_DIR/$f.gz" "$TUNASYNC_WORKING_DIR/$f.gz"
			else
				for suffix in "" ".gz"; do
					if [[ ! -s "$TUNASYNC_WORKING_DIR/$f$suffix" && -f "$BACKUP_DIR/$f$suffix" ]]; then
						cp -p "$BACKUP_DIR/$f$suffix" "$TUNASYNC_WORKING_DIR/$f$suffix"
					fi
				done
			fi
			index_broken=1
		fi
	done
	if [[ $index_broken == 1 && $ret == 0 ]]; then
		ret=1
	fi
fi

if [[ $ret == 0 ]]; then
	curl -fsSL https://rubygems.org/versions > "$TUNASYNC_WORKING_DIR/.versions.new" && \
		mv "$TUNASYNC_WORKING_DIR/.versions.new" "$TUNASYNC_WORKING_DIR/versions"
	ret=$?
fi

exit $ret
