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
# Originally named: chara_comb.py in OriginalProject
###############################################################################
import argparse, re, os, shutil, subprocess, sys, inspect, threading 
import math
import copy

from .myConditionsAndResults import MyConditionsAndResults  as Mcar
from .myLibrarySetting       import MyLibrarySetting        as Mls 
from .myLogicCell            import MyLogicCell             as Mlc
from .myExpectCell           import MyExpectCell            as Mec
from .myTbParam              import MyTbParam               as Mtp
from .myFunc import my_exit
from .const_search import bisect_boundary, SearchError   # ISS-00369


#==============================================================================
# DEBUG: sp-generation limit (ISS-00118)
#   charao.py が `--debug_stop N` で _DBG_SP_LIMIT を設定。
#   N 個の testbench (sim.sp) 生成時点で os._exit(0)。
#   lrPymRPC は正常終了として結果転送するため、 生成済 sp / work/ をローカル取得可能。
#==============================================================================
_DBG_SP_LIMIT = 0
_DBG_SP_COUNT = [0]
_DBG_SP_LOCK  = threading.Lock()


#==============================================================================
# ISS-00121: max 集約対象 measure_type と集約関数
#   出力 2 個セル（DFFB 等）で Q/QB の constraint 計測値の max を採用するため、
#   全 sim 完了後に runExpectation 末尾で同 group の harness を集約 → max 採用。
#   group key = (measure_type, target_relport, target_inport, timing_when, constraint)
#   group size=1 (dffrsnq 等) では skip → 既存動作と完全同じ。
#   既存 MultiThread の set_lut() 呼び出しはコメントアウト（動作確認完了まで）、
#   runExpectation 末尾で set_lut() を一括実行。
#==============================================================================
MAX_AGGREGATE_MEAS_TYPES = [
    "setup_rising", "setup_falling",
    "hold_rising",  "hold_falling",
    "recovery_rising", "recovery_falling",
    "removal_rising",  "removal_falling",
]


def _meas_type_to_value_names(measure_type):
  """measure_type → set_lut 対象の value_name list (空 list なら set_lut 不要)。"""
  if measure_type in ["delay", "rising_edge", "falling_edge", "clear", "preset"] or \
     measure_type.startswith("three_state_") or \
     measure_type.startswith("delay_"):
    return ["prop", "trans"]
  if measure_type in ["power_tout", "power_tin", "passive"]:
    return ["eintl"]
  if measure_type in MAX_AGGREGATE_MEAS_TYPES:
    return ["setup_hold"]
  # min_pulse_width_* / leakage は set_lut 不要（dict_list2 直接 export）
  return []


def _aggregate_max_in_harness_list(harness_list):
  """ISS-00121: 同 group の harness を集約、 各 (index1, index2) で max 採用。
  spice 結果 raw は dict_list2["setup_hold_raw"] に保持（変更しない）、 集約 max は
  rep (group[0]) の dict_list2["setup_hold"] に deep copy + max 上書きで新規格納し、
  rep.set_lut("setup_hold") で lut/lut_min2max[setup_hold] 生成。
  aux (group[1:]) の dict_list2["setup_hold"] / lut["setup_hold"] は未設定（export で skip）。
  group key = (measure_type, target_relport, target_inport, timing_when, constraint)
  """
  groups = {}
  for h in harness_list:
    if h.measure_type not in MAX_AGGREGATE_MEAS_TYPES:
      continue
    key = (h.measure_type, h.target_relport, h.target_inport, h.timing_when, h.direction_in_lib["constraint"])
    groups.setdefault(key, []).append(h)

  src_name = "setup_hold_raw"
  dst_name = "setup_hold"

  for group in groups.values():
    rep = group[0]
    # rep の dict_list2[setup_hold_raw] を deep copy → dict_list2[setup_hold] に新規格納
    rep.dict_list2[dst_name] = copy.deepcopy(rep.dict_list2[src_name])
    # group 内全 harness の raw 値で max 上書き
    for h in group:
      for i1, sub in h.dict_list2[src_name].items():
        for i2, val in sub.items():
          if val > rep.dict_list2[dst_name][i1][i2]:
            rep.dict_list2[dst_name][i1][i2] = val
    # rep の set_lut で lut/lut_min2max[setup_hold] 生成（aux は未生成のまま）
    rep.set_lut(dst_name)


#-- ISS-00220: const 掃引の再開時刻を _t_init3 からどれだけ後ろへ置くか [s]。
#   _t_init3 は pre-charge SW（VPC_CTRL）が OFF に切り替わる瞬間で、 内部ノードに
#   オーバーシュートが残る（gf180 dffrnq_1 で net10 が VDD+1.38V、 ncki が VSS-0.48V）。
#   実測では約 0.4 ns で収まるため、 そのぶん後ろへずらして静定点を捕まえる。
#   同じ値を掃引の下限にも使い、 CLK が再開時刻より前に来ないようにする。
_CONST_OFS_MARGIN = 0.4e-9

#-- ISS-00230: const の tsim_end を 1 ps 単位へ切り上げる [s]。
#   sky130 LAT/ICG hold の maxstep=4ps corner で、 tstop ちょうど（_tsim_end=14.040367ns）
#   に到達した「後」に余分な 1 ステップを刻もうとして timestep が delmin(=1e-11×tmax=4e-23)
#   を割り、 `Timestep too small: trouble with node "vclk#branch"` で abort していた。
#   .raw は tstop まで完走して書けているのに .meas が実行されず値が捨てられる。
#   tstop を端数のない時刻へ置いて終端の刻みを素直にする（ダーマツ判断 2026-08-14、 案 a）。
_TSIM_END_QUANTUM = 1e-12

def _quantize_tsim_end(t:float) -> float:
  #-- 切り上げ（伸ばす方向）。 縮めると測定対象（Q の応答）を切り落とす恐れがある。
  return math.ceil(t / _TSIM_END_QUANTUM) * _TSIM_END_QUANTUM

#-- ISS-00230: tmax(= .tran の第 4 引数 ＝ maxstep) の有効桁を significant_digits に合わせる。
#   従来は "{:.5g}" のハードコードで、 4.5738e-12 のような端数のある値が tstop 側の刻みと
#   噛み合わなかった。 tsim_end の 1ps 切り上げと合わせて、 刻み側も桁を揃える。
#   ※ significant_digits は本来 .lib / doc の出力桁（--significant_digits, 既定 3）だが、
#     新変数を増やさずこれを流用する（ダーマツ判断 2026-08-14）。
#     ⚠ -s を変えると sim の刻みも変わる＝結果が動く点に注意。
def _fmt_maxstep(v:float, mls:Mls) -> float:
  return float("{:.{d}g}".format(v, d=max(1, int(mls.significant_digits))))

def _calc_maxstep(slope:float, mls:Mls) -> float:
  """ISS-00234(2026-08-15、 ダーマツ指示): .tran の tmax（maxstep）を全 measure 共通の式で決める。

      maxstep = clamp( slope / simulation_points_per_transition , tmax_low , tmax_high )

  - slope は template の index 値（閾値間の遷移時間）。 transition なので index のままでよい。
  - `simulation_points_per_transition` は probe（tmax 最適化）と同じ設定を使い、
    「遷移に何点乗せるか」の意味を入力側にも揃える。 旧実装の `slope * 0.198` は
    根拠が不明な係数だった。
  - **下限 tmax_low は必ず守る**。 下回ると delmin(=1e-11*tmax) が小さくなりすぎて
    LTE が破綻する（ISS-00087 / ISS-00229 / ISS-00234）。
  - **上限 tmax_high も守る**。 粗すぎると遷移をまたいで波形が取れない。
  戻り値は [ns] 単位（呼び出し側で time_mag を掛ける）。
  """
  lo  = float(getattr(mls, "tmax_low",  0.0) or 0.0)
  hi  = float(getattr(mls, "tmax_high", 0.0) or 0.0)
  pts = float(getattr(mls, "simulation_points_per_transition", 0.0) or 0.0)
  v = (slope / pts) if (pts > 0.0 and slope > 0.0) else lo
  #-- ISS-00234(2026-08-17、 ダーマツ指示): clamp はここでは行わない。
  #   確定手順を ①ps 格子 → ②有効桁 → ③clamp の順に統一するため、
  #   clamp は _fix_maxstep() に一本化した。 ここは slope/pts の生値を返すだけ。
  return v


def _fix_maxstep(v_sec:float, mls:Mls) -> float:
  """ISS-00234(2026-08-17、 ダーマツ指示): tmax(= .tran の maxstep) の確定手順。

      ① **ps 単位へ切り上げ**（`sim_segment_timestep_min` ＝ PWL 折れ点と同じ格子）
      ② **有効桁を significant_digits へ丸め**
      ③ **[tmax_low, tmax_high] に収める**

  引数・戻り値とも [s]。 **この順序を守ること。**

  背景: ISS-00234 で PWL 折れ点（`t_rel0` / `t_clk4`）は 1 ps 格子へ切り上げたが、
    maxstep は `_fmt_maxstep` の有効桁丸めだけで格子に乗っておらず（ISS-00230 の
    狙いは格子合わせだったが実装は桁丸めだった）、 26.6 ps / 11.5 ps という端数が出ていた。
    `.tran` の刻みが端数だと整数 ps の折れ点をまたぐたびに端数の残りステップが生じる。
  ⚠ ②は①を壊さない: 整数 ps は 0.001 ns の倍数で、 有効 3 桁は 0.001 ns 以上の
    分解能を必ず残すため（例 1.234 ns -> 1.23 ns ＝ 1230 ps）。
  ⚠ ③の境界 tmax_low / tmax_high も ps 格子上の値にしておくこと（sky130 は 0.01 / 0.3 ns）。
  ⚠ 切り上げ(ceil)なのは刻みを粗い側＝安全側に倒すため（下限割れを避ける）。
  """
  q = float(getattr(mls, "sim_segment_timestep_min", 0.0) or 0.0) * mls.time_mag
  if q > 0.0 and v_sec > 0.0:
    v_sec = math.ceil(v_sec / q - 1e-9) * q      # ① 1e-9 は浮動小数の桁落ち対策
  v_sec = _fmt_maxstep(v_sec, mls)               # ②
  lo = float(getattr(mls, "tmax_low",  0.0) or 0.0) * mls.time_mag
  hi = float(getattr(mls, "tmax_high", 0.0) or 0.0) * mls.time_mag
  if hi > 0.0: v_sec = min(v_sec, hi)            # ③
  if lo > 0.0: v_sec = max(v_sec, lo)
  return v_sec


def _const_ms_mode(mls:Mls) -> bool:
  """ISS-00365: const_tmax > 0 なら、 const の maxstep を探索の段ごとに決める（_const_level_maxstep）。"""
  return float(getattr(mls, "const_tmax", 0.0) or 0.0) > 0.0


def _const_ms_floor(mls:Mls) -> float:
  """ISS-00365（2026-12-27 ダーマツ指示）: const の maxstep の下限 [s] ＝ const_tmax（sim_segment_timestep_min の格子へ切り上げ）。"""
  ct = float(getattr(mls, "const_tmax", 0.0) or 0.0) * mls.time_mag
  q  = float(getattr(mls, "sim_segment_timestep_min", 0.0) or 0.0) * mls.time_mag
  if q > 0.0:
    ct = math.ceil(ct / q - 1e-9) * q
  return _fmt_maxstep(ct, mls)


def _fix_maxstep_const(v_sec:float, mls:Mls) -> float:
  """ISS-00364: const（setup / hold / recovery / removal）の sim の初期 maxstep [s]。
  const_tmax > 0 なら下限の const_tmax（nodeset 取得・d0 の点に使う）。 0.0 なら従来どおり _fix_maxstep。
  """
  if not _const_ms_mode(mls):
    return _fix_maxstep(v_sec, mls)
  return _const_ms_floor(mls)


def _const_level_maxstep(segstep_sec:float, slew_sec:float, mls:Mls) -> float:
  """ISS-00364 / ISS-00365（2026-12-26・27 ダーマツ指示）: const 探索の段の maxstep [s]。
      maxstep = max( min(段の刻み x 0.1, slew x 0.1), 下限 )。 下限 = const_tmax（_const_ms_floor）。
      slew は D（constrained）と related の小さい方（2026-12-29 ダーマツ指示）。
      sim_segment_timestep_min の格子へ切り上げ、 有効桁を丸める（tmax の clamp は掛けない）。
  """
  lo = _const_ms_floor(mls)
  q  = float(getattr(mls, "sim_segment_timestep_min", 0.0) or 0.0) * mls.time_mag
  v  = max(min(segstep_sec * _CONST_MS_RATIO, slew_sec * _CONST_MS_RATIO), lo)
  if q > 0.0:
    v = math.ceil(v / q - 1e-9) * q
  return _fmt_maxstep(v, mls)


#-- ISS-00364: 段の刻み・slew に掛ける係数
_CONST_MS_RATIO = 0.1


def _check_dbg_sp(spicef:str, mls:Mls) -> None:
  #-- ISS-00226: 停止通知は print_msg_dbg 経由（supress_debug_msg="true" で抑制できる）。
  #   従来 print() 直書きで、 設定 supress_debug_msg が書いても効かない状態だった。
  if _DBG_SP_LIMIT <= 0:
    return
  with _DBG_SP_LOCK:
    _DBG_SP_COUNT[0] += 1
    if _DBG_SP_COUNT[0] >= _DBG_SP_LIMIT:
      mls.print_msg_dbg(f"[DEBUG] sp count {_DBG_SP_COUNT[0]} reached --debug_stop={_DBG_SP_LIMIT} (last={spicef}), forcing os._exit(0)")
      os._exit(0)


def _tslew_from_template(slew:float, mls:Mls) -> float:
  """Convert template slew (physical threshold-window time) to SPICE PWL
  full-rail (0-100%) ramp duration. Template index_1 represents the
  slew_lower_threshold_pct -> slew_upper_threshold_pct transit time, so the
  full-rail linear ramp duration is slew / (high - low). time_mag is then
  applied to convert to SPICE seconds."""
  # ISS-00155 cal: index_1(stored slew) と実波形の関係は slew_derate_from_library で決まる。
  #   Liberty: 30-70% 遷移時間 = index_1 * slew_derate、full-rail(線形) = その / span。
  #   旧実装は derate を無視して slew/span としており、derate=0.5 のとき ramp が 2x 過大だった。
  span = mls.logic_threshold_high - mls.logic_threshold_low
  _w = float("{:.5g}".format(slew * mls.slew_derate_from_library / span * mls.time_mag))
  #-- ISS-00234(2026-08-15、 ダーマツ指示): 実 PWL 遷移幅を 1ps 格子（sim_segment_timestep_min）
  #   へ切り上げる。 template の index_1 は「閾値間（sky130 は 20-80%）の遷移時間」であって
  #   PWL のフルレール傾斜時間ではないため、 index が有効 3 桁でも実 PWL 幅は端数を持つ
  #   （sky130 の index 0.01 → 16.667 ps）。 端数を持つ折れ点では LTE が刻みを詰めて
  #   delmin(=1e-11*tmax) を割り `Timestep too small` で abort する（ISS-00234 で実証）。
  #   ⚠ 開始側（t_rel0 / t_clk4）は myTbParam.compute_timing() が同じ粒度で丸めるので、
  #     ここで遷移幅を格子に乗せると **終了側（t_rel1 / t_clk5）も自動的に格子に乗る**。
  #   ⚠ template（.lib の index_1）は変更しない。 丸めるのは sim へ渡す PWL 幅だけ。
  _q = float(getattr(mls, "sim_segment_timestep_min", 0.0)) * mls.time_mag
  if _q > 0.0 and _w > 0.0:
    _w = math.ceil(_w / _q - 1e-9) * _q
  return _w


def _build_spicef_base(mls:Mls, mlc:Mlc, mec:Mec, num:int) -> str:
  """sim file base path を生成し、 第 1, 2 層 dir を作成する。
  ISS-00079 対策で sim ごとに専用 subdir に書く構造（btrfs B-tree contention 回避）。
  return: '<cell>/vt_<v>_<t>_<n>_<meas>/oir=<o>_arc=<a>' 形式の base path"""
  cell_dir = str(mlc.cell)
  meas_dir = f"vt_{mls.vdd_voltage}_{mls.temperature}_{num}_{mec.meas_type}"
  arc_part = "oir=" + ''.join(mec.pin_oirc) + "_arc=" + ''.join(mec.arc_oirc)
  os.makedirs(f"{cell_dir}/{meas_dir}", exist_ok=True)
  return f"{cell_dir}/{meas_dir}/{arc_part}"


def _make_sim_path(spicef_base:str) -> str:
  """spicef_base (sim 個別 path、 拡張子なし) を dir として作成し、 spicef_base/sim.sp を返す。
  ISS-00079 対策で 1 sim = 1 dir の構造（並列 inode 作成の contention 回避）。"""
  os.makedirs(spicef_base, exist_ok=True)
  return f"{spicef_base}/sim.sp"

import numpy as np
from typing import List
from jinja2 import Environment, FileSystemLoader
from dataclasses import dataclass
from pathlib import Path

#env = Environment(
#    loader=FileSystemLoader('.'),
#    line_comment_prefix='##',
#)
#tb_template = env.get_template('./template/temp_testbench.sp.jp2')


base_dir=Path(__file__).resolve().parent
env = Environment(
    loader=FileSystemLoader(str(base_dir)),
    line_comment_prefix='##',
)
tb_template = env.get_template("temp_testbench.sp.jp2")
  
#--------------------------------------------------------------------------------------------------
def runExpectation(targetLib:Mls, targetCell:Mlc, expectationdictList:List[Mec]):
  harnessList = []

  size=len(expectationdictList)
  for ii in range(size):
    exp_tmp = expectationdictList[ii]

    ## meas_types is mandatory (legacy meas_type external input is removed)
    meas_types_list = list(exp_tmp.meas_types)
    if not meas_types_list:
      print(f"[Error] meas_types is empty for entry {ii}.")
      my_exit()

    for mt in meas_types_list:
      #--- skip for debug
      if (targetLib.measures_only) and (mt not in targetLib.measures_only):
        continue

      ## deep copy and set meas_type per loop iteration via setter
      expectationdict = copy.deepcopy(exp_tmp)
      expectationdict.set_meas_type(mt)

      #--- do simulation
      if   mt in ["delay","preset","clear","rising_edge","falling_edge"]:
        rslt_Harness = runSpiceDelayMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["power_tout","power_c2c","power_i2c","power_c2i","power_i2i"]:
        rslt_Harness = runSpicePowerToutMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["power_tin"]:
        rslt_Harness = runSpicePowerTinMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["setup_rising","setup_falling","hold_rising","hold_falling","recovery_rising","recovery_falling"]:
        # ISS-00138: setup/hold/recovery を degradation 判定で統一（runSpiceConst）。 FF/LAT は jp2 で吸収。
        # ISS-00143: LAT も統一パスを使用（jp2 の is_lat 分岐が judge_dly の TRIG/TARG を吸収済み。
        #   旧 islatch 分岐が呼んでいた runSpiceLatSetupMultiThread_orig は ISS-00133/00138
        #   リファクタで未定義となっていたため分岐を廃止。 Single_orig 実装は参照用に残置）
        rslt_Harness = runSpiceConstMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["removal_rising","removal_falling"]:
        # ISS-00138: removal のみ電圧判定（CLK の後で Q が遷移しないため degradation 不可）
        if targetCell.islatch:
          rslt_Harness = runSpiceLatHoldMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)
        else:
          rslt_Harness = runSpiceRemovalMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["passive"]:
        rslt_Harness = runSpicePassiveMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["min_pulse_width_low","min_pulse_width_high"]:
        rslt_Harness = runSpiceMinPulseMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["delay_i2i","delay_i2c","delay_c2i","delay_c2c"]: #-- for IO cell
        rslt_Harness = runSpiceDelayMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt.startswith("three_state_"): #-- IO cell (_c2i suffix) or std cell (no suffix)
        rslt_Harness = runSpiceDelayMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      elif mt in ["leakage"]:
        rslt_Harness = runSpiceLeakageMultiThread(num=ii, mls=targetLib, mlc=targetCell, mec=expectationdict)

      else:
        print(f"[Error] not support measure_type={mt}.")
        my_exit()

      ## add result
      harnessList.extend(rslt_Harness)


  ## ISS-00121: max 集約 phase (set_lut の前に dict_list2 を max 更新)
  _aggregate_max_in_harness_list(harnessList)

  ## ISS-00121: set_lut 一括 (全 harness、 measure_type → value_name(s))
  ##   MAX_AGGREGATE_MEAS_TYPES は _aggregate_max_in_harness_list 内で
  ##   rep のみ set_lut("setup_hold") 済み → ここでは skip。
  for h in harnessList:
    if h.measure_type in MAX_AGGREGATE_MEAS_TYPES:
      continue
    for vname in _meas_type_to_value_names(h.measure_type):
      try:
        h.set_lut(value_name=vname)
      except Exception as e:
        print(f"[WARN] ISS-00121 set_lut('{vname}') failed for {h.measure_type}: {e}")

  ## average cin of each harness
  #targetCell.set_cin_avg(harnessList=harnessList)
  targetCell.set_cin_max(harnessList=harnessList)
  ## ISS-00135 reorg(U6): max_trans/max_load も post-hoc 集約（per-harness update_max_* は撤去）
  targetCell.set_max_trans(harnessList=harnessList)
  targetCell.set_max_load(harnessList=harnessList)

  ## max pleak in each input condition
  #targetCell.set_pleak_icrs(harnessList=harnessList)
  ## average pleak of each harness & cell
  targetCell.set_max_pleak(harnessList=harnessList)

  ##
  return harnessList

