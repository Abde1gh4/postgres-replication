#!/usr/bin/env python3
"""
Pgpool lab UI — routing tester, stress test (pgbench) and resilience probe.

Tabs
  Routing     one-shot SELECT / INSERT / UPDATE buttons: which server answered?
  Stress      runs pgbench with live TPS / latency / replication-lag charts,
              keeps a results history (CSV export)          -> tests 1-5
  Resilience  continuous reads + writes through Pgpool that survive failures;
              per-second view of which server answered and every error,
              while you stop DB1 / DB2 / Pgpool by hand      -> tests 6-11

Config (env vars)
  PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE   connection through Pgpool
  NODE_NAMES   "192.168.10.11=DB1,192.168.10.12=DB2"  labels
  DB1_HOST DB2_HOST   optional, enable "direct" pgbench targets (port 5432)
  PGBENCH      pgbench binary (default: pgbench)
  UI_PORT      web port (default 8080)
Lab tool: no authentication, keep it on the lab network.
"""
import collections, csv, io, os, re, subprocess, threading, time
import psycopg2
from flask import Flask, Response, jsonify, request

DSN = dict(
    host=os.getenv("PGHOST", "127.0.0.1"),
    port=int(os.getenv("PGPORT", "9999")),
    user=os.getenv("PGUSER", "app_user"),
    password=os.getenv("PGPASSWORD", ""),
    dbname=os.getenv("PGDATABASE", "appdb"),
    connect_timeout=3,
    application_name="pgpool-ui",
)
NAMES = dict(p.split("=", 1) for p in os.getenv("NODE_NAMES", "").split(",") if "=" in p)
TARGETS = {"pgpool": (DSN["host"], DSN["port"])}
if os.getenv("DB1_HOST"):
    TARGETS["db1"] = (os.getenv("DB1_HOST"), 5432)
if os.getenv("DB2_HOST"):
    TARGETS["db2"] = (os.getenv("DB2_HOST"), 5432)
PGBENCH = os.getenv("PGBENCH", "pgbench")

# Only STABLE functions here: Pgpool sends any query calling a VOLATILE
# function (e.g. pg_is_in_recovery()) to the primary, defeating load balancing.
WHO = "inet_server_addr()::text, current_setting('transaction_read_only') = 'on'"

app = Flask(__name__)
LOCK = threading.Lock()


def label(ip):
    ip = (ip or "local").split("/")[0]
    return NAMES.get(ip, ip)


# ============================================================== routing tab
def run(sql_steps):
    t0 = time.perf_counter()
    conn = psycopg2.connect(**DSN)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            out = None
            for sql in sql_steps:
                cur.execute(sql)
                if cur.description:
                    out = cur.fetchone()
        return out, round((time.perf_counter() - t0) * 1000, 1)
    finally:
        conn.close()


def answer(action, sql_shown, row, ms, extra=None):
    ip = (row[0] or "local").split("/")[0]
    return jsonify(ok=True, action=action, sql=sql_shown, ms=ms, server=ip,
                   name=label(ip), role="standby" if row[1] else "primary",
                   detail=extra(row) if extra else None)


def safe(fn):
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:
            return jsonify(ok=False, error=str(e).strip()), 500
    wrapper.__name__ = fn.__name__
    return wrapper


@app.post("/api/select")
@safe
def do_select():
    sql = f"SELECT {WHO}, (SELECT count(*) FROM shop.ui_events)"
    row, ms = run([sql])
    return answer("SELECT", sql, row, ms, lambda r: f"ui_events rows: {r[2]}")


@app.post("/api/insert")
@safe
def do_insert():
    sql = f"INSERT INTO shop.ui_events(note) VALUES ('insert from UI') RETURNING {WHO}, id"
    row, ms = run([sql])
    return answer("INSERT", sql, row, ms, lambda r: f"new id: {r[2]}")


@app.post("/api/update")
@safe
def do_update():
    sql = (f"UPDATE shop.ui_events SET note = 'updated ' || now()::time(0) "
           f"WHERE id = (SELECT max(id) FROM shop.ui_events) RETURNING {WHO}, id")
    row, ms = run([sql])
    if row is None:
        return jsonify(ok=False, error="Nothing to update: click INSERT first"), 400
    return answer("UPDATE", sql, row, ms, lambda r: f"updated id: {r[2]}")


@app.post("/api/tx-read")
@safe
def do_tx_read():
    steps = ["BEGIN", "INSERT INTO shop.ui_events(note) VALUES ('tx test')",
             f"SELECT {WHO}", "ROLLBACK"]
    row, ms = run(steps)
    return answer("SELECT in write TX", " ; ".join(steps), row, ms,
                  lambda r: "rolled back, nothing kept")


