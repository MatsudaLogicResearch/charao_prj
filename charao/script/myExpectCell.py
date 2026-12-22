#!/usr/bin/env python3
# -*- coding: utf-8 -*-
###############################################################################
# This file is part of charao.
#
# Copyright (C) 2025 MATSUDA Masahiro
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
import re
import copy

from dataclasses import dataclass, field


def _ival_late(v):
  """ISS-00101: ival 値の後半（_t_init2〜_t_init3 期間）の論理値を返す。
  u（.IC=H）→1、 d（.IC=L）→0、 z（純 Hi-Z）はそのまま。"""
  return {"0":"0", "1":"1", "r":"1", "f":"0", "p":"0", "n":"1", "u":"1", "d":"0"}.get(v, v)


_WARNED_DEPRECATED_DEFAULT = False   # SPEC_when_default §5: 廃止フラグの警告は 1 回だけ

@dataclass
class MyExpectCell:
  #-- ISS-00127: 記述順 pin_tr → pin_oirc → ival → arc_oirc → meas_types → ...
  pin_tr       : list[str]      =field(default_factory=list); #ISS-00127: Liberty 出力用 pin 識別 [target, related]。全 entry 必須（空は error、自動推定は不採用。SPEC_pin_oirc.md §5.3）
  pin_oirc     : list[str]      =field(default_factory=list); #pin definition (spice 制御用), {"o0", "i0", "c0", "c0"} for [VOUT, VIN, VREL, VCLK]
  ival        : dict[str,list[str]]=field(default_factory=lambda:{"o":[],"i":[],"b":[],"c":[],"r":[],"s":[]});#initial value  {"o":["0","1",,],"i":["0","1",,],"b":["0""1",,],"c":["0","1",,],"r":["0","1",,],"s":["0","1",,]]
  arc_oirc     : list[str]      =field(default_factory=list); #arc             {"r" ,"r"  , "f"}  for outport, inport, relatedport
  mondrv_oirc  : list[str]      =field(default_factory=list); #new value.     {"0", "0", "1"} for outport, inport, relatedport (ISS-00101 廃止予定)
  rval        : dict[str,list[str]]=field(default_factory=dict); #result value {"o":["0","1",,],"i":["0","1",,],"b":["0""1",,],"c":["0","1",,],"r":["0","1",,],"s":["0","1",,]]
  meas_types  : list[str] = field(default_factory=list)  ; #plural measure types, mandatory external input
  meas_type   : str = field(default="", init=False)      ; #internal use only, set by runExpectation in loop
  tmg_sense   : str = "pos"            ; #timing_sense=pos,neg,non
  tmg_when    : str = ""               ; #when condition in .lib/.v (optional)
  tmg_when_default : str = ""          ; #SPEC_when_default §5（ISS-00340）: sim する状態。when としては書かず、default の max の材料にだけ使う（power_tin のみ）
  tmg_type    : str = ""               ; #ISS-00357: delay の timing_type を明示する（"" = 自動で combinational）。片 edge の arc（combinational_rise / combinational_fall）用
  specify   : str = ""               ; #specify code in .v (optional). ifnone は自動出力（";;" 終端は廃止、付いていても無視）
  #-- 廃止（SPEC_when_default §5、2026-12-16）。default / ifnone は when 付き group があれば自動で出る。
  #   既存の mylogic_user.py との互換のため受け付けるが、値は使わない（指定があれば警告を 1 回だけ出す）。
  timing_default : bool = False
  power_default  : bool = False

  def __post_init__(self):

    ##-- SPEC_when_default §5: 廃止したフラグ・";;" の指定は無視し、警告を 1 回だけ出す
    global _WARNED_DEPRECATED_DEFAULT
    if (self.timing_default or self.power_default or self.specify.rstrip().endswith(";;")) and not _WARNED_DEPRECATED_DEFAULT:
      print("[WARN] timing_default / power_default / specify の \";;\" は廃止された（無視する）。"
            "default と ifnone は when 付きの group があれば自動で出る（docs/SPEC_when_default.md）。")
      _WARNED_DEPRECATED_DEFAULT = True

    ##-- SPEC_when_default §5（ISS-00340）: tmg_when と tmg_when_default は排他。tmg_when_default は power_tin のみ
    if self.tmg_when_default:
      from .myFunc import my_exit
      if self.tmg_when:
        print(f"[ERROR] tmg_when と tmg_when_default の両方が指定されている（{self.tmg_when} / {self.tmg_when_default}）。")
        my_exit()
      if any(m != "power_tin" for m in self.meas_types):
        print(f"[ERROR] tmg_when_default は power_tin でのみ使える（meas_types={self.meas_types}）。")
        my_exit()

    ##-- ISS-00357: tmg_type は delay の片 edge の arc 専用。edge が arc_oirc[0] と合っていること
    if self.tmg_type:
      from .myFunc import my_exit
      _edge = {"combinational_rise":"r", "combinational_fall":"f"}
      if self.tmg_type not in _edge:
        print(f"[ERROR] tmg_type は combinational_rise / combinational_fall のみ（{self.tmg_type}）。")
        my_exit()
      if not any(m.startswith("delay") for m in self.meas_types):
        print(f"[ERROR] tmg_type は delay を含む entry でのみ使える（meas_types={self.meas_types}）。")
        my_exit()
      _a0 = self.arc_oirc[0] if self.arc_oirc else ""
      if _a0 != _edge[self.tmg_type]:
        print(f"[ERROR] tmg_type={self.tmg_type} と arc_oirc[0]={_a0} が合わない。")
        my_exit()

    ##-- generate rval(result value)
    ##   ISS-00101: mondrv_oirc が指定（非空要素あり）なら従来通り。 空なら ival 後半値 + arc_oirc
    ##   から導出（arc r→1 / f→0 / s→ival 後半値）。 新 ival 仕様の entry は mondrv_oirc を省略。
    tval=copy.deepcopy(self.ival); # copy initial value
    use_mondrv = any(self.mondrv_oirc)

    for i, pin_pos in  enumerate(self.pin_oirc):
      if not pin_pos:
        continue

      #-- get output/input/related port name
      flag=re.match(r"([oibcrs])([0-9]+)", pin_pos)
      if not flag:
        print(f"[Error] unknown pin name in pin_oirc={pin_pos}.")
        my_exit()
      pin=flag.group(1)
      pos=int(flag.group(2))

      #-- get new value
      if use_mondrv:
        val_new=self.mondrv_oirc[i];
        if not val_new:
          continue
      else:
        #-- ISS-00101: arc_oirc から rval を導出
        #   arc r→1 / f→0 / 0,1,z→計測フェーズ値を明示。 旧 s は ival 後半値で後方互換（移行期、 最終削除）。
        #   arc="" は未指定（pin なしスロット）→ rval 変更なし。
        a = self.arc_oirc[i] if i < len(self.arc_oirc) else ""
        if   not a:                 continue
        elif a == "r":              val_new = "1"
        elif a == "f":              val_new = "0"
        elif a in ("0", "1", "z"):  val_new = a
        else:                       val_new = _ival_late(tval[pin][pos])

      #-- change value
      tval[pin][int(pos)]=val_new

    #
    self.rval=tval.copy()
    #print(f"ival1 ={self.ival}")
    #print(f"rval ={self.rval}\n")

  def set_meas_type(self, meas_type: str):
    """Set internal meas_type. Called by runExpectation per meas_types loop iteration."""
    if meas_type not in self.meas_types:
      raise ValueError(f"meas_type={meas_type!r} not in meas_types={self.meas_types}")
    self.meas_type = meas_type

