# agentq：小機器高併發 Agent 執行服務

2026-12-24。M1（執行核心）和併發伸縮已實作於 [`agentq/`](../agentq/)，以合成負載和小模型測過（見第 14 節）。標示 M2、M3 的內容尚未實作。文中數值都是未驗證的起始值，實際值只來自設定檔。

本服務不 import harness，harness 也尚未使用它。它不改變任何現行批次的規則。

## 1. 目標

在一台小機器（自有主機或雲端 VM）上，同時服務 20 個以上的研究 agent。核心數、並行數和 CPU 額度都由實際機器推算，參考規模為 8 個實體核心、64 GB RAM。不替 agent 專留核心，讓算力、RAM 和 LLM 額度依進展彈性分配。

**原則**

1. Agent 可以多開，重工作必須排隊。
2. CPU 不足時變慢，RAM 不足時不啟動。RAM 是唯一會主動擋下或終止工作的資源。
3. 錢包是軟限制：到額請模型收尾，再統計結果。
4. 等待期間不呼叫模型，排隊不算解題時間。
5. 優先發揮 LLM 的能力：算力額度用完時停止重運算，不停止思考。
6. 服務獨立存在，不修改 aig-lab，也不持有模型憑證。

**第一版不做**：跨機排程（可各自獨立跑一份）、swap、容器快照與複製、GPU 排程、執行結果快取、自動判斷題目內容。

## 2. 架構

```text
Runner（M2 之後）：開題、題目佇列、錢包、Codex / Claude、結果
   │ Unix socket
   ▼
Broker：job 佇列、RAM 帳本、時鐘（SQLite 保存狀態）
   │ 執行 adapter
   ▼
每個 agent 一個容器：工作區、前景工作、背景程序
```

- Runner 負責模型、題目和錢包，Broker 只懂資源和 job。模型登入憑證只給 Runner，不掛進容器。
- 第一版 Runner 與 Broker 放同一台，用不同帳號執行。執行機器上還有別人能取得 root 時，Runner 改放使用者自己的機器，經 SSH 轉送 socket，不開公開連接埠。
- 工具預設同步：Broker 扣住回覆，做完才回傳。
- 模型也可主動以 `background=true` 送出重工作，繼續推理。結果附在下一個工具回覆（M2），沒有其他事可做時再呼叫 `wait`。這段推理照常計時。
- Python、SQLite（WAL），加上 Docker 或 podman。能使用 rootful 容器 socket 等同 root，因此只開放給 Broker 帳號。

## 3. Job 流程

```text
收到 → 輕車道執行 ─────────────→ 完成 → 回報
          │ 變重
          ▼
        暫停 → 重佇列 → 取得 CPU + RAM → 繼續 → 完成 → 回報
```

| 項目 | 規則（數值皆為設定檔起始值） |
|---|---|
| 輕車道 | 名額依第 16 節推算（參考規模為 4 個），每個上限 2 核、2 GiB |
| 變重條件 | 累積 10 CPU 秒，或 RAM 達輕車道上限的 70% |
| 事先宣告 | 可帶 `mem` 和 `cpus`，直接進重佇列 |
| 重車道名額 | 保底數依第 16 節推算（參考規模為 2 個）。容器核心的使用率低於 `heavy_cpu_busy` 時，每秒最多多放一個，直到 `heavy_slots_max`；核心忙碌時，多放的名額在輪替時收回。RAM 帳本照常把關 |
| 重工作 RAM | 預設 8 GiB。依歷史峰值估計屬 M2 |
| 機器放不下的工作 | 超過整機可配額時立即回報原因，不無限等待 |