@app.post("/api/force-primary")
@safe
def do_force_primary():
    sql = f"/*NO LOAD BALANCE*/ SELECT {WHO}"
    row, ms = run([sql])
    return answer("SELECT (no LB hint)", sql, row, ms)


def pool_nodes():
    conn = psycopg2.connect(**DSN)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW pool_nodes")
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


@app.get("/api/nodes")
@safe
def nodes():
    keep = ["node_id", "hostname", "status", "pg_status", "lb_weight", "role", "pg_role",
            "select_cnt", "load_balance_node", "replication_delay", "replication_state"]
    return jsonify(ok=True, nodes=[{k: r.get(k) for k in keep} for r in pool_nodes()])


# ================================================================ stress tab
PRESETS = {
    "read":  (["-S"], "Read-only (SELECT by primary key) - tests 1, 2, 4"),
    "write": (["-N"], "Write-heavy (UPDATE/INSERT, no hot branch rows) - tests 3, 5"),
    "mixed": ([],     "TPC-B like mix (default pgbench) - general"),
}
PROG_RE = re.compile(r"progress: ([\d.]+) s, ([\d.]+) tps, lat ([\d.]+|NaN) ms stddev [\d.NaN]+(?:, (\d+) failed)?")
SUM_RE = {
    "tps": re.compile(r"^tps = ([\d.]+)"),
    "lat_avg": re.compile(r"^latency average = ([\d.]+) ms"),
    "failed": re.compile(r"^number of failed transactions: (\d+)"),
    "txns": re.compile(r"^number of transactions actually processed: (\d+)"),
}
BENCH = {"running": False, "kind": None, "params": None, "started": None, "series": [],
         "summary": {}, "log": [], "error": None, "max_lag": 0}
BENCH_PROC = {"p": None}
HISTORY = []


def bench_env():
    env = dict(os.environ)
    env["PGPASSWORD"] = DSN["password"]
    return env


def standby_lag():
    """Max replication_delay (bytes) of the standbys, from Pgpool."""
    try:
        lags = [int(float(n.get("replication_delay") or 0)) for n in pool_nodes() if n.get("role") == "standby"]
        return max(lags) if lags else 0
    except Exception:
        return None


def lag_sampler():
    while True:
        with LOCK:
            if not BENCH["running"]:
                return
            t0 = BENCH["started"]
        lag = standby_lag()
        if lag is not None:
            with LOCK:
                BENCH["lag"] = BENCH.get("lag", []) + [[round(time.time() - t0, 1), lag]]
                BENCH["max_lag"] = max(BENCH["max_lag"], lag)
        time.sleep(1)


def bench_worker(args, kind, params):
    try:
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=bench_env(), bufsize=1)
    except FileNotFoundError:
        with LOCK:
            BENCH.update(running=False, error=f"'{PGBENCH}' not found - install postgresql-16 (see ui/README.md)")
        return
    BENCH_PROC["p"] = p

    def read_stdout():
        for line in p.stdout:
            line = line.rstrip()
            with LOCK:
                BENCH["log"] = (BENCH["log"] + [line])[-60:]
                for k, rx in SUM_RE.items():
                    m = rx.search(line)
                    if m:
                        BENCH["summary"][k] = float(m.group(1))
    t = threading.Thread(target=read_stdout, daemon=True)
    t.start()
    for line in p.stderr:
        line = line.rstrip()
        m = PROG_RE.search(line)
        with LOCK:
            if m:
                lat = None if m.group(3) == "NaN" else float(m.group(3))
                BENCH["series"].append([float(m.group(1)), float(m.group(2)), lat, int(m.group(4) or 0)])
            else:
                BENCH["log"] = (BENCH["log"] + [line])[-60:]
    p.wait()
    t.join(timeout=2)
    with LOCK:
        BENCH["running"] = False
        BENCH["rc"] = p.returncode
        if kind == "run":
            s = BENCH["summary"]
            tps_series = [x[1] for x in BENCH["series"]] or [0.0]
            HISTORY.append({
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(BENCH["started"])),
                "preset": params["preset"], "target": params["target"],
                "clients": params["clients"], "threads": params["threads"],
                "duration_s": params["duration"],
                "tps": round(s.get("tps", sum(tps_series) / len(tps_series)), 1),
                "tps_min": round(min(tps_series), 1), "tps_max": round(max(tps_series), 1),
                "lat_avg_ms": s.get("lat_avg"),
                "failed": int(s.get("failed", 0)),
                "max_lag_bytes": BENCH["max_lag"],
                "exit": "ok" if p.returncode == 0 else
                        f"rc={p.returncode}: " + next((l for l in reversed(BENCH["log"]) if l.strip()), "")[:120],
            })


