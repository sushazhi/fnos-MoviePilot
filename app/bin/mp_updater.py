#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MoviePilot fnOS 应用自更新器（重启即升级）
==========================================
上游 MoviePilot 发新版本时，不必重新构建 fpk：应用每次启动（重启）前都会
检查上游 Release，若有新版本就下载并就地替换后端源码与前端 dist，然后照常
用新代码启动。

为什么自己实现，而不复用上游自带的更新机制：
  上游 V3 的 SystemUpdateManager 本地（非 Docker）安装路径最终走
  `scripts/local_setup.py update`，而它要求 **程序目录是一个 git 仓库**
  （`git fetch` / `git checkout`），并且用 uv 重建 venv。fnOS 应用是 fpk
  解包出来的普通目录（没有 .git），NAS 上也不一定有 git/uv，所以这条路走不通。
  这里改为"下载 Release 压缩包 + 目录级替换"，只依赖标准库。

两条执行路径（启动不再等网络）：

  --stage（cmd/main 启动后**在后台**跑）
    1. 读本地版本与状态文件（冷却/失败计数）
    2. 查 GitHub Release（四级降级，见 fetch_latest_release）
    3. 有新版本 → 下载后端 zip + 前端 dist 到 CONFIG_DIR/update-staging/，
       校验结构与版本号，顺带把新依赖预装好（耗时最长的一步放这里）
    4. 全部齐了才写 manifest.json（最后一步，保证"有清单 = 整包可用"）
    5. **不碰正在运行的代码**：应用照常用旧版本跑，新包在暂存区等下一次
       重启时由 --apply-staged 安装；运行期间由 --watch 常驻守护定时检查
       并预下载，下一次重启一次生效
    退出码 12 表示"包已备好、待安装"

  --apply-staged（cmd/main 启动**最前面**跑，阻塞但只做本地活）
    1. 读 update-staging/manifest.json，校验包仍在位、版本仍新于当前
    2. 备份 → 替换（app/config/database/scripts/skills/moviepilot + version.py 等）
       → 回填资源包文件（资源仓库不在上游 zip 里，必须保留）
    3. 前端 dist 替换
    4. 自检（依赖 import + 语法编译），失败则整树回滚到备份
    5. 更新状态文件、清 staging
    全程无网络：实测 50MB 包的替换+自检是秒级到分钟级，而不是"等下载"的十分钟

流程（默认 / --auto / --force，前台一站式：下载 + 安装）
  1. 读本地版本（mp/version.py 的 APP_VERSION）与状态文件（冷却/失败计数）
  2. 查 GitHub Release（release=仅正式版 / prerelease=含测试版）
     四级降级：API（只直连）→ 网页 latest → releases.atom → 分支 version.py
     见 fetch_latest_release —— 越靠后越"能过镜像"，越靠前信息越权威
  3. 有新版本 → 下载后端 zip，校验结构，解析出 FRONTEND_VERSION
  4. 依赖预检：用新 uv.lock 对比已装环境，必要时 pip 补装（可关闭）
  5. 备份 → 替换（app/config/database/scripts/skills/moviepilot + version.py 等）
     → 回填资源包文件（资源仓库不在上游 zip 里，必须保留）
  6. 前端 dist 替换
  7. 自检（依赖 import + 语法编译），失败则整树回滚到备份
  8. 更新状态文件
  手动 `cmd/main update` 走这条（用户就在等，不需要拆两段）。

流程（--resources，同步站点资源：认证扩展 + 站点索引）：
  1. 用后端解释器导入 app.application.site.sites，读出真实的本地资源版本
     （读不到才退回状态文件，再退回 "0" —— 见 probe_local_resource_versions）
  2. 拉上游 package.v3.json，按平台/ABI 选出本机需要的两个文件
  3. 版本有更新 → 从 raw 文件型 URL 下载到暂存目录（走加速前缀）
  4. 旧文件 rename 进备份 → 安装 → 校验（文件在位 + ABI 名 + 版本号）
  5. 任一步失败：整批回滚到旧资源，只记录错误，不阻塞启动
  站点资源是**独立发布通道**，与主程序版本无关，所以单独走一个开关与冷却。

退出码（cmd/main 依此决定后续动作）：
  0  无需更新 / 已是最新 / 跳过
  10 主程序更新成功（需要修正运行时权限）
  11 站点资源更新成功（不动 site-packages，无需修权限）
  12 新版本已下载到 staging，等下次启动时安装（--stage 专有）
  1  更新失败（已回滚，继续用当前版本启动）
  2  环境或用法错误

环境变量（优先于 app.env）：
  MP_SRC          后端源码目录（${TRIM_APPDEST}/mp）
  FRONTEND_DIR    前端 dist 目录
  CONFIG_DIR      配置目录（状态文件放这里）
  APP_PYTHON      应用主解释器（自带运行时）
  TRIM_PKGTMP     暂存目录（不存在/不可写时自动退到 CONFIG_DIR/tmp）
  MP_UPDATE_LOG / SHARE_LOG   日志
  MP_AUTO_UPDATE      1/0      是否开启（默认 1）
  MP_UPDATE_CHANNEL   release|prerelease|off（默认 release）
  MP_UPDATE_INTERVAL  检查间隔秒（默认 21600）
  MP_UPDATE_DEPS      1/0      是否同步 Python 依赖（默认 1）
  MP_AUTO_UPDATE_RESOURCE 1/0  是否同步站点资源（认证扩展+索引，默认 1）
  MP_UPDATE_INTERVAL  同时用作站点资源的检查间隔（各记各的时间戳）
  GITHUB_PROXY        加速前缀，用于 github.com 系 URL（app.env 里已配）
  GITHUB_PROXY_MIRRORS 额外加速前缀，逗号分隔（本更新器专用，见 Config.proxies）
  MP_UPDATER_TIMEOUT  cmd/main 给自己这一档的超时秒数。更新器据此把自检预算
                      （import 180s / 编译 600s）压进这个窗口，宁可自己回滚，
                      也不被外层 kill 在"树已替换、状态未写"的中间态（见 _self_timeout）。

