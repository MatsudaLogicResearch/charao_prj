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
# Originally named: myExport.py in OriginalProject
###############################################################################
import argparse, re, os, shutil, subprocess, sys, inspect
from itertools import groupby
import datetime, locale, time
from pathlib import Path

from .myFunc import my_exit, f2s_ceil
from .myLibrarySetting       import MyLibrarySetting        as Mls 
from .myLogicCell            import MyLogicCell             as Mlc
from .myConditionsAndResults import MyConditionsAndResults  as Mcar
#from myExpectCell          import MyExpectCell
#from .myExpectCell          import logic_dict              
#from .myExpectCell          import code_primitive

#=============================================================================
# when / default（docs/SPEC_when_default.md、2026-12-16 確定）
#   when 付きの group があれば、when 無しの default を 1 つ自動で出す。
#   default の各表は「全条件の点ごとの max」。印字済みの LUT 文字列を数値として比べ、
#   各点で最大の条件の値（文字列）をそのまま採るので、default の各点は必ずどれかの
#   when の値と一致する（SPEC §6 の 2）。
#=============================================================================
_LUT_ROW_SEP = ",\\\n          "

def _need_default(whens) -> bool:
  """when 付きがあり、かつ when 無しの block がまだ無いとき True"""
  ws = set(whens)
  return any(w != "" for w in ws) and ("" not in ws)

def _has_when_default(h_list) -> bool:
  """ISS-00340: tmg_when_default（when として書かず default にだけ使う状態）の行があれば True。
  ただし when 無しの行（条件無しの block）が既にあれば default は重複するので False"""
  hs = list(h_list)
  return any(h.mec.tmg_when_default for h in hs) and not any(h.timing_when == "" for h in hs)

def _lut_max(luts:list) -> list:
  """同じ index を持つ LUT（set_lut が作る行リスト）の点ごとの max を同じ書式で返す"""
  luts = [l for l in luts if l]
  if not luts:
    return []
  def _split(lut):
    head = []
    for i, ln in enumerate(lut):
      if ln.startswith("values"):
        return head, ln, "\n".join(lut[i+1:])
      head.append(ln)
    print(f"[ERROR] _lut_max: values 行が無い LUT: {lut}")
    my_exit()
  head0, vline0, _ = _split(luts[0])
  tables = []
  for lut in luts:
    head, vline, body = _split(lut)
    if head != head0:
      print(f"[ERROR] _lut_max: index が条件間で違う（default を作れない）: {head0} / {head}")
      my_exit()
    rows = [[t.strip() for t in r.split(",")] for r in re.findall(r'"([^"]*)"', body)]
    tables.append(rows)
  shape = [len(r) for r in tables[0]]
  for t in tables[1:]:
    if [len(r) for r in t] != shape:
      print(f"[ERROR] _lut_max: 表の大きさが条件間で違う: {shape} / {[len(r) for r in t]}")
      my_exit()
  out_rows = []
  for i, n in enumerate(shape):
    row = []
    for j in range(n):
      row.append(max((t[i][j] for t in tables), key=lambda x: float(x)))
    out_rows.append('"' + ", ".join(row) + '"')
  return head0 + [vline0, _LUT_ROW_SEP.join(out_rows) + ");"]

def _power_level_line(targetCell, port, quote=True):
  voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
  return f'        power_level : "{voltage}";' if quote else f'      power_level : {voltage};'

def _emit_table(outlines, name, tmpl, lut):
  outlines.append(f'        {name} ({tmpl}) {{')
  for ln in lut:
    outlines.append(f'          {ln}')
  outlines.append(f'        }}')

def _check_edges(group_list, dir_key, what):
  """ISS-00346: when 間で edge 構成（cell_rise / cell_fall 等）が違えば error で止める。
  when が成り立つと STA は default セット全体を無効化するので、片 edge だけの when があると
  もう片方の edge のパスが消える（OpenSTA 3.1.0 で実測）。timing の default を作る直前に呼ぶ。"""
  edges = {}
  for h in group_list:
    edges.setdefault(h.timing_when, set()).add(h.direction_in_lib[dir_key])
  if len(set(frozenset(e) for e in edges.values())) > 1:
    print(f"[ERROR] ISS-00346: when 間で edge 構成が違う（default を作れない）: {what}")
    for w, e in sorted(edges.items()):
      print(f"[ERROR]   when=\"{w}\" : {sorted(e)}")
    my_exit()

def exportFiles(targetCell:Mls, harnessList:list[Mcar]):

  ## remove unuse harness
  harnessList_new=[h for h in harnessList if h.measure_type != "no_type"]
  
  ## refer to  harness
  #targetLib = harnessList_new[0].mls
  #targetCell= harnessList_new[0].mlc
  targetLib = targetCell.mls
  
  ## initialize lib
  if(targetLib.isexport == 0):
    initLib(targetLib)
    exportLib(targetLib)
  
  ## export comb. logic
  if((targetLib.isexport == 1) and (targetCell.isexport == 0)):
    exportHarness(targetCell=targetCell, harnessList=harnessList_new)
    exportVerilog(targetLib, targetCell)

    if len(harnessList_new)>0:
      compressFiles(targetLib, targetCell)
    
## initialize export lib and verilog 
def initLib(targetLib:Mls):
  
  ## initilize dotlib file
  outlines = []

  #with open(targetLib.tmp_file, 'w') as f:
  out_file = Path(targetLib.dotlib_name)
  out_file.parent.mkdir(parents=True, exist_ok=True)
  
  with open(targetLib.dotlib_name, 'w') as f:
    f.writelines(outlines)
  
  ## initilize verilog file 
  outlines = []
  outlines.append(f'// Verilog model :{targetLib.lib_name}')
  outlines.append(f'// Build Date    :{targetLib.build_date}')
  outlines.append(f'// Build Stamp   :{targetLib.build_stamp}')
  outlines.append(f'`default_nettype wire')
  outlines.append(f'`timescale 1ns/1ps')
  outlines.append(f'')
  #--- (ISS-00172) primitive は本体 .v に埋め込まず、 別ファイル(primitives_name)へ出力する

  out_file = Path(targetLib.verilog_name)
  out_file.parent.mkdir(parents=True, exist_ok=True)
  with open(targetLib.verilog_name, 'w') as f:
    s = "\n".join(outlines) + "\n"
    f.write(s)
    #f.writelines(outlines)

  ## initilize primitives file (ISS-00172)
  ##   <target>/primitives.v をそのまま出力する(std のみ、 無ければ出力しない)
  if (targetLib.cell_group == "std") and targetLib.code_primitive:
    out_file = Path(targetLib.primitives_name)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with open(targetLib.primitives_name, 'w') as f:
      f.write(targetLib.code_primitive)


