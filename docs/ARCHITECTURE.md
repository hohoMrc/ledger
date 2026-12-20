# ledger 帳本 — 系統架構

> 2026-12-19 現況，對應 commit `b1fde0b` 之後。取代舊 LINE 記帳 Bot（invoice-bot），舊架構見 [`legacy/invoice-bot-ARCHITECTURE.md`](legacy/invoice-bot-ARCHITECTURE.md)。
> 需求與決策來源：[`invoice-ledger-redesign-spec.md`](invoice-ledger-redesign-spec.md)（§13 決策紀錄）。

## 1. 概覽

個人支出帳本，單一使用者。資料主要來自「發票存摺」App 的 MCP 唯讀介面（手機條碼載具發票），每天自動同步；另有手動補登與一次性匯入的舊帳。透過網頁 Dashboard 查看與整理，每月 3 日用 LINE 推播上月統計。

| 功能 | 入口 |
|---|---|
| 發票同步（目前＋上一期，可回補指定期別） | 每日 08:00 timer、網頁「立即同步」、設定頁回補、`ledger sync` |
| 總覽：月總額、與上月比較、日均、分類占比、近 6 月趨勢、店家 Top 5、最近交易、中獎發票 | `/` |
| 交易清單：篩選、搜尋、編輯抽屜、批次改分類、軟刪除／復原 | `/transactions` |
| 待分類收件匣，可「記住這家店」建立規則 | `/inbox` |
| 快速補登 | `/add` |
| 分析：分類月趨勢、店家排行、付款方式分布、發票覆蓋率、星期分布 | `/analysis` |
| 設定：同步紀錄、回補、測試月報、分類／付款方式管理、匯出、備份狀態 | `/settings` |
| LINE 月報（Flex，失敗退文字） | 每月 3–10 日 timer、`ledger monthly-report` |
| 匯出 CSV（UTF-8 BOM）／全量 JSON | 設定頁、`ledger export` |
| 每日備份 SQLite，保留 30 天 | 每日 00:10 timer、`ledger backup` |
| 預算、固定支出 | 兩個獨立開關，預設關閉，在設定頁「進階功能」切換；狀態存 `app_settings` 表，重啟後保持。預算關閉只隱藏顯示、金額保留；固定支出關閉時每日排程不產生交易，重新開啟不補產生關閉期間的月份 |

明確不做（規格 §2.2）：LINE 文字記帳／QR 解析／Rich Menu、收入與資產、多人帳本、銀行 API、LLM 分類。

## 2. 技術棧與部署

- Python 3.12（uv 管理）、FastAPI + Jinja2 + HTMX 2（本機檔，無 CDN）、SQLAlchemy 2 + Alembic、SQLite（WAL）
- 官方 `mcp` SDK（streamable HTTP + Bearer）、`line-bot-sdk` v3、argon2-cffi
- 金額一律整數「分」，解析用 Decimal；時間存 UTC epoch 秒＋預先算好的台北 `local_date`，所有月份邊界依 Asia/Taipei，與主機時區無關

### 部署拓撲（家用主機 hohoServer，Ubuntu，2 核／1.6 GB）

```mermaid
flowchart LR
  B[瀏覽器 / 手機] -->|https://ledger.holin.cc| CF[Cloudflare]
  CF -->|Tunnel home-server| CFD[cloudflared]
  CFD --> CADDY["Caddy 127.0.0.1:8080<br/>依 Host 分流"]
  CADDY -->|ledger.holin.cc| APP["uvicorn ledger :8002<br/>（只綁 127.0.0.1，1 worker）"]
  CADDY -->|stock-api.holin.cc 等| STOCK["stock-app :8000（不相關）"]
  APP --- DB[("data/ledger.db<br/>SQLite WAL")]
  T1[ledger-sync.timer 08:00] --> SYNC[ledger sync --daily] --> MCP[(發票存摺 MCP)]
  T2[ledger-daily.timer 00:10] --> DAILY[ledger daily：備份]
  T3["ledger-report.timer<br/>3–10 日 09–21 時每小時"] --> REP[ledger monthly-report] --> LINE[(LINE Push API)]
  SYNC --- DB
  DAILY --- DB
  REP --- DB
```

- TLS 在 Cloudflare 終止；app 只信任來自 loopback 的 `CF-Connecting-IP` 判斷登入失敗來源。
- systemd：`ledger.service`（啟動前自動 `ledger migrate`）、`ledger-sync`、`ledger-daily`、`ledger-report`（均為 oneshot＋timer）。unit 加 `ProtectSystem=strict`、`NoNewPrivileges`、`UMask=0077`，只能寫 `~/ledger/data`。
- 部署步驟見 [`../README.md`](../README.md)。

### 環境變數（`/etc/ledger/ledger.env`，600；只列名稱）

