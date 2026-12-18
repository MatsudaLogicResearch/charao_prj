# PROJECT

charao はオープンなセルライブラリのキャラクタライザです。

## はじめに

このリポジトリは [libretto](https://github.com/snishizawa/libretto) のフォークです。  
クレジットと著作権はすべて元の作者に帰属します。  
このフォークには独自の変更・拡張が含まれます。

現在の版は、組み合わせ回路セルと順序回路セルのタイミング特性・パワー特性のキャラクタライズに対応しています。
マルチスレッドに対応しており、すべての index を並列に sim します。

## インストール
```bash
pip install git+https://github.com/MatsudaLogicResearch/charao_prj.git
```

### 開発・E2E テスト環境（venv）

E2E テストをローカルで実行するには、次のパッケージを入れた venv を用意します。

```powershell
# venv を作成（初回のみ）
python -m venv .venv_charao

# 有効化
.venv_charao\Scripts\activate   # Windows
# source .venv_charao/bin/activate  # Linux/Mac

# charao とテスト用の依存を入れる
pip install -e .
pip install pyyaml pytest
pip install git+https://github.com/MatsudaLogicResearch/lrPymRPC_prj.git
```

## 必要なツール
- シミュレータ（ngspice を前提とします）
- Pandoc（Markdown のデータシートを PDF に変換する場合）

## 必要なファイル
- 概要
    - SPICE モデル
     - 標準（STD）セルと IO セルの SPICE ファイル
     - 設定ファイル（JSONC 形式）

- SPICE モデル
    - SPICE モデルのパスは、設定ファイル config_lib.jsonc の model_path で指定します。
    - スクリプトは次の形式のファイルを参照します。
    ```
    <ARGS.target>/<ARGS.fab_process>/.model_<ARGS.fab_process>_<ARGS.process_corner>.sp
    ```
    - 各ファイルには、実際の SPICE モデルファイルを読み込む include 文を書きます。

- STD / IO セルの SPICE ファイル
    - 標準セルと IO セルの SPICE ファイルのパスは、config_lib.jsonc の cell_spice_path と io_spice_path で指定します。
    - スクリプトは次のようなパスでこれらを参照します。
    ```
    config_lib.cell_spice_path/AND.sp
    config_lib.io_spice_path/GPIO.sp
    ```

- 設定ファイル
    - 次の 4 ファイルをこのディレクトリに置きます。
    ```
    <ARGS.target>/<ARGS.fab_process>/<ARGS.cell_vendor>/
      config_lib.jsonc    : 必須
      cell_comb.jsonc     : ARGS.cell_group が std のとき任意
      cell_seq.jsonc      : ARGS.cell_group が std のとき任意
      cell_io.jsonc       : ARGS.cell_group が io のとき任意
    ```
    - これらの設定ファイルで、SPICE モデルのパス、セル定義、IO の構成を与えます。

- Verilog プリミティブ（std_primitives.v）
    - `std_primitives.v` を `config_lib.jsonc` と同じディレクトリに置きます。
    ```
    <ARGS.target>/<ARGS.fab_process>/<ARGS.cell_vendor>/<ARGS.cell_revision>/std_primitives.v
    ```
    - 生成される Verilog がインスタンスする 4 つの UDP
      （`udp_iq_ff_n` / `udp_iq_ff_hn` / `udp_iq_latch_n` / `udp_iq_latch_hn`）を定義してください。
    - charao はこのファイルを `<result_path>/<lib_basename>_primitives.v` へそのままコピーします
      （`ARGS.cell_group=std` のときのみ）。ファイルが無ければ、プリミティブの出力は省きます。
    - 必要なインターフェースと移植手順は `docs/SPEC_primitives.md` を参照してください。


## 使い方

### オプション
```
usage: charao.py [-h] [-f FAB_PROCESS] [-v CELL_VENDOR] [-r CELL_REVISION] [-g {std,io}] [-u USAGE_VOLTAGE] [-p PROCESS_CORNER] [-t TEMP] [--vdd VDD]
                 [--vss VSS] [--vnw VNW] [--vpw VPW] [--target TARGET] [--cells_only [CELLS_ONLY ...]] [--mylogic_only [MYLOGIC_ONLY ...]]
                 [--measures_only [MEASURES_ONLY ...]]
                 [-s SIGNIFICANT_DIGITS] [-b BUILD_STAMP] [-w WORK_DIR] [--mylogic_user MYLOGIC_USER]


argument

options:
  -h, --help                                      : show this help message and exit
  -f FAB_PROCESS, --fab_process FAB_PROCESS       : FAB process name(use for only search PATH)
  -v CELL_VENDOR, --cell_vendor CELL_VENDOR       : CELL type or vendor ID(use for only search PATH)
  -r CELL_REVISION, --cell_revision CELL_REVISION : CELL revision(use for only search PATH)
  -g {std,io}, --cell_group {std,io}              : select cell_type(use for only to select macro)
  -u USAGE_VOLTAGE, --usage_voltage USAGE_VOLTAGE : usage voltage(use for only to create file name)
  -p PROCESS_CORNER, --process_corner PROCESS_CORNER :process condition
  -t TEMP, --temp TEMP  : temperature.
  --vdd VDD             : VDD voltage.
  --vss VSS             : VSS voltage.
  --vnw VNW             : NWELL voltage
  --vpw VPW             : PWELL voltage
  --target TARGET       : PATH to <target> directory
  --cells_only [CELLS_ONLY ...]                                  : list of target cell names. blank meas all cells.
  --mylogic_only [MYLOGIC_ONLY ...]                              : list of target mylogic module names (ex "comb_base" for mylogic_comb_base.py). blank meas all modules. combined with --cells_only by AND.
  --measures_only [MEASURES_ONLY ...]                            : list of measure_type names. blank meas all measure_type.
  -s SIGNIFICANT_DIGITS, --significant_digits SIGNIFICANT_DIGITS : significant digits.
  -b BUILD_STAMP, --build_stamp BUILD_STAMP                      : build-stamp for output files.
  -w WORK_DIR, --work_dir WORK_DIR                               : work directory.
  --mylogic_user MYLOGIC_USER                                    : PATH to User-define Logic entries file(ex myloic_user.py).

```

### liberty / verilog / markdown の生成
- コマンド
```bash
>python -m charao -g std -f OSU035 -v NORMAL -u 5.0 -p TT -t 25.0
```
- 結果
```
  OSU035CBV5P00NORMALV00.00.v
  OSU035CBV5P00NORMALV00.00_TTV5P00C25.lib
  OSU035CBV5P00NORMALV00.00_TTV5P00C25.md
```

### markdown から PDF への変換
- コマンド
```bash
/bin/pandoc OSU035CBV5P00NORMALV00.00_TTV5P00C25.md -o OSU035CBV5P00NORMALV00.00_TTV5P00C25.pdf -V documentclass=ltjarticle --pdf-engine=lualatex  -V tables-alignment=left -V geometry:margin=1in -N -V secnumdepth=4; 
```
- 結果
```
  OSU035CBV5P00NORMALV00.00_TTV5P00C25.pdf
```
## E2E テスト

E2E テストは、[lrPymRPC](https://github.com/MatsudaLogicResearch/lrPymRPC_prj) 経由でリモートの Linux サーバ上で charao を実行し、生成された `.lib` を期待値と照合します。

### 前提条件

- `pyyaml`・`pytest`・`lrPymRPC` を入れた venv（[開発・E2E テスト環境](#開発e2e-テスト環境venv) を参照）
- ngspice が入ったリモートサーバ（例：`192.0.2.10`）に接続できること

### テストシナリオ

| シナリオ | クラス | ライブラリ | セル | measure | 状態 |
|----------|-------|---------|------|----------|--------|
| std_comb_leakage_inv | `TestStdCombLeakageInv` | OSU035 / VENDOR / TT / 25°C / 5.0V | INV_1X | leakage | PASS (v0.9.4) |

### テストの実行

```powershell
cd charao_prj
.venv_charao\Scripts\activate

# 全 E2E テストを実行
pytest tests/test_e2e.py -v

# 特定のシナリオを実行
pytest tests/test_e2e.py::TestStdCombLeakageInv -v
```

### オプション

| オプション | 効果 |
|--------|--------|
| `-v` | テスト名を詳しく表示 |
| `--tb=long` | 失敗時にトレースバックをすべて表示（既定：short） |
| `--tb=no` | トレースバックを表示しない |

成功時にも lrPymRPC の出力（pip install のログ等）をすべて表示するには、`pytest.ini` で `lrpymrpc_verbose = true` にします。

### ログの出力先

| ログ | パス |
|-----|------|
| テスト結果 | `test_log/test_e2e.log` |
| lrPymRPC の実行ログ | `test_log/<scenario_name>/lrpymrpc.log` |

> 注：`test_log/` はテストセッションの開始ごとに作り直されます。

## ドキュメント

- [internal power 仕様](docs/SPEC_internal_power.md)：出力ピン／入力ピンの分離（`power_tout` / `power_tin`）、mylogic の entry の書き方、検証の指針（`0.9.14a01` で導入）
- [3 ステートセル対応仕様](docs/SPEC_three_state.md)：バスキーパ（HOLD）とトライステートのバッファ／インバータ（BUFZ / INVZ）のキャラクタライズ規則、three_state_enable / three_state_disable の arc、`delay_disable` の 1D テンプレート、新しい PDK への移植手順（`0.9.14a03` で導入）
- [順序回路 FF / SDFF セル対応仕様](docs/SPEC_seq_ff.md)：D フリップフロップのキャラクタライズ規則（GF180 の 8 系統：dffq / dffnq / dffrnq / dffnrnq / dffsnq / dffnsnq / dffrsnq / dffnrsnq）、命名規則（`<S>DFF[B]_<P\|N>C[_<P\|N>R][_<P\|N>S]`）、GF180 のラップ形式の vcode（`not gate + udp_iq_ff_n/hn + not gate`）、新しい PDK への移植手順（`0.9.14a06` で導入）
- [Verilog プリミティブ仕様](docs/SPEC_primitives.md)：生成する Verilog が必要とする 4 つの UDP（`udp_iq_ff_n` / `udp_iq_ff_hn` / `udp_iq_latch_n` / `udp_iq_latch_hn`）、ポート順と意味、入力の `<target>/std_primitives.v`、出力の `<lib_basename>_primitives.v`、新しい PDK への移植手順
- [セル定義 jsonc 仕様](docs/SPEC_cell_jsonc.md)：`std_comb.jsonc` / `std_seq.jsonc` の書き方 — `ports_dict`（ピン順は subckt と一致させる。電源ピンは値に実際のピン名を書く）、`template_kgn` と使えるテンプレートの種類、新しい PDK への移植手順
- [テンプレート生成仕様](docs/SPEC_make_templates.md)：`util_make_template4json.py` が測定から `templates` を決める方法 — 5 段階（`1.probe` / `2.report` / `3.scan` / `4.analyze` / `5.build`）、`index_1[min/max]` と `index_2[min]` の決め方、セルごとの `max_capacitance` の収束ループ、FF で `--measures_only` を使うときの注意（FF の delay の measure は `delay` ではなく `rising_edge` / `falling_edge`）
- [when / default 出力仕様](docs/SPEC_when_default.md)：条件付きの arc（`when`）と条件無しの default を `.lib` と `.v` にどう出すか — 全条件 ＋ default 1 つ（`.lib`）／`ifnone` 1 本（`.v`）を必ず対で出す。default は全条件の点ごとの max（`feature/2.0.0` で実装済み）

## ライセンス

- **charao 本体**：GNU General Public License v2.0 以降（`LICENSE` を参照）
- **`sample_target/gf180/fd/*/std_primitives.v`**：Apache License 2.0、
  Copyright 2022 GlobalFoundries PDK Authors。
  open_pdks の gf180mcu から派生し、charao 用にプリミティブ名を変えています
  （変更の告知はファイル内に記載）。
  ライセンスの写しは `sample_target/gf180/LICENSE-Apache-2.0.txt` にあります。

## 既知の課題（今後の作業）
4. IO とレベルシフタの多電源対応
5. 論理定義とネットリストの食い違いを見つける論理パーサ

## 対応済み
1. 対応する論理の拡充
 - 組み合わせ回路：多出力セル
 - 順序回路：ラッチ、スキャン
2. タイミング sim 用の Verilog 生成
3. トライステート
6. ユーザー定義の論理