- **車道以整題的容器為單位**，因為 freezer 和 RAM 上限都作用在容器上。同題的多個 job 共用同一個車道名額，任一個需要更多資源時整題一起升級。
- 暫停使用整個容器的 freezer，恢復後從原處繼續，不重跑。暫停中的容器不接受 `docker exec`，因此 Broker 必須扣住該題其他工具呼叫，恢復後才送出。取消時先解除暫停再終止。
- 每個 job 注入 `AGENTQ_CPUS` 與常見函式庫的執行緒數設定。CPU quota 不會改變程式看到的核心數，不設定就可能依整機核心數開 worker。
- 排隊超過用戶端等待上限時回傳 `job_id`，保留原本的排隊位置，續等時不重排。
- 記憶體暴增可能快過取樣而先被終止。此時回報「RAM 不足，請宣告更大的 `mem`」，**不自動重跑**，因為程式可能已有副作用。
- 背景程序的工作屬於啟動它的 job。取消 job 時，依繼承的環境變數標記找出並終止全部後代。
- 主程序結束就回傳結果。若還留有背景程序，該題繼續占用車道、RAM 和 CPU 錢包，直到它們結束、被模型用 shell 終止，或題目結束。取消只適用於尚未回傳的 job。

## 4. CPU 分配

- 依第 16 節保留系統核心，其餘全部共用。本文的「核」指實體核心，CPU 秒指參考 CPU 秒。
- 閒置核心可借用。競爭時以權重分配，輕工作權重最高。
- 重佇列依等待時間選工作。放不下的大工作可被較小的工作超越，等待超過 10 分鐘後不再讓人超越。依快取期限和級別排序屬 M2。
- 重工作連續執行 10 分鐘且有人等待時，暫停讓出名額。暫停中仍占 RAM，若因此放不下等待者，就不讓位。

級別（M2）：

| 級別 | 該題累積 CPU | 待遇 |
|---|---:|---|
| 起步 | 0–60 秒 | 最高優先 |
| 加碼 | 60–210 秒 | Runner 回報進展後升級 |
| 深挖 | 210–1800 秒 | 持續有進展才保留優先權 |
| 撿剩 | 任意 | 沒有進展時進入，只用閒置算力，不終止 |

「進展」由 Runner 呼叫 `progress` 回報，例如通過獨立驗證或成績改善。

## 5. RAM 帳本

啟動或升級 job 前必須成立：

```text
輕車道預留（名額 × 每個上限）+ 閒置與暫停容器的實際用量
+ 輕工作開始時的用量 + 重工作的完整上限 + 新增需求 ≤ RAM 預算
```

- RAM 預算由設定檔指定，須先扣掉系統與 client。工作區若用 tmpfs，也算 RAM。
- `container.slice` 可讓所有容器進同一個 systemd slice。整體硬上限由主機管理者設在該 slice，作為帳本之外的第二道保護。
- 輕車道永遠預留，輕工作因此不會被重工作占住的 RAM 擋下。
- 暫停中的程序無法再配置記憶體，所以以實際用量計。恢復前必須重新取得完整額度。
- 執行上限是「開始時的用量 + 核可的 RAM」，由 cgroup 硬性執行，禁用 swap。
- 主機可用 RAM 低於停止線，或記憶體壓力（PSI）超過門檻：停止開題和放行。低於終止線：終止最近啟動的重工作，標為 `resource_killed`，不算模型失敗。
- 暫停中的工作占滿預算、誰都無法繼續時，放棄用量最大的一題的工作，讓其他題前進。
- 不單獨使用 `memory.high`，以免工作無限期卡住而不結束。
- 磁碟可用空間低於門檻時停止開題。

64 GB 參考規模的估算：系統 8、20 個 client 10、閒置容器 10、輕車道 8，剩約 28 GB，可放一個 16 GiB 加一個 8 GiB 重工作。client 與閒置容器用量是假設，正式使用前必須實測。