def start_bench(args, kind, params):
    with LOCK:
        if BENCH["running"]:
            return False
        BENCH.update(running=True, kind=kind, params=params, started=time.time(), series=[],
                     summary={}, log=[" ".join(a if a != DSN["password"] else "***" for a in args)],
                     error=None, max_lag=0, lag=[], rc=None)
    threading.Thread(target=bench_worker, args=(args, kind, params), daemon=True).start()
    if kind == "run":
        threading.Thread(target=lag_sampler, daemon=True).start()
    return True


def conn_args(target):
    host, port = TARGETS[target]
    return ["-h", host, "-p", str(port), "-U", DSN["user"]]


def bounded(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


@app.post("/api/bench/init")
@safe
def bench_init():
    scale = bounded((request.json or {}).get("scale"), 1, 500, 50)
    args = [PGBENCH, *conn_args("pgpool"), "-i", "-s", str(scale), DSN["dbname"]]
    ok = start_bench(args, "init", {"scale": scale})
    return jsonify(ok=ok, error=None if ok else "a run is already in progress")


@app.post("/api/bench/start")
@safe
def bench_start():
    b = request.json or {}
    preset = b.get("preset") if b.get("preset") in PRESETS else "read"
    target = b.get("target") if b.get("target") in TARGETS else "pgpool"
    clients = bounded(b.get("clients"), 1, 500, 16)
    threads = bounded(b.get("threads"), 1, 64, 4)
    threads = min(threads, clients)
    duration = bounded(b.get("duration"), 5, 3600, 60)
    args = [PGBENCH, *conn_args(target), *PRESETS[preset][0], "-n", "-c", str(clients),
            "-j", str(threads), "-T", str(duration), "-P", "1", DSN["dbname"]]
    params = dict(preset=preset, target=target, clients=clients, threads=threads, duration=duration)
    ok = start_bench(args, "run", params)
    return jsonify(ok=ok, error=None if ok else "a run is already in progress")


@app.post("/api/bench/stop")
@safe
def bench_stop():
    p = BENCH_PROC.get("p")
    if p and p.poll() is None:
        p.terminate()
    return jsonify(ok=True)


@app.get("/api/bench/status")
@safe
def bench_status():
    with LOCK:
        d = {k: v for k, v in BENCH.items()}
        d["elapsed"] = round(time.time() - BENCH["started"], 1) if BENCH["started"] else 0
        d["history"] = HISTORY[-50:]
    d["targets"] = list(TARGETS)
    d["presets"] = {k: v[1] for k, v in PRESETS.items()}
    return jsonify(ok=True, **d)


@app.get("/api/bench/history.csv")
def bench_csv():
    buf = io.StringIO()
    if HISTORY:
        w = csv.DictWriter(buf, fieldnames=list(HISTORY[0].keys()))
        w.writeheader()
        w.writerows(HISTORY)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stress-results.csv"})


# ============================================================ resilience tab
PROBE = {"running": False, "started": None, "cfg": None,
         "buckets": collections.OrderedDict(), "errors": collections.Counter(), "recent": []}
PROBE_STOP = threading.Event()


def probe_bucket(sec):
    b = PROBE["buckets"].get(sec)
    if b is None:
        b = {"r": collections.Counter(), "w": collections.Counter(), "re": 0, "we": 0, "rl": [], "wl": []}
        PROBE["buckets"][sec] = b
        while len(PROBE["buckets"]) > 900:
            PROBE["buckets"].popitem(last=False)
    return b


def probe_worker(kind, interval):
    sql = (f"SELECT {WHO}" if kind == "r"
           else f"INSERT INTO public.stress_probe DEFAULT VALUES RETURNING {WHO}")
    while not PROBE_STOP.is_set():
        t0 = time.perf_counter()
        try:
            row, _ = run([sql])
            ms = (time.perf_counter() - t0) * 1000
            with LOCK:
                b = probe_bucket(int(time.time()))
                b[kind][label(row[0])] += 1
                b[kind + "l"].append(ms)
        except Exception as e:
            msg = str(e).strip().splitlines()[0][:160]
            with LOCK:
                b = probe_bucket(int(time.time()))
                b[kind + "e"] += 1
                PROBE["errors"][("read" if kind == "r" else "write") + ": " + msg] += 1
                PROBE["recent"] = (PROBE["recent"] + [[time.strftime("%H:%M:%S"),
                                   "read" if kind == "r" else "write", msg]])[-15:]
        PROBE_STOP.wait(interval)


@app.post("/api/probe/start")
@safe
def probe_start():
    b = request.json or {}
    readers = bounded(b.get("readers"), 0, 32, 4)
    writers = bounded(b.get("writers"), 0, 32, 2)
    interval = bounded(b.get("interval_ms"), 10, 5000, 100) / 1000
    with LOCK:
        if PROBE["running"]:
            return jsonify(ok=False, error="probe already running")
    if writers:
        run(["CREATE TABLE IF NOT EXISTS public.stress_probe "
             "(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, ts timestamptz DEFAULT now())",
             f"SELECT {WHO}"])
    PROBE_STOP.clear()
    with LOCK:
        PROBE.update(running=True, started=time.time(),
                     cfg=dict(readers=readers, writers=writers, interval_ms=int(interval * 1000)),
                     buckets=collections.OrderedDict(), errors=collections.Counter(), recent=[])
    for _ in range(readers):
        threading.Thread(target=probe_worker, args=("r", interval), daemon=True).start()
    for _ in range(writers):
        threading.Thread(target=probe_worker, args=("w", interval), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/probe/stop")
@safe
def probe_stop():
    PROBE_STOP.set()
    with LOCK:
        PROBE["running"] = False
    return jsonify(ok=True)


def longest_outage(secs, buckets, ok_key, err_key):
    """Longest run of consecutive seconds with errors and zero successes."""
    best = cur = 0
    for s in secs:
        b = buckets.get(s)
        bad = b is not None and b[err_key] > 0 and sum(b[ok_key].values()) == 0
        cur = cur + 1 if bad else 0
        best = max(best, cur)
    return best


@app.get("/api/probe/status")
@safe
def probe_status():
    window = bounded(request.args.get("window"), 30, 900, 120)
    with LOCK:
        now = int(time.time())
        secs = list(range(now - window + 1, now + 1))
        bk = PROBE["buckets"]
        series = []
        for s in secs:
            b = bk.get(s)
            if b:
                series.append({"t": s, "r": dict(b["r"]), "w": dict(b["w"]), "re": b["re"], "we": b["we"],
                               "rl": round(sum(b["rl"]) / len(b["rl"]), 1) if b["rl"] else None,
                               "wl": round(sum(b["wl"]) / len(b["wl"]), 1) if b["wl"] else None})
            else:
                series.append({"t": s, "r": {}, "w": {}, "re": 0, "we": 0, "rl": None, "wl": None})
        all_secs = list(bk.keys())
        tot = {"reads_ok": sum(sum(b["r"].values()) for b in bk.values()),
               "reads_err": sum(b["re"] for b in bk.values()),
               "writes_ok": sum(sum(b["w"].values()) for b in bk.values()),
               "writes_err": sum(b["we"] for b in bk.values())}
        if all_secs:
            full = list(range(all_secs[0], all_secs[-1] + 1))
            tot["longest_read_outage_s"] = longest_outage(full, bk, "r", "re")
            tot["longest_write_outage_s"] = longest_outage(full, bk, "w", "we")
        return jsonify(ok=True, running=PROBE["running"], cfg=PROBE["cfg"],
                       elapsed=round(time.time() - PROBE["started"]) if PROBE["started"] else 0,
                       series=series, totals=tot, recent=PROBE["recent"][::-1],
                       errors=PROBE["errors"].most_common(8))


# ===================================================================== page
@app.get("/")
def index():
    return PAGE.replace("__TARGET__", f"{DSN['user']}@{DSN['host']}:{DSN['port']}/{DSN['dbname']}")


def init():
    try:
        run(["CREATE TABLE IF NOT EXISTS shop.ui_events ("
             "id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
             "note text, created_at timestamptz DEFAULT now())", f"SELECT {WHO}"])
    except Exception as e:
        print("WARNING: could not create shop.ui_events (load sql/01_test_dataset.sql first):", e)


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pgpool lab</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#262b36;--txt:#e6e8ee;--mut:#8a93a6;
--pri:#e5534b;--sby:#3fb950;--acc:#4c8dff;--warn:#d29922}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--txt)}
main{max-width:1100px;margin:0 auto;padding:20px}
h1{font-size:20px;margin:0}.sub{color:var(--mut);margin:2px 0 14px;font-family:ui-monospace,monospace}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:14px}
.btns{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
button{border:1px solid var(--line);background:#1f2430;color:var(--txt);padding:8px 13px;border-radius:8px;cursor:pointer;font-weight:600}
button:hover{border-color:var(--acc)}button.r{border-left:3px solid var(--sby)}button.w{border-left:3px solid var(--pri)}
button.go{background:#1f6feb33;border-color:#1f6feb}button.stop{background:#e5534b22;border-color:var(--pri)}
button:disabled{opacity:.4;cursor:not-allowed}
.tabs{display:flex;gap:4px;margin-bottom:14px}.tabs button{border-radius:8px 8px 0 0}.tabs button.on{background:var(--card);border-bottom-color:var(--card)}
.hint{color:var(--mut);font-size:12px;margin-top:6px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:5px 7px;border-bottom:1px solid var(--line)}th{color:var(--mut);font-weight:500}
.badge{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:700}
.primary{background:#e5534b22;color:var(--pri)}.standby{background:#3fb95022;color:var(--sby)}
.up{color:var(--sby)}.down{color:var(--pri)}.err{color:var(--pri)}
code{font-family:ui-monospace,monospace;font-size:12px;color:var(--mut)}
.row{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:8px;flex-wrap:wrap}
label{color:var(--mut);font-size:12px;display:flex;flex-direction:column;gap:2px}
input,select{background:#0f1115;color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:6px 8px;width:110px}select{width:auto;min-width:130px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}
.kpi{background:#11141a;border:1px solid var(--line);border-radius:8px;padding:8px 10px}
.kpi b{display:block;font-size:20px}.kpi span{color:var(--mut);font-size:12px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}@media(max-width:800px){.grid2{grid-template-columns:1fr}}
svg{width:100%;height:170px;display:block}
.legend{display:flex;gap:12px;font-size:12px;color:var(--mut);flex-wrap:wrap}.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
pre{background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:8px;font-size:12px;max-height:160px;overflow:auto;margin:0;color:var(--mut)}
.hidden{display:none}
</style></head><body><main>
<h1>Pgpool lab</h1><div class="sub">__TARGET__</div>

<div class="card"><div class="row"><b>Pgpool nodes</b><span class="hint">auto-refresh 2 s</span></div>
<table id="nodes"><tr><td class="hint">loading…</td></tr></table></div>

<div class="tabs"><button data-t="routing" class="on">Routing</button><button data-t="stress">Stress (pgbench)</button><button data-t="resil">Resilience</button></div>

<!-- ============ ROUTING ============ -->
<section id="t-routing">
<div class="card"><div class="btns">
<button class="r" onclick="go('select')">SELECT</button>
<button class="w" onclick="go('insert')">INSERT</button>
<button class="w" onclick="go('update')">UPDATE</button>
<button class="w" onclick="go('tx-read')">SELECT inside write TX</button>
<button class="r" onclick="go('force-primary')">SELECT /*NO LOAD BALANCE*/</button>
<button onclick="burst()">10 × SELECT</button>
</div><div class="hint">Green = read (expected on standby) · Red = write (expected on primary). Every click = new connection through Pgpool.</div></div>
<div class="card"><div class="row"><b>Results</b><button onclick="log.innerHTML=''">Clear</button></div>
<table><thead><tr><th>Time</th><th>Action</th><th>Answered by</th><th>Role</th><th>ms</th><th>Detail</th></tr></thead><tbody id="log"></tbody></table></div>
</section>

<!-- ============ STRESS ============ -->
<section id="t-stress" class="hidden">
<div class="card">
<div class="btns">
<label>Scale (init)<input id="b-scale" type="number" value="50" min="1" max="500"></label>
<button onclick="benchInit()">Init pgbench tables</button>
<span class="hint">scale 50 ≈ 750 MB · run once, through Pgpool (primary)</span>
</div><hr style="border:0;border-top:1px solid var(--line);margin:12px 0">
<div class="btns">
<label>Workload<select id="b-preset"></select></label>
<label>Target<select id="b-target"></select></label>
<label>Clients<input id="b-clients" type="number" value="16" min="1" max="500"></label>
<label>Threads<input id="b-threads" type="number" value="4" min="1" max="64"></label>
<label>Duration (s)<input id="b-duration" type="number" value="60" min="5" max="3600"></label>
<button class="go" id="b-start" onclick="benchStart()">Start</button>
<button class="stop" onclick="post('/api/bench/stop')">Stop</button>
</div>
<div class="hint" id="b-presethint"></div>
</div>
<div class="card"><div class="kpis">
<div class="kpi"><span>Status</span><b id="k-status">idle</b></div>
<div class="kpi"><span>Elapsed</span><b id="k-elapsed">0 s</b></div>
<div class="kpi"><span>TPS (last)</span><b id="k-tps">–</b></div>
<div class="kpi"><span>Latency (last)</span><b id="k-lat">–</b></div>
<div class="kpi"><span>Failed</span><b id="k-failed">0</b></div>
<div class="kpi"><span>Max standby lag</span><b id="k-lag">–</b></div>
</div></div>
<div class="grid2">
<div class="card"><b>TPS</b><svg id="c-tps"></svg></div>
<div class="card"><b>Latency (ms)</b><svg id="c-lat"></svg></div>
</div>
<div class="grid2">
<div class="card"><b>Standby replication lag (bytes, from Pgpool)</b><svg id="c-lag"></svg></div>
<div class="card"><b>pgbench output</b><pre id="b-log"></pre></div>
</div>
<div class="card"><div class="row"><b>Results history</b><a href="/api/bench/history.csv"><button>Download CSV</button></a></div>
<table id="b-hist"></table></div>
</section>

<!-- ============ RESILIENCE ============ -->
<section id="t-resil" class="hidden">
<div class="card"><div class="btns">
<label>Readers<input id="p-readers" type="number" value="4" min="0" max="32"></label>
<label>Writers<input id="p-writers" type="number" value="2" min="0" max="32"></label>
<label>Pause per op (ms)<input id="p-interval" type="number" value="100" min="10" max="5000"></label>
<button class="go" onclick="probeStart()">Start probe</button>
<button class="stop" onclick="post('/api/probe/stop')">Stop</button>
</div>
<div class="hint">Each op opens a new connection through Pgpool and keeps going through errors. While it runs, stop DB2, DB1 or Pgpool by hand and watch. Writes go to table <code>public.stress_probe</code>.</div></div>
<div class="card"><div class="kpis">
<div class="kpi"><span>Status</span><b id="p-status">idle</b></div>
<div class="kpi"><span>Reads ok / err</span><b id="p-r">0 / 0</b></div>
<div class="kpi"><span>Writes ok / err</span><b id="p-w">0 / 0</b></div>
<div class="kpi"><span>Longest read outage</span><b id="p-ro">0 s</b></div>
<div class="kpi"><span>Longest write outage</span><b id="p-wo">0 s</b></div>
</div></div>
<div class="grid2">
<div class="card"><b>Reads per second, by server</b><div class="legend" id="lg-r"></div><svg id="c-r"></svg></div>
<div class="card"><b>Writes per second, by server</b><div class="legend" id="lg-w"></div><svg id="c-w"></svg></div>
</div>
<div class="grid2">
<div class="card"><b>Most frequent errors</b><table id="p-errs"></table></div>
<div class="card"><b>Latest errors</b><table id="p-recent"></table></div>
</div>
</section>

</main><script>
const $=id=>document.getElementById(id);
const log=$('log');
const PALETTE={'DB1':'#e5534b','DB2':'#3fb950'};const EXTRA=['#4c8dff','#d29922','#a371f7','#39c5cf'];
function colorFor(n,i){return PALETTE[n]||EXTRA[i%EXTRA.length]}
async function post(u,b){return (await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})})).json()}
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('.tabs button').forEach(x=>x.classList.toggle('on',x===b));
  ['routing','stress','resil'].forEach(t=>$('t-'+t).classList.toggle('hidden',t!==b.dataset.t));});

/* ---------- tiny SVG charts ---------- */
function fmt(v){if(v==null)return'–';if(v>=1e9)return(v/1e9).toFixed(1)+'G';if(v>=1e6)return(v/1e6).toFixed(1)+'M';if(v>=1e3)return(v/1e3).toFixed(1)+'k';return(+v).toFixed(v<1?2:v<10?1:0)}
function lineChart(svg,lines,xmax){
  const W=svg.clientWidth||500,H=170,L=46,B=18,T=6;
  let ymax=0;lines.forEach(l=>l.pts.forEach(p=>{if(p[1]!=null)ymax=Math.max(ymax,p[1])}));ymax=ymax||1;xmax=xmax||1;
  const x=v=>L+(W-L-6)*v/xmax,y=v=>T+(H-T-B)*(1-v/ymax);
  let s=`<line x1="${L}" y1="${H-B}" x2="${W}" y2="${H-B}" stroke="#262b36"/>`;
  for(let i=0;i<=3;i++){const v=ymax*i/3;s+=`<text x="${L-4}" y="${y(v)+4}" fill="#8a93a6" font-size="10" text-anchor="end">${fmt(v)}</text><line x1="${L}" x2="${W}" y1="${y(v)}" y2="${y(v)}" stroke="#262b3655"/>`}
  s+=`<text x="${W-4}" y="${H-4}" fill="#8a93a6" font-size="10" text-anchor="end">${fmt(xmax)} s</text>`;
  lines.forEach(l=>{const d=l.pts.filter(p=>p[1]!=null).map((p,i)=>(i?'L':'M')+x(p[0]).toFixed(1)+','+y(p[1]).toFixed(1)).join('');
    if(d)s+=`<path d="${d}" fill="none" stroke="${l.color}" stroke-width="1.8"/>`});
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`);svg.innerHTML=s;
}
function stackChart(svg,series,key,errKey,names){
  const W=svg.clientWidth||500,H=170,L=40,B=18,T=6,n=series.length;
  let ymax=1;series.forEach(p=>{const t=Object.values(p[key]).reduce((a,b)=>a+b,0)+p[errKey];ymax=Math.max(ymax,t)});
  const bw=(W-L-6)/n,y=v=>(H-T-B)*v/ymax;let s='';
  for(let i=0;i<=2;i++){const v=ymax*i/2,yy=H-B-y(v);s+=`<text x="${L-4}" y="${yy+4}" fill="#8a93a6" font-size="10" text-anchor="end">${fmt(v)}</text><line x1="${L}" x2="${W}" y1="${yy}" y2="${yy}" stroke="#262b3655"/>`}
  series.forEach((p,i)=>{let base=H-B;const x=L+i*bw;
    names.forEach((nm,j)=>{const v=p[key][nm]||0;if(v){const h=y(v);base-=h;s+=`<rect x="${x}" y="${base}" width="${Math.max(bw-.5,.5)}" height="${h}" fill="${colorFor(nm,j)}"/>`}});
    if(p[errKey]){const h=y(p[errKey]);base-=h;s+=`<rect x="${x}" y="${base}" width="${Math.max(bw-.5,.5)}" height="${h}" fill="#8a93a6"/>`}});
  s+=`<text x="${W-4}" y="${H-4}" fill="#8a93a6" font-size="10" text-anchor="end">last ${n} s</text>`;
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`);svg.innerHTML=s;
}

