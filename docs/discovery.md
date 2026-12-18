# 工具探索與 Context

[研究提案](./proposal.md) · [函式庫與介面](./tools.md)

## 開題時模型看到什麼？

主模型與助手都會收到該批所用版本的 `tool_info`（例如 [E0 的環境檔](../configs/versions/e0/environment.json)）。模型自行選擇工具。容器內的離線指南位於 `/opt/eda/README.txt`。

- Python 3 與 NumPy 可用於撰寫程式。`lab_aig` 是建圖與輸出 AIGER 的 Python 綁定。
- 映像提供 ABC、Yosys、CUDA AIG 最佳化工具 `aig`、它的 Python 介面 `aigdriver`，以及 SAT 求解器 CaDiCaL。
- C++ 標頭包含 mockturtle、kitty、lorina、bill 和 percy。建置環境提供 GCC/G++、CMake、Ninja、CUDA 和 pybind11。

基底映像唯讀。模型可把 `/opt/src` 的工具原始碼複製到 `/work` 修改、重編，也可以自行建立或替換工具。

以下為擬議介面。每題發放[高階運算語意與函數原始碼](./protocol.md#發題契約)、位寬、輸出順序、深度目標、剩餘預算和驗收規則。保留 agent 原生的讀寫、執行程式和檔案搜尋能力。額外常駐四個入口，提供完整參數、回傳格式及錯誤語意。

| 常駐入口 | 可直接做的事 |
|---|---|
| `catalog` | 按群組、用途、精確符號或錯誤訊息取得工具、文件與可執行範例 |
| `status` | 取剩餘時間、資源、當前候選、已驗收前緣及失敗原因 |
| `measure` | 量指定圖檔或候選 ID 的 AND、深度與超限量 |
| `submit` | 送交獨立驗收，回傳判定、反例或未決，以及前緣變化 |

**初始目錄**　每組顯示名稱、用途、關鍵字和實作來源。以下八項為起始標籤，可增減或合併。最後一欄為展開後的範例。所有分類均可新增或改寫工具。

| 群組 | 一開始可見的說明 | 展開可見的例子 |
|---|---|---|
| build | 從算術或位元運算建圖，生成多個候選。IWLS builder、mockturtle | 建立輸入、加法器、產生器參數掃描 |
| inspect | 查深度、扇出、共享與局部結構。mockturtle、ABC | levels、support、cone、overlap、depth_view、fanout_view |
| boolean | 局部函數、真值表與精確合成。kitty、percy | 取 cut 的真值表、選閘集合、限制搜尋時間 |
| transform | 局部改寫、替換輸出、批次重組。mockturtle、共用函式庫 | splice、cut rewriting、整圖重算 |
| optimize | 跑完整流程或單一 pass。ABC、GPU aig | balance、rewrite、resub、fraig、resyn2rs |
| candidates | 分支、回復、比較與匯出。explorer、候選庫 | checkpoint、restore、discard、show_flow、write |
| io | RTL 合成、AIGER 讀寫、I/O 對應。Yosys、lorina | RTL 轉換範例、解析器、位序檢查 |
| verify | 模擬、SAT、自行查錯。bill、CaDiCaL、ABC | 尋找反例、miter、重播測試向量 |

每組可直接點名。也能略過目錄，跨組找能力、讀檔或直接寫程式。共用開發環境附 Python、NumPy、C++、CMake、CUDA、pybind11 與可編譯的起始專案。

```mermaid
flowchart TD
    A["LLM 看任務、常駐工具與分組目錄"] -->|已知做法| B["執行程式或現有指令"]
    A -->|知道類別| C["展開一組或多組"]
    A -->|只有問題或錯誤| D["跨組搜尋"]
    C --> E["可呼叫工具定義或程式庫用法"]
    D --> E
    E --> B
    B -->|回傳差異、錯誤與檔案位置| A
    B -->|候選| F["量測或提交"]
```

## 分組會怎樣長大？

工具用穩定 ID 和版本識別，同一項可有多個標籤。目錄從標籤產生，允許按用途、資料型別、語言、CPU／GPU 或來源交叉過濾。分類不限制工具能做的事。

- **小組直接展開**　例如 candidates 直接列分支、回復、存檔。
- **大組可再分**　若 inspect 反覆出現同名誤選、搜尋翻頁或不同任務混雜，再提供 inspect/timing、inspect/sharing、inspect/window 等入口。子群組可越級直達。以搜尋成功率、首次可用時間與題目成績決定是否保留。
- **跨組共用**　一個能估算替換後共享損失的自寫函式，同時掛 inspect/sharing 和 transform。兩個位置指向同一份程式與說明。
- **新類別**　LLM 能自行新增標籤或建立群組。原本沒有類別的工具可直接執行，再由本題索引按檔名、符號和說明查找。

## 工具文件怎麼取得？

`catalog(group="inspect/sharing")` 列用法摘要。也可直接以 `catalog(query="改一個輸出會釋放哪些 AND", detail="usage")` 取得跨組結果及使用方法。若已知道 ID，直接取該版 usage、example、test 或 source。以上為擬議介面。

| 文件層次 | 必須能取得的內容 |
|---|---|
| 摘要 | 穩定 ID、實際版本、用途、限制、標籤、語言與入口 |
| 使用方法 | 可執行指令或匯入方式、參數型別與單位、預設值、回傳格式、錯誤、狀態副作用與成本 |
| 最小範例 | 小型輸入、完整呼叫、預期輸出、對應自測與執行環境 |
| 深入查閱 | 鎖定版本的原始碼位置、建置方式、原生文件、變更紀錄、最近一次通過測試的版本 |

**範例文件 · 擬議的 inspect.levels**　Python 簽名為 `levels(g: GraphId) -> list[int]`。唯讀，依原題輸出順序回傳層數，反相不加層。失效 ID 回 UnknownGraph。例圖 t 的輸出依序為 a、a AND b、(a AND b) AND c，呼叫 `levels(t)` 應得到 `[0, 1, 2]`。實作尚未提供，登錄前須補可執行的建圖程式、匯入路徑與自測。

**本題新增或修改**　程式寫完即可使用。索引從本題寫入層擷取符號、docstring、簽名和路徑，未測者標記為草稿。修改後以內容雜湊使舊說明失效，保留原版與改版的明確呼叫路徑。重編譯後重新載入，核對實際執行檔。禁止用過期範例冒充已測版本。

**進入共用版**　僅限開發期。補齊文件、可執行範例與自測，從乾淨環境重建並執行，通過回歸及完整解題評估後由研究者決定是否收錄。正式題的私有索引隨 run 封存，不回寫共用版。

## 工具與 API 分開處理

- **可呼叫工具**　載入群組時提供完整 schema、單位、可用的 ID、狀態變更與錯誤。支援延遲註冊的客戶端直接載入。其他客戶端可由程式執行入口呼叫等價的本機介面。
- **Python、C++、CLI**　保留原生形式。查詢直接回傳匯入方式或標頭、簽名、最小範例、版本、前提與副作用。標明已編譯的 Python 綁定。只有 C++ 介面的符號要編譯後使用。
- **索引**　離線抽取鎖定版本的文件、標頭、CLI help 和測試通過的範例。先比精確名稱與中英別名，再用 BM25 排序。允許按語言、格式或群組篩選。排除題解、歷史紀錄及其他組專屬介面。
- **批次結果**　完整圖、向量和日誌保存在本題工作區，程式可直接讀取。模型預設收到改善、耗時、失敗分布、可追查的 ID 與路徑。可要求完整欄位、分頁或指定行段。

## 一次查詢可以拿到什麼？

> 哪些輸出超深？如果只替換這些輸出，原先的節點還會被誰使用？

可同時開啟 inspect 和 transform。一次回傳 levels、overlap、splice 的用法，以及查看扇出的 [fanout_view](https://mockturtle.readthedocs.io/en/latest/views.html)。若使用 depth_view，附上刪改節點後需更新層數的提醒。LLM 可直接寫批次程式，回看全圖成本。這個例子只供介面測試。

## 額度如何定？

**以完整可操作的資訊為單位。** 保留每題總時間和總 token 上限。校準時分開量測初始目錄、已載入定義、文件與工具結果，不指定每一階段的 token 配額。

| 類型 | 預設與調整方式 |
|---|---|
| 初始 | 當版頂層摘要與常駐入口。記錄實際模型 tokenizer 或 API 用量 |
| 指定群組 | 整組載入，允許一次取多組。可呼叫工具按用途拆分，群組過大時只列摘要並可指定子群 |
| 模糊搜尋 | 預設 5 筆，可改筆數、翻頁或直接取詳情。精確命中附完整用法 |
| 範例、錯誤與長輸出 | 以可執行範例或完整錯誤為單位。大型內容回檔案位置與索引，保留下一頁入口 |
| 同題後續 | 沿用已載入資訊。壓縮時保存目標、候選 ID、失敗原因、工具 ID 與程式路徑，按需重取 |

**校準實驗**　固定工具、文件與預算，比較全列可呼叫工具、只給分組目錄、分組加跨組搜尋。記錄首次成功操作時間、工具定義與查詢 token、重複查詢、編譯失敗、有效候選數和最終 AND。按最終品質與成本選設定。這三種目錄配置只在開發題比較。

## 公開做法

- [OpenAI Tool Search](https://developers.openai.com/api/docs/guides/tools-tool-search) 允許先顯示 namespace 名稱與描述，按需一次載入多組。建議每組少於十個函式。
- [Anthropic Tool Search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool) 以工具參照載入相關定義，預設搜尋最多五筆，可調整。這是命中數。
- [Claude Code MCP](https://code.claude.com/docs/en/mcp) 支援常駐及延遲載入。預設 MCP 輸出上限 25,000 tokens，另有長結果存檔規則。這是客戶端保護機制。
- [Anthropic 工具設計實驗](https://www.anthropic.com/engineering/writing-tools-for-agents) 建議依任務評估命名、分頁、過濾和摘要。各平台的工具探索機制與自建離線文件索引分開量測。
