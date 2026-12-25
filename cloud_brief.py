#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""南京住宅成交简报 · 云端无服务器版

数据来源：腾讯在线表格（不读本地 Excel / 本地文件）
  全市每日汇总 / 各区每日汇总 / 楼盘每日成交  三张子表
流程：
  读取在线表格 → 计算全市/各区/重点楼盘/日度与月度趋势
  → （可选）大模型归因 → 渲染手机端 HTML
  → 活页 CLI 发布到固定页面（链接不变）
  → 校验本版是否已推微信；若被平台同日去重抑制，则强制补推一次（兜底）

用法：
  python cloud_brief.py                      # 生成当天简报并发布
  python cloud_brief.py --date 2026-12-22 --no-push
  python cloud_brief.py --no-fetch           # 当日数据缺失时不自动补抓

环境变量：
  TDOC_TOKEN / TDOC_FILE_ID   腾讯文档个人 Token 与在线表格 id
  LIVEPAGE_TOKEN              活页长期 API token（sk-space-...），缺省则只生成不发布
  LIVEPAGE_PAGE_ID            固定页面 id（默认已配置）
  LIVEPAGE_FORCE_NOTIFY       1=开启发布后兜底推送（缺省开启），0=只靠平台 auto_push
  LIVEPAGE_QUIET              1=静默发布，不提醒任何人（此时不兜底推送）
  LIVEPAGE_MCP_URL            活页 MCP 端点（缺省见 LIVEPAGE_MCP_URL 常量）
  LLM_API_KEY                 大模型 key（可选；缺省用数据驱动分析）
