# AIG Lab

研究 LLM 如何從具備高階語意的可執行函數合成組合 AIG。每個模型分別比較初始和改良工具環境。外圈可讀全部實驗紀錄，內圈只接觸當題規格與該版通用工具。

- [研究提案與附錄](./docs/proposal.md)
- [執行規格與驗收](./docs/protocol.md)
- [實驗環境與隔離](./docs/environment.md)
- [出題器與測試資料](./docs/families.md)

Agent 規則見 [AGENTS.md](./AGENTS.md)，目錄分工見 [docs/structure.md](./docs/structure.md)。容器資源只由 [configs/resources/](./configs/resources/) 決定。

## 目前可重現的部分

Python 3.9 以上，標準函式庫。從 repo 根目錄執行。

```sh
python3 -m unittest discover -s tests
python3 scripts/family_pilot.py | cmp - data/family-pilot.csv
python3 scripts/family_pilot.py --case umul-4
```

[驗收原型](./bench/verify.py) 接收 AAG 或 binary AIGER 與獨立真值表，完整模擬組合電路，輸出反例、可達 AND 及深度。原型格式與容量限制見檔頭。

## 本機離線開發

[開發 runner](./bench/run.py) 每次處理一題、一個深度上限和一份候選。以下用出題器重建 7×7 無號乘法規格。只做 dry run 需要 Python，重驗另需本機真值表與既有圖檔。

```sh
job=$(mktemp -d /var/tmp/aig-lab.XXXXXX)
mkdir "$job/public"
python3 scripts/family_pilot.py --case umul-4 > "$job/public/function.py"
echo '{"inputs":14,"outputs":14,"depth":64}' > "$job/public/case.json"
echo 'Multiply unsigned a=x[0..6] and b=x[7..13]. Full 14-bit product. All fields LSB first. Minimize reachable ANDs within the depth limit.' > "$job/public/task.txt"
python3 -m bench.run "$job/public" --dry-run --output "$job/dry"
python3 -m bench.run "$job/public" --truth /path/to/ex258.truth --candidate /path/to/out.aag --timeout 30 --output "$job/replay"
```

上例的 `function.py` 接收打包的 `f(x)`。若直接提供 `def f(a, b): return a * b`，將 `case.json` 設為 `{"inputs":14,"outputs":14,"depth":64,"fields":[7,7]}`。第一欄取最低 7 位，第二欄取接下來的 7 位。

加上 `--truth` 的 dry run 會逐輸入核對函數。執行求解程式時，將重驗指令的 `--candidate …` 換成 `--solver /path/to/solver.py --image IMAGE_ID --resources configs/resources/e0-cpu.json`，每次指定新輸出目錄。執行參數沒有預設值，求解模式必須明確給映像、資源設定檔與時限。主機會執行出題端的 `function.py`，只使用外圈已審核的規格。

求解模式需支援 Python `resource` 的主機、Docker CLI 與預載的 Linux 映像。單元測試使用 `python:3.12-slim`。用 `DOCKER_HOST` 或目前的 Docker context 選擇本機 Unix socket，用 `--image` 指定已審核的本機映像 ID。缺少本機 Docker 或該映像時，單元測試會跳過容器組。詳見[執行契約與 E0 缺口](./docs/protocol.md#本機開發-runner)。

## 短時限多輪校準

[多輪入口](./bench/loop.py) 沿用同一份題目與主機驗收。每題每模型各開一個離線容器。題內保留工作檔，下一輪收到先前程式、判定、反例、診斷與剩餘秒數。時限與輪數由命令列指定。更換模型或題目時使用新輸出目錄。

```sh
python3 -m bench.loop "$job/public" --truth /path/to/ex258.truth --output "$job/loop" \
  --model MODEL_ID --adapter /path/to/trusted-adapter --image IMAGE_ID \
  --resources configs/resources/e0-cpu.json --timeout 120 --turns 2
```

轉接程式由外圈提供，會使用該模型的額度。它接收一個模型 ID 參數，從 stdin 讀純文字提示，從 stdout 回傳一個 JSON 物件，含 `model`、`code` 與選填的 `usage`。回傳的模型 ID 必須符合要求。只在容器內執行 `code`。離線測試可參考[兩輪替身](./tests/test_loop.py)。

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

輸出保存在私有工作目錄。請勿提交模型對話、答案、登入資料或主機日誌。正式評測需完成隔離測試與基準凍結，並在同一模型內配對 E0 和 E1。
