#!/usr/bin/env bash
# Applies all lab settings to /etc/pgpool2/pgpool.conf IN PLACE
# (uncomments/replaces existing lines, appends missing ones, never duplicates).
# Usage: sudo bash pgpool-setconf.sh   — edit the IPs below first.
set -euo pipefail
F=${F:-/etc/pgpool2/pgpool.conf}
DB1=192.168.10.11
DB2=192.168.10.12
APPNAME="16/main"          # = application_name in pg_stat_replication on the primary
[ -f "$F" ] || { echo "$F not found"; exit 1; }
cp -p "$F" "$F.bak.$(date +%F-%H%M%S)"

setconf(){ sed -i -E "s|^[#[:space:]]*($1)[[:space:]]*=.*|\1 = $2|" "$F"; grep -qE "^$1 = " "$F" || echo "$1 = $2" >> "$F"; }

setconf backend_clustering_mode "'streaming_replication'"
setconf listen_addresses "'*'"
setconf port 9999

setconf backend_hostname0 "'$DB1'"
setconf backend_port0 5432
setconf backend_weight0 0
setconf backend_flag0 "'ALWAYS_PRIMARY'"
setconf backend_data_directory0 "'/var/lib/postgresql/16/main'"
setconf backend_application_name0 "'$APPNAME'"

setconf backend_hostname1 "'$DB2'"
setconf backend_port1 5432
setconf backend_weight1 1
setconf backend_flag1 "'ALLOW_TO_FAILOVER'"
setconf backend_data_directory1 "'/var/lib/postgresql/16/main'"
setconf backend_application_name1 "'$APPNAME'"

setconf load_balance_mode on
setconf sr_check_period 10
setconf sr_check_user "'repl_user'"
setconf sr_check_password "''"
setconf sr_check_database "'postgres'"
setconf health_check_period 10
setconf health_check_timeout 20
setconf health_check_user "'repl_user'"
setconf health_check_password "''"
setconf health_check_max_retries 5
setconf health_check_retry_delay 3

setconf failover_command "''"
setconf failover_on_backend_error on
setconf auto_failback on
setconf auto_failback_interval 60

setconf num_init_children 32
setconf max_pool 4
setconf client_idle_limit 600
setconf enable_pool_hba on
setconf pool_passwd "'pool_passwd'"
setconf pid_file_name "'/var/run/pgpool/pgpool.pid'"
setconf logdir "'/var/log/pgpool2'"

dups=$(grep -E '^\s*[a-z_0-9]+\s*=' "$F" | awk -F= '{gsub(/ /,"",$1); print $1}' | sort | uniq -d)
[ -z "$dups" ] && echo "OK: no duplicate settings" || { echo "DUPLICATES:"; echo "$dups"; }
grep -nE '^backend_(hostname|weight|flag|application_name)[01]' "$F"
echo "Now: systemctl restart pgpool2"