#--------------------------------------------------------------------------------------------------
def runSpiceDelayMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)

  # Limit number of threads
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for delay
  thread_id = 0
  threadlist = list()

  h_delay = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_delay.set_update()

  #------ get slopes/loads
  if h_delay.measure_type in ["rising_edge","falling_edge","clear","preset"]:
    kind="delay"
  else:
    kind=h_delay.measure_type.replace("three_state_enable","delay").replace("three_state_disable","delay_disable")

  temp=mlc.get_template(kind, mec.pin_oirc[0])   # ISS-00150: 出力 port 別 template 対応（adder S/CO）
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()

  index1_slopes=temp.index_1
  index2_loads =temp.index_2
  if mls.template_index1_only:
    index1_slopes = [index1_slopes[i] for i in mls.template_index1_only if i < len(index1_slopes)]
  if mls.template_index2_only:
    index2_loads  = [index2_loads[i]  for i in mls.template_index2_only if i < len(index2_loads)]

  h_delay.template_kind  = kind
  h_delay.template       = temp

  if len(index2_loads)<1:
    if kind == "delay_disable":
      index2_loads = [0.0]   # 1D template (10x0) uses a single load=0; output disable arc is load-independent
    else:
      print(f"[Error] load size is 0 for template.")
      my_exit()

  if len(index1_slopes)<1:
    print(f"[Error] slope size is 0 for template.")
    my_exit()

  #------ search delay(trans)
  for index2_load in index2_loads:
    for index1_slope in index1_slopes:
      thread = threading.Thread(target=runSpiceDelaySingle,
                                kwargs={"poolg_sema"   :poolg_sema,
                                        "targetHarness":h_delay,
                                        "spicef"       :spicef,
                                        "index1_slope" :index1_slope,
                                        "index2_load"  :index2_load},
                                name="%d" % thread_id)

      threadlist.append(thread)
      thread_id += 1

  for thread in threadlist:
    thread.start()

  for thread in threadlist:
    thread.join()


  #h_delay.set_lut(value_name="prop")   # ISS-00121: runExpectation 末尾で一括実行
  #h_delay.set_lut(value_name="trans")  # ISS-00121: runExpectation 末尾で一括実行

  #------ update max_load/max_trans
  # ISS-00135 reorg(U6): max_trans/max_load は set_max_trans/load で post-hoc 集約（撤去）
  #mlc.update_max_load4out(port_name=h_delay.target_outport, new_value=max(index2_loads))
  #mlc.update_max_trans4in(port_name=h_delay.target_relport, new_value=max(index1_slopes))

  return [h_delay]


#--------------------------------------------------------------------------------------------------
def runSpicePowerToutMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)

  # Limit number of threads
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for power
  thread_id = 0
  threadlist = list()

  h_power = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_power.set_update()

  if not h_power.measure_type.startswith("three_state_disable"):

    #------ get slopes/loads
    if h_power.measure_type in ["rising_edge","falling_edge","clear","preset"]:
      kind="power_tout"
    elif h_power.measure_type == "power_tout":
      kind="power_tout"
    else:
      kind=h_power.measure_type.replace("delay","power").replace("three_state_enable","power")

    temp=mlc.get_template(kind, mec.pin_oirc[0])   # ISS-00150: 出力 port 別 template 対応（adder S/CO）
    if not temp:
      print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
      my_exit()

    index1_slopes=temp.index_1
    index2_loads =temp.index_2
    if mls.template_index1_only:
      index1_slopes = [index1_slopes[i] for i in mls.template_index1_only if i < len(index1_slopes)]
    if mls.template_index2_only:
      index2_loads  = [index2_loads[i]  for i in mls.template_index2_only if i < len(index2_loads)]

    h_power.template_kind  = kind
    h_power.template       = temp

    if len(index2_loads)<1:
      print(f"[Error] load size is 0 for template.")
      my_exit()

    if len(index1_slopes)<1:
      print(f"[Error] slope size is 0 for template.")
      my_exit()

    #------ energy
    for index2_load in index2_loads:
      for index1_slope in index1_slopes:
        thread = threading.Thread(target=runSpicePowerToutSingle,
                                  kwargs={"poolg_sema"   :poolg_sema,
                                          "targetHarness":h_power,
                                          "spicef"       :spicef,
                                          "index1_slope" :index1_slope,
                                          "index2_load"  :index2_load},
                                  name="%d" % thread_id)

        threadlist.append(thread)
        thread_id += 1

    for thread in threadlist:
      thread.start()

    for thread in threadlist:
      thread.join()


    #h_power.set_lut(value_name="eintl")  # ISS-00121: runExpectation 末尾で一括実行

    #------ update max_load/max_trans
    # ISS-00135 reorg(U6): max_trans/max_load は set_max_trans/load で post-hoc 集約（撤去）
    #mlc.update_max_load4out(port_name=h_power.target_outport, new_value=max(index2_loads))
    #mlc.update_max_trans4in(port_name=h_power.target_relport, new_value=max(index1_slopes))

  return [h_power]


#--------------------------------------------------------------------------------------------------
def runSpicePowerTinMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:
  ## input pin internal_power: 1D template (input slope only, output load = 0pF)

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)

  # Limit number of threads
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for input pin internal_power
  thread_id = 0
  threadlist = list()

  h_power = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_power.set_update()

  kind = "power_tin"
  temp = mlc.template[kind]
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()

  index1_slopes = temp.index_1
  if mls.template_index1_only:
    index1_slopes = [index1_slopes[i] for i in mls.template_index1_only if i < len(index1_slopes)]

  h_power.template_kind = kind
  h_power.template      = temp

  if len(index1_slopes) < 1:
    print(f"[Error] slope size is 0 for template.")
    my_exit()

  # 1D loop: index_1 only (no index_2)
  for index1_slope in index1_slopes:
    thread = threading.Thread(target=runSpicePowerTinSingle,
                              kwargs={"poolg_sema"   :poolg_sema,
                                      "targetHarness":h_power,
                                      "spicef"       :spicef,
                                      "index1_slope" :index1_slope},
                              name="%d" % thread_id)

    threadlist.append(thread)
    thread_id += 1

  for thread in threadlist:
    thread.start()

  for thread in threadlist:
    thread.join()


  #h_power.set_lut(value_name="eintl")  # ISS-00121: runExpectation 末尾で一括実行

  return [h_power]


#--------------------------------------------------------------------------------------------------
def runSpiceDelaySingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope:float, index2_load:float):
  """ISS-00080 Step 3：Mtp 早期 instantiate + param 渡し型に変更。"""
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- sim_c2d_max（load 依存、 io セルは 0.1 倍）
  sim_c2d_max_per_unit = h.mls.sim_c2d_max_per_unit
  if h.mlc.isio:
    sim_c2d_max_per_unit = sim_c2d_max_per_unit * 0.1
  sim_c2d_max = max(sim_c2d_max_per_unit * index2_load, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- tsim_end
  tsim_end=max(1e-6, 2*sim_c2d_max * h.mls.time_mag)

  #-- timestep
  slope          = index1_slope
  tslew_min_s    = h.mls.simulation_slew_min
  maxstep  = _calc_maxstep(slope, h.mls)

  #-- pullres_role / pullres_gate（three_state arc 依存）
  pullres_role="nouse"
  pullres_gate=""
  if h.timing_type == "three_state_enable":
    pullres_role = "down" if arc_oirc[0]=="r" else "up"   if arc_oirc[0]=="f" else "nouse"
  elif h.timing_type == "three_state_disable":
    outport=h.mec.pin_oirc[0]
    if outport not in h.mlc.oe_infos.keys():
      print(f"[ERROR] no oe_infos exist for {outport} in cell_xx.jsonc.")
      my_exit()
    if arc_oirc[0]=="r":
      cell_type = h.mlc.oe_infos[outport]["drv0"]["type"]
      pullres_role = "up_ngate" if cell_type=="nmos" else "up_pgate"
      pullres_gate="xcell.xdut." + h.mlc.oe_infos[outport]["drv0"]["gate"]
    elif arc_oirc[0]=="f":
      cell_type = h.mlc.oe_infos[outport]["drv1"]["type"]
      pullres_role = "down_ngate" if cell_type=="nmos" else "down_pgate"
      pullres_gate="xcell.xdut." + h.mlc.oe_infos[outport]["drv1"]["gate"]

  #-- cap (remove cap when three_state_disable)
  cap = 0.0 if h.timing_type == "three_state_disable" else index2_load

  #-- param 早期 instantiate
  #-- is_dtp: 短い init で OK な系 (delay/three_state)。 FF 系 (rising_edge/falling_edge/clear/preset) は False で長い init
  #-- runSpiceDelaySingle には power 系は来ないため "power" は判定不要
  is_dtp = h.measure_type.startswith(("delay","three"))

  ## ISS-00155: index1(slew) を related(切替)入力のスロットに割当てる。
  ##   related pin = pin_tr[1] を pin_oirc 逆引き（優先 c>r>i）。comb は slot2(rel/VREL)、
  ##   seq(clk->Q) は slot3(clk/VCLK)。旧実装は slew を tslew_clk 固定割当していたため、
  ##   comb(slot2)は VREL エッジが tslew_rel 既定=1ns 固定となり入力 slew が反映されていなかった。
  _rel_pin  = h.mec.pin_tr[1] if (len(h.mec.pin_tr) > 1 and h.mec.pin_tr[1]) else ""
  _rel_slot = 3   # 既定 clk（pin_tr[1] 空時は従来動作を維持）
  if _rel_pin:
    for _s in (3, 2, 1):
      if _s < len(h.mec.pin_oirc) and h.mec.pin_oirc[_s] == _rel_pin:
        _rel_slot = _s
        break
  _slope_s = _tslew_from_template(index1_slope, h.mls)

  param = Mtp(
     cap          = float("{:.5g}".format(cap  * h.mls.capacitance_mag))
    ,clk_role     = h.clk_role
    ,clk_init     = h.clk_init
    ,pullres_role = pullres_role
    ,pullres_gate = pullres_gate
    ,meas_energy  = 0
    ,time_energy  = [0,0]
    ,meas_o_max_min=0
    ,tslew_min    = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep(maxstep  * h.mls.time_mag, h.mls)
    ,tsim_end     = tsim_end
    ,tdelay_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    ,tdelay_in    = 1e-9   # ISS-00076 WOUT pre-charge SW で Q を init 段で強制設定するため、 D→Q 待ち padding (sim_c2d_max) は不要
    ,tslew_in     = _slope_s if _rel_slot == 1 else float("{:.5g}".format(tslew_min_s    * h.mls.time_mag))
    ,tslew_rel    = _slope_s if _rel_slot == 2 else 1e-9
    ,tdelay_clk   = float("{:.5g}".format(h.mls.sim_d2c_max  * h.mls.time_mag))
    ,tslew_clk    = _slope_s if _rel_slot == 3 else float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tpulse_clk   = tsim_end
    ,tsweep_clk   = 0.0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()

  with poolg_sema:
    spicefo  = _make_sim_path(f"{spicef}_{index2_load}_{index1_slope}")

    #-- ISS-00219: maxstep 確定（同一条件で反復）。 trans_out は maxstep に依存する測定値で、
    #   刻みが粗いと過大に出る。 delay は 1 点 1 sim なので、 分解能が足りない点だけが
    #   追加 sim を払う（大半は 1 回で収束＝コスト増なし）。 絞る方向にしか動かさない。
    #   trans が取れない／sentinel（1.0）の場合はクランプせず従来動作。
    _pts = getattr(h.mls, "simulation_points_per_transition", 0.0)
    for _it in range(4):
      rslt=genFileLogic_DelayTrial1x(targetHarness=h, spicef=spicefo, param=param)
      if _pts <= 0.0: break
      _tr = rslt.get("trans", 0.0)
      if not (0.0 < _tr < 1.0e-6): break        # 未取得 or sentinel
      _lim = _tr / _pts
      if _lim >= param.maxstep * 0.8: break     # 改善 20% 未満で収束
      param.maxstep = _fix_maxstep(min(_lim, param.maxstep), h.mls)

    with h._lock:
      h.dict_list2["prop" ][index1_slope][index2_load] = rslt["prop"]
      h.dict_list2["trans"][index1_slope][index2_load] = rslt["trans"]
      # ISS-00135 reorg(U6): max_trans/max_load 用に slew/load を per-position 保存
      h.dict_list2["slew_rel"][index1_slope][index2_load] = index1_slope   # delay: VREL=input slew
      h.dict_list2["load_out"][index1_slope][index2_load] = index2_load    # delay: VOUT=load


#--------------------------------------------------------------------------------------------------
def genFileLogic_DelayTrial1x(targetHarness:Mcar, spicef:str, param:Mtp) ->dict:
  """ISS-00080 Step 3：param は呼び出し側で early instantiate + compute_timing() 済を期待。"""
  h=targetHarness

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)
                              
  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  # read results
  # ISS-00133: prop は related pin(pin_tr[1]) で選択。 clock(c*) 基準 = prop_clk_out(CLK->OUT)、
  #   それ以外(input/async on VREL) = prop_rel_out(REL->OUT)。 comb は入力を VREL に置く(ISS-00135)ため
  #   prop_rel_out、 seq_ff rising/falling_edge は pin_tr=[o0,c0] -> prop_clk_out、 seq_lat は
  #   pin_tr[1]=input -> prop_rel_out。 pin_tr 未設定/短い場合は prop_rel_out（clock 基準でない）。
  _rel_pin  = h.mec.pin_tr[1] if len(h.mec.pin_tr) > 1 else ""
  _prop_key = "prop_clk_out" if _rel_pin.startswith("c") else "prop_rel_out"
  res_list=[_prop_key,"trans_out"]
  res=dict()
  with open(spicelis,'r') as f:
    
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)
      
      # search measure
      for key in res_list:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))

  # chack if result is exist
  non_value_list=set(res_list)-set(res.keys())

  if non_value_list:
    for k in  non_value_list:
      h.mls.print_msg(f"Value res_{k} is not defined!!")
      h.mls.print_msg(f"Check simulation result in work directory. rslt={spicelis}")
    my_exit()

  #-- result
  rslt=dict()
  rslt["prop"] =float(res[_prop_key])
  rslt["trans"]=float(res["trans_out"])

  
  return (rslt)


