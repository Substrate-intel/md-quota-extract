# -*- coding: utf-8 -*-
"""辽宁2017定额正式解析器：span 坐标归位 + 跨页「续前」合并 + 章号提取.

忠实层口径（爪哥定调 2026-11-29）：站点=印刷体数字分身，照录「综合费用」一行，
不拆管理费/利润。清单编号/定额编号双编码均照录。

表式特征（实测 1653 页房建合订册）：
- 编码行 = 定额编号(\\d-\\d) 横坐标即列中心；上方一行为清单编号(6位)
- 列数 3~5：列中心 282/376/471 或 247/307/367/427/487（间隔 94 或 60）
- 费用 5 行：综合单价/人工费/材料费/机械费/综合费用(元)
- 守恒：综合单价 = 人工+材料+机械+综合费用
- 「续前」页：有编码行+消耗量、无费用行 → 按编码合并到上一页子目

列结构以**原书矢量表格线**为唯一权威（坑148~163，逐条见代码内注释）：
- 坑155 竖线处切分字符（相邻列被并成一个 span，字距与词内无异）
- 坑156 括号消耗量 span 剔除（原书（10.800）被拆成 ( 与 )）
- 坑157 左侧标签区参数名决定下一行取值是否进名称
- 坑158 名称内嵌数字用边界间隙判据（不用起点差，起点差把整串宽度算进去）
- 坑159 PUA U+E788 → φ 字形归一（全平台 484 处）
- 坑160 续前页无费用行时表头区右界三级回退
- 坑161 工作内容里的 (5-49)/(5-50) 不得当编码行（须在清单编号行之下）
- 坑162 末列居中长文本按中心点归列，并剔除向右溢出的邻格文字
- 坑163 表头「规格」在无其他名称层且下一行纯档位时是参数名，须保留并收其取值
- 坑164 「计量单位：见表」就地解析：表头最后一行的分列/全宽单位行识别（三判据）+ 跨列纯表头词剔除
"""
import fitz, json, re, sys
from collections import OrderedDict, Counter

def norm(s):
    # 坑159：原书直径符号 φ 在本套 PDF 的字体里没有标准 Unicode 码位，
    # 被映射到私用区 U+E788（全平台实测 484 处，旧库也有 164 处）。
    # 站点页面无法显示 PUA 字符（浏览器渲染成方框/空白），统一还原成 φ。
    # 只做字形等价替换，不改任何数字与文字，属忠实层允许的「字形归一」。
    s = s.replace('\ue011', '-').replace('\u2015', '—').replace('\ue788', 'φ')
    return ''.join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in s)

CODE_RE = re.compile(r'^(\d{1,2})-(\d{1,4})$')
NUM_RE = re.compile(r'^-?\d+(?:\.\d+)?$')
BILL_RE = re.compile(r'^\d{6}$')
FEE_LABELS = ['综合单价', '人工费', '材料费', '机械费', '综合费用']

# 名称列左侧竖排标签的残字（「项目」行的项/目、类别行的其/中、材/料、机/械）。
# 它们会单独占一个 span 落在名称列里，判「名称列是否有实质资源名」时须剔除。
LEFT_NOISE = set('项目中人工材料机械其定额编号计量单位工作内容')

def _t_of(t):
    """表头词归一：竖排单字（项/目/名/称/单/位/消/耗/量）与完整词等价，
    判「这一行是不是纯表头标签」时须一视同仁。坑163。"""
    u = t.replace(' ', '')
    if len(u) == 1 and u in '项目名称单位消耗量规格型号序号':
        return {'项': '项目', '目': '项目', '名': '名称', '称': '名称',
                '单': '单位', '位': '单位', '消': '消耗量', '耗': '消耗量',
                '量': '消耗量', '规': '规格', '格': '规格', '型': '型号',
                '号': '型号', '序': '序号'}.get(u, u)
    return u

# 坑151：宽表横排（17 个容量档）时相邻列数值在 PDF 文本层被并成 **一个 span**
# （实测 2 册 p42：'９３１．９８８１１０３．２９０１２５４．６９７１３８４．１７６'），
# 无任何分隔符；而列间距约 46pt、数字宽 44pt 几乎贴满，按「. 后 2 位」切分必然错
# （定额消耗量含 3 位小数）。只能靠 rawdict 逐字符 origin.x：
# 同一数字内字间距 4.3~4.5pt，跨列跳变 ≥11pt，阈值 7.5pt 可稳定区分。
# 后果若不修：unit 被写成整串数字（>40 字符直接撑爆 varchar(40)），名称被粘进数值。
CHAR_GAP_SPLIT = 7.5
# 只对「纯数值 span」按间距切分：中文/西文混排 span 的字间距本身就大于阈值
# （中文字间距实测 9.0pt，页眉水印「辽宁省建设工程计价依据」整串 x=56.6 原本被
#  x>=60 过滤掉，一旦被切碎成单字，「依」会漂到 430 混进容量行），故必须排除。
NUM_SEG_RE = re.compile(r'^-?\d+(?:\.\d+)?$')

def is_pure_numeric_span(t):
    t = norm(t)
    return bool(t) and all(ch.isdigit() or ch == '.' or ch == '-' for ch in t)

def is_num_unit_span(t):
    """「单位+数量」粘连 span，如 'kg3022.491' / 'ｋｇ３０２２．４９１'。
    实测 3 册 p496：单位 kg 与数量 3022.491 被并成一个 span（单位后无间距），
    若整体当单位 → unit='kg3022.491'（超 40 直接撑爆 varchar(40)）、qty 丢失。
    判据：只含字母/数字/小数点（**不含中文**，避免再切碎「合计工日」）。"""
    t = norm(t)
    if not t or any('\u4e00' <= ch <= '\u9fff' for ch in t):
        return False
    return any(ch.isalpha() for ch in t) and any(ch.isdigit() for ch in t) \
        and all(ch.isalnum() or ch == '.' for ch in t)

def split_by_char_gap_groups(chars):
    """同 split_by_char_gap，但返回字符组本身（需要首字符坐标定位）。"""
    groups = [[chars[0]]]
    for i in range(1, len(chars)):
        gap = chars[i]['origin'][0] - chars[i - 1]['origin'][0]
        if gap > CHAR_GAP_SPLIT:
            groups.append([chars[i]])
        else:
            groups[-1].append(chars[i])
    return groups

def split_by_char_gap(chars):
    return [''.join(c['c'] for c in g) for g in split_by_char_gap_groups(chars)]

def split_chars_by_vlines(chars, vx):
    """在**竖线处**切分字符组（坑155）。

    原书相邻列的两个词在 PDF 文本层可能被并成**一个 span**，且字间距与词内
    字间距无异（实测 3 册 p229「砖砌其它构筑物拆除石砌构筑物」跨列 3、4，
    两词间字距 1.36pt，而词内字距 0.19pt）；靠字距切分必然切不开，只能靠
    表格线——那条 x=398.4 的竖线就是原书自己画的分界。

    判据：竖线 x 严格落在「前一字符右边界」与「后一字符左边界」之间 → 切。
    vx 必须已按本行 y 过滤（见 vx_at），否则合并单元格会被误切。
    """
    if not vx or len(chars) < 2:
        return [chars]
    groups = [[chars[0]]]
    for i in range(1, len(chars)):
        a = chars[i - 1]['bbox'][2]
        b = chars[i]['bbox'][0]
        if any(a - 0.3 <= x <= b + 0.3 for x in vx):
            groups.append([chars[i]])
        else:
            groups[-1].append(chars[i])
    return groups

