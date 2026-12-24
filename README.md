# 南京住宅成交监测 · 无服务器云端部署包

**不需要买服务器，不需要电脑开机。** 用云端定时任务跑抓取脚本，数据直接写进腾讯在线文档。

## 一句话架构

```
20:00  云端定时器（GitHub Actions）
         → cloud_job.py 抓南京网上房地产楼栋级住宅数据
         → 腾讯文档官方 MCP（个人 Token）写入在线表格
         → 全量原始快照 gzip 归档

20:30  云端定时器（GitHub Actions）
         → cloud_brief.py 读取在线表格三张子表（不读本地 Excel）
         → 计算全市/各区/重点楼盘/日度与月度趋势
         → 渲染 HTML → 活页 CLI 发布固定页面 → 校验并兜底推微信
```

电脑关机、WorkBuddy 退出都不影响。腾讯在线文档就是主数据源，简报也只读它。

## 目录

| 文件 | 作用 |
|---|---|
| `cloud_job.py` | 抓取作业，纯 Python 标准库，无需 pip install |
| `cloud_brief.py` | 简报作业：读在线表格 → HTML → 发布活页（不读本地 Excel） |
| `brief_render.py` | 简报的大模型归因与 HTML 渲染模板（被 cloud_brief 复用） |
| `.github/workflows/daily.yml` | 抓取定时任务，UTC 12:00 = 北京 20:00 |
| `.github/workflows/brief.yml` | 简报定时任务，UTC 12:30 = 北京 20:30 |
| `server.py` | 可选：部署为常驻 HTTP 应用时的触发器（含 `/run` 手动触发） |
| `.env.example` | 环境变量模板 |

## 三步上线（推荐 GitHub Actions，免费且最稳）

### 第 1 步：拿腾讯文档个人 Token

打开 https://docs.qq.com/open/auth/mcp.html ，用 QQ 或微信登录，获取（或重置）个人 Token。
免费账号 2000 次调用/天，本作业每天约 10–30 次调用，完全够用。

> Token 等同于你账号的编辑权限，只放在云端平台的 Secret 里，不要写进代码或提交到仓库。
> **只复制 Token 字符串本身**（一串 ASCII 字母数字/符号），不要连同页面的中文提示、
> 冒号、引号或空格一起复制；否则 HTTP 头编码会失败并报 latin-1 错误。

### 本地实跑一次（已完成）

1. 把 `.env.example` 复制为同目录的 `.env`，把 `TDOC_TOKEN=` 后面填上 Token
2. 在本目录执行：`python cloud_job.py --date 2026-12-22`（不传 `--date` 则用当天）
3. 打开腾讯文档核对三张子表的数据；再跑第二次应看到「当日数据已存在，跳过」，说明幂等生效

脚本会自动读取同目录 `.env`，Token 不出现在命令行、日志或仓库里。
若 `TDOC_TOKEN` 含中文/全角字符，脚本会直接给出明确提示，不会抛出难懂的编码错误。

**2026-12-22 已在本地实跑验证通过**：在线表格「南京住宅成交监测（云端同步）」已创建，
`file_id = fWMoSKDtvhic`，地址 https://docs.qq.com/sheet/DZldNb1NLRHR2aGlj ，
三张子表已写入 12-22 数据（1 / 13 / 49 行），第二次运行三张表均正确跳过，
`used_range` 追加起点为 2 / 14 / 50，跨日追加不会覆盖历史。
脚本已按腾讯文档官方 MCP 的真实参数名校准（`file_type`、`sheet_name`、
`search_term`、`csv_data`、`used_range.row_count`）。

### 第 2 步：建仓库、配 Secret

1. 在 GitHub 新建一个**私有仓库**，把本目录的文件传上去（含 `.github/workflows/daily.yml`）
2. 仓库 → Settings → Secrets and variables → Actions → New repository secret：
   - `TDOC_TOKEN` = 第 1 步拿到的 Token
   - `TDOC_FILE_ID` = `fWMoSKDtvhic`（**必填**，留空会新建一份空表格）
   - `LIVEPAGE_TOKEN` = 活页长期 token（`sk-space-` 开头），https://getlivepage.com/app/tokens 创建；**简报发布必需**
   - `LLM_API_KEY` = 可选，大模型 key（不填则简报用数据驱动分析，不花钱）
3. Actions 页面手动点 **Run workflow** 跑第一次

固定 `TDOC_FILE_ID` 后，每天都会写同一份在线文档。`.env` 已在 `.gitignore` 中排除，不会上传。

### 第 3 步：验证

去腾讯文档首页打开那份在线表格，应看到三张子表：

| 子表 | 内容 | 每天新增 |
|---|---|---|
| 全市每日汇总 | 认购/成交/合计、项目数、楼栋数、抓取时间 | 1 行 |
| 各区每日汇总 | 各区认购/成交/合计/活跃楼盘数 | 13 行 |
| 楼盘每日成交 | 当日有认购或成交的楼盘，含推售时间与套数 | 约 20–50 行 |