#--------------------------------------------------------------------------------------------------
def runSpicePowerToutSingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope:float, index2_load:float):
  """ISS-00080 Step 3：Mtp 早期 instantiate + param 渡し型。 PowerTout は 2-trial：
  1st (meas_energy=1) で estart/eend 抽出 → 2nd (meas_energy=2) で energy 測定。
  共通 param を流用、 各 sim 前に変動 fields を更新 + compute_timing()。
  """
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- sim_c2d_max（load 依存、 io 0.1 倍）
  sim_c2d_max_per_unit = h.mls.sim_c2d_max_per_unit
  if h.mlc.isio:
    sim_c2d_max_per_unit = sim_c2d_max_per_unit * 0.1
  sim_c2d_max = max(sim_c2d_max_per_unit * index2_load, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep
  slope          = index1_slope
  tslew_min_s    = h.mls.simulation_slew_min
  maxstep  = _calc_maxstep(slope, h.mls)
  #-- is_dtp: 短い init で OK な系。 power_tout は元 arc (rising_edge 等) と同じ sim で計測するため measure_type は元 arc 名 → "power" は判定不要
  is_dtp = h.measure_type.startswith(("delay","three"))

  #-- pullres_role (three_state_enable)
  pullres_role="nouse"
  if h.timing_type == "three_state_enable":
    pullres_role = "down" if arc_oirc[0]=="r" else "up" if arc_oirc[0]=="f" else "nouse"

  ## ISS-00155: index1(slew) を related(切替)入力のスロットに割当てる（delay と同じ。
  ##   power_tout は related pin(pin_tr[1]) 基準。旧実装は tslew_clk 固定割当で、comb(slot2=VREL)の
  ##   入力エッジが tslew_rel 既定=1ns 固定となり slew 依存(貫通/crowbar エネルギー)が反映されていなかった。
  _rel_pin  = h.mec.pin_tr[1] if (len(h.mec.pin_tr) > 1 and h.mec.pin_tr[1]) else ""
  _rel_slot = 3   # 既定 clk（pin_tr[1] 空時は従来動作を維持）
  if _rel_pin:
    for _s in (3, 2, 1):
      if _s < len(h.mec.pin_oirc) and h.mec.pin_oirc[_s] == _rel_pin:
        _rel_slot = _s
        break
  _slope_s = _tslew_from_template(index1_slope, h.mls)

  #-- param 早期 instantiate（共通部分、 sim 毎の変動 fields は loop で更新）
  param = Mtp(
     cap          = float("{:.5g}".format(index2_load * h.mls.capacitance_mag))
    ,clk_role     = h.clk_role
    ,clk_init     = h.clk_init
    ,pullres_role = pullres_role
    ,meas_energy  = 0          # 各 sim で更新
    ,time_energy  = [0,0]      # 各 sim で更新
    ,meas_o_max_min=0
    ,tslew_min    = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep      = _fix_maxstep(maxstep * h.mls.time_mag, h.mls)  # 各 sim で更新
    ,tsim_end     = 1e-6        # 各 sim で更新
    ,tdelay_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    ,tdelay_in    = 1e-9   # ISS-00076 pre-force のため D→Q 待ち padding 不要
    ,tslew_in     = _slope_s if _rel_slot == 1 else float("{:.5g}".format(tslew_min_s    * h.mls.time_mag))
    ,tslew_rel    = _slope_s if _rel_slot == 2 else 1e-9
    ,tdelay_clk   = float("{:.5g}".format(h.mls.sim_d2c_max  * h.mls.time_mag))
    ,tslew_clk    = _slope_s if _rel_slot == 3 else float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tpulse_clk   = 1e-6        # 各 sim で更新
    ,tsweep_clk   = 0.0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)

  with poolg_sema:
    spicefoe1 = _make_sim_path(f"{spicef}_{index2_load}_{index1_slope}_energy1")
    spicefoe2 = _make_sim_path(f"{spicef}_{index2_load}_{index1_slope}_energy2")

    ## 1st trial: extract energy_start/end (meas_energy=1, maxstep ratio=20)
    tsim_end1 = max(1e-6, 2*sim_c2d_max * h.mls.time_mag)
    param.meas_energy   = 1
    param.update_ener_thresholds_for_e1(arc_oirc=arc_oirc, mls=h.mls)  # ISS-00117: energy1 用ワイド閾値で eend 取得
    param.time_energy   = [0, 0]
    param.tsim_end      = tsim_end1
    param.tpulse_rel    = tsim_end1
    #-- ISS-00219 を power_tout へ適用（2026-08-14、 ダーマツ指示）：delay と同じ手順で
    #   maxstep を収束させる。 trans_out は maxstep に依存する測定値で、 刻みが粗いと過大に出る。
    #   ① 1 回回して trans_out を測る → ② 必要な刻み _lim = trans_out / points を算出
    #   → ③ maxstep が粗ければ _lim まで絞る → ④ 収束（改善 20% 未満）か 4 回で打ち切り。
    #   ⚠ 下限は tmax_low（＝ .tran の tmax の下限）。 従来 probe は下限クランプが無く
    #     tmax_low を下回れたため、 delmin(=1e-11*tmax) が小さくなりすぎて LTE 破綻し得た
    #     （ISS-00229/00230 と同型）。 ここでは明示的に下限を効かせる（ダーマツ指摘）。
    _pts   = getattr(h.mls, "simulation_points_per_transition", 0.0)
    _ms_lo = h.mls.tmax_low * h.mls.time_mag
    _ms    = maxstep * h.mls.time_mag
    _tr_e1 = 0.0
    for _it in range(4):
      param.maxstep = _fix_maxstep(max(_ms_lo, _ms), h.mls)
      param.compute_timing()
      rslt1 = genFileLogic_PowerToutTrial1x(targetHarness=h, spicef=spicefoe1, param=param)
      if _pts <= 0.0: break
      _tr = rslt1.get("trans", 0.0)
      if not (0.0 < _tr < 1.0e-6): break        # 未取得 or sentinel
      _tr_e1 = _tr
      _lim = _tr / _pts
      if _lim >= param.maxstep * 0.8: break     # 改善 20% 未満で収束
      _nxt = max(_ms_lo, min(_lim, param.maxstep))
      if _nxt >= param.maxstep: break           # 下限に当たって動かない
      _ms = _nxt

    #-- ISS-00219: 確定した maxstep と VOUT の遷移時間をログに残す（const/delay と同形式）。
    _pts_log = (_tr_e1 / param.maxstep) if (param.maxstep > 0 and _tr_e1 > 0) else 0.0
    print(f"  [INFO] maxstep_fix {spicef}_{index2_load}_{index1_slope}"
          f" maxstep={param.maxstep:.6g} vout_trans={_tr_e1:.6g} pts={_pts_log:.2f}")

    ## 2nd trial: energy measure (meas_energy=2)
    estart = rslt1["estart"]
    eend   = rslt1["eend"]
    param.meas_energy   = 2
    ## ISS-00236(2026-08-16、 ダーマツ判断): energy2 は tmax = tstep = tmax_low 固定。
    ##   energy1 の収束値（実測 48〜750ps）は leak の AVG 区間（_t_in0 手前の 100*tslew_min）に
    ##   対して粗すぎ、 窓内 1 点で `avg(TRIG) : out of interval`、 窓内 0 点だと ngspice が
    ##   無警告で 0A を返す。 energy1（trans_out の最適化）は従来どおり＝leak を測っていない。
    param.maxstep       = _fix_maxstep(h.mls.tmax_low * h.mls.time_mag, h.mls)
    param.compute_timing()                       # t_in0/t_in1/t_rel0/t_rel1 確定（tsim_end 非依存）
    ## tsim_end は compute_timing 結果（t_rel1）を参照して算出（出力遷移 eend も考慮）
    ## ISS-00117: energy2 の sim_end は energy1 の autostop 時刻（=実証済の安全停止点）を使う。
    ##   固定 margin（eend+Nns）は、 深いと vrel/vss_dyn#branch の timestep collapse（テール深部の
    ##   marginal 理想源枝に最終ステップ着地）、 浅い(=0)と energy_end の WHEN が bracket できず
    ##   "out of interval"。 energy1 は autostop で eend 直後（+数 timestep）の安全点に止まり正常
    ##   終了するので、 同じ点を energy2 でも sim_end にする（corner 適応・電流注入なし・leakage 無汚染）。
    ##   fallback: autostop 時刻 未取得時のみ従来式（eend + 1e-9）。
    ## ISS-00117: テール de-singularization SW（jp2: SW_TAIL on VIN/VREL, eend+1ps で ON）で最終 DC 点の
    ##   collapse を解消する。 そのため sim_end は eend より十分後ろ（+2ns）にし、 SW が ON で居られる
    ##   tail 区間を確保する（sim_end≈eend だと SW の ON 区間が無く効かない）。 INTEG 窓 [estart,eend]
    ##   は SW OFF なので cin/energy/leakage は無影響。
    ## ISS-00328(2026-09-09): energy2（meas_energy=2）は autostop が出ない（jp2:19）ので
    ##   **全 .MEASURE の窓を tstop が覆うこと**が必須。INTEG 窓は下の time_energy[1] ＝
    ##   `max(t_in1, t_rel1, eend) + _EEND_MARGIN(0.3ns)` なので、それに合わせて max の項を
    ##   揃える（下の time_energy[1] と同じ 3 項にする＝式の対応を目で追えるようにする）。
    ##   ⚠ `t_in1` は **実際には効かない**（no-op）。compute_timing()（myTbParam.py:422-425）が
    ##     t_rel0 = t_in1 + (tdelay_rel or tslew_min) / t_rel1 = t_rel0 + (tslew_rel or tslew_min)
    ##     と定義しており、**常に t_rel1 > t_in1** だから。
    ##     実測でも gf180 の power_tout energy2 deck 1200 本で tstop を決めた項は
    ##     eend 1018 / t_rel1 182 / **t_in1 0**（run_p1_win、2026-09-10）。
    ##     したがってこの修正で .lib の値は変わらない。time_energy[1] 側の t_in1 も同じ理由で無効項。
    ##   ⚠ 「t_in1 が最大になる条件で窓が tstop を超えうる」という当初の根拠は **誤り**だった。
    ##     残しているのは式の対応を保つためで、防御的な意味しかない（2026-09-10 ダーマツ判断）。
    ## 【実測（run_p1_win、gf180 5 セル・.sp 2520 本、2026-09-10）】
    ##   窓が tstop を超える deck は 0 件。最小余裕 tstop-TO は
    ##   power_tout energy2 +1.700ns / power_tin +1.000ns / passive +1.000ns。
    ##   autostop 実測：power_tout energy1 のみ あり、energy2 / power_tin / passive は なし。
    tsim_end2 = max(eend, param.t_rel1, param.t_in1) + 2e-9
    param.ener_estart   = estart   # ISS-00151: energy2 の WHEN 不成立時フォールバック用（energy1 の確定値）
    param.ener_eend     = eend
    param.tsim_end      = tsim_end2
    param.tpulse_rel    = tsim_end2
    param.compute_timing()                       # tsim_end 反映（t_clk6/t_clk7 再計算）
    ## ISS-00094: energy 区間を .meas WHEN 依存（[estart,eend]）でなく既知時刻ベースに。
    ##   min(t_in0,t_rel0) 〜 max(t_in1,t_rel1,eend)（Liberty internal power の「1 スイッチング
    ##   イベントの全消費エネルギー」 を捕捉する区間）。 t_in/t_rel は compute_timing 済の既知時刻。
    ## ISS-00151: TO に尻尾 margin を追加。 eend（VOUT の energy 閾値交差）以降にも出力・内部電流の
    ##   指数尻尾が残り、 切り捨てられていた（icgtp_1 fall で 7.2% を実測、 2026-07-07）。
    ##   SW_TAIL の ON 時刻は jp2 が time_energy[1] を参照するため margin に自動追従（窓は常に SW OFF）。
    _EEND_MARGIN = 0.3e-9
    param.time_energy   = [min(param.t_in0, param.t_rel0), max(param.t_in1, param.t_rel1, eend) + _EEND_MARGIN]
    rslt2 = genFileLogic_PowerToutTrial1x(targetHarness=h, spicef=spicefoe2, param=param)

    print(f'  [INFO] pleak={rslt2["pleak"]}, load={index2_load}, slope={index1_slope}')

    with h._lock:
      h.dict_list2["eintl"][index1_slope][index2_load] = rslt2["eintl"]
      h.dict_list2["cin"  ][index1_slope][index2_load] = rslt2["cin"  ]
      # ISS-00135 reorg(U4/U5/U6): c_*/slew/load を per-position 保存
      h.dict_list2["c_in"   ][index1_slope][index2_load] = rslt2["c_in" ]
      h.dict_list2["c_rel"  ][index1_slope][index2_load] = rslt2["c_rel"]
      h.dict_list2["c_clk"  ][index1_slope][index2_load] = rslt2["c_clk"]
      h.dict_list2["slew_rel"][index1_slope][index2_load] = index1_slope   # power_tout: VREL=input slew
      h.dict_list2["load_out"][index1_slope][index2_load] = index2_load    # power_tout: VOUT=load


#--------------------------------------------------------------------------------------------------
def runSpicePowerTinSingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope:float):
  """ISS-00080 Step 3：Mtp 早期 instantiate + param 渡し型。
  input pin internal_power: 1D template (no output load).
  meas_energy=5: estart/eend は input transition window で固定（VREL biport stim）、
  param.compute_timing() の絶対時刻と一致させる。
  """
  h = targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- sim_c2d_max（load=0）
  sim_c2d_max_per_unit = h.mls.sim_c2d_max_per_unit
  if h.mlc.isio:
    sim_c2d_max_per_unit = sim_c2d_max_per_unit * 0.1
  sim_c2d_max = max(sim_c2d_max_per_unit * 0.0, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep
  slope          = index1_slope
  tslew_min_s    = h.mls.simulation_slew_min
  #-- ISS-00236(2026-08-16、 ダーマツ判断): power_tin は maxstep を tmax_low 固定。
  #   leak の AVG 区間（_t_in0 手前の 100*tslew_min）に 2 点以上入れるため。 統一式だと
  #   index_1=1.5 で 750ps まで開き、 窓内 1 点で `avg(TRIG) : out of interval`、
  #   窓内 0 点だと ngspice が無警告で 0A を返す。 power_tin は微電流かつ sim 時間も短い。
  maxstep  = h.mls.tmax_low

  #-- 計測対象（target pin pin_tr[0]）のスロット逆引き（優先順 c > r > i、 未検出は slot2=VREL）
  #   slope→tslew 割当と積分窓・cin 選択を「X を駆動するスロット」基準にする。
  #   set_common_value でも同じ走査で param.energy_tgt_slot に設定されるが、
  #   tslew_* は Mtp 生成時に必要なためここでも先行判定する。
  _tgt_pin  = h.mec.pin_tr[0] if h.mec.pin_tr else ""
  _tgt_slot = 2
  if _tgt_pin:
    for _s in (3, 2, 1):
      if _s < len(h.mec.pin_oirc) and h.mec.pin_oirc[_s] == _tgt_pin:
        _tgt_slot = _s
        break
  _slope_s = _tslew_from_template(index1_slope, h.mls)

  #-- param 早期 instantiate（meas_energy=5、 estart/eend は compute_timing 後に確定）
  is_dtp = h.measure_type.startswith(("delay","three","power"))
  param = Mtp(
     cap          = float("{:.5g}".format(0.0 * h.mls.capacitance_mag))
    ,clk_role     = h.clk_role
    ,clk_init     = h.clk_init
    ,pullres_role = "nouse"
    ,meas_energy  = 5
    ,time_energy  = [0,0]    # compute_timing 後に target スロットの遷移窓 [t_X0, t_X1 + 1e-9] で更新
    ,meas_o_max_min=0
    ,tslew_min    = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ## ISS-00234(2026-08-15): 旧実装の max(maxstep/20, min(maxstep/5, ...)) は
    ##   ISS-00188 が決めた下限（20ps）を 1/5 に潰していた。 /20 /5 とも根拠が無く廃止。
    ,maxstep = _fix_maxstep(maxstep * h.mls.time_mag, h.mls)
    ,tsim_end     = 1e-6      # compute_timing 後に確定
    ,tdelay_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    ,tdelay_in    = 1e-9   # ISS-00076 pre-force のため D→Q 待ち padding 不要
    ## slope（index1 軸）は target スロットの tslew に割当てる（他スロットは従来の固定値）。
    ##   旧実装は tslew_clk 固定割当のため、 slot2(comb)=1ns 固定 / slot1(seq D)=10ps 固定で
    ##   index 軸が物理反映されていなかった。
    ,tslew_in     = _slope_s if _tgt_slot == 1 else float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tslew_rel    = _slope_s if _tgt_slot == 2 else 1e-9
    ,tdelay_clk   = float("{:.5g}".format(h.mls.sim_d2c_max  * h.mls.time_mag))
    ,tslew_clk    = _slope_s if _tgt_slot == 3 else float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tpulse_clk   = 1e-6      # 後で更新
    ,tsweep_clk   = 0.0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()

  #-- estart/eend: target スロットの遷移窓 [t_X0, t_X1 + 1ns] に anchoring
  #   slot1(VIN)=[t_in0,t_in1] / slot2(VREL)=[t_rel0,t_rel1]（旧式 estart=t_rel0,
  #   eend=t_rel0+tslew_rel+1ns と同値） / slot3(VCLK)=[t_clk4,t_clk5]（2nd edge）。
  #   旧式は t_rel0 固定 anchoring のため、 slot3(CLK-target) で窓が edge を外し
  #   かつ tsim_end < t_clk4 で edge 自体が sim 範囲外 → eintl 全 0 になっていた。
  if   param.energy_tgt_slot == 1:
    _t_x0, _t_x1 = param.t_in0, param.t_in1
  elif param.energy_tgt_slot == 3:
    _t_x0, _t_x1 = param.t_clk4, param.t_clk5
  else:
    _t_x0, _t_x1 = param.t_rel0, param.t_rel1
  estart   = _t_x0
  eend     = _t_x1 + 1e-9
  tsim_end = eend + 1e-9
  param.time_energy = [estart, eend]
  param.tsim_end    = tsim_end
  param.tpulse_clk  = tsim_end
  param.compute_timing()

  with poolg_sema:
    spicefoe2 = _make_sim_path(f"{spicef}_{index1_slope}_energy2")

    rslt2 = genFileLogic_PowerTinTrial1x(targetHarness=h, spicef=spicefoe2, param=param)

    print(f'  [INFO] pleak={rslt2["pleak"]}, slope={index1_slope}')

    with h._lock:
      h.dict_list2["eintl"][index1_slope][0.0] = rslt2["eintl"]
      h.dict_list2["cin"  ][index1_slope][0.0] = rslt2["cin"  ]
      # ISS-00135 reorg(U4/U5/U6)
      h.dict_list2["c_in"   ][index1_slope][0.0] = rslt2["c_in" ]
      h.dict_list2["c_rel"  ][index1_slope][0.0] = rslt2["c_rel"]
      h.dict_list2["c_clk"  ][index1_slope][0.0] = rslt2["c_clk"]
      h.dict_list2["slew_rel"][index1_slope][0.0] = index1_slope   # power_tin: VREL=input slew (1D)

    
    
  
#--------------------------------------------------------------------------------------------------
def genFileLogic_PowerToutTrial1x(targetHarness:Mcar, spicef:str, param:Mtp):
  """ISS-00080 Step 3：param は呼び出し側 (runSpicePowerToutSingle) で early instantiate +
  meas_energy/time_energy/tsim_end/tpulse_rel/maxstep 更新 + compute_timing() 済。
  """
  h=targetHarness

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)
                              
  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  #-- parse results
  ## ISS-00151: energy2 の energy_start/end WHEN は大 slew で out of interval になり得る（VOUT の
  ##   閾値到達が tsim_end 後）。 meas2 では必須にせず、 不成立時は energy1 の確定値（param.ener_*）を使う。
  res_list=["energy_start","energy_end"] if param.meas_energy == 1 else []
  res_list_opt=["energy_start","energy_end"] if param.meas_energy == 2 else []
  ## ISS-00219(2026-08-14): power_tout でも maxstep 最適化に trans_out を使う。
  ##   arc は必ず r/f（出力が遷移しないのは power_tin 側）なので jp2 は常に出力する。
  res_list += ["trans_out"]
  res=dict()
  if(param.meas_energy == 2):
    res_list += ["q_in_dyn","q_rel_dyn","q_out_dyn","q_vdd_dyn","q_vss_dyn",
                 "i_vdd_leak","i_vss_leak","i_vnw_leak","i_vpw_leak","i_rel_leak"]
    if h.mec.pin_oirc[3] != "":
      res_list += ["q_clk_dyn","i_clk_leak"]
    
  with open(spicelis,'r') as f:
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)

      # search measure
      for key in res_list + res_list_opt:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))

  # check if measure is exist or not
  non_value_list=set(res_list)-set(res.keys())
  if non_value_list:
    for k in  non_value_list:
      h.mls.print_msg(f"Value res_{k} is not defined!!")
      h.mls.print_msg(f"Check simulation result in work directory. rslt={spicelis}")
    sys.exit()


  # calculate result
  rslt=dict()
  ## ISS-00151: WHEN 成立時は実測値、 不成立時（meas2 の大 slew）は energy1 の確定値
  rslt["estart"]=float(res["energy_start"]) if "energy_start" in res else param.ener_estart
  rslt["eend"]  =float(res["energy_end"])   if "energy_end"   in res else param.ener_eend
  ## ISS-00219(2026-08-14): maxstep 最適化に使う VOUT の遷移時間。
  rslt["trans"] =float(res["trans_out"]) if "trans_out" in res else 0.0
  energy_time=rslt["eend"] - rslt["estart"]
  
  if(param.meas_energy == 2):

    #q_in_dyn =res["q_clk_dyn"] if h.target_relport=="c0" else res["q_rel_dyn"]
    q_in_dyn  = res["q_in_dyn"]
    q_rel_dyn = res["q_rel_dyn"]
    q_clk_dyn = res["q_clk_dyn"] if h.mec.pin_oirc[3] != "" else 0.0

    ## Pleak = max(supply, absorb) * Vdd
    ## supply = I_vdd + I_vnw (into DUT), absorb = I_vss + I_vpw (out of DUT)
    i_vdd = -float(res["i_vdd_leak"])
    i_vss =  float(res["i_vss_leak"])
    i_vnw = -float(res["i_vnw_leak"])
    i_vpw =  float(res["i_vpw_leak"])
    p_supply = i_vdd * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vnw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
    p_absorb = i_vss * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vpw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
    pleak = max(p_supply, p_absorb)
    
    ## input energy(=relport energy)
    #ein = abs(float(res["q_in_dyn"])) * h.mls.vdd_voltage
    #ein = abs(float(q_in_dyn)) * h.mls.vdd_voltage

    ## Cin = Qin / V
    c_in  = abs(float(q_in_dyn))/(h.mls.vdd_voltage)
    c_rel = abs(float(q_rel_dyn))/(h.mls.vdd_voltage)
    c_clk = abs(float(q_clk_dyn))/(h.mls.vdd_voltage)

    cin = c_clk if h.target_relport == "c0" else c_rel
    
    ## intl. energy: min-rail method
    ## min(|Q_vdd|, |Q_vss|) = short-circuit charge
    ## ISS-00243(2026-08-16): power_tout は出力が遷移し両 rail に電流が流れるため min が正しい。
    ##   max-rail 化したのは power_tin 側のみ（genFileLogic_PowerTinTrial1x）。
    q_vdd = abs(float(res["q_vdd_dyn"]))
    q_vss = abs(float(res["q_vss_dyn"]))
    q_min = min(q_vdd, q_vss)

    e_leak = pleak * energy_time

    eintl = q_min * h.mls.vdd_voltage - e_leak
    if eintl < 0.0:
      eintl = 0.0

    #
    rslt["eintl"]=eintl
    rslt["pleak"]=pleak
    #rslt["ein"  ]=ein

    rslt["cin"]=cin
    rslt["c_in"]=c_in; rslt["c_rel"]=c_rel; rslt["c_clk"]=c_clk  # ISS-00135 reorg(U4/U5): c_* 個別保存

  #
  return (rslt)



