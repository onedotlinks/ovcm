#!/bin/sh
# Master container: set up once, write one invite per expected worker into /shared, then run in the foreground.
set -eu
: "${OVCM_ADVERTISE:?set OVCM_ADVERTISE to an IP address of this container}"
if [ ! -f "$OVCM_HOME/config.json" ]; then
  ovcm init --role master --name "${OVCM_NAME:-master}" --advertise "$OVCM_ADVERTISE"
fi
# By default a worker starts at most one job a minute, to stay gentle on a machine someone is using.
if [ -n "${OVCM_START_STAGGER_S:-}" ]; then
  sed -i "s/\"start_stagger_s\": [0-9.]*/\"start_stagger_s\": $OVCM_START_STAGGER_S/" "$OVCM_HOME/config.json"
fi
(
  n=1
  while [ "$n" -le "${OVCM_INVITES:-2}" ]; do
    if [ -f "/shared/invite$n.json" ] || ovcm invite --out "/shared/invite$n.json" >/dev/null 2>&1; then
      n=$((n + 1))
    else
      sleep 2                               # master not up yet
    fi
  done
) &
rm -f "$OVCM_HOME"/run/*.pid        # a restarted container reuses pid 1, so an old pid file looks alive
exec ovcm start
