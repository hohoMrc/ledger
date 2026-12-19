# invoice-bot 目前架構說明

> 版本基準：`main` @ `5079e1b`（2026-12-19）。這份文件描述**現況**，給重新設計時當作輸入。

## 1. 概覽

invoice-bot 是**單一使用者**的個人記帳 LINE Bot。使用者在 LINE 對話框輸入固定格式的文字，或傳電子發票照片；Bot 把資料寫入 SQLite，再回一段文字。

- **介面**：只有 LINE 聊天室和 Rich Menu，沒有網頁前端（唯一例外是 CSV 下載連結）。
- **使用者**：只有擁有者一人，用環境變數 `ALLOWED_LINE_USER_ID` 當白名單，其他人的訊息一律靜默忽略。
- **規模**：應用程式約 1,180 行 Python（`app/` 8 個模組），測試約 1,060 行（8 個測試檔）。

### 功能清單

| 指令 | 功能 |
|---|---|
| `120 吃飯 國泰 全家 午餐` | 新增一筆：`金額 分類 付款方式 [地點] [原因]`，付款方式必填 |
| `... @8/25`、`@2026-08-25`、`@昨天` | 任何一句加上 `@日期` → 補記過去日期 |
| 傳發票照片 | 解析 QR → 建草稿 → 回覆 `分類 付款方式 [地點] [原因]` 補完 |
| `統計` | 本月總額、分類小計、付款方式小計、跟上個月比較 |
| `紀錄` / `記錄` | 最近 10 筆 |
| `紀錄 吃飯` | 該分類本月明細 |
| `刪除` | 撤銷最後一筆 |
| `改 金額 150`、`改 時間 8/25` | 修改最後一筆的某個欄位 |
| `預算 20000`、`預算 吃飯 5000`、`預算`、`預算 吃飯 取消` | 設定／查看／清除月預算；新增一筆超支時會主動提醒 |
| `匯出` | 產生 10 分鐘內有效的 CSV 下載連結 |
| `說明` / `help` | 指令列表 |

固定選項（寫死在 `app/constants.py`）：

- 分類：吃飯、交通、娛樂、購物、醫療、居家、其他
- 付款方式：現金、國泰、富邦、台新、永豐

## 2. 技術棧與部署

| 層 | 技術 |
|---|---|
| 語言 | Python 3（使用 `from __future__ import annotations`、`X \| None` 型別） |
| Web 框架 | FastAPI + uvicorn（單一 process） |
| LINE | `line-bot-sdk` v3（`WebhookParser`、`MessagingApi`、`MessagingApiBlob`） |
| 資料庫 | SQLite（標準函式庫 `sqlite3`，無 ORM、無 migration 工具） |
| QR 解碼 | `pyzbar`（需要系統 `libzbar`）+ `Pillow` |
| 設定 | `python-dotenv` 讀 `.env` |
| 測試 | pytest |

### 部署拓撲

```mermaid
flowchart LR
    User[LINE App<br/>擁有者] -->|訊息 / 照片| LINE[LINE Platform]
    LINE -->|POST /invoice-bot/webhook<br/>X-Line-Signature| Caddy
    subgraph EC2["EC2 主機（與 stock-app 共用）"]
        Caddy[Caddy<br/>hoho-stock.duckdns.org<br/>HTTPS]
        Caddy -->|handle_path /invoice-bot/*<br/>去掉前綴| Bot[invoice-bot<br/>uvicorn :8001<br/>systemd]
        Caddy -->|其他路徑| Stock[stock-app<br/>:8000]
        Bot --> DB[(SQLite<br/>DB_PATH)]
    end
    Bot -->|Reply API / 取圖片內容| LINE
    User -->|開 CSV 連結| Caddy
```

- systemd unit：`deploy/invoice-bot.service`，`Restart=always`，`--host 0.0.0.0 --port 8001`。
- Caddy 設定片段：`deploy/Caddyfile.snippet`，用 `handle_path` 去掉 `/invoice-bot` 前綴，所以 app 只看得到 `/webhook`、`/health`、`/export/...`。
- 更新方式：SSH 進主機 `git pull` 後 `systemctl restart invoice-bot`，沒有 CI/CD。
- 工作目錄有一個未 commit 的修改：service 檔的執行使用者和路徑從 `ubuntu` 改成另一個帳號，代表部署目標可能換過主機或帳號。