外部量測顯示，等待中的 agent 每個約增加：Claude Agent SDK 101–118 MB、`codex exec` 25 MB、共用一個 Codex app-server 時 1.3–1.9 MB。這些都不含工具和長對話，只能當下限；Anthropic 文件建議每個 agent 從 1 GiB 起估。Codex 的 20 題因此優先共用一個 app-server，代價是它當機會同時影響所有題目，M3 需比較分成 2–4 個程序的做法。

## 6. 計時

| 時鐘 | 定義 |
|---|---|
| 總時間 | 開題到結束的真實時間 |
| 排隊時間 | 沒有模型請求、沒有該題程序在跑，而且該題在等車道 |
| 解題時間 | 總時間減排隊時間 |
| CPU 秒 | 容器 cgroup 的累積用量，含背景程序與助手 |

- 該題還有程序在算時不停錶，避免以排隊換取免費算力。
- CPU 秒是主要預算。共享造成的變慢另以 CPU pressure 記錄，不從解題時間扣除。
- （M2）解題時間上限 2 小時、總時間上限 6 小時，只用來處理卡死和不肯收尾的情況。兩者都是未驗證的起始值。

## 7. Prompt cache（M2）

- 每個 agent 記錄 `快取期限 = 上次模型請求開始時間 + TTL − 安全餘量`。
- TTL 依模型設定，並以實際 usage 校正。若回報的寫入由 1 小時變成 5 分鐘，立即改用 5 分鐘並警示。
- 剩餘不到 10 分鐘時提高 job 優先權。
- 工具等待上限取「快取剩餘時間」與「用戶端已驗證的等待上限」中較短者。到時才回傳 `job_id`，由模型呼叫 `wait(job_id)` 續等，禁止短間隔輪詢。
- 用戶端逾時必須明確設定：Codex 的 `tool_timeout_sec`，Claude 的 `MCP_TOOL_TIMEOUT` 與 idle timeout。Claude 文件載明進度通知可避免 idle timeout，Codex 是否如此尚未確認。
- Claude Code 互動模式會把超過 2 分鐘的 MCP 呼叫自動轉到背景。設定 `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0` 關閉，由 `background` 參數統一控制，讓兩種 client 行為一致。
- 每次等待的上限為設定檔的 `hold_seconds`。Claude Code 實測單次等 55 分鐘可行，快取仍完整可讀，期間重啟 broker 也不影響；上限須小於 1 小時並留餘量。Codex 尚未驗證，先用 8 分鐘。
- System prompt 和工具定義在同一題內不得改變。變動資訊只放工具結果。
- 因排隊造成的快取重寫，記在系統帳，不記在該題。

## 8. 額度（軟限制，M2）

LLM 走訂閱。名目 API 價只作紀錄，不觸發任何動作。

| 單題額度 | 起始值 | 舊資料 30 題的最大值 |
|---|---:|---:|
| Output tokens（含 reasoning） | 60,000 | 20,125 |
| 模型請求次數 | 400 | 124 |
| 解題時間 | 2 小時 | 1,161 秒 |
| 參考 CPU 秒 | 1,800 | 3,030（2 題超過） |

| 事件 | 行為 |
|---|---|
| 單題 CPU 到額 | 通知一次「重運算已用完」。不接新的重工作，執行中的重工作和背景程序降為撿剩。模型繼續推理，仍可用輕工作和提交 |
| 單題 tokens、請求次數或解題時間到額 | 在下一個工具結果附上一次收尾訊息，請模型提交目前最佳結果 |
| 收尾期間 | 只能用輕工作和提交。不開助手 |
| 訂閱額度用盡或供應端限流 | 不再開題，進行中的題目正常完成 |
| 帳戶轉入付費超額 | 不再開題 |

- 訂閱用量由使用者自行控管，服務不設停止線，也不分配百分點。
- 絕不改用付費 API 或付費超額。
- **預設不向模型顯示倒數或 80% 提醒**，以免過早放棄。是否顯示屬實驗變因，由設定控制。
- 助手的 tokens 和請求計入母題。供應端錯誤重試和整題重跑不計入單題，另列系統帳。
- 60 與 210 參考秒只決定優先權，不觸發收尾。
- 開題時固定告知一次：本題的 CPU 額度（換算後的秒數），重運算有限，優先用推理縮小搜尋範圍。這段文字全題不變，不影響快取。
- 上表數值來自 Astra。Opus 先實測再訂。

