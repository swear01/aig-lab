# Structure

| Path | Contents |
|---|---|
| `AGENTS.md` | Agent rules. `CLAUDE.md` is a symlink to it. |
| `docs/` | Research plan (`proposal`, `protocol`, `environment`), benchmarks, tools, families, plus these agent docs. |
| `configs/resources/` | Container resource profiles. The only source of CPU, memory, pids, tmpfs and GPU limits. |
| `bench/` | Host-side runner (`run.py`), multi-turn calibration (`loop.py`), resource loading (`resources.py`), exhaustive verifier (`verify.py`). |
| `configs/batches/` | The fixed yardstick of a batch (models, effort, time limits, depth, case order, resource profile, CPU slots, provider retry) and the research version it runs. |
| `configs/versions/` | One folder per research version (e0, e1, e2, ...): the pinned image (`image.json`) and all environment text shown to the model (`environment.json`). Versions share nothing. |
| `configs/task.json` | Common E-series task statement. |
| `configs/research/` | Astra model, task, inner and outer contracts, base plan, stream schedule and generator configuration. |
| `harness/research*.py` | Study registration, snapshots, private partitions, post-freeze Python/RTL task generation, stream scheduling, audit and sealed comparison. See the [runbook](astra-run.md). |
| `configs/baseline/`, `harness/baseline*.py`, `data/baseline/` | Non-LLM baseline: a Yosys/ABC search under CPU budgets, from reference RTL or from the truth table, and its calibration cases. |
| [`harness/`](../harness/README.md) | E0 development batch, model adapters, image packaging and offline audit. |
| [`agentq/`](agentq.md) | Standalone execution service for many concurrent agents on one host: light and heavy lanes, RAM ledger, clocks and recovery. Not used by the harness. |
| `agentq/freehand/` | Freehand pilot of [issue #88](protocol.md#寫程式與直接解題) on that service: batch runner, budgets, verified submissions, the packed search program, isolation check and image script. |
| `configs/agentq/` | Its host configurations, synthetic load, small-model stress test and the Freehand batch (`freehand*.json`). |
| `scripts/` | Generators, e.g. `generate_cases.py`. |
| `data/` | Public, checked-in data (IWLS widths, family audit). `data/unseen/` holds the 16 cases of issue #145, public since 2026-12-29. |
| `tests/` | `python3 -m unittest discover -s tests`. Docker tests skip without a local Docker and `python:3.12-slim`. |

Private run outputs live under `/var/tmp/aig-lab/<batch>/`, never in git.

## 推理強度配對

`python3 -m harness.compare BATCH_A BATCH_B --out NEW_DIR` 比對兩份已稽核的結果。同題、同模型、同主機及相同設定下的不同強度才計算差值，只用於同映像的強度比較。E0 對 E1 改用 `python3 -m harness.versions`，參考面積由 `python3 -m harness.refs` 產生，見[執行規格](./protocol.md#reward-與正式比較)。輸出為 `pairs.json` 與 `pairs.csv`。私有根目錄和輸出目錄都會解析符號連結，輸出必須留在私有根目錄內。

## 非 LLM 基準

`python3 -m harness.baseline` 對一題跑傳統工具搜尋，不呼叫模型（用法見檔頭，背景見 [issue #88](https://github.com/swear01/aig-lab/issues/88)）。`--start function` 用下面的轉換器從 `function.py` 產生多種架構當起點；`--start rtl` 從參考 RTL 出發，等於多給了電路結構；`--start truth` 只用完整真值表。

- 一次執行會在每個 CPU 秒數檢查點存下當時的 Pareto front（AND 數與深度），短預算和長預算因此來自同一次搜尋。跨過檢查點才完成的工作不算進該檢查點，紀錄裡的 `cpu_seconds` 是存檔時刻。短預算是長搜尋的中途成績，可能低估專為短預算調過的搜尋。正式比較短預算時，要另用該預算的設定跑。
- CPU 秒數取自整個容器，包含合成與建圖。每張圖都由主機的窮舉驗證器核對，深度上限依 `case.json`。圖超過驗證器的 AND 上限時記為 `unverified`，不算合格。
- 流程、預算與單次上限都在 `configs/baseline/cpu.json`。目前是草稿，還沒用公開的 IWLS 最佳值校準，結果不能稱為最強的非 LLM 方法。
- 短預算可另選 `configs/baseline/fast.json`（開發批次 `fast-dev.json`）。改用短流程、提高從前緣重啟的機率，讓搜尋多走幾步；偏重淺層，不取代原設定，深度寬鬆時可能反而較差。
- 選用的 CPU 精修：`python3 -m harness.baseline_polish --case CASE_JSON --truth TRUTH --graph GRAPH --max-ands LIMIT --out NEW_DIR`。只給已通過深度限制的單張圖。逐一翻轉 AND，用所有輸入找出會影響任一輸出的樣式；只在這些樣式上比對相同或反相的訊號。替代訊號不能更深。每次成功後用主機驗收器重驗，從頭搜尋直到沒有可替換的節點。這只能刪節點，不能合成新邏輯。每輪時間最壞與節點數平方及輸入樣式數成正比，請先依容量限制 AND 數。輸出 `result.aiger` 和 `run.json`（每步結果、耗時）；時間另計，不能回填原 CPU 檢查點。
- `python3 -m harness.function_aig` 直接把題目的 `function.py` 轉成起始 AIG，不需要 RTL，也沒有 LLM 或電路搜尋；用到的亂數種子固定，同樣的輸入會得到同樣的起點。做法是用符號整數執行函數，每種運算套固定電路樣板，`configs/baseline/function.json` 列出的樣板組合各產生一張。建圖時每個節點都帶著完整真值表，等於常數或既有節點的 gate 不會重建，因此多餘位寬與恆成立的條件會自動消失。每張都用完整真值表核對，`starts.json` 標出其中的 Pareto front。支援的語法見檔頭，不支援的會直接報錯。
  除了照函數翻譯，每題另外從完整真值表合成幾張起點：依低位輸入分組，相同的子函數只建一次，再遞迴合成各組的選擇條件。除法與開根號一次決定三位以上時，商的各位元並行選出。兩者合起來在 24 題沒看過的新題上確認，每題 600 CPU 秒（含翻譯）、五個種子：`front_score` 0.291 → 0.127，差 −0.164 [−0.279, −0.068]，17 題變好、7 題變差。改善集中在部分題目，約半數幾乎沒變。
  - 所有樣板都超過題目深度上限時，若輸入、輸出等寬，另從完整真值表檢查循環移位對稱性。若存在非平凡的同步旋轉，電路先選最小旋轉代表，再以每次至多兩位的 Shannon 分解合成代表上的多輸出函數，最後把輸出轉回原方向。只有達到深度限制且在驗收器面積範圍內的圖才加入起點（`truth: orbit`）。面積可能大幅增加，原有樣板仍保留。
- 樣板都不看題目名稱，也不限位寬。`function.json` 的每個鍵是一種結構選擇，沒用到的選擇不會重複建圖：
  - `adder`：漣波、固定前綴樹，以及 `timedN`。`timedN` 依各位元到達時間決定括號順序，最深可比最快做法多 N 層，用來省 gate。
  - `multiplier`：基數 4（每兩位元一列，共用一個 3x）、greedy 與 dadda。`square` 決定是否先合併 xᵢ 與 xᵢxᵢ₋₁。`timed`、`timed5` 先只算每個訊號的到達時間，用進位早一層、多一個 AND 的全加器求出最短時限，再把不影響時限的換回省 AND 的全加器；兩者差在每層允許的欄高。乘上最多兩個 1 位元的常數只用移位和一次加法。
  - `comparator`：漣波、平衡樹，以及依到達時間排序的 `timed`。
  - `quotient_bits`、`root_bits`：除法與開根號一次決定幾個位元，所有倍數同時比較再選。1 是逐位元做法。字串列出由高到低各次的位元數，最後一個數字重複到結束，例如 `"3-2"` 先決定 3 位，之後每次 2 位。位元越多越淺也越大；`root_bits` 不小於根的位寬時，直接和各個平方數比較。
  - `multiples`：一次決定多位時怎麼減倍數。`shared` 先算好各倍數；`direct` 把倍數拆成帶正負號的 2 的次方，用進位保留加法直接併入餘數，較淺但較大。
  - `divisor`：除以常數時逐位做，或乘上捨入的倒數（位數取到對所有可能的被除數都精確）。商最多是 1 的除法只跟隨別處的選擇；倒數法的圖若都比同深度或更淺的最小圖大兩倍以上，就不再試較慢的 `timed` 乘法。`residue` 是倒數做法的餘數：`product` 用 x 減商乘除數；`folded` 把高位查表換成它的餘數再加回低位，重複到一張表可以收尾。
  - `chain`：連續 XOR 照原順序，或切成 2、4 個一塊讓各前綴共用；`timed` 依各項到達時間排出最早完成的樹，同樣早時保留最長的共用前綴。`select`：查表與移位先看最低或最高位元。
  - `modular`：乘積對質數取餘數。`logarithm` 先查各因數的離散對數，把指數相加再查回結果，0 另外處理；底數與指數的互質分解都由程式算出。`exponent` 決定指數的各部分用 one-hot 或二進位；`inverse` 是否把正負號分開，表格減半；`operand` 是否把一個運算元拆成高低兩半分別查表。
  - `carry_save`：除以常數取餘數時，高位先換成餘數，用進位保留加法併回低位，數字表示給出每欄剩幾位才停，最後才真的相加。只和倒數法一起用。
  - `plane`、`outer`：兩組 one-hot 訊號合成輸出的方式。`trees` 各自建 OR 樹，`shared` 先建最多輸出共用的配對；`outer` 決定哪一組先合併。
  - `exchange`：同一對數取較小和較大者時，`together` 從最高位同時比較和交換，高位不必等低位。
- 另有三種只看真值表的起點，不必列在樣板裡，設定值都在 `function.json`：
  - `partition`（`harness/partition.py`）：找出把輸入分成兩組、使「效果相同的設定」最少的分法，各組先算出屬於哪一類，再由兩邊的類別合成輸出。類別有順序時也試「大於等於第 k 類」的門檻訊號。類別對數超過 `cells` 或超過全部輸入組合的 `share` 倍就不建；圖比最小起點大 `size` 倍以上也放棄。
    它的圖很淺但很大，會佔掉短搜尋的時間，所以 `function.json` 預設關閉（`splits` 為 0）。長預算請在 relay 設定加 `"templates": "configs/baseline/function-long.json"`，兩份設定只差這一項，以及下面的 `flat` 和 `overlay`。在 18 題開發題上，600 CPU 秒開啟多半變差，7,200 CPU 秒平均持平，但有 4 題能到更淺的深度；中間的預算沒有量過。
  - `affine`（`harness/affine.py`）：輸出沿某些輸入方向只會固定翻轉時，先用 XOR 換座標，再對剩下的非線性部分找仿射子空間的覆蓋。
  - `symmetry`（`harness/symmetry.py`）：輸入旋轉時輸出跟著旋轉的函數，只用一部分輸入選代表、轉過去查較小的表，再轉回來。
  - `flat`（`harness/flat.py`）：挑幾個輸入當選擇訊號，其餘輸入分成兩組，每個輸出寫成兩組條件相乘後的總和，全部同時算好，所以很淺但 AND 較多。`tries`、`joint_tries` 為 0 就關閉。
  - `overlay`（`harness/overlay.py`）：把同一題的所有起點疊在一起，每個深度挑最省的組合，不急的輸出就用較小的電路。`passes` 為 0 就關閉。兩者都只在 `function-long.json` 開啟。在 56 題新題上，7,200 CPU 秒的平均成績變好，主要是因為能到更淺的深度；原本就到得了的深度，AND 平均反而較多。超過 16 個輸入（`inputs`）就不用，因為 18 個輸入已經要 23 GB 記憶體。
- `triggers.json` 記錄每題有哪些選擇建出過圖，包括後來被 `margin` 去掉的。
- 建圖時另有幾個恆等式：選擇訊號相同的多工器合併，兩個互補的移位因此變成一個旋轉；選擇訊號是 p ⊕ q 且其中一邊是 p 或 q 時改成多數閘；連續兩次交換合併成一次。
- `margin` 去掉太差的起點：AND 數比同深度或更淺的最小圖多出這個比例以上就不留。搜尋平均抽取起點，留太多會稀釋好的起點。
- `starts.json` 先列 Pareto front，再列其他圖。front 的順序是最小、最淺、中間，依此類推，讓前幾個搜尋工作從差異大的圖開始。
- 只比起點、不跑搜尋：`python3 -m harness.start_batch --config configs/baseline/starts.json --jobs N --out NEW_DIR`，輸出可直接交給 `front_score`，並記錄每題翻譯的 CPU 秒。repo 外的題目用 `--data DIR` 加入，`relay_batch` 也支援。
- 比較不同版本的翻譯程式接上搜尋後的成績時，在 relay 設定加 `"charge_compile": true`：翻譯用掉的 CPU 秒會從該題的 `cpu_seconds` 扣掉。`--versions` 的各版本共用同一批起點，不能用來比較翻譯程式；請從各自的 checkout 分別送批次。
- 量測後不採用的結構：Booth 與進位重編碼、逐列 array、wallace、nonrestoring 除法、restoring 逐位開根號、先用常數比較前幾位再逐位開根號、把多工器往輸入端推、選擇訊號晚到時先算好兩種結果再選、輸入重新排序後再依低位分組、平方的兩位元摺疊、乘法低位欄先收成一列。
- `configs/baseline/templates-calibration.json` 與 `templates-general.json` 用同一搜尋設定和三個種子比較樣板。後者的函數在 `data/templates`，不屬於校準題，用來檢查樣板是否通用。
- `python3 -m harness.baseline_batch` 依 `configs/baseline/calibration.json` 跑公開的 IWLS 2026 校準題。函數取自 [swear01/iwls-contest](https://github.com/swear01/iwls-contest/tree/1ebfa5f35acf33dbe0e786a65c9227e387a572d1/ref)，RTL 為本專案撰寫。參考面積依規則留在私有目錄，不寫進紀錄。這些題公開過，不能當評測題。

### ABC 與真值表重合成接力

`python3 -m harness.relay_batch --config configs/baseline/relay/dev.json --image IMAGE --cpusets CPUSET --out NEW_DIR` 只跑開發題，不呼叫模型。從 repo 根目錄執行；輸出放 repo 外。只使用已審查的本機題目和設定。每組 CPU 必須符合資源設定。各題只編譯一次，所有種子和模式共用起點。搜尋時保留所有架構，包含被支配的起點，供重啟抽樣。另存所有未被支配的圖，供 ABC 和重合成互相接力。工作執行緒也可暫時離開前緣，受 `growth` 和 `walk_steps` 限制。長跑調高 `wall_seconds`，單次 ABC 仍受 `flow_seconds` 限制。

- `short` 全部工作執行緒跑短流程；`mixed` 另以 `long_probability` 抽取原設定中短流程沒有的流程。這是同一接力排程器內的對照，不是舊版 CPU 秒檢查點。
- 其餘模式留下 `abc_workers` 個執行緒跑混合流程，其餘做精修。`delete` 只刪節點；`greedy` 可用一或兩個新 AND 但必須淨縮小；`neutral` 也可等大；`walk` 還可暫時增大。後兩者僅在本次視窗未找到縮小操作時採用備選改寫。
- 對每個目標，在全部輸入樣式上翻轉訊號並重算扇出。只有影響任一輸出的樣式需要符合原值。要合成 `a & b`，先篩出覆蓋所有必須為 1 的樣式的正反相訊號，再配對檢查兩者不可同時涵蓋任何必須為 0 的樣式。`c & ~(a & b)` 則在 c 為 1 的樣式上反相求解。依新增層數限制因子深度，避免迴圈且不加深原圖。這不是全域窮舉：`targets`、`divisors`、`outer_literals` 限制每步候選數。
- 前緣可以保留超深的取捨點，但主機逐圖完整驗證，僅深度合格者可計入該上限。`python3 -m harness.relay_summary NEW_DIR --depths 32 48 64` 輸出各深度的每個種子、範圍與中位數。缺任何種子就不報中位數。CPU、搜尋牆鐘和含容器啟停的時間各自加總，不含主機建圖及驗證；並行批次的總歷時不能直接用加總值代替。跨深度列不要重複加計。同種子仍受排程順序影響。

### 在 Podman 或 cgroup v1 主機上跑接力

預設是 Docker 加 cgroup v2。其他主機必須在命令列指明，程式不會自動偵測；選擇會記入 `batch.json`。主機端需要 Python 3.12 以上。

```sh
python3.12 -m harness.relay_batch --config configs/baseline/relay/host-check.json \
  --container "podman --root STORE --runroot RUN" --cgroup v1 --whole-cores --start-gap 5 \
  --image IMAGE --cpusets 4-5,28-29 6-7,30-31 --out NEW_DIR
```

- `--container` 是容器程式與它的全域參數。cgroup v1 的硬上限需要以 root 執行 Podman。
- `--cgroup v1` 從各控制器讀 CPU 秒、cpuset、記憶體上限與峰值、記憶體不足事件及 pids，換成 v2 的欄位名稱，再用同一套檢查核對。缺檔案、缺欄位、沒有 swap 計量或上限不符都會報錯。v1 只記錄被終止的程序數，所以 `oom` 與 `oom_kill` 相同。另存搜尋程序自己的 CPU 秒 `process_seconds`；容器讀數不得低於它。
- `--whole-cores` 要求每個 slot 包含所用實體核的全部執行緒。先看 `/sys/devices/system/cpu/cpu*/topology/thread_siblings_list`，不要把同一核的兩個執行緒分給不同 slot，也盡量不要讓 slot 跨 L3。兩個執行緒共用一核時，每 CPU 秒的工作量較少，不能和無 SMT 的核心直接比較 CPU 秒。
- `--start-gap` 是兩次容器啟動的最短間隔秒數，供磁碟較慢的主機使用。
- 用 `docker save` 和 `podman load` 搬映像檔後，ID 可能不同：使用 containerd 儲存的 Docker 顯示 manifest 雜湊，Podman 顯示 config 雜湊。以 manifest 內的 `config.digest` 核對 Podman 的 ID。
- slot 數乘以記憶體上限，加上要保留給主機的記憶體，不可超過實體記憶體。映像檔若放在 tmpfs 也要計入。
- `host-check.json` 是新主機的短測試，不是比較用的批次。

### 多個搜尋共用一組核心

`--pool` 取代 `--cpusets`：同時跑固定數量的搜尋，每個都可用池內任何核心，由核心排程器分配。輸出格式不變，`front_score` 可直接讀。

```sh
python3 -m harness.relay_batch --config configs/baseline/relay/pool-check.json \
  --pool configs/pools/smt24-shared.json --image IMAGE --out NEW_DIR
```

- 池設定檔列出可用與禁用的 CPU、同時工作數、容器記憶體上限總和，以及必須留給主機的記憶體。欄位見[檔頭](../harness/pool.py)，全部必填。故障隔離或保留給別人的核心寫進 `forbidden`；池碰到它們、含離線 CPU 或只含半個實體核都會報錯。
- 不同 worktree 的批次可以同時送進同一個池，只要池設定內容完全相同。工作名額是全機共用的，合計不會超過 `jobs`。每批一次只排一個工作等名額，所以各批大致輪流取得名額。設定不同但核心重疊的池，以及綁核心的批次，會被拒絕。
- 額度以 `cpu_seconds` 計，使用池時必填。`wall_seconds` 只是安全上限，要留足餘裕：先碰到牆鐘會讓該批失敗。ABC 的 `flow_seconds` 仍是牆鐘，核心越擠，單次流程能用的 CPU 越少。
- 比較新舊版本：加上 `--versions old=CHECKOUT new=CHECKOUT`。同題同種子的各版本相鄰啟動，並輪流先跑。兩邊共用目前程式建立的起始圖和同一份設定，只有容器內的程式不同。各版本寫到 `NEW_DIR/<label>/`，可直接交給 `front_score`。
- 每個 `run.json` 有 `cpu`、`wall` 和平均核心數 `mean_cores`。`throughput.json` 有每小時完成數與池的 CPU 使用率；多批共用時只算自己這批。
- 專用與共用、不同同時工作數的成績不要混在同一組比較。
- 同時工作數先用「池的執行緒數 ÷ 每個搜尋的執行緒數」。2026-12-24 在 24 核 SMT 主機上，以 40 個執行緒跑 4 題 × 16 種子 × 60 CPU 秒，每種方式兩次的平均：

| 原生搜尋 | 每小時完成 | CPU 使用率 | ABC 逾時 |
|---|---:|---:|---:|
| 專用 10 個 slot | 2025 | 84% | 244 |
| 共用 10 個工作 | 2010 | 84% | 260 |
| 共用 12 個工作 | 2116 | 88% | 314 |
| 共用 16 個工作 | 2195 | 91% | 420 |

  整條前緣的分數都沒有可辨識的差異。原生搜尋已用滿 4 個執行緒，超額開工作主要是填補啟動和收尾的空檔，搜尋越長好處越小，單次流程也越容易逾時。舊的 Python 搜尋只用到約 2.7 個，當時共用 16 個工作比專用快 45%（各跑一次）。

### 從長跑前緣接力

在 repo 根目錄執行，`SOURCE` 是先前完成的 `baseline_batch` 函數起點批次，`OUT` 要是 repo 外的新目錄。下列各設定請分開執行、分開存檔。

```sh
python3 -m harness.relay_batch --config configs/baseline/relay/front-dev.json \
  --source "$SOURCE" --image "$IMAGE" --cpusets "$SLOT" --out "$OUT"
python3 -m harness.relay_front "$OUT" --limit 64
python3 -m harness.relay_summary "$OUT" --depths 24 32 40 48 56 64
```

- `continue.json` 用混合 ABC 與原本的 `walk` 做對照；`front-dev.json` 用 `spread` 和 `joint`。兩者都從 `source_seed` 指定的最後一個檢查點開始，重驗檔案雜湊、完整真值表、面積、深度，保留所有取捨點。輸入 seed 和接力 seed 分開。各組 CPU 額度相同；`front-check.json` 另以較長額度複查部分開發題。
- 從函數起點直接長跑：使用 `front-long.json`，省略 `--source`。這是尚未校準的長跑設定，同一個容器內持續交替短、長 ABC 與精修，不必先完成一整批 ABC。若要改從既有 ABC 批次接力，請在設定中加入整數 `source_seed` 並傳入 `--source`。
- `cpu_seconds` 以容器整體 CPU 用量為準。過線後完成的工作不加入前緣；清理和在途工作可能使實際用量略高。先碰到牆鐘上限則標為未完成，不納入比較。保存圖之前的主機建圖與最後主機驗證不計入容器額度。
- `spread` 分別記錄 ABC、精修在各深度起點上花的工作執行緒秒數，重啟時優先選累計時間最短的合格點，平手取較淺者。沒有合格點時從最淺點嘗試。仍有部分重啟直接抽原始架構。這是排程用的時間估計，不是逐深度 CPU 帳單。
- `joint` 在同樣排程下抽樣共同輸入或共同下游的兩個獨立根節點。比較原圖、只翻第一根、只翻第二根、同時翻兩根對所有主輸出的影響。在第一根單獨改動會破壞輸出的位置，第二根必須同時修復；其餘位置依兩根共同翻轉或第二根單獨翻轉的可觀察性決定。每根可改成現有訊號或一個帶反相的 AND，兩個新訊號同時接回，均不加深。沒找到共同改寫就退回單根搜尋。
- `relay_front` 只在起點可達的整數深度上限上算 `gain`：每個 seed 先對各上限計算「原最少 AND − 續跑最少 AND」，再取平均，越大越好。另列最淺深度 `shallow` 與指定上限的最小面積 `area`。三者格式均為 [中位數, 最小, 最大]。沒有合格起點時不算增益；未全部達標時不報面積統計。不同深度的點不是獨立試驗。

### 整條前緣的評分

比較不同版本時用 `harness.front_score`，算法見[檔頭](../harness/front_score.py)，參數在 `configs/baseline/score.json`。深度 d 的權重是 1/d，範圍取 virtual best 前緣的最淺到最深深度；做不出來或超過 virtual best 兩倍的深度都算兩倍。0 最好，1 最差。

1. 各版本從自己的 worktree 用同一份 `configs/baseline/relay/screen.json` 跑，同一題同一種子要在同一台主機、同類 CPU 上配對。
2. `front_score best` 把所有參賽結果合成 virtual best；有公開最佳解的題可另加 `--archive`。
3. `front_score score` 輸出各版本分數，以及相對第一個版本的配對差與信賴區間。有任何結果優於 virtual best 時會報錯，須重建後全部重算。
4. 篩選勝出的版本用 `screen-confirm.json` 的新種子重驗，避免從多個改法中挑到運氣好的。短跑勝出不代表長跑也勝出，採用前再長跑確認。

信賴區間只反映種子的隨機性，不代表對其他題目的推論。virtual best 與報告可能含私有參考面積，只能放在 repo 外。

### 原生 relay 加速

以 `configs/baseline/relay/screen-native.json` 取代 `screen.json` 可跑相同題單、種子與額度的原生版。這是另一個搜尋版本，請勿混入同一輪。另有兩題五種子的 `speed-control.json`、`speed-native.json`，兩者都沿用長跑版的單次 ABC 上限。

- 指定 `native_flags` 時，批次在第一組核心上，用相同映像內的 g++ 編譯一次。輸出目錄保存原始碼、標頭與共享庫，`batch.json` 記錄映像、命令，以及原始碼、各標頭與共享庫的 SHA-256。編譯不計入每次搜尋額度，使用本機指令集的二進位檔不可跨機沿用。原生版支援 `walk`、`spread`、`joint`。
- `relay_native.cpp` 透過 ctypes 在 GIL 外解碼、模擬、篩選因子、配對、估算可刪節點與重新編碼。AND 真值以 64 位元字分段，未滿一字時重複輸入樣式。只重算翻轉後受影響的扇出。每個工作執行緒獨立持有記憶體和亂數狀態；n 個輸入時，真值表及暫存每節點合計最多約 16 × ⌈2ⁿ / 64⌉ bytes，20 輸入的大圖可能先耗盡記憶體，請勿把驗收器的格式上限當作可用容量。前緣仍由 Python 共享。候選順序與 Python 不同；相同種子不保證走相同路徑。
- `abc_workers` 決定 ABC 的核心數，其餘做重合成。設為 0 就完全不跑 ABC 流程，此時不能用 `short`、`mixed`。`run.json` 的 `sources` 記錄每條 ABC 流程和兩種重合成步驟（`single`；`joint` 先試雙根，不成再試單根，合記一筆）的執行次數、牆鐘秒、逾時、進入前緣的次數，以及 `gain`：該電路讓前緣各深度 ln(AND) 下降的量，以 1/d 加權，單一深度最多算 ln 2。`gain` 只算當下的進步，不算後續接力的功勞；比較設定仍要用 `front_score`。指定 `abc_session_flows` 時，每個 ABC worker 在有限次數內重用一個 ABC 行程。若直接沿用剛產出的網路，省去下一次讀入；切換起點則重讀。逾時、出錯或到達次數上限會重新啟動。沒有這兩項加速設定的舊設定檔維持原有執行方式。
- `walk` 區塊（選配）讓重合成改用 [`relay_walk.h`](../harness/relay_walk.h) 的常駐隨機走訪，說明見檔頭。每次呼叫走 `seconds` 秒，等大的改寫當場採用，回傳走過的最小電路，取代原本的雙根與單根步驟，在 `sources` 記為 `walk`。13 個輸入以上先在 4096 個抽樣輸入上找候選，每個改寫套用前仍以全部輸入核對。
- `--abc FILE` 以另外編譯的 ABC 取代映像內的版本，雜湊記在 `batch.json` 的 `abc_sha256`。執行檔須在同一映像內編譯；用了 `-march=native` 就只能留在同型 CPU 上：

```sh
docker run --rm --user "$(id -u):$(id -g)" -v "$BUILD:/build" --entrypoint bash IMAGE -c \
  'cp -a /opt/src/abc /build/src && make -C /build/src clean && make -C /build/src -j"$(nproc)" \
   ABC_MAKE_NO_DEPS=1 CC="gcc -std=gnu17" OPTFLAGS="-O3 -march=native" abc'
```

- 主機仍以 `bench/verify.py` 核對所有輸出。可在同一映像內指定 `AIG_RELAY_LIBRARY` 為編出的共享庫路徑，再跑 `python3 -B -m unittest discover -s tests -p 'test_relay*.py'`，對照隨機小圖的可觀察性、深度及配對判斷。每 CPU 秒吞吐量以 `run.json` 各 worker 的 `targets`、`short + long` 分別加總再除以 `cpu`；`windows` 是額外雙根視窗，不計入單根 target。

### 淺深度重合成

`configs/baseline/relay/screen-shallow.json` 和 `screen-native.json` 用相同題單、種子與額度，差別是多了 `shallow` 區塊；`screen-shallow-confirm.json` 換成重驗種子。有這個區塊時，容器改跑 `relay_shallow`，依 `schedule` 輪流執行接力與 `relay_shallow.cpp`。每階段在容器用掉該比例的 `cpu_seconds` 時結束，並把整條前緣交給下一階段。

- 引擎每次選一個目標深度，從前緣電路開始縮短過長的路徑。改寫方式有四種：重排連續 AND、對晚到訊號做 Shannon 展開、把割集改寫成依到達時間平衡的積之和，以及用零到三個閘重合成。每次採用「每修好一個關鍵閘所增面積」最小的改寫。
- 深度達標後回收面積：非關鍵閘可用掉時間餘裕，也接受等大的改寫。各目標深度分到的時間正比於深度的 `-depth_bias` 次方。
- 所有改寫都看完整真值表，只需在輸出可觀察的輸入上相符。引擎寫檔前核對全部輸出，主機再用 `bench/verify.py` 驗證。
- 兩個選用設定省下加深步驟的時間，篩選設定都已開啟，`extended-1800.json` 維持原樣。`depth_memory` 讓函數和層數都沒變、最近幾步又改不動的閘排到最後，其他閘都改不動時才再試。`cut_sample` 先用每隔幾個字的樣本判斷割集，通過才看全部樣式。
- 加深時若關鍵路徑上沒有閘能提早，這次嘗試原本就結束。選用設定 `retries` 讓它最多再繼續幾次：先不計代價重做最多 `retry_moves` 個隨機閘，再走 `retry_walk` 步面積改寫，然後接著加深。篩選設定開 60 次，並把 `dive_probability` 設為 0（不再一路往下加深）；`extended-1800.json` 等其他設定維持原樣。
  - 2026-12-27 和原設定在同一台共用主機交錯比較，每次 600 CPU 秒，26 題不在篩選題單內、種子 401–403，共 78 對：`front_score` 0.0832 → 0.0625，配對差 −0.0208，95% 區間 [−0.0288, −0.0132]，18 題變好、8 題變差。原排 5 個種子，因主機時段只跑 3 個。
  - 篩選在另一台主機，15 題、種子 301–303、45 對：−0.0154 [−0.0241, −0.0067]。重試 20 次的兩種版本也顯著變好，但沒有另外確認。這兩個改動是一起確認的，沒有分開量各自的貢獻。
- 真值表後面多存一份抽樣字，用來先淘汰多數候選訊號；翻轉模擬分塊進行，圖沒變的部分沿用原真值表。這些只加快計算，不需設定。
- 引擎和原生接力一樣，每批只編譯一次，雜湊記在 `batch.json` 的 `shallow`。`run.json` 的 `stages` 記錄每階段結束時的 CPU 秒與前緣。
- 2026-12-26 以共用池交錯比較加速前後的引擎，每次 600 CPU 秒，`front_score` 越低越好：

| 題組 | 加速前 | 加速後 | 配對差（95% 信賴區間） |
|---|---:|---:|---:|
| 篩選 15 題，種子 301–305 | 0.078 | 0.073 | −0.005 [−0.011, +0.001] |
| 沒用來調整的 26 題，種子 401–405 | 0.063 | 0.047 | −0.017 [−0.023, −0.011] |

  篩選題在一半時間時差 −0.013 [−0.018, −0.007]，之後差距縮小；只有第二列是確認結果。

### 小型電路的 CPU 引擎

方法 A 目前的建議設定是 `configs/baseline/relay/screen-engine.json`。它從頭到尾只跑 `cpu` 階段，完全不呼叫 ABC；題單、種子與額度和前一版建議設定 `screen-cpu.json` 相同。`screen-cpu.json` 分四段各占 25%，依序是接力、`cpu`、接力、`cpu`，其中接力會呼叫 ABC。`cpu` 階段執行 [swear01/AIG](https://github.com/swear01/AIG) 的 `aig run search`，做法見[該 repo 的架構規格](https://github.com/swear01/AIG/blob/main/docs/architecture.md#cpu-小型電路搜尋)，可和 `relay`、`shallow` 任意排列。

- `engine` 區塊固定 repo、完整 commit、編譯旗標、交換間隔、記憶體上限（`options.memory_mib`）和所有搜尋設定；升級引擎就是換 commit。批次開始時由主機抓取原始碼，在固定映像內用 CMake 離線建置 CPU 版一次，commit、建置指令與執行檔雜湊記在 `batch.json` 的 `engine`。
- 引擎只在斷網、唯讀、受限的容器中使用 `--no-sandbox`。CPU 額度用 `--cpu-seconds`。只接受 `summary.json` 中 `results` 列出且 `verified` 為真的電路，本 repo 再重算一次大小與深度，最後仍由 `bench/verify.py` 驗證。引擎紀錄在 `run.json` 的 `engine`。
- 2026-12-29 加入 `opening` 2 和 `ladder` 0.5：搜尋一開始先對兩張起點做固定的整張步驟，之後的整張重組有一半一次映射到多個深度。確認用 `extended-1800.json` 的 26 題、種子 832–837，每次 1800 CPU 秒，兩組各 156 次、全部完成，同題在同一台主機。對照組是當時的建議設定（引擎 `a0c124a`）；新組除了這兩項，引擎也換成 `46174d2`，所以改進屬於整包，分不出是哪一項。`front_score` 0.0591 → 0.0513，配對差 **−0.0078 [−0.0134, −0.0022]**；事先登記的標準是區間上緣低於 0。
  - 26 題有 19 題變好；改對題目重抽，區間是 [−0.0164, +0.0004]，換一批題目不保證仍有改進。走到該題出現過的最淺一層，兩組都是 156 次有 117 次。
  - 目前固定的 `0a3a161` 和確認用的 `46174d2` 搜尋結果相同：篩選與確認共 41 題、各兩個種子、四個執行緒、固定 8 次交換，每個深度的 AND 數都一致（932 張圖）。只有 5 張同成本的圖結構不同，因為新入口遇到平手會保留起點原檔。
- 2026-12-29 確認當時的 `screen-engine.json`（引擎 `a0c124a`，重現歷史實驗請連同當時的 harness 使用）：用 `extended-1800.json` 的 26 題（都不在篩選題單內）、種子 820–825，每次 1800 CPU 秒，兩組各 156 次、全部完成，同題在同一台主機。對照組是 `screen-cpu.json`，但引擎用較新的 `d101452`。`front_score` 0.070 → 0.059，配對差 **−0.011 [−0.017, −0.005]**；事先登記的標準是區間上緣低於 +0.010（沒有明顯變差）。
  - 16 題變好、10 題變差；改對題目重抽，區間是 [−0.020, −0.001]。156 次有 100 次走到該題出現過的最淺一層，對照組是 91 次；其中一題從 5 次變成 0 次。
  - 這是第二次確認。第一次用種子 807–812 沒過：+0.000 [−0.010, +0.010]，其中兩次因引擎錯誤中止。修好錯誤後只換引擎版本（`a0c124a`）和種子重跑，所以可以說不用 ABC 沒有變差，但改進幅度不宜只看第二次。
- 2026-12-28 的兩次確認都用同樣 26 題與額度，每次 1800 CPU 秒，全部完成，同題的各種設定在同一台共用主機。主要比較事先講定，跑完才看。`front_score` 越低越好，兩次的分數不能互相比較：

| 種子（每組次數） | 四段的順序 | `front_score` | 對同一批第一列的配對差（95% 信賴區間） |
|---|---|---:|---:|
| 601–605（130） | 接力、`shallow`、接力、`shallow`（`screen-walk.json`） | 0.089 | |
| | 接力、`shallow`、接力、`cpu`，`retries` 60 | 0.055 | −0.033 [−0.040, −0.026] |
| | 接力、`cpu`、接力、`cpu`，`retries` 60 | 0.052 | −0.036 [−0.043, −0.030] |
| 801–803（78） | 接力、`shallow`、接力、`cpu`，`retries` 60 | 0.070 | |
| | 接力、`cpu`、接力、`cpu`，`retries` 200、`retry_moves` 4、`retry_walk` 200（`screen-cpu.json`） | 0.043 | −0.028 [−0.038, −0.017] |

- `screen-cpu.json` 有 22 題變好、4 題變差（ex272 +0.022、ex295 +0.014、hash16 +0.005、mul9x7 +0.001），78 次有 65 次走到該題出現過的最淺一層，對照組是 45 次。這次同時換了第二段和重試設定，沒有分開確認；只換第二段時分不出高下：−0.003 [−0.008, +0.002]。
- 區間只反映種子的變動；改對題目重抽時，兩次的主要比較（601–605 的第二列對第一列、801–803）是 [−0.044, −0.023] 和 [−0.042, −0.015]。801–803 每組只有三個種子，標準誤改用題內的不偏變異數計算，因為重抽會低估。
- 第一次確認的改進主要來自引擎的 `retries`：篩選 15 題、種子 301–305、600 CPU 秒，同樣排程只開重試就有 −0.020 [−0.028, −0.012]，再加其他改動是 −0.031 [−0.040, −0.021]。較早的引擎沒有重試，排程是前 25% 接力（含 `walk`）、其餘 `cpu`，在同樣 26 題、種子 501–505 上比 `screen-walk.json` 差 0.015 [+0.010, +0.020]。

### ABC 流程組合

接力搜尋從 `fast.json` 均勻抽流程；`cpu.json` 多出的流程只以 `long_probability` 抽到。清單由 `python3 -m harness.flow_profile` 量出的「每 CPU 秒前緣進步」選出，候選流程在 `configs/baseline/flow-profile.json`，用法見[檔頭](../harness/flow_profile.py)。

- `compress2rs` 不保留深度，`resyn2rs` 才會。先用 `if`、`&dsdb`、`&sopb` 打散，再接 `resyn2rs`，能在同深度逃出局部最佳。
- 前綴 `permute -S {seed}; strash`、結尾 `unpermute` 會改變節點順序，讓同一流程每次走不同路。中間不能用 `&` 命令，否則輸出順序會錯；真值表驗證會擋下這種圖，但時間已經花掉。
- `if -x` 會在 ABC 行程留下 DSD 管理員，影響後面的流程，所以後面必須接 `dsd_free`。
- `if -g -R`、`&sopb -R`、`&sopb -W` 限制深度最佳化的程度，用來補中間深度。
- 2026-12-24 以共用池比較新舊清單，每次 600 CPU 秒，`front_score` 越低越好：

| 題組 | 舊 | 新 | 配對差（95% 信賴區間） |
|---|---:|---:|---:|
| 篩選題，種子 101–105 | 0.079 | 0.038 | −0.041 [−0.047, −0.035] |
| 篩選題，新種子 201–205 | 0.078 | 0.030 | −0.048 [−0.057, −0.038] |
| `data/relay` 七題，種子 201–205 | 0.125 | 0.045 | −0.080 [−0.108, −0.053] |

  virtual best 是各列參賽版本的聯集，所以不同列的分數不能互比。篩選題的 ex299 沒有計分。改善主要在中間深度；最小面積端點多半沒變，最小的 AND 數仍靠重合成。
- 量測後不採用：依近期成效分配流程（同一清單下比均勻抽差 0.014 [0.003, 0.027]）、`&deepsyn`（在接力的單次上限內做不完）、`&transduction`、`&rrr`、`rewire`、`&eslim`。

### 停滯前緣：雙根共享子運算（選配）

- `configs/baseline/relay/stalled-control.json` 和 `stalled-shared.json` 用同一份已完成的 `--source` 從最後前緣續跑；`transfer-control.json` 和 `transfer-shared.json` 不傳 `--source`，從自訂函數起跑。兩組各自用 `front_score` 建立兩版本聯集並配對。這些設定取自 `screen-native.json` 的前五個種子。另有 `pool-shared.json`，用共用池資源設定從頭跑九題。既有篩選設定不開啟此操作。
- `shared_window` 只用於原生 joint 搜尋。選兩個無祖先關係的根，嘗試讓兩個新輸出共用一個訊號 P。每個輸出可以直接取 P，也可以再和另一個訊號取 AND，允許各處反相。分別令 P 為 0 和 1，利用單根及雙根翻轉的完整觀察性，找出哪些輸入強制 P 為 1 或 0；兩者衝突就跳過。以一或兩個 AND 合成 P，合計提出 2–4 個新 AND。合併相同的乘積後才評估最終大小。每組因子最多對 `gain_checks` 個合法配對估算面積；本輪設定為 1，以限制每次複製整份引用計數的成本，可能跳過較好的配對。這是抽樣式搜尋，不是完整視窗枚舉。
- `alternatives` 是精修 worker 的有界候選庫，依結構指紋去重。連續 `stagnation` 步沒有加入前緣後，才試共享視窗並以 `resume_probability` 抽回先前的替代結構。未啟用候選庫時，共享改寫不得加深。每次抽回沿用原起點的面積與深度限制，不能反覆累計 `growth` 或 `depth_slack`。不支配既有圖的替代狀態不會直接取代前緣。最終仍由主機驗證，超過題目深度不計分。
- `wide_tests` 是嘗試的根對數，`wide_2/3/4` 是原生核心回傳時、結構合併前的新增 AND 數分類，`wide_shrink_front` 才是其中縮小並直接進入前緣的次數。原生 ABI 有變動，測試時要用本版批次建出的共享庫。
