---
name: research-with-claude
description: Use when Codex supervises work delegated to local Claude Code, resumes a quota-limited Claude Desktop or CLI session, or watches that session through completion across quota resets. 適用於 Claude 限流續作及持續監看到交付。
---

# Codex 監管，Claude 寫程式

這是使用者的個人分工：**Codex 負責討論、研究、計畫書、任務拆分、測試、實驗、審查與紀錄；Claude Code 專職實作程式。** 使用本機原版 CLI 與既有訂閱。本版支援 macOS/Linux 本機；遠端 Server 留待後續擴充。

## 依目前工作進入流程

- **討論與規劃：** Codex 直接處理；需要實作前，依 [工作流程](references/workflow.md) 保存計畫與具體工作單。既有計畫和授權可沿用，不重複要求確認。
- **交付程式任務：** 讀 [工作流程](references/workflow.md)，以 `python3 <本 Skill 路徑>/scripts/claude_job.py` 建立並執行工作。一次交付一個範圍清楚、可獨立驗收的任務，避免浪費 Claude 額度。
- **既有對話限流或監看到完成**。沿用原桌面對話、互動終端或 runner 工作。使用者只預約一次時，完成該次檢查即回報。使用者要求「盯到完成」時，沿用這次授權跨越後續已核實的限額窗口。工作執行中，在目前 Codex 回合低頻唯讀觀察，直到核實交付、使用者取消或遇到需要使用者處理的阻礙。見[恢復與排程](references/recovery.md)。

## 必須維持的分工與界線

1. 計畫、工作單與已保存檔案是續作依據；每項任務保留自己的 Claude session。Claude 的成功回覆只代表「待 Codex 驗收」。Codex 檢查變更、執行適當測試並記錄證據後，才能標記完成。
2. Claude 只開放讀取、搜尋、編輯檔案工具；測試、實驗、指令執行與專案決策由 Codex 處理。若 Claude 額度不足，保存現況等待；不自動改由 GPT 接手產品程式實作。
3. 使用訂閱登入，不切換 API key、其他付費供應商或購買額度。首次無人值守前確認帳號的付費額外用量已關閉；CLI 登入檢查無法證明這項帳務設定。
4. 工具白名單不是作業系統沙箱。遵守目前專案範圍與執行權限，不全域放寬權限、不以另一入口繞過拒絕。
5. 只有最新未完成回合明確因訂閱限額中斷，而且重設日期、時間與時區已核實，才安排重設後 60 秒的一次喚醒。重設時間未知就保存進度，告知使用者一次。不得發 Claude 訊息探測額度。
6. 使用既有原生 Codex heartbeat，平時暫停。確認工具成功及下次喚醒時刻後才回報預約。喚醒後先恢復暫停，在原對話確認狀態及防重送紀錄，再決定是否續作。

使用者未指定其他語言時沿用其對話語言。預約成功時回報下次檢查時間，無變化時保持安靜。研究報告交付前須讀到原對話中的最終報告或其成品，向使用者簡述主要結論、影響解讀的限制，並附可取得的報告連結或檔案路徑。