## export library definition to .lib
def exportLib(targetLib:Mls):

  ### get current time
  #locale.setlocale(locale.LC_TIME, 'en_US.UTF-8')
  #now = datetime.datetime.now()
  #tz = time.tzname[0]
  #now_str = now.strftime(f"%a %b %e %H:%M:%S {tz} %Y")  
  #targetLib.date = now_str;  #-- use in myExportDoc
  
  outlines = []
  ## general settings
  outlines.append(f'/* dotlib file generated by charao; */')
  outlines.append(f'library ({targetLib.lib_name}){{')
  
  outlines.append(f'  delay_model : "{targetLib.delay_model}";')
  outlines.append(f'  date        : "{targetLib.build_date}";')
  outlines.append(f'  revision    : "{targetLib.build_stamp}";')

  outlines.append(f'  capacitive_load_unit (1,{targetLib.capacitance_unit});')
  outlines.append(f'  current_unit : "1{targetLib.current_unit}";')
  outlines.append(f'  leakage_power_unit : "1{targetLib.leakage_power_unit}";')
  outlines.append(f'  energy_unit : "1{targetLib.energy_unit}";')
  outlines.append(f'  pulling_resistance_unit : "1{targetLib.resistance_unit}";')
  outlines.append(f'  time_unit : "1{targetLib.time_unit}";')
  outlines.append(f'  voltage_unit : "1{targetLib.voltage_unit}";')

  outlines.append(f'  voltage_map ("{targetLib.vdd_name}", {targetLib.vdd_voltage});')
  outlines.append(f'  voltage_map ("{targetLib.vss_name}", {targetLib.vss_voltage});')
  if targetLib.nwell_name:
    outlines.append(f'  voltage_map ("{targetLib.nwell_name}", {targetLib.nwell_voltage});')
  if targetLib.pwell_name:
    outlines.append(f'  voltage_map ("{targetLib.pwell_name}", {targetLib.pwell_voltage});')
  #outlines.append(f'  voltage_map (GND , {targetLib.vss_voltage});')
  
  outlines.append(f'  default_cell_leakage_power : 0;')
  outlines.append(f'  default_fanout_load : 1;')
  outlines.append(f'  default_max_transition : 1000;')
  outlines.append(f'  default_input_pin_cap : 0;')
  outlines.append(f'  default_inout_pin_cap : 0;')
  outlines.append(f'  default_leakage_power_density : 0;')
  outlines.append(f'  default_max_fanout : 100;')
  outlines.append(f'  default_output_pin_cap : 0;')
  
  outlines.append(f'  in_place_swap_mode : match_footprint;')

  ## power rails
  if targetLib.vdd2_name:
    outlines.append(f'  power_supply(){{')
    outlines.append(f'    power_rail (CORE_VOLTAGE, {targetLib.vdd_voltage});')
    outlines.append(f'    power_rail (CORE2_VOLTAGE, {targetLib.vdd_voltage});')
    outlines.append(f'    default_power_rail: CORE_VOLTAGE;')
    outlines.append(f'  }}')
  elif  targetLib.vddio_name:
    outlines.append(f'  power_supply(){{')
    outlines.append(f'    power_rail (CORE_VOLTAGE, {targetLib.vdd_voltage});')
    outlines.append(f'    power_rail (IO_VOLTAGE, {targetLib.vddio_voltage});')
    outlines.append(f'    default_power_rail: IO_VOLTAGE;')
    outlines.append(f'  }}')

    
  if targetLib.cell_group == "std":
    outlines.append(f'  nom_process : 1;')
    outlines.append(f'  nom_temperature : "{targetLib.temperature}";')
    outlines.append(f'  nom_voltage : "{targetLib.vdd_voltage}";')
    
    outlines.append(f'  operating_conditions ({targetLib.operating_condition}) {{')
    outlines.append(f'    process : 1;')
    outlines.append(f'    temperature : {targetLib.temperature};')
    outlines.append(f'    voltage : {targetLib.vdd_voltage};')
    
    if targetLib.vdd2_name:
      outlines.append(f'    power_rail : CORE_VOLTAGE, {targetLib.vdd_voltage};')
      
    outlines.append(f'  }}')
    outlines.append(f'  default_operating_conditions : {targetLib.operating_condition};')
    
  else:
    outlines.append(f'  nom_process : 1;')
    outlines.append(f'  nom_temperature : {targetLib.temperature};')
    
    vddio_voltage= targetLib.vddio_voltage if targetLib.vddio_name else targetLib.vdd_voltage
    outlines.append(f'  nom_voltage : {vddio_voltage};')
  
    outlines.append(f'  operating_conditions ({targetLib.operating_condition}) {{')
    outlines.append(f'    process : 1;')
    outlines.append(f'    temperature : {targetLib.temperature};')
    outlines.append(f'    voltage : {vddio_voltage};')
    
    if targetLib.vddio_name:
      outlines.append(f'    power_rail : CORE_VOLTAGE, {targetLib.vdd_voltage};')
      outlines.append(f'    power_rail : IO_VOLTAGE, {targetLib.vddio_voltage};')
    
    outlines.append(f'  }}')
    outlines.append(f'  default_operating_conditions : {targetLib.operating_condition};')

  ## cell_arae
  if targetLib.cell_group == "io":
    outlines.append(f'  define_cell_area(pad_drivers,pad_driver_sites);')
    outlines.append(f'  define_cell_area(bond_pads,pad_slots);')
  
  ## input voltage
  for k,v in targetLib.input_voltages.items():
    outlines.append(f'  input_voltage({k}) {{')
    for kk,vv in v.items():
      outlines.append(f'      {kk} : {vv} ;')
    outlines.append(f'  }}')
    
  ## output voltage
  for k,v in targetLib.output_voltages.items():
    outlines.append(f'  output_voltage({k}) {{')
    for kk,vv in v.items():
      outlines.append(f'      {kk} : {vv} ;')
    outlines.append(f'  }}')
    
  #
  outlines.append(f'  input_threshold_pct_fall : {targetLib.logic_high_to_low_threshold*100};')
  outlines.append(f'  input_threshold_pct_rise : {targetLib.logic_low_to_high_threshold*100};')
  outlines.append(f'  output_threshold_pct_fall : {targetLib.logic_high_to_low_threshold*100};')
  outlines.append(f'  output_threshold_pct_rise : {targetLib.logic_low_to_high_threshold*100};')

  outlines.append(f'  slew_derate_from_library : {targetLib.slew_derate_from_library};')
  
  outlines.append(f'  slew_lower_threshold_pct_fall : {targetLib.logic_threshold_low*100};')
  outlines.append(f'  slew_lower_threshold_pct_rise : {targetLib.logic_threshold_low*100};')
  outlines.append(f'  slew_upper_threshold_pct_fall : {targetLib.logic_threshold_high*100};')
  outlines.append(f'  slew_upper_threshold_pct_rise : {targetLib.logic_threshold_high*100};')

  
  ## definition of LUT template
  outlines.extend(targetLib.template_lines["mpw"])
  outlines.extend(targetLib.template_lines["const"])
  outlines.extend(targetLib.template_lines["passive"])
  outlines.extend(targetLib.template_lines["delay"])
  ## ISS-00329(2026-09-13): `delay_disable` の定義出力が漏れていた。three_state_disable の
  ##   cell_rise / cell_fall / rise_transition / fall_transition が
  ##   `(delay_disable_template_10x0)` を参照するのに `lu_table_template` の定義が .lib に出ず、
  ##   **未定義 template 参照＝Liberty 文法違反**になっていた
  ##   （gf180 で bufz_* / invz_* の 14 セル x 4 テーブル = 56 箇所。2026-09-11 のフルグリッドで検出）。
  ##   kind="delay_disable" は myLibrarySetting.py の template_lines 初期値（267 行）・
  ##   var_1_dict / var_2_dict（455 / 473 行）・生成側の `if kind in [...]`（530 行）には
  ##   すべて揃っており、**ここの extend だけが欠けていた**。
  ##   ⚠ 新しい kind を足すときは「dict 初期値 / var_*_dict / 生成側の kind リスト / **ここの extend**」
  ##     の 4 箇所すべてに入れること。1 箇所でも漏れると無警告で不正な .lib が出る。
  outlines.extend(targetLib.template_lines["delay_disable"])
  outlines.extend(targetLib.template_lines["delay_c2c"])
  outlines.extend(targetLib.template_lines["delay_c2i"])
  outlines.extend(targetLib.template_lines["delay_i2c"])
  outlines.extend(targetLib.template_lines["delay_i2i"])
  outlines.extend(targetLib.template_lines["power_tout"])
  outlines.extend(targetLib.template_lines["power_tin"])
  outlines.extend(targetLib.template_lines["power_c2c"])
  outlines.extend(targetLib.template_lines["power_c2i"])
  outlines.extend(targetLib.template_lines["power_i2c"])
  outlines.extend(targetLib.template_lines["power_i2i"])

  ## voltage
  #outlines.append(f'  input_voltage (default_{targetLib.vdd_name}_{targetLib.vss_name}_input) {{')
  #outlines.append(f'    vil : {targetLib.vss_voltage};')
  #outlines.append(f'    vih : {targetLib.vdd_voltage};')
  #outlines.append(f'    vimin : {targetLib.vss_voltage};')
  #outlines.append(f'    vimax : {targetLib.vdd_voltage};')
  #outlines.append(f'  }}')
  #outlines.append(f'  output_voltage (default_{targetLib.vdd_name}_{targetLib.vss_name}_output) {{')
  #outlines.append(f'    vol : "+str(targetLib.vss_voltage};')
  #outlines.append(f'    voh : "+str(targetLib.vdd_voltage};')
  #outlines.append(f'    vomin : "+str(targetLib.vss_voltage};')
  #outlines.append(f'    vomax : "+str(targetLib.vdd_voltage};')
  #outlines.append(f'  }}')
  
  with open(targetLib.dotlib_name, 'a') as f:
    s = "\n".join(outlines) + "\n"
    f.write(s)
    
  #--
  targetLib.set_exported()


