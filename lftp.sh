#!/bin/bash

thread=${TUNASYNC_LFTP_CONCURRENT:-"5"}
opts=${TUNASYNC_LFTP_OPTIONS:-""}
ua=${TUNASYNC_LFTP_USER_AGENT:-"tunasync-scripts (+https://github.com/tuna/tunasync-scripts)"}


[ ! -d "${TUNASYNC_WORKING_DIR}" ] && mkdir -p "${TUNASYNC_WORKING_DIR}"
cd ${TUNASYNC_WORKING_DIR}
lftp "${TUNASYNC_UPSTREAM_URL}" -e "set cmd:fail-exit yes; set net:timeout 20; set net:max-retries 3; set http:user-agent ${ua}; mirror --verbose=2 --skip-noaccess -P ${thread} --delete ${opts} ; bye"