#--------------------------------------------------------------------------------------------------
def genFileLogic_PowerTinTrial1x(targetHarness:Mcar, spicef:str, param:Mtp):
  """ISS-00080 Step 3：param は呼び出し側 (runSpicePowerTinSingle) で early instantiate +
  meas_energy=5 / time_energy / tsim_end / tpulse_rel 設定 + compute_timing() 済。
  estart/eend は param.time_energy から取得。
  """
  h = targetHarness
  estart = param.time_energy[0]
  eend   = param.time_energy[1]

  ## generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  ## execute spice
  spicelis = h.mls.exec_spice(spicef=spicef)

  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0"

  ## parse results (no energy_start/end for meas_energy=5)
  res_list = ["q_in_dyn","q_rel_dyn","q_out_dyn","q_vdd_dyn","q_vss_dyn",
              "i_vdd_leak","i_vss_leak","i_vnw_leak","i_vpw_leak","i_rel_leak"]
  if h.mec.pin_oirc[3] != "":
    res_list += ["q_clk_dyn","i_clk_leak"]
  res = dict()

  with open(spicelis, 'r') as f:
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=', ' ', inline)
      for key in res_list:
        if((re.search(key, inline, re.IGNORECASE)) and not (re.search("failed", inline)) and not (re.search("Error", inline))):
          sparray = re.split(" +", inline)
          res[key] = "{:e}".format(float(sparray[2].strip()))

  ## check measure existence
  non_value_list = set(res_list) - set(res.keys())
  if non_value_list:
    for k in non_value_list:
      h.mls.print_msg(f"Value res_{k} is not defined!!")
      h.mls.print_msg(f"Check simulation result in work directory. rslt={spicelis}")
    sys.exit()

  ## calculate result
  rslt = dict()
  rslt["estart"] = estart
  rslt["eend"]   = eend
  energy_time    = eend - estart

  q_in_dyn  = res["q_in_dyn"]
  q_rel_dyn = res["q_rel_dyn"]
  q_clk_dyn = res["q_clk_dyn"] if h.mec.pin_oirc[3] != "" else 0.0

  i_vdd = -float(res["i_vdd_leak"])
  i_vss =  float(res["i_vss_leak"])
  i_vnw = -float(res["i_vnw_leak"])
  i_vpw =  float(res["i_vpw_leak"])
  p_supply = i_vdd * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vnw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
  p_absorb = i_vss * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vpw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
  pleak = max(p_supply, p_absorb)

  c_in  = abs(float(q_in_dyn))  / h.mls.vdd_voltage
  c_rel = abs(float(q_rel_dyn)) / h.mls.vdd_voltage
  c_clk = abs(float(q_clk_dyn)) / h.mls.vdd_voltage
  ## cin は計測対象スロットの電荷から決定（旧: target_relport=="c0" 分岐は pin_oirc[2] 依存で、
  ##   slot2 空の新方式 entry では常に c_rel（遊休 VREL≈0）となり CLK/D target の cin が壊れるため）
  cin = {1: c_in, 2: c_rel, 3: c_clk}.get(param.energy_tgt_slot, c_rel)

  ## intl. energy: max-rail method
  ## ISS-00243(2026-08-16、 ダーマツ判断): power_tin は max-rail 方式。
  ##   min(|Q_vdd|,|Q_vss|) は貫通電荷（short-circuit charge）を拾う式で、 出力が遷移する
  ##   power_tout 専用。 power_tin は出力を保持したまま入力だけを叩くため、 電流は
  ##   「出力が繋がっている側のレール」 1 本にしか流れない（実測: 出力 H 保持なら
  ##   |q_vdd|=1.6〜2.0e-15 / |q_vss|=1e-20 台、 L 保持ならその逆）。 min では必ず
  ##   繋がっていない側 = 1e-19〜1e-22 を拾い、 leak 減算で 0 クランプされる。
  ##   実測(a222oi_1 276点 / nand4_1 56点、 index_1=0.01)で min のゼロ 139+32 点が
  ##   max で全て解消。 |orig| との差は -0.0005〜-0.0015 pJ（orig の 72〜88%）。
  ##   ※符号は依然 abs() で潰しており、 rise+fall のトグル合計は orig 比で過大 → ISS-00244。
  q_vdd = abs(float(res["q_vdd_dyn"]))
  q_vss = abs(float(res["q_vss_dyn"]))
  q_max = max(q_vdd, q_vss)

  e_leak = pleak * energy_time
  eintl = q_max * h.mls.vdd_voltage - e_leak
  if eintl < 0.0:
    eintl = 0.0

  rslt["eintl"] = eintl
  rslt["pleak"] = pleak
  rslt["cin"]   = cin
  rslt["c_in"]=c_in; rslt["c_rel"]=c_rel; rslt["c_clk"]=c_clk  # ISS-00135 reorg(U4/U5): c_* 個別保存

  return rslt


#--------------------------------------------------------------------------------------------------
def runSpiceConstMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:
  """ISS-00138: setup/hold/recovery を degradation(遅延)判定で統一計測する harness。
  secant は runSpiceConstSingle。 removal は電圧判定で別関数。
  ISS-00219(2026-08-12): 前身の runSpiceSetupMultiThread は dispatch から呼ばれない dead code
    となっていたため削除した（本関数へ統合済み）。
  """
  spicef = _build_spicef_base(mls, mlc, mec, num)

  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  thread_id = 0
  threadlist = list()

  h_const = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_const.set_update()

  kind="const"
  temp=mlc.template[kind]
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()

  index1_slopes_const  =temp.index_1
  index2_slopes_rel=temp.index_2
  if mls.template_index1_only:
    index1_slopes_const   = [index1_slopes_const[i]   for i in mls.template_index1_only if i < len(index1_slopes_const)]
  if mls.template_index2_only:
    index2_slopes_rel = [index2_slopes_rel[i] for i in mls.template_index2_only if i < len(index2_slopes_rel)]

  h_const.template_kind  = kind
  h_const.template       = temp

  if len(index1_slopes_const)<1:
    print(f"[Error] slope for constraint(index_1) size is 0 for template.")
    my_exit()
  if len(index2_slopes_rel)<1:
    print(f"[Error] slope for related  (index_2) size is 0 for template.")
    my_exit()

  for index2_slope_rel in index2_slopes_rel:
    for index1_slope_const in index1_slopes_const:
      thread = threading.Thread(target=runSpiceConstSingle,
                                kwargs={"poolg_sema":poolg_sema,
                                        "targetHarness":h_const,
                                        "spicef":spicef,
                                        "index1_slope_const":index1_slope_const,
                                        "index2_slope_rel":index2_slope_rel},
                                name="%d" % thread_id)
      threadlist.append(thread)
      thread_id += 1

  for thread in threadlist:
    thread.start()
  for thread in threadlist:
    thread.join()

  return [h_const]

