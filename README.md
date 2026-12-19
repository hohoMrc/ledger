# ledger

個人支出帳本：發票存摺 MCP 自動同步 + 深色網頁 Dashboard + LINE 月報（Phase 2）。
規格：[`docs/invoice-ledger-redesign-spec.md`](docs/invoice-ledger-redesign-spec.md)。

## 本機開發

```bash
uv sync --python 3.12
.venv/bin/pytest -q
.venv/bin/ruff check .

# 假資料開發站（不連網、不需金鑰）
DATABASE_URL=sqlite:///data/dev.db .venv/bin/python scripts/dev_seed.py
# data/dev.env 放 DATABASE_URL、LEDGER_COOKIE_SECURE=0、LEDGER_PASSWORD_HASH、LEDGER_SESSION_SECRET
set -a; . data/dev.env; set +a
.venv/bin/uvicorn ledger.web.app:create_app --factory --host 127.0.0.1 --port 8765
```

`data/` 在 `.gitignore` 裡，資料庫與 dev.env 不會進 repo。

## CLI

| 指令 | 用途 |
|---|---|
| `ledger migrate` | 套用 Alembic migration（service 啟動前自動執行） |
| `ledger sync` | 同步目前＋上一期 |
| `ledger sync --period 11510 --period 11508` | 指定期別 |
| `ledger sync --backfill` | 回補今年已過的所有期別 |
| `ledger sync --daily` | timer 用：另外檢查連續失敗與金鑰到期 |
| `ledger hash-password` | 產生登入密碼的 Argon2 雜湊 |
| `ledger new-secret` | 產生 session secret |
| `ledger configure [--line-from ~/invoice-bot/.env]` | 用不回顯的提示設定 MCP 金鑰、到期日、登入密碼；可從舊 .env 帶入 LINE 設定；換金鑰也用它 |
| `ledger monthly-report [--dry-run]` | 上個月的 LINE 月報；每月 3 日起才發，每月只發一次，同步失敗自動重試最多 3 次 |
| `ledger monthly-report --month 2026-12` | 補發指定月份（不受自動重試上限限制；已發送的月份仍不會重發） |
| `ledger daily` | 產生到期的固定支出＋備份資料庫（timer 用） |
| `ledger backup [--verify FILE]` | 立即備份到 `data/backups/`（保留 30 天），或檢查備份檔 |
| `ledger export --format csv\|json --out FILE` | 匯出（CSV 為 UTF-8 BOM） |
| `ledger import-legacy --db FILE [--same-day-is-duplicate] [--apply]` | 舊 invoice-bot 匯入；不加 `--apply` 只試算並列出逐筆結果（已於 2026-12-19 完成） |

同步結果寫入 `sync_runs`；有任何期別不是 success 時 exit code 為 1。

## 部署（家用主機，與 stock-app :8000 平行；舊 invoice-bot 已於 2026-12-19 退役）

對外：`https://ledger.holin.cc` → Cloudflare Tunnel → Caddy `127.0.0.1:8080` → uvicorn `127.0.0.1:8002`。

1. SSH 進主機（同網段直連，外出時連 VPN），`git clone` 到 `/home/<USER>/ledger`，`uv sync --python 3.12 --no-dev`，`mkdir -p data`。
2. `sudo mkdir -p /etc/ledger`，依 `deploy/ledger.env.example` 建立 `/etc/ledger/ledger.env`，`chown <USER>`、`chmod 600`。
   含 `$` 的值（Argon2 雜湊）一定要用單引號包住，否則會被當成變數展開而無法登入。
3. 把 `deploy/` 的 unit 檔（`ledger`、`ledger-sync`、`ledger-daily`、`ledger-report`）的 `<USER>` 換成實際帳號，複製到 `/etc/systemd/system/`（權限 644）：
   `sudo systemctl daemon-reload && sudo systemctl enable --now ledger ledger-sync.timer ledger-daily.timer ledger-report.timer`
   排程：同步每天 08:00；固定支出＋備份每天 00:10；月報每月 3–10 日 09:00–21:00 每小時檢查（實際每月只發一次）。
4. 依 `deploy/Caddyfile.snippet`：在 Cloudflare 既有 Tunnel 加 Public Hostname `ledger.holin.cc`，Caddy 新增一個只綁 127.0.0.1 的 site block，`caddy validate` 後 `reload`。
5. 第一次回補：`sudo -u <USER> bash -c 'set -a; . /etc/ledger/ledger.env; set +a; .venv/bin/ledger sync --backfill'`。

## 架構

```
ledger/
  config.py      環境變數（只讀名稱，不記錄值）
  timeutil.py    Asia/Taipei 月份邊界；存 UTC epoch + local_date
  money.py       整數「分」；Decimal 解析，不經 float
  models.py      SQLAlchemy 2 schema（spec §5）
  migrations/    Alembic
  mcp_client.py  官方 MCP SDK streamable HTTP + Bearer；httpx2 hook 判斷 401
  sync.py        分頁、去重、upsert、missing、金額異動、sync_runs
  classify.py    可解釋的規則分類（spec §6）
  alerts.py      LINE 維運警示（24 小時去重）
  stats.py       Dashboard 查詢
  web/           FastAPI + Jinja2 + HTMX（本機 vendored，無 CDN）
  cli.py
```