`DATABASE_URL`、`PUBLIC_BASE_URL`、`ROOT_PATH`、`TZ`、`INVOICE_MCP_TOKEN`、`INVOICE_MCP_TOKEN_EXPIRES_ON`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_USER_ID`、`LEDGER_PASSWORD_HASH`（單引號包住）、`LEDGER_SESSION_SECRET`、`LEDGER_COOKIE_SECURE`、`LEDGER_BACKUP_DIR`、`LEDGER_BACKUP_KEEP_DAYS`。
密鑰用 `ledger configure` 以不回顯的提示寫入；不進 repo、log、畫面或錯誤訊息。
發票存摺 MCP 金鑰另可在設定頁「更換金鑰」更新（需再輸入登入密碼，先連線測試才儲存），寫到 `data/secrets/invoice_mcp.env`（700/600），優先於 EnvironmentFile；`ledger configure` 會兩邊一起寫。

## 3. 目錄結構與模組職責

```
ledger/
  config.py      環境變數 → Settings（每次讀取，不凍結）
  db.py          engine 快取、SQLite pragma、session_scope（成功 commit／失敗 rollback）
  models.py      資料表（§4）；migrations/ 為 Alembic（render_as_batch）
  timeutil.py    台北時區、期別、月份範圍
  money.py       Decimal → 分、格式化
  mcp_client.py  MCP 連線（Bearer）、401/403 由 httpx2 hook 判斷、逐頁讀完一期並核對 total_count
  sync.py        同步規則（§5.1）、sync_runs、失敗連續 3 次的維運警示
  classify.py    規則分類：統編 → 店名 → 品項 → 賣方分類對應 → 待分類，每筆留理由
  stats.py       所有讀取查詢（Dashboard、月報、分析共用，數字一致）
  report.py      月報 payload／Flex／文字、冪等與重試
  alerts.py      LINE 推播與維運警示（同一事件 24 小時一次）
  recurring.py   固定支出產生（目前隱藏）
  backup.py      sqlite backup API、integrity_check、保留 30 天
  export.py      CSV／JSON
  legacy.py      舊 invoice-bot 匯入（已完成，可重跑但不重複）
  envfile.py     安全改寫 EnvironmentFile
  cli.py         `ledger` 指令
  web/app.py     路由；security.py 登入、CSRF、限速；templates/、static/