注意：加速前缀只作用于 github.com 系 URL（归档下载、网页兜底版本发现）。
api.github.com 一律直连，不走加速（镜像对它的支持参差不齐）。
直连 → 加速是**顺序降级**：直连排第一（能通时最快也最安全），且有加速前缀可退时
只给 DIRECT_ATTEMPT_TIMEOUT（8s）判死，避免黑洞式直连挂满完整超时白等。
"慢但在动"也算死：单连接连续 RATE_WINDOW（15s）吞吐低于 RATE_FLOOR（60KB/s）
就换下一条 —— 直连传 release 资产被限到 7KB/s 正是"重启要等好几分钟"的元凶，
它永远不会触发"收不到字节"的超时（见 SlowChannel）。
超过探测阈值的包走**读超时压缩 + 分段并行 + 流式解包**三条提速路径，
判据与实测依据见 DOWNLOAD_TUNING 一节与 download_file / fetch_zip 的说明。
"""
from __future__ import annotations

import argparse
import collections
import copy
import hashlib
import html
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:  # Python 3.11+，自带运行时是 3.14，必定可用
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 理论分支
    tomllib = None

try:  # 后台下载 / 启动安装之间的互斥（Linux 上一定有；Windows 上跑测试时降级）
    import fcntl
except ModuleNotFoundError:  # pragma: no cover - 仅开发机
    fcntl = None


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
BACKEND_REPO = "jxxghp/MoviePilot"
FRONTEND_REPO = "jxxghp/MoviePilot-Frontend"

API_LATEST = "https://api.github.com/repos/{repo}/releases/latest"
API_LIST = "https://api.github.com/repos/{repo}/releases?per_page=10"
BACKEND_ZIP = "https://github.com/{repo}/archive/refs/tags/{tag}.zip"
FRONTEND_ZIP = "https://github.com/{repo}/releases/download/{tag}/dist.zip"

# 不依赖 api.github.com 的版本发现入口（三级降级的后两级，见 fetch_latest_release）。
# api.github.com 是**独立的域名**，而加速镜像多半只转发 github.com / raw：
# 一旦镜像不转发 api，请求会一直挂到 SSL 握手超时（实测 ghfast.top / gh-proxy.org），
# 改用网页端后，"查得到版本"与"下得动包"落在同一批通道上 —— 能下包就一定查得到版本。
WEB_LATEST = "https://github.com/{repo}/releases/latest"
WEB_ATOM = "https://github.com/{repo}/releases.atom"

# 最后一级：分支上的 version.py（raw 文件型 URL）。
# 价值在于 raw 是**文件**型 URL —— 几乎每个镜像都转发它，而同一个镜像对 releases
# 网页/订阅源往往直接 403 / 404（实测 gh-proxy.com 与 gh-proxy.org 就是如此）。
# 也就是说：当所有"页面型"通道都不可用时，这一级仍然能通过加速镜像查到版本。
# 分支名是上游的内部选择，所以候选多个；main 上是 v1.9.19，会被 TAG_RE 自然滤掉。
RAW_VERSION = "https://raw.githubusercontent.com/{repo}/{ref}/version.py"
RAW_REFS = ("v3", "main", "master")

# 加速前缀（顺序即尝试顺序），只作用于 github.com 系 URL。
#
# 清单与顺序最初**参照同作者的 fnos-qbittorrent**（app/bin/gateway-proxy.py 的
# UPDATE_MIRRORS），但清单要按实测收敛 —— 镜像会死，留着死的就是每轮白等一个
# 探测周期。2026-12-15 本机复核（家宽，40.2MB 真实前端包）：
#   gh-proxy.com       0.11~0.13 MB/s  可用，慢
#   v4.gh-proxy.org    0.18 MB/s       可用（与 gh-proxy.com 同一后端，节点切换）
#   ghfast.top         20s 内 TCP 都建不起来（HTTP 000）
#   ghproxy.imciel.com 20s 内 TCP 都建不起来（HTTP 000）
# 后两条已从内置列表移除，同时进 DEAD_PROXIES 黑名单：老 app.env 里写死的
# GITHUB_PROXY_MIRRORS 会把它们再喂回来（见 Config.proxies），只有代码级拉黑
# 才能让已安装的用户立刻受益，而不是等谁去改配置文件。
#
# 更早的历史（2026-10，39.8MB 包）：gh-proxy.com 完整拉完 64.8s，
# v4.gh-proxy.org 174s 读超时（差 70KB），gh.dpik.top 258s 只收到 0.38MB
# —— gh.dpik.top 长连接掉速到 0，是最早被移除的一条。
DEFAULT_PROXIES = (
    "https://gh-proxy.com/",
    "https://v4.gh-proxy.org/",
)
# 已被判定不可用的前缀（子串匹配主机名）：无论来自内置列表还是 app.env 里
# 用户自己写的 GITHUB_PROXY / GITHUB_PROXY_MIRRORS，一律不进候选。这条黑名单是
# "配置可以换镜像、但不能把死镜像救活"的兜底；删某一条之前请先重新实测。
DEAD_PROXIES = ("ghfast.top", "ghproxy.imciel.com", "gh.dpik.top")

# 传给 http_json 表示"不加任何加速前缀，只直连"。api.github.com 必须走这个：
# 镜像对 api 域名的支持参差不齐，不支持时不会快速失败，而是一直挂到 SSL 握手
# 超时（实测 ghfast.top），白等一个超时周期还把日志刷满。
DIRECT_ONLY: tuple = ()

UA = "moviepilot-fnos-updater"
# 版本发现：单次请求超时与整体预算。更新检查挂在应用启动路径上，
# 全部通道都不可达时宁可放弃检查，也不能把启动拖成几分钟。
DISCOVERY_TIMEOUT = 10
# 直连 api.github.com 只有一次机会（没有加速通道可退），给足时间
API_TIMEOUT = 15
# 直连尝试的超时上限（有加速前缀可退时才生效）。
#
# 策略是"先直连，超时再加速"，所以直连那一次必须有个短上限：受限网络里直连
# github.com 系域名常是**黑洞**（连接/等响应头阶段不回包也不发 RST），不给上限
# 就会一路挂满调用方给的完整超时。8s 足够判定"这条直连没戏"，且不会误杀
# "能连、只是慢"的连接 —— socket 超时只在**完全收不到数据**时才触发。
#
# DIRECT_ONLY（api.github.com）没有可退通道，绝不缩短（见 _candidate_urls）。
DIRECT_ATTEMPT_TIMEOUT = 8

# 速率下限：**"能连但极慢"也判定这条通道不可用**。
#
# 只靠 STALL_TIMEOUT（多久收不到新字节）挡不住最坏情况：受限网络里直连 release
# 资产常常是"有字节、但只有几 KB/s"，socket 永不超时，于是一路磨到调用方的整体
# 超时被杀 —— 现象就是"重启检查更新卡满十分钟，最后还是旧版本"。
# 实测（2026-12-15，本机，同一时段）：
#   objects.githubusercontent.com 直连   7.8 KB/s / 1.1 KB/s   ← 案例
#   ghproxy.imciel.com                   27 KB/s               ← 案例
#   gh-proxy.com / v4.gh-proxy.org       110~185 KB/s          ← 可用
# 下限取 60 KB/s：既能判死 KB 级的"黑洞式慢"，又不会误杀仍在用的镜像
# （最慢的可用镜像也有 110 KB/s，接近下限两倍）。
#
# 判法：每 RATE_WINDOW 秒结一次账，这窗口里收到的字节 < RATE_FLOOR*窗口 就换
# 下一条通道。只在"下一次 read 之前"判，EOF 先到就直接收尾 —— 最后那几百 KB
# 不会被误判成慢通道。
RATE_FLOOR = 60 * 1024     # 60 KB/s
RATE_WINDOW = 15           # 观察窗口（秒）

# ---------------------------------------------------------------------------
# 下载提速参数（DOWNLOAD_TUNING）
# ---------------------------------------------------------------------------
# 这三个值决定"重启自更新到底有多快"，取值来自实测（2026-10，本机，同一份
# v3.1.8 归档，四个通道并发各拉一遍 full body）：
#   gh.dpik.top       4.6s  9.5MB   2.07 MB/s
#   v4.gh-proxy.org  23.4s  9.5MB   0.41 MB/s
#   gh-proxy.com    111.8s  9.4MB   0.08 MB/s  （中途 read timeout）
#   ghproxy.imciel  223.7s  9.5MB   0.04 MB/s
# 由此得到两条结论，正是下面几个常量的来源：
#   1) 镜像之间差 1~2 个数量级，**且镜像自身不稳定**（同一份包，前一轮
#      gh-proxy.com 与 v4.gh-proxy.org 的 etag / x-cache-hits 完全一致、速度相近，
#      这一轮一个 111s 超时、一个 23s）。所以"换通道"必须能在**卡住的当下**发生，
#      不能等完整超时：STALL_TIMEOUT 就是"多久收不到新字节就换下一条"。
#   2) 小包（< SEGMENT_MIN_SIZE）确实能靠**分段并发**把整包时间压下来 —— 前提是
#      服务端支持 Range（下载前先探一次，见 _probe_range；不支持就退回顺序下载）。
#   3) 但**大包不能**：分段对大包的收益是负的。实测同一份 39.8MB 前端包，
#      单连接 0.65~0.94 MB/s，切成 8 段并发反而掉到 0.13 MB/s（两轮都是），
#      因为镜像对**多连接同时**做总量限流，并发越多每条越慢，还要多付
#      "全部段都成了才落盘"的尾延迟。而 9.5MB 后端包分段是净收益（顺带一测）。
#      所以分段只在 [SEGMENT_MIN_SIZE, SEGMENT_MAX_SIZE) 这个窗口里启用。
# 读超时的语义（urllib 的 timeout 覆盖连接 / TLS / 等响应头 / 每次 read）保证
# STALL_TIMEOUT 不会误杀"慢但在动"的连接：只要还有字节进来就不会触发。
STALL_TIMEOUT = 15
# 分段的体积窗口。小于下限：握手与拼接的固定开销不划算；大于上限：镜像对多连接
# 有总量限流，并发只会更慢（见上面第 3 条实测）。
SEGMENT_MIN_SIZE = 4 * 1024 * 1024
SEGMENT_MAX_SIZE = 16 * 1024 * 1024
# 分段并发数。窗口内的包（4~16MB）4 路能把 0.4MB/s 的单连接压到 0.7~2.4MB/s。
SEGMENT_WORKERS = 4
# 单段大小：并发数已定，它只决定"整个包切几段并行"，给个下限免得切得过碎。
SEGMENT_SIZE = 2 * 1024 * 1024
# 探测 Range / Content-Length 的超时（比正文短：不支持时分段会立刻回 200）。
PROBE_TIMEOUT = 10
# 单段重试次数与退避基数。实测镜像会在长连接中途断流（同一份包，首段
# 1.8MB 后读超时，而 8MB 偏移处的整段 1.9MB 一次就成功），所以"这一段再来
# 一次"极大概率能成；3 次后仍失败才判定这条通道给不出这段。
SEGMENT_ATTEMPTS = 3
SEGMENT_BACKOFF = 1.0
# 整轮重试：所有通道都在同一轮里失手时（镜像集体抖动，实测分钟级即可自愈），
# 不把这一次当作"更新失败"记进 failures —— 整轮重来比等下一次重启更划算。
DOWNLOAD_ROUNDS = 3
DOWNLOAD_RETRY_WAIT = 20

# 四级通道 × 各 1~3 个前缀，最坏情况要留够 —— 预算太小会把"最后那级能用的通道"
# 直接饿死（它恰恰是受限网络里最可能成功的一级）
DISCOVERY_BUDGET = 120
# 版本发现失败后的重试间隔（秒）：网络抖动不该让应用整整一个检查周期（默认 6h）不再查
RETRY_AFTER_FAILURE = 900

PIP_MIRRORS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://mirrors.cloud.tencent.com/pypi/simple/",
    "https://pypi.org/simple/",
)

# 需要整体替换的目录（上游 zip 里的顶层目录）
SYNC_DIRS = ("app", "config", "database", "scripts", "skills", "moviepilot")
# 需要整体替换的单文件
SYNC_FILES = ("version.py", "pyproject.toml", "uv.lock", "mypy.ini", "pytest.ini",
              "app.ico", "README.md")
# 上游 zip 不含资源仓库产物（sites 二进制等），替换后必须回填
HELPER_KEEP_PREFIX = ("user.sites.", "sites.", ".resource-compat")
HELPER_KEEP_EXACT = (".resource-compat",)
# 站点资源目录随上游重构搬过家，写死任何一个都会在升级后打出/留下起不来的应用。
# 顺序与上游 app.adapters.system.update._resource_source_dir() 保持一致（新 → 旧）。
RESOURCE_SUBDIRS = (
    ("application", "site"),
    ("infrastructure",),
    ("adapters", "network"),
    ("helper",),
)
# 站点索引的版本标记，与 mp_resources.RESOURCE_FLAG 必须一致。
# 上游资源仓库同时分发 user.sites.bin / user.sites.v2.bin / user.sites.v3.bin，
# 只有与当前 sites 扩展匹配的那一份能被解出站点列表；用旧版会让"站点认证"页
# 显示 No data available，而文件看起来都在。
RESOURCE_FLAG = "v3"

# 站点资源仓库（认证扩展 sites.* 与站点索引 user.sites.*.bin 的发布地）。
# 它与主程序仓库是两条**独立**的发布通道：主程序发新版本不代表资源变了，
# 资源变了也不代表主程序有新版本。所以资源的版本比较只看资源清单里的 version
# 字段，绝不能用 APP_VERSION 代替（否则要么漏更新，要么每次重启都白下一遍）。
RESOURCES_REPO = "jxxghp/MoviePilot-Resources"
RESOURCES_BRANCH = "main"
RESOURCES_MANIFEST = ("https://raw.githubusercontent.com/{repo}/{branch}/"
                      "package.{flag}.json")
# 资源文件走 raw 文件型 URL：镜像普遍转发它，而且完全避开 api.github.com
# （该域名在受限网络里最不可靠，上游的下载实现正是卡在这里）。
RESOURCES_RAW = ("https://raw.githubusercontent.com/{repo}/{branch}/"
                 "resources.{flag}/{name}")
# 资源清单 target 字段必须等于这个相对路径。由 RESOURCE_SUBDIRS 派生而不是
# 写死字面量，避免目录约定变更时两处漂移。
RESOURCE_TARGET = Path("app").joinpath(*RESOURCE_SUBDIRS[0])

# 只认 v3.x.y（可带上游的重新打包序号 `-N`，或 alpha/beta/rc 后缀）：上游仓库
# 同时存在 v1/v2 历史 tag 与 dev 之类非版本引用，一律不接受，避免"升级"到旧版本
# 或不明引用。
#
# 关于 `-N`：上游对**同一个版本重新打包**时会发 v3.0.10-1（v3.0.10 之后、v3.0.11
# 之前），这是长期惯例（v2.9.16-2、v2.13.8-1、v2.9.5-1 都是），不是预发布。
# 早期实现只认 `-beta/-rc/-alpha`，于是上游一发 v3.0.10-1 就再也"查不到新版本"
# （TAG_RE 直接把它滤掉），自更新静默失效 —— 所以这里必须显式接受 `-\d+`。
TAG_RE = re.compile(r"^v3\.\d+\.\d+(?:-\d+|[-.](?:alpha|beta|rc)[.-]?\d*)?$", re.I)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_UPDATED = 10
# 站点资源已更新。与 10 分开是因为后续动作不同：资源替换不动 site-packages，
# 不需要 cmd/main 再去修运行时权限。
EXIT_RESOURCE_UPDATED = 11
# 新版本已下载完毕、清单已写好，等下次启动安装（--stage 专有）。
# 与 10 分开：这一刻**没有**任何文件被替换，cmd/main 既不需要修权限，也不需要
# 重启应用 —— 它的意思只是"后台这趟活干完了"。
EXIT_STAGED = 12

MAX_FAILURES = 2          # 同一版本连续失败次数上限，超过就跳过（避免每次重启都重下一遍坏包）
KEEP_BACKUPS = 2          # 保留的备份代数
# 后台下载的暂存目录名（相对 CONFIG_DIR）。目录里每个版本一个子目录：
#   update-staging/<tag>/src        后端源码树（已解压、已校验 version.py）
#   update-staging/<tag>/fe         前端 dist（可缺省：前端版本没变时不下）
#   update-staging/manifest.json    清单（**最后写**：有清单就代表整包可用）
# 单独一个 build/ 做"下载中"的临时区，成功才 rename 成 <tag>/，所以启动路径
# 永远不会看到半个包。
STAGING_DIRNAME = "update-staging"
STAGING_MANIFEST = "manifest.json"
# 资源版本探测失败时，最多回显多少行子进程输出（traceback 通常在最后几行）。
PROBE_OUTPUT_LINES = 20


class UpdateError(RuntimeError):
    """可预期的更新失败（会触发回滚）。"""


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
LOG_FILE = os.environ.get("MP_UPDATE_LOG") or os.environ.get("LOG_FILE") or ""
SHARE_LOG = os.environ.get("SHARE_LOG", "")


def log(msg: str) -> None:
    line = f"[updater] {time.strftime('%Y-%m-%d %H:%M:%S')} - {msg}"
    print(line, flush=True)
    for path in (LOG_FILE, SHARE_LOG):
        if not path:
            continue
        try:
            with open(path, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _load_env_file(path: Path) -> dict:
    """极简 dotenv 解析：只认 KEY=VALUE，注释与空行忽略。

    不用 python-dotenv：本脚本必须在"依赖还没装好"的场景也能跑，只能靠标准库。
    """
    data = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return data
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip("'\"")
        data[key.strip()] = value
    return data


def _resolve_tmp_dir(preferred: str, config_dir: Path) -> Path:
    """选一个确实可写的暂存目录。

    TRIM_PKGTMP（fnOS 的 /vol{n}/@apptemp/{appname}）不保证存在，且 /vol{n}/@apptemp
    本身是 root:755，应用运行用户无权在其中补建子目录。此前直接采用它，会让下载、
    解压与备份全崩在"目录不可写"上——cmd/main 的启动路径看不到区分，只表现为
    更新检查常年 rc=1。这里逐个探测，退到应用数据目录（一定归运行用户所有）。
    """
    candidates = [preferred, os.environ.get("TMPDIR", "")]
    if config_dir:
        candidates.append(str(config_dir / "tmp"))
    for raw in candidates:
        if not raw:
            continue
        path = Path(raw)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".mp_update_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except OSError:
            continue
    # 全都不行时保持原值，让调用方的 ensure_writable() 报出确切路径与原因
    return Path(preferred or "/tmp")


class Config:
    def __init__(self) -> None:
        self.mp_src = Path(os.environ.get("MP_SRC", "")).resolve()
        self.frontend_dir = Path(os.environ.get("FRONTEND_DIR", "")).resolve()
        self.config_dir = Path(os.environ.get("CONFIG_DIR", "")).resolve()
        tmp = os.environ.get("TRIM_PKGTMP") or os.environ.get("TMPDIR") or "/tmp"
        self.tmp_dir = _resolve_tmp_dir(tmp, self.config_dir)
        self.python = os.environ.get("APP_PYTHON") or sys.executable
        self._file_env = _load_env_file(self.config_dir / "app.env") if self.config_dir else {}
        self.state_file = self.config_dir / "mp_update.json" if self.config_dir else None
        # 备份根目录放在 mp 的同级（${TRIM_APPDEST}/.mp-backup），与 mp 同一文件系统，
        # 备份用 rename 完成，瞬间且不需要额外空间复制
        self.backup_root = self.mp_src.parent / ".mp-backup" if self.mp_src else Path()
        # 站点资源单独一层备份：它与主程序是两条发布通道，混在同一个备份目录里
        # 会让 `--rollback`（按目录名取最近一次）有可能把资源备份当成主程序备份
        # 去恢复，进而把整个 app/ 换成一个只含两个资源文件的目录。所以是**同级
        # 兄弟目录**，不是 backup_root 的子目录。
        self.resource_backup_root = (self.mp_src.parent / ".mp-res-backup"
                                     if self.mp_src else Path())
        # 后台下载的暂存区：放 CONFIG_DIR（一定归应用用户所有、重启不会被清），
        # **不放 TRIM_PKGTMP** —— 那个目录在 /vol{n}/@apptemp 下，可能不存在、
        # 也可能被系统清理，而这里的包要跨重启活到"下一次启动安装"那一刻。
        self.staging_dir = self.config_dir / STAGING_DIRNAME if self.config_dir else Path()

    def get(self, key: str, default: str = "") -> str:
        """环境变量优先，其次 app.env。"""
        value = os.environ.get(key)
        if value is None:
            value = self._file_env.get(key)
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def get_bool(self, key: str, default: bool) -> bool:
        raw = self.get(key, "1" if default else "0").lower()
        return raw in ("1", "true", "yes", "on")

    def get_int(self, key: str, default: int) -> int:
        try:
            return int(self.get(key, str(default)))
        except ValueError:
            return default

    @property
    def channel(self) -> str:
        return self.get("MP_UPDATE_CHANNEL", "release").lower()

    @property
    def proxies(self) -> tuple:
        """加速前缀：GITHUB_PROXY → GITHUB_PROXY_MIRRORS → 内置列表，去重保序。

        只用于 github.com 系 URL（归档下载、网页兜底版本发现）；api.github.com
        直连，不受这里影响（见 DIRECT_ONLY）。

        GITHUB_PROXY 是**单值**且上游 MoviePilot 自己也在用（资源包下载），不能改成
        列表；GITHUB_PROXY_MIRRORS 是本更新器专用的多值扩展（逗号分隔），
        内置镜像失效时可以不动代码就换一批。

        最后过一遍 DEAD_PROXIES 黑名单：**配置写死的死镜像也不进候选**。
        老安装的 app.env 里那行 GITHUB_PROXY_MIRRORS 还带着 ghfast.top /
        ghproxy.imciel.com，不在这里拦掉的话，每次重启仍会先白等它们两个
        超时（实测各 20s 建不起 TCP），用户在界面上完全看不出原因。
        """
        out = []
        raw = [self.get("GITHUB_PROXY", "")] + self.get("GITHUB_PROXY_MIRRORS", "").split(",")
        for item in raw:
            p = item.strip()
            if not p or p.lower() == "none" or not p.startswith(("http://", "https://")):
                continue
            if not p.endswith("/"):
                p += "/"
            if p not in out:
                out.append(p)
        for p in DEFAULT_PROXIES:
            if p not in out:
                out.append(p)
        return tuple(p for p in out if not _is_dead_proxy(p))


# ---------------------------------------------------------------------------
# 版本与状态
# ---------------------------------------------------------------------------
def parse_py_value(text: str, key: str) -> str:
    """从 version.py 之类的文本里读 `KEY = 'value'`。"""
    m = re.search(rf"^{re.escape(key)}\s*=\s*['\"]([^'\"]+)['\"]", text or "", re.MULTILINE)
    return m.group(1).strip() if m else ""


def read_py_value(path: Path, key: str) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return parse_py_value(text, key)


_PRE_RANK = {"": 1, "rc": 0, "beta": -1, "alpha": -2}

# 版本号解析：v3.0.4 / v3.1.0-beta2 / v3.0.10-1。
# 第 4 组是上游的**重新打包序号**（`-N`），第 5/6 组才是预发布后缀 —— 两者语义
# 完全不同，必须分开捕获：把 `-1` 当成预发布会把"重新打包"判成比正式版旧。
_KEY_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(\d+)|[-.](alpha|beta|rc)[.-]?(\d*))?", re.I)


def version_key(version: str) -> tuple:
    """把 v3.0.4 / v3.1.0-beta2 / v3.0.10-1 变成可比较的元组。

    排序规则（由左到右逐段比较）：
      正式版 > rc > beta > alpha，同级别再比序号；
      同级正式版里带重新打包序号的更新（v3.0.10-1 > v3.0.10）。

    末位比较"重新打包序号"而不是把它并进前一段，是因为它只在上游**对同一版本
    重新打包**时出现：不比较它，重打包就会被判成"已是最新"，自更新会永久停在
    旧包上（上游 v3.0.10 → v3.0.10-1 正是这种情况）。

    完全无法解析的返回 (0,)，保证"看不懂的版本"永远不会被判定为更新。
    """
    if not version:
        return (0,)
    m = _KEY_RE.match(version.strip())
    if not m:
        return (0,)
    pre = (m.group(5) or "").lower()
    num = int(m.group(6) or 0) if m.group(6) else 0
    rebuild = int(m.group(4) or 0) if m.group(4) else 0
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)),
            _PRE_RANK.get(pre, -3), num, rebuild)


class _StateDict(dict):
    """带加载快照的状态字典：save_state 只合并本进程改动过的键。"""

    _base: dict = {}


def _wrap_state(data: dict) -> _StateDict:
    st = _StateDict(data if isinstance(data, dict) else {})
    # 必须深拷贝：failures / resource_versions 等嵌套 dict 会被调用方原地改键
    # （failures[key] = ...），浅拷贝会让 _base 跟着一起变，差量比较漏掉这些修改。
    st._base = copy.deepcopy(dict(st))
    return st


def load_state(cfg: Config) -> dict:
    if not cfg.state_file or not cfg.state_file.exists():
        return _wrap_state({})
    try:
        data = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        return _wrap_state(data if isinstance(data, dict) else {})
    except (OSError, json.JSONDecodeError):
        return _wrap_state({})


def save_state(cfg: Config, state: dict) -> None:
    """合并写入状态文件（跨进程加锁 + 原子替换）。

    启动后 `--stage` 与 `--resources` 两个后台任务同时运行，各自在开始时
    load_state 读到的都是旧快照。若直接整份覆盖，晚完成的 `--resources` 会把
    早完成的 `--stage` 刚写入的 checked_at / staged / staged_at 回滚成旧值
    （2026-12-24 真机实测：暂存已完成，mp_update.json 里 checked_at 仍停在几天前、
    backend_version 停在旧版本），连 tmp 文件名都是同一个还可能互相抢改名。
    这里在 flock 内重读磁盘最新值，只把本进程加载后**实际改动/删除的键**合并上去
    （主程序键与 resource_* 键天然不相交，双方改动都能保留）。
    """
    if not cfg.state_file:
        return
    lock = None
    tmp = None
    try:
        cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
        if fcntl is not None:
            lock = open(str(cfg.state_file) + ".lock", "a+", encoding="utf-8")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        fresh = dict(load_state(cfg))
        base = getattr(state, "_base", None)
        if base is None:
            merged = dict(fresh)
            merged.update(state)
        else:
            merged = dict(fresh)
            for k in base:
                if k not in state:
                    merged.pop(k, None)
            for k, v in state.items():
                if k not in base or base[k] != v:
                    merged[k] = v
        tmp = cfg.state_file.with_name(
            f"{cfg.state_file.stem}.{os.getpid()}.{id(state):x}.tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cfg.state_file)
        tmp = None
        if isinstance(state, _StateDict):
            state.clear()
            state.update(merged)
            state._base = copy.deepcopy(merged)
    except OSError as e:
        log(f"警告: 写入状态文件失败: {e}")
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        _release_lock(lock)


# ---------------------------------------------------------------------------
# 暂存区（后台下载 → 下次启动安装）
# ---------------------------------------------------------------------------
# 为什么要分两段：整轮自更新里**只有下载是慢的**（实测 50MB 包在可用镜像上
# 要 4~6 分钟，直连则根本下不动）。把它放在启动路径上，就是"每次重启都要等
# 十分钟"，而这十分钟里应用是停着的。拆开之后：
#   * 后台那段：应用已经在跑，用户该干什么干什么，慢点无所谓；
#   * 启动那段：只做本地替换 + 自检，秒级到分钟级，且完全不依赖网络。
# 运行期间由 --watch 常驻守护按间隔检查并预下载，新版本在重启前就绪，
# 下一次重启一次安装生效（不再需要重启第二次）。
def _staging_lock(cfg: Config):
    """拿 staging 的互斥锁（阻塞）。后台下载与启动安装不会同时动 staging。

    fcntl 在 Linux 上一定可用；开发机（Windows）没有时退化为不加锁 ——
    单进程跑测试不需要它。
    """
    path = cfg.config_dir / "update-staging.lock" if cfg.config_dir else None
    if not path:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(path, "a+", encoding="utf-8")
    if fcntl is not None:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
    return fp


def _release_lock(fp) -> None:
    if fp is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
    finally:
        try:
            fp.close()
        except OSError:
            pass


def staging_manifest(cfg: Config) -> dict | None:
    """读清单。**读不到 / 字段不全一律当"没有待安装的包"**。

    这是启动路径（--apply-staged）唯一的入口判据，绝不能因为一个 truncate 过的
    JSON 就把半成品当成安装包去替换正在用的代码。
    """
    if not cfg.staging_dir:
        return None
    path = cfg.staging_dir / STAGING_MANIFEST
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("version") or not data.get("root"):
        return None
    return data


def write_staging_manifest(cfg: Config, data: dict) -> None:
    """原子写清单：先写 .tmp 再 replace，读的一方永远看不到半个 JSON。"""
    root = cfg.staging_dir
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / (STAGING_MANIFEST + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(root / STAGING_MANIFEST)


def staged_package_ready(cfg: Config, current: str) -> dict | None:
    """暂存区里是否已有**比当前版本新且目录完整**的包。

    常驻守护用它判断"已经预下载好了"，避免每轮都把同一个包重复下一遍；
    目录不完整（清单在、文件缺）不算就绪，交给下载流程覆盖重建。
    """
    data = staging_manifest(cfg)
    if not data or not cfg.staging_dir:
        return None
    tag = str(data.get("version") or "")
    if not tag or not current or version_key(tag) <= version_key(current):
        return None
    root = cfg.staging_dir / str(data.get("root") or tag)
    src_root = root / str(data.get("backend") or "src")
    if not src_root.is_dir() or not (src_root / "version.py").is_file():
        return None
    if data.get("frontend") and not (root / str(data["frontend"])).is_dir():
        return None
    return data


# ---------------------------------------------------------------------------
# 后台更新守护（--watch）
# ---------------------------------------------------------------------------
# 应用运行期间常驻：按 MP_UPDATE_INTERVAL 定时查版本并预下载到暂存区。
# 这样上游发版后不用等用户先重启一次去触发下载 —— 包在运行期间就准备好了，
# 用户下一次重启时启动路径的 --apply-staged 直接安装，一次重启即可换版。
# 这不是联网检查间隔（联网检查仍按 MP_UPDATE_INTERVAL，默认 6 小时）；只是守护
# 空转时醒来确认一下主管进程是否还在的最长睡眠切片，不联网、不写日志。
WATCH_POLL_SECONDS = 300


def _watch_interval(cfg: Config) -> int:
    return max(cfg.get_int("MP_UPDATE_INTERVAL", 21600), 0)


def _watch_due(last, interval: int, now: float, defer_until: float = 0.0) -> bool:
    """这一轮是否到了检查时间（与 _auto_gate 的冷却口径保持一致）。"""
    if now < defer_until:
        return False
    last = float(last or 0)
    if interval > 0 and last and (now - last) < interval:
        return False
    return True


def _watch_sleep_seconds(last_main, last_res, interval: int, now: float, *,
                         main_active: bool, res_active: bool,
                         defer_until: float = 0.0) -> float:
    """算下一次唤醒秒数：最多睡一个轮询切片，保证能及时响应停止事件。
    联网检查频率由 MP_UPDATE_INTERVAL 决定（默认 6 小时），这里只是空转上限。

    用 max(1, ...) 防止截止时间已过时忙等；interval=0（关闭冷却）时用 300s
    作为最小间隔，避免常驻守护把版本查询打成高频请求。
    """
    eff = interval if interval > 0 else 300
    dues = []
    if main_active:
        last = float(last_main or 0)
        due = (last + eff) if last else now
        dues.append(max(due, defer_until))
    if res_active:
        last = float(last_res or 0)
        due = (last + eff) if last else now
        dues.append(max(due, defer_until))
    if not dues:
        return float(WATCH_POLL_SECONDS)
    wait = min(dues) - now
    if wait <= 0:
        wait = 1.0
    return float(max(1.0, min(WATCH_POLL_SECONDS, wait)))


def _watch_supervisor_alive() -> bool:
    """主管进程还活着吗？PID 文件不存在/进程已退出则守护自行退出。"""
    pid_file = os.environ.get("MP_SUPER_PID_FILE")
    if not pid_file:
        return True
    try:
        pid = int(Path(pid_file).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def do_watch(cfg: Config, args) -> int:
    """常驻后台：定时检查并预下载主程序与站点资源，就绪后等下一次重启安装。"""
    pid_path = os.environ.get("MP_WATCH_PID_FILE") or ""
    if pid_path:
        try:
            Path(pid_path).write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
    interval = _watch_interval(cfg)
    defer_until = 0.0
    if getattr(args, "defer_first", False):
        defer_until = time.time() + (interval if interval > 0 else 300)
    log(f"==> 后台更新守护启动（运行期间定时检查并预下载，间隔 {interval or 300}s）")
    try:
        while True:
            if not _watch_supervisor_alive():
                log("==> 应用已停止，后台更新守护退出")
                break
            state = load_state(cfg)
            now = time.time()
            main_enabled = cfg.get_bool("MP_AUTO_UPDATE", True) and cfg.channel != "off"
            res_enabled = cfg.get_bool("MP_AUTO_UPDATE_RESOURCE", True)
            if not main_enabled and not res_enabled:
                log("==> 自动更新与站点资源同步均已关闭，后台更新守护退出")
                break
            current = read_py_value(cfg.mp_src / "version.py", "APP_VERSION") or ""
            staged = staged_package_ready(cfg, current)
            if main_enabled and not staged and _watch_due(
                    state.get("checked_at"), interval, now, defer_until):
                try:
                    do_stage(cfg, args)
                except Exception as e:  # noqa: BLE001 - 单轮异常不能拖垮常驻守护
                    log(f"错误: 后台更新守护本轮检查异常: {e}")
                state = load_state(cfg)
            if res_enabled and _watch_due(
                    state.get("resource_checked_at"), interval, time.time(), defer_until):
                try:
                    do_resources(cfg, args)
                except Exception as e:  # noqa: BLE001
                    log(f"错误: 后台更新守护本轮资源同步异常: {e}")
                state = load_state(cfg)
            now = time.time()
            current = read_py_value(cfg.mp_src / "version.py", "APP_VERSION") or ""
            staged = staged_package_ready(cfg, current)
            time.sleep(_watch_sleep_seconds(
                state.get("checked_at"), state.get("resource_checked_at"),
                interval, now,
                main_active=main_enabled and not staged,
                res_active=res_enabled,
                defer_until=defer_until))
    finally:
        if pid_path:
            try:
                if Path(pid_path).read_text(encoding="utf-8").strip() == str(os.getpid()):
                    Path(pid_path).unlink(missing_ok=True)
            except OSError:
                pass
    return EXIT_OK


def clear_staging(cfg: Config) -> None:
    """删掉整个暂存区（含清单）。调用方负责先拿锁。"""
    if cfg.staging_dir:
        shutil.rmtree(cfg.staging_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 网络（github.com 系 URL：直连 -> 加速；api.github.com：只直连）
# ---------------------------------------------------------------------------
def _mirror_host(mirror: str) -> str:
    """`https://gh.dpik.top/` → `gh.dpik.top`（日志与 pip --trusted-host 共用）。"""
    return mirror.split("//", 1)[-1].split("/", 1)[0]


def _is_dead_proxy(prefix: str) -> bool:
    """这条加速前缀是否已在 DEAD_PROXIES 黑名单里（按主机名子串匹配）。"""
    host = _mirror_host(prefix)
    return any(dead in host for dead in DEAD_PROXIES)


def _candidate_urls(url: str, proxies: tuple, timeout: int) -> list:
    """返回本轮要尝试的 [(URL, 该次尝试的超时秒数, 通道名)]：**直连第一，加速前缀依次跟在后面**。

    策略是"先直连，超时再加速"：直连能通时最快，也最安全（不经过第三方）；不通
    才按加速前缀顺序降级。为了让"先直连"不至于把启动拖死，直连那次只给
    DIRECT_ATTEMPT_TIMEOUT —— 受限网络里直连 github.com 系域名是黑洞，不给上限
    就会挂满调用方给的完整超时（日志里的 `<urlopen error timed out>` 正是这一轮）。

    加速候选仍用调用方给的完整超时，镜像慢一点不会被误杀；而"通道卡住就换下一条"
    交给正文的读超时（`_read_timeout` / STALL_TIMEOUT），不靠砍整体超时实现。

    proxies 为空（DIRECT_ONLY，api.github.com）时只有直连一个候选，保持调用方给的
    完整超时 —— 那一次没有退路，必须给足，绝不缩短。

    通道名只为日志服务（`直连` / `加速(gh-proxy.com)`）：更新日志里"下载完成
    xxx（39.8 MB）"这种行看不出到底走的哪条路，正是"重启自更新里没有用加速源么"
    这句话的由来。前缀语法是 `https://镜像/原始URL`，从候选 URL 反推通道也不难，
    但让候选自己带上标签能保证"记下来的就是真正请求的那条"，不会在调用点算错。
    """
    if not proxies:
        return [(url, timeout, "直连")]
    return ([(url, min(timeout, DIRECT_ATTEMPT_TIMEOUT), "直连")]
            + [(f"{p}{url}", timeout, f"加速({_mirror_host(p)})") for p in proxies])


def _budget_exhausted(deadline) -> bool:
    return deadline is not None and time.monotonic() > deadline


def http_json(url: str, proxies: tuple, timeout: int = DISCOVERY_TIMEOUT, deadline=None):
    """GET 一个 JSON。proxies 传空元组（DIRECT_ONLY）表示只直连、不加加速前缀。"""
    for u, t, label in _candidate_urls(url, proxies, timeout):
        if _budget_exhausted(deadline):
            log("  版本发现已超出时间预算，停止尝试")
            return None
        try:
            req = urllib.request.Request(
                u, headers={"User-Agent": UA,
                            "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=t) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - 逐个降级，最后统一报错
            log(f"  请求失败 [{label}] {u}: {e}")
    return None


def fetch_text(url: str, proxies: tuple, timeout: int = DISCOVERY_TIMEOUT,
               deadline=None, limit: int = 512 * 1024):
    """取一小段文本（HTML / XML），返回 (最终URL, 文本)；全部通道失败返回 (None, None)。

    只读前 limit 字节：这里要的是页面里的 tag，不是整页内容。
    同时返回最终 URL —— 通道转发重定向时，URL 本身就带着 /releases/tag/vX.Y.Z，
    比解析正文更可靠。

    注意不要加 Accept-Encoding：urllib 不会自动解压，带上就得自己解 gzip。
    """
    for u, t, label in _candidate_urls(url, proxies, timeout):
        if _budget_exhausted(deadline):
            log("  版本发现已超出时间预算，停止尝试")
            return None, None
        try:
            req = urllib.request.Request(u, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
            with urllib.request.urlopen(req, timeout=t) as resp:
                final = resp.geturl()
                text = resp.read(limit).decode("utf-8", errors="replace")
            if text.strip():
                return final, text
            log(f"  响应为空 [{label}] {u}")
        except Exception as e:  # noqa: BLE001
            log(f"  请求失败 [{label}] {u}: {e}")
    return None, None


def _read_timeout(t: int) -> int:
    """把调用的完整超时压成"多久收不到新字节就放弃"。

    顺序下载的 timeout 真正要管的是"通道卡住时尽快换下一条"：同一份包实测
    v4.gh-proxy.org 卡到 174s、gh.dpik.top 卡到 258s 才超时（前者差 70KB 收尾、
    后者收到 0.38MB 就停住），而 STALL_TIMEOUT 让它们在 15s 收不到新字节时立刻
    换通道。注意它只作用于**读超时**语义 —— 连接还活着、字节还在进来时不会触发，
    所以慢通道不会被误判成失败（39.8MB 包 64.8s 拉完的那条正是被允许跑完的）。
    """
    return min(t, STALL_TIMEOUT) if t else STALL_TIMEOUT


def _probe_range(url: str, timeout: int):
    """探测这条通道的 Range 能力与包体积。返回 (total_size, mode)：

      mode = "range"  支持分段（206 + `Content-Range: bytes 0-0/<总长>`）
      mode = "whole"  不支持分段，但知道总长度（200 + Content-Length）
      mode = None     探测失败（(0, None)）

    必须同时认 `Content-Range` 与 `Content-Length` 两种长度来源：实测
    gh.dpik.top（本项目常驻的"直连后端"）对 Range 请求**回落成 200 + chunked**，
    完全不给 Content-Length —— 只看第 200 状态与 Content-Length 会把"支持
    Range 但长度未知"的通道误判成不支持，而它恰恰在 v4.gh-proxy.org 上能回
    206。探测失败本身不算下载失败：它只决定"要不要分段"，正文照常由调用方
    下载。
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                  "Range": "bytes=0-0"})
        resp = urllib.request.urlopen(req, timeout=min(timeout, PROBE_TIMEOUT))
        try:
            status = getattr(resp, "status", 200)
            headers = resp.headers
            total = 0
            # 206 的长度在 Content-Range 里；200 的长度在 Content-Length 里。
            # 两个都读、谁有值用谁，避免"某镜像只给其中一个"造成误判。
            m = re.search(r"/(\d+)\s*$", headers.get("Content-Range") or "")
            if m:
                total = int(m.group(1))
            elif headers.get("Content-Length"):
                total = int(headers.get("Content-Length") or 0)
            if status == 206 and total > 0:
                return total, "range"
            if total > 0:
                return total, "whole"
            return 0, None
        finally:
            # 只读 1KB 后直接关：不带 `with`，与其它下载路径保持同一口径
            # （显式 close，不依赖 GC —— Windows 上 GC 晚到会让文件删不掉）。
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 - 探测失败只意味着"不分段"，不算下载失败
        return 0, None


