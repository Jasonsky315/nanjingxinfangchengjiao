#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""南京住宅成交简报：大模型归因 + HTML 渲染（供 cloud_brief.py 复用）。

从 cloud_daily.py 抽出，不依赖本地 Excel / 抓取脚本。
"""

import datetime as dt
import html
import json
import os
from pathlib import Path

BASE_DIR = Path(os.environ.get("NJ_DATA_DIR") or Path(__file__).resolve().parent)
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://tokenhub.tencent.com/v1")
LLM_MODEL = os.environ.get("LLM_MODEL", "hy3")


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def e(s):
    """HTML 转义。"""
    return html.escape(str(s if s is not None else ""))


def display_name(x):
    """备案名后附括号标注推广名；推广名缺失或与备案名相同时只显示备案名。"""
    name = str(x.get("name") or "").strip()
    promo = str(x.get("promo") or "").strip()
    if promo and promo != name:
        return f"{name}（{promo}）"
    return name


def llm_analysis(data):
    """调用大模型生成三句话结论 + 重点楼盘归因，返回 dict。失败返回 None。"""
    if not LLM_API_KEY:
        log("未配置 LLM_API_KEY，跳过大模型归因，改用数据驱动分析。")
        return None

    city = data["city"]
    top = data["top_projects_day"][:5]
    prompt = f"""你是南京楼市数据分析师。以下是 {data['meta']['data_date']} 南京新建商品住宅成交数据（已排除车库车位等非住宅），请写简报分析文字。

全市：认购{city['book']}套、成交{city['sold']}套、合计{city['total']}套，有成交楼盘{city['active_projects']}个/共{city['total_projects']}个。
各区成交前三：{', '.join(x['dist']+str(x['total'])+'套' for x in data['districts'][:3])}。
重点区域（按网站原始标签分列，不做归并）：
{chr(10).join('- '+f['label']+'：当日认购'+str(f['day']['book'])+'/成交'+str(f['day']['sold'])+'/合计'+str(f['day']['total'])+'套，当月累计'+str(f['month']['total'])+'套；当日前三楼盘 '+('、'.join(p['name']+str(p['total'])+'套' for p in f['top_day'][:3]) or '无') for f in data.get('focus_districts', []))}
当日重点楼盘（认购/成交/合计/最新推售时间/推售套数）：
{chr(10).join(f"- {p['name']}（{p['dist']}）{p['book']}/{p['sold']}/{p['total']}，{p['launch_date'] or '无'} {p['launch_new'] or 0}套" for p in top)}

