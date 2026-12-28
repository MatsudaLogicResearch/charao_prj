#!/usr/bin/env python3
"""kpex（KLayout-PEX）の RC 抽出ネットリストを charao で使える形へ整形する。

kpex の出力はそのままでは ngspice / charao に渡せない（ISS-00203）。
本スクリプトは以下の 5 点を機械的に整形する。

  (1) 基板ポート名の置換     : sky130_gnd -> VNB（--sub_alias / --sub_port）
  (2) .SUBCKT のポート順序   : 元の spice ネットリスト（--ref）の順に並べ替える
  (3) デバイス行の書式変換   : M -> X、W/L/AS/AD/PS/PD を scale 前提の値へ換算
  (4) 抵抗行のモデル名削除   : "Rext_1 A B 24.5 R" -> "Rext_1 A B 24.5"
  (5) 0Ω 抵抗の置換          : 0 -> --rmin（既定 1e-6。0 のままだと ngspice の行列が壊れる）

  加えて、浮いている基板ノード（VSUBS）を基板ポートへ結線する
  （kpex は VSUBS を生成するだけで結線しないため、基板容量が宙に浮く）。

Input  : kpex の出力 .spice（--in、複数指定可）
Process: 上記の整形
Output : 連結した .spice（--out）＋ 整形サマリ（標準出力）

使用例:
  python3 tools/pex2spice.py \\
    --in  run_kpex_inv16/kpex_out/inv_16_pex.spice \\
    --ref /opt/pdk/ciel/sky130/versions/f6eeac7dad085ffcc829ccfd721f7b4ce39edcf7/sky130A/libs.ref/sky130_fd_sc_hd/spice/sky130_fd_sc_hd.spice \\
    --out ./sky130_fd_sc_hd_pex.spice

詳細は docs/HOWTO_kpex.md を参照。
"""

import argparse
import os
import re
import sys
from collections import defaultdict

# --- SPICE の単位接尾辞（大文字小文字は区別しない） ---
#     MEG は M より先に判定すること
SUFFIX = [
    ("MEG", 1e6),
    ("T", 1e12), ("G", 1e9), ("K", 1e3),
    ("M", 1e-3), ("U", 1e-6), ("N", 1e-9),
    ("P", 1e-12), ("F", 1e-15), ("A", 1e-18),
]

# デバイス行のパラメータ : 名前 -> (出力名, 次元)
#   len  : 長さ（scale の 1 乗で割る）
#   area : 面積（scale の 2 乗で割る）
DEV_PARAMS = {
    "W": ("w", "len"), "L": ("l", "len"),
    "AS": ("as", "area"), "AD": ("ad", "area"),
    "PS": ("ps", "len"), "PD": ("pd", "len"),
}
# 出力する順序（元の spice ネットリストに合わせて w, l を先頭に置く）
DEV_PARAM_ORDER = ["w", "l", "as", "ad", "ps", "pd"]


def parse_value(text):
    """SPICE の数値表記（例 "0.65U"）を SI 値へ変換する。"""
    s = text.strip()
    for suf, mul in SUFFIX:
        if s.upper().endswith(suf):
            head = s[: -len(suf)]
            try:
                return float(head) * mul
            except ValueError:
                break
    return float(s)


def fmt_len(param):
    """長さパラメータを元 spice と同じ表記（例 0.65 -> "650000u"）で書く。"""
    return "%gu" % (param * 1e6)


def fmt_plain(param):
    return "%.6g" % param


def join_continuations(lines):
    """継続行（行頭 '+'）を論理行へ畳み込む。戻り値は論理行のリスト。"""
    out = []
    for raw in lines:
        line = raw.rstrip("\n")
        if line.startswith("+"):
            if not out:
                raise ValueError("継続行がファイル先頭に現れた: %r" % line)
            out[-1] = out[-1].rstrip() + " " + line[1:].strip()
        else:
            out.append(line)
    return out


def wrap_line(line, width=100):
    """長い論理行を '+' 継続行へ折り返す。"""
    if len(line) <= width:
        return [line]
    tokens = line.split()
    out, cur = [], tokens[0]
    for tok in tokens[1:]:
        if len(cur) + 1 + len(tok) > width:
            out.append(cur)
            cur = "+ " + tok
        else:
            cur += " " + tok
    out.append(cur)
    return out


def read_ref_subckts(ref_path):
    """元の spice ネットリストから {subckt 名: {"ports": [...], "lines": [...]}} を読む。

    `lines` は `.subckt` 〜 `.ends` を含む定義そのもの（--fallback_ref で複製する用）。
    """
    defs = {}
    cur = None
    with open(ref_path, encoding="utf-8", errors="replace") as fp:
        for line in join_continuations(fp.readlines()):
            low = line.lower().lstrip()
            if low.startswith(".subckt"):
                tok = line.split()
                if len(tok) >= 2:
                    cur = tok[1]
                    defs[cur] = {"ports": tok[2:], "lines": [line]}
                continue
            if cur is not None:
                defs[cur]["lines"].append(line)
                if low.startswith(".ends"):
                    cur = None
    return defs


