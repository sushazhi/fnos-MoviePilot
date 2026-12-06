#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MoviePilot fnOS 应用 跨平台构建脚本（推荐，Windows / Linux / macOS 通用）
==========================================================================
功能：
  1. 下载 MoviePilot V3 后端源码与前端 dist，统一收敛到 .local-build/
  2. （可选 --with-runtime）准备自带 Python 运行时与全部依赖到 .local-build/python
  3. 在 .local-build/pkg/ 组装干净的应用目录树（只含进包内容），并按目标架构
     改写包内 manifest 的 platform 声明（amd64 -> x86、arm64 -> arm）
  4. 按开发机平台自动下载 fnpack 并打包
  5. 有开发者证书就给 .fpk 签名（提交应用中心上架必需），产物命名
     moviepilot-<version>.fpk

设计（参照 fnos-transmission）：
  - 所有下载/解压/构建产物统一放在 .local-build/（已 gitignore，不入库）
  - 打包前把仓库源码(cmd/config/wizard/manifest/图标/app 源码)与构建产物
    一起组装到 .local-build/pkg/，最后 cd pkg 用 fnpack 打包
  - 打包目录里只有该进包的内容，项目根目录不残留任何构建产物

用法：
  python build.py                  # 默认
  python build.py --force          # 强制重新下载
  python build.py --clean          # 构建前清理 .local-build
  python build.py --skip-mp        # 跳过下载后端源码
  python build.py --skip-fe        # 跳过下载前端
  python build.py --arch arm64     # 显式指定目标架构（用于裁剪 sites 原生变体）
  python build.py --with-runtime --arch arm64
                                   # 打包自带 Python 3.14 运行时与全部依赖
  python build.py --with-runtime --no-build
                                   # 严格模式：禁止源码构建，只用预编译 wheel
  python build.py --sign           # 必须签名（没有可用证书就报错退出）
  python build.py --nosign         # 不签名（仅本地调试，官方不接受上架）
  python build.py --sign --key D:\\signing\\developer.key --cert D:\\signing\\developer.crt
                                   # 用指定证书签名；也可用环境变量 FNPACK_KEY /
                                   # FNPACK_CRT 传路径（CI 即如此），或先
                                   # `fnpack cert import` 导入一次后直接 --sign

自带 Python 运行时（--with-runtime）：
  MoviePilot V3 的 pyproject.toml 声明 requires-python >=3.14，而 fnOS 应用中心
  只提供 python312，所以应用必须自带解释器（官方 docker/Dockerfile 同样自带
  /opt/python）。做法是下载 python-build-standalone 的 CPython 3.14，用 uv 按
  uv.lock 把依赖直接装进它的 site-packages —— 不用 venv，因为 venv 的 bin/python
  是指向构建机绝对路径的符号链接，打进包搬到 NAS 必然失效。整套 app/python/
  是可重定位的，安装时无需在 NAS 上做任何二次安装。

  构建期有四道自检，任何一道不过就终止（宁可构建失败，也不打出能装不能跑的包）：
    1. 依赖自检   —— 用自带解释器实际 import fastapi/uvicorn/sqlalchemy/pydantic/orjson
    2. glibc 审计 —— wheel 标签的 manylinux 基线不得高于 fnOS(Debian 12, glibc 2.36)；
                     PBS 不自带 _manylinux 策略，pip/uv 会按 runner 的 glibc 2.39 选包，
                     所以解析阶段就用 --python-platform 把选择限制在 manylinux_2_36 内
    3. 源码审计   —— 允许源码构建（anitopy / pinyin2hanzi 等纯 Python 包没有 wheel），
                     但凡是本地编译出 .so 的，一律终止：它链接的是 runner 的 glibc
    4. 路径断言   —— python/bin/python3、bin/python、lib/python3.14/site-packages 必须存在

  仅 Linux/macOS 可用（无法交叉准备 Linux 运行时）。缺省不打包运行时，安装时
  退回 fnOS python312 在线安装依赖。

目标架构（--arch）：
  MoviePilot-Resources 内置 python311-314 × linux-amd64/aarch64/darwin/win 的
  全部 sites 原生变体（约 31M）。打包时会按目标架构只保留匹配的一个，减体积
  约 28M。--arch 缺省时取构建机架构；Windows 上缺省则不裁剪（保留全部变体），
  因为 fnpack 在 Windows 上无法产出与目标 NAS 绑定的包，宁可包大也不打出
  缺 sites 模块的坏包（该模块所在目录随上游重构变过，见 fetch_resources）。

  manifest 的 platform 字段同样跟随目标架构（见 write_pkg_manifest_platform）：
  amd64 写 x86、arm64 写 arm。仓库里那份 manifest 不参与改写，保留 all 仅作为
  「无法判定目标架构」（Windows 本地构建）时的缺省值。

说明：
  本应用为 Python 后端 + 预编译前端，无需交叉编译原生二进制、无需 npm 构建。
  外部资源下载走代理降级（直连 → 内置加速前缀列表，见 PROXIES）。
