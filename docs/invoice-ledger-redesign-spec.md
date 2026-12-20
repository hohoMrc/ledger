# 發票記帳系統重做規格

> 給 Claude Code 實作。輸入文件：現況 `docs/legacy/invoice-bot-ARCHITECTURE.md`（invoice-bot，main @ 5079e1b）。
> 決策日期：2026-12-19。產品與版面由 Karina 設計，HOHO 已授權整個重做。
> 2026-12-19 Phase 0 完成，實測結果與決定已併入本規格（見 §4.0、§13）。

## 0. 一句話結論

把舊的「LINE 手動輸入記帳 Bot」打掉，改成「發票存摺 MCP 自動同步 + 網頁帳本 + 每月 LINE 統計推播」。

- **主要資料來源**：發票存摺 MCP（唯讀），自動抓已歸戶電子發票。
- **主要介面**：深色網頁 Dashboard，桌機與手機都能用。
- **LINE 的新角色**：只負責推播，不再接受記帳指令、不再收發票照片。每月發一次上月統計；另外只允許金鑰即將到期、同步連續失敗這兩種維運警示。
- **手動補登**：現金、房租、轉帳、未存載具、家人代付等發票抓不到的支出，在網頁快速補登。
- **部署**：沿用現有 EC2 與 Caddy，新服務獨立 port 與 systemd unit；舊 invoice-bot 平行運行到切換完成，不直接覆蓋。

## 1. 工作原則（Claude Code 必讀）

1. **先探索、再動手**：先讀現有 repo 與 `ARCHITECTURE.md`，回報你打算重用什麼、丟棄什麼，再開始寫新系統。不要在舊 `commands.py` 上繼續堆功能。
2. **新系統是新 repo／新服務**：獨立 repo `ledger`（HOHO 2026-12-19 決定），舊 `invoice-bot` 保持可運行，直到 Phase 3 切換。
3. **不碰任何密鑰值**：規格與程式碼只寫環境變數名稱。發票 MCP 金鑰、LINE token、登入密碼雜湊一律由 HOHO 在主機上設定；不要要求他把金鑰貼進對話、commit 或 log。
4. **金額不用 float**：所有金額存整數「分」（`amount_cents`），顯示時才格式化。舊系統 float 寫入 INTEGER 欄位的問題不要重演。
5. **時區固定 Asia/Taipei**：資料庫存 UTC 時間戳；所有「今天／本月／月份邊界」一律用 `Asia/Taipei` 計算，不依賴主機本地時區。
6. **原始資料與帳目分離**：MCP 抓回的發票是唯讀快照；使用者可編輯的是由發票產生的交易。重新同步不得覆蓋使用者改過的分類、金額、備註。
7. **失敗要誠實呈現**：同步失敗、資料不完整、金鑰過期都要在畫面與 log 明確標示，不得把「抓不到」顯示成 0 元或「本月無支出」。
8. **分階段交付**：一次只做一個 Phase（見 §10），完成後依驗收清單自測並回報，不要一次全做完才回報。

## 2. 產品範圍

### 2.1 做什麼（MVP）

- 發票 MCP 同步：目前期別＋上一期別，每日自動同步；可手動同步；可回補指定期別（預設回補今年 6 期）。
- 交易清單：搜尋、篩選（月份／分類／付款方式／來源）、編輯、刪除（軟刪除）、批次改分類。
- 待分類收件匣：自動分類沒把握的發票集中處理，修正後可一鍵存成規則。
- 手動快速補登：一筆支出 10 秒內完成（金額 → 分類 → 付款方式 → 日期／備註）。
- 固定支出：房租、訂閱等每月自動產生交易（可設定自動入帳或先產生待確認草稿）。
- 預算：整體月預算＋分類月預算，Dashboard 顯示進度；超支在畫面標示，不另外推播。
- 統計分析：分類占比、近 6 個月趨勢、店家排行、付款方式分布、發票覆蓋率。
- 每月 LINE 統計推播（Flex Message），含上月總額、與前月比較、分類 Top 5、預算達成、待分類筆數、中獎資訊。
- 舊資料匯入：舊 SQLite 的 `expenses` 與 `budgets` 一次性匯入並去重。
- 匯出：CSV（UTF-8 BOM）與 JSON 全量匯出；每日自動備份 SQLite。