/* ---------- nodes ---------- */
async function nodes(){
  const el=$('nodes');
  try{const r=await (await fetch('/api/nodes')).json();
    if(!r.ok){el.innerHTML=`<tr><td class="err">${r.error}</td></tr>`;return}
    const k=Object.keys(r.nodes[0]);
    el.innerHTML='<tr>'+k.map(x=>`<th>${x}</th>`).join('')+'</tr>'+r.nodes.map(n=>'<tr>'+k.map(x=>{
      let v=n[x];if(x==='status'||x==='pg_status')v=`<span class="${v}">${v}</span>`;
      if(x==='role'||x==='pg_role')v=`<span class="badge ${v}">${v}</span>`;return `<td>${v??''}</td>`}).join('')+'</tr>').join('');
  }catch(e){el.innerHTML=`<tr><td class="err">${e}</td></tr>`}
}

/* ---------- routing ---------- */
async function go(a){
  const t=new Date().toLocaleTimeString();
  let r;try{r=await post('/api/'+a)}catch(e){r={ok:false,error:String(e)}}
  const tr=document.createElement('tr');
  tr.innerHTML=r.ok
   ?`<td>${t}</td><td>${r.action}</td><td><b>${r.name}</b> <code>${r.server}</code></td><td><span class="badge ${r.role}">${r.role}</span></td><td>${r.ms}</td><td title="${r.sql.replace(/"/g,'&quot;')}">${r.detail??''}</td>`
   :`<td>${t}</td><td>${a}</td><td colspan="4" class="err">${r.error}</td>`;
  log.prepend(tr);
}
async function burst(){for(let i=0;i<10;i++)await go('select')}

