# PAMS 開發規範

本檔適用於整個 Repository，以及 Windows 與 macOS 上的 Codex 開發。開始修改前，完整閱讀 [Codex 開發規則](.agents/CODEX.md)、[貢獻指南](CONTRIBUTING.md)、[產品願景](docs/product-vision.md)、[開發標準](docs/development-standard.md)、[架構](docs/architecture.md)與[路線圖](docs/roadmap.md)。先確認工作範圍與架構邊界。架構變更須經核准、記錄 ADR，並依貢獻指南更新相關文件。

## 模組責任

| 模組 | 責任 |
| --- | --- |
| `app.py`、`pams/dashboard/`、`pams/cli.py`、`pams/reporting/` | Streamlit、CLI 與報表呈現入口，處理輸入及呈現 use case 回傳的事實。 |
| `pams/application/` | Use case、輸入驗證、repository 協調、交易邊界與不可變 DTO。 |
| `domain/`、`services/` 的領域引擎 | 金融事件、領域模型、交易重播、FIFO 配批、估值、融資、損益及分析。純計算保持可重現，獨立於資料庫、檔案、HTTP 和 UI。 |
| `repositories/`、`database/` | Repository 協定與實作、Unit of Work、SQLite／PostgreSQL provider 及 schema。 |
| `market_data/`、`market_calendar/`、`pams/brokerage/`、`pams/delivery/` | 市場來源及交易日、券商格式轉接、郵件與報表資產交付。 |
| `config/`、`pams/composition.py` | 環境設定、依賴組裝、資料庫及外部服務選擇。 |

依賴由 Presentation 經 Application 指向 Domain，基礎設施透過 repository 或 provider 協定接入。財務計算集中在既有領域引擎，呈現、用例和轉接器沿用引擎的結果。

## 財務精度與資料一致性

- 金額、數量、成本、價格、匯率、比例與報酬率使用 `Decimal`，從字串或整數建立。依既有業務規則決定量化與捨入時機，保留儲存及傳輸精度。僅在既有圖表繪製邊界將已算好的值轉為 `float`。
- 以可重播的交易與正式財務事件為準，保留來源、交易日與同日順序。持倉由交易推導，維持既有識別鍵、移動平均成本語義及超賣檢查。公司行動保留總成本及可重播性。
- FIFO 配批保留買賣交易、現金／融資成本池、配批數量、成本及來源，避免重複耗用批次或跨池抵銷。保留既有移動平均與受控 FIFO 重述的適用範圍。重述須沿用正式 preview/apply 流程，核對已審閱計畫指紋、備份校驗及依賴資料，並在同一交易驗證和寫入。
- 融資分類以結構化交易欄位為準。交易、持倉和融資負債的連動變更走同一 Unit of Work。依 `effective_date` 與明確同日序號重播本金事件，避免負本金或以當前負債回填歷史，並維持既有日曆日計息口徑。
- 區分已實現、未實現、股息、融資及其他成本。維持 BUY 費稅與 SELL 淨交割款的既有歸屬，避免重複扣除。保留會計日、估值日、行情日及匯率日的來源，歷史查詢只使用截止當日可用的資料。
- 保留 aggregate、position、annual P/L 和受控匯入歷史各自的資料粒度。正常更新維持快照不可變及冪等。正式重建或重述只處理明確核准的日期及資料範圍，原子寫入並驗證交易、批次、持倉、負債和損益的相關結果。缺失的歷史資料保持明確缺失。

## Production、Migration 與備份