#--------------------------------------------------------------------------------------------------
def runSpiceConstSingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope_const:float, index2_slope_rel:float):
  """ISS-00138: setup/hold/recovery を degradation(遅延)判定で統一計測する単一 secant。
  FF/LAT 差は jp2 が judge で吸収（本関数に FF/LAT 分岐なし）。
  ISS-00219(2026-08-12): 前身の runSpiceSetupSingle は dead code だったため削除した。
   - is_async (recovery)  : 制約信号を VREL(async) 駆動（setup/hold は VIN=D 駆動）
   - is_hold  (hold)      : 制約信号が CLK の後 → CLK を正方向に掃引（setup/recovery は負方向）
  値 = dly（setup→dly_in_clk / hold→dly_clk_in / recovery→dly_rel_clk）、 判定 = prop_clk_out の degradation。
  ISS-00153: hold × seq_lat（LAT/ICG、 保持成功＝Q 無遷移）のみ degradation 不可のため
  removal と同方式の電圧化け判定（judge_vlt_max/min、 vout_infos 観測ノード置換対応）に分岐。
  removal は電圧判定のため本関数では扱わない。
  """
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  is_async = h.measure_type in ["recovery_rising","recovery_falling"]  # 制約信号 = VREL(async)
  is_hold  = h.measure_type in ["hold_rising","hold_falling"]          # 制約信号が CLK の後

  #-- sim_c2d_max 実効値
  sim_c2d_max = max(h.mls.sim_c2d_max_per_unit * 0.1, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep （CLK slew 由来）
  slope          = index2_slope_rel
  maxstep  = _calc_maxstep(slope, h.mls)

  tdelay_in_rel = float("{:.5g}".format(_tslew_from_template(index2_slope_rel, h.mls) + sim_c2d_max * h.mls.time_mag))
  tslew_in_rel  = _tslew_from_template(index1_slope_const, h.mls)

  param = Mtp(
    cap           = 0.0
    ,clk_role     =h.clk_role
    ,clk_init     =h.clk_init
    ,meas_energy  =0
    ,time_energy  =[0,0]
    ,meas_o_max_min=0
    ,tslew_min    =float("{:.5g}".format(h.mls.simulation_slew_min * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep_const(maxstep  * h.mls.time_mag, h.mls)   # ISS-00364: const_tmax
    ,tsim_end     =1.0E-6
    ,tdelay_init  =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  =float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))

    ,tdelay_in    = 1.0E-9 if is_async else tdelay_in_rel
    ,tslew_in     = 1.0E-9 if is_async else tslew_in_rel

    ,tdelay_rel   = tdelay_in_rel  if is_async else 1.0E-9
    ,tslew_rel    = tslew_in_rel   if is_async else 1.0E-9
    ,tpulse_rel   = 1.0E-9

    ,tdelay_clk   =float("{:.5g}".format(h.mls.sim_d2c_max  * h.mls.time_mag))
    ,tslew_clk    =_tslew_from_template(index2_slope_rel, h.mls)
    ,tpulse_clk   =1.0E-6
    ,tsweep_clk   =0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()

  segstep_min  = h.mls.sim_segment_timestep_min * h.mls.time_mag

  with poolg_sema:
    #-- ISS-00138: setup/hold/recovery は同一の degradation 計測。 違いは seg_start/seg_end のみ。
    #   tsweep_clk = tsweep（符号付き）、 掃引向き direction は sign(seg_end - seg_start) で自動決定。
    if is_hold:
      #-- 制約信号(D-fall)が CLK の後：_t_clk4 を「D 手前(pass)」→「t_in0(fail 境界)」へ
      ## ISS-00152: 旧 seg_end = t_in0（D 遷移開始とちょうど同時刻）では fail 側（D 戻りが透過に
      ##   食い込む領域）に一歩も入らず、 大 slew で境界未検出（latrsnq (9,9) で secant 終端＝同時刻を実測）。
      ##   D 遷移完了 t_in1 ＋ CLK slew 2 本分まで延長し、 full-swing の乱れが必ず現れる領域まで掃引する。
      seg_start  = param.tsweep_for_clk4_at(param.t_in0) - 0.5*(param.t_in0 - param.t_init3) - param.tslew_clk
      seg_end    = param.tsweep_for_clk4_at(param.t_in1 + 2*param.tslew_clk)
      ## ISS-00153: 保持型（is_lat）の電圧判定は judge 窓が _t_clk4 から始まる。 VIN の capture
      ##   遷移は _t_init3 固定アンカーのため、 clk_init pulse を持つセル（ICG）では seg_start が
      ##   _t_init3 と衝突し、 観測ノードの正当な capture 遷移が窓に入って初手 FAIL（探索不能）に
      ##   なる（icgtp CLK 大 slew corner で実測）。 capture 完了＋settle 以後へ clamp する。
      if param.is_lat:
        seg_start = max(seg_start, param.tsweep_for_clk4_at(param.t_init3 + 2e-9))
      ## ISS-00220: 掃引の下限を _t_init3 + マージン 以降に固定する。 nodeset の再開時刻を
      ##   同じ位置に置くため、 CLK がそれより前に来ると「再開時刻より過去」を掃引することになる。
      ##   現行ジオメトリでは hold の seg_start が _t_init3+0.475ns、 setup/recovery の seg_end が
      ##   +0.5ns なので、 このクランプは通常は効かない（＝const の値は変わらない）。
      seg_start = max(seg_start, param.tsweep_for_clk4_at(param.t_init3 + _CONST_OFS_MARGIN))
    else:
      #-- 制約信号が CLK の前(setup/recovery)：_t_clk4 を「nominal(pass)」→「(t_init3+t_in0)/2(fail)」へ
      seg_start  = 0.0
      seg_end    = param.tsweep_for_clk4_at(
                     max((param.t_init3 + param.t_in0) / 2, param.t_init3 + _CONST_OFS_MARGIN))

    #-- ISS-00369（2026-12-31 ダーマツ承認）: bisect では fail 側の端を、 制約信号と CLK が fail の順に
    #   const_fail_margin（α）だけ離れた位置にする（FF / LAT 共通）。 α は orig の const の負の側の最大
    #   （gf180：hold −1.672 latq_4、 recovery −1.316、 removal −0.969、 setup −0.765 ns）を含む大きさにする。
    #   従来の hold の端（D の終了 ＋ CLK の slew 2 本分）は LAT で境界の手前にあり、 端が pass になった。
    #   setup / recovery：CLK の終了 ＝ 制約信号（D / 解放）の開始 − α（_t_init3 ＋ マージンより前には置かない）
    #   hold             ：CLK の開始 ＝ D の終了 ＋ α
    if h.mls.sim_const_search == "bisect":
      _alpha = h.mls.const_fail_margin * h.mls.time_mag
      if is_hold:
        seg_end = param.tsweep_for_clk4_at(param.t_in1 + _alpha)
      else:
        _c0 = param.t_rel0 if is_async else param.t_in0
        seg_end = param.tsweep_for_clk4_at(max(_c0 - _alpha - param.tslew_clk, param.t_init3 + _CONST_OFS_MARGIN))

    direction  = 1.0 if seg_end >= seg_start else -1.0   # 掃引向き（pass→fail）

    ratio      = h.mls.sim_segment_timestep_ratio
    #-- ISS-00364: 劣化の判定は FF / LAT / ICG とも「d0 + 許容量」（掃引ループ内）。
    #   許容量 = const_degrade_time（時間の固定値、 ISS-00365）。
    #   ISS-00218(B) の sim_time_const_threshold（単独の上限）と _ratio、 ISS-00364 の const_degrade_ratio・
    #   sim_time_const_threshold_low / _high は廃止した。

    #-- ISS-00153: 保持型 hold（LAT/ICG=seq_lat）は電圧判定（removal と同方式）に使う閾値
    #   is_lat は set_common_value 済の param から取る（logic_type は mls.logic_dict 辞書引きのため）
    is_lat          = param.is_lat
    #-- ISS-00364(3): ICG の E/TE fall の setup は出力 Q の電圧で判定する（Q にパルスが出ないのが成功）
    is_icg_setup_vlt = (h.measure_type.startswith("setup") and is_lat and param.is_gated
                        and arc_oirc[1] == "f")
    threshold_high  = h.mls.hold_meas_high_threshold * h.mls.vdd_voltage
    threshold_low   = h.mls.hold_meas_low_threshold  * h.mls.vdd_voltage

    tsweep_pass=seg_start
    const_pass =0

    tsim_end=1.0E-6
    #-- ISS-00219: maxstep 確定フェーズ（掃引位置を固定したまま反復）。
    #   trans_out は maxstep に依存する測定値（刻みが粗いと過大に出る）。 一方 setup/hold の
    #   掃引位置を動かすと trans_out も変わるため、 両者を同時に動かすと変化がどちらに由来
    #   するか分離できない（実測：s100→s101 で trans_out 99→29 ps）。 そこで掃引位置を
    #   固定して maxstep だけを収束させ、 確定後に探索を開始する。
    #   絞る方向にしか動かないので発散しない。 収束＝改善 20% 未満、 上限 4 回。
    #-- ISS-00220: 内部ノードは probe の run でも jp2 の write 行が参照するので、
    #   probe ループより前に設定しておく（nodeset を使うかどうかとは独立）。
    _nodes = list(getattr(h.mlc, "get_internal_nodes", lambda: [])())
    param.internal_nodes = _nodes

    _pts_per_trans = getattr(h.mls, "simulation_points_per_transition", 0.0)
    _tr_last = 0.0
    #-- ISS-00365: const_tmax > 0（段ごとの maxstep）では probe の結果を使わないので省く。
    if _pts_per_trans > 0.0 and not (is_hold and is_lat) and not _const_ms_mode(h.mls):
      for _it in range(4):
        _sfp = _make_sim_path(f"{spicef}_c{index1_slope_const}_r{index2_slope_rel}_p{_it}")
        param.tsweep_clk = seg_start
        param.tsim_end   = tsim_end
        param.tpulse_clk = tsim_end
        param.compute_timing()
        param.tsim_end   = _quantize_tsim_end(max(param.t_clk5, param.t_in1, param.t_rel1) + 3e-9)
        param.tpulse_clk = param.tsim_end
        param.compute_timing()
        _rp = genFileLogic_Const1x(targetHarness=h, spicef=_sfp, param=param)
        _tr = _rp.get("trans_out", 0.0)
        if _tr <= 0.0:
          #-- trans_out が取れないと maxstep を確定できない。 元の刻みのまま続けても
          #   「分解能不明の値」が出るだけなので、 この measure はここで打ち切る。
          raise RuntimeError(
            f"[ERROR] ISS-00219: trans_out 未取得のため maxstep を確定できません: {_sfp}")
        _tr_last = _tr
        _lim = _tr / _pts_per_trans
        if _lim >= param.maxstep * 0.8:
          break
        param.maxstep = _fix_maxstep(min(_lim, param.maxstep), h.mls)

    #-- ISS-00219/00220: 確定した maxstep と VOUT の遷移時間をログに残す（ダーマツ指示）。
    #   .lib には出ない量なので、 これが無いと work(.sp/.lis) を回収しないと解析できない。
    #   識別子は .sp の命名から _sXX（掃引点）を除いた形＝
    #     <cell>/vt_<vdd>_<temp>_<n>_<meas>/oir=<oirc>_arc=<arc>_c<index1>_r<index2>
    #   マルチスレッド実行では行が入り混じるので、 これが無いとどの sim の値か分からない。
    _pts = (_tr_last / param.maxstep) if (param.maxstep > 0 and _tr_last > 0) else 0.0
    print(f"  [INFO] maxstep_fix {spicef}_c{index1_slope_const}_r{index2_slope_rel}"
          f" maxstep={param.maxstep:.6g} vout_trans={_tr_last:.6g} pts={_pts:.2f}")

    #-- ISS-00220: 0 回目（準備 run）で「再開時刻」の内部ノード電圧を取り、 nodeset ファイルへ書く。
    #   掃引で変わるのは制約信号 / CLK の相対位置だけで、 _t_init3（初期化フェーズの終わり）
    #   より前の内部状態は全掃引点で共通。 1 回目以降はそれを復元して測定区間だけ回す。
    #   再開時刻に _t_init3 を選ぶのは、 掃引が CLK を seg_end（=(t_init3+t_in0)/2）まで
    #   前に動かすため。 それより後ろに置くと掃引点が offset より前に来てしまう。
    #   probe の有無（points_per_transition）とは独立に必ず 1 回走らせる（案 1）。
    param.start_offset = 0.0
    param.nodeset_file = ""
    if _nodes and h.mls.const_start_offset_enable and not (is_hold and is_lat):
      param.tsweep_clk = seg_start
      param.tsim_end   = tsim_end
      param.tpulse_clk = tsim_end
      param.compute_timing()
      param.tsim_end   = _quantize_tsim_end(max(param.t_clk5, param.t_in1, param.t_rel1) + 3e-9)
      param.tpulse_clk = param.tsim_end
      param.compute_timing()
      _ofs = param.t_init3 + _CONST_OFS_MARGIN   #-- 再開時刻（元の時間軸、 オーバーシュート回避）
      _nsf = _make_sim_path(f"{spicef}_c{index1_slope_const}_r{index2_slope_rel}_ns")
      param.nodeset_probe   = True
      param.nodeset_meas_at = _ofs
      _rp = genFileLogic_Const1x(targetHarness=h, spicef=_nsf, param=param)
      param.nodeset_probe   = False
      _vals = _rp.get("nodeset_values", [])
      if len(_vals) == len(_nodes):
        _nsfile = os.path.join(os.path.dirname(os.path.dirname(_nsf)),
                               #-- ISS-00220: arc_oirc は ["r","f","","r"] のリストなので、
                               #   そのまま埋めるとクォート・空白でパスが壊れる。 空要素は "n" に置換して連結。
                               f"nodeset_{''.join(c or 'n' for c in arc_oirc)}"
                               f"_c{index1_slope_const}_r{index2_slope_rel}.sp")
        with open(_nsfile, "w") as _f:
          #-- ISS-00327（2026-09-05 確定）: `.nodeset` は **DC 解の初期推定にすぎず値が保持されない**
          #   （ngspice manual 15.2「preliminary pass ... The restrictions are then released and the
          #   iteration continues to the true solution」）。実測でも注入 net12=3.314832V に対し
          #   sim t=0 の実値は 0.000000V だった（net15 も同、net0 は 0.732915→0.014334）。
          #   ⚠ ISS-00166（leakage）の `.nodeset` は **tran 終端の静定値**を与えて op を安定解へ
          #     収束させる用途で **正しい**（双安定の解選択＝本来用途）。本箇所は **過渡途中値**を
          #     与えて状態を復元しようとしたため前提が違う。jp2 の「leakage と同方式」が誤りの入口。
          #   → `.ic`（uic なし＝bias 解を求める間は強制し t=0 で拘束解除）へ修正。実測で 12 ノード
          #     すべて注入値どおりに t=0 を開始することを確認済み。
          #   ⚠ ただし `.ic` にしても ISS-00234 の failure は消えない（初期値の正しさとは独立）。
          #     このため `const_start_offset_enable` は **false 運用**とする（2026-09-05 ダーマツ判断）。
          #     本実装は機構を有効化したときに **正しく動く**ようにするためのもの。
          _f.write("* ISS-00220/00327: const 掃引の再開用 初期条件（0 回目の準備 run で取得）\n")
          _f.write(".ic " + " ".join(
            f"v(xcell.xdut.{n})={v:.6e}" for n, v in zip(_nodes, _vals)) + "\n")
        param.start_offset = -_ofs
        param.nodeset_file = os.path.join("..", os.path.basename(_nsfile))
      else:
        #-- 取得できなければ従来動作へ落とす（値が静かに狂うより遅いほうがよい）
        print(f"  [INFO] ISS-00220: nodeset 未取得のため従来動作で継続 ({_nsf})")

    #-- ISS-00364: 判定の基準 d0（掃引の最初の点の judge_dly）。 ISS-00365: 許容量は時間の固定値。
    d0            = None
    allow         = h.mls.const_degrade_time * h.mls.time_mag   #-- 許容量 [s]

    segstep = h.mls.sim_segment_timestep_start * h.mls.time_mag

    #-- ISS-00364 / 00365（2026-12-26・27 ダーマツ指示）: const の maxstep を段の刻みと slew で決める（_const_level_maxstep）。
    #   1 回目（d0 を取る点）は下限（const_tmax）。 const_tmax > 0 で有効。
    _ms_mode  = _const_ms_mode(h.mls)
    _ms_base  = param.maxstep
    _ms_floor = _const_ms_floor(h.mls)

    #-- ISS-00369: 1 点の sim と判定。 戻り値 (fail, const_last)。 linear / bisect で共用する。
    #   d0（掃引の最初の点の judge_dly）と tsim_end は呼ぶたびに更新する（従来のループと同じ）。
    def _run_point(tsweep, ms, tag):
      nonlocal d0, tsim_end
      spicefo  = _make_sim_path(f"{spicef}_c{index1_slope_const}_r{index2_slope_rel}_{tag}")
      param.maxstep = ms
      param.tsweep_clk = tsweep
      param.tsim_end   = tsim_end
      param.tpulse_clk = tsim_end
      param.compute_timing()
      ## ISS-00152: pass 側（Q 無遷移が成功＝ICG の E/TE fall setup、 LAT hold 等）は prop_clk_out が
      ##   不成立で autostop が効かず、 tsim_end=1µs を極小 timestep で走る擬似ハングになる。
      ##   判定情報（prop/dly/グリッチ）は CLK edge 直後に集中するため、 tsim_end を毎反復
      ##   既知時刻に短縮する（autostop 成立ケースは元々それ以前に停止、 結果不変）。
      ##   hold は D 戻り（t_in1/t_rel1）が closure の後に来るため max で含める（切り落とすと
      ##   dly_clk_in 不成立＝値が出ない。 latrsnq (9,9) で実測）。
      param.tsim_end   = _quantize_tsim_end(max(param.t_clk5, param.t_in1, param.t_rel1) + 3e-9)
      param.tpulse_clk = param.tsim_end
      param.compute_timing()

      rslt=genFileLogic_Const1x(targetHarness=h, spicef=spicefo, param=param)

      const_last=rslt["setup"]   # = dly（_dly_key 経由で setup/hold/recovery を切替済）

      if is_hold and is_lat:
        #- ISS-00153: 保持型 hold（LAT/ICG）は電圧化け判定（removal と同方式）。
        #   閉じた後の観測ノード（vout_infos 適用可）が保持値から動いたら fail。
        #   arc[0] の意味: "0"/"r"=保持 L（違反で上昇）、 "1"/"f"=保持 H（違反で下降）。
        _held_o = arc_oirc[0]
        if   (_held_o in ("0","r")) and (threshold_low  < rslt["vlt_max"]):
          return (True, const_last)
        elif (_held_o in ("1","f")) and (threshold_high > rslt["vlt_min"]):
          return (True, const_last)
      elif is_icg_setup_vlt:
        #- ISS-00364(3): ICG の E/TE fall の setup（Q にパルスが出ないのが成功）は出力 Q の電圧で判定する。
        #   保持値は CLK の能動エッジで決まる：rise（icgtp、 Q=CLK&IQ）は L を保持、
        #   fall（icgtn、 Q=CLKN|!IQ）は H を保持。 閾値は LAT / ICG の hold と同じ。
        if   (arc_oirc[3] == "r") and (threshold_low  < rslt["vlt_max"]):
          return (True, const_last)
        elif (arc_oirc[3] == "f") and (threshold_high > rslt["vlt_min"]):
          return (True, const_last)
      else:
        #- ISS-00364: 劣化で判定する（orig・市販ツールと同じ考え方）。 threshold は 50%。
        #  judge_dly は FF が CLK 50% -> Q 50%、 LAT の setup / recovery が 制約信号 50% -> Q 50%、
        #  ICG の E/TE rise の setup が CLK 50% -> 出力 Q 50%（ISS-00364 の 3。 内部ノード QD は使わない）。
        #  基準 d0 = 掃引の最初の点（制約信号を CLK から十分離した pass 側）の judge_dly。
        #  fail = judge_dly > d0 + 許容量。
        #  ISS-00227(A) の TRIG 10%/90%・running-min・絶対値上限は、 閾値を ns で持ったための
        #  細工で、 判定の基準を誤らせていた（ISS-00326 / 00364）。 abs() も使わない（ISS-00364 の 6）。
        #  許容量 = const_degrade_time（時間の固定値。 d0 に比例させると精度が d0 で変わる＝ISS-00365）。
        #  judge_dly が取れない点（既定値 1 秒）は d0 + 許容量 を必ず超えるので fail になる。
        prop_last = float(rslt["judge_dly"])
        if d0 is None:
          if not (prop_last < 1.0):   #-- 1.0 = 未取得の既定値（d0 は 0 以下もあり得る）
            raise RuntimeError(f"[ERROR] ISS-00364: 基準の judge_dly（FF は CLK->Q、 LAT は D->Q）が取れません: {spicefo}")
          d0 = prop_last
        if prop_last > d0 + allow:
          return (True, const_last)

      tsim_end=rslt["chg_out"] + 10e-9
      return (False, const_last)

    if h.mls.sim_const_search == "bisect":
      #-- ISS-00369（2026-12-31 ダーマツ承認）: 同じ格子（seg_start + k × segstep_min）の上で二分に詰める。
      #   1 回目（d0 を取る点）は精度の下限、 以降は今の幅に見合う段の maxstep（segstep_equiv）。
      #   両端のどちらかがおかしい（pass 側の端が fail、 fail 側の端が pass）ときは探索失敗でエラー終了。
      def _probe(t, seq, n):
        if _ms_mode:
          _ms = _ms_floor if n == 0 else _const_level_maxstep(seq, min(index1_slope_const, index2_slope_rel) * h.mls.time_mag, h.mls)
        else:
          _ms = _ms_base
        _fail, _v = _run_point(t, _ms, f"b{n:03d}")
        return (not _fail, _v)
      try:
        tsweep_pass, const_pass, _n = bisect_boundary(seg_start, seg_end, segstep_min, _probe, segstep, ratio)
      except SearchError as e:
        print(f"{e} : {spicef}_c{index1_slope_const}_r{index2_slope_rel}")
        my_exit()
      print(f"  [INFO] const_search bisect {spicef}_c{index1_slope_const}_r{index2_slope_rel}"
            f" sims={_n} t_pass={tsweep_pass:.6e}")
    else:
      cnt=0
      while segstep>= segstep_min:
        cnt=cnt+1
        tsweep_list=np.arange(seg_start, seg_end, direction*segstep)
        #-- ISS-00364（2026-12-26 ダーマツ指示）: 段ごとの maxstep（_const_level_maxstep）。 無効時は従来の maxstep。
        _ms_level = _const_level_maxstep(segstep, min(index1_slope_const, index2_slope_rel) * h.mls.time_mag, h.mls) if _ms_mode else _ms_base
        print(f"  [INFO] const_level {spicef}_c{index1_slope_const}_r{index2_slope_rel}"
              f" lvl={cnt} segstep={segstep:.3g} maxstep={_ms_level:.3g}")

        #-- search const(degradation): prop_clk_out が公称から閾値超え劣化したら境界
        for id,tsweep in enumerate(tsweep_list):
          #-- ISS-00364（2026-12-26 ダーマツ指示）: 1 回目（d0 を取る点）は精度の下限、 以降は段の maxstep
          _ms = _ms_floor if (cnt == 1 and id == 0 and _ms_mode) else _ms_level
          _fail, const_last = _run_point(tsweep, _ms, f"s{cnt*100+id}")
          if _fail:
            break
          tsweep_pass=tsweep
          const_pass =const_last

        if segstep <= segstep_min:
          break;

        segstep_old=segstep
        segstep    =segstep*ratio
        seg_start = tsweep_pass - 2.0*direction*segstep      # pass 側へ戻す
        seg_end   = tsweep_pass + 1.0*direction*segstep_old  # fail 側へ進める

    #-- result
    with h._lock:
      if h.measure_type in ["setup_rising","setup_falling","hold_rising","hold_falling","recovery_rising","recovery_falling"]:
        h.dict_list2["setup_hold_raw" ][index1_slope_const][index2_slope_rel] = const_pass
      else:
        print(f"[Error] not support measure_type={h.measure_type}")
        my_exit()

#--------------------------------------------------------------------------------------------------
def genFileLogic_Const1x(targetHarness:Mcar, spicef:str, param:Mtp) -> dict:
  # rename
  h=targetHarness

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)

  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  # read results(set default value)
  # ISS-00133/138: 新 MEASURE 名。 setup→dly_in_clk / hold→dly_clk_in / recovery→dly_rel_clk（計測対象遅延）、
  #            prop_clk_out（CLK→Q、 FF/LAT 共通の degradation 判定用）。 removal は電圧判定（別関数）。
  if   h.measure_type.startswith("setup"):    _dly_key = "dly_in_clk"
  elif h.measure_type.startswith("hold"):     _dly_key = "dly_clk_in"
  elif h.measure_type.startswith("recovery"): _dly_key = "dly_rel_clk"
  else:                                        _dly_key = "dly_rel_clk"
  # ISS-00219: trans_out（出力遷移時間）は maxstep の上限決定に使う。 measure が無い場合に
  #   備えて既定 0（0 なら上限クランプは働かず従来動作）。
  # ISS-00221: LAT は prop_clk_out（enable→Q）が掃引に 1:1 追従する幾何量になり判定に使えない。
  #   透過ラッチの setup は judge_dly（VIN→VOUT ＝ D→Q）の劣化で判定する。 jp2 が is_lat 分岐で
  #   TRIG を VIN に切り替えているので、 ここで読み出して判定側でも使う。
  res_list=["chg_out", _dly_key, "prop_clk_out", "trans_out", "judge_dly"]
  res={"chg_out":1, _dly_key:1, "prop_clk_out":1, "trans_out":0, "judge_dly":1}

  # ISS-00153: LAT/ICG(seq_lat) の hold は電圧判定（removal と同方式）→ judge_vlt_max/min も読む
  #   ISS-00364(3): ICG の E/TE fall の setup（Q にパルスが出ないのが成功）も出力 Q の電圧で判定する。
  _icg_setup_vlt = (h.measure_type.startswith("setup") and param.is_lat and param.is_gated
                    and param.arc_oirc[1] == "f")
  if (h.measure_type.startswith("hold") and param.is_lat) or _icg_setup_vlt:
    res_list += ["judge_vlt_max", "judge_vlt_min"]
    res.update({"judge_vlt_max":1, "judge_vlt_min":1})

  _got=set()   # ISS-00366: 取れた measure
  with open(spicelis,'r') as f:
    
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)
      
      # search measure
      #for key in ["chg_out","setup_in_rel","hold_rel_in","prop_rel_out"]:
      for key in res_list:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))
          _got.add(key)
          
  #-- ISS-00366: 電圧判定（judge_vlt_max/min）が取れないと既定値 1 V で判定が進み、 値が静かに狂う。
  #   正常な sim では必ず取れる（gf180 LAT/ICG/FF の約 1.3 万件で失敗 0）ので、 取れなければ止める。
  _miss = [k for k in ("judge_vlt_max", "judge_vlt_min") if k in res_list and k not in _got]
  if _miss:
    raise RuntimeError(f"[ERROR] ISS-00366: 電圧判定の measure が取れません {_miss}: {spicelis}")

  # check spice finish successfully

  
  # result
  #-- ISS-00220: nodeset 取得 run では内部ノード電圧 nsv<N> を読む（.control の meas find が出す）。
  _ns_vals=[]
  if param.nodeset_probe:
    _txt=open(spicelis, errors="ignore").read()
    for _i in range(len(param.internal_nodes)):
      _m=re.search(rf'^\s*nsv{_i}\s*=\s*(\S+)', _txt, re.M)
      if _m is None: _ns_vals=[]; break
      _ns_vals.append(float(_m.group(1)))

  #-- ISS-00220: chg_out は WHEN 形式で「絶対時刻」を返すため、 offset ぶんを戻して
  #   元の時間軸にそろえる（呼び出し側の tsim_end 計算が二重 offset になるのを防ぐ）。
  #   TRIG/TARG 形式（prop_*/dly_*/judge_dly/trans_out）は差分なので offset は相殺され不要。
  #   energy_start/energy_end も WHEN だが power measure 専用で start_offset=0 のため対象外。
  rslt={
    "chg_out"     :float(res["chg_out"]) - param.start_offset,
    "nodeset_values":_ns_vals,
    "setup"       :float(res[_dly_key]),
    "prop_clk_out":float(res["prop_clk_out"]),
    "vlt_max"     :float(res.get("judge_vlt_max", 1)),   # ISS-00153: seq_lat hold のみ実値
    "vlt_min"     :float(res.get("judge_vlt_min", 1)),
    "trans_out"   :float(res.get("trans_out", 0)),   # ISS-00219: maxstep 上限決定用
    "judge_dly"   :float(res.get("judge_dly", 1))}   # ISS-00221: LAT の劣化判定用（VIN→VOUT）

  return (rslt)



#--------------------------------------------------------------------------------------------------
def runSpiceRemovalMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)
  
  # Limit number of threads
  # define semaphore 
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for hold
  thread_id = 0
  threadlist = list()

  h_const = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_const.set_update()
  
  #------ get slopes/slopes
  kind="const"
  temp=mlc.template[kind]
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()

  index1_slopes_const  =temp.index_1
  index2_slopes_rel=temp.index_2
  if mls.template_index1_only:
    index1_slopes_const   = [index1_slopes_const[i]   for i in mls.template_index1_only if i < len(index1_slopes_const)]
  if mls.template_index2_only:
    index2_slopes_rel = [index2_slopes_rel[i] for i in mls.template_index2_only if i < len(index2_slopes_rel)]

  h_const.template_kind  = kind
  h_const.template       = temp

  if len(index1_slopes_const)<1:
    print(f"[Error] slope for constraint(index_1) size is 0 for template.")
    my_exit()

  if len(index2_slopes_rel)<1:
    print(f"[Error] slope for related  (index_2) size is 0 for template.")
    my_exit()

  #------ search hold
  for index2_slope_rel in index2_slopes_rel:
    for index1_slope_const in index1_slopes_const:
      ##--- result is written in h_delay.dict_list2 with _lock
      thread = threading.Thread(target=runSpiceRemovalSingle,
                                kwargs={"poolg_sema":poolg_sema,
                                        "targetHarness":h_const,
                                        "spicef":spicef,
                                        "index1_slope_const":index1_slope_const,
                                        "index2_slope_rel":index2_slope_rel},
                                name="%d" % thread_id)
      
      threadlist.append(thread)
      thread_id += 1

  for thread in threadlist:
    thread.start() 

  for thread in threadlist:
    thread.join() 

  #--- generate lut table
  #h_const.set_lut(value_name="setup_hold")  # ISS-00121: runExpectation 末尾で一括実行
  
  ###################################################################
  return [h_const]