def _get(url: str, timeout: int, extra: dict | None = None):
    headers = {"User-Agent": UA}
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


class SlowChannel(UpdateError):
    """通道连得上、也有字节在来，但速率低于 RATE_FLOOR。

    单独一类是因为它的**处置**与"报错"不同：链路没坏（换个通道就能好），所以
    日志要写清实测速率，调用方按普通通道失败降级即可，不该记成"更新失败"。
    """


def _guarded_copy(resp, sink, label: str = "", floor: int = RATE_FLOOR,
                  window: int = RATE_WINDOW, chunk_size: int = 1 << 20) -> int:
    """把 resp 正文逐块交给 sink，同时按"速率下限"判这条通道还值不值得等。

    sink 接受一个 bytes 块（写文件 / 切分卷 / 计数都由它自己管），返回值忽略。
    返回累计字节数；判死时抛 SlowChannel。

    为什么不复用 shutil.copyfileobj：它只认"读完了没有"，无法在中途结账 ——
    而这里要判的正是"一直在读、但读得太慢"。窗口只在**开始下一块之前**结算，
    所以"刚好读完"的收尾不会被误杀（EOF 先返回，循环直接结束）。
    """
    got = 0
    win_start = time.monotonic()
    win_bytes = 0
    while True:
        chunk = resp.read(chunk_size)
        if not chunk:
            return got
        sink(chunk)
        got += len(chunk)
        win_bytes += len(chunk)
        now = time.monotonic()
        elapsed = now - win_start
        if elapsed < window:
            continue
        if win_bytes < floor * elapsed:
            raise SlowChannel(
                f"{label or '通道'}速率过低（{win_bytes / elapsed / 1024:.0f} KB/s "
                f"< {floor / 1024:.0f} KB/s，已持续 {elapsed:.0f}s），换下一条")
        win_start, win_bytes = now, 0


