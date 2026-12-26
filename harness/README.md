# 開發批次

**E 系列已[停止派題](../docs/e3-results.md)，不續派、不補跑。** 目前的工作見[任務總表 #142](https://github.com/swear01/aig-lab/issues/142)。純軟體搜尋的用法見[目錄說明](../docs/structure.md#非-llm-基準)。

[Astra 自主研究](../docs/astra-run.md) 使用獨立入口。以下說明僅適用於 E 系列。

從 repo 根目錄執行。先讀[提案](../docs/proposal.md)、[執行規格](../docs/protocol.md)與[環境](../docs/environment.md#執行與驗收)。這個入口只做開發測試。正式配對仍需補足共用 token 配額、多深度、第二條驗收路徑與完整原生工具建置。

## 發題前

- 主機需要 Linux、cgroup v2、本機 Docker 及該批模型的用戶端。Pi、Claude Code 和 Codex CLI 依批次選用。先確認各模型路由、費用政策與機器上的可用核心。內圈只取得本題公開文字及離線容器的工具入口。
- [Astra 上限參考](../configs/batches/e3-astra.json) 需要已登入 ChatGPT 且支援 `isolatedDynamicTools` 的 Codex CLI（已驗證 0.179.0）。同機並行時，一般批次用[其餘三槽](../configs/batches/e3-explore-three-slots.json)。兩批各自準備參考檔、紀錄目錄與稽核。
- Astra 每次派題前（含首組與續跑）由 `codex app-server` 查詢 `account/rateLimits/read`。只有使用 ChatGPT 帳戶、允許一般用量、各視窗已用百分比都低於批次的 `subscription_stop_percent` 才派題。用量反映共用訂閱，執行中的組不截斷，單組可能跨過門檻。
- `batch.json` 的 `clients.codex` 記錄 CLI 版本。每次檢查將時間、可得的額度數字及派題決定附加至私有批次目錄的 `codex-quota.jsonl`，查詢失敗只記錯誤類型。
- 達上限或查詢失敗時，`progress.json` 記錄 `awaiting_quota_review: true`，派題器退出碼為 75。不要接續稽核或開下一批。用量恢復後按[續跑步驟](#開批與核對)執行 `--resume`，已完成結果保留，下一組派題前會重查額度。
- 核對 `$BATCH_CONFIG` 的模型、允許的回應 ID、強度、題序、時限、子代理上限、深度與映像。每組主模型與助手共用單一時限。使用原生 token 政策。題單、函數與目標深度由外圈先行審核。
- 將 `AIG_HOST_1` 匯出為指定主機的短名稱，只在該機啟動排程器。這台主機依設定的槽位處理完整題序。解析後的主機清單寫入私有 `batch.json`。
- `resources` 指向 [E0 GPU 資源檔](../configs/resources/e0-gpu.json)。各運算槽按 `cpusets` 上鎖，每槽必須恰好是共用同一個 L2 的無 SMT 核心組。槽位共用 GPU，排隊計時。檢查 `run.json` 的 `host`、`cpu_model`、`cgroup`、`cpu_interference` 與 `gpu_sampling`。整卡程序數與顯存峰值含其他使用者，兩者都只代表取樣瞬間所見。
- `$INPUTS` 需含 `cases/<id>/{task.txt,function.py,case.json}` 及 `cases.jsonl`。每列包含 `id`、`case`（完整規格）、`input_count`、`artifacts`（以 `task/` 開頭的相對路徑及 SHA-256）、`truth_sha256` 和 `normalized_truth_sha256`（各輸出列以 LF 連接，無末尾換行）。主機會執行已審核的 `function.py`。私有 `$TRUTH_DIR/<id>.truth` 只供主機使用。
- `$MANIFEST` 為已審核工具映像的 manifest，`id` 或 `image` 必須在允許清單內。核對 config digest 及逐層 RootFS DiffID，另存本機解析的執行 ID。依[原始碼映像](../docs/images.md)建置，保存 `manifest.json` 並核對 `configs/versions/<版本>/image.json`。

- 主機端 harness 一律用批次設定 `python` 指定的直譯器啟動（目前 `/usr/bin/python3`），啟動腳本寫完整路徑。login shell 的 `PATH` 可能先找到 Conda 的 `python3`。`harness.batch` 在直譯器不符時拒絕開批與續跑。`batch.json` 與每組 `run.json` 以 `host_python` 和 `host_verifier_python` 記錄實際路徑與版本。

## 混合核心 CPU 專組

僅登錄的 CPU 主機可採用[三槽設定](../configs/batches/e3-cpu-mixed.json)。先登入個人 Pi 與 Claude 訂閱，將 `$HOME/.local/bin` 放在 PATH 前端。依下節程序設定輸入和主機，以 `taskset -c 0-3 /usr/bin/python3 -m harness.batch` 啟動，模型容器由 Docker 另行綁核。[備份時段](../docs/environment.md#混合核心-cpu-專組)前停止派題，退出碼 75。時段過後，若尚未建立批次，重試原命令。若 `progress.json` 記有 `backup_pause`，改用 `--resume`，完成後才稽核。執行 `harness.compare` 或 `harness.versions` 時須指定 `--slot-type P` 或 `--slot-type E`。

[超額配置](../configs/batches/e3-cpu-overcommit.json)沿用相同的綁核及登入方式。記憶體不足且已排空時退出碼為 75，若已有 `memory_pause` 則用 `--resume`。記憶體恢復後再開，未建立輸出目錄時重試原命令。

從原三槽設定切換時，先停止派新題，等待所有已啟動組與工作程序結束。若舊段還有基礎設施失敗或未完整寫入的組，須先在原版續跑並重新排空。保留舊工作樹及輸出。用新工作樹執行以下命令，結果存於舊目錄下的 `segment-audit/`。舊段完成清單以實際 run 紀錄為準。

```bash
taskset -c 0-3 /usr/bin/python3 -m harness.cpu_segment --out "$OLD_BATCH" \
  --truth-dir "$TRUTH_DIR" --pinned-root "$OLD_TREE"
```

新上限另指定新輸出目錄，開批及後續續跑都加 `--continue-from "$OLD_BATCH"`。核對原批次及每個已完成組的雜湊。兩段的標籤應互斥，聯集須涵蓋完整題單。部分稽核與新段的用量、達標率分開統計。

## 版本與模型

每批從最新已合併的 main 固定 commit，選用當時最新凍結版的設定（如 [e3-explore.json](../configs/batches/e3-explore.json)）。外圈開發期間照常派題。各機在下一批切換到新凍結版，保留舊版紀錄作比較。環境文字與映像由 `configs/versions/<版本>/` 提供，共用任務敘述在 `configs/task.json`。

DeepSeek Flash 每組上限 1 小時，排隊照常計時。[獨占模式](../configs/batches/e3-explore-flash.json)與[共用模式](../docs/environment.md#flash-共用運算槽)分開比較。啟用共用模式時，先在一台主機將 `BATCH_CONFIG` 設為 [單槽三題設定](../configs/batches/e3-flash-pilot.json)，依下節開批。核對各組 `run.json` 的 `scheduling_mode`、`queue_wait_seconds`、`compute_seconds` 和 cgroup CPU 用量後，再用[四槽十五題設定](../configs/batches/e3-flash-shared.json)。實際並行組數受主機可用記憶體限制。

## 共用輪次

一般三模型批次用[共用輪次](../docs/protocol.md#共用輪次)。協調端與工作端都使用同一個已合併的乾淨 commit。啟動前先在兩端執行 `git fetch origin main` 並確認固定的 SHA，保留舊工作樹以便收回舊輪未完成的組。每台工作機依原有批次步驟準備本機映像、題目、真值表及與該機設定相符的參考檔。沿用個人計費設定，GPU 端只在工作機載入個人 API 環境變數，CPU 端使用已登入的個人訂閱。不要在命令列或佇列中放憑證。

在[設定](../configs/rounds/e3.json)指定的協調機執行一次 `activate`，每個工作端各開一條 `serve`。資料庫留在協調機的本機磁碟。每條連線是獨立程序，經由 SSH 標準輸入輸出交換訊息。工作端不要把日誌輸出到標準輸出。以下的 `$REMOTE_COMMAND` 是該主機已準備好的啟動命令，協調機本身也能以本機命令取代 SSH。

```sh
POLICY=configs/rounds/e3.json
QUEUE=/var/tmp/aig-lab/shared-rounds
taskset -c 0-15 /usr/bin/python3 -m harness.rounds --policy "$POLICY" activate --queue "$QUEUE"
taskset -c 0-15 /usr/bin/python3 -m harness.rounds --policy "$POLICY" serve \
  --queue "$QUEUE" --host "$HOST_SHORT" -- ssh -T -o BatchMode=yes "$SSH_ALIAS" "$REMOTE_COMMAND"
```

工作端在已固定的工作樹中執行下列命令。GPU 派題器使用 16–31，CPU 專組使用 0–3。每次連線用全新私有輸出目錄。只在原本的作業已排空、槽位可用時連入。嘗試目錄各自保存 `assignment.json`、預檢、批次與執行證據，模型看不到佇列內容。每模型首組按實際取得的題目核驗。經完整稽核才回傳成績。

```sh
taskset -c "$DISPATCH_CPUS" /usr/bin/python3 -m harness.rounds --policy configs/rounds/e3.json worker \
  --inputs "$INPUTS" --truth-dir "$TRUTH_DIR" --manifest "$MANIFEST" \
  --references "/var/tmp/aig-lab/refs/$REFS_ID.json" --out "/var/tmp/aig-lab/$BATCH_ID"
```

GPU 工作端若有專用試跑，只為空出的完整槽位重複指定 `--slot`，並將 `taskset` 限定在這些核心的聯集。例如保留 16–19 給 Astra 時，將 `DISPATCH_CPUS` 設為 `20-31`，在 `worker` 後加上 `--slot 20-23 --slot 24-27 --slot 28-31`。省略時使用原清單。不得拆分、重複或跨越已登錄的槽。若試跑佔滿其餘三槽，等它們結束再加入。CPU 專組維持三槽。

佇列會持續開輪並消耗模型用量，直到各主機排空、停批或換版。協調機使用系統時間計算到期，若時鐘大幅跳動，須核對活動中的租約和額外用量。每 15 秒續租，180 秒未續租可重派。工作端提前 45 秒停止未獲確認的工作。協調端建立 `$QUEUE/drain-$HOST_SHORT` 可讓單機停止領新題，待既有工作結束後移除標記再連線。若有資源、備份或基礎設施停批，檢查原始紀錄，條件恢復後另開新連線，原輪次由資料庫延續。切版時在新工作樹啟用新 pin。舊工作端在原輪全部派完後自行排空，再以新 commit 連線。若有舊輪待重派，用原 commit 重新連入，該版本不會再開新輪。

整輪報表位於 `$QUEUE/round-<輪號>/`，以 `summary.json` 為完成標記。若成績入庫後發布中斷，用相同協調端命令將 `activate` 改成 `export`，並加上 `--round <輪號>`。未收齊不發布。個別主機的工作目錄不適用舊版整批稽核指令。

## 開批與核對

指定新的私有目錄。以下命令會使用模型額度，僅在獲准後執行。

先為批次設定的題單產生私有參考面積 R（見[執行規格](../docs/protocol.md#reward-與正式比較)）。`$VBS` 是 IWLS 2026 官方發布的 `virtual_best_solver.tar.gz`。

```sh
taskset -c 0-15 /usr/bin/python3 -m harness.refs --config "$BATCH_CONFIG" --archive "$VBS" \
  --out "/var/tmp/aig-lab/refs/$REFS_ID.json"
```

```sh
taskset -c 16-31 /usr/bin/python3 -m harness.batch --config "$BATCH_CONFIG" \
  --inputs "$INPUTS" --truth-dir "$TRUTH_DIR" --manifest "$MANIFEST" \
  --references "/var/tmp/aig-lab/refs/$REFS_ID.json" --out "/var/tmp/aig-lab/$BATCH_ID"
```

預檢核對題目及工具。`batch.json` 的 `smoke.identity` 記錄主機、commit、映像、設定、資源與計費。若本機最近通過的首輪檢查吻合，`covered_by` 指向該批及其各組雜湊。否則 `first` 指定各模型在題序中的第一組，全部通過基礎設施檢查後寫入 `smoke-passed.json`。開批時派滿可並行的組數，首組照常計分，完成後隨時補派。

每題用全新容器。查看 `batch.json`、`checks.json`、`progress.json`、每組 `run.json` 的 `cgroup_start`、`cgroup`、`memory_events` 和 `infrastructure_errors`，以及 `summary.md` 與 `usage.csv`。工具程序失敗、環境故障及模型逾時分列。環境故障停止後續派題，保留已啟動各組的紀錄。

開發批次中斷後，用同一版程式、設定與輸入續跑。以 `--resume` 取代 `--out`，已正常結束的組不重跑（條件見[環境](../docs/environment.md#執行與驗收)）：

```sh
taskset -c 16-31 /usr/bin/python3 -m harness.batch --config "$BATCH_CONFIG" \
  --inputs "$INPUTS" --truth-dir "$TRUTH_DIR" --manifest "$MANIFEST" \
  --references "/var/tmp/aig-lab/refs/$REFS_ID.json" --resume "/var/tmp/aig-lab/$BATCH_ID"
```

用同一版程式及設定，在主機離線重驗。只讀取候選圖與工具紀錄，無須執行解題程式或解開工作區快照。

```sh
taskset -c 0-15 /usr/bin/python3 -m harness.audit --out "/var/tmp/aig-lab/$BATCH_ID" --truth-dir "$TRUTH_DIR"
```

## 版本比較

各批稽核完成後，指定兩版的批次設定與新的私有輸出目錄。重複使用 `--extra-e0 目錄` 或 `--extra-e1 目錄` 納入同版其他主機或批次的紀錄。`--e0-config` 是較早的一臂，例如 E0 或前一版；報告列出兩臂的 harness commit：

```sh
/usr/bin/python3 -m harness.versions "/var/tmp/aig-lab/$E0_ID" "/var/tmp/aig-lab/$E1_ID" \
  --e0-config configs/batches/e0-dev.json --e1-config "$E1_CONFIG" --out "/var/tmp/aig-lab/$COMPARE_ID"
```

輸出 `pairs.json`、`pairs.csv`、`summary.json` 與 `summary.md`。各組的主機與 CPU 型號見 `e0_runs` 和 `e1_runs`。有未配對或稽核不通過的組時，結束狀態為 1。

## 多機批次的紀錄回收

現行單機設定無須回收。若另行核准多機批次，兩端完成稽核後，使用該批次的設定檔和遠端主機短名稱，在接收端執行下列命令。兩端需有 rsync 及 SSH 連線。

```sh
/usr/bin/python3 -m harness.collect --config "$BATCH_CONFIG" --batch "$BATCH_ID" --host "$REMOTE_HOST"
```

紀錄放在同批次的 `hosts/<host>/`，旁邊另存逐檔 SHA-256 清冊。檢查本機副本後，重複同一命令加上 `--remove-verified`，只有兩端再次比對一致才會刪除對端紀錄。
