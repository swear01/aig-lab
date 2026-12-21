# AIG 實驗環境與對照

[研究提案](./proposal.md) · [工具架構](./tools.md) · [題單](./benchmarks.md)

## 修改權限

**每一版（E0、E1、E2……）都可修改全部求解工具。** 凍結的是每題開始時的版本。主機提供唯讀版本與可寫副本，所有編輯、編譯、試跑與載入計入當題成本。

| 範圍 | 可做的事 |
|---|---|
| 解題工作區 | 任意新增、改寫、替換、停用工具。包括生成器、ABC、mockturtle、GPU 核心、Python 綁定、編譯腳本、搜尋器、工具文件、自用模擬器與本機評分估計 |
| 外圈開發 | 研究者與外圈 LLM 隨時可看全部實驗資料並改進未來版本的工具庫與文件，保存 patch、依賴、測試、重建方式與開發成本。可整批修改 |
| 主機評測 | 原始規格、隱藏測試資料、獨立驗收與計分、時鐘、配額、隔離及正式日誌由主機持有。修改提交客戶端不改變主機判定 |

各組提供當版求解器原始碼、標頭、離線相依與建置範例。開始前實測修改、重建、執行與回復。無法提供原始碼的元件須明列，正式配置不得宣稱其可修改。

## 只隔離內圈

外圈含研究者與外圈 LLM。內圈含本次解題 LLM、子 agent、程式與查詢工具。主機可共用模型登入，對話與工作區逐次獨立。

- 每題只發布該題函數與已凍結的通用工具包。不得直接掛載研究 repo、Git、主機 HOME、過去答案、外圈筆記、其他題目、模型記憶或歷史報表。共用文件、編譯快取及搜尋索引也須去除題解和按題檢索表。
- 外圈可讀完整紀錄和驗收資料。跨圈只允許審核後的通用工具與文件隨新批次發布。禁止以題號、函數指紋、查表或範例攜入既有解。記錄來源和版本差異。
- 發題前以測試標記檢查舊 run 的檔案、記憶、索引、外圈報告均無法由新 run 或子 agent 取得。核對掛載清單與版本雜湊，批次中嘗試更新外圈文件，確認當批內圈看不到。失敗即停止該配置。公開資料曾被模型預訓練接觸的可能性另列。

## 什麼時候清空 context？

**一次 run 是一題 × 一組 × 一版模型與工具。** 每個 run 開新 session。相同題目的另一組不能接續上一組的對話。

```mermaid
flowchart TD
    F["凍結模型、工具、提示與離線文件"] --> A["新 session A"]
    F --> B["新 session B"]
    X["同一輸入與預算"] --> A
    X --> B
    A --> C["A 的查詢、腳本、候選與 checkpoint"]
    C --> A
    B --> D["B 的查詢、腳本、候選與 checkpoint"]
    D --> B
    C --> E["結束後離線比較"]
    D --> E
```

| 範圍 | 保留什麼 |
|---|---|
| 同一題內 | 對話、摘要、自寫工具、失敗紀錄、候選圖。必要時壓縮 context，記錄壓縮事件 |
| 換題、換組或換版本重測 | 清空對話、子 agent、HOME、工作檔、可讀快取、候選與跨題記憶。載入指定版本的共用環境 |
| 外圈開發 | 可讀所有題目、過往與當前紀錄、候選、錯誤和分數。當批不可回寫，變更於下一批生效 |
| 事後歸因 | 可從相同決策前綴分支，隱去一筆回饋後重問。只用於診斷，不能當獨立成績 |

**自動壓縮上限。** 批次設定的 `auto_compact_tokens`（目前 400K）是各 client 開始壓縮 context 的上限；模型的 context window（各模型設定的 `context_window`）較小時，改用該模型本身的上限，不另設定。Claude Code 以 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 傳入，記在每次呼叫的 `client_env`；harness 先清掉操作者環境裡其他壓縮相關變數。Pi 在 context tokens 超過 `contextWindow - reserveTokens` 時壓縮，harness 把 `reserveTokens` 設為 window 減上限，寫進該次的 `settings.json`（`pi_settings`）。目前 luna 的 window 是 272K，小於 400K，所以沿用 Pi 預設。每組的 `run.json` 記下 `auto_compact`（上限、window、是否覆寫）。沒有這個欄位的舊設定，照 client 的預設執行。加入此設定前的批次，單次呼叫的 context 最高約 131K，沒有達到 400K，所以和之後的批次仍可配對。

