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
# Originally named: libretto.py in OriginalProject
###############################################################################

import importlib, importlib.util
import argparse, re, os, shutil, subprocess, sys, inspect
from jsoncomment import JsonComment
from pydantic import BaseModel, ConfigDict
import numpy as np

#from myConditionsAndResults import myConditionsAndResults as mcar
from .myLibrarySetting import MyLibrarySetting as Mls
from .myLogicCell      import MyLogicCell      as Mlc
#from .myExpectCell import logic_dict 

from .myExportLib import exportFiles,exitFiles
from .myExportDoc import exportDoc
from .charao_run  import runExpectation
from .myFunc      import my_exit, startup, history

#--- ISS-00169: セル選択の共通判定（--cells_only と --mylogic_only は AND）。 True なら対象外
def _skip_cell(mls, info):
  if mls.cells_only and (info['cell'] not in mls.cells_only):
    return True
  if mls.mylogic_only:
    owner = mls.logic_owner.get(info.get('logic'), "")
    if owner not in mls.mylogic_only:
      return True
  return False

def main():
  parser = argparse.ArgumentParser(description='argument')
  parser.add_argument('-f','--fab_process' , type=str            , default="OSU035" , help='FAB process name(use for only search PATH)')
  parser.add_argument('-v','--cell_vendor' , type=str            , default="VENDOR" , help='CELL type or vendor ID(use for only search PATH)')
  parser.add_argument('-r','--cell_revision', type=str           , default="CB_REV2", help='CELL revision(use for only search PATH)')
  parser.add_argument('-g','--cell_group'  , choices=["std","io"], default="std"    , help='select cell_type(use for only to select macro)')
  parser.add_argument('-u','--usage_voltage',type=str            , default="V5P00"  , help='usage voltage(use for only to create file name)')

  parser.add_argument('-p','--process_corner', type=str         , default="TT"  , help='process condition')
  parser.add_argument('-t','--temp'     , type=float            , default=25.0  , help='temperature.')
  parser.add_argument('--vdd'           , type=float            , default=5.0   , help='VDD voltage.')
  parser.add_argument('--vss'           , type=float            , default=0.0   , help='VSS voltage.')
  #--- ISS-00185: well 電圧は PDK の電源に追従させる。
  #    従来は --vnw の既定が 5.0V 固定で、5V プロセスの gf180 では偶然正しかったが、
  #    1.8V の SKY130 では nwell に 5V が掛かり pMOS バルクに 3.2V の逆バイアスが生じて
  #    |Vt| が上昇し、rise 側の遅延だけが伸びていた（OSU035 3.3V も同様に 1.7V の逆バイアス）。
  #    default=None として、未指定なら --vdd / --vss に追従させる。
  #    トリプルウェル等で別電位が要る場合のみ明示指定する。
  parser.add_argument('--vnw'           , type=float            , default=None  , help='NWELL voltage (default: same as --vdd)')
  parser.add_argument('--vpw'           , type=float            , default=None  , help='PWELL voltage (default: same as --vss)')

  parser.add_argument('--target'        , type=str              , default="./sample/target"   , help='PATH to <target> directory')
  
  parser.add_argument('--cells_only'    , type=str, nargs="*"   , default=[]    , help='list of target cell names. blank meas all cells.')
  parser.add_argument('--mylogic_only'  , type=str, nargs="*"   , default=[]    , help='list of target mylogic module names (ex "comb_base" for mylogic_comb_base.py). blank meas all modules. combined with --cells_only by AND. ISS-00169.')
  parser.add_argument('--measures_only' , type=str, nargs="*"   , default=[]    , help='list of measure_type names. blank meas all measure_type.')
  parser.add_argument('--template_index1_only', type=int, nargs="*", default=[], help='indices of index_1 to run (0-based). blank means all.')
  parser.add_argument('--template_index2_only', type=int, nargs="*", default=[], help='indices of index_2 to run (0-based). blank means all.')
  ## ISS-00230: default=None にして「指定されたときだけ jsonc を上書き」に変える（ISS-00198 と同じ扱い）。
  ##   significant_digits は .lib/doc の出力桁に加え、 maxstep(tmax) の有効桁にも使う（_fmt_maxstep）。
  ##   未指定時のモデル既定は myLibrarySetting.significant_digits = 3 なので従来動作は変わらない。
  parser.add_argument('-s','--significant_digits'   , type=int  , default=None  , help='significant digits. (blank: use config_lib.jsonc / model default 3)')
  parser.add_argument('-b','--build_stamp',type=str             , default="b00" , help='build-stamp for output files.')
  parser.add_argument('-w','--work_dir' ,type=str               , default="work", help='work directory.')
  #--- ISS-00198: result_path は config_lib.jsonc の値（既定 ./rslt）しか使えず、
  #    local 実行で並列に走らせると同じ ./rslt へ書いて衝突していた。
  #    未指定（空文字）なら config の値をそのまま使う（--vnw/--vpw と同じ流儀）。
  parser.add_argument('--result_path'   ,type=str               , default=""    , help='output directory for .lib/.v/.md (default: result_path in config_lib.jsonc).')
  #--- ISS-00205: cell netlist の置き場所を CLI から差し替える。
  #    jsonc の "spice_path" は 1 ファイルに 1 つで、PEX 版へ切り替えるには
  #    target ツリーを複製して sed する必要があった（事故りやすい）。
  #    **ファイル名は同じまま**でルートだけ差し替える運用にする（ダーマツ判断）。
  #      プリレイアウト : /opt/pdk/ciel/sky130/versions/f6eeac7dad085ffcc829ccfd721f7b4ce39edcf7/sky130A/libs.ref/sky130_fd_sc_hd/spice/sky130_fd_sc_hd.spice
  #      PEX 版         : <--spice_path>/sky130_fd_sc_hd.spice
  #    未指定（空文字）なら jsonc の値をそのまま使う（--result_path と同じ流儀）。
  parser.add_argument('--spice_path'    ,type=str               , default=""    , help='PATH to cell netlist directory (default: spice_path in each std_*.jsonc). File names are unchanged, so use this to switch e.g. prelayout <-> PEX netlists.')
  parser.add_argument('--mylogic_user'  ,type=str               , default=""    , help='PATH to User-define Logic entries file(ex myloic_user.py).')
  parser.add_argument('--wave_raw'      , action='store_true'                  , help='Save ngspice transient result as sim.sp.raw (per-sim subdir). Saves DUT cell port via hierarchical reference V(XCELL.XDUT.<port>). ISS-00078.')
  parser.add_argument('--debug_stop'    , type=int              , default=0    , help='DEBUG: stop charao after N sp files generated (os._exit(0)). 0=disabled. Use for hang debug / sp inspection (ISS-00118).')

  args = parser.parse_args()

  #--- ISS-00185: well 電圧の既定は電源に追従（--vnw=--vdd / --vpw=--vss）。
  #    明示指定があればそれを尊重し、電源と異なる場合は必ずログに出す
  #    （sim.sp.lis の初期解にしか現れず、誤設定が長期間潜伏していたため）。
  if args.vnw is None: args.vnw = args.vdd
  if args.vpw is None: args.vpw = args.vss
  if args.vnw != args.vdd or args.vpw != args.vss:
    print(f" [INF]: well bias is not tied to the supply."
          f" vdd={args.vdd} vnw={args.vnw} / vss={args.vss} vpw={args.vpw}")

  #--- DEBUG: set sp-generation limit (ISS-00118 debug helper)
  from . import charao_run as _cr
  _cr._DBG_SP_LIMIT = args.debug_stop
  #print(args.batch)

  #--- barner
  startup()
  history()

  #=====================================================
  # Logic entries
  #  (ISS-00172) primitive code is supplied by <target>/primitives.v, not by mylogic_*.py

  #--(Base defined: 8 modules — comb_base / comb_complex / comb_tristate / seq_ff / seq_scan / seq_lat / io / physical)
  modules = [
    "charao.script.mylogic_comb_base",
    "charao.script.mylogic_comb_complex",
    "charao.script.mylogic_comb_tristate",
    "charao.script.mylogic_seq_ff",
    "charao.script.mylogic_seq_scan",
    "charao.script.mylogic_seq_lat",
    "charao.script.mylogic_io",
    "charao.script.mylogic_physical",   # ISS-00165: 物理セル（fill/fillcap/endcap/filltie）
  ]
  logic_dict = {}
  logic_owner = {}   # ISS-00169: logic 名 -> mylogic モジュール短縮名（--mylogic_only の絞り込み用）
  for mod_name in modules:
    mod = importlib.import_module(mod_name)
    mod_short = mod_name.split(".")[-1].replace("mylogic_", "", 1)
    for k, v in mod.get_logic_dict().items():
      if k in logic_dict.keys():
        print(f" [ERR]: logic '{k}' is duplicated in {mod_name} (already defined elsewhere). Aborting.")
        my_exit()
      logic_dict[k] = v
      logic_owner[k] = mod_short

  #--(User defined)
  mylogic_user = None
  mylogic_user_path=f"{args.mylogic_user}"
  
  if os.path.isfile(mylogic_user_path) :
    module_name = f"mylogic_user_{hash(mylogic_user_path)}"
    spec = importlib.util.spec_from_file_location(module_name, mylogic_user_path)
    if spec is None or spec.loader is None:
      print (f" [ERR]: Cannot load mylogic_user module from {mylogic_user_path}")
      my_exit()

    mylogic_user = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mylogic_user
    spec.loader.exec_module(mylogic_user)
        
    #-- update
    for k,v in mylogic_user.get_logic_dict().items():
      if k in logic_dict.keys():
        print(f"  [INF]: {k} is overridden by user definitions.")
      logic_dict[k]=v
      logic_owner[k]="user"   # ISS-00169: user 定義は --mylogic_only user で選択する

  #--(ISS-00340) expect を持たない comb の logic は functions から expect を機械生成する
  from .mylogic_gen import fill_generated_expect
  _gen = fill_generated_expect(logic_dict)
  if _gen:
    print(f"  [INF]: expect generated from functions: {_gen}")

  #--(ISS-00169) --mylogic_only : 指定は短縮名（ex "comb_base"）。 mylogic_<name>.py はここで補完し、 存在を確認する
  script_dir = os.path.dirname(os.path.abspath(__file__))
  for name in args.mylogic_only:
    if name == "user":   #-- user 定義は --mylogic_user で PATH 指定済みのため補完対象外
      continue
    mylogic_file = f"mylogic_{name}.py"
    if not os.path.isfile(f"{script_dir}/{mylogic_file}"):
      print(f" [ERR]: --mylogic_only={name} : {mylogic_file} is not found in {script_dir}. Aborting.")
      my_exit()
  if args.mylogic_only:
    print(f"  [INF]: --mylogic_only = {args.mylogic_only} (target modules only)")

  #=====================================================
  #--- json file
  json_config_lib=""
  json_group_list = []
  
  json_path=f"{args.target}/{args.fab_process}/{args.cell_vendor}/{args.cell_revision}"
  for f in os.listdir(json_path):
    
    if not os.path.isfile(f"{json_path}/{f}") :
      continue
    elif f == "config_lib.jsonc":
      json_config_lib = f"{json_path}/{f}"
    elif f.startswith(args.cell_group) and f.endswith(".jsonc"):
      json_group_list.append(f)
    else:
      continue
    #
    print (f" [INF]: detected json={json_path}/{f}")
    
  
  if json_config_lib =="" or len(json_group_list)<1:
    print (f" [ERR]: not valid json files(config_lib.jsonc, {args.cell_group}*.jsonc)")
    my_exit()

  #--- (ISS-00172) std_primitives.v : PDK 固有の UDP は target 側が供給する
  #     見つからない場合は primitive 出力をスキップする（未整備 PDK でも実行可能）
  #     ファイル名を "std_" 付きにしているのは、 PDK 同梱の primitives.v と区別し、
  #     lrPymRPC の --SOURCE_INCLUDE（後方一致）で本ファイルだけを転送するため
  code_primitive=""
  json_primitives=f"{json_path}/std_primitives.v"
  if os.path.isfile(json_primitives):
    with open (json_primitives, "r") as f:
      code_primitive = f.read()
    print (f" [INF]: detected primitives={json_primitives}")
  else:
    print (f" [INF]: std_primitives.v is not found in {json_path}. (skip primitive output)")


  #--- read setting from  jsonc(lib_common, char_dict)
  parser=JsonComment()
  with open (json_config_lib, "r") as f:
    config_lib = parser.load(f)
    targetLib = Mls(**config_lib)
    
  #--- targetLib : update from args
  config_from_args={
                    "usage_voltage"       :args.usage_voltage,
                    "cell_group"          :args.cell_group,
                    "process_corner"      :args.process_corner,
                    "temperature"         :args.temp,
                    "vdd_voltage"         :args.vdd,
                    "vss_voltage"         :args.vss,
                    "nwell_voltage"       :args.vnw,
                    "pwell_voltage"       :args.vpw,
                    "cells_only"          :args.cells_only,
                    "mylogic_only"        :args.mylogic_only,
                    "measures_only"       :args.measures_only,
                    "template_index1_only":args.template_index1_only,
                    "template_index2_only":args.template_index2_only,
                    "work_dir"            :args.work_dir,
                    "wave_raw"            :args.wave_raw
                    }
  #--- ISS-00198: --result_path は指定されたときだけ上書きする（未指定なら config の値）
  if args.result_path:
    config_from_args["result_path"] = args.result_path
  #--- ISS-00230: -s も指定されたときだけ上書きする（未指定なら jsonc / モデル既定 3）
  if args.significant_digits is not None:
    config_from_args["significant_digits"] = args.significant_digits
  targetLib = targetLib.model_copy(update=config_from_args)

  #--- targetLib : update & display
  targetLib.set_build_info(build_stamp=args.build_stamp)
  targetLib.update_name(build_stamp=args.build_stamp)
  targetLib.update_mag()
  targetLib.update_threshold_voltage()
  targetLib.print_variable()

  #--- targetLib : add logic_dict/code_primitive(not display)
  config_logic_dict={
                    "logic_dict"      :logic_dict,
                    "logic_owner"     :logic_owner,
                    "code_primitive"  :code_primitive
                    }
  targetLib = targetLib.model_copy(update=config_logic_dict)
  print(f"[INF]: supported logic_dict = {logic_dict.keys()}")

  #--- ISS-00228: --measures_only に存在しない measure 名を渡すと、 charao_run の
  #    `if measures_only and (mt not in measures_only): continue` で全 meas_type が
  #    スキップされ、 **エラーも警告も出ないまま計測ゼロで .lib だけが生成される**
  #    （timing ブロック 0 件。 debug_run.sh の生成物確認は .lib のセル数しか見ないため
  #    「0 failures / .lib N cells」と表示されて成功に見える）。 起動時に名前を検証する。
  #    有効名は logic_dict（mylogic_user の拡張を含む）から動的に集める。
  if targetLib.measures_only:
    valid_measures = set()
    for _logic in logic_dict.values():
      for _exp in _logic.get("expect", []):
        valid_measures |= set(_exp.meas_types)
    unknown = [m for m in targetLib.measures_only if m not in valid_measures]
    if unknown:
      print(f"[Error] unknown --measures_only name(s): {unknown}")
      print(f"        available: {sorted(valid_measures)}")
      my_exit()
    print(f"[INF]: measures_only = {targetLib.measures_only}")

  #--- targetLib : initialize workspace
  initializeFiles(targetLib) 
  targetLib.gen_lut_templates()

  #=====================================================
  # characterization
  num_gen_file = 0
  
  #--- std_comb_xxx.jsonc
  for jsonc in json_group_list:
    if not jsonc.startswith("std_comb"):
      continue
    
    cell_comb_info_list=[]
    parser=JsonComment()
    json_file=f"{json_path}/{jsonc}"
    with open (json_file, "r") as f:
      ## read cell_spice_path, cell
      path_cell=parser.load(f)

      ## sort by "cell" name
      comb_info_list = path_cell["cell_info"]
      cell_comb_info_list = sorted(comb_info_list, key=lambda x: x["cell"])
      
    #  
    for info in cell_comb_info_list:

      #-- for DEBUG
      if _skip_cell(targetLib, info):   #-- ISS-00169: --cells_only / --mylogic_only（AND）
        continue
      else:
        print(f"[INFO] cell={info['cell']}")

      #
      targetCell = Mlc(mls=targetLib, **info)
      targetCell.set_spice_path(args.spice_path or path_cell["spice_path"])   #-- ISS-00205 
      targetCell.set_supress_message() 
      targetCell.add_template()
      targetCell.chk_netlist() 
      targetCell.chk_ports()
      targetCell.add_model() 
      targetCell.add_function()
      targetCell.add_vcode()
  
      ## characterize
      harnessList = characterizeFiles(targetLib, targetCell)
      #os.chdir("../")

      ## export
      exportFiles(targetCell=targetCell, harnessList=harnessList) 
      exportDoc(targetCell=targetCell, harnessList=harnessList) 
      num_gen_file += 1
      
  #--- std_seq_xxx.jsonc
  for jsonc in json_group_list:
    if not jsonc.startswith("std_seq"):
      continue
      
    cell_seq_info_list=[]
    parser=JsonComment()
    json_file=f"{json_path}/{jsonc}"
    with open (json_file, "r") as f:
      ## read cell_spice_path, cell
      path_cell=parser.load(f)
      
      ## sort by "cell" name
      seq_info_list = path_cell["cell_info"]
      cell_seq_info_list = sorted(seq_info_list, key=lambda x: x["cell"])
      
    #
    for info in cell_seq_info_list:

      #-- for DEBUG
      if _skip_cell(targetLib, info):   #-- ISS-00169: --cells_only / --mylogic_only（AND）
        continue
      else:
        print(f"[INFO] cell={info['cell']}")

      #
      targetCell = Mlc(mls=targetLib, **info)
      targetCell.set_spice_path(args.spice_path or path_cell["spice_path"])   #-- ISS-00205
      targetCell.set_supress_message()
      _ltype = targetLib.logic_dict[targetCell.logic]["logic_type"]
      if   _ltype == "seq":     targetCell.add_ff()
      elif _ltype == "seq_lat": targetCell.add_latch()
      else:
        print(f"[Error] unknown seq logic_type={_ltype} for cell={targetCell.cell}")
        my_exit()
      targetCell.add_template()
      targetCell.chk_netlist()
      targetCell.chk_ports()
      targetCell.add_model()
      targetCell.add_function()
      targetCell.add_vcode()

      ## characterize
      harnessList = characterizeFiles(targetLib, targetCell)
      #os.chdir("../")

      ## export
      exportFiles(targetCell=targetCell, harnessList=harnessList)
      exportDoc(targetCell=targetCell, harnessList=harnessList)
      num_gen_file += 1


  #--- std_physical_xxx.jsonc
  #    ISS-00165: 物理セル（fill/fillcap/endcap/filltie）。 信号ピン・timing arc を持たず measure ゼロ。
  #    comb ではないため専用ループで処理する（add_ff / add_latch は不要）。
  for jsonc in json_group_list:
    if not jsonc.startswith("std_physical"):
      continue

    cell_physical_info_list=[]
    parser=JsonComment()
    json_file=f"{json_path}/{jsonc}"
    with open (json_file, "r") as f:
      ## read cell_spice_path, cell
      path_cell=parser.load(f)

      ## sort by "cell" name
      physical_info_list = path_cell["cell_info"]
      cell_physical_info_list = sorted(physical_info_list, key=lambda x: x["cell"])

    #
    for info in cell_physical_info_list:

      #-- for DEBUG
      if _skip_cell(targetLib, info):   #-- ISS-00169: --cells_only / --mylogic_only（AND）
        continue
      else:
        print(f"[INFO] cell={info['cell']}")

      #
      targetCell = Mlc(mls=targetLib, **info)
      targetCell.set_spice_path(args.spice_path or path_cell["spice_path"])   #-- ISS-00205
      targetCell.set_supress_message()
      targetCell.add_template()
      targetCell.chk_netlist()
      targetCell.chk_ports()
      targetCell.add_model()
      targetCell.add_function()
      targetCell.add_vcode()

      ## characterize (expect=[] のため sim は走らず harness 空で返る)
      harnessList = characterizeFiles(targetLib, targetCell)

      ## export
      exportFiles(targetCell=targetCell, harnessList=harnessList)
      exportDoc(targetCell=targetCell, harnessList=harnessList)
      num_gen_file += 1


  #--- io_xxx.jsonc
  for jsonc in json_group_list:

    if not jsonc.startswith("io_"):
      continue

    cell_io_info_list=[]
    parser=JsonComment()
    json_file=f"{json_path}/{jsonc}"
    with open (json_file, "r") as f:
      ## read cell_spice_path, cell
      path_cell=parser.load(f)
      
      ## sort by "cell" name      
      io_info_list = path_cell["cell_info"]
      cell_io_info_list = sorted(io_info_list, key=lambda x: x["cell"])

    #  
    for info in cell_io_info_list:

      #-- for DEBUG
      if _skip_cell(targetLib, info):   #-- ISS-00169: --cells_only / --mylogic_only（AND）
        continue
      else:
        print(f"[INFO] cell={info['cell']}")

      #
      targetCell = Mlc(mls=targetLib, **info)
      targetCell.set_spice_path(args.spice_path or path_cell["spice_path"])   #-- ISS-00205 
      targetCell.set_supress_message() 
      targetCell.add_io()
      targetCell.add_template()
      targetCell.chk_netlist() 
      targetCell.chk_ports()
      targetCell.add_model() 
      targetCell.add_function()
      targetCell.add_vcode()
  
      ## characterize
      harnessList = characterizeFiles(targetLib, targetCell)
      #os.chdir("../")

      ## export
      exportFiles(targetCell=targetCell, harnessList=harnessList) 
      exportDoc(targetCell=targetCell, harnessList=harnessList) 
      num_gen_file += 1

  #--- 
      
  ## exit
  exitFiles(targetLib, num_gen_file) 



