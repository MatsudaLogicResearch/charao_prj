# 組合せ論理の expect 自動生成

> **状態：実装済み（2026-12-18、`feature/2.0.0`。TAG 未付与）**。ISS-00340。

`mylogic_*.py` の `functions`（ブール式）から、`MyExpectCell` の表（`expect`）を機械的に作る。
手書きの表が要らなくなり、条件の書き漏れも起きない。

---

## 1. 対象

- `logic_type` が `comb`、`functions` があり、**`expect` を持たない** logic
- `expect` を手で書いた logic はそのまま使う（上書きしない）
- 順序回路（seq）は対象外

## 2. 式の文法

- 項：`i<n>`（入力）、`0`、`1`、`( )`
- 演算子：`!` `&` `^` `|`。**優先順位は `!` > `&` > `^` > `|`**
- 出力は `o<n>` のみ。解釈できない文字があればエラーで止める

## 3. 生成の規則

入力 x と、x 以外の入力（**側入力**）の状態 s のすべての組について：

| 条件 | 作る行 | 条件の指定 |
|---|---|---|
| どれかの出力 o で o(x=0,s) ≠ o(x=1,s) | delay + power_tout を x rise / x fall の 2 行 | `tmg_when` = s |
| 全出力で値が変わらない | power_tin を x rise / x fall の 2 行 | `tmg_when_default` = s |
| 入力の全状態（2^n） | leakage を 1 行ずつ | `tmg_when` = 全入力の状態 |

- `when` は**側入力をすべて書く**（入力番号の順）。論理に関係しない側入力も省かない
  （電力が変わるため。2026-12-18 ダーマツ判断）
- timing_sense：x が 1 のときの出力が 1 なら pos、0 なら neg
- `ival` の o には全出力の値を入れる（対象外の出力は sim では wfloat につながり、値は使わない）
- specify は各 (x, o, s) の 2 行目に `(x => o) = (0,0);` を付ける。`.v` の `if` / `ifnone` は
  `SPEC_specify.md` の規則で自動的に付く

## 4. 実装

- `charao/script/mylogic_gen.py`：`gen_comb_expect(functions)`、`fill_generated_expect(logic_dict)`
- `charao/script/charao.py`：logic_dict を読んだ直後に `fill_generated_expect` を呼ぶ。
  作った logic 名を `[INF]: expect generated from functions` で表示する

## 5. 手書きの表との違い（2026-12-18 確認）

- MUX2（32 行）/ MUX4（448 行）：`when` の並び順以外は同じ。手書きの表は削除した
- 10 logic：手書きの表が、論理で決まる側入力を `when` から省いていた。生成版は全部書く
- ADDF：手書きの表で、対象外の出力の `ival` が 6 行誤っていた（実害なし、ISS-00347 に記録）

## 6. 関連

- `SPEC_when_default.md`：`tmg_when` / `tmg_when_default` の出力仕様
- `SPEC_ival.md`、`SPEC_pin_oirc.md`：`MyExpectCell` の各欄

## 7. logic 名と入力番号の付け方（ISS-00358、2026-12-21）

PDK のセル名は logic 名に使わない。PDK のピンとのつなぎは `std_*.jsonc` の `ports_dict` で行う。

| 種類 | 名前 | 例（sky130 のセル → logic） |
|---|---|---|
| 反転しない AND-OR / OR-AND | `AO` / `OA` ＋ 各群の入力数 | `a21o` → `AO21`、`o2111a` → `OA2111` |
| 反転する AND-OR / OR-AND | `AOI` / `OAI` ＋ 各群の入力数（既存と同じ） | `a311oi` → `AOI311` |
| 入力に反転が付く | 末尾に、反転する入力の数だけ `B` | `and4bb` → `AND4BB`、`a21boi` → `AOI21B`、`a2bb2o` → `AO2BB2` |
| 多数決 | `MAJ3` | `maj3` |
| 全加算器の変種 | `ADDF_` ＋ 反転しているもの | `fahcin` → `ADDF_NCI`、`fahcon` → `ADDF_NCO` |

入力番号（`i<n>`）の並べ方：

- **AND / OR / NAND / NOR 系**：反転する入力を先頭（`i0`, `i1`）に置く。
  PDK によって反転ピンの位置が違う（sky130 の `and2b` は 1 本目の `A_N`、`or2b` は 2 本目の `B_N`）が、
  `ports_dict` で合わせる（例 `or2b`：`{"A":"i1","B_N":"i0",...}`）
- **AO / OA / AOI / OAI 系**：A 群 → B 群 → C 群 → D 群の順（`AOI21` 等と同じ）。反転する群の入力に `!` を付ける
- **全加算器**：`ADDF` と同じ（`i0`=A、`i1`=B、`i2`=CI ／ `o0`=SUM、`o1`=COUT）

確認（2026-12-21）：sky130 の組合せ回路 162 セルについて、`ports_dict` を通した真理値表を orig `.lib` の
`function` と全入力で突き合わせて一致。`a21o_1` / `or2b_1` / `fahcin_1` を部分 grid で sim し、
失敗 0、`.lib` の `function` / `timing_sense` と `.v` の `if` / `ifnone` が論理どおり。
