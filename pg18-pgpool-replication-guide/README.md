# PostgreSQL 18 Streaming Replication + Pgpool-II — Step-by-Step Guide
## Primary (RW) → Standby (RO) → Pgpool-II (RW/RO routing) on Ubuntu 24.04

A field-tested, step-by-step guide to building a two-node PostgreSQL 18 streaming replication cluster with Pgpool-II for read/write splitting, plus a manual failover/failback runbook. Each step explains **why** it is done this way and **which VM** to run it on. Every error hit while building this setup is documented, and the way to prevent it is built into the step where it applies, not left for an appendix.

> **Before you start:** all IPs, hostnames, database names and passwords below are examples. Replace them with your own values. See [Variables to replace](#variables-to-replace).

## Variables to replace

| Example value | Meaning |
|---|---|
| `192.168.10.11` / `db-node1` | DB1 — primary |
| `192.168.10.12` / `db-node2` | DB2 — standby |
| `192.168.10.13` / `pgpool-node` | Pgpool-II VM |
| `192.168.10.0/24` | Subnet allowed to connect to Pgpool |
| `appdb` / `app_user` | Application database and role |
| `en_US.UTF-8` | System locale used for the database (use your own) |
| `CHANGE_ME_*` | Passwords — generate real ones, never commit them |

Tip: replace them in one go with `sed`, e.g. `sed -i 's/192.168.10.11/10.0.0.5/g' README.md`.

**Architecture**

| Role | Hostname | IP | Function |
|---|---|---|---|
| DB1 | db-node1 | `192.168.10.11` | PostgreSQL 18 primary (read/write) |
| DB2 | db-node2 | `192.168.10.12` | PostgreSQL 18 standby (read-only, streaming replication) |
| Pgpool | pgpool-node | `192.168.10.13` | RW/RO routing, port `9999`, new dedicated VM |

**Infrastructure prerequisites (validate before starting)**
- DB1 and DB2 on **two physically separate ESXi hosts**, with an explicit DRS anti-affinity rule in vCenter (`VM/Host Rules → Separate Virtual Machines`). Without this formal rule, automatic rebalancing can place both VMs on the same host with no visible alert, which cancels the redundancy you set out to get.
- If the goal is also to survive a storage failure, not only a compute failure, check that DB1 and DB2 do not share a single datastore/SAN.
- The Pgpool VM is a fresh install, with nothing left over from any earlier PostgreSQL installation.

**Accounts created in this guide**
| PostgreSQL role | Purpose | Created in section |
|---|---|---|
| `repl_user` | Physical replication + Pgpool health checks | 1.3 |
| `pgpool_check` | Dedicated Pgpool health check (optional, redundant with `repl_user`) | 4.2 |
| `postgres` | Superuser — set the password explicitly, never leave it empty | 1.9 |

> ⚠️ All passwords shown in this guide (`CHANGE_ME`) are placeholders. Generate real values with `openssl rand -base64 24` and store them in a secrets vault (Vault, Bitwarden, etc.), never in plain text in a shared file.

**Golden rule for every PostgreSQL command**: run it as the `postgres` system user with `sudo -u postgres ...`, never directly as `root`. This was the #1 cause of the permission errors we saw.

**Second golden rule, specific to Pgpool**: the PCP password (Pgpool's control channel) is **completely independent** of the PostgreSQL passwords. Mixing them up is the #1 cause of `pcp_*` authentication failures in practice.

---

# PART 0 — Installing PostgreSQL 18 (on DB1 AND DB2)

Ubuntu 24.04 only ships PostgreSQL 16 in its default repositories; version 18 needs the official PGDG repository. This section runs **identically on DB1 and DB2**, before any replication configuration.

### 0.a Add the PGDG repository

```bash
sudo apt update
sudo apt install -y curl ca-certificates gnupg lsb-release
```
Installs the tools needed to add a signed repository and identify the Ubuntu version.

```bash
curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc | sudo gpg --dearmor -o /usr/share/keyrings/postgresql-keyring.gpg
```
Downloads the official PGDG signing key and converts it to the binary format APT expects.

```bash
lsb_release -cs
```
**Why check this on its own**: this command may print the warning `No LSB modules are available`. It is harmless; the value returned below it (`noble` for Ubuntu 24.04) is still correct. Confirm this value before using it in the next command.

```bash
echo "deb [signed-by=/usr/share/keyrings/postgresql-keyring.gpg] http://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" | sudo tee /etc/apt/sources.list.d/pgdg.list
```

> ⚠️ **Mandatory check before continuing — the most common mistake at this step**: running this command without reading its output, then finding out much later that `postgresql-18` still can't be found. Always confirm right away:
```bash
cat /etc/apt/sources.list.d/pgdg.list
```
It must show a **non-empty** line starting with `deb [signed-by=...]`. If the file is empty or missing, the previous command did not run correctly (terminal closed in between, typo). Redo it before going further: `apt update` will not report any explicit error in this case, it will simply ignore the repository.

### 0.b Install PostgreSQL 18

```bash
sudo apt update
```
**Check in the output** that a line mentions `apt.postgresql.org` (`Hit` or `Get`). If it is missing, the repository is still not being used; go back to the previous step.

```bash
sudo apt install postgresql-18
```

### 0.c Final check

```bash
psql --version
sudo pg_lsclusters
```
`pg_lsclusters` must show a single `18 main` cluster, port `5432`, status `online`, data directory `/var/lib/postgresql/18/main`.

---

# PART A — PostgreSQL 18 Replication (DB1 → DB2)

## 0. Mandatory preliminary checks

### 0.1 System identity and permissions (on DB1 AND DB2)

```bash
sudo -u postgres psql -c "SHOW data_directory;"
ls -ld /var/lib/postgresql/18/main
```
**Why**: the most common cause of the `pg_basebackup: could not create directory / Permission denied` failure is a directory not owned by `postgres`, or a command run as `root` by mistake. Expected: owner `postgres:postgres`, permissions `700`.

### 0.2 Raw network connectivity (before any PostgreSQL config)

```bash
# From DB2 to DB1
nc -zv 192.168.10.11 5432
# From DB1 to DB2
nc -zv 192.168.10.12 5432
```
**Why first**: a `pg_hba.conf` error and a firewall block produce the same symptoms (connection refused or timeout). Ruling out the network first keeps you from going in circles on the application configuration later.

```bash
sudo ufw allow from 192.168.10.12 to any port 5432 proto tcp
sudo ufw status verbose
```
Also check on the perimeter firewall (if any) that an explicit policy allows `DB2 → DB1 : TCP/5432`, with a **TCP session timeout long enough** (at least 10–15 minutes of idle time allowed) so that an initial `pg_basebackup`, which can take a while on a large database, is not cut off.

### 0.3 Same PostgreSQL version on both nodes

```bash
sudo -u postgres psql -c "SELECT version();"
```
Run on DB1 **and** DB2. Physical replication requires the same major version on both nodes.

---

## 1. PRIMARY configuration (DB1 — 192.168.10.11)

### 1.0 Generate the database locale before creating any database

```bash
sudo locale-gen en_US.UTF-8
sudo update-locale
locale -a | grep en_US
```
**Why this comes first**: if databases are created with `LC_COLLATE`/`LC_CTYPE` set to `en_US.utf8`, the locale must exist at the system level **before** PostgreSQL uses it, otherwise you get `invalid LC_COLLATE locale name`. Check the exact name returned (`en_US.utf8`, lowercase, no hyphen).

### 1.1 Locate the configuration files

```bash
sudo -u postgres psql -c "SHOW config_file;"
sudo -u postgres psql -c "SHOW hba_file;"
```
Typically `/etc/postgresql/18/main/postgresql.conf` and `pg_hba.conf`.

### 1.2 `postgresql.conf` parameters — production values

```bash
sudo nano /etc/postgresql/18/main/postgresql.conf
```

```ini
listen_addresses = '*'
wal_level = replica
max_wal_senders = 10
max_replication_slots = 10
wal_keep_size = 4GB
max_wal_size = 4GB
hot_standby = on
wal_sender_timeout = 120s
wal_receiver_timeout = 120s
shared_buffers = 2GB
effective_cache_size = 6GB
checkpoint_completion_target = 0.9
log_min_duration_statement = 1000
autovacuum_vacuum_scale_factor = 0.1
```

| Parameter | Role | Value and why |
|---|---|---|
| `listen_addresses = '*'` | Listen on all interfaces | Required to accept DB2 and Pgpool. **This line is commented out by default** (`#listen_addresses = 'localhost'`). Check that it is uncommented; this is the most common cause of connections that hang with no response |
| `wal_level = replica` | Minimum WAL level for a standby | Unchanged — mandatory |
| `max_wal_senders` / `max_replication_slots = 10` | Concurrent streams and slots | Unchanged — plenty of headroom for DB2 + future monitoring tools |
| `wal_keep_size` | WAL safety net | **2GB → 4GB**: absorbs a write spike (peak traffic, batch jobs) without risking `WAL segment already removed` if the network slows down briefly. Raise it (6–8GB) if the real write volume exceeds estimates |
| `max_wal_size` | Size before a checkpoint is triggered | Production value (`4GB`): avoids overly frequent checkpoints under sustained write load |
| `wal_sender_timeout` / `wal_receiver_timeout = 120s` | Delay before a connection is considered dead | Unchanged — absorbs a network slowdown during a `pg_basebackup`, avoids `SSL SYSCALL error: Connection timed out` |
| `shared_buffers` | PostgreSQL memory cache | Production value: ~25% of the VM's RAM (example for 8 GB RAM) |
| `effective_cache_size` | Hint for the query planner | Production value: ~50–75% of RAM |
| `checkpoint_completion_target = 0.9` | Spreads checkpoint writes over time | Production value: avoids sharp I/O spikes |
| `log_min_duration_statement = 1000` | Slow query logging | Production value: captures every query >1s, essential for diagnosing an application slowdown |
| `autovacuum_vacuum_scale_factor = 0.1` | Autovacuum frequency | Production value (default `0.2`): high-churn tables (e.g. orders, inventory) need more frequent vacuuming to avoid bloat |

These parameters (`wal_level`, `max_wal_senders`, `max_replication_slots`, `shared_buffers`) are in the **postmaster** category: a hot `reload` does not apply them, a full `restart` is required. See step 1.8.

### 1.3 Create the replication role

```bash
sudo -u postgres psql -c "CREATE ROLE repl_user WITH REPLICATION LOGIN PASSWORD 'CHANGE_ME_REPL';"
```
**Why this role and not `postgres`**: least privilege. A dedicated `REPLICATION` role can do nothing else, unlike the superuser. This limits the risk if the password is compromised.

**Check:**
```bash
sudo -u postgres psql -c "SELECT rolname, rolreplication, rolcanlogin, rolsuper FROM pg_roles WHERE rolname='repl_user';"
```
Expected: `rolreplication = t`, `rolcanlogin = t`, `rolsuper = f`.

### 1.4 Check the authentication method

```bash
sudo -u postgres psql -c "SHOW password_encryption;"
```
Must return `scram-sha-256` (PG18 default). This value directly determines the method to use in `pg_hba.conf` (step 1.6) and how passwords are stored on the Pgpool side (Part B, step 9). Keep this value in mind; it comes up again later.

### 1.5 Create the physical replication slot

```bash
sudo -u postgres psql -c "SELECT pg_create_physical_replication_slot('db2_slot');"
sudo -u postgres psql -c "SELECT slot_name, slot_type, active FROM pg_replication_slots;"
```
**Why**: the slot guarantees that DB1 never removes WAL that DB2 still needs. It directly prevents the `requested WAL segment has already been removed` error.

### 1.6 Configure `pg_hba.conf` — replication only for now

```bash
sudo nano /etc/postgresql/18/main/pg_hba.conf
```

```
# TYPE     DATABASE          USER          ADDRESS                 METHOD
host       replication       repl_user     192.168.10.12/32        scram-sha-256
```

Check before saving:
- The `DATABASE` field is the literal keyword `replication`, not a database name — a common mistake
- The `/32` address matches DB2's IP exactly

### 1.7 Create the production application roles

```bash
sudo -u postgres psql -c "CREATE ROLE app_user WITH LOGIN PASSWORD 'CHANGE_ME_APP';"
```
**Why a dedicated application role rather than `postgres`**: `postgres` is the superuser. Exposing it to regular application traffic (even through Pgpool) is bad practice in production. A limited role reduces the attack surface if the application credentials are compromised.

```bash
sudo -u postgres psql -c "CREATE DATABASE appdb OWNER app_user ENCODING 'UTF8' LC_COLLATE 'en_US.utf8' LC_CTYPE 'en_US.utf8' TEMPLATE template0;"
sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE appdb TO app_user;"
```

### 1.8 Full restart (not just a reload)

```bash
sudo systemctl restart postgresql
```
**Why a restart and not `pg_reload_conf()`**: `wal_level`, `max_wal_senders`, `max_replication_slots`, `shared_buffers` are `postmaster` parameters, and a hot reload does not apply them. This is the most common silent cause of "it still doesn't work" after a config change.

**Post-restart check:**
```bash
sudo -u postgres psql -c "SHOW wal_level;"
sudo -u postgres psql -c "SHOW max_wal_senders;"
sudo ss -tlnp | grep 5432
```
Must show `0.0.0.0:5432` (not only `127.0.0.1:5432`). If not, `listen_addresses` is still commented out; go back to step 1.2.

### 1.9 Set an explicit password for the `postgres` role

```bash
sudo -u postgres psql -c "ALTER ROLE postgres WITH PASSWORD 'CHANGE_ME_POSTGRES';"
```
**Why this step, missing from a default install**: by default the `postgres` role has no password usable for `scram-sha-256`/`md5` authentication. Only `peer` authentication (local, through the system user) works as long as no password is set. Any network or Pgpool connection with `-U postgres` fails with `FATAL: password authentication failed` until this step is done. Needed here only if `postgres` must be reachable through Pgpool for administration tasks (see Part B, section 9).

### 1.10 Replication connection test BEFORE the real transfer

From **DB2** (not DB1 — the test must validate the real path used in production):
```bash
sudo -u postgres pg_basebackup -h 192.168.10.11 -U repl_user --target=blackhole -X none
```
**Why this test first**: `--target=blackhole` copies nothing. It only validates authentication + network + `pg_hba.conf` before you risk overwriting anything. **Never combine `--target` with `-D`**: it produces the error `cannot specify both output directory and backup target`, because both options set a destination and are mutually exclusive.

A `NOTICE: WAL archiving is not enabled` is normal and has no effect on streaming replication with a slot.

---

## 2. STANDBY configuration (DB2 — 192.168.10.12)

### 2.1 Database locale — required BEFORE the basebackup, not after

```bash
sudo locale-gen en_US.UTF-8
sudo update-locale
locale -a | grep en_US
```
**Why it must come before, not after**: physical replication requires the same system environment on primary and standby. If the locale is generated after the data is copied, PostgreSQL refuses to start with `database locale is incompatible with operating system`. This can be fixed afterwards (generating the locale and restarting is enough, no data loss), but it is better to avoid it by doing things in the right order from the start.

### 2.2 Check permissions BEFORE starting the transfer

```bash
sudo systemctl stop postgresql
sudo systemctl status postgresql
sudo -u postgres rm -rf /var/lib/postgresql/18/main/*
ls -la /var/lib/postgresql/18/main
sudo -u postgres test -w /var/lib/postgresql/18/main && echo "OK write access" || echo "PERMISSION PROBLEM"
```
**Why `sudo -u postgres rm` and not `sudo rm`**: if a file already belonged to another user by mistake, this command reveals it through a permission message, instead of you forcing a `chown` afterwards without understanding the cause.

### 2.3 Run `pg_basebackup`

```bash
sudo -u postgres pg_basebackup \
  -h 192.168.10.11 \
  -U repl_user \
  -D /var/lib/postgresql/18/main \
  -P -v \
  -X stream \
  -R \
  -S db2_slot
```

| Option | Role |
|---|---|
| `-D` | Target directory, must exactly match `data_directory` |
| `-P -v` | Progress + verbose, useful for live troubleshooting |
| `-X stream` | Streams WAL alongside the backup, avoids a continuity gap |
| `-R` | Generates `postgresql.auto.conf` + `standby.signal` automatically |
| `-S db2_slot` | Uses the slot created in 1.5, guarantees continuity with no WAL loss |

### 2.4 Check the system identifier BEFORE starting

```bash
# On DB1
sudo -u postgres psql -c "SELECT system_identifier FROM pg_control_system();"
# On DB2, before starting
sudo -u postgres /usr/lib/postgresql/18/bin/pg_controldata /var/lib/postgresql/18/main | grep "Database system identifier"
```
**Why**: both values must be identical. A mismatch means DB2 was not initialized from this `pg_basebackup` (e.g. a separate `initdb` by mistake), which causes the error `database system identifier differs between the primary and standby`. If they differ, empty the directory again (step 2.2) and redo the basebackup.

> Note: the `pg_controldata` binary is not in the default `PATH`. Always use the full path `/usr/lib/postgresql/18/bin/pg_controldata`, or add it to the `PATH`: `export PATH=$PATH:/usr/lib/postgresql/18/bin`.

### 2.5 Additional standby parameters

```bash
sudo nano /etc/postgresql/18/main/postgresql.conf
```
```ini
hot_standby = on
max_standby_streaming_delay = 30s
shared_buffers = 2GB
effective_cache_size = 6GB
```
Same as DB1's values (section 1.2). An undersized standby becomes unusable if you fail over to it manually as primary.

### 2.6 Start and check

```bash
sudo systemctl start postgresql
sudo systemctl status postgresql
sudo tail -50 /var/log/postgresql/postgresql-18-main.log
```
Look for the line `started streaming WAL from primary`, which explicitly confirms the base setup works. Any `FATAL` line points to one of the problems documented in this guide.

---

## 3. Full end-to-end check — replication

### 3.1 On DB1

```bash
sudo -u postgres psql -c "SELECT client_addr, state, sync_state, replay_lag FROM pg_stat_replication;"
sudo -u postgres psql -c "SELECT slot_name, active, restart_lsn FROM pg_replication_slots;"
```
Expected: `state = streaming` and `active = t`.

### 3.2 On DB2

```bash
sudo -u postgres psql -c "SELECT pg_is_in_recovery();"
sudo -u postgres psql -c "SELECT status FROM pg_stat_wal_receiver;"
```
Expected: `t` and `streaming`.

### 3.3 Functional test

```bash
# DB1
sudo -u postgres psql -d appdb -c "CREATE TABLE test_repl (id serial PRIMARY KEY, val text, ts timestamptz DEFAULT now());"
sudo -u postgres psql -d appdb -c "INSERT INTO test_repl (val) VALUES ('sync ok');"

# DB2, a few seconds later
sudo -u postgres psql -d appdb -c "SELECT * FROM test_repl;"
```

### 3.4 Confirm read-only on DB2

```bash
sudo -u postgres psql -d appdb -c "INSERT INTO test_repl (val) VALUES ('must fail');"
```
Expected: `ERROR: cannot execute INSERT in a read-only transaction`.

```bash
sudo -u postgres psql -d appdb -c "DROP TABLE test_repl;"
```
On DB1, clean up the test table.

---

# PART B — Pgpool-II (new VM — 192.168.10.13)

This VM is **fresh**: PostgreSQL was never installed on it and it was never cloned from DB1/DB2. The problems caused by a leftover orphaned UID/GID (seen when cloning) therefore do not apply here. **One point is still always true, cloning or not**: the `pgpool2` package runs by default as the `postgres` system user, which does not exist on any VM that never had PostgreSQL installed. This step is still mandatory even on a fresh install.

## 4. Checks and preparation

### 4.1 Create the `postgres` system user

```bash
id postgres
```
**Why this check is needed even on a fresh VM**: the `pgpool2` service (`User=postgres` in its `systemd` unit) fails at startup with `status=217/USER` if this system user does not exist. This has nothing to do with cloning; the `pgpool2` package simply does not create the user itself, unlike the `postgresql-*` package.

If missing:
```bash
sudo useradd -r -m -d /var/lib/postgresql -s /bin/bash postgres
```

### 4.2 Create the health check role (on DB1, replicated automatically to DB2)

```bash
sudo -u postgres psql -c "CREATE ROLE pgpool_check WITH LOGIN PASSWORD 'CHANGE_ME_PGPOOL_CHECK';"
```
**Why this role in addition to `repl_user`**: it separates the replication responsibility (`repl_user`) from the monitoring responsibility (`pgpool_check`). If one of the two passwords ever has to be changed (security rotation), the other stays the same, which limits the operational impact.

**Check that the role was replicated automatically to DB2:**
```bash
sudo -u postgres psql -h 192.168.10.12 -c "SELECT rolname FROM pg_roles WHERE rolname='pgpool_check';"
```
**Why it works without any action on DB2**: roles are part of the system catalog, which is replicated like the rest of the data through the physical stream. **Never run `CREATE ROLE` directly on DB2.** It is read-only (`hot_standby=on`), so any attempt fails with `ERROR: cannot execute CREATE ROLE in a read-only transaction`. That is normal, healthy behaviour, confirming the standby is protecting its integrity.

## 5. Installing Pgpool-II

```bash
sudo apt update
sudo apt install -y pgpool2
```

## 6. Dedicated directories and permissions

```bash
sudo mkdir -p /var/run/pgpool /var/log/pgpool2
sudo chown -R postgres:postgres /var/run/pgpool /var/log/pgpool2 /etc/pgpool2
```
**Why dedicated Pgpool directories rather than reusing `/var/run/postgresql`**: that directory is on `tmpfs` and is recreated at every VM reboot, with an owner that depends on whatever recreates it. On a VM with no local PostgreSQL package, nothing guarantees its ownership after a reboot. Pointing Pgpool to its own paths (configured in section 7) removes this fragile dependency.

### 6.1 Make `/var/run/pgpool` persistent across VM reboots

> ⚠️ **Critical point that is often missed**: the `/var/run/pgpool` created above is itself on `tmpfs`. It disappears at **every VM reboot**, not only at install time. Without a fix, the service fails again at the first production reboot with the same `Permission denied` error on the PID file, even though everything seemed fixed.

Robust solution — let `systemd` create the directory itself through a service override, rather than an external script that has to be maintained:

```bash
sudo systemctl edit pgpool2
```
In the editor (empty file at first), add:
```ini
[Service]
RuntimeDirectory=pgpool
RuntimeDirectoryMode=0755
```
**Why this method rather than a `tmpfiles.d` file**: `RuntimeDirectory=` is a native `systemd` directive. The `/run/pgpool` directory (`/var/run/pgpool` is a symlink to it) is recreated automatically with the right owner **every time the service starts**, including after a reboot, without depending on the run order of a separate `systemd-tmpfiles` service.

```bash
sudo systemctl daemon-reload
sudo systemctl restart pgpool2
sudo systemctl status pgpool2
```

**Mandatory validation test before going to production** — reboot to confirm persistence:
```bash
sudo reboot
```
After reconnecting:
```bash
ls -la /var/run/pgpool/
sudo systemctl status pgpool2
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
Both nodes must show as `up` after this reboot with no manual intervention.

## 7. `pgpool.conf` configuration

```bash
sudo nano /etc/pgpool2/pgpool.conf
```

```ini
listen_addresses = '*'
port = 9999

backend_hostname0 = '192.168.10.11'
backend_port0 = 5432
backend_weight0 = 0
backend_flag0 = 'ALWAYS_PRIMARY'
backend_data_directory0 = '/var/lib/postgresql/18/main'

backend_hostname1 = '192.168.10.12'
backend_port1 = 5432
backend_weight1 = 1
backend_flag1 = 'DISALLOW_TO_FAILOVER'
backend_data_directory1 = '/var/lib/postgresql/18/main'

backend_clustering_mode = 'streaming_replication'
load_balance_mode = on

sr_check_period = 10
sr_check_user = 'repl_user'
sr_check_database = 'postgres'

health_check_period = 10
health_check_timeout = 20
health_check_user = 'repl_user'
health_check_max_retries = 5
health_check_retry_delay = 3

num_init_children = 64
max_pool = 4
connection_cache = on
client_idle_limit = 600

pid_file_name = '/var/run/pgpool/pgpool.pid'
logdir = '/var/log/pgpool2'

enable_pool_hba = on
log_statement = on
log_per_node_statement = on
```

| Parameter | Explanation | Pitfall avoided |
|---|---|---|
| `backend_weight0 = 0` | DB1 excluded from read load balancing | All load-balanced reads go to DB2, offloading the primary. `load_balance_node=false` on DB1 in `SHOW pool_nodes;` is the normal result of this setting, not an anomaly |
| `backend_flag0 = 'ALWAYS_PRIMARY'` | Forces DB1 as permanent primary | **`ALWAYS_MASTER` is an obsolete flag** in recent Pgpool versions. Only `ALLOW_TO_FAILOVER`, `DISALLOW_TO_FAILOVER`, `ALWAYS_PRIMARY` are valid |
| `backend_flag1 = 'DISALLOW_TO_FAILOVER'` | Prevents any automatic promotion attempt of DB2 | This line is **commented out by default** in the file generated by the package (`#backend_flag1 = 'ALLOW_TO_FAILOVER'`). Unless you uncomment it explicitly, Pgpool falls back to `ALLOW_TO_FAILOVER`, which triggers a failover attempt if DB2 becomes unreachable, even though no automatic promotion mechanism (Patroni/repmgr) is in place |
| `sr_check_database = 'postgres'` | Database used for the replication lag check | Stays `postgres`, never `appdb`. This check only queries `pg_last_wal_receive_lsn()`, which is independent of application data; using the business database would create a needless dependency |
| `health_check_max_retries = 5` / `health_check_retry_delay = 3` | Tolerance before declaring a node `down` | Otherwise, a first failed health check right after a Pgpool restart (network latency, DB not yet settled) can trigger an immediate failover that marks a node `down` persistently, requiring a manual reattach |
| `num_init_children = 64` | Max concurrent client connections | Adjust to the application's real peak of concurrent connections. Measure before setting a final value, don't guess |
| `client_idle_limit = 600` | Closes idle client connections after 10 min | Keeps the pool from being exhausted by application connections left open |
| `pid_file_name` / `logdir` | Pgpool-dedicated paths | Avoids the fragile dependency described in section 6 |

These parameters are read at startup; a `reload` alone does not apply them:
```bash
sudo systemctl restart pgpool2
```

## 8. `pg_hba.conf` on DB1 **AND** DB2 — allow the Pgpool IP

```bash
sudo nano /etc/postgresql/18/main/pg_hba.conf
```

Add these lines **before** any generic `all`/`0.0.0.0/0` rule (first match wins):
```
host    all    repl_user       192.168.10.13/32    scram-sha-256
host    all    pgpool_check    192.168.10.13/32    scram-sha-256
host    all    app_user        192.168.10.13/32    scram-sha-256
host    all    postgres        192.168.10.13/32    scram-sha-256
```

> ⚠️ **`pg_hba.conf` is never replicated automatically.** It is a local file on each instance, independent of the physical replication stream. The most common mistake at this stage is adding the rule only on DB1: Pgpool's health checks to DB2 then fail with `no pg_hba.conf entry`, with no obvious link to DB1, which works fine. **Repeat this step identically on both nodes, no exceptions.**

Reload on **each** node separately:
```bash
sudo -u postgres psql -c "SELECT pg_reload_conf();"
```

## 9. Password storage on the Pgpool side — AES method required

> ⚠️ **Never use `pg_md5` for this step.** That command produces an MD5 hash, which is incompatible with the `scram-sha-256` authentication confirmed in step 1.4. Pgpool needs the password in a recoverable form to compute the SCRAM proof at connection time, which an MD5 hash does not allow. `pg_md5 -m` runs with no visible error, which makes the problem hard to diagnose: health checks fail in a loop with `authenticate kind = 10` followed by a timeout, with no explicit rejection message — a very different symptom from a simply wrong password.

### 9.1 Create the AES encryption key

```bash
sudo -u postgres openssl rand -base64 24 > /tmp/pgpoolkey_tmp
sudo -u postgres cp /tmp/pgpoolkey_tmp /var/lib/postgresql/.pgpoolkey
sudo chmod 600 /var/lib/postgresql/.pgpoolkey
sudo rm /tmp/pgpoolkey_tmp
```
**Why manually**: `pg_enc` does not generate this key automatically on first use. Without it, every `pg_enc -m` command fails with `encryption key not provided`, even if the key seems implied.

### 9.2 Register each role used by Pgpool

```bash
sudo -u postgres pg_enc -m -u repl_user -p
sudo -u postgres pg_enc -m -u pgpool_check -p
sudo -u postgres pg_enc -m -u app_user -p
sudo -u postgres pg_enc -m -u postgres -p
```
Each command opens a masked interactive prompt. Enter the real password of the matching role, as set on DB1.

**Check:**
```bash
sudo cat /etc/pgpool2/pool_passwd
```
Entries must be in `AES...` format. An `md5...` entry means `pg_enc` was not used correctly.

## 10. `pool_hba.conf` — who may connect to Pgpool itself

```bash
sudo nano /etc/pgpool2/pool_hba.conf
```
```
host    all    all    192.168.10.0/24    scram-sha-256
```
Adapt this to the real subnet of the application VMs that will connect on port `9999`.

## 11. `pcp.conf` — authentication for the Pgpool control channel

Empty by default. Used by the `pcp_attach_node`/`pcp_detach_node` commands, which section 13 uses to change a node's state manually without restarting the whole service.

> ⚠️ **Syntax pitfall**: `pg_md5 <value>` treats the argument as the **password to hash**, not as a username. `pg_md5 postgres` produces the hash of the literal password `"postgres"`, not an interactive prompt tied to the `postgres` user. An easy mix-up that produces a valid hash, but for the wrong value.

```bash
sudo pg_md5 CHANGE_ME_PCP_PASSWORD
```
```bash
echo "postgres:<displayed_hash>" | sudo tee -a /etc/pgpool2/pcp.conf
```
This PCP password is arbitrary and **independent** of the PostgreSQL password of the `postgres` role. The two authentication systems do not talk to each other; using a different value for each is recommended, on the principle of separating access.

## 12. Debug-mode test before `systemd`

```bash
sudo -u postgres /usr/sbin/pgpool -n -d
```
Watch the `health_check0`/`health_check1` lines: an immediate success after `authenticate kind = 10`, with no repeated `round:1/2/3`, confirms that authentication is correct. Press `Ctrl+C` to stop once validated.

**Cleanup first if a previous test failed:**
```bash
sudo rm -f /tmp/.s.PGSQL.9999
sudo find / -name "pgpool_status" 2>/dev/null
```
**Why check `pgpool_status`**: this file keeps the `up`/`down` state of each node across restarts. An authentication failure that happened before a fix leaves a node marked `down` there permanently. Fixing authentication is then not enough until this file is cleaned up or the node is reattached (section 13).

Final start:
```bash
sudo systemctl restart pgpool2
sudo systemctl enable pgpool2
sudo systemctl status pgpool2
```

## 13. Manually reattach a node wrongly marked `down`

If `SHOW pool_nodes;` shows `status=down` for a node whose `pg_status` is still `up` — a sign that PostgreSQL is actually running but Pgpool is relying on a stale state:

```bash
sudo -u postgres pcp_attach_node -h localhost -p 9898 -U postgres -n 0
```
`-n 0` = node index (`0` = DB1, `1` = DB2). The password asked for is the one set in section 11 (`pcp.conf`), not the PostgreSQL password of the `postgres` role.

---

## 14. Full end-to-end check — Pgpool

### 14.1 Node state

```bash
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
Expected:
- Node 0 (DB1): `role=primary`, `pg_role=primary`, `status=up`, `load_balance_node=false`
- Node 1 (DB2): `role=standby`, `pg_role=standby`, `status=up`, `load_balance_node=true`

### 14.2 Write test — must reach the primary and replicate

```bash
psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -c "CREATE TABLE test_lb (id serial, note text);"
psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -c "INSERT INTO test_lb (note) VALUES ('pgpool test');"
```
Check on DB1, then DB2:
```bash
psql -h 192.168.10.11 -U app_user -d appdb -c "SELECT * FROM test_lb;"
psql -h 192.168.10.12 -U app_user -d appdb -c "SELECT * FROM test_lb;"
```

### 14.3 Read distribution test

```bash
psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -c "SELECT inet_server_addr();"
```
Repeat 4–5 times. Expected result every time: `192.168.10.12` (DB2).

### 14.4 Resilience test — simulated standby failure

On DB2:
```bash
sudo systemctl stop postgresql
```
From Pgpool:
```bash
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
Node 1 must switch to `down`. Confirm reads fall back to the primary:
```bash
psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -c "SELECT inet_server_addr();"
```
Must now return `192.168.10.11`.

Restore:
```bash
sudo systemctl start postgresql
```
Reattach if the node does not come back automatically (section 13, with `-n 1`).

### 14.5 Post-test cleanup

```bash
psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -c "DROP TABLE test_lb;"
```

---

## 15. Backup — not covered by replication

Replication protects against hardware failure, not against an application error or an accidental deletion (both nodes replicate the errors too). A real backup is still essential.

```bash
# On DB1, example of a daily physical backup via cron
0 2 * * * postgres pg_basebackup -D /backup/$(date +\%Y\%m\%d) -Ft -z -P
```
Recommended retention: at least 7 days locally, plus an off-site export (outside the two ESXi hosts running DB1/DB2) at least weekly. A backup stored only on the same infrastructure as production does not protect against a shared storage failure.

**Avoid vSphere snapshots alone as the main backup method** for running DB1/DB2 — they risk inconsistency with WAL being written. Snapshots can complement `pg_basebackup`/`pg_dump` but do not replace them.

---

## 16. Why no automatic failover (Patroni/repmgr) in this deployment

DB1 and DB2 run on two physically separate ESXi hosts, protected by `vSphere HA` (`Host Failure Response = Restart VMs`). This already covers the hardware failure scenario that a tool like Patroni would otherwise handle at the application level. Adding application-level HA on top would bring extra operational complexity (etcd/Consul cluster, watchdog, risk of a misconfigured split-brain) with no proportionate benefit for a moderate workload.

**Accepted trade-off**: if DB1 is really lost, failing over to DB2 stays **manual** (`SELECT pg_promote();` on DB2, then reconfiguring `pgpool.conf` to set `backend_flag1` to `ALWAYS_PRIMARY`). This procedure must be documented in a separate runbook and **tested at least once under real conditions**, not just written on paper.

Recommendations to limit the impact of this manual failover:
- Immediate alert (Zabbix, Prometheus or equivalent) on any loss of connection to DB1, to shorten the time before a human notices
- Revisit this choice if application traffic grows significantly or if a real incident shows a failover delay the business can't accept

The detailed runbook for this procedure — DB1 failure and return — is Part C below.

---

# PART C — Manual failover runbook

This part covers the two separate moments of an incident: **the failure** (promote DB2) and **the return** of DB1 (bring it back safely). The second moment is the one most often neglected, even though it is the trickiest: restarting DB1 as-is after DB2 has been promoted can cause a **split-brain** — two servers each believing they are the primary, each accepting diverging writes that can't be merged automatically afterwards.

## 17. DB1 goes down — promoting DB2

### 17.1 Confirm the failure is real before acting

```bash
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
**Why not act on the Pgpool status alone**: a node `down` in Pgpool can also come from a temporary network problem or a single missed health check (see row 14 of the summary in section 20). Promoting DB2 while DB1 is still running would immediately create a split-brain. Confirm through a second channel independent of Pgpool:
```bash
ping 192.168.10.11
ssh root@192.168.10.11   # or vCenter console access if SSH is unreachable
```
If DB1 is really unreachable (VM stopped, ESXi host down, network cut), proceed with the promotion.

### 17.2 Promote DB2 (on DB2)

```bash
sudo -u postgres psql -c "SELECT pg_promote();"
```
**Why `pg_promote()` rather than the old trigger-file mechanism**: it has been the native method since PostgreSQL 12, needs no signal file created by hand, and takes the standby out of recovery mode immediately.

**Check:**
```bash
sudo -u postgres psql -c "SELECT pg_is_in_recovery();"
```
Must now return `f` (false) — DB2 now accepts writes.

### 17.3 Reconfigure Pgpool to route to the new primary (on the Pgpool VM)

```bash
sudo nano /etc/pgpool2/pgpool.conf
```
Swap the roles:
```ini
backend_flag0 = 'DISALLOW_TO_FAILOVER'
backend_weight0 = 1

backend_flag1 = 'ALWAYS_PRIMARY'
backend_weight1 = 0
```
**Why both swaps together**: `backend_flag1 = 'ALWAYS_PRIMARY'` forces Pgpool to treat DB2 as the only primary from now on. `backend_weight1 = 0` removes DB2 from read load balancing — the same logic as the original config (section 7), only the role has moved to the other node. `backend_weight0 = 1` prepares DB1 to become a read target again once rebuilt as a standby (section 18), but has no effect while it is `down`.

```bash
sudo systemctl restart pgpool2
```
**Why a restart and not just a reload**: `backend_flag`/`backend_weight` are read when the process starts, the same constraint already met in section 7. This causes a brief drop of active connections — acceptable during an incident already in progress.

### 17.4 Validate the new state

```bash
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
Expected: node 1 (DB2) `role=primary`, `status=up`. Node 0 (DB1) `status=down` — normal, still unreachable.

```bash
psql -h 192.168.10.13 -p 9999 -U app_user -d appdb -c "SELECT inet_server_addr();"
```
Must now return `192.168.10.12` for writes as well as reads (the only available node handles all traffic until DB1 comes back).

At this point the application runs normally, on a single node, with no redundancy until DB1 returns.

---

## 18. DB1 comes back — never restart it as-is as primary

> ⚠️ **A real danger, not a theoretical one**: if the ESXi host or the DB1 VM restarts automatically and the `postgresql` service starts on its own, DB1 comes back up in its old primary state — it doesn't know that DB2 was promoted in the meantime. If it accepts even a single write before it is neutralized, its WAL history diverges permanently from DB2's, making any direct resumption of replication impossible without a full rebuild. Treat this as the top priority as soon as DB1 is reachable again, before any other check.

### 18.1 Neutralize DB1 immediately on reconnection

```bash
ssh root@192.168.10.11
sudo systemctl stop postgresql
sudo systemctl disable postgresql
```
**Why disable autostart, not just stop**: it prevents an unplanned VM restart (maintenance, scheduled reboot) from starting PostgreSQL as primary before the rebuild as standby (step 18.3) is finished.

### 18.2 Create a new replication slot on DB2 (the current primary)

```bash
sudo -u postgres psql -c "SELECT pg_create_physical_replication_slot('db1_slot');"
```
**Why a new slot**: `db2_slot` (originally created on DB1) no longer makes sense — DB2 is now the source and DB1 becomes the target. The direction of replication has reversed, so the slot must exist on the side that now serves the WAL.

### 18.3 Rebuild DB1 as the new standby (on DB1)

```bash
sudo -u postgres rm -rf /var/lib/postgresql/18/main/*
```
**Why wipe it completely rather than attempt a partial resume**: DB1's WAL may have diverged from DB2's since the promotion (even with no confirmed write, an abrupt shutdown can leave WAL that was not replayed). A full rebuild removes this risk — see the `pg_rewind` option in step 18.7 for a shorter rebuild time on a large database.

```bash
sudo -u postgres pg_basebackup \
  -h 192.168.10.12 \
  -U repl_user \
  -D /var/lib/postgresql/18/main \
  -P -v \
  -X stream \
  -R \
  -S db1_slot
```
Same logic as step 2.3 of this guide, with source and target simply swapped.

```bash
sudo systemctl enable postgresql
sudo systemctl start postgresql
```

### 18.4 Check replication in the new direction

On DB1:
```bash
sudo -u postgres psql -c "SELECT pg_is_in_recovery();"
```
Must return `t` — DB1 is now the standby.

On DB2:
```bash
sudo -u postgres psql -c "SELECT client_addr, state, sync_state FROM pg_stat_replication;"
```
Expected: `state = streaming`, with `client_addr` matching DB1.

### 18.5 Reattach DB1 in Pgpool (on the Pgpool VM)

```bash
sudo -u postgres pcp_attach_node -h localhost -p 9898 -U postgres -n 0
```

**Final check:**
```bash
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```
Expected: node 0 (DB1) `role=standby`, `status=up`, `load_balance_node=true`. Node 1 (DB2) `role=primary`, `status=up`. The configuration is functionally equivalent to the original, with the roles reversed compared to the initial deployment (DB2 primary, DB1 standby). **This is not an anomaly**; it is the expected result of a failover that does not automatically return to the starting state.

### 18.6 Returning DB1 to its original primary role (optional)

If there is a specific reason to want DB1 as primary again (different hardware specs, licensing constraint, operational preference) — not a technical necessity, as the reversed configuration works identically indefinitely — a **controlled switchover** (different from a failover) is possible once DB1 has been confirmed stable as standby for a reasonable time (24–48h recommended):

1. Check that DB1 is fully in sync (`replication_delay` close to zero, see section 19)
2. Temporarily stop application writes (short maintenance window)
3. Promote DB1 (`pg_promote()` on DB1)
4. Reconfigure Pgpool to set `backend_flag0 = 'ALWAYS_PRIMARY'` / `backend_flag1 = 'DISALLOW_TO_FAILOVER'` again
5. Rebuild DB2 as a standby of DB1 (repeat steps 18.1 to 18.5 in reverse)

This operation is trickier than an emergency failover (it involves deliberately stopping writes to avoid any loss). Plan it for off-peak hours; don't run it in a rush.

### 18.7 Recommendation to speed up future rebuilds — `pg_rewind`

The full rebuild with `pg_basebackup` (step 18.3) copies all the data again at every incident, which is slow on a large database. `pg_rewind` allows a much faster recovery by resyncing only the blocks that diverged, **provided this parameter is enabled ahead of time, before any incident**:

```ini
wal_log_hints = on
```
Add it to `postgresql.conf` on DB1 **and** DB2 now (`postmaster` parameter, restart required), so you can later use:
```bash
sudo -u postgres pg_rewind --target-pgdata=/var/lib/postgresql/18/main --source-server="host=192.168.10.12 user=repl_user dbname=postgres" --restore-target-wal
```
instead of step 18.3 during a future incident. Not required right away, but enable it before a real incident makes a full rebuild costly in practice.

---

## 19. Continuous monitoring to set up

```bash
# Slot lag and WAL retention — on DB1
sudo -u postgres psql -c "
SELECT slot_name, active,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal
FROM pg_replication_slots;
"

# Replay delay — on DB2
sudo -u postgres psql -c "SELECT now() - pg_last_xact_replay_timestamp() AS replication_delay;"
```

Pgpool node state, to query periodically (or from a monitoring script):
```bash
psql -h 192.168.10.13 -p 9999 -U repl_user -d postgres -c "SHOW pool_nodes;"
```

Recommended monitoring items:
- `retained_wal` on DB1 → alert if above a few GB
- `active = false` for a long time on the replication slot → critical alert
- `replication_delay` on DB2 → threshold based on your business tolerance
- `status` of each node in `SHOW pool_nodes;` → immediate alert on any `down`

---

## 20. Summary of errors prevented by this guide

| # | Symptom | Real cause | Prevented by |
|---|---|---|---|
| 1 | `no pg_hba.conf entry for replication connection` | Rule missing or misplaced | Steps 1.6, 8 |
| 2 | `requested WAL segment has already been removed` | No slot created before the first transfer | Step 1.5 + generous `wal_keep_size` |
| 3 | `database system identifier differs` | DB2 initialized separately instead of from a `pg_basebackup` | Step 2.4 |
| 4 | Network connection hangs with no response | `listen_addresses` left at `localhost` (commented out by default) | Step 1.2 |
| 5 | Writes sent to DB2 by mistake | No explicit test of read-only rejection | Step 3.4 |
| 6 | `pg_basebackup: could not create directory / Permission denied` | Directory not owned by `postgres`, command run as `root` | Steps 0.1, 2.2 |
| 7 | `SSL SYSCALL error: Connection timed out` during the transfer | Network/firewall timeout too short | Step 1.2 (`wal_sender_timeout`) + 0.2 (firewall check) |
| 8 | `database locale is incompatible with operating system` | Locale generated after the basebackup, not before | Step 2.1 |
| 9 | `cannot specify both output directory and backup target` | `-D` combined with `--target=blackhole` | Step 1.10 |
| 10 | `status=217/USER` when `pgpool2` starts | `postgres` system user missing, even on a fresh VM | Step 4.1 |
| 11 | `Permission denied` on the Pgpool PID or status file | `/var/run`/`/var/log` directories not dedicated to Pgpool | Step 6 |
| 12 | `Address already in use` on socket `9999` | Orphaned socket from a Pgpool process that wasn't stopped cleanly | Step 12, `rm -f /tmp/.s.PGSQL.9999` after checking |
| 13 | `authenticate kind = 10` followed by a timeout, with no explicit rejection | Passwords stored as MD5 (`pg_md5`) instead of AES | Step 9, use `pg_enc` only |
| 14 | Node marked `down` despite `pg_status=up` | Stale `pgpool_status` file, or first health check missed at startup | Step 12 (cleanup) + 13 (`pcp_attach_node`) + higher tolerance (section 7) |
| 15 | `pcp_attach_node`: authentication failed | PostgreSQL / PCP password mix-up, or misuse of `pg_md5 <value>` | Step 11 |
| 16 | `postgres` role unusable through Pgpool | No password set by default for this role | Step 1.9 |
| 17 | Wrong `backend_flag1` (failover allowed by mistake) | Line left commented out in the file generated by the package | Step 7, uncomment and force `DISALLOW_TO_FAILOVER` |
| 18 | `E: Unable to locate package postgresql-18` | `pgdg.list` file empty or missing, not checked before `apt update` | Part 0.a, immediate `cat` check after creating the file |
| 19 | Pgpool goes back to `Permission denied` on the PID file after a simple VM reboot (not only at install time) | `/var/run/pgpool` created manually once, but deleted at every reboot (`tmpfs`) | Step 6.1, `RuntimeDirectory=` in the service's `systemd` override |

---

## Ready-to-use config snippets

The [`config/`](config/) folder contains the configuration blocks from this guide as separate files:

| File | Goes to |
|---|---|
| `postgresql.primary.conf` | Append to `postgresql.conf` on DB1 |
| `postgresql.standby.conf` | Append to `postgresql.conf` on DB2 |
| `pg_hba.conf.snippet` | `pg_hba.conf` on DB1 **and** DB2 |
| `pgpool.conf.example` | `/etc/pgpool2/pgpool.conf` |
| `pool_hba.conf.snippet` | `/etc/pgpool2/pool_hba.conf` |
| `pgpool2-override.conf` | `sudo systemctl edit pgpool2` |

## Disclaimer

Provided as-is, without warranty. Test in a non-production environment first and adapt sizing (`shared_buffers`, `num_init_children`, `wal_keep_size`…) to your own hardware and workload.

## License

[MIT](LICENSE)
