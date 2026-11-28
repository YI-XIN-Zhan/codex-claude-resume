# 額度恢復、背景監管與異常處理

## 限制判定與保留進度

runner 只有在失敗回應明確表示訂閱用量用盡，或出現已知訂閱視窗的 rejected rate-limit event 時，才進入 `waiting_quota`。一般 API 429、警告、登入失效、權限拒絕或缺少完整結果都不能當作訂閱額度用盡。成功的最終結果優先於中途額度警告。

讀取訂閱拒絕事件中的重設時間，或讀取當前限額卡片的日期、時間與時區。每個已核實的窗口只在重設後 60 秒喚醒一次。缺少明確時間、時間損壞或只剩舊版推算的等待值時，保存原工作及證據，告知使用者一次。即使已過五小時，也不可用模型請求測試額度。再次確實遭拒且有新的明確重設窗口，才可再預約，仍沿用原嘗試次數上限。

各次 stdout/stderr 和狀態留在同一 job。接回已確認的原 CLI session，保留中斷前的修改。首次傳核准計畫及工作單。已知原對話收過同一版時只傳短續作指示。計畫、修正工作單或恢復註記有變動就補上需要的內容。舊工作若無法確認原對話收到哪一版，需保留完整任務依據。

```text
python3 RUNNER status JOB
python3 RUNNER defer JOB --until 2026-11-01T17:01:00+08:00
```

`--until` 填寫核實的重設時刻**加 60 秒**後的到期時間。上例假設 17:00 重設。程式以 UTC 保存，對使用者顯示台北時間。

## 原生單次喚醒

1. 使用者手動回報或要求監看的原工作出現明確訂閱限額時，記下原介面、對話或 job、最後中斷的回合與重設窗口。保留僅用訂閱及已確認關閉額外用量的設定。只有警告、一般 429 或工作仍在正常執行，就不預約。
2. 用原生 `automation_update` 重用綁定這個 Codex 聊天的 heartbeat。一次只保留一筆待辦，先保存暫停時的設定及本次事件。指定單次重設後 60 秒，核實工具成功、執行日期及時區後才回報。無法精確排一次就保持暫停。勿直接寫排程設定、定期巡查或用系統 cron 替代。
3. 喚醒時先比對排程所帶的事件與目前待辦。過時的喚醒不可覆蓋別筆預約。若相符，先用原生工具恢復基準設定並確認 PAUSED，再查到期時間、既有送出紀錄與原工作狀態。早到、身分不明或**本窗口**已有嘗試且送達未明時，保留現場。更早窗口的送出疑義按下方歸檔規則處理。
4. 已用 runner 的工作，把預約當下的到期時間存入喚醒指示，執行 `python3 RUNNER run JOB --expected-retry-at BOOKED_DUE_ISO`。即使下一個窗口後來也已到期，舊回呼仍只能處理原窗口。已有 worker 就觀察。`awaiting_review` 時由 Codex 驗收。原工作的 `schedule JOB --id ID` 只記錄排程 ID，不會建立預約。
5. 桌面 Chat、桌面 Code 及互動終端皆在原介面操作。檢查後只清除相符的預約。每次建立預約時，將原任務、是否監看到完成及交付條件寫入喚醒指示，讓喚醒後的 Codex 沿用原授權。

## 監看到交付

先確認原對話最近一輪的狀態。進度面板可以同時保留舊階段的「已停止」和新階段的即時活動。最新回覆仍在串流、工具正在執行或新的研究步驟正在產出，就保持排程暫停，在目前 Codex 回合間隔觀察同一工作。只顯示用量百分比時，繼續觀察原工作。只讀取新活動及交付所需內容，無變化時不重複通知。

在同一工作再次明確因限額停止時，按新卡片或拒絕事件核實新的重設時間，保存新窗口並預約一次。沿用原任務授權、訂閱設定及累計嘗試上限。原對話出現最終回覆時，打開報告或讀取內文，核對使用者要求的交付項目。確認後才記錄完成，以使用者的語言簡述主要結果、重要限制及可開啟的連結或路徑。只有標題、檔名或階段完成標記時，繼續查核。若成品受限而無法讀取，說明已核實的部分和所需協助。

## 桌面版與互動終端的送出判斷

- 在原視窗用電腦操作工具核對對話 ID、最新使用者指示、中斷回覆、輸入框與工作活動。若仍在跑、已完成、已自行續跑、已手動中止，或有新指示、草稿、待回答或待核准項目，保留原狀。Mac 鎖定或只能看到停滯快照就記下原因。使用者解鎖後重新核對。
- 限額已解除、最新工作確實停止且畫面可操作時，優先選最新限額回覆內專屬的「再試一次」。避開舊回覆或通用的重新產生按鈕。沒有該入口時，才在原對話的空白輸入框送一則短指示，例如「請接續剛才因額度中斷的未完成工作，保留已完成成果。」
- 送出前以原對話和重設窗口取得一次操作權，保存 `pending_dispatch`。桌面使用下方本機工具，互動終端也須先保存同等防重送紀錄。緊鄰實際動作前再核對最新回合、活動與草稿，若已改變就停止送出。只有能對應到這次操作的歷史訊息或直接確認才寫 `resume_sent=true` 和送達憑據。若稍後只看見工作有進展，另記 `observed_resume`、時間及活動證據，保留舊的 claim 和未確認的 `pending_dispatch`，本窗口不再操作。已取得持續監看授權時繼續唯讀觀察。
- 同一窗口的操作權僅發一次，即使回呼重複、不同事件目錄指向同一窗口、或送出後尚未寫回結果。收到新的明確窗口才能建立另一筆事件。只回報已核實的預約、續作、完成或需要使用者處理的狀況。