def page_rows(page, vseg=None):
    if vseg is None:
        vseg = grid_lines(page)[0]
    d = page.get_text('rawdict')
    sp = []
    for b in d['blocks']:
        if b['type'] != 0:
            continue
        for l in b['lines']:
            # 旋转文字（水印「辽宁省建设工程计价依据」沿对角线）不参与竖线切分：
            # 其字符 y 逐字递变，用行竖线切会把词切成单字并漂到别的行。
            ldir = l.get('dir', (1, 0))
            horizontal = abs(ldir[0] - 1) < 0.01 and abs(ldir[1]) < 0.01
            for s in l['spans']:
                chars = s.get('chars') or []
                if not chars:
                    continue
                raw_txt = ''.join(c['c'] for c in chars)
                numeric = (len(chars) > 1 and (is_pure_numeric_span(raw_txt)
                                               or is_num_unit_span(raw_txt)))
                vx = []
                if horizontal:
                    sy = s['bbox'][1]
                    vx = [x for x, ya, yb in vseg if ya - 1.0 <= sy <= yb + 1.0]
                if len(chars) > 1 and (numeric or vx):
                    groups = []
                    for g in split_by_char_gap_groups(chars) if numeric else [list(chars)]:
                        groups.extend(split_chars_by_vlines(g, vx))
                else:
                    groups = [list(chars)]
                if len(groups) == 1:
                    t = norm(''.join(c['c'] for c in groups[0]).strip())
                    if t:
                        sp.append((s['bbox'][1], s['bbox'][0], t, s['size'], s['bbox'][2]))
                else:
                    # 粘连 span：逐段用该段首字符的 x 作定位；y 必须用 span.bbox[1]
                    # （= ascent 顶），不可用 origin.y-size —— 后者偏 2.2pt，
                    # 会把数值甩进上方竖排「其中」那行，导致费用行 has_num=False。
                    for g in groups:
                        t = norm(''.join(c['c'] for c in g).strip())
                        if t:
                            sp.append((s['bbox'][1], g[0]['origin'][0], t, s['size'],
                                       g[-1]['bbox'][2]))
    sp.sort()
    rows = []
    for y, x, t, sz, x1 in sp:
        if rows and abs(rows[-1][0] - y) <= 3:
            rows[-1][2].append((x, t))
            rows[-1][3].append((x, t, sz, x1))
        else:
            rows.append([y, x, [(x, t)], [(x, t, sz, x1)]])
    for r in rows:
        r[2].sort()
        r[3].sort()
    return rows

def nearest_col(x, centers, tol=45):
    best = min(range(len(centers)), key=lambda i: abs(x - centers[i]))
    return best if abs(x - centers[best]) <= tol else None

def grid_lines(page):
    """取 PDF 矢量表格线，**保留线段的高度区间**。

    关键：竖线是分段的。合并单元格（如「电动梁式起重机」跨 2 列）内部那条
    竖线在该行**不存在**，只在下面的数据行出现。所以「某一行有哪些竖线」
    必须按该行的 y 去筛选线段，否则合并表头会被误切成单列
    （实测 1-375/1-376 名称被拆成「电动梁式起重机」/ 空）。

    实测覆盖：13 册 6836 个含子目表的页面，按行筛选后竖线可切出与列中心
    一一对应的列区间（见 out/_vline_cov.py 的可复算结论）。
    """
    vseg, hseg = [], []
    for dr in page.get_drawings():
        for it in dr['items']:
            if it[0] == 'l':
                a, b = it[1], it[2]
                if abs(a.x - b.x) < 1.0:
                    vseg.append((round(a.x, 1), round(min(a.y, b.y), 1),
                                 round(max(a.y, b.y), 1)))
                elif abs(a.y - b.y) < 1.0:
                    hseg.append((round(a.y, 1), round(min(a.x, b.x), 1),
                                 round(max(a.x, b.x), 1)))
            elif it[0] == 're':
                r = it[1]
                if r.width < 1.5:
                    vseg.append((round(r.x0, 1), round(r.y0, 1), round(r.y1, 1)))
                elif r.height < 1.5:
                    hseg.append((round(r.y0, 1), round(r.x0, 1), round(r.x1, 1)))
    return vseg, hseg

def vx_at(vseg, y):
    """该行高度上真实存在的竖线 x（用于切列，合并单元格内不切）。"""
    return sorted({x for x, ya, yb in vseg if ya - 0.5 <= y <= yb + 0.5})

def col_cells(vx, centers):
    """列区间（竖线对）→ 该区间覆盖的列号。返回 [(x0, x1, [col...]), ...]。

    一个区间若恰好落进唯一列心 → 单列；跨多个列心 → 合并单元格（列组）。
    列心落在竖线上（容差 1.0）时归左区间，避免重复计入。
    """
    out = []
    for i in range(len(vx) - 1):
        a, b = vx[i], vx[i + 1]
        cs = [ci for ci, c in enumerate(centers) if a - 1.0 <= c < b - 1.0]
        if cs:
            out.append((a, b, cs))
    return out

def col_cells(vx, centers):
    """列区间（竖线对）→ 该区间覆盖的列号。返回 [(x0, x1, [col...]), ...]。

    一个区间若恰好落进唯一列心 → 单列；跨多个列心 → 合并单元格（列组）。
    列心落在竖线上（容差 1.0）时归左区间，避免重复计入。
    """
    out = []
    for i in range(len(vx) - 1):
        a, b = vx[i], vx[i + 1]
        cs = [ci for ci, c in enumerate(centers) if a - 1.0 <= c < b - 1.0]
        if cs:
            out.append((a, b, cs))
    return out

JOINED_RE = re.compile(r'^\d+\.\d{2}(?:\d+\.\d{2})+$')

# 表头区里属于「列标题」而非子目名称的词。原书这类词只在单元格里出现一次，
# 它的下一行才是真正的名称内容（1-160 的「规格」下面才是「铁架圆形42英寸」）。
HDR_LABELS = ('规格', '项目', '名称', '单位', '型号', '代号', '序号', '备注',
              '消耗量', '计量单位', '工作内容', '编号', '清单编号', '定额编号',
              '综合单价', '人工费', '材料费', '机械费', '综合费用')