/* ---------- stress ---------- */
let benchMeta=false;
async function benchInit(){const r=await post('/api/bench/init',{scale:$('b-scale').value});if(!r.ok)alert(r.error)}
async function benchStart(){
  const r=await post('/api/bench/start',{preset:$('b-preset').value,target:$('b-target').value,
    clients:$('b-clients').value,threads:$('b-threads').value,duration:$('b-duration').value});
  if(!r.ok)alert(r.error)}
async function benchPoll(){
  let r;try{r=await (await fetch('/api/bench/status')).json()}catch(e){return}
  if(!benchMeta){benchMeta=true;
    $('b-preset').innerHTML=Object.entries(r.presets).map(([k,v])=>`<option value="${k}">${k}</option>`).join('');
    $('b-target').innerHTML=r.targets.map(t=>`<option value="${t}">${t==='pgpool'?'Pgpool :9999':t.toUpperCase()+' direct :5432'}</option>`).join('');
    const ph=()=>$('b-presethint').textContent=r.presets[$('b-preset').value];$('b-preset').onchange=ph;ph();}
  const last=r.series[r.series.length-1];
  $('k-status').textContent=r.error?'error':(r.running?(r.kind==='init'?'init…':'running'):'idle');
  $('k-status').className=r.error?'err':'';
  $('k-elapsed').textContent=r.running?r.elapsed+' s':(r.series.length?r.series[r.series.length-1][0]+' s':'0 s');
  $('k-tps').textContent=last?fmt(last[1]):'–';$('k-lat').textContent=last&&last[2]!=null?last[2].toFixed(2)+' ms':'–';
  $('k-failed').textContent=r.series.reduce((a,p)=>a+(p[3]||0),0);
  $('k-lag').textContent=r.max_lag?fmt(r.max_lag)+'B':'–';
  $('b-start').disabled=r.running;
  const xmax=r.params&&r.params.duration?r.params.duration:(last?last[0]:1);
  lineChart($('c-tps'),[{color:'#4c8dff',pts:r.series.map(p=>[p[0],p[1]])}],xmax);
  lineChart($('c-lat'),[{color:'#d29922',pts:r.series.map(p=>[p[0],p[2]])}],xmax);
  lineChart($('c-lag'),[{color:'#a371f7',pts:(r.lag||[])}],xmax);
  $('b-log').textContent=(r.error?r.error+'\n':'')+r.log.join('\n');$('b-log').scrollTop=1e9;
  const h=r.history,C=['time','preset','target','clients','threads','duration_s','tps','tps_min','tps_max','lat_avg_ms','failed','max_lag_bytes','exit'];
  $('b-hist').innerHTML=h.length?'<tr>'+C.map(k=>`<th>${k}</th>`).join('')+'</tr>'+
    h.slice().reverse().map(x=>'<tr>'+C.map(k=>`<td>${x[k]??''}</td>`).join('')+'</tr>').join(''):
    '<tr><td class="hint">No runs yet. Init the tables once, then Start.</td></tr>';
}