#--------------------------------------------------------------------------------------------------
def runSpiceRemovalSingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope_const:float, index2_slope_rel:float):
                      
  """ISS-00080 Step 2：Mtp 早期 instantiate + compute_timing() で物理単位の secant 制御。
  hold は tdelay_in = 2*sim_c2d_max（setup の 2 倍）、 tsweep_clk は負方向。
  """
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- ISS-00138: 本関数は removal 専用（hold は runSpiceConst へ移行）。 is_removal 分岐は撤去。
  #-- sim_c2d_max 実効値
  sim_c2d_max = max(h.mls.sim_c2d_max_per_unit * 0.1, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep
  slope          = index2_slope_rel
  tslew_min_s    = h.mls.simulation_slew_min   # ns 単位（後で time_mag 倍）
  maxstep  = _calc_maxstep(slope, h.mls)

  tdelay_in_rel = float("{:.5g}".format(_tslew_from_template(index2_slope_rel, h.mls) + sim_c2d_max * h.mls.time_mag))
  tslew_in_rel  = _tslew_from_template(index1_slope_const, h.mls)
  
  #-- param 早期 instantiate（hold: meas_o_max_min=1、 tsim_end は compute_timing 後に確定）
  param = Mtp(
    cap           = 0.0
    ,clk_role     =h.clk_role
    ,clk_init     =h.clk_init
    ,meas_energy  =0
    ,time_energy  =[0,0]
    ,meas_o_max_min=1
    ,tslew_min    =float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep_const(maxstep  * h.mls.time_mag, h.mls)   # ISS-00364: const_tmax
    ,tsim_end     =1e-6   # 暫定値。 compute_timing 後に param.t_rel1 + 1ns で再設定
    ,tdelay_init  =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  =float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    
    ,tdelay_in    = 1.0E-9          # removal: VIN(D) は副次（保持のみ）
    ,tslew_in     = 1.0E-9

    ,tdelay_rel   = tdelay_in_rel   # removal: 制約信号 = VREL(async) を駆動
    ,tslew_rel    = tslew_in_rel
    ,tpulse_rel   = 1.0E-9
    
    ,tdelay_clk   =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tslew_clk    =_tslew_from_template(index2_slope_rel, h.mls)
    ,tpulse_clk   =1e-6   # 暫定値、 tsim_end と同期して再設定
    ,tsweep_clk   =0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()
  
  tsim_end = param.t_clk5+10E-9
  param.tsim_end   = tsim_end
  param.tpulse_clk = tsim_end
  param.compute_timing()

  segstep_min  = h.mls.sim_segment_timestep_min * h.mls.time_mag

  with poolg_sema:
    #-- removal: 制約信号 = VREL(async 解放 t_rel0) 基準で CLK を掃引
    seg_start  = param.tsweep_for_clk4_at(param.t_rel0) - 0.5*(param.t_rel0 - param.t_init3) - param.tslew_clk
    seg_end    = 0
    #-- ISS-00369（2026-12-31 ダーマツ承認）: bisect では fail 側の端を「CLK の開始 ＝ 解放の終了 ＋ const_fail_margin」にする。
    if h.mls.sim_const_search == "bisect":
      seg_end = param.tsweep_for_clk4_at(param.t_rel1 + h.mls.const_fail_margin * h.mls.time_mag)

    ratio      = h.mls.sim_segment_timestep_ratio
    threshold_high  = h.mls.hold_meas_high_threshold * h.mls.vdd_voltage
    threshold_low   = h.mls.hold_meas_low_threshold  * h.mls.vdd_voltage
    arc_o           = h.mec.arc_oirc[0]   # ISS-133: 捕捉後 Q 期待は arc[0]（r=H/f=L）

    tsweep_pass=seg_start
    hold_pass  =0

    segstep = h.mls.sim_segment_timestep_start * h.mls.time_mag

    #-- ISS-00364 / 00365: 段ごとの maxstep（_const_level_maxstep）。 const_tmax > 0 で有効。
    #   removal は電圧判定（d0 なし）なので 1 回目も段の maxstep。
    _ms_mode = _const_ms_mode(h.mls)
    _ms_base = param.maxstep

    #-- ISS-00369: 1 点の sim と判定。 戻り値 (fail, hold_last)。 linear / bisect で共用する。
    def _run_point(tsweep, tag):
      spicefo  = _make_sim_path(f"{spicef}_c{index1_slope_const}_r{index2_slope_rel}_{tag}")

      #-- ISS-00080: param を更新して genFileLogic に渡す（hold は tsweep 正方向）
      param.tsweep_clk = tsweep * 1.0
      param.compute_timing()
      ## ISS-00328(2026-09-09): tsim_end を掃引ごとに再計算する。
      ##   従来はループ外（本関数の冒頭 `tsim_end = param.t_clk5+10E-9`）で 1 回だけ計算して
      ##   いたため、掃引で t_clk4/t_clk5 が前へ動いても tsim_end が追随せず、判定窓
      ##   （jp2:433-434 の judge_vlt_max/min ＝ _t_clk4 .. _t_clk5+10ns）より最大 13 ns 長い
      ##   平坦テールが残っていた（gf180 dffnrnq_1 c=4.0 x r=4.0 で窓 26.799..41.799 ns に対し
      ##   tsim_end=55.06 ns）。
      ##   ⚠ MAX/MIN の .MEASURE は autostop を無効化する（jp2:398）ので必ず tstop まで走る。
      ##   平坦テールでは理想源の枝電流が台形法の ringing（1 ステップごとに符号反転。実測
      ##   i(vclk) が +7.035e-11 / -7.042e-11 を交互、末尾 100 点で 99 回反転）を続け、
      ##   終端着地で LTE が破れて `Timestep too small` になる（gf180 フルグリッドで 11 件）。
      ##   runSpiceConstSingle（setup/hold/recovery）は ISS-00152 で既に毎反復更新しており、
      ##   removal だけ取り残されていた。判定窓は tsim_end に依存しないので値は変わらない。
      ##   ⚠ runSpiceLatHoldSingle(2069) も同じ構造だが、今回 LAT は failure 0 件のため未修正。
      ## ⚠⚠ max() に t_rel1 を必ず含めること（2026-09-09 ダーマツ指摘）。
      ##   removal は MAX/MIN の .MEASURE を 2 組出す：
      ##     judge_vlt_max/min = _t_clk4 .. _t_clk5+10ns   （jp2:433-434）
      ##     o_max_v / o_min_v = _t_rel0 .. _t_rel1+10ns   （jp2:495-496、meas_o_max_min==1）
      ##   掃引で前へ動くのは t_clk4/t_clk5 だけで **t_rel1 は動かない**。そのため
      ##   `t_clk5 + 10ns` だけで tsim_end を決めると、探索が進むほど tstop が縮んで
      ##   o_max_v の窓が tstop を超え、**measure 未完了のまま終端に着地して abort** する
      ##   （実測 s404 で +1.75 ns 超過 / s408 で +0.55 ns 超過。failure が 11 → 46 件に増えた）。
      param.tsim_end   = _quantize_tsim_end(max(param.t_clk5, param.t_rel1) + 10E-9)
      param.tpulse_clk = param.tsim_end
      param.compute_timing()

      #-- ISS-00369: 判定窓（_t_clk4 .. _t_clk5+10ns）が sim の外に出ると、 ngspice は MAX/MIN を 0 で返し
      #   （エラーにならない）、 黙って pass になる。 LAT の removal は tsim_end を固定する（ISS-00328）ので起こりうる。
      if param.t_clk5 + 10e-9 > param.tsim_end + 1e-15:   #-- 1e-15：tsim_end の格子丸め（_quantize_tsim_end）の桁落ち分
        print(f"[ERROR] ISS-00369: 判定窓の終わり {param.t_clk5 + 10e-9:.6e} が tsim_end {param.tsim_end:.6e} を超える : {spicefo}")
        my_exit()

      rslt=genFileLogic_Removal1x(targetHarness=h, spicef=spicefo, param=param)

      #-- get result
      hold_last =rslt["hold"]

      #- removal 違反検出（ISS-00138）：Q は reset/set 値を保持するのが正常。
      #   arc_o="r"（Q=L 保持期待）→ vlt_min>threshold_low で fail / arc_o="f"（Q=H 保持期待）→ vlt_max<threshold_high で fail。
      if   (arc_o=="r" ) and (threshold_low  < rslt["vlt_max"]):
        return (True, hold_last)
      elif (arc_o=="f" ) and (threshold_high > rslt["vlt_min"]):
        return (True, hold_last)
      return (False, hold_last)

    if h.mls.sim_const_search == "bisect":
      #-- ISS-00369（2026-12-31 ダーマツ承認）: 同じ格子（seg_start + k × segstep_min）の上で二分に詰める。
      #   両端のどちらかがおかしい（pass 側の端が fail、 fail 側の端が pass）ときは探索失敗でエラー終了。
      def _probe(t, seq, n):
        #-- removal は電圧判定（d0 なし）なので 1 回目も段の maxstep（seq = sim_segment_timestep_start）
        _ms = _const_level_maxstep(seq, min(index1_slope_const, index2_slope_rel) * h.mls.time_mag, h.mls) if _ms_mode else _ms_base
        param.maxstep = _ms
        _fail, _v = _run_point(t, f"b{n:03d}")
        return (not _fail, _v)
      try:
        tsweep_pass, hold_pass, _n = bisect_boundary(seg_start, seg_end, segstep_min, _probe, segstep, ratio)
      except SearchError as e:
        print(f"{e} : {spicef}_c{index1_slope_const}_r{index2_slope_rel}")
        my_exit()
      print(f"  [INFO] const_search bisect {spicef}_c{index1_slope_const}_r{index2_slope_rel}"
            f" sims={_n} t_pass={tsweep_pass:.6e}")
    else:
      cnt=0
      while segstep>= segstep_min:
        cnt=cnt+1
        param.maxstep = _const_level_maxstep(segstep, min(index1_slope_const, index2_slope_rel) * h.mls.time_mag, h.mls) if _ms_mode else _ms_base

        tsweep_list=np.arange(seg_start, seg_end, segstep)

        #-- search hold and check v_
        for id,tsweep in enumerate(tsweep_list):

          _fail, hold_last = _run_point(tsweep, f"s{cnt*100+id}")
          if _fail:
            break

          #- keep successfull result
          tsweep_pass=tsweep
          hold_pass  =hold_last

        #--
        #if tstep <= tstep_min:
        if segstep <= segstep_min:
          break
      
        #-- update step/list range
        #tstep_old=tstep
        #tstep    =tstep*ratio
        segstep_old=segstep
        segstep    =segstep*ratio

        #seg_start = tsweep_pass - 1.0*tstep_old
        #seg_start = tsweep_pass - 2*tstep
        #seg_end   = tsweep_pass + 1.0*tstep_old
        seg_start = tsweep_pass - 2*segstep
        seg_end   = tsweep_pass + 1.0*segstep_old

    #
    #print(f"tstep={tstep}, tsweep={tsweep_pass}, setup/hold={setup_pass}/{hold_pass}")
      
    #-- result in targetHarness
    with h._lock:
      if  h.measure_type in ["hold_rising","hold_falling","removal_rising","removal_falling"]:
        h.dict_list2["setup_hold_raw" ][index1_slope_const][index2_slope_rel] = hold_pass
      else:
        print(f"[Error] not support measure_type={h.measure_type}")
        my_exit()
      
    #--
    print(f"  [INFO] hold={hold_pass}")
        
#--------------------------------------------------------------------------------------------------
def genFileLogic_Removal1x(targetHarness:Mcar, spicef:str, param:Mtp) -> dict:
  """ISS-00080 Step 2：param は呼び出し側 (runSpiceRemovalSingle) で early instantiate +
  compute_timing() 済を期待。 本関数は testbench 生成 + spice 実行 + 結果 read のみ。
  param.tsweep_clk / param.tsim_end / param.tpulse_rel は secant ループで毎回更新される。
  """
  h=targetHarness

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)

  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  # read results(set default value)
  # ISS-00133: hold→dly_clk_in / removal→dly_clk_rel、 judge_vlt_max/min（CLK後窓で Q 保持判定）。 旧 hold_rel_in/o_max_v/o_min_v 置換
  _dly_key = "dly_clk_in" if h.measure_type.startswith("hold") else "dly_clk_rel"
  res_list=["judge_vlt_max","judge_vlt_min", _dly_key]
  res={"judge_vlt_max":1, "judge_vlt_min":1, _dly_key:1}
  
  _got=set()   # ISS-00366: 取れた measure
  with open(spicelis,'r') as f:
    
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)
      
      # search measure
      for key in res_list:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))
          _got.add(key)
          
  #-- ISS-00366: 電圧判定（judge_vlt_max/min）が取れないと既定値 1 V で判定が進み、 値が静かに狂う。
  #   正常な sim では必ず取れる（gf180 LAT/ICG/FF の約 1.3 万件で失敗 0）ので、 取れなければ止める。
  _miss = [k for k in ("judge_vlt_max", "judge_vlt_min") if k in res_list and k not in _got]
  if _miss:
    raise RuntimeError(f"[ERROR] ISS-00366: 電圧判定の measure が取れません {_miss}: {spicelis}")

  # check spice finish successfully

  
  # result
  rslt={
    "vlt_min":float(res["judge_vlt_min"]),
    "vlt_max":float(res["judge_vlt_max"]),
    "hold"   :float(res[_dly_key])}

  return (rslt)

#--------------------------------------------------------------------------------------------------
def runSpiceLatHoldMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:
  """ISS-00090 Phase 1：LAT 用 hold/removal harness。 runSpiceRemovalMultiThread のコピーベース。
  違いは runSpiceLatHoldSingle を呼ぶ点のみ（LAT 固有の clk_init は Single 側で処理）。
  """

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)

  # Limit number of threads
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for hold (LAT)
  thread_id = 0
  threadlist = list()

  h_const = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_const.set_update()

  #------ get slopes/slopes
  kind="const"
  temp=mlc.template[kind]
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()

  index1_slopes_const  =temp.index_1
  index2_slopes_rel=temp.index_2
  if mls.template_index1_only:
    index1_slopes_const   = [index1_slopes_const[i]   for i in mls.template_index1_only if i < len(index1_slopes_const)]
  if mls.template_index2_only:
    index2_slopes_rel = [index2_slopes_rel[i] for i in mls.template_index2_only if i < len(index2_slopes_rel)]

  h_const.template_kind  = kind
  h_const.template       = temp

  if len(index1_slopes_const)<1:
    print(f"[Error] slope for constraint(index_1) size is 0 for template.")
    my_exit()

  if len(index2_slopes_rel)<1:
    print(f"[Error] slope for related  (index_2) size is 0 for template.")
    my_exit()

  #------ search hold
  for index2_slope_rel in index2_slopes_rel:
    for index1_slope_const in index1_slopes_const:
      thread = threading.Thread(target=runSpiceLatHoldSingle,
                                kwargs={"poolg_sema":poolg_sema,
                                        "targetHarness":h_const,
                                        "spicef":spicef,
                                        "index1_slope_const":index1_slope_const,
                                        "index2_slope_rel":index2_slope_rel},
                                name="%d" % thread_id)

      threadlist.append(thread)
      thread_id += 1

  for thread in threadlist:
    thread.start()

  for thread in threadlist:
    thread.join()

  #--- generate lut table
  #h_const.set_lut(value_name="setup_hold")  # ISS-00121: runExpectation 末尾で一括実行

  ###################################################################
  return [h_const]