桌面預約將 `active_resume_event_path` 及對應的 `sessions[].event_path` 指向新事件的絕對路徑。session 與事件均保存 `surface`、該介面的原對話 ID 和 `quota_reset_at`。以原畫面核實的最新使用者文字原樣從標準輸入傳給以下工具。使用參數陣列傳值，勿把對話內容組成 shell 指令。

```text
python3 SKILL/scripts/claim_resume.py --event EVENT_JSON --conversation-id CHAT_ID --reset-at RESET_ISO --wake-at WAKE_ISO --latest-user-stdin
```

桌面 Chat 使用 `surface=claude_desktop_chat`、`conversation_id` 與原 Chat URL。桌面 Code 的事件和 session 使用 `surface=claude_desktop_code` 及原 `desktop_session_id`，將該 ID 作為 `--conversation-id`，另加 `--surface claude_desktop_code`。無法從原介面核實此工作身分時，等待使用者處理。

新窗口的資料分兩層保存。

- **事件**。保留舊的 `resume-events/<事件 ID>/event.json` 和 `dispatch-claims/` 紀錄。為本次拒絕建立新事件，保存 `event_id`、`detected_at`、`quota_ui_text`、`latest_user_prompt`、`quota_reset_at`、`next_wake_at` 及原身分。新事件從 `status=waiting_quota`、`resume_sent=false`、`resume_attempts=0`、`pending_dispatch=null` 開始。喚醒時須獨立核對畫面的最新使用者文字。
- **原 session**。保留累計 `resume_attempts` 及既有的送達憑據。更新 `event_path`、`quota_reset_at` 及 `status=waiting_quota`。舊窗口的 `resume_sent`、`observed_resume` 和 `pending_dispatch` 留在舊事件。新窗口的 `pending_dispatch` 為 `null`。仍適用的阻礙或人工接管會阻止送出。

每筆舊 claim 都須有對應的窗口歸檔。舊事件的證據時間須晚於舊窗口的重設、claim 的 `claimed_at` 及 `pending_dispatch.attempted_at`（如有）。

- **只觀察到進展**。將活動及 `observed_resume.observed_at` 寫入舊事件。觀察須早於新事件的 `detected_at`。只有舊 pending 紀錄時，須有 `pending_dispatch.attempted_at` 才能用後續活動核對先後。無法核對時保留疑義，不補寫送達憑據或調低累計次數。
- **已核實舊重試送達**。在舊事件保存 `dispatch_verified_at` 或 `last_dispatch_evidence.verified_at`。舊送達時間最晚為新事件的 `detected_at`，例如該次重試直接收到新的限額拒絕。時間相等時，舊窗口須有對應的 claim、`pending_dispatch.attempted_at` 或已核實的 `resume_sent=true`。若 session 的 `last_dispatch_evidence.verified_at` 也等於 `detected_at`，同時刻的送達憑據須能對應到該對話唯一一個舊窗口。

工具以獨占方式在 `dispatch-claims/` 建立持久紀錄。只有回傳 `decision=claimed` 時，才把本次操作寫入事件的 `pending_dispatch`，再核對畫面並執行一次。其他結果一律只觀察。解鎖後的手動檢查沿用原事件與窗口，核實仍可續作後才解除鎖屏註記並更新事件及 session 狀態。既有的送出憑據繼續保留。區分已註冊排程、CLI 同 session 續作、桌面原對話續作及真正的額度中斷；只回報實際驗證過的項目。

## 異常與外部修改

runner 在呼叫 Claude 前比較快照。等待期間有人改動程式或 Git HEAD 時進入 `needs_attention`，保留雙方成果。Codex 讀差異、評估已完成部分，必要時更新正式計畫／工作單，再寫一份具體恢復註記：原因、已調和變更、剩餘工作與允許繼續的依據。

若尚未到重試時間就發現外部修改，可先完成審查與恢復註記；保持 `waiting_quota`，等到期執行 `run` 檢出差異後才 `recover`。不要為了提前轉換狀態而更改已核實的到期時間。恢復註記會傳給 Claude，讓它知道已調和的變更與剩餘範圍。

```text
python3 RUNNER recover JOB --note-file RECOVERY_NOTE
python3 RUNNER run JOB
```

`recover` 只能用於 `needs_attention` 或已失聯的 `running` 工作。仍有 worker／Claude 子程序存活時不允許恢復。先確認程序確實結束；不要刪鎖或直接改狀態來製造可執行狀態。恢復後保留同一 session，並以目前檔案為新快照。

登入、權限、未知錯誤或程式崩潰：先查明原因，再在原授權範圍處理；沒有把握就回報必要資訊。runner 逾時或一般中斷會清理子程序並保留現況。被強制終止而未執行清理時，須特別檢查殘留程序。

多個工作共用本機 worker 鎖，避免同時消耗有限 Claude 額度。這個鎖只協調透過本 runner 啟動的工作，不會限制使用者另開的 Claude CLI 或其他主機。

## 維護時查證

CLI 或排程行為改變時，先查當前版本與官方資料，不把互動模式的自動等待當作 `-p` 模式的保證：

- [Claude 非互動模式與續作](https://code.claude.com/docs/en/headless#continue-conversations)
- [Claude 訂閱用量](https://support.claude.com/en/articles/11145838-use-claude-code-with-your-pro-or-max-plan)
- [Claude rate-limit 結構](https://code.claude.com/docs/en/agent-sdk/python#ratelimitinfo)
- [Codex Automations](https://developers.openai.com/codex/automations)
