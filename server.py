#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
可选触发器：把本目录「发布为应用」部署到 WorkBuddy 云端 HTTP 沙箱后，
由这个常驻进程内的后台线程按北京时间 20:00 调用 cloud_job.main()。

注意：云端沙箱是否 7×24 常驻取决于平台调度策略（可能休眠/回收）。
      要求严格每日必达时，请用 .github/workflows/daily.yml（GitHub Actions）。

本地试跑：PORT=3000 python server.py  然后访问 http://127.0.0.1:3000/
"""
import datetime as dt
import json
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cloud_job

TZ = dt.timezone(dt.timedelta(hours=8))
TARGET_HOUR, TARGET_MIN = 20, 0
_state = {"last_run": None, "last_result": None, "last_error": None, "running": False}


def run_job():
    if _state["running"]:
        return False
    _state["running"] = True
    _state["last_error"] = None
    try:
        cloud_job.main()
        _state["last_run"] = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        _state["last_result"] = "ok"
    except SystemExit as e:
        _state["last_error"] = f"exit {e.code}"
    except Exception as e:
        _state["last_error"] = f"{e}\n{traceback.format_exc()[-800:]}"
        cloud_job.log(f"定时作业失败：{e}")
    finally:
        _state["running"] = False
    return True


def scheduler():
    """每 30 秒检查一次，当天 20:00 之后且当天未跑过就触发。"""
    while True:
        try:
            now = dt.datetime.now(TZ)
            key = now.strftime("%Y-%m-%d")
            due = (now.hour, now.minute) >= (TARGET_HOUR, TARGET_MIN)
            ran_today = (_state["last_run"] or "")[:10] == key
            if due and not ran_today:
                cloud_job.log(f"触发定时抓取 {key}")
                run_job()
        except Exception as e:
            cloud_job.log(f"调度线程异常：{e}")
        time.sleep(30)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, "ok")
        if path == "/run":
            started = run_job()
            return self._send(200, json.dumps({"started": started, **_state}, ensure_ascii=False),
                              "application/json; charset=utf-8")
        if path == "/status":
            return self._send(200, json.dumps(_state, ensure_ascii=False),
                              "application/json; charset=utf-8")
        now = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        html = (f"<!doctype html><meta charset='utf-8'><title>南京住宅成交监测 · 云端作业</title>"
                f"<div style='max-width:640px;margin:40px auto;font:15px/1.8 system-ui,sans-serif'>"
                f"<h2>南京住宅成交监测 · 云端作业</h2>"
                f"<p>北京时间 {now}；每日 20:00 自动抓取并写入腾讯在线文档。</p>"
                f"<p>上次运行：{_state['last_run'] or '尚未运行'}　结果：{_state['last_result'] or '-'}</p>"
                f"<p>最近错误：{_state['last_error'] or '无'}</p>"
                f"<p><a href='/status'>状态 JSON</a>　<a href='/run'>立即手动运行一次</a></p>"
                f"<p style='color:#888'>数据源：南京网上房地产；口径：新建商品住宅，已排除车位等非住宅楼栋。</p>"
                f"</div>")
        return self._send(200, html, "text/html; charset=utf-8")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3000"))
    threading.Thread(target=scheduler, daemon=True).start()
    cloud_job.log(f"云端作业服务启动，监听 0.0.0.0:{port}，每日 {TARGET_HOUR:02d}:{TARGET_MIN:02d} 触发")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