def header_layout(seg_z, vseg, hseg, centers, y_lo, y_hi):
    """把表头区（编码行之后、首个费用行之前）的文字按矢量表格线归位。

    原书表头是「层级树」：合并单元格逐级向右收紧。每行的竖线给出该行真实
    单元格边界，「单元格内文字」= 该层级一个节点；节点覆盖的列范围决定它挂在
    哪几列下。

    关键判定：某行是「总参数行」还是「列标题+档位行」。
      总参数行：全宽 + 括号单位 —— 「设备规格(直径φmm/高度Hmm)」
        「设备处理水量(m³/h以内)」「预压荷载(kN/m²)」「起重机重量(t以内)」。
        它下面一行的取值是各列**唯一区分信息**，必须进名称
        （p456 的 φ1220/H9000、p548 的 30/50/70、6 册 p168 的 140/150）。
      列标题行：全宽但**没有括号单位** —— p220「固定型式」「轨道型号」。
        它明确写着"这是参数名"，下面一行的 24kg/m/38kg/m 是**档位**，不进名称。
    后处理：若某行的取值被判定为档位，则紧邻其上、全宽无括号的那一行
    （如「轨道型号」）也是列标题，同样不进名称。

    返回 (lines, nfrag)，lines = [(y, [(cols_tuple, 文本串, 是否档位), ...])]。
    """
    lines = []
    nfrag = 0
    byline = {}
    for y, x, t, sz, x1 in seg_z:
        if not (y_lo <= y <= y_hi):
            continue
        t = t.strip()
        if not t:
            continue
        byline.setdefault(round(y, 1), []).append((x, t, x1))
    x_left = centers[0] - 15 if centers else 0
    prev_allcols = False
    prev_label_has_unit = False
    # 坑163：整段表头里是否存在「保留下来的参数名 + 全档位取值」这一层。
    # 判定一次、整段生效——逐行判定会在取值行上失效（取值行前面没有参数名，
    # 达不到放宽条件），导致名称只得参数名、丢取值（4-635 名称只有「规格」）。
    keep_vals = False
    _ys = sorted(byline)
    for _k in range(len(_ys) - 1):
        _cur = byline[_ys[_k]]
        _word = ''.join(t for x, t, _x1 in _cur if x >= x_left)
        if not (_word.strip() in ('规格', '型号', '项目')
                or re.search(r'规格|型号', _word)):
            continue
        _nxt = []
        for _nj in _ys[_k + 1:]:
            _cand = byline[_nj]
            if any(_t_of(t) not in HDR_LABELS for _x, t, _x1 in _cand):
                _nxt = _cand
                break
        if _nxt and all(NUM_RE.match(t.strip()) or SPECLIKE_RE.match(t.strip())
                        for _x, t, _x1 in _nxt):
            keep_vals = True
            break
    for y in sorted(byline):
        items = sorted(byline[y])
        # 左侧「标签区」参数名（缸径(mm)/机组重量(t)、汽缸数量(个)、机组形式）。
        # 它不在列区间内，col_cells 取不到，但它决定了下一行取值是不是
        # 「区分信息」：参数名带括号单位 → 下一行的取值是唯一的规格区分值，
        # 必须进名称（实测 2 册 p385 的 70/0.5）；参数名不带单位（轨道型号）
        # → 下一行是档位，丢弃。坑157。
        label_txt = ''.join(t for x, t, _x1 in items
                            if x < x_left and t.replace(' ', '') not in HDR_LABELS)
        label_has_unit = bool(re.search(r'[（(][^（()）]{1,20}[)）]', label_txt))
        vx = vx_at(vseg, y)
        iv = col_cells(vx, centers)
        if not iv:
            continue
        cells = []
        row_allcols = False
        # 坑163：表头词（规格/型号/项目…）通常是列标题，要被滤掉；但整段表头
        # 只有这一层参数词、且下一行全是纯档位值时（11 册 p325「规格」下面是
        # 8.5/10/12.6/14，p327 下面是 φ8/φ10），它就是唯一名称主体，不能滤。
        hdr_labels = HDR_LABELS if not keep_vals else tuple(
            w for w in HDR_LABELS if w not in ('规格', '型号', '项目'))
        for a, b, cc in iv:
            # 归列判据：左边界优先；左边界落在竖线左侧时改用文字中心点。
            # 末列居中长文本（13 册 p144「可视对讲户外机调试(每户)」x=456.6，
            # 该列竖线在 459.4）左边界在竖线左侧，只按左边界判会丢失该格，
            # 导致 5-344 名称空。坑162。
            # 溢出格剔除（同上页 5-343）：长文字起点仍落在左邻列内、但右边界
            # 明显越过本列右界且中心点不在本列 —— 它是右侧那格的居中文字，
            # 不设此判会把第 5 列的名称并进第 4 列（5-343 名称被污染）。
            def _fits(x, x1):
                if not (a - 1.0 <= x < b - 1.0):
                    return False
                if x1 > b + 2.0 and not (a - 1.0 <= (x + x1) / 2 < b - 1.0):
                    return False
                return True
            txt = ''.join(t for x, t, x1 in items
                          if _fits(x, x1) and t.replace(' ', '') not in hdr_labels)
            if not txt:
                txt = ''.join(t for x, t, x1 in items
                              if a - 1.0 <= (x + x1) / 2 < b - 1.0
                              and t.replace(' ', '') not in hdr_labels)
            if not txt:
                continue
            has_word = any('\u4e00' <= ch <= '\u9fff' or ch.isalpha() for ch in txt)
            # 规格档判定用「无中文且形如规格」：「24kg/m」「140」「φ1220/H9000」
            # 里的 kg/m 是单位字母，不构成"实物名称"，故不能用 has_word 判。
            spec_like = (not any('\u4e00' <= ch <= '\u9fff' for ch in txt)) \
                and bool(SPECLIKE_RE.match(txt))
            # 坑163：全宽参数行若是**保留下来的参数名**（规格下面是
            # 8.5/10/12.6/14），其取值是唯一的区分信息，必须进名称，不当档位丢弃。
            is_preset = spec_like and not prev_allcols and not prev_label_has_unit \
                and not keep_vals
            cells.append([tuple(cc), txt, is_preset])
            nfrag += 1
            if has_word and len(cc) == len(centers):
                row_allcols = bool(re.search(r'[（(][^（()）]{1,20}[)）]', txt))
        if cells:
            lines.append([y, cells])
            prev_label_has_unit = label_has_unit
            if row_allcols:
                prev_allcols = True
            elif any(not p and not NUM_RE.match(t) and re.search(r'[\u4e00-\u9fff]', t)
                     for _c, t, p in cells):
                # 只有**含中文**的行才算"新的名称层"，才重置全宽参数行状态。
                # 纯规格行（φ1620/H9100、φ400、70/0.5）是上一行参数的**取值**，
                # 不能把状态打断——实测 2 册 p462：1-1100 的取值「φ1620/H9100,」
                # 分两行印，若不保持状态，下一行 φ400/φ820/φ1620 三个取值会被
                # 当档位丢弃（1-1101~1-1103 名称只剩「双竖管设备规格(...)」）。
                prev_allcols = False
            elif label_has_unit:
                # 本行是「参数名带单位」下面的取值行，它本身不是全宽参数行，
                # 但下一行仍属同一层级的取值延续，保持 prev_allcols 不变。
                prev_allcols = prev_allcols
    # 后处理：档位行上方紧邻的「全宽无括号」行是列标题（轨道型号），不进名称。
    # 例外（重要）：上方那行如果**只是本列的唯一名称**（1-381「手动双梁起重机」
    # 跨 4 列、8 册 p68「加固孔深」跨 5 列），处理方式与「轨道型号」相反：
    # 它是名称主体，下面一行的取值（10/15/20m）是它的档位，名称**保留父名、
    # 丢掉档位**。区别在于该行本身是否就是一个具体名称。
    allw = len(centers)
    # 表头区里除本行外是否还有别的名称层。若整段表头只有这一层全宽无括号的
    # 参数词（11 册 p325/327「规格」下面直接是 8.5/10/12.6/14 与 φ8/φ10），
    # 它就是唯一的名称主体，不能当列标题删掉——否则该批子目名称全空
    # （4-635~4-640 六条，坑163）。
    named_lines = set()
    for li, (_y, cl) in enumerate(lines):
        if any((isinstance(p, str) and p == 'NAME')
               or (p is not True and p != 'TITLE' and t.strip())
               for _c, t, p in cl):
            named_lines.add(li)
    for k in range(1, len(lines)):
        prev_cells = lines[k - 1][1]
        cur_cells = lines[k][1]
        if not any(p for _c, _t, p in cur_cells):
            continue
        prev_has_named = any(len(c) > 1 for c, t, p in prev_cells
                             if t and not NUM_RE.match(t))
        only_layer = (named_lines - {k - 1, k}) == set()
        for cell in prev_cells:
            c, t, p = cell
            if len(c) == allw and not p and not NUM_RE.match(t) \
                    and not re.search(r'[（(]', t):
                # 跨列合并 + 无括号 → 本身是名称（手动双梁起重机/加固孔深），
                # 不能当列标题删掉；档位已按 is_preset 排除。
                # 单列表（allw==1）没有「跨列」概念，全宽是必然的，不能据此判
                # 列标题——实测 3 册 p134（1-247 人工平整场地）名称「平整场地」
                # 被当列标题删掉 → 名称空。单列表该行就是名称。
                if len(c) == 1 or only_layer:
                    cell[2] = 'NAME'
                else:
                    cell[2] = 'NAME' if prev_has_named else 'TITLE'
    # 坑164：跨列的**纯表头标签**行（2 册「名称及型号」跨 5 列、11 册「型号规格」
    # 跨 3 列）是列标题「名称和型号」，不是子目名。它会被当名称前缀拼进去，
    # 得到「名称及型号洗涤塔,XT-90」。判据 = 纯标签 + 下一行该列范围内有含中文
    # 的**实质名称**（1-1335 的「型号规格」下面是 FL-50/200 纯规格，那是参数名
    # 带取值，属名称，不能删——故必须看下一行是不是实质文字）。
    for k in range(len(lines) - 1):
        cur_cells = lines[k][1]
        nxt_cells = lines[k + 1][1]
        nxt_by_col = {}
        for c2, t2, p2 in nxt_cells:
            for cc in c2:
                nxt_by_col.setdefault(cc, []).append(t2)
        for cell in cur_cells:
            c, t, p = cell
            if p or len(c) < 2 or not _hdr_only(t):
                continue
            below = ''.join(''.join(nxt_by_col.get(cc, [])) for cc in c)
            if re.search(r'[\u4e00-\u9fff]', below) and not _hdr_only(below):
                cell[2] = 'TITLE'
    # 坑164：表头**最后一行**若是「单位行」，它是原书的真实计量单位，不是名称
    # 末层。原书「计量单位：见表」只是指路语，线上不能翻书，必须把这些单位
    # 摘出来回填 unit（否则造价端看到「见表」无法套价）。
    # 判据（三条同时满足，宁漏不错）：
    #   ① 覆盖全部列 —— 单位行是这一层的最后一行，必然铺满；
    #   ② 行内没有**非单位的档位格** —— 有档位说明这是「规格取值行」而非单位行
    #      （实测 15 册 p39「砍挖灌木丛|10m2」：第 0 列「丛」是名称末字、第 1 列
    #      10m2 是档位；9 册 p108 同构。把「丛」当单位会丢字）。反过来 2 册 p227
    #      「组|吨」这一行，跨列的「组」被标了档位但它是单位，故档位格本身若
    #      是纯单位词则不算冲突。
    #   ③ 每格都是纯单位词 —— 含中文的名称不会命中。
    # 满足时整行标 UNIT；单格跨全部列也算（2 册 p163「台」横跨 4 列）。
    allw2 = set(range(len(centers)))
    if len(lines) >= 2:
        _last = lines[-1][1]
        _cov = set()
        for c, _t, _p in _last:
            _cov |= set(c)
        _bad_preset = any(p is True and not UNIT_CELL_RE.match(t.strip())
                          for _c, t, p in _last)
        if _cov == allw2 and not _bad_preset \
                and all(UNIT_CELL_RE.match(t.strip()) for _c, t, _p in _last):
            for cell in _last:
                cell[2] = 'UNIT'
    return lines, nfrag

