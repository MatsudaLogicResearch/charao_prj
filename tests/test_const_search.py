"""
tests/test_const_search.py

ISS-00369: const の境界探索（二分）を、従来の線形の探索と疑似の probe で比べる。
ngspice 不要・numpy 不要。

実行方法:
    cd <charao_prj>
    python3 tests/test_const_search.py        # pytest が無い環境
    pytest tests/test_const_search.py -v      # pytest がある環境
"""
import math
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "charao", "script"))
from const_search import bisect_boundary, segstep_equiv, SearchError   # noqa: E402

#-- gf180 の config_lib.jsonc と同じ（time_mag=1e-9 を掛けた秒）
STEP_START = 1.0e-9
RATIO      = 0.1
GRID       = 1.0e-12


def _arange(start, stop, step):
  """np.arange と同じ要素（長さ ceil((stop-start)/step)、値 start + i*step）"""
  n = max(0, int(math.ceil((stop - start) / step)))
  return [start + i * step for i in range(n)]


def linear_search(seg_start, seg_end, probe):
  """charao_run.py runSpiceConstSingle の掃引ループ（1584〜1664 行）を写したもの。
  removal / LAT removal は direction=+1 の同じ形。戻り値 (t_pass, value_pass, n_sims)"""
  direction   = 1.0 if seg_end >= seg_start else -1.0
  segstep     = STEP_START
  tsweep_pass = seg_start
  v_pass      = None
  n           = 0
  while segstep >= GRID:
    for tsweep in _arange(seg_start, seg_end, direction * segstep):
      ok, v = probe(tsweep, segstep, n); n += 1
      if not ok:
        break
      tsweep_pass, v_pass = tsweep, v
    if segstep <= GRID:
      break
    segstep_old = segstep
    segstep     = segstep * RATIO
    seg_start   = tsweep_pass - 2.0 * direction * segstep
    seg_end     = tsweep_pass + 1.0 * direction * segstep_old
  return (tsweep_pass, v_pass, n)


def make_probe(lo, boundary, direction):
  """lo から見て boundary より手前が pass、以降が fail。value は t そのもの"""
  def probe(t, seq, n):
    return (direction * (t - boundary) < 0.0, t)
  return probe


def _k(t, lo):
  return int(round(abs(t - lo) / GRID))


def run_compare(n_case=1000, seed=369):
  rnd = random.Random(seed)
  rows = []
  for i in range(n_case):
    direction = 1.0 if i % 2 == 0 else -1.0
    width     = rnd.uniform(3.0e-9, 15.0e-9)                 # 探索範囲（実測 7〜12 ns 前後）
    lo        = rnd.uniform(-20.0e-9, 20.0e-9)
    hi        = lo + direction * width
    #-- 境界は範囲の内側（両端から 2 ps 以上離す）。格子点と重ならないよう 0.5 ps ずらす
    kb        = rnd.randint(2, int(width / GRID) - 2)
    boundary  = lo + direction * (kb + 0.5) * GRID
    probe     = make_probe(lo, boundary, direction)
    tb, vb, nb = bisect_boundary(lo, hi, GRID, probe, STEP_START, RATIO)
    tl, vl, nl = linear_search(lo, hi, probe)
    rows.append((direction, width, kb, _k(tb, lo), _k(tl, lo), nb, nl))
  return rows


#------------------------------------------------------------------------- tests
def test_二分と線形が同じ点に着く():
  rows = run_compare()
  bad = [r for r in rows if not (r[3] == r[4] == r[2])]
  assert not bad, f"一致しない {len(bad)} 件 例 {bad[:3]}"


def test_二分の回数は線形以下():
  rows = run_compare()
  bad = [r for r in rows if r[5] > r[6]]
  assert not bad, f"二分の方が多い {len(bad)} 件 例 {bad[:3]}"


def test_最初の点が_fail_はエラー():
  lo, hi = 0.0, 10.0e-9
  seen = []
  probe = lambda t, s, n: (seen.append(n), (False, t))[1]
  try:
    bisect_boundary(lo, hi, GRID, probe, STEP_START, RATIO)
  except SearchError as e:
    assert "pass 側の端" in str(e) and seen == [0]
    return
  assert False, "SearchError が出ない"


