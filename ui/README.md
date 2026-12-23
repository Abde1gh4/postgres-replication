# Pgpool lab UI

One-file Flask app with three tabs. A live `SHOW pool_nodes` panel stays on top of every tab.

| Tab | What it does | Lab tests |
|---|---|---|
| **Routing** | One-shot SELECT / INSERT / UPDATE buttons. Each opens a new connection through Pgpool and shows which server answered (IP, name, primary/standby) | Routing checks |
| **Stress (pgbench)** | Runs `pgbench` from the browser: workload (read / write / mixed), target (Pgpool or a node directly), clients, threads, duration. Live TPS, latency and standby-lag charts; results history with CSV export | Performance limits |
| **Resilience** | Continuous reads and writes through Pgpool that **keep running through errors**. Per-second charts of which server answered, error counts, longest read/write outage, latest error messages. Stop DB1, DB2 or Pgpool by hand while it runs | Failure limits |

`pgbench` aborts on the first connection error, which is why failures are measured by the Resilience probe instead.

## Suggested test plan

| # | Tab | Settings | Measures |
|---|---|---|---|
| 1 | Stress | read · target DB2 direct, then Pgpool · 16 clients · 60 s | Pgpool overhead |
| 2 | Stress | read · Pgpool · 32 clients, weights 0/1 then 1/1 | Read scaling |
| 3 | Stress | write · Pgpool · 16 clients · 120 s | Write ceiling (one primary) |
| 4 | Stress | read · Pgpool · 40 clients (> `num_init_children`) | Connection queueing |
| 5 | Stress | write · watch the lag chart | Replication lag under load |
| 6 | Resilience | stop DB2 while running | Read outage until detach, auto_failback |
| 7 | Resilience | stop DB1 while running | Writes down until manual action |
| 8 | Resilience | stop Pgpool | Total outage (single point of failure) |
| 9 | Stress + shell | stop DB2, run write 10 min, watch retained WAL on DB1 | Slot disk growth |
| 10 | shell | long query on DB2 during updates on DB1 | `conflict with recovery` after 30 s |
| 11 | Resilience + shell | `tc qdisc add dev <iface> root netem delay 50ms loss 1%` on DB2 | Lag and health checks on a slow network |

Lab VMs share CPU and disk: numbers show relative behaviour, not production capacity.

## Install (any VM that reaches Pgpool on port 9999)
```bash
sudo apt install -y python3-venv postgresql-16
sudo pg_dropcluster --stop 16 main          # keep only the binaries (pgbench), no local server
sudo mkdir -p /opt/pgpool-ui && sudo chown $USER /opt/pgpool-ui
cp app.py requirements.txt .env.example /opt/pgpool-ui/ && cd /opt/pgpool-ui
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env && chmod 600 .env
set -a; . ./.env; set +a; venv/bin/python app.py
```
Open `http://<VM_IP>:8080` (`sudo ufw allow 8080/tcp` if needed). On Ubuntu, `pgbench` ships with the server package `postgresql-16`, not with `postgresql-client`.

The VM's IP must be allowed in `pool_hba.conf`. Direct targets (DB1/DB2) also need the `app_user … /24` line in `pg_hba.conf`.

Then in the Stress tab: **Init pgbench tables** once (scale 50 ≈ 750 MB, through Pgpool → primary), then Start runs. The Resilience probe writes to `public.stress_probe`.

## Run as a service (optional)
```bash
sudo cp pgpool-ui.service /etc/systemd/system/   # edit User= first
sudo systemctl daemon-reload && sudo systemctl enable --now pgpool-ui
```

Lab tool only: no authentication, do not expose it outside the lab network.