#--------------------------------------------------------------------------------------------------
def runSpiceLatHoldSingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope_const:float, index2_slope_rel:float):
  """ISS-00090 Phase 1：LAT 用 hold/removal secant。 runSpiceRemovalSingle のコピーベース。
  clk_init は myConditionsAndResults の t_init* 基準判定（h.clk_init、 SPEC_seq_lat §5）に従う。
  hold/removal は t_init* で E=H（または RN/SETN active）のため "stable" に決まり、 VCLK は
  init phase の pulse を抑制し closure edge は保持（jp2 の stable 分岐は t_clk0,1,2 を初期値
  固定、 t_clk3..7 の closure edge は出力）。
  metastable 判定（o_max_v/o_min_v）と genFileLogic_Removal1x は DFF 版と共用。
  """
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- sim_c2d_max 実効値
  sim_c2d_max = max(h.mls.sim_c2d_max_per_unit * 0.1, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep
  slope          = index2_slope_rel
  tslew_min_s    = h.mls.simulation_slew_min
  maxstep  = _calc_maxstep(slope, h.mls)

  #-- param 早期 instantiate（hold: meas_o_max_min=1）
  param = Mtp(
    cap           = 0.0
    ,clk_role     =h.clk_role
    ,clk_init     =h.clk_init   # SPEC_seq_lat §5: clk_init は myConditionsAndResults で t_init* 基準判定
    ,meas_energy  =0
    ,time_energy  =[0,0]
    ,meas_o_max_min=1
    ,tslew_min    =float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep(maxstep  * h.mls.time_mag, h.mls)
    ,tsim_end     =1e-6
    ,tdelay_init  =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  =float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    #-- ISS-00324: const の軸割り当てを runSpiceRemovalSingle（FF removal）に揃える。
    #   removal の constrained pin は async 解放（VREL）＝index1、 related pin は CLK（VCLK）＝index2。
    #   旧実装は index1 を VIN(D) へ、 index2 を VREL へ入れ、 さらに tslew_clk を渡していなかったため
    #   VCLK の slew が Mtp 既定 1 ns に固定され、 related 軸（index2）が一度も掃引されていなかった。
    ,tdelay_in    = 1.0E-9          # removal: VIN(D) は副次（保持のみ）
    ,tslew_in     = 1.0E-9
    ,tdelay_rel   =float("{:.5g}".format(_tslew_from_template(index2_slope_rel, h.mls) + sim_c2d_max * h.mls.time_mag))
    ,tslew_rel    =_tslew_from_template(index1_slope_const, h.mls)   # constrained = VREL <- index1
    #-- ISS-00324: 暫定値は 1.0E-9（runSpiceRemovalSingle と同じ）。 従来の 1e-6 のままだと
    #   下の tsim_end 算出が t_clk5 経由でこの暫定値を拾い、 tsim_end が 1 μs 級に膨らむ
    #   （実イベントは 26 ns で終わるのに sim だけ 32 倍走る）。 最終形状は下で tsim_end に差し替える。
    ,tpulse_rel   = 1.0E-9
    ,tdelay_clk   =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tslew_clk    =_tslew_from_template(index2_slope_rel, h.mls)     # related    = VCLK <- index2
    ,tsweep_clk   =0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()
  #-- ISS-00324: tslew_clk が実値（最大 index2 の全振幅時間）になったため、 従来の
  #   `t_rel1 + 1ns` だけでは CLK エッジ（t_clk5 = t_clk4 + tslew_clk）が sim 内に収まらず、
  #   jp2 の judge 窓（FROM=_t_clk4 TO=_t_clk5+10ns）も切れる。 FF 側の `t_clk5 + 10ns` と
  #   LAT 側の解放マージン `t_rel1 + 1ns` の大きい方を採る。
  ## ISS-00328(2026-09-09): ⚠ 本関数（LAT）の tsim_end は **伸ばしてはいけない**。以下 2 点を
  ##   `max(param.t_clk5, param.t_rel1) + 10e-9` に変えて全格子で実測したところ（run_y_rem）、
  ##   LAT 9 セルで 0.1ns 超の値変化 431 点・最大 1.183ns、9/8 では滑らかだった表が
  ##   大きい index2 で暴れた。よって ISS-00324 の式に戻す。理由は 2 つ：
  ##   ① jp2:394-395 の judge_vlt_max/min は窓が `_t_clk4 .. _tsim_end`＝**tstop 自体が判定窓の終端**。
  ##      伸ばすと判定基準が変わる（removal の jp2:433-434 は `_t_clk5+10ns` 固定で tstop 非依存）。
  ##   ② o_max_v/o_min_v の窓（_t_rel0.._t_rel1+10ns）は tstop を超えうるが、**o_max_v は判定に
  ##      使わない**（myTbParam.py:67、ISS-00218 で判定は judge_vlt_* に一本化）。9/8 フルグリッドで
  ##      LAT の failure は 0 件であり、伸ばす動機がなかった。
  tsim_end = max(param.t_rel1 + 1e-9, param.t_clk5 + 10e-9)
  param.tsim_end   = tsim_end
  param.tpulse_rel = tsim_end
  param.compute_timing()

  segstep_min  = h.mls.sim_segment_timestep_min * h.mls.time_mag

  with poolg_sema:
    seg_start  = param.tsweep_for_clk4_at((param.t_init3 + param.t_in0) / 2)
    seg_end    = 0
    #-- ISS-00369（2026-12-31 ダーマツ承認）: bisect では fail 側の端を「CLK の開始 ＝ 解放の終了 ＋ const_fail_margin」にする。
    #   従来の 0 は CLK が tsim_end の外に出て判定窓が sim に入らず、 MAX/MIN が 0 で返って pass になっていた。
    if h.mls.sim_const_search == "bisect":
      seg_end = param.tsweep_for_clk4_at(param.t_rel1 + h.mls.const_fail_margin * h.mls.time_mag)

    ratio      = h.mls.sim_segment_timestep_ratio
    threshold_high  = h.mls.hold_meas_high_threshold * h.mls.vdd_voltage
    threshold_low   = h.mls.hold_meas_low_threshold  * h.mls.vdd_voltage
    arc_o           = h.mec.arc_oirc[0]   # ISS-133: 捕捉後 Q 期待は arc[0]（r=H/f=L）

    tsweep_pass=seg_start
    hold_pass  =0

    segstep = h.mls.sim_segment_timestep_start * h.mls.time_mag

    #-- ISS-00369: 1 点の sim と判定。 戻り値 (fail, hold_last)。 linear / bisect で共用する。
    def _run_point(tsweep, tag):
      spicefo  = _make_sim_path(f"{spicef}_c{index1_slope_const}_r{index2_slope_rel}_{tag}")

      #-- ISS-00080: param を更新して genFileLogic に渡す（hold は tsweep 正方向）
      param.tsweep_clk = tsweep * 1.0
      param.compute_timing()
      ## ISS-00328(2026-09-09): ⚠ ここで tsim_end を掃引ごとに再計算してはいけない。
      ##   `param.tpulse_rel` は compute_timing() で **t_clk4 の上流**にある
      ##   （t_rel2 = t_rel1 + tpulse_rel → t_rel3 → t_clk4 → t_clk5、myTbParam.py:426-439）。
      ##   tsim_end を tpulse_rel に代入し直すと tpulse_rel → t_clk5 → tsim_end → tpulse_rel の
      ##   帰還ループになり、掃引 1 ステップごとに tstop と t_clk4 が単調に伸び続ける。
      ##   結果、掃引していないのに CLK エッジが動き・VREL パルス幅が変わり・判定窓の両端が
      ##   動くため、探索が収束先を見失う（run_y_rem で実証）。
      ##   removal 側（runSpiceRemovalSingle の掃引ループ）で同じことをして無害なのは、
      ##   代入先が **t_clk6 の下流**である `tpulse_clk` だから。**上流に代入するな**、が教訓。

      #-- ISS-00369: 判定窓（_t_clk4 .. _t_clk5+10ns）が sim の外に出ると、 ngspice は MAX/MIN を 0 で返し
      #   （エラーにならない）、 黙って pass になる。 LAT の removal は tsim_end を固定する（ISS-00328）ので起こりうる。
      if param.t_clk5 + 10e-9 > param.tsim_end + 1e-15:   #-- 1e-15：tsim_end の格子丸め（_quantize_tsim_end）の桁落ち分
        print(f"[ERROR] ISS-00369: 判定窓の終わり {param.t_clk5 + 10e-9:.6e} が tsim_end {param.tsim_end:.6e} を超える : {spicefo}")
        my_exit()

      rslt=genFileLogic_Removal1x(targetHarness=h, spicef=spicefo, param=param)

      #-- get result
      hold_last =rslt["hold"]

      #- removal 違反検出（ISS-00138、 LAT も FF と同判定）：Q は reset/set 値を保持するのが正常。
      #   arc_o="r"（Q=L 保持期待）→ vlt_min>threshold_low で fail / arc_o="f"（Q=H 保持期待）→ vlt_max<threshold_high で fail。
      if   (arc_o=="r" ) and (threshold_low  < rslt["vlt_max"]):
        return (True, hold_last)
      elif (arc_o=="f" ) and (threshold_high > rslt["vlt_min"]):
        return (True, hold_last)
      return (False, hold_last)

    if h.mls.sim_const_search == "bisect":
      #-- ISS-00369（2026-12-31 ダーマツ承認）: 同じ格子（seg_start + k × segstep_min）の上で二分に詰める。
      #   両端のどちらかがおかしい（pass 側の端が fail、 fail 側の端が pass）ときは探索失敗でエラー終了。
      def _probe(t, seq, n):
        #-- LAT の removal は従来も段ごとの maxstep を使っていないので、 maxstep は変えない
        _fail, _v = _run_point(t, f"b{n:03d}")
        return (not _fail, _v)
      try:
        tsweep_pass, hold_pass, _n = bisect_boundary(seg_start, seg_end, segstep_min, _probe, segstep, ratio)
      except SearchError as e:
        print(f"{e} : {spicef}_c{index1_slope_const}_r{index2_slope_rel}")
        my_exit()
      print(f"  [INFO] const_search bisect {spicef}_c{index1_slope_const}_r{index2_slope_rel}"
            f" sims={_n} t_pass={tsweep_pass:.6e}")
    else:
      cnt=0
      while segstep>= segstep_min:
        cnt=cnt+1

        tsweep_list=np.arange(seg_start, seg_end, segstep)

        #-- search hold and check v_
        for id,tsweep in enumerate(tsweep_list):

          _fail, hold_last = _run_point(tsweep, f"s{cnt*100+id}")
          if _fail:
            break

          #- keep successfull result
          tsweep_pass=tsweep
          hold_pass  =hold_last

        #--
        if segstep <= segstep_min:
          break

        #-- update step/list range
        segstep_old=segstep
        segstep    =segstep*ratio

        seg_start = tsweep_pass - 2*segstep
        seg_end   = tsweep_pass + 1.0*segstep_old

    #-- result in targetHarness
    with h._lock:
      if  h.measure_type in ["hold_rising","hold_falling","removal_rising","removal_falling"]:
        h.dict_list2["setup_hold_raw" ][index1_slope_const][index2_slope_rel] = hold_pass
      else:
        print(f"[Error] not support measure_type={h.measure_type}")
        my_exit()

    #--
    print(f"  [INFO] hold={hold_pass}")

#--------------------------------------------------------------------------------------------------
def runSpicePassiveMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)
  
  # Limit number of threads
  # define semaphore 
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for passive
  thread_id = 0
  threadlist = list() 

  h_passive = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_passive.set_update()
 
  #------ get slopes/loads
  kind="passive"
  temp=mlc.template[kind]
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()

  index1_slopes_in=temp.index_1
  index2_unuse =temp.index_2
  if mls.template_index1_only:
    index1_slopes_in = [index1_slopes_in[i] for i in mls.template_index1_only if i < len(index1_slopes_in)]

  h_passive.template_kind  = kind
  h_passive.template       = temp
  
  if len(index1_slopes_in)<1:
    print(f"[Error] slope size(index_1) is 0 for template.")
    my_exit()
    
  if len(index2_unuse)>0:
    print(f"[Error] not support index_2 in  template.")
    my_exit()
    
  #------ energy
  for index1_slope in index1_slopes_in:
    thread = threading.Thread(target=runSpicePassiveSingle,
                              args=([poolg_sema, h_passive, spicef, index1_slope]),
                              name="%d" % thread_id)
      
    threadlist.append(thread)
    thread_id += 1

  for thread in threadlist:
    thread.start() 

  for thread in threadlist:
    thread.join() 

  #------ update max_trans_in
  # ISS-00135 reorg(U6): max_trans は set_max_trans で post-hoc 集約（撤去）
  #mlc.update_max_trans4in(port_name=h_passive.target_inport, new_value=max(index1_slopes_in))

  #--- generate lut table
  #h_passive.set_lut(value_name="eintl")  # ISS-00121: runExpectation 末尾で一括実行
  #h_passive.set_lut(value_name="ein")
  
  ###################################################################
  return [h_passive]


#--------------------------------------------------------------------------------------------------
def runSpicePassiveSingle(poolg_sema, targetHarness:Mcar, spicef:str, index1_slope_in:float):
  """ISS-00080 Step 4：Mtp 早期 instantiate + param 渡し型。"""
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- sim_c2d_max
  sim_c2d_max = max(h.mls.sim_c2d_max_per_unit * 0.1, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep
  slope          = index1_slope_in
  tslew_min_s    = h.mls.simulation_slew_min
  #-- ISS-00236(2026-08-16、 ダーマツ判断): passive も maxstep を tmax_low 固定。
  #   leak の AVG 区間（_t_in0 手前の 100*tslew_min）に 2 点以上入れるため。 power_tin /
  #   power_tout（energy2）と同じ扱い（passive は 1 回 sim なので分岐なし）。
  maxstep  = h.mls.tmax_low

  #-- param 早期 instantiate（passive: meas_energy=4、 tsim_end/time_energy は compute_timing 後に確定）
  param = Mtp(
     cap          =0.0
    ,clk_role     =h.clk_role
    ,clk_init     =h.clk_init
    ,meas_energy  =4
    ,time_energy  =[0, 0]     # compute_timing 後に [t_rel0, t_rel1 + 2ns] で確定
    ,meas_o_max_min=0
    ,tslew_min    =float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep(maxstep  * h.mls.time_mag, h.mls)
    ,tsim_end     =1e-6       # 暫定値、 compute_timing 後に eend+1ns で再設定
    ,tdelay_init  =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  =float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    ,tdelay_in    =float("{:.5g}".format(_tslew_from_template(index1_slope_in, h.mls) + sim_c2d_max * h.mls.time_mag))   # ISS-00087: setup/hold と同流儀 (tdelay_in = tslew_rel + sim_c2d_max)。 passive は rel = input pin で tslew_rel = tslew_in
    ,tslew_in     =_tslew_from_template(index1_slope_in, h.mls)
    ,tdelay_rel   =float("{:.5g}".format(h.mls.sim_d2c_max  * h.mls.time_mag))
    ,tslew_rel    =_tslew_from_template(index1_slope_in, h.mls)
    ,tpulse_rel   =1e-6       # 暫定値、 tsim_end と同期して再設定
    ,tsweep_clk   =0.0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()
  #-- ISS-00087: 計測 window = [t_rel0, t_rel1 + 2ns] / tsim_end = eend + 1ns
  #   compute_timing() で算出された絶対時刻に合わせて再設定し、 compute_timing() を 2 回目呼び直す
  estart = param.t_rel0
  eend   = param.t_rel1 + 2e-9
  tsim_end = eend + 1e-9
  param.time_energy = [estart, eend]
  param.tsim_end    = tsim_end
  param.tpulse_rel  = tsim_end
  param.compute_timing()

  with poolg_sema:
    spicefoe = _make_sim_path(f"{spicef}_i{index1_slope_in}_energy")

    rslt = genFileLogic_PassiveTrial1x(targetHarness=h, spicef=spicefoe, param=param)

    with h._lock:
      h.dict_list2["eintl"][index1_slope_in][0]=rslt["eintl"]
      h.dict_list2["cin"  ][index1_slope_in][0]=rslt["cin"]
      h.dict_list2["pleak"][index1_slope_in][0]=rslt["pleak"]
      # ISS-00135 reorg(U4/U5/U6)
      h.dict_list2["c_in"   ][index1_slope_in][0]=rslt["c_in" ]
      h.dict_list2["c_rel"  ][index1_slope_in][0]=rslt["c_rel"]
      h.dict_list2["c_clk"  ][index1_slope_in][0]=rslt["c_clk"]
      h.dict_list2["slew_rel"][index1_slope_in][0]=index1_slope_in   # passive: VREL=input slew


#--------------------------------------------------------------------------------------------------
def genFileLogic_PassiveTrial1x(targetHarness:Mcar, spicef:str, param:Mtp):
  """ISS-00080 Step 4：param は呼び出し側 (runSpicePassiveSingle) で early instantiate +
  estart/eend/tsim_end/tpulse_rel 設定 + compute_timing() 済。
  estart/eend は param.time_energy から取得。
  """
  h=targetHarness
  estart = param.time_energy[0]
  eend   = param.time_energy[1]

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)
                              
  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  #-- parse results
  res=dict()
  res_list=["q_rel_dyn","q_in_dyn","q_out_dyn","q_vdd_dyn","q_vss_dyn",
            "i_vdd_leak","i_vss_leak","i_vnw_leak","i_vpw_leak"]
  if h.mec.pin_oirc[3] != "":
    res_list += ["q_clk_dyn"]
  with open(spicelis,'r') as f:
    
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)
      
      # search measure
      for key in res_list:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))

  # chack if result is exist
  non_value_list=set(res_list)-set(res.keys())
  if non_value_list:
    for k in  non_value_list:
      h.mls.print_msg(f"Value res_{k} is not defined!!")
      h.mls.print_msg(f"Check simulation result in work directory. rslt={spicelis}")
    sys.exit()

  # calculate result
  energy_time = eend - estart
  
  ## Cin = Qin / V
  q_in_dyn  = res["q_in_dyn"]
  q_rel_dyn = res["q_rel_dyn"]
  q_clk_dyn = res["q_clk_dyn"] if h.mec.pin_oirc[3] != "" else 0.0

  c_in  = abs(float(q_in_dyn))/(h.mls.vdd_voltage)
  c_rel = abs(float(q_rel_dyn))/(h.mls.vdd_voltage)
  c_clk = abs(float(q_clk_dyn))/(h.mls.vdd_voltage)

  cin = c_clk if h.target_relport == "c0" else c_rel

  ## Pleak = max(supply, absorb) * Vdd
  i_vdd = -float(res["i_vdd_leak"])
  i_vss =  float(res["i_vss_leak"])
  i_vnw = -float(res["i_vnw_leak"])
  i_vpw =  float(res["i_vpw_leak"])
  p_supply = i_vdd * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vnw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
  p_absorb = i_vss * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vpw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
  pleak = max(p_supply, p_absorb)

  ## intl. energy: min-rail method
  q_vdd = abs(float(res["q_vdd_dyn"]))
  q_vss = abs(float(res["q_vss_dyn"]))
  q_min = min(q_vdd, q_vss)

  e_leak = pleak * energy_time

  eintl = q_min * h.mls.vdd_voltage - e_leak
  if eintl < 0.0:
    eintl = 0.0
  
  # result
  rslt={
    "pleak": pleak,
    "cin"  : cin,
    "c_in" : c_in, "c_rel": c_rel, "c_clk": c_clk,  # ISS-00135 reorg(U4/U5): c_* 個別保存
    "eintl": eintl
  }
  
  return (rslt)


#--------------------------------------------------------------------------------------------------
def runSpiceMinPulseMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)
  
  # Limit number of threads
  # define semaphore 
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- min_pulse
  thread_id = 0
  threadlist = list()

  h_min_pulse = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_min_pulse.set_update()
  
  #------ no slope
  kind="none"
  #temp=mlc.template[kind]
  
  #------ search delay(trans)
  thread = threading.Thread(target=runSpiceMinPulseSingle,
                            kwargs={"poolg_sema":poolg_sema,
                                    "targetHarness":h_min_pulse,
                                    "spicef":spicef},
                            name="%d" % thread_id)
      
  threadlist.append(thread)
  thread_id += 1

  for thread in threadlist:
    thread.start() 

  for thread in threadlist:
    thread.join() 

  #------ set min_pulse
  # ISS-00135 U7: min_pulse のパルス対象ピンは pin_tr[t](=pin_tr[0])。 旧 target_relport は reorg で廃止(空)。
  # ISS-00160: scalar 廃止。value=(lut 行リスト, template grid) を格納し、出力は timing() constraint テーブルで行う。
  mlc.set_min_pulse_width(port_name=h_min_pulse.mec.pin_tr[0], value=(h_min_pulse.lut["min_pulse"], h_min_pulse.template.grid), measure_type=h_min_pulse.measure_type, when=h_min_pulse.timing_when)
    
  ###################################################################
  return [h_min_pulse]

