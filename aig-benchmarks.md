# AIG 實驗題單

[回研究提案](./aig-optimization-proposal.md)

## 主試驗｜總輸入最多 16 位元

每題提供[高階函數規格與可執行原始碼](./aig-protocol.md#發題契約)。n 為所有運算元的輸入位元總數，m 為輸出位元數。固定參數不算輸入。只有真值表、查表包裝或黑箱的案例，補齊語意並驗證後才能納入主試驗。

- **主規模**　n ≤ 16，逐輸入驗收。輸出依規格完整保留，分 m ≤ 32 和 m > 32 報告。另列參考 AND、深度與驗收成本。完整緊密儲存的輸出需 2ⁿ × m 位元。
- **首批**　IWLS 2026 的 100 題中，3 題校準、97 題回測。優先準備 2025 新組去重後的 85 題，再擴至 2022。獨立整理參考函數，每個輸出 bit 全域符合官方表才納入。凍結工具後才評測保留題。
- **跨來源**　Google XLS 中符合主規模者另列。相同運算不同位寬歸在一起，先平均函數內變體，再平均家族。報告與開發題重疊的家族。
- **寬輸入**　其餘 XLS 與 SyGuS 另測擴展性。採參考網表與 SAT 等價檢查，事先核對轉換器語意，未決與反例分列。維持各題原始位寬。

## 正式分區

[執行規格](./aig-protocol.md)定義驗收與共同指標。官方歷史分另列。[自生題](./aig-families.md)獨立報告。開發、同族保留、跨族保留、歷史回測及生成輔助題使用不同分區欄位值。先固定來源、家族和變體關聯，再決定題目用途。已在開發紀錄出現的題目不作未見題。

## IWLS 歷屆盤點

[逐題位寬、雜湊與跨年對應](./iwls-widths.csv) 共 600 筆。每張表逐列確認二進位格式與相同長度，n 取列長的 log₂，m 取列數。統一換行後以 SHA-256 比對，保留輸入與輸出原始順序。

| 官方來源 | 表數 | n | m | 用途 |
|---|---:|---:|---:|---|
| [2026](https://github.com/alanminko/iwls2026-ls-contest) | 100 | 8–16 | 4–32 | 已有 repo 參考函數，深度前緣回測 |
| [2025 新組](https://github.com/alanminko/iwls2025-ls-contest/tree/main/benchmarks/2025) | 100 | 7–16 | 4–32 | 15 張與 2026 相同，保留 85 張候選 |
| [2025 舊組](https://github.com/alanminko/iwls2025-ls-contest/tree/main/benchmarks/2022) | 100 | 5–16 | 1–77 | 全部與 2022 相同 |
| [2024](https://github.com/alanminko/iwls2024-ls-contest/blob/main/IWLS_2024_Contest_Presentation.pdf) | 100 | 6–16 | 1–115 | 早期題轉換與重編，供變形測試 |
| [2023](https://github.com/alanminko/iwls2023-ls-contest/blob/main/IWLS_2023_Contest_Presentation.pdf) | 100 | 6–16 | 1–103 | 早期題轉換與重編，供變形測試 |
| [2022](https://github.com/alanminko/iwls2022-ls-contest) | 100 | 5–16 | 1–77 | 另 100 張候選，含 4 張輸出超過 32 位元 |

- **重複**　2025 ex120–124 對應 2026 ex255–259，ex140–149 對應 ex270–279。六組共 485 張內容相異的表。將 2023、2024 變形題另列，核心候選池共 285 張。表的雜湊無法辨識位元置換、變換與同家族不同位寬。
- **2025 優先題**　依[官方簡報第 5 頁](https://github.com/alanminko/iwls2025-ls-contest/blob/main/IWLS_2025_Contest_Presentation.pdf)，先取 ex100–119 的資料相依位元排列、ex125–129 的模乘和 ex150–159 的餘數系統轉二進位，共 35 張。[官方 repo](https://github.com/alanminko/iwls2025-ls-contest) 公布真值表及類別，尚須整理可讀的函數規格。
- **計分**　2022、2025 的面積成績與 2026 深度前緣分開。新增題統一走下方外部題計分，保留各年度成績供查閱。未能還原的題目列出數量和類別。

## 函數合成｜IWLS 2026

先用 [ex258 無號 7×7 乘法](https://github.com/swear01/iwls-contest/blob/main/ref/ex258.py)、[ex245 FP8 加法](https://github.com/swear01/iwls-contest/blob/main/ref/ex245.py)、[ex202 bfloat16 底數 10 的指數函數](https://github.com/swear01/iwls-contest/blob/main/ref/ex202.py) 校準。

- **輸入**　匿名的可執行 Python 函數原始碼、必要依賴、位寬、位元順序和目標深度清單。先逐輸入對照官方表，固定數值環境與檔案雜湊。移除題號、歷史註解、解答和特製產生器。各組從空候選庫開始。
- **驗收**　以原始真值表逐位核對，涵蓋所有輸入。模型可自行枚舉函數，費用計入時間。規格的寫法可能提示演算法，不能當作原設計者的唯一實作。
- **評測範圍**　其餘 ex200–299 共 97 題作既有題庫回測。按 [repo 題族](https://github.com/swear01/iwls-contest/blob/main/experiments/2026-semantic-seeds/REPORT.md) 列浮點單目、FP8 雙目、整數與點積、結構邏輯。歷史開發已接觸這些題，不能宣稱全新題泛化。
- **歷史回測分**　同題一次搜尋產生整條前緣。依 [固定評分程式](https://github.com/swear01/iwls-contest/blob/main/scripts/score_ladder.py) 凍結各題 VBS 目標深度與參考面積，僅公開深度。每個深度取合格最小 AND，分數取 100 × 參考面積 / 實得面積，向下取整且封頂 100，無解為零。實得面積為零的合格圖給滿分並單列。先平均題內深度，再平均題目。另報覆蓋率與未封頂面積比。這是內部評分。

## 開發診斷｜IWLS 3 題

歷史數字供研究者定位瓶頸。每次重測固定同一起始圖、深度限制與預算，記錄圖檔雜湊。若缺原始快照，僅作案例分析。這三題只用於開發，另可直接從函數合成。

| 案例 | 歷史紀錄 | 要測的決策 |
|---|---|---|
| [ex258](https://github.com/swear01/iwls-contest/blob/main/ladder/METHODS.md) | 17 層可達 363 AND，16 層需 2,174 | 查出超深輸出後，只換部分輸出能否比整圖改寫更省？ |
| [ex245](https://github.com/swear01/iwls-contest/blob/main/experiments/2026-seed15/README.md) | 14 層由 653 降至 647，允許不對稱子樹後降至 639 | 在相同起點與亂數下，模型何時會切換改寫方式？ |
| [ex202](https://github.com/swear01/iwls-contest/blob/main/ladder/seed6/README.md) | 24 層新圖 4,352 AND，落後舊圖 4,164。新圖經 GPU 精修後達 4,200 AND、14 層 | 保留結構不同的落後候選，能否補上較淺的解？ |


## Google XLS｜20 個函數、40 組候選配置

XLS 與 SyGuS 主試驗統一提供有運算語意的 Python 規格。出題端以來源語言執行器比對所有輸入，未驗證者排除。rotl 的資料與位移運算元同寬。

取 [XLS DSLX](https://google.github.io/xls/dslx_reference/) 原函數及依賴。每列套用兩種參數。每組內的位寬均指單一運算元，n 另依實際參數加總。

| 原始碼 | 函數 | 兩種設定 |
|---|---|---|
| [std.x](https://github.com/google/xls/blob/8085a0d0eefc59e86a8cd63c9a3be2eaa46dddc0/xls/dslx/stdlib/std.x) | popcount、clzt、is_pow2 | 16、24 位元 |
| std.x | rotl、usub_or_zero、uadd_with_overflow、umul_with_overflow | 8、12 位元，結果資料同寬，保留溢位旗標 |
| std.x | find_index、distinct | 4 個 3 或 4 位元元素。另帶查詢值或 4 位有效遮罩 |
| std.x | abs | 有號 16、24 位元 |
| [fixed_point.x](https://github.com/google/xls/blob/8085a0d0eefc59e86a8cd63c9a3be2eaa46dddc0/xls/dslx/stdlib/fixed_point.x) | add、sub、mul | 各 8 或 12 位元，兩輸入指數固定 −2、−4 |
| fixed_point.x | round_ne_target_width | 16→8、24→12 位元，輸入指數 −6 |
| [apfloat.x](https://github.com/google/xls/blob/8085a0d0eefc59e86a8cd63c9a3be2eaa46dddc0/xls/dslx/stdlib/apfloat.x) | add、mul、fma、round、has_fractional_part、to_int_rne | 指數／小數位為 4／3 或 5／10，另帶符號位。整數結果分別 8、16 位元 |

例如 fma 的兩個 n 為 24 和 48。固定浮點捨入與特殊值語意，以原始函數為準。上表為候選配置，依輸入總寬估算 22 組符合 n ≤ 16，18 組較寬。須完成 DSLX 型別檢查、全域定義與功能去重。

## SyGuS｜15 個位元函數

從 [General Track](https://github.com/SyGuS-Org/benchmarks/tree/13c8deb68a873635879c9a69bc78caebd340f646/lib/General_Track/from_2018) 取 hd-01 至 09、13、14、15、17、19、20 的 d1-prog.sl。每份只取 define-fun，保留 32 位元運算元的 SMT-LIB 語意。單輸入、雙輸入與三輸入分別為 32、64、96 位元。相同函數的文法變體只算一次。

## 外部題單深度計分

依執行規格為每個函數預先產生並驗證參考前緣，每個深度點固定上限 D 與參考 AND 數 R。各組只見函數、I/O 與 D。先報深度 ≤ D 的達標率，再報雙方達標題的 AND 減幅與時間。另列只有一組達標的題目。參考圖只供評測，未能驗證的題目在凍結題單前列出。

[EPFL 原圖資料備查](./aig-graph-reference.md)
