# when / default 出力仕様

> **状態：実装済み（2026-12-16、`feature/2.0.0`。TAG 未付与）**。

条件付き arc（`when`）と、条件無しの arc（default）を `.lib` / `.v` にどう出すかを定める。

---

## 1. 基本方針

- **charao の出力構成は常に同じ。** PDK・系統（combinational / seq / IO）・measure によって変えない
- `default` / `ifnone` は省略の代わりではなく、**条件漏れに対する保険**として必ず置く
- 条件は**排他かつ網羅**であること

## 2. 出力ごとの仕様

| 対象 | 仕様 |
|---|---|
| **spice sim** | 全条件を sim する（等価な状態は畳む） |
| **`.lib` timing / internal_power** | 条件ごとの表（`when` 付き）をすべて書く ＋ **default（`when` 無し）を 1 つ** |
| **`.lib` leakage_power** | 条件ごとの値をすべて書く ＋ **default を 1 つ** |
| **`.lib` power_tin（入力ピンの internal_power）** | 出力が変わらない状態は `when` 付きで書かない。**default を 1 つだけ**書く（値は全状態の max） |
| **`.v` specify** | 条件ごとの `if (...)` をすべて書く ＋ **`ifnone` を 1 本** |

`.lib` の default、SDF の `CONDELSE`、`.v` の `ifnone` は、同じ 1 本の arc を 3 つの形式で書いたもの。
`.v` specify の遅延値 `(0,0)` は仮の値で、実際の遅延は SDF で入る。

出力が変わらない状態では、`when` 付きの表を書いても STA の結果は変わらない
（どの状態でも同じ「出力が変わらない遷移」の電力になるため）。sim はするが、
`.lib` には default の材料としてだけ使う（§5 `tmg_when_default`）。

## 3. default の値

**全条件の点ごとの max** とする。表（`cell_rise` / `cell_fall` / `rise_transition` /
`fall_transition` / `rise_constraint` / `fall_constraint` / `rise_power` / `fall_power`）ごとに、
index の各点で全条件の値の max を取る。leakage は全条件の値の max。

- 各点はどれかの条件の実際の値なので、`when` 値の範囲に必ず収まる。条件が決まれば STA は
  `when` 付きの arc を使い、決まらなければ default は arc の候補に加わるだけなので、
  **STA の max / min は変わらない**
- `default` しか見ない合成ツールでは悲観側になる
- 条件が 1 つしかない arc では、その条件の表と同じになる
- 表ごとに別の条件の値が混ざることがある（悲観側に寄るだけ）

## 4. `ifnone` の意味

信号が遷移したときに、側入力の状態がどの `if` 条件にも当てはまらない場合
（条件の書き漏れ、側入力が X / Z）に使う遅延。遷移が無ければ遅延は評価されない。
`ifnone` が無いと、このとき**警告なしで誤った遅延**になりうる。

## 5. 自動出力とフラグの扱い

- `when` 付きの group があれば、`.lib` の default と `.v` の `ifnone` を**対で自動出力**する
- `MyExpectCell` の `timing_default` / `power_default` は**廃止**する。
  既存の `mylogic_user.py` との互換のため指定は受け付けるが、無視して警告を 1 行出す
- specify の `;;` 終端も同様に廃止する（付いていても無視）
- 出し方を切り替える設定（config）は置かない（§1 の方針による）
- **timing check（`$setup` / `$hold` 等）には `.v` の `ifnone` を出さない**。Verilog の `ifnone` は
  module path にしか書けず、条件無しの check を足すと条件付きの check と二重に違反が出るため
  （2026-12-16 ダーマツ判断）。`.lib` の constraint には default を出す
- **`MyExpectCell` の条件は 2 種類**（ISS-00340、2026-12-18 ダーマツ判断）

  | キーワード | 使う measure | `.lib` | `.v` specify |
  |---|---|---|---|
  | `tmg_when` | delay / power_tout / leakage | `when` 付きの表 ＋ default | `if (...)` ＋ `ifnone` |
  | `tmg_when_default` | power_tin のみ | `when` は書かない。default（全状態の max）の材料だけ | 書かない（`ifnone` が受け持つ） |

  - 1 行に両方を書くとエラーで止める。`tmg_when_default` を power_tin 以外に使ってもエラー
  - group が `tmg_when_default` だけのときは、条件無しの表を 1 つ出す
- **`.md` には power_tin を状態ごとに出す**（`### INPUT PIN ENERGY`）。
  When 欄は `default (<状態>)` と書き、`.lib` の default がどの値の max かを追えるようにする

## 6. 実装（`charao/script/myExportLib.py`）

- default を 1 つ出す単位（group）：

  | 出力 | group の単位 |
  |---|---|
  | 出力ピンの timing | (related_pin, timing_type, **timing_sense**) |
  | 出力ピンの internal_power | (related_pin, timing_type) |
  | 入力ピンの constraint（setup / hold 等） | (related_pin, timing_type) |
  | 入力ピンの passive internal_power | (related_pin, timing_type) |
  | power_tin（入力ピン・inout ピン） | ピンごと |
  | min_pulse_width | ピンごと |
  | leakage | セルごと |

  timing_sense を分けるのは、側入力で極性が変わる arc（XOR 等）を pos / neg の 2 本で持つため
  （sky130 orig の xor2 と同じ形）。
- group に when 付きがあり、when 無しの block がまだ無いときだけ default を出す
- 点ごとの max は、**印字済みの LUT の値**を数値として比べ、各点で最大の条件の値（文字列）をそのまま採る。
  default の各点は必ずどれかの when の値と一致する。index が条件間で違えばエラーで止める
- **edge 構成の検査（ISS-00346）**：timing の default を作る前に、when ごとの edge 構成
  （出力ピンの timing は cell_rise / cell_fall、constraint は rise_constraint / fall_constraint、
  min_pulse_width は high / low）が全 when で同じかを調べ、違えばエラーで止める。
  when が成り立つと STA は default セット全体を無効化するため、片 edge だけの when があると
  もう片方の edge のパスが消える（OpenSTA 3.1.0 で実測）。clear / preset のように全 when が
  同じ片 edge なのは許す。internal_power は対象外（ISS-00240 で片方向を許容）

## 7. 回帰の確認

1. `when` 付きの block は、変更前の run と全点が同じ
2. default の各点が、`when` 値の点ごとの max と一致する
3. `when` 付きの group で default が無いものが 0 件
4. 入力ピンの power_tin に `when` 付きの block が 0 件
5. 入力ピンの power_tin の default が、`.md` INPUT PIN ENERGY の状態ごとの値の max と一致する

## 8. 関連

- `SPEC_specify.md`：`.v` specify の書式（§6 `ifnone`、§7 `.lib` との対応）
- `SPEC_logic_gen.md`：expect の自動生成（`tmg_when_default` を作る側）
- `charao/script/myExportLib.py`：`.lib` の default block、`.v` の `ifnone` を生成する箇所