class Stats:
    def __init__(self):
        self.subckt = []          # (cell, reordered?)
        self.dev = 0              # M -> X
        self.res = 0              # 抵抗行
        self.res_zero = 0         # 0Ω 置換
        self.cap = 0              # 容量行
        self.subs_fix = []        # VSUBS を結線したセル
        self.renamed = 0          # 基板ノード名の置換箇所
        self.reconnect = []       # (net, layer, kind, 端子数)
        self.reconnect_terms = 0  # 張り替えた端子の総数
        self.merged = 0           # 統合した 0Ω 抵抗の本数
        self.merged_nodes = 0     # 統合で消えたノード数
        self.merged_selfloop = 0  # 統合の結果 両端が同じになって落とした素子
        self.no_mesh = []         # (net, 端子数) メッシュが無く再接続できなかったネット
        self.approx = []          # (net, kind, 端子数, ノード数) 端子>ノードで近似割当した箇所
        self.lod = 0              # LOD（sa/sb/sd）を付けたデバイス数
        self.port_filled = []     # (cell, ports) kpex がポートを出さず --ref から補ったセル
        self.fallback = []        # --fallback_ref で元定義を複製したセル
        self.cap_moved = []       # (nets, 本数) 容量をメッシュノードへ張り替えた
        self.floating = []        # 容量にしか繋がらないノード（DC パス無し）
        self.nwell = []           # (cell, [元のネット名]) N ウェルを --nwell_port へ改名したセル
        self.port_added = []      # N ウェルが無く --nwell_port をつながらないポートとして足したセル
        self.kept_nets = []       # (cell, [(名前, 元の PEX 名)]) --keep_nets で付け直したネット


def convert_device(line, args, stats):
    """M 行を X 行（.subckt 呼び出し）へ変換する。"""
    tok = line.split()
    name, rest = tok[0], tok[1:]

    # ノード群 + モデル名 + パラメータ（name=value）に分解する
    nodes = []
    model = None
    params = {}
    for item in rest:
        if "=" in item:
            key, val = item.split("=", 1)
            params[key.upper()] = val
        elif model is None and len(nodes) >= 4:
            model = item
        else:
            nodes.append(item)
    if model is None:
        raise ValueError("モデル名を特定できない: %r" % line)

    out_params = {}
    for key, val in params.items():
        if key not in DEV_PARAMS:
            raise ValueError("未知のデバイスパラメータ %s: %r" % (key, line))
        out_name, dim = DEV_PARAMS[key]
        si = parse_value(val)
        scale = args.scale ** (2 if dim == "area" else 1)
        param = si / scale
        out_params[out_name] = fmt_len(param) if out_name in ("w", "l") else fmt_plain(param)

    #--- gf180: kpex は cdl 名（nfet_05v0）を出すが、ngspice モデルは nfet_06v0 だけ（--dev_map）
    model = args.dev_map_dict.get(model, model)
    body = " ".join(["X" + name[1:]] + nodes + [model])
    for key in DEV_PARAM_ORDER:
        if key in out_params:
            body += " %s=%s" % (key, out_params[key])
    #--- ISS-00206: LOD（拡散長ストレス効果）。kpex は sa/sb/sd を出さないので、
    #    必要なら cdl の値を足す。BSIM4 は SA/SB が 0 だとストレス計算をスキップする。
    if args.lod_vals:
        sa, sb, sd = args.lod_vals
        body += " sa=%s sb=%s sd=%s" % (sa, sb, sd)
        stats.lod += 1
    stats.dev += 1
    return body


def convert_resistor(line, args, stats):
    """抵抗行の末尾モデル名を削り、0Ω を rmin へ置換する。"""
    tok = line.split()
    # 末尾がモデル名（数値でない）なら削る
    if len(tok) >= 5:
        try:
            float(tok[-1])
        except ValueError:
            tok = tok[:-1]
    if len(tok) < 4:
        raise ValueError("抵抗行を解釈できない: %r" % line)
    if float(tok[3]) == 0.0:
        #--- merge モードでは値 0 のまま残し、後段の union-find でノードを統合する
        tok[3] = "0" if args.zero_mode == "merge" else args.rmin
        stats.res_zero += 1
    stats.res += 1
    return " ".join(tok[:4])


def merge_zero_nodes(lines, stats):
    """値 0 の抵抗を「ノードの同一視」として扱い、union-find で統合して行を削除する。

    1e-6Ω 等の微小抵抗で代用すると、メッシュが導通したときに
    抵抗値レンジが 9 桁になって ngspice の行列が硬くなる（`Timestep too small`）。
    短絡は短絡として畳むのが正しい。
    """
    parent = {}
    ports = set()
    for line in lines:
        tok = line.split()
        if tok and tok[0].lower() == ".subckt":
            ports.update(tok[2:])

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def rank(n):
        """代表に選ぶ優先度（大きいほど優先）：ポート名 > 主ネット名 > サブノード名。"""
        return (2 if n in ports else 0) + (1 if "." not in n else 0)

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        if rank(rb) > rank(ra):
            ra, rb = rb, ra
        parent[rb] = ra

    zeros = []
    for i, line in enumerate(lines):
        tok = line.split()
        if tok and tok[0][0].upper() == "R" and len(tok) >= 4:
            try:
                if float(tok[3]) == 0.0:
                    zeros.append(i)
                    union(tok[1], tok[2])
            except ValueError:
                pass
    if not zeros:
        return lines

    out = []
    drop = set(zeros)
    for i, line in enumerate(lines):
        if i in drop:
            continue
        tok = line.split()
        if tok and tok[0][0].upper() in ("R", "C", "X", "M") and not line.startswith("*"):
            end = 4 if tok[0][0].upper() in ("R", "C") else len(tok)
            for j in range(1, min(end, len(tok))):
                if "=" in tok[j]:
                    break
                if tok[j] in parent:
                    tok[j] = find(tok[j])
            line = " ".join(tok)
        out.append(line)
    #--- 統合で両端が同じになった抵抗・容量を落とす
    kept = []
    for line in out:
        tok = line.split()
        if tok and tok[0][0].upper() in ("R", "C") and len(tok) >= 4 and tok[1] == tok[2]:
            stats.merged_selfloop += 1
            continue
        kept.append(line)
    stats.merged += len(zeros)
    stats.merged_nodes += len({n for n in parent if find(n) != n})
    return kept