请严格输出 JSON（不要 markdown 代码块），格式：
{{
  "headline": "一句话标题，不超过25字",
  "points": ["结论1（含数据）", "结论2（含数据）", "结论3（含数据）"],
  "focus": {{
    "江北新区": "基于当日与当月成交数据的简要概括分析，2-3句，不臆测外部信息",
    "建邺区": "基于当日与当月成交数据的简要概括分析，2-3句，不臆测外部信息"
  }},
  "analysis": {{
    "楼盘名": "该楼盘成交情况的客观分析，1-2句，说明数据特征（如认购多成交少=待转化、成交多认购少=前期认购落地、推售时间与当前成交的关系），不要编造开盘价、地铁、学区等未提供的信息"
  }}
}}
要求：只基于给定数据，不臆测外部信息；文字简洁、专业、手机可读。"""

    try:
        import urllib.request
        payload = json.dumps({
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": 1500,
        }).encode("utf-8")
        req = urllib.request.Request(
            LLM_BASE_URL.rstrip("/") + "/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {LLM_API_KEY}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        content = result["choices"][0]["message"]["content"]
        content = content.strip()
        if content.startswith("```"):
            content = content.split("```")[1]
            if content.startswith("json"):
                content = content[4:]
        parsed = json.loads(content.strip())
        log(f"大模型归因生成成功：{len(parsed.get('analysis', {}))} 个楼盘")
        return parsed
    except Exception as ex:
        log(f"大模型归因失败（改用数据驱动分析）：{ex}")
        return None


def fallback_analysis(data):
    """无大模型时的纯数据驱动分析。"""
    top = data["top_projects_day"][:5]
    analysis = {}
    for p in top:
        bits = []
        if p["sold"] > 0 and p["book"] == 0:
            bits.append(f"当日{p['sold']}套全部为成交，属前期认购的签约落地")
        elif p["book"] > 0 and p["sold"] == 0:
            bits.append(f"当日{p['book']}套全部为认购、尚无成交，是后续观察签约转化的重点")
        elif p["book"] > 0 and p["sold"] > 0:
            bits.append(f"认购{p['book']}套、成交{p['sold']}套，认购成交同步推进")
        if p["launch_date"]:
            bits.append(f"最新推售{p['launch_date']}（{p['launch_new'] or 0}套）")
        bits.append(f"累计成交{p['sold_all']}套、未售{p['unsold']}套")
        analysis[p["name"]] = "；".join(bits) + "。"
    return analysis


def focus_analysis(data, ai=None):
    """浦口区 / 建邺区概括分析：优先用大模型结果，否则纯数据驱动。"""
    ai_focus = (ai or {}).get("focus") or {}
    out = {}
    ym = data["month"]["ym"]
    for f in data.get("focus_districts", []):
        label = f["label"]
        if isinstance(ai_focus, dict) and ai_focus.get(label):
            out[label] = ai_focus[label]
            continue
        d, m = f["day"], f["month"]
        tags = "、".join(f["labels"]) if f["labels"] else label
        bits = [
            f"按网站原始标签「{tags}」统计，当日认购 {d['book']} 套、成交 {d['sold']} 套，合计 {d['total']} 套，"
            f"占全市 {d['share']}%，涉及 {d['project_count']} 个有成交楼盘"
        ]
        if d["book"] > 0 and d["sold"] == 0:
            bits.append("当日全部为认购、尚无签约成交，后续关注认购转成交节奏")
        elif d["book"] == 0 and d["sold"] > 0:
            bits.append("当日全部为成交、无新增认购，以签约落地为主")
        elif d["book"] > 0 and d["sold"] > 0:
            bits.append("认购与成交同步推进")
        bits.append(
            f"当月（{ym}）累计 {m['total']} 套（认购 {m['book']} / 成交 {m['sold']}），"
            f"占全市当月 {m['share']}%，覆盖 {m['project_count']} 个楼盘"
        )
        if f["top_day"]:
            lead = "、".join(
                f"{display_name(p)} {p['total']} 套（认购 {p['book']} / 成交 {p['sold']}）"
                for p in f["top_day"][:3]
            )
            top_n = f["top_day"][:3]
            top3 = sum(p["total"] for p in top_n)
            conc = f"，前 {len(top_n)} 个楼盘合计 {top3} 套、占该区当日 {round(top3 / d['total'] * 100, 1)}%" if d["total"] else ""
            bits.append(f"当日楼盘前列：{lead}{conc}")
        if f["top_month"]:
            lead_m = "、".join(f"{display_name(p)} {p['total']} 套" for p in f["top_month"][:3])
            bits.append(f"当月累计前列：{lead_m}")
        if f["key"] == "pukou":
            bits.append("按网站原始标签「江北新区(浦口区)」统计，不含六合区，与「浦口区」标签分列、未做归并")
        out[label] = "；".join(bits) + "。"
    return out


# ---------------------------------------------------------------- HTML 渲染
def fmt_chg(v):
    if v is None:
        return "-"
    if v == "新增":
        return "由0转增"
    sign = "▲" if v > 0 else ("▼" if v < 0 else "")
    cls = "up" if v > 0 else ("dn" if v < 0 else "")
    return f'<span class="{cls}">{sign}{abs(v)}%</span>'


def render_trend_svg(trend):
    """日度趋势内联 SVG（认购/成交双线），数据不足返回空串。"""
    if len(trend) < 2:
        return ""
    W, H = 700, 240
    left, right, top, bottom = 46, 16, 20, 34
    vals = [t["total"] for t in trend]
    vmax = max(vals) or 1
    n = len(trend)
    def x(i):
        return left + (W - left - right) * (i / max(n - 1, 1))
    def y(v):
        return top + (H - top - bottom) * (1 - v / vmax)
    grid = []
    for k in range(4):
        gv = vmax * k / 3
        gy = y(gv)
        grid.append(f'<line class="grid" x1="{left}" x2="{W-right}" y1="{gy:.1f}" y2="{gy:.1f}"/>'
                    f'<text class="ax" x="{left-6}" y="{gy+4:.1f}" text-anchor="end">{gv:.0f}</text>')
    def pts(key, color, cls):
        p = " ".join(f"{x(i):.1f},{y(t[key]):.1f}" for i, t in enumerate(trend))
        dots = "".join(f'<circle cx="{x(i):.1f}" cy="{y(t[key]):.1f}" r="2.5" fill="{color}"/>' for i, t in enumerate(trend))
        return f'<polyline class="{cls}" points="{p}"/>{dots}'
    labels = []
    step = max(1, n // 6)
    for i, t in enumerate(trend):
        if i % step == 0 or i == n - 1:
            labels.append(f'<text class="ax" x="{x(i):.1f}" y="{H-10}" text-anchor="middle">{e(t["date"][5:])}</text>')
    return (f'<svg class="chart" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" aria-label="日度成交趋势">'
            + "".join(grid)
            + pts("book", "#2B54C7", "line-book")
            + pts("sold", "#C23A30", "line-sold")
            + "".join(labels) + "</svg>")


def render_focus_table(rows, when):
    """重点区域楼盘榜（当日 / 当月，含认购与成交）。"""
    if not rows:
        return f'<div class="empty"><b>暂无有成交楼盘</b>{when}该区域无新建商品住宅认购或成交记录。</div>'
    tr = "".join(
        f"<tr><td class='rk'>{i:02d}</td><td>{e(display_name(x))}</td><td>{e(x['dist'])}</td>"
        f"<td>{x['book']}</td><td>{x['sold']}</td><td class='n'>{x['total']}</td></tr>"
        for i, x in enumerate(rows, 1)
    )
    return ('<div class="tw"><table><thead><tr><th class="rk">#</th><th>楼盘</th><th>原始区域标签</th>'
            '<th>认购</th><th>成交</th><th>合计</th></tr></thead>'
            f'<tbody>{tr}</tbody></table></div>')


def render_focus(data, ai=None):
    """浦口区 / 建邺区专题：当日与当月 TOP10 楼盘 + 概括分析。"""
    focus = data.get("focus_districts") or []
    if not focus:
        return ""
    summary = focus_analysis(data, ai)
    d_short, ym = data["meta"]["data_date"], data["month"]["ym"]
    out = ['<section id="focus" data-track-section="focus"><h2>重点区域：浦口区 / 建邺区</h2>']
    for f in focus:
        d, m = f["day"], f["month"]
        out.append('<div class="focus-block">')
        out.append(f'<h3 class="focus-title">{e(f["label"])}'
                   f'<small>原始标签：{e("、".join(f["labels"]) or "-")}</small></h3>')
        out.append(
            '<dl class="focus-kpis">'
            f'<div><dt>当日合计</dt><dd>{d["total"]}<small>套 · 占全市 {d["share"]}%</small></dd></div>'
            f'<div><dt>当日认购 / 成交</dt><dd>{d["book"]} / {d["sold"]}<small>套</small></dd></div>'
            f'<div><dt>当月累计</dt><dd>{m["total"]}<small>套 · 占全市 {m["share"]}%</small></dd></div>'
            '</dl>'
        )
        out.append(f'<p class="focus-note">{e(summary.get(f["label"], ""))}</p>')
        out.append(f'<h4 class="subhead">当日成交前10楼盘（实际 {len(f["top_day"])} 个 · {e(d_short)}）</h4>')
        out.append(render_focus_table(f["top_day"], e(d_short)))
        out.append(f'<h4 class="subhead">当月成交前10楼盘（实际 {len(f["top_month"])} 个 · {e(ym)} 累计）</h4>')
        out.append(render_focus_table(f["top_month"], f"{e(ym)} 月"))
        out.append('</div>')
    out.append('<p class="rule-note"><b>分列口径</b>　浦口区按网站原始标签「江北新区(浦口区)」统计，'
               '不再纳入「江北新区(六合区)」，与「浦口区」等标签分列、不做归并；'
               '榜单按认购+成交合计降序，单位：套，仅含新建商品住宅。</p>')
    out.append('</section>')
    return "\n".join(out)


def cert_analysis(cert):
    """近一月取证与去化的纯数据概括。"""
    s = cert["summary"]
    if not s["buildings"]:
        return "统计窗口内暂无新建商品住宅取证楼栋记录。"
    bits = [
        f"近 {cert['days']} 天（{cert['window_start']} 至 {cert['window_end']}）"
        f"共 {s['buildings']} 栋住宅取证，涉及 {s['projects']} 个楼盘，入网 {s['sets']} 套"
    ]
    bits.append(
        f"截至数据日累计认购 {s['book']} 套、成交 {s['sold']} 套，"
        f"未售 {s['unsold']} 套，按套数口径整体去化率 {s['rate']}%"
    )
    if s["book_today"] or s["sold_today"]:
        bits.append(f"其中当日新增认购 {s['book_today']} 套、成交 {s['sold_today']} 套")
    else:
        bits.append("当日这批取证楼栋无新增认购与成交")
    if s["zero_rate_buildings"]:
        bits.append(f"{s['zero_rate_buildings']} 栋尚未产生认购或成交")
    if cert["by_dist"]:
        top = cert["by_dist"][:3]
        bits.append("入网套数前三区域：" + "、".join(
            f"{x['dist']} {x['sets']} 套（{x['buildings']} 栋）" for x in top))
    if cert["by_date"]:
        recent = max(cert["by_date"], key=lambda x: x["date"])
        bits.append(f"最近取证日 {recent['date']}，当日 {recent['buildings']} 栋、入网 {recent['sets']} 套")
    return "；".join(bits) + "。"


def render_cert_watch(data):
    """近一月新建商品住宅取证及去化模块（楼栋级，仅住宅，不含车位）。"""
    cert = data.get("cert_watch") or {}
    s = cert.get("summary") or {}
    if not cert or not s.get("buildings"):
        return ('<section id="cert" data-track-section="cert"><h2>近一月取证与去化</h2>'
                '<div class="empty"><b>暂无近一月住宅取证楼栋</b>'
                '统计窗口内无新建商品住宅楼栋入网取证记录。</div></section>')
    out = ['<section id="cert" data-track-section="cert"><h2>近一月取证与去化</h2>']
    out.append(
        f'<p class="focus-note">{e(cert_analysis(cert))}</p>'
        '<dl class="focus-kpis">'
        f'<div><dt>取证楼栋</dt><dd>{s["buildings"]}<small>栋 · {s["projects"]} 个楼盘</small></dd></div>'
        f'<div><dt>入网套数</dt><dd>{s["sets"]}<small>套 · 仅住宅</small></dd></div>'
        f'<div><dt>套数去化率</dt><dd>{s["rate"]}%<small>累计认购 {s["book"]} / 成交 {s["sold"]}</small></dd></div>'
        '</dl>'
    )
    # 按取证日期汇总
    date_rows = "".join(
        f"<tr><td>{e(x['date'])}</td><td>{x['buildings']}</td><td>{x['sets']}</td>"
        f"<td>{x['book']}</td><td>{x['sold']}</td><td class='n'>{x['rate']}%</td></tr>"
        for x in cert["by_date"]
    )
    out.append('<h4 class="subhead">按取证日期汇总</h4>')
    out.append('<div class="tw"><table><thead><tr><th>取证日期</th><th>楼栋</th><th>入网套数</th>'
               '<th>累计认购</th><th>累计成交</th><th>套数去化率</th></tr></thead>'
               f'<tbody>{date_rows}</tbody></table></div>')

    # 楼栋明细
    tr = "".join(
        f"<tr><td>{e(x['cert_date'])}</td><td>{e(display_name(x))}</td>"
        f"<td>{e(x['building'])}</td><td>{e(x['dist'])}</td><td>{x['sets']}</td>"
        f"<td>{x['book']}</td><td>{x['sold']}</td><td>{x['unsold']}</td>"
        f"<td class='n'>{x['rate']}%</td><td>{x['book_today']}/{x['sold_today']}</td></tr>"
        for x in cert["items"]
    )
    out.append(f'<h4 class="subhead">楼栋明细（{len(cert["items"])} 栋 · 按取证日期降序）</h4>')
    out.append('<div class="tw"><table><thead><tr><th>取证日期</th><th>楼盘（备案名 / 推广名）</th>'
               '<th>楼栋</th><th>区域</th><th>入网套数</th><th>累计认购</th><th>累计成交</th>'
               '<th>未售</th><th>套数去化率</th><th>当日认购/成交</th></tr></thead>'
               f'<tbody>{tr}</tbody></table></div>')
    out.append('<p class="rule-note"><b>取证口径</b>　取证日期取楼栋入网（预售/现售）日期，'
               f'窗口为 {e(cert["window_start"])} 至 {e(cert["window_end"])}（近 {cert["days"]} 天，含当日）；'
               '仅统计新建商品住宅楼栋，已排除车库、车位、储藏、商业等非住宅记录；'
               '套数去化率 =（累计认购 + 累计成交）÷ 入网套数，「当日认购/成交」为对应取证楼栋当日新增值。</p>')
    out.append('</section>')
    return "\n".join(out)


def render_html(data, ai, issue_no):
    m, c, mo = data["meta"], data["city"], data["month"]
    d = data["meta"]["data_date"]
    top = data["top_projects_day"][:5]

    # 结论
    if ai and ai.get("headline"):
        headline = e(ai["headline"])
        points = [e(x) for x in ai.get("points", [])[:3]]
    else:
        head = data["districts"][0]["dist"] if data["districts"] else "全市"
        headline = f"单日住宅成交 {c['total']} 套，{head}居前"
        points = [
            f"全市新建商品住宅当日<b>认购 {c['book']} 套、成交 {c['sold']} 套</b>，合计 {c['total']} 套，涉及 {c['active_projects']} 个楼盘。",
            f"成交前三区域：{('、'.join(x['dist']+' '+str(x['total'])+'套' for x in data['districts'][:3]))}。",
            f"当月（{mo['ym']}）累计 {mo['total']} 套，覆盖 {mo['days']} 个数据日。",
        ]
    if len(points) < 3:
        points += [f"监测住宅楼盘共 {c['total_projects']} 个。"] * (3 - len(points))
    points_html = "".join(
        f'<li><span class="tag">{t}</span><div><p>{p}</p></div></li>'
        for t, p in zip(["总量", "区域", "楼盘"], points[:3])
    )

    # 区域表
    dist_rows = "".join(
        f"<tr><td>{e(x['dist'])}</td><td>{x['book']}</td><td>{x['sold']}</td>"
        f"<td class='n'>{x['total']}</td><td>{x['active_projects']}</td></tr>"
        for x in data["districts"]
    )

    # 楼盘表
    top_rows = "".join(
        f"<tr><td>{e(display_name(x))}</td><td>{e(x['dist'])}</td><td>{x['book']}</td>"
        f"<td>{x['sold']}</td><td class='n'>{x['total']}</td></tr>"
        for x in top
    )

    # 归因
    analysis = (ai or {}).get("analysis") or fallback_analysis(data)
    plist = []
    for i, p in enumerate(top, 1):
        why = analysis.get(p["name"]) or fallback_analysis(data).get(p["name"], "暂无公开信息。")
        plist.append(
            f'<li><div class="pname"><span class="num">{i:02d}</span>{e(display_name(p))}</div>'
            f'<p class="pmeta">{e(p["dist"])} · 认购 {p["book"]} / 成交 {p["sold"]} · '
            f'最新推售 {e(p["launch_date"] or "-")} / {p["launch_new"] or 0} 套</p>'
            f'<p class="pwhy"><b>数据解读：</b>{e(why)}</p></li>'
        )
    plist_html = "".join(plist)

    # 重点区域（浦口区 / 建邺区）与近一月取证监测
    focus_html = render_focus(data, ai)
    cert_html = render_cert_watch(data)

    # 趋势
    svg = render_trend_svg(data["daily_trend"])
    if svg:
        trend_html = (
            '<h2>日度成交趋势</h2>' + svg +
            '<p class="tnote">蓝线为认购、红线为成交；数据日越多曲线越完整。</p>'
        )
    else:
        trend_html = (
            '<h2>成交趋势</h2><div class="empty"><b>趋势图待数据积累后自动生成</b>'
            f'目前仅有 {len(data["daily_trend"])} 个数据日，无法计算环比与趋势。<br>'
            '随每日数据积累自动补充，不使用估算值填充。</div>'
        )

    css = """
