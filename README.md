# AIG Lab

**強模型該用來寫一支化簡程式，還是直接下場解每一題？**

題目是把一個函數合成等價的 AIG（只用 AND 與反相的電路），AND 越少、深度越淺越好。我們比較兩種做法：

| | A：純軟體搜尋 | B：直接解題（Freehand） |
|---|---|---|
| 解題時 | 只跑程式，不呼叫模型 | 模型全程參與，也能使用 A 的程式 |
| 程式碼 | [`harness/`](./harness/) 的 `baseline*`、`relay*` | [`agentq/freehand/`](./agentq/freehand/) |

兩邊的電路都由主機用全部輸入驗證，再依整條「深度對 AND 數」前緣計分，淺深度權重較高。

**目前在開發階段。** 現有題目在開發 A 時已經看過，結果不能支持或推翻主假設。正式比較尚未開始，[還缺的條件](./docs/protocol.md#正式比較前還缺什麼)列在執行規格。進行中的工作見[任務總表 #142](https://github.com/swear01/aig-lab/issues/142)，研究討論見 [#88](https://github.com/swear01/aig-lab/issues/88)。

- [研究提案](./docs/proposal.md#寫程式還是直接解題)
- [執行規格與計分](./docs/protocol.md#寫程式與直接解題)
- [B 的執行環境與隔離](./docs/environment.md#直接解題試跑)
- [A 的搜尋方法與用法](./docs/structure.md#非-llm-基準)

先前的研究已停止派題，紀錄保留：[E 系列結案](./docs/e3-results.md)、[Astra 自主研究](./docs/astra-run.md)（使用者決定停止，正式評測未完成）。

Agent 規則見 [AGENTS.md](./AGENTS.md)，目錄分工見 [docs/structure.md](./docs/structure.md)。容器資源只由 [configs/resources/](./configs/resources/) 決定。

## 目前可重現的部分

Python 3.9 以上，標準函式庫。從 repo 根目錄執行。

```sh
python3 -m unittest discover -s tests
python3 scripts/generate_cases.py | cmp - data/family-audit.csv
python3 scripts/generate_cases.py --case umul-4
```

[驗收原型](./bench/verify.py) 接收 AAG 或 binary AIGER 與獨立真值表，完整模擬組合電路，輸出反例、可達 AND 及深度。原型格式與容量限制見檔頭。

## 本機離線開發

這節與下一節是 E 系列留下的單題工具，仍可用來重驗電路。

[開發 runner](./bench/run.py) 每次處理一題、一個深度上限和一份候選。以下用出題器重建 7×7 無號乘法規格。只做 dry run 需要 Python，重驗另需本機真值表與既有圖檔。輸出存入私有目錄，請勿提交對話、答案、登入資料或主機日誌。

```sh
mkdir -p /var/tmp/aig-lab
job=$(mktemp -d /var/tmp/aig-lab/dev.XXXXXX)
mkdir "$job/public"
python3 scripts/generate_cases.py --case umul-4 > "$job/public/function.py"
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
