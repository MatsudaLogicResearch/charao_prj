#!/usr/bin/env python3
# -*- coding: utf-8 -*-
###############################################################################
# This file is part of charao.
#
# Copyright (C) 2025-2026 MATSUDA Masahiro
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
# ISS-00340: 組合せ論理の expect を functions のブール式から機械生成する。
#
#   入力 x、側入力の状態 s について
#     - ある出力 o で o(x=0,s) != o(x=1,s)        → delay + power_tout を x rise / fall の 2 行（tmg_when = s）
#     - 全出力で o(x=0,s) == o(x=1,s)              → power_tin を x rise / fall の 2 行（tmg_when_default = s）
#     - 入力の全状態                               → leakage を 1 行（tmg_when = 全入力の状態）
#   when は側入力を全部書く（入力番号順、値は ! が先の 2 進順）。
#   ival の o には全出力の値を入れる。specify は各 (x, o, s) の 2 行目に付ける（.v の if / ifnone は自動）。
#
#   式の文法：i<n> / 0 / 1 / ! / & / ^ / | / ( )。優先順位は ! > & > ^ > |。
###############################################################################
import re
import itertools
from .myExpectCell import MyExpectCell


def _parse(fn: str):
  """ブール式を評価関数 env(dict) -> 0/1 に変換する"""
  toks = re.findall(r'i\d+|[01]|[!&|^()]', fn)
  if "".join(toks) != re.sub(r'\s+', '', fn):
    raise ValueError(f"mylogic_gen: 解釈できない文字を含む式: {fn}")

  def ev(env):
    pos = [0]
    def peek(): return toks[pos[0]] if pos[0] < len(toks) else None
    def take():
      pos[0] += 1
      return toks[pos[0] - 1]
    def p_or():
      v = p_xor()
      while peek() == '|':
        take(); v = p_xor() | v
      return v
    def p_xor():
      v = p_and()
      while peek() == '^':
        take(); v = p_and() ^ v
      return v
    def p_and():
      v = p_not()
      while peek() == '&':
        take(); v = p_not() & v
      return v
    def p_not():
      t = take()
      if t == '!':
        return 1 - p_not()
      if t == '(':
        v = p_or(); take(); return v
      if t in ('0', '1'):
        return int(t)
      return int(env[t])
    return p_or()
  return ev


def _when(names, vals):
  return "&".join(n if v else "!" + n for n, v in zip(names, vals))


def gen_comb_expect(functions: dict) -> list:
  """functions（{"o0":"!((i0&!i2)|(i1&i2))", ...}）から MyExpectCell のリストを作る"""
  outs = sorted(functions, key=lambda s: int(s[1:]))
  ins  = sorted({m for f in functions.values() for m in re.findall(r'i\d+', f)}, key=lambda s: int(s[1:]))
  if not outs or not all(re.fullmatch(r'o\d+', o) for o in outs):
    raise ValueError(f"mylogic_gen: 出力は o<n> のみ対応: {list(functions)}")
  if not ins:
    raise ValueError(f"mylogic_gen: 入力が無い式は対象外: {functions}")
  n    = len(ins)
  fev  = {o: _parse(functions[o]) for o in outs}

  def val(o, vi):
    return fev[o](dict(zip(ins, vi)))

  def ival_of(vi, leak=False):
    if leak:
      o_vals = ["u" if val(o, vi) else "d" for o in outs]
    else:
      o_vals = [str(val(o, vi)) for o in outs]
    return {"o": o_vals, "i": [str(v) for v in vi]}

  rows = []
  #--- delay / power_tout ---
  for o in outs:
    for k, x in enumerate(ins):
      side = [s for s in ins if s != x]
      for sv in itertools.product([0, 1], repeat=n - 1):
        def full(xv, sv=sv, k=k):
          v = list(sv); v.insert(k, xv); return v
        y0, y1 = val(o, full(0)), val(o, full(1))
        if y0 == y1:
          continue
        sense = "pos" if y1 == 1 else "neg"
        w = _when(side, sv)
        for xv0 in (0, 1):           # x rise → x fall
          vi = full(xv0)
          yf = val(o, full(1 - xv0))
          rows.append(MyExpectCell(pin_tr=[o, x], pin_oirc=[o, "", x, ""], ival=ival_of(vi),
                                   meas_types=["delay", "power_tout"], tmg_sense=sense,
                                   arc_oirc=["r" if yf else "f", "", "r" if xv0 == 0 else "f", ""],
                                   tmg_when=w, specify=(f"({x} => {o}) = (0,0);" if xv0 == 1 else "")))
  #--- power_tin（全出力が変わらない状態。when としては書かない）---
  for k, x in enumerate(ins):
    side = [s for s in ins if s != x]
    for sv in itertools.product([0, 1], repeat=n - 1):
      def full(xv, sv=sv, k=k):
        v = list(sv); v.insert(k, xv); return v
      if any(val(o, full(0)) != val(o, full(1)) for o in outs):
        continue
      o = outs[0]
      y = val(o, full(0))
      w = _when(side, sv)
      for xv0 in (0, 1):
        vi = full(xv0)
        rows.append(MyExpectCell(pin_tr=[x, ""], pin_oirc=[o, "", x, ""], ival=ival_of(vi),
                                 meas_types=["power_tin"], tmg_sense="non",
                                 arc_oirc=[str(y), "", "r" if xv0 == 0 else "f", ""],
                                 tmg_when_default=w, specify=""))
  #--- leakage（入力の全状態）---
  o = outs[0]
  for vi in itertools.product([0, 1], repeat=n):
    rows.append(MyExpectCell(pin_tr=[ins[0], ""], pin_oirc=[o, "", ins[0], ""], ival=ival_of(vi, leak=True),
                             meas_types=["leakage"], tmg_sense="non",
                             arc_oirc=[str(val(o, vi)), "", str(vi[0]), ""],
                             tmg_when=_when(ins, vi), specify=""))
  return rows


def fill_generated_expect(logic_dict: dict) -> list:
  """expect を持たない comb の logic に、functions から expect を作って入れる。作った logic 名を返す"""
  done = []
  for name, d in logic_dict.items():
    if d.get("logic_type") == "comb" and "expect" not in d and d.get("functions"):
      d["expect"] = gen_comb_expect(d["functions"])
      done.append(name)
  return done
