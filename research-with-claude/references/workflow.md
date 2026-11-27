# 工作流程與呼叫介面

## 計畫與工作單

先承接使用者現有討論及授權。資訊足夠就保存計畫，不因這份 Skill 再新增一次形式上的批准。只有目標、資料來源或重要取捨仍不明確時，才詢問必要問題。

在專案文件慣例允許的位置保存計畫，例如 `.research/plan.md`。計畫至少涵蓋：

- 目標或研究問題、成功標準，以及範圍。
- 現有程式／資料／參考資料，重要假設和仍待確認之處。
- 方法、實作階段、預期產物、測試或實驗的驗收條件。
- Codex 與 Claude 分工，以及目前進度。

Codex 先閱讀專案與必要資料，把每個可驗收的實作單元寫成工作單，例如 `.research/tasks/001.md`。工作單具體寫出：目標行為、相關檔案與介面、允許修改範圍、需保留的現有改動、完成條件。附最少但足夠的上下文；不用反覆傳整個討論紀錄。修正既有任務用 `revise`，不要為同一問題重開 session。

規劃、報告、測試與驗收由 Codex 完成；產品程式、功能修改與修復交給 Claude。Claude 不負責自行擴張研究方向、跑實驗或批准自己的成果。

## 本機前置檢查

需要 Python 3.10+ 與官方 Claude Code CLI。先以 CLI 的登入狀態確認 `claude.ai` 訂閱登入。runner 每次執行仍會檢查：

- 拒絕非空 `ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL` 與啟用的 Bedrock／Vertex／Foundry 設定。
- 忽略 CLI 的使用者／專案設定來源，關閉外部 MCP、Chrome 與 slash commands；只允許 Read、Glob、Grep、Write、Edit。
- 保留 CLI 的原生 session 儲存與續作功能。

這些限制不能控制帳號已開啟的付費額外用量。首次無人值守前，取得使用者已關閉額外用量的確認，或透過已授權的帳號介面檢查；未確認前先完成不消耗 Claude 額度的準備工作。不要輸出登入憑證或帳號識別資料。

本機互動成功不代表背景排程已取得同樣的登入和目錄權限。若目前執行環境要求特定權限，走正常權限流程；不修改整個使用者的權限設定。

## runner 用法

下列 `RUNNER` 是本 Skill 下 `scripts/claude_job.py` 的絕對路徑，`JOB` 是 `init` 回傳的 `job_dir`。透過 Python 呼叫，不依賴執行位元。

```text
python3 RUNNER init --project PROJECT --plan PLAN --task TASK
python3 RUNNER status JOB
python3 RUNNER run JOB
```

`init` 不呼叫模型，會把計畫和工作單複製到 `PROJECT/.research/claude-jobs/JOB_ID`，保存 session ID、工作狀態和檔案快照。計畫更新時，重新產生下一個工作單；不要直接改舊工作的封存計畫。

可選參數：`--claude EXECUTABLE`、`--model ALIAS`、`--timeout-seconds 1200`、`--max-quota-retries 12`。保留使用者已選模型，未指定就使用 CLI 預設；不要因重試改用更昂貴方案。一次 run 預設最多 20 分鐘，超時保留檔案並交回 Codex 判斷。

`run` 回傳 JSON。預期工作狀態的退出碼是 0；參數、非法狀態轉換或另一工作占用鎖為 2。判斷 JSON 的 `status`，不要將退出碼 0 當成工作已完成。

| 狀態 | Codex 下一步 |
| --- | --- |
| `ready` | 已授權範圍內執行 `run`。 |
| `running` | 不重複啟動；監看現有程序。失聯時依恢復指南處理。 |
| `waiting_quota` | 保存原工作。核實額度重設時刻後，依恢復指南安排一次喚醒。時間未知就等待使用者補充。 |
| `awaiting_review` | 檢查檔案變更、執行測試或實驗、逐項驗收。 |
| `needs_attention` | 讀取原因與紀錄，釐清登入、權限、錯誤或外部修改；不盲目重試。 |
| `completed` / `cancelled` | 停止本工作的排程，不再呼叫 Claude。 |

## 驗收與修訂

```text
python3 RUNNER revise JOB --task REVISION_TASK
python3 RUNNER accept JOB --evidence EVIDENCE
python3 RUNNER cancel JOB
```

`awaiting_review` 時，Codex 審查實際變更與測試結果。驗收文件記錄檢查項目、測試指令或操作、結果、未解限制。全部符合後才用 `accept` 封存證據；runner 只確認有證據，**證據是否足以驗收由 Codex 判斷**。

需要修改時，以 `revise` 保存新的修正工作單，下一次仍使用原 session 和現有檔案。`cancel` 保留部分程式；執行中的工作收到取消旗標後，由 worker 終止子程序群組。取消或完成的工作不會重新啟動。

## 檔案保存與成本

每次執行保存狀態、stdout/stderr、部分修改與最終回覆；不要把其中可能包含的專案資料提交到公開儲存庫。依專案慣例忽略工作紀錄目錄，保留需要版本控管的正式計畫與研究成果。

快照會記錄 Git HEAD 與非忽略檔案；無 Git 時走訪專案。排除工作紀錄與常見快取，不追蹤連結目標。小於等於 2 MiB 的檔案用內容雜湊，大檔案只比較大小與修改時間，可能漏掉保留同樣大小／時間的二進位變更。這是避免覆蓋插入修改的偵測機制，不是完整備份或安全沙箱；大專案的掃描也有成本。重要資料仍沿用既有備份與版本控管。

本版遇到含 Git submodule 的專案會明確停止，因為尚未涵蓋子模組內部的變更偵測。Codex 應回報此限制並討論後續支援，不自行繞過快照檢查。