def initializeFiles(targetLib):
  ## initialize working directory
  if (targetLib.runsim.lower() == "true"):
    if os.path.exists(targetLib.work_dir):
      shutil.rmtree(targetLib.work_dir)
    #os.mkdir(targetLib.work_dir)
    os.makedirs(targetLib.work_dir, exist_ok=True)
    if targetLib.spiceinit:
      with open(os.path.join(targetLib.work_dir, ".spiceinit"), 'w') as f:
        f.write("\n".join(targetLib.spiceinit) + "\n")
  elif (targetLib.runsim.lower() == "false"):
    print("save past working directory and files\n")
  else:
    print ("illigal setting for set_runsim option: "+targetLib.runsim+"\n")
    my_exit()
  
def characterizeFiles(targetLib, targetCell):

  current_dir = os.getcwd()
  rslt=None
  
  try:
    print ("characterize\n")
    os.chdir(targetLib.work_dir)

    ## Branch to each logic function
    if not targetCell.logic in targetLib.logic_dict.keys():
      print ("Target logic:"+targetCell.logic+" is not registered for characterization(not exist in myExpectLogic.py)!\n")
      print ("Add characterization function for this program! -> die\n")
      my_exit()

    #--
    print("cell=" + targetCell.cell + "(" + targetCell.logic + ")");

    logic_type = targetLib.logic_dict[targetCell.logic]["logic_type"]
    if   logic_type  == "comb":
      rslt=runExpectation(targetLib, targetCell, targetLib.logic_dict[targetCell.logic]["expect"])
    elif logic_type  == "seq":
      rslt=runExpectation(targetLib, targetCell, targetLib.logic_dict[targetCell.logic]["expect"])
    elif logic_type  == "seq_lat":
      rslt=runExpectation(targetLib, targetCell, targetLib.logic_dict[targetCell.logic]["expect"])
    elif logic_type  == "io":
      rslt=runExpectation(targetLib, targetCell, targetLib.logic_dict[targetCell.logic]["expect"])
    elif logic_type  == "physical":
      #-- ISS-00165: 物理セル（fill/fillcap/endcap/filltie）は expect=[] ＝ measure ゼロ。
      #   sim は走らず harness 空で返る（cell_leakage_power は leakage_offset の嵩上げ値が残る）。
      rslt=runExpectation(targetLib, targetCell, targetLib.logic_dict[targetCell.logic]["expect"])
    else:
      print(f"[Error] unknown logic_type={logic_type}.")
      my_exit()

  except Exception as e:
    print(f"[Error] An exception occurred: {str(e)}")
    my_exit()

  finally:
    os.chdir(current_dir)

  #
  return rslt


if __name__ == '__main__':
 main()

