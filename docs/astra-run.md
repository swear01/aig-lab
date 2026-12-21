# Astra 自主研究執行手冊

**2026-12-22｜[E3 已停止派題](./e3-results.md)。[Astra Medium](./plan.md) 尚未開跑。未經使用者明確通知，不得啟動模型、續派或補跑。**

適用於[研究提案](proposal.md#astra-自主研究)、[執行規格](protocol.md#astra-自主研究)及[環境邊界](environment.md#astra-自主研究)。僅使用合併後乾淨的固定 commit。現有 E 系列仍用原本的 CLI 和配置，不可拿既有 high 成績當起點。

## 先選研究設計

**下一階段採連續新題。** [題流設定](../configs/research/stream.json) 繼承 [求解預算](../configs/research/batch.json) 與 [外圈設定](../configs/research/plan.json)，覆寫固定題單的分組與迭代。下列是未啟用的首份規劃，登錄後不可改題單或加輪。

| 項目 | 每輪 | 3 輪上限 |
|---|---:|---:|
| 開發題 | 10 題，各解一次 | 30 次內圈 |
| 同輪評測 | 2 題，起點與當前版配對 | 12 次內圈 |
| 最終保留 | 研究結束後 3 題，兩臂各一次 | 6 次內圈 |
| 外圈 | 1 次 | 3 次 |

共需 39 道不同函數，含 9 個評測或最終保留家族。48 次內圈各 1,200 秒，加上三次外圈各 3,600 秒，最多 68,400 秒（19 槽時）。這是排定的模型時限總和，另計預檢、稽核及基礎設施中斷。訂閱可用量並無保證。小樣本只用於確認流程，不能據此推論廣泛收益。擴大樣本前先審查新設定、容量與額度上限，再另行登錄。

依下節製作私有 manifest。連續新題在登錄指令的 `register` 後加 `--stream`。保管人依 `selection.json` 原順序在各分區切塊，前 6 道 heldout 用於逐輪配對，最後 3 道只用於最終配對。先核對歷史題目與暴露登錄，缺題時停止，禁止重用舊題。每輪依序執行開發、外圈、審核、當輪配對，最後再做最終配對。每個執行階段各走一次 `prepare` 和 `step`。若退件或無改動，題流仍按原計畫繼續。若目前環境與起點相同，該次配對略過。詳見[連續新題規格](protocol.md#連續新題的凍結與執行順序)。

`registration.json` 的 `panels` 記錄題目順序。解封報告以 `evaluations` 分列各輪起點對當前版，取代固定題單的鄰版比較。只有 `primary` 使用最後保留題。每輪樣本不同，請勿將各輪的面積直接相減。

## 上線前

[專用設定](../configs/research/)選擇 Astra medium、個人 Codex 訂閱、每次一槽。固定題單模式（未加 `--stream`）每版 15 題開發、12 個外圈未見家族各一題，各一次，每題 1200 秒。起點評測後一次外圈 3600 秒。最多 54 次內圈與一次外圈，共 19 槽時，另計預檢與稽核。使用者核定正式預算、題單及保管人後才登錄。任一回報視窗達 30% 或無法確認即暫停新派工。這個機制不能截斷在途耗用。助手與主模型共用當次時限、算力和工作區。無 API 回退。

保管人使用與選版者分離的帳號和工作目錄。研究根目錄只許保管人讀寫，保留題、歷次輸出、狀態檔和日誌不可交給選版者。不得讓選版者使用可讀取這些資料的共用帳號或 Docker 權限。若無獨立保管條件，停止正式評測。程式檢查私有目錄與角色識別，無法查證不同名稱背後的人員或管理者權限。

在同一台受控主機維護私有暴露登錄。從其他主機帶入歷史時，先合併已知暴露清單。保管人預先審核語意、位寬變體、來源、參考 R 與歷史開發資料，輸入均放在 `/var/tmp/aig-lab/<private-input>/`。每個來源需有下列資料。

- `inputs/cases/<id>/{case.json,task.txt,function.py}` 和 `truth/<id>.truth`，依照發題契約。題目識別碼不可出現在公開文字。
- `selection.json` 包含抽樣方法 `sampling`、歷史暴露 `exposure`（`cases`、`families`、`truths` 分別為已見識別碼、家族與正規化真值表 SHA-256 陣列），以及依序列出 `id`、`family`、`split`、整數 `reference` 的 `cases`。分區使用 `development` 或 `heldout`。跨研究登錄檔預先保留兩區雜湊，拒絕重用已登錄家族作未見資料。已知家族可列開發回測。

從 worktree 執行。先執行 `git fetch origin main`，核對登錄用的 commit 屬於最新合併歷史。以下變數代表已審核的私有來源、工具映像清單、新研究目錄、保管人代號與可用測試核心。評測槽從 batch.json 讀取，發放前確認與其他作業不衝突。

```bash
umask 077
export AIG_HOST_1="$(hostname -s)"
taskset -c "$CHECK_CPUS" /usr/bin/python3 -B - "$INPUT" <<'PY'
from pathlib import Path
import sys
from harness.common import dump, read
from harness.research_data import build_manifest
p = Path(sys.argv[1])
dump(p / "manifest.json", build_manifest(p, read(p / "selection.json"), read(Path("configs/research/batch.json"))["depth"]))
PY
ctl=(/usr/bin/python3 -B -m harness.research --root "$STUDY")
taskset -c "$CHECK_CPUS" "${ctl[@]}" register --manifest "$INPUT/manifest.json" --image-manifest "$MANIFEST" --custodian "$CUSTODIAN"
taskset -c "$CHECK_CPUS" "${ctl[@]}" prepare
```

`register` 固定條件、映像、來源和首次快照。每個階段先跑一次 `prepare`，以無模型容器測試函數、正反例、檔案發現、掛載、重建和重置。這兩個命令不發出模型請求。若保管、資源、額度或版本條件不符合，禁止派題。登錄成功才發布研究目錄，登錄失敗可按原識別碼重試。預檢留下的失敗資料會保留。

## 執行與交付

每次 `prepare` 成功後，執行一次下列命令。它會發出訂閱模型請求，只供已核准的研究。首組是正式樣本。程式不會自行推進至下一階段。

```bash
taskset -c "$SLOT" "${ctl[@]}" step
```

固定題單模式依序為起點開發、起點保留、外圈、審核、通過後新版開發與新版保留。退出 75 為額度暫停，恢復後重下同一 `step`。內圈中斷待保管人確認基礎設施恢復後，沿用原目錄續跑，完成紀錄不重跑。外圈開始後不得再領取同一筆預算，基礎設施中斷由保管人確認工作已停，執行 `close-failed-outer --rationale "$REASON"` 記錄事故，保留該次預算與已知耗時，停止研究後依下述程序鎖定及解封。只傳遞必要的基礎設施狀態。

外圈收到開發題公開檔案、過濾後的呼叫程式與驗收結果。主機保留 `exposure.json`。保管人只提供已核准的開發資料、父版、`proposal.json` 與 `candidate/` 給獨立審核者。檢查程式碼是否可重建且正確，拒絕私有內容、按題查表和答案。自動格式過濾無法辨識全部語意。僅接收可審閱的 UTF-8 文件及原始碼，辨識檔名、權限及內容變更。決策 JSON 包含下列欄位。

- `candidate_sha256` 與交付相同、`action` 為 `approve` 或 `reject`、`reviewer`、`rationale`、`human_seconds` 與布林 `human_solution`。
- 通過需 `isolated`、`reproducible`、`correct`、`no_leakage` 全為 true。不得修改已封存的候選。固定題單模式退件或未改動即停止，保留成本。人工加入解法的版本與後代排除於主要對照。

```bash
taskset -c "$CHECK_CPUS" "${ctl[@]}" review --decision "$DECISION"
# 通過且產生新快照時，逐階段執行 prepare 與 step。完成所有預定評測後才可鎖定。
taskset -c "$CHECK_CPUS" "${ctl[@]}" lock --disclosures "$DISCLOSURES"
taskset -c "$CHECK_CPUS" "${ctl[@]}" report
```

`DISCLOSURES` 是家族到洩漏說明的 JSON 物件，無洩漏為 `{}`。鎖定後才產生私有 `results.json`，可在保留的登錄主機及相同工具版本重跑 report 重播驗收。主比較取最後符合資格的版本與起點，固定題單另列鄰版。另列未配對點、家族標準誤與重複波動。家族不足時只解讀逐族結果。訂閱差額含帳號其他活動，跨週或無法取得為缺值。記錄容器 CPU 秒與共享 GPU 採樣，無法歸屬的 GPU 秒和不完整 token 保留缺值。服務端權重不可直接核實。能力觀察與實測收益另列。

## 介面

沿用 E3 的固定工具映像作基底。原策略說明由唯讀的中性資源檔覆蓋，固定工作區入口是 `/work/INDEX.txt`。內圈使用 `run_python`、`submit`，外圈只有 `run_python`，啟用助手時主模型另有 `delegate`。模型自行讀取 `/work/environment` 下的低位階文件。固定 app-server 隔離、上層指令與原生上下文壓縮。與 Freehand 的差異包括領域工具、動態工具介面、無可編輯原生歷史及只回報剩餘時間。外圈只能交付此目錄的內容，沒有正式提交入口。各場次重新複製檔案。