#---#-----
#---#--- ";;" in specify block means ifnon statement. 
#---logic_dict={
#---    "ANTENNA":{"logic_type":"comb",
#---           "functions":{},
#---           "expect":
#---           [#--- passive power
#---             MyExpectCell(pin_oirc=["","i0","i0"],ival={"o":[""],"i":["0"]},mondrv_oirc=["","1","1"],meas_type="passive",tmg_sense="non",arc_oirc=["","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["","i0","i0"],ival={"o":[""],"i":["1"]},mondrv_oirc=["","0","0"],meas_type="passive",tmg_sense="non",arc_oirc=["","f","f"], tmg_when="", specify=""),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["","i0","i0"],ival={"o":[""],"i":["0"]},mondrv_oirc=["","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["","s","s"], tmg_when="!i0", specify=""),
#---             MyExpectCell(pin_oirc=["","i0","i0"],ival={"o":[""],"i":["1"]},mondrv_oirc=["","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["","s","s"], tmg_when="i0" , specify=""),
#---            ]
#---    },
#---
#---    "TIE1":{"logic_type":"comb",
#---           "functions":{"o0":"1"},
#---           "expect":
#---           [
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","",""],ival={"o":["1"],"i":[""]},mondrv_oirc=["1","",""],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="o0", specify=""),
#---            ]
#---    },
#---
#---    "TIE0":{"logic_type":"comb",
#---           "functions":{"o0":"0"},
#---           "expect":
#---           [
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","",""],ival={"o":["0"],"i":[""]},mondrv_oirc=["0","",""],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!o0", specify=""),
#---            ]
#---    },
#---
#---    "BUF":{"logic_type":"comb",
#---           "functions":{"o0":"i0"},
#---           "expect":
#---           [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---             #--- leakage
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0", specify=""),
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0", specify=""),
#---            ]
#---    },
#---
#---    "DEL":{"logic_type":"comb",
#---           "functions":{"o0":"i0"},
#---           "expect":
#---           [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---             #--- leakage
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0", specify=""),
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0", specify=""),
#---            ]
#---    },
#---    
#---    "INV":{"logic_type":"comb",
#---           "functions":{"o0":"!i0"},
#---           "expect":
#---           [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0"]},mondrv_oirc=["0","1","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1"]},mondrv_oirc=["1","0","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---             #--- leakage
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0", specify=""),
#---            MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0", specify=""),
#---            ]
#---    },
#---    
#---    "AND2":{"logic_type":"comb",
#---            "functions":{"o0":"i0&i1"},
#---            "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1", specify=""),
#---             ]
#---    },
#---    "AND3":{"logic_type":"comb",
#---            "functions":{"o0":"i0&i1&i2"},
#---            "expect":
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","1","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","0","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2", specify=""),
#---             ]
#---    },
#---    "AND4":{"logic_type":"comb",
#---            "functions":{"o0":"i0&i1&i2&i3"},
#---            "expect":
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","1","1","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","0","1","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["1","1","0","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["1","1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["0"],"i":["1","1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["1"],"i":["1","1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i3 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","1","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","0","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","0","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1","0"]},mondrv_oirc=["0","1","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","0","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","0","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&i3", specify=""),
#---             ]
#---    },
#---    
#---    "OR2":{"logic_type":"comb",
#---           "functions":{"o0":"i0|i1"},
#---           "expect":
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1", specify=""),
#---             ]
#---    },
#---    "OR3":{"logic_type":"comb",
#---           "functions":{"o0":"i0|i1|i2"},
#---           "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","0","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","1","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2", specify=""),
#---             ]
#---    },
#---    "OR4":{"logic_type":"comb",
#---           "functions":{"o0":"i0|i1|i2|i3"},
#---           "expect":
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","0","0","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","1","0","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["0","0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["0","0","1","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["0"],"i":["0","0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["1"],"i":["0","0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="", specify="(i3 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","1","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","1","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","1","0"]},mondrv_oirc=["1","1","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&i3", specify=""),
#---             ]
#---    },
#---    
#---    "NAND2":{"logic_type":"comb",
#---             "functions":{"o0":"!(i0&i1)"},
#---             "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","1"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1", specify=""),
#---             ]
#---    },
#---    "NAND3":{"logic_type":"comb",
#---             "functions":{"o0":"!(i0&i1&i2)"},
#---             "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","1","1"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","0","1"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["1","1","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2", specify=""),
#---             ]
#---    },
#---    "NAND4":{"logic_type":"comb",
#---             "functions":{"o0":"!(i0&i1&i2&i3)"},
#---             "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","1","1","1"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","0","1","1"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["1","1","0","1"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["1","1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["1"],"i":["1","1","1","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["0"],"i":["1","1","1","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i3 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","1","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","1","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","1","0"]},mondrv_oirc=["1","1","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&i3", specify=""),
#---             ]
#---    },
#---
#---    "NOR2":{"logic_type":"comb",
#---            "functions":{"o0":"!(i0|i1)"},
#---            "expect":
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","0"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1", specify=""),
#---             ]
#---    },
#---    "NOR3":{"logic_type":"comb",
#---            "functions":{"o0":"!(i0|i1|i2)"},
#---            "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","0","0"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","1","0"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["0","0","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2", specify=""),
#---             ]
#---    },
#---    "NOR4":{"logic_type":"comb",
#---            "functions":{"o0":"!(i0|i1|i2|i3)"},
#---            "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","0","0","0"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","1","0","0"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["0","0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["0","0","1","0"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i2 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["1"],"i":["0","0","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i3","i3"],ival={"o":["0"],"i":["0","0","0","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="", specify="(i3 => o0) = (0,0);"),
#---             #--- leakag1
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","1","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","1","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","0","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","0","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1","0"]},mondrv_oirc=["0","1","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","0","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","0","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1","1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2&i3", specify=""),
#---             ]
#---    },
#---
#---
#---    "XOR2":{"logic_type":"comb",
#---            "functions":{"o0":"i0^i1"},
#---            "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="!i1", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="!i0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="!i0", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","1"]},mondrv_oirc=["0","1","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","1"]},mondrv_oirc=["1","0","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="i1", specify="(i0 => o0) = (0,0);;"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","0"]},mondrv_oirc=["0","1","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="i0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","1"]},mondrv_oirc=["1","0","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="i0", specify="(i1 => o0) = (0,0);;"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","1"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1", specify=""),
#---            ]
#---    },
#---
#---    "XNOR2":{"logic_type":"comb",
#---             "functions":{"o0":"!(i0^i1)"},
#---             "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["0","0"]},mondrv_oirc=["0","1","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["1","0"]},mondrv_oirc=["1","0","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="!i1", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","0"]},mondrv_oirc=["0","1","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="!i0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","1"]},mondrv_oirc=["1","0","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="!i0", specify="(i1 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="i1", specify="(i0 => o0) = (0,0);;"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["1","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="i0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="i0", specify="(i1 => o0) = (0,0);;"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1", specify=""),
#---            ]
#---    },
#---
#---    "MUX2":{"logic_type":"comb",
#---            "functions":{"o0":"(i0&!i2)|(i1&i2)"},  #--- o0 = (i2)? i1 : i0
#---            "expect":                                                     
#---            [MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["0"],"i":["0","0","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["1"],"i":["1","0","0"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="!i2", specify="(i0 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["0"],"i":["0","0","1"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i1","i1"],ival={"o":["1"],"i":["0","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="i2", specify="(i1 => o0) = (0,0);;"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["0","1","0"]},mondrv_oirc=["1","1","1"],meas_type="delay",tmg_sense="pos",arc_oirc=["r","r","r"],tmg_when="!i0&i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["0","1","1"]},mondrv_oirc=["0","0","0"],meas_type="delay",tmg_sense="pos",arc_oirc=["f","f","f"],tmg_when="!i0&i1", specify="(i2 => o0) = (0,0);"),
#---
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["1"],"i":["1","0","0"]},mondrv_oirc=["0","0","1"],meas_type="delay",tmg_sense="neg",arc_oirc=["f","r","r"],tmg_when="i0&!i1", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i2","i2"],ival={"o":["0"],"i":["1","0","1"]},mondrv_oirc=["1","1","0"],meas_type="delay",tmg_sense="neg",arc_oirc=["r","f","f"],tmg_when="i0&!i1", specify="(i2 => o0) = (0,0);;"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","0"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["0","1","0"]},mondrv_oirc=["0","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["0","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","0","0"]},mondrv_oirc=["1","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["d"],"i":["1","0","1"]},mondrv_oirc=["0","0","0"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!i1&i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","0"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&!i2", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"],ival={"o":["u"],"i":["1","1","1"]},mondrv_oirc=["1","1","1"],meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&i1&i2", specify=""),
#---            ]
#---    },
#---
#---    
#---  #==========================================================================================================================================================
#---  #Q
#---    "DFF_PC_NR_NS":{
#---           "logic_type":"seq",
#---           "functions":{"o0":"Io0"},
#---           "ff":{"out":"Io0,IQB",
#---                 "next_state":"i0",
#---                 "clocked_on":"c0",
#---                 "clear":"(!r0)",
#---                 "preset":"(!s0)",
#---                 "clear_preset_var1":"L",
#---                 "clear_preset_var2":"H"},
#---           "expect":
#---           [
#---             #--- q delay (clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","0","1"]
#---                         ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="(posedge c0 => (o0 +: i0)) =(0,0);"),
#---             #--- clear
#---             MyExpectCell(pin_oirc=["o0","i0","r0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","1","0"]
#---                        ,meas_type="clear"       ,tmg_sense="pos",arc_oirc=["f","s","f"], tmg_when="", specify="(negedge r0 => (o0 +: 1'b0)) = (0,0);"),
#---             #--- preset
#---             MyExpectCell(pin_oirc=["o0","i0","s0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="preset"      ,tmg_sense="neg",arc_oirc=["r","s","f"], tmg_when="", specify="(negedge s0 => (o0 -: 1'b1)) = (0,0);"),
#---             
#---             #--- setup
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="setup_rising" ,tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$setup(posedge i0, posedge c0, 0, notifier);"),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="setup_rising" ,tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="$setup(negedge i0, posedge c0, 0, notifier);"),
#---             #--- hold (arc_oirc is same as setup)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="hold_rising",tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$hold(posedge c0, negedge i0, 0, notifier);"),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="hold_rising",tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="$hold(posedge c0, posedge i0, 0, notifier);"),
#---             #--- recovery reset
#---             MyExpectCell(pin_oirc=["o0","r0", "c0"], ival={"o":["0"],"i":["1"],"b":[],"c":["0"],"r":["0"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                       ,meas_type="recovery_rising",tmg_sense="pos",arc_oirc=["r","r","r"], tmg_when="", specify="$recovery(posedge r0, posedge c0, 0, notifier);"),
#---             #--- recovery set
#---             MyExpectCell(pin_oirc=["o0","s0", "c0"], ival={"o":["1"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["0"]}, mondrv_oirc=["0","1","1"]
#---                       ,meas_type="recovery_rising",tmg_sense="pos",arc_oirc=["f","r","r"], tmg_when="", specify="$recovery(posedge s0, posedge c0, 0, notifier);"),
#---             #--- removal reset(arc_oirc is same as recovery)
#---             MyExpectCell(pin_oirc=["o0","r0","c0"], ival={"o":["0"],"i":["1"],"b":[],"c":["0"],"r":["0"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="removal_rising",tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify="$removal(posedge r0, posedge c0, 0, notifier);"),
#---             #--- removal set(arc_oirc is same as recovery)
#---             MyExpectCell(pin_oirc=["o0","s0","c0"], ival={"o":["1"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["0"]}, mondrv_oirc=["1","0","1"]
#---                        ,meas_type="removal_rising",tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify="$removal(posedge s0, posedge c0, 0, notifier);"),
#---             
#---             #--- passive power(data)
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             #--- passive power(reset)
#---             MyExpectCell(pin_oirc=["o0","r0","r0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["0"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","r0","r0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             #--- passive power(set)
#---             MyExpectCell(pin_oirc=["o0","s0","s0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["0"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","s0","s0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             #--- passive power(clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","s","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","s","f"], tmg_when="", specify=""),
#---             #--- min_pulse(clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="min_pulse_width_high",tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$width(posedge c0, 0, 0, notifier);"),
#---             #--- min_pulse(reset)
#---             MyExpectCell(pin_oirc=["o0","i0","r0"], ival={"o":["1"],"i":["1"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["0","1","0"]
#---                        ,meas_type="min_pulse_width_low" ,tmg_sense="non",arc_oirc=["f","s","f"], tmg_when="", specify="$width(negedge r0, 0, 0, notifier);"),
#---             #--- min_pulse(set)
#---             MyExpectCell(pin_oirc=["o0","i0","s0"], ival={"o":["0"],"i":["0"],"b":[],"c":["0"],"r":["1"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="min_pulse_width_low" ,tmg_sense="non",arc_oirc=["r","s","f"], tmg_when="", specify="$width(negedge s0, 0, 0, notifier);"),
#---           ]
#---    },
#---
#---  #==========================================================================================================================================================
#---  #Q,QB
#---    "DFFB_PC_PR":{
#---           "logic_type":"seq",
#---           "functions":{"o0":"Io0","o1":"Io1"},
#---           "ff":{"out":"Io0,Io1",
#---                 "next_state":"i0",
#---                 "clocked_on":"c0",
#---                 "clear":"(r0)"},
#---           "expect":
#---           [
#---             #--- q delay (clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="(posedge c0 => (o0 +: i0)) =(0,0);"),
#---             
#---             MyExpectCell(pin_oirc=["o1","i0","c0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","0","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["r","f","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o1","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["f","r","r"], tmg_when="", specify="(posedge c0 => (o1 +: i0)) =(0,0);"),
#---             #--- clear(q)
#---             MyExpectCell(pin_oirc=["o0","i0","r0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","1","1"]
#---                       ,meas_type="clear"       ,tmg_sense="neg",arc_oirc=["f","s","r"], tmg_when="", specify="(posedge r0 => (o0 +: 1'b0)) = (0,0);"),
#---             #--- clear(q)-->preset(qb)
#---             MyExpectCell(pin_oirc=["o1","i0","r0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","1","1"]
#---                       ,meas_type="preset"       ,tmg_sense="pos",arc_oirc=["r","s","r"], tmg_when="", specify="(posedge r0 => (o1 +: 1'b1)) = (0,0);"),
#---             
#---             #--- setup
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="setup_rising" ,tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$setup(posedge i0, posedge c0, 0, notifier);"),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="setup_rising" ,tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="$setup(negedge i0, posedge c0, 0, notifier);"),
#---
#---             #--- hold (arc_oirc is same as setup)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="hold_rising",tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$hold(posedge c0, negedge i0, 0, notifier);"),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1","1"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="hold_rising",tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="$hold(posedge c0, posedge i0, 0, notifier);"),
#---             #--- recovery reset
#---             MyExpectCell(pin_oirc=["o0","r0", "c0"], ival={"o":["0","1"],"i":["1"],"b":[],"c":["0"],"r":["1"]}, mondrv_oirc=["1","0","1"]
#---                       ,meas_type="recovery_rising",tmg_sense="pos",arc_oirc=["r","f","r"], tmg_when="", specify="$recovery(negedge r0, posedge c0, 0, notifier);"),
#---             #--- removal reset(arc_oirc is same as recovery)
#---             MyExpectCell(pin_oirc=["o0","r0", "c0"], ival={"o":["0","1"],"i":["1"],"b":[],"c":["0"],"r":["1"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="removal_rising",tmg_sense="non",arc_oirc=["r","f","r"], tmg_when="", specify="$removal(negedge r0, posedge c0, 0, notifier);"),
#---             
#---             #--- passive power(data)
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             #--- passive power(reset)
#---             MyExpectCell(pin_oirc=["o0","r0","r0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","r0","r0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["1"]}, mondrv_oirc=["0","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             
#---             #--- passive power(clk)
#---             MyExpectCell(pin_oirc=["o0","c0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","c0"], ival={"o":["0","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             #--- min_pulse(clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="min_pulse_width_high",tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$width(posedge c0, 0, 0, notifier);"),
#---             #--- min_pulse(reset)
#---             MyExpectCell(pin_oirc=["o0","i0","r0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"r":["0"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="min_pulse_width_high",tmg_sense="non",arc_oirc=["f","s","r"], tmg_when="", specify="$width(posedge r0, 0, 0, notifier);"),
#---             #--- leakage(clock->inputport & mondrv_oirc[1]=clock value )
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","u"],"i":["0"],"c":["0"],"r":["0"]},mondrv_oirc=["0","0","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!c0&!r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","u"],"i":["0"],"c":["0"],"r":["1"]},mondrv_oirc=["0","0","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!c0&r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","u"],"i":["0"],"c":["0"],"r":["0"]},mondrv_oirc=["0","1","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="!i0&c0&!r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","u"],"i":["0"],"c":["0"],"r":["1"]},mondrv_oirc=["0","1","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="!i0&c0&r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["1"],"c":["0"],"r":["0"]},mondrv_oirc=["1","0","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!c0&!r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","u"],"i":["1"],"c":["0"],"r":["1"]},mondrv_oirc=["0","0","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!c0&r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["1"],"c":["0"],"r":["0"]},mondrv_oirc=["1","1","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="i0&c0&!r0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","u"],"i":["1"],"c":["0"],"r":["1"]},mondrv_oirc=["0","1","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="i0&c0&r0", specify=""),
#---           ]
#---    },
#---
#---    "DFFB_PC_NS":{
#---           "logic_type":"seq",
#---           "functions":{"o0":"Io0","o1":"Io1"},
#---           "ff":{"out":"Io0,Io1",
#---                 "next_state":"i0",
#---                 "clocked_on":"c0",
#---                 "preset":"(!s0)"},
#---           "expect":
#---           [
#---             #--- q delay (clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="(posedge c0 => (o0 +: i0)) =(0,0);"),
#---             
#---             MyExpectCell(pin_oirc=["o1","i0","c0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","0","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["r","f","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o1","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="rising_edge" ,tmg_sense="non",arc_oirc=["f","r","r"], tmg_when="", specify="(posedge c0 => (o1 +: i0)) =(0,0);"),
#---             
#---             #--- preset(q)
#---             MyExpectCell(pin_oirc=["o0","i0","s0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                       ,meas_type="preset"      ,tmg_sense="neg",arc_oirc=["r","s","f"], tmg_when="", specify="(negedge s0 => (o0 +: 1'b1)) = (0,0);"),
#---             #--- preset(q)-->clear(qb)
#---             MyExpectCell(pin_oirc=["o1","i0","s0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","1","0"]
#---                       ,meas_type="clear"       ,tmg_sense="pos",arc_oirc=["f","s","f"], tmg_when="", specify="(negedge s0 => (o1 +: 1'b0)) = (0,0);"),
#---             
#---             #--- setup
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="setup_rising" ,tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$setup(posedge i0, posedge c0, 0, notifier);"),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="setup_rising" ,tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="$setup(negedge i0, posedge c0, 0, notifier);"),
#---             
#---             #--- hold (arc_oirc is same as setup)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="hold_rising",tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$hold(posedge c0, negedge i0, 0, notifier);"),
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["1","1"],"i":["1"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","0","1"]
#---                        ,meas_type="hold_rising",tmg_sense="non",arc_oirc=["f","f","r"], tmg_when="", specify="$hold(posedge c0, posedge i0, 0, notifier);"),
#---
#---             #--- recovery preset
#---             MyExpectCell(pin_oirc=["o0","s0", "c0"], ival={"o":["1","0"],"i":["0"],"b":[],"c":["0"],"s":["0"]}, mondrv_oirc=["0","1","1"]
#---                       ,meas_type="recovery_rising",tmg_sense="pos",arc_oirc=["f","r","r"], tmg_when="", specify="$recovery(posedge s0, posedge c0, 0, notifier);"),
#---             #--- removal preset(arc_oirc is same as recovery)
#---             MyExpectCell(pin_oirc=["o0","s0", "c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["0"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="removal_rising",tmg_sense="pos",arc_oirc=["f","r","r"], tmg_when="", specify="$removal(posedge s0, posedge c0, 0, notifier);"),
#---             
#---             #--- passive power(data)
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             #--- passive power(preset)
#---             MyExpectCell(pin_oirc=["o0","s0","s0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"s":["0"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","s0","s0"], ival={"o":["1","0"],"i":["1"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             
#---             #--- passive power(clk)
#---             MyExpectCell(pin_oirc=["o0","c0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","1","1"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["0","0","0"]
#---                        ,meas_type="passive"      ,tmg_sense="non",arc_oirc=["s","f","f"], tmg_when="", specify=""),
#---             
#---             #--- min_pulse(clk)
#---             MyExpectCell(pin_oirc=["o0","i0","c0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","1","1"]
#---                        ,meas_type="min_pulse_width_high",tmg_sense="non",arc_oirc=["r","r","r"], tmg_when="", specify="$width(posedge c0, 0, 0, notifier);"),
#---             #--- min_pulse(preset)
#---             MyExpectCell(pin_oirc=["o0","i0","s0"], ival={"o":["0","1"],"i":["0"],"b":[],"c":["0"],"s":["1"]}, mondrv_oirc=["1","0","0"]
#---                        ,meas_type="min_pulse_width_low" ,tmg_sense="non",arc_oirc=["r","s","f"], tmg_when="", specify="$width(negedge s0, 0, 0, notifier);"),
#---             
#---             #--- leakage(clock->inputport & mondrv_oirc[1]=clock value )
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["0"],"c":["0"],"s":["0"]},mondrv_oirc=["1","0","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!c0&!s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["d","s"],"i":["0"],"c":["0"],"s":["1"]},mondrv_oirc=["0","0","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="!i0&!c0&s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["0"],"c":["0"],"s":["0"]},mondrv_oirc=["1","1","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="!i0&c0&!s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["0"],"c":["0"],"s":["1"]},mondrv_oirc=["1","1","0"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="!i0&c0&s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["1"],"c":["0"],"s":["0"]},mondrv_oirc=["1","0","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!c0&!s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["1"],"c":["0"],"s":["1"]},mondrv_oirc=["1","0","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","s","s"],tmg_when="i0&!c0&s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["1"],"c":["0"],"s":["0"]},mondrv_oirc=["1","1","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="i0&c0&!s0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","c0","i0"], ival={"o":["u","d"],"i":["1"],"c":["0"],"s":["1"]},mondrv_oirc=["1","1","1"]
#---                        ,meas_type="leakage",tmg_sense="non",arc_oirc=["s","r","s"],tmg_when="i0&c0&s0", specify=""),
#---
#---           ]
#---    },
#---  
#---
#---  #==========================================================================================================================================================
#---  #P_I[X|A|P|N]_SMT[X|A|S]_PU[X|A|P|N]_PD[X|A|P|N]_R[nm]_O[X|A|P|N]_SLW[X|S]_HD[X|P|N]_LD[X|P|N]_DUMP[nm]_DRV[nn]
#---  #
#---  #  I: input 
#---  #    IX: no function
#---  #    IA: always (no enable pin)
#---  #    IP: controled by enable(active High)
#---  #    IN: controled by enable(active Low)
#---  #  SMT: schumit
#---  #    SMTX: no function
#---  #    SMTA: always (no enable pin)
#---  #    SMTS: on/off by select pin
#---  #  PU: input pull-up 
#---  #    PUX: no function
#---  #    PUA: always (no enable pin)
#---  #    PUP: controled by enable(active High)
#---  #    PUN: controled by enable(active Low)
#---  #  PD: input pull-down
#---  #    PDX: no function
#---  #    PDA: always (no enable pin)
#---  #    PDP: controled by enable(active High)
#---  #    PDN: controled by enable(active Low)
#---  #  R: input registor
#---  #    R12: 100 Ohm (= n x 10^m)
#---  #  O: output
#---  #    OX: no function
#---  #    OA: always (no enable pin)
#---  #    OP: controled by enable(active High)
#---  #    ON: controled by enable(active Low)
#---  #  SLW: slew rate control
#---  #    SLWX: no function
#---  #    SLWS: change by select pin
#---  #  HD: output driver for High level
#---  #    HDX: no driver
#---  #    HDP: use PMOS driver
#---  #    HDN: use NMOS driver
#---  #  LD: output driver for Low level
#---  #    LDX: no driver
#---  #    LDP: use PMOS driver
#---  #    LDN: use NMOS driver
#---  #  DUMP: output dumping resistor
#---  #    DUMP51 : 50 Ohm(=n x 10^m)
#---  #  DRV: output driving current in mA
#---  #    DRV04: 4mA
#---  #
#---  #==========================================================================================================================================================
#---  # io-cell
#---  # P_I[X|A|P|N]_SMT[X|A|S]_PU[X|A|P|N]_PD[X|A|P|N]_O[X|A|P|N]_SLW[X|S]_HD[X|P|N]_LD[X|P|N]
#---
#---  #---------------------------------------------------------------------------------------
#---  # PVDD (PAD:VDD)
#---  "P_VDD":{ 
#---    "logic_type":"io",
#---    "functions":{},
#---    "vcode":"",
#---    "expect":
#---           [
#---             #--- no spice simulation
#---           ]
#---  },
#---  # PVSS (PAD:VSS)
#---  "P_VSS":{ 
#---    "logic_type":"io",
#---    "functions":{},
#---    "vcode":"",
#---    "expect":
#---           [
#---             #--- no spice simulation
#---           ]
#---  },
#---  #---------------------------------------------------------------------------------------
#---  # PANA (PAD:b0)
#---  "P_ANA1":{ 
#---    "logic_type":"io",
#---    "functions":{},
#---    "vcode":"",
#---    "expect":
#---           [
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["b0","b0","b0"], ival={"o":[],"i":[],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!b0", specify=""),
#---             MyExpectCell(pin_oirc=["b0","b0","b0"], ival={"o":[],"i":[],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="b0", specify=""),
#---           ]
#---  },
#---  #---------------------------------------------------------------------------------------
#---  # PIC (PAD:b0, C:o0, IE:i0, PU_N:i1, PD_P:i2)
#---  "P_IP_SMTX_PUN_PDP_OX_SLWX_HDX_LDX":{ 
#---    "logic_type":"io",
#---    "functions":{"o0":"i0&b0"},
#---    "vcode":'''
#---      wire pp,PAD_i,c_in,c_buf;
#---      bufif0(weak0,weak1)(PAD_i,1'B1,i1);
#---      bufif1(weak0,weak1)(PAD_i,1'B0,i2);
#---      buf(o0,c_in);
#---      and(c_in,c_buf,i0);
#---      pmos(c_buf,b0,1'B0);
#---      pmos(pp,PAD_i,1'B0);
#---      pmos(b0,pp,1'B0);
#---    ''',
#---    "expect":
#---           [
#---             #--- PAD to CORE
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","0"],"b":["0"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="delay_i2c" ,tmg_sense="pos",arc_oirc=["r","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["1"],"i":["1","1","0"],"b":["1"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="delay_i2c" ,tmg_sense="pos",arc_oirc=["f","f","f"], tmg_when="", specify="(b0 => o0)=(0,0);"),
#---             #--- IE to CORE
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["0"],"i":["0","1","0"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="delay_c2c" ,tmg_sense="pos",arc_oirc=["r","s","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["1"],"i":["1","1","0"],"b":["1"]}, mondrv_oirc=["0","1","0"]
#---                         ,meas_type="delay_c2c" ,tmg_sense="pos",arc_oirc=["f","s","f"], tmg_when="", specify="(i0 => o0)=(0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","0","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","0","0"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","0"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","1"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","1"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","0","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&!i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","0","0"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&!i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","0"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","1"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","1"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&i2&b0", specify=""),
#---           ]
#---  },
#---  # PICS (PAD:b0, C:o0, IE:i0, PU_N:i1, PD_P:i2)
#---  "P_IP_SMTA_PUN_PDP_OX_SLWX_HDX_LDX":{ 
#---    "logic_type":"io",
#---    "functions":{"o0":"i0&b0"},
#---    "vcode":'''
#---      wire pp,PAD_i,c_in,c_buf;
#---      bufif0(weak0,weak1)(PAD_i,1'B1,i1);
#---      bufif1(weak0,weak1)(PAD_i,1'B0,i2);
#---      buf(o0,c_in);
#---      and(c_in,c_buf,i0);
#---      pmos(c_buf,b0,1'B0);
#---      pmos(pp,PAD_i,1'B0);
#---      pmos(b0,pp,1'B0);
#---    ''',
#---    "expect":
#---           [
#---             #--- PAD to CORE
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","0"],"b":["0"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="delay_i2c" ,tmg_sense="pos",arc_oirc=["r","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["1"],"i":["1","1","0"],"b":["1"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="delay_i2c" ,tmg_sense="pos",arc_oirc=["f","f","f"], tmg_when="", specify="(b0 => o0)=(0,0);"),
#---             #--- IE to CORE
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["0"],"i":["0","1","0"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="delay_c2c" ,tmg_sense="pos",arc_oirc=["r","s","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["o0","i0","i0"], ival={"o":["1"],"i":["1","1","0"],"b":["1"]}, mondrv_oirc=["0","1","0"]
#---                         ,meas_type="delay_c2c" ,tmg_sense="pos",arc_oirc=["f","s","f"], tmg_when="", specify="(i0 => o0)=(0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","0","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","0","0"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","0"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","1"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["0","1","1"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","0","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","0","0"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","0"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","1"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&!b0", specify=""),
#---             MyExpectCell(pin_oirc=["o0","b0","b0"], ival={"o":["0"],"i":["1","1","1"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&b0", specify=""),
#---           ]
#---  },
#---  # POC (PAD:b0, OEN:i0, PU_N:i1, PD_P:i2, I:i3)
#---  "P_IX_SMTX_PUN_PDP_ON_SLWX_HDA_LDA":{ 
#---    "logic_type":"io",
#---    "functions":{"b0":"i3"},
#---    "vcode":'''
#---      wire pp,PAD_i,PAD_q;
#---      bufif0(weak0,weak1)(PAD_i,1'B1,i1);
#---      bufif1(weak0,weak1)(PAD_i,1'B0,i2);
#---      bufif0(PAD_q,i3,i0);
#---      pmos(pp,PAD_q,1'B0);
#---      pmos(pp,PAD_i,1'B0);
#---      pmos(b0,pp,1'B0);
#---    ''',
#---    "expect":
#---           [
#---             #--- I to PAD
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[],"i":["0","1","0","0"],"b":["0"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="delay_c2i" ,tmg_sense="pos",arc_oirc=["r","r","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[],"i":["0","1","0","1"],"b":["1"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="delay_c2i" ,tmg_sense="pos",arc_oirc=["f","f","f"], tmg_when="", specify="(i3 => b0)=(0,0);"),
#---             #--- OE to PAD(enable)
#---             MyExpectCell(pin_oirc=["b0","i3","i0"], ival={"o":[],"i":["1","1","0","1"],"b":["0"]}, mondrv_oirc=["1","1","0"]
#---                         ,meas_type="three_state_enable_c2i" ,tmg_sense="neg",arc_oirc=["r","s","f"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i0"], ival={"o":[],"i":["1","1","0","0"],"b":["1"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="three_state_enable_c2i" ,tmg_sense="neg",arc_oirc=["f","s","f"], tmg_when="", specify=""),
#---             #--- OE to PAD(disable)
#---             MyExpectCell(pin_oirc=["b0","i3","i0"], ival={"o":[],"i":["0","1","0","0"],"b":["0"]}, mondrv_oirc=["1","0","1"]
#---                         ,meas_type="three_state_disable_c2i" ,tmg_sense="pos",arc_oirc=["r","s","r"], tmg_when="", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i0"], ival={"o":[],"i":["0","1","0","1"],"b":["1"]}, mondrv_oirc=["0","1","1"]
#---                         ,meas_type="three_state_disable_c2i" ,tmg_sense="pos",arc_oirc=["f","s","r"], tmg_when="", specify="(i0 => b0)=(0,0,0,0,0,0);"),
#---             #--- leakage
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["0","0","0","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["0","0","0","1"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["0","1","0","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["0","1","0","1"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["0","1","1","0"],"b":["0"]}, mondrv_oirc=["0","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["0","1","1","1"],"b":["1"]}, mondrv_oirc=["1","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="!i0&i1&i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["1","0","0","0"],"b":["u"]}, mondrv_oirc=["u","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&!i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["1","0","0","1"],"b":["u"]}, mondrv_oirc=["u","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&!i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["1","1","0","0"],"b":["z"]}, mondrv_oirc=["z","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&!i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["1","1","0","1"],"b":["z"]}, mondrv_oirc=["z","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&!i2&i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["1","1","1","0"],"b":["d"]}, mondrv_oirc=["d","0","0"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&i2&!i3", specify=""),
#---             MyExpectCell(pin_oirc=["b0","i3","i3"], ival={"o":[]  ,"i":["1","1","1","1"],"b":["d"]}, mondrv_oirc=["d","1","1"]
#---                         ,meas_type="leakage" ,tmg_sense="non",arc_oirc=["s","s","s"], tmg_when="i0&i1&i2&i3", specify=""),
#---           ]
#---  },
#---
#---
#---}
#---
#--- (ISS-00173) lr_dff / lr_mux の旧定義はここから削除した。
#---              lr_mux は参照ゼロ、 lr_dff は定義が存在しない dead primitive だった。
#---              primitive は <target>/primitives.v が供給する (ISS-00172)。