/* ---------- resilience ---------- */
async function probeStart(){const r=await post('/api/probe/start',{readers:$('p-readers').value,writers:$('p-writers').value,interval_ms:$('p-interval').value});if(!r.ok)alert(r.error)}
async function probePoll(){
  let r;try{r=await (await fetch('/api/probe/status?window=120')).json()}catch(e){return}
  if(!r.ok)return;const t=r.totals;
  $('p-status').textContent=r.running?'running '+r.elapsed+' s':'idle';
  $('p-r').textContent=`${t.reads_ok} / ${t.reads_err}`;$('p-w').textContent=`${t.writes_ok} / ${t.writes_err}`;
  $('p-ro').textContent=(t.longest_read_outage_s||0)+' s';$('p-wo').textContent=(t.longest_write_outage_s||0)+' s';
  const names=k=>[...new Set(r.series.flatMap(p=>Object.keys(p[k])))].sort();
  const nr=names('r'),nw=names('w');
  const lg=ns=>ns.map((n,i)=>`<span><i style="background:${colorFor(n,i)}"></i>${n}</span>`).join('')+'<span><i style="background:#8a93a6"></i>errors</span>';
  $('lg-r').innerHTML=lg(nr);$('lg-w').innerHTML=lg(nw);
  stackChart($('c-r'),r.series,'r','re',nr);stackChart($('c-w'),r.series,'w','we',nw);
  $('p-errs').innerHTML=r.errors.length?r.errors.map(([m,c])=>`<tr><td>${c}</td><td class="err">${m}</td></tr>`).join(''):'<tr><td class="hint">none</td></tr>';
  $('p-recent').innerHTML=r.recent.length?r.recent.map(([ts,k,m])=>`<tr><td>${ts}</td><td>${k}</td><td class="err">${m}</td></tr>`).join(''):'<tr><td class="hint">none</td></tr>';
}

nodes();setInterval(nodes,2000);
benchPoll();setInterval(benchPoll,1000);
probePoll();setInterval(probePoll,1000);
</script></body></html>"""

if __name__ == "__main__":
    init()
    app.run(host="0.0.0.0", port=int(os.getenv("UI_PORT", "8080")), threaded=True)
