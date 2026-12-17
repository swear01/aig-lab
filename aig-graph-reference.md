# EPFL 原圖資料備查

[函數題庫](./aig-benchmarks.md)

歷史備查，獨立於本次 Function → AIG 研究。

## 原圖最佳化｜EPFL 20 題

取 [EPFL 官方版本 82d8cc6](https://github.com/lsils/benchmarks/tree/82d8cc6910419298e713a46644ed59fd3df53038) 的 [arithmetic](https://github.com/lsils/benchmarks/tree/82d8cc6910419298e713a46644ed59fd3df53038/arithmetic) 和 [random_control](https://github.com/lsils/benchmarks/tree/82d8cc6910419298e713a46644ed59fd3df53038/random_control) 目錄下全部原始 `.aig`。表中兩欄各自獨立，每張圖為一題。

| arithmetic | AND | D | random_control | AND | D |
|---|---:|---:|---|---:|---:|
| adder.aig | 1,020 | 255 | arbiter.aig | 11,839 | 87 |
| bar.aig | 3,336 | 12 | cavlc.aig | 693 | 16 |
| div.aig | 57,247 | 4,372 | ctrl.aig | 174 | 10 |
| hyp.aig | 214,335 | 24,801 | dec.aig | 304 | 3 |
| log2.aig | 32,060 | 444 | i2c.aig | 1,342 | 20 |
| max.aig | 2,865 | 287 | int2float.aig | 260 | 16 |
| multiplier.aig | 27,062 | 274 | mem_ctrl.aig | 46,836 | 114 |
| sin.aig | 5,416 | 225 | priority.aig | 978 | 250 |
| sqrt.aig | 24,618 | 5,058 | router.aig | 257 | 54 |
| square.aig | 18,484 | 250 | voter.aig | 13,758 | 70 |

- **深度上限 D**　逐檔解析 AIGER。輸入與常數深度為零，反相不加層，AND 取兩輸入的最大深度加一，D 取所有輸出的最大值。AND 數取原檔標頭。正式跑前用驗收器核對兩項數值。
- **隔離**　凍結工具後，每題只掛載匿名原圖。隔離歷史解、前緣、排名、題名與其他題的搜尋紀錄。EPFL 與 IWLS 可能同屬乘法等功能家族，僅主張保留測試電路。
- **計分**　每題每組一次。時限內在等價且深度 ≤ D 的候選與原圖中取最少 AND。各題減幅等權平均，另列兩類各自平均與逐題成本。
