# E0 開發批次

從 repo 根目錄執行。先讀[提案](../docs/proposal.md)、[執行規格](../docs/protocol.md)與[環境](../docs/environment.md#執行與驗收)。這個入口只做開發測試。正式配對仍需補足共用 token 配額、多深度、第二條驗收路徑與完整原生工具建置。

## 發題前

- 主機需要 Linux、cgroup v2、本機 Docker、已登入的 Pi 與 Claude Code。先確認各模型路由、費用政策與機器上的可用核心。內圈只取得本題公開文字及離線容器的工具入口。
- 核對 [e0-dev.json](../configs/batches/e0-dev.json) 的模型、允許的回應 ID、強度、題序、時限、子代理上限、深度與映像。每組主模型與助手共用單一時限。使用原生 token 政策。題單、函數與目標深度由外圈先行審核。
- 每台主機各啟動一個相同設定的排程器。兩邊均將 `AIG_HOST_1`、`AIG_HOST_2` 依相同順序設成兩台主機的短名稱。公開設定用變數保護機器識別，解析後的完整清單寫入私有 `batch.json`。各機依清單順序輪流取題，同題三個模型留在同一台，試跑則兩機都做同一題。
- `resources` 指向 [E0 GPU 資源檔](../configs/resources/e0-gpu.json)。每台四個 `cpusets` 各自上鎖，每槽必須恰好是共用同一個 L2 的無 SMT 核心組。槽位共用 GPU，排隊計時。檢查 `run.json` 的 `host`、`cpu_model`、`cgroup`、`cpu_interference` 與 `gpu_sampling`。整卡程序數與顯存峰值含其他使用者，兩者都只代表取樣瞬間所見。
- `$INPUTS` 需含 `cases/<id>/{task.txt,function.py,case.json}` 及 `cases.jsonl`。每列包含 `id`、`case`（完整規格）、`input_count`、`artifacts`（以 `task/` 開頭的相對路徑及 SHA-256）、`truth_sha256` 和 `normalized_truth_sha256`（各輸出列以 LF 連接，無末尾換行）。主機會執行已審核的 `function.py`。私有 `$TRUTH_DIR/<id>.truth` 只供主機使用。
- `$MANIFEST` 為已審核工具映像的 manifest，`id` 或 `image` 必須在允許清單內。核對 config digest 及逐層 RootFS DiffID，另存本機解析的執行 ID。可用 `python3 -m harness.images.make_cpu --help`、`python3 -m harness.images.make_gpu --help` 查閱打包參數。兩者需要本機基底映像及外圈已準備的預編譯檔，沒有從原始碼重建依賴。保留新產生的 manifest 與實際映像 ID。

## 試跑與核對

指定新的私有目錄。以下命令會使用模型額度，僅在獲准後執行。

```sh
python3 -m harness.batch --smoke --config configs/batches/e0-dev.json \
  --inputs "$INPUTS" --truth-dir "$TRUTH_DIR" --manifest "$MANIFEST" \
  --out "/var/tmp/aig-lab/$SMOKE_ID"
```

預檢核對題目及工具，逐模型只派 `smoke_case` 一題。每題用全新容器。查看 `batch.json`、`checks.json`、`progress.json`、每組 `run.json` 的 `cgroup_start`、`cgroup` 和 `infrastructure_errors`，以及 `summary.md` 與 `usage.csv`。工具程序失敗、環境故障及模型逾時分列。環境故障停止後續派題，保留已啟動各組的紀錄。

用同一版程式及設定，在主機離線重驗。只讀取候選圖與工具紀錄，無須執行解題程式或解開工作區快照。

```sh
python3 -m harness.audit --out "/var/tmp/aig-lab/$SMOKE_ID" --truth-dir "$TRUTH_DIR"
```

試跑完成即結束。另行核准開發批次後才可將 `--smoke` 換為 `--after-smoke "/var/tmp/aig-lab/$SMOKE_ID"` 並指定新的輸出目錄。會重新核對試跑，版本或設定改變需重新試跑。

## 收回紀錄

兩端完成稽核後，在第一台主機執行下列命令。第二台需可經 SSH 連線，兩端需有 rsync。

```sh
python3 -m harness.collect --config configs/batches/e0-dev.json --batch "$SMOKE_ID" --host "$AIG_HOST_2"
```

紀錄放在同批次的 `hosts/<host>/`，旁邊另存逐檔 SHA-256 清冊。檢查本機副本後，重複同一命令加上 `--remove-verified`，只有兩端再次比對一致才會刪除對端紀錄。
