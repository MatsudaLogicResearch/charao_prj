#!/usr/bin/env python3
# -*- coding: utf-8 -*-
###############################################################################
# This file is part of charao.
#
# Based on OriginalProject (https://github.com/snishizawa/libretto)
# Original copyright (C) 2022-2025 Original Author
# Modified by MATSUDA Masahiro, 2025
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
###############################################################################
import argparse, re, os, shutil, subprocess, threading
from pydantic import BaseModel, model_validator, Field, ConfigDict
from typing import Any
from itertools import groupby
import datetime, locale, time

from .myItem import MyItemTemplate
from .myFunc import my_exit

import time

class MyLibrarySetting(BaseModel):
  #--- ISS-00225: jsonc の未知キーを黙って無視せずエラーにする。
  #    pydantic の既定（extra="ignore"）では config_lib.jsonc のキーを打ち間違えても
  #    無警告で既定値のまま走るため、 変更が効いていないことに気付けない。
  model_config = ConfigDict(extra="forbid")

  #=====================================
  # class variable

  #=====================================
  # instance variable by BaseModel
  
  isexport    : int = 0;
  isexport2doc: int = 0;
  delay_model : str = "table_lookup"

  #--- update by config_lib_common.jsonc
  process_name     : str = "FAB0P80"
  lib_vendor_id    : str = "VENDOR"      
  model_path       : str = "./target"
  #--- ISS-00184: モデルファイルは .lib <file> <section> で読む。
  #    ここは PDK 既定のセクション名（config_lib.jsonc で上書き）。
  #    セル個別に変えたい場合は cell_info 側の model_section が優先される。
  model_section    : list[str] = Field(default_factory=lambda: ["mos"])