若要研究連續學習，另設同順序的兩組。一組逐題清空，一組只帶入前題產生的工具與筆記。換順序複驗，另計維護成本。用開發題做，避免污染正式對照。

## 執行與驗收

```mermaid
flowchart LR
    R["主機 runner"] --> S["每次全新的 Linux 容器"]
    S --> M["僅允許模型 API"]
    S --> T["Python、LSILS、ABC、GPU aig"]
    T --> A["候選 AIGER"]
    A --> V["容器外獨立驗收"]
    O["原始函數、真值表或參考網表"] --> V
    V -->|結果與剩餘時間| S
```

- **資源**　每個運算槽由共用同一個 L2 的四個無 SMT E-core 組成，每個容器的記憶體上限為 16 GiB。獨占模式下每台主機四槽，每組全程占一槽。Flash 另可[按需共用運算槽](#flash-共用運算槽)。核心組、主機清單及時限來自[批次設定](../configs/batches/)，配額來自[資源檔](../configs/resources/)。派題前核對拓撲。
- **禁用 swap**　容器的 `--memory` 與 `--memory-swap` 同為資源檔指定的正值。啟動時另用 `--annotation 'org.systemd.property.MemorySwapMax=uint64 0'` 將 systemd scope 的 `MemorySwapMax` 設為零，避免重新載入 systemd 時放寬限制。每組仍核對核心的 `memory.swap.max` 為 `0`。
- **派題**　各主機獨立開批，依題序派發各模型的工作。一開始派滿排程與記憶體限制允許的組數，每完成一組就補派一組，不等其他模型完成首組。
- **GPU 共用**　批次設為 `shared`，所有槽位使用同一張 CUDA 卡，與其他運算程序分時共用。排隊計入時限。按批次設定的週期保存 `nvidia-smi` 的程序及顯存、整卡用量與利用率，列出樣本數、同時運算程序數峰值和顯存峰值。缺卡或查詢失敗即按環境故障停止，不改跑 CPU。各主機的 GPU 型號不一定相同（其中一台是 8 GiB 的 RTX 4060），跨主機彙整後可按主機檢查 GPU 效能差異。每次 `nvidia-smi` 查詢各有 `gpu_query_seconds` 的逾時，與取樣週期無關，因為主機負載高時查詢可能超過一個週期；逾時、非零結束碼或解析錯誤仍立即停止。每次查詢的耗時記入樣本，稽核列出每組最慢的一次。每個樣本及查詢失敗時另記主機負載平均（1、5、15 分鐘），稽核列出每組的峰值，方便追查停機原因。
- **CPU 干擾**　記錄主機、CPU 型號、`cpuset.cpus.effective` 與 `sched_getaffinity`。獨占模式下，將槽位各核心的 `/proc/stat` 忙碌 ticks 增量加總後除以系統時鐘頻率，扣除容器 `cpu.stat` 的 `usage_usec` 增量換算的秒數。差值為估計外部 CPU 秒數，除以同期經過秒數乘以槽位核心數得到占比。數值受計時粒度和取樣時差影響。核心鎖只協調本框架的工作。
- **批次內試跑**　`batch.json` 的 `smoke.identity` 記錄主機、commit、驗證過的映像摘要、批次設定（含模型與強度）、資源與計費設定的雜湊，以及各模型實際計費方式。只有這些資料與本機最近一次通過的試跑一致、通過紀錄也可驗證，才沿用並在 `smoke.covered_by` 註明來源批次。否則，在實際批次中逐一檢查每個模型最先派出的那一組，該組結束就檢查，結果照常計分。全部通過後寫入 `smoke-passed.json`，不另開試跑批次。
- **基礎設施檢查**　每組都要確認容器存活、cgroup 限制符合資源檔，並核對程序數與記憶體事件、工具與 Docker exec 錯誤、計費方式與 API 組織。沿用試跑也一樣。cgroup 探測讀取 `pids.peak`，主機需 Linux 6.1 以上。一旦發生基礎設施錯誤，立即停止派題，由監控程序中斷執行中的模型呼叫，保留紀錄供續跑，並另列錯誤。模型造成的記憶體耗盡（`memory.events` 的 `oom`、`oom_kill`、`max` 增加、呼叫期間 `oom_kill` 增加且結束碼 137／-9、`MemoryError` 或 `Cannot allocate memory`）依[協定](protocol.md)屬模型結果，只記錄不停批，稽核摘要列出每個耗盡記憶體的組。容器停止、限制值與設定檔不符、`pids.events` 的 `max`、Docker exec 錯誤仍是基礎設施錯誤。
- **主機直譯器**　批次設定的 `python` 是主機端 harness 的直譯器絕對路徑，必填。`harness.batch` 的 `sys.executable` 與它不同時，在建立輸出目錄前停止。`batch.json` 與每組 `run.json` 記下 `host_python`（`sys.executable`）和 `host_verifier_python`（`sys.version`）。
- **Codex CLI**　Astra 透過 `codex app-server` 建立短期隔離對話，先核對 ChatGPT 登入、解析後的模型和強度，拒絕模型回退。沿用 E3 的提示與 Claude 介面工具說明，只註冊 `run_python`、`submit` 及主模型的 `delegate`，仍由原有 bridge 在容器中執行。用量取累計計數的逐次差額。CLI 未提供逐次請求耗時，模型等待時間列為未知。
- **續跑**　中斷的開發批次以 `--resume <原輸出目錄>` 取代 `--out`，其餘參數不變。沿用原批次的試跑安排。派題前重新凍結一次批次紀錄，設定、harness commit 與來源雜湊、映像身分、client 版本、主機、GPU 裝置、參考面積、題目輸入和工具 manifest 必須與原 `batch.json` 完全相同（`argv`、即時 GPU 用量與計費快照除外），任一不符即拒絕。停批紀錄因此只能用產生它的那一版程式續跑。已正常結束（`auto` 或 `timeout`，且無基礎設施錯誤）的組沿用；出錯或未完成的組整個目錄移到 `aside/` 保留後重跑。`batch.json` 不改寫，每次續跑的時間、沿用與重跑的組別及原因追加到同目錄的 `resume.json`，稽核核對後列入摘要。移開的組不計分，但供應端重試與記憶體耗盡仍計入摘要的對應表格。
- **映像**　跨機映像身分以 config digest 相同且 RootFS 各層 DiffID 逐項同序相同為準。批次與每組紀錄另存當地 Docker daemon 的 `.Id`，它可能指向 OCI index、manifest 或 config。固定 Linux、GPU 驅動、[離線工具清單](./tools.md#離線工具清單)全部元件、相依套件與文件版本。預編譯 Python 綁定並測試同一程序內連續查圖。runner 存映像摘要、模型 ID、參數、硬體、種子、工具與輸入雜湊。
- **模型**　固定主模型、可選子模型與總 token 額度。允許自訂強度、子 agent 與自寫程式，所有分支共用預算，禁止所有分支選用 Fable 模型。發題只給任務與[工具索引](./discovery.md)。一次規劃組結束規劃後，連子 agent 也不能再呼叫模型。
- **隔離**　只掛載本題輸入和分組工具，禁止網搜、其他 run、競賽解答、Git 歷史及遠端工具。主機管理登入，沙箱不讀取帳戶憑證。驗收器只讀 AIGER，不執行 agent 程式。
- **計時**　從發題至驗收完成。包含推理、等待、編譯、CUDA 初始化、資料搬移和驗收。截止即停止整組，只採已驗收的實際圖檔。GPU 重播另計，不能補分。
- **驗收**　先查組合圖、位寬和 I/O 順序，再對原始規格做完整等價檢查，重算可達 AND 和輸出最大深度。反例、未決與超時分列。平台故障另列，模型錯誤與預算耗盡保留計分。
- **上線前驗證**　測試函數建圖、格式往返、修改後更新深度，以及故意翻轉一個輸出、交換輸出、超深、超時等案例。確認 [兩條獨立驗收路徑](./tools.md) 與 ABC 交叉檢查結果一致。
- **紀錄**　逐事件存工具參數、摘要、候選 ID、父圖、時間、token 與狀態。保存程式和實際 AIG。另計外圈人時、推理與運算成本。

### 混合核心 CPU 專組

[三槽設定](../configs/batches/e3-cpu-mixed.json)只適用於登錄的 CPU 主機。啟動前核對主機、線上核心、SMT 配對及 L2 拓撲。12–15、16–19 為兩個 E 核簇，第三槽用 4、6、8、10 四個 P 核，另鎖住其同核執行緒 5、7、9、11。保留 0–3 給系統和批次程式。容器沒有 GPU，沿用凍結映像，在模型提示中說明只能使用 CPU。

原設定三槽共用 22 GiB 總預算，按需配置實體記憶體。[每個容器](../configs/resources/cpu-mixed.json)硬上限 7509 MiB，餘 1 MiB 不分配，槽間不借額度，禁用 swap。實體記憶體另留至少 8 GiB 給系統。開批及啟動容器前，可用記憶體須分別容納全批或該槽的上限，並留 2 GiB 緩衝。執行期間定期記錄最低可用量，低於緩衝、或發生無本容器超限證據的 OOM kill，按基礎設施錯誤停批。只碰到自身上限的組保留記憶體事件。

只有這台登錄的 CPU 主機可改用[超額配置](../configs/batches/e3-cpu-overcommit.json)，三個容器的[硬上限](../configs/resources/cpu-mixed-12g.json)各為 12 GiB，含 tmpfs、共享記憶體及程序，禁用 swap。三槽合計上限高於實體記憶體。22 GiB 在這個模式用來計算各槽的平均份額，無法保證實際用量的總和。開批與派題改看主機當下的 MemAvailable，低於 8 GiB 時暫緩補槽，現有組結束時再判斷。

本設定將監測間隔調為 0.25 秒。低於 6 GiB 時，用量超過平均份額的組競爭同一把主機鎖。先取得鎖的組確認壓力仍在才中斷，直到容器移除才釋放。只有該組重排。若低於 2 GiB 安全下限，或有其他基礎設施故障，仍停批檢查。瞬間大量分配可能快過取樣。發生 OOM kill 同時有主機壓力或缺乏自身超限證據時，保守列為基礎設施問題。純粹撞到自身上限時按模型記憶體事件記錄。

每日台北時間 04:15–05:15 暫停派題。依時限及啟動、封存預算預先排空，避開 04:25 的備份。保留備份服務及排程。

### Flash 共用運算槽

只有 DeepSeek Flash 可在批次設定選用 `scheduling.mode = shared_compute`。每組仍在自己的容器中使用同一套工具、工作區、候選池快照與背景 Job。推理期間若無運算工作，容器只用 `idle_cpuset` 指定的一個 E-core，配額為 `idle_cpus`。

- **並行上限**　每台主機只開一個共用池。以 `MemAvailable` 扣除 `host_reserve_mib`，再按每個容器完整的記憶體上限算出可容納組數。此數與槽數乘 `agents_per_slot` 取較小值。啟動每個容器前再檢查當下可用記憶體，餘裕不足即停批。此檢查不預留實體記憶體，其他工作仍可能在檢查後增加用量。
- **取得與歸還**　主模型與助手的 `run_python`、`submit` 都能執行任意程式，執行前須取得四核槽位。主機依先到先服務順序分配，以 `docker update` 即時切換容器的核心與配額，更新時限由 `update_seconds` 指定。`delegate` 本身不占槽。工具返回後若背景程序仍在執行，同一容器繼續占用該槽，後續呼叫可共用。最後一個運算程序結束才切回閒置配額並歸還槽位。切回閒置配額失敗時，已無工作程序的容器歸還槽位並回報基礎設施錯誤。若到整組結束時仍有工作，保留槽位至容器清除，避免與下一組重疊。
- **計時與量測**　排隊和切換都計入原有一小時上限。`run.json` 記錄 `scheduling_mode`、累計排隊秒數 `queue_wait_seconds` 和占用運算槽的經過秒數 `compute_seconds`。實際 CPU 秒數另以容器 cgroup 的 `usage_usec` 增量除以一百萬計算。

## 主試驗

依[執行規格](./protocol.md)先完成 E0 Freestyle，從開發紀錄產生下一版（E1、E2……），各主機在下批切換到最新凍結版。在相同任務敘述、預算及修改權下，彙整所有主機的結果，與前一版及 E0 的既有紀錄比較。外圈可即時追蹤全部資料，不能更改當批配置或傳送提示給內圈。

## 延伸對照

另以相同工具組開關 ABC 執行檔，兩組共用獨立驗收器，記錄是否直接或透過 Yosys 呼叫 ABC。這項比較只量 ABC 指令的額外價值。

下表只測啟動時提供哪些現成功能。每組都能自行實作。

| 組別 | 現有引擎與自寫程式 | 結構查詢 | 批次重組 |
|---|---|---|---|
| A | 有 | 無 | 無 |
| B | 有 | 有 | 無 |
| C | 有 | 無 | 有 |
| D | 有 | 有 | 有 |

- **共同起點**　函數題各組都能執行規格、產生並載入 AIG。各組均有量測、驗收、相同的底層 ABC 與 GPU 指令。關閉的是現成介面，仍可自行實作，記錄重造成本。
- **資訊**　比較 B−A、D−C。若有效，再用同一查詢實作比較固定摘要和按需查詢。記錄讀取量、耗時，以及查詢後實際更改的候選。
- **行動**　比較 C−A、D−B。若只有 D 明顯改善，檢查模型是否需要先定位輸出，才用得上重組。
- **組合性**　固定相同底層運算與預算，比較只提供整套 mix 策略、提供同策略加可分開呼叫的小函式。看模型是否組成新策略並取得額外收益。
- **即時參與**　完整工具下，比較一次寫完可依量測分支的程式和途中可再次詢問模型。兩者使用同一輸入、時間及 token 上限。
- **ABC 對照**　從相同函數開始，另跑固定前端搭配 resyn2 或等時多流程，計入建圖時間。固定流程和參數在開發階段鎖定。跨後端只比較整套系統，硬體加速另用相同候選量測。

延伸實驗另列成本。單次結果報逐題配對差異，不據此宣稱模型表現穩定。

## 每組時間和推理紀錄

`run.json`、`usage.json` 和 `usage.csv` 的 `timing` 與 `inference` 由事件紀錄重算。計時上限和自主停止政策維持不變。

- `model_wait_seconds` 是主模型和所有助手的 API 請求時間總和。Pi 取回應的 `timestamp` 和 `durationMs`，Claude Code 取各 session 的 `duration_api_ms` 總計。缺項以 `lower_bound` 或 `unknown` 標示。
- `tool_seconds` 分列 `run_python`、`submit`、`delegate`，`tool_total_seconds` 為三者總和。中斷呼叫算至本組結束。委派可涵蓋助手的 API 和工具時間，累計秒數可能超過實際經過時間。
- `wall_seconds` 將經過時間拆成互不重疊的工具、模型等待與其餘開銷。工具區間取聯集，委派內的工作歸入工具。Pi 按主模型請求區間扣除重疊，只有總數時標為估算。無法拆分的部分保留空值。依據見 `wall_basis`。
- `served_models` 彙整主模型與助手訊息中的 `model`，排除缺值與 `<synthetic>`，再合併 Pi 的 `responseModel` 和 Claude 的 `modelUsage` 中的模型名稱並去重。Pi 即使沒有回傳 `responseModel`，仍可從訊息取得模型名稱。
- **供應端重試**　依[協定](./protocol.md#獨立判定)，重試政策取自批次設定的 `provider_retry`（`max_retries`、`base_delay_ms`），寫入 `batch.json` 與每組 `run.json`。
  - Pi 每次執行使用專用的暫存 agent 目錄（`PI_CODING_AGENT_DIR`），位置在輸出目錄之外，結束後刪除。目錄內的 `settings.json` 由 harness 產生：重試取自批次設定，provider 層重試設為 0，讓每次重試都出現在事件串流。`transport`、`httpIdleTimeoutMs` 與 provider 逾時沿用操作者的 Pi 設定。產生的設定存入各 client 的 `metrics.json`（`pi_settings`）。
  - `auth.json`、`models.json` 以符號連結指向原檔，不複製，所以憑證不會進入輸出目錄，權杖更新也會寫回原檔。
  - Pi 不會重試 Codex 的 `Request blocked.`。`harness/pi.ts` 只在錯誤字串完全相同時加上可重試標記，harness 記錄時會去掉這個標記。
  - `capture()` 收 `auto_retry_start`/`auto_retry_end`。只有同一請求在 `auto_retry_end` 成功後，才清除觸發這次重試的錯誤。
  - Claude Code 以 `CLAUDE_CODE_MAX_RETRIES` 設定上限，重試間隔由 CLI 自行決定，不受 `base_delay_ms` 控制。harness 記錄它的 `system`/`api_retry` 事件。
  - Codex CLI 自行控制重試間隔，harness 從啟動階段起按 `error.willRetry` 事件記錄並限制重試次數。初始化、帳號和對話建立請求收到成功回覆即視為恢復，模型回合要等到用量增加才算恢復，錯誤結束或超過上限則停批。
  - `run.json` 的 `provider_retries` 彙整主模型與助手的重試事件。Claude 的重試在下一則回應時記為成功，在錯誤結果時記為用盡。
  - 稽核摘要按模型列出重試成功、重試用盡的請求數與重試次數。未通過稽核的組（例如重試用盡而判為基礎設施錯誤）也計入。
  - `harness.compare` 只配對 `provider_retry` 相同的兩組，不同或缺值時判為 `environment_mismatch`。
- **E0 開發批次的重試**　加入 `provider_retry` 前的 E0 開發批次，Pi 讀的是主機上的全域 Pi 設定，實際啟用 agent 層與 provider 層各 6 次重試，但沒有記錄在批次或 `run.json`。provider 層重試不會出現在事件串流。Pi 的 agent 層不會重試 Codex 的 `Request blocked.`，所以這類錯誤照常判為基礎設施錯誤。之後的批次改用上述設定。
- **計費方式**　每個模型的 `billing` 是 `subscription` 或 `api`，只改設定就能切換。`api` 另指定 `api.key_env`（金鑰所在的環境變數名）與 `api.expected_org`；Pi 另指定 API provider（`api.provider`，例如 `openai`，不走 `openai-codex` 訂閱）。
  - 金鑰不寫進參數或檔案：Claude Code 以 `--settings` 的 `apiKeyHelper` 執行 `printenv` 取得；Pi 的 `auth.json` 改成 `!printenv` 指令。
  - 批次 preflight 和每組開始前都會用該金鑰查詢模型清單，比對回應標頭的組織（Anthropic 為 `anthropic-organization-id`，OpenAI 為 `openai-organization`），不符就判為基礎設施錯誤並停下。
  - Claude 的 init 事件 `apiKeySource` 在訂閱時須為 `none`，API 時須為 `apiKeyHelper`。
  - [configs/billing.json](../configs/billing.json) 記帳本位置、各帳戶預算與停止餘裕，以及官方單價。每組結束後依各請求的 usage 和單價估算花費，寫入私有帳本（不進 git）。帳本只放在共用的 home，所以只有能讀到它的主機會用 API；其他主機與預算用完（累計估算達到預算減餘裕）或額度不足之後，新的組自動改用訂閱，正在跑的組不中斷。API 回報額度不足時判為基礎設施錯誤，並在帳本記下該帳戶額度已用完；補充額度後，要刪掉帳本裡那一行才會再用 API。預算只在每組開始時檢查，同時進行的組可能稍微超出，停止餘裕就是為此保留。無法估算花費的組仍寫入帳本（`usd` 為空並附原因），並判為基礎設施錯誤。帳本有損壞的行時，所有 API 組都會停下，不會略過。
  - 計費方式不改變量尺（模型、強度、時間都相同），所以 API 與訂閱的組可以配對。`batch.json` 與每組 `run.json` 都記下 `billing`（要求與實際方式、帳戶、組織、改用訂閱的原因、估算花費）。
- Claude Code 以 `CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1` 執行，關閉在背景以小模型產生 session 標題的請求（見 [Claude Code 環境變數](https://code.claude.com/docs/en/env-vars)）。這個請求會讓 Haiku 出現在 `modelUsage`，被 `allowed_responses` 檢查判為基礎設施錯誤；請求是否在結果事件前完成並不固定，所以只會偶發。`modelUsage` 的檢查維持不變。
- `response_models` 保存回應提供的 `responseModel`，`provider_efforts` 僅列上游明報的強度。模型字串未必能識別實際路由，請求的強度也無法證明上游已採用。推理 token 數見 `reasoning_tokens`，完整性見 `reasoning_status`。

Pi 的請求區間需要同時具備有效的開始時間與持續時間。若串流中斷，仍保存已知的量測。若紀錄損壞導致統計失敗，`run.json` 會保留其他執行結果，在 `infrastructure_errors` 記下原因，並將 `timing` 和 `inference` 設為 `null`。