### 2.2 不做什麼（明確排除，避免範圍膨脹）

- 不做 LINE 文字記帳、QR 照片解析、Rich Menu 指令（舊功能全部退役）。
- 不做收入、轉帳、資產負債表；這是「支出帳本」，退款以負數支出或排除處理，中獎金額只顯示不沖銷支出。
- 不做多人共用帳本；單一使用者，但 schema 預留 `owner` 欄位概念即可，不要先做權限系統。
- 不接銀行／信用卡 API；付款方式只靠手動標記與規則推測，推測不出來就顯示「未標記」，不要編造。
- 不用 LLM 自動分類；分類用可解釋的規則，理由要能顯示給使用者看。

## 3. 系統架構

```mermaid
flowchart LR
    MCP[發票存摺 MCP<br/>streamable HTTP] -->|Bearer 金鑰 唯讀| Sync[同步 CLI<br/>systemd timer 每日]
    Sync --> DB[(SQLite WAL)]
    Web[FastAPI + Jinja2/HTMX<br/>Dashboard] --> DB
    Report[月報 CLI<br/>systemd timer 每月 3 日] --> DB
    Report -->|Push API Flex| LINE[LINE 官方帳號]
    Caddy[Caddy HTTPS] --> Web
    User[HOHO 瀏覽器] --> Caddy
```

### 3.1 技術選型（定案，不要再換）

| 層 | 選擇 | 理由 |
|---|---|---|
| 語言／框架 | Python 3.12 + FastAPI | 沿用既有技能與部署經驗 |
| 資料庫 | SQLite（WAL mode）+ SQLAlchemy 2 + Alembic | 單人規模足夠；migration 用工具，不再手寫 PRAGMA 補欄位 |
| 前端 | Jinja2 server-render + HTMX + 原生 CSS | 無 Node build、好維護；圖表用 server 產生 SVG／CSS bar，不載外部 CDN |
| 排程 | systemd timer（同步、月報、備份各一） | 程序重啟不遺失排程；不用 in-process scheduler |
| LINE | 既有官方帳號 + `line-bot-sdk` v3 Push API | 只推播，不收 webhook |
| MCP client | 官方 Python MCP SDK（Phase 0 實測 `mcp 2.4.0`）的 `streamable_http_client`，以 `create_mcp_http_client(headers={"Authorization": ...})` 帶 Bearer | 不手刻 JSON-RPC；已驗證可用，見 §4.0 |

### 3.2 部署

- 同一台 EC2，新 systemd service（例如 `ledger.service`，port 8002），Caddy 新增路徑或子網域反向代理；若用路徑前綴（`/ledger/*`），必須正確處理 `root_path` 並實測所有連結、表單與 HTMX 請求，不要重蹈相對路徑地雷。能用獨立子網域就優先用子網域。
- 舊 invoice-bot（:8001）與 stock-app（:8000）不受影響；切換前三者平行。
- 環境變數放 systemd `EnvironmentFile`（權限 600），不進 repo：
  - `INVOICE_MCP_TOKEN`、`INVOICE_MCP_TOKEN_EXPIRES_ON`（到期日，畫面提醒用）
  - `LINE_CHANNEL_ACCESS_TOKEN`、`LINE_USER_ID`
  - `LEDGER_PASSWORD_HASH`（Argon2）、`LEDGER_SESSION_SECRET`
  - `DATABASE_URL`、`PUBLIC_BASE_URL`、`TZ=Asia/Taipei`