"""
import os
import sys
import json
import base64
import shutil
import argparse
import hashlib
import platform
import re
import subprocess
import tarfile
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
BUILD_DIR = PROJECT_DIR / ".local-build"      # 全部构建产物/缓存（不入库）
TOOLS_DIR = BUILD_DIR / "tools"               # fnpack 工具
PKG_DIR = BUILD_DIR / "pkg"                   # 组装后的打包目录（临时，打包后清理）
# 下载/构建产物统一放 .local-build 下，不污染项目根
MP_DIR = BUILD_DIR / "mp"                     # 后端源码
FE_DIR = BUILD_DIR / "frontend"               # 前端 dist
PYTHON_DIR = BUILD_DIR / "python"             # 自带 Python 运行时 + 依赖（--with-runtime 时）
VERSION_FILE = BUILD_DIR / "versions.json"

# fnpack 版本（官方下载站）。1.3.3 起打包默认要用开发者证书签名（没证书直接失败），
# 1.3.4 是当前版本。本脚本两种产物都支持，签名与否由 resolve_signing() 决定：
#   - 导入过开发者证书（fnpack cert import）→ 默认签名（上架应用中心必须）；
#   - 没证书 → 退回 --nosign 出未签名包（只能手动安装，应用中心拒收）。
# 签名包为什么只能在 Linux/macOS 上出：签名覆盖包内每个文件的 sha256，签完再改
# 归档就作废；而 fnpack 在 Windows 上把文件写成 0666，自带运行时 bin/python3 因此
# 没有可执行位，装到 NAS 上 cmd/lib.sh 的 [ -x ] 探测会失败。详见 resolve_signing。
FNPACK_VERSION = "1.3.4"
# GitHub 加速前缀，顺序即降级顺序（**先直连，再按此表逐个试**）。
#
# 清单与顺序**参照同作者的 fnos-qbittorrent**（app/bin/gateway-proxy.py 的
# UPDATE_MIRRORS），与运行时更新器（app/bin/mp_updater.py 的 DEFAULT_PROXIES）
# 逐项一致 —— 两处若漂移，"构建时下得动、运行时下不动"会非常难查（H21b 钉住）。
#
# 参照文件的选型依据（真机长期验证）：
#   gh-proxy.com       多轮 0.95~6.4 MB/s，最稳
#   v4.gh-proxy.org    与 gh-proxy.com 同一后端（etag / x-cache-hits 一致），节点切换
#   ghfast.top         独立运营，抖动极大（1.8 MB/s ~ 100s 超时）
#   ghproxy.imciel.com 独立运营，0.5~0.9 MB/s
# 本机复核（39.8MB 真实前端包）：gh-proxy.com 完整拉完 64.8s；旧列表里的
# gh.dpik.top 258s 只收到 0.38MB（长连接掉速到 0），已按参照文件移除。
PROXIES = (
    "https://gh-proxy.com/",
    "https://v4.gh-proxy.org/",
    "https://ghfast.top/",
    "https://ghproxy.imciel.com/",
)

# 自带 Python 运行时：MoviePilot V3 的 pyproject 要求 requires-python >=3.14，
# 而 fnOS 应用中心只提供 python312，所以必须自带解释器（官方 Docker 镜像同样自带
# /opt/python）。运行时版本与打包产物必须一致，sites 原生变体也按它来挑。
PYTHON_VERSION = "3.14"
PYTHON_FULL_VERSION = "3.14.8"
# python-build-standalone 的发行版 tag 与资产命名（固定以保证构建可复现；
# 资源下架时改这两个常量即可，报错信息里会提示）
#
# PYTHON_VERSION（小版本，决定 sites 原生资源的 ABI 标签）与 PYTHON_FULL_VERSION
# （补丁号，决定实际下载的解释器）必须分开看：只有打补丁号才只动后者。
# 跨小版本（如 3.14 → 3.15）会改变 ABI 标签，上游 MoviePilot-Resources 必须已发布
# 对应的 sites.cpython-<小版本>-*.so，否则站点认证扩展下载不到、功能整体失效。
# 当前上游只有 cp311/cp312/cp313/cp314(/314t)，因此本包停在 3.14 系列。
PBS_TAG = "20261013"
PBS_REPO = "astral-sh/python-build-standalone"
PBS_ASSET = "cpython-" + PYTHON_FULL_VERSION + "+" + PBS_TAG + "-{abi}-unknown-linux-gnu-install_only_stripped.tar.gz"
PBS_ASSET_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}
# pyproject.toml 中的运行时依赖组（另见官方 Dockerfile 的 uv sync --group）
RUNTIME_GROUP = "runtime-standard"
# 目标系统 glibc 基线：fnOS 基于 Debian 12（bookworm），glibc 2.36。
# 用 uv 的 --python-platform 把 wheel 选择限制在该基线内，从源头杜绝
# "在 glibc 2.39 的 runner 上装到 manylinux_2_39 的 wheel、搬到 NAS 起不来"。
GLIBC_BASELINE = (2, 36)
UV_PLATFORM = {
    "amd64": f"x86_64-manylinux_{GLIBC_BASELINE[0]}_{GLIBC_BASELINE[1]}",
    "arm64": f"aarch64-manylinux_{GLIBC_BASELINE[0]}_{GLIBC_BASELINE[1]}",
}

# ---------------------------------------------------------------------------
# 上游 MoviePilot 版本 pin（唯一「集成的是哪份上游」的声明）
# ---------------------------------------------------------------------------
# 为什么写死 tag，而不是每次构建都去查 releases/latest：
#   同一个 tag 的包必须可复现。上游一发新版，重跑同一次构建就会悄悄换成新代码，
#   而 manifest / git tag 还写着旧版本 —— 于是出现「包名说 A、内容其实是 B」，
#   且这种错在发布后极难发现。pin 之后「取哪份源码」是确定的常量，
#   升级上游 == 改这一个常量（tools/bump_upstream.py 自动改，并同步 manifest）。
# 取不到该 tag（被删/改名）时才回退到 releases/latest，并打警告。
# 注意上游自己会用 `-N` 表示「同一版本的重新打包」（如 v3.0.10-1），
# 所以 tag 形态是 v3.x.y 或 v3.x.y-N，本仓库的 manifest.version 直接沿用该版本号。
UPSTREAM_REPO = "jxxghp/MoviePilot"
UPSTREAM_TAG = "v3.2.18"
# 前端仓库：发布 dist.zip 的 Release tag 由后端源码的 FRONTEND_VERSION 决定，
# 不跟随 UPSTREAM_TAG（后端 v3.0.10-1 重新打包时前端仍是 v3.0.10）。
UPSTREAM_FE_REPO = "jxxghp/MoviePilot-Frontend"

# 打进包的仓库源码目录（相对项目根），会被组装进 pkg/app 及 pkg/
SRC_DIRS = ["cmd", "config", "wizard"]
SRC_APP_DIRS = ["bin", "ui"]


def log(msg):
    print(msg)


# ---------------------------------------------------------------------------
# 平台与 fnpack 选择
# ---------------------------------------------------------------------------
def get_platform():
    s = platform.system().lower()
    if s.startswith("win"):
        return "windows"
    if s.startswith("darwin"):
        return "darwin"
    return "linux"


def get_platform_arch():
    m = platform.machine().lower()
    if m in ("aarch64", "arm64", "arm", "armv8l"):
        return "arm64"
    return "amd64"


def get_fnpack_url():
    plat = get_platform()
    if plat == "windows":
        arch = "amd64"
    elif plat == "darwin":
        arch = get_platform_arch()
    else:
        arch = "arm" if get_platform_arch() == "arm64" else "amd64"
    return f"https://static2.fnnas.com/fnpack/fnpack-{FNPACK_VERSION}-{plat}-{arch}"


def fnpack_bin_name():
    return "fnpack.exe" if get_platform() == "windows" else "fnpack"


# ---------------------------------------------------------------------------
# 版本读取
# ---------------------------------------------------------------------------
def get_app_version():
    """从 manifest 读取 version，避免与 manifest 不一致（唯一版本来源）"""
    manifest_file = PROJECT_DIR / "manifest"
    if not manifest_file.exists():
        log("错误: 未找到 manifest 文件")
        sys.exit(1)
    for line in manifest_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("version") and "=" in line:
            return line.split("=", 1)[1].strip()
    log("错误: manifest 中未找到 version 字段")
    sys.exit(1)


def get_runtime_pyver():
    """返回自带运行时的 Python 版本号，如 "314"。

    刻意**不再**从 manifest 的 install_dep_apps 读取：那声明的是 fnOS 提供的
    运行时（只有 python312），而本应用自带 Python 3.14 运行。sites 原生变体
    必须按自带版本挑，否则会选出 ABI 不匹配的 .so。
    """
    return PYTHON_VERSION.replace(".", "")


def get_frontend_version():
    """从后端 version.py 的 FRONTEND_VERSION 自动读取前端版本，保证前端版本与后端要求始终一致。

    后端 version.py 是 MoviePilot 后端版本与前端版本的"权威"来源，动态读取避免写死脱节。
    读取失败时回退到 v3.0.0。
    """
    version_file = MP_DIR / "version.py"
    try:
        if version_file.exists():
            for line in version_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("FRONTEND_VERSION") and "=" in line:
                    return line.split("=", 1)[1].strip().strip("'\"")
    except Exception as e:
        log(f"警告: 读取后端 version.py 失败，使用默认前端版本: {e}")
    return "v3.0.0"


def upstream_tag_exists(tag):
    """探测上游 tag 是否仍存在，返回 True / False / None（None = 探测本身失败，未知）。

    用 git/ref/tags/<tag> 而不是 releases/tags/<tag>：上游并非每个 tag 都发 Release，
    而 git ref 对轻量标签与附注标签都成立。只看 404 这一个确定性信号：403（限流）、
    超时、网络不通一律返回 None —— 不能把"查不到"当成"不存在"，否则限流时构建会
    悄悄回退到 releases/latest，正好破坏了 pin 的可复现性。
    """
    api_url = f"https://api.github.com/repos/{UPSTREAM_REPO}/git/ref/tags/{tag}"
    req = urllib.request.Request(api_url, headers={"User-Agent": "fnos-build"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        return None
    except Exception:
        return None


def get_backend_version():
    """返回要构建的上游后端 (ref, 是否为 tag)。

    1. UPSTREAM_TAG pin —— 默认路径，构建可复现（见该常量处的注释）
    2. releases/latest —— 仅当 pin 被上游**确定性地**删掉/改名（404）时兜底
    3. v3 分支        —— 连 API 都不可用时的最后退路

    注意：只有 404 才降级。限流/网络故障时坚持用 pin，因为「取不到最新版」远好过
    「静默换了源码却还叫旧版本号」。
    """
    if UPSTREAM_TAG:
        exists = upstream_tag_exists(UPSTREAM_TAG)
        if exists is not False:
            log(f"==> 后端上游 tag（pin）: {UPSTREAM_TAG}")
            return UPSTREAM_TAG, True
        log(f"警告: pin 的 tag {UPSTREAM_TAG} 在上游已不存在，回退到 releases/latest")
    try:
        api_url = f"https://api.github.com/repos/{UPSTREAM_REPO}/releases/latest"
        req = urllib.request.Request(api_url, headers={"User-Agent": "fnos-build"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = (data or {}).get("tag_name")
        if tag:
            log(f"警告: 未使用 pin，改用后端最新 release: {tag}（manifest 版本可能已脱节）")
            return tag, True
    except Exception as e:
        log(f"警告: 获取后端最新 release 失败，回退到 v3 分支: {e}")
    return "v3", False


# ---------------------------------------------------------------------------
# 下载（先直连 -> 加速降级）
# ---------------------------------------------------------------------------
def download(url, out_file, force=False):
    """下载顺序：先直连 -> 各加速前缀（按 PROXIES 顺序），任一成功即返回。

    先写 .part 临时文件、成功后原子改名：直接写目标文件时，中途失败的
    残缺文件会在下次构建被"已存在且非空"检查误判为完整产物。
    """
    out_file = Path(out_file)
    if out_file.exists() and out_file.stat().st_size > 0 and not force:
        return True
    tmp = out_file.with_name(out_file.name + ".part")
    urls = [url] + [f"{p}{url}" for p in PROXIES]
    for i, u in enumerate(urls):
        tag = "直连" if i == 0 else f"加速({PROXIES[i - 1]})"
        log(f"  [{tag}] {u}")
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "MoviePilot-fnOS-build"})
            with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as f:
                shutil.copyfileobj(resp, f)
            tmp.replace(out_file)
            return True
        except Exception as e:
            log(f"  {tag}失败，尝试下一个: {e}")
            try:
                tmp.unlink()
            except OSError:
                pass
    return False


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 下载后端源码
# ---------------------------------------------------------------------------
def fetch_moviepilot(force=False):
    mp_dir = MP_DIR
    # 缓存判断用 pyproject.toml：MoviePilot V3 起不再提供 requirements.txt，
    # 沿用旧判断会导致每次构建都重新下载一遍源码。
    if not force and (mp_dir / "pyproject.toml").exists():
        log("==> MoviePilot 源码已存在，跳过")
        return
    backend_ref, is_tag = get_backend_version()
    src_url = (f"https://github.com/{UPSTREAM_REPO}/archive/refs/tags/{backend_ref}.zip"
               if is_tag else
               f"https://github.com/{UPSTREAM_REPO}/archive/refs/heads/{backend_ref}.zip")
    log(f"==> 下载 MoviePilot 源码 [{backend_ref}] ...")
    if mp_dir.exists():
        shutil.rmtree(mp_dir)
    zip_path = BUILD_DIR / "moviepilot.zip"
    if not download(src_url, zip_path, force):
        log("下载 MoviePilot 源码失败")
        sys.exit(1)
    shutil.unpack_archive(str(zip_path), str(BUILD_DIR / "mp_src"))
    src = next((BUILD_DIR / "mp_src").iterdir())
    shutil.move(str(src), str(mp_dir))
    shutil.rmtree(str(BUILD_DIR / "mp_src"))
    for d in ("tests", "docs", ".github"):
        p = mp_dir / d
        if p.exists():
            shutil.rmtree(p)
    log("MoviePilot 源码就绪")


# ---------------------------------------------------------------------------
# 下载前端
# ---------------------------------------------------------------------------
def fetch_frontend(force=False):
    fe_dir = FE_DIR
    if not force and (fe_dir / "index.html").exists():
        log("==> 前端已存在，跳过")
        return
    frontend_tag = get_frontend_version()
    log(f"==> 下载 MoviePilot 前端 {frontend_tag} ...")
    if fe_dir.exists():
        shutil.rmtree(fe_dir)
    zip_path = BUILD_DIR / "frontend.zip"
    url = f"https://github.com/{UPSTREAM_FE_REPO}/releases/download/{frontend_tag}/dist.zip"
    if not download(url, zip_path, force):
        log("下载前端失败")
        sys.exit(1)
    fe_dir.mkdir(parents=True, exist_ok=True)
    shutil.unpack_archive(str(zip_path), str(fe_dir))
    # dist.zip 可能解压出 dist/ 子目录，提升到 frontend/
    dist_sub = fe_dir / "dist"
    if dist_sub.exists():
        for item in dist_sub.iterdir():
            shutil.move(str(item), str(fe_dir / item.name))
        shutil.rmtree(str(dist_sub))
    log("前端就绪")


# ---------------------------------------------------------------------------
# 下载 MoviePilot-Resources 资源包并同步到后端源码的站点资源目录
# MoviePilot V3 的 sites 模块（Cython 扩展 + user.sites 数据）不在主仓库里，
# 由 MoviePilot-Resources 单独分发。缺失会导致
# "No module named 'app.<...>.sites'"，后端在 import 阶段就崩，无法启动。
#
# 该目录随上游重构搬过家，写死任何一个都会在某天打出起不来的包：
#   app/helper            （早期 V3）
#   app/adapters/network
#   app/infrastructure
#   app/application/site  （>= 3.0.3，当前）
# 所以一律按"上游源码里实际存在哪个目录"来定位，顺序与上游
# app.adapters.system.update._resource_source_dir() 的查找顺序保持一致。
# ---------------------------------------------------------------------------
RESOURCE_FLAG = "v3"
RESOURCES_ZIP = "https://github.com/jxxghp/MoviePilot-Resources/archive/refs/heads/main.zip"
# 相对 app/ 的候选资源目录，按优先级从新到旧
RESOURCE_SUBDIRS = (
    ("application", "site"),
    ("infrastructure",),
    ("adapters", "network"),
    ("helper",),
)


def _resource_candidate_dirs(mp_dir):
    """返回后端源码里所有存在的候选资源目录（按优先级从新到旧）。"""
    app_dir = Path(mp_dir) / "app"
    found = []
    for parts in RESOURCE_SUBDIRS:
        candidate = app_dir
        for part in parts:
            candidate = candidate / part
        if candidate.is_dir():
            found.append(candidate)
    return found


def resolve_resource_dir(mp_dir, create=False):
    """定位后端源码应当接收资源包产物的目录。

    优先用上游源码里真实存在的最"新"目录；一个都找不到时以当前约定
    （app/application/site）为准 —— 此时源码多半还没解开，按新约定建目录
    不会把文件放错地方。
    """
    found = _resource_candidate_dirs(mp_dir)
    if found:
        return found[0]
    target = Path(mp_dir) / "app"
    for part in RESOURCE_SUBDIRS[0]:
        target = target / part
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def fetch_resources(force=False):
    helper_dir = resolve_resource_dir(MP_DIR, create=True)
    marker = helper_dir / f"user.sites.{RESOURCE_FLAG}.bin"
    if not force and marker.exists():
        log("==> 资源包已就绪，跳过")
        return
    log("==> 下载 MoviePilot-Resources 资源包 ...")
    zip_path = BUILD_DIR / "resources.zip"
    if not download(RESOURCES_ZIP, zip_path, force):
        log("下载资源包失败")
        sys.exit(1)
    extract_dir = BUILD_DIR / "resources_src"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    shutil.unpack_archive(str(zip_path), str(extract_dir))
    src_dir = extract_dir / "MoviePilot-Resources-main" / f"resources.{RESOURCE_FLAG}"
    if not src_dir.exists():
        log(f"资源包中未找到 resources.{RESOURCE_FLAG} 目录")
        sys.exit(1)
    helper_dir.mkdir(parents=True, exist_ok=True)
    copied = []
    for source in sorted(src_dir.iterdir()):
        if source.is_dir():
            continue
        shutil.copy2(str(source), str(helper_dir / source.name))
        copied.append(source.name)
    if not copied:
        log("资源目录中未找到可复制文件")
        sys.exit(1)
    shutil.rmtree(str(extract_dir))
    try:
        rel = helper_dir.relative_to(MP_DIR)
    except ValueError:
        rel = helper_dir
    log(f"资源同步完成，共 {len(copied)} 个文件到 {rel}")


# ---------------------------------------------------------------------------
# 自带 Python 运行时 + 依赖（实现安装时完全不联网，且不依赖 fnOS 的 Python 版本）
#
# 为什么自带解释器：MoviePilot V3 的 pyproject.toml 声明 requires-python >=3.14，
# 而 fnOS 应用中心只提供 python312。官方 docker/Dockerfile 的做法同样是自带
# /opt/python 与 /opt/venv。
#
# 为什么不用 venv：venv 的 bin/python 是指向基础解释器的符号链接，pyvenv.cfg 里
# 还写着构建机的绝对路径，打进包搬到 NAS 必然失效。这里直接把依赖装进自带解释器
# 的 site-packages —— python-build-standalone 的发行版是可重定位的（sys.prefix
# 由二进制位置推导），整个 app/python/ 目录搬到哪儿都能跑，安装时无需二次操作。
#
# 仅支持在 Linux/macOS 上准备 Linux 运行时；Windows 无法交叉准备。
# ---------------------------------------------------------------------------
PIP_MIRRORS = [
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://mirrors.cloud.tencent.com/pypi/simple/",
    "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "https://pypi.org/simple/",
]


def _size_mb(path):
    p = Path(path)
    if p.is_file():
        return p.stat().st_size / 1024 / 1024
    total = 0
    for dirpath, _, filenames in os.walk(p):
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return total / 1024 / 1024


def _site_packages_dir(venv_dir):
    sp = Path(venv_dir) / "lib"
    if get_platform() == "windows":
        sp = Path(venv_dir) / "Lib"
    if not sp.exists():
        return None
    for ver in sp.iterdir():
        s = ver / "site-packages"
        if s.exists():
            return s
    return None


def _log_site_packages_top(venv_dir, n=15):
    site = _site_packages_dir(venv_dir)
    if not site:
        return
    sizes = sorted(((_size_mb(c), c.name) for c in site.iterdir()), reverse=True)
    log(f"  site-packages 体积 top{n}:")
    for mb, name in sizes[:n]:
        log(f"    {mb:8.1f} MB  {name}")


def _remove_pkg_tests(venv_dir):
    """删除 site-packages 内各包自带的 tests/testing 目录，运行时不需要。"""
    removed = 0
    for dirpath, dirnames, _ in os.walk(venv_dir, topdown=True):
        keep = []
        for d in dirnames:
            if d in ("tests", "testing"):
                shutil.rmtree(os.path.join(dirpath, d), ignore_errors=True)
                removed += 1
            else:
                keep.append(d)
        dirnames[:] = keep
    log(f"==> 已移除 {removed} 个 tests/testing 目录")


def _strip_so_binaries(venv_dir):
    """strip 掉 .so 的调试符号。release wheel 常带大量调试段，去除后运行时无影响。"""
    strip = shutil.which("strip")
    if not strip:
        log("警告: 未找到 strip，跳过符号裁剪")
        return
    files = []
    for dirpath, _, filenames in os.walk(venv_dir):
        for f in filenames:
            if f.endswith(".so") or ".so." in f:
                files.append(os.path.join(dirpath, f))
    for i in range(0, len(files), 200):
        subprocess.run([strip, "--strip-unneeded", *files[i:i + 200]],
                       check=False, capture_output=True)
    log(f"==> 已 strip {len(files)} 个 .so 文件的调试符号")


def _ensure_uv():
    """返回 uv 可执行文件路径；没有就装到 .local-build/tools/uvvenv 里（不动系统环境）。"""
    uv = shutil.which("uv")
    if uv:
        log(f"==> 使用系统 uv: {uv}")
        return uv
    is_win = get_platform() == "windows"
    tool_venv = TOOLS_DIR / "uvvenv"
    uv_bin = tool_venv / ("Scripts/uv.exe" if is_win else "bin/uv")
    if uv_bin.exists():
        return str(uv_bin)
    py = shutil.which("python3") or sys.executable
    log("==> 安装 uv（用于按 uv.lock 安装依赖）...")
    subprocess.run([py, "-m", "venv", str(tool_venv)], check=True)
    pip = tool_venv / ("Scripts/pip.exe" if is_win else "bin/pip")
    for mirror in PIP_MIRRORS:
        host = mirror.split("//")[1].split("/")[0]
        r = subprocess.run([str(pip), "install", "--upgrade", "uv",
                            "-i", mirror, "--trusted-host", host],
                           capture_output=True, text=True)
        if r.returncode == 0 and uv_bin.exists():
            return str(uv_bin)
    log("错误: 安装 uv 失败（无法按 uv.lock 安装依赖）")
    sys.exit(1)


def fetch_python_runtime(target_arch, force=False):
    """下载并解出自带 Python 运行时，返回其根目录（含 bin/python3）。"""
    if get_platform() == "windows":
        log("警告: Windows 上无法准备 Linux Python 运行时，跳过自带运行时")
        return None
    abi = PBS_ASSET_ARCH.get(target_arch or "")
    if not abi:
        log(f"错误: 目标架构 {target_arch!r} 无法映射到 Python 运行时资产")
        sys.exit(1)

    if not force and (PYTHON_DIR / "bin" / "python3").exists():
        log("==> Python 运行时已就绪，跳过下载")
        return PYTHON_DIR

    asset = PBS_ASSET.format(abi=abi)
    # 资产名里的 "+" 必须编码成 %2B：GitHub 的 download 端点会把它当成空格，
    # 直连与代理转发都可能 404（API 返回的 browser_download_url 也是 %2B）。
    url = (f"https://github.com/{PBS_REPO}/releases/download/{PBS_TAG}/"
           f"{asset.replace('+', '%2B')}")
    log(f"==> 下载自带 Python 运行时 CPython {PYTHON_FULL_VERSION} ({abi}) ...")
    tar_path = BUILD_DIR / asset
    if not download(url, tar_path, force):
        log(f"下载 Python 运行时失败: {url}")
        log("     若该资源已下架，请更新 build.py 的 PBS_TAG / PYTHON_FULL_VERSION 常量")
        sys.exit(1)

    if PYTHON_DIR.exists():
        shutil.rmtree(PYTHON_DIR)
    extract = BUILD_DIR / "python_src"
    if extract.exists():
        shutil.rmtree(extract)
    shutil.unpack_archive(str(tar_path), str(extract))
    inner = extract / "python"
    if not inner.is_dir():
        log(f"错误: Python 运行时包结构异常（未找到 python/ 目录）: {tar_path}")
        sys.exit(1)
    shutil.move(str(inner), str(PYTHON_DIR))
    shutil.rmtree(extract, ignore_errors=True)
    log(f"==> Python 运行时就绪: {_size_mb(PYTHON_DIR):.1f} MB")
    return PYTHON_DIR


def export_lock_requirements(uv, mp_src):
    """把 uv.lock 导出成 requirements.txt 形式，作为依赖安装的唯一依据。

    用 --locked（与官方 Dockerfile 的 uv sync --locked 一致）：uv.lock 与
    pyproject.toml 不一致时直接报错，避免"锁文件漂移却静默装出另一套依赖"。

    用 --no-hashes：该清单同时会被打进包（app/mp/requirements.lock.txt），供 NAS 端
    走国内镜像在线补装时使用；带 hash 会让 pip 进入 require-hashes 模式，一旦镜像
    站提供的 wheel 与 PyPI 有字节差异（部分镜像会重打包）就会整体失败。镜像可靠性
    优先于校验强度 —— 主路径（自带运行时）根本不需要在线安装。
    """
    out = BUILD_DIR / "requirements.lock.txt"
    log(f"==> 从 uv.lock 导出锁定依赖清单（group={RUNTIME_GROUP}）...")
    cmd = [uv, "export", "--locked", "--no-emit-project",
           "--no-default-groups", "--group", RUNTIME_GROUP,
           "--no-hashes", "--format", "requirements-txt", "-o", str(out)]
    # 同样隔离 VIRTUAL_ENV / UV_PROJECT_ENVIRONMENT：它们会让 uv 误以为已有项目环境，
    # 从而把导出目标或解析平台换成别的东西。
    env = dict(os.environ)
    for k in ("VIRTUAL_ENV", "CONDA_PREFIX", "UV_PROJECT_ENVIRONMENT"):
        env.pop(k, None)
    r = subprocess.run(cmd, cwd=str(mp_src), capture_output=True, text=True, env=env)
    if r.returncode != 0 or not out.exists():
        log(f"错误: uv export 失败:\n{(r.stderr or r.stdout)[-1500:]}")
        sys.exit(1)
    lines = [ln for ln in out.read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    log(f"    已导出 {len(lines)} 条依赖")
    return out


def install_deps(python_dir, uv, req_file, no_build=False, python_platform=None):
    """把依赖装进自带解释器的 site-packages（不用 venv，保证目录可整体搬移）。

    默认**不**加 --no-build。一开始用它强制只用预编译 wheel，结果 CI 直接挂在
    anitopy 上：该包（以及 pinyin2hanzi）在 PyPI 上根本没有 wheel，只有 sdist，
    禁止构建会让解析直接失败。官方 Dockerfile 的 uv sync 同样没加 --no-build。

    允许构建带来的风险（在 runner 上现场编译出原生扩展、链接 glibc 2.39）由
    _audit_source_builds() 事后审计兜底：纯 Python 的本地构建放行，带 .so 的
    直接终止构建。想恢复"绝不构建"的严格模式可传 no_build=True。

    为什么必须 --no-deps（关键，踩过坑）：
    uv export 导出的是 uv.lock 的**完整传递闭包**，本不需要再次解析。而 uv pip
    install 默认会重新解析每个包的依赖，此时项目级的 [tool.uv] 设置
    （exclude-dependencies / conflicts）已经丢失 —— 实测就是它把 crcmod 又拉了回来：
    pyproject 明确排除了 oss2 对 crcmod 的依赖（改用 crcmod-plus），但重新解析时
    uv 又按 oss2 的元数据装上了真正的 crcmod。而 crcmod 是 sdist-only 且带 C 扩展，
    于是被现场编译成 .so，直接触发 glibc 风险。--no-deps 让安装严格以锁文件为准，
    既避免了这个问题，也让产物完全可复现。

    关于 --system：python-build-standalone 的 install_only 前缀没有 pyvenv.cfg，属于
    "系统式"环境，直觉上似乎必须加 --system。实测（uv 0.12.15）并非如此 —— 只要用
    --python 显式给出解释器，uv 就直接以该解释器自身的前缀为安装目标，日志为
    "Using Python 3.14.x environment at: <prefix>"，无需 --system。因此这里先按默认
    方式尝试，失败才退回 --system（真 venv 加 --system 会被 uv 拒绝，所以只能兜底）。
    """
    py = python_dir / "bin" / "python3"
    if not py.exists():
        py = python_dir / "bin" / "python"
    if not py.exists():
        log(f"错误: 自带解释器不存在: {python_dir}/bin/python3")
        sys.exit(1)

    base = [uv, "pip", "install", "--python", str(py)]
    if no_build:
        base.append("--no-build")
    if python_platform:
        base += ["--python-platform", python_platform]
    # --no-deps 是必须的，不是优化：详见下方 docstring 的"为什么必须 --no-deps"。
    base += ["--no-deps", "--no-cache", "-r", str(req_file)]
    attempts = [base, base + ["--system"]]

    # 隔离环境干扰：若调用方 shell 里带着 VIRTUAL_ENV，uv 可能优先采用它而不是
    # --python 指定的解释器，导致依赖被装到别处（甚至装到构建机上）。
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env.pop("CONDA_PREFIX", None)

    log("==> 安装 MoviePilot 依赖到自带运行时"
        f"（{'仅用预编译 wheel' if no_build else '优先 wheel，缺失时源码构建'}）...")
    err = ""
    for i, cmd in enumerate(attempts):
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if r.returncode == 0:
            log("==> 依赖安装完成")
            return
        err = r.stderr or r.stdout
        if i == 0 and "--system" in attempts[1]:
            log("    默认方式失败，加 --system 重试")
    log("错误: 依赖安装失败:")
    log(err[-2500:])
    sys.exit(1)


def _audit_wheel_glibc(python_dir, max_glibc=(2, 36)):
    """审计装好的 wheel 的 manylinux 基线，拦截"能装但起不来"的包。

    为什么需要这道检查：python-build-standalone 不自带 _manylinux 兼容策略模块，
    于是 pip / uv 按**运行主机**的 glibc 判定兼容上限。CI runner 是 ubuntu-24.04
    （glibc 2.39），而 fnOS 基于 Debian 12（glibc 2.36）—— 如果某个包提供了
    manylinux_2_39 的 wheel，runner 上会顺利装上，搬到 NAS 却会因
    "version `GLIBC_2.39' not found" 直接崩。wheel 标签里写着目标基线，
    在构建期读出来断言即可，比事后在 NAS 上猜要便宜得多。
    """
    site = _site_packages_dir(python_dir)
    if not site:
        log("警告: 未找到 site-packages，跳过 wheel glibc 审计")
        return
    limit = max_glibc[0] * 100 + max_glibc[1]
    bad, seen = [], 0
    for wheel in sorted(site.glob("*.dist-info/WHEEL")):
        try:
            text = wheel.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        seen += 1
        for tag in re.findall(r"^Tag:\s*(\S+)$", text, re.MULTILINE):
            m = re.search(r"manylinux_(\d+)_(\d+)", tag)
            if m and (int(m.group(1)) * 100 + int(m.group(2))) > limit:
                bad.append((wheel.parent.name, tag))
    if bad:
        log(f"错误: 以下 wheel 要求的 glibc 高于目标系统 {max_glibc[0]}.{max_glibc[1]}"
            "（fnOS / Debian 12），在 NAS 上会因找不到 GLIBC 符号而无法加载：")
        for name, tag in bad[:40]:
            log(f"    {name}  ->  {tag}")
        log("     处理办法：为该包指定 wheel 基线较老的版本（uv 的 --python-platform")
        log("     已经限制在 manylinux_2_36 以内，走到这里说明锁文件里有绕过该限制的来源），")
        log(f"     或确认目标系统 glibc 后调整 build.py 的 GLIBC_BASELINE / max_glibc。")
        sys.exit(1)
    log(f"==> wheel glibc 审计通过（{seen} 个包，基线均不高于 "
        f"{max_glibc[0]}.{max_glibc[1]}）")


def _installed_native_files(info_dir):
    """从 dist-info 的 RECORD 里挑出安装进去的原生扩展（.so）。"""
    rec = Path(info_dir) / "RECORD"
    if not rec.exists():
        return []
    out = []
    try:
        for line in rec.read_text(encoding="utf-8", errors="replace").splitlines():
            path = line.split(",")[0].strip()
            if path.endswith(".so") or ".so." in path:
                out.append(path)
    except OSError:
        pass
    return out


def _audit_source_builds(python_dir):
    """审计"从源码构建"的包，拦住在 runner 上现场编译出来的原生扩展。

    为什么不能 --no-build 一刀切：MoviePilot 有 anitopy、pinyin2hanzi 这类
    **纯 Python 的 sdist-only 依赖**（PyPI 上根本没有 wheel），禁止构建会直接
    让解析失败 —— CI 实测就挂在 anitopy 上。官方 Dockerfile 的 uv sync 也没加
    --no-build。所以这里改成"允许构建、事后审计"：

      * 纯 Python 的本地构建：无害，只记日志放行
      * 带 .so 的本地构建：危险。它链接的是构建机的 glibc（ubuntu runner 为 2.39），
        而 fnOS 基于 Debian 12（glibc 2.36），搬到 NAS 很可能因
        "version `GLIBC_2.39' not found" 崩溃 → 直接终止构建

    判定"本地构建"的依据：本地构建出的 wheel 标签是 cp314-cp314-linux_<arch>
    （不含 manylinux），而 PyPI 上的正规发行版一定带 manylinux / musllinux /
    none-any / macosx / win32 之类的标签。
    """
    site = _site_packages_dir(python_dir)
    if not site:
        log("警告: 未找到 site-packages，跳过源码构建审计")
        return
    released = re.compile(r"manylinux|musllinux|none-any|macosx|win_|win32|win_amd64|android|ios")
    pure, native = [], []
    for info in sorted(site.glob("*.dist-info")):
        wheel = info / "WHEEL"
        if not wheel.exists():
            continue
        try:
            text = wheel.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        tags = re.findall(r"^Tag:\s*(\S+)$", text, re.MULTILINE)
        if not tags or not any("linux_" in t for t in tags):
            continue
        if any(released.search(t) for t in tags):
            continue
        name = info.name.split("-")[0]
        sos = _installed_native_files(info)
        (native if sos else pure).append((name, tags[0], len(sos)))

    if pure:
        log(f"==> 本地源码构建（纯 Python，无害）：{', '.join(n for n, _, _ in pure)}")
    if native:
        log("错误: 以下依赖在构建机上从源码编译出了原生扩展（.so）：")
        for name, tag, n in native:
            log(f"    {name}  ->  {tag}（{n} 个 .so）")
        log("     它们链接的是构建机的 glibc（ubuntu runner 为 2.39），而 fnOS 基于")
        log("     Debian 12（glibc 2.36），搬到 NAS 很可能因 GLIBC_2.39 符号缺失而崩溃。")
        log("     处理办法：为该依赖指定含 cp314 manylinux wheel 的版本，或换成纯 Python 实现。")
        sys.exit(1)
    if not pure and not native:
        log("==> 源码构建审计通过（全部使用预编译 wheel）")


def _smoke_test(python_dir):
    """用自带解释器实际 import 关键依赖，验证装出来的环境真的能跑。

    CI runner 与目标 NAS 同架构（arm64 runner / amd64 runner），所以这里能直接
    执行该解释器。重点覆盖三类：纯 Python（fastapi/uvicorn）、Rust 扩展
    （pydantic_core）、C 扩展（sqlalchemy 的 C 加速）。失败即终止构建。
    """
    py = python_dir / "bin" / "python3"
    if not py.exists() or not os.access(str(py), os.X_OK):
        log(f"警告: 无法执行自带解释器（{py}），跳过依赖自检")
        return
    # anitopy 是 sdist-only 依赖（PyPI 无 wheel），带上它是为了验证"源码构建"
    # 这条新打通的路径确实产出了可导入的包，而不只是装上了文件。
    code = ("import fastapi, uvicorn, sqlalchemy, pydantic, pydantic_core, orjson, anitopy;"
            "print('SMOKE_OK')")
    r = subprocess.run([str(py), "-c", code], capture_output=True, text=True)
    if r.returncode != 0 or "SMOKE_OK" not in r.stdout:
        log("错误: 自带运行时依赖自检失败（关键依赖无法 import）:")
        log((r.stderr or r.stdout)[-1500:])
        sys.exit(1)
    ver = subprocess.run([str(py), "-V"], capture_output=True, text=True)
    log(f"==> 依赖自检通过（{(ver.stdout or ver.stderr).strip()}）")


def build_runtime(target_arch, force=False, no_build=False):
    """准备自带 Python 运行时并把 MoviePilot 依赖装进去。"""
    if get_platform() == "windows":
        log("警告: Windows 上无法准备 Linux 运行时，产物将不含依赖（安装时需在线安装）")
        return False
    if not (MP_DIR / "pyproject.toml").exists():
        log("错误: 缺少 MoviePilot 源码（pyproject.toml），无法准备依赖")
        sys.exit(1)

    marker = BUILD_DIR / ".runtime_ready"
    if not force and marker.exists() and (PYTHON_DIR / "bin" / "python3").exists():
        log("==> 自带运行时与依赖已就绪，跳过")
        return True

    uv = _ensure_uv()
    fetch_python_runtime(target_arch, force)
    req = export_lock_requirements(uv, MP_DIR)
    python_platform = UV_PLATFORM.get(target_arch) if target_arch else None
    install_deps(PYTHON_DIR, uv, req, no_build, python_platform)

    log(f"==> 依赖安装后体积: {_size_mb(PYTHON_DIR):.1f} MB")
    _log_site_packages_top(PYTHON_DIR)

    # 装完先验环境再裁剪：裁剪会动文件，出问题时应先看到"环境本身不完整"。
    _smoke_test(PYTHON_DIR)
    _audit_wheel_glibc(PYTHON_DIR)
    _audit_source_builds(PYTHON_DIR)

    log("==> 裁剪运行时：CPython 测试套件、各包 tests 目录、strip 符号 ...")
    _trim_runtime(PYTHON_DIR)
    _remove_pkg_tests(PYTHON_DIR)
    _strip_so_binaries(PYTHON_DIR)
    log(f"==> 运行时最终体积: {_size_mb(PYTHON_DIR):.1f} MB")

    # cmd/* 依赖 ${TRIM_APPDEST}/python 下的这几个路径，缺一个应用就起不来。
    # 打包前在这里断言，避免"CI 全绿但包里缺解释器"的历史问题重演。
    for rel in ("bin/python3", "bin/python", "lib/python3.14/site-packages"):
        if not (PYTHON_DIR / rel).exists():
            log(f"错误: 自带运行时缺少必要路径: python/{rel}")
            sys.exit(1)

    marker.write_text("ok", encoding="utf-8")
    log("自带运行时打包完成")
    return True


def _trim_runtime(python_dir):
    """裁剪自带运行时里运行时用不到的部分。

    只删 CPython 自带的测试套件（lib/pythonX.Y/test，几十 MB），无功能影响。

    刻意**保留**两样东西：
      - site-packages 与标准库的 __pycache__/*.pyc：它们由同一个自带解释器
        （PYTHON_FULL_VERSION）生成，magic 号必然匹配，留着能让应用首次启动免去重编译
        （langchain 之类动辄上千个模块，现场编译会让首次启动慢很多）。
        注意：一旦改动 PYTHON_FULL_VERSION，这里保留的 .pyc 就会与新解释器的 magic 号
        不匹配而全部失效，首次启动需重新编译；要保住这项优化必须在同一版本下重新构建。
      - .dist-info / .egg-info：importlib.metadata 靠它读包版本，删掉会让依赖
        自检与版本展示出错（旧版 _trim_venv 删过，是个坑）。
    """
    if not python_dir.exists():
        return
    removed = 0
    lib = python_dir / "lib"
    if lib.is_dir():
        for ver in lib.iterdir():
            t = ver / "test"
            if t.is_dir():
                shutil.rmtree(t, ignore_errors=True)
                removed += 1
    log(f"==> 运行时裁剪: 移除 {removed} 个 CPython 测试套件目录")


# ---------------------------------------------------------------------------
# fnpack
# ---------------------------------------------------------------------------
def fnpack_local_version(fnpack_bin):
    """读取 fnpack 二进制自报的版本号，读取失败返回 None。

    fnpack 没有 version 子命令，但**不带参数**运行时会在 banner 里打印
    "Version X.Y.Z"（1.2.3 / 1.3.4 都如此），据此判断缓存二进制是否过期。
    """
    try:
        proc = subprocess.run([str(fnpack_bin)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\bVersion\s+(\d+\.\d+\.\d+)", (proc.stdout or "") + (proc.stderr or ""))
    return m.group(1) if m else None


def ensure_fnpack(force=False):
    bin_name = fnpack_bin_name()
    fnpack_bin = TOOLS_DIR / bin_name
    # 缓存按版本号校验，而不是"存在且非空"就复用：TOOLS_DIR 里的二进制跨构建
    # 持久化，只看存在性会在升级 FNPACK_VERSION 后继续用旧版（1.2.3 不支持
    # --nosign），表现为改了常量却毫无效果。
    if fnpack_bin.exists() and fnpack_bin.stat().st_size > 0 and not force:
        cached = fnpack_local_version(fnpack_bin)
        if cached == FNPACK_VERSION:
            return fnpack_bin
        log(f"==> 缓存 fnpack 版本为 {cached or '未知'}，需要 {FNPACK_VERSION}，重新下载 ...")
        force = True
    log("==> 下载 fnpack ...")
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    if not download(get_fnpack_url(), fnpack_bin, force):
        log("下载 fnpack 失败")
        sys.exit(1)
    if get_platform() != "windows":
        fnpack_bin.chmod(0o755)
    return fnpack_bin


# ---------------------------------------------------------------------------
# 目标架构解析 + sites 二进制按架构过滤
# ---------------------------------------------------------------------------
# fpk 分架构构建（CI matrix amd64/arm64），资源包只需保留对应的一个变体
SITES_ABI = {"amd64": "x86_64", "arm64": "aarch64"}
# 允许裁剪的编译产物后缀：只删这些，sites.py 之类源码一律保留
SITES_BIN_SUFFIXES = (".so", ".pyd")


def resolve_target_arch(cli_arch=None):
    """确定 fpk 的目标 CPU 架构，返回 "amd64" / "arm64" / None。

    返回 None 表示"无法安全判定目标架构"，调用方应跳过一切按架构裁剪的逻辑
    （保留全部变体），宁可包大也不打出缺模块的坏包。

    - 显式 --arch 最优先（在 Linux/macOS 上为另一架构构建时必须显式指定）；
    - 否则取构建机架构：Linux/macOS 本地构建，架构通常与目标 NAS 一致；
    - Windows 上返回 None：fnpack 在 Windows 上产出的包并未与目标架构绑定
      （build.py 也无法交叉编译 Linux venv），构建机架构不能代表目标 NAS。
    """
    if cli_arch:
        return cli_arch
    if get_platform() == "windows":
        return None
    return get_platform_arch()


def _filter_sites_binaries(pkg_mp_dir, target_arch=None):
    """按目标架构过滤 MoviePilot-Resources 的 sites 编译产物。

    资源包内置 python311-314 × linux-amd64/aarch64/darwin + win 的全部变体
    （约 31M），而 NAS 运行时固定为 manifest install_dep_apps 指定的 Python
    版本、fpk 本就分架构构建，只需保留匹配的一个 .so，可减原始体积约 28M。
    只操作打包副本（pkg），.local-build/mp 缓存保持完整；资源包命名变更时
    跳过过滤并告警，宁可包大也不打出缺模块的坏包。

    target_arch 为 None（无法判定目标架构）时跳过过滤、保留全部变体。
    """
    helper = _resource_candidate_dirs(pkg_mp_dir)
    if not helper:
        return
    helper = helper[0]
    if not target_arch:
        log("警告: 未指定且无法判定目标架构，跳过 sites 裁剪（保留全部变体，包体较大但兼容）")
        return
    abi = SITES_ABI.get(target_arch)
    keep_name = f"sites.cpython-{get_runtime_pyver()}-{abi}-linux-gnu.so" if abi else ""
    if not keep_name or not (helper / keep_name).exists():
        log(f"警告: 未找到目标 sites 变体（{keep_name or '未知架构'}），跳过过滤")
        return
    removed = 0
    removed_mb = 0.0
    for f in sorted(helper.iterdir()):
        # 保留目标变体、.resource-compat 与 user.sites.*.bin 数据文件
        if f.name == keep_name or f.name == ".resource-compat" \
                or f.name.startswith("user.sites."):
            continue
        # 只删编译产物（.so/.pyd）；sites.py 等纯 Python 源码必须保留
        if f.name.startswith("sites.") and f.name.endswith(SITES_BIN_SUFFIXES):
            removed_mb += _size_mb(f)
            f.unlink()
            removed += 1
    log(f"==> sites 过滤: 目标架构 {target_arch}，保留 {keep_name}，"
        f"移除 {removed} 个变体（{removed_mb:.1f} MB）")


# ---------------------------------------------------------------------------
# 组装打包目录（参照 fnos-transmission）
# 在 .local-build/pkg/ 下组装干净的应用目录树，只含该进包的内容。
# 打包目录结构需与 manifest 约定一致：
#   pkg/
#     manifest, ICON.PNG, ICON_256.PNG, README.md
#     cmd/  config/  wizard/
#     app/
#       bin/  mp/  frontend/  python/  ui/
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 复制时保留符号链接（削减包体与解压写入量）
# ---------------------------------------------------------------------------
# 为什么需要它：shutil.copytree 默认 symlinks=False，会把符号链接**解引用**成
# 实体文件副本。自带 Python 运行时里 bin/python、bin/python3、
# lib/libpython3.14.so.1.0 等本来就是链接，解引用后包里出现多份内容完全相同的
# 大文件。实测（拆解 moviepilot-1.0.6.fpk 的 app.tgz，按 sha256 比对）：
#     bin/{python,python3,python3.14}  3 份 x 32.2MB  白占 64.4MB
#     lib/libpython3.14.so{,.1.0}      2 份 x 30.4MB  白占 30.4MB
# 合计约 93MB。这不是"按需解压"能省掉的 —— fnOS 装包时会整包解开写盘，
# 这些冗余字节每次更新都要白写一遍，而它们对运行没有任何贡献。
#
# 用 symlinks=True 保留链接后，tar 里只存一份实体 + 若干链接条目，
# 无论解压耗时还是解压后占用都同步下降。
def copy_tree_preserving_links(src, dst):
    """复制目录树并**保留符号链接**（而不是解引用成实体副本）。

    对运行时这类含链接的目录，必须用本函数而不是裸 copytree。
    """
    shutil.copytree(Path(src), Path(dst), dirs_exist_ok=True, symlinks=True)


def _audit_runtime_links(root):
    """审计打包后的运行时目录里的符号链接，拦截"离开包就断"的链接。

    为什么必须审计：symlinks=True 保留的链接若指向**包外**（最常见是构建机的
    绝对路径，如 /root/.local/share/uv/python/... 或 /home/runner/...），搬到 NAS
    后目标不存在，解释器或 .so 加载会直接失败 —— 而且这种包能装能起一部分，
    故障现场离构建机很远，极难定位。

    判定：链接目标若为绝对路径 -> 失败；若为相对路径但解析后落在 root 之外
    -> 失败；若为相对路径且指向 root 内 -> 通过（自包含，搬到哪儿都成立）。

    python-build-standalone 的发行版是可重定位的，其内部链接均为相对路径，
    正常情况下不会触发本审计；这里作为硬护栏，防止将来换发行版/换构建方式时
    静默打出坏包。
    """
    root = Path(root)
    if not root.exists():
        return
    links = 0
    bad = []
    for dirpath, dirnames, filenames in os.walk(root):
        # os.walk 默认不跟随符号链接目录，这里只需检查条目本身
        for name in list(dirnames) + list(filenames):
            p = Path(dirpath) / name
            if not p.is_symlink():
                continue
            links += 1
            target = os.readlink(p)
            # 绝对路径一律不安全：构建机上的绝对路径搬到 NAS 必然不存在。
            # 这里不能只用 os.path.isabs —— 它在 Windows 上不认 POSIX 风格的
            # "/home/runner/..."（会被判成相对路径）。构建产物面向 Linux NAS，
            # 因此额外按前导 "/" 判定，确保跨平台构建（本地 Windows 试跑 +
            # CI Linux 正式构建）都能拦住同一类坏链接。
            if os.path.isabs(target) or target.startswith("/"):
                bad.append((p, target, "绝对路径（指向构建机，搬到 NAS 必然失效）"))
                continue
            resolved = os.path.normpath(os.path.join(str(p.parent), target))
            try:
                Path(resolved).relative_to(root)
            except ValueError:
                bad.append((p, target, "相对链接逃出运行时目录（包内不完整）"))

    if bad:
        log(f"错误: 运行时目录含 {len(bad)} 个不安全的符号链接（解包后必然断链）：")
        for p, t, why in bad[:20]:
            log(f"    {p.relative_to(root)} -> {t}  [{why}]")
        log("     处理办法：确认构建用的运行时发行版是可重定位的（内部链接均为相对路径），")
        log("     或改回不保留链接（会增大包体，但功能正确）。")
        sys.exit(1)
    log(f"==> 运行时符号链接审计通过（{links} 个链接，全部为包内相对链接）")


# ---------------------------------------------------------------------------
# 包内 manifest 的 platform 声明（按目标架构填写）
# ---------------------------------------------------------------------------
# fnOS 的 manifest 用 platform 表示「这一份包」支持哪些架构，合法取值只有
# x86 / arm / all（不填时平台按 x86 处理；旧字段 arch 已废弃）：
#     x86  —— 仅 x86_64 设备
#     arm  —— 仅 aarch64（ARM64）设备
#     all  —— 一份包同时支持两种设备
# 本应用自带**按架构编译**的 CPython 运行时与原生依赖（sites 的 .so、
# pydantic-core / orjson / lxml 等 wheel），CI 也是 amd64 / arm64 各打一份，
# 每份包的真实适用范围只有一种架构。若仍然声明 all，审核侧看到的是「一份包
# 支持两种架构」，与包里只有单一架构二进制的事实不符（官方 FAQ 明确说明：
# 填 all 不会自动兼容两种架构，需分别在对应架构上验证），装机时应用中心也
# 不会按真实架构筛选。
# 因此组装 pkg 时按 target_arch 改写这一行。**只改 pkg 副本**，仓库里那份
# manifest 始终不动 —— 这样中途失败也不会留下「platform = arm」脏值，不需要
# 「改完再还原」的步骤（还原漏一次，下一次构建就会把脏值当成原始值）。
PLATFORM_BY_ARCH = {"amd64": "x86", "arm64": "arm"}
MANIFEST_PLATFORMS = ("x86", "arm", "all")
# 行首键名 + 等号（保留原对齐空白），只替换等号右侧到行尾的取值。
# 末尾的 \r? 单独成组：Windows 上 core.autocrlf=true 时工作区这份 manifest 是
# CRLF（打包给 fnOS 的是 Linux CI 的 LF 版本），两种行尾都要能改且不破坏行尾。
MANIFEST_PLATFORM_RE = re.compile(r"(?m)^([ \t]*platform[ \t]*=[ \t]*)([^\r\n]*)(\r?)$")


def read_manifest_platform(text):
    """从 manifest 文本里取 platform 取值，没有该行时返回空串。"""
    m = MANIFEST_PLATFORM_RE.search(text)
    return m.group(2).strip() if m else ""


def write_pkg_manifest_platform(pkg_dir, target_arch):
    """把打包副本（pkg/manifest）的 platform 改成目标架构对应的取值。

    只读写 pkg 目录下的副本；项目根那份 manifest 不在此函数的可达路径里。
    target_arch 为 None（Windows 本地构建，无法判定目标 NAS 架构）时保留原声明：
    这种包保留了全部 sites 变体，与 all 相符，但它不含自带运行时，只用于本地
    试装，不作为发布/送审产物。
    """
    manifest = Path(pkg_dir) / "manifest"
    if not manifest.exists():
        log("错误: 打包目录缺少 manifest，无法写 platform 声明")
        sys.exit(1)

    with open(manifest, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    current = read_manifest_platform(text)

    if target_arch is None:
        log(f"警告: 未判定目标架构，包内 platform 保留原声明（{current or '未填写'}）。"
            f"该包保留全部 sites 变体，仅用于本地试装；发布/送审请显式 --arch。")
        return current

    value = PLATFORM_BY_ARCH.get(target_arch)
    if value is None:
        log(f"错误: 未知目标架构 {target_arch}，platform 只能按 "
            f"{' / '.join(sorted(PLATFORM_BY_ARCH))} 填写")
        sys.exit(1)
    if value not in MANIFEST_PLATFORMS:
        log(f"错误: platform 取值 {value} 不在 {' / '.join(MANIFEST_PLATFORMS)} 之内")
        sys.exit(1)

    new_text, hits = MANIFEST_PLATFORM_RE.subn(
        lambda m: m.group(1) + value + m.group(3), text)
    if hits > 1:
        log(f"错误: 打包副本的 manifest 里有 {hits} 行 platform，无法确定改哪一行")
        sys.exit(1)
    if hits == 0:
        # manifest 缺这一行时补在末尾：fnpack 按行解析键值，位置不影响语义。
        # 键名列宽与仓库 manifest 现有的对齐方式一致（等号在第 22 列）；
        # 行尾跟随文件本身（LF / CRLF），不制造混合行尾。
        nl = "\r\n" if "\r\n" in text else "\n"
        new_text = (text.rstrip("\r\n") + nl + "platform" + " " * 14
                    + f"= {value}" + nl)
        log("警告: 原 manifest 没有 platform 行，已在打包副本末尾补写")

    with open(manifest, "w", encoding="utf-8", newline="") as f:
        f.write(new_text)

    if current == value:
        log(f"==> 包内 platform 声明: {value}（目标架构 {target_arch}，与原声明一致）")
    else:
        log(f"==> 包内 platform 声明: {current or '未填写'} -> {value}（目标架构 {target_arch}）")
    return value


def prepare_pkg(include_runtime, target_arch=None):
    """把仓库源码 + 构建产物组装到 .local-build/pkg/，返回 pkg 目录。"""
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR)
    pkg_app = PKG_DIR / "app"

    # 排除字节码缓存：__pycache__/*.pyc 是构建机产物，跨 Python 版本无效，
    # 还会把 cpython-38 之类的陈旧字节码打进包（运行时由解释器自行重建）。
    ignore_junk = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")

    # 1. 仓库源码目录（cmd/config/wizard）
    for sub in SRC_DIRS:
        src = PROJECT_DIR / sub
        if src.exists():
            shutil.copytree(src, PKG_DIR / sub, dirs_exist_ok=True, ignore=ignore_junk)

    # 2. 仓库 app 源码（bin/ui）与构建产物（mp/frontend）组装到 pkg/app/
    #    注意：app 源码要复制（保留项目根），构建产物用 copy（保留 .local-build 缓存供复用）
    for sub in SRC_APP_DIRS:
        src = PROJECT_DIR / "app" / sub
        if src.exists():
            shutil.copytree(src, pkg_app / sub, dirs_exist_ok=True, ignore=ignore_junk)

    for sub, src_dir in [("mp", MP_DIR), ("frontend", FE_DIR)]:
        if src_dir.exists():
            shutil.copytree(src_dir, pkg_app / sub, dirs_exist_ok=True, ignore=ignore_junk)
        else:
            log(f"警告: 缺少构建产物 app/{sub}，打包可能不完整")
    _filter_sites_binaries(pkg_app / "mp", target_arch)

    # 3. 自带 Python 运行时 + 依赖。cmd/* 以 ${TRIM_APPDEST}/python 作为解释器根，
    #    所以这里**不能**套 ignore_junk —— 标准库与 site-packages 的 .pyc 由同一个自带
    #    解释器（PYTHON_FULL_VERSION）生成，留着能让首次启动免去重编译。
    #
    #    必须 symlinks=True（见 copy_tree_preserving_links 的说明）：运行时里
    #    bin/python、bin/python3、lib/libpython3.14.so.1.0 等原本都是**符号链接**，
    #    默认的 symlinks=False 会把它们解引用成实体副本。实测打进包的 app.tgz 里
    #    因此出现了 3 份完全相同的 32.2MB python 解释器（sha256 一致）与 2 份
    #    libpython3.14.so，白占约 93MB —— 这些字节在应用中心每次装包更新时都要
    #    被重新解压写入一遍，是纯粹的浪费。
    if include_runtime and PYTHON_DIR.exists():
        copy_tree_preserving_links(PYTHON_DIR, pkg_app / "python")
        _audit_runtime_links(pkg_app / "python")
    elif include_runtime:
        log("警告: 缺少自带 Python 运行时 app/python，安装时将退回 fnOS python312 在线装依赖")

    # 4. 锁定依赖清单随包分发：NAS 端在线补装时用它（上游 V3 已无 requirements.txt）
    lock = BUILD_DIR / "requirements.lock.txt"
    if lock.exists() and (pkg_app / "mp").is_dir():
        shutil.copy2(lock, pkg_app / "mp" / "requirements.lock.txt")

    # 5. 顶层文件
    for f in ["manifest", "ICON.PNG", "ICON_256.PNG", "README.md"]:
        src = PROJECT_DIR / f
        if src.exists():
            shutil.copy2(src, PKG_DIR / f)

    # 6. manifest 的 platform 按目标架构填写（分架构包只声明自己那一种架构，
    #    审核与装机都据此判定适用范围）。只写 pkg 副本，仓库 manifest 不动。
    write_pkg_manifest_platform(PKG_DIR, target_arch)

    _report_pkg_write_cost(PKG_DIR)

    log(f"==> 打包目录已组装: {PKG_DIR}")
    return PKG_DIR


def _report_pkg_write_cost(pkg_dir):
    """统计并打印打包目录的"解压写入代价"，并拦截符号链接被解引用的回归。

    为什么要专门统计：应用中心装包更新时，fnOS 会把整包解压写入 TRIM_APPDEST，
    生命周期脚本无法干预（install_init 在解压前跑、install_callback 在解压后跑，
    包写入发生在两者之间）。所以"装包更新慢"只能靠减小包本身的规模来改善。

    ★ 关键实测结论：**文件数才是瓶颈，字节数几乎不重要。**
      在真实 tar.gz 解压路径上做对照（同样解压到磁盘）：
          34,000 个文件 / 7.1MB  -> 19.6s
             340 个文件 / 7.1MB  ->  0.21s   （文件数 1/100，字节不变，快约 90 倍）
          34,000 个文件 / 0.7MB  -> 约 20s    （字节 1/10，文件数不变，基本不变）
      独立复核的受控矩阵同样印证：文件数 ×10 -> 耗时 +6.3~6.5s；体积 ×10 -> 仅 +0.4~0.7s。
      原因：每个文件都要一次 inode 创建 + 元数据写 + close，这个固定成本远大于字节写入。
      所以**优化要盯文件数，不要盯 MB** —— 本函数因此同时打印两者。

    已知的文件数大头（无法在安全前提下消除，记录在此避免重复调研）：
      lark_oapi 一个包就占 11,112 个文件（全包 34,689 的 32%），却只占 2.6% 体积。
      它自带飞书 OpenAPI 全部 58 个业务域，宿主只用 im.v1 与 cardkit.v1。
      但**按目录裁剪必然失败**：lark_oapi/__init__.py 是 `from .api import *`，
      api/__init__.py 有 57 行 eager 的 `from . import <域>`，client.py 另有 57 条
      service 导入（每类 3 处使用点）。删任一域 -> `import lark_oapi` 直接 ImportError。
      要生效需改写第三方源码约 112 条导入 + 165 处引用（等于 fork lark-oapi，上游
      bump 即静默失配），或把域打 zip 靠 .pth/sitecustomize 注入 sys.path（未经真机验证）。
      两者风险与收益都不成比例，故不采纳。详见 README「未能实施」一节。

    回归护栏：如果 python/ 下不存在任何符号链接，说明 copytree 又把链接解引用成了
    实体副本（历史上确实如此：bin/{python,python3,python3.14} 三份 32.2MB 完全相同，
    lib/libpython3.14.so 与其 .1.0 两份完全相同，合计白占约 93MB）。这里直接告警，
    避免以后有人把 symlinks=True 去掉却没人发现。
    """
    pkg_dir = Path(pkg_dir)
    total_bytes = 0
    total_files = 0
    per_top = {}
    for dirpath, dirnames, filenames in os.walk(pkg_dir):
        for name in filenames:
            p = Path(dirpath) / name
            try:
                st = p.lstat()
            except OSError:
                continue
            # 符号链接本身几乎不占写入量，按链接长度计；不跟随，避免重复计入目标
            size = st.st_size if not p.is_symlink() else 0
            total_bytes += size
            total_files += 1
            rel = p.relative_to(pkg_dir)
            top = rel.parts[0] if len(rel.parts) > 1 else "(顶层文件)"
            b, f = per_top.get(top, (0, 0))
            per_top[top] = (b + size, f + 1)

    log("==> 打包写入代价（fnOS 解压时要写盘的总量，直接影响装包更新耗时）：")
    for top, (b, f) in sorted(per_top.items(), key=lambda kv: -kv[1][0])[:8]:
        pct = (b / total_bytes * 100) if total_bytes else 0
        log(f"    {b / 1024 / 1024:9.1f} MB {pct:5.1f}%  {f:7d} 个文件  {top}")
    log(f"    合计 {total_bytes / 1024 / 1024:.1f} MB / {total_files} 个文件")

    # 符号链接回归检查（仅对含运行时的包有意义）
    py_dir = pkg_dir / "python"
    if py_dir.is_dir():
        links = sum(1 for dp, _, fs in os.walk(py_dir)
                    for f in fs if os.path.islink(os.path.join(dp, f)))
        if links == 0:
            log("警告: python/ 下没有任何符号链接，说明运行时里的链接被解引用成了实体副本。")
            log("      这会让包体平白增大（实测约 93MB），而应用中心每次装包都要多写这些字节。")
            log("      检查 prepare_pkg 是否仍然用 copy_tree_preserving_links 复制运行时。")
        else:
            log(f"==> 运行时符号链接保留正常（{links} 个），未产生多余副本")


# ---------------------------------------------------------------------------
# 开发者证书签名（提交应用中心上架必需）
# ---------------------------------------------------------------------------
# 官方口径（developer.fnnas.com「应用签名」「fnpack」）：
#   - 上架必须提交**用当前开发者证书签名**的 .fpk；`--nosign` 包只能本地调试，
#     开发者中心明确不接受无签名/证书无效/证书不属于当前开发者的包；
#   - 证书由开发者中心签发（上传 CSR 换 .crt），一个开发者同时只有一张、一年
#     有效；过期或注销后要重新生成私钥 + CSR 申请，再把新证书导入；
#   - fnpack 打包时自动生成 META-INF/{signature.json,checksums.json,developer.crt}，
#     不需要手工创建或修改。
# 签名覆盖包内每个文件的 sha256（checksums.json）与该清单的 RSA-SHA256 签名，
# 所以**打包后改写归档 = 签名作废**：补可执行位、删包内文件、重压 app.tgz 都不行
# （应用中心会判「安装文件校验失败」）。这条约束决定了下面的 Windows 分支。
SIGNATURE_DIR = "META-INF"
SIGNATURE_FILES = ("signature.json", "checksums.json", "developer.crt")
# CI 用 secrets 写两个临时文件，再把路径放进这两个环境变量（语义与 --key/--cert 相同）
SIGNING_ENV = ("FNPACK_KEY", "FNPACK_CRT")
# 证书到期前多少天开始告警。证书一年有效，过期后旧包不能提交上架，而
# "构建全绿、上架被拒"是最难查的一类失败，所以提前在构建日志里喊出来。
CERT_EXPIRY_WARN_DAYS = 30


def _fnpack_output(fnpack_bin, *args):
    """跑一条 fnpack 子命令，返回 stdout+stderr（失败不抛，调用方自己判）。"""
    try:
        proc = subprocess.run([str(fnpack_bin), *args],
                              capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "") + (proc.stderr or "")


def fnpack_supports_signing(fnpack_bin):
    """fnpack 1.3.x 才有签名参数；1.2.x 既不签名也不认 --nosign。"""
    help_text = _fnpack_output(fnpack_bin, "build", "--help")
    return "--nosign" in help_text and "--key" in help_text


def parse_cert_status(text):
    """解析 `fnpack cert status` 的可读输出。

    返回 dict(ready, subject, not_after, fingerprint, cert_file, raw)：
      ready       -- 是否已导入可用证书（输出里出现 ready）
      not_after   -- 到期日（datetime.date），解析不出来为 None
      fingerprint -- 证书 SHA256 指纹，去掉冒号转小写（与 PEM 解出的 DER 摘要对齐）
    刻意不引入密码学库：解析的是 fnpack 自己的输出，字段缺失就退化成 None，
    证书有效性的判定仍由 fnpack 在 import/build 时负责。
    """
    info = {"ready": False, "subject": "", "not_after": None,
            "fingerprint": "", "cert_file": "", "raw": text}
    low = (text or "").lower()
    # 1.3.4 未导入证书时输出 "Developer certificate is not configured."；
    # 同时防一手 "not ready" 之类措辞，避免把"没准备好"误判成 ready。
    if "ready" not in low or "not configured" in low or "not ready" in low:
        return info
    info["ready"] = True

    m = re.search(r"(?m)^\s*CN:\s*(.+?)\s*$", text)
    if m:
        info["subject"] = m.group(1)
    m = re.search(r"(?m)^\s*Not After:\s*(\d{4}-\d{2}-\d{2})", text)
    if m:
        try:
            info["not_after"] = date.fromisoformat(m.group(1))
        except ValueError:
            info["not_after"] = None
    m = re.search(r"(?m)^\s*SHA256:\s*([0-9A-Fa-f:]{40,})", text)
    if m:
        info["fingerprint"] = m.group(1).replace(":", "").lower()
    m = re.search(r"(?m)^\s*Cert:\s*(.+?)\s*$", text)
    if m:
        info["cert_file"] = m.group(1)
    return info


def read_local_cert(fnpack_bin):
    """读本机 `fnpack cert import` 导入的证书状态。"""
    return parse_cert_status(_fnpack_output(fnpack_bin, "cert", "status"))


def import_signing_material(fnpack_bin, key_path, cert_path):
    """把私钥/证书导入本机 fnpack 证书库（等价于手动跑一次 fnpack cert import）。

    统一走"导入 + 读 status"，而不是给 build 传 --key/--cert：导入后
    `fnpack cert status` 会给出主体、到期日、指纹，构建时才能据此告警；否则得
    自己解析 X.509，白白多一层依赖。导入是覆盖式、幂等的，CI 里也在临时 $HOME
    下做，没有副作用。
    """
    log("==> 导入开发者证书（fnpack cert import）...")
    out = _fnpack_output(fnpack_bin, "cert", "import",
                         "-key", str(key_path), "-crt", str(cert_path))
    info = read_local_cert(fnpack_bin)
    if not info["ready"]:
        log("错误: 证书导入失败，fnpack 输出如下：")
        log((out or "").strip() or "(无输出)")
        sys.exit(2)
    return info


def resolve_signing(fnpack_bin, mode="auto", key_arg=None, cert_arg=None):
    """决定这次打包签不签名，返回 dict(args, signed, reason, cert)。

    mode:
      auto   -- 有可用证书就签（默认）；没有就退回 --nosign 并说明原因
      sign   -- 必须签，否则报错退出（发布前用它，避免"以为签了其实没签"）
      nosign -- 明确不签，仅本地调试用
    key_arg/cert_arg 缺省时读环境变量 FNPACK_KEY / FNPACK_CRT（CI 把 secrets
    写成临时文件后指过来）；给了就先导入本机证书库，再用它签名。
    """
    if not fnpack_supports_signing(fnpack_bin):
        if mode == "sign":
            log(f"错误: 当前 fnpack（{FNPACK_VERSION}）不支持签名参数，无法出签名包")
            sys.exit(2)
        return {"args": [], "signed": False, "cert": None,
                "reason": "该 fnpack 版本没有签名功能，产物必然未签名"}

    key_arg = (key_arg or os.environ.get(SIGNING_ENV[0], "")).strip()
    cert_arg = (cert_arg or os.environ.get(SIGNING_ENV[1], "")).strip()
    if bool(key_arg) != bool(cert_arg):
        log("错误: 私钥与证书必须成对提供（--key/--cert 或环境变量 "
            + " / ".join(SIGNING_ENV) + "）")
        sys.exit(2)

    if key_arg and cert_arg:
        for label, path in (("私钥", key_arg), ("证书", cert_arg)):
            if not Path(path).is_file():
                log(f"错误: {label}文件不存在: {path}")
                sys.exit(2)
        cert = import_signing_material(fnpack_bin, key_arg, cert_arg)
    else:
        cert = read_local_cert(fnpack_bin)

    if mode == "nosign":
        return {"args": ["--nosign"], "signed": False, "cert": cert,
                "reason": "显式 --nosign：产物不带签名，仅本地调试（应用中心拒收）"}

    if not cert["ready"]:
        if mode == "sign":
            log("错误: 要求签名，但本机没有可用的开发者证书。")
            log("      先到开发者中心申请证书（上传 CSR 换 developer.crt），再执行：")
            log("        fnpack cert import -key <developer.key> -crt <developer.crt>")
            log("      或给 build.py 传 --key/--cert，或把路径写进环境变量 "
                + " / ".join(SIGNING_ENV) + "。")
            sys.exit(2)
        return {"args": ["--nosign"], "signed": False, "cert": cert,
                "reason": "本机未导入开发者证书 → 退回未签名包（要上架请先 fnpack cert import）"}

    if get_platform() == "windows":
        # 已签名就不能再改归档，而 Windows 上 fnpack 写的是 0666：自带运行时
        # app/python/bin/python3 没有可执行位，装到 NAS 上 cmd/lib.sh 的 [ -x ]
        # 探测会失败（包能装、起不来）；补可执行位又会改变 app.tgz 的 sha256、
        # 让签名作废。两个约束互斥，所以签名包只能在 Linux/macOS（CI）上出。
        if mode == "sign":
            if os.environ.get("FNPACK_ALLOW_WINDOWS_SIGN") != "1":
                log("错误: Windows 上打不出可用的签名包。")
                log("      原因：签名覆盖包内每个文件的 sha256，签完不能再改归档；而 fnpack")
                log("      在 Windows 上把文件写成 0666，app/python/bin/python3 没有可执行位，")
                log("      NAS 上 cmd/lib.sh 的 [ -x ] 探测会失败（能装、起不来）；补可执行位")
                log("      又会破坏签名。请在 Linux 上构建：CI（ubuntu runner）或 WSL，")
                log("      命令与本地完全一致。若只想验证签名链路，设 FNPACK_ALLOW_WINDOWS_SIGN=1。")
                sys.exit(2)
            log("警告: FNPACK_ALLOW_WINDOWS_SIGN=1 —— 在 Windows 上强行签名。")
            log("      该包内文件为 0666、缺可执行位，只能用于验证签名链路，别安装、别提交。")
            return {"args": [], "signed": True, "cert": cert,
                    "reason": "Windows 强制签名（FNPACK_ALLOW_WINDOWS_SIGN=1，产物不可安装）"}
        return {"args": ["--nosign"], "signed": False, "cert": cert,
                "reason": "Windows 上 fnpack 写 0666，签名包会缺可执行位 → 退回未签名包"
                          "（发布/送审请在 Linux 或 CI 构建）"}

    return {"args": [], "signed": True, "cert": cert,
            "reason": "使用本机已导入的开发者证书签名"}


def _pem_der_sha256(pem_bytes):
    """证书 PEM 的 DER 摘要（等于 `fnpack cert status` 里的 SHA256 指纹）。"""
    body = b"".join(line for line in pem_bytes.splitlines()
                    if not line.startswith(b"-----"))
    return hashlib.sha256(base64.b64decode(body)).hexdigest()


def inspect_fpk(fpk_path):
    """检查 .fpk 里的签名与校验清单，返回 dict(signed, problems, cert_sha256, files)。

    - 三件套齐全才算签名包；
    - checksums.json 里每个文件的 sha256 与实际内容逐个比对（签名签的就是这些
      哈希，任何"打包后改归档"的后处理都会在这里露馅）；
    - 不校验 RSA 签名本身：那需要复刻 fnpack 的签名载荷规范，构建脚本不该复制
      一份官方实现，真正的验签交给应用中心/开发者中心。
    """
    result = {"signed": False, "problems": [], "cert_sha256": "", "files": 0}
    try:
        with tarfile.open(fpk_path, "r:gz") as tar:
            members = {m.name: m for m in tar.getmembers()}
            if f"{SIGNATURE_DIR}/signature.json" not in members:
                return result
            result["signed"] = True
            missing = [f for f in SIGNATURE_FILES
                       if f"{SIGNATURE_DIR}/{f}" not in members]
            if missing:
                result["problems"].append(
                    "签名文件不全，缺 "
                    + ", ".join(f"{SIGNATURE_DIR}/{f}" for f in missing))
                return result

            cert_pem = tar.extractfile(f"{SIGNATURE_DIR}/developer.crt").read()
            result["cert_sha256"] = _pem_der_sha256(cert_pem)
            signature = json.loads(
                tar.extractfile(f"{SIGNATURE_DIR}/signature.json").read())
            if (signature.get("certificate_sha256") or "").lower() != result["cert_sha256"]:
                result["problems"].append(
                    "signature.json 记录的证书指纹与包内 developer.crt 不一致")

            checksums = json.loads(
                tar.extractfile(f"{SIGNATURE_DIR}/checksums.json").read())
            for item in checksums.get("files", []):
                name = item.get("path", "")
                want = (item.get("sha256") or "").lower()
                member = members.get(name)
                if member is None:
                    result["problems"].append(f"checksums.json 列了 {name}，包里却没有")
                    continue
                digest = hashlib.sha256()
                stream = tar.extractfile(member)
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                result["files"] += 1
                if digest.hexdigest() != want:
                    result["problems"].append(
                        f"{name} 的 sha256 与 checksums.json 不符（打包后被改过）")
    except (OSError, tarfile.TarError, ValueError) as exc:
        result["problems"].append(f"解包 .fpk 失败: {exc}")
    return result


def check_bundled_runtime_exec(fpk_path):
    """自带解释器在包里必须真的可执行；返回问题描述，没问题返回空串。

    专拦"Windows 上构建的包"：文件是 0666，能装不能跑（cmd/lib.sh 用 [ -x ]
    探测 app/python/bin/python3）。正常 Linux 构建是 0755，通过。
    """
    try:
        with tarfile.open(fpk_path, "r:gz") as outer:
            inner = outer.extractfile("app.tgz")
            if inner is None:
                return "包内没有 app.tgz"
            with tarfile.open(fileobj=inner, mode="r|gz") as app:
                for member in app:
                    if member.name == "python/bin/python3":
                        if not member.mode & 0o111:
                            return (f"app/python/bin/python3 权限为 {oct(member.mode)}，"
                                    f"缺可执行位（应用装上也起不来）")
                        return ""
    except (OSError, tarfile.TarError) as exc:
        return f"检查自带解释器失败: {exc}"
    return "包内找不到 app/python/bin/python3"


def report_signing(fpk_path, signing, include_runtime):
    """构建产物出炉后复核签名，把证书主体/到期日写进日志；不合规就退非零。"""
    info = inspect_fpk(fpk_path)
    problems = list(info["problems"])
    cert = signing.get("cert") or {}

    if signing["signed"]:
        if not info["signed"]:
            problems.append("要求签名，但包内没有 META-INF/signature.json")
        elif cert.get("fingerprint") and info["cert_sha256"] != cert["fingerprint"]:
            problems.append("包内签名证书与本次使用的开发者证书不是同一张")
    elif info["signed"]:
        log("注意: 本应未签名，但包里带了 META-INF 签名（检查 --nosign 是否生效）")

    if info["signed"]:
        log(f"==> 签名检查: META-INF 三件套齐全，{info['files']} 个文件的 sha256 "
            f"与 checksums.json 一致")
        log(f"    签名证书  : {cert.get('subject') or '（未知，见 fnpack cert status）'}")
        not_after = cert.get("not_after")
        if not_after:
            left = (not_after - date.today()).days
            log(f"    证书到期  : {not_after}（剩 {left} 天）")
            if left < 0:
                problems.append("开发者证书已过期，签名包不能提交应用中心")
            elif left <= CERT_EXPIRY_WARN_DAYS:
                log(f"警告: 开发者证书只剩 {left} 天。到期前请到开发者中心重新签发"
                    f"（新私钥 + 新 CSR → 新证书 → fnpack cert import），"
                    f"过期后旧证书签的包不能提交上架。")
    else:
        log("==> 签名检查: 未签名包 —— 只能手动安装，不能提交应用中心上架")

    # Windows 产物不做可执行位检查：已知是 0666，resolve_signing 已在签名路径拦住
    if include_runtime and get_platform() != "windows":
        problem = check_bundled_runtime_exec(fpk_path)
        if problem:
            problems.append(problem)

    if problems:
        log("")
        log("!!! 签名/产物检查未通过 !!!")
        for item in problems:
            log("  - " + item)
        sys.exit(1)


def build_fpk(fnpack_bin, include_runtime, target_arch=None,
              signing_mode="auto", sign_key=None, sign_cert=None):
    """在 .local-build/pkg/ 下调用 fnpack 打包，产物输出到项目根。

    返回 dict(path, signed, cert)：签名与否由 resolve_signing() 决定，构建完还会
    用 report_signing() 复核包内签名，避免"以为签了其实没签"。
    """
    pkg = prepare_pkg(include_runtime, target_arch)
    signing = resolve_signing(fnpack_bin, signing_mode, sign_key, sign_cert)
    log(f"==> 打包（{'签名' if signing['signed'] else '未签名'}: {signing['reason']}）")
    # fnpack 会在系统临时目录里解包并重打 app.tgz（失败时还会留下 fnpack.build-*
    # 垃圾）。这里把 TMP 指到 .local-build/tmp：
    #   1. 所有构建中间产物收敛在 .local-build（与"项目根不残留"的约定一致），
    #      失败也不污染系统 %TEMP%；
    #   2. 部分受限环境只允许写工作区，系统临时目录不可写会让 fnpack 直接报
    #      "Create tmp dir error ... Access is denied"。
    tmp_dir = BUILD_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TMP=str(tmp_dir), TEMP=str(tmp_dir), TMPDIR=str(tmp_dir))
    cmd = [str(fnpack_bin), "build", *signing["args"], "."]
    result = subprocess.run(cmd, cwd=str(pkg), env=env)
    if result.returncode != 0:
        log("fnpack build 失败")
        sys.exit(result.returncode)
    fpk = pkg / "moviepilot.fpk"
    if fpk.exists():
        version = get_app_version()
        out = PROJECT_DIR / f"moviepilot-{version}.fpk"
        shutil.move(str(fpk), str(out))
        log(f"构建成功: {out} ({out.stat().st_size / 1024 / 1024:.1f} MB)")
    else:
        log("未找到构建产物 moviepilot.fpk")
        sys.exit(1)
    # 复核签名 + 自带解释器可执行位：产物已经出炉，但"签了没签"「装了能不能跑」
    # 必须在这里判定，否则会在上架审核或真机上才暴露。中间目录先清掉 —— 复核只需要
    # 最终产物，失败时（sys.exit）也不该在项目里留一份 pkg/ 垃圾。
    if PKG_DIR.exists():
        shutil.rmtree(PKG_DIR, ignore_errors=True)
    report_signing(out, signing, include_runtime)
    return {"path": out, "signed": signing["signed"], "cert": signing.get("cert") or {}}


def main():
    parser = argparse.ArgumentParser(description="MoviePilot fnOS 应用构建")
    parser.add_argument("--force", action="store_true", help="强制重新下载外部资源")
    parser.add_argument("--clean", action="store_true", help="构建前清理 .local-build")
    parser.add_argument("--skip-mp", action="store_true", help="跳过下载后端源码")
    parser.add_argument("--skip-fe", action="store_true", help="跳过下载前端")
    parser.add_argument("--arch", choices=["amd64", "arm64"], default=None,
                        help="目标 CPU 架构，用于裁剪 sites 原生变体。缺省取构建机架构；"
                             "Windows 上缺省则不裁剪（保留全部变体以保证兼容）")
    parser.add_argument("--with-runtime", "--with-venv", dest="with_runtime",
                        action="store_true",
                        help="把自带 Python 3.14 运行时与全部依赖一起打包进 fpk"
                             "（安装时完全不联网；仅 Linux/macOS 可用）。"
                             "--with-venv 为兼容旧命令保留的别名")
    parser.add_argument("--no-build", dest="no_build", action="store_true",
                        help="严格模式：禁止从源码构建，只用预编译 wheel。"
                             "默认关闭 —— MoviePilot 有 anitopy、pinyin2hanzi 等"
                             "纯 Python 的 sdist-only 依赖，禁止构建会直接解析失败。"
                             "原生扩展的 glibc 风险由 _audit_source_builds 审计兜底")
    sign_group = parser.add_mutually_exclusive_group()
    sign_group.add_argument("--sign", dest="signing", action="store_const", const="sign",
                            help="必须用开发者证书签名（没有可用证书就报错退出）。"
                                 "提交应用中心上架必须用签名包，发布前建议显式加上")
    sign_group.add_argument("--nosign", dest="signing", action="store_const", const="nosign",
                            help="不签名，仅本地调试；官方明确 --nosign 包不能提交上架")
    parser.set_defaults(signing="auto")
    parser.add_argument("--key", default=None, metavar="PATH",
                        help="开发者私钥路径（缺省读环境变量 FNPACK_KEY）。"
                             "不给时用本机 fnpack cert import 已导入的证书")
    parser.add_argument("--cert", default=None, metavar="PATH",
                        help="开发者证书路径（缺省读环境变量 FNPACK_CRT）。与 --key 成对使用")
    args = parser.parse_args()

    target_arch = resolve_target_arch(args.arch)
    if target_arch:
        log(f"==> 目标架构: {target_arch}（构建机 {get_platform()}/{get_platform_arch()}）")
    else:
        log("==> 目标架构: 未显式指定（Windows 本地构建），sites 原生变体将全部保留")

    # 自带运行时的原生扩展（.so）是按构建机架构装出来的，跨架构捆绑会得到
    # 一个能装但起不来的包，必须提前拦住。
    if args.with_runtime and target_arch and target_arch != get_platform_arch():
        log(f"错误: --with-runtime 要求目标架构与构建机架构一致，"
            f"当前目标 {target_arch} / 构建机 {get_platform_arch()}。")
        log("      请在与目标架构一致的机器（或 CI runner）上构建，"
            "或去掉 --with-runtime（安装时在线安装依赖）。")
        sys.exit(1)

    if args.clean and BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    if not args.skip_mp:
        fetch_moviepilot(args.force)
    if not args.skip_fe:
        fetch_frontend(args.force)
    fetch_resources(args.force)   # 资源包为 MoviePilot V3 必需，默认始终同步

    # 运行时是否真的打进包，必须显式确认：历史上 build_venv() 静默 return False，
    # main() 又不看返回值，结果 CI 全绿却打出零依赖的包。这里把返回值当硬条件，
    # 并且把结论打印在最后一行，便于在 CI 日志里一眼确认。
    runtime_bundled = False
    if args.with_runtime:
        runtime_bundled = build_runtime(target_arch, args.force, args.no_build)
        if not runtime_bundled:
            log("")
            log("!!! 警告: 本次产物**不含** Python 运行时与依赖 !!!")
            log("!!! 真机安装时将退回 fnOS python312 在线安装依赖（需联网且要求 NAS 可访问 PyPI）")
            log("")

    fnpack_bin = ensure_fnpack(args.force)
    built = build_fpk(fnpack_bin, args.with_runtime, target_arch,
                      args.signing, args.key, args.cert)

    log("")
    log("==> 构建结论")
    log(f"    目标架构     : {target_arch or '未指定（保留全部 sites 变体）'}")
    if target_arch:
        log(f"    包内 platform: {PLATFORM_BY_ARCH[target_arch]}（按目标架构 {target_arch} 填写）")
    else:
        log("    包内 platform: 保持 manifest 原值（未判定目标架构，仅本地试装）")
    log(f"    自带运行时   : {'是（CPython ' + PYTHON_FULL_VERSION + ' + 全部依赖）' if runtime_bundled else '否（安装时需联网装依赖）'}")
    log(f"    依赖清单     : {'app/mp/requirements.lock.txt' if (BUILD_DIR / 'requirements.lock.txt').exists() else '未生成'}")
    log(f"    签名         : {'是（开发者证书签名，可提交应用中心）' if built['signed'] else '否（未签名包，不能提交上架）'}")
    if built["signed"] and built["cert"].get("not_after"):
        log(f"    证书到期     : {built['cert']['not_after']}")


if __name__ == "__main__":
    main()