"""

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import brief_render as R  # noqa: E402
import cloud_job as J  # noqa: E402

SHEET_CITY = "全市每日汇总"
SHEET_DIST = "各区每日汇总"
SHEET_PROJ = "楼盘每日成交"
SHEET_CERT = "近一月取证楼栋"
BJ_TZ = dt.timezone(dt.timedelta(hours=8))  # 云端 runner 为 UTC，页面时间统一按北京时间

# 重点分析区域：按网站原始标签匹配，不做归并；浦口区只取江北新区(浦口区)，不含六合区
FOCUS_DISTRICTS = [
    {"key": "pukou", "label": "浦口区", "match": lambda s: s == "江北新区(浦口区)"},
    {"key": "jianye", "label": "建邺区", "match": lambda s: s == "建邺区"},
]
CERT_WINDOW_DAYS = 30

DEFAULT_PAGE_ID = "01MAEB5XSC42Y25ECNREAZN5WA"
ISSUE_BASE = dt.date(2026, 12, 22)
LIVEPAGE_MCP_URL = "https://getlivepage.com/mcp?surface=v2&toolsets=core,workspace"

# publish() 完成后回填本次「微信兜底推送」结果，供主流程汇报
PUSH_RESULT = {"state": "未执行", "detail": ""}


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def n(v):
    s = str(v if v is not None else "").replace(",", "").strip()
    if not s:
        return 0
    try:
        return int(float(s))
    except ValueError:
        return 0


# ---------------------------------------------------------------- 读取在线表格
def _sheet_index(cli, file_id):
    r = cli.call("sheet-mcp", "get_sheet_info", {"file_id": file_id})
    j = cli.find_json(r)
    return {s.get("sheet_name"): s for s in (j.get("sheets") or [])}


def read_sheet(cli, file_id, name, chunk=800):
    """读取一张子表的全部数据，返回 [{列名: 值}]。"""
    info = _sheet_index(cli, file_id).get(name)
    if not info:
        raise RuntimeError(f"在线表格里没有子表「{name}」")
    sid = info["sheet_id"]
    used = info.get("used_range") or {}
    n_rows = int(used.get("row_count") or 0)
    n_cols = max(1, int(used.get("col_count") or 0))
    if n_rows == 0:
        return []
    header, out = None, []
    start = 0
    while start < n_rows:
        end = min(start + chunk, n_rows) - 1
        r = cli.call("sheet-mcp", "get_cell_data", {
            "file_id": file_id, "sheet_id": sid,
            "start_row": start, "end_row": end,
            "start_col": 0, "end_col": n_cols - 1,
            "return_csv": True,
        })
        text = cli.find_json(r).get("csv_data") or ""
        for row in csv.reader(io.StringIO(text)):
            if header is None:
                header = [c.strip() for c in row]
                continue
            if not any((c or "").strip() for c in row):
                continue
            vals = (row + [""] * len(header))[:len(header)]
            out.append(dict(zip(header, vals)))
        start += chunk
    return out


# ---------------------------------------------------------------- 计算
def build_focus(districts, dist_rows, proj_rows, day_list, pm, date_str, prev_date,
                ym, city_total, month_total, chg):
    """重点区域（江北新区 / 建邺区）当日与当月楼盘榜及汇总。"""
    out = []
    for fd in FOCUS_DISTRICTS:
        match = fd["match"]
        seen = set()
        for r in dist_rows + proj_rows:
            name = str(r.get("区域") or "").strip()
            if match(name):
                seen.add(name)
        d_cur = [x for x in districts if match(x["dist"])]
        day_book = sum(x["book"] for x in d_cur)
        day_sold = sum(x["sold"] for x in d_cur)
        day_total = day_book + day_sold
        day_proj = sum(x["active_projects"] for x in d_cur)

        prev_total = 0
        if prev_date:
            for r in dist_rows:
                if str(r.get("数据日期") or "").strip()[:10] == prev_date and match(str(r.get("区域") or "").strip()):
                    prev_total += n(r.get("认购")) + n(r.get("成交"))

        m_book = m_sold = 0
        for k, p in pm.items():
            if match(p["dist"]):
                m_book += p["book"]
                m_sold += p["sold"]
        m_total = m_book + m_sold

        t_day = [x for x in day_list if match(x["dist"])]
        t_month = [p for p in pm.values() if match(p["dist"]) and p["total"] > 0]
        t_day.sort(key=lambda x: (-x["total"], -x["sold"], x["name"]))
        t_month.sort(key=lambda x: (-x["total"], -x["sold"], x["name"]))

        out.append({
            "key": fd["key"],
            "label": fd["label"],
            "labels": sorted(seen),
            "day": {
                "book": day_book, "sold": day_sold, "total": day_total,
                "active_projects": day_proj,
                "share": round(day_total / city_total * 100, 1) if city_total else 0.0,
                "chg_total": chg(day_total, prev_total) if prev_date else None,
                "prev_total": prev_total if prev_date else None,
                "project_count": len(t_day),
            },
            "month": {
                "book": m_book, "sold": m_sold, "total": m_total,
                "share": round(m_total / month_total * 100, 1) if month_total else 0.0,
                "project_count": len(t_month),
            },
            "top_day": t_day[:10],
            "top_month": t_month[:10],
        })
    return out


def build_cert_watch(rows, date_str):
    """近一个月住宅取证及去化：按楼栋汇总取证日期、入网套数、认购/成交与套数去化率。"""
    cut = (dt.date.fromisoformat(date_str)
           - dt.timedelta(days=CERT_WINDOW_DAYS)).isoformat()
    items = []
    for r in rows:
        if str(r.get("数据日期") or "").strip()[:10] != date_str:
            continue
        cdate = str(r.get("取证日期") or "").strip()[:10]
        if not cdate or not (cut <= cdate <= date_str):
            continue
        sets = n(r.get("取证套数"))
        book = n(r.get("累计认购"))
        sold = n(r.get("累计成交"))
        items.append({
            "cert_date": cdate,
            "dist": str(r.get("区域") or "").strip(),
            "name": str(r.get("楼盘名称") or "").strip(),
            "promo": str(r.get("推广名") or "").strip(),
            "building": str(r.get("楼栋") or "").strip(),
            "sets": sets, "book": book, "sold": sold,
            "unsold": n(r.get("未售套数")),
            "rate": round((book + sold) / sets * 100, 1) if sets else 0.0,
            "book_today": n(r.get("当日认购")),
            "sold_today": n(r.get("当日成交")),
        })
    items.sort(key=lambda x: (x["cert_date"], x["sets"], x["dist"], x["name"], x["building"]),
               reverse=True)

    by_date, by_dist = defaultdict(lambda: [0, 0, 0, 0]), defaultdict(lambda: [0, 0, 0, 0])
    for x in items:
        for bucket, key in ((by_date, x["cert_date"]), (by_dist, x["dist"])):
            a = bucket[key]
            a[0] += 1
            a[1] += x["sets"]
            a[2] += x["book"]
            a[3] += x["sold"]

    def pack(bucket, key_name):
        out = []
        for k, v in bucket.items():
            out.append({key_name: k, "buildings": v[0], "sets": v[1],
                        "book": v[2], "sold": v[3],
                        "rate": round((v[2] + v[3]) / v[1] * 100, 1) if v[1] else 0.0})
        return out

    total_sets = sum(x["sets"] for x in items)
    total_book = sum(x["book"] for x in items)
    total_sold = sum(x["sold"] for x in items)
    return {
        "window_start": cut, "window_end": date_str, "days": CERT_WINDOW_DAYS,
        "summary": {
            "buildings": len(items),
            "projects": len({x["name"] for x in items}),
            "sets": total_sets, "book": total_book, "sold": total_sold,
            "unsold": sum(x["unsold"] for x in items),
            "rate": round((total_book + total_sold) / total_sets * 100, 1) if total_sets else 0.0,
            "book_today": sum(x["book_today"] for x in items),
            "sold_today": sum(x["sold_today"] for x in items),
            "zero_rate_buildings": sum(1 for x in items if x["book"] + x["sold"] == 0),
        },
        "by_date": pack(by_date, "date"),
        "by_dist": sorted(pack(by_dist, "dist"), key=lambda x: (-x["sets"], x["dist"])),
        "items": items,
    }


def build_data(city_rows, dist_rows, proj_rows, date_str, cert_rows=None):
    city_by_date = {}
    for r in city_rows:
        d = str(r.get("数据日期") or "").strip()[:10]
        if d:
            city_by_date[d] = r  # 同日重复取最后一条
    dates = sorted(city_by_date)
    if not dates:
        raise SystemExit("在线表格「全市每日汇总」为空，无法生成简报")
    if date_str is None:
        date_str = dates[-1]
    if date_str not in city_by_date:
        raise SystemExit(f"在线表格没有 {date_str} 的数据；已有日期：{dates[0]} ~ {dates[-1]}")

    cur_city = city_by_date[date_str]
    idx = dates.index(date_str)
    prev_date = dates[idx - 1] if idx > 0 else None
    prev_city = city_by_date.get(prev_date) if prev_date else None

    def cval(row, col):
        return n(row.get(col)) if row else 0

    city_book, city_sold = cval(cur_city, "今日认购合计"), cval(cur_city, "今日成交合计")
    city_total = city_book + city_sold
    prev_book, prev_sold = cval(prev_city, "今日认购合计"), cval(prev_city, "今日成交合计")
    prev_total = prev_book + prev_sold

    # 各区当日（城区表每日写入全部区，含 0 值行）
    districts = []
    for r in dist_rows:
        if str(r.get("数据日期") or "").strip()[:10] != date_str:
            continue
        districts.append({
            "dist": str(r.get("区域") or "未知").strip(),
            "book": n(r.get("认购")), "sold": n(r.get("成交")),
            "total": n(r.get("销售合计")),
            "active_projects": n(r.get("活跃楼盘数")),
        })
    districts.sort(key=lambda x: (-x["total"], -x["sold"], x["dist"]))

    # 当月累计（全市表按日求和）
    ym = date_str[:7]
    m_dates = [d for d in dates if d.startswith(ym)]
    m_book = sum(cval(city_by_date[d], "今日认购合计") for d in m_dates)
    m_sold = sum(cval(city_by_date[d], "今日成交合计") for d in m_dates)

    # 重点楼盘：当日
    day_src = [r for r in proj_rows
               if str(r.get("数据日期") or "").strip()[:10] == date_str]
    day_list = []
    for r in day_src:
        b, s = n(r.get("今日认购")), n(r.get("今日成交"))
        if b + s <= 0:
            continue
        day_list.append({
            "dist": str(r.get("区域") or "").strip(),
            "name": str(r.get("楼盘名称") or "").strip(),
            "promo": str(r.get("推广名") or "").strip(),
            "pid": str(r.get("项目ID") or "").strip(),
            "book": b, "sold": s, "total": b + s,
            "launch_date": str(r.get("最新推售时间") or "").strip()[:10],
            "launch_new": n(r.get("最新推售套数")),
            "sold_all": n(r.get("累计成交")),
            "unsold": n(r.get("未售套数")),
            "link": "",
        })
    day_list.sort(key=lambda x: (-x["total"], -x["sold"], x["name"]))
    top_day = day_list[:10]

    # 重点楼盘：当月累计
    pm = defaultdict(lambda: {"book": 0, "sold": 0, "total": 0, "dist": "", "name": "",
                              "promo": "", "pid": "", "launch_date": "", "launch_new": 0,
                              "sold_all": 0, "unsold": 0, "link": ""})
    for r in proj_rows:
        d = str(r.get("数据日期") or "").strip()[:10]
        if not d.startswith(ym):
            continue
        key = str(r.get("项目ID") or r.get("楼盘名称") or "").strip()
        p = pm[key]
        p["book"] += n(r.get("今日认购"))
        p["sold"] += n(r.get("今日成交"))
        p["total"] += n(r.get("今日认购")) + n(r.get("今日成交"))
        p["dist"] = str(r.get("区域") or "").strip()
        p["name"] = str(r.get("楼盘名称") or "").strip()
        p["promo"] = str(r.get("推广名") or "").strip()
        p["pid"] = str(r.get("项目ID") or "").strip()
        p["launch_date"] = str(r.get("最新推售时间") or "").strip()[:10]
        p["launch_new"] = n(r.get("最新推售套数"))
        p["sold_all"] = n(r.get("累计成交"))
        p["unsold"] = n(r.get("未售套数"))
    top_month = sorted(pm.values(), key=lambda x: (-x["total"], -x["sold"], x["name"]))[:10]

    # 趋势
    daily_trend = [{
        "date": d,
        "book": cval(city_by_date[d], "今日认购合计"),
        "sold": cval(city_by_date[d], "今日成交合计"),
        "total": cval(city_by_date[d], "今日认购合计") + cval(city_by_date[d], "今日成交合计"),
    } for d in dates]

    monthly = defaultdict(lambda: {"book": 0, "sold": 0, "total": 0, "days": set()})
    for t in daily_trend:
        m = monthly[t["date"][:7]]
        m["book"] += t["book"]
        m["sold"] += t["sold"]
        m["total"] += t["total"]
        m["days"].add(t["date"])
    monthly_trend = [
        {"month": k, "book": v["book"], "sold": v["sold"], "total": v["total"],
         "days": len(v["days"])}
        for k, v in sorted(monthly.items())
    ]

    def chg(cur_v, prev_v):
        if prev_date is None:
            return None
        if prev_v == 0:
            return None if cur_v == 0 else "新增"
        return round((cur_v - prev_v) / prev_v * 100, 1)

    active = sum(x["active_projects"] for x in districts)
    if active == 0:
        active = sum(1 for r in day_src if n(r.get("今日认购")) + n(r.get("今日成交")) > 0)

    return {
        "meta": {
            "data_date": date_str,
            "generated_at": dt.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "pushed_at": dt.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M"),
            "pushed_at_full": dt.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "captured_at": str(cur_city.get("抓取时间") or "").strip(),
            "available_dates": dates,
            "prev_date": prev_date,
            "source": "腾讯在线表格「南京住宅成交监测（云端同步）」",
            "scope": "新建商品住宅（已排除车库/车位/储藏/商业等非住宅）",
        },
        "city": {
            "book": city_book, "sold": city_sold, "total": city_total,
            "prev_book": prev_book, "prev_sold": prev_sold, "prev_total": prev_total,
            "chg_book": chg(city_book, prev_book),
            "chg_sold": chg(city_sold, prev_sold),
            "chg_total": chg(city_total, prev_total),
            "active_projects": active,
            "total_projects": n(cur_city.get("住宅项目数")),
            "total_buildings": n(cur_city.get("住宅楼栋数")),
        },
        "month": {
            "ym": ym, "book": m_book, "sold": m_sold,
            "total": m_book + m_sold, "days": len(m_dates),
        },
        "districts": districts,
        "focus_districts": build_focus(
            districts, dist_rows, proj_rows, day_list, pm, date_str, prev_date,
            ym, city_total, m_book + m_sold, chg),
        "top_projects_day": top_day,
        "top_projects_month": top_month,
        "cert_watch": build_cert_watch(cert_rows or [], date_str),
        "daily_trend": daily_trend,
        "monthly_trend": monthly_trend,
    }


# ---------------------------------------------------------------- 发布
def _manifest(data, date_str):
    c = data["city"]
    head = data["districts"][0]["dist"] if data["districts"] else "全市"
    return {
        "title": f"南京住宅成交简报 {date_str}",
        "entry": "index.html",
        "kind": "html",
        "via": "cloud-brief-v1",
        "update_cadence": {"every": "daily", "at": "20:30"},
        "share": {
            "title": f"南京住宅成交简报 {date_str[5:]}：当日成交 {c['total']} 套",
            "desc": f"{head}居前，仅含新建商品住宅",
        },
        "sections": [
            {"id": "overview", "title": "今日三句话", "anchor": "overview"},
            {"id": "city", "title": "全市成交", "anchor": "city"},
            {"id": "districts", "title": "各区成交", "anchor": "districts"},
            {"id": "focus", "title": "浦口区与建邺区", "anchor": "focus"},
            {"id": "cert", "title": "近一月取证与去化", "anchor": "cert"},
            {"id": "projects", "title": "重点楼盘", "anchor": "projects"},
            {"id": "trend", "title": "成交趋势", "anchor": "trend"},
            {"id": "notes", "title": "口径说明", "anchor": "notes"},
            {"id": "sources", "title": "信息来源", "anchor": "sources"},
        ],
    }


def _mcp_call(token, name, arguments, timeout=30):
    """调用活页 MCP 端点的一个工具，返回 result 字典。"""
    url = os.environ.get("LIVEPAGE_MCP_URL", "").strip() or LIVEPAGE_MCP_URL
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer " + token,
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    if "error" in payload:
        raise RuntimeError(f"MCP 错误：{payload['error']}")
    return payload.get("result") or {}


def _result_text(result):
    return "\n".join(
        c.get("text", "") for c in (result.get("content") or [])
        if isinstance(c, dict) and c.get("type") == "text")


def _result_records(result):
    sc = result.get("structuredContent") or {}
    return [r for r in (sc.get("records") or []) if isinstance(r, dict)]


def ensure_wechat_push(token, page_id, data, date_str, version_seq=None):
    """发布后兜底：本版若未被平台自动推微信（同日重复版本会被抑制），强制补推一次到本人微信。

    返回 (是否成功/无需推送, 说明)。兜底失败不影响发布结果，但会如实写进日志。
    """
    if os.environ.get("LIVEPAGE_QUIET") == "1":
        return True, "静默发布（LIVEPAGE_QUIET=1），按约定不提醒任何人"
    if os.environ.get("LIVEPAGE_FORCE_NOTIFY", "1").strip() == "0":
        return True, "兜底推送已关闭（LIVEPAGE_FORCE_NOTIFY=0）"

    try:
        hist = _mcp_call(token, "notify",
                         {"action": "history", "page_id": page_id, "limit": 10})
    except Exception as e:
        return False, f"查询推送历史失败：{type(e).__name__}: {str(e)[:200]}"

    recs = _result_records(hist)
    if version_seq is not None:
        done = [r for r in recs
                if r.get("version") == version_seq and r.get("status") == "sent"]
        if done:
            return True, (f"平台已自动推送本版 V{version_seq}"
                          f"（送达 {done[0].get('delivered', '?')} 人），无需兜底")
    else:
        now = dt.datetime.now(dt.timezone.utc)
        for r in recs:
            try:
                at = dt.datetime.fromisoformat(str(r.get("at", "")).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if r.get("status") == "sent" and abs((now - at).total_seconds()) < 600:
                return True, "平台刚自动推送过（10 分钟内），无需兜底"

    c = data["city"]
    head = data["districts"][0]["dist"] if data["districts"] else "全市"
    card = {
        "title": f"南京住宅成交简报 {date_str[5:]}",
        "desc": (f"单日住宅成交 {c['total']} 套（认购{c['book']}/成交{c['sold']}），"
                 f"{head}居前，仅含新建商品住宅"),
    }
    try:
        res = _mcp_call(token, "notify", {
            "action": "push", "page_id": page_id,
            "to": ["me"], "force": True, "card": card,
        })
    except Exception as e:
        return False, f"兜底推送调用失败：{type(e).__name__}: {str(e)[:200]}"

    text = _result_text(res)
    sent = [r for r in _result_records(res) if r.get("status") == "sent"]
    if sent and (sent[0].get("delivered") or 0) >= 1:
        return True, f"已强制补推 V{sent[0].get('version', '?')}，送达 {sent[0].get('delivered')} 人"
    if (res.get("structuredContent") or {}).get("pushed") is True:
        return True, "已强制补推（平台回执 pushed=true）"
    if "送到" in text or "已送达" in text:
        return True, "已强制补推：" + text[:160].replace("\n", " ")
    # auto_push 的记录可能比发布回执晚几百毫秒落库；此时 history 尚未查到本版，
    # 兜底 force 推送会被平台以「这一版已经推到过」去重拒绝。复查历史确认即可。
    if "已经推到过" in text or "已经推过" in text:
        try:
            hist2 = _mcp_call(token, "notify",
                              {"action": "history", "page_id": page_id, "limit": 10})
            recs2 = _result_records(hist2)
            if version_seq is not None:
                done2 = [r for r in recs2
                         if r.get("version") == version_seq and r.get("status") == "sent"]
            else:
                done2 = [r for r in recs2 if r.get("status") == "sent"]
            if done2:
                return True, (f"平台 auto_push 已送达本版 V{done2[0].get('version', '?')}"
                              f"（送达 {done2[0].get('delivered', '?')} 人），兜底无需重发")
        except Exception:
            pass
        return True, "平台提示本版已推送过（同版去重抑制），视为已送达"
    return False, "兜底推送未确认送达：" + (text[:200].replace("\n", " ") or "无回执")


def publish(html_path, data, date_str):
    """用活页 CLI 发布到固定页面。返回 True/False。"""
    token = os.environ.get("LIVEPAGE_TOKEN", "").strip()
    if not token:
        log("未配置 LIVEPAGE_TOKEN，跳过发布（HTML 已生成，可稍后补发）")
        return False
    page_id = os.environ.get("LIVEPAGE_PAGE_ID", DEFAULT_PAGE_ID).strip()
    node = shutil.which("node")
    cli_path = Path(os.environ.get("SPACE_CLI") or (HERE / "space.mjs"))
    if not node:
        log("找不到 node，无法调用活页 CLI，跳过发布")
        return False
    if not cli_path.exists():
        log(f"找不到 {cli_path.name}，请先下载：curl -sSLO https://getlivepage.com/cli/space.mjs")
        return False

    stage = Path(os.environ.get("NJ_STAGE_DIR") or (HERE / ".publish_stage"))
    stage.mkdir(parents=True, exist_ok=True)
    for f in stage.iterdir():
        if f.is_file():
            f.unlink()
    shutil.copy(html_path, stage / "index.html")
    (stage / "manifest.json").write_text(
        json.dumps(_manifest(data, date_str), ensure_ascii=False, indent=2), encoding="utf-8")

    cmd = [node, str(cli_path), "push", str(stage),
           "--proposal", page_id, "--token", token,
           "--manifest", str(stage / "manifest.json"),
           "--tag", date_str, "--note", f"{date_str} 住宅成交简报（云端自动生成）"]
    if os.environ.get("LIVEPAGE_QUIET") == "1":
        cmd.append("--quiet")
    log("发布到活页固定页面…")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
    out = (res.stdout or "").strip()
    err = (res.stderr or "").strip()
    if out:
        log("活页回执：" + out[-1200:].replace("\n", " "))
    if res.returncode != 0:
        log(f"发布失败（退出码 {res.returncode}）：{err[-800:] or out[-400:]}")
        return False
    m = re.search(r"第\s*(\d+)\s*版", out)
    version_seq = int(m.group(1)) if m else None
    log(f"发布完成{'：第 ' + str(version_seq) + ' 版' if version_seq else ''}，开始校验微信推送…")
    ok, detail = ensure_wechat_push(token, page_id, data, date_str, version_seq)
    PUSH_RESULT["state"] = "成功" if ok else "失败"
    PUSH_RESULT["detail"] = detail
    log(("微信兜底推送：" if ok else "[警告] 微信兜底推送：") + detail)
    return True


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-fetch", action="store_true")
    args = ap.parse_args()

    J.load_env_file()
    # brief_render 的配置在 import 时已读取，这里按 .env 载入后的环境变量同步一次
    R.LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
    R.LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://tokenhub.tencent.com/v1")
    R.LLM_MODEL = os.environ.get("LLM_MODEL", "hy3")
    tz = dt.timezone(dt.timedelta(hours=8))
    now = dt.datetime.now(tz)
    data_date = args.date or os.environ.get("NJ_DATE") or now.strftime("%Y-%m-%d")

    token = os.environ.get("TDOC_TOKEN", "").strip()
    fid = os.environ.get("TDOC_FILE_ID", "").strip()
    if not token or not fid:
        raise SystemExit("缺少 TDOC_TOKEN 或 TDOC_FILE_ID，无法读取在线表格")

    cli = J.TDocClient(token, os.environ.get("TDOC_AUTH_PREFIX", "").strip())
    log(f"简报任务开始｜数据日期 {data_date}｜读取在线表格 {fid}")

    city_rows = read_sheet(cli, fid, SHEET_CITY)
    have = {str(r.get("数据日期") or "").strip()[:10] for r in city_rows}
    if data_date not in have and not args.no_fetch:
        log(f"在线表格暂无 {data_date} 的数据，先自动抓取补数…")
        subprocess.run([sys.executable, str(HERE / "cloud_job.py"), "--date", data_date],
                       check=False, timeout=900)
        city_rows = read_sheet(cli, fid, SHEET_CITY)
        have = {str(r.get("数据日期") or "").strip()[:10] for r in city_rows}
    if data_date not in have:
        raise SystemExit(f"在线表格仍没有 {data_date} 的数据（已有：{sorted(have)[-3:]}），终止")

    dist_rows = read_sheet(cli, fid, SHEET_DIST)
    proj_rows = read_sheet(cli, fid, SHEET_PROJ)
    try:
        cert_rows = read_sheet(cli, fid, SHEET_CERT)
    except RuntimeError:
        cert_rows = []  # 子表尚未建立时降级为空，不影响主流程
    log(f"读取完成：全市 {len(city_rows)} 行、各区 {len(dist_rows)} 行、楼盘 {len(proj_rows)} 行、"
        f"取证楼栋 {len(cert_rows)} 行")

    data = build_data(city_rows, dist_rows, proj_rows, data_date, cert_rows)
    c = data["city"]
    log(f"全市：认购 {c['book']}、成交 {c['sold']}、合计 {c['total']}；"
        f"活跃楼盘 {c['active_projects']} / 监测 {c['total_projects']}；"
        f"当月累计 {data['month']['total']}；数据日 {len(data['daily_trend'])} 天")
    cw = data["cert_watch"]["summary"]
    log(f"近 {CERT_WINDOW_DAYS} 天取证住宅楼栋 {cw['buildings']} 栋 / {cw['projects']} 个楼盘，"
        f"入网 {cw['sets']} 套，套数去化率 {cw['rate']}%")

    out_dir = Path(os.environ.get("NJ_BRIEF_DIR") or (HERE / "简报数据"))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{data_date}_data.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    ai = R.llm_analysis(data)
    issue_no = max(1, (dt.date.fromisoformat(data_date) - ISSUE_BASE).days + 1)
    html_str = R.render_html(data, ai, issue_no)
    html_path = out_dir / f"{data_date}_推送版.html"
    html_path.write_text(html_str, encoding="utf-8")
    log(f"简报已生成：{html_path}")

    ok = False
    if not args.no_push:
        ok = publish(html_path, data, data_date)
    log(f"完成。发布={'成功' if ok else ('跳过' if args.no_push else '未完成')}"
        f"｜微信兜底推送={PUSH_RESULT['state']}"
        + (f"（{PUSH_RESULT['detail'][:80]}）" if PUSH_RESULT["detail"] else ""))


if __name__ == "__main__":
    main()