## 4. 發票 MCP 整合

官方文件：https://github.com/mdata-group/invoice-mcp

已知事實（2026-12-19 查證）：

- 只有兩個唯讀工具：`get_current_invoice_period`（回傳目前期別）、`list_invoices(period, page?)`（回傳某期發票清單，含發票號碼、開立時間、金額、幣別、賣方統編／店名／分類、品項名稱／數量／單價／小計、中獎狀態與金額，及 `paging`）。
- 期別為 5 碼民國年＋偶數月（例：`11512` = 2026 年 11–12 月）；奇數月會被拒絕。
- 金鑰在發票存摺 App「個人設定 › 隱私與通知 › 我的金鑰」建立，唯讀、效期 30／90／180 天、最多 5 把、可隨時刪除；連線為 streamable HTTP，帶 `Authorization: Bearer <金鑰>` header，endpoint 為 `https://mdata-mcp.invos.com.tw/invoice/mcp`。

### 4.0 Phase 0 實測事實（2026-12-19，期別 11512、11510）

- 伺服器 `invoice-mcp` version `2025-11-25`；`list_invoices` 每頁最多 150 筆，`paging` 含 `current_page`、`page_size`、`total_count`、`total_pages`；最上層另有 `is_refreshable`。資料在 `structuredContent`。
- **同一張發票會重複回傳**：11512 期回傳 203 筆，只有 154 個不同發票號碼，App 顯示 154 張。重複的兩筆僅伺服器 `id` 不同，其他欄位完全一致。翻頁筆數仍等於 `total_count`。
- **401 被 SDK 吞掉**：SDK 把 HTTP 401 轉成 JSON-RPC `-32603 "Server returned an error response"`，不含狀態碼。必須在 httpx2 client 掛 response event hook 記錄原始狀態碼才能判斷金鑰失效。未觀察到 403。
- 奇數期別回 `is_error`，內容「輸入資料有誤 (code=INVALID_INPUT)」。
- 金額都是字串：`price`、`local_price` 為整數字串；品項 `quantity`、`unit_price`、`total_price` 為 4 位小數字串。
- 有外幣（USD，約 2.5%，載具類型 `5G0001`）；多數 `local_price` > `price`，推論 `local_price` 為台幣換算值，少數兩者相等，原因未確認。
- 品項加總 ≠ 發票金額約 3.5%；負數品項（折扣）常見；有金額為 0 的發票（每期約 2 張）。
- `winning_status` 實測全為 `unchecked`（含已開獎的 11510 期），中獎資料可能不會即時提供。
- `seller.category` 為英文代碼，實測值：`unknown`（過半）、`restaurant`、`home`、`grocery`、`transport`、`entertainment`。
- `invoice_datetime` 格式 `YYYY-MM-DD HH:MM:SS +0800`；`random_code`、`memo` 實測皆為空字串。

### 4.1 同步規則