def test_範囲がすべて_pass_はエラー():
  lo, hi = 0.0, 10.0e-9
  probe = lambda t, s, n: (True, t)
  try:
    bisect_boundary(lo, hi, GRID, probe, STEP_START, RATIO)
  except SearchError as e:
    assert "ISS-00369" in str(e)
    return
  assert False, "SearchError が出ない"


def test_mpw_fail_側の端の_pass_は答え():
  #-- min_pulse_width: 5 ns → 0 を探し、0（平らな部分 0）が pass ならその点を答えにして 2 本で終わる
  lo, hi = 5.0e-9, 0.0
  seen = []
  probe = lambda t, s, n: (seen.append(t), (True, t))[1]
  t, v, n = bisect_boundary(lo, hi, GRID, probe, STEP_START, RATIO, fail_end_pass_ok=True)
  assert t == hi and v == hi and n == 2 and seen == [lo, hi]


def test_mpw_でも_pass_側の端の_fail_はエラー():
  probe = lambda t, s, n: (False, t)
  try:
    bisect_boundary(5.0e-9, 0.0, GRID, probe, STEP_START, RATIO, fail_end_pass_ok=True)
  except SearchError as e:
    assert "pass 側の端" in str(e)
    return
  assert False, "SearchError が出ない"


def test_mpw_境界が中にあれば線形と同じ点():
  #-- fail_end_pass_ok=True でも、境界が範囲の中なら既定と同じ答え
  lo, hi, b = 5.0e-9, 0.0, 0.2873e-9
  probe = make_probe(lo, b, -1.0)
  r0 = bisect_boundary(lo, hi, GRID, probe, STEP_START, RATIO)
  r1 = bisect_boundary(lo, hi, GRID, probe, STEP_START, RATIO, fail_end_pass_ok=True)
  assert r0 == r1 and _k(r1[0], lo) == _k(linear_search(lo, hi, probe)[0], lo)


def test_0_になるはずの点は_0_ちょうど():
  #-- mpw: 5 ns → 0 の fail 側の端（浮動小数のままだと −8.27e-25）
  seen = []
  probe = lambda t, s, n: (seen.append(t), (True, t))[1]
  t, v, n = bisect_boundary(5.0 * 1e-9, 0.0, 0.001 * 1e-9, probe, STEP_START, RATIO, fail_end_pass_ok=True)
  assert seen[1] == 0.0 and t == 0.0 and v == 0.0
  #-- 0 をまたぐ範囲：−5 ns から +5 ns、境界 +0.0005 ns → 途中で 0 付近を調べる
  seen = []
  probe = lambda t, s, n: (seen.append(t), (t < 0.5e-12, t))[1]
  t, v, n = bisect_boundary(-5.0 * 1e-9, 5.0 * 1e-9, 0.001 * 1e-9, probe, STEP_START, RATIO)
  near0 = [x for x in seen if abs(x) < 1e-13]
  assert near0 == [0.0] and t == 0.0, (near0, t)


def test_segstep_equiv():
  f = lambda w: segstep_equiv(w, GRID, STEP_START, RATIO)
  assert math.isclose(f(12e-9),  1e-9)
  assert math.isclose(f(1.2e-9), 1e-10)
  assert math.isclose(f(1.0e-9), 1e-10)
  assert math.isclose(f(0.12e-9), 1e-11)
  assert math.isclose(f(2e-12),  1e-12)


def test_n_は_0_から連番():
  seen = []
  probe = lambda t, s, n: (seen.append(n), (t < 5.0005e-9, t))[1]
  bisect_boundary(0.0, 10.0e-9, GRID, probe, STEP_START, RATIO)
  assert seen == list(range(len(seen)))


#------------------------------------------------------------------------- main
if __name__ == "__main__":
  tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
  fail = 0
  for name, fn in tests:
    try:
      fn(); print(f"PASS {name}")
    except AssertionError as e:
      fail += 1; print(f"FAIL {name}: {e}")
  rows = run_compare()
  for d in (1.0, -1.0):
    sub = [r for r in rows if r[0] == d]
    nb  = sorted(r[5] for r in sub); nl = sorted(r[6] for r in sub)
    print(f"向き {'+' if d > 0 else '-'}：{len(sub)} 件、一致 {sum(1 for r in sub if r[3] == r[4] == r[2])} 件、"
          f"回数 二分 {nb[0]}〜{nb[-1]} 回 ／ 線形 {nl[0]}〜{nl[-1]} 回")
  sys.exit(1 if fail else 0)
