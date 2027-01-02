#!/bin/sh
# Worker container: enrol once with the invite the master left in /shared, then run in the foreground.
set -eu
: "${OVCM_MASTER:?set OVCM_MASTER, e.g. https://172.28.0.10:8443}"
: "${OVCM_INVITE:?set OVCM_INVITE, e.g. /shared/invite1.json}"
if [ ! -f "$OVCM_HOME/config.json" ]; then
  ovcm init --role worker --name "${OVCM_NAME:-worker}" --master "$OVCM_MASTER" \
    --cpu-slots "${OVCM_CPU_SLOTS:-2}" --memory-mib "${OVCM_MEMORY_MIB:-1024}"
fi
if [ ! -f "$OVCM_HOME/secrets/node.json" ]; then
  until [ -f "$OVCM_INVITE" ]; do sleep 2; done
  until ovcm join --invite-file "$OVCM_INVITE"; do sleep 3; done
fi
rm -f "$OVCM_HOME"/run/*.pid        # a restarted container reuses pid 1, so an old pid file looks alive
exec ovcm start
