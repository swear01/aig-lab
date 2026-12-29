# Astra 自主研究執行手冊

**已停止（2026-12-29）。使用者決定停止，正式評測未完成，不再執行。** 封存的題目與部分結果維持封存，不用來下任何結論。資料原處封存，程式固定在 commit `4ed5954` 與 `8f9182c`，兩者都在 main 的歷史裡。本手冊只保留當時的程序。目前的工作見[任務總表 #142](https://github.com/swear01/aig-lab/issues/142)。

適用於[研究提案](proposal.md#astra-自主研究)、[執行規格](protocol.md#astra-自主研究)及[環境邊界](environment.md#astra-自主研究)。僅使用合併後乾淨的固定 commit。現有 E 系列仍用原本的 CLI 和配置，不可拿既有 high 成績當起點。

## 多機首輪

只在核准的同一個私有根目錄及乾淨合併版本使用 `harness.fleet`。控制器在 Athena，以配置第一槽綁定系統 Python，設定 AIG_HOST_1。工作端有同一路徑的凍結 worktree。每個階段獨立執行，控制器不會另開下一輪。

1. `register --input 先前已鎖定的研究根目錄` 只做一次。使用 `--root` 指定新的私有根目錄。確認其他主機未有未合併的暴露帳、各機個人訂閱身分及模板驗證紀錄。
2. `prepare` 凍結當前開發抽樣。執行 `development` 後先查 history.json 和各主機稽核。額度暫停退出 75。未知狀態不發新任務。用 `recover --input 事故紀錄` 核對中斷的指派，記錄 key、reviewer、reason，僅在確認基礎設施已修復時標記 repaired。已用完的外圈機會不得重跑。
3. `outer` 交付候選，`review --input 審核檔` 依原審核欄位及交付摘要決定是否納入。再用 `prepare` 生成評測，`heldout` 執行。評測資料禁止回流。
4. `lock --input 已披露家族的JSON陣列檔` 後，`report` 重算兩次。只有同輪探索性結果，本次無最終保留成績。

## 先選研究設計

**使用 `generate` 登錄自動題流。** [題流設定](../configs/research/stream.json) 繼承 [求解預算](../configs/research/batch.json) 與 [外圈設定](../configs/research/plan.json)，覆寫固定題單的分組與迭代。登錄後固定抽樣規則和輪數。每次凍結後由主機自動抽題，不需人工選題。

| 項目 | 每輪 | 3 輪上限 |
|---|---:|---:|
| 開發題 | 10 題，各解一次 | 30 次內圈 |
| 同輪評測 | 2 題，起點與當前版配對 | 12 次內圈 |
| 最終保留 | 研究結束後 3 題，兩臂各一次 | 6 次內圈 |
| 外圈 | 1 次 | 3 次 |

最多生成 39 道不同函數，含 9 個評測或最終保留家族。48 次內圈各 1,200 秒，加上三次外圈各 3,600 秒，最多 68,400 秒（19 槽時）。這是排定的模型時限總和，另計預檢、稽核及基礎設施中斷。訂閱可用量並無保證。小樣本只用於確認流程，不能據此推論廣泛收益。擴大樣本前先審查新設定、容量與額度上限，再另行登錄。

## 自動出題與驗收

使用一個可信的主機帳號操作。只把明確允許的內容送入內外圈容器，禁止掛載主機目錄、Docker socket、憑證、歷史對話或未來題目。主機操作員可讀主機資料，因此這是針對模型的隔離。操作員須避免以保留結果選版，接觸時依規格披露。

從乾淨、已合併的固定 worktree 執行。令 `STUDY` 為 `/var/tmp/aig-lab/` 下不存在的直接子目錄，`MANIFEST` 為已驗證的工具映像清單，`EXPOSURE` 為私有歷史暴露 JSON（`cases`、`families`、`truths` 陣列）。控制器另查本機歷史登錄、IWLS 與公開模板的正規化真值表雜湊。跨主機先合併歷史。確認訂閱、主機和配置槽可用。提供登錄檔不需要指定新題或保管人。

```bash
umask 077
export AIG_HOST_1="$(hostname -s)"
SLOT=$(/usr/bin/python3 -c 'import json;print(json.load(open("configs/research/batch.json"))["machines"][0]["cpusets"][0])')
ctl=(/usr/bin/python3 -B -m harness.research --root "$STUDY")
taskset -c "$SLOT" "${ctl[@]}" generate --exposure "$EXPOSURE" --image-manifest "$MANIFEST"
taskset -c "$SLOT" "${ctl[@]}" prepare
```

- `generate` 固定 [生成器](../configs/research/generator.json)、抽樣母體、開發與評測家族邊界、題位與預算。只保存不帶語意的識別碼，尚未建立具體題目。註冊與預檢均不呼叫模型。
- 每個新的開發或評測區塊在 `prepare` 才產生私有種子與具體函數。先抽不同家族，再抽位寬。用 CPU 隔離容器內的 Yosys 建立參考電路，主機逐輸入比對。超深與重複題保留排除原因。工具錯誤、語意不符或題源不足則停下，不以舊題補足。
- 兩臂共用同一次抽題。主機保存 `draws/` 下的抽樣證據、參考圖與題目。重試沿用原抽樣。外圈只能取得此前已核對的開發紀錄。模型可自行建立文件、演算法或研究用驗證器。
- 每輪依序為開發、外圈、環境審核、當輪配對。相同快照略過配對，退件不增加預算。最後才生成最終保留題。報告用 `evaluations` 分列每輪對照，只有 `primary` 使用最終保留題。額度視窗達 30% 或無法確認時停止新派題，不截斷在途執行，不轉用 API。

### 完成既有評測的單次訂閱授權

只有使用者明確追加訂閱授權、所有外圈已審核，且剩餘工作全是完整的封存配對時，才可從新配對的第一臂開始追加額度。預設門檻不變。從原登錄的乾淨工作目錄照常執行 `prepare`，只將授權範圍內的 `step` 改用另一個已合併且固定的乾淨工作目錄中的操作程式。它匯入原登錄版本的派題、模型、額度查詢、驗收與成本程式。

```bash
taskset -c "$SLOT" /usr/bin/python3 -I -B "$OPERATOR/harness/research_finish.py" \
  --root "$STUDY" --stage "$STAGE" --start "$FIRST_ARM" --runs "$TOTAL_REMAINING" \
  --stop-percent "$NEW_PERCENT" --reason "$APPROVAL"
```

每次只執行一臂。除當前階段外，參數及操作程式的 commit 必須相同。授權涵蓋起始臂到研究結束的所有剩餘 run，不能增加題數、槽時或模型、重抽或改走 API。新門檻套用於所有額度視窗，無法核對也停派。退出 75 時保留原進度，以同一指令續跑。每臂的 `subscription-extension.json` 及控制器歷史記下授權原因、範圍、新舊門檻、兩個 commit 和登錄摘要。`batch.json` 保留原設定，`codex-quota.jsonl` 記錄實際門檻。授權後所有續跑、鎖定及報告均須使用同一操作程式。將上述 `--stage "$STAGE"` 換成 `--lock "$DISCLOSURES"` 或 `--report`。程式會核對授權、每臂的實際門檻及歷史，呼叫原版鎖定或重播，另存 `subscription-groups.json` 供逐組分析。原版單獨執行不會核對追加授權。

### 歷史模式

先前的 `register --manifest ... --image-manifest ... --custodian ...` 接收已審核的固定題單，加 `--stream` 時依預先提供的順序切塊。它仍按原設計檢查不同的保管與審核角色。只有重播舊研究時使用該流程，不可將既有登錄切換為自動出題。

## 執行與交付

每次 `prepare` 成功後，執行一次下列命令。它會發出訂閱模型請求，只供已核准的研究。首組是正式樣本。程式不會自行推進至下一階段。

```bash
taskset -c "$SLOT" "${ctl[@]}" step
```

固定題單模式依序為起點開發、起點保留、外圈、審核、通過後新版開發與新版保留。退出 75 為額度暫停，恢復後重下同一 `step`。內圈中斷待主機操作員確認基礎設施恢復後，沿用原目錄續跑，完成紀錄不重跑。外圈開始後不得再領取同一筆預算，基礎設施中斷由主機操作員確認工作已停，執行 `close-failed-outer --rationale "$REASON"` 記錄事故，保留該次預算與已知耗時，停止研究後依下述程序鎖定及解封。只傳遞必要的基礎設施狀態。

外圈收到開發題公開檔案、過濾後的呼叫程式與驗收結果。主機保留 `exposure.json`。審核只使用已核准的開發資料、父版、`proposal.json` 與 `candidate/` 。自動題流允許同一個主機帳號審核環境。檢查程式碼是否可重建且正確，拒絕私有內容、按題查表和答案。自動格式過濾無法辨識全部語意。僅接收可審閱的 UTF-8 文件及原始碼，辨識檔名、權限及內容變更。決策 JSON 包含下列欄位。

- `candidate_sha256` 與交付相同、`action` 為 `approve` 或 `reject`、`reviewer`、`rationale`、`human_seconds` 與布林 `human_solution`。
- 通過需 `isolated`、`reproducible`、`correct`、`no_leakage` 全為 true。不得修改已封存的候選。固定題單模式退件或未改動即停止，保留成本。人工加入解法的版本與後代排除於主要對照。

```bash
taskset -c "$SLOT" "${ctl[@]}" review --decision "$DECISION"
# 通過且產生新快照時，逐階段執行 prepare 與 step。完成所有預定評測後才可鎖定。
taskset -c "$SLOT" "${ctl[@]}" lock --disclosures "$DISCLOSURES"
taskset -c "$SLOT" "${ctl[@]}" report
```

`DISCLOSURES` 是家族到洩漏說明的 JSON 物件，無洩漏為 `{}`。鎖定後才產生私有 `results.json`，可在保留的登錄主機及相同工具版本重跑 report 重播驗收。主比較取最後符合資格的版本與起點，固定題單另列鄰版。另列未配對點、家族標準誤與重複波動。家族不足時只解讀逐族結果。訂閱差額含帳號其他活動，跨週或無法取得為缺值。記錄容器 CPU 秒與共享 GPU 採樣，無法歸屬的 GPU 秒和不完整 token 保留缺值。服務端權重不可直接核實。能力觀察與實測收益另列。

## 介面

沿用 E3 的固定工具映像作基底。原策略說明由唯讀的中性資源檔覆蓋，固定工作區入口是 `/work/INDEX.txt`。內圈使用 `run_python`、`submit`，外圈只有 `run_python`，啟用助手時主模型另有 `delegate`。模型自行讀取 `/work/environment` 下的低位階文件。固定 app-server 隔離、上層指令與原生上下文壓縮。與 Freehand 的差異包括領域工具、動態工具介面、無可編輯原生歷史及只回報剩餘時間。外圈只能交付此目錄的內容，沒有正式提交入口。各場次重新複製檔案。

### 多機首輪耗盡後的補充工具

僅限[已修訂的配對補充](protocol.md#多機首輪的來源補充)。從原控制器乾淨工作樹執行，另指定包含補充工具的乾淨合併版 OP 和[私有來源根目錄](original-sources.md) SOURCE。保持原主機、系統 Python 和原設定槽位，沿用相同訂閱與額度檢查。

```sh
taskset -c "$SLOT" /usr/bin/python3 -I -B "$OP/harness/fleet_supplement.py" --root "$STUDY" --sources "$SOURCE" register
taskset -c "$SLOT" /usr/bin/python3 -I -B "$OP/harness/fleet_supplement.py" --root "$STUDY" --sources "$SOURCE" stage
```

register 先查原停止點、外圈和開發收據，固定增補種子及來源身分。stage 核對兩次重播，窮舉比對全部原語言設定，再從合格家族洗牌補充。確認成功才由原 fleet prepare 一次提交已存在的整組題，接著用上述工具的 check 核實原控制器已接收。失敗保留原件並停下核查，禁止換種子重抽。不可對此登錄重新執行原生成器補題。

依原流程 heldout、稽核、鎖定。補充工具 report 會呼叫原報告並另存分層結果，重做兩次比對。來源摘要、資格判斷、選樣順序及核驗證據留在私有 source-supplement/。控制器和工作端維持原版，模型看不到增補身分。
