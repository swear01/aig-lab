# Can Better Tools Help an LLM Synthesize Smaller AIGs?

**研究問題**　在相同模型、時間與算力下，研究者與 LLM 共同改進的工具環境，能否讓 LLM 在新函數上合成更小、符合深度限制的等價電路？

## 內圈｜Function → AIG

每題直接提供**高階運算語意、可執行的函數原始碼、I/O 位元格式與深度目標**。LLM 自主設計電路，可組合、創造或改寫任何求解工具。

```mermaid
flowchart LR
    A["高階函數與深度目標"] --> B["LLM 設計電路與工具"]
    B --> C["生成與最佳化 AIG"]
    C --> D["獨立驗收"]
    D -->|結果與剩餘時間| B
    D --> E["保存面積與深度前緣"]
```

## 外圈｜改進工具環境

```mermaid
flowchart LR
    A["完整研究紀錄"] --> B["研究者與 LLM 改進工具和文件"]
    B --> C["測試並完整重解"]
    C -->|修正| B
    C -->|通過審核| D["凍結新版起始環境"]
```

## 實驗

- **題庫**　總輸入至多 16 位元。以 IWLS 回測，按函數家族保留新題，另測自動生成的變體。
- **對照**　各模型分別比較初始環境 E0 與改良環境 E1。兩版權限相同。每題每版獨立跑一次，題內自由改動，換題重置。
- **指標**　比較各深度達標率、共同達標時的 AND 數、總耗時與推理成本。

## 附錄

- [研究執行規格、判分與驗收清單](./aig-protocol.md)
- [函數家族與自動出題](./aig-families.md)
- [題庫、資料分區與位寬](./aig-benchmarks.md)
- [歷屆 IWLS 逐題資料](./iwls-widths.csv)
- [工具探索、子群組與文件](./aig-discovery.md)
- [函式庫、引擎與程式介面](./aig-tools.md)
- [實驗環境與延伸對照](./aig-environment.md)
- [自動出題試作](./aig-family-pilot.py)
- [40 題驗證紀錄](./aig-family-pilot.csv)
- [Related Work](./aig-related-work.md)