scripts/         dev_seed.py（假資料）、line_rich_menu.py（列出／刪除 Rich Menu）
deploy/          systemd unit、Caddy 片段、env 範本
tests/           pytest（77 項），fakes.py 模擬真實 MCP 回應形狀
```

## 4. 資料模型

```mermaid
erDiagram
  invoices ||--o{ invoice_items : has
  invoices ||--o| transactions : "產生一筆"
  categories ||--o{ transactions : ""
  payment_methods ||--o{ transactions : ""
  recurring_expenses ||--o{ transactions : "（隱藏中）"
  categories ||--o{ category_rules : ""
  categories ||--o{ seller_category_map : ""
  transactions ||--o{ legacy_imports : "匯入／對應"
  invoices {
    int id PK
    str period
    str invoice_number
    int amount_cents
    str original_amount
    str currency
    str seller_tax_id
    str seller_name
    str seller_category
    int winning_amount_cents
    text raw_json
    str content_hash
    bool duplicate_suspect
    int missing_since
  }
  transactions {
    int id PK
    str type "expense|refund"
    int amount_cents
    str local_date
    int category_id
    int payment_method_id
    str source "invoice|manual|recurring|legacy"
    str status "active|draft|excluded|deleted"
    str category_source
    str category_reason
    bool amount_edited
    str review_flag
  }
  sync_runs {
    int id PK
    str period
    str mode
    str status
    int fetched_count
    int duplicate_count
    int inserted_count
    int missing_count
    text error_summary
  }
  monthly_reports {
    int id PK
    str month UK
    int sent_at
    int attempt_count
    int last_attempt_at
    text last_error
  }
  legacy_imports {
    int id PK
    int legacy_id UK
    str result "imported|deduped|uncertain"
    int transaction_id
    int matched_transaction_id
    str reason
  }
```

另有 `budgets`（目前清空）、`category_rules`、`seller_category_map`、`alert_log`。

- `invoices` 是 MCP 原始快照（唯讀）；`transactions` 是可編輯的帳目。統計只算 `status='active'`，退款為負。
- `(period, invoice_number)` 有索引但**刻意不設 UNIQUE**：號碼可能跨年重複或重開（§4.1）。

## 5. 主要流程

### 5.1 發票同步（`sync.run_sync`）

1. 每期逐頁讀完，筆數必須等於 `paging.total_count`，否則該期標為 `partial`，不做「消失」判定。
2. 同一次回傳的完全重複（只差伺服器 id）合併為一筆，計入 `duplicate_count`。實測 11512 期 203 筆中有 49 筆。
3. 同期＋同號：店家與時間都相同 → 更新快照；不同 → 新增並標 `duplicate_suspect`。
4. 新發票產生交易，金額取 `local_price`，並自動分類；使用者改過的金額不被覆蓋，只標 `amount_changed`。
5. 完整同步後仍沒出現的發票標 `missing_since`，不刪除。
6. 金鑰失效（HTTP 401/403）：每期記 `auth_failed`、畫面紅色橫幅、LINE 警示一次，舊資料照常顯示。

### 5.2 月報（`report.run_monthly_report`）

timer 每小時呼叫一次，由程式決定要不要發：

1. 3 日前不發；該月 `sent_at` 有值就永不再發。
2. 自動嘗試最多 3 次，間隔 1 小時、3 小時；第 3 次失敗發一則維運警示。
3. 發送前先同步：同步不成功就不發，算一次失敗，避免發出不完整的統計。
4. payload 用 `stats` 的查詢組成，數字與 Dashboard 相同。
5. LINE retry key 由月份固定推導（uuid5），逾時重送也不會收到兩則；LINE 回 409 視為已送達。
6. Flex 被拒（HTTP 400）時改送文字版。
7. 自動 3 次都失敗後，可用 `ledger monthly-report --month YYYY-MM` 手動補發。

### 5.3 分類

優先序：統編規則 → 店名關鍵字 → 品項關鍵字（取金額占比最高）→ MCP 賣方分類對應表（`unknown` 不對應）→ 待分類。手動分類不會被同步覆蓋。

### 5.4 舊帳匯入（2026-12-19 完成，一次性）

1. 先把舊資料庫複製成唯讀快照，原檔不寫；每筆舊帳都在 `legacy_imports` 留下結果與原因。
2. 實際結果：88 筆中 68 筆匯入、20 筆依 HOHO 決定視為重複（沒有發票號碼，但同日同金額有發票）。
3. 舊預算只在第一次匯入時帶入，後已刪除。
4. 舊資料庫最終封存在 `data/backups/legacy-archive/`。

## 6. 外部整合

| 服務 | 用途 | 認證 | 失敗處理 |
|---|---|---|---|
| 發票存摺 MCP | `get_current_period`、`list_invoices`（唯讀） | Bearer 金鑰，180 天到期 | 401/403 → `auth_failed`，橫幅＋警示；到期前 3 天警示 |
| LINE Messaging API | Push（月報、維運警示） | Channel access token | 記錄在 `monthly_reports`／`alert_log`；官方帳號沿用「記帳機器人」，不使用 webhook 和 Rich Menu |
| Cloudflare Tunnel | 對外入口 | Tunnel token（主機） | — |

## 7. 測試與維運

- `uv run pytest`（77 項）、`ruff check`、`alembic check`。
- 可正常降級、再升級的 migration。
- 開發用 `scripts/dev_seed.py` 產生假資料，路徑必須含 `dev` 才會執行。
- 日常檢查：設定頁可看同步紀錄、月報紀錄、備份時間；`journalctl -u ledger-sync -u ledger-daily -u ledger-report`。
- 換金鑰：在主機執行 `ledger configure` 後重啟服務。
- 還原：把 `data/backups/ledger-*.db` 複製回 `data/ledger.db`（先停服務），還原前可先用 `ledger backup --verify FILE` 檢查。

## 8. 已知限制與未確認事項

- 1–4 月沒有發票：發票存摺 App 本身也沒有這段資料，原因不明，新系統拿不到。
- `winning_status` 目前全部是 `unchecked`，中獎區塊尚未實際出現過。
- 少數 USD 發票的 `price` 等於 `local_price`，換算是否正確未確認。
- 登入限速計數存在記憶體，重啟後歸零。
- 備份只在主機本機，不做異地備份。
- 第一次自動月報在 2027-01-03；在那之前，自動排程與 LINE 實際推播只有測試月報與自動測試驗證過。

## 9. 退役紀錄（Phase 3，2026-12-19）

| 項目 | 狀態 |
|---|---|
| 舊 Bot webhook | HOHO 已在 LINE Developers 關閉 |
| 舊 Rich Menu「記帳選單」 | 已用 API 刪除（`scripts/line_rich_menu.py --delete`） |
| `invoice-bot.service` | 已停用並取消開機啟動，程式與 `~/invoice-bot` 目錄保留 |
| Caddy `/invoice-bot/*` 兩條路由 | 已移除，備份在 `/etc/caddy/Caddyfile.bak-before-invoicebot-retire-20261219` |
| 舊資料庫 | 原地保留，另封存在 `data/backups/legacy-archive/invoice_bot-final-20261219.db` |
| 提前退役 | 未等完整月報週期，HOHO 決定（規格 §13） |

需要復原舊 Bot 時：`sudo systemctl enable --now invoice-bot`，還原 Caddy 備份後 `reload`，在 LINE Developers 重新開啟 webhook，並在舊 repo 執行 `scripts/setup_rich_menu.py`。
