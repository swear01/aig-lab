# E0 原始碼映像

[多階段 Dockerfile](../harness/images/Dockerfile) 固定 Linux amd64 的 CUDA 開發映像 digest。ABC、Yosys、GPU aig 及 CaDiCaL 由原始碼建置。下載階段核對 SHA-256，編譯階段停用網路。最終映像包含編譯來源與標頭，另從建置階段複製工具和 Python 模組。ABC 與 GPU aig 取自 swear01 對應 repo 的 `aig-lab` 分支，其餘來源與上游相同。工具原始碼的修改一律提交到該工具的 `aig-lab` 分支，本 repo 不放修補檔；其他上游工具只在確實需要修改時才建立分支。建置上下文由 [allowlist](../harness/images/.dockerignore) 限定。

## 建置與分發

從 repo 根目錄使用本機 Docker 和 BuildKit。下載階段需連線至 Ubuntu、GitHub 與基底映像來源。`JOBS` 指每個建置階段的平行編譯數，BuildKit 可同時建置多個階段。

```sh
python3 -m harness.images.build --jobs "$JOBS" --out "/var/tmp/aig-lab/$BUILD_ID"
```

要限制建置使用的 CPU 時，先建立 `docker-container` 驅動的 buildx builder（`--driver-opt cpuset-cpus=…`；`taskset` 管不到 BuildKit），再加 `--builder NAME`。此時只在輸出目錄寫出 `image.tar`（OCI 格式，另附 `manifest.json`，classic 與 containerd store 都能載入）與 `manifest.json`，不動 Docker 映像庫；`docker load -i image.tar` 之後，containerd store 以 manifest digest 為映像 ID。