:root{--bg:#F6F7F9;--ink:#172033;--dim:#586277;--faint:#7D879A;--rule:#DCE1E8;--grid:#ECEFF3;--line:#2B54C7;--up:#C23A30;--dn:#1F7A50;--note:#9A6B1C}
:root[data-theme="dark"]{--bg:#10151F;--ink:#E4E8EF;--dim:#9AA4B5;--faint:#7A8497;--rule:#283142;--grid:#1B2330;--line:#86A2F2;--up:#F0857A;--dn:#5CC28E;--note:#E0B870}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#10151F;--ink:#E4E8EF;--dim:#9AA4B5;--faint:#7A8497;--rule:#283142;--grid:#1B2330;--line:#86A2F2;--up:#F0857A;--dn:#5CC28E;--note:#E0B870}}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg)}
body{color:var(--ink);font:16px/1.75 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased;font-variant-numeric:tabular-nums}
.wrap{max-width:760px;margin:0 auto;padding:32px 16px 40px}
p{margin:0 0 12px}h1{font-size:clamp(23px,5.4vw,31px);line-height:1.35;margin:0 0 20px;font-weight:700}
h2{font-size:19px;margin:0 0 16px;font-weight:700}
section{padding:32px 0 0;border-top:1px solid var(--rule);margin-top:32px}
header+section{border-top:0;padding-top:0;margin-top:40px}
.up{color:var(--up)}.dn{color:var(--dn)}
.org{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:40px}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px}
.brand small{display:block;font-weight:400;color:var(--dim);font-size:12px}
.issue{text-align:right;font-size:12px;color:var(--faint)}
.facts{display:flex;flex-wrap:wrap;column-gap:32px;row-gap:10px;margin:0;font-size:14px}
.facts dt{color:var(--faint);font-size:12px}.facts dd{margin:0}
.cadence{font-size:13px;color:var(--dim);margin:16px 0 0}
.points{list-style:none;margin:0;padding:0}
.points li{border-top:1px solid var(--grid);padding:14px 0}
.points li:first-child{border-top:0;padding-top:0}
.points .tag{color:var(--line);font-weight:600}
.readout{display:flex;align-items:baseline;flex-wrap:wrap;gap:14px;margin:0 0 6px}
.readout .big{font-size:clamp(40px,11vw,56px);font-weight:700;line-height:1.05}
.readout .u{font-size:15px;color:var(--dim)}.readout .d{font-size:17px;font-weight:600}
.readout-sub{font-size:14px;color:var(--dim);margin:0 0 14px}
.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:1px;background:var(--rule);border:1px solid var(--rule);margin:18px 0 0}
.kpis div{background:var(--bg);padding:14px 12px}
.kpis dt{font-size:12px;color:var(--faint);margin:0 0 4px}
.kpis dd{margin:0;font-size:21px;font-weight:700}
.kpis dd small{font-size:12px;color:var(--dim);font-weight:400}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:9px 4px;border-bottom:1px solid var(--grid);text-align:right;white-space:nowrap}
th{font-size:12px;color:var(--faint);font-weight:500;border-bottom:1px solid var(--rule)}
th:first-child,td:first-child{text-align:left;white-space:normal}
th.rk,td.rk{text-align:center;color:var(--faint);font-size:12px;white-space:nowrap}
td.n{font-weight:600}tr:last-child td{border-bottom:0}
.focus-block{margin-top:30px}
.focus-block:first-of-type{margin-top:0}
.focus-title{font-size:17px;margin:0 0 12px;font-weight:700}
.focus-title small{display:block;font-size:12px;color:var(--faint);font-weight:400;margin-top:2px}
.focus-kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:1px;background:var(--rule);border:1px solid var(--rule)}
.focus-kpis div{background:var(--bg);padding:10px}
.focus-kpis dt{font-size:12px;color:var(--faint);margin:0 0 2px}
.focus-kpis dd{margin:0;font-size:18px;font-weight:700}
.focus-kpis dd small{display:block;font-size:11px;color:var(--dim);font-weight:400}
.focus-note{font-size:13px;color:var(--dim);margin:12px 0 16px;line-height:1.8}
.subhead{font-size:14px;font-weight:600;margin:18px 0 8px;color:var(--ink)}
.tw{overflow-x:auto}.tnote{font-size:13px;color:var(--dim);margin:12px 0 0}
.plist{list-style:none;margin:0;padding:0}
.plist li{padding:14px 0;border-top:1px solid var(--grid)}
.plist li:first-child{border-top:0;padding-top:0}
.pname{font-size:16px;font-weight:700}.pname .num{color:var(--faint);font-size:13px;font-weight:500;margin-right:6px}
.pmeta{font-size:13px;color:var(--dim);margin:2px 0 6px}
.pwhy{font-size:14px;margin:0}.pwhy b{color:var(--line)}
.empty{border:1px dashed var(--rule);padding:22px 16px;text-align:center;color:var(--dim);font-size:14px;line-height:1.8}
.empty b{display:block;color:var(--ink);font-size:15px;margin-bottom:4px}
.rule-note{border-left:2px solid var(--note);padding:2px 0 2px 12px;margin:16px 0 0;font-size:13px;color:var(--dim);line-height:1.75}
.rule-note b{color:var(--note)}
.chart{display:block;width:100%;height:auto}
.chart .grid{stroke:var(--grid);stroke-width:1}.chart .ax{fill:var(--faint);font-size:12px}
.chart .line-book{fill:none;stroke:#2B54C7;stroke-width:2}
.chart .line-sold{fill:none;stroke:#C23A30;stroke-width:2}
footer{margin-top:44px;padding-top:18px;border-top:1px solid var(--rule);font-size:13px;color:var(--dim);text-align:center}
@media (max-width:600px){.wrap{padding-top:20px}.org{margin-bottom:32px}
.facts{display:grid;grid-template-columns:1fr 1fr;column-gap:16px}
.kpis dd{font-size:18px}.kpis div{padding:12px 8px}
.focus-kpis dd{font-size:16px}.focus-kpis div{padding:8px 6px}
table{font-size:13px}th,td{padding:8px 2px}}
"""

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>南京住宅成交简报 {e(d)}</title><style>{css}</style></head>
<body><div class="wrap">
<header>
 <div class="org"><span class="brand">南京住宅成交监测<small>新建商品住宅 · 每日简报</small></span>
 <span class="issue">{e(d)}<br>第 {issue_no:03d} 期</span></div>
 <h1>{headline}</h1>
 <dl class="facts">
  <div><dt>数据日期</dt><dd>{e(d)}</dd></div>
  <div><dt>实际推送</dt><dd>{e(m.get('pushed_at') or m.get('generated_at') or '—')}（北京时间）</dd></div>
  <div><dt>监测范围</dt><dd>{c['total_projects']:,} 个住宅楼盘</dd></div>
  <div><dt>口径</dt><dd>新建商品住宅</dd></div>
 </dl>
 <p class="cadence">本页每日更新，实际推送日期与时间见上方（北京时间，页面生成后即刻发布）；链接不变，收藏一次即可。</p>
</header>
<section id="overview" data-track-section="overview"><h2>今日三句话</h2>
 <ul class="points">{points_html}</ul></section>
<section id="city" data-track-section="city"><h2>全市成交</h2>
 <div class="readout"><span class="big">{c['total']}</span><span class="u">套</span><span class="d">当日销售合计 {fmt_chg(c['chg_total'])}</span></div>
 <p class="readout-sub">认购 + 成交；上一数据日 {e(m['prev_date'] or '无')}。</p>
 <dl class="kpis">
  <div><dt>当日认购</dt><dd>{c['book']} <small>套 {fmt_chg(c['chg_book'])}</small></dd></div>
  <div><dt>当日成交</dt><dd>{c['sold']} <small>套 {fmt_chg(c['chg_sold'])}</small></dd></div>
  <div><dt>当月累计</dt><dd>{mo['total']} <small>套</small></dd></div>
 </dl>
 <p class="tnote">当月（{e(mo['ym'])}）累计认购 {mo['book']} 套、成交 {mo['sold']} 套，覆盖 {mo['days']} 个数据日。</p>
</section>
<section id="districts" data-track-section="districts"><h2>各区成交</h2>
 <div class="tw"><table><thead><tr><th>区域</th><th>认购</th><th>成交</th><th>合计</th><th>活跃楼盘</th></tr></thead>
 <tbody>{dist_rows}</tbody></table></div>
 <p class="tnote">单位：套，按销售合计降序。</p>
 <p class="rule-note"><b>口径提示</b>　江北新区为功能区，与浦口区/六合区存在统计重叠，按网站原始标签分列，不做归并。</p>
</section>
{focus_html}
{cert_html}
<section id="projects" data-track-section="projects"><h2>重点楼盘</h2>
 <div class="tw"><table><thead><tr><th>楼盘</th><th>区域</th><th>认购</th><th>成交</th><th>合计</th></tr></thead>
 <tbody>{top_rows}</tbody></table></div>
 <p class="tnote">当日 TOP5。</p>
 <ul class="plist">{plist_html}</ul>
 <p class="rule-note"><b>判断边界</b>　以上为基于成交数据的客观解读，不构成购房或投资建议；实际房源与价格以售楼处公示为准。</p>
</section>
<section id="trend" data-track-section="trend">{trend_html}</section>
<section id="notes" data-track-section="notes"><h2>口径说明</h2>
 <p style="font-size:14px;color:var(--dim)">统计对象为新建商品住宅。项目层要求用途含「住宅」，楼栋层排除车库、车位、地库、地下、储藏、商业、商铺、门面、办公、酒店、人防等非住宅记录。项目级「今日认购/成交」会把地下车库计入，本简报一律使用楼栋级住宅数据汇总，不含车位。楼盘名称以备案名为主，括号内为推广名（推广名与备案名相同或缺失时不标注）。</p>
 <p class="rule-note"><b>时点说明</b>　「今日认购/成交」为网站实时值，抓取时点后仍可能变动；本简报以 {e(m.get('captured_at') or '当日')} 的抓取数据为准。本版实际推送时间 {e(m.get('pushed_at_full') or m.get('pushed_at') or '—')}（北京时间），非固定时点。</p>
</section>
<section id="sources" data-track-section="sources"><h2>信息来源</h2>
 <p style="font-size:14px;color:var(--dim)">成交数据来自南京网上房地产公开楼盘表；楼盘归因基于本表成交结构与推售记录，未引入未经核实的外部信息。</p>
 <p class="disclaim" style="font-size:13px;color:var(--faint)">仅供参考，不构成购房或投资建议。</p>
</section>
<footer>来源：公开数据整理</footer>
</div></body></html>"""

