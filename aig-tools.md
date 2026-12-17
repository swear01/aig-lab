# AIG 工具架構

[研究提案](./aig-optimization-proposal.md)

**每個群組都能新增與改寫工具。** [修改權限](./aig-environment.md)與[文件登錄](./aig-discovery.md)適用於自寫程式與既有求解函式庫。 LLM 在 Python 選擇、串接或自寫操作，重複的圖運算在 C++ 或 GPU 內批次完成。ABC 保留為可選後端與比較基準。正式驗收獨立執行。

```mermaid
flowchart TD
    F["可讀函數 f、位寬與深度目標"] --> L["LLM 寫 Python 或 C++"]
    L --> P["Python 函式與候選 ID"]
    P --> M["mockturtle 建圖、查圖、改圖"]
    M --> K["kitty 局部真值表"]
    K --> E["percy 小區域精確合成"]
    E --> M
    M --> S["本題候選庫"]
    P --> R["選用 RTL → Yosys"]
    R --> S
    S <--> A["ABC 或 GPU aig 精修"]
    S --> V["容器外獨立驗收"]
```

## 離線工具清單

[EPFL Logic Synthesis Libraries](https://github.com/lsils/lstools-showcase) 是一組分工的 C++ 函式庫。以 [LSILS](https://github.com/lsils) 組織下的五個專案為核心。下表是預定映像內容，尚未安裝。啟動只給[工具索引](./aig-discovery.md)，範例、標頭與原始碼按需讀取。

| 工具 | 在本研究的用途 |
|---|---|
| [mockturtle](https://github.com/lsils/mockturtle) | 電路建構、切割、重寫。以 [views](https://mockturtle.readthedocs.io/en/latest/views.html) 查深度、扇出與局部視窗。修改後更新相依資訊 |
| [kitty](https://github.com/lsils/kitty) | 操作小區域的布林函數與真值表。模型自行決定是否使用 |
| [lorina](https://github.com/lsils/lorina) | 解析 AIGER 等格式，將資料送入建圖函式 |
| [bill](https://github.com/lsils/bill) | 為自訂搜尋建立 SAT 查詢，切換支援的求解器 |
| [percy](https://github.com/lsils/percy) | 對少數輸入的子函數，在指定閘集合與成本模型下做精確合成，限制時間 |
| [Yosys](https://github.com/YosysHQ/yosys) | LLM 選擇寫 RTL 時，轉成閘級電路與 AIGER |
| [ABC](https://github.com/berkeley-abc/abc) | 成熟流程、互動查詢、等價交叉檢查與基準 |
| [GPU aig 與 explorer](https://github.com/swear01/AIG/tree/main/tools/explore) | 常駐 GPU 圖、批次精修、分支與回復 |
| Python、NumPy、GCC/G++、CMake、CUDA | 寫產生器、批次實驗、編譯新操作。保留現有 IWLS 通用建圖元件 |
| [pybind11](https://github.com/pybind/pybind11) | 將常用 C++ 函式預編譯成 Python 模組，避免每次查圖都重新編譯 |
| [CaDiCaL](https://github.com/arminbiere/cadical) | 大圖獨立驗收的 SAT 後端，由驗收器直接呼叫 |

**例子**　7×7 乘法器可先用 mockturtle 建部分積與加法樹，查出最晚輸出，在其扇入區挑一個四輸入 cut。kitty 只需表示 16 個輸入組合。percy 嘗試重合成這個小函數，接回原圖後重新量測共享、深度與 AND。這條路徑不必先把整個乘法器轉成真值表。

## ABC 可以替換到哪裡？

| 工作 | 不呼叫 ABC 執行檔的做法 | 如何判讀 |
|---|---|---|
| 初始合成 | 用 Python 產生器或 mockturtle 直接建圖。RTL 路徑使用 [Yosys 通用 synth 的 -noabc](https://github.com/YosysHQ/yosys/blob/main/techlibs/common/synth.cc)，檢查後續腳本與程序紀錄 | 直接建圖適用於 LLM 已選定架構的情況 |
| 最佳化 | mockturtle 局部重寫加 GPU aig 精修 | 同一批起始圖、上限與時間比較品質，不預設等同 ABC 流程 |
| 量測 | 驗收器自行從輸出回溯可達 AND，按拓撲順序算深度 | 先用小圖核對常數、反相、共享和不可達節點 |
| IWLS 驗收 | 獨立模擬所有輸入，逐位比對官方真值表 | 完整輸入域一致才接受。真值表留在驗收端 |
| 寬輸入函數驗收 | 獨立讀入函數的參考圖與候選圖，共用輸入，將對應輸出的 XOR 取 OR，要求至少一位不同。直接編成 CNF 交 CaDiCaL | UNSAT 通過。SAT 重播反例。逾時或未決不計分 |

**依賴界線**　[預設 mockturtle CEC](https://github.com/lsils/mockturtle/blob/master/include/mockturtle/algorithms/equivalence_checking.hpp) 使用 BSAT，[建置檔](https://github.com/lsils/mockturtle/blob/master/lib/CMakeLists.txt) 也包含 ABC SAT 元件。只關閉 ABC 指令不能宣稱整個工具鏈完全沒有 ABC 程式碼。獨立驗收器另行建置，不連結最佳化函式庫。用 ABC 交叉核對，判定衝突時保留輸入與候選、暫停該題計分。

## 現成能力

- [ABC](https://github.com/berkeley-abc/abc) 先用獨立程序。[print_level -o、print_supp](https://github.com/berkeley-abc/abc/blob/master/src/base/abcc/abcPrint.c#L703-L870) 可查輸出層數與結構相依。結構上有路徑不代表功能一定依賴該輸入。[cone](https://github.com/berkeley-abc/abc/blob/master/src/base/abcc/abcNet.c#L1654-L1663) 會改變目前網路，只在副本執行。
- [GPU aig](https://github.com/swear01/AIG/blob/main/docs/architecture.md) 沿用 balance、rewrite、rewrite -d、refactor、resub、fraig、rewire 與現成流程。文件將 rewrite_pair 列為待實作。
- [Explorer](https://github.com/swear01/AIG/tree/main/tools/explore) 保留 run、status、checkpoint、restore、discard、show_flow、write。外部 runner 啟動模型。成功 read 新圖會清掉舊 checkpoint，切換前先匯出需要的分支。
- [IWLS](https://github.com/swear01/iwls-contest/blob/main/experiments/2026-semantic-seeds/REPORT.md) 借用電路建構、模擬與驗證方法。[歷史重組](https://github.com/swear01/iwls-contest/blob/main/gen/replay_mix.py)依賴當時的資料和搜尋流程，另抽出通用部分。正式環境不帶歷史解。

## 擬新增的程式介面

下列為程式介面草案。measure 與 submit 同時開放給 agent 直接呼叫。其餘由程式組合。合成演算法、文件索引與驗收介面各自版本化。

| 函式 | 最小工作 | 結果 |
|---|---|---|
| `probe(f, xs)` | 批次執行規格 | 指定輸入的輸出位元 |
| `build(generator, params)` | 執行一組參數 | 新候選 ID 或錯誤 |
| `levels(g)` | 計算各輸出深度 | 依輸出索引排列的向量 |
| `support(g, outputs)` | 查結構相依 | 各輸出的輸入集合 |
| `cone(g, outputs)` | 擷取輸出錐 | 子圖與原始 I/O 對照 |
| `overlap(g, outputs)` | 統計輸出錐交集 | 共享與獨占的 AND 數 |
| `splice(a, b, outputs)` | 將 a 的指定輸出換成 b 的，重建共享 | 新候選 ID |
| `register(path)` | 匯入並固定 AIGER 快照 | 本題候選 ID，保留內容雜湊 |
| `measure(g)` | 量整張圖 | AND、深度、耗時 |
| `submit(g)` | 送獨立驗收 | 等價、反例、未決或格式錯誤，另報是否達標 |

- **資料**　ID 對應不可變的 AIGER、I/O 順序、父圖和操作。內部節點編號只在同一版本有效。跨圖用原始輸出索引，拒絕位寬或映射不符的拼接。
- **回覆**　程式可讀完整結果。對話預設只顯示前幾筆、差異、錯誤和剩餘時間。LLM 能按 ID 追問。小函式不必逐一註冊成 MCP 工具。
- **組合**　inspect、compare、trial、mix 可先由 LLM 寫成腳本。把高頻且跨題有效的腳本收進共用庫，保留底層函式。

## 同一組小工具可以試不同策略

假設 a 緊湊但超深，b 較大且合格。以下為擬議介面的虛擬碼，兩張圖皆須由當次搜尋產生。

```python
late = [i for i, d in enumerate(levels(a)) if d > D]
groups = [late, expand_with_shared_outputs(a, late)]
for outputs in groups:
    g = splice(a, b, outputs)
    m = measure(g)
    if m.depth <= D and m.ands < measure(b).ands:
        submit(g)
```

第一種只換超深輸出。第二種由 LLM 自寫 expand_with_shared_outputs，用 overlap 找一併替換可釋放共享節點的輸出。重算全圖才能比較，不能直接加總各錐面積。

## 可供外圈分析的案例

| 觀察 | 下一步 |
|---|---|
| 資訊已在 ABC，模型卻常寫解析器 | 包成有固定欄位的查詢，先量決策是否改善 |
| 同一張圖反覆匯出只為查少數輸出 | 在 GPU aig 加唯讀查詢，回傳小向量 |
| 每次拼接都重建整圖，搬移和建圖佔主要時間 | 對相同候選測常駐批次拼接 |
| 單獨改兩個輸出都無利，但聯合重合成有收益 | 先做小視窗原型，有跨題收益再做 GPU pass |
| 必須存取 ABC 內部狀態且程序邊界已成瓶頸 | 先測 libabc，再決定是否新增 ABC 指令 |

以同一批圖量解析、搬移、運算和驗收時間。加速後再讓模型完整重解，確認節省的時間能轉成更好的電路。
