# when / default 出力仕様

> **状態：仕様確定（2026-12-16）・未実装**（`feature/2.0.0` で実装予定）。
> 実装までは `SPEC_specify.md` §6・§7 の現行の動き（`;;` と `timing_default` を手で指定）が有効。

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
| **`.v` specify** | 条件ごとの `if (...)` をすべて書く ＋ **`ifnone` を 1 本** |

`.lib` の default、SDF の `CONDELSE`、`.v` の `ifnone` は、同じ 1 本の arc を 3 つの形式で書いたもの。
`.v` specify の遅延値 `(0,0)` は仮の値で、実際の遅延は SDF で入る。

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
- specify の `;;` 終端も同様に不要になる
- 出し方を切り替える設定（config）は置かない（§1 の方針による）

## 6. 回帰の確認

1. `when` 付きの block は、変更前の run と全点が同じ
2. default の各点が、`when` 値の点ごとの max と一致する
3. `when` 付きの group で default が無いものが 0 件

## 7. 関連

- `SPEC_specify.md`：`.v` specify の書式（§6 `ifnone`、§7 `.lib` との対応）
- `charao/script/myExportLib.py`：`.lib` の default block、`.v` の `ifnone` を生成する箇所
