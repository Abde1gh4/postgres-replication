#!/usr/bin/env bash
# Re-attach the primary (node 0) in Pgpool automatically once it is back,
# ONLY if it is still the primary and the standby was never promoted.
# Runs as the 'postgres' user on the Pgpool VM (needs ~/.pcppass and ~/.pgpass).
set -u
PRIMARY_NODE=0
DB1=192.168.10.11          # node 0 (primary)
DB2=192.168.10.12          # node 1 (standby)
CHECK_USER=repl_user
PCP="-w -h localhost -p 9898 -U postgres"
TAG=pgpool-primary-reattach

log(){ logger -t "$TAG" "$*"; }

# 1. Is node 0 down in Pgpool?
status=$(pcp_node_info $PCP -n "$PRIMARY_NODE" -v 2>/dev/null | awk -F: '/^Status Name/{gsub(/ /,"",$2); print $2}')
[ -z "$status" ] && { log "cannot query PCP (pgpool down or .pcppass missing)"; exit 0; }
[ "$status" != "down" ] && exit 0          # nothing to do

q(){ psql -h "$1" -U "$CHECK_USER" -d postgres -w -Atc "SELECT pg_is_in_recovery();" 2>/dev/null; }

# 2. DB1 reachable and still a primary?
r1=$(q "$DB1")
[ "$r1" != "f" ] && { log "node $PRIMARY_NODE down; DB1 not ready as primary (pg_is_in_recovery='$r1') - skip"; exit 0; }

# 3. DB2 still a standby? (proves no promotion happened -> no split-brain)
r2=$(q "$DB2")
[ "$r2" != "t" ] && { log "DB2 is not a standby (pg_is_in_recovery='$r2') - possible failover, NOT re-attaching DB1"; exit 0; }

if pcp_attach_node $PCP -n "$PRIMARY_NODE" >/dev/null 2>&1; then
  log "DB1 back as primary, DB2 still standby -> node $PRIMARY_NODE re-attached"
else
  log "pcp_attach_node failed for node $PRIMARY_NODE"
fi
