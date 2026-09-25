#!/bin/bash
# ftpsync wrapper for tunasync
# requires: ftpsync, rsync
set -e 
set -o pipefail
set -u

export LOGNAME=tunasync
FTPSYNC="${FTPSYNC:-"ftpsync"}"
FTPSYNC_LOG_DIR="${FTPSYNC_LOG_DIR:-"/var/log/ftpsync"}"

trap 'kill $(jobs -p)' EXIT

# Clean up stale ftpsync locks left behind by killed runs.
# tunasync never runs two instances of the same job concurrently,
# so any pre-existing lock older than 12h belongs to a dead run.
if [[ -n "${TUNASYNC_WORKING_DIR:-}" ]]; then
	for lock in "${TUNASYNC_WORKING_DIR}"/Archive-Update-in-Progress-*; do
		[[ -e "${lock}" ]] || continue
		# Conditional pipeline instead of a command-substitution emptiness
		# test, so a find error cannot kill the script under set -e/pipefail.
		# -type f skips directories, on which rm -f would fail and abort.
		if find "${lock}" -type f -mmin +720 -print -quit 2>/dev/null | grep -q .; then
			rm -f "${lock}"
			echo "Removed stale lock: ${lock}"
		fi
	done
fi

if [[ $1 == sync:archive:* ]]; then
	${FTPSYNC} $1 &
	PID=$!
	jobname=${1##sync:archive:}
	jobname=${jobname//\/}
	jobname=${jobname//.}
	sleep 2
	if [[ ! -f ${FTPSYNC_LOG_DIR}/ftpsync-${jobname}.log ]]; then
		echo "Failed to start ftpsync, please check configuration file."
		exit 1
	fi
	tail --retry -f "${FTPSYNC_LOG_DIR}/ftpsync-${jobname}.log" &
	tail --retry -f "${FTPSYNC_LOG_DIR}/rsync-ftpsync-${jobname}.log" &
	tail --retry -f "${FTPSYNC_LOG_DIR}/rsync-ftpsync-${jobname}.error" &
	wait $PID
	sz=$(tail -n 15 ${FTPSYNC_LOG_DIR}/rsync-ftpsync-${jobname}.log.0|grep -Po '(?<=Total file size: )\d+')
	[[ -z "$sz" ]] || echo "Total size is" $(numfmt --to=iec $sz)
else
	echo "Invalid command line"
	exit 1
fi