- 開發與測試使用獨立 SQLite、合成資料，或明確核准的隔離測試 PostgreSQL。先確認 `PAMS_DATABASE_URL` 與命令的實際副作用。正式寫入、schema 初始化或 migration、資料修正及還原均須事先取得使用者明確核准。正式資料庫的唯讀診斷使用唯讀路徑及適當權限，並避免輸出個人財務資料。
- Schema migration 保持有序、版本化、可安全重跑，並驗證 SQLite 與 PostgreSQL 的既有資料升級路徑。先以隔離資料演練，確認 schema 版本、筆數、鍵值與財務對帳。SQLite 至 PostgreSQL 搬遷保留來源，要求空白目的業務資料表，並在目的端交易內校驗複製筆數。
- 正式變更前建立受保護、可還原的備份，核對備份時間、範圍與完整性，並在隔離環境驗證還原。記錄部署 commit、資料庫版本、驗證項目及回滾條件。失敗時依核准程序回滾交易，或還原至經驗證的資料與相容程式版本。
- Mac mini 的正式 Streamlit、Daily Report、LaunchAgent、正式 checkout、虛擬環境及設定皆屬運行環境。日常開發在獨立 checkout 或 worktree。動到正式 checkout、設定排程、重啟服務、部署、寄送或強制重跑 Daily Report 前，須取得使用者明確核准。報表預覽使用隔離資料與 dry-run；正式排程切換前確認目前排程來源及交付冪等性。
- 密碼、API Key、Token、含憑證的資料庫連線 URL、`.env`、OAuth 快取、真實券商檔案、正式報表、正式資料庫及備份不得出現在版本庫、測試 fixture、日誌或對話輸出。版本庫內的 `.env.example` 只放範例值。跨裝置透過受控的秘密儲存或各自配置，GitHub Actions 使用 GitHub Secrets。

## 測試與驗證

每個功能加入單元及適當的回歸測試，修正 bug 先建立能重現問題的測試。財務或 schema 變更依影響驗證邊界值、舊資料、原子回滾、重試冪等及歷史日期切點。測試預設離線且可重現，整合測試只使用明確核准的隔離服務。驗證程式碼時使用開發虛擬環境與 `pyproject.toml` 的工具設定。

```text
uv lock --check
uv sync --locked --extra dev
uv run --no-sync python -m black --check .
uv run --no-sync python -m ruff check .
uv run --no-sync python -m pytest --basetemp=.pytest_tmp
uv run --no-sync python -m compileall -q app.py config core database domain market_calendar market_data pams repositories services tests
git diff --check
```

驗證前確認工作目錄及測試環境沒有繼承正式設定。對未追蹤的新檔可用 `git diff --no-index --check` 另行檢查。交付時報告變更、驗證結果、跳過項目、假設及剩餘風險。

## Git 與跨裝置開發

- 開工前確認 repository、分支與 `git status`，從最新 `main` 建立短期工作分支。沿用 `CONTRIBUTING.md` 的分支類型與 Conventional Commit 格式。每項工作集中在一個分支，經驗證及 PR 審閱後合併，維持 `main` 可發布。
- Commit、Push、建立或推送 tag 由使用者執行，依 `.agents/CODEX.md` 保留後續明確 repository 政策授權的例外。保留既有本機變更，避免覆寫未提交檔案或對共用分支 force push。
- 換機前由使用者提交並推送工作分支，另一台先 fetch、確認乾淨狀態後接續。同一分支同一時間由一台裝置編輯；並行工作使用各自分支。未提交、stash 與未追蹤檔案留在原裝置。Mac mini 正式 checkout 只在獲准部署時同步到已審閱的 commit。
- 兩平台各自建立開發 `.venv`，統一使用 Python 3.12.x。版本規格為 `>=3.12,<3.13`，`.python-version` 選定 3.12 系列，實際修補版本以虛擬環境的 `python --version` 為準。Windows 的執行檔位於 `.venv\Scripts`，macOS 位於 `.venv/bin`。共用程式使用 `pathlib`、UTF-8 和可攜路徑，LaunchAgent 與主機路徑維持在部署邊界。
- 依 [貢獻指南](CONTRIBUTING.md#python-and-dependencies)安裝 `pyproject.toml` 指定的 uv。開發使用 `uv sync --locked --extra dev`，經核准的正式環境使用 `uv sync --locked --no-dev --no-editable`。舊 pip 環境先在 DEV 建立新的虛擬環境並驗證。
- 直接依賴在 `pyproject.toml` 修改，更新時用 `uv lock` 並一併審閱 `uv.lock`。平台特有相依使用 markers。CI 在 Linux、Windows、macOS 查驗 lock 漂移、執行測試並驗證非 editable 安裝。