使用新目錄。解析本機 Docker 端點後，建置、映像檢查與匯出都使用輸出目錄下獨立的 `.docker` 設定，不沿用操作者的 Docker CLI 登入或代理設定。建置完成後的 `manifest.json` 可作為批次的 `--manifest`，其 `image` 物件對應版本目錄的 `image.json`（例如 [E0](../configs/versions/e0/image.json)）。建置入口不會自行改寫批次。保留原始 `metadata.json`、`run.json`、建置日誌和映像。先在一台建置，再用 `docker image save` 和 `docker image load` 傳遞同一份映像。兩機均需通過 [config digest 與有序 RootFS 驗證](./environment.md#執行與驗收)。

Ubuntu 套件以建置當下套件庫解析，版本列於映像內 `/opt/eda/packages.tsv`。不同時間重建可能得到不同 digest。更換映像後須更新設定、重新審核及試跑。正式模型預算和停止政策不由建置腳本決定。

## 離線內容

| 項目 | 提供範圍 |
|---|---|
| ABC、Yosys | Yosys 及對應的 ABC、cxxopts gitlink 版本，含建置所需原始碼。Yosys 透過 `ABC` 指定外部執行檔絕對路徑。ABC 取自 [swear01/abc](https://github.com/swear01/abc) 的 `aig-lab` 分支（以 YosysHQ/abc 固定 commit 為底，E1）：家目錄和目前目錄都沒有啟動檔時，改讀 `ABC_RC` 指定的檔案。映像把 `ABC_RC` 設為 `/opt/src/abc/abc.rc`，所以 `resyn2`、`compress2rs` 等別名可以直接使用；`abc -s` 仍會略過所有啟動檔，所以加 `-s` 時別名不可用，要寫全名。 |
| GPU aig、explorer | 固定 swear01/AIG `aig-lab` 分支的 commit，含 CUDA 引擎、CLI、CLI11、CaDiCaL 及 `aigdriver`、`objective`。不帶研究資料、歷史搜尋腳本與題解。使用專案的 `AIG_ALLOW_OTHER_COMPILER` 選項搭配系統 GCC 15 和 CUDA 13.5。該分支（E1）在 CLI 新增 `help`，列出全部指令與具名流程，`help NAME` 顯示單一指令的選項，命令列 `aig help [NAME]` 行為相同；移除未實作的 `rewrite_pair`。 |
| mockturtle、kitty、lorina、bill、percy | 固定 mockturtle v0.3 內附的一組相容標頭與支援庫。用 C++17 建圖並連結 SAT 範例。未啟用可選的 nauty 及所有替代 SAT 後端。 |
| Python、NumPy、pybind11 | 提供 Python 開發標頭及可重編的 `lab_aig.Graph`，可建圖、查閘數和寫出 AIGER。尚未涵蓋完整 LSILS API。E1 加入純 Python 的 [`aigtools`](../harness/images/aigtools.py)：讀入 ASCII 或二進位 AIGER，依驗收器規則計算可達 AND 與深度，逐輸入比對 `/task/function.py`，並寫出只含可達 AND 的圖；深度超過題目上限時，結果另附 `depth_limit` 與提示（先 `rewrite -d --rounds 0` 降深度，再 `kick3 --max-depth L` 在上限內回收 AND；`--max-depth` 低於目前深度會直接報錯）；`python3 -m aigtools --convert in.aag out.aig` 把 ASCII 轉成 ABC 能讀的二進位格式（ABC 讀 ASCII 會失敗，但仍以狀態 0 結束）。結果只供探索，判定仍由主機。E1 另加入 [`taskaig`](../harness/images/taskaig.py)：在全部輸入上執行 `/task/function.py`，把每個輸出的真值表交給 ABC 建出保證等價的起始圖（預設流程 `collapse; muxes; strash; dc2`），回報 AND、深度與深度上限，超過 100,000 AND 時以狀態 1 結束。，產生的圖可用 `aigtools` 核對。 E2 加入 [`aigsearch`](../harness/images/aigsearch.py)：`python3 -m aigsearch in.aig out.aig --max-depth L --time T [--seed S] [--jobs J] [--aig]`，以多個並行 worker 對目前最佳圖隨機套用通用 ABC 流程（`--aig` 另加 GPU aig 流程），只保留深度不超過 L 且經 ABC `cec` 證明等價的更小圖，每次改進即寫出 `out.aig`；找不到深度內的圖時以狀態 1 結束。不含任何題目資訊。E2 另加入純 Python 的 [`aigwords`](../harness/images/aigwords.py)：以單一結構雜湊建圖器產生通用字組元件（加減法器含 ripple 與三種平行前綴、比較與 min/max、abs、多工器、解碼器、優先編碼器、桶式移位與旋轉、array／Wallace／Dadda 乘法器與多運算元加法、popcount），可由 Python 組合或用 `python3 -m aigwords OP out.aig --widths …` 單獨產生，回報 AND 與深度。不含任何題目資訊。E3 加入 Python 套件 [`aigblocks`](../harness/images/aigblocks/)：以 `aigtools.Aig` 為圖型別的小型積木，每個都有 Python API 與 CLI（`python3 -m aigblocks list`），分為單步轉換（ABC、命名流程、`&deepsyn`、GPU aig、Yosys、collapse）、由結構或真值表建圖（BDD、Davio、SOP、Shannon、對稱分解、輸入順序搜尋）、量測（統計、窮舉等價、slack）、局部操作（輸出 cone、合併、cut window 改寫）、深度與面積（`depth_fix`、`shrink_under`）及搜尋元件（快照池、選取、平行、背景工作）。下列是沒有使用紀錄支持的新提案：`critical_depth`、`weighted` 選取、`accept` 規則、`Budget.slice`。E3 的 `aigsearch` 改為只用這些積木寫成的範例腳本：步驟清單、接受與回退規則、等價檢查時機、快照與從任一快照續搜都可由命令列或 JSON 設定檔更改，也可複製到 `/work` 修改；預設仍是一行指令。積木與範例都不含任何題目資訊。 |
| GCC/G++、CMake、CUDA | 包含編譯器、開發標頭及 Ninja，保留編譯和修改工具所需相依。驅動由主機提供。 |
| CaDiCaL | 提供命令列、AIG 所需的修補版原始碼。外圈驗收方式維持既有獨立窮舉驗證。 |

README.txt 的「Changing a tool」一節告訴模型：改工具很實用，原始碼在 `/opt/src`（`abc`、`yosys`、`aig`、`cadical`、`cli11`、`lsils`），複製用 `cp -a`，改一個檔後 `rebuild` 只需數秒（4 核實測：abc 約 1 秒、Yosys 約 8 秒、aig 約 11 秒），並附改 ABC 指令說明文字、重編、執行新執行檔的最小範例；`check_tools` 把該範例原樣取出執行並記錄耗時。映像保留 ABC、Yosys 的物件檔與 aig 的 Ninja 建置目錄（`/opt/src/{abc,yosys,build-aig}`），`rebuild` 重用，所以改單一檔案只重編該檔；複製要用 `cp -a` 以保留檔案時間。aig 建置目錄在 `/work/src` 路徑下產生，路徑與模型複製位置相同，CMake 才接受搬動。mockturtle 為純標頭，實測預編譯標頭只省約 1.8 秒標頭解析（重程式 `-O2` 約 8.4 秒，實例化佔大宗），且含 bill/percy 的標頭會與 abcsat 衝突，故未採用。

通用建圖範例由 `lab_aig` 和 LSILS 提供。既有 IWLS 工作區含題目相關實作，未整包納入。來源及二進位雜湊見 `/opt/src/SHA256SUMS.sources` 和 `/opt/eda/SHA256SUMS`。

## 改寫與驗證

內圈讀取 [工具索引與範例](../harness/images/README.txt)，內含面積與深度導向的 ABC 流程（含 `&get`/`&put` 與 mapping 的先後規則）、局部攤平後再平衡的通用作法，以及用 `subprocess.Popen` 在背景執行 `&deepsyn -T` 的寫法；README 不含任何題目資訊。可在 `/work` 修改副本及重編。[離線整合測試](../harness/images/check_tools.py) 使用兩個單位元欄位、單位元 AND 輸出及獨立驗收表。使用外圈已審核的同規格 fixture，從本機選擇空閒槽位，執行前明確指定時限。

```sh
python3 -m bench.run "$CASE" --truth "$TRUTH" --solver harness/images/check_tools.py \
  --image "$IMAGE_ID" --resources configs/resources/e0-gpu.json --cpuset "$CPUSET" \
  --timeout "$SECONDS_LIMIT" --output "/var/tmp/aig-lab/$CHECK_ID"
```

測試先驗證原工具與 ABC 預設別名（含 `abc -s` 略過別名），用 `aigtools` 核對 AND fixture、反相輸出與讀寫往返，用 `taskaig` 為 AND fixture 建圖並以 ABC `cec` 對照 Yosys 建的圖、以 `aigtools` 核對，用 `help` 列出 GPU aig 的指令，在測試圖上逐一執行並確認 `rewrite_pair` 已移除，確認命令列 `aig help [NAME]` 與腳本內 `help` 輸出相同，以 `aigsearch` 在加法器上搜尋（深度不超過輸入，以 `cec` 確認結果等價且 AND 不增加），把 README 的三個積木組合範例原樣取出執行，逐一執行 `aigblocks` 的命名流程、GPU 流程與需要實際工具的 CLI 積木並以 `cec` 確認等價，對 `aigwords` 的每個元件與架構在小位寬上逐一模擬全部輸入，並以 `cec` 對照其 array、Dadda 與 Yosys 乘法器，再把 README 的 ABC 流程、背景搜尋範例與降深度流程原樣取出（降深度流程把 48 層的漣波加法器壓到 24 層內），在小圖上逐條執行（發現 ABC 錯誤字串即失敗，並以 `cec` 確認輸出與輸入等價），以 `cp -a` 複製含建置樹的 `/opt/src`，向 ABC、Yosys 和 GPU aig 的副本各改一個原始檔並增量重編，記錄每個工具的耗時，逐一確認實際執行檔含該修改，再次執行 GPU 往返，最後由容器外驗收圖。每次測試使用新容器，不呼叫模型。
