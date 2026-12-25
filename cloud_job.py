#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
南京新建商品住宅 —— 云端每日抓取作业（无服务器版）

用途：在任何云端定时任务里运行（GitHub Actions / 腾讯云函数 / WorkBuddy 云端应用 /
      任意能跑 Python 的云环境），不需要本地电脑开机，不需要买服务器。

流程：
  1. 抓取南京网上房地产全市楼盘列表（webProjectSearch，24 页）
  2. 并发抓取每个含住宅项目的楼栋级销售数据（saleInfo.html 内嵌 JS 数组）
  3. 项目层筛「用途含住宅」，楼栋层排除车库/车位/储藏/商业等非住宅楼栋
     —— 网站项目级「今日成交」会把地下车库算进去，所以必须用楼栋级数据
  4. 汇总全市 / 各区 / 楼盘明细
  5. 通过腾讯文档官方 MCP（HTTP JSON-RPC + 个人 Token）追加写入腾讯在线表格
  6. 全量原始楼栋数据以 gzip JSON 快照保存在本地 快照/ 目录（可由 CI 上传或提交回仓库）

依赖：仅 Python 3 标准库，无需 pip install。

环境变量：
  TDOC_TOKEN          必填（写云端时）：腾讯文档个人 Token，从
                      https://docs.qq.com/open/auth/mcp.html 获取
  TDOC_FILE_ID        目标在线表格 file_id；首次留空会自动创建并打印，之后填回来
  TDOC_AUTH_PREFIX    Token 的 Authorization 前缀，默认空（直接传 token 值）；
                      若服务端要求 Bearer，设为 "Bearer"
  NJ_DATE             数据日期 YYYY-MM-DD，默认系统当天（北京时间）
  NJ_WRITE_ALL        1 = 在线文档写入全部住宅楼盘明细（行数多），默认只写当日有认购/成交的楼盘
  NJ_FORCE            1 = 当日已写入时仍重写（默认跳过，保证幂等）
  NJ_DRY_RUN          1 = 只抓取并生成本地 CSV/快照，不写腾讯文档
  NJ_OUT_DIR          本地产物目录，默认脚本所在目录下的 快照/

命令行：
  python cloud_job.py                 # 正常跑（写腾讯文档）
  python cloud_job.py --dry-run       # 不写云端，本地出 CSV 与快照
  python cloud_job.py --date 2026-12-22 --dry-run
