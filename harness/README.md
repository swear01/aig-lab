# E0 開發批次

從 repo 根目錄執行。先讀[提案](../docs/proposal.md)、[執行規格](../docs/protocol.md)與[環境](../docs/environment.md#執行與驗收)。這個入口只做開發測試。正式配對仍需補足共用 token 配額、多深度、第二條驗收路徑與完整原生工具建置。

## 發題前

- 主機需要 Linux、cgroup v2、本機 Docker、已登入的 Pi 與 Claude Code。先確認各模型路由、費用政策與機器上的可用核心。內圈只取得本題公開文字及離線容器的工具入口。
- 核對 [e0-dev.json](../configs/batches/e0-dev.json) 的模型、允許的回應 ID、強度、題序、時限、子代理上限、深度與映像。每組主模型與助手共用單一時限。使用原生 token 政策。題單、函數與目標深度由外圈先行審核。
- 將 `AIG_HOST_1` 匯出為指定主機的短名稱，只在該機啟動排程器。現行設定由這台主機的四個槽位處理完整題序。解析後的主機清單寫入私有 `batch.json`。
- `resources` 指向 [E0 GPU 資源檔](../configs/resources/e0-gpu.json)。每台四個 `cpusets` 各自上鎖，每槽必須恰好是共用同一個 L2 的無 SMT 核心組。槽位共用 GPU，排隊計時。檢查 `run.json` 的 `host`、`cpu_model`、`cgroup`、`cpu_interference` 與 `gpu_sampling`。整卡程序數與顯存峰值含其他使用者，兩者都只代表取樣瞬間所見。
- `$INPUTS` 需含 `cases/<id>/{task.txt,function.py,case.json}` 及 `cases.jsonl`。每列包含 `id`、`case`（完整規格）、`input_count`、`artifacts`（以 `task/` 開頭的相對路徑及 SHA-256）、`truth_sha256` 和 `normalized_truth_sha256`（各輸出列以 LF 連接，無末尾換行）。主機會執行已審核的 `function.py`。私有 `$TRUTH_DIR/<id>.truth` 只供主機使用。
- `$MANIFEST` 為已審核工具映像的 manifest，`id` 或 `image` 必須在允許清單內。核對 config digest 及逐層 RootFS DiffID，另存本機解析的執行 ID。依[原始碼映像](../docs/images.md)建置，保存 `manifest.json` 並核對 `configs/versions/<版本>/image.json`。

## 探索批次

[e3-explore.json](../configs/batches/e3-explore.json) 與 e2-explore.json 只差 `version`，用於開發中的 E3。

[e2-explore.json](../configs/batches/e2-explore.json) 與 e0-dev.json 只差主機（`AIG_HOST_1` 指第二台）與 `version`。目的是在最新未凍結的版本上找下一批改進，不做正式量測。其他專案或建置佔用同機時，外部 CPU 干擾會讓耗時偏高，結果僅供開發。版本的環境文字（`environment.json`）與映像（`image.json`）在 `configs/versions/<版本>/`，題目陳述在 `configs/task.json`；批次設定以 `version`、`task` 指向它們。[e1-dev.json](../configs/batches/e1-dev.json) 與 e0-dev.json 只差 `version`，用於凍結的 E1 與 E0 配對。

[e0-dev-haiku.json](../configs/batches/e0-dev-haiku.json) 與 e0-dev.json 只差模型：只含 haiku（`claude-haiku-5-5`，強度 high），用來在各主機補 haiku 的 E0 基準，和同主機的 E3 以後各版配對。

[e0-dev-flash.json](../configs/batches/e0-dev-flash.json) 與 e0-dev.json 只差模型與時間：只含 DeepSeek Flash（pi 串流，`opencode-go` provider，強度 high），每組上限 1 小時。[e3-explore-flash.json](../configs/batches/e3-explore-flash.json) 是同一設定的 E3 版。Flash 自成一條進度線，在槽位空檔插入，可以落後；其他模型不等它。Flash 只和 Flash 自己的前後版本配對，兩臂須在同一台主機、用相同時間設定。改成 1 小時之前的 Flash 批次（20 分鐘）不和之後的配對。

## 試跑與核對

指定新的私有目錄。以下命令會使用模型額度，僅在獲准後執行。

先為批次設定的題單產生私有參考面積 R（見[執行規格](../docs/protocol.md#reward-與正式比較)）。`$VBS` 是 IWLS 2026 官方發布的 `virtual_best_solver.tar.gz`。

```sh
python3 -m harness.refs --config configs/batches/e0-dev.json --archive "$VBS" \
  --out "/var/tmp/aig-lab/refs/$REFS_ID.json"
```

```sh
python3 -m harness.batch --smoke --config configs/batches/e0-dev.json \
  --inputs "$INPUTS" --truth-dir "$TRUTH_DIR" --manifest "$MANIFEST" \
  --references "/var/tmp/aig-lab/refs/$REFS_ID.json" --out "/var/tmp/aig-lab/$SMOKE_ID"
```

預檢核對題目及工具，逐模型只派 `smoke_case` 一題。每題用全新容器。查看 `batch.json`、`checks.json`、`progress.json`、每組 `run.json` 的 `cgroup_start`、`cgroup`、`memory_events` 和 `infrastructure_errors`，以及 `summary.md` 與 `usage.csv`。工具程序失敗、環境故障及模型逾時分列。環境故障停止後續派題，保留已啟動各組的紀錄。

開發批次中斷後，用同一版程式、設定與輸入續跑。以 `--resume` 取代 `--out`，已正常結束的組不重跑（條件見[環境](../docs/environment.md#執行與驗收)）：

```sh
python3 -m harness.batch --after-smoke "/var/tmp/aig-lab/$SMOKE_ID" --config configs/batches/e0-dev.json \
  --inputs "$INPUTS" --truth-dir "$TRUTH_DIR" --manifest "$MANIFEST" \
  --references "/var/tmp/aig-lab/refs/$REFS_ID.json" --resume "/var/tmp/aig-lab/$BATCH_ID"
```

用同一版程式及設定，在主機離線重驗。只讀取候選圖與工具紀錄，無須執行解題程式或解開工作區快照。

```sh
python3 -m harness.audit --out "/var/tmp/aig-lab/$SMOKE_ID" --truth-dir "$TRUTH_DIR"
```

試跑完成即結束。另行核准開發批次後才可將 `--smoke` 換為 `--after-smoke "/var/tmp/aig-lab/$SMOKE_ID"` 並指定新的輸出目錄。會重新核對試跑，版本、設定或 R 檔改變需重新試跑。

## 版本比較

兩批都稽核完成後，指定各自的批次設定與新的私有輸出目錄。`--e0-config` 是較早的一臂，例如 E0 或前一版；報告列出兩臂的 harness commit：

```sh
python3 -m harness.versions "/var/tmp/aig-lab/$E0_ID" "/var/tmp/aig-lab/$E1_ID" \
  --e0-config configs/batches/e0-dev.json --e1-config "$E1_CONFIG" --out "/var/tmp/aig-lab/$COMPARE_ID"
```

輸出 `pairs.json`、`pairs.csv`、`summary.json` 與 `summary.md`。有任何一組未配對時，結束狀態為 1。

## 多機批次的紀錄回收

現行單機設定無須回收。若另行核准多機批次，兩端完成稽核後，使用該批次的設定檔和遠端主機短名稱，在接收端執行下列命令。兩端需有 rsync 及 SSH 連線。

```sh
python3 -m harness.collect --config "$BATCH_CONFIG" --batch "$BATCH_ID" --host "$REMOTE_HOST"
```

紀錄放在同批次的 `hosts/<host>/`，旁邊另存逐檔 SHA-256 清冊。檢查本機副本後，重複同一命令加上 `--remove-verified`，只有兩端再次比對一致才會刪除對端紀錄。
