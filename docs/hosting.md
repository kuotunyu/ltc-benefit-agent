# 託管環境操作指南

本專案提供根目錄 `app.py`、`requirements.txt` 與 `deploy/space/README.md` 的 Space metadata 模板。GitHub 公開 `README.md` 刻意不放部署 front matter，避免在專案首頁顯示設定表格。偵測到 `SPACE_ID` 時，介面只顯示雲端 provider，不嘗試啟動或連線 Windows 地端模型服務。

作者自行建立託管應用、設定 secret 與推送；Agent 不執行 Git 或帳號操作。

從本機驗證、GitHub Push、Space Settings 到公開頁面 smoke 的逐項流程，見[發布與公開驗收清單](release-checklist.md)。

必要設定：

- Python 3.11。
- App file：`app.py`。
- Secret：`GEMINI_API_KEY` 或 connector 支援的 `GOOGLE_API_KEY`，二選一即可；不要同時填入 README 或一般 Variable。
- Variable：`GEMINI_MODEL`（模型字串由環境設定）。
- Variable：`GEMINI_THINKING_LEVEL=medium`（可省略，程式預設 medium）。
- Variable：`LTC_DEMO_HOURLY_TURNS`、`LTC_DEMO_DAILY_TURNS`（可省略，預設 60 與 200，見下方「用量上限」）。
- Space runtime 依根目錄 `requirements.txt` 安裝外部套件：檔案直接內嵌由 `uv.lock` 匯出的完整 constraints，不引用相鄰檔案，也不在這個階段安裝本專案。Space builder 會先執行此步驟，之後才把 repository 複製到 `/app`；根目錄 `app.py` 啟動時再以 `pathlib` 將 `src/` 加入 module path。這同時避免建置順序造成 include／editable install 失敗，也避免 transitive dependency 漂移；本機仍直接使用 `uv.lock`。
- Space 會額外安裝 `gradio[oauth,mcp]`。[Gradio 6.20.0 package metadata](https://pypi.org/pypi/gradio/6.20.0/json) 的 MCP extra 限制 Pydantic 2.11.10–2.12.x，而公開 builder 的 resolver 實際拒絕 2.12.5，因此專案把 Pydantic 明確限制為 `>=2.11.10,<2.12.5`，目前 lock 為 2.12.4。此限制會讓 `google-genai` 鎖在 2.8.0；本機已確認 LangChain connector 仍接受 `gemini-3.5-flash-lite` 與 medium thinking，但公開部署後仍須另做經核准的真實 API smoke。更新 Gradio SDK 或 lock 時，必須以 Build log 中的完整 Space 安裝命令重新驗證 extras。

更新 `uv.lock` 後必須同步重建 Space constraints；測試會逐字比對 exporter 輸出，漏做時直接失敗：

```powershell
uv export --locked --format requirements.txt --no-dev --no-emit-project `
  --no-hashes --no-annotate --no-header --output-file requirements.txt
```

`deploy/space/README.md` 已指定：

- SDK：Gradio 6.33.1。
- Python：3.11。
- App file：`app.py`。
- `fullWidth: true`、`header: mini`。

GitHub 的 `origin/main` 與 Space 的 `space/main` 刻意分流；不要直接執行 `git push space main`，也不要把 `space/main` pull 回本機 `main`。更新 Space 前，必須先使用部署模板產生帶有 metadata 的 Space 版本，再推送到 Space。

部署前先在本機執行：

```powershell
uv sync --locked
uv run pytest
uv run python app.py
```

本機連接埠由 `GRADIO_SERVER_PORT` 指定；若被占用，程式會停止啟動並要求換 port，不會關閉既有服務。

Space Build 完成後，至少確認：只顯示雲端 provider、CMS 未知時不產生個人化金額、完整報告會先進入 approve／reject，以及手機寬度下可完成兩輪對話。完整驗收案例列在發布清單；請使用虛構資料，不要把真實個資當 smoke input。

## 用量上限

以下上限只在偵測到 `SPACE_ID` 時生效，本機執行不受限制：

- 每則訊息最多 1,000 字。
- 每段對話最多送出或退回 30 次；用完後仍可核准已完成的草稿，要繼續評估就按「重新評估另一位家人」。每次呼叫模型都帶整段對話，這個上限避免費用隨對話長度增加。
- 所有訪客共用次數：最近 1 小時最多 60 次，最近 24 小時最多 200 次。送出訊息、核准與退回各算一次，因為都可能呼叫模型。
- 次數可用 `LTC_DEMO_HOURLY_TURNS` 與 `LTC_DEMO_DAILY_TURNS` 調整，只接受正整數；沒設定、格式錯誤或小於 1 時使用預設值，不會變成無上限。
- 超過上限時只顯示提示，不呼叫模型；原本的對話與待核准草稿都會保留。
- 次數只記在記憶體，Space 重啟後重新計算。

另外，不論在哪裡執行，單輪最多進入模型步驟 10 次；到上限時會顯示說明、列出還缺的資料，並結束這一輪。初篩時，同一個步驟可能再呼叫一次模型。

這些上限只能減少用量，不能保證費用。API key 的擁有者還必須在 Google 後台替這把 key 設定配額或預算上限。

## 對話保留多久

使用者輸入會送到 Google Gemini API。程式不會把內容寫入檔案，對話只暫存在記憶體：

- 按「重新評估另一位家人」會立刻清除。
- 關閉分頁或連線中斷（例如手機休眠、換網路）後，等到離載入頁面滿一小時才清除；如果已經超過一小時，很快就會清除。
- 最多同時保留 200 段對話，超過時先清掉最久沒使用的。
- Gradio 另外留有一份畫面內容，要等較新的 1,000 個 session 把它擠掉，或服務重啟才會消失。
- 對話被清掉後，畫面上仍看得到舊內容；這時送出或核准會提示重新開始，不呼叫模型，也不計次。

更新 Space 時，`launch()` 的這三個設定不可拿掉：`run_history=False` 避免對話存進訪客的瀏覽器，`max_file_size=1` 拒絕檔案上傳，`state_session_capacity=1_000` 限制 Gradio 保留的 session 數量。

## 不部署的檔案

`AGENTS.md` 與 `docs/superpowers/` 是內部工作文件，不放進 Space。推送前先確認檔案清單裡沒有它們。