## 9. 併發伸縮（M2）

已在小模型壓測的 runner（`agentq/agents.py`）實作。數值取自設定檔的 `scale`，`--agents` 改為固定數量。

目標是讓工作很快拿到資源，不是讓完成速度最大。因此依**排隊時間**控制，不看排了幾件：同樣排一件，前面可能是 10 秒或 10 分鐘的工作。排隊時間只算等車道、CPU 或 RAM，不含工作自己的執行時間。Broker 的 `GET /status?window=秒` 回報這段時間內的 p95（輕重車道分開算，取較長者）和目前等最久的一件。

- 從 `start` 個 agent 起步，每 `every_seconds` 檢查一次，不超過 `max`。第一次遇到上限前依 `grow` 的比例增加，之後改用較慢的 `grow_settled`。
- 加人需同時符合：現有名額已用滿、排隊 p95 不超過 `queue_low_seconds`、CPU 使用率低於 `cpu_busy`、RAM 帳本有空間、近期沒有限流。
- 有工作等超過 `queue_high_seconds` 時立即停止開題，直到它拿到資源；同時依 `grow` 的比例減少目標，不低於 `start`。前一次減少生效後才再判斷。
- 遇到限流時停止開題 `throttle_seconds`，目標減半，同一波只減一次。訂閱額度用盡，或重試後仍因限流失敗時，不再開題。
- 減少只影響開題，不終止現有 agent。每次判斷的依據寫入 `scale.jsonl`。
- 摘要列出兩個車道的排隊 p50、p95 和最長值，以及快取重寫的次數和 tokens。

快取期限從上次模型請求開始計，所以執行和排隊都會消耗。每次工具等待不超過 `hold_seconds`，到時模型會被叫回並更新快取，因此只要它小於期限，再長的工作也不會讓快取過期。Claude 訂閱實測寫入的都是 1 小時快取。

## 10. 復原與清理

- Broker 先把意圖寫入 SQLite，再操作容器。重啟後依紀錄讓容器回到應有的狀態。
- 每個 job 在容器內先以 `mkdir` 搶佔自己的目錄，成功才執行。重複發出的啟動因此最多執行一次。輸出和結束碼寫入該目錄。
- Job 狀態：`queued`、`starting`、`running`、`done`、`failed`（RAM 不足）、`resource_killed`、`cancelled`、`unknown`。`done` 表示程式已結束，成敗看結束碼。
- 結果不明時標 `unknown`，不自動重跑。Runner 送出 job 時附上自訂的 `key`，斷線後以同一個 `key` 重送會取回同一個 job。
- 容器消失，或容器操作連續失敗達設定次數，該題標為 `infrastructure`，其他題不受影響。
- 主機斷電可能遺失最後幾筆紀錄，但容器也會一起消失，該題同樣標為基礎設施中斷。
- 取消必須終止容器內的程序並確認已結束。只停主機端的 `docker exec` 不算取消。
- 題目結束時移除容器。Broker 啟動時清除沒有對應題目的容器。
- Agent client 崩潰，或執行機器消失時，該題標為基礎設施中斷。第一版不接續對話，整題以新的 task id 重跑。
- Broker 失聯時拒絕新工作，不繞過佇列直接執行。

## 11. 介面

HTTP over Unix socket，檔案權限 0600。能連上 socket 就能控制 Broker 的容器。

