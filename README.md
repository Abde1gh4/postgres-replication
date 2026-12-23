# PostgreSQL 16 Streaming Replication + Pgpool-II — Lab-Validated Guide

A primary and a hot standby with streaming replication, behind Pgpool-II for read/write splitting, on Ubuntu 24.04. Includes automatic standby re-attach, a manual failover/failback runbook, a test dataset and a web UI to watch routing, run stress tests and measure outages.

Built and tested in a lab ([test status](#part-d--tests)). Every error met along the way is in [Troubleshooting](#troubleshooting), and its fix is built into the step where it applies.

**Validated with:** Ubuntu 24.04 · PostgreSQL 16 (Ubuntu package) · Pgpool-II 4.3.7 (Ubuntu package)

> All IPs, names and passwords are examples — see [Variables](#variables-to-replace).

---

## Contents
- [Architecture](#architecture)
- [Design decisions, limits and next steps](#design-decisions-limits-and-next-steps)
- [Rules that save hours](#rules-that-save-hours)
- [Part 0 — Install / reset](#part-0--install--reset)
- [Part A — DB1 primary](#part-a--db1-primary)
- [Part B — DB2 standby](#part-b--db2-standby)
- [Part C — Pgpool-II](#part-c--pgpool-ii)
- [Part D — Tests](#part-d--tests)
- [Part E — Day-to-day operations](#part-e--day-to-day-operations)
- [Part F — Failover and failback runbook](#part-f--failover-and-failback-runbook)
- [Backup and monitoring](#backup-and-monitoring)
- [Troubleshooting](#troubleshooting)
- [Repository contents](#repository-contents)

---

## Architecture

```
              clients / app / UI
                     │  :9999
              ┌──────▼──────┐
              │  Pgpool-II  │  writes → primary · reads → standby
              └──┬───────┬──┘
          writes │       │ reads
          ┌──────▼──┐  ┌─▼────────┐
          │   DB1   │──▶   DB2    │   streaming replication (WAL)
          │ primary │  │ standby  │   + physical replication slot
          └─────────┘  └──────────┘
```

### Variables to replace

| Example | Meaning |
|---|---|
| `192.168.10.11` | DB1 — primary |
| `192.168.10.12` | DB2 — standby |
| `192.168.10.13` | Pgpool-II VM |
| `192.168.10.0/24` | Lab subnet |
| `appdb` / `app_user` | Application database / role |
| `REPL_PASSWORD`, `APP_PASSWORD`, `POSTGRES_PASSWORD`, `PCP_PASSWORD` | Passwords — generate with `openssl rand -base64 24`, store in a vault, never commit |

---

## Design decisions, limits and next steps

**Goal:** keep a live second copy of the database, send reads to it, and keep the design simple enough for a small team to run.

| Decision | Why | Trade-off |
|---|---|---|
| **Asynchronous** replication | No write waits for the standby | A primary crash can lose the last few seconds of writes |
| **No automatic promotion** (`failover_command = ''`) | With 2 nodes, nothing can tell "DB1 is dead" from "network cut", so auto-promotion risks split-brain | Writes stop until DB1 returns or a human promotes DB2 ([Part F](#part-f--failover-and-failback-runbook)) |
| Primary pinned with `ALWAYS_PRIMARY` | Pgpool never guesses which node is primary | Roles are swapped by hand after a failover |
| **Automatic re-attach of the standby** (`auto_failback`) | A restarted standby comes back without anyone stepping in | Only for the standby; the primary is re-attached by hand or by the [guarded script](#optional-automatic-re-attach-of-the-primary) |
| One Pgpool node | Fewer moving parts | Pgpool is a **single point of failure** |
| Replication slot | The standby can't fall behind past the WAL the primary keeps | If the standby stays down, WAL piles up on the primary's disk |

| | This design | Typical production HA |
|---|---|---|
| Data loss on primary crash (RPO) | Seconds (async) | 0 (synchronous standby) |
| Write downtime on primary loss (RTO) | Minutes, manual | ~10–30 s, automatic |
| Single points of failure | Pgpool | None |
| Size | 3 VMs, no cluster manager | 6–8 VMs, Patroni + etcd + HAProxy |
| Good fit | Moderate load, read-heavy apps, a team that prefers simple and manual failover | Writes must survive any single failure without anyone stepping in |

**Not covered by replication:** a bad `DELETE`, a dropped table or ransomware reach the standby within milliseconds. You also need [backups](#backup-and-monitoring).

### Next steps
| Step | Removes |
|---|---|
| Backups with point-in-time recovery (pgBackRest, or `pg_basebackup` + WAL archiving) | Data loss from human error or corruption |
| `max_slot_wal_keep_size` on the primary | Full disk when the standby is down for a long time |
| Monitoring and alerts (Prometheus + postgres_exporter, or Zabbix) on lag, slot, node status | Failures nobody notices |
| A synchronous standby (`synchronous_standby_names`) | Data loss on primary crash (RPO 0), at the cost of write latency |
| Pgpool **watchdog** with 3 Pgpool nodes + a virtual IP | Pgpool as a single point of failure |
| **Patroni + etcd (3 nodes) + HAProxy/keepalived** | Manual failover: automatic promotion with quorum, old primary rejoins by itself |
| TLS between clients, Pgpool and the nodes | Passwords and data in clear text on the network |
| Ansible playbooks for all of the above | Hand-typed, drifting configuration |

---

## Rules that save hours

1. **Never replace `postgresql.conf`.** Put your settings in `conf.d/` (Ubuntu already has `include_dir = 'conf.d'`). Replacing the file removes `data_directory`, `hba_file`… and the cluster won't start.
2. **Config files are not replicated.** Everything under `/etc/postgresql/16/main/` is local to each node → apply it on **both** DB1 and DB2.
3. **Users and databases: create them on the primary only.** They replicate. A standby refuses writes.
4. **Check the cluster with `pg_lsclusters`**, not `systemctl status postgresql` — that wrapper unit always shows `active (exited)`, even when the cluster is down.
5. **PostgreSQL commands run as the `postgres` system user** (`sudo -u postgres …`), never as root.
6. **The PCP password is not a PostgreSQL password.** Two separate systems.

| Lives in | Replicated? |
|---|---|
| Databases, tables, rows, roles, passwords | ✅ yes |
| `postgresql.conf`, `conf.d/*`, `pg_hba.conf` (`/etc/...`) | ❌ no — per node |
| `postgresql.auto.conf`, `standby.signal` (data dir) | ❌ no — written once by `pg_basebackup -R` |
| Replication slots | ❌ no — per node |

---

## Part 0 — Install / reset

### Install
```bash
# DB1 and DB2
sudo apt update && sudo apt install -y postgresql
sudo pg_lsclusters                 # 16 main 5432 online

# Pgpool VM
sudo apt update && sudo apt install -y pgpool2 postgresql-client
pgpool --version
```
PostgreSQL 16 ships with Ubuntu 24.04 — no extra repository needed.

### Reset to a clean state (re-run the lab)
```bash
# DB1 and DB2 — wipes config AND data
sudo pg_dropcluster --stop 16 main
sudo pg_createcluster 16 main --start

# Pgpool VM — restores default config files
sudo systemctl stop pgpool2
sudo cp -a /etc/pgpool2 /root/pgpool2.bak.$(date +%F)
sudo rm -f /etc/pgpool2/{pgpool.conf,pool_hba.conf,pcp.conf,pool_passwd} /var/log/pgpool2/pgpool_status
sudo apt install --reinstall -y -o Dpkg::Options::=--force-confmiss pgpool2
ls /etc/pgpool2/        # pgpool.conf missing? restore your .orig copy, or the package sample (dpkg -L pgpool2 | grep -i sample)
```
Tip: before your first edit, keep a pristine copy: `sudo cp -p /etc/pgpool2/pgpool.conf /etc/pgpool2/pgpool.conf.orig`.

---

## Part A — DB1 primary

### A.1 Replication settings — drop-in file
Ubuntu's `postgresql.conf` ends with `include_dir = 'conf.d'`, so any `.conf` file in that folder is loaded. Create one for replication:
```bash
sudo nano /etc/postgresql/16/main/conf.d/10-replication.conf
```
```ini
listen_addresses = '*'
wal_level = replica
max_wal_senders = 10
max_replication_slots = 10
wal_keep_size = 1GB
wal_log_hints = on
hot_standby = on
max_standby_streaming_delay = 30s
wal_sender_timeout = 120s
wal_receiver_timeout = 120s
log_min_duration_statement = 1000
```

| Setting | Why |
|---|---|
| `listen_addresses = '*'` | Default is `localhost` → DB2/Pgpool get `Connection refused` |
| `wal_level = replica`, `max_wal_senders`, `max_replication_slots` | Required for streaming replication |
| `wal_keep_size` | Extra WAL safety net on top of the slot |
| `wal_log_hints = on` | Enables `pg_rewind` later — must be set **before** an incident |
| `hot_standby`, `max_standby_streaming_delay` | Only used on the standby; harmless on the primary, keeps both files identical |
| `wal_*_timeout = 120s` | Tolerates network hiccups |
| `log_min_duration_statement = 1000` | Logs queries slower than 1 s |

Why a separate file: the base file stays untouched, your changes are in one place you can copy to DB2, and rollback = delete the file.

**If a setting appears more than once, the last one read wins:** `postgresql.conf` → `conf.d/*.conf` in alphabetical order (`include_dir` is the last line on Ubuntu) → `postgresql.auto.conf` (written by `ALTER SYSTEM`, overrides every file). A line added at the end of `postgresql.conf`, after `include_dir`, silently beats `conf.d`.

```sql
-- before reload: typos / invalid values in the files on disk
SELECT sourcefile, sourceline, name, error FROM pg_file_settings WHERE error IS NOT NULL;
-- every duplicate, and which line wins (applied = t)
SELECT name, sourcefile, sourceline, setting, applied FROM pg_file_settings
WHERE name IN (SELECT name FROM pg_file_settings GROUP BY name HAVING count(*) > 1) ORDER BY name, seqno;
-- after reload: what still needs a restart
SELECT name FROM pg_settings WHERE pending_restart;
```

### A.2 `pg_hba.conf`
```bash
sudo nano /etc/postgresql/16/main/pg_hba.conf
```
Add at the end of the file:
```
# --- replication + pgpool ---
host    replication    repl_user                   192.168.10.11/32    scram-sha-256
host    replication    repl_user                   192.168.10.12/32    scram-sha-256
host    all            repl_user,app_user,postgres 192.168.10.13/32    scram-sha-256
host    all            app_user                    192.168.10.0/24     scram-sha-256
```

| Line | Who | Why |
|---|---|---|
| `replication … .12` | DB2 → DB1 | Streaming + `pg_basebackup` |
| `replication … .11` | DB1 → DB2 | Used after a failover (DB1 becomes standby of DB2); keeps both files identical |
| `all … .13` | Pgpool → DBs | Health/replication checks (`repl_user`), app traffic (`app_user`), admin (`postgres`) |
| `all app_user /24` | Lab machines → DBs directly | Testing without Pgpool — remove in production |

`replication` is a keyword (replication connections), not a database name. Local logins (`sudo -u postgres psql`, `psql -h localhost`) are covered by Ubuntu's default lines.

### A.3 Restart + firewall
```bash
sudo systemctl restart postgresql@16-main
sudo pg_lsclusters                  # online
sudo ss -tlnp | grep 5432           # 0.0.0.0:5432  (not 127.0.0.1)
sudo ufw status                     # if active:
sudo ufw allow from 192.168.10.0/24 to any port 5432 proto tcp
```

### A.4 Roles, database, slot
```bash
sudo -u postgres psql -c "CREATE ROLE repl_user WITH REPLICATION LOGIN PASSWORD 'REPL_PASSWORD';"
sudo -u postgres psql -c "GRANT pg_monitor TO repl_user;"
sudo -u postgres psql -c "CREATE ROLE app_user WITH LOGIN PASSWORD 'APP_PASSWORD';"
sudo -u postgres psql -c "ALTER ROLE postgres WITH PASSWORD 'POSTGRES_PASSWORD';"
sudo -u postgres psql -c "CREATE DATABASE appdb OWNER app_user;"
sudo -u postgres psql -c "SELECT pg_create_physical_replication_slot('db2_slot');"
```

| Item | Why |
|---|---|
| `repl_user` (REPLICATION, not superuser) | Least privilege for replication and Pgpool checks |
| `GRANT pg_monitor` | Without it, `pg_stat_replication.state` is hidden from `repl_user` → Pgpool shows an empty `replication_state` and **auto_failback never fires** |
| `app_user` owning `appdb` | Application traffic never uses the superuser |
| `postgres` password | Needed only if admin goes through Pgpool (peer auth works locally without it) |
| `db2_slot` | DB1 keeps WAL until DB2 has received it → no `requested WAL segment has already been removed` |

### A.5 Test data (optional)
```bash
psql -h localhost -U app_user -d appdb -f sql/01_test_dataset.sql
```
✅ Ends with `order_items | 1500000`. Keep `-h localhost` (without it, peer authentication fails: there is no `app_user` Linux user) and run it as yourself, not `sudo -u postgres`, when the file is in your home folder.

---

## Part B — DB2 standby

### B.1 Same configuration as DB1
Run **A.1, A.2 and A.3** on DB2 unchanged (or `scp` the two files from DB1). DB2 still has Ubuntu defaults otherwise: it listens on localhost only and rejects Pgpool.

Must-match rule: `max_connections`, `max_worker_processes`, `max_wal_senders`, `max_prepared_transactions`, `max_locks_per_transaction` on the standby must be **≥** the primary, or it refuses to start. Identical files guarantee it.

### B.2 Dry run before wiping anything
```bash
nc -zv 192.168.10.11 5432
sudo -u postgres pg_basebackup -h 192.168.10.11 -U repl_user \
  --target=blackhole -X none --checkpoint=fast -v -P
```
`--target=blackhole` builds the backup on DB1 and discards it — it proves network, `pg_hba.conf`, password and REPLICATION right **before** you empty DB2. ✅ only `NOTICE: WAL archiving is not enabled` + `base backup completed`.

`--checkpoint=fast`: without it, `pg_basebackup` silently waits for the next scheduled checkpoint (up to 5 min) and looks frozen.

### B.3 Clone DB1
```bash
sudo systemctl stop postgresql@16-main
sudo -u postgres rm -rf /var/lib/postgresql/16/main/*
sudo -u postgres pg_basebackup -h 192.168.10.11 -U repl_user \
  -D /var/lib/postgresql/16/main -X stream -R -S db2_slot --checkpoint=fast -v -P
sudo systemctl start postgresql@16-main
```

| Option | Role |
|---|---|
| `-X stream` | Streams WAL during the copy → consistent clone |
| `-R` | Writes `standby.signal` + `primary_conninfo` → starts as a standby |
| `-S db2_slot` | Uses the slot from A.4 |

### B.4 Checks
```bash
# DB2
sudo pg_lsclusters                                               # online,recovery
sudo -u postgres psql -Atc "SELECT pg_is_in_recovery();"         # t
psql -h localhost -U app_user -d appdb -Atc "SELECT count(*) FROM shop.order_items;"   # 1500000
psql -h localhost -U app_user -d appdb -c "INSERT INTO shop.regions VALUES (99,'x');"  # ERROR: read-only transaction

# DB1
sudo -u postgres psql -c "SELECT application_name, client_addr, state FROM pg_stat_replication;"
#  16/main | 192.168.10.12 | streaming
```
Note the `application_name` (`16/main` on Ubuntu = `cluster_name`) — Pgpool needs it in C.3.

---

## Part C — Pgpool-II

### C.1 Prerequisites
```bash
nc -zv 192.168.10.11 5432 && nc -zv 192.168.10.12 5432
id postgres || sudo useradd -r -m -d /var/lib/postgresql -s /bin/bash postgres
sudo mkdir -p /var/log/pgpool2
sudo chown -R postgres:postgres /var/log/pgpool2 /etc/pgpool2
```
The `pgpool2` service runs as `User=postgres`; without that system user it fails with `status=217/USER`.

### C.2 PID directory that survives reboots
```bash
sudo systemctl edit pgpool2
```
In the editor that opens, add:
```ini
[Service]
RuntimeDirectory=pgpool
RuntimeDirectoryMode=0755
```
Save and close; `systemctl edit` reloads systemd for you.
`/var/run` is tmpfs: a directory created by hand disappears at reboot and Pgpool then fails with `Permission denied` on its PID file. `RuntimeDirectory=` recreates it at every start.

### C.3 `pgpool.conf` — edited in place
Keep a copy of the original, then open the file:
```bash
sudo cp -p /etc/pgpool2/pgpool.conf /etc/pgpool2/pgpool.conf.orig
sudo nano /etc/pgpool2/pgpool.conf
```
Most of these lines already exist, commented out. Find each one (`Ctrl+W` in nano), remove the `#` and set the value. Don't add a second copy of a line that's already there: the last one in the file wins, and duplicates are hard to spot later.

```ini
# --- general ---
backend_clustering_mode = 'streaming_replication'
listen_addresses = '*'
port = 9999

# --- node 0: DB1, primary, receives no balanced reads ---
backend_hostname0 = '192.168.10.11'
backend_port0 = 5432
backend_weight0 = 0
backend_flag0 = 'ALWAYS_PRIMARY'
backend_data_directory0 = '/var/lib/postgresql/16/main'
backend_application_name0 = '16/main'

# --- node 1: DB2, standby, receives all balanced reads ---
backend_hostname1 = '192.168.10.12'
backend_port1 = 5432
backend_weight1 = 1
backend_flag1 = 'ALLOW_TO_FAILOVER'
backend_data_directory1 = '/var/lib/postgresql/16/main'
backend_application_name1 = '16/main'

# --- load balancing and checks (passwords come from pool_passwd) ---
load_balance_mode = on
sr_check_period = 10
sr_check_user = 'repl_user'
sr_check_password = ''
sr_check_database = 'postgres'
health_check_period = 10
health_check_timeout = 20
health_check_user = 'repl_user'
health_check_password = ''
health_check_max_retries = 5
health_check_retry_delay = 3

# --- failure handling: detach only, never promote ---
failover_command = ''
failover_on_backend_error = on
auto_failback = on
auto_failback_interval = 60

# --- connections, auth, paths ---
num_init_children = 32
max_pool = 4
client_idle_limit = 600
enable_pool_hba = on
pool_passwd = 'pool_passwd'
pid_file_name = '/var/run/pgpool/pgpool.pid'
logdir = '/var/log/pgpool2'
```

Then check that each setting appears once and the node lines are right:
```bash
sudo grep -vE '^\s*(#|$)' /etc/pgpool2/pgpool.conf | cut -d= -f1 | tr -d ' ' | sort | uniq -d   # nothing = no duplicates
sudo grep -E '^backend_(hostname|weight|flag)' /etc/pgpool2/pgpool.conf
```
Rebuilding often? [`config/pgpool-setconf.sh`](config/pgpool-setconf.sh) makes the same edits in one go.

| Setting | Meaning | Pitfall avoided |
|---|---|---|
| `backend_weight0 = 0` / `backend_weight1 = 1` | Share of **load-balanced reads** per node (relative). 0 = never receives balanced reads | Weights swapped → all reads land on the primary |
| `backend_flag0 = 'ALWAYS_PRIMARY'` | DB1 is the primary, no auto-detection | `ALWAYS_MASTER` is obsolete |
| `backend_flag1 = 'ALLOW_TO_FAILOVER'` | Pgpool may **detach** a dead standby | ⚠️ With `DISALLOW_TO_FAILOVER`, a stopped standby makes **every** connection fail (`failed to create a backend connection … executing failover on backend`) — even writes to the healthy primary |
| `failover_command = ''` | "Failover" = detach only. Nothing is ever promoted automatically | Safe without Patroni/repmgr |
| `backend_application_nameN` | Name of the standby in `pg_stat_replication` | Missing → empty `replication_state`, auto_failback never fires |
| `auto_failback = on` | Re-attaches a standby once it streams again. Needs `ALLOW_TO_FAILOVER`, a matching `backend_application_nameN`, `pg_monitor` for `sr_check_user`, and a node detached by a failure (not by `pcp_detach_node`) | Standby stays `down` forever after a restart |
| `*_password = ''` | Read the password from `pool_passwd` | — |
| `health_check_max_retries/retry_delay` | Tolerance before marking a node down | One missed check → spurious detach |
| `sr_check_database = 'postgres'` | Lag check DB, independent from app data | — |
| `pid_file_name` / `logdir` | Pgpool-owned paths | Permission errors |

Reads still go to the primary — whatever the weights — inside a transaction that already wrote, with the `/*NO LOAD BALANCE*/` hint, when the standby is down, and **for any query calling a VOLATILE function** (`pg_is_in_recovery()`, `now()`, `random()`…). List safe ones in `read_only_function_list` if needed.

### C.4 Passwords — AES, never `pg_md5`
```bash
# encryption key, in the home of the user Pgpool runs as
sudo -u postgres sh -c 'openssl rand -base64 24 > ~/.pgpoolkey'
sudo chmod 600 /var/lib/postgresql/.pgpoolkey

# one entry per user; each command prompts for that user's password
sudo -u postgres pg_enc -m -k /var/lib/postgresql/.pgpoolkey -u repl_user -p
sudo -u postgres pg_enc -m -k /var/lib/postgresql/.pgpoolkey -u app_user -p
sudo -u postgres pg_enc -m -k /var/lib/postgresql/.pgpoolkey -u postgres -p

sudo cat /etc/pgpool2/pool_passwd          # every line: user:AES...
```
Type exactly the passwords set in A.4. MD5 entries cannot answer SCRAM → endless `authenticate kind = 10` then timeout. Any password change on the DB → re-run `pg_enc` for that user **and** update every client (e.g. the UI `.env`).

### C.5 `pool_hba.conf`, `pcp.conf`, `.pcppass`
**`pool_hba.conf`** — who may connect to Pgpool on port 9999 (a client on the Pgpool VM itself must use the LAN IP, not `127.0.0.1`). `sudo nano /etc/pgpool2/pool_hba.conf` and add at the end:
```
host    all    all    192.168.10.0/24    scram-sha-256
```

**`pcp.conf`** — the login for PCP, Pgpool's admin channel (port 9898, localhost only). The user name is free and has nothing to do with PostgreSQL. Hash the password you chose, then paste the result into the file:
```bash
pg_md5 PCP_PASSWORD                 # prints a 32-character hash
sudo nano /etc/pgpool2/pcp.conf     # add:  postgres:<that hash>
```

**`.pcppass`** — lets `pcp_*` commands run without a prompt (`-w`):
```bash
sudo -u postgres nano /var/lib/postgresql/.pcppass     # add:  localhost:9898:postgres:PCP_PASSWORD
sudo chmod 600 /var/lib/postgresql/.pcppass
```

### C.6 Start
```bash
sudo rm -f /var/log/pgpool2/pgpool_status
sudo systemctl restart pgpool2 && sudo systemctl enable pgpool2
sudo systemctl status pgpool2 --no-pager
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -P pager=off -c "SHOW pool_nodes;"
```
✅ Expected:

| node | hostname | status | lb_weight | role / pg_role | load_balance_node | replication_state |
|---|---|---|---|---|---|---|
| 0 | 192.168.10.11 | up | 0 | primary / primary | false | *(empty — normal for a primary)* |
| 1 | 192.168.10.12 | up | 1 | standby / standby | true | **streaming** |

`role` = what Pgpool believes (config), `pg_role` = what PostgreSQL really is. They must match.

---

## Part D — Tests

From any machine in the subnet, or with the [web UI](ui/):

```bash
P="psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -P pager=off -Atc"
$P "SELECT inet_server_addr();"                                    # 192.168.10.12 (standby)
$P "BEGIN; INSERT INTO shop.regions VALUES (97,'t'); SELECT inet_server_addr(); ROLLBACK;"   # .11
$P "/*NO LOAD BALANCE*/ SELECT inet_server_addr();"                 # .11
```

| # | Action | Expected | Lab |
|---|---|---|---|
| 1 | SELECT ×10 | all on **DB2** | ✅ |
| 2 | INSERT / UPDATE / SELECT in write TX / `NO LOAD BALANCE` | all on **DB1** | ✅ |
| 3 | INSERT then SELECT | new row already visible on DB2 | ✅ |
| 4 | DB2: `sudo systemctl stop postgresql@16-main` | node 1 `down` within ~15–35 s · SELECT → DB1 · INSERT still OK | ✅ |
| 5 | DB2: `sudo systemctl start postgresql@16-main` | node 1 back `up` **automatically** (~15–70 s), log: `request auto failback, node id:1` | ✅ |
| 6 | DB1: stop | node 0 `down` · SELECT OK on DB2 · INSERT fails `read-only transaction` (no automatic promotion, by design) | ✅ |
| 7 | DB1: start, then `sudo -u postgres pcp_attach_node -w -h localhost -p 9898 -U postgres -n 0` | node 0 `up`, INSERT OK. Pgpool never re-attaches a primary by itself (see [optional script](#optional-automatic-re-attach-of-the-primary)) | ✅ |
| 8 | Pgpool VM: `sudo reboot` | both nodes `up` after boot, no manual step | ⏳ to confirm |

Watch Pgpool react: `sudo journalctl -u pgpool2 -f | grep -iE "failover|failback|health"`

### Stress tests and measured limits
Run with the [lab UI](ui/): the **Stress** tab drives `pgbench` (results export to CSV), and the **Resilience** tab keeps reading and writing through failures and reports the longest outage. Full plan: [ui/README.md](ui/README.md#suggested-test-plan).

| # | Test | How | Expected limit | Measured |
|---|---|---|---|---|
| S1 | Pgpool overhead | Stress · read · 16 clients · DB2 direct vs Pgpool | Small drop in TPS, extra latency per query | — |
| S2 | Read scaling | Stress · read · 32 clients · weights 0/1 vs 1/1 | Reads spread over both nodes when weights allow | — |
| S3 | Write ceiling | Stress · write · 16 clients · 120 s | Fixed by one primary; writes don't scale | — |
| S4 | Connection limit | Stress · read · 40 clients (> `num_init_children = 32`) | Clients 33+ queue: latency jumps, no errors | — |
| S5 | Replication lag | Stress · write, watch the lag chart | Standby reads a few seconds / MB behind under load | — |
| R1 | Standby down | Resilience · stop DB2 | Read errors until Pgpool detaches DB2 (~15–35 s), then reads on DB1; writes unaffected | — |
| R2 | Primary down | Resilience · stop DB1 | Writes fail until DB1 returns or DB2 is promoted | — |
| R3 | Pgpool down | Resilience · stop `pgpool2` | Total outage (single point of failure) | — |
| R4 | Standby down 10 min under writes | Stop DB2 + Stress write, watch the slot on DB1 | WAL grows on DB1 without limit | — |
| R5 | Long query on the standby | `SELECT pg_sleep(120) …` on DB2 during writes on DB1 | Cancelled after 30 s: `conflict with recovery` | — |

Lab VMs share one host's CPU and disk: the numbers show **relative** behaviour, not production capacity.

---

## Part E — Day-to-day operations

### `pgpool_status`
`/var/log/pgpool2/pgpool_status` remembers each node's `up`/`down` across Pgpool restarts, so a node that failed is not silently re-attached. Consequence: after you fix a node, Pgpool may keep it `down` until you re-attach it — a restart alone is not enough.

| Situation | Action |
|---|---|
| Standby back and streaming | Nothing — `auto_failback` |
| Primary back | `pcp_attach_node -n 0` |
| Any node, no restart wanted | `pcp_attach_node -n <id>` (also rewrites `pgpool_status`) |
| Clean slate | `systemctl stop pgpool2; rm -f /var/log/pgpool2/pgpool_status; systemctl start pgpool2` |

Labs only: starting Pgpool with `-D` discards `pgpool_status` at startup. Safe here only because the primary is pinned with `ALWAYS_PRIMARY`.

### PCP commands
All take `-w -h localhost -p 9898 -U postgres` (PCP user, PCP password).

| Command | Does |
|---|---|
| `pcp_node_info -n 0` | Node state |
| `pcp_attach_node -n 1` | Bring a node back |
| `pcp_detach_node -n 1` | Take a node out (maintenance). Not re-attached by auto_failback |
| `pcp_reload_config` | Reload `pgpool.conf` |
| `pcp_proc_info` | Client connections per child |

### Optional: automatic re-attach of the primary
Pgpool never re-attaches a primary by itself (a returning primary could be stale after a failover). Because this design pins the primary (`ALWAYS_PRIMARY`) and never promotes automatically, a guarded script can do it safely: every 30 s it re-attaches node 0 **only if** Pgpool shows it `down`, DB1 answers with `pg_is_in_recovery() = f`, **and** DB2 still answers `t` (proof that nobody promoted DB2). Otherwise it does nothing and logs why.

```bash
# Pgpool VM
sudo install -m 755 config/pgpool-primary-reattach.sh /usr/local/bin/
sudo cp config/pgpool-primary-reattach.{service,timer} /etc/systemd/system/
sudo -u postgres nano /var/lib/postgresql/.pgpass        # add:  *:5432:postgres:repl_user:REPL_PASSWORD
sudo chmod 600 /var/lib/postgresql/.pgpass
sudo systemctl daemon-reload && sudo systemctl enable --now pgpool-primary-reattach.timer
journalctl -t pgpool-primary-reattach -f
```
⚠️ After a manual failover (Part F), **disable the timer** (`systemctl disable --now pgpool-primary-reattach.timer`) until roles are back to normal — the script assumes node 0 is the primary.

---

## Part F — Failover and failback runbook

No automatic promotion in this design. Promoting is a human decision.

### F.1 DB1 is lost → promote DB2
1. **Confirm the failure through a second channel** (ping, SSH, vCenter console). Never promote on Pgpool's status alone.
2. DB2:
   ```bash
   sudo -u postgres psql -c "SELECT pg_promote();"
   sudo -u postgres psql -Atc "SELECT pg_is_in_recovery();"         # f
   sudo -u postgres psql -c "SELECT pg_create_physical_replication_slot('db1_slot');"
   ```
3. Pgpool — swap the roles in `/etc/pgpool2/pgpool.conf`, then `sudo systemctl restart pgpool2`:
   ```ini
   backend_weight0 = 1
   backend_flag0 = 'ALLOW_TO_FAILOVER'
   backend_weight1 = 0
   backend_flag1 = 'ALWAYS_PRIMARY'
   ```
   Without this step writes may still reach DB2 (the only live node), but Pgpool's `role` column stays wrong and routing breaks as soon as DB1 returns.
4. ✅ `SHOW pool_nodes`: node 1 `primary/primary up`, node 0 `down`.

### F.2 DB1 comes back → never start it as a primary
When the VM boots, PostgreSQL starts as a primary (split-brain risk). First thing on DB1:
```bash
sudo systemctl stop postgresql@16-main
sudo systemctl disable postgresql@16-main
```
Rebuild it as standby of DB2:
```bash
sudo -u postgres rm -rf /var/lib/postgresql/16/main/*
sudo -u postgres pg_basebackup -h 192.168.10.12 -U repl_user \
  -D /var/lib/postgresql/16/main -X stream -R -S db1_slot --checkpoint=fast -v -P
sudo systemctl enable --now postgresql@16-main
sudo -u postgres psql -Atc "SELECT pg_is_in_recovery();"          # t
```
auto_failback re-attaches node 0 as standby. Final state: DB2 primary, DB1 standby — valid indefinitely.

### F.3 Planned switchover back to DB1 (no data loss)
1. Stop Pgpool (no writes during the switch).
2. Stop the current primary **cleanly**: DB2 `sudo systemctl stop postgresql@16-main`.
3. Verify the standby received everything:
   ```bash
   # DB2 (stopped)
   sudo -u postgres /usr/lib/postgresql/16/bin/pg_controldata /var/lib/postgresql/16/main | grep -E "cluster state|Latest checkpoint location"
   #   Database cluster state: shut down      ← must be clean
   # DB1 log
   sudo tail -5 /var/log/postgresql/postgresql-16-main.log
   #   "waiting for WAL to become available at X" with X > DB2's latest checkpoint location
   ```
4. DB1: `SELECT pg_promote();` then `SELECT pg_create_physical_replication_slot('db2_slot');`
5. **DB2 rejoins without a rebuild** — possible only because it shut down cleanly and DB1 already had its last record:
   ```bash
   sudo grep -E "primary_conninfo|primary_slot_name" /var/lib/postgresql/16/main/postgresql.auto.conf   # points to DB1
   sudo -u postgres touch /var/lib/postgresql/16/main/standby.signal
   sudo systemctl start postgresql@16-main
   ```
   If the log says `new timeline … forked off … before the current recovery point`, DB2 diverged → rebuild it with `pg_basebackup` (or `pg_rewind`).
6. Pgpool: original flags/weights, `rm pgpool_status`, start.

### F.4 Shortcut for labs only
Start DB1 as primary again and rebuild DB2 from it. **Rows written on DB2 while it was primary are lost.** To keep a few, export them first:
```bash
# DB1: last id it has
psql -h localhost -U app_user -d appdb -Atc "SELECT max(id) FROM shop.ui_events;"     # e.g. 14
# DB2: export newer rows
sudo -u postgres psql -d appdb -c "\copy (SELECT note, created_at FROM shop.ui_events WHERE id > 14) TO '/tmp/missing.csv' CSV"
# DB1: import (new ids are assigned)
sudo -u postgres psql -d appdb -c "\copy shop.ui_events(note, created_at) FROM '/tmp/missing.csv' CSV"
```

### Why not rsync?
`rsync` of the data directory **copies, never merges** — the target simply becomes the source. It is only safe with both servers stopped. `pg_basebackup` (online) and `pg_rewind` (fast re-sync of an old primary, requires `wal_log_hints = on`) are the right tools.

---

## Backup and monitoring

Replication is **not** a backup: a `DELETE` or `DROP` is replicated too.
```bash
# DB1, daily (cron as postgres)
0 2 * * * pg_basebackup -D /backup/$(date +\%Y\%m\%d) -Ft -z --checkpoint=fast
```
Keep copies off the hypervisors running DB1/DB2. Snapshots complement, never replace, `pg_basebackup`/`pg_dump`.

Monitor:
```bash
# DB1 — WAL retained by the slot
sudo -u postgres psql -c "SELECT slot_name, active, pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) FROM pg_replication_slots;"
# DB2 — replay delay
sudo -u postgres psql -c "SELECT now() - pg_last_xact_replay_timestamp() AS delay;"
# Pgpool — any node down
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
Alert on: slot `active = f`, retained WAL > a few GB, any node `down`, `replication_state` not `streaming`.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Cluster `down` after editing config, `Invalid data directory for cluster 16 main` | `postgresql.conf` was **replaced**, losing `data_directory`, `hba_file`… | Restore defaults (`pg_dropcluster`/`pg_createcluster`, or rewrite the Ubuntu lines); use `conf.d/` |
| `Unit postgres.service could not be found` | Wrong name | `postgresql@16-main`, check with `pg_lsclusters` |
| `systemctl status postgresql` → `active (exited)` but nothing listens | Wrapper unit, says nothing about the cluster | `pg_lsclusters` |
| `nc: … Connection refused` on 5432 | `listen_addresses` = localhost | A.1, restart, `ss -tlnp` shows `0.0.0.0:5432` |
| `no pg_hba.conf entry` | Line missing on **that** node | A.2 on both nodes, reload |
| `password authentication failed` | Wrong / old password | `ALTER ROLE … PASSWORD` on primary, re-run `pg_enc`, update clients |
| `Peer authentication failed for user "app_user"` | No `-h` → socket + peer auth | `psql -h localhost …` |
| `Permission denied` reading an `.sql` with `sudo -u postgres psql -f ~/file` | Home dir not readable by `postgres` | Run `psql -h localhost -U app_user -f` as yourself |
| `WARNING: permission denied to analyze "pg_authid"` | Bare `ANALYZE` as non-superuser | Harmless; analyze your own tables only |
| `pg_basebackup` prints nothing for minutes | Waiting for a scheduled checkpoint | `--checkpoint=fast -v -P` |
| `cannot specify both output directory and backup target` | `-D` + `--target` | Use one |
| `replication slot "db2_slot" does not exist` | Slot not created (or lost when the data dir was rebuilt) | Create it on the current primary |
| `database system identifier differs` | Standby not cloned from this primary | Wipe + `pg_basebackup` |
| `cannot execute INSERT in a read-only transaction` | Write reached a standby (primary down, or wrong `role` in Pgpool) | Expected when primary is down; else fix flags (F.1) |
| Pgpool `status=217/USER` | No `postgres` system user | C.1 |
| Pgpool `Permission denied` on PID after reboot | Hand-made dir in tmpfs | C.2 `RuntimeDirectory=` |
| `grep: pgpool.conf: Permission denied` / settings not applied | File is mode 640, owned by `postgres` | Edit and read it with `sudo` (C.3) |
| `pgpool.conf` missing after reinstall | Created from a sample at install, not a conffile | Restore `.orig` or package sample |
| Both nodes show the same hostname | `backend_hostname1` set to DB1 | Fix C.3, restart |
| All SELECTs go to the primary | Weights swapped / commented / duplicated, or query calls a VOLATILE function | `grep backend_weight`, check duplicates; avoid volatile functions in reads |
| `failed to create a backend connection … executing failover on backend` for **every** client when the standby is down | `backend_flag1 = DISALLOW_TO_FAILOVER` | `ALLOW_TO_FAILOVER` + `failover_command = ''` |
| Standby stays `down` after restart, `replication_state` empty | `backend_application_name1` missing, or `repl_user` lacks `pg_monitor` | C.3 + `GRANT pg_monitor TO repl_user` |
| Node `down` although `pg_status = up` | Stale `pgpool_status` | `pcp_attach_node -n <id>` |
| `authentication failed … username "app_user" or password does not exist in backend` | No/incorrect `pool_passwd` entry, or client still using an old password | `pg_enc` (C.4); update client config |
| `authenticate kind = 10` then timeout | `pool_passwd` in MD5 | `pg_enc` (AES) |
| `pcp_*: authentication failed` | PostgreSQL password used instead of PCP | `pcp.conf` password |
| `psql` output ends in `(END)` | Pager | `-P pager=off` |

---

## Repository contents

| Path | Content |
|---|---|
| `config/10-replication.conf` | Drop-in for `/etc/postgresql/16/main/conf.d/` (both nodes) |
| `config/pg_hba.conf.snippet` | Lines appended to `pg_hba.conf` (both nodes) |
| `config/pgpool-setconf.sh` | Applies all `pgpool.conf` settings in place |
| `config/pgpool.conf.example` | Resulting active settings, for reference |
| `config/pool_hba.conf.snippet` | Pgpool client access |
| `config/pgpool2-override.conf` | systemd override (`RuntimeDirectory`) |
| `config/pgpool-primary-reattach.{sh,service,timer}` | Optional guarded auto re-attach of the primary |
| `sql/01_test_dataset.sql` | Test schema `shop`, ~2M rows |
| `sql/02_test_queries.sql` | Routing, replication, analytics, indexing, write-path tests |
| `ui/` | Flask lab UI: Routing buttons, **Stress** (pgbench with live charts, CSV results) and **Resilience** (continuous probe through failures) + live `SHOW pool_nodes` |

## Disclaimer
Lab-tested, provided as-is. Test before production and size memory and pool settings for your workload. In production, remove the `/24` direct-access line and keep clients behind Pgpool.

## License
[MIT](LICENSE)