#--- kpex 0.11 はネット名を `\$19` のようにバックスラッシュでエスケープして出す。
#    ngspice は `$` を行末コメントの開始と読むことがあるので、`\$` → `n`、残りの `$` → `x` にする。
def sanitize_names(line):
    s = line.strip()
    if not s or s.startswith("*"):
        return line
    return line.replace("\\$", "n").replace("$", "x")


NWELL_NODE = re.compile(r"^(?P<net>.+)\.P\d+\.Nwell$")


def apply_nwell_port(lines, port, stats):
    """kpex は N ウェルを内部ネット（例 n19）として出し、ポートにしない。
    `.Nwell` のサブノードを持つネットを `port`（例 VNW）へ改名し、.SUBCKT のポートに足す。"""
    out, block = [], []

    def flush(block):
        if not block:
            return block
        head = block[0].split()
        ports = head[2:]
        bases = set()
        for line in block[1:]:
            for t in line.split()[1:]:
                m = NWELL_NODE.match(t)
                if m:
                    bases.add(m.group("net"))
        #--- N ウェルが小さいセル（inv_1 等）は kpex がウェルの抵抗網を作らず `.Nwell` ノードが無い。
        #    pfet の基板端子（4 番目のノード）がつながる内部ネットも N ウェルとみなす。
        #    基板がすでにポート（VDD 等）なら対象外（ポートの不足は process_file 側で扱う）。
        for line in block[1:]:
            tok = line.split()
            if len(tok) >= 6 and tok[0][0].upper() in ("X", "M") and "pfet" in tok[5].lower():
                b = tok[4].split(".")[0]
                if b not in ports:
                    bases.add(b)
        if not bases:
            return block
        clash = sorted(b for b in bases if b in ports)
        if clash:
            raise ValueError("N ウェルのネットがすでにポート %s になっている（cell=%s）。"
                             "--nwell_port の扱いを決めること" % (clash, head[1]))
        def ren(t):
            for b in bases:
                if t == b:
                    return port
                if t.startswith(b + "."):
                    return port + t[len(b):]
            return t
        new = [" ".join(head + ([port] if port not in ports else []))]
        for line in block[1:]:
            tok = line.split()
            if tok and tok[0][0].upper() in ("X", "M", "R", "C") and not line.startswith("*"):
                line = " ".join([tok[0]] + [ren(t) for t in tok[1:]])
            new.append(line)
        stats.nwell.append((head[1], sorted(bases)))
        return new

    for line in lines:
        low = line.strip().lower()
        if low.startswith(".subckt"):
            out.extend(flush(block)); block = [line.strip()]
        elif block:
            block.append(line)
            if low.startswith(".ends"):
                out.extend(flush(block)); block = []
        else:
            out.append(line)
    out.extend(flush(block))
    return out


#--- ISS-00366: kpex は GDS にラベルの無い内部ネットを n<番号> と名付ける。charao が観測する
#    内部ノード（vout_infos、例 gf180 icg の QD）を名前で引けるよう、--ref と突き合わせて戻す。
#    照合はネットにつながる MOS の (n/p, W, L, ゲートか S/D か) の組。1 つに決まらなければ止める。
def _mos_signatures(lines, ports):
    sig = defaultdict(list)
    for line in lines:
        tok = line.split()
        if not tok or tok[0][0].upper() not in ("X", "M") or line.lstrip().startswith("*"):
            continue
        pos = [t for t in tok[1:] if "=" not in t]
        kv = {t.split("=", 1)[0].lower(): t.split("=", 1)[1] for t in tok[1:] if "=" in t}
        if len(pos) < 5 or "w" not in kv or "l" not in kv:
            continue
        model = pos[4].lower()
        kind = "p" if "pfet" in model else ("n" if "nfet" in model else None)
        if kind is None:
            continue
        w = round(parse_value(kv["w"]) * 1e9)
        l = round(parse_value(kv["l"]) * 1e9)
        d, g, s_ = (n.split(".")[0] for n in pos[:3])
        sig[g].append((kind, w, l, "g"))
        for n in (d, s_):
            sig[n].append((kind, w, l, "sd"))
    return {n: tuple(sorted(v)) for n, v in sig.items() if n not in ports}