SPECLIKE_RE = re.compile(r'^[\d.\ue788φΦøØ\s/]+(?:[A-Za-z/]+)?[\d.\s/]*$')

# 坑164：原书「计量单位：见表」的表格，把**真实单位按列分开印在表头最后一行**
# （2 册 p564：台/组/套/台；3 册 p192：100m/t/100m）。这一行是单位，不是名称
# 末层——当名称拼进去会得到「名称及型号洗涤塔,XT-90台」，而 unit 字段照录
# 「见表」，造价端根本无法套价（见表 = 让人去翻书，线上不能翻）。
# 判据必须严：单位词的乘数前缀只允许 1/10/100/1000（「20m」是档位不是单位），
# 且该行要**铺满全部列**、位于表头最后一行（后面再无名称层）。
_UNIT_ATOM = (r'(?:台|套|组|个|根|座|只|副|块|件|张|榀|片|条|处|束|对|次|点'
              r'|户|栋|系统|面|支|樘|串|节|m3|m2|m|km|kg|t|吨|工日|台班|天|d)')
UNIT_CELL_RE = re.compile(r'^(?:1|10|100|1000)?' + _UNIT_ATOM
                          + r'(?:[·./](?:天|d|台|km|m|组|工日))?$')

def _hdr_only(txt):
    """判断一个单元格文字是否**只是表头标签**（可含「及/和/与」等连接字）。

    11 册「名称及型号」、2 册「型号规格」这类跨列标题会被当成名称前缀——它
    是列标题「名称和型号」，不是子目名。判据：剔除全部 HDR_LABELS 词与连接字
    后为空 → 纯标签。带实质内容的（「规格材组合柱截面积(m2)」剔除「规格」后
    还剩「材组合柱截面积」）不算。坑164。
    """
    u = txt.replace(' ', '')
    for w in sorted(HDR_LABELS, key=len, reverse=True):
        u = u.replace(w, '')
    u = re.sub(r'[及和与、，,/]', '', u)
    return not u.strip()

def header_names(lines, ncol):
    """按层级树把表头行解析成每列名称。

    - 覆盖所有列的单元格 = 类型名，只作前缀（避免 6 个列重复拼接）；
    - 档位（is_preset=True）与列标题（'TITLE'）不进名称；
    - 'UNIT'（分列单位行，坑164）不进名称，单列返回用于回填 unit；
    - 其余单元格文字按出现顺序拼成该列名称。

    返回 (names, units)：units[c] 为该列原书分列印出的真实单位（无则空串）。
    """
    allcols = tuple(range(ncol))
    names = [''] * ncol
    units = [''] * ncol
    for _y, cells in lines:
        for cols, txt, is_preset in cells:
            if is_preset == 'UNIT':
                for c in cols:
                    if c < ncol and not units[c] and txt.strip():
                        units[c] = txt.strip()
                continue
            if is_preset is True or is_preset == 'TITLE':
                continue
            if cols == allcols:
                for c in cols:
                    if txt not in names[c]:
                        names[c] = (names[c] + txt).strip()
                continue
            for c in cols:
                names[c] = (names[c] + txt).strip()
    return names, units

def split_joined(x, t, centers):
    """列距过窄时相邻列数值粘成一串（如 3856.168944.00...）。
    定额数值恒为两位小数，按「.后2位」切分；若段数==列数则按序归位，
    返回 [(col, value), ...]；不可切返回 None。"""
    if not JOINED_RE.match(t):
        return None
    parts = re.split(r'(?<=\.\d{2})(?=\d)', t)
    if len(parts) == len(centers):
        return list(enumerate(parts))
    # 段数少于列数：从 x 起点推最近列作起始
    if len(parts) < len(centers):
        start = nearest_col(x, centers, tol=60)
        if start is not None and start + len(parts) <= len(centers):
            return [(start + i, p) for i, p in enumerate(parts)]
    return None