1. 每次同步先呼叫 `get_current_invoice_period` 取得目前期別，不要自己用日期推算期別（民國年換算容易錯）。
2. 預設同步「目前期別＋上一期別」；回補模式可指定期別清單。
3. 每期必須翻完所有分頁，並核對實際取得筆數與 `paging.total_count` 一致；不一致或中途失敗，該期標記為「同步不完整」，不得把部分資料當完整結果呈現，也不得刪除既有資料。
4. 原始發票的比對鍵是「期別＋發票號碼」（字軌號碼只保證同年期別內不重複，跨期／跨年可能重號，不要只用發票號碼當唯一鍵），但資料庫不要對這組欄位下 UNIQUE：先以期別＋號碼找候選，賣方與開立時間相同才視為同一張並更新快照（金額、品項、中獎狀態有變時記錄 `last_seen_at` 與內容 hash）；若同年期別內出現相同字軌號碼但賣方或開立時間不同（重複開立），不要合併，兩筆都保留並標記 `duplicate_suspect` 待確認。
4a. Phase 0 實測 MCP 在同一次回傳中會把同一張發票重複給兩筆（僅伺服器 `id` 不同，見 §4.0）；依第 4 點這類完全相同的重複視為同一張，只保留一筆，重複筆數記入 `sync_runs`。內容 hash 不含伺服器 `id`。
5. 每張新發票產生一筆交易（`source=invoice`），金額為 0 的發票也照樣產生（HOHO 2026-12-19 決定）；已存在的發票只更新快照，不重複建交易。
5a. 交易金額取 `local_price`（台幣），以 `Decimal` 解析後轉 `amount_cents`，不經 float；`price`、`currency` 存在快照。品項加總只供參考，不用來決定金額。
6. 若發票在後續同步中消失（作廢／折讓等），只標記 `missing_since` 並在畫面提示，不自動刪交易，由使用者決定排除或保留。
7. 若快照金額與交易金額不一致且交易被使用者改過，標記「金額有異動」待確認，不靜默覆蓋。
8. 同步結果寫入 `sync_runs`（開始／結束時間、期別、抓取筆數、新增／更新筆數、成功／部分／失敗、錯誤摘要）。錯誤摘要不得包含金鑰。
9. 401／403 視為金鑰失效（狀態碼由 httpx2 response hook 取得，見 §4.0）：停止重試、畫面顯示「金鑰失效，請在 App 重新建立」，並觸發一次 LINE 維運警示（同一事件 24 小時內不重複發）。

### 4.2 排程

- 每日 08:00（Asia/Taipei）自動同步目前＋上一期；Dashboard 提供「立即同步」按鈕。
- 金鑰到期前 7 天起，Dashboard 顯示提醒橫幅；到期前 3 天若仍未更換，發一次 LINE 維運警示。

## 5. 資料模型

金額一律 `*_cents INTEGER`；時間一律 UTC epoch 秒（或 timestamptz），顯示轉 Asia/Taipei。

### 5.1 `invoices`（MCP 原始快照，唯讀）

`id`、`invoice_number`、`period`（與 `invoice_number` 建複合索引供比對，不要下 UNIQUE，理由見 §4.1 第 4 點）、`issued_at`、`amount_cents`、`currency`、`seller_tax_id`、`seller_name`、`seller_category`、`winning_status`、`winning_amount_cents`、`raw_json`、`content_hash`、`duplicate_suspect`（bool）、`first_seen_at`、`last_seen_at`、`missing_since`（nullable）

MCP 欄位對應（Phase 0 實測）：`invoice_number` ← `invoice_number`；`period` ← `term`；`issued_at` ← `invoice_datetime`（含 `+0800`，轉 UTC）；`amount_cents` ← `local_price`，另存 `original_amount`（字串，← `price`）；`currency` ← `currency`；`seller_tax_id`／`seller_name`／`seller_category` ← `seller.tax_id`／`seller.name`／`seller.category`；另存 `seller_parent_name` ← `seller.parent_name`、`carrier_type` ← `carrier.type`；`winning_status` ← `winning_status`；`winning_amount_cents` ← `winning_amount`（整數元 × 100）。伺服器 `id` 只存在 `raw_json`，不當鍵。

### 5.2 `invoice_items`

`id`、`invoice_id` FK、`name`、`quantity`（TEXT 保留小數字串）、`unit_price_cents`、`subtotal_cents`、`sort_order`
（MCP 品項 `quantity`／`unit_price`／`total_price` 為 4 位小數字串；以 Decimal 轉 cents 時四捨五入，原值保留在 `raw_json`。）
重新同步時整批替換該發票品項（快照性質），不影響交易。

### 5.3 `transactions`（帳目本體，可編輯）