### 環境變數

| 變數 | 用途 |
|---|---|
| `LINE_CHANNEL_SECRET` | 驗證 webhook 簽章 |
| `LINE_CHANNEL_ACCESS_TOKEN` | 呼叫 Reply API、下載圖片 |
| `ALLOWED_LINE_USER_ID` | 唯一允許的使用者；空值時**所有人**都被忽略 |
| `DB_PATH` | SQLite 檔案路徑（預設 `invoice_bot.db`） |
| `PUBLIC_BASE_URL` | 組 CSV 下載網址用；沒設時 `匯出` 會回錯誤訊息 |

## 3. 目錄結構與模組職責

```
invoice-bot/
├── app/
│   ├── main.py          FastAPI 進入點：/health、/webhook、/export/{token}.csv；白名單過濾；事件分派
│   ├── commands.py      指令解析與商業邏輯（519 行，系統核心）：文字路由、日期解析、草稿補完、統計、預算
│   ├── db.py            SQLite 存取層：建表、簡易 migration、所有 SQL
│   ├── qr_parser.py     台灣電子發票 QR 字串解析（左 QR 表頭、右 QR 品項）
│   ├── qr_decode.py     圖片 → QR 字串（pyzbar，延遲 import）
│   ├── line_client.py   LINE SDK 包裝：簽章 parser、reply_text、get_image_content
│   ├── export.py        CSV 產生 + 記憶體內一次性下載 token（TTL 600 秒）
│   └── constants.py     分類、付款方式清單
├── scripts/
│   ├── setup_rich_menu.py       一次性：建立 Rich Menu 並設為預設
│   └── make_rich_menu_image.py  產生 Rich Menu 圖片
├── deploy/                       systemd unit、Caddy 設定片段
├── tests/                        pytest；fixtures/qrHarness.md 是真實發票 QR 樣本
└── rich_menu.png
```

### 模組相依

```mermaid
flowchart TD
    main[main.py] --> line_client[line_client.py]
    main --> commands[commands.py]
    main --> qr_decode[qr_decode.py]
    main --> export[export.py]
    main --> db[db.py]
    commands --> db
    commands --> export
    commands --> qr_parser[qr_parser.py]
    commands --> constants[constants.py]
    export --> db
```

分層很薄：`main` 負責 HTTP 與 LINE 事件，`commands` 同時負責**解析指令、驗證、商業規則、組回覆文字**，`db` 是函式式的資料存取（每個函式自己開關連線）。沒有 service / repository / domain model 的區分，資料以 `sqlite3.Row` 在各層間傳遞。

## 4. 資料模型（SQLite）

```mermaid
erDiagram
    expenses {
        INTEGER id PK
        INTEGER amount "宣告 INTEGER，實際寫入 Python float"
        TEXT category
        TEXT where_text
        TEXT why_text
        INTEGER timestamp "消費時間 epoch 秒"
        INTEGER created_at "建立時間 epoch 秒"
        TEXT source "manual | qr"
        TEXT invoice_number "partial UNIQUE (非 NULL 時)"
        TEXT seller_tax_id
        TEXT payment_method "後來新增，舊資料可能 NULL"
    }
    pending_scans {
        TEXT line_user_id PK "每人最多一張草稿"
        INTEGER amount
        INTEGER timestamp
        TEXT invoice_number
        TEXT seller_tax_id
        INTEGER created_at
    }
    budgets {
        TEXT scope PK "overall 或分類名稱"
        INTEGER monthly_limit
    }
```

索引：`category`、`payment_method`、`timestamp`，以及 `invoice_number` 的 partial unique index（防止同一張發票重複記帳）。

重點：