def apply_keep_nets(lines, names, ref_defs, stats):
    """--keep_nets：--ref の内部ネット名（例 QD）を、PEX の対応するネット（例 n7）へ付け直す。"""
    out, block = [], []

    def flush(block):
        if not block:
            return block
        head = block[0].split()
        cell, ports = head[1], head[2:]
        ref = ref_defs.get(cell)
        if ref is None:
            return block
        ref_sig = _mos_signatures(ref["lines"][1:], set(ref["ports"]))
        want = [n for n in names if n in ref_sig]
        if not want:
            return block
        pex_sig = _mos_signatures(block[1:], set(ports))
        bases = set()
        for line in block[1:]:
            for t in line.split()[1:]:
                if "=" not in t:
                    bases.add(t.split(".")[0])
        ren = {}
        for name in want:
            if name in bases:
                raise ValueError("--keep_nets %s：PEX にすでに同名のネットがある（cell=%s）" % (name, cell))
            cand = [n for n, sg in pex_sig.items() if sg == ref_sig[name]]
            same = [n for n, sg in ref_sig.items() if sg == ref_sig[name]]
            if len(cand) != 1 or len(same) != 1:
                raise ValueError("--keep_nets %s：PEX のネットが 1 つに決まらない（cell=%s、候補 %s、"
                                 "--ref で同じ組のネット %s）" % (name, cell, cand, same))
            ren[cand[0]] = name

        def rn(t):
            b, dot, rest = t.partition(".")
            return ren[b] + dot + rest if b in ren else t

        new = [block[0]]
        for line in block[1:]:
            tok = line.split()
            if tok and tok[0][0].upper() in ("X", "M", "R", "C") and not line.lstrip().startswith("*"):
                line = " ".join([tok[0]] + [t if "=" in t else rn(t) for t in tok[1:]])
            new.append(line)
        stats.kept_nets.append((cell, sorted((v, k) for k, v in ren.items())))
        return new

    for line in lines:
        low = line.strip().lower()
        if low.startswith(".subckt"):
            out.extend(flush(block)); block = [line.strip()]
        elif block:
            block.append(line)
            if low.startswith(".ends"):
                out.extend(flush(block)); block = []
        else:
            out.append(line)
    out.extend(flush(block))
    return out


def process_file(path, ref_ports, ref_defs, args, stats):
    with open(path, encoding="utf-8", errors="replace") as fp:
        lines = join_continuations(fp.readlines())
    if args.sanitize:
        lines = [sanitize_names(l) for l in lines]
    if args.nwell_port:
        lines = apply_nwell_port(lines, args.nwell_port, stats)

    #--- --fallback_nodev：kpex がデバイスを 1 つも出さなかったセル（gf180 の antenna / fill 等）。
    #    kpex 0.11.1 はダイオードを抽出しない（antenna のダイオード 2 個が消える）うえ、
    #    fill は N ウェルの形状が容量だけにつながる浮きノードとして残る。--ref の定義をそのまま使う。
    nodev = set()
    _cur, _ndev = None, 0
    for _l in lines:
        _t = _l.split()
        if not _t or _l.lstrip().startswith("*"):
            continue
        if _t[0].lower() == ".subckt":
            _cur, _ndev = _t[1], 0
        elif _t[0].lower().startswith(".ends"):
            if _cur is not None and _ndev == 0:
                nodev.add(_cur)
            _cur = None
        elif _t[0][0].upper() in ("M", "X") and _cur is not None:
            #--- MOS だけを数える。antenna は kpex がダイオードを 2 個中 1 個しか出さず、
            #    端子も浮くので、ダイオードしか無いセルも --ref の定義を使う
            _ndev += 1

    out = []
    cell = None
    subs_nodes = set()   # 現 subckt 内で見た VSUBS 系ノード
    port_names = []
    skip_until_ends = False   # --fallback_ref で元定義に差し替えた subckt の本体を読み飛ばす

    for line in lines:
        stripped = line.strip()

        # --- コメント・空行はそのまま ---
        if not stripped or stripped.startswith("*"):
            if not skip_until_ends:
                out.append(line)
            continue

        #--- --fallback_ref で差し替えた subckt は .ends まで読み飛ばす
        if skip_until_ends:
            if stripped.lower().startswith(".ends"):
                skip_until_ends = False
            continue

        # --- (1) 基板ポート名の置換（全行が対象） ---
        new_line, n = re.subn(r"(?<![\w.$])%s(?![\w.$])" % re.escape(args.sub_alias),
                              args.sub_port, line)
        stats.renamed += n
        line = new_line
        stripped = line.strip()
        head = stripped.split()[0]

        if stripped.lower().startswith(".subckt"):
            tok = stripped.split()
            cell = tok[1]
            port_names = tok[2:]
            subs_nodes = set()
            # --- (2) ポート順序を元 spice に合わせる ---
            reordered = False
            if args.fallback_nodev and cell in nodev and cell in ref_defs:
                stats.fallback.append(cell)
                out.extend(ref_defs[cell]["lines"])
                skip_until_ends = True
                continue
            if cell in ref_ports:
                want = ref_ports[cell]
                #--- kpex がポートを 1 つも出さないセルがある（fill / tap の 9 セル）。
                #    元定義が空（.subckt 〜 .ends のみ＝トランジスタ 0 個）で、
                #    ピン形状が無いため kpex が top_lvl_pins を立てられないもの。
                #    既定は **--ref のポートを補って寄生を残す**。
                #    --fallback_ref なら **元定義をそのまま複製**する。
                if not port_names:
                    if args.fallback_ref:
                        stats.fallback.append(cell)
                        out.extend(ref_defs[cell]["lines"])
                        skip_until_ends = True
                        continue
                    stats.port_filled.append((cell, list(want)))
                    port_names = list(want)
                elif (args.nwell_port and set(port_names) <= set(want)
                      and set(want) - set(port_names) == {args.nwell_port}):
                    #--- N ウェルを持たないセル（antenna / fill 等）：--ref にある VNW を
                    #    どこにもつながらないポートとして足す
                    stats.port_added.append(cell)
                    port_names = port_names + [args.nwell_port]
                if sorted(want) != sorted(port_names):
                    raise ValueError(
                        "ポート集合が元 spice と一致しない\n"
                        "  cell = %s\n  kpex = %s\n  ref  = %s" % (cell, port_names, want))
                if want != port_names:
                    port_names = want
                    reordered = True
            elif not args.allow_missing_ref:
                raise ValueError("元 spice に %s が見つからない（--allow_missing_ref で無視可）" % cell)
            stats.subckt.append((cell, reordered))
            out.append(".SUBCKT %s %s" % (cell, " ".join(port_names)))
            continue

        if stripped.lower().startswith(".ends"):
            # --- 浮いている基板ノードを結線する ---
            floating = sorted(n for n in subs_nodes if n not in port_names)
            #--- 結線先は **そのセルが実際に持つポート**から選ぶ。
            #    `--sub_port`（既定 VNB）を持たないセルがある（tap 系＝ポートが
            #    VGND / VPWR だけ等）。そこへ畳むと結線先自体が浮きノードになる。
            if args.sub_port in port_names:
                tie = args.sub_port
            else:
                gnd = [p for p in port_names if p.upper() in ("VGND", "VSS", "GND")]
                tie = gnd[0] if gnd else (port_names[0] if port_names else args.sub_port)
            for node in floating:
                #--- merge モードでは値 0 で出し、union-find で結線先へ畳む
                val = "0" if args.zero_mode == "merge" else args.rmin
                out.append("R%s_fix %s %s %s" % (node.lower(), node, tie, val))
                stats.subs_fix.append((cell, node, tie))
            out.append(stripped)
            cell = None
            continue

        #--- kpex 0.11 はデバイスを最初から X 行（w=/l=/as=… 付き）で出す。M 行と同じ扱いにする
        if head[0].upper() == "M" or (head[0].upper() == "X" and "=" in stripped):
            body = convert_device(stripped, args, stats)
        elif head[0].upper() == "R":
            body = convert_resistor(stripped, args, stats)
        elif head[0].upper() == "C":
            stats.cap += 1
            body = stripped
        else:
            body = stripped

        for node in body.split()[1:4]:
            if node.upper().startswith(args.subs_node.upper()):
                subs_nodes.add(node)
        out.append(body)

    return out


