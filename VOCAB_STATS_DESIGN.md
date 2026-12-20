# 詞表使用統計：設計

狀態：2026-12-20 已實作第 1、2 部分和 alias 計數、加詞前後對照、Claude Code 語料；手機 gateway 也開始記錄（Arthur 同意存全文）。修正對照（第 3 部分）還沒做。

## 要回答的問題

1. `keyterms.json` 裡哪些詞真的常講、哪些從沒出現過？Live 只能送 100 個詞、合計 1,000 字元，位置要留給有用的詞。
2. Library 裡哪些詞常用到，該升到 `keyterms.json`？（Library 只有 v3 Live 會送，Batch 完全看不到。）
3. 哪些詞我常講，卻不在任何詞表裡？
4. 哪些詞常被聽錯？聽錯成什麼？（例：`cmux` → `C marks`）
5. 加了某個詞以後，有沒有真的變準？有沒有反過來亂冒出來（偏置過頭）？

## 現況

- 每段聽寫的文字只寫在 `~/Library/Logs/Dictation-App-11lab/dictation.log`（`Pasted:` 和 `📊` 各階段）。沒有時間戳、會輪替覆蓋，只剩最近一兩千段。
- 不知道當時用的是哪一版詞表、哪個模式、貼到哪個 app。
- 手機 gateway 刻意「音訊和文字都不落地」，jason 上沒有文字可統計。
- Claude Code 對話紀錄（`~/.claude/projects`，2026-05 起，約 3,000 個 session）大部分是 Arthur 的口述或打字內容，可以當作「平常會講什麼」的語料。
- 2026-12-20 用現有 log 試算 715 段：`keyterms.json` 39 個詞中 13 個是 0 次；Library 9 個只有 2 個出現過；`Echo`、`Arc`、`Reflex`、`SkyDive`、`OMP` 常出現但不在詞表。

## 整體架構

```
錄音結束 ──► app.py 貼上 ──► usage_log.py 追加一行 JSONL（本機，不進 Git）
                                     │
dictation.log / Claude Code 紀錄 ──► 一次性匯入（backfill）
                                     │
                                     ▼
                         vocab_stats.py ──► Markdown 報表（建議清單）
                                     │
                                     ▼
                    Arthur 決定 ──► 手動改 keyterms.json / library / replacements
```

原則：**統計只給建議，絕不自動改詞表。** 詞表是 Arthur 的，改動仍走現在的流程（存檔 → 下一段生效 → LaunchAgent 同步到 jason）。

## 第 1 部分：聽寫紀錄（usage history）

### 存放

- `~/Library/Application Support/Dictation-App-11lab/history/2026-12.jsonl`，一個月一個檔，權限 `0600`。
- 不進 Git、不進 Wiki、不同步到 jason。內容有人名和私事，只留在這台 Mac。
- 預設保留 180 天，app 啟動時刪掉更舊的月份檔。
- `settings.json` 加 `"history": false` 或環境變數 `DICTATION_HISTORY=0` 可以關掉。

### 一筆紀錄

每次 `_process_final_transcript` 成功貼上後寫一行（同一段錄音若因晚到的結果貼了兩次，就是兩行，用 `part` 區分）：

```json
{
  "v": 1,
  "ts": "2026-12-20T15:26:03+08:00",
  "platform": "mac",
  "model": "scribe_v3_live",
  "mode": "live",
  "session": 100,
  "part": 1,
  "seconds": 11.2,
  "raw": "我们可不可以去统计一下……",
  "final": "我們可不可以去統計一下……",
  "vocab": {"keyterms": "3f2a…", "library": "9c41…", "replacements": "77d0…"},
  "target_app": "com.mitchellh.ghostty",
  "source": "live-app"
}
```

- `raw`：ElevenLabs 回來的原文（`input.committed`，簡體）。保留它，之後才能重算 OpenCC、取代表，也才看得出「原本被聽成什麼」。
- `final`：真正貼出去的文字（`paste.output`）。
- `vocab`：當下三份檔案內容的 sha256 前 12 碼。`RecordingSettings` 已經快取了原始內容，直接算即可。用途：比較加詞前後。
- `target_app`：貼上時最前景 app 的 bundle id（PyObjC `NSWorkspace.frontmostApplication`）。用途：之後和 Claude Code 紀錄對照，也能分開看「對 AI 講話」和「傳訊息給人」。
- `seconds`：錄音長度。`RecordingSession` 要加一個 `started_at`。
- 失敗、空字串不記。寫檔失敗只印一行警告，**絕不能影響貼上**。

### 程式改動（小）

- 新檔 `usage_log.py`（約 60 行）：`append(record)`、`prune(days)`、`history_files()`。
- `session.py`：加 `started_at`、`parts`。
- `settings.py`：`RecordingOptions` 帶上三份檔案的 digest。
- `app.py`：`_process_final_transcript` 貼上後呼叫 `usage_log.append(...)`。
- Linux 分支之後照同一格式移植（`~/.local/share/dictation-app/history/`，`platform: "linux"`），統計腳本可以同時讀兩邊的檔案。

## 第 2 部分：統計腳本 `vocab_stats.py`

uv 腳本（PEP 723，依賴 `opencc`、`wordfreq`），在 repo 根目錄跑：

```bash
uv run vocab_stats.py                 # 最近 60 天，印 Markdown 報表
uv run vocab_stats.py --days 30
uv run vocab_stats.py --term cmux     # 單一個詞：次數、趨勢、例句
uv run vocab_stats.py --json          # 給其他工具用
uv run vocab_stats.py --show-names    # 預設人名只顯示總數，不列名字
```