def parse_pdf(pdf_path, p0=1, p1=None):
    doc = fitz.open(pdf_path)
    N = doc.page_count
    p1 = min(p1 or N, N)
    by_code = OrderedDict()
    issues = []
    for pno in range(p0 - 1, p1):
        page = doc[pno]
        pnum = pno + 1
        # 表格线必须先取：page_rows 要用竖线把「相邻列被并成一个 span」的文字
        # 在表格线处切开（坑155，实测 3 册 p229）。
        vseg, hseg = grid_lines(page)
        rows = page_rows(page, vseg)
        # 编码行：定额编号 \d-\d 且 x>200
        code_rows = []
        for idx, (y, _x, cells, _cellsz) in enumerate(rows):
            codes = []
            for x, t in cells:
                if CODE_RE.match(t):
                    codes.append((x, t))
                elif re.match(r'^(\d{1,2}-\d{1,4}){2,}$', t):
                    # 坑148补：多列窄表（9列）编码连成一串，按章-序切分后等距分配 x
                    parts = re.findall(r'\d{1,2}-\d{1,4}', t)
                    for k, p in enumerate(parts):
                        codes.append((x + k * 40, p))
            # 至少 2 个编码同行（定额表列）；单编码须在右半页(排除正文章序号)
            if len(codes) >= 2 or (len(codes) == 1 and codes[0][0] > 200):
                code_rows.append((idx, y, codes))
        # 守卫（坑148补）：「项目」行的规格区间（如 20-40 / 10-16 / 16-26）形似编码，
        # 章号与真编码行（如 3-1495）不同。按页内章号众数过滤，只留主流章号编码行。
        if code_rows:
            ch_cnt = Counter()
            for _idx, _y, codes in code_rows:
                for _x, t in codes:
                    ch_cnt[t.split('-')[0]] += 1
            if ch_cnt:
                main_ch = ch_cnt.most_common(1)[0][0]
                code_rows = [(idx, y, [(x, t) for x, t in codes if t.split('-')[0] == main_ch])
                             for idx, y, codes in code_rows]
                code_rows = [(idx, y, codes) for idx, y, codes in code_rows if codes]
        # 坑161：「工作内容:…(5-49)。」「注：…按 5-50 计算」这类正文字句出现在
        # 表头之上，行内夹着形如定额编码的编号，会被误判为编码行，导致真正的
        # 子目表被切成两段、末列（5-50）落到上一段里名称变成「计量单位:」。
        # 判据：编码行必须在「清单编号」标签行**之下**——该行是每张子目表的第一行，
        # 位置由表格线确定，比「x>200」「同行 2 个编码」都可靠。
        if code_rows:
            lab_idx = None
            for idx, (y, _x, cells, _cs) in enumerate(rows):
                txt = ''.join(t for _xx, t in cells).replace(' ', '')
                if txt.startswith('清单编号') or ('清单' in txt and '编号' in txt
                                                 and '定额' not in txt):
                    lab_idx = idx
                    break
            if lab_idx is not None:
                code_rows = [(idx, y, codes) for idx, y, codes in code_rows if idx > lab_idx]
        for ci, (ri, y0, codes) in enumerate(code_rows):
            centers = sorted(x for x, t in codes)
            codes_sorted = [t for x, t in sorted(codes)]
            ncol = len(centers)
            boundary = min(centers) - 15          # 标签区上界
            seg_end = code_rows[ci + 1][0] if ci + 1 < len(code_rows) else len(rows)
            seg = rows[ri:seg_end]
            # 列区间可用性：编码行高度上的竖线能否切出与列中心一一对应的区间。
            vx0 = vx_at(vseg, y0)
            iv0 = col_cells(vx0, centers)
            iv_ok = len({c for _a, _b, cs in iv0 for c in cs}) == ncol
            # 单位（坑150）：表格顶部「计量单位: 10m³/台」行（常与工作内容同行），
            # 值 = 「计量单位」标签右侧所有 span 拼接。每块表一个单位，照录不臆造。
            unit = ''
            for uidx in range(max(0, ri - 6), ri):
                ucells = rows[uidx][2]
                ulab = [x for x, t in ucells if '计量单位' in t]
                if not ulab:
                    continue
                lx = max(ulab)
                uafter = [t for x, t in ucells if x > lx and t not in (':', '：')]
                unit = ''.join(uafter).strip()
                break
            # 清单编号（编码行上方最近一行的 6 位数字）
            bill = [''] * ncol
            for bidx in range(max(0, ri - 3), ri):
                bcells = rows[bidx][2]
                bc = [(x, t) for x, t in bcells if BILL_RE.match(t)]
                if bc:
                    for x, t in bc:
                        c = nearest_col(x, centers)
                        if c is not None:
                            bill[c] = t
                    break
            fees = {}
            subnames = [''] * ncol
            parent = ''
            parent_fallback = ''
            fee_started = False
            details = []
            # 表头归位（主路径）：编码行之后、首个费用行之前的文字，按矢量
            # 表格线归列/列组。这是原书表式本身给出的信息，优先级最高。
            y_fee0 = None
            for yj, _xj, cj, cjz in seg:
                lab0 = ''.join(t for x, t in cj if x < boundary).replace(' ', '')
                lc0 = lab0.replace('(元)', '').replace('（元）', '').strip()
                if lc0 in FEE_LABELS:
                    y_fee0 = yj
                    break
            # 坑160：续前页（含「续前」二字、或本页无费用行但仍印了表头）时
            # y_fee0 为 None，表头归位整段失效 → 表头行全部掉进明细
            # （实测 12 册 p661「井内径(m)2.40/井室深(m)2.75/井深(m)3.05」
            # 三行被当消耗量）。右界按三级回退：
            #   ① 首个费用行（正常首页）；
            #   ② 「名称/单位/消耗量」表头行（续前页有引行时）；
            #   ③ 首个**带单位列的明细行**（续前页既无费用行也无引行时，
            #      实测 12 册 p660 就属这一类）。
            # 三级都取不到则不做表头归位（保持原行为）。
            y_name0 = None
            for yj, _xj, cj, cjz in seg:
                hdr = ''.join(t for x, t in cj if x < boundary).replace(' ', '')
                if hdr.startswith('名称') and '单位' in hdr:
                    y_name0 = yj
                    break
            y_detail0 = None
            # 仅在「既无费用行、也无名称行」的续前页才启用（正常页不用）。
            if y_fee0 is None and y_name0 is None:
                for yj, _xj, cj, cjz in seg:
                    if yj <= y0 + 1.0:
                        continue
                    # 续前页的表头参数行（「井内径(m)2.40」「井室深(m)2.75」）与
                    # 明细行的区别：明细行的**名称**落在名称列（编码列左侧那一格，
                    # 实测起于 x≈77.7），参数行的文字全部落在编码列及其右侧。
                    # 故判据 = 「名称列有实质文字」：取 boundary 左侧 30pt 以外的
                    # 文字，剔除竖排标签残字（项目/人工/材料/机械/其中 的单字，
                    # 它们在「项目」行、类别行里会单独出现）。
                    # 旧判据用 `boundary <= x < centers[0]-10`，只有 5pt 宽，
                    # 名称列根本不在该区间内，故 p656 一类页面全部漏判（坑160补）。
                    left_txt = ''.join(t for x, t in cj if x < boundary - 30)
                    left_core = ''.join(ch for ch in left_txt
                                        if ch not in LEFT_NOISE)
                    if left_core.strip():
                        y_detail0 = yj
                        break
            y_hdr_end = next((v for v in (y_fee0, y_name0, y_detail0)
                              if v is not None), None)
            hdr_lines, hdr_n = ([], 0)
            if iv_ok and y_hdr_end is not None and y_hdr_end > y0 + 1.0:
                # 表头区起点必须在**编码行之下**：编码行本身（1-1297…）若被并入，
                # 上一行就变成「编码行」而不是参数名，「上一行覆盖全部列」的判定
                # 失效（实测 2 册 p548 名称带上 30/50/70）。
                hdr_lines, hdr_n = header_layout(
                    [(y, x, t, sz, x1) for y, _x, cc, cs in seg for x, t, sz, x1 in cs],
                    vseg, hseg, centers, y0 + 1.0, y_hdr_end - 0.5)
            # 表头 → 每列名称（层级树：全列共有的作前缀，部分列的文字作区分项，
            # 规格档数字在无区分文字时不进名称）。见 header_names 的说明。
            hdr_names, hdr_units = (header_names(hdr_lines, ncol) if hdr_n
                                    else ([''] * ncol, [''] * ncol))
            for yj, _xj, cj, cjz in seg:
                if yj == y0:
                    continue
                # 表头区（编码行与首个费用行之间）已由 header_layout 按表格线精确归位
                # ——每格覆盖哪些列、是档位还是名称，全部由原书表格线决定；档位
                # （is_preset）与列标题（TITLE）在 header_names 里已排除。
                # 故这些行**整体跳过**，不得放行到下方的名称启发式。
                # 曾有「含列位数量的行放行」的例外（怕 3/5/3/10 档位被漏掉），
                # 实测有害：9 册 p550 的「DN80以内」被当父名并入明细行
                # （新增垃圾行「项目DN以内DN以内DN」43 条）。档位本就该丢弃，
                # 放行与跳过对档位结果相同，但对「含中文的档位行」会污染。
                # 右界用 y_hdr_end（费用行缺失的续前页退回「名称」行），
                # 否则续前页表头行会整段掉进明细（坑160）。
                if hdr_n and yj < y_hdr_end:
                    continue
                lab = ''.join(t for x, t in cj if x < boundary).replace(' ', '')
                nums = [None] * ncol
                for x, t in cj:
                    if NUM_RE.match(t):
                        c = nearest_col(x, centers)
                        if c is not None:
                            nums[c] = t
                    else:
                        joined = split_joined(x, t, centers)
                        if joined:
                            for c, v in joined:
                                nums[c] = v
                has_num = any(v is not None for v in nums)
                # 坑154：`has_num` 分不清「列位上的数量」和「文字串里夹的规格数字」。
                # 实测 2 册 p548 父名行「设备处理水量（ｍ」「３」「／ｈ以内）」：
                # 「３」是 m³ 的上标 3 被拆成独立 span，却被当成数量 → has_num=True
                # → 父名分支的 `not has_num` 门槛把它拦下 → 名称全空（全量 1245 条）。
                # 判据（实测分布，非拍脑袋）：
                #   ① 字号：上标/下标字号显著小于正文（实测 3 册 p103「挖掘机1m³」的
                #      「３」size=5.1，正文 8.8；2 册 p548 同类 5.1 vs 8.8）。
                #      字号 < 0.85×行内非数字中位字号 → 上标，不算数量。
                #   ② 间距：真数量独立成段，与同行最近非数字 span 间距中位数 136.8pt
                #      （低分位 8~9pt 是列距 60pt 的窄表，仍属真数量）；
                #   ② 间隙：真数量独立成段，与同行最近非数字 span 的**边界间隙**中位数
                #      136.8pt（低分位 8~9pt 是列距 60pt 的窄表，仍属真数量）；
                #      文字内嵌数字紧贴前后字，边界间隙 0~1pt（实测「焊接钢管DN15」
                #      的 15 与「DN」右边界间隙 0.18pt，「槽钢#16」的 16 与「#」
                #      间隙 2.6pt）。坑158：**必须用边界间隙，不能用起点差**——
                #      起点差把「焊接钢管DN」整串宽度算进去，15 与串起点差 60pt
                #      被误判成独立数量 → 名称退化成「焊接钢管DN」+ 数量 15
                #      （实测 518 条 REPLACE 全由此产生）。
                #      阈值沿用 7.5pt（= CHAR_GAP_SPLIT）。
                #   ③ 整行无任何非数字 span（纯数字行，如规格行 30/50/70）→ 列位数量。
                nonnum_x = [x for x, t in cj if not NUM_RE.match(t)]
                nonnum_box = [(x, x1) for x, t, sz, x1 in cjz if not NUM_RE.match(t)]
                numsz = [sz for x, t, sz, x1 in cjz if not NUM_RE.match(t)]
                base_sz = sorted(numsz)[len(numsz) // 2] if numsz else 0.0
                numsz_of = {}
                numbox_of = {}
                for x, t, sz, x1 in cjz:
                    if NUM_RE.match(t):
                        numsz_of[x] = sz
                        numbox_of[x] = (x, x1)
                has_num_col = False
                col_num_x = set()
                for x, t in cj:
                    if not NUM_RE.match(t):
                        continue
                    sz = numsz_of.get(x, 0.0)
                    if base_sz and sz and sz < base_sz * 0.85:
                        continue                      # 上标/下标
                    a, b = numbox_of.get(x, (x, x))
                    if not nonnum_box:
                        has_num_col = True
                        col_num_x.add(x)
                        continue
                    gap = min(max(o0 - b, a - o1) for o0, o1 in nonnum_box)
                    if gap > CHAR_GAP_SPLIT:
                        has_num_col = True
                        col_num_x.add(x)
                # 名称拼接用：列位数量之外的 span（含文字内嵌数字，如 1m³ 的 3、
                # 预压荷载(kN/m2) 的 2），按 x 顺序拼。上标数字单独成 span 时
                # 直接跟在原字后面，故不额外处理顺序。
                name_spans = [(x, t) for x, t in cj if x not in col_num_x]
                # 费用行：精确匹配（防「其他材料费」消耗行覆盖真费用行）
                lab_clean = lab.replace('(元)', '').replace('（元）', '').strip()
                fhit = lab_clean if lab_clean in FEE_LABELS else None
                # 坑153：费用行的值可能整行印「—」（如「机械费(元) — — —」），
                # 此时 has_num=False。旧逻辑要求 has_num 才算费用行 → 该行掉进
                # 「子名行」分支，把列区的破折号当子名拼进名称（实测 5797 条
                # 名称尾部多出「—」/「——」），且 fee_started 不置位 → 后续规格行
                # 判定误伤。费用行以**标签命中**为准，值是否印刷不改变行类型。
                if fhit:
                    fees[fhit] = nums
                    fee_started = True
                    continue
                # 「项目」行（原书竖排「项目」标签）：列区可能承载父名（单列表「项目|支架预压」、
#                多列表「项目|墙面」），也可能是规格变量（「项目|管径」「项目|胸径」）。
                # 一律放行到后续父名判定：parent 已存在时不会覆盖（规格类自然被忽略），
                # parent 为空时才采纳（位置/名称类）。纯竖排「项」「目」单字行丢弃。
                if lab_clean in ('项', '目') and not has_num:
                    zone_has = any(x >= min(centers) - 45 and not NUM_RE.match(t)
                                   and t not in ('名', '称', '单位', '消', '耗', '量',
                                                 '项', '目', '—', '－', '-', '·', '')
                                   for x, t in cj)
                    if not zone_has:
                        continue
                # 逐列子名行（坑153c）：费用行之前，**每一列各自写一段独立文字**（原书「规格」
                # 表头下的逐列规格，如 1-160「铁架圆形42英寸 | 铁架圆形48英寸」）。
                # 判据是「各列自成一段」，**不是**「每列都有字」——两者的区别是
                # 1-160（真逐列名）与「预压荷载(kN/m²)」（一段父名横跨列位、
                # 恰好每个列位上都落着字）的分水岭。跨列父名若被当逐列名，会把
                # 「)」拼到末列 → 「预压荷载(kN/m2 )」（实测 6 册 2-22/2-23 名称空）。
                # 实测（2 册 p91）：逐列名的 span 在列内**断开**，列间空白 ≥20pt；
                # 跨列父名的 span 首尾相接，相邻 span 间距 3~8pt（= 字间距量级）。
                # 故：该列最右 span 的右边界到同段内下一个 span 左边界的距离
                # 若 <= CHAR_GAP_SPLIT*1.5 视为同一串（=横跨），不成立逐列名。
                if not fee_started and ncol >= 2:
                    per = {}
                    for x, t in cj:
                        c = nearest_col(x, centers)
                        if c is None:
                            continue
                        per.setdefault(c, []).append((x, t))
                    if set(per) == set(range(ncol)):
                        # 必须是**规格文字**，不能是消耗量行。
                        # 「续前」页没有费用行（fee_started 恒 False），其消耗量行
                        # 「台式钻床16mm | 台班 | 8.916」逐列都有文字，仅看"含中文"
                        # 会把整行当子名 → 明细丢失（实测 878 条）。
                        # 本质区别：消耗量行必有**单位列**（台班/工日/kg/m3/个…），
                        # 规格行只有规格文字+规格数值（42英寸），没有单位词。
                        UNIT_WORDS = {'kg', 'KG', 't', 'T', 'm', 'm2', 'm3', '个',
                                      '套', '台', '根', '块', '组', '座', '只', '副',
                                      '片', '千块', '元', '工日', '台班', '台时'}
                        spans_all = [t for spans in per.values() for (x, t) in spans]
                        has_unit_word = any(t.strip() in UNIT_WORDS for t in spans_all)
                        vals = []
                        for c2 in sorted(per):
                            vals.append(''.join(t for x, t in sorted(per[c2])).strip())
                        # 跨列横排检测：整行非数字 span 按 x 排序后，相邻间距
                        # 全部 <= CHAR_GAP_SPLIT*1.5 → 是一串连续文字（父名），
                        # 不是各列独立成段。
                        nn_sorted = sorted((x, x1) for x, t, sz, x1 in cjz
                                           if not NUM_RE.match(t))
                        in_chain = bool(nn_sorted) and all(
                            nn_sorted[k + 1][0] - nn_sorted[k][1] <= CHAR_GAP_SPLIT * 1.5
                            for k in range(len(nn_sorted) - 1))
                        ok_cols = (not has_unit_word) and (not in_chain) and all(
                            len(v) >= 3 and
                            any(('\u4e00' <= ch <= '\u9fff') or ch.isalpha() for ch in v)
                            for v in vals)
                        if ok_cols:
                            for c2, txt in zip(sorted(per), vals):
                                if txt:
                                    subnames[c2] = (subnames[c2] + txt).strip()
                            continue
                # 子名行：多个非数字 span 覆盖多数列（极软岩/≤2m），须在列区(非表头)
                # 破折号是「无数值」占位，不是子名（否则名称尾部被污染）。
                nonnum = [(x, t) for x, t in cj
                          if not NUM_RE.match(t) and x >= min(centers) - 45
                          and t not in ('名', '称', '单位', '消', '耗', '量', '项', '目')
                          and t not in ('—', '－', '-', '·', '')]
                cols = set()
                for x, t in nonnum:
                    c = nearest_col(x, centers)
                    if c is not None:
                        cols.add(c)
                if len(nonnum) >= max(1, ncol - 1) and len(cols) >= max(1, ncol - 1) and not has_num:
                    # 长中文串(>=6)实为父名被误判为子名 → 存兜底
                    for x, t in nonnum:
                        if len(t) >= 6 and any('\u4e00' <= ch <= '\u9fff' for ch in t) \
                                and '单位' not in t and '消耗' not in t:
                            parent_fallback = t
                    for x, t in nonnum:
                        c = nearest_col(x, centers)
                        if c is not None:
                            subnames[c] = (subnames[c] + t).strip()
                    continue
                # 父名行：无数值、含中文长文本（可拆多 span，如 预压荷载(kN/m2)）
                # `not has_num` 是硬门槛：消耗量行「台式钻床16mm | 台班 | 8.916」
                # 在列区只剩「台班」两字，会被当父名并 continue → 整行明细丢失
                # （实测 4-2433 少 1 行「台式钻床16mm」）。单位词另需排除。
                # 左界分两种（坑153）：
                #  - 多列表：min(centers)-45。原书左侧是竖排标签（「起重机名称」
                #    「设备名称」「项目」），尾字（称/目）恰好落在 -90~-45 带内，
                #    用 -90 会拼成父名（实测 1-381「称手动双梁起重机」、
                #    1-1178「称落地式冷风机」）。
                #  - 单列表：min(centers)-130。单列表名称 span 离列心远（实测
                #    4-2356 名称 x=359.5、列心 418.8，差 59pt），-45 会把父名排除；
                #    竖排「项目」尾字距列心 163pt，-130 仍可挡住。
                name_left = min(centers) - (130 if ncol == 1 else 45)
                ptext = ''.join(t for x, t in name_spans if x >= name_left)
                # 长度下限 2：原书存在两字父名（实测 4-164「管棚」、园林「支架」）。
                # 1 字不行——竖排标签残字（称/目/别）都是单字。
                # 但 2 字表头/标签（「规格」「项目」「型号」）必须排除：这类行是
                # 列标题，后面的具体规格在下一行（实测 1-160 名称被写成「规格」）。
                PNAME_STOP = ('规格', '项目', '名称', '单位', '型号', '代号', '序号',
                              '备注', '消耗量', '计量单位', '工作内容', '编号')
                # 「每列各一段文字」不是父名而是**逐列子名**（1-160「铁架圆形42英寸 |
                # 铁架圆形48英寸」，两列各一份规格）。父名只有一段、只落在一处。
                # 判据（坑154补）：用「跨列横排」——整行非数字 span 首尾相接
                # （相邻间距 <= 字间距量级）= 一段连续文字，落位在哪个列区都算父名。
                # 旧判据 `len(wcols) < ncol` 在 2 列窄表上会误杀真父名：
                # 实测 6 册 p168「预压荷载(kN/m²)」恰好在两个列位上都有字，
                # wcols={0,1} → 不 < 2 → 父名被拒 → 名称空（2-22/2-23）。
                nn_sorted = sorted((x, x1) for x, t, sz, x1 in cjz
                                   if not NUM_RE.match(t)
                                   and x >= min(centers) - 45)
                p_chain = bool(nn_sorted) and all(
                    nn_sorted[k + 1][0] - nn_sorted[k][1] <= CHAR_GAP_SPLIT * 1.5
                    for k in range(len(nn_sorted) - 1))
                if not parent and not fee_started and not has_num_col and len(ptext) >= 2 \
                        and (p_chain or len(nn_sorted) == 1) \
                        and ptext not in PNAME_STOP \
                        and any('\u4e00' <= ch <= '\u9fff' for ch in ptext) \
                        and not re.fullmatch(r'[项名称单位消耗量目]+', ptext) \
                        and '单位' not in ptext and '消耗' not in ptext and '名称' not in ptext \
                        and not any(h in ptext for h in ('综合单价', '人工费', '材料费', '机械费', '综合费用')):
                    parent = ptext.replace(' ', '')
                    continue
                # 坑152：规格行（各列独立写「φ1200/H7500」「φ720 φ630…」「2.4 2.45 2.7」
                # 「900~1000 1100~1350」）夹在「项目」行与「综合单价」行之间，是
                # 子目的**规格变量**（井深/管径/直径×高度），不是消耗明细。
                # 原逻辑把它当消耗明细（实测 66+54 处），后果：
                # 名称被拼成 'φ1200/H7500φ1400/H8400…'、unit 变 '2400/H6745' 或
                # '900~10001100~1350'（超 40 直接撑爆 varchar(40)）。
                # 判据（本质）：费用行尚未开始 + 行内不含「资源名称形态」。
                # 资源名称要么含中文（平垫铁综合/合计工日），要么含 ≥2 连写字母牌号
                # （J427/C30/BLV）；规格行只有符号+数字，故按此区分。
                # 注意：必须看整行 cj —— 名称在左侧标签区(x<200)，只看列区会误删真消耗行。
                if not fee_started:
                    # 规格行 = 「短标签(单位)」形态：井深(m) / 适用管径(mm) /
                    # 井室净尺寸(长×宽×高)(m)，标签总长 <= 25。章说明里的
                    # 「建筑物高度(m)≤ 40≤60…」虽然也含关键词，但整段长几十上百字，
                    # 靠长度上限排除（实测曾误伤 23 处正文）。
                    lab_txt = ''.join(t for x, t in cj if x < min(centers) - 15).strip()
                    zone_txt = ''.join(t for x, t in cj if x >= min(centers) - 45)
                    short_label = 0 < len(lab_txt) <= 25
                    ends_unit = bool(re.search(r'[（(][^（()）]{1,12}[)）]\s*$', lab_txt))
                    spec_kw = any(k in lab_txt for k in (
                        '净尺寸', '管径', '井深', '规格', '直径', '高度', '重量',
                        '容量', '跨度', '长度', '断面', '厚度'))
                    # 无名称形态（纯符号+数字），且列区没有单位名 → 规格行
                    name_zone = lab_txt
                    no_name = (not any('\u4e00' <= ch <= '\u9fff' for ch in name_zone)
                               and not re.search(r'[A-Za-z]{2,}', name_zone))
                    has_unitname = bool(re.search(
                        r'(kg|KG|ｋｇ|台班|工日|个|套|台|根|块|组|座|只|副|片|千块|元)',
                        zone_txt))
                    # 计量单位行：紧跟在「项目」行下方的纯单位行（100m3 / 100m2 / 100m / 台…），
                    # 标签区为空、列区全是「数字+长度/面积/体积单位」，无中文名称。
                    # 例：3 册 p74 人工回填土 100m³ / 机械夯实 100m²。
                    # 它不是消耗明细（无资源名、无消耗量），丢弃即可；子目单位另由
                    # 「计量单位:」标签行给出（此表为「见表」，故 unit 留空属原书面貌）。
                    # 计量单位行（**优先判**）：紧跟「项目」行的纯单位行，标签区为空，
                    # 列区整体只由「数字 + 单位」反复拼接而成（t / 10t / 10套 /
                    # 100m3 / 100m2·天 …），不含任何资源名。
                    # 它既不是消耗明细也不是规格，丢弃即可（子目单位由「计量单位:」
                    # 标签行给出；此表写「见表」，故 unit 留空属原书面貌）。
                    UNITTOK = (r'(?:t|T|m3|m2|m|m³|m²|kg|KG|ｋｇ|个|套|台|根|块|组|座'
                               r'|只|副|片|千块|元|工日|台班|·|天)')
                    unit_only = (not name_zone.strip()
                        and bool(re.fullmatch(
                            r'[\d.\s()（）]*(?:%s[\d.\s()（）]*)+' % UNITTOK,
                            zone_txt.strip())))
                    is_spec_row = unit_only \
                        or (short_label and ends_unit and spec_kw) \
                        or (not name_zone.strip() and not has_unitname) \
                        or (not name_zone.strip()
                            and bool(re.search(r'\d+\s*/\s*[A-Za-z]', zone_txt)))
                    if zone_txt.strip() and is_spec_row:
                        continue
                # 消耗量行：最后一个非数字 span(不含竖排分类字)作单位，其余拼名称
                if has_num:
                    # 坑149：数量列印「—」是原书「无数值」占位，不是单位也不是名称。
                    # 不排除会把单位（台班/kg/工日）吃掉、把破折号拼进名称，
                    # 导致机械整行掉进材料表（实测 24233 行）+ 消耗量丢失 43430 行。
                    # 坑158补：资源名里的规格数字（「焊接钢管DN15」的 15、
                    # 「槽钢#16」的 16）落在**名称列区**（单位列左侧），
                    # 它不是消耗量，必须并回名称。判据 = 位置：数字的 x 在
                    # 单位列（最后一个非数字 span）左侧且仍属同一资源名段。
                    texts = [(x, t) for x, t in cj
                             if 60 <= x < max(centers) + 20 and not NUM_RE.match(t)
                             and t not in ('其', '中', '人', '工', '材', '料', '机', '械')
                             and t not in ('—', '－', '-', '')
                             # 坑156：原书括号包住的消耗量「（10.800）」被拆成
                             # 独立 span「(」「)」，既不是数字（NUM_RE 不匹配）
                             # 也不是单位，被 last 当单位、其余拼进资源名 →
                             # 名称变「钢轨()()()()()()」。括号是印刷体的数值
                             # 引导符，一律剔除，数量已由内层数字单独捕获。
                             and t not in ('(', ')', '（', '）')]
                    if texts:
                        d_unit = texts[-1][1]
                        ux = texts[-1][0]
                        # 名称列区：位于**单位列左侧**、且与单位左侧那串文字
                        # 边界间隙 <= CHAR_GAP_SPLIT 的数字（DN15 的 15 与 DN 的
                        # 间隙 0.18pt）。右边界取自 cjz，不能用起点差。
                        name_txt = [(x, t) for x, t in texts[:-1]]
                        box = {x: x1 for x, t, sz, x1 in cjz if not NUM_RE.match(t)}
                        pre_nums = []
                        if name_txt and box:
                            segs = [(x, box.get(x, x)) for x, _t in name_txt]
                            seg_right = max(b for _a, b in segs)
                            for x, t in cj:
                                if not NUM_RE.match(t) or x >= ux:
                                    continue
                                # 与名称段重叠（15 落在 DN 的框内，x=128.2<131.5）
                                # 或紧贴其右（间隙 <= 7.5pt）→ 属名称内嵌数字。
                                if any(a - 1.0 <= x <= b or 0 <= x - seg_right
                                       <= CHAR_GAP_SPLIT for a, b in segs):
                                    pre_nums.append((x, t))
                        nm = ''.join(t for x, t in sorted(name_txt + pre_nums))
                        if nm:
                            details.append((nm, d_unit, nums))
            # 写入子目（按编码合并续前页）
            for c, code in enumerate(codes_sorted):
                # 表头归位优先：表头区（编码行与首个费用行之间）给出的名称
                # 才对应原书「项目」单元格的本来结构；启发式只补表头归位
                # 未覆盖的部分（续前页无表头、表外正文等）。
                pn = (parent or parent_fallback).strip()
                if hdr_names[c]:
                    sn = hdr_names[c]
                    # 表头名已含父名时不再重复拼接
                    name = sn if (not pn or pn in sn) else (pn + ' ' + sn).strip()
                else:
                    # 坑153补：单列表「项目 | 名称」行会同时填进 parent 与
                    # subnames[0]（两者同源），拼出来是「人工场地平整 人工场地平整」。
                    sn = subnames[c].strip()
                    name = pn if (pn and pn == sn) else (pn + ' ' + sn).strip()
                fee = {lb: (vals[c] if c < len(vals) else None) for lb, vals in fees.items()}
                det = [{'name': nm, 'unit': un, 'val': vals[c] if c < len(vals) else None}
                       for nm, un, vals in details]
                if code in by_code:
                    item = by_code[code]
                    for lb, v in fee.items():
                        if not item['fees'].get(lb) and v:
                            item['fees'][lb] = v
                    if not item.get('name') and name:
                        item['name'] = name
                    existing = {(d['name'], d['unit'], d['val']) for d in item['details']}
                    for d in det:
                        k = (d['name'], d['unit'], d['val'])
                        if k not in existing:
                            item['details'].append(d)
                            existing.add(k)
                else:
                    by_code[code] = {
                        'code': code, 'bill_code': bill[c],
                        'name': name,
                        # 坑164：原书写「计量单位：见表」时，真实单位分列印在
                        # 表头最后一行。有分列单位就用它（造价端要能直接套价，
                        # 「见表」等于让人翻书，线上翻不了）；没有则照录标签值。
                        'unit': (hdr_units[c] if c < len(hdr_units) and hdr_units[c]
                                 else unit),
                        'page': pnum, 'chapter': int(code.split('-')[0]),
                        'fees': fee, 'details': det,
                    }
    doc.close()
    return list(by_code.values()), issues

def check(items):
    def num(v):
        if v in (None, '—', '', '-'):
            return 0.0
        try:
            return float(v)
        except Exception:
            return None
    ok = tot = 0
    bad = []
    for it in items:
        f = it['fees']
        vals = [num(f.get(k)) for k in ['人工费', '材料费', '机械费', '综合费用']]
        t = num(f.get('综合单价'))
        if any(v is None for v in vals) or t is None:
            bad.append((it['code'], 'NOFEE', f))
            continue
        tot += 1
        if abs(sum(vals) - t) <= 0.011:
            ok += 1
        else:
            bad.append((it['code'], t, sum(vals)))
    return ok, tot, bad

if __name__ == '__main__':
    reg = json.load(open('C:/Users/Administrator/WorkBuddy/sp/ln17_registry.json', encoding='utf-8'))
    src = sys.argv[1] if len(sys.argv) > 1 else reg['items'][5]['local']
    p0 = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    p1 = int(sys.argv[3]) if len(sys.argv) > 3 else None
    items, issues = parse_pdf(src, p0, p1)
    ok, tot, bad = check(items)
    print(f'子目数={len(items)} 守恒={ok}/{tot} 失败={len(bad)}')
    for b in bad[:10]:
        print('  BAD', b)
    for it in items[:4]:
        print(json.dumps(it, ensure_ascii=False)[:500])
    out = sys.argv[4] if len(sys.argv) > 4 else 'C:/Users/Administrator/WorkBuddy/sp/_ln17/ln17_items_test.json'
    json.dump(items, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('saved', out)