#--- ISS-00205: デバイス端子を抵抗メッシュのノードへ張り替える ────────────────
#    kpex はメッシュを正しく作る（`<net>.P<n>.<layer>` がデバイス端子）が、
#    デバイスは元のネット名に付いたままなので、抵抗が電流経路に入らない。

P_NODE = re.compile(r"^(?P<net>[^.]+)\.P(?P<idx>\d+)\.(?P<layer>\d+)$")


def _device_kind(model):
    """モデル名からデバイス種別を推定する（pfet / nfet / その他はモデル名そのまま）。"""
    low = model.lower()
    for kind in ("pfet", "nfet"):
        if kind in low:
            return kind
    return low


def reconnect_devices(lines, args, stats):
    """`.P*` ノードへデバイス端子を割り当て直す。lines は論理行のリスト。"""
    ports = []
    pools = {}          # (net, layer) -> [node, ...]
    devices = []        # (行番号, tokens, model, kind)
    for i, line in enumerate(lines):
        tok = line.split()
        if not tok:
            continue
        if tok[0].lower() == ".subckt":
            ports = tok[2:]
        elif tok[0][0].upper() == "R":
            for node in tok[1:3]:
                m = P_NODE.match(node)
                if m:
                    pools.setdefault((m.group("net"), m.group("layer")), set()).add(node)
        elif tok[0][0].upper() == "X":
            model = next((t for t in tok[5:] if "=" not in t), tok[5])
            devices.append((i, tok, model, _device_kind(model)))
    if not devices:
        return lines
    pools = {k: sorted(v, key=lambda n: int(P_NODE.match(n).group("idx"))) for k, v in pools.items()}

    #--- 端子の要求を集計する。d/g/s の 3 端子のみ（bulk はメッシュを持たない）
    want = defaultdict(list)          # (net, kind) -> [(行番号, 端子位置), ...]
    for i, tok, _model, kind in devices:
        for pos in (1, 2, 3):
            want[(tok[pos], kind)].append((i, pos))

    #--- 層 → デバイス種別の対応を、曖昧さの無いネットから学習する
    #    （例：VPWR には pMOS の端子しか無く、層プールも 1 つ → その層は pMOS 側）
    layer_kind = {}
    for net in {n for n, _k in want}:
        kinds = {k for n, k in want if n == net}
        layers = [l for (nn, l) in pools if nn == net]
        if len(kinds) == 1 and len(layers) == 1:
            layer_kind.setdefault(layers[0], kinds.pop())

    assigned = 0
    for net in sorted({n for n, _k in want}):
        layers = sorted(l for (nn, l) in pools if nn == net)
        if not layers:
            #--- メッシュを持たないネット。bulk（VPB/VNB）のほか、
            #    **kpex がポート以外のネットの抵抗を抽出しない**ため内部ネットが該当する。
            #    黙って飛ばすと「再接続できた」と誤読するので必ず集計して報告する。
            n_term = sum(len(v) for (nn, _k), v in want.items() if nn == net)
            if net not in ports:
                stats.no_mesh.append((net, n_term))
            continue
        kinds = sorted({k for n, k in want if n == net})
        #--- 層が 1 つしか無いネット（ゲート側など）は全種別で 1 プールを共有する
        if len(layers) == 1:
            groups = [(kinds, layers[0], [t for k in kinds for t in want[(net, k)]])]
        else:
            #--- 種別ごとに使う層を決める
            use = {}
            for kind in kinds:
                cand = [l for l in layers if layer_kind.get(l) == kind]
                if len(cand) != 1:
                    #--- 学習で決まらなければ要求数とプール数の一致で決める
                    cand = [l for l in layers
                            if len(pools[(net, l)]) == len(want[(net, kind)])
                            and l not in use.values()]
                if len(cand) != 1:
                    raise ValueError(
                        "端子とメッシュ層の対応を決められない（net=%s kind=%s 層候補=%s）。"
                        "--reconnect を外すか、層の割当を確認すること" % (net, kind, layers))
                use[kind] = cand[0]
            groups = [([k], use[k], want[(net, k)]) for k in kinds]

        for kinds_here, layer, terms in groups:
            pool = list(pools[(net, layer)])
            kind = "+".join(kinds_here)
            #--- 端子数 > ノード数は正常：内部ネットでは複数の端子が同じ拡散ノードを
            #    共有する（例 buf_1 の内部ネットは端子 2・ノード 1＝両方が同じ点）。
            #    その場合はノードを使い回す。**どの端子がどのノードかは SPICE 側に
            #    情報が無いので割り当ては近似**になるため、必ず警告を出す。
            if len(pool) > len(terms):
                raise ValueError(
                    "メッシュノードが端子より多い（net=%s kind=%s 端子=%d ノード=%d）"
                    % (net, kind, len(terms), len(pool)))
            if len(pool) < len(terms):
                stats.approx.append((net, kind, len(terms), len(pool)))
                pool = [pool[i % len(pool)] for i in range(len(terms))]
            if args.reconnect_order == "reverse":
                pool.reverse()
            for (i, pos), node in zip(terms, pool):
                tok = lines[i].split()
                tok[pos] = node
                lines[i] = " ".join(tok)
                assigned += 1
            stats.reconnect.append((net, layer, kind, len(terms)))
    stats.reconnect_terms += assigned

    #--- ⚠️ 容量も張り替える。kpex は容量を **元のネット名**へ貼り、抵抗だけが
    #    ネットをサブノードへ分割する。デバイスだけ張り替えると、内部ネットの
    #    素のネット名（例 `$7`）が **容量にしか繋がらない浮きノード**になり、
    #    ngspice が `singular matrix: check node ...` で DC 動作点に失敗する
    #    （xor3_4 で実際に発生）。ポートは外部接続があるので対象外。
    #    どのメッシュノードに属するかの情報は無いので **1 点へ集約する近似**だが、
    #    標準セル単体では τ が transition の 400〜600 分の 1 で影響しない（ISS-00202）。
    anchor = {}
    for (net, _layer), pool in pools.items():
        if net in ports:
            continue
        if net not in anchor:
            anchor[net] = pool[0]
    moved = 0
    for i, line in enumerate(lines):
        tok = line.split()
        if not tok or tok[0][0].upper() != "C" or len(tok) < 4:
            continue
        changed = False
        for j in (1, 2):
            if tok[j] in anchor:
                tok[j] = anchor[tok[j]]
                changed = True
        if changed:
            lines[i] = " ".join(tok)
            moved += 1
    if moved:
        stats.cap_moved.append((sorted(anchor), moved))
    return lines