| 呼叫 | 用途 |
|---|---|
| `POST /tasks` `{id, image}` | 開題。`image` 是設定檔中的名稱 |
| `GET /tasks/{id}` | 時鐘、CPU、RAM、車道與每次等待 |
| `POST /tasks/{id}/jobs` `{key, argv}` | 執行並等待結果。可加 `cpus`、`mem`（MiB）、`background`、`wait`（秒） |
| `GET /jobs/{id}?wait=秒` | 查詢或續等 |
| `POST /jobs/{id}/cancel` | 取消 |
| `POST /tasks/{id}/usage` `{active}` | 回報模型請求開始或結束。tokens 屬 M2 |
| `POST /tasks/{id}/finish` | 結算並移除容器 |
| `GET /status?window=秒` | 車道、排隊時間、RAM、CPU 累積時間與是否放行 |

`progress` 屬 M2。

模型經 [`agentq/mcp.py`](../agentq/mcp.py) 使用 `shell` 和 `wait` 兩個工具。呼叫會扣到 job 結束，Broker 重啟期間自動重試。工具呼叫次數到上限時附上一次收尾訊息。

```bash
python3 -m agentq --config configs/agentq/smoke.json --state "$STATE" --socket "$STATE/sock"
python3 -m agentq.replay --socket "$STATE/sock" --scenario configs/agentq/load-smoke.json \
  --agents 6 --prefix try1 --out "$STATE/replay.json"
```

## 12. 每題統計

- LLM：input、cache read、cache write、output、助手、重試、名目成本、因排隊造成的重寫。
- 資源：CPU 秒、RAM 峰值、排隊時間、解題時間、總時間、CPU pressure。
- 預算：額度、實際用量、超支比例、哪項額度先到。
- 排隊：每次等待都記錄時間、原因和最後結果，成功與失敗的等待都要記。負載下降時同時檢查失敗數。
- 結果：**CPU 到額當下、LLM 到額當下最佳成績，以及收尾後成績**、收尾花費、結束原因。
- 機器（M2）：CPU 型號、實體核心數、換算係數、adapter。雲端 VM 另記機型、地區、vCPU、當時單價、開關機時間與結束原因。

共享模式的成績獨立成組，不與固定槽成績直接比較。

## 13. 驗收

使用合成負載，不呼叫模型。M1 狀態：✓ 有自動測試，△ 只在小規模或模擬容器測過，— 尚未測。

| 測試 | 通過條件 | M1 |
|---|---|:---:|
| 重播前 30 題資源軌跡，20 併發 | 對照組為兩個 4 核固定槽。共用同樣 8 核時吞吐至少 1.5 倍（模擬 1.73 倍），只用 6 核、保留 2 核時至少 1.2 倍（模擬約 1.3 倍） | — |
| 輕工作延遲 | p95 不超過單獨執行的 1.5 倍 | — |
| 40 個容器加記憶體暴增 | 主機 OOM 0 次，其他 agent 不受影響 | △ |
| 重工作公平性 | RAM 放得下時，等待超過 10 分鐘的重工作取得下一個名額，且沒有工作連續占用名額超過 10 分鐘 | △ |
| CPU 帳 | 與 cgroup 相差不超過 1% | △ |
| 在各狀態中斷 Broker | 無重複執行，無遺失結果，不明狀態有標示 | ✓ |
| 取消與背景程序 | 5 秒內無殘留程序 | ✓ |
| 暫停期間的平行呼叫 | 全部扣住並在恢復後完成，沒有錯誤傳給模型 | △ |
| 用戶端逾時後續等 | 不重跑、不失去排隊位置 | ✓ |
| 背景重工作 | 結果只交付一次，題目結束前沒有漏收 | — |
| 執行機器突然消失 | 已完成的結果都在機器外，進行中的題目標為中斷並可重派，沒有重複計分 | — |
| 平行編譯 | 實際 worker 數不超過分配的 CPU | — |
| CPU 到額 | 不再放行重工作，輕工作和提交仍可用 | — |
| 時鐘 | 前景、背景、排隊重疊時，結果符合第 6 節 | ✓ |