### 怎麼算「出現一次」

- 英文詞：不分大小寫、要對齊單字邊界（`Rex` 不算到 `Rexx` 裡）。
- 長詞優先、算過的位置不重算：`Claude Code` 算一次 `Claude Code`，不會再多算一次 `Claude`。
- 中文詞：在 `final`（繁體）裡找子字串，用詞表檔案裡原本的寫法比對。
- 同一段內重複出現只算 1「段」，另外記總次數。報表主要看「出現在幾段」，避免一段講十次就把排名拉上去。

### 聽錯的寫法（alias）

一個詞 0 次，可能是沒講，也可能是每次都被聽錯。所以要把聽錯的寫法也算進來：

1. **自動**：`character_replacements.json` 裡，值剛好等於某個詞表詞的規則（例 `"C marks": "cmux"`），它的 key 就是那個詞的已知錯法。腳本拿 `raw` 重跑 OpenCC，數這些 key 出現幾次。
2. **只計數不取代**：新增可選的 `keyterm_aliases.json`，例 `{"cmux": ["C marks", "CMax"]}`。適合還不確定、不想自動取代的錯法（例如 `Echo` 有時真的是 Echo）。

報表把每個詞分成「正確出現 N 段／錯成別的 M 段」。M 很高代表光靠 keyterm 不夠，要加取代規則。

### 報表內容

1. **keyterms 使用排行**：段數、總次數、最後一次日期、錯法次數、目前佔掉的字元額度（x / 1,000）。
2. **建議降級**（`keyterms.json` → Library）：60 天 0 次，而且沒有任何錯法紀錄。
3. **建議升級**（Library → `keyterms.json`）：30 天內 ≥ 3 段，或有錯法紀錄（代表 Library 不夠力）。也提醒：常用 Batch 的話，只在 Library 的詞完全沒作用。
4. **新詞候選**：`final` 裡的英文單字和連續大寫片語（`Claude Duet`、`SkyDive`），排除已在詞表的詞、排除一般英文常用字（`wordfreq` 的 Zipf 分數 > 4，例如 the、agent、session），用「次數 × 罕見程度」排序。每個附 2–3 句例句，讓 Arthur 判斷是真的這個詞還是聽錯。
5. **加詞前後對照**：用 `git log -L` / `git blame` 查每個詞加進 `keyterms.json` 的日期，比較加入前後的出現率和錯法率。也標出「加入後出現率暴增、例句看起來怪」的詞，可能是偏置過頭、沒講也冒出來。
6. **概況**：總段數、Live／Batch 比例、各 app 比例。

### 中文的限制

中文沒有空格，自動找新詞不準，第一版只做英文和英數混合詞。中文詞靠第 3 部分的「修正對照」和 Arthur 手動加入。之後真的需要再考慮 `jieba` 分詞。

## 第 3 部分：從 Claude Code 找「修正對照」（之後做）

聽寫最常貼進 Claude Code。如果 Arthur 貼上後又手動改字才送出，改動前後的差異就是最準的「聽錯 → 正確」配對。

- 用 history 的 `ts` 和 `target_app`，找 10 分鐘內送出、和 `final` 相似度 > 0.7 但不完全相同的 Claude Code 使用者訊息（`difflib`）。
- 把差異的片段列成「`C marks` → `cmux`」的候選，給 Arthur 確認後加進 alias 或取代表。
- 另一個訊號：Arthur **打字**常用（不是貼上的訊息裡出現），但聽寫從來沒產出過的詞，例如這次第一句就是打字的 `cmux`。這種詞很可能是聽寫一直聽錯。
- 這部分需要 history 有時間戳，所以要等第 1 部分跑一段時間才有資料。

## 舊資料匯入（backfill）

`vocab_stats.py --import-logs`：

- `dictation.log`、`dictation.log.1` 的 `Pasted:` 行匯成 `source: "app-log"`。沒有時間戳，只算總次數，不能算趨勢。
- `--corpus claude`：把 Claude Code 使用者訊息當成另一份語料（`source: "claude-code"`），只用來算「平常講什麼」和找新詞候選，不混進聽寫準確度的統計。工具輸出、系統提醒、hook 文字要排除，只取真正的使用者輸入。

## 手機

原本 gateway 刻意不存文字。2026-12-20 Arthur 說 gateway 只有他自己用、不在意隱私，所以改成和 Mac 一樣存全文 JSONL（`platform: "phone"`、`source: "gateway"`），`vocab_stats.py` 透過 `ssh jason-ts` 讀取。

## 實作順序

1. `usage_log.py` + app 接線 + 測試（寫檔失敗不影響貼上、保留天數、關閉開關）。之後每段聽寫都開始累積。
2. `vocab_stats.py` 第一版：排行、升降級建議、新詞候選，加上舊 log 匯入。
3. alias 計數（讀 replacements + `keyterm_aliases.json`）、加詞前後對照。
4. Claude Code 語料和修正對照。
5. Linux 移植、手機計數（要先問）。

## 想到的風險

- **隱私**：history 是全文。只放本機 `0600`、不進 Git、有保留期限、可關閉。報表預設不列人名。
- **偏差**：詞表本身會影響結果（加了 keyterm 的詞比較容易被寫出來），所以「出現次數」不完全等於「講了幾次」。前後對照和例句是為了抓這個。
- **小樣本**：一週幾百段，罕見詞的數字會跳。建議門檻都用「段數 ≥ 3」這類保守值，報表只給建議。