`id`、`type`（`expense`／`refund`）、`amount_cents`（正數；refund 以 type 區分）、`occurred_at`、`local_date`（Asia/Taipei 日期，索引）、`category_id` FK nullable、`payment_method_id` FK nullable、`merchant_name`、`note`、`source`（`invoice`／`manual`／`recurring`／`legacy`）、`invoice_id` FK nullable UNIQUE、`category_source`（`rule`／`manual`／`seller_category`／`none`）、`category_reason`（人類可讀的分類理由）、`is_reviewed`、`status`（`active`／`excluded`／`deleted`）、`created_at`、`updated_at`

### 5.4 其他表

- `categories`：`id`、`name`、`icon`（文字代號）、`color`、`sort_order`、`is_active`
- `payment_methods`：`id`、`name`、`sort_order`、`is_active`（種子：現金、國泰、富邦、台新、永豐、未標記由 NULL 表示）
- `category_rules`：`id`、`match_type`（`seller_tax_id`／`merchant_keyword`／`item_keyword`）、`pattern`、`category_id`、`payment_method_id` nullable、`priority`、`hit_count`、`created_at`
- `budgets`：`id`、`scope`（`overall` 或 category_id）、`monthly_limit_cents`、`effective_from`（年月）
- `recurring_expenses`：`id`、`name`、`amount_cents`、`category_id`、`payment_method_id`、`day_of_month`、`auto_post`（bool）、`is_active`、`last_generated_month`
- `sync_runs`：見 §4.1 第 8 點
- `monthly_reports`：`id`、`month`（YYYY-MM，UNIQUE）、`payload_json`、`sent_at` nullable、`line_message_id`、`attempt_count`、`last_error`

### 5.5 分類種子（定案，可在設定頁增刪改）

餐飲、交通、購物、居家、醫療健康、娛樂、育兒、訂閱服務、保險稅費、其他。
舊分類對應：吃飯→餐飲、交通→交通、娛樂→娛樂、購物→購物、醫療→醫療健康、居家→居家、其他→其他。

## 6. 自動分類

優先序（由高到低），命中即停，並把理由寫入 `category_reason`：

1. 使用者手動指定（永遠不被規則覆蓋）。
2. `seller_tax_id` 完全比對規則。
3. 店名關鍵字規則。
4. 品項關鍵字規則（任一品項命中；多個分類命中時取金額占比最高者，理由註明）。
5. MCP 回傳的賣方分類映射（維護一張映射表；映射不到就跳過）。
6. 以上皆無 → `category_id = NULL`，進待分類收件匣。

使用者在收件匣或交易頁改分類時，詢問「要記住這家店嗎？」——同意則建立 `seller_tax_id` 規則（無統編時用店名關鍵字），並可選擇套用到既有未分類交易。規則命中時可同時帶入付款方式（若規則有設定），但不得覆蓋使用者已標記的付款方式。

## 7. 畫面設計

深色主題（沿用 HOHO 偏好，不要淺底白卡）：

- 背景 `#0F1115`、卡片 `#171A21`、邊框 `#262B36`、主文字 `#E8EAF0`、次文字 `#9AA3B2`
- 強調色琥珀金 `#E8B34B`；支出數字白色，超支／警示 `#F26D6D`，正常／達成 `#4CC38A`
- 圓角 14px、卡片內距 16–20px、數字用 tabular-nums
- 手機（390px）單欄＋底部導覽；桌機左側欄導覽＋主欄最大寬 1100px

### 7.1 頁面清單

1. **總覽 Dashboard**（首頁）
   - 頂部：月份切換（預設本月）、同步狀態列（上次同步時間、結果、金鑰到期提醒）、待分類筆數入口。
   - 第一層：本月總支出大字、與上月比較（金額＋百分比）、日均支出、預算進度條（已用／上限／剩餘）。
   - 第二層：分類占比（橫向 bar＋金額＋百分比）、近 6 個月趨勢（SVG 柱狀，本月高亮）。
   - 第三層：店家 Top 5、最近 10 筆交易、中獎發票（本期有中獎才顯示）。
   - 快速補登按鈕固定可見（手機右下浮動按鈕、桌機頂部按鈕）。
