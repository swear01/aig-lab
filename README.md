# AIG Lab

研究 LLM 如何從具備高階語意的可執行函數合成組合 AIG。每個模型分別比較初始和改良工具環境。外圈可讀全部實驗紀錄，內圈只接觸當題規格與該版通用工具。

- [研究提案與附錄](./aig-optimization-proposal.md)
- [執行規格與驗收](./aig-protocol.md)
- [實驗環境與隔離](./aig-environment.md)
- [出題器與測試資料](./aig-families.md)

## 目前可重現的部分

Python 3.9 以上，標準函式庫。從 repo 根目錄執行。

```sh
python3 -m unittest discover -s tests
python3 aig-family-pilot.py | cmp - aig-family-pilot.csv
python3 aig-family-pilot.py --case umul-4
```

[驗收原型](./bench/verify.py) 接收 AAG 或 binary AIGER 與獨立真值表，完整模擬組合電路，輸出反例、可達 AND 及深度。原型格式與容量限制見檔頭。暫無完整 E0/E1 實驗 runner。

## 單題診斷

[公開規格](./pilot/task.txt) 給 7 位元無號乘法與深度上限 64。一次模型請求產生 Python，程式在無網路、無主機掛載的 Docker 容器執行。主機先核對獨立真值表，再驗收圖檔。模型請求在主機端執行，停用內建工具與對話持久化。此測試未啟用互動式解題、GPU 最佳化或正式隔離環境。

Linux 需 Docker、GNU timeout、已配置的 Claude Code。request.sh 會使用模型額度。驗收使用 [IWLS 2026 ex258](https://github.com/alanminko/iwls2026-ls-contest/blob/91ad493f4b7732fcbf5384c24c18baef3e07a0c2/benchmarks/truth/ex258.truth) 的本機副本。

```sh
docker pull python:3.12-slim
job=$(mktemp -d /var/tmp/aig-lab.XXXXXX)
cp pilot/task.txt "$job/"
bash pilot/request.sh "$job"
bash pilot/execute.sh "$job" /path/to/ex258.truth
```

輸出保存在私有工作目錄。請勿提交模型對話、答案、登入資料或主機日誌。正式評測需另行完成隔離測試、基準凍結與跨模型配對。
