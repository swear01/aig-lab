# Related Work

[研究提案](./aig-optimization-proposal.md)

- [Self-Evolved ABC](https://arxiv.org/abs/2604.15082) 用 LLM 改 ABC 原始碼，保留單一執行檔與指令介面。
- [RTLScout](https://arxiv.org/abs/2606.06530) 讓 LLM 逐題選擇子電路的合成方式，也可改寫 RTL。
- [Regional Co-Optimization](https://arxiv.org/html/2611.29582v1) 依局部瓶頸修改 ABC 操作或 heuristic，與本研究的區域決策最接近。
- [CULS](https://github.com/cuhk-eda/CULS) 提供 GPU 邏輯合成與 ABC 整合，可用來對照 GPU 操作成本。
- [Growing an Agent/Prover Interface](https://arxiv.org/abs/2609.39544) 以跨模型解題表現篩選新工具，提供外層評測方法。
- [Reasoning Gym](https://proceedings.nips.cc/paper_files/paper/2025/hash/528d56195a2c77c808494c86fa7c77ad-Abstract-Datasets_and_Benchmarks_Track.html) 以參數化生成器與可驗證評分建立推理任務，可參考其題族和難度設計。
- [RLVE](https://proceedings.mlr.press/v306/zeng26j.html) 結合程序化出題與演算法驗證，可參考其依能力調整開發題的方式。