2. **交易清單**：月份／分類／付款方式／來源篩選＋關鍵字搜尋；每列顯示日期、店家、分類、付款方式、金額、來源標記（發票／手動／固定）；點列開編輯抽屜（改分類、付款方式、金額、日期、備註、排除、刪除）；發票來源可展開看品項明細與發票號碼；支援勾選批次改分類。
3. **待分類**：只列 `category_id IS NULL` 的交易，逐筆快速選分類（chips），可勾「記住這家店」；處理完顯示完成狀態。
4. **分析**：分類月趨勢、店家排行（可切換區間）、付款方式分布（含「未標記」占比）、發票覆蓋率（發票來源金額 ÷ 總支出，說明帳本完整度）、星期幾支出分布。
5. **預算與固定支出**：整體／分類預算設定；固定支出 CRUD 與下次產生日期。
6. **設定**：MCP 金鑰狀態（只顯示到期日與上次同步結果，不顯示金鑰）、手動同步與回補期別、LINE 月報排程與「發送測試月報」按鈕、分類／付款方式管理、CSV／JSON 匯出、備份狀態。

### 7.2 狀態呈現（每頁都要處理）

- 載入中：骨架或「載入中」文字，不要先顯示 0 再跳成真數字。
- 空資料：說明為什麼空、下一步做什麼（例如「本月尚無交易，先同步發票或手動補登」）。
- 同步失敗／金鑰失效：紅色橫幅說明原因與處理方式，舊資料照常顯示並標示資料時間。
- 未登入：導向登入頁，不顯示任何帳目資訊。

## 8. LINE 每月統計推播

- **時間**：每月 3 日 09:00（Asia/Taipei）發送「上個月」統計。選 3 日是給載具發票同步留緩衝，避免月初漏抓月底發票；發送前先跑一次同步（目前＋上一期），同步失敗則延後重試，連續失敗才發維運警示，不發不完整的假統計。
- **冪等**：`monthly_reports.month` UNIQUE；已成功送出的月份絕不重發。重試上限 3 次，間隔遞增；每次嘗試記錄結果。
- **格式**：Flex Message 卡片，內容依序：
  1. 標題「2026 年 12 月支出統計」
  2. 總支出大字＋與前月比較（▲▼ 與百分比；前月無資料時只顯示總額）
  3. 分類 Top 5（名稱、金額、占比）
  4. 預算達成（已用／上限／百分比；未設定預算則省略此段）
  5. 待分類筆數（>0 才顯示，提醒去處理）
  6. 中獎資訊（該月發票有中獎才顯示張數與金額）
  7. 按鈕「開啟帳本」連到 Dashboard 對應月份
- Flex 組裝失敗時退回純文字版同等內容，不得因此漏發。
- 提供 CLI `--dry-run`（只印出 payload 不發送）與設定頁「發送測試月報」（發到本人，標題加「測試」）。
- 推播對象固定為 `LINE_USER_ID` 一人；沿用既有官方帳號，不需要 webhook、不需要 Rich Menu。

## 9. 安全與備份

- 登入：單一密碼（Argon2 雜湊存環境變數），session cookie HttpOnly＋Secure＋SameSite=Lax，表單 CSRF token，登入失敗 rate limit。不開放註冊。
- 所有頁面與 API 預設需登入；只有 `/health` 公開且不回傳資料細節。
- 密鑰不進 repo、不進 log、不進錯誤訊息；log 對 Authorization header 做遮罩。
- SQLite 每日備份（`VACUUM INTO` 或 sqlite3 backup API）保留 30 天，備份檔權限 600；設定頁顯示最近備份時間。異地備份本期不做（HOHO 既有決定），但匯出功能要能隨時手動帶走全量資料。
- 舊 DB 匯入前先複製一份唯讀備份，匯入過程不修改舊 DB。