大規模重播和效能比較留到專用主機執行。

## 14. 里程碑

1. **M1 執行核心**（已實作）：輕重車道、RAM 帳本、時鐘、復原、Docker／cgroup v2 adapter，以及合成負載工具。
2. **M1b 專用主機**：podman／cgroup v1 adapter，補完第 13 節的大規模測試。
3. **M2 彈性控制**：分級加碼、額度、快取期限，使用假的 token 事件。併發伸縮已實作。
   基礎設施壓測可先用小模型執行，見下節。
4. **M3 真模型小測**：需使用者另行授權。先確認兩種 client 能承受長時間工具等待，再比較 CPU 額度與成績。

若 M1 的 RAM 或復原測試不通過，不進入 M2。

### 小模型壓測

[`agentq/agents.py`](../agentq/agents.py) 以個人訂閱執行多個 Haiku agent，解公開小題，只用來測基礎設施，結果不算研究資料。[設定](../configs/agentq/haiku.json)採極簡 system prompt，context 到 100K tokens 時壓縮。併發數依第 9 節伸縮。額度用盡就不再開題，偵測到付費超額或非訂閱計費時立即停止全部 client。

```bash
python3 -m agentq.agents --config configs/agentq/haiku.json --socket "$STATE/sock" \
  --out "$STATE/run1" --prefix run1 --total 40
```

每個 client 都會鎖定並改寫設定目錄裡的檔案。家目錄在網路儲存上時，同時執行多個 client 會互相卡住，也會影響其他使用者。此時以 `--client-home` 指定本機目錄作為 client 的 `HOME`，裡面放一個指向原本 `~/.claude` 的目錄連結即可沿用登入，不要複製憑證。每個 client 輪流鎖定的 `~/.claude.json` 則留在本機。

2026-12-23 在共用工作站以 4 核、8 GiB 測過 24 個 agent、72 題：途中強制終止 Broker 四次，題目全部完成且答對。這只證明排程與復原可用，題目很輕，不代表研究負載的吞吐。

2026-12-24 在專用主機以 [`dedicated.json`](../configs/agentq/dedicated.json)（容器用 22 核、RAM 帳本 160 GiB）和 [`haiku-large.json`](../configs/agentq/haiku-large.json) 測過，client 在另一台機器的 4 核上：

- 約 3 分鐘內由 8 個 agent 增加到設定上限 160 個，CPU 約用六成，模型沒有限流。
- 700 題沒有基礎設施失敗。排隊 p95 為輕工作 0.1 秒、重工作 11 秒，最長 16 秒。快取重寫 0 次。
- 另一次 500 題途中強制終止 Broker 六次，題目全部完成且答對。
- 160 個 agent 時，先變慢的是 client 端的 4 核，不是執行主機。

### 強模型試跑（Freehand）

