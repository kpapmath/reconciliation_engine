# Examples — Offline Mode vs Live Mode

All examples are now documented in `HOW_TO_RUN.md`. Here's a quick reference:

## Docker + PostgreSQL

### Offline mode (batch)
Process all data once, write results, then exit.
```bash
docker compose build
docker compose up postgres -d
docker compose run --rm reconciler-db
```

### Live mode (continuous)
Poll for new data every 10 seconds until you press Ctrl-C.
```bash
MODE=live docker compose run --rm reconciler-db
```

### Live mode with custom poll interval (5 seconds)
```bash
MODE=live POLL_INTERVAL=5 docker compose run --rm reconciler-db
```

---

## Docker (file-only, no database)

### Offline mode (batch)
```bash
docker compose build
docker compose run --rm reconciler
```

### Live mode (continuous)
```bash
MODE=live docker compose run --rm reconciler
```

---

## Python directly

### Setup (one-time)
```bash
source .venv/bin/activate
pip install -r requirements.txt
```

### Offline mode (batch) — file source
```bash
python main.py
```

### Offline mode (batch) — DB source
```bash
POSTGRES_HOST=localhost POSTGRES_PORT=5432 \
POSTGRES_DB=recon POSTGRES_USER=recon POSTGRES_PASSWORD=recon \
python main.py --use-db
```

### Live mode (continuous) — file source
```bash
MODE=live python main.py
```

### Live mode (continuous) — DB source
```bash
MODE=live \
POSTGRES_HOST=localhost POSTGRES_PORT=5432 \
POSTGRES_DB=recon POSTGRES_USER=recon POSTGRES_PASSWORD=recon \
python main.py --use-db
```

### Offline mode with custom files
```bash
python main.py \
  --trades /path/to/my_trades.xlsx \
  --confirmations /path/to/my_confs.xlsx
```

### Live mode with custom files
```bash
MODE=live python main.py \
  --trades /path/to/my_trades.xlsx \
  --confirmations /path/to/my_confs.xlsx
```

### Live mode with custom files and faster polling
```bash
MODE=live POLL_INTERVAL=5 python main.py \
  --trades /path/to/my_trades.xlsx \
  --confirmations /path/to/my_confs.xlsx
```

---

## Environment Variables

### Mode and polling
| Variable | Values | Default | Example |
|----------|--------|---------|---------|
| `MODE` | `offline`, `live` | `offline` | `MODE=live` |
| `POLL_INTERVAL` | seconds (int) | `10` | `POLL_INTERVAL=5` |
| `HEARTBEAT_INTERVAL` | seconds (int) | `30` | `HEARTBEAT_INTERVAL=15` |
| `HEARTBEAT_STALE` | seconds (int) | `120` | `HEARTBEAT_STALE=60` |

### PostgreSQL (DB mode only)
| Variable | Default |
|----------|---------|
| `POSTGRES_HOST` | `localhost` |
| `POSTGRES_PORT` | `5432` |
| `POSTGRES_DB` | `recon` |
| `POSTGRES_USER` | `recon` |
| `POSTGRES_PASSWORD` | `recon` |

---

## Key Differences: Offline vs Live

| Aspect | Offline | Live |
|--------|---------|------|
| **Duration** | Processes once, exits | Runs indefinitely until Ctrl-C |
| **Alarms** | Silent (no-op) | Active (fire to Slack, PagerDuty, email) |
| **Output files** | `run.log`, `results.json`, `final_summary.json` | Same + `alarms.log`, `heartbeat.log` |
| **Polling** | Reads all data once | Polls every N seconds for new data |
| **Use case** | Daily reports, ad-hoc analysis | Real-time monitoring, 24/7 operations |
| **Best with** | File mode or DB batch | DB mode for incremental updates |