## 10. 分階段交付與驗收

### Phase 0：技術驗證（先做，做完回報再繼續）

- 用假金鑰或 HOHO 提供的測試金鑰驗證 MCP SDK 能以 streamable HTTP＋Bearer header 連上 endpoint 並列出兩個工具；若 SDK 不行，提出替代方案與取捨，不要硬刻。
- 用既有 LINE token 對本人發一則測試 Push（Flex＋文字各一），確認官方帳號與 user id 可用。
- 回報：SDK 版本、連線方式、實際回傳欄位範例（遮罩個資）、與本規格假設的差異。

### Phase 1：核心帳本

範圍：schema＋migration、MCP 同步 CLI、自動分類、Dashboard、交易清單、待分類、快速補登、登入、每日同步 timer。

驗收：
1. 同步今年 6 期後，任選一期，畫面筆數與金額總和與發票存摺 App 該期一致；重跑同步不新增重複交易。
2. 故意用錯誤金鑰同步：畫面顯示金鑰失效、舊資料仍在、log 無金鑰外洩。
3. 改一筆發票交易的分類後重新同步，分類不被覆蓋；勾「記住這家店」後，同店新發票自動分類且理由正確顯示。
4. 手動補登一筆現金支出，Dashboard 總額、分類占比、交易清單同步更新；刪除後總額回復。
5. 未登入開啟任一頁面被導向登入；390px 手機寬度無水平捲動、底部導覽可用。
6. 跨月邊界：台灣時間每月 1 日 00:30 的交易歸入新月份（用測試資料驗證）。

### Phase 2：月報、預算、分析、舊資料匯入

範圍：LINE 月報（Flex＋冪等＋dry-run）、預算、固定支出、分析頁、舊 SQLite 匯入、CSV／JSON 匯出、每日備份。

驗收：
1. `monthly-report --dry-run` 印出的數字與 Dashboard 同月份一致；正式發送後重跑不重發。
2. 模擬同步失敗時月報不發送且有記錄；恢復後補發成功。
3. 舊資料匯入後：總筆數與舊 DB 一致（扣除與 MCP 發票以「期別＋發票號碼＋賣方／時間」確認重複者，逐筆列出被去重的清單；比對不確定者保留並標記待確認）；舊分類正確映射；舊預算正確帶入。
4. 固定支出在設定日自動產生交易；`auto_post=false` 時產生待確認草稿，不計入統計直到確認。
5. 匯出 CSV 用 Excel 開啟中文正常；備份檔可還原並通過 `PRAGMA integrity_check`。

### Phase 3：切換與退役

- 新舊平行運行至少涵蓋一次完整月報週期；月報數字人工核對無誤後切換。
- 停用舊 invoice-bot 的 webhook 與 Rich Menu（LINE 後台操作由 HOHO 執行，Claude Code 提供步驟清單），舊服務下線、舊 DB 封存備份。
- 更新 `ARCHITECTURE.md` 為新系統架構。

## 11. 不要弄壞的既有行為

- stock-app（:8000）與其 Caddy 路由不受任何影響。
- LINE 官方帳號本身保留（月報還要用），只退役舊 Bot 的輸入功能。
- 舊記帳資料一筆都不能少：匯入去重必須逐筆可稽核，不確定是否重複的寧可保留並標記待確認。
- HOHO 的付款方式清單（現金、國泰、富邦、台新、永豐）與預算設定要完整帶入新系統。

## 12. 回報格式（每個 Phase 完成時）

1. 做了什麼（對應本規格章節編號）。
2. 驗收清單逐項結果（通過／未通過／無法驗證及原因）。
3. 與規格不同的決定與理由。
4. 需要 HOHO 操作的事項（例如在 App 建立金鑰、在主機設定環境變數），步驟寫清楚。
5. 下一個 Phase 的前置條件是否齊備。

## 13. 決策紀錄

