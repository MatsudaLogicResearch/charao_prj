#!/usr/bin/env python3
# -*- coding: utf-8 -*-
###############################################################################
# This file is part of charao.
#
# Modified by MATSUDA Masahiro, 2026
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
"""ISS-00369（2026-12-31 ダーマツ承認）: const（setup / hold / recovery / removal）と
min_pulse_width（2027-01-01 追加）の境界の二分探索。

従来の探索（sim_const_search="linear"）は、刻みを sim_segment_timestep_start から ratio 倍ずつ
細かくする段ごとに 1 点ずつ線形に調べ、1 点の値を決めるのに sim を 34〜50 回回していた。
本モジュールは同じ格子（lo + k × grid、k は整数）の上で二分に詰める。pass / fail の入れ替わりが
範囲の中で 1 回なら、線形と同じ点（fail の隣の pass 点）に着く。

sim には依存しない（probe を引数で受け取る）。ローカルで tests/test_const_search.py で確かめる。
"""
import math


class SearchError(RuntimeError):
  """pass 側の端が fail、または fail 側の端が pass だった（境界が探索範囲の外）"""


def segstep_equiv(width:float, grid:float, step_start:float, ratio:float) -> float:
  """今の幅（fail 側 − pass 側）に見合う「線形の段の刻み」を返す。maxstep を決めるのに使う。

  線形の段の刻み step_start × ratio^n のうち、width × ratio 以下で最大のもの（下限 grid、上限 step_start）。
  例（step_start=1 ns、ratio=0.1）：幅 12 ns → 1 ns、幅 1.2 ns → 100 ps、幅 0.12 ns → 10 ps。
  線形の 2 段目以降は前の段の刻みのおよそ 1.2 倍の幅を調べるので、同じ細かさの段と同じ刻みになる。
  """
  eps = 1e-9
  s = step_start
  while (s > width * ratio * (1 + eps)) and (s > grid * (1 + eps)):
    s = s * ratio
  return max(s, grid)


def bisect_boundary(lo:float, hi:float, grid:float, probe, step_start:float, ratio:float,
                    fail_end_pass_ok:bool=False):
  """lo（pass 側の端）から hi（fail 側の端）までを grid の格子で二分に詰め、最後の pass 点を返す。

  probe(t, segstep_eq, n) -> (ok:bool, value)
    t         : 調べる時刻（lo + direction × k × grid）
    segstep_eq: maxstep を決めるための刻み（segstep_equiv）。n=0（lo）では呼び出し側が下限を使ってよい
    n         : 何回目の sim か（0 始まり。ファイル名に使う）
    ok        : pass なら True
    value     : pass の点で残したい値（setup / hold の値など）

  戻り値 (t_pass, value_pass, n_sims)：fail の隣の pass 点
  lo が fail、または hi が pass なら、境界が範囲の外＝探索失敗として SearchError を投げる
  （2026-12-31 ダーマツ判断：エラー終了。線形の方式は lo が fail のとき黙って 0 を返していた）。

  fail_end_pass_ok=True のときは、hi が pass なら hi を答えとして返す（SearchError にしない）。
  min_pulse_width 用（2027-01-01 ダーマツ判断）：hi は「平らな部分 0」の実際に作れる最小のパルスで、
  範囲の仮の端ではない。線形の方式も 0 を候補に入れ、pass ならその値を答えにしている。
  """
  direction = 1.0 if hi >= lo else -1.0
  nmax      = int(round(abs(hi - lo) / grid))
  def t_of(k):
    #-- 2027-01-01 ダーマツ判断: 0 になるはずの点は 0.0 にする。 格子（例 0.001 × 1e-9）は 2 進で
    #   ちょうど表せず、 5 ns − 5000 × 格子 が −8.27e-25 になる。 格子の 1e-6 倍未満は 0 とみなす
    #   （本物の格子点は格子の整数倍なので巻き込まない）。
    t = lo + direction * k * grid
    return 0.0 if abs(t) < grid * 1e-6 else t

  n = 0
  ok, v = probe(t_of(0), step_start, n); n += 1
  if not ok:
    raise SearchError(f"[ERROR] ISS-00369: 探索範囲の pass 側の端 t={lo:.6e} が fail"
                      f"（fail 側の端 t={hi:.6e}）。境界が範囲の外にある")
  if nmax == 0:
    return (lo, v, n)

  k_pass, v_pass = 0, v
  ok, v = probe(t_of(nmax), step_start, n); n += 1
  if ok and fail_end_pass_ok:
    return (t_of(nmax), v, n)
  if ok:
    raise SearchError(f"[ERROR] ISS-00369: 探索範囲の fail 側の端 t={t_of(nmax):.6e} が pass"
                      f"（pass 側の端 t={lo:.6e}）。境界が範囲の外にある")
  k_fail = nmax

  while k_fail - k_pass > 1:
    k   = (k_pass + k_fail) // 2
    seq = segstep_equiv((k_fail - k_pass) * grid, grid, step_start, ratio)
    ok, v = probe(t_of(k), seq, n); n += 1
    if ok:
      k_pass, v_pass = k, v
    else:
      k_fail = k

  return (t_of(k_pass), v_pass, n)