- `expenses` **沒有 user_id**，整個 DB 預設只屬於一個人；只有 `pending_scans` 用 `line_user_id` 當 key。
- 分類、付款方式只是 TEXT，合法值由程式中的常數檢查，DB 沒有外鍵或 CHECK。
- Schema 變更靠 `init_db()` 裡的 `CREATE TABLE IF NOT EXISTS` + 手寫 `PRAGMA table_info` 判斷補欄位。
- 時間都存 epoch 秒；「月份」邊界由 `time.mktime` 依**主機本地時區**計算。

## 5. 主要流程

### 5.1 Webhook 處理

```mermaid
sequenceDiagram
    participant L as LINE Platform
    participant M as main.webhook
    participant C as commands
    participant D as SQLite
    L->>M: POST /webhook (body + X-Line-Signature)
    M->>M: parser.parse 驗簽
    alt 簽章錯誤
        M-->>L: 400
    end
    loop 每個 event（同步、依序）
        M->>M: 非 MessageEvent → 略過
        M->>M: user_id ≠ ALLOWED_LINE_USER_ID → 略過
        M->>C: handle_text_message / handle_qr_scan
        C->>D: 讀寫
        C-->>M: 回覆文字
        M->>L: Reply API (reply_token)
    end
    M-->>L: 一律 200（單一 event 失敗只記 log）
```

設計決策：任何解析或處理錯誤都回 200，避免 LINE 重送整批 event 造成重複處理。代價是失敗的 event 會被丟掉，只留 log。

### 5.2 文字指令路由（`commands.handle_text_message`）

依序比對，先中先贏：

1. 空字串 / `說明` / `help` → 說明
2. 完全相等的保留字：`統計`、`紀錄`/`記錄`、`刪除`、`匯出`、`預算`
3. 全形空白轉半形後切 token，抽出 `@日期`（可出現在任意位置，最多一個）
4. 首 token 為 `預算` → 設定／清除預算
5. 首 token 為 `改` → 修改最後一筆
6. `紀錄 <分類>` → 分類明細
7. 首 token 是**分類名稱** → 若有草稿就補完草稿，否則提示格式
8. 其餘 → 當作 `金額 分類 付款方式 [地點] [原因]` 新增

### 5.3 發票 QR 掃描（兩段式草稿）

```mermaid
stateDiagram-v2
    [*] --> 收到照片
    收到照片 --> 解碼QR: LINE 下載圖片 → pyzbar
    解碼QR --> 失敗回覆: 沒有 QR / 非電子發票 / 抓不到金額
    解碼QR --> 已記錄過: invoice_number 已存在
    解碼QR --> 草稿: upsert pending_scans（覆蓋舊草稿）
    草稿 --> 已入帳: 使用者回「分類 付款方式 [地點] [原因]」\n再檢查一次發票重複 → INSERT expenses → 刪草稿
    已入帳 --> 超支提醒: 依發票所屬月份檢查預算
```

- 左 QR：固定長度表頭（發票號碼 10 + 民國日期 7 + 隨機碼 4 + 兩段 hex 金額 + 買方／賣方統編），之後是品項。
- 右 QR：補充品項，由 `merge_right_qr_items` 合併。
- **金額由品項加總推算**，刻意不用表頭的 hex 金額欄位（在唯一一張實測樣本上解不出正確總額）。
- `qr_parser.py` 是從另一個 TypeScript 專案（invoice-app）移植，註解要求兩邊行為保持一致。

### 5.4 預算提醒

每次新增（手動或發票）後，依**該筆消費所屬月份**重算整體與該分類花費；若 ≥ 預算就在回覆後附加警告。沒有排程推播，只在記帳當下提醒。

### 5.5 CSV 匯出

LINE 不能直接傳任意檔案，所以 `匯出` 產生 `secrets.token_urlsafe(16)` 的 capability token，存在**程序記憶體**的 dict，TTL 600 秒；使用者打開 `PUBLIC_BASE_URL/export/{token}.csv` 下載全部資料（含 UTF-8 BOM 讓 Excel 正確顯示中文）。Token 在 TTL 內可重複使用，不是真正一次性。