## export harness data to .lib
def exportHarness(targetCell:Mls, harnessList:list[Mcar]):

  ## refer to  harness
  #targetLib = harnessList[0].mls
  #targetCell= harnessList[0].mlc
  targetLib = targetCell.mls

  ##
  sigdigs = targetLib.significant_digits
  
  ## cell infomation ############################################################
  outlines = []
  outlines.append(f'  cell ({targetCell.cell}) {{') ## cell start

  ### rails connection
  for k,v in targetCell.rail_connections.items():
    if v:
      outlines.append(f'    rail_connection({k}, {v});')
  
  ### leakage
  outlines.append(f'    cell_leakage_power : {f2s_ceil(f=targetCell.pleak_cell/targetLib.leakage_power_mag, sigdigs=sigdigs)};')

  h_list_pre = [h for h in harnessList if h.template_kind.startswith(("leakage"))]
  h_list     = sorted(h_list_pre, key=lambda x: (x.timing_when));

  # ISS-00116: related_pg_pin の vdd 逆引き
  rvs_dict_leak = {v:k for k,v in targetCell.ports_dict.items()}
  vdd_pin_leak = rvs_dict_leak.get("vdd", targetLib.vdd_name)

  if len(h_list) > 0:
    for h in h_list:
      outlines.append(f'    leakage_power() {{')
      #outlines.append(f'      power_level : "CORE_VOLTAGE;"')
      outlines.append(f'      related_pg_pin : "{vdd_pin_leak}";')
      if h.timing_when:
        outlines.append(f'      when : "{targetCell.replace_by_portmap(h.timing_when)}";')
      outlines.append(f'      value : {f2s_ceil(f=h.pleak/targetLib.leakage_power_mag,sigdigs=sigdigs)};')
      outlines.append(f'    }}')

    # ISS-00116 / SPEC_when_default: when 付きがあれば default leakage_power()（when なし、全条件の max）を自動で出す
    if _need_default(h.timing_when for h in h_list):
      max_pleak = max(h.pleak for h in h_list)
      outlines.append(f'    leakage_power() {{')
      outlines.append(f'      related_pg_pin : "{vdd_pin_leak}";')
      outlines.append(f'      value : {f2s_ceil(f=max_pleak/targetLib.leakage_power_mag,sigdigs=sigdigs)};')
      outlines.append(f'    }}')
 
  
  ### base infomation
  outlines.append(f'    area : {targetCell.area};')
  outlines.append(f'    cell_footprint : "{targetCell.logic}";')

  ### additinal infomation for IO cell
  for k,v in targetCell.cell_infos.items():
    if v:
      outlines.append(f'    {k} : {v};')
    
  ### ff / latch infomation
  if targetCell.isflop:
    outlines.append(f'    ff ({targetCell.replace_by_portmap(targetCell.ff["out"])}){{')
    outlines.append(f'      next_state :"{targetCell.replace_by_portmap(targetCell.ff["next_state"])}";')
    outlines.append(f'      clocked_on :"{targetCell.replace_by_portmap(targetCell.ff["clocked_on"])}";')
    for k in ["clear","preset","clear_preset_var1", "clear_preset_var2"]:
      if k in targetCell.ff.keys():
        outlines.append(f'      {k}      :"{targetCell.replace_by_portmap(targetCell.ff[k])}";')
    #
    outlines.append(f'    }}')
  elif targetCell.islatch:
    outlines.append(f'    latch ({targetCell.replace_by_portmap(targetCell.latch["out"])}){{')
    outlines.append(f'      enable  :"{targetCell.replace_by_portmap(targetCell.latch["enable"])}";')
    outlines.append(f'      data_in :"{targetCell.replace_by_portmap(targetCell.latch["data_in"])}";')
    for k in ["clear","preset","clear_preset_var1", "clear_preset_var2"]:
      if k in targetCell.latch.keys():
        outlines.append(f'      {k}      :"{targetCell.replace_by_portmap(targetCell.latch[k])}";')
    #
    outlines.append(f'    }}')
    
  #with open(targetLib.tmp_file, 'a') as f:
  with open(targetLib.dotlib_name, 'a') as f:
    s = "\n".join(outlines) + "\n"
    f.write(s)

  outlines = []
  ### PG infomation
  rvs_dict = {v:k for k,v in targetCell.ports_dict.items()}
  #-- ISS-00247(2026-08-16): ports_dict の「値」の流儀が PDK で違う。
  #     gf180 : {"VDD":"vdd","VSS":"vss","VNW":"vnw","VPW":"vpw"}     ＝ charao の正規トークン
  #     sky130: {"VPWR":"VPWR","VGND":"VGND","VPB":"VPB","VNB":"VNB"} ＝ 実ピン名そのまま
  #   （sky130 が実ピン名なのは ISS-00181 の回避策＝正規トークンだと XDUT の照合で
  #     `not used port name=vss` になるため。 tools/gen_sky_jsonc.py:19-21 参照）
  #   vports は値を .lower() して持つ（myLogicCell.py:326）ので、 port トークンで
  #   pg_type を判定すると sky130 は全て else に落ち 4 本とも primary_ground になり、
  #   pin 名も小文字のまま出て related_power_pin:"VPWR" の参照先が消えていた。
  #   ⇒ 実ピン名を大小無視で逆引きし、 config の *_name と突き合わせて役割を決める。
  rvs_lc = {v.lower(): k for k,v in targetCell.ports_dict.items()}
  name_of_role = {}
  for _nm, _role in ((targetLib.vdd_name,"vdd"), (targetLib.vss_name,"vss"),
                     (targetLib.nwell_name,"vnw"), (targetLib.pwell_name,"vpw")):
    if _nm:
      name_of_role[_role] = _nm
  role_of_name = {v.lower():k for k,v in name_of_role.items()}
  cell_vpins   = {rvs_lc.get(p, p).lower() for p in targetCell.vports if p is not None}

  for port in [p for p in (targetCell.vports ) if p is not None]:
    #-- VDD/VSS/VDD1/VSS1/VDDIO/VSSIO/VNW/VPW
    pin_name = rvs_lc.get(port, targetCell.replace_by_portmap(port))
    #-- 役割は config の *_name 優先。 該当が無い補助電源（VDDIO/VSS1 等）は名前で判定
    role = role_of_name.get(pin_name.lower(), "")
    if not role:
      role = "vdd" if port.startswith("vdd") else "vss"
    outlines.append(f'    pg_pin ({pin_name}){{') ##
    if role == "vnw":
      pg_type = "nwell"
    elif role == "vpw":
      pg_type = "pwell"
    elif role == "vdd":
      pg_type = "primary_power"
    else:
      pg_type = "primary_ground"
    outlines.append(f'      pg_type : "{pg_type}";')

    outlines.append(f'      voltage_name : "{pin_name}";')
    outlines.append(f'      direction : "inout";')

    if   role == "vdd" and name_of_role.get("vnw","").lower() in cell_vpins:
      outlines.append(f'      related_bias_pin : {name_of_role["vnw"]};')
    elif role == "vss" and name_of_role.get("vpw","").lower() in cell_vpins:
      outlines.append(f'      related_bias_pin : {name_of_role["vpw"]};')

    if pg_type in ("nwell", "pwell"):
      outlines.append(f'      physical_connection : device_layer;')

    if port in targetCell.pad_infos.keys():
      for k,v in targetCell.pad_infos[port].items():
        if v:
          outlines.append(f'      {k} : {targetCell.replace_by_portmap(v)};')

    outlines.append(f'    }}')
  

  ## outport ############################################################
  for port in [p for p in targetCell.outports if p is not None]:

    ##-------------------------------------------------------------------------
    ## pin infomation
    outlines.append(f'    pin ({targetCell.replace_by_portmap(port)}){{') ## pin start

    outlines.append(f'      direction : "output";')
    outlines.append(f'      function : "{targetCell.replace_by_portmap(targetCell.functions[port])}";')

    if port in targetCell.max_load4out.keys():
      outlines.append(f'      max_capacitance : "{f2s_ceil(f=targetCell.max_load4out[port],sigdigs=sigdigs)}";')

    ###  pad infomation
    if port in targetCell.pad_infos.keys():
      for k,v in targetCell.pad_infos[port].items():
        if v:
          outlines.append(f'      {k} : {targetCell.replace_by_portmap(v)};')

    ###  signal level
    if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
      voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
      outlines.append(f'      output_signal_level : {voltage};')
      
    ###
    outlines.append(f'      related_power_pin : "{targetLib.vdd_name}";')
    outlines.append(f'      related_ground_pin : "{targetLib.vss_name}";')
    #outlines.append(f'      output_voltage : default_{targetLib.vdd_name}_{targetLib.vss_name}_output;')

    ## three_state / driver_type attribute (from logic_dict, e.g. BUFZ tri-state)
    logic_def = targetLib.logic_dict.get(targetCell.logic, {})
    if "driver_type" in logic_def:
      outlines.append(f'      driver_type : {logic_def["driver_type"]};')
    if "three_state" in logic_def:
      outlines.append(f'      three_state : "{targetCell.replace_by_portmap(logic_def["three_state"])}";')

    ##-------------------------------------------------------------------------
    ## check timing/power infomation
    h_list_pre = [h for h in harnessList if h.template_kind.startswith(("delay","power_tout","power_c","power_i")) and (h.lib_target_pin==port)]
    h_list     = sorted(h_list_pre, key=lambda x: (x.lib_related_pin, x.timing_type, x.timing_when, x.direction_in_lib["prop"]));

    if len(h_list) < 1:
      print(f"[INFO]: no harness result exist for target={port}.")
      outlines.append(f'    }}') ## input pin end
      continue

    h_list_t = [h for h in h_list if (h.template_kind.startswith("delay"))]
    h_list_e = [h for h in h_list if (h.template_kind.startswith(("power_tout","power_c","power_i")))]
      
    ##-------------------------------------------------------------------------
    ## timing(delay)
    sorted_harnessList=sorted(h_list_t, key=lambda x: (x.lib_related_pin, x.timing_type, x.timing_when))
    for (target_relport,timing_type,timing_when),group in groupby(sorted_harnessList, key=lambda x:(x.lib_related_pin, x.timing_type, x.timing_when)):
      group_list=list(group);
      size=len(group_list)
      print(f"  [INFO] group(delay): target={port}, relport={target_relport}, timing_type={timing_type}, timing_when={timing_when} -> {size}")

      size_exp=1 if timing_type in ["clear","preset","combinational_rise","combinational_fall"] else 2
      if (size != size_exp): ## pair of fall/rise
        print(f"Error: len(group) is not {size_exp}(={size}) @{timing_type}")
        my_exit()

      ## check
      h1 = group_list[0]
      if size > 1:
        h2 = group_list[1]
        
        if (h1.stable_inport_val.keys() != h2.stable_inport_val.keys()) :
          print("Error: stable_inport missmatch in %s . harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.stable_inport_val.keys(), h2.stable_inport_val.keys()));
          my_exit();
          
        if (h1.timing_sense != h2.timing_sense) :
          print("Error: timing_sense missmatch in %s. harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.timing_sense, h2.timing_sense));
          my_exit();

      ## infomation
      outlines.append(f'      timing () {{')
      outlines.append(f'        related_pin : "{targetCell.replace_by_portmap(target_relport)}";')

      #-- when/sense/type
      if h1.timing_when:
        #outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when).replace("&"," ")}";')
        #outlines.append(f'        sdf_cond  : "{targetCell.replace_by_portmap(h1.timing_when).replace("&"," ")}";')
        outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when)}";')
        outlines.append(f'        sdf_cond  : "{targetCell.replace_by_portmap(h1.timing_when)}";')
        
      outlines.append(f'        timing_sense : "{h1.timing_sense}";')
      outlines.append(f'        timing_type : "{h1.timing_type}";')

        
      ## propagation & transition
      for h in group_list:
        t=h.template
        outlines.append(f'        {h.direction_in_lib["prop"]} ({t.kind}_template_{t.grid}) {{')
          
        for lut_line in h.lut["prop"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}') 

        #
        outlines.append(f'        {h.direction_in_lib["tran"]} ({t.kind}_template_{t.grid}) {{')
        for lut_line in h.lut["trans"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}') 

      ##
      outlines.append(f'      }}') ## timing end

    #-- SPEC_when_default: (related_pin, timing_type, timing_sense) ごとに default timing を 1 つ
    _key = lambda x: (x.lib_related_pin, x.timing_type, x.timing_sense)
    for (target_relport,timing_type,timing_sense),group in groupby(sorted(h_list_t, key=_key), key=_key):
      group_list = list(group)
      #-- ISS-00357: 片 edge の arc（combinational_rise / combinational_fall）は default を作らない
      #   （orig も when 付きの 1 本だけ。default は combinational の側が持つ）
      if timing_type in ("combinational_rise", "combinational_fall"):
        continue
      if not _need_default(h.timing_when for h in group_list):
        continue
      _check_edges(group_list, "prop", f"cell={targetCell.cell} pin={port} related_pin={target_relport} timing_type={timing_type} timing_sense={timing_sense}")
      outlines.append(f'      timing () {{')
      outlines.append(f'        related_pin : "{targetCell.replace_by_portmap(target_relport)}";')
      outlines.append(f'        timing_sense : "{timing_sense}";')
      outlines.append(f'        timing_type : "{timing_type}";')
      for d in sorted(set(h.direction_in_lib["prop"] for h in group_list)):
        hs = [h for h in group_list if h.direction_in_lib["prop"] == d]
        t  = hs[0].template
        _emit_table(outlines, d,                               f'{t.kind}_template_{t.grid}', _lut_max([h.lut["prop"]  for h in hs]))
        _emit_table(outlines, hs[0].direction_in_lib["tran"],  f'{t.kind}_template_{t.grid}', _lut_max([h.lut["trans"] for h in hs]))
      outlines.append(f'      }}') ## default timing end

    ##-------------------------------------------------------------------------
    ## energy(power)
    sorted_harnessList=sorted(h_list_e, key=lambda x: (x.lib_related_pin, x.timing_type, x.timing_when))
    for (target_relport,timing_type,timing_when),group in groupby(sorted_harnessList, key=lambda x:(x.lib_related_pin, x.timing_type, x.timing_when)):
      group_list=list(group);
      size=len(group_list)
      print(f"  [INFO] group(power): target={port}, relport={target_relport}, timing_type={timing_type}, timing_when={timing_when} -> {size}")
        
      ## ISS-00240(2026-08-16、 ダーマツ判断): internal_power は 1 本でも出力する（欠けている側は出さない）。
      ##   clear/preset のような片方向 arc（RESET_B assert -> Q fall のみ）は rise/fall が対にならない。
      ##   timing_type は internal_power 側では "power" に正規化されるため clear/preset を判別できず、
      ##   従来の size_exp=1 分岐（死んでいた）に入らずここで my_exit() していた。
      ##   下流の出力ループは本数に依存しない（direction_in_lib["power"] が rise/fall を決める）。
      if size not in (1, 2):
        print(f"Error: len(group) is not 1 or 2(={size}) @{timing_type} relport={target_relport}")
        my_exit()
        
      ## check
      h1 = group_list[0]
      if size > 1:
        h2 = group_list[1]
        
        if (h1.stable_inport_val.keys() != h2.stable_inport_val.keys()) :
          print("Error: stable_inport missmatch in %s . harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.stable_inport_val.keys(), h2.stable_inport_val.keys()));
          my_exit();
          
        if (h1.timing_sense != h2.timing_sense) :
          print("Error: timing_sense missmatch in %s. harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.timing_sense, h2.timing_sense));
          my_exit();
          
      #-- infomation
      outlines.append(f'      internal_power () {{')

      #-- power level
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
        outlines.append(f'        power_level : "{voltage}";')

      #-- related
      outlines.append(f'        related_pin : "{targetCell.replace_by_portmap(target_relport)}";')

      #-- when
      if h1.timing_when != "":
        #outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when).replace("&"," ")}";')  # ISS-00115
        outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when)}";')

      ## rise(fall)
      for h in group_list:
        t = h.template
        outlines.append(f'        {h.direction_in_lib["power"]} ({t.kind}_energy_template_{t.grid}) {{')
          
        for lut_line in h.lut["eintl"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}')
        
      outlines.append(f'      }}') ## port end

    #-- SPEC_when_default: (related_pin, timing_type) ごとに default internal_power を 1 つ
    _key = lambda x: (x.lib_related_pin, x.timing_type)
    for (target_relport,timing_type),group in groupby(sorted(h_list_e, key=_key), key=_key):
      group_list = list(group)
      if not _need_default(h.timing_when for h in group_list):
        continue
      outlines.append(f'      internal_power () {{')
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        outlines.append(_power_level_line(targetCell, port))
      outlines.append(f'        related_pin : "{targetCell.replace_by_portmap(target_relport)}";')
      for d in sorted(set(h.direction_in_lib["power"] for h in group_list)):
        hs = [h for h in group_list if h.direction_in_lib["power"] == d]
        t  = hs[0].template
        _emit_table(outlines, d, f'{t.kind}_energy_template_{t.grid}', _lut_max([h.lut["eintl"] for h in hs]))
      outlines.append(f'      }}') ## default internal_power end

    outlines.append(f'    }}') ## out pin end

  ## end of outport
  #with open(targetLib.tmp_file, 'a') as f:
  with open(targetLib.dotlib_name, 'a') as f:
    s = "\n".join(outlines) + "\n"
    f.write(s)


  ## biport (inout) ############################################################
  outlines = []
  for port in [p for p in targetCell.biports if p is not None]:

    ##-------------------------------------------------------------------------
    ## pin infomation
    outlines.append(f'    pin ({targetCell.replace_by_portmap(port)}){{') ## pin start
    outlines.append(f'      direction : "inout";')

    if port in targetCell.functions.keys():  #--- inout port with output
      outlines.append(f'      function : "{targetCell.replace_by_portmap(targetCell.functions[port])}";')

    ## three_state / driver_type attribute (from logic_dict, e.g. HOLD bus keeper)
    logic_def = targetLib.logic_dict.get(targetCell.logic, {})
    if "driver_type" in logic_def:
      outlines.append(f'      driver_type : {logic_def["driver_type"]};')
    if "three_state" in logic_def:
      outlines.append(f'      three_state : "{targetCell.replace_by_portmap(logic_def["three_state"])}";')

    if port in targetCell.max_load4out.keys():
      outlines.append(f'      max_capacitance : "{f2s_ceil(f=targetCell.max_load4out[port],sigdigs=sigdigs)}";')

    max_transition = targetCell.max_trans4in[port] if (port in targetCell.max_trans4in.keys()) else 3.0
    outlines.append(f'      max_transition : {f2s_ceil(f=max_transition, sigdigs=sigdigs)};')
    max_capacitance = targetCell.cins[port] if (port in targetCell.cins.keys()) else 3.0
    outlines.append(f'      capacitance : "{f2s_ceil(f=max_capacitance, sigdigs=sigdigs)}";')

    ###  pad infomation
    if port in targetCell.pad_infos.keys():
      for k,v in targetCell.pad_infos[port].items():
        if v:
          outlines.append(f'      {k} : {targetCell.replace_by_portmap(v)};')

    ###  signal level
    if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
      voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
      outlines.append(f'      input_signal_level : {voltage};')
      outlines.append(f'      output_signal_level : {voltage};')

    outlines.append(f'      related_power_pin : "{targetLib.vdd_name}";')
    outlines.append(f'      related_ground_pin : "{targetLib.vss_name}";')

    ##-------------------------------------------------------------------------
    ## power_tin (biport internal_power, related_pin omitted = same biport).
    ## Used for bus-keeper / inout cells (e.g. HOLD).
    h_list_bp = [h for h in harnessList if h.template_kind == "power_tin" and h.lib_target_pin == port]
    #   ISS-00340: tmg_when_default の行は when の block を書かない（default の max の材料にだけ使う）
    sorted_bp = sorted([h for h in h_list_bp if not h.mec.tmg_when_default],
                       key=lambda x: (x.timing_when, x.direction_in_lib["passive_power"]))
    for timing_when, group in groupby(sorted_bp, key=lambda x: x.timing_when):
      group_list = list(group)
      print(f"  [INFO] group(power_tin biport): target={port}, timing_when={timing_when} -> {len(group_list)}")

      outlines.append(f'      internal_power () {{')

      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
        outlines.append(f'        power_level : "{voltage}";')

      ## related_pin omitted (Liberty default = same biport)

      if timing_when != "":
        #outlines.append(f'        when  : "{targetCell.replace_by_portmap(timing_when).replace("&"," ")}";')  # ISS-00115
        outlines.append(f'        when  : "{targetCell.replace_by_portmap(timing_when)}";')

      for h in group_list:
        t = h.template
        outlines.append(f'        {h.direction_in_lib["passive_power"]} ({t.kind}_energy_template_{t.grid}) {{')
        for lut_line in h.lut["eintl"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}')

      outlines.append(f'      }}') ## power_tin biport internal_power end

    #-- SPEC_when_default: power_tin（biport）の default internal_power
    if _need_default(h.timing_when for h in h_list_bp) or _has_when_default(h_list_bp):
      outlines.append(f'      internal_power () {{')
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        outlines.append(_power_level_line(targetCell, port))
      for d in sorted(set(h.direction_in_lib["passive_power"] for h in h_list_bp)):
        hs = [h for h in h_list_bp if h.direction_in_lib["passive_power"] == d]
        t  = hs[0].template
        _emit_table(outlines, d, f'{t.kind}_energy_template_{t.grid}', _lut_max([h.lut["eintl"] for h in hs]))
      outlines.append(f'      }}') ## default internal_power end

    outlines.append(f'    }}') ## biport pin end

  ## end of biport
  with open(targetLib.dotlib_name, 'a') as f:
    s = "\n".join(outlines) + "\n"
    f.write(s)


  ## inport ############################################################
  outlines = []
  for port in [p for p in (targetCell.inports + [targetCell.clock]) if p is not None]:

    ##-------------------------------------------------------------------------
    ## pin infomation
    outlines.append(f'    pin ({targetCell.replace_by_portmap(port)}){{') ## 
    outlines.append(f'      direction : "input";')

    ###  pad infomation
    if port in targetCell.pad_infos.keys():
      for k,v in targetCell.pad_infos[port].items():
        if k != "pn_gate" and v:
          outlines.append(f'      {k} : {targetCell.replace_by_portmap(v)};')

    ####  signal level
    if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
      voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
      outlines.append(f'      input_signal_level : {voltage};')
    
    #outlines.append(f'      input_voltage : default_{targetLib.vdd_name}_{targetLib.vss_name}_input;')
    outlines.append(f'      related_power_pin : "{targetLib.vdd_name}";')
    outlines.append(f'      related_ground_pin : "{targetLib.vss_name}";')
      
    max_transition = targetCell.max_trans4in[port] if (port in targetCell.max_trans4in.keys()) else 3.0
    outlines.append(f'      max_transition : {f2s_ceil(f=max_transition, sigdigs=sigdigs)};')
      
    max_capacitance = targetCell.cins[port] if ( port in targetCell.cins.keys()) else 3.0
    outlines.append(f'      capacitance : "{f2s_ceil(f=max_capacitance, sigdigs=sigdigs)}";')
      
    if port == "c0":
      outlines.append(f'      clock : true;')

    #-- ISS-00082: min_pulse_width を (port,when) 別に出力。
    #   pin attribute（min_pulse_width_high/low・min_period）は when 横断 max（worst case、 orig も併用）、
    #   timing(min_pulse_width) block は when ごとに出力（when 空なら従来どおり when 無し block）。
    #   high/low が別 pin に分かれるセル（LAT: high=E / low=RN）にも対応。min_period は high/low 双方ある時のみ。
    _mpwh = {k[1]:v for k,v in targetCell.min_pulse_width_high.items() if k[0]==port}  # when -> (lut 行リスト, template grid)
    _mpwl = {k[1]:v for k,v in targetCell.min_pulse_width_low.items()  if k[0]==port}
    if _mpwh or _mpwl:
      # ISS-00160: min_pulse を slew-index テーブル化。scalar 属性(min_pulse_width_high/low)・min_period は撤去
      #   （Liberty 仕様上 timing() constraint が authoritative で scalar 属性は冗長）。min_period は保留。
      for w in sorted(set(_mpwh.keys()) | set(_mpwl.keys())):
        outlines.append(f'      timing () {{')
        outlines.append(f'        timing_type : "min_pulse_width";')
        if w:
          outlines.append(f'        when  : "{targetCell.replace_by_portmap(w)}";')
        if w in _mpwh:
          _lut, _grid = _mpwh[w]
          outlines.append(f'        rise_constraint(mpw_template_{_grid}) {{')
          for _ln in _lut:
            outlines.append(f'          {_ln}')
          outlines.append(f'        }}')
        if w in _mpwl:
          _lut, _grid = _mpwl[w]
          outlines.append(f'        fall_constraint(mpw_template_{_grid}) {{')
          for _ln in _lut:
            outlines.append(f'          {_ln}')
          outlines.append(f'        }}')
        outlines.append(f'      }}')

      #-- SPEC_when_default: min_pulse_width の default（when 無し、全条件の点ごとの max）
      if _need_default(set(_mpwh.keys()) | set(_mpwl.keys())):
        #   ISS-00346: rise（high）と fall（low）の片方にしか無い when があれば止める
        if _mpwh and _mpwl and set(_mpwh.keys()) != set(_mpwl.keys()):
          print(f"[ERROR] ISS-00346: min_pulse_width の when が high と low で違う（default を作れない）: cell={targetCell.cell} pin={port}")
          print(f"[ERROR]   high: {sorted(_mpwh.keys())} / low: {sorted(_mpwl.keys())}")
          my_exit()
        outlines.append(f'      timing () {{')
        outlines.append(f'        timing_type : "min_pulse_width";')
        for _name, _d in (("rise_constraint", _mpwh), ("fall_constraint", _mpwl)):
          if not _d:
            continue
          _grids = set(g for (_l, g) in _d.values())
          if len(_grids) != 1:
            print(f"[ERROR] min_pulse_width の template が when 間で違う（default を作れない）: {_grids}")
            my_exit()
          _emit_table(outlines, _name, f'mpw_template_{_grids.pop()}', _lut_max([l for (l, g) in _d.values()]))
        outlines.append(f'      }}') ## default min_pulse_width end
      
    ##-------------------------------------------------------------------------
    ## check timing/power infomation
    h_list = [h for h in harnessList if (h.template_kind in ["const","passive","power_tin"]) and (h.lib_target_pin == port)]
    h_list_in = sorted(h_list, key=lambda x: (x.lib_related_pin, x.timing_type, x.timing_when, x.direction_in_lib["constraint"]));
      
    if len(h_list_in) < 1:
      print(f"[INFO]: no harness result exist for target={port}.")
      outlines.append(f'    }}') ## input pin end
      continue
      
    h_list_in_c  = [h for h in h_list_in if (h.template_kind== "const")]
    h_list_in_p  = [h for h in h_list_in if (h.template_kind== "passive")]
    h_list_in_pt = [h for h in h_list_in if (h.template_kind== "power_tin")]
      
    ##-------------------------------------------------------------------------
    ## timing(const)
    sorted_harnessList=sorted(h_list_in_c, key=lambda x: (x.lib_related_pin, x.timing_type, x.timing_when))
    for (target_relport,timing_type,timing_when),group in groupby(sorted_harnessList, key=lambda x:(x.lib_related_pin, x.timing_type, x.timing_when)):
      group_list=list(group);
      size=len(group_list)
      print(f"  [INFO] group(const): target={port}, relport={target_relport}, timing_type={timing_type}, timing_when={timing_when} -> {size}")

      ## ISS-00121: dummy entry 追加で size > size_exp になり得るため、 空のみ error に緩和。
      ##   rep のみ lut["setup_hold"] を持ち、 aux (dummy) は空 list → L781 ループで skip。
      if size < 1:
        print(f"Error: len(group) is 0 @{timing_type}")
        my_exit()

      ## check
      h1 = group_list[0]
      
      if size > 1:
        h2 = group_list[1]
        
        if (h1.stable_inport_val.keys() != h2.stable_inport_val.keys()) :
          print("Error: stable_inport missmatch in %s . harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.stable_inport_val.keys(), h2.stable_inport_val.keys()));
          my_exit();
          
        if (h1.timing_sense != h2.timing_sense) :
          print("Error: timing_sense missmatch in %s. harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.timing_sense, h2.timing_sense));
          my_exit();

      #~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
      outlines.append(f'      timing () {{')
      outlines.append(f'        related_pin : "{targetCell.replace_by_portmap(target_relport)}";')

      #-- when/sense/type
      if h1.timing_when:
        #outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when).replace("&"," ")}";')
        #outlines.append(f'        sdf_cond  : "{targetCell.replace_by_portmap(h1.timing_when).replace("&"," ")}";')
        outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when)}";')
        outlines.append(f'        sdf_cond  : "{targetCell.replace_by_portmap(h1.timing_when)}";')
        
      outlines.append(f'        timing_type : "{h1.timing_type}";')

      ## constraint
      for h in group_list:
        ## ISS-00121: aux (dummy) は lut["setup_hold"] が空 → skip。 rep のみ出力。
        if not h.lut["setup_hold"]:
          continue
        t=h.template
        outlines.append(f'        {h.direction_in_lib["constraint"] } ({t.kind + "_template_" + t.grid }) {{')

        for lut_line in h.lut["setup_hold"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}')

      outlines.append(f'      }}') ## timing end

    #-- SPEC_when_default: (related_pin, timing_type) ごとに default constraint を 1 つ
    #   ISS-00121: aux (dummy) は lut["setup_hold"] が空なので除く
    _key = lambda x: (x.lib_related_pin, x.timing_type)
    for (target_relport,timing_type),group in groupby(sorted(h_list_in_c, key=_key), key=_key):
      group_list = [h for h in group if h.lut["setup_hold"]]
      if not group_list or not _need_default(h.timing_when for h in group_list):
        continue
      _check_edges(group_list, "constraint", f"cell={targetCell.cell} pin={port} related_pin={target_relport} timing_type={timing_type}")
      outlines.append(f'      timing () {{')
      outlines.append(f'        related_pin : "{targetCell.replace_by_portmap(target_relport)}";')
      outlines.append(f'        timing_type : "{timing_type}";')
      for d in sorted(set(h.direction_in_lib["constraint"] for h in group_list)):
        hs = [h for h in group_list if h.direction_in_lib["constraint"] == d]
        t  = hs[0].template
        _emit_table(outlines, d, t.kind + "_template_" + t.grid, _lut_max([h.lut["setup_hold"] for h in hs]))
      outlines.append(f'      }}') ## default timing end

    ##-------------------------------------------------------------------------
    ## energy(passive)
    sorted_harnessList=sorted(h_list_in_p, key=lambda x: (x.lib_related_pin, x.timing_type, x.timing_when))
    for (target_relport,timing_type,timing_when),group in groupby(sorted_harnessList, key=lambda x:(x.lib_related_pin, x.timing_type, x.timing_when)):
      group_list=list(group);
      size=len(group_list)
      print(f"  [INFO] group(passive): inport={port}, relport={target_relport}, timing_type={timing_type}, timing_when={timing_when} -> {size}")
        
      ## check
      h1 = group_list[0]
      
      if size > 1:
        h2 = group_list[1]
        
        if (h1.stable_inport_val.keys() != h2.stable_inport_val.keys()) :
          print("Error: stable_inport missmatch in %s . harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.stable_inport_val.keys(), h2.stable_inport_val.keys()));
          my_exit();
          
        if (h1.timing_sense != h2.timing_sense) :
          print("Error: timing_sense missmatch in %s. harness[N]=%s, harness[N+1]=%s." %(targetCell.logic, h1.timing_sense, h2.timing_sense));
          my_exit();
          
      #-- infomation
      outlines.append(f'      internal_power () {{')

      #-- power level
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
        outlines.append(f'      power_level : {voltage};')
      
      #-- when
      if h1.timing_when != "":
        #outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when).replace("&"," ")}";')  # ISS-00115
        outlines.append(f'        when  : "{targetCell.replace_by_portmap(h1.timing_when)}";')

      ## rise(fall)
      for h in group_list:
        t = h.template
        outlines.append(f'        {h.direction_in_lib["passive_power"]} ({t.kind}_energy_template_{t.grid}) {{')
          
        for lut_line in h.lut["eintl"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}')


      outlines.append(f'      }}') ## port end

    #-- SPEC_when_default: passive の default internal_power（(related_pin, timing_type) ごと）
    _key = lambda x: (x.lib_related_pin, x.timing_type)
    for (target_relport,timing_type),group in groupby(sorted(h_list_in_p, key=_key), key=_key):
      group_list = list(group)
      if not _need_default(h.timing_when for h in group_list):
        continue
      outlines.append(f'      internal_power () {{')
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        outlines.append(_power_level_line(targetCell, port, quote=False))
      for d in sorted(set(h.direction_in_lib["passive_power"] for h in group_list)):
        hs = [h for h in group_list if h.direction_in_lib["passive_power"] == d]
        t  = hs[0].template
        _emit_table(outlines, d, f'{t.kind}_energy_template_{t.grid}', _lut_max([h.lut["eintl"] for h in hs]))
      outlines.append(f'      }}') ## default internal_power end

    ##-------------------------------------------------------------------------
    ## power_tin (input pin internal_power, output stable state)
    ## Use passive_power (input direction) for fall_power/rise_power table name,
    ## since direction_power="stable" when output is stable (arc_oirc[0]=="s").
    #   ISS-00340: tmg_when_default の行は when の block を書かない（default の max の材料にだけ使う）
    sorted_pt = sorted([h for h in h_list_in_pt if not h.mec.tmg_when_default],
                       key=lambda x: (x.timing_when, x.direction_in_lib["passive_power"]))
    for timing_when, group in groupby(sorted_pt, key=lambda x: x.timing_when):
      group_list = list(group)
      print(f"  [INFO] group(power_tin): target={port}, timing_when={timing_when} -> {len(group_list)}")

      outlines.append(f'      internal_power () {{')

      ## power_level (if needed)
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        voltage = "IO_VOLTAGE" if (port in targetCell.io_voltage) else "CORE2_VOLTAGE" if (port in targetCell.vdd2_voltage) else "CORE_VOLTAGE"
        outlines.append(f'        power_level : "{voltage}";')

      ## related_pin: omitted (Liberty default: related=input pin)

      ## when
      if timing_when != "":
        #outlines.append(f'        when  : "{targetCell.replace_by_portmap(timing_when).replace("&"," ")}";')  # ISS-00115
        outlines.append(f'        when  : "{targetCell.replace_by_portmap(timing_when)}";')

      ## rise / fall (input direction)
      for h in group_list:
        t = h.template
        outlines.append(f'        {h.direction_in_lib["passive_power"]} ({t.kind}_energy_template_{t.grid}) {{')
        for lut_line in h.lut["eintl"]:
          outlines.append(f'          {lut_line}')
        outlines.append(f'        }}')

      outlines.append(f'      }}') ## power_tin internal_power end

    #-- SPEC_when_default: power_tin（入力ピン）の default internal_power
    #   ISS-00340: tmg_when_default の行があれば、when の有無にかかわらず default を出す（全状態の max）
    if _need_default(h.timing_when for h in h_list_in_pt) or _has_when_default(h_list_in_pt):
      outlines.append(f'      internal_power () {{')
      if targetCell.mls.vdd2_name or targetCell.mls.vddio_name:
        outlines.append(_power_level_line(targetCell, port))
      for d in sorted(set(h.direction_in_lib["passive_power"] for h in h_list_in_pt)):
        hs = [h for h in h_list_in_pt if h.direction_in_lib["passive_power"] == d]
        t  = hs[0].template
        _emit_table(outlines, d, f'{t.kind}_energy_template_{t.grid}', _lut_max([h.lut["eintl"] for h in hs]))
      outlines.append(f'      }}') ## default internal_power end

    outlines.append(f'    }}') ## in pin end

  outlines.append(f'  }}') ## cell end

  #with open(targetLib.tmp_file, 'a') as f:
  with open(targetLib.dotlib_name, 'a') as f:
    #f.writelines(outlines)
    s = "\n".join(outlines) + "\n"
    f.write(s)

  ################################
  targetCell.set_exported()


## export library definition to .lib
def exportVerilog(targetLib:Mls, targetCell:Mlc):

  cell_suffix=targetLib.cell_name_suffix
  outlines = []

  #--
  ports_s=targetCell.definition.split(); # .subckt NAND2_1X A B YB VDD VSS VNW VPW
  ports_s.pop(0);                   # NAND2_1X A B YB VDD VSS VNW VPW
  ports_s.pop(0);                   # A B YB VDD VSS VNW VPW

  #--- ISS-00187: 電源端子は `USE_POWER_PINS` で on/off する（SKY130 純正 .v と同じ流儀）。
  #    on  : port list と inout 宣言に電源ピンを出す（パワーアウェア検証用）
  #    off : port list から外し、 モジュール内で supply1/supply0 として宣言する
  #          → UDP の接続行（... , VPWR, VGND）は両モードで同じでよい
  vports_up = [p.upper() for p in targetCell.rvs_portmap(targetCell.vports)]
  sig_ports = [p for p in ports_s if p.upper() not in vports_up]
  pwr_ports = [p for p in ports_s if p.upper() in vports_up]

  outlines.append(f'`celldefine')
  if pwr_ports:
    outlines.append(f'module {targetCell.cell} (' + ",".join(sig_ports))
    outlines.append(f'`ifdef USE_POWER_PINS')
    outlines.append(f'  ,' + ",".join(pwr_ports))
    outlines.append(f'`endif')
    outlines.append(f');')
  else:
    outlines.append(f'module {targetCell.cell} (' + ",".join(sig_ports) + ');')
  #outlines.append(f'module {targetCell.cell}_{cell_suffix} {portlist}\n')

  ## input/output statement
  for outport in targetCell.rvs_portmap(targetCell.outports):
    outlines.append(f'output {outport};')
      
  for clkport in targetCell.rvs_portmap([targetCell.clock]):
    outlines.append(f'input {clkport};')
      
  for inport in targetCell.rvs_portmap(targetCell.inports):
    outlines.append(f'input {inport};')

  ## inout statement
  for target_biport in targetCell.rvs_portmap(targetCell.biports):
    outlines.append(f'inout {target_biport};')

  ## power statement（ISS-00187: USE_POWER_PINS で切替）
  #   off 側は supply1/supply0 で宣言する。 どちらが supply1 かは config_lib.jsonc の
  #   vdd_name / nwell_name（= supply1）、 vss_name / pwell_name（= supply0）で決める。
  if pwr_ports:
    supply1_set = {targetLib.vdd_name.upper(), targetLib.nwell_name.upper()}
    outlines.append(f'`ifdef USE_POWER_PINS')
    for target_vport in pwr_ports:
      outlines.append(f'inout {target_vport};')
      #outlines.append(f'input {target_vport}; //use input instead of inout for Yosys.')
    outlines.append(f'`else')
    for target_vport in pwr_ports:
      lvl = "supply1" if target_vport.upper() in supply1_set else "supply0"
      outlines.append(f'{lvl} {target_vport};')
    outlines.append(f'`endif')

  #===================================================================
  outlines.append(f'`ifndef SYNTHESIS')
    
  #===================================================================
  ## code from myExpectCell
  if targetCell.vcode :
    outlines.append(f'{targetCell.vcode}')
  
  #===================================================================
  ## branch for sequencial cell
  ##  (ISS-00173) 旧 lr_dff 自動生成パスは廃止した。
  ##              lr_dff はどの primitives.v にも定義が無く、 未定義 primitive を
  ##              参照する .v が生成されるため。 flop は vcode で記述すること。
  elif(targetCell.isflop):
    print(f"[ERROR] flop cell '{targetCell.cell}' has no vcode.")
    print(f"        Define vcode in mylogic_*.py. (see docs/SPEC_primitives.md)")
    my_exit()

  #===================================================================
  ## branch for combinational cell/io cell
  else:
    ## assign statement
    for outport in targetCell.outports:
      outlines.append(f'assign {targetCell.replace_by_portmap(outport)} = {targetCell.replace_by_portmap(targetCell.functions[outport])};')

  #===================================================================
  ## specify

  specify=[exp.specify for exp in targetLib.logic_dict[targetCell.logic]["expect"] if exp.specify !=""]
  
  if len(specify):
    
    outlines.append(f'');
    outlines.append(f'specify');
    
    #-- SPEC_when_default §5: ifnone は自動で出す（";;" 終端は廃止。付いていても無視）。
    #   module path ごとに、if 付きの行があり、同じ path の条件無しの行が無ければ、
    #   最後の if の直後に ifnone を 1 本出す。timing check（$setup 等）は ifnone を書けないので対象外。
    _sp_items = []
    for _e in targetLib.logic_dict[targetCell.logic]["expect"]:
      if _e.specify != "":
        _sp = targetCell.replace_by_portmap(_e.specify.replace(";;",";"))
        _sp_items.append((targetCell.replace_by_portmap(_e.tmg_when), _sp))
    _last_if = {}
    _uncond  = set()
    for _i, (_w, _sp) in enumerate(_sp_items):
      if _sp.lstrip().startswith("$"):
        continue
      if _w != "":
        _last_if[_sp] = _i
      else:
        _uncond.add(_sp)

    for _i, (when, specify) in enumerate(_sp_items):
        flag_ifnone = (_last_if.get(specify) == _i) and (specify not in _uncond)

        # ISS-00147: timing check($setup/$hold/...)は if 前置不可。条件は第1イベント引数に &&& で付与する。
        #            module path は if 前置が合法なので従来どおり。
        is_check = specify.lstrip().startswith("$")
        if when != "":
          if is_check:
            head, _, rest = specify.partition("(")
            arg1, sep, tail = rest.partition(",")
            outlines.append(f'  {head}({arg1} &&& ({when}){sep}{tail}');
          else:
            outlines.append(f'  if ({when}) {specify}');
        else:
          outlines.append(f'  {specify}');

        if flag_ifnone:
          # ISS-00147: ifnone は edge-sensitive path が iverilog 非対応。
          #            edge path の場合のみ `ifdef で simple/edge を切替（既定=edge、
          #            +define+D_USE_IFNONE_SIMPLE で simple path）。iverilog 利用時に定義する。
          ifnone_simple = re.sub(r'\(\s*(?:pos|neg)edge\s+(\w+)\s*=>\s*\(\s*(\w+)\s*[+\-]?:[^)]*\)\s*\)',
                                 r'(\1 => \2)', specify)
          if ifnone_simple != specify:
            outlines.append(f'`ifdef D_USE_IFNONE_SIMPLE');
            outlines.append(f'  ifnone {ifnone_simple}');
            outlines.append(f'`else');
            outlines.append(f'  ifnone {specify}');
            outlines.append(f'`endif');
          else:
            outlines.append(f'  ifnone {specify}');
          
    outlines.append(f'endspecify');

  #===================================================================
  outlines.append(f'`endif //SYNTHESIS')
    
  #-------------------------------------------------------------------
  outlines.append(f'endmodule')
  outlines.append(f'`endcelldefine')
  outlines.append(f'')

  with open(targetLib.verilog_name, 'a') as f:
    #f.writelines(outlines)
    s = "\n".join(outlines) + "\n"
    f.write(s)


## compress (Cristiano, 20240514)
def compressFiles(targetLib, targetCell):
  if(targetLib.compress == "true"):
    now = datetime.datetime.now()
    dt_string = now.strftime("%Y/%m/%d %H:%M:%S")
    
    #cell_dir = targetLib.work_dir + "/" + targetCell.cell
    #cell_tgz = targetLib.work_dir + "/" + targetCell.cell + ".tgz"
    
    cell_dir = targetCell.cell
    cell_tgz = f"{targetLib.work_dir}/{targetCell.cell}.tgz"

    #targetLib.print_msg(dt_string+" creating "+targetCell.cell+" directory")
    # ISS-00079 subdir 化後は sim ループで cell_dir 作成済、 念のため -p で安全網
    #cmd_str = "mkdir -p " + cell_dir
    #subprocess.run(cmd_str, shell=True)
    targetLib.print_msg(dt_string+" compress "+targetCell.cell+" characterization result")

    # tar --remove-files で tgz 生成後に元 dir を自動削除（work/<cell>.tgz のみ残す）
    cmd_str = f"tar -zcf {cell_tgz} --remove-files -C {targetLib.work_dir} {cell_dir}"
    subprocess.run(cmd_str, shell=True)

## export harness data to .lib
def exitFiles(targetLib, num_gen_file):
  try:
    with open(targetLib.dotlib_name, 'a') as out:
      #with open(targetLib.tmp_file, 'r') as infile:
      #  out.write(infile.read())
      out.write(f"\n}}\n")

    #
    print(f"\n--  generation completed!!  ")
    print(f"--  {num_gen_file} cells generated in {targetLib.dotlib_name}.\n")

  except FileNotFoundError as e:
    print(f"[ERROR] no file exist.: {e.filename}")
  except Exception as e:
    print(f"[ERROR] unknown error: {e}")