def _parallel_download(url: str, dest: Path, total: int, label: str,
                       timeout: int = 60) -> bool:
    """把同一 URL 按 Range 切成若干段并发取，全部成功才落盘。

    只在 `SEGMENT_MIN_SIZE <= total < SEGMENT_MAX_SIZE` 的窗口内被调用：超出
    上限的包并发反而更慢（镜像按连接数做总量限流，实测 39.8MB 从 0.65 掉到
    0.13 MB/s），所以调用方用窗口判断，这里不再重复。

    单连接带宽是**镜像侧**的限制（实测同一份包，单个镜像 0.4~2 MB/s，直连甚至
    拿不到首字节）。分段并发把这份限制摊到 N 条连接上，是不依赖"换到更快的
    镜像"就能提速的手段 —— 而镜像恰好是随时会变的。

    失败语义分层，参照 fpk 更新里已经被验证的"分片 + 单段重试"思路：
      * **单段失败先只重试这一段**（最多 SEGMENT_ATTEMPTS 次），不动其它已下好
        的段。实测镜像在长连接上偶发提前断流（同一份包，首段 1.8MB 后读超时，
        而同一次里 8MB 偏移处的整段 1.9MB 一次就成功），若在第 N 段就整体放弃，
        前面 N-1 段的进度全白费，退回速度更慢的整包重试并不划算。
      * 单段重试耗尽才整体放弃（删临时目录），交给调用方按原顺序降级到下一
        条通道 —— 那时已经能判定"这条通道这段就是给不出来"。
    """
    seg = max(SEGMENT_SIZE, -(-total // (SEGMENT_WORKERS * 2)))
    ranges = [(start, min(start + seg, total) - 1) for start in range(0, total, seg)]
    work = dest.with_name(dest.name + ".parts")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    read_to = _read_timeout(timeout)
    try:
        with ThreadPoolExecutor(max_workers=SEGMENT_WORKERS) as pool:
            futs = {pool.submit(_fetch_range_retry, url, work / f"{i:04d}", a, b, read_to): i
                    for i, (a, b) in enumerate(ranges)}
            for fut in as_completed(futs):
                fut.result()            # 抛异常即中断整体
        tmp = dest.with_name(dest.name + ".part")
        with open(tmp, "wb") as out:
            for i in range(len(ranges)):
                part = work / f"{i:04d}"
                want = ranges[i][1] - ranges[i][0] + 1
                got = part.stat().st_size
                if got != want:
                    raise UpdateError(f"分段 {i} 长度不符（{got} != {want}）")
                with open(part, "rb") as fp:
                    shutil.copyfileobj(fp, out)
        if tmp.stat().st_size != total:
            raise UpdateError(f"拼接长度不符（{tmp.stat().st_size} != {total}）")
        tmp.replace(dest)
        log(f"  下载完成 {dest.name}（{dest.stat().st_size / 1048576:.1f} MB，{label}，"
            f"{len(ranges)} 段并发）")
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _fetch_range_retry(url: str, path: Path, start: int, end: int, read_timeout: int) -> None:
    """单段下载，失败只重试本段（指数退避）。重试耗尽才抛给调用方。"""
    last = None
    for attempt in range(SEGMENT_ATTEMPTS):
        try:
            return _fetch_range(url, path, start, end, read_timeout)
        except Exception as e:  # noqa: BLE001 - 段级重试
            last = e
            if attempt + 1 < SEGMENT_ATTEMPTS:
                time.sleep(SEGMENT_BACKOFF * (attempt + 1))
    raise UpdateError(f"分段 {start}-{end} 重试 {SEGMENT_ATTEMPTS} 次仍失败: {last}")


def _fetch_range(url: str, path: Path, start: int, end: int, read_timeout: int) -> None:
    """取 [start, end] 一段写入 path。

    长度必须**显式核对**：`shutil.copyfileobj` 读到 EOF 就返回，不会告诉我们
    少收了多少 —— 而镜像在长连接上偶发提前断流（实测大包顺序下载正是被读超时
    打断的）。少收的一段会让拼接出的 zip 后半截错位，且 CRC 只有解压到那个成员
    时才报错，报错位置离现场很远。这里当场按长度判死，失败就停在"第 N 段"。
    """
    want = end - start + 1
    # 响应对象必须**显式** close：`with` 只关文件句柄，而 socket 要等 GC 才释放。
    # 在 Linux 上无所谓，在 Windows 上表现为"分片文件仍被占用，rmtree 报
    # WinError 32"——测试与运维脚本都会撞上（真实故障：冒烟测试残留
    # frontend.zip.parts\0004 无法删除，后续整棵树都建不起来）。
    resp = _get(url, read_timeout, {"Range": f"bytes={start}-{end}"})
    try:
        status = getattr(resp, "status", 200)
        if status != 206:
            # 通道把 Range 吃掉了（回整个 body）：这条通道不能分段用，明确失败，
            # 让调用方退回顺序下载而不是把整个包当成一段写进第 N 个分片。
            raise UpdateError(f"通道不支持 Range（HTTP {status}）")
        m = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range") or "")
        if m and int(m.group(1)) < end + 1:
            raise UpdateError(f"通道返回的区间越界（{resp.headers.get('Content-Range')}）")
        with open(path, "wb") as f:
            shutil.copyfileobj(resp, f, 65536)
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
    got = path.stat().st_size
    if got != want:
        raise UpdateError(f"分段 {start}-{end} 长度不符（{got} != {want}）")


def download_file(url: str, dest: Path, proxies: tuple, timeout: int = 60) -> bool:
    """下载到 .part 再原子改名，避免中断留下残缺文件被当成完整包。

    顺序降级（直连 → 各加速前缀），每条通道内部再做两件事提速：

      1. **读超时压缩**：`_read_timeout` 把完整超时压到 STALL_TIMEOUT，通道
         卡住 15s 收不到字节就换下一条，不再干等到 60s / 120s（实测
         gh-proxy.com 那份包卡了 111s）。
      2. **分段并发**：先探 Range，支持且包落在 [SEGMENT_MIN_SIZE,
         SEGMENT_MAX_SIZE) 内就按 SEGMENT_WORKERS 路并发取。大包不分段 ——
         镜像对多连接有总量限流，实测 39.8MB 的包分段后从 0.65 掉到 0.13 MB/s。

    第 2 步失败（通道不支持 Range）时退回本条通道的顺序下载，而不是直接
    降级 —— "不支持分段"和"这条通道不通"是两件事。日志里的通道标签会带上
    `分段` 后缀，所以"这次到底用了哪条通道、快在哪"在日志里是可见的。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    for u, t, label in _candidate_urls(url, proxies, timeout):
        try:
            total, mode = _probe_range(u, t) if STALL_TIMEOUT else (0, None)
            if mode == "range" and SEGMENT_MIN_SIZE <= total < SEGMENT_MAX_SIZE:
                try:
                    if _parallel_download(u, dest, total, label + "·分段", timeout):
                        return True
                except Exception as e:  # noqa: BLE001 - 分段失败退回顺序
                    log(f"  分段下载失败 [{label}]，本条通道改用单连接: {e}")
            read_to = _read_timeout(t)
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            resp = urllib.request.urlopen(req, timeout=read_to)
            try:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                mark = 0

                def sink(chunk):
                    nonlocal done, mark
                    f.write(chunk)
                    done += len(chunk)
                    if done - mark >= 8 * 1024 * 1024:
                        suffix = f"/{total / 1048576:.1f}" if total else ""
                        log(f"  已下载 {done / 1048576:.1f}{suffix} MB")
                        mark = done

                with open(tmp, "wb") as f:
                    _guarded_copy(resp, sink, label)
            finally:
                # 见 _fetch_range：响应要显式关，否则 Windows 上临时文件删不掉。
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
            if not tmp.exists() or tmp.stat().st_size == 0:
                raise UpdateError("下载结果为空")
            tmp.replace(dest)
            log(f"  下载完成 {dest.name}（{dest.stat().st_size / 1048576:.1f} MB，{label}）")
            return True
        except Exception as e:  # noqa: BLE001
            log(f"  下载失败 [{label}] {u}: {e}")
            try:
                tmp.unlink()
            except OSError:
                pass
    return False


# ---------------------------------------------------------------------------
# 版本发现
# ---------------------------------------------------------------------------
# /releases/tag/v3.0.4 这个片段在网页正文、og:url、canonical、atom 里形状一致，
# 一套正则应付全部来源。
_TAG_PATH_RE = re.compile(r"/releases/tag/([A-Za-z0-9._\-]+)")
_OG_URL_RE = re.compile(r"<meta[^>]+property=[\"']og:url[\"'][^>]+content=[\"']([^\"']+)", re.I)
_CANONICAL_RE = re.compile(r"<link[^>]+rel=[\"']canonical[\"'][^>]+href=[\"']([^\"']+)", re.I)
_ATOM_ENTRY_RE = re.compile(r"<entry\b.*?</entry>", re.I | re.S)
# 预发布后缀。注意不能写成 `[-.]` + 关键词的宽松形式：上游的重新打包序号
# （v3.0.10-1）是正式版，若把它误判成预发布，正式版通道会把它跳过。
_PRE_SUFFIX_RE = re.compile(r"(?:^|[-.])(alpha|beta|rc)(?:[.-]?\d*)?$", re.I)


def is_prerelease(tag: str) -> bool:
    """v3.1.0-beta2 / v3.1.0.rc1 是预发布，v3.1.0 与 v3.0.10-1 不是。

    v3.0.10-1 是上游对同一版本的**重新打包**（正式版），必须走正式版通道。
    """
    return bool(_PRE_SUFFIX_RE.search(tag or ""))


def tag_from_release_page(text: str) -> str:
    """从 releases 网页里取 tag：先信 og:url / canonical（唯一且必在 <head>），
    再退化为全文首个匹配。"""
    for rx in (_OG_URL_RE, _CANONICAL_RE):
        m = rx.search(text or "")
        if m:
            found = _TAG_PATH_RE.search(m.group(1))
            if found:
                return found.group(1)
    m = _TAG_PATH_RE.search(text or "")
    return m.group(1) if m else ""


def parse_atom_releases(xml_text: str) -> list:
    """解析 releases.atom → [(tag, title, published_at)]，保持订阅源顺序（新 → 旧）。"""
    out = []
    for block in _ATOM_ENTRY_RE.findall(xml_text or ""):
        link = _TAG_PATH_RE.search(block)
        if not link:
            continue
        title = re.search(r"<title>(.*?)</title>", block, re.S)
        updated = re.search(r"<updated>([^<]+)</updated>", block)
        out.append((link.group(1),
                    html.unescape(title.group(1).strip()) if title else "",
                    updated.group(1).strip() if updated else ""))
    return out


def fetch_raw_version(proxies: tuple, deadline=None):
    """兜底通道：从分支的 version.py 取 APP_VERSION，取不到返回 (None, None)。

    只读几 KB 文本，不下载任何包；靠 TAG_RE 过滤掉 v1/v2 分支的版本号。
    """
    for ref in RAW_REFS:
        final, text = fetch_text(RAW_VERSION.format(repo=BACKEND_REPO, ref=ref), proxies,
                                 deadline=deadline, limit=8192)
        tag = parse_py_value(text or "", "APP_VERSION")
        if tag and TAG_RE.match(tag):
            log(f"  版本来源: {ref} 分支的 version.py（{tag}）")
            return tag, {"tag_name": tag, "name": "", "published_at": None}
    return None, None


def fetch_latest_release(cfg: Config):
    """返回 (tag, meta)；查不到返回 (None, None)。

    按"信息量 / 可靠性"排序依次尝试，任一成功即返回：

      1. GitHub API            元数据最全（name / published_at）；**只直连，不走加速**
      2. 网页 releases/latest  github.com 域名，GitHub 只把它指向**正式版**
      3. releases.atom 订阅源  按发布顺序列出 tag（含预发布，按通道过滤）
      4. 分支 version.py       raw 文件型 URL，镜像普遍转发（见 RAW_VERSION 注释）

    第 1 级用 DIRECT_ONLY：加速镜像对 api.github.com 的支持参差不齐，不支持时
    会挂到 SSL 握手超时而不是快速报错。第 2~4 级存在的理由见 WEB_LATEST 与
    RAW_VERSION 的注释：能下包（github.com 系）就一定查得到版本。
    prerelease 通道没有"latest"语义，只能从列表 / 订阅源 / 分支里挑最新的匹配项。
    整体受 DISCOVERY_BUDGET 约束。
    """
    proxies = cfg.proxies
    prerelease = cfg.channel == "prerelease"
    deadline = time.monotonic() + DISCOVERY_BUDGET

    # 1) API（只直连）
    if prerelease:
        data = http_json(API_LIST.format(repo=BACKEND_REPO), DIRECT_ONLY,
                         timeout=API_TIMEOUT, deadline=deadline)
        for item in (data if isinstance(data, list) else []):
            tag = str(item.get("tag_name") or "")
            if TAG_RE.match(tag):
                return tag, item
    else:
        data = http_json(API_LATEST.format(repo=BACKEND_REPO), DIRECT_ONLY,
                         timeout=API_TIMEOUT, deadline=deadline)
        if isinstance(data, dict):
            tag = str(data.get("tag_name") or "")
            if TAG_RE.match(tag):
                return tag, data

    # 2) 网页 latest（只对正式版通道有意义：它永远不含预发布）
    if not prerelease:
        final, text = fetch_text(WEB_LATEST.format(repo=BACKEND_REPO), proxies,
                                 deadline=deadline)
        m = _TAG_PATH_RE.search(final or "")
        tag = m.group(1) if m else tag_from_release_page(text or "")
        if tag and TAG_RE.match(tag) and not is_prerelease(tag):
            log(f"  版本来源: 网页 releases/latest（{tag}）")
            return tag, {"tag_name": tag, "name": "", "published_at": None}

    # 3) atom 订阅源
    final, text = fetch_text(WEB_ATOM.format(repo=BACKEND_REPO), proxies, deadline=deadline)
    for tag, title, published in parse_atom_releases(text or ""):
        if not TAG_RE.match(tag):
            continue
        if not prerelease and is_prerelease(tag):
            continue
        log(f"  版本来源: 网页 releases.atom（{tag}）")
        return tag, {"tag_name": tag, "name": title, "published_at": published}

    # 4) 分支 version.py（raw 文件型 URL，镜像普遍转发）
    tag, meta = fetch_raw_version(proxies, deadline=deadline)
    if tag and (prerelease or not is_prerelease(tag)):
        return tag, meta
    return None, None


# ---------------------------------------------------------------------------
# 依赖：用新 uv.lock 对比当前环境
# ---------------------------------------------------------------------------
def installed_versions() -> dict:
    """当前解释器里已安装的发行版 {规范化名: 版本}。"""
    out = {}
    try:
        import importlib.metadata as md
        for dist in md.distributions():
            name = dist.metadata["Name"]
            if not name:
                continue
            try:
                out[name.lower().replace("_", "-")] = dist.version
            except Exception:  # noqa: BLE001
                continue
    except Exception as e:  # noqa: BLE001
        log(f"警告: 读取已安装依赖失败: {e}")
    return out


def _norm_version(v: str) -> str:
    return str(v).strip().lstrip("v=~^>< ").split()[0] if str(v).strip() else ""


# ---------------------------------------------------------------------------
# 平台 marker 求值（依赖清单里必须过滤掉其他平台专属的包）
# ---------------------------------------------------------------------------
_MARKER_ATOM_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(==|!=)\s*['\"]([^'\"]*)['\"]\s*$")


def _marker_env() -> dict:
    """当前平台在 PEP 508 marker 里的取值。"""
    sys_platform = {"linux": "linux", "darwin": "darwin",
                    "win32": "win32", "cygwin": "win32"}.get(sys.platform, sys.platform)
    machine = platform.machine().lower()
    platform_machine = {"amd64": "AMD64", "x86_64": "x86_64", "x86-64": "x86_64",
                        "aarch64": "aarch64", "arm64": "arm64"}.get(machine, machine)
    return {"sys_platform": sys_platform, "platform_machine": platform_machine}


def _marker_atom_ok(atom: str) -> bool:
    """单个 `var == 'value'` / `var != 'value'` 原子；看不懂的一律放行。"""
    m = _MARKER_ATOM_RE.match(atom)
    if not m:
        return True
    var, op, value = m.group(1), m.group(2), m.group(3)
    env = _marker_env()
    if var not in env:
        return True          # python_version / implementation_name 等不参与过滤
    return env[var] == value if op == "==" else env[var] != value


def marker_allows(marker: str) -> bool:
    """判断 PEP 508 marker 在当前平台是否成立（只服务于"别装其他平台的包"）。

    uv export 产出的清单是 **universal** 的：darwin 专属的 pyobjc-*、win32 专属的
    pywin32 都带着 marker 躺在 requirements.lock.txt 里。早期实现只看包名，把它们
    当成本机依赖，于是在 NAS（Linux）上 pip 必然装不出 macOS 框架包（连 sdist 都
    构建不了：Failed to build 'pyobjc-core'），整个自更新因此失败并回滚 ——
    "重启即升级"就此永久失效。

    求值策略刻意保守：
      * 空 marker、含 extra 的 → True（extra 在导出时已按 group 定好，不在这里判）
      * 顶层按 or、段内按 and 拆，原子交给 _marker_atom_ok
      * 任何解析不出的部分都算 True：宁可多装一个包，也不能因为看不懂 marker 而
        漏掉本机真正需要的依赖（最坏退回"不过滤"的旧行为，而不是装出起不来的版本）
    """
    text = (marker or "").strip()
    if not text or "extra" in text:
        return True
    for or_part in re.split(r"\bor\b", text):
        atoms = [a.strip().strip("()").strip() for a in re.split(r"\band\b", or_part)]
        atoms = [a for a in atoms if a]
        if atoms and all(_marker_atom_ok(a) for a in atoms):
            return True
    return False


_REQUIREMENT_RE = re.compile(
    r"^([A-Za-z0-9_.\-]+)\s*(\[[^\]]*\])?\s*(==|~=|>=)?\s*([^\s;#]+)\s*(?:;(.*))?")


def parse_requirements(path: Path) -> dict:
    """解析 requirements.lock.txt → {名: 版本}（按当前平台过滤 marker，见 marker_allows）。"""
    pins = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return pins
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        m = _REQUIREMENT_RE.match(line)
        if m and marker_allows(m.group(5) or ""):
            pins[m.group(1).lower().replace("_", "-")] = m.group(4)
    return pins


def uv_lock_pins(path: Path) -> dict:
    """解析 uv.lock → {名: 版本}（跳过本地/可编辑来源，如项目自身）。"""
    if tomllib is None or not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log(f"警告: 解析 uv.lock 失败: {e}")
        return {}
    pins = {}
    for pkg in data.get("package", []) or []:
        name = str(pkg.get("name") or "")
        version = str(pkg.get("version") or "")
        if not name or not version:
            continue
        # uv.lock 里**每个**包都带 source（正规的 registry 来源也带），所以不能
        # 见到 source 就跳过；只排除非 PyPI 来源：项目自身（editable/virtual）、
        # 本地路径（directory/path）、git 依赖 —— 它们不是 pip 能按名字装到的发行版。
        source = pkg.get("source")
        if isinstance(source, dict) and not (set(source.keys()) & {"registry"}):
            continue
        pins[name.lower().replace("_", "-")] = version
    return pins


def pyproject_direct_deps(path: Path) -> set:
    """解析 pyproject.toml 的 [project].dependencies → 直接依赖名集合。

    用途：全新出现的包（打包时没有、现在也没装）无法从"旧锁定清单"判断它是
    Linux 需要还是 Windows 专有；只要它是上游的**直接**依赖，就认为需要装。
    """
    if tomllib is None or not path.exists():
        return set()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return set()
    deps = (data.get("project") or {}).get("dependencies") or []
    names = set()
    for dep in deps:
        text = str(dep)
        m = re.match(r"^([A-Za-z0-9_.\-]+)", text)
        if not m:
            continue
        # 平台专属的直接依赖同样要过滤（如 `pywin32==312 ; sys_platform == 'win32'`），
        # 否则它会被当成"本机也需要"而拉进安装列表。
        if not marker_allows(text.split(";", 1)[1] if ";" in text else ""):
            continue
        names.add(m.group(1).lower().replace("_", "-"))
    return names


def packaged_pins(cfg: Config) -> dict:
    """随包分发的锁定清单（构建期由 uv.lock 导出，代表本机平台真正需要的依赖）。"""
    return parse_requirements(cfg.mp_src / "requirements.lock.txt")


def plan_dependencies(cfg: Config, new_root: Path, base: dict) -> tuple:
    """返回 (待安装 pin 列表, 缺失包名列表)。

    判断口径：
      * 打包时导出的 requirements.lock.txt 是"本机平台真正需要"的依赖全集，
        用它当作候选范围，天然排除 pywin32 / pyobjc 之类其他平台的包；
      * 已安装的包即使不在旧清单里也要纳入（版本可能变化）；
      * 全新出现的包，只有同时是上游直接依赖时才纳入。
    """
    new_pins = uv_lock_pins(new_root / "uv.lock")
    if not new_pins:
        return [], []
    direct = pyproject_direct_deps(new_root / "pyproject.toml")
    installed = installed_versions()

    to_install, missing = [], []
    for name, version in sorted(new_pins.items()):
        known = name in base or name in installed or name in direct
        if not known:
            continue
        cur = installed.get(name)
        if cur is None:
            missing.append(name)
        elif _norm_version(cur) == _norm_version(version):
            continue
        to_install.append(f"{name}=={version}")
    return to_install, missing


def refresh_lock_file(cfg: Config, new_root: Path, base: dict) -> int:
    """按新 uv.lock 重写随包分发的 requirements.lock.txt，返回写入条数。

    该文件不在上游 zip 里，替换源码后仍然存在；保持它与当前版本一致，
    既服务于下次更新的依赖比对，也服务于"在线补装依赖"这条兜底路径。
    """
    new_pins = uv_lock_pins(new_root / "uv.lock")
    if not new_pins:
        return 0
    direct = pyproject_direct_deps(new_root / "pyproject.toml")
    installed = installed_versions()
    lines = ["# 由自更新器按上游 uv.lock 生成（供在线补装依赖与下次更新比对使用）"]
    for name, version in sorted(new_pins.items()):
        if name in base or name in installed or name in direct:
            lines.append(f"{name}=={version}")
    if len(lines) == 1:
        return 0
    try:
        (cfg.mp_src / "requirements.lock.txt").write_text("\n".join(lines) + "\n",
                                                          encoding="utf-8")
    except OSError as e:
        log(f"警告: 刷新 requirements.lock.txt 失败: {e}")
        return 0
    return len(lines) - 1


# pip 找不到某个**具体版本**时的报错（两种措辞：新版 pip 报 No matching distribution，
# 旧版/某些镜像报 Could not find a version that satisfies）。
_PIP_NOT_FOUND_RE = re.compile(
    r"(?:No matching distribution found for|Could not find a version that satisfies "
    r"the requirement)\s+([A-Za-z0-9_.\-]+)==([^\s;,)]+)")


def _pin_parts(pin: str) -> tuple:
    """`name==version` → (规范化名, 版本)。"""
    name, _, ver = pin.partition("==")
    return name.lower().replace("_", "-"), ver


def install_dependencies(cfg: Config, pins: list) -> bool:
    """pip 补装缺失/变更的依赖。

    --no-deps：uv.lock 里已经包含完整传递闭包，再让 pip 解析一次既没必要也有害
    （构建期的踩坑：uv 重新解析会把 pyproject 里被 exclude 的 crcmod 又拉回来）。
    先尝试 --only-binary=:all:：NAS 上通常没有编译器，装纯 wheel 最快也最稳；
    若某个包只有 sdist，再退一轮允许本地构建（此时编出来的是 NAS 自己的
    glibc，不存在跨机不兼容问题）。

    容错（真实故障）：上游 uv.lock 可能**先于 PyPI 发布**引用某个版本（实测
    moviepilot-rust==0.3.6，各镜像最高只有 0.3.5）。此时那个包永远装不上，
    旧实现直接判"依赖同步失败"并回滚 —— 一次发布顺序问题就让"重启即升级"
    永久失效。现在改为：只有当**所有镜像、两种模式全都试过**之后，才把
    「源上确实没有这个版本」且「本机已装同名包」的包降级为警告并跳过；
    本机没装的包（= 缺失依赖）仍然整体失败，绝不放过。
    """
    if not pins:
        return True
    installed = installed_versions()
    skipped = {}                     # {规范化名: 源上找不到的目标版本}
    for _round in (0, 1):
        not_found = set()            # 本轮所有镜像报过"没有该版本"的 (名, 版本)
        for only_binary in (True, False):
            for mirror in PIP_MIRRORS:
                pending = [p for p in pins if _pin_parts(p)[0] not in skipped]
                if not pending:
                    log("==> 依赖同步完成")
                    return True
                cmd = [cfg.python, "-m", "pip", "install",
                       "--no-deps", "--no-cache-dir", "--disable-pip-version-check",
                       "-i", mirror, "--trusted-host", _mirror_host(mirror),
                       "--timeout", "30", "--retries", "2"]
                if only_binary:
                    cmd.append("--only-binary=:all:")
                cmd += pending
                log(f"==> 同步依赖（{'仅 wheel' if only_binary else '允许源码构建'}，"
                    f"{mirror}）：{len(pending)} 个包")
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
                except subprocess.TimeoutExpired:
                    log("    依赖安装超时，换下一个镜像")
                    continue
                if r.returncode == 0:
                    log("==> 依赖同步完成")
                    return True
                err = (r.stderr or "") + (r.stdout or "")
                tail = err.strip().splitlines()[-3:]
                log("    失败：" + " | ".join(tail))
                not_found.update(_PIP_NOT_FOUND_RE.findall(err))
        # 整轮（全部镜像 × 两种模式）都失败：只对"源上没这个版本 + 本机已装"降级跳过，
        # 并在日志里留痕，便于运行异常时定位到"某个包其实没升上去"。
        added = False
        for name, ver in sorted(not_found):
            key = name.lower().replace("_", "-")
            have = installed.get(key)
            if key in skipped or not have:
                continue
            skipped[key] = ver
            log(f"    警告：{key}=={ver} 在所有镜像上都不可得（上游锁文件早于 PyPI 发布？），"
                f"保留已装版本 {have} 继续更新；若运行异常可用 cmd/main rollback 回退")
            added = True
        if not added:
            return False
    return False


# ---------------------------------------------------------------------------
# 目录替换 / 备份 / 回滚
# ---------------------------------------------------------------------------
def ensure_writable(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".mp_update_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        raise UpdateError(f"目录不可写，无法就地更新: {path}（{e}）") from e


def extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """解压并返回内部唯一顶层目录。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest_dir)
    entries = [p for p in dest_dir.iterdir() if p.name not in ("__MACOSX",)]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    # 极少数情况下 zip 没有顶层目录，直接用解压目录
    return dest_dir


def _extract_zips(dest_dir: Path) -> Path:
    """解压 dest_dir 下所有分卷（0000 起依次追加），返回内部唯一顶层目录。

    流式下载把包切成若干"分卷"边收边写，每个分卷都是一个独立的 zip 成员流
    （见 fetch_zip）。这里把它们按顺序追加成一个完整包再解压 —— 追加是整段
    `copyfileobj`，不经过 CPU 解析，所以比"先落地整个包再解压"只多一次顺序
    拷贝，而省掉的是一次完整的"写盘 → 读盘"。解压用 extractall 而不是
    流式 unzip：MoviePilot 的归档里同时有普通文件与小文件，逐条解压的
    Python 开销反而更大，这里只求把网络与磁盘那一段压到最短。
    """
    parts = sorted(dest_dir.glob("package.zip.*"))
    if not parts:
        raise UpdateError("下载结果为空")
    joined = dest_dir / "package.zip"
    with open(joined, "wb") as out:
        for part in parts:
            with open(part, "rb") as fp:
                shutil.copyfileobj(fp, out, 1024 * 1024)
    if joined.stat().st_size == 0:
        raise UpdateError("下载结果为空")
    try:
        with zipfile.ZipFile(joined) as zf:
            zf.extractall(dest_dir)
    except zipfile.BadZipFile as e:
        raise UpdateError(f"下载的压缩包损坏: {e}") from e
    for part in parts:
        try:
            part.unlink()
        except OSError:
            pass
    try:
        joined.unlink()
    except OSError:
        pass
    entries = [p for p in dest_dir.iterdir() if p.name not in ("__MACOSX",)]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest_dir


def fetch_zip(url: str, dest_dir: Path, proxies: tuple, timeout: int = 60) -> Path:
    """下载 zip 并直接解压到 dest_dir，返回内部顶层目录。

    与 `download_file + extract_zip` 的区别只有一处，但很关键：**边收边写**。
    整包不落"一个完整文件"，而是按固定体积切成若干分卷，每个分卷收满就封口、
    下一个分卷继续 —— 这样：
      * 磁盘上始终只有"已收到的部分"，不会出现"先写 9MB 再读 9MB"的往返；
      * 分卷本身就是逐字节可拼接的，解压前一次顺序 copy 即还原完整包；
      * 下载中途失败时，破损内容留在 dest_dir（每次尝试前整目录重建），
        不会有半截包被下一次运行当成"已下载"。
    校验（zip 头能否正常打开、内部结构、version.py 是否与 tag 一致）全部沿用
    原路径，所以这里只是把 I/O 顺序换掉，不改变任何正确性判据。

    分段并发的取舍：分段要按偏移定位写入，天然与"顺序分卷"冲突，所以它只在
    **本条通道单独重试**时使用 —— 顺序下载失败后，对当时成功探到 Range 的
    那条通道再做一次并行下载（`_parallel_download` 直接落 package.zip，再交给
    `_extract_zips`）。实测同一份 9.5MB 包，单连接 0.4MB/s 的镜像 4 路并发
    13.7s 完成，而单连接要 23s 以上且经常读超时。

    例外：顺序下载是被 `SlowChannel` 判死的（速率低于 RATE_FLOOR）时**不再**
    走分段。分段解决的是"单连接被限速"，而整条通道只有几十 KB/s 时多点并发也
    快不了（镜像按连接数做总量限流），多花的只是握手与拼接开销。这时候直接换
    下一条通道才是有意义的动作。
    """
    for u, t, label in _candidate_urls(url, proxies, timeout):
        shutil.rmtree(dest_dir, ignore_errors=True)
        dest_dir.mkdir(parents=True, exist_ok=True)
        total, mode = _probe_range(u, t)
        slow = False
        try:
            t0 = time.monotonic()
            got = _stream_zip(u, dest_dir, _read_timeout(t), label)
            if got == 0:
                raise UpdateError("下载结果为空")
            spent = time.monotonic() - t0
            rate = got / spent / 1048576 if spent > 0 else 0
            log(f"  下载完成 {got / 1048576:.1f} MB（{label}，{spent:.1f}s，"
                f"{rate:.2f} MB/s）")
            return _extract_zips(dest_dir)
        except SlowChannel as e:
            slow = True
            log(f"  通道过慢 [{label}] {u}: {e}")
        except Exception as e:  # noqa: BLE001
            log(f"  下载失败 [{label}] {u}: {e}")
        # 顺序下载没成：若这条通道支持 Range，再给它一次机会 —— 但改成
        # 多路分段并发。分段能绕开"单连接被镜像限速"，而换通道解决不了这种
        # 限速（每个镜像的单连接速率互不相干，且都在 0.1~2MB/s 之间）。
        # 被判"过慢"的通道除外（见 docstring 末尾）。
        if not slow and mode == "range" and SEGMENT_MIN_SIZE <= total < SEGMENT_MAX_SIZE:
            shutil.rmtree(dest_dir, ignore_errors=True)
            dest_dir.mkdir(parents=True, exist_ok=True)
            try:
                if _parallel_download(u, dest_dir / "package.zip", total,
                                      label + "·分段", timeout):
                    return _extract_zips(dest_dir)
            except Exception as e:  # noqa: BLE001
                log(f"  分段下载失败 [{label}] {u}: {e}")
        shutil.rmtree(dest_dir, ignore_errors=True)
    raise UpdateError(f"下载失败: {url}")


def _retry_zip(url: str, dest_dir: Path, proxies: tuple, what: str) -> Path:
    """下载+解压一个 zip，全部通道都失手时再整体重来，最多 DOWNLOAD_ROUNDS 轮。

    为什么要"整体重来"而不是"重试某一条通道"：`fetch_zip` 内部已经按
    直连 → 各加速前缀的顺序逐条降级了，能失败只剩一种情况 —— **这一轮里所有
    通道都卡住了**。而实测镜像的抖动是分钟级的：同一份 9.5MB 包连测三次，
    耗时 10.3s / 23.3s / 三条通道全失败。一次失败就写进状态文件、要等下一次
    重启才重试，等于把一个几分钟就自愈的抖动升级成"这次重启不升级"。

    这里只重试**下载 + 解压**这一段（替换发生在之后的步骤 4），所以重试不会
    碰到任何已经生效的代码，最坏结果也只是多花几分钟在网络等待上。
    """
    last = None
    for i in range(DOWNLOAD_ROUNDS):
        if i:
            log(f"  {what}所有通道均失手，{DOWNLOAD_RETRY_WAIT * i}s 后整轮重试"
                f"（第 {i + 1}/{DOWNLOAD_ROUNDS} 轮）: {last}")
            time.sleep(DOWNLOAD_RETRY_WAIT * i)
        shutil.rmtree(dest_dir, ignore_errors=True)
        try:
            return fetch_zip(url, dest_dir, proxies)
        except Exception as e:  # noqa: BLE001 - 整轮重试，最后一轮抛出
            last = e
    raise UpdateError(f"{what}下载失败（{DOWNLOAD_ROUNDS} 轮均未成功）: {last}")


def _stream_zip(u: str, dest_dir: Path, read_timeout: int, label: str) -> int:
    """把 u 的正文顺序写成 package.zip.0000/0001/... 分卷，返回总字节数。

    分卷（而不是一个大文件）的理由见 fetch_zip：解压前一次顺序 copy 即可拼回
    完整包，而磁盘上一旦中断也不会留下"看着像完整包"的东西。
    正文读取走 `_guarded_copy`：卡住 15s（STALL_TIMEOUT，靠 socket 超时）或
    **一直很慢**（RATE_FLOOR）都会判死这条通道，换下一条 —— 后者正是"直连能连
    但只有几 KB/s"的唯一解法。
    """
    got = 0
    idx = 0
    slot = dest_dir / "package.zip.0000"
    req = urllib.request.Request(u, headers={"User-Agent": UA})
    resp = urllib.request.urlopen(req, timeout=read_timeout)
    f = None
    try:
        f = open(slot, "wb")

        def sink(chunk):
            nonlocal f, idx, slot
            f.write(chunk)
            if f.tell() >= 8 * 1024 * 1024:
                f.close()
                idx += 1
                slot = dest_dir / f"package.zip.{idx:04d}"
                f = open(slot, "wb")

        try:
            got = _guarded_copy(resp, sink, label)
        finally:
            f.close()
    except BaseException:
        if f is not None and not f.closed:
            f.close()
        raise
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
    return got


def fix_permissions(root: Path) -> None:
    """统一权限：目录 755、文件 644、脚本 755。

    zipfile 解压出来的文件权限取决于压缩包里的外部属性，可能是 600（属主
    root）那样"应用用户读不了"的权限；后端以专用用户运行，读不到源码会直接
    起不来。这里显式统一，避免依赖压缩包的属性。
    """
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        try:
            os.chmod(dirpath, 0o755)
        except OSError:
            pass
        for name in filenames:
            p = Path(dirpath) / name
            mode = 0o755 if p.suffix in (".sh", ".py", ".bin") or name in ("moviepilot",) else 0o644
            try:
                os.chmod(p, mode)
            except OSError:
                pass


def stage_replace(src_root: Path, dst_root: Path, backup_root: Path) -> list:
    """把 src_root 里的同步目标搬到 dst_root，旧内容先 rename 进 backup_root。

    返回 [(dst, backup)] 供回滚使用。备份用 rename（同一文件系统，瞬时完成），
    不像复制那样既慢又额外占空间。
    """
    moves = []
    for name in tuple(SYNC_DIRS) + tuple(SYNC_FILES):
        src = src_root / name
        if not src.exists():
            continue
        dst = dst_root / name
        if dst.exists() or dst.is_symlink():
            backup = backup_root / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            dst.rename(backup)
            moves.append((dst, backup))
        if src.is_dir():
            shutil.move(str(src), str(dst))
        else:
            shutil.copy2(str(src), str(dst))
        log(f"    替换 {name}")
    return moves


def _existing_resource_dirs(root: Path) -> list:
    """返回 root 下所有存在的候选站点资源目录（新 → 旧）。"""
    app_dir = Path(root) / "app"
    found = []
    for parts in RESOURCE_SUBDIRS:
        candidate = app_dir
        for part in parts:
            candidate = candidate / part
        if candidate.is_dir():
            found.append(candidate)
    return found


def resolve_resource_dir(root: Path, create: bool = False) -> Path:
    """定位 root 下应当存放站点资源产物的目录。

    优先取源码里真实存在的最"新"目录；一个都找不到时按当前约定
    （app/application/site）返回，create=True 时顺带建出来。
    """
    found = _existing_resource_dirs(root)
    if found:
        return found[0]
    target = Path(root) / "app"
    for part in RESOURCE_SUBDIRS[0]:
        target = target / part
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def restore_helper_resources(backup_root: Path, dst_root: Path) -> int:
    """回填资源仓库产物。

    上游 zip 里没有 MoviePilot-Resources 的 sites 二进制（它们在独立仓库），
    而打包时我们已把它们放进后端源码的站点资源目录。整体替换 app/ 后必须
    把这些文件搬回**新版代码认的那个目录**，否则后端在 import 阶段就崩
    （老版本是 "No module named 'app.helper.sites'"，3.0.3 起变成
    "No module named 'app.application.site.sites'"）。

    源目录要在备份树里按新旧顺序全找一遍：老版本把资源放在 app/helper，
    新版代码却要 app/application/site，只认"与新版同名的目录"会一个都
    找不到，于是更新完就起不来。

    两个刻意的取舍：
      * 只回填满足 RESOURCE_FLAG 的那份索引（user.sites.<flag>.bin）。备份里
        可能同时躺着 user.sites.bin / v2 / v3，把旧版一起搬过去没有意义，
        它们永远不会被扩展读取。
      * 目标已存在同名文件时默认不覆盖（保留新版自带的资源），但**索引例外**：
        索引是纯数据，其格式与 sites 扩展存在版本约定。若新代码自带了更新的
        扩展而目标目录里仍是上一代的索引，就必须用备份里的当前版覆盖，否则
        更新后站点列表为空（站点认证页 No data available）而文件却"都在"。
    """
    src_dirs = _existing_resource_dirs(backup_root)
    if not src_dirs:
        return 0
    dst_dir = resolve_resource_dir(dst_root, create=True)
    current_index = f"user.sites.{RESOURCE_FLAG}.bin"
    restored = 0
    for src_dir in src_dirs:
        for f in sorted(src_dir.iterdir()):
            if not f.is_file():
                continue
            is_index = f.name.startswith("user.sites.") and f.suffix == ".bin"
            if is_index and f.name != current_index:
                continue  # 旧版索引不回填
            keep = f.name in HELPER_KEEP_EXACT or f.name.startswith(HELPER_KEEP_PREFIX)
            if not keep:
                continue
            dst = dst_dir / f.name
            if dst.exists() and not is_index:
                continue
            shutil.copy2(str(f), str(dst))
            restored += 1
    if restored:
        log(f"    回填 {restored} 个资源包文件到 "
            f"{dst_dir.relative_to(dst_root) if str(dst_dir).startswith(str(dst_root)) else dst_dir}")
    return restored


def verify_site_resources(mp_src: Path) -> None:
    """校验当前代码的站点资源目录里有本机能用的 sites 扩展。

    这条检查是拿"更新器自己用的解释器"当判据的：cmd/main 用 $APP_PYTHON
    跑本脚本，也就是后端真正用的那个解释器，所以这里的 ABI 标签与后端
    运行期完全一致。缺失就直接判更新失败，宁可回滚也不留一个起不来的版本。
    """
    res_dir = resolve_resource_dir(mp_src)
    if not res_dir.is_dir():
        raise UpdateError(f"站点资源目录不存在: {res_dir}")
    # 索引必须**恰好**是当前约定的那一版。上游资源仓库同时分发
    # user.sites.bin / user.sites.v2.bin / user.sites.v3.bin，扩展只认与自己匹配的
    # 那一份；只判断 "user.sites.*.bin" 会放过"只有旧版索引"的情况，于是更新闸门
    # 放行、留下一个站点列表为空的版本（站点认证页 No data available）。
    wanted_index = f"user.sites.{RESOURCE_FLAG}.bin"
    if not (res_dir / wanted_index).is_file():
        present = sorted(p.name for p in res_dir.iterdir()
                         if p.is_file() and p.name.startswith("user.sites.")
                         and p.suffix == ".bin")
        raise UpdateError(
            f"站点资源目录缺少 {wanted_index}"
            + (f"（现有旧版索引: {', '.join(present)}）" if present else "")
            + f": {res_dir}")
    # 扩展名必须与 needed_resource_files() 用**同一套**推导。两处各写一遍
    # 会静默漂移：needed_resource_files 走 resource_python_tag()（自由线程
    # 构建会带 `t`，如 cpython-314t），而这里曾经硬编码 `ver = f"{major}{minor}"`
    # —— 在 cp314t 解释器上就变成"下载 314t、校验要 314"，装完必报缺扩展并
    # 白白回滚。统一从 wanted_resource_native_names() 取，这类漂移整体消失。
    wanted = wanted_resource_native_names()
    if not any((res_dir / name).is_file() for name in wanted):
        raise UpdateError(
            f"站点资源目录缺少本机可用的 sites 扩展（需要 {' / '.join(wanted)}）: {res_dir}")


# ---------------------------------------------------------------------------
# 站点资源同步（认证扩展 + 站点索引，与主程序互为独立发布通道）
# ---------------------------------------------------------------------------
# 站点资源不在主程序仓库里：认证扩展（sites.cpython-*.so / sites.cp*.pyd）与站点
# 索引（user.sites.v3.bin）由 jxxghp/MoviePilot-Resources 单独发布，版本号与
# APP_VERSION 毫无关系。上游自己有一条资源更新链路，但在本打包里走不通：
# 下载完的 apply_prepared_update() 要求 Docker 环境，内建重启要求进程由 CLI 启动，
# 而 supervisor.py 是直接跑 app/main.py 的（两条都不满足），于是"重启即更新"
# 只剩主程序这一半。这里补上资源这一半。
#
# 四条硬约束，每条背后都有事故：
#   * 索引与扩展必须**成对**替换。索引是 Fernet 密文，其格式与解密口径由扩展约定，
#     旧索引配新扩展会解出空站点列表 —— 表现是"站点认证"页 No data available，
#     而文件看起来一个都不少。
#   * 只装与当前解释器 ABI 匹配的扩展（cpython-314 / cpython-314t / cp314-win_amd64），
#     ABI 不符是 ImportError，后端直接起不来。
#   * 只认 RESOURCE_FLAG 这一代（v3）：上游同时分发 v2/v3，装错一代同样解不开。
#   * 失败必须整批回滚，并且**绝不阻塞启动**：资源旧一点只是站点少，起不来是全站不可用。
def resource_platform() -> str:
    """返回资源清单 platform 字段用的平台名（与上游 SystemUtils.platform() 同口径）。"""
    if os.name == "nt":
        return "Windows"
    if sys.platform == "darwin":
        return "MacOS"
    if resource_machine_tag() == "aarch64":
        return "Arm64"
    return "Linux"


def resource_machine_tag() -> str:
    """把 platform.machine() 归一成资源文件名里的架构标签。"""
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "aarch64"
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    return machine


def resource_python_tag() -> str:
    """当前解释器的 CPython ABI 标签（如 cp314 / cp314t）。

    自由线程（free-threaded）构建的资源名带 `t`，普通构建不带，两者 ABI 不兼容。
    判据取自 sysconfig 而不是猜：本脚本由 $APP_PYTHON 启动，也就是后端真正用的
    那个解释器，所以这里的标签与后端运行期完全一致。
    """
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        tag += "t"
    return tag


def wanted_resource_native_names() -> list:
    """本机可用的 sites 原生扩展文件名（**唯一定义处**）。

    "要下载哪个文件"（needed_resource_files）与"校验存在哪个文件"
    （verify_site_resources）必须用同一份推导，否则两者会静默漂移：曾出现
    needed_resource_files 走 resource_python_tag()（自由线程带 `t`）而校验侧
    硬编码不带 `t`，在 cp314t 解释器上"装完即报缺扩展"并白白回滚。
    """
    tag = resource_python_tag()
    ver = tag.replace("cp", "")
    if os.name == "nt":
        return [f"sites.cp{ver}-win_amd64.pyd"]
    if sys.platform == "darwin":
        return [f"sites.cpython-{ver}-darwin.so"]
    return [f"sites.cpython-{ver}-{resource_machine_tag()}-linux-gnu.so"]


def needed_resource_files() -> list:
    """本机需要的资源文件名（与上游 ResourceHelper._get_needed_files 同口径）。

    返回 [索引, 认证扩展]，顺序有意义：上游用 files[0] 取索引版本、files[-1] 取认证
    版本，保持一致可以让日志与上游逐字对照。
    """
    index = f"user.sites.{RESOURCE_FLAG}.bin"
    return [index] + wanted_resource_native_names()


# 版本探测脚本：把两个版本号塞在一行带哨兵前缀的 JSON 里，避免被扩展在 import
# 期打出的任何日志污染。用哨兵行而不是"取最后一行"，是因为 sites 扩展加载时
# 可能输出告警。
_RESOURCE_PROBE = (
    "import json\n"
    # MoviePilot V3 的 SitesHelper() 会经 SiteOper.list_active 走 app.db.uow 的
    # 同步事务执行器；独立子进程没有后端 lifespan，不登记就抛
    # RuntimeError("同步事务执行器尚未配置")，探针永远退回状态文件。
    # 这里用与 mp_init_superuser.py 相同的组合根三件套登记执行器（引擎惰性创建，
    # 不会在建表/迁移时碰库；只读查询由 SitesHelper 自己发出）。
    # 包 try/except：老版本 MoviePilot 没有 app.db.uow，或离线冒烟桩没有这些模块时，
    # 直接退回旧行为，不能让兼容兜底本身把探针打死。
    "try:\n"
    "    from app.db.session import SessionFactory, async_session_scope\n"
    "    from app.db.uow import configure_transaction_runners\n"
    "    from app.db.adapters.transaction import TransactionalWriteRunner\n"
    "    _runner = TransactionalWriteRunner("
    "sync_session=SessionFactory, async_session=async_session_scope)\n"
    "    configure_transaction_runners(sync=_runner.sync, async_=_runner.async_)\n"
    "except Exception:\n"
    "    pass\n"
    "from app.application.site.sites import SitesHelper\n"
    # 只构造一次：sites 扩展里有 SiteSingleton（进程级单例）机制，
    # `[str(SitesHelper().a), str(SitesHelper().b)]` 这种写法会在一个表达式里
    # 构造两次，第二次可能因单例/非幂等初始化而抛错 —— 而 mp_resources 的
    # 纯 import 检查不会有这个问题，于是表现为"能 import 但探针 rc=1"。
    # 真机（fnOS arm64）上正是这个形态，所以这里刻意只实例化一次。
    "_h = SitesHelper()\n"
    "print('__MP_RESOURCE_VERSIONS__' + json.dumps("
    "[str(_h.auth_version), str(_h.indexer_version)]))\n"
)
_RESOURCE_PROBE_MARK = "__MP_RESOURCE_VERSIONS__"
# 探测判定结果。"probe" 为 None 表示**探测本身没能得出结论**（解释器跑不起来、
# 子进程异常退出、没有哨兵行、stderr 被 locale 解不开……）。这与"扩展真的坏了"
# 是两件事，调用方必须分开处理 —— 历史上两者被混为一谈，于是探针跑不起来的机器
# 上资源更新永远失败，还报出一个从未验证过的原因（认证扩展不可导入）。
ProbeResult = collections.namedtuple("ProbeResult", "versions output reason")


def probe_local_resource_versions(cfg: Config):
    """用后端解释器读出本机**实际加载**的资源版本。

    返回 ProbeResult(versions, output, reason)：
      versions  ("auth", "indexer")  探测成功
                None                 探测没能得出结论（看 reason / output）

    为什么不直接信状态文件：fpk 重装会把 app/ 换回打包时的资源，而
    CONFIG_DIR/mp_update.json 是持久化的。只信状态文件的话，重装后状态里那个
    "更高的版本号"会让检查永远判定"已最新"，站点资源再也升不上去。
    探测失败才退回状态文件，再退回 "0" —— "0" 必然小于清单里的任何版本，
    最坏情况只是多下一次，不会漏更新。

    探测机制与 mp_resources.native_loadable 一致：真实解释器 + cwd=MP_SRC +
    PYTHONPATH=MP_SRC。sites 扩展在 import 期就要读 app.runtime 的配置，缺了
    这些路径必然失败，用桩模块是测不出来的。

    ⚠️ 子进程的输出（含 traceback）**必须**带回给调用方：探测失败时那几行
    stderr 是唯一能指出"到底哪一步失败"的证据。早期实现只记 rc 就把它丢了，
    导致六种完全不同的失败形态（模块缺失 / import 抛错 / 构造函数抛错 /
    属性抛错 / 属性不存在 / sys.exit(1)）在日志里长得一模一样，只能靠猜。
    """
    if not cfg.python:
        return ProbeResult(None, "", "未配置 APP_PYTHON")
    env = dict(os.environ)
    # PYTHONPATH / CONFIG_DIR 一律硬赋值：探测子进程必须与后端看到同一套路径。
    # 用 setdefault 的话，更新器自己环境里那个"已经存在的"值会赢，而它未必是
    # 后端真正用的那个（两者都从 app.env 推导，但推导路径不同）。
    env["PYTHONPATH"] = str(cfg.mp_src)
    env["MP_SRC"] = str(cfg.mp_src)
    if cfg.config_dir:
        env["CONFIG_DIR"] = str(cfg.config_dir)
    # DB_TYPE 可能只写在 app.env 而没进环境变量（cmd/main 不 export app.env），
    # 不补进子进程的话探针进程会按默认 DB 类型连到别的库。
    db_type = cfg.get("DB_TYPE", "")
    if db_type:
        env["DB_TYPE"] = db_type
    try:
        proc = subprocess.run([cfg.python, "-c", _RESOURCE_PROBE],
                              cwd=str(cfg.mp_src), env=env, timeout=60,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace")
    except Exception as e:  # noqa: BLE001 - 探测失败不是错误，只是没有权威版本
        reason = f"探测进程未能运行: {e}"
        log(f"    站点资源版本探测失败: {e}")
        return ProbeResult(None, "", reason)
    out = proc.stdout or ""
    for line in out.splitlines():
        if not line.startswith(_RESOURCE_PROBE_MARK):
            continue
        try:
            auth, indexer = json.loads(line[len(_RESOURCE_PROBE_MARK):])
        except (ValueError, TypeError):
            continue
        return ProbeResult((str(auth or "0"), str(indexer or "0")), out, "")
    reason = f"探测无结果（rc={proc.returncode}）"
    log(f"    站点资源版本探测无结果（rc={proc.returncode}），改用状态文件")
    # 把子进程输出打出来 —— 这正是过去被丢掉的那段。
    for line in out.strip().splitlines()[-PROBE_OUTPUT_LINES:]:
        log(f"      | {line}")
    if not out.strip():
        log("      | （子进程没有任何输出）")
    return ProbeResult(None, out, reason)


def resource_update_info(cfg: Config, local_versions: dict) -> dict:
    """读取上游资源清单，返回本机所需文件的版本信息（含是否需更新）。

    校验口径与上游 ResourceHelper.get_update_info 完全一致：清单必须覆盖本机所需
    文件、类型已知、平台匹配、target 指向约定目录、版本号非空。宁可整批拒绝，
    也不做"部分匹配"式的半装 —— 索引与扩展必须成对。

    返回 {"package_version", "files", "changed", "latest", "up_to_date"}。
    """
    url = RESOURCES_MANIFEST.format(repo=RESOURCES_REPO, branch=RESOURCES_BRANCH,
                                    flag=RESOURCE_FLAG)
    _, text = fetch_text(url, cfg.proxies, timeout=DISCOVERY_TIMEOUT)
    if not text:
        raise UpdateError("无法连接资源包仓库")
    try:
        info = json.loads(text)
    except ValueError as e:
        raise UpdateError("资源包仓库数据解析失败") from e
    if not isinstance(info, dict):
        raise UpdateError("资源包仓库数据格式异常")
    resources = info.get("resources") or {}
    platform_name = resource_platform()
    needed = needed_resource_files()
    selected = {}
    changed = set()
    for name in needed:
        item = resources.get(name)
        if not isinstance(item, dict):
            raise UpdateError(f"资源包清单缺少当前平台文件：{name}")
        kind = item.get("type")
        kind = "indexer" if kind == "sites" else kind
        if kind not in ("auth", "indexer"):
            raise UpdateError(f"资源包清单包含未知资源类型：{name}")
        declared = item.get("platform")
        if declared and declared != platform_name:
            raise UpdateError(f"资源包平台不匹配：{name}")
        if Path(str(item.get("target") or "")) != RESOURCE_TARGET:
            raise UpdateError(f"资源包目标目录不安全：{name}")
        version = str(item.get("version") or "").strip()
        if not version:
            raise UpdateError(f"资源包清单缺少版本号：{name}")
        if version_key(version) > version_key(str(local_versions.get(kind) or "0")):
            changed.add(kind)
        selected[name] = {"name": name, "type": kind, "version": version}
    files = [selected[name] for name in needed]
    latest = {item["type"]: item["version"] for item in files}
    if not changed:
        log(f"    站点资源已最新（认证 {latest.get('auth')} / 索引 {latest.get('indexer')}）")
    return {
        "package_version": str(info.get("version") or ""),
        "files": files,
        "changed": sorted(changed),
        "latest": latest,
        "up_to_date": not changed,
    }


def install_resource_files(cfg: Config, files: list, work: Path,
                           backup_dir: Path, moves: list) -> None:
    """下载并安装站点资源；回滚信息**追加**进调用方的 moves。

    下载先落到暂存目录，全部成功后才动运行目录：只要有一个文件拿不到就整体放弃，
    不会出现"扩展换了、索引没换"的中间态（那正是解不开索引的形态）。

    moves 由调用方传入而不是返回：安装是逐个文件进行的，第二个文件复制失败时第一个
    已经替换完毕，若等函数返回才拿到回滚清单，这次替换就漏在回滚之外了。
    边装边登记，才能保证任何中途失败都回滚得干净。
    """
    res_dir = resolve_resource_dir(cfg.mp_src, create=True)
    staged = work / "resources"
    staged.mkdir(parents=True, exist_ok=True)
    for item in files:
        name = item["name"]
        log(f"==> 下载站点资源 {name}（{item['version']}）")
        url = RESOURCES_RAW.format(repo=RESOURCES_REPO, branch=RESOURCES_BRANCH,
                                   flag=RESOURCE_FLAG, name=name)
        if not download_file(url, staged / name, cfg.proxies):
            raise UpdateError(f"站点资源下载失败：{name}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    for item in files:
        name = item["name"]
        dst = res_dir / name
        saved = None
        if dst.exists():
            saved = backup_dir / name
            dst.replace(saved)
        moves.append((dst, saved))
        shutil.copy2(str(staged / name), str(dst))
        log(f"    安装 {name}")


def rollback_resources(moves: list) -> None:
    """还原 install_resource_files 的改动：旧文件搬回，新装的删掉。"""
    for dst, saved in moves:
        try:
            if saved is not None and saved.exists():
                if dst.exists():
                    dst.unlink()
                shutil.move(str(saved), str(dst))
            elif dst.exists():
                dst.unlink()
        except OSError as e:
            log(f"    回滚失败 {dst}: {e}")


def resource_versions_now(cfg: Config, state: dict) -> dict:
    """当前站点资源版本：优先真实探测，其次状态文件记录。"""
    result = probe_local_resource_versions(cfg)
    if result.versions:
        log(f"    本机站点资源版本：认证 {result.versions[0]} / 索引 {result.versions[1]}")
        return {"auth": result.versions[0], "indexer": result.versions[1]}
    recorded = dict(state.get("resource_versions") or {})
    log(f"    使用状态文件记录的站点资源版本：{recorded or '未知'}")
    return recorded


def do_resources(cfg: Config, args) -> int:
    """同步站点资源（认证扩展 + 站点索引）。"""
    force = bool(getattr(args, "force", False))
    if not cfg.get_bool("MP_AUTO_UPDATE_RESOURCE", True) and not force:
        log("站点资源同步已关闭（MP_AUTO_UPDATE_RESOURCE=0）")
        return EXIT_OK
    state = load_state(cfg)
    interval = max(cfg.get_int("MP_UPDATE_INTERVAL", 21600), 0)
    now = time.time()
    if not force and interval > 0:
        last = float(state.get("resource_checked_at") or 0)
        if now - last < interval:
            log(f"站点资源检查冷却中（{int((interval - (now - last)) / 60)} 分钟后重试）")
            return EXIT_OK

    local = resource_versions_now(cfg, state)
    try:
        info = resource_update_info(cfg, local)
    except UpdateError as e:
        # 失败也记检查时间，但把冷却缩短到 RETRY_AFTER_FAILURE：网络抖动不该让
        # 资源检查停摆一整个周期（与主程序路径同口径）。
        state.update({"resource_checked_at": now - max(interval - RETRY_AFTER_FAILURE, 0),
                      "resource_last_error": str(e)})
        save_state(cfg, state)
        raise
    if info["up_to_date"]:
        state.update({"resource_checked_at": now, "resource_last_error": None})
        save_state(cfg, state)
        return EXIT_OK

    key = str(info.get("package_version") or "")
    if not force and int((state.get("resource_failures") or {}).get(key, 0)) >= MAX_FAILURES:
        log(f"站点资源 {key} 连续失败 {MAX_FAILURES} 次，跳过本次（--force 可强制重试）")
        return EXIT_OK

    label = " / ".join(f"{i['type']}={i['version']}" for i in info["files"])
    log(f"==> 发现站点资源更新：{label}")
    work = cfg.tmp_dir / "mp-resource-update"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    backup_dir = cfg.resource_backup_root / time.strftime("%Y%m%d-%H%M%S")
    moves = []
    verified = None
    try:
        install_resource_files(cfg, info["files"], work, backup_dir, moves)
        # 安装后必须在回滚窗口内确认"真的生效"，只看文件在位是不够的：
        # 扩展与索引不匹配时文件同样齐全，但站点列表是空的。
        #
        # 但"确认"分两层，必须分开判：
        #   1) verify_site_resources —— 文件名/ABI 层面。这是**确定性**检查，
        #      不通过就一定有问题，必须回滚。
        #   2) probe（真实 import + 读版本）—— 这是**行为性**检查，但它依赖
        #      子进程能否跑起来。探针跑不起来 ≠ 扩展坏了：探针失败时它自己
        #      都不知道是哪一步失败（见 probe_local_resource_versions）。
        #
        # 历史缺陷：这里用 `if local and not verified: raise` 把两件事混同了。
        # `local` 是探针失败后退回状态文件的值，非空就"武装"了这个守卫；而守卫
        # 又要求探针成功才能放行 —— 于是探针跑不起来的机器上，资源更新**永远**
        # 失败，并在每次启动重复，直到 MAX_FAILURES 把该版本静默跳过。更糟的是
        # 它报出的原因是"认证扩展不可导入"，而代码从未验证过这件事。
        verify_site_resources(cfg.mp_src)
        probe = probe_local_resource_versions(cfg)
        verified = probe.versions
        if verified:
            for kind, got in (("auth", verified[0]), ("indexer", verified[1])):
                want = info["latest"].get(kind)
                if want and version_key(got) < version_key(want):
                    raise UpdateError(
                        f"站点资源安装后版本不符：{kind} 期望 {want}，实际 {got}")
        elif local:
            # 探针这次读不到版本，但**装之前**它同样读不到（local 就是退回状态
            # 文件的结果）。两边都读不到，说明这台机器上探针本来就用不了，不能
            # 据此判定"装坏了" —— 文件名检查已经过了，安装结果可信。
            log("    警告: 安装后仍无法探测资源版本，但安装前同样探测不到，"
                "本次不做版本校验（文件名检查已通过）")
            log(f"    探测未得出结论的原因: {probe.reason or '未知'}")
        else:
            # local 为空 = 状态文件也没有记录，等于完全没有权威基线。
            # 此时**不能**默默接受：可能装进了一份坏扩展，而文件在位、
            # 文件名正确 —— 正是历史上"更新成功但起不来"的形态。
            raise UpdateError(
                f"站点资源安装后无法加载，且无状态文件基线可对照（{probe.reason or '探测无结论'}）")
    except Exception as e:  # noqa: BLE001 - 任何异常都要整批回滚
        log(f"错误: 站点资源更新失败: {e}")
        rollback_resources(moves)
        failures = state.get("resource_failures") or {}
        failures[key] = int(failures.get(key, 0)) + 1
        # 冷却与上面的 UpdateError 分支（1369）保持同口径：失败后只等
        # RETRY_AFTER_FAILURE 再试，而不是整个 interval。否则一次可恢复的失败
        # （比如启动窗口内的探测抖动）会让资源检查停摆一整个周期。
        state.update({"resource_failures": failures, "resource_last_error": str(e),
                      "resource_checked_at": now - max(interval - RETRY_AFTER_FAILURE, 0)})
        save_state(cfg, state)
        return EXIT_FAILED
    finally:
        shutil.rmtree(work, ignore_errors=True)

    applied = dict(state.get("resource_versions") or {})
    if verified:
        applied.update({"auth": verified[0], "indexer": verified[1]})
    else:
        # 只有走到这里才允许记录未经验证的版本，且必须标记出来：
        # 直接把 info["latest"] 当成"已安装版本"会让下一次检查误判"已最新"，
        # 从而永远不再重试这份没验证成功的资源。
        applied.update(info["latest"])
        log("    注意: 本次未能验证资源版本，已按清单版本记账但标记为未验证")
    state.update({"resource_versions": applied, "resource_checked_at": now,
                  "resource_last_error": None, "resource_failures": {},
                  "resource_versions_verified": bool(verified)})
    save_state(cfg, state)
    prune_backups(cfg.resource_backup_root)
    log(f"==> 站点资源更新完成：{label}")
    log(f"    备份保留在 {backup_dir}")
    return EXIT_RESOURCE_UPDATED


def check_resources(cfg: Config) -> dict:
    """站点资源检查结果（--check --resources 用），只读不改。"""
    state = load_state(cfg)
    result = {
        "enabled": cfg.get_bool("MP_AUTO_UPDATE_RESOURCE", True),
        "local": None,
        "latest": None,
        "update_available": None,
        "last_error": state.get("resource_last_error"),
    }
    try:
        result["local"] = resource_versions_now(cfg, state)
        info = resource_update_info(cfg, result["local"])
        result["latest"] = info["latest"]
        result["update_available"] = not info["up_to_date"]
    except UpdateError as e:
        result["last_error"] = str(e)
    return result


def replace_frontend(staged: Path, frontend_dir: Path, backup_root: Path) -> bool:
    """整体替换前端 dist。staged 里若是 dist/ 子目录则自动提升一层。"""
    inner = staged / "dist"
    if inner.is_dir():
        staged = inner
    if not any(staged.iterdir()):
        raise UpdateError("前端包为空")
    if frontend_dir.exists():
        frontend_dir.rename(backup_root / "frontend")
    frontend_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(staged.iterdir()):
        shutil.move(str(item), str(frontend_dir / item.name))
    return True


def rollback(moves: list, backup_root: Path, frontend_dir: Path) -> None:
    """把 stage_replace / replace_frontend 的改动全部还原。"""
    log("==> 回滚到更新前的版本")
    for dst, backup in reversed(moves):
        try:
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            elif dst.is_dir():
                shutil.rmtree(dst, ignore_errors=True)
        except OSError:
            pass
        if backup.exists():
            backup.rename(dst)
    fe_backup = backup_root / "frontend"
    if fe_backup.exists():
        if frontend_dir.exists():
            shutil.rmtree(frontend_dir, ignore_errors=True)
        fe_backup.rename(frontend_dir)


def prune_backups(backup_root: Path) -> None:
    if not backup_root.exists():
        return
    dirs = sorted((p for p in backup_root.iterdir() if p.is_dir()),
                  key=lambda p: p.name, reverse=True)
    for old in dirs[KEEP_BACKUPS:]:
        shutil.rmtree(old, ignore_errors=True)


# ---------------------------------------------------------------------------
# 复用上游（MoviePilot 自带更新）已下载的安装包
# ---------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_prepared_resources(data: dict) -> list:
    """从上游清单里挑出校验通过的站点资源文件（残缺/校验失败的一律丢弃）。"""
    files = []
    for item in data.get("resource_files") or []:
        if not isinstance(item, dict):
            continue
        p = Path(str(item.get("path") or ""))
        if not p.is_file():
            continue
        try:
            if item.get("sha256") and sha256_file(p) != str(item["sha256"]):
                continue
        except OSError:
            continue
        files.append(p)
    return files


def upstream_artifacts(cfg: Config, current: str):
    """取回 MoviePilot 自带更新下载好的包，命中就不重复下载。

    上游 SystemUpdateManager 把 backend.zip / frontend.zip 与清单写在
    TEMP_PATH/movietpilot-update/（TEMP_PATH = CONFIG_PATH/temp）：
      * install.json  —— 用户在界面点过"安装"后的安装意图
      * prepared.json —— 仅下载完成、等待确认

    说明：上游本地（非 Docker）路径在下载阶段就要求 .git，所以这份产物在
    fnOS 上通常不会出现；这里只是"万一有就别浪费"的兼容，未来上游去掉 git
    依赖后即可无缝衔接。所有 sha256 一律校验，残缺包直接忽略。
    """
    root = cfg.config_dir / "temp" / "moviepilot-update"
    if not root.is_dir():
        return None
    for name in ("install.json", "prepared.json"):
        manifest = root / name
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        version = str(data.get("version") or "")
        if not version or version_key(version) <= version_key(current):
            continue
        backend = Path(str(data.get("backend_archive") or ""))
        if not backend.is_file():
            continue
        try:
            if data.get("backend_sha256") and sha256_file(backend) != str(data["backend_sha256"]):
                log(f"警告: 上游后端包校验失败，忽略: {backend}")
                continue
        except OSError:
            continue

        frontend = Path(str(data.get("frontend_archive") or ""))
        if frontend.is_file() and data.get("frontend_sha256"):
            try:
                if sha256_file(frontend) != str(data["frontend_sha256"]):
                    log(f"警告: 上游前端包校验失败，忽略: {frontend}")
                    frontend = Path("")
            except OSError:
                frontend = Path("")

        resources = []
        for item in data.get("resource_files") or []:
            if not isinstance(item, dict):
                continue
            p = Path(str(item.get("path") or ""))
            if not p.is_file():
                continue
            try:
                if item.get("sha256") and sha256_file(p) != str(item["sha256"]):
                    continue
            except OSError:
                continue
            resources.append(p)

        return {
            "manifest": manifest,
            "version": version,
            "frontend_version": str(data.get("frontend_version") or ""),
            "backend": backend,
            "frontend": frontend if frontend.is_file() else None,
            "resources": resources,
        }
    return None


def apply_resource_files(cfg: Config, files: list) -> int:
    """把上游下载好的站点资源文件装进当前代码认的站点资源目录。

    目录名随上游重构变过（app/helper → app/application/site），这里按源码
    实际结构解析，不能写死。
    """
    res_dir = resolve_resource_dir(cfg.mp_src, create=True)
    applied = 0
    for p in files:
        try:
            shutil.copy2(str(p), str(res_dir / p.name))
            applied += 1
        except OSError as e:
            log(f"警告: 应用资源文件失败 {p.name}: {e}")
    if applied:
        try:
            rel = res_dir.relative_to(cfg.mp_src)
        except ValueError:
            rel = res_dir
        log(f"    应用 {applied} 个上游资源文件到 {rel}")
    return applied


def consume_upstream_manifest(prepared: dict) -> None:
    """消费掉上游清单，避免它停留在 installing 状态被反复应用。"""
    if not prepared:
        return
    manifest = prepared["manifest"]
    try:
        manifest.unlink()
    except OSError:
        pass
    # prepared.json 里可能还挂着"站点资源"更新，只清掉主程序相关字段
    other = manifest.parent / "prepared.json"
    if other.is_file() and other != manifest:
        try:
            data = json.loads(other.read_text(encoding="utf-8"))
            for key in ("version", "frontend_version", "backend_archive",
                        "frontend_archive", "backend_sha256", "frontend_sha256"):
                data.pop(key, None)
            targets = [t for t in (data.get("targets") or []) if t == "resources"]
            if targets:
                data["targets"] = targets
            else:
                data.pop("targets", None)
            if data.get("resource_files"):
                other.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
            else:
                other.unlink(missing_ok=True)
        except (OSError, json.JSONDecodeError):
            pass


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------
# 进程启动时刻：用来把内部各步的超时压进外层 `timeout` 给的窗口（见 _self_timeout）
START_TS = time.time()


def _self_timeout(default: int, reserve: int = 45) -> int:
    """把子步骤超时压进外层 cmd/main 给的窗口里（env `MP_UPDATER_TIMEOUT`）。

    外层是 `timeout 300 python mp_updater.py --apply-staged`。自检内部原本可以
    自己跑 180s(import) + 600s(编译)，比外层窗口还长 —— 真到那一步就会被外层
    kill 在"树已经换了、状态文件还没写"的中间态，那是最难受的一种失败。
    宁可自己提前认输（照常回滚 + 写状态），让外层永远来得及收尾。
    返回秒数，最小 15。
    """
    try:
        limit = int(os.environ.get("MP_UPDATER_TIMEOUT") or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return default
    left = limit - (time.time() - START_TS) - reserve
    return max(15, int(min(default, left)))


def smoke_test(cfg: Config) -> None:
    """更新后自检：关键依赖 import + 源码语法编译。

    只验"能不能跑起来"的最低面：真正的业务正确性由启动后的日志体现。
    编译失败视为致命（语法错误必然起不来），但编译超时不判失败（慢设备常见）。
    两处超时都按 `_self_timeout` 收敛，不能超过外层给的窗口。
    """
    code = "import fastapi, uvicorn, sqlalchemy, pydantic, orjson; print('SMOKE_OK')"
    try:
        r = subprocess.run([cfg.python, "-c", code], capture_output=True, text=True,
                           timeout=_self_timeout(180))
    except subprocess.TimeoutExpired:
        raise UpdateError("依赖自检超时") from None
    if r.returncode != 0 or "SMOKE_OK" not in (r.stdout or ""):
        raise UpdateError("依赖自检失败：" + (r.stderr or r.stdout or "")[-500:])

    try:
        r = subprocess.run([cfg.python, "-m", "compileall", "-q", str(cfg.mp_src / "app")],
                           capture_output=True, text=True, timeout=_self_timeout(600))
    except subprocess.TimeoutExpired:
        log("警告: 源码编译检查超时，跳过（不视为失败）")
        return
    if r.returncode != 0:
        raise UpdateError("源码语法检查失败：" + (r.stderr or r.stdout or "")[-800:])


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def _auto_gate(cfg: Config, state: dict, args) -> bool:
    """开关与冷却判定：True 表示这一轮该真的干活。

    --force 跳过全部判定（手动 update / update-check 用）。抽出来是因为
    --stage 与默认流程必须**共用同一套**开关语义：两处各写一份，早晚出现
    "手动更新受冷却限制 / 后台又不受"这种自相矛盾。
    """
    if getattr(args, "force", False):
        return True
    if not cfg.get_bool("MP_AUTO_UPDATE", True):
        log("自动更新已关闭（MP_AUTO_UPDATE=0），跳过")
        return False
    if cfg.channel == "off":
        log("更新通道为 off，跳过")
        return False
    last = float(state.get("checked_at") or 0)
    interval = max(cfg.get_int("MP_UPDATE_INTERVAL", 21600), 0)
    now = time.time()
    if last and now - last < interval:
        log(f"距上次检查仅 {int(now - last)}s（间隔 {interval}s），跳过")
        return False
    return True


def _validate_backend(src_root: Path, tag: str) -> str:
    """校验一棵本地后端源码树，返回其中的版本号。

    下载侧（--stage）与安装侧（--apply-staged / 手动 update）共用同一套判据：
    两侧若各有一套，就会出现"stage 放行、apply 才发现结构不对"的窗口，而那时
    已经动过文件了。宁可两边都多跑一次几十毫秒。
    """
    if not (src_root / "app").is_dir() or not (src_root / "version.py").is_file():
        raise UpdateError("后端包结构异常（缺少 app/ 或 version.py）")
    version = read_py_value(src_root / "version.py", "APP_VERSION")
    if not version or version_key(version) != version_key(tag):
        raise UpdateError(f"后端包版本与 tag 不一致（{version} != {tag}）")
    return version


def _validate_frontend(fe_root: Path) -> None:
    """前端包必须真的有 index.html（上游 dist.zip 的顶层可能是 dist/ 也可能平铺）。"""
    if not (fe_root / "index.html").is_file() and not (fe_root / "dist" / "index.html").is_file():
        raise UpdateError("前端包结构异常（缺少 index.html）")


def _install(cfg: Config, state: dict, src_root: Path, fe_staged: Path | None,
             tag: str, current: str, current_fe: str,
             deps_ready: bool = False, prepared: dict | None = None) -> int:
    """把本地已有的源码树装上：依赖 → 备份替换 → 自检（失败整树回滚）。

    src_root / fe_staged 必须是**本地目录**（后台下载的产物，或刚下载解压好的），
    本函数全程不联网 —— 所以它既能跑在启动路径上（--apply-staged），也能跑在
    手动 update 的尾巴上（那时下载和安装是一趟）。

    deps_ready=True 表示依赖已由后台下载阶段预装好：通常只复核、不跑 pip。
    启动路径上跑 pip 会把"秒级安装"拖成"几分钟装依赖"，而这段时间应用是停着的
    —— 与"重启不再等网络"的初衷正好相反；真有零星残留（后台那轮没装到的）也只
    补装这一次，且发生在替换之前，失败即放弃本次安装、用旧版本启动。
    """
    new_version = _validate_backend(src_root, tag)
    new_fe = read_py_value(src_root / "version.py", "FRONTEND_VERSION")
    fix_permissions(src_root)

    backup_dir = cfg.backup_root / time.strftime("%Y%m%d-%H%M%S")
    moves = []
    try:
        # 1) 依赖（放在替换之前：装依赖失败就不用动代码）
        base_pins = packaged_pins(cfg)
        pins, missing = plan_dependencies(cfg, src_root, base_pins)
        if pins:
            log(f"==> 依赖差异: {len(pins)} 个（新增 {len(missing)}: "
                f"{', '.join(missing[:8]) if missing else '无'}）")
        if not cfg.get_bool("MP_UPDATE_DEPS", True):
            if missing:
                raise UpdateError(
                    "新版本需要新增依赖 " + ", ".join(missing[:8]) +
                    "，但 MP_UPDATE_DEPS=0；请开启依赖同步或重新安装应用")
            if pins:
                log("警告: MP_UPDATE_DEPS=0，跳过依赖同步（可能缺少模块）")
        elif deps_ready:
            if missing:
                # 后台装过却还缺：少数情况（pip 装完但包名/版本解析不同、用户手工
                # 删过包）。这里补装一次，而不是直接放弃 —— 放弃等于永久卡在旧版本，
                # 而用户只会看到"有新版本但一直不装"。补装在替换之前，失败仍可回滚。
                log(f"==> 依赖复核仍缺 {len(missing)} 个（{', '.join(missing[:8])}），补装")
                if not pins or not install_dependencies(cfg, pins):
                    raise UpdateError("依赖同步失败（详见日志），已保持当前版本")
            else:
                log("==> 依赖已由后台预装，跳过 pip")
        elif pins and not install_dependencies(cfg, pins):
            raise UpdateError("依赖同步失败（详见日志），已保持当前版本")

        # 2) 替换（备份 -> 移动 -> 回填资源）
        log(f"==> 应用更新 {current} -> {new_version}")
        backup_dir.mkdir(parents=True, exist_ok=True)
        moves = stage_replace(src_root, cfg.mp_src, backup_dir)
        if not moves:
            raise UpdateError("没有任何内容被替换，疑似包结构异常")
        restore_helper_resources(backup_dir, cfg.mp_src)
        if prepared and prepared.get("resources"):
            apply_resource_files(cfg, prepared["resources"])
        # 资源回填失败等于"更新成功但起不来"，必须在回滚窗口内拦住。
        # 只验文件存在性（不 import sites —— 它是 Cython 扩展，导入需要完整
        # 依赖环境，而这里只想挡住"资源根本没搬过来"这一类问题）。
        verify_site_resources(cfg.mp_src)
        if fe_staged is not None:
            replace_frontend(fe_staged, cfg.frontend_dir, backup_dir)
            current_fe = new_fe
        # 刷新随包分发的锁定清单：它不在上游 zip 里（构建时由 uv 生成），
        # 更新后需按新 uv.lock 重写，否则下次更新时"候选依赖范围"会一直停留在
        # 打包时的旧集合，新增依赖可能被误判为"其他平台专有"而跳过。
        refresh_lock_file(cfg, src_root, base_pins)

        # 3) 自检，失败即回滚
        smoke_test(cfg)
    except Exception as e:  # noqa: BLE001 - 任何异常都要回滚，绝不留半新半旧
        log(f"错误: 更新失败: {e}")
        try:
            rollback(moves, backup_dir, cfg.frontend_dir)
        except Exception as re_:  # noqa: BLE001
            log(f"错误: 回滚失败（请手动检查 {backup_dir}）: {re_}")
        failures = state.get("failures") or {}
        failures[str(tag)] = int(failures.get(str(tag), 0)) + 1
        state.update({"failures": failures, "last_error": str(e), "checked_at": time.time()})
        save_state(cfg, state)
        return EXIT_FAILED

    consume_upstream_manifest(prepared)
    state.update({
        "backend_version": new_version,
        "frontend_version": current_fe,
        "updated_at": time.time(),
        "last_error": None,
        "failures": {},
    })
    save_state(cfg, state)
    prune_backups(cfg.backup_root)
    log(f"==> 更新完成: {current} -> {new_version}")
    log(f"    备份保留在 {backup_dir}（可用 --rollback 回退）")
    return EXIT_UPDATED


def do_stage(cfg: Config, args) -> int:
    """后台下载：查版本 → 下后端/前端 → 预装依赖 → 写 staging 清单。

    **不替换任何正在运行的代码**，也不重启应用。应用照常用当前版本跑，包在
    CONFIG_DIR/update-staging/ 里等下一次重启（--apply-staged）。应用运行期间
    由 --watch 常驻守护定时调用本函数，提前把新包下载好，下一次重启一次生效。

    为什么把下载整个搬走：整轮自更新里只有下载是慢的（实测 50MB 包在可用镜像上
    4~6 分钟，直连根本下不动）。它挂在启动路径上时，这段时间应用是停着的；
    搬到后台后，同一份包在应用运行中慢慢下完，重启只剩"本地替换 + 自检"。
    """
    state = load_state(cfg)
    if not _auto_gate(cfg, state, args):
        return EXIT_OK
    if not cfg.staging_dir:
        log("错误: 未设置 CONFIG_DIR，无法准备暂存目录")
        return EXIT_USAGE

    current = read_py_value(cfg.mp_src / "version.py", "APP_VERSION")
    if not current:
        log(f"错误: 无法从 {cfg.mp_src / 'version.py'} 读取 APP_VERSION")
        return EXIT_FAILED
    current_fe = state.get("frontend_version") or \
        read_py_value(cfg.mp_src / "version.py", "FRONTEND_VERSION")
    log(f"当前版本: {current}（前端 {current_fe or '未知'}）")

    lock = _staging_lock(cfg)
    try:
        tag, meta = fetch_latest_release(cfg)
        state["checked_at"] = time.time()
        if not tag:
            state["last_error"] = "无法获取上游最新版本（API 与网页通道均不可达，或通道内无匹配版本）"
            interval = max(cfg.get_int("MP_UPDATE_INTERVAL", 21600), 0)
            state["checked_at"] = time.time() - max(interval - RETRY_AFTER_FAILURE, 0)
            save_state(cfg, state)
            log("错误: " + state["last_error"])
            log("      提示: 内置镜像不可用时，可在 app.env 里用 GITHUB_PROXY_MIRRORS="
                "https://镜像A/,https://镜像B/ 追加可用加速前缀（逗号分隔）")
            return EXIT_FAILED

        log(f"上游最新: {tag}（{(meta or {}).get('name') or ''}）")
        if version_key(tag) <= version_key(current):
            clear_staging(cfg)
            state.update({"backend_version": current, "last_error": None})
            state.pop("staged", None)
            save_state(cfg, state)
            log("已是最新版本，无需下载")
            return EXIT_OK

        failures = state.get("failures") or {}
        if int(failures.get(tag, 0)) >= MAX_FAILURES:
            log(f"{tag} 已连续失败 {failures.get(tag)} 次，本次跳过（删除状态文件可重试）")
            return EXIT_OK

        ensure_writable(cfg.tmp_dir)
        build = cfg.staging_dir / "build"
        shutil.rmtree(build, ignore_errors=True)
        build.mkdir(parents=True, exist_ok=True)
        try:
            log(f"==> 下载后端源码 {tag} ...")
            src_root = _retry_zip(BACKEND_ZIP.format(repo=BACKEND_REPO, tag=tag),
                                  build / "src", cfg.proxies, "后端源码")
            _validate_backend(src_root, tag)
            fix_permissions(src_root)
            new_fe = read_py_value(src_root / "version.py", "FRONTEND_VERSION")

            fe_dir = None
            if new_fe and new_fe != current_fe:
                log(f"==> 下载前端 {new_fe} ...")
                fe_dir = _retry_zip(FRONTEND_ZIP.format(repo=FRONTEND_REPO, tag=new_fe),
                                    build / "fe", cfg.proxies, "前端")
                _validate_frontend(fe_dir)
                fix_permissions(fe_dir)
            elif new_fe:
                log(f"==> 前端版本未变化（{new_fe}），跳过下载")

            # 依赖也在后台装：pip 是整个流程里最耗时的一段（首次几百个包），
            # 更不能放在启动路径上。
            base_pins = packaged_pins(cfg)
            pins, missing = plan_dependencies(cfg, src_root, base_pins)
            if pins:
                log(f"==> 依赖差异: {len(pins)} 个（新增 {len(missing)}: "
                    f"{', '.join(missing[:8]) if missing else '无'}）")
            if not cfg.get_bool("MP_UPDATE_DEPS", True):
                if missing:
                    raise UpdateError(
                        "新版本需要新增依赖 " + ", ".join(missing[:8]) +
                        "，但 MP_UPDATE_DEPS=0；请开启依赖同步或重新安装应用")
                if pins:
                    log("警告: MP_UPDATE_DEPS=0，跳过依赖同步（可能缺少模块）")
            elif pins and not install_dependencies(cfg, pins):
                raise UpdateError("依赖同步失败（详见日志）")

            # 原子发布：build/ 整体改名成 <tag>/，清单最后写。
            # 顺序反过来就是"清单先出现、包还没齐"，启动路径会读到半个包。
            # 目录在清单里记**相对路径**（extract_zip 返回的是解压后的顶层目录，
            # 通常比 build/ 深一层），安装侧照这个路径拼，不猜结构。
            ready = cfg.staging_dir / tag
            src_rel = src_root.relative_to(build).as_posix()
            fe_rel = fe_dir.relative_to(build).as_posix() if fe_dir else None
            shutil.rmtree(ready, ignore_errors=True)
            build.replace(ready)
            write_staging_manifest(cfg, {
                "version": tag,
                "frontend_version": new_fe or current_fe or "",
                "root": tag,
                "backend": src_rel,
                "frontend": fe_rel,
                "deps_ready": True,
                "created_at": time.time(),
                "source": (meta or {}).get("name") or "",
            })
            state.update({"last_error": None, "staged": tag, "staged_at": time.time()})
            save_state(cfg, state)
            # 新包发布完成后，才清掉旧版本留下的目录：中途失败时旧包还得留着
            # 给下次启动装（不然一次失败的下载会把上一个大版本也一起吃掉）。
            for old in cfg.staging_dir.iterdir():
                if old.is_dir() and old.name not in (tag, "build"):
                    shutil.rmtree(old, ignore_errors=True)
            log(f"==> 新版本 {tag} 已下载完成，下次重启一次即可安装生效"
                f"（前端 {'已下载' if fe_dir else '无需更新'}）")
            return EXIT_STAGED
        except Exception as e:  # noqa: BLE001 - 后台失败不影响正在运行的版本
            log(f"错误: 后台下载失败: {e}")
            shutil.rmtree(build, ignore_errors=True)
            failures = state.get("failures") or {}
            failures[str(tag)] = int(failures.get(str(tag), 0)) + 1
            state.update({"failures": failures, "last_error": str(e)})
            save_state(cfg, state)
            return EXIT_FAILED
    finally:
        _release_lock(lock)


def do_apply_staged(cfg: Config, args) -> int:
    """启动路径：把上次后台下好的包装上。**不联网**，只做本地活。

    cmd/main 在 start_app 之前调它，所以它必须"要么装完、要么原样不动"：
    _install 的失败路径已经把整树回滚过，这里只需要清暂存区、把错误写进状态。
    """
    data = staging_manifest(cfg)
    if not data:
        log("没有待安装的更新包，跳过")
        return EXIT_OK

    if not getattr(args, "force", False) and not cfg.get_bool("MP_AUTO_UPDATE", True):
        log("自动更新已关闭（MP_AUTO_UPDATE=0），丢弃待安装包")
        lock = _staging_lock(cfg)
        try:
            clear_staging(cfg)
        finally:
            _release_lock(lock)
        return EXIT_OK

    state = load_state(cfg)
    current = read_py_value(cfg.mp_src / "version.py", "APP_VERSION")
    if not current:
        log(f"错误: 无法从 {cfg.mp_src / 'version.py'} 读取 APP_VERSION")
        return EXIT_FAILED
    current_fe = state.get("frontend_version") or \
        read_py_value(cfg.mp_src / "version.py", "FRONTEND_VERSION")
    tag = str(data.get("version") or "")
    if not tag or version_key(tag) <= version_key(current):
        log(f"待安装包 {tag or '(空)'} 不新于当前 {current}，清理暂存区")
        lock = _staging_lock(cfg)
        try:
            clear_staging(cfg)
        finally:
            _release_lock(lock)
        return EXIT_OK

    # 同一个包连续装失败到上限就丢掉：否则每次启动都要重演一遍"替换→自检失败→
    # 回滚"，白白拖慢每一次重启。丢掉之后后台会重新下载（新一轮失败计数从 0 起）。
    failures = state.get("failures") or {}
    if int(failures.get(tag, 0)) >= MAX_FAILURES:
        log(f"{tag} 已连续安装失败 {failures.get(tag)} 次，丢弃暂存包（下次后台重新下载）")
        lock = _staging_lock(cfg)
        try:
            clear_staging(cfg)
            state.pop("staged", None)
            save_state(cfg, state)
        finally:
            _release_lock(lock)
        return EXIT_FAILED

    root = cfg.staging_dir / str(data.get("root") or tag)
    src_root = root / str(data.get("backend") or "src")
    fe_staged = root / str(data["frontend"]) if data.get("frontend") else None
    broken = ""
    if not src_root.is_dir() or not (src_root / "version.py").is_file():
        broken = f"暂存的后端目录不完整（{src_root}）"
    elif fe_staged is not None and not fe_staged.is_dir():
        # 清单说有前端包、目录却没了：宁可这次不装，也不能装出"后端新版 +
        # 前端旧版"的组合（前端版本号对不上时界面会白屏）。
        broken = f"暂存的前端目录不完整（{fe_staged}）"
    if broken:
        log(f"错误: {broken}，清理暂存区并跳过本次安装")
        lock = _staging_lock(cfg)
        try:
            clear_staging(cfg)
        finally:
            _release_lock(lock)
        return EXIT_FAILED

    lock = _staging_lock(cfg)
    try:
        ensure_writable(cfg.mp_src)
        ensure_writable(cfg.frontend_dir)
        log(f"==> 安装后台已下载的更新 {current} -> {tag}"
            f"（前端 {'含' if fe_staged is not None else '不变'}）")
        rc = _install(cfg, state, src_root, fe_staged, tag, current, current_fe,
                      deps_ready=bool(data.get("deps_ready", True)))
        if rc == EXIT_UPDATED:
            clear_staging(cfg)
            state.pop("staged", None)
            save_state(cfg, state)
        return rc
    finally:
        _release_lock(lock)


def do_update(cfg: Config, args) -> int:
    state = load_state(cfg)
    if not _auto_gate(cfg, state, args):
        return EXIT_OK
    current = read_py_value(cfg.mp_src / "version.py", "APP_VERSION")
    if not current:
        log(f"错误: 无法从 {cfg.mp_src / 'version.py'} 读取 APP_VERSION")
        return EXIT_FAILED
    current_fe = state.get("frontend_version") or \
        read_py_value(cfg.mp_src / "version.py", "FRONTEND_VERSION")
    log(f"当前版本: {current}（前端 {current_fe or '未知'}）")

    # 先看有没有 MoviePilot 自带更新下载好的包：有就不用再联网查和下载
    prepared = upstream_artifacts(cfg, current)
    if prepared:
        tag = prepared["version"]
        meta = {"name": f"上游已下载的安装包（{prepared['manifest'].name}）"}
        log(f"发现上游更新产物: {tag}")
    else:
        tag, meta = fetch_latest_release(cfg)
    state["checked_at"] = time.time()
    if not tag:
        state["last_error"] = "无法获取上游最新版本（API 与网页通道均不可达，或通道内无匹配版本）"
        # 网络抖动不该让应用整整一个检查周期（默认 6h）都不再查：失败只冷却
        # RETRY_AFTER_FAILURE。把 checked_at 记在"interval - 重试间隔"之前，
        # 等价于下次检查提前到 RETRY_AFTER_FAILURE 之后。
        interval = max(cfg.get_int("MP_UPDATE_INTERVAL", 21600), 0)
        state["checked_at"] = time.time() - max(interval - RETRY_AFTER_FAILURE, 0)
        save_state(cfg, state)
        log("错误: " + state["last_error"])
        log("      提示: 内置镜像不可用时，可在 app.env 里用 GITHUB_PROXY_MIRRORS="
            "https://镜像A/,https://镜像B/ 追加可用加速前缀（逗号分隔）")
        return EXIT_FAILED

    log(f"上游最新: {tag}（{meta.get('name') or ''}）")
    if version_key(tag) <= version_key(current):
        state.update({"backend_version": current, "last_error": None})
        save_state(cfg, state)
        log("已是最新版本，无需更新")
        return EXIT_OK

    failures = state.get("failures") or {}
    if int(failures.get(tag, 0)) >= MAX_FAILURES:
        log(f"{tag} 已连续失败 {failures.get(tag)} 次，本次跳过（删除状态文件可重试）")
        return EXIT_OK

    ensure_writable(cfg.mp_src)
    ensure_writable(cfg.frontend_dir)
    ensure_writable(cfg.tmp_dir)

    work = cfg.tmp_dir / "mp-update"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        # 1) 后端源码（优先复用上游已下载的包）
        if prepared:
            log(f"==> 复用上游已下载的安装包 {prepared['version']}")
            src_root = extract_zip(prepared["backend"], work / "src")
        else:
            log(f"==> 下载后端源码 {tag} ...")
            # 下载与解压合成一步（fetch_zip）：边收边写，省掉"整包落盘再读回
            # 解压"的一次往返；读超时压缩、卡死换通道、速率过低下换通道、
            # 分段并发都在里面。
            #
            # 整步重试：fetch_zip 内部已经逐通道降级，走到这里还能失败，说明
            # **所有通道在这一次都卡住了** —— 而实测镜像的抖动是分钟级的
            # （同一份 9.5MB 包，三次连测分别 10.3s / 23.3s / 全通道失败）。
            # 一次失败就记进 failures、下次重启才重试，等于把一个可自愈的网络
            # 抖动升级成"这次重启不升级"。这里对**下载+解压**这一步整体重试，
            # 不碰任何已替换的代码（替换在 _install 里才发生），所以重试是安全的。
            src_root = _retry_zip(BACKEND_ZIP.format(repo=BACKEND_REPO, tag=tag),
                                  work / "src", cfg.proxies, "后端源码")
        _validate_backend(src_root, tag)
        new_fe = read_py_value(src_root / "version.py", "FRONTEND_VERSION")
        fix_permissions(src_root)

        # 2) 前端
        fe_staged = None
        if new_fe and new_fe != current_fe:
            if prepared and prepared.get("frontend"):
                log(f"==> 复用上游已下载的前端 {new_fe}")
                fe_staged = extract_zip(prepared["frontend"], work / "fe")
            else:
                log(f"==> 下载前端 {new_fe} ...")
                fe_staged = _retry_zip(FRONTEND_ZIP.format(repo=FRONTEND_REPO,
                                                           tag=new_fe),
                                       work / "fe", cfg.proxies, "前端")
            _validate_frontend(fe_staged)
            fix_permissions(fe_staged)
        elif new_fe:
            log(f"==> 前端版本未变化（{new_fe}），跳过下载")

        # 3) 依赖 + 替换 + 自检：与启动路径共用 _install，避免两份实现漂移
        return _install(cfg, state, src_root, fe_staged, tag, current, current_fe,
                        prepared=prepared)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def do_check(cfg: Config) -> int:
    current = read_py_value(cfg.mp_src / "version.py", "APP_VERSION")
    tag, meta = fetch_latest_release(cfg)
    if not tag:
        log("无法获取上游最新版本（网络不可达或通道无匹配版本）")
        return EXIT_FAILED
    state = load_state(cfg)
    print(json.dumps({
        "current": current,
        "latest": tag,
        "name": (meta or {}).get("name"),
        "published_at": (meta or {}).get("published_at"),
        "update_available": version_key(tag) > version_key(current or ""),
        "channel": cfg.channel,
        "auto_update": cfg.get_bool("MP_AUTO_UPDATE", True),
        "last_error": state.get("last_error"),
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def do_rollback(cfg: Config) -> int:
    # 回滚是"这个版本我不要了"的最终表达：暂存区里那个待安装的包必须一起丢掉，
    # 否则下次启动 --apply-staged 会把它原样装回来，用户看到的就是"回滚无效"。
    if cfg.staging_dir and cfg.staging_dir.exists():
        clear_staging(cfg)
        log("==> 已丢弃暂存区里待安装的新版本")
    if not cfg.backup_root.exists():
        log("没有可用的备份")
        return EXIT_FAILED
    dirs = sorted((p for p in cfg.backup_root.iterdir() if p.is_dir()),
                  key=lambda p: p.name, reverse=True)
    if not dirs:
        log("没有可用的备份")
        return EXIT_FAILED
    backup = dirs[0]
    log(f"==> 从备份恢复: {backup}")
    restored = 0
    for item in sorted(backup.iterdir()):
        target = cfg.frontend_dir if item.name == "frontend" else cfg.mp_src / item.name
        if target.exists():
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
        shutil.move(str(item), str(target))
        restored += 1
    shutil.rmtree(backup, ignore_errors=True)
    state = load_state(cfg)
    state.update({"last_error": None, "failures": {}})
    save_state(cfg, state)
    log(f"==> 已恢复 {restored} 项，请重启应用")
    return EXIT_UPDATED


def main() -> int:
    parser = argparse.ArgumentParser(description="MoviePilot fnOS 自更新器")
    parser.add_argument("--check", action="store_true", help="只检查并打印版本信息，不做任何改动")
    parser.add_argument("--rollback", action="store_true", help="回滚到最近一次更新前的备份")
    parser.add_argument("--force", action="store_true",
                        help="忽略 MP_AUTO_UPDATE 开关与检查冷却（手动更新用）")
    # --resources 把动作从"主程序"切到"站点资源"（认证扩展 + 站点索引）。两条通道
    # 独立发布，所以做成开关而不是叠加在主程序更新里：主程序没新版但资源有新版时，
    # 也必须能把资源升上去（这正是原来缺失的一半）。
    parser.add_argument("--resources", action="store_true",
                        help="改为同步站点资源（认证扩展 + 站点索引），不动主程序")
    # --auto 是"遵守 MP_AUTO_UPDATE 开关与检查冷却"的**默认行为**，本身不做任何事。
    # 但必须显式声明：cmd/main 的启动路径调用的是 `mp_updater --auto`，缺了它
    # argparse 会在解析阶段直接 SystemExit(2)，do_update() 根本没机会执行，于是
    # "重启即升级"静默失效（rc=2 落进 cmd/main 的 `*)` 分支，只记一行
    # "更新检查未完成（rc=2）"）。历史上这个功能因此一次都没生效过。
    parser.add_argument("--auto", action="store_true",
                        help="遵守 MP_AUTO_UPDATE 开关与检查冷却（启动路径用，默认行为）")
    # --stage / --apply-staged 把原来"下载+安装"的一趟拆成两段，见文件头。
    # cmd/main 启动时：先 --apply-staged（本地安装，不联网），起应用之后
    # 再在后台 --stage（下载，慢也无所谓）。
    parser.add_argument("--stage", action="store_true",
                        help="只下载新版本到暂存区（不替换代码），供下次启动安装")
    parser.add_argument("--apply-staged", action="store_true",
                        help="安装暂存区里已下载好的版本（不联网）")
    parser.add_argument("--watch", action="store_true",
                        help="常驻后台：应用运行期间定时检查并预下载，下一次重启一次装好")
    parser.add_argument("--defer-first", action="store_true",
                        help="配合 --watch：首轮联网推迟一个检查周期（装包/升级后首次启动用）")
    args = parser.parse_args()

    cfg = Config()
    if not cfg.mp_src or not cfg.mp_src.is_dir():
        log(f"错误: MP_SRC 无效: {cfg.mp_src}")
        return EXIT_USAGE
    if not cfg.config_dir:
        log("错误: 未设置 CONFIG_DIR")
        return EXIT_USAGE

    try:
        if args.apply_staged:
            return do_apply_staged(cfg, args)
        if args.watch:
            return do_watch(cfg, args)
        if args.stage:
            return do_stage(cfg, args)
        if args.resources:
            if args.check:
                print(json.dumps(check_resources(cfg), ensure_ascii=False, indent=2))
                return EXIT_OK
            return do_resources(cfg, args)
        if args.check:
            return do_check(cfg)
        if args.rollback:
            return do_rollback(cfg)
        return do_update(cfg, args)
    except UpdateError as e:
        log(f"错误: {e}")
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
