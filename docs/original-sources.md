# 原始來源與家族對照

[來源版號、檔案摘要及參數](../configs/supplement/sources.json) · [原 70 模板](../configs/research/generator.json) · [逐表清冊](../data/iwls-widths.csv)

先依語意與變形關係分組，再在私有端判定資格。表中的候選只表示有原始規格可核對。所有舊模板一律禁止借改名、變寬、換位序或增刪旗標進入補充抽樣。既有抽樣、暴露清單、保留池和資格結果均不公開。

## 歷屆 IWLS 及原參考函數

各屆依 [alanminko](https://github.com/alanminko) 的 iwlsYYYY-ls-contest 官方倉庫及該屆簡報。600 筆依列序與換行正規化去重後 485 張。年度、題號範圍對應 CSV 的 edition 和 example。

| 組別 | 家族及近親 | 用途或缺口 |
|---|---|---|
| [2022](https://github.com/alanminko/iwls2022-ls-contest) 00–09、28–49、68–99 | 隨機或固定映射、Espresso、LogicNets | 表或標題不足以定義可變參數與完整語意 |
| 10–15、16–27、50–67 | 多數、位元排序、置換或刪輸出的算術 | majority、popcount、thermometer、乘除與平方根近親 |
| [2023](https://github.com/alanminko/iwls2023-ls-contest)、[2024](https://github.com/alanminko/iwls2024-ls-contest) 全部 | 重編與變換 | 未逐題還原來源，僅作變形檢查 |
| [2025](https://github.com/alanminko/iwls2025-ls-contest) old 全部、new 120–124、140–149 | 與 2022 或 2026 逐表相同 | 重複 |
| new 100–119、150–159 | 資料相依置換、剩餘數轉換 | 缺逐題置換規則、模數和非法碼定義 |
| new 125–139、160–199 | 模乘、除法、斜邊、迷你浮點及半精度系列 | modmul、udiv、complex_magnitude 及既有浮點組近親，未另推測例外值 |
| [2026](https://github.com/alanminko/iwls2026-ls-contest) 200–249、250–254 | 一元或二元浮點、聚合及乘加 | 原參考回測，跨格式不另立族 |
| 255–279、280–299 | 乘除、平方與開根、前綴、蝴蝶、旋轉混合、細胞自動機 | 原參考回測，含 unified_ca 的同族新變體也排除 |

[原參考](https://github.com/swear01/iwls-contest/tree/1ebfa5f35acf33dbe0e786a65c9227e387a572d1/ref) 100 個 f 均逐輸入對上 2026 官方表。核對指令為
`python3 -B -m harness.source_catalog SOURCE REF_REPO`。在私有 SOURCE 下按年解開原庫至 YYYY/，另存各版 Git trees 回應 treeYYYY.json。
[SyGuS](https://github.com/SyGuS-Org/benchmarks/tree/13c8deb68a873635879c9a69bc78caebd340f646/lib/General_Track/from_2018) 的 15 個 d1 檔放在 sygus/，逐檔核摘要及 define-fun。12 個 32 位、2 個 64 位及 1 個 96 位，列寬輸入軌，禁止截短。

## Google XLS DSLX

[原列 20 函數的兩組參數](benchmarks.md#google-xls20-個函數40-組候選配置)先依合計輸入位數排除超過 16 位的設定。以下分類涵蓋其餘設定和同一源庫可直接重現的窄輸入運算。

| 原函數 | 判定與對照 |
|---|---|
| std.popcount、clzt、is_pow2、rotl | popcount、priority、power_test、rotate 近親 |
| usub_or_zero、uadd_with_overflow、umul_with_overflow、distinct、abs | absdiff、saturating_add、carry_mask、umul、distinct、signed_magnitude 近親 |
| fixed_point.add、sub、mul、round_ne_target_width | 定點尺度、旗標或捨入變體，與算術和 round_even 同組 |
| apfloat.add、mul、fma、round、to_int_rne | 浮點回測或捨入近親，fma 兩設定均過寬 |
| apfloat.has_fractional_part | 只讀指數，輸入位元未全有效 |
| [std.find_index](https://github.com/google/xls/blob/8085a0d0eefc59e86a8cd63c9a3be2eaa46dddc0/xls/dslx/stdlib/std.x) | 關聯查找候選，保留 found 和完整索引，索引位 2–31 恆零亦逐位驗收。輸入是陣列與獨立查詢，無法由掩碼優先編碼或元素全異判斷直接換位取得 |
| 同檔 upow | 兩個可變整數的定寬次方候選。不同於二次乘積、浮點冪及是否二的冪，pow、spow 不另立族 |
| [gcd](https://github.com/google/xls/blob/8085a0d0eefc59e86a8cd63c9a3be2eaa46dddc0/xls/examples/gcd.x) | 最大公因數候選，整除判斷只給布林，無法還原公因數。兩種算法只取 Euclidean |
| [capitalize](https://github.com/google/xls/blob/8085a0d0eefc59e86a8cd63c9a3be2eaa46dddc0/xls/examples/capitalize.x) | ASCII 轉大寫候選，交替大小寫視為近親 |

補充邊界為上述明列規格，未嘗試枚舉 XLS 全庫。只取單次純函數、無外部狀態、原生參數允許且有獨立 RTL 的運算。參數域見配置，整數至少 3 位，公因數用五個連續寬度，大小寫保留整位元組。專案範例、測試輔助、常數、接線及已有運算的包裝不另立族。

SOURCE/xls 是上述版號的原庫，SOURCE/xls-bin 是 [XLS release](https://github.com/google/xls/releases) 解開目錄。保留原始 xls.tar.gz 和 xls-bin.tar.gz 供摘要核對。設定 AIG_XLS_SOURCE 為其共同絕對根目錄、AIG_GENERATOR_TEST_CPU 為測試用核心，執行
`python3 -B -m unittest tests.test_source_xls`。測試先核對檔案摘要，在既有 CPU 沙箱獨立合成，驗收器逐位比對，再執行原 DSLX 逐輸入斷言。名稱相符但規格、工具或輸出不符時停止。