def check_floating(lines, stats):
    """容量にしか繋がらないノード（＝DC パスが無い）を検出して報告する。

    `singular matrix` は ngspice の警告としてしか出ず、charao 側では
    `.meas` 失敗としてしか見えないため、ネットリスト段階で拾う。
    """
    ports = set()
    inR = set(); inC = set(); inX = set()
    for line in lines:
        tok = line.split()
        if not tok:
            continue
        head = tok[0][0].upper()
        if tok[0].lower() == ".subckt":
            ports.update(tok[2:])
        elif head == "R" and len(tok) >= 3:
            inR.update(tok[1:3])
        elif head == "C" and len(tok) >= 3:
            inC.update(tok[1:3])
        elif head == "X":
            inX.update(tok[1:5])
    bad = sorted(n for n in inC if n not in inR and n not in inX and n not in ports)
    if bad:
        stats.floating.extend(bad)
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="kpex の RC 抽出ネットリストを charao 用に整形する")
    ap.add_argument("--in", dest="inputs", nargs="+", required=True,
                    help="kpex の出力 .spice（複数指定すると 1 ファイルへ連結する）")
    ap.add_argument("--out", required=True, help="出力 .spice")
    ap.add_argument("--ref", help="元の spice ネットリスト（.SUBCKT のポート順の基準）")
    ap.add_argument("--sub_alias", default="sky130_gnd",
                    help="kpex が付ける基板ポート名（既定 sky130_gnd）")
    ap.add_argument("--sub_port", default="VNB",
                    help="置き換え後の基板ポート名（既定 VNB）")
    ap.add_argument("--subs_node", default="VSUBS",
                    help="kpex が生成する浮いた基板ノード名（既定 VSUBS）")
    ap.add_argument("--rmin", default="1e-6",
                    help="0Ω 抵抗の置換値と結線抵抗の値（既定 1e-6。--zero_mode resistor のとき有効）")
    ap.add_argument("--zero_mode", choices=["resistor", "merge"], default="resistor",
                    help="0Ω 抵抗の扱い。resistor＝--rmin の微小抵抗で代用（既定）／"
                         "merge＝union-find でノードを統合する。"
                         "**--reconnect と併用するときは merge が必須**"
                         "（メッシュが導通すると微小抵抗が行列を硬くし `Timestep too small` になる）")
    ap.add_argument("--scale", type=float, default=1e-6,
                    help="config_lib.jsonc / all.spice の .option scale（既定 1e-6）")
    ap.add_argument("--allow_missing_ref", action="store_true",
                    help="--ref に無い subckt があってもエラーにしない（ポート順は kpex のまま）")
    ap.add_argument("--fallback_ref", action="store_true",
                    help="kpex がポートを 1 つも出さないセル（fill / tap 等）で、"
                         "**元 spice の定義をそのまま複製**する。"
                         "既定は --ref のポートを補って kpex の寄生を残す")
    ap.add_argument("--reconnect", action="store_true",
                    help="デバイス端子を抵抗メッシュの `<net>.P<n>.<layer>` ノードへ張り替える"
                         "（ISS-00205。既定 off ＝ kpex の出力どおり＝抵抗が電流経路に入らない）")
    #--- ISS-00206: kpex も spice/ 版も sa/sb/sd を持たないため LOD が無効になっている。
    #    cdl（SkyWater 純正）は全セル一律 sa=0.265 sb=0.265 sd=0.28 を持つ。
    #    足すと pMOS が強く・nMOS が弱くなる（ku0 の符号が逆）ため、
    #    orig .lib がどちらで作られたか未確定のうちは既定 off とする。
    ap.add_argument("--lod", default="",
                    help="LOD（拡散長ストレス）の sa,sb,sd をカンマ区切りで与える"
                         "（例 --lod 0.265,0.265,0.28。sky130 の cdl 値）。"
                         "未指定なら付けない＝BSIM4 はストレス計算をスキップする（ISS-00206）")
    ap.add_argument("--reconnect_order", choices=["index", "reverse"], default="index",
                    help="--reconnect で端子へノードを割り当てる順序。並び順の任意性が"
                         "結果に効くかを見るために reverse を用意している（既定 index）")
    #--- gf180 対応（2026-12-28、ISS-00336）
    ap.add_argument("--dev_map", default="",
                    help="デバイスのモデル名の置き換え（例 nfet_05v0=nfet_06v0,pfet_05v0=pfet_06v0）。"
                         "gf180 は kpex が cdl 名を出すが ngspice モデルは 06v0 だけ")
    ap.add_argument("--nwell_port", default="",
                    help="kpex が内部ネットにした N ウェル（`.Nwell` のサブノードを持つネット）を"
                         "このポート名へ改名し、.SUBCKT に足す（gf180 は VNW）")
    ap.add_argument("--fallback_nodev", action="store_true",
                    help="kpex がデバイスを 1 つも出さなかったセル（antenna / fill 等）は "
                         "--ref の定義をそのまま使う（kpex 0.11.1 はダイオードを抽出しない）")
    ap.add_argument("--keep_nets", default="",
                    help="--ref の内部ネット名（カンマ区切り、例 QD）を PEX の対応するネットへ付け直す。"
                         "MOS のつながりで照合し、1 つに決まらなければ止める（ISS-00366）")
    ap.add_argument("--sanitize", action="store_true",
                    help="kpex 0.11 のネット名 `\\$19` 等を `n19` へ、残りの `$` を `x` へ置き換える")
    args = ap.parse_args(argv)

    args.dev_map_dict = {}
    for pair in [p for p in args.dev_map.split(",") if p.strip()]:
        if "=" not in pair:
            print("[ERR] --dev_map は 旧=新 をカンマ区切りで指定する: %r" % args.dev_map, file=sys.stderr)
            return 1
        a, b = pair.split("=", 1)
        args.dev_map_dict[a.strip()] = b.strip()

    args.lod_vals = None
    if args.lod:
        parts = [x.strip() for x in args.lod.split(",")]
        if len(parts) != 3:
            print("[ERR] --lod は sa,sb,sd の 3 値をカンマ区切りで指定する: %r" % args.lod,
                  file=sys.stderr)
            return 1
        try:
            [float(x) for x in parts]
        except ValueError:
            print("[ERR] --lod の値が数値でない: %r" % args.lod, file=sys.stderr)
            return 1
        args.lod_vals = parts

    ref_defs = read_ref_subckts(args.ref) if args.ref else {}
    ref_ports = {k: v["ports"] for k, v in ref_defs.items()}
    if args.ref and not ref_ports:
        print("[ERR] --ref から .subckt を 1 つも読めなかった: %s" % args.ref, file=sys.stderr)
        return 1
    if not args.ref and not args.allow_missing_ref:
        print("[ERR] --ref が未指定。ポート順を揃えないなら --allow_missing_ref を付けること",
              file=sys.stderr)
        return 1

    stats = Stats()
    body = []
    for path in args.inputs:
        if not os.path.exists(path):
            print("[ERR] 入力が無い: %s" % path, file=sys.stderr)
            return 1
        try:
            lines = process_file(path, ref_ports, ref_defs, args, stats)
            #--- 順序が重要：先に統合すると短絡された `.P*` ノードが畳まれ、
            #    端子とメッシュノードの対応が取れなくなる。再接続してから統合する。
            if args.reconnect:
                lines = reconnect_devices(lines, args, stats)
            if args.zero_mode == "merge":
                lines = merge_zero_nodes(lines, stats)
            if args.keep_nets:
                lines = apply_keep_nets(lines, [n.strip() for n in args.keep_nets.split(",") if n.strip()],
                                        ref_defs, stats)
            check_floating(lines, stats)
            body.extend(lines)
        except ValueError as exc:
            print("[ERR] %s: %s" % (path, exc), file=sys.stderr)
            return 1

    wrapped = []
    for line in body:
        wrapped.extend(wrap_line(line) if line.strip() and not line.startswith("*") else [line])
    with open(args.out, "w", encoding="utf-8") as fp:
        fp.write("\n".join(wrapped).rstrip("\n") + "\n")

    # --- 整形サマリ ---
    print("[INF] output          : %s" % args.out)
    print("[INF] scale           : %g (len /scale, area /scale^2)" % args.scale)
    n_re = sum(1 for _c, r in stats.subckt if r)
    print("[INF] subckt          : %d cell(s)  (port order reordered : %d)"
          % (len(stats.subckt), n_re))
    print("[INF] device M -> X   : %d" % stats.dev)
    if args.zero_mode == "merge":
        print("[INF] resistor        : %d (zero-ohm merged : %d -> %d node(s) collapsed, "
              "self-loop dropped : %d)"
              % (stats.res, stats.merged, stats.merged_nodes, stats.merged_selfloop))
    else:
        print("[INF] resistor        : %d (zero-ohm replaced by %s : %d)"
              % (stats.res, args.rmin, stats.res_zero))
    print("[INF] capacitor       : %d" % stats.cap)
    if stats.port_filled:
        print("[WARN] no port from kpex : %d cell(s) -> ports taken from --ref (parasitics kept)"
              % len(stats.port_filled))
        print("[WARN]   %s" % " ".join(c for c, _p in stats.port_filled))
    if stats.fallback:
        print("[WARN] fallback to ref   : %d cell(s) -> original definition copied verbatim"
              % len(stats.fallback))
        print("[WARN]   %s" % " ".join(stats.fallback))
    if stats.cap_moved:
        nets = sorted({n for ns, _c in stats.cap_moved for n in ns})
        total = sum(c for _ns, c in stats.cap_moved)
        print("[INF] cap re-anchored : %d line(s) on %d internal net(s)" % (total, len(nets)))
    if stats.floating:
        print("[WARN] floating node    : %d node(s) reachable only through capacitors"
              % len(stats.floating))
        print("[WARN]   %s" % " ".join(stats.floating[:12]))
        print("[WARN]   ngspice は `singular matrix` で DC 動作点に失敗する")
    if args.lod_vals:
        print("[INF] LOD             : sa=%s sb=%s sd=%s applied to %d device(s)"
              % (args.lod_vals[0], args.lod_vals[1], args.lod_vals[2], stats.lod))
    print("[INF] %-6s -> %-6s: %d node(s) renamed" % (args.sub_alias, args.sub_port, stats.renamed))
    if args.dev_map_dict:
        print("[INF] dev_map         : %s" % ", ".join("%s->%s" % kv for kv in args.dev_map_dict.items()))
    if args.nwell_port:
        print("[INF] nwell -> %-6s : %d cell(s)  %s" % (args.nwell_port, len(stats.nwell),
              " ".join("%s(%s)" % (c, ",".join(b)) for c, b in stats.nwell[:6])))
    if stats.port_added:
        print("[WARN] %s added (no nwell) : %d cell(s)  %s" % (args.nwell_port, len(stats.port_added),
              " ".join(c.split("__")[-1] for c in stats.port_added)))
    if args.keep_nets:
        print("[INF] keep_nets       : %d cell(s)  %s" % (len(stats.kept_nets),
              " ".join("%s(%s)" % (c.split("__")[-1], ",".join("%s<-%s" % p for p in m))
                       for c, m in stats.kept_nets)))
    if args.reconnect:
        print("[INF] reconnect      : %d terminals (order=%s)"
              % (stats.reconnect_terms, args.reconnect_order))
        #--- セル数が多いと 1 行/ネットでは埋まるので層×種別で集約する
        agg = defaultdict(lambda: [0, 0])
        for _net, layer, kind, n in stats.reconnect:
            agg[(layer, kind)][0] += 1
            agg[(layer, kind)][1] += n
        for (layer, kind), (nets, terms) in sorted(agg.items()):
            print("[INF]   layer %-3s -> %-10s : %5d net(s) / %6d terminal(s)"
                  % (layer, kind, nets, terms))
        if stats.approx:
            print("[WARN] approximate map  : %d net(s) have more terminals than mesh nodes"
                  % len(stats.approx))
            for net, kind, nt, nn in stats.approx:
                print("[WARN]   %-8s %-5s : %d terminal(s) -> %d node(s) (shared diffusion; "
                      "assignment is a guess)" % (net, kind, nt, nn))
        if stats.no_mesh:
            total = sum(n for _net, n in stats.no_mesh)
            print("[WARN] no resistance mesh : %d net(s) / %d terminal(s) left on the plain net"
                  % (len(stats.no_mesh), total))
            print("[WARN]   %s" % " ".join("%s(%d)" % (net, n) for net, n in stats.no_mesh))
            print("[WARN]   kpex はポート以外のネットの抵抗を抽出しない（内部ネットは寄生 R 無し）")
    if stats.subs_fix:
        #--- セル数が多いと 1 行/セルでは埋まるので集約する
        by_tie = defaultdict(list)
        for cell, node, tie in stats.subs_fix:
            by_tie[(node, tie)].append(cell)
        for (node, tie), cells in sorted(by_tie.items()):
            print("[INF] substrate tie   : %s -> %s  (%d cell(s))" % (node, tie, len(cells)))
    else:
        print("[INF] substrate tie   : none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