#--------------------------------------------------------------------------------------------------
def runSpiceMinPulseSingle(poolg_sema, targetHarness:Mcar, spicef:str):
  """ISS-00080 Step 4：Mtp 早期 instantiate + param 渡し型。
  MinPulse は secant ループで `param.tpulse_rel` を sweep（pulse 幅減少 → break 検出）。
  """
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- sim_c2d_max
  sim_c2d_max = max(h.mls.sim_c2d_max_per_unit * 0.1, h.mls.sim_c2d_min)
  sim_c2d_max = min(sim_c2d_max, h.mls.sim_c2d_max)

  #-- timestep
  tslew_min_s    = h.mls.simulation_slew_min
  maxstep  = h.mls.tmax_low             # ISS-00234(2026-08-15、 ダーマツ指示): 旧 5*tmax_high は上限超過。 tmax_low に統一

  #-- ISS-00160: パルス slew は mpw template の index_1 を汎用ループ（要素数は PDK 依存、gf180=3）。
  #   simulation_slew_for_pulse（スカラー固定）は廃止。cell の template_kgn に ["mpw","3x0","d000"] が必要。
  _mpw_temp = h.mlc.template.get("mpw") if (h.mlc is not None and hasattr(h.mlc, "template")) else None
  if _mpw_temp is None or len(_mpw_temp.index_1) < 1:
    print(f"[Error] min_pulse: mpw template not found. cell の template_kgn に ['mpw','3x0','d000'] を追加してください。")
    my_exit()
  h.template      = _mpw_temp
  h.template_kind = "mpw"
  _slews = list(_mpw_temp.index_1)

  #-- param 早期 instantiate（tslew は slew(index_1) ごとに更新、tpulse_rel/tpulse_clk/tsim_end は secant で更新）
  #   ISS-00133: パルス対象ピン pin_tr[0] で能動側(delay)を切替（c*→clk 能動 / async→rel 能動）。
  _is_clk = (h.mec.pin_tr[0] if h.mec.pin_tr else "").startswith("c")
  _d2c    = float("{:.5g}".format(h.mls.sim_d2c_max * h.mls.time_mag))
  _tslew0 = _tslew_from_template(_slews[0], h.mls)
  param = Mtp(
    cap           = 0.0
    ,clk_role     =h.clk_role
    ,clk_init     =h.clk_init
    ,meas_energy  =0
    ,time_energy  =[0,0]
    ,meas_o_max_min=0
    ,tslew_min    = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep(maxstep  * h.mls.time_mag, h.mls)
    ,tsim_end     =1.0E-6
    ,tdelay_init  =float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))   # min_pulse には delay 系 measure_type は来ないため固定
    ,tpulse_init  =float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    ,tdelay_in    =float("{:.5g}".format(sim_c2d_max         * h.mls.time_mag))
    ,tslew_in     =_tslew0
    ,tdelay_rel   = 1.0E-9 if _is_clk else _d2c
    ,tslew_rel    =_tslew0
    ,tpulse_rel   =0.0
    ,tdelay_clk   = _d2c if _is_clk else 1.0E-9
    ,tslew_clk    =_tslew0
    ,tpulse_clk   =0.0
    ,tsweep_clk   =0.0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)

  with poolg_sema:
    #-- ISS-00160: index_1(slew) ごとに探索し dict_list2["min_pulse"][slew][0] に格納（1D）
    for si, _slew_idx in enumerate(_slews):
      tslew = _tslew_from_template(_slew_idx, h.mls)
      param.tslew_in  = tslew
      param.tslew_rel = tslew
      param.tslew_clk = tslew
      param.compute_timing()

      seg_start  = h.mls.sim_pulse_max * h.mls.time_mag
      seg_end    = 0.0
      tstep_min  = h.mls.sim_segment_timestep_min * h.mls.time_mag
      ratio      = h.mls.sim_segment_timestep_ratio
      #-- ISS-00218(B): min_pulse 専用の閾値。 従来は sim_time_const_threshold を const と
      #   共用していたが、 const 側に比例項を入れたため分離した（既定値は従来と同じ 0.1）。
      threshold  = h.mls.sim_time_pulse_threshold * h.mls.time_mag

      tsweep_pass=seg_start
      pulse_pass =seg_start
      prop_min   =1.0
      trans_min  =1.0
      tsim_end_dyn=1.0E-6

      #-- ISS-00219: maxstep 確定フェーズ（掃引位置を seg_start に固定したまま反復）。
      #   const と同型。 掃引位置と maxstep を同時に動かすと trans_out の変化がどちらに
      #   由来するか分離できないため、 位置を固定して maxstep だけを収束させてから探索する。
      _pts_per_trans = getattr(h.mls, "simulation_points_per_transition", 0.0)
      if _pts_per_trans > 0.0:
        _pt0 = h.mec.pin_tr[0] if h.mec.pin_tr else ""
        for _it in range(4):
          _sfp = _make_sim_path(f"{spicef}_sl{si}_p{_it}")
          param.tpulse_clk = seg_start if _pt0.startswith("c") else 1.0e-6
          param.tpulse_rel = 1.0e-9    if _pt0.startswith("c") else seg_start
          param.tsim_end   = tsim_end_dyn
          param.compute_timing()
          _rp = genFileLogic_MinPulse1x(targetHarness=h, spicef=_sfp, param=param)
          _tr = _rp.get("trans", 0.0)
          if not (0.0 < _tr < 1.0e-6): break     # 未取得 or sentinel
          _lim = _tr / _pts_per_trans
          if _lim >= param.maxstep * 0.8: break  # 改善 20% 未満で収束
          param.maxstep = _fix_maxstep(min(_lim, param.maxstep), h.mls)

      #-- ISS-00369（2027-01-01）: 1 点の sim と判定。 線形・二分の両方から呼ぶ。
      #   判定は従来どおり、 それまでの sim 全部の prop / trans の最小値から threshold を超えて悪くなったら fail。
      #   tsim_end_dyn は最初の sim（pass 側の端 seg_start）でのみ確定（ISS-00101）。
      _pt = h.mec.pin_tr[0] if h.mec.pin_tr else ""
      def _run_point(tsweep, tag, first):
        nonlocal prop_min, trans_min, tsim_end_dyn
        spicefo  = _make_sim_path(f"{spicef}_sl{si}_{tag}")
        #-- ISS-00080 / ISS-00133: param 更新。 min_pulse の sweep は pin_tr[0] で振り分け
        param.tpulse_clk = tsweep if _pt.startswith("c") else 1.0e-6
        param.tpulse_rel = 1.0e-9 if _pt.startswith("c") else tsweep
        param.tsim_end   = tsim_end_dyn
        param.compute_timing()

        rslt=genFileLogic_MinPulse1x(targetHarness=h, spicef=spicefo, param=param)

        prop_last =abs(rslt["prop"])
        prop_min  =min(prop_min, prop_last)
        trans_last=abs(rslt["trans"])
        trans_min =min(trans_min, trans_last)

        # ISS-00133: prop(CLK→Q delay) と trans(出力 slew) のどちらか劣化で境界とする
        if (prop_last > prop_min + threshold) or (trans_last > trans_min + threshold):
          return (False, None)

        #-- ISS-00101: tsim_end_dyn は 1 sim 目（s100）でのみ確定、 以降は固定（measure 失敗時 chg_out=1 汚染で 1s hang 対策）。
        if first:
          tsim_end_dyn=rslt["chg_out"] + 10e-9
        return (True, rslt["pulse"])

      if h.mls.sim_const_search == "bisect":
        #-- ISS-00369（2027-01-01 ダーマツ判断）: 二分。 pass 側の端 = seg_start（sim_pulse_max）、
        #   fail 側の端 = 0（平らな部分 0）。 0 が pass ならそれが答え（線形も 0 を候補に入れている）。
        #   pass 側の端が fail なら SearchError でエラー終了。 maxstep は上で決めた値のまま動かさない。
        def _probe(t, seq, n):
          return _run_point(t, f"b{n:03d}", n == 0)
        try:
          tsweep_pass, pulse_pass, _n = bisect_boundary(seg_start, 0.0, tstep_min, _probe,
                                                        h.mls.sim_segment_timestep_start * h.mls.time_mag,
                                                        ratio, fail_end_pass_ok=True)
        except SearchError as e:
          print(f"{e} : {spicef}_sl{si}")
          my_exit()
        print(f"  [INFO] const_search bisect {spicef}_sl{si} sims={_n} t_pass={tsweep_pass:.6e}")
      else:
        tstep = h.mls.sim_segment_timestep_start * h.mls.time_mag
        cnt=0
        while tstep> tstep_min:
          cnt=cnt+1

          tsweep_list=np.arange(seg_start, seg_end, -1.0*tstep)
          tsweep_list=np.append(tsweep_list, 0.0)

          for id,tsweep in enumerate(tsweep_list):
            ok, pulse = _run_point(tsweep, f"s{cnt*100+id}", cnt == 1 and id == 0)
            if not ok:
              break;
            tsweep_pass=tsweep
            pulse_pass =pulse

          tstep    =tstep*ratio
          seg_start = tsweep_pass + 2*tstep

      with h._lock:
        h.dict_list2["min_pulse"][_slew_idx][0] = pulse_pass

  #-- ISS-00160: 汎用 set_lut で 1D テーブル(index_1+values)化 → h.lut["min_pulse"]
  h.set_lut("min_pulse")


#--------------------------------------------------------------------------------------------------
def genFileLogic_MinPulse1x(targetHarness:Mcar, spicef:str, param:Mtp) -> dict:
  """ISS-00080 Step 4：param は呼び出し側 (runSpiceMinPulseSingle) で early instantiate +
  tpulse_rel/tsim_end 更新 + compute_timing() 済。
  pulse 結果 = param.tslew_in + param.tpulse_rel（tslew = 5*tslew_min、 tpulse_rel = sweep 値）。
  """
  h=targetHarness

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)

  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  # ISS-00133: min_pulse の対象 delay は pin_tr[0] で切替（setup/Const1x と同じ考え方）。
  #   CLK パルス(c*)→prop_clk_out(CLK→OUT)、 async/data(r*/s*/i*)→prop_rel_out(REL→OUT)。
  #   jp2 が出す MEASURE 名（CLK パルスでは prop_clk_out）と一致させる。
  _is_clk   = (h.mec.pin_tr[0] if h.mec.pin_tr else "").startswith("c")
  _prop_key = "prop_clk_out" if _is_clk else "prop_rel_out"
  _pw_key   = "pulse_width_clk" if _is_clk else "pulse_width_rel"

  # read results(set default value)
  res={"chg_out":1, _prop_key:1, "trans_out":1, _pw_key:1}

  with open(spicelis,'r') as f:

    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)

      # search measure
      for key in ["chg_out", _prop_key, "trans_out", _pw_key]:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))
          
  # check spice finish successfully

  
  # min_pulse result（pulse 幅 = slew + 計測対象パルス幅。 CLK パルスは tpulse_clk を採用）
  rslt={
    "chg_out" :float(res["chg_out"]),
    "prop"    :float(res[_prop_key]),
    "trans"   :float(res["trans_out"]),
    "pulse"   :float(res[_pw_key])}   # ISS-00133: 実測 pulse_width(0.5VDD) を保存

  return (rslt)

#--------------------------------------------------------------------------------------------------
def runSpiceLeakageMultiThread(num:int, mls:Mls, mlc:Mlc, mec:Mec)  -> list[Mcar]:

  ## spice file name (ISS-00079: sim ごとに dir 分離、 第 1,2 層は _build_spicef_base で作成)
  spicef = _build_spicef_base(mls, mlc, mec, num)
  
  # Limit number of threads
  # define semaphore 
  poolg_sema = threading.BoundedSemaphore(mls.num_thread)
  print("Num threads for simulation:"+str(mls.num_thread))

  ###################################################################
  #-- for leakage
  thread_id = 0
  threadlist = list()

  h_leakage = Mcar(mls=mls, mlc=mlc, mec=mec)
  h_leakage.set_update()

  #------ get slopes/loads
  kind="leakage"

  temp=mlc.template[kind]
  if not temp:
    print(f"[Error] not defined template={kind} in cell_xx.jsonc .")
    my_exit()
  
  index1 =temp.index_1
  index2 =temp.index_2
  
  h_leakage.template_kind  = kind
  h_leakage.template       = temp
    
  if len(index2)>0:
    print(f"[Error] index1 size is over 0 for template.")
    my_exit()
      
  if len(index1)>0:
    print(f"[Error] index2 size is over 0 for template.")
    my_exit()
      
  #------ energy
  thread = threading.Thread(target=runSpiceLeakageSingle,
                            kwargs={"poolg_sema"   :poolg_sema,
                                    "targetHarness":h_leakage,
                                    "spicef"       :spicef},
                            name="%d" % thread_id)
  threadlist.append(thread)
  thread_id += 1
  
  for thread in threadlist:
    thread.start() 
  
  for thread in threadlist:
    thread.join() 
  
  #----
  return [h_leakage]

#--------------------------------------------------------------------------------------------------
def runSpiceLeakageSingle(poolg_sema, targetHarness:Mcar, spicef:str):
  """ISS-00080 Step 4 + ISS-00087: delaySingle ベースで refactor。
  leakage は全 signal stable（init pulse 後）で I(VDD) を AVG 計測（meas_energy=3）。
  計測 window = [t_in0, t_in1] / tsim_end = t_rel3。 D/rel は arc_oirc 全 "s" で transition なし。
  """
  h=targetHarness
  arc_oirc = h.mec.arc_oirc

  #-- timestep（leakage は slope/load 依存なし、 短 TSTEP で AVG window 内のサンプル数を確保）
  tslew_min_s    = h.mls.simulation_slew_min
  maxstep  = h.mls.tmax_low             # 旧 20 * _min と等価

  #-- is_dtp: FF でない (= not isflop) → 短い init で OK
  is_dtp = (not h.mlc.isflop)

  param = Mtp(
     cap          = 0.0
    ,clk_role     = h.clk_role
    ,clk_init     = h.clk_init
    ,pullres_role = "nouse"
    ,meas_energy  = 3
    ,time_energy  = [0, 0]    # compute_timing 後に [t_in0, t_in1] で確定
    ,meas_o_max_min=0
    ,tslew_min    = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsw_ramp     = float("{:.5g}".format(h.mls.sw_ramp_time * h.mls.time_mag))
    ,maxstep = _fix_maxstep(maxstep  * h.mls.time_mag, h.mls)
    ,tsim_end     = 1e-6      # 暫定値、 compute_timing 後に t_rel3 で再設定
    ,tdelay_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_d2c_max   * h.mls.time_mag))
    ,tpulse_init  = 1e-9 if is_dtp else float("{:.5g}".format(h.mls.sim_pulse_max * h.mls.time_mag))
    ,tdelay_in    = 1e-9 if is_dtp else 10e-9  # ISS-00087: 非 FF は 1ns、 FF は settling 確保 10ns（orig との 10〜30 倍乖離は別途調査）
    ,tslew_in     = float("{:.5g}".format(h.mls.leakage_stable_time * h.mls.time_mag))  # ISS-00166/00167: 状態確立 tran を leakage_stable_time(ns)まで延長し内部ノードを静定させる（旧 ISS-00087: 1ns 固定）
    ,tdelay_rel   = 1e-9      # leakage: rel transition なし、 短い 1 ns
    ,tslew_rel    = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tpulse_rel   = float("{:.5g}".format(tslew_min_s * h.mls.time_mag))
    ,tsweep_clk   = 0.0
  )
  param.set_common_value(harness=h, arc_oirc=arc_oirc)
  param.compute_timing()
  #-- ISS-00087: 計測 window = [t_in0, t_in1] / tsim_end = t_rel3。 compute_timing で算出された
  #   絶対時刻に合わせて Mtp を再設定し、 compute_timing() を **2 回目**呼び直して t_clk6/7 を再計算
  param.time_energy = [param.t_in0, param.t_in1]
  param.tsim_end    = param.t_rel3
  param.compute_timing()

  #-- ISS-00166: leakage は DC op で計測（tran は状態確立のみ）。 op が双安定の保持ノードを
  #   メタステーブル（貫通）に落とすのを防ぐため、 tran 終端の全内部ノード電圧を meas find で
  #   取得→alterparam で nodeset に書き戻し→reset→op する（B 案）。 内部ノード名は netlist から
  #   自動列挙、 論理値は tran が測るので、 セル依存の nodeset 表は不要。
  #   meas find の時刻は tsim_end 丁度だと最終点の浮動小数ずれで out-of-interval になるため僅か手前。
  #-- ISS-00166/00167: leakage op は全状態で B案（tran で状態確立→内部ノード電圧を nodeset に
  #   書き戻し→op）。 set/reset active の競合状態（例 latch の nMOS パス劣化 H≈VDD-Vth）も、
  #   tslew_in=leakage_stable_time まで tran を延ばして内部ノードを静定させれば nodeset が安定し、
  #   op が正しい安定解に収束する（過渡途中を拾うと metastable=貫通）。 内部ノード名は netlist 自動列挙。
  param.internal_nodes = h.mlc.get_internal_nodes()
  param.leak_meas_at   = param.tsim_end - param.maxstep

  with poolg_sema:
    spicefoe1 = _make_sim_path(f"{spicef}_leakage")

    rslt = genFileLogic_LeakageTrial1x(targetHarness=h, spicef=spicefoe1, param=param)

    print(f'  [INFO] pleak2={rslt["pleak"]}')

    with h._lock:
      #-- ISS-00165: 計測値に leakage_offset（嵩上げ値）を**加算**する（**全セル対象**）。
      #   offset は表示単位（leakage_power_unit）なので leakage_power_mag で raw へ換算して足す。
      #
      #   【なぜ clamp でなく加算か（2026-07-24 実測で確定）】
      #     orig - charao(計測値) は inv_1〜inv_20（駆動 1x〜20x）の全域で 4.90〜5.00e-05 の
      #     ほぼ一定値（比は 2.96→1.10 と大きく変動）＝orig は全セルに一律定数を加算している。
      #     この成分は sim では再現不可：(1) i_vnw は 1e-20 レベルの数値ノイズで well 接合が
      #     実質モデル化されていない、(2) fill セルは空 subckt（Tr ゼロ）で全端子電流 0 なのに
      #     orig は 5e-05 を持つ、(3) fill_1(area 2.2) と fill_64(area 140) で orig 値がほぼ不変
      #     ＝面積依存でなく規約定数。よって測定端子を増やしても取得できず、加算するしかない。
      #
      #   ここで加算することで、 leakage_power() の個別 value（myExportLib）と
      #   cell_leakage_power（set_max_pleak の max）が同一基準になり、 両者の逆転が起きない。
      #   なお measure なしのセル（物理セル＝expect[]）は本関数を通らないため、
      #   その分は myLogicCell.set_max_pleak の初期値側が担当する。
      h.pleak = rslt["pleak"] + h.mls.leakage_offset * h.mls.leakage_power_mag


#--------------------------------------------------------------------------------------------------
def genFileLogic_LeakageTrial1x(targetHarness:Mcar, spicef:str, param:Mtp):
  """ISS-00080 Step 4：param は呼び出し側 (runSpiceLeakageSingle) で early instantiate +
  compute_timing() 済を期待。
  """
  h=targetHarness

  #-- generate testbench
  rendered = tb_template.render(param=param)
  with open(spicef, 'w') as f:
    f.write(rendered)
  param.write_pinmap_if_enabled(os.path.dirname(spicef))   # ISS-00078: sidecar .pinmap.json
  #-- ISS-00226: sim 1 本ごとの高頻度ログ。 supress_sim_msg="true" で抑制できる。
  h.mls.print_msg_sim(f"  [INFO] generate tb={spicef}")
  _check_dbg_sp(spicef, h.mls)   # ISS-00118 debug: stop after N sp

  #-- execute spice
  spicelis=h.mls.exec_spice(spicef=spicef)
                              
  #-- read result
  # read .mt0 for Xyce
  if(re.search("Xyce", h.mls.simulator)):
    spicelis = spicelis[:-3]+"mt0" 

  #-- parse results
  res_list=["i_vdd_leak", "i_vss_leak", "i_vnw_leak", "i_vpw_leak", "i_vddio_leak", "i_rel_leak"]
  res=dict()
    
  with open(spicelis,'r') as f:
    for inline in f:
      if(re.search("hspice", h.mls.simulator)):
        inline = re.sub(r'\=',' ',inline)
      
      # search measure
      for key in res_list:
        if((re.search(key, inline, re.IGNORECASE))and not (re.search("failed",inline)) and not (re.search("Error",inline))):
          sparray = re.split(" +", inline) # separate words with spaces (use re.split)
          res[key]= "{:e}".format(float(sparray[2].strip()))

  # check if measure is exist or not
  non_value_list=set(res_list)-set(res.keys())
  if non_value_list:
    for k in  non_value_list:
      h.mls.print_msg(f"Value res_{k} is not defined!!")
      h.mls.print_msg(f"Check simulation result in work directory. rslt={spicelis}")
    sys.exit()


  # calculate result
  rslt=dict()
  
  ## Pleak = max(supply, absorb) * Vdd
  i_vdd = -float(res["i_vdd_leak"])
  i_vss =  float(res["i_vss_leak"])
  i_vnw = -float(res["i_vnw_leak"])
  i_vpw =  float(res["i_vpw_leak"])
  p_supply = i_vdd * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vnw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
  p_absorb = i_vss * (h.mls.vdd_voltage - h.mls.vss_voltage) + i_vpw * (h.mls.nwell_voltage - h.mls.pwell_voltage)
  #-- ISS-00167: pleak は min(p_supply, p_absorb) を採用。 入力ピン経由の駆動電流（例 latch の
  #   pass gate 経由で D が内部ノードを VDD/VSS へ引く貫通）は VDD 側か VSS 側の片方にしか出ない
  #   ため、 その状態では p_supply≠p_absorb と不均衡になる。 真の電源間リークは両側に均等に出る
  #   （clean 状態は p_supply==p_absorb）ので min を取れば片側の入力駆動貫通を除去でき、リークは保存。
  #   latrsnq 実測：VDD 側貫通(num86 系)も VSS 側貫通(num95/99)も min で正常値へ。 旧 max は逆に貫通側を拾う。
  #-- ISS-00170: min の前に p_supply/p_absorb を 0.0 でクランプする（ダーマツ判断 2026-07-27）。
  #   負値＝その電源枝が「供給／吸収」ではなく **入力ピン駆動電流の帰り道** になっている状態で、
  #   リーク成分ではない（電源間経路を持たない antenna＝ダイオード 2 個のみのセルで顕在化。
  #   min が負側を採り leakage_power が負＝Liberty 不正になっていた）。 供給／吸収の電力は
  #   物理的に負にならないため 0 とみなす。 両側とも正の通常セルには影響しない。
  p_supply = max(0.0, p_supply)
  p_absorb = max(0.0, p_absorb)
  pleak = min(p_supply, p_absorb)

  #if h.target_relport_val == "0":
  #if (i_rel_leak > 0.0) and (pleak > i_rel_leak):
  #  pleak = pleak - i_rel_leak

  #
  #print(f"i_vdd_leak={i_vdd_leak}, i_rel_leak={i_rel_leak}, pleak={pleak}")
  rslt["pleak"]=pleak

  #
  return (rslt)