"""

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE_URL = "https://www.njhouse.com.cn"
SEARCH_API = BASE_URL + "/jsmart/nj/web/webProjectSearch"
PAGE_SIZE = 100
MAX_WORKERS = 12
RETRY = 3
UA = "Mozilla/5.0 (compatible; NJHouseMonitor/1.0)"

NON_RESIDENTIAL_KEYWORDS = [
    "车库", "车位", "地库", "地下", "储藏", "商业", "商铺", "门面",
    "办公", "写字楼", "酒店", "人防", "仓库", "会所",
]

# 腾讯文档 MCP 端点
TDOC_MAIN = "https://docs.qq.com/openapi/mcp"
TDOC_SHEET = "https://docs.qq.com/api/v6/sheet/mcp"
SHEET_NAMES = ["全市每日汇总", "各区每日汇总", "楼盘每日成交", "近一月取证楼栋"]

CITY_HEADER = ["数据日期", "住宅项目数", "有认购项目数", "有成交项目数",
               "今日认购合计", "今日成交合计", "今日销售合计", "住宅楼栋数", "抓取时间"]
DIST_HEADER = ["数据日期", "区域", "认购", "成交", "销售合计", "活跃楼盘数"]
PROJ_HEADER = ["数据日期", "区域", "楼盘名称", "项目ID", "今日认购", "今日成交",
               "今日销售合计", "累计认购", "累计成交", "未售套数",
               "住宅推售套数合计", "最新推售时间", "最新推售套数", "住宅楼栋数",
               "推广名"]
CERT_HEADER = ["数据日期", "取证日期", "区域", "楼盘名称", "推广名", "项目ID",
               "楼栋", "取证套数", "累计认购", "累计成交", "未售套数",
               "套数去化率(%)", "当日认购", "当日成交"]
CERT_WINDOW_DAYS = 30  # 近一个月取证窗口（含数据当日）


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_env_file():
    """从脚本同目录 .env 读取 KEY=VALUE（不覆盖已有环境变量），让 Token 不必出现在命令行。"""
    p = Path(os.environ.get("NJ_ENV_FILE") or Path(__file__).resolve().parent / ".env")
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v
    log(f"已加载配置：{p.name}")


def to_int(v):
    try:
        return int(float(str(v).strip() or 0))
    except (TypeError, ValueError):
        return 0


def to_float(v):
    try:
        return float(str(v).strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def http_request(url, data=None, headers=None, timeout=30, method=None):
    """urllib 通用请求，返回 (status, body_text)。"""
    h = {"User-Agent": UA, "Accept-Encoding": "identity"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            h["Content-Type"] = "application/json"
        elif isinstance(data, str):
            body = data.encode("utf-8")
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            body = data
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        enc = r.headers.get("Content-Encoding", "")
        if enc == "gzip":
            raw = gzip.decompress(raw)
        return r.status, raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- 抓取
def fetch_project_list():
    all_projects, page = [], 1
    while True:
        payload = {
            "searchable.dist": "", "searchable.usage": "",
            "searchable.saleDateStart": "", "searchable.saleDateEnd": "",
            "searchable.keywords": "",
            "page.pageNumber": page, "page.pageSize": PAGE_SIZE,
            "_d": int(time.time() * 1000) % 100000,
        }
        form = urllib.parse.urlencode(payload)
        last_err = None
        for attempt in range(RETRY):
            try:
                status, text = http_request(SEARCH_API, data=form, timeout=30,
                                            headers={"Referer": BASE_URL + "/projectindex.html"})
                j = json.loads(text)
                if str(j.get("code")) != "0":
                    raise ValueError(f"API code={j.get('code')} msg={j.get('message')}")
                all_projects.extend(j["data"])
                page_info = j["page"]
                break
            except Exception as e:
                last_err = e
                time.sleep(0.6 * (attempt + 1))
        else:
            raise RuntimeError(f"楼盘列表第 {page} 页抓取失败: {last_err}")
        if page >= int(page_info["totalPageCount"]):
            break
        page += 1
    log(f"楼盘列表：{len(all_projects)} 个项目 / {page_info['totalPageCount']} 页")
    return all_projects


def parse_buildings(html):
    m = re.search(r"let\s+projectInfoBuildingSaleInfo\s*=\s*(\[.*?\]);", html, re.S)
    if not m:
        return None
    fixed = re.sub(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)", r'\1"\2"\3', m.group(1))
    return json.loads(fixed)


def fetch_buildings(project):
    pid = str(project["prjId"])
    url = f"{BASE_URL}/project/info/{pid}/saleInfo.html"
    last_err = None
    for attempt in range(RETRY):
        try:
            _, text = http_request(url, timeout=25)
            arr = parse_buildings(text)
            if arr is None:
                raise ValueError("未找到 projectInfoBuildingSaleInfo")
            return pid, arr, None
        except Exception as e:
            last_err = e
            time.sleep(0.4 * (attempt + 1))
    return pid, None, str(last_err)[:120]


def fetch_all_buildings(projects):
    results, errors, done = {}, {}, 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = [ex.submit(fetch_buildings, p) for p in projects]
        for fut in as_completed(futures):
            pid, arr, err = fut.result()
            done += 1
            if err:
                errors[pid] = err
            else:
                results[pid] = arr
            if done % 400 == 0 or done == len(projects):
                log(f"楼栋抓取进度 {done}/{len(projects)}（成功 {len(results)}，失败 {len(errors)}）")
    return results, errors


def is_residential_project(usage):
    return "住宅" in (usage or "").strip()


def is_residential_building(name):
    n = (name or "").strip()
    return bool(n) and not any(k in n for k in NON_RESIDENTIAL_KEYWORDS)


# ---------------------------------------------------------------- 汇总
def aggregate(data_date, projects, buildings, captured_at):
    by_id = {str(p["prjId"]): p for p in projects}
    proj_rows, dist_agg = [], defaultdict(lambda: [0, 0, 0, 0])
    cert_rows = []
    building_count = 0
    cert_start = (dt.date.fromisoformat(data_date)
                  - dt.timedelta(days=CERT_WINDOW_DAYS)).isoformat()

    for pid, arr in buildings.items():
        p = by_id.get(pid)
        if not p or not is_residential_project(p.get("usage")):
            continue
        res = [b for b in arr if is_residential_building(b.get("buildingName"))]
        if not res:
            continue
        building_count += len(res)
        dist = (p.get("dist") or "").strip()
        pname = (p.get("projectName") or "").strip()
        promo = (p.get("promotionName") or "").strip()
        booked_today = sum(to_int(b.get("bookedSetsToday")) for b in res)
        sold_today = sum(to_int(b.get("soldSetsToday")) for b in res)
        booked_all = sum(to_int(b.get("bookedSets")) for b in res)
        sold_all = sum(to_int(b.get("soldSets")) for b in res)
        unsold = sum(to_int(b.get("unsoldSets")) for b in res)
        launch_sets = sum(to_int(b.get("allSets")) for b in res)
        dated = [b for b in res if (b.get("saleDate") or "").strip()]
        latest = max(dated, key=lambda b: b["saleDate"]) if dated else None
        latest_date = (latest.get("saleDate") or "")[:10] if latest else ""
        latest_sets = to_int(latest.get("allSets")) if latest else 0

        proj_rows.append([
            data_date, dist, pname, pid, booked_today, sold_today,
            booked_today + sold_today, booked_all, sold_all, unsold,
            launch_sets, latest_date, latest_sets, len(res), promo,
        ])
        a = dist_agg[dist]
        a[0] += booked_today
        a[1] += sold_today
        a[2] += booked_today + sold_today
        a[3] += 1 if (booked_today or sold_today) else 0

        # 近一个月取证住宅楼栋明细（仅住宅楼栋，取证日期取楼栋 saleDate）
        for b in res:
            cdate = (b.get("saleDate") or "").strip()[:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", cdate):
                continue
            if not (cert_start <= cdate <= data_date):
                continue
            c_sets = to_int(b.get("allSets"))
            c_book = to_int(b.get("bookedSets"))
            c_sold = to_int(b.get("soldSets"))
            c_unsold = to_int(b.get("unsoldSets"))
            rate = round((c_book + c_sold) / c_sets * 100, 1) if c_sets else 0.0
            cert_rows.append([
                data_date, cdate, dist, pname, promo, pid,
                (b.get("buildingName") or "").strip(),
                c_sets, c_book, c_sold, c_unsold, rate,
                to_int(b.get("bookedSetsToday")), to_int(b.get("soldSetsToday")),
            ])

    proj_rows.sort(key=lambda r: (-r[6], r[1], r[2]))
    cert_rows.sort(key=lambda r: (r[1], r[7], r[2], r[3], r[6]), reverse=True)
    dist_rows = [[data_date, k, v[0], v[1], v[2], v[3]]
                 for k, v in sorted(dist_agg.items(), key=lambda t: -t[1][2])]
    booked = sum(v[0] for v in dist_agg.values())
    sold = sum(v[1] for v in dist_agg.values())
    city_row = [data_date, len(proj_rows),
                sum(1 for r in proj_rows if r[4] > 0),
                sum(1 for r in proj_rows if r[5] > 0),
                booked, sold, booked + sold, building_count, captured_at]
    return city_row, dist_rows, proj_rows, cert_rows


# ---------------------------------------------------------------- 腾讯文档 MCP
class TDocClient:
    """腾讯文档官方 MCP 的极简 JSON-RPC 客户端（纯标准库，个人 Token）。"""

    def __init__(self, token, prefix=""):
        if any(ord(ch) > 127 for ch in token):
            raise RuntimeError("TDOC_TOKEN 含中文或全角字符。请到 "
                               "https://docs.qq.com/open/auth/mcp.html 只复制 Token 字符串本身，"
                               "不要连同页面提示文字一起复制，也不要带引号或空格。")
        self.token = token
        self.prefix = prefix
        self._id = 0
        self._tools = {}

    def _headers(self):
        auth = f"{self.prefix} {self.token}".strip() if self.prefix else self.token
        return {
            "Authorization": auth,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

    def call(self, service, tool, arguments=None):
        url = TDOC_SHEET if service == "sheet-mcp" else TDOC_MAIN
        self._id += 1
        payload = {
            "jsonrpc": "2.0", "id": self._id, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        }
        try:
            _, text = http_request(url, data=payload, headers=self._headers(), timeout=120)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"{tool} HTTP {e.code}: {detail} {self._schema_hint(service, tool)}")
        # 兼容 SSE（data: 行）与普通 JSON
        if text.lstrip().startswith("event:") or "data:" in text[:200]:
            chunks = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
            text = chunks[-1] if chunks else text
        j = json.loads(text)
        if "error" in j:
            raise RuntimeError(f"{tool} MCP error: {json.dumps(j['error'], ensure_ascii=False)[:400]}")
        result = j.get("result", {})
        if result.get("isError"):
            raise RuntimeError(f"{tool} 返回错误: "
                               f"{json.dumps(result.get('content'), ensure_ascii=False)[:400]} "
                               f"{self._schema_hint(service, tool)}")
        return result

    def _schema_hint(self, service, tool):
        """调用失败时附上服务端真实参数名，便于快速定位参数问题。"""
        try:
            sch = self.tools(service).get(tool, {})
            props = sch.get("properties") or {}
            return f"[服务端参数: required={sch.get('required')}, props={sorted(props)}]"
        except Exception:
            return ""

    def tools(self, service):
        """tools/list，用于按服务端真实参数名适配（不猜参数）。"""
        if service in self._tools:
            return self._tools[service]
        url = TDOC_SHEET if service == "sheet-mcp" else TDOC_MAIN
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": "tools/list", "params": {}}
        _, text = http_request(url, data=payload, headers=self._headers(), timeout=60)
        if text.lstrip().startswith("event:") or "data:" in text[:200]:
            chunks = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
            text = chunks[-1] if chunks else text
        j = json.loads(text)
        out = {}
        for t in j.get("result", {}).get("tools", []):
            out[t["name"]] = t.get("inputSchema", {}) or {}
        self._tools[service] = out
        return out

    def adapt(self, service, tool, values):
        """把候选参数名映射到服务端真实参数名。"""
        schema = self.tools(service).get(tool, {})
        props = set((schema.get("properties") or {}).keys())
        if not props:
            return values
        out, dropped = {}, []
        for key, val in values.items():
            if key in props:
                out[key] = val
                continue
            hit = next((p for p in props
                        if p.lower().replace("_", "") == key.lower().replace("_", "")), None)
            if hit:
                out[hit] = val
            elif val not in (None, ""):
                dropped.append(key)
        if dropped:
            log(f"[适配提示] {tool} 未使用的候选参数 {dropped}；服务端参数名：{sorted(props)}")
        return out

    @staticmethod
    def text_of(result):
        """取 MCP 返回里的文本内容。"""
        parts = result.get("content", [])
        buf = []
        for c in parts:
            if c.get("type") == "text":
                buf.append(c.get("text", ""))
        return "\n".join(buf)

    def find_json(self, result):
        """从返回文本里解析出 JSON 对象（含被包裹的情况）。"""
        text = self.text_of(result).strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except json.JSONDecodeError:
                    pass
        return {}


def ensure_file_id(cli, file_id):
    """没有 file_id 时创建在线表格，并把 id 打印出来供配置。"""
    if file_id:
        return file_id
    log("TDOC_FILE_ID 未设置，创建新的腾讯在线表格…")
    r = cli.call("tencent-docs", "manage.create_file",
                 cli.adapt("tencent-docs", "manage.create_file",
                           {"title": "南京住宅成交监测（云端同步）", "file_type": "sheet"}))
    j = cli.find_json(r)
    fid = j.get("file_id") or j.get("fileId") or j.get("id")
    if not fid and isinstance(j.get("data"), dict):
        fid = j["data"].get("file_id") or j["data"].get("fileId") or j["data"].get("id")
    if not fid:
        m = re.search(r"(?:file_id|fileId)[\"':\s]+([\w-]+)", cli.text_of(r))
        fid = m.group(1) if m else None
    if not fid:
        raise RuntimeError("创建表格后未拿到 file_id，请手动创建在线表格并把 file_id 填入 TDOC_FILE_ID")
    log(f"已创建在线表格 file_id={fid}  —— 请把它填入环境变量/Secret TDOC_FILE_ID")
    return fid


def sheet_map(cli, file_id):
    """返回 {子表标题: sheet_id}。"""
    r = cli.call("sheet-mcp", "get_sheet_info",
                 cli.adapt("sheet-mcp", "get_sheet_info", {"file_id": file_id}))
    j = cli.find_json(r)
    items = j.get("sheets") or j.get("data", {}).get("sheets") or []
    if not items and isinstance(j.get("data"), list):
        items = j["data"]
    out = {}
    for s in items:
        sid = s.get("sheet_id") or s.get("sheetId") or s.get("id")
        title = (s.get("sheet_name") or s.get("title")
                 or s.get("name"))
        if sid and title:
            out[str(title)] = str(sid)
    return out


def ensure_sheets(cli, file_id):
    """确保四张子表存在，返回 {名称: sheet_id}。"""
    m = sheet_map(cli, file_id)
    for name in SHEET_NAMES:
        if name in m:
            continue
        cli.call("sheet-mcp", "add_sheet",
                 cli.adapt("sheet-mcp", "add_sheet",
                           {"file_id": file_id, "name": name,
                            "row_count": 5000, "append_index": True}))
        log(f"新建子表：{name}")
    m = sheet_map(cli, file_id)
    missing = [n for n in SHEET_NAMES if n not in m]
    if missing:
        raise RuntimeError(f"子表创建后仍缺失：{missing}；当前子表：{list(m)}")
    return m


def next_row(cli, file_id, sheet_id):
    """读取子表已有内容行数，作为追加起点（0-based）。"""
    r = cli.call("sheet-mcp", "get_sheet_info",
                 cli.adapt("sheet-mcp", "get_sheet_info", {"file_id": file_id}))
    j = cli.find_json(r)
    items = j.get("sheets") or j.get("data", {}).get("sheets") or []
    if not items and isinstance(j.get("data"), list):
        items = j["data"]
    for s in items:
        sid = s.get("sheet_id") or s.get("sheetId") or s.get("id")
        if str(sid) == str(sheet_id):
            used = s.get("used_range") or {}
            return int(used.get("row_count") or 0)
    return 0


def date_row_indexes(cli, file_id, sheet_name, date_str):
    """返回 A 列「数据日期」等于 date_str 的 0-based 行号列表。

    不能用全表 find 判断：历史行的「最新推售时间」等列也可能等于当日，
    且 find 返回的 content 为 null，会把这类命中误当成当日数据已存在。
    """
    try:
        r = cli.call("sheet-mcp", "get_sheet_info",
                     cli.adapt("sheet-mcp", "get_sheet_info", {"file_id": file_id}))
        j = cli.find_json(r)
        items = j.get("sheets") or j.get("data", {}).get("sheets") or []
        if not items and isinstance(j.get("data"), list):
            items = j["data"]
        sid, n_rows = None, 0
        for s in items:
            title = (s.get("sheet_name") or s.get("title") or s.get("name"))
            if str(title) == sheet_name:
                sid = s.get("sheet_id") or s.get("sheetId") or s.get("id")
                n_rows = int((s.get("used_range") or {}).get("row_count") or 0)
                break
        if not sid or n_rows <= 0:
            return []
        found = []
        start = 0
        while start < n_rows:
            end = min(start + 800, n_rows) - 1
            resp = cli.call("sheet-mcp", "get_cell_data", {
                "file_id": file_id, "sheet_id": sid,
                "start_row": start, "end_row": end,
                "start_col": 0, "end_col": 0,
                "return_csv": True,
            })
            text = cli.find_json(resp).get("csv_data") or ""
            for offset, row in enumerate(csv.reader(io.StringIO(text))):
                if row and (row[0] or "").strip()[:10] == date_str:
                    found.append(start + offset)
            start += 800
        return found
    except Exception as e:
        log(f"[日期列检查失败] {sheet_name}: {str(e)[:120]}")
        return []


def has_date(cli, file_id, sheet_name, date_str):
    return bool(date_row_indexes(cli, file_id, sheet_name, date_str))


def clear_today_rows(cli, file_id, sheet_id, sheet_name, date_str):
    """删除当日已写入的行，便于用最新抓取结果覆盖更新（历史日期不动）。"""
    idxs = date_row_indexes(cli, file_id, sheet_name, date_str)
    if not idxs:
        return 0
    spans = []
    for i in idxs:
        if spans and i == spans[-1][0] + spans[-1][1]:
            spans[-1] = (spans[-1][0], spans[-1][1] + 1)
        else:
            spans.append((i, 1))
    for start, count in reversed(spans):
        cli.call("sheet-mcp", "delete_dimension",
                 cli.adapt("sheet-mcp", "delete_dimension", {
                     "file_id": file_id, "sheet_id": sheet_id,
                     "dimension_type": "row", "index": start, "count": count}))
    log(f"{sheet_name}：清除当日旧行 {len(idxs)} 行（{len(spans)} 段）")
    return len(idxs)


def ensure_header(cli, file_id, sheet_id, sheet_name, header):
    """确保第 0 行表头包含当前全部列（新增列时补齐，不动数据行）。"""
    try:
        resp = cli.call("sheet-mcp", "get_cell_data", {
            "file_id": file_id, "sheet_id": sheet_id,
            "start_row": 0, "end_row": 0,
            "start_col": 0, "end_col": max(len(header) - 1, 0),
            "return_csv": True,
        })
        text = cli.find_json(resp).get("csv_data") or ""
        cur = next(csv.reader(io.StringIO(text)), [])
        cur = [c.strip() for c in cur]
        while cur and not cur[-1]:
            cur.pop()
        if cur == header:
            return False
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(header)
        cli.call("sheet-mcp", "set_range_value_by_csv",
                 cli.adapt("sheet-mcp", "set_range_value_by_csv", {
                     "file_id": file_id, "sheet_id": sheet_id,
                     "csv_data": buf.getvalue(), "start_row": 0, "start_col": 0}))
        log(f"{sheet_name}：补齐表头（{len(cur)} → {len(header)} 列）")
        return True
    except Exception as e:
        log(f"[表头检查失败] {sheet_name}: {str(e)[:120]}")
        return False


def append_csv(cli, file_id, sheet_id, header, rows, start_row):
    """用 set_range_value_by_csv 批量追加；失败则回退到 set_range_value。"""
    if not rows:
        return
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    if start_row == 0:
        w.writerow(header)
    w.writerows(rows)
    csv_text = buf.getvalue()
    base = {"file_id": file_id, "sheet_id": sheet_id,
            "csv_data": csv_text,
            "start_row": start_row, "start_col": 0}
    try:
        cli.call("sheet-mcp", "set_range_value_by_csv",
                 cli.adapt("sheet-mcp", "set_range_value_by_csv", base))
        return
    except Exception as e:
        log(f"set_range_value_by_csv 不可用（{str(e)[:120]}），改用 set_range_value")
    values = []
    grid = ([header] if start_row == 0 else []) + rows
    for ri, row in enumerate(grid, start=start_row):
        for ci, cell in enumerate(row):
            item = {"row": ri, "col": ci}
            if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                item["value_type"] = "NUMBER"
                item["number_value"] = cell
            else:
                item["value_type"] = "STRING"
                item["string_value"] = "" if cell is None else str(cell)
            values.append(item)
    for i in range(0, len(values), 500):
        cli.call("sheet-mcp", "set_range_value",
                 cli.adapt("sheet-mcp", "set_range_value",
                           {"file_id": file_id, "sheet_id": sheet_id,
                            "values": values[i:i + 500]}))


def write_to_tdoc(cli, file_id, city_row, dist_rows, proj_rows, cert_rows,
                  write_all, force, date_str):
    sheets = ensure_sheets(cli, file_id)
    plan = [
        (SHEET_NAMES[0], CITY_HEADER, [city_row]),
        (SHEET_NAMES[1], DIST_HEADER, dist_rows),
        (SHEET_NAMES[2], PROJ_HEADER,
         proj_rows if write_all else [r for r in proj_rows if r[6] > 0]),
        (SHEET_NAMES[3], CERT_HEADER, cert_rows),
    ]
    for name, header, rows in plan:
        sid = sheets[name]
        ensure_header(cli, file_id, sid, name, header)
        # 当日数据每次抓取都覆盖更新为最新快照，避免同日重复追加导致简报重复统计
        removed = clear_today_rows(cli, file_id, sid, name, date_str)
        start = next_row(cli, file_id, sid)
        append_csv(cli, file_id, sid, header, rows, start)
        log(f"{name}：写入 {len(rows)} 行（起始行 {start}"
            + (f"，覆盖旧行 {removed} 行" if removed else "") + "）")


# ---------------------------------------------------------------- 本地产物
def save_local(out_dir, date_str, city_row, dist_rows, proj_rows, cert_rows, snapshot):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for fname, header, rows in [
        ("全市每日汇总.csv", CITY_HEADER, [city_row]),
        ("各区每日汇总.csv", DIST_HEADER, dist_rows),
        ("楼盘每日成交.csv", PROJ_HEADER, [r for r in proj_rows if r[6] > 0]),
        ("楼盘每日成交_全量.csv", PROJ_HEADER, proj_rows),
        ("近一月取证楼栋.csv", CERT_HEADER, cert_rows),
    ]:
        with open(out / f"{date_str}_{fname}", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
    snap = out / f"{date_str}_原始快照.json.gz"
    with gzip.open(snap, "wt", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False)
    log(f"本地产物：{out}（快照 {snap.stat().st_size / 1024 / 1024:.1f} MB）")
    return snap


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    load_env_file()
    tz = dt.timezone(dt.timedelta(hours=8))
    today = dt.datetime.now(tz)
    data_date = args.date or os.environ.get("NJ_DATE") or today.strftime("%Y-%m-%d")
    captured_at = today.strftime("%Y-%m-%d %H:%M:%S")
    dry = args.dry_run or os.environ.get("NJ_DRY_RUN") == "1"
    out_dir = os.environ.get("NJ_OUT_DIR") or str(Path(__file__).resolve().parent / "快照")
    write_all = os.environ.get("NJ_WRITE_ALL") == "1"
    force = os.environ.get("NJ_FORCE") == "1"

    log(f"数据日期 {data_date}｜北京时间 {captured_at}｜{'DRY-RUN' if dry else '云端写入模式'}")
    projects = fetch_project_list()
    residential = [p for p in projects if is_residential_project(p.get("usage"))]
    log(f"含住宅项目 {len(residential)} / {len(projects)}")
    buildings, errors = fetch_all_buildings(residential)
    log(f"楼栋抓取完成：成功 {len(buildings)}，失败 {len(errors)}")

    snapshot = {
        "data_date": data_date, "captured_at": captured_at,
        "source": {"project_list": SEARCH_API,
                   "building_detail": BASE_URL + "/project/info/{prjId}/saleInfo.html"},
        "filters": {"project": "usage 含住宅",
                    "building_exclude_keywords": NON_RESIDENTIAL_KEYWORDS,
                    "note": "项目级今日成交含地下车库，故以楼栋级住宅数据汇总"},
        "projects_total": len(projects), "projects": projects,
        "buildings": buildings, "errors": errors,
    }
    city_row, dist_rows, proj_rows, cert_rows = aggregate(data_date, projects, buildings, captured_at)
    log(f"全市：认购 {city_row[4]} 套，成交 {city_row[5]} 套，合计 {city_row[6]} 套；"
        f"住宅楼盘 {city_row[1]} 个，住宅楼栋 {city_row[7]} 条；各区 {len(dist_rows)} 个；"
        f"近 {CERT_WINDOW_DAYS} 天取证住宅楼栋 {len(cert_rows)} 条")

    snap_path = save_local(out_dir, data_date, city_row, dist_rows, proj_rows, cert_rows, snapshot)
    print(f"RESULT_JSON={json.dumps({'date': data_date, 'projects': city_row[1],
                                     'buildings': city_row[7], 'booked': city_row[4],
                                     'sold': city_row[5], 'districts': len(dist_rows),
                                     'active_projects': len([r for r in proj_rows if r[6] > 0]),
                                     'cert_buildings': len(cert_rows),
                                     'errors': len(errors), 'snapshot': str(snap_path)},
                                    ensure_ascii=False)}", flush=True)
    if dry:
        log("DRY-RUN 结束，未写入腾讯文档")
        return

    token = os.environ.get("TDOC_TOKEN", "").strip()
    if not token:
        raise RuntimeError("缺少 TDOC_TOKEN：请到 https://docs.qq.com/open/auth/mcp.html 获取个人 Token")
    cli = TDocClient(token, os.environ.get("TDOC_AUTH_PREFIX", "").strip())
    fid = ensure_file_id(cli, os.environ.get("TDOC_FILE_ID", "").strip())
    write_to_tdoc(cli, fid, city_row, dist_rows, proj_rows, cert_rows,
                  write_all, force, data_date)
    log(f"完成。在线表格 file_id={fid}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"失败：{e}")
        sys.exit(1)