## 6. 外部整合

| 整合 | 用途 | 位置 |
|---|---|---|
| LINE Messaging API — Webhook | 接收訊息，HMAC 簽章驗證 | `main.py`、`line_client.parser` |
| LINE Messaging API — Reply | 每個 event 回一則純文字 | `line_client.reply_text` |
| LINE Messaging API — Blob | 下載使用者傳的照片 | `line_client.get_image_content` |
| LINE Rich Menu | 統計／紀錄／刪除／說明快捷按鈕，一次性腳本設定 | `scripts/setup_rich_menu.py` |
| 電子發票 QR | 只做本地解析，**沒有**呼叫財政部電子發票 API | `qr_parser.py` |

回覆只用純文字 `TextMessage`，沒有 Flex Message、Quick Reply 或 Postback。

## 7. 測試、設定與維運

- 測試：`./venv/bin/pytest tests/ -q`；涵蓋指令解析、DB、補記日期、修改、預算、匯出、QR 字串解析、webhook（簽章、非擁有者、格式錯誤不回 500）。
- 本機沒有 `libzbar` 時，`decode_qr_codes()` 無法實測；`qr_decode.py` 延遲 import pyzbar，讓其他模組仍可測試。
- Log：`logging.basicConfig(level=INFO)`，輸出到 systemd journal。
- 健康檢查：`GET /health`。
- 沒有備份機制、沒有監控告警、沒有 CI。

## 8. 目前限制與重新設計時的觀察點

以下是讀程式碼時觀察到的事實與風險，供重新設計參考；標「推論」的項目尚未在正式環境驗證。

### 資料正確性

1. **金額型別不一致**：`amount` 宣告 `INTEGER`，但程式用 `float()` 解析後直接寫入；SQLite 會把 `120.5` 存成 REAL。預算 `monthly_limit` 同樣問題。建議統一用整數（元）或明確定義小數規則。
2. **「最後一筆」定義不一致**：`刪除`、`改` 以 `id DESC` 找最後一筆（最後輸入的），`紀錄` 以 `timestamp DESC` 排序（消費日期）。補記過去日期後，使用者看到的「最後一筆」和實際被刪改的那筆可能不同。
3. **時區依賴主機**（推論）：月份邊界、`@昨天`、顯示日期都用 `time.localtime`／`mktime`，service 沒有設定 `TZ`。若 EC2 是 UTC，台灣時間凌晨 0–8 點的消費會被算到前一天，月初／月底統計會偏移。
4. 發票重複檢查是「先查再寫」，靠 unique index 兜底；若真的撞到 index，`add_expense` 會拋例外，使用者只會收到沒有回覆（錯誤被 webhook 吞掉）。

### 架構

5. **`commands.py` 責任過重**：解析、驗證、商業規則、文字格式化混在 519 行裡，新增指令要改長串 if 路由。
6. **單一使用者寫死**：`expenses`、`budgets` 沒有 user 維度；要支援家人或多人共用帳本需改 schema。
7. **分類／付款方式寫死在程式**：新增信用卡或分類需要改 code 並重新部署。
8. **匯出 token 存在記憶體**：重啟就失效，也無法多 worker 部署。
9. **草稿每人只有一張且不會過期**：連拍兩張發票時，第一張草稿會被靜默覆蓋。
10. Webhook 同步處理，下載圖片 + 解碼都在 request 內；目前量小沒問題，但 LINE 對 webhook 回應時間有要求。
11. 沒有 migration 工具，schema 演進靠 `init_db()` 手寫判斷。

### 產品／體驗

12. 只能輸入固定格式文字，錯一個字就要重打；沒有 Quick Reply 按鈕選分類或付款方式。
13. 只能修改／刪除**最後一筆**，更早的紀錄無法編輯。
14. 沒有收入、轉帳、分期等概念，只有支出。
15. 統計只看「本月 vs 上月」，沒有任意區間或圖表。

## 9. 不在範圍內

- 財政部電子發票載具 API 自動同步
- 網頁或 App 介面（除了 CSV 下載）
- 多幣別