[`agentq/freehand/`](../agentq/freehand/run.py) 沿用同一個 runner 與伸縮規則，讓 Opus 5.6 逐題直接解題。邊界與額度見[實驗環境](environment.md#直接解題試跑)。先驗隔離，再分兩段執行；同一目錄重跑會略過已完成的部分：

```bash
common="--config configs/agentq/freehand.json --broker-config configs/agentq/freehand-host.json --host HOST.json --socket SOCK --client-home DIR"
python3 -m agentq.freehand.isolation $common --out CHECK --prefix check --seeds 101 --first 1
python3 -m agentq.freehand.isolation ${common/freehand.json/freehand-check.json} --out CHECK2 --prefix check2 --seeds 1 --first 1
python3 -m agentq.freehand.run $common --out BATCH --prefix b1 --seeds 101
python3 -m agentq.freehand.run $common --out BATCH --prefix b1 --seeds 101 102 103 104 105
```

Opus 拒答的題由 Astra 補跑，`--client-home` 指向已登入 Codex 的 HOME。它可以在來源批次執行中就開始，陸續加入新拒答的題，來源批次全部結束後才會結束；`batch.json` 記下來源批次，以及選題是否已結束（`choice_ended`）。合併計分時，後面的批次整題取代前面的：

```bash
python3 -m agentq.freehand.run ${common/freehand.json/freehand-astra.json} --refused-in BATCH --out BATCH2 --prefix a1 --seeds 101 102 103 104 105
python3 -m harness.front_score score --config configs/baseline/score.json --best BEST.json --runs opus=BATCH both=BATCH+BATCH2 --out REPORT.json
```

第 8 節的額度已在這裡實作，只有兩點不同：助手不開放；CPU 到額時直接終止執行中的工作，而不是降為撿剩。

## 15. 執行 adapter

各主機共用同一套需求、介面、規則和映像，只有 adapter 不同。主機名稱、權限安排和憑證位置不寫在這個公開 repo。

| 每題需求 | 起始值 |
|---|---|
| CPU | x86-64。平均約 1.4 核，單一重工作最多 4 核，不保留專屬核心 |
| RAM | 常駐 1.5 GiB（client 1、閒置容器 0.5，皆為假設），重工作 8 GiB，最多 16 GiB |
| 工作區 | tmpfs 最多 10 GiB，已含在 RAM 內 |
| 中斷 | 可接受，整題重跑最多 2 次 |

每個 adapter 必須提供：建立、執行、暫停、恢復、終止、讀 CPU 秒、讀 RAM 目前值與峰值、設定 CPU 與 RAM 上限、列出殘留。缺少其中一項就不得宣稱通過驗收。

| 項目 | Docker，cgroup v2（M1） | rootful podman，cgroup v1（M1b） | 雲端 Spot VM（需要時才做） |
|---|---|---|---|
| CPU、RAM 上限 | `cpu.max`、`memory.max` | `cpu.cfs_quota_us`、`memory.limit_in_bytes` | 同 cgroup v2 |
| 測試狀態 | 真容器測過 | 真機測過（合成測試與模型任務） | 未實作 |
| 暫停 | 容器 API | 直接寫 `freezer.state` 並等到完全停住；`runc` 遇到受 CPU 配額限制的程序會太早放棄 | 同 cgroup v2 |
| 計量 | `cpu.stat`、`memory.peak` | `cpuacct.usage`、`memory.max_usage_in_bytes` | 同 cgroup v2 |
| 記憶體壓力 | PSI 加 `MemAvailable` | 只用 `MemAvailable` | PSI 加 `MemAvailable` |
| 中斷 | 可能當機或重開 | 可能當機或重開 | 隨時可能被收回 |
| 資料 | 本機碟 | 本機碟，不放網路硬碟 | 每題完成即送出 |

- **podman 的狀態（`--root`、`--runroot`、`--tmpdir`）放 tmpfs，不放傳統硬碟。** 每次建立、exec、暫停和刪除都會寫資料庫。同一台主機上 20 個容器同時操作，放傳統硬碟要 117 秒，單次 exec 中位數 6.7 秒、最長 35 秒並出現逾時；放 tmpfs 只要 2.8 秒，中位數 0.11 秒，沒有錯誤。40 個容器為 5.1 秒。容器與映像因此占用 RAM，主機重開後須重新載入映像。
- podman 預設讓每次 API exec 的監看程序多留 5 分鐘。在私有 `containers.conf` 的 `[engine]` 設 `exit_command_delay = 15`，避免累積數百個程序。
- 容器以非 root 執行，唯讀根目錄，無網路，移除全部 capabilities，禁止提權。
- 能連上 Docker 或 rootful podman 的 socket 等同 root，該 socket 不得掛進容器。
- 不使用無 root 的 cgroup v1 方案作主力：RAM 沒有硬上限，CPU 計量也有漏洞。
- 同一組對照只在一種主機上執行，不混用。不計時的驗收可在任一主機執行。

雲端 VM 的機型、地區、單價和核心數都是每次開機前查出的參數，不寫死：

1. 排除不符合需求、超過配額，或放不下目標 agent 數加一個最大重工作的機型。
2. 依每塊錢的有效運算量排序。有實測換算係數就用實測，否則用公開跑分。
3. 已花費加上本次最長執行時間的全部費用超過設定的總額時不開機。
4. 每台都設最長執行時間，到時刪除。
5. 同組鎖定機型與 CPU 型號。被收回後只等同款機器，等不到就整組重跑。
6. 沒有結果檔的題目就是未完成。報告須列出中斷率與中斷題目的已執行時間，因為長題較容易遇到收回。

## 16. 依機器推算

```text
實體核心   = vCPU ÷ 每核執行緒數（開機後讀取，不假設）
可用核心   = 實體核心 − clamp(實體核心 ÷ 4, 1, 2)
重車道名額 = max(1, floor(可用核心 ÷ 3))，再受 RAM 帳本限制
輕車道名額 = max(1, floor(可用核心 × 2 ÷ 3))；同時服務上百個 agent 時改用約等於可用核心數，並由預算扣除對應 RAM
agent 上限 = (RAM 預算 − 輕車道 × 2 − 預留給重工作的 RAM) ÷ 每題常駐 RAM
換算係數 k = 本機完成固定工作的 CPU 秒 ÷ 參考 E 核的 CPU 秒
單題額度   = 1800 × k
```

- RAM 預算是整機 RAM 扣掉系統保留（至少 8 GB），並受 adapter 的上限約束。重工作至少預留一個 16 GiB。
- agent 上限另受設定的 40 個和模型限流約束。Runner 移到別台時，每題常駐 RAM 可減去 client。
- 參考 CPU 是 i9-13900K / 14900K 的 E 核，沒有超執行緒。
- 固定工作使用不含題目的公開輸入，在全部執行緒滿載時量測。超執行緒會讓 CPU 秒隨鄰居負載變化，單獨跑的係數會低估用量。
- 同一對照組使用同一個 k。新 VM 的實測值偏差超過 10% 就不開題。
- 60 與 210 秒的級別門檻、10 CPU 秒的變重條件也乘上 k。

## 17. 設計來源

| 來源 | 採用 | 不採用 |
|---|---|---|
| [TideSand](https://github.com/TideSand/tidelet) | 工具執行前放行、背景降速、軌跡重播 | swap、回滾、root 服務 |
| [rigsem](https://github.com/AAyberkU/rigsem) | 學習同類工作的用量、以等待為主要手段 | 故障時直接放行 |
| [heavy](https://github.com/thatjuan/heavy) | 租約涵蓋整個程序群組、重啟後接回 | 固定執行時限 |
| [agent-throttle](https://github.com/lucasrosati/agent-throttle) | 開 agent 前檢查 RAM、用量報表 | 依測試工具名稱判斷 |
| [HiveMind](https://github.com/jayluxferro/hivemind) | 限流時降低併發 | 代理模型流量、到額終止 |
| [Inspect AI](https://inspect.aisi.org.uk/setting-limits.html) | 工作時間與等待時間分離 | 整套評測平台 |
| [SandWeaver](https://arxiv.org/abs/2612.11230) | 互動工作優先 | 叢集調度 |
| [loadmaster](https://github.com/ktanaka101/loadmaster) | 逾時後保留排隊位置、告訴工作可用核心數 | 每個專案手動設定權重 |
| [Turnstile](https://mcclowes.com/blog/2026/09/20/too-many-agents-one-mac) | 依歷史 RAM 峰值放行、前景優先 | 相同工作共用結果（第一版） |
| [agent-semaphore](https://github.com/panta82/agent-semaphore) | 所有子程序結束才釋放名額 | 自願使用、可繞過 |