#  cell_spice_path  : str = "./spice"     
# io_spice_path    : str = "./spice"
  result_path      : str = "./rslt"
  revision         : str = "V1"
  vdd_name         : str = "VDD"
  vss_name         : str = "VSS"
  vdd2_name        : str = ""
  vss2_name        : str = ""
  pwell_name       : str = "VPW"
  nwell_name       : str = "VNW"    
  vddio_name       : str = ""
  vssio_name       : str = ""
  voltage_unit     : str = "V"
  capacitance_unit : str = "pf"
  resistance_unit  : str = "Ohm"
  current_unit     : str = "mA"
  leakage_power_unit: str = "pW"
  energy_unit       : str = "fJ"
  time_unit         : str = "ns"
  #--- self calculated after instaciation
  file_model        : str = "model_tt.spi"; #
  lib_name          : str = "libname"     ; #
  dotlib_name       : str = "libname.lib" ; #
  doc_name          : str = "libname.md"  ; #
  verilog_name      : str = "libname.v"   ; #
  primitives_name   : str = "libname_primitives.v"; # ISS-00172
  cell_name_suffix  : str = "libname_"    ; #
  voltage_mag       : float = 1.0         ; #
  capacitance_mag   : float = 1e-12       ; #
  resistance_mag    : float = 1.0         ; #
  current_mag       : float = 1e-3        ; #
  leakage_power_mag : float = 1e-12       ; #
  energy_mag        : float = 1e-15       ; #
  time_mag          : float = 1e-9        ; #
  
  #--- update by config_char_cond.jsonc
  cell_group                  : str = "std"  ;#usually set by argv.
  usage_voltage               : float=5.0    ;#usually set by argv.
  process_corner              : str = "TC"   ;#usually set by argv.
  #operating_condition        : str = "TCCOM";#usually set by argv.
  #process                    : float = 1.0  ;#usually set by argv.
  temperature                 : float = 25.0 ;#usually set by argv.
  vdd_voltage                 : float = 5.0  ;#usually set by argv.
  vss_voltage                 : float = 0.0  ;#usually set by argv.
  vdd2_voltage                : float|None = None  ;#usually set by argv.
  vss2_voltage                : float|None = None  ;#usually set by argv.
  nwell_voltage               : float = 5.0  ;#usually set by argv.
  pwell_voltage               : float = 0.0  ;#usually set by argv.
  vddio_voltage               : float|None = None  ;#usually set by argv.
  vssio_voltage               : float|None = None  ;#usually set by argv.
  logic_threshold_high        : float = 0.8  ;#
  logic_threshold_low         : float = 0.2  ;#
  logic_high_to_low_threshold : float = 0.5  ;#
  logic_low_to_high_threshold : float = 0.5  ;#
  #--- ISS-00364: 下の const_judge_threshold_rise/fall と sim_time_const_threshold(_ratio) は**廃止**。
  #   古い config を読めるように定義だけ残す（extra="forbid" のため）。 値はどこでも使わない。
  #   const は FF / LAT / ICG とも threshold 50% と const_degrade_time で判定する。
  #--- ISS-00218(A): const 判定量 judge_dly の TRIG 側閾値（入力信号＝制約ピン / CLK 側）。
  #   TARG（出力）は従来どおり logic_*_to_*_threshold（50%）。 .lib に出る値・ヘッダ宣言には一切影響しない。
  #   遷移の「開始側」に置く（rise=0.1 / fall=0.9）。 50% 基準では nominal に
  #   「入力が 50% から実効的な確定点まで進む時間」が混入し、 slew が緩いほど判定量が
  #   小さく評価される。 開始側に置くと slew とともに必ず大きくなる側に出るため、
  #   絶対値 threshold（sim_time_const_threshold）の意味が corner 間で安定する。
  #   遷移完了側（rise=0.9）は judge_dly が負になり得て abs()+running-min の判定が
  #   壊れる（ISS-00221 と同じ失敗モード）ため採らない。
  const_judge_threshold_rise  : float = 0.1  ;# rise arc の TRIG（VDD 比）
  const_judge_threshold_fall  : float = 0.9  ;# fall arc の TRIG（VDD 比）
  #--- ISS-00218(B): const 掃引の終了判定に使う劣化量の閾値を、基準遅延 d0 に比例させる係数。
  #   閾値 = min(sim_time_const_threshold, d0 × 本係数)。 d0 は judge_dly の running-min。
  #   0.0（既定）で比例項を無効化＝従来どおり sim_time_const_threshold の絶対値のみ。
  #   Why: judge_dly の nominal はセル・corner で桁が違う（gf180 latrnq_1 で 0.343〜1.437 ns）。
  #     絶対値 0.1 ns 固定だと、 nominal が小さいセルほど判定が甘くなり、 掃引が進みすぎて
  #     制約値が小さく（STA 上は楽観側に）出る。 判定量が judge_dly なので、 閾値も同じ量の
  #     スケールに紐づける。
  sim_time_const_threshold_ratio : float = 0.0
  #--- ISS-00364 / ISS-00365（2026-12-27 ダーマツ指示）: const（FF / LAT / ICG の setup / hold / recovery）の
  #   許容量 [time_unit]。 判定用遅延が d0 + 本値 を超えたら fail（d0 = 十分離したとき＝掃引の最初の点の判定用遅延）。
  #   FF は CLK->Q、 LAT / ICG は 制約信号->出力（ICG の E/TE rise は CLK->Q）。 threshold は 50%。
  #   LAT / ICG の hold・removal・ICG の E/TE fall は電圧判定で、 本値は使わない。
  #   Why: d0 に比例する許容量（旧 const_degrade_ratio・sim_time_const_threshold_low/_high、 廃止）は、
  #     d0（CLK->Q）によって精度が変わり、 必要な sim の精度も d0 で変わった（ISS-00365）。 0 以下はエラー。
  const_degrade_time : float = 0.01
  #--- ISS-00364 / ISS-00365（2026-12-27 ダーマツ指示）: const（setup / hold / recovery / removal）の sim の maxstep の下限 [time_unit]。
  #   0.0（既定）＝従来どおり tmax_low / tmax_high（と maxstep の probe）で決める。
  #   0 より大きいと、 探索の段ごとに maxstep = max( min(段の刻み x 0.1, slew x 0.1), 本値 ) にする
  #   （tmax_low / tmax_high の clamp は掛けない。 sim_segment_timestep_min の格子へ切り上げる）。
  #   d0 を取る点も本値。 maxstep の probe（_p0）は省く（結果を使わないため）。
  #   Why: 許容量（const_degrade_time）より十分小さい揺れで済む範囲で、 粗い段の sim を速くする。
  #     maxstep による判定用遅延の揺れ：2 ps でほぼ 0、 10 ps で最大 0.63 ps、 100 ps で最大 3.4 ps（gf180 dffq_1）。
  const_tmax : float = 0.0
  #--- ISS-00218(B): min_pulse_width 掃引の劣化判定に使う閾値 [ns]。
  #   従来は sim_time_const_threshold を const（setup/hold/recovery）と共用していたが、
  #   const 側に比例項（sim_time_const_threshold_ratio）を入れたことで、 同じキーが
  #   measure によって違う意味を持つ状態になったため分離した。
  #   min_pulse は判定量が prop と trans の 2 つ（OR 判定）で、 trans は掃引でほとんど
  #   変化しない（実測 2%）ため比例項は設けない。 既定値は従来と同じ絶対値のみ。
  sim_time_pulse_threshold       : float = 0.1
  #--- ISS-00220: const 掃引の高速化を有効にするか（既定 True）。
  #   True で 0 回目（準備 run）に _t_init3 時点の内部ノード電圧を取得し、 1 回目以降は
  #   nodeset で復元して測定区間だけ回す（時間軸は jp2 側で + _t_ofs するだけ）。
  #   掃引で変わるのは制約信号 / CLK の相対位置だけで、 _t_init3 より前の状態は全掃引点で共通。
  #   False で従来動作（0 から回し直す）。 値が合わないときの切り分け用に残す。
  #   内部ノードが取れないセル・LAT/ICG の hold（電圧判定）は True でも自動的に従来動作へ落ちる。
  #-- ISS-00327(2026-09-05): 既定を False へ。`.nodeset` を過渡状態の復元に使っていたのが誤りで
  #   `.ic` へ修正したが、それでも ISS-00234 の failure は消えず、無効化すると消えるため。
  const_start_offset_enable      : bool  = False
  energy_meas_low_threshold   : float = 0.01 ;# ISS-00117: 必ず 0.01 以上を設定。 myTbParam.py の meas_energy=1 補正で 0.99×low → 負電圧化を防ぐため。
  energy_meas_high_threshold  : float = 0.99 ;# ISS-00117: 必ず 0.99 以下を設定。 myTbParam.py の meas_energy=1 補正で 1.01×high → VDD 超過化を防ぐため。
  hold_meas_low_threshold     : float = 0.01 ;#
  hold_meas_high_threshold    : float = 0.99 ;#
  slew_derate_from_library    : float = 1.0  ;# .lib header value (stored = phys threshold-window time; STA: actual = stored * derate)
  leakage_offset              : float = 0.0  ;# ISS-00165: leakage の嵩上げ値（全セルに一律加算する定数）。 単位は leakage_power_unit（表示単位）。
                                              #   0.0 = 嵩上げ無し（従来動作、 未設定 PDK の後方互換）。 gf180 は 5e-05。
                                              #   orig は sim で再現できない一律成分（レイアウト実体 or vendor 規約）を全セルに持つ。
                                              #   実測：orig - charao が 1x〜20x 駆動の全域で 4.90〜5.00e-05 一定（＝clamp でなく加算）。
                                              #   物理セル（fill/endcap 等）は measure ゼロのため、 この値がそのまま出力される。
  leakage_stable_time         : float = 1.0  ;# ISS-00166: leakage op 前段 tran(=tslew_in)の絶対時間（単位 time_unit）で、 nodeset に渡す内部ノード電圧を静定させる。 1.0=1ns（gf180 は 1ns で 10ns と同結果＝sim 短縮のため 1）。 静定が足りないプロセスでのみ増やす。（貫通対策は別途 pleak=min）

  #slope  : list[list[Any]]= Field(default_factory=list); # [[1, 2, 3, "slope1"],[2, 3, 4, "slope2"]]
  #load   : list[list[Any]]= Field(default_factory=list);
  #slope  : dict[str,list[float]]= Field(default_factory=dict); # {"slope1":[1, 2, 3]},{"slope2":[2, 3, 4]}
  #load   : dict[str,list[float]]= Field(default_factory=dict); # {"load1":[1, 2, 3]},{"load2":[2, 3, 4]}
  #slope_loads : dict[str,MyItemSlopeLoad] =Field(default_factory=dict);
  templates : list[MyItemTemplate] =Field(default_factory=list);
  input_voltages : dict[str,Any] =Field(default_factory=dict);
  output_voltages : dict[str,Any] =Field(default_factory=dict);
  
  #--- update by mylogc_user.py (class variable)
  logic_dict : dict[Any,Any] = {}
  #--- (ISS-00172) loaded from <target>/<vendor>/<rev>/primitives.v
  code_primitive : str = ""
  
  ## characterizer setting 
  work_dir :str = "work"
  #tmp_dir  :str = "work"
  #tmp_file :str = "__tmp__"
  simulator : str = "ngspice"
  runsim   :str = "true"
  spiceinit: list[str] = []
  num_thread : int = 1
  sim_nice :int = 19
  wave_raw : bool = False   # ISS-00078: True で ngspice の sim 結果を sim 個別 dir の sim.sp.raw に保存（DUT cell port を階層参照で .save）

  # ISS-00219: maxstep（.tran の内部積分ステップ上限＝第 4 引数）の算出パラメータ。 単位 ns。
  #   maxstep = max(tmax_low, min(slew * 0.198, tmax_high))
  #   .tran の第 1 引数（TSTEP＝印字刻み）は解像度にも収束にも効かないため maxstep と同値を渡す。
  #   旧 simulation_timestep_min/max（= maxstep/20 を挟んでいた）の 20 倍が等価値。
  tmax_high : float = 20.0     # maxstep の上限 (ns)
  tmax_low  : float = 0.02     # maxstep の下限 (ns、 旧既定 1ps x 20 = 20ps)
  # ISS-00188: power_tin だけ下限を分ける。 下げすぎると LTE が逆方向に暴走するため。
  #   粗すぎる → power_tout の大負荷点が `Timestep too small ... vrel#branch` で落ちる（下げて解消）
  #   細かすぎる → power_tin の最速 slew が `Timestep too small ... vclk#branch` で落ちる（戻して解消）
  #   SKY130 実測（2026-08-05）: 全 measure 0.002 では power_tin が 109 件失敗。
  #   power_tin だけ 0.02 に戻すと 0 件。 他 measure は 0.002 で失敗なし。
  #   未指定なら tmax_low と同じ値を使う（従来動作）。
  # ISS-00219: const / delay / mpw で、 出力遷移 trans_out に何点のサンプルを乗せるか（単位＝点数）。
  #   maxstep = min(maxstep, trans_out / この値) で上限を被せる（絞る方向のみ）。
  #   trans_out は maxstep に依存する測定値（粗いと過大に出る）ため、 掃引位置を固定したまま
  #   反復して収束させる（改善 20% 未満で打ち切り、 上限 4 回）。
  #   0.0 で無効＝従来動作。 実測（sky130 dfxtp_1 setup 最悪点）では 2.0 で orig との差が
  #   5.0064 → 0.0474 ns（1/106）に改善、 コストは const 1.13 倍 / delay 1.05 倍。
  simulation_points_per_transition : float = 0.0
  simulation_slew_min : float = 0.001   # min_pulse_width / setup / hold 等の PWL slew 用（ns 単位、 default 1 ps）
  #-- ISS-00234(2026-08-22、 ダーマツ判断): pre-charge SW（ISS-00076）のゲートランプ幅[ns]。
  #   simulation_slew_min から切り離した専用値。 A4 は DUT の入力波形ではなく **アナログ SW の
  #   ゲート制御**で、 SW_PRECHARGE は Ron=0.1Ω → Roff=1GΩ の 10 桁をヒステリシス付きで通過する。
  #   simulation_slew_min を 1 ps -> 10 ps にしたところ、 このランプの途中で LTE が破綻し
  #   sky130 dfrtp_1 に 16 件の `Timestep too small` が出た（run_tm03_sky、 t=3.00667 ns）。
  sw_ramp_time        : float = 0.001   # pre-charge SW のゲートランプ幅（ns 単位、 default 1 ps）
  # ISS-00160: simulation_slew_for_pulse は廃止。min_pulse のパルス slew は templates の kind=mpw（index_1）で指定。
  sim_pulse_max       : float = 2.0
  sim_prop_max        : float =10.0
  sim_prop_tri_max    : float =20.0
  sim_prop_io_max     : float =20.0
  sim_prop_io_tri_max : float =20.0
  sim_d2c_max         : float = 5.0
  sim_c2d_min         : float =10.0
  sim_c2d_max         : float =200.0
  sim_c2d_max_per_unit: float = 10.0; # additional delay per 1ps.
  #sim_c2d_max         : float = 5.0;
  sim_segment_timestep_start : float = 1.0
  sim_segment_timestep_ratio : float = 0.1
  sim_segment_timestep_min   : float = 0.001
  #--- ISS-00369（2026-12-31 ダーマツ承認）: const（setup / hold / recovery / removal）の境界の探し方。
  #   "bisect"（既定）＝ sim_segment_timestep_min の格子の上で二分に詰める（1 点 13〜16 回）。
  #     探索範囲の端がおかしい（pass 側の端が fail、 fail 側の端が pass）ときはエラーで止める。
  #   "linear" ＝ 従来の段ごとの線形スキャン（1 点 34〜50 回。 pass 側の端が fail でも 0 を返して進む）。
  #   min_pulse_width も同じ切り替えに従う（2027-01-01 追加）。 pass 側の端 = sim_pulse_max、 fail 側の端 = 0
  #   （平らな部分 0）。 0 が pass ならそれを答えにする（エラーにしない。 線形も 0 を候補に入れている）。
  sim_const_search           : str   = "bisect"
  #--- ISS-00369（2026-12-31 ダーマツ承認）: bisect の fail 側の端の余裕 α [time_unit]。 制約信号と CLK を
  #   fail の順に α だけ離した位置を端にする（setup / recovery：CLK の終了 ＝ 制約信号の開始 − α、
  #   hold：CLK の開始 ＝ D の終了 ＋ α、 removal：CLK の開始 ＝ 解放の終了 ＋ α）。 FF / LAT 共通。
  #   orig の const の負の側の最大（gf180：hold −1.672 ns）を含む大きさにする。 端が pass ならエラーで止まる。
  #   linear では使わない（従来の端のまま）。 0 以下はエラー。
  const_fail_margin          : float = 3.0
  sim_time_const_threshold   : float = 0.001   #-- ISS-00364 で廃止（古い config を読めるよう残す。値は使わない）
  sim_time_end_extent        : int   = 10    ;#
  sim_tsim_end4hold          : float = 50.0
  sim_pullres_std_enable     : float = 100000   # std cell driver (~kΩ) override level
  sim_pullres_std_disable    : float = 0.1      # std cell disable force-drive
  sim_pullres_io_enable      : float = 100      # io cell strong driver level
  sim_pullres_io_disable     : float = 1        # io cell disable force-drive
  
  compress_result :str = "true" 
  supress_msg      :str = "false"
  supress_sim_msg  :str = "false"
  supress_debug_msg:str = "false"
  
  #--- calculated after instanciation
  operating_condition                 : str = "";
  
  logic_threshold_high_voltage        : float = 4.0
  logic_threshold_low_voltage         : float = 1.0
  logic_high_to_low_threshold_voltage : float = 2.5
  logic_low_to_high_threshold_voltage : float = 2.5
  energy_meas_low_threshold_voltage   : float = 0.05
  energy_meas_high_threshold_voltage  : float = 4.95
  
  #--- argv option
  significant_digits   : int       = 3
  template_index1_only : list[int] = Field(default_factory=list)
  template_index2_only : list[int] = Field(default_factory=list)
  ## ISS-00169: mylogic モジュール単位のセル選択（--mylogic_only）。 blank=全モジュール
  mylogic_only         : list[str] = Field(default_factory=list)
  ## ISS-00169: logic 名 -> mylogic モジュール短縮名（charao.py の merge で構築）
  logic_owner          : dict[str,str] = Field(default_factory=dict)
  
  #--- other variable
  #load_name       :list[str] = Field(default_factory=list);
  #slope_name      :list[str] = Field(default_factory=list);
  #load_slope_name :list[str] = Field(default_factory=list); 
  compress        :str = "true"
  log_file        :str = "false"
  logf            :str = None 
  build_date      :str =""
  build_stamp     :str =""
  
  ## template_lines
  template_lines  : dict[str,list[str]] = Field(default_factory=lambda:{
    "const"  :[],
    "delay"  :[],
    "delay_disable"  :[],
    "delay_c2c"  :[],
    "delay_c2i"  :[],
    "delay_i2c"  :[],
    "delay_i2i"  :[],
    "mpw"    :[],
    "passive":[],
    "power_tout":[],
    "power_tin" :[],
    "power_c2c"  :[],
    "power_c2i"  :[],
    "power_i2c"  :[],
    "power_i2i"  :[],
  })
  #constraint_template_lines : list[float]=[]
  #recovery_template_lines   : list[float]= []
  #removal_template_lines    : list[float]= []
  #mpw_constraint_template_lines : list[float]= []
  #passive_power_template_lines  : list[float]= []
  #delay_template_lines : list[float]=[]
  #power_template_lines : list[float]=[]
  
  #
  #model_config ={"frozen":True};  #-- not writable
  
  #--------------------------------------------------
  #def __init__(self): 

  @model_validator(mode='after')
  def _clamp_num_thread_to_cpu(self):
    cpu = os.cpu_count() or 1
    limit = max(1, cpu - 1)   # cpu_count - 1 を上限、 1 つは汎用処理用に残す（max 1）
    #-- ISS-00371: 0 以下は「最大（cpu_count-1）」。 以前は 0 で Semaphore(0) のハング、 負で ValueError だった
    if self.num_thread <= 0:
      print(f"[INFO] num_thread={self.num_thread} -> max (cpu_count-1)={limit} (cpu_count={cpu})")
      object.__setattr__(self, 'num_thread', limit)
    elif self.num_thread > limit:
      print(f"[INFO] num_thread={self.num_thread} clamped to (cpu_count-1)={limit} (cpu_count={cpu})")
      object.__setattr__(self, 'num_thread', limit)
    return self

  @model_validator(mode='after')
  def _check_const_degrade_time(self):
    #-- ISS-00365: 許容量が 0 以下だと sim の揺れだけで fail になる
    if not (self.const_degrade_time > 0.0):
      raise ValueError(f"[ERROR] ISS-00365: const_degrade_time must be > 0 (got {self.const_degrade_time})")
    return self

  @model_validator(mode='after')
  def _check_sim_const_search(self):
    #-- ISS-00369: 探し方は bisect / linear のどちらか
    if self.sim_const_search not in ("bisect", "linear"):
      raise ValueError(f"[ERROR] ISS-00369: sim_const_search must be bisect or linear (got {self.sim_const_search})")
    if not (self.const_fail_margin > 0.0):
      raise ValueError(f"[ERROR] ISS-00369: const_fail_margin must be > 0 (got {self.const_fail_margin})")
    return self

  def print_variable(self):
    for k,v in self.__dict__.items():
      print(f"   {k}={v}")

  def set_build_info(self, build_stamp=""):

    self.build_stamp= build_stamp
    
    ## get current time
    try:
      locale.setlocale(locale.LC_TIME, 'en_US.UTF-8')
    except locale.Error:
      locale.setlocale(locale.LC_TIME, 'C')
    now = datetime.datetime.now()
    tz = time.tzname[0]
    now_str = now.strftime(f"%a %b %e %H:%M:%S {tz} %Y")  
    self.build_date = now_str; 
    
  def update_name(self, build_stamp:str="b00"):
    #--- convert float to string.(5.0 ----> V5P00)
    #uv_str="V{:.2f}".format(self.usage_voltage);
    #uv_str=uv_str.replace('.','P');
    uv_str=self.usage_voltage
    
    #--- convert float to string.(5.0 ----> V5P00)
    vdd_str="V{:.2f}".format(self.vdd_voltage);
    vdd_str=vdd_str.replace('.','P');
    
    vdd2_str=""
    if self.vdd2_name:
      vdd2_str="V{:.2f}".format(self.vdd2_voltage);
      vdd2_str=vdd_str.replace('.','P');

    vddio_str=""
    if self.vddio_name:
      vddio_str="V{:.2f}".format(self.vddio_voltage);
      vddio_str=vdd_str.replace('.','P');
      
    #--- convert float to string.( -25.0 ----> CM25)
    temp_str="CM{:}".format(int(-1.0 * self.temperature)) if self.temperature < 0 else "C{:}".format(int(self.temperature))

    #---
    #self.operating_condition=f"{self.process_corner}_{vdd_str}_{temp_str}"
    self.operating_condition=f"{self.process_corner}{vdd_str}{vdd2_str}{vddio_str}{temp_str}"
    
    #---
    #self.lib_name         = self.process_name + "_"+self.lib_vendor_id+"_"+vdd_str+"_"+temp_str
    #basename=f"{self.process_name}_{self.lib_vendor_id}_{self.cell_group}_{uv_str}"

    ip_type="CB" if self.cell_group=="std" else "P" if self.cell_group=="io" else "X"
    basename=f"{self.process_name}{ip_type}{uv_str}{self.lib_vendor_id}{self.revision}"
    
    self.lib_name         = f"{basename}_{self.operating_condition}"
    self.dotlib_name      = f"{self.result_path}/{self.lib_name}_{build_stamp}.lib"
    self.doc_name         = f"{self.result_path}/{self.lib_name}_{build_stamp}.md"
    #self.verilog_name     = f"{self.lib_name}.v"
    self.verilog_name     = f"{self.result_path}/{basename}_{build_stamp}.v"
    #--- (ISS-00172) primitive は build 非依存のため build_stamp を付けない
    self.primitives_name  = f"{self.result_path}/{basename}_primitives.v"

    self.cell_name_suffix = f"{basename}".upper()
    
  def update_mag(self):
    match self.voltage_unit.upper() :
      case 'V' : self.voltage_mag = 1.0;
      case 'MV': self.voltage_mag = 1e-3;
      case   _ : my_exit("illegal unit for set_voltage_unit");my_exit();
                            
    match self.capacitance_unit.upper() :
      case 'NF': self.capacitance_mag = 1e-9;
      case 'PF': self.capacitance_mag = 1e-12;
      case 'FF': self.capacitance_mag = 1e-15;
      case   _ : my_exit("illegal unit for set_capacitance_unit");my_exit();

    match self.resistance_unit.upper() :
      case 'OHM' : self.resistance_mag = 1.0;
      case 'KOHM': self.resistance_mag = 1e+3;
      case 'MOHM': self.resistance_mag = 1e+6;
      case   _ : my_exit("illegal unit for set_resistance_unit");my_exit();

    match self.time_unit.upper() :
      case 'PS': self.time_mag = 1e-12;
      case 'NS': self.time_mag = 1e-9;
      case 'US': self.time_mag = 1e-6;
      case   _ : my_exit("illegal unit for set_time_unit");my_exit();
    
    match self.current_unit.upper() :
      case 'A' : self.current_mag = 1.0;
      case 'MA': self.current_mag = 1e-3;
      case 'UA': self.current_mag = 1e-6;
      case 'NA': self.current_mag = 1e-9;
      case   _ : my_exit("illegal unit for set_current_unit");my_exit();
    
    match self.leakage_power_unit.upper() :
      case 'FW': self.leakage_power_mag = 1e-15;
      case 'PW': self.leakage_power_mag = 1e-12;
      case 'NW': self.leakage_power_mag = 1e-9;
      case 'UW': self.leakage_power_mag = 1e-6;
      case   _ : my_exit("illegal unit for set_leakage_power_unit");my_exit();
    
    match self.energy_unit.upper() :
      case 'FJ': self.energy_mag = 1e-15;
      case 'PJ': self.energy_mag = 1e-12;
      case 'NJ': self.energy_mag = 1e-9;
      case   _ : my_exit("illegal unit for set_enegy_unit");my_exit();

  def update_threshold_voltage(self):
    self.logic_threshold_high_voltage = self.logic_threshold_high * self.vdd_voltage * self.voltage_mag;
    
    self.logic_threshold_low_voltage  = self.logic_threshold_low  * self.vdd_voltage * self.voltage_mag;

    self.logic_low_to_high_threshold_voltage = self.logic_low_to_high_threshold * self.vdd_voltage * self.voltage_mag;
    
    self.logic_high_to_low_threshold_voltage = self.logic_high_to_low_threshold * self.vdd_voltage * self.voltage_mag;

    
    self.energy_meas_low_threshold_voltage = self.energy_meas_low_threshold * self.vdd_voltage * self.voltage_mag
    
    self.energy_meas_high_threshold_voltage = self.energy_meas_high_threshold * self.vdd_voltage * self.voltage_mag
                            
      

  def set_exported(self):
    self.isexport = 1 
  
  def set_exported2doc(self):
    self.isexport2doc = 1 

  def print_error(self, message=""):
    print(message)
    my_exit()

  def print_msg(self, message=""):
    if((self.supress_msg.lower() == "false")or(self.supress_msg.lower() == "f")):
      print(message)
  
  def print_msg_sim(self, message=""):
    if((self.supress_sim_msg.lower() == "false")or(self.supress_sim_msg.lower() == "f")):
      print(message)
  
  def print_msg_dbg(self,  message=""):
    if((self.supress_debug_msg.lower() == "false")or(self.supress_debug_msg.lower() == "f")):
      print(message)

  def gen_lut_templates(self):

    #-- lu_table_template for kind/grid
    var_1_dict={"const"  :"constrained_pin_transition",
                "delay"  :"input_net_transition",
                "delay_disable"  :"input_net_transition",
                "delay_c2c"  :"input_net_transition",
                "delay_i2c"  :"input_net_transition",
                "delay_c2i"  :"input_net_transition",
                "delay_i2i"  :"input_net_transition",
                "mpw"    :"constrained_pin_transition",   # ISS-00160: min_pulse は自己参照制約（pulse 対象ピン自身の transition）
                "passive":"input_transition_time",
                "power_tout":"input_transition_time",
                "power_tin" :"input_transition_time",
                "power_c2c"  :"input_transition_time",
                "power_c2i"  :"input_transition_time",
                "power_i2c"  :"input_transition_time",
                "power_i2i"  :"input_transition_time",
                }

    var_2_dict={"const"  :"related_pin_transition",
                "delay"  :"total_output_net_capacitance",
                "delay_disable"  :"not_supported",
                "delay_c2c"  :"total_output_net_capacitance",
                "delay_c2i"  :"total_output_net_capacitance",
                "delay_i2c"  :"total_output_net_capacitance",
                "delay_i2i"  :"total_output_net_capacitance",
                "mpw"    :"not_supported",
                "passive":"not_supported",
                "power_tout":"total_output_net_capacitance",
                "power_tin" :"not_supported",
                "power_c2c"  :"total_output_net_capacitance",
                "power_c2i"  :"total_output_net_capacitance",
                "power_i2c"  :"total_output_net_capacitance",
                "power_i2i"  :"total_output_net_capacitance",
                }
      
    
    #-- remove grid="" and sort for groupby
    filtered_templates=filter(lambda x: x.grid !="", self.templates)
    sorted_templates  =sorted(filtered_templates, key=lambda x: (x.kind, x.grid))
    for (kind,grid),group in groupby(sorted_templates, key=lambda x:(x.kind, x.grid)):

      group_list=list(group)
      ptn=r"(\d+)[xX](\d+)"

      #-- decode grid size
      flag=re.match(ptn, grid)

      if flag:
        index1_num=int(flag.group(1))
        index2_num=int(flag.group(2))
        
      else:
        print(f"[Error]: grid name={grid} is illegal on {kind}/{grid}. expect=[0-9]+[xX][0-9]+")
        my_exit()

      #-- check index length
      len1=[len(d.index_1) for d in group_list]
      len2=[len(d.index_2) for d in group_list]

      #print(f"[DEBUG]len1={len1}, len2={len2} @kind={kind}, grid={grid}")
      len1_min,len1_max = min(len1),max(len1)
      len2_min,len2_max = min(len2),max(len2)

      if (len1_min != len1_max) or (len2_min != len2_max):
        print(f"[ERROR] index_1/index_2 length is missmatch in template. kind={kind}, grid={grid}.")
        my_exit()

      if (len1_min != index1_num) or (len2_min != index2_num):
          print(f'[Warnning] (index_1 x index_2)={len1}x{len2} size is missmatch with grid in template(kind={kind}/grid={grid}).')
          index1_num = len1_min
          index2_num = len2_min
          
      #-- ignore grid=0x0 
      if index1_num==0 and index2_num==0:
        continue
      
      #-- create table header
      #if kind in ["const","delay","mpw"]:
      if kind in ["const","delay","delay_disable","mpw","delay_c2c","delay_i2c","delay_c2i","delay_i2i"]:
        self.template_lines[kind].append(f'  lu_table_template ({kind}_template_{grid}) {{')
      else:
        self.template_lines[kind].append(f'  power_lut_template ({kind}_energy_template_{grid}) {{')
          
      #-- create variable_1
      #if index1_num>0:
      if index1_num>1:
        self.template_lines[kind].append(f'    variable_1 : {var_1_dict[kind]};')
        
      #-- create variable_2
      #if index2_num>0:
      if index2_num>1:
        self.template_lines[kind].append(f'    variable_2 : {var_2_dict[kind]};')
          
      #-- create variable_1
      #if index1_num>0:
      if index1_num>1:
        num=index1_num
        dmy_values_list=[round(0.001 * (i+1), 3) for i in range(num)]
        dmy_values_str=",".join([str(x) for x in dmy_values_list])
        self.template_lines[kind].append(f'    index_1 ("{dmy_values_str}");')

      #if index2_num>0:
      if index2_num>1:
        num=index2_num
        dmy_values_list=[round(0.001 * (i+1), 3) for i in range(num)]
        dmy_values_str=",".join([str(x) for x in dmy_values_list])
        self.template_lines[kind].append(f'    index_2 ("{dmy_values_str}");')

      #
      self.template_lines[kind].append(f'  }}')

      #
      print(f"   add lut_template={kind}/{grid}.")

      
  def exec_spice(self,spicef:str) ->str:
    #---
    # ISS-00079 対策: subprocess の cwd を sim 個別 dir に切替 → 8 並列 ngspice が
    # 同一 work/ 直下で動作する問題（.spiceinit の並列 open、 cwd vfs 競合）を回避。
    # cmd 内の path は basename 化、 .spiceinit は sim_dir にコピーして独立 open とする。
    spicelis = spicef + ".lis"
    spicerun = spicef + ".run"
    sim_dir       = os.path.dirname(spicef)
    sim_base      = os.path.basename(spicef)
    spicelis_base = os.path.basename(spicelis)
    spicerun_base = os.path.basename(spicerun)

    #-- copy .spiceinit from cwd (work/) to sim_dir for parallel-safe open
    src_spiceinit = os.path.join(os.getcwd(), ".spiceinit")
    if sim_dir and os.path.exists(src_spiceinit):
      dst_spiceinit = os.path.join(sim_dir, ".spiceinit")
      if not os.path.exists(dst_spiceinit):
        shutil.copy(src_spiceinit, dst_spiceinit)

    #-- command (basename only: subprocess は cwd=sim_dir で起動)
    if(re.search("ngspice", self.simulator)):
      # ISS-00078: wave_raw=True 時は tb 内 .control/write/.endc ブロックで sim.sp.raw 出力（-r オプションは使わない）
      cmd = "nice -n "+str(self.sim_nice)+" "+str(self.simulator)+" -b "+sim_base+" > "+spicelis_base+" 2>&1 \n"
    elif(re.search("hspice", self.simulator)):
      cmd = "nice -n "+str(self.sim_nice)+" "+str(self.simulator)+" "+sim_base+" -o "+spicelis_base+" 2> /dev/null \n"
    elif(re.search("Xyce", self.simulator)):
      cmd = "nice -n "+str(self.sim_nice)+" "+str(self.simulator)+" "+sim_base+" -hspice-ext all 1> "+spicelis_base

    #-- create execute file
    with open(spicerun,'w') as f:
      outlines = []
      outlines.append(cmd)
      f.writelines(outlines)

    #- do spice simulation (cwd=sim_dir で独立分離)
    cmd = ['sh', spicerun_base]

    if(self.runsim == "true"):
      try:
        res = subprocess.check_call(cmd, cwd=sim_dir if sim_dir else None)
      except subprocess.CalledProcessError as e:
        print(f"Failed to launch spice. lis={spicelis}, returncode={e.returncode}")
        my_exit()

      #-- ISS-00366: 観測ノードが無い（no such vector）と measure が黙って失敗し、 既定値で判定が進む
      #   （PEX 版 icgtp_1 の QD で hold が -12.9 ns 等になり 0 failures だった）。 ノード名の誤りは
      #   正常な sim では出ないので、 見つけたら止める。
      if re.search("ngspice", self.simulator) and os.path.exists(spicelis):
        with open(spicelis, errors="ignore") as f:
          for line in f:
            if "no such vector" in line:
              print(f"[ERROR] ISS-00366: 観測ノードがありません lis={spicelis} : {line.strip()}")
              my_exit()

    #--
    return(spicelis)