| 日期 | 決定 | 依據 |
|---|---|---|
| 2026-12-19 | 官方 MCP SDK 可用，不需替代方案 | Phase 0 實測 |
| 2026-12-19 | MCP 同次回傳的完全重複發票只保留一筆（依 §4.1 第 4、4a 點），張數以 App 為準 | App 顯示 11512 期 154 張，MCP 回傳 203 筆 |
| 2026-12-19 | 金額 0 的發票照樣產生交易 | HOHO 決定 |
| 2026-12-19 | 交易金額取 `local_price`，Decimal 解析 | Phase 0 實測有 USD 發票 |
| 2026-12-19 | 金鑰失效以 httpx2 hook 取得的 HTTP 401／403 判斷 | SDK 不保留狀態碼 |
| 2026-12-19 | 新系統放獨立 repo `ledger` | HOHO 決定 |
| 2026-12-19 | 部署在家用主機（非 EC2），網址 `ledger.holin.cc`，走既有 Cloudflare Tunnel → Caddy；§3.2 的 EC2／DuckDNS 描述以此為準 | stock-app `docs/ec2-infra.md`（2026-12-15）顯示後端已搬到家用主機 |
| 2026-12-19 | 舊帳沒有發票號碼，但同日同金額有發票者視為重複、不匯入（`import-legacy --same-day-is-duplicate`），處理結果與原因逐筆留在 `legacy_imports`；同一張發票只對應一筆舊帳，第二筆照樣匯入並標記待確認 | HOHO 決定；試算 88 筆中 20 筆屬此類，店名與金額逐筆比對均吻合 |
| 2026-12-19 | 預算與固定支出先隱藏（`LEDGER_BUDGETS_ENABLED=0`）：選單、總覽預算、月報預算段落與固定支出產生都關閉，程式與測試保留；舊系統帶入的 $15,000 整體預算刪除 | HOHO 決定 |
| 2026-12-19 | 提前進入 Phase 3，未等一次完整月報週期：舊 Bot 停用（保留程式與資料可復原）、webhook 由 HOHO 關閉、Rich Menu 以 API 刪除、Caddy `/invoice-bot/*` 移除；新系統架構見 `docs/ARCHITECTURE.md` | HOHO 決定；月報內容已由測試月報與自動測試驗證，舊系統無發票資料無法有效對數字 |
| 2026-12-19 | 上線複驗修復（`docs/fixes/ledger-fixes-20261219-spec.md`）L1 預算與固定支出維持隱藏，不補入口 | HOHO 決定（與 Phase 2 後的隱藏決定一致） |
| 2026-12-19 | 種子分類規則：依實際待分類店家分布建立店名關鍵字規則（含睿太數位＝停車場→交通）與品項「停車」→交通，priority −10 低於使用者規則；手動設為未分類的交易不會被重新套用規則改動 | HOHO 核可規則表 |
| 2026-12-19 | 修復規格 L8：預算與固定支出改為兩個獨立開關（`app_settings.feature_budget_enabled`／`feature_recurring_enabled`，預設關閉），取代環境變數 `LEDGER_BUDGETS_ENABLED`；關閉不刪資料，固定支出重新開啟不補產生 | HOHO 定案 |
| 2026-12-20 | 發票存摺 MCP 金鑰可在設定頁更換（手機在外也能換）：需再輸入登入密碼、密碼錯誤計入登入限速、先用新金鑰連 MCP 測試成功才儲存；存於 `data/secrets/invoice_mcp.env`（目錄 700、檔案 600，優先於 EnvironmentFile），不進備份、匯出、log 或畫面。修正 §1.3「金鑰只在主機設定」 | HOHO 要求 |

### 尚未確認

- USD 發票中 `price` = `local_price` 的少數筆，`local_price` 是否真為台幣。
- `winning_status` 在開獎後多久會更新；若一直為 `unchecked`，月報中獎區塊會長期不顯示。