全量原始楼栋数据（含未过滤的车库等记录）以 `YYYY-MM-DD_原始快照.json.gz` 存在 Actions 的
Artifacts 里，保留 90 天，可随时下载核对；本地 CSV 也会生成在 `快照/`。

想让在线文档写入全部 1800+ 住宅楼盘明细，把 workflow 里的 `NJ_WRITE_ALL` 改成 `'1'`
（注意长期累积行数会增长很快）。

## 简报也上云（20:30 推送）

`cloud_brief.py` 只读腾讯在线表格的三张子表，不碰本地 Excel：

```
全市每日汇总 → 当日全市、当月累计、日度趋势、月度趋势
各区每日汇总 → 各区分区表、活跃楼盘数
楼盘每日成交 → 当日 TOP、当月 TOP（含推售时间与推售套数）
```

生成手机端 HTML 后，用活页 CLI 发布到固定页面（链接不变）。发布后脚本会查活页推送历史：若本版已被 auto_push 送达则跳过；若被平台「同日重复版本不重复推微信」抑制，则用 `notify(action=push, force=true)` 强制补推一次到本人微信，避免当天静默。设 `LIVEPAGE_FORCE_NOTIFY=0` 可关闭兜底，`LIVEPAGE_QUIET=1` 时按静默语义不兜底。

```bash
# 本地只生成不发布
python cloud_brief.py --date 2026-12-22 --no-push

# 本地完整跑（需要 .env 里有 LIVEPAGE_TOKEN 与 space.mjs）
curl -sSLO https://getlivepage.com/cli/space.mjs
python cloud_brief.py --date 2026-12-22
```

- 若 20:30 时在线表格里还没有当天数据，脚本会自动调 `cloud_job.py` 补抓一次再生成，避免 20:00 任务延迟导致简报读到旧日期
- 缺 `LIVEPAGE_TOKEN` 时只生成 `简报数据/YYYY-MM-DD_推送版.html` 并提示，不中断
- 缺 `LLM_API_KEY` 时改用数据驱动的楼盘解读（认购/成交结构、推售时间、累计与未售），不编造外部信息
- **2026-12-22 已本地验证**：读在线表格 1/13/49 行 → 生成 HTML → 成功发布（用的是临时凭据，发到临时页后已删除）；正式页只需换上长期 `LIVEPAGE_TOKEN`

## 其他两种免服务器触发器

| 方式 | 适合 | 说明 |
|---|---|---|
| **GitHub Actions**（推荐） | 想要确定的每日必达 | 免费额度：私有仓库 2000 分钟/月，每天约 1–3 分钟，绰绰有余；schedule 有 5–15 分钟排队延迟属正常 |
| 腾讯云函数 SCF / CloudBase | 想全部留在国内云、已有腾讯云账号 | 定时触发器填 `0 0 20 * * * *`（北京时间 20:00），入口执行 `python3 cloud_job.py`，环境变量同上；免费额度足够 |
| WorkBuddy「发布为应用」 | 不想注册任何第三方账号 | 把本目录发布为云端 Python HTTP 应用，用 `server.py` 监听 `$PORT`；进程内线程每日 20:00 触发。**但云端沙箱是否 7×24 常驻取决于平台调度，可能休眠**，所以不推荐作为唯一触发器 |

## 数据口径（与本地 Excel 完全一致）

- 统计对象：**新建商品住宅**
- 项目层：用途（`usage`）含「住宅」才纳入
- 楼栋层：排除名称含 车库/车位/地库/地下/储藏/商业/商铺/门面/办公/写字楼/酒店/人防/仓库/会所 的记录
- **为什么必须楼栋级**：网站项目级的「今日认购/成交」会把地下车库算进去（实测有项目当天 64 套成交全部来自地下车库），因此一律用楼栋级住宅数据汇总，**不含车位**
- 江北新区与浦口区/六合区按网站原始区域标签分列，不做归并，存在口径重叠
- 「今日认购/成交」是网站实时值，抓取时点之后仍可能变动

## 幂等与失败处理

- 同一天重复运行：`find` 检测到当日数据已存在会跳过，不会写重复行；需要重算设 `NJ_FORCE=1`
- 单个项目抓取失败（一般 1 个左右）会记入快照 `errors`，不中断整体作业
- 腾讯文档写入主接口不可用时自动回退到 `set_range_value`；参数名通过 `tools/list` 动态适配，不依赖固定文档版本

## 与现有任务的关系

| 时间 | 现有任务 | 云端上线后 |
|---|---|---|
| 20:00 | 本地 `njhouse_daily.py` 写 E 盘 Excel | 云端 `daily.yml` 并行抓取；确认稳定后可暂停本地任务 |
| 20:30 | 本地 AI 简报 → 活页 → 微信 | 云端 `brief.yml` 接管（读在线表格、发布同一页面、校验并兜底推微信）；确认稳定后暂停本地 20:30 自动化 |

切换建议：云端配上 `LIVEPAGE_TOKEN` 并手动 Run workflow 成功一次后，暂停本地 20:30 自动化（避免同一天发两版、微信收两条推送）；再观察 3–5 天数字一致后停本地 20:00 任务。
