#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""包内 manifest 的 platform 按架构填写的冒烟测试（Windows 也能跑）。

要钉住的问题：
    本应用自带按架构编译的 CPython 运行时与原生依赖（sites 的 .so、
    pydantic-core / orjson / lxml 等 wheel），CI 也是 amd64 / arm64 各打一份。
    但仓库里那份 manifest 写的是 `platform = all`，而 fnOS 的 platform 表示
    **这一份包**支持哪些架构，合法取值只有 x86 / arm / all（官方 Manifest 文档
    「平台支持」；旧字段 arch 已废弃）。官方 FAQ 还明确说明：填 all 不会让应用
    自动兼容两种架构，原生应用需分别在两种架构上验证。

    如果分架构包仍然声明 all，审核侧看到的是「一份包支持两种架构」，与包里只有
    单一架构二进制的事实不符，装机时应用中心也不会按真实架构筛选。因此
    build.py 在组装 pkg 副本时按目标架构改写这一行：
        amd64 -> x86
        arm64 -> arm
    仓库里那份 manifest 一个字节都不动（它是「无法判定目标架构」时的缺省）。

测试分两层：
  行为层：在临时副本上改写，验证取值映射、其它行逐字不变、幂等、仓库清单不受
          影响；缺 platform 行时补写、重复行时报错而不是猜。
  契约层：静态断言 build.py 仍在打包路径上调用改写函数、仓库 manifest 不在
          写入路径里；CI 仍会解包核对包内 platform 与架构一致。

依赖：仅标准库。不需要 bash / node / fnpack。
"""
import hashlib
import importlib.util
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_PY = ROOT / "build.py"
MANIFEST = ROOT / "manifest"
WORKFLOW = ROOT / ".github" / "workflows" / "build-and-release.yml"
SANDBOX = ROOT / ".local-build" / "_smoke" / "platform"

FAILS = []
PLATFORM_LINE_RE = re.compile(r"(?m)^[ \t]*platform[ \t]*=[^\r\n]*\r?$")


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label
          + (f"  <- {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(label)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def read_raw(path: Path) -> str:
    """按原样读（不做 LF 归一），用于行尾断言。"""
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


def load_build_module():
    """把 build.py 作为模块加载（不执行 main）。"""
    spec = importlib.util.spec_from_file_location("mp_build_platform", BUILD_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def new_case(name: str, text: str) -> Path:
    """在沙箱里造一个含 manifest 的“打包目录”，返回该目录。"""
    case = SANDBOX / name
    if case.exists():
        shutil.rmtree(case)
    case.mkdir(parents=True)
    (case / "manifest").write_text(text, encoding="utf-8", newline="")
    return case


def content_lines(text: str):
    """去掉 platform 行后的行列表（splitlines 抹平 LF / CRLF 差异）。"""
    return [ln for ln in text.splitlines()
            if not re.match(r"^[ \t]*platform[ \t]*=", ln)]


# ---------------------------------------------------------------------------
# 行为层
# ---------------------------------------------------------------------------
def behavior_checks(b):
    original = read(MANIFEST)
    original_digest = hashlib.sha256(MANIFEST.read_bytes()).hexdigest()

    print("--- A. 架构 -> platform 取值映射 ---")
    check("A1 映射表为 amd64->x86 / arm64->arm",
          b.PLATFORM_BY_ARCH == {"amd64": "x86", "arm64": "arm"},
          repr(getattr(b, "PLATFORM_BY_ARCH", None)))
    check("A2 映射结果都在 fnOS 合法取值内（x86/arm/all）",
          set(b.PLATFORM_BY_ARCH.values()) <= set(b.MANIFEST_PLATFORMS),
          repr(b.PLATFORM_BY_ARCH))

    print()
    print("--- B. 只改 pkg 副本里的那一行 ---")
    case = new_case("amd64", original)
    got = b.write_pkg_manifest_platform(case, "amd64")
    text = read(case / "manifest")
    check("B1 amd64 写入 platform = x86", got == "x86" and "= x86" in text,
          repr(b.read_manifest_platform(text)))
    check("B2 除 platform 行外逐字未变",
          content_lines(text) == content_lines(original))
    check("B3 行尾形态保持原样（不额外加换行）",
          text.endswith("\n") == original.endswith("\n"),
          f"orig={original.endswith(chr(10))} new={text.endswith(chr(10))}")
    check("B4 等号对齐沿用原键名的空白（等号位置不变）",
          re.search(r"(?m)^platform( +)=", text).group(1)
          == re.search(r"(?m)^platform( +)=", original).group(1),
          repr(re.search(r"(?m)^platform( +)=", text).group(0)))
    # 幂等：对已经是 x86 的副本再跑一次，结果文本不变
    b.write_pkg_manifest_platform(case, "amd64")
    check("B5 重复调用幂等", read(case / "manifest") == text)

    case = new_case("arm64", original)
    got = b.write_pkg_manifest_platform(case, "arm64")
    text = read(case / "manifest")
    check("B6 arm64 写入 platform = arm", got == "arm" and "= arm" in text,
          repr(b.read_manifest_platform(text)))
    check("B7 arm64 也只改这一行",
          content_lines(text) == content_lines(original))

    case = new_case("none", original)
    ret = b.write_pkg_manifest_platform(case, None)
    check("B8 未判定架构时保留原声明（all）且文件不变",
          ret == "all" and read(case / "manifest") == original,
          repr(ret))

    # 注释里出现 "platform =" 不能被当成字段行，也不能被算成重复行
    commented = original.replace("# 系统要求", "# 系统要求\n# platform = arm（示例注释，不生效）")
    case = new_case("comment", commented)
    got = b.write_pkg_manifest_platform(case, "amd64")
    text = read(case / "manifest")
    check("B9 注释行里的 platform 不参与改写",
          got == "x86"
          and "# platform = arm（示例注释，不生效）" in text
          and b.read_manifest_platform(text) == "x86",
          repr(b.read_manifest_platform(text)))

    # 重复字段行：不猜改哪一行，直接失败（否则可能把包声明成错误架构）
    dup = original + "\nplatform              = arm\n"
    case = new_case("duplicate", dup)
    try:
        b.write_pkg_manifest_platform(case, "amd64")
        duplicated = False
    except SystemExit:
        duplicated = True
    check("B10 重复 platform 行时构建失败而不是猜", duplicated)

    # 缺字段行时补写，且补在末尾、不破坏既有内容
    no_platform = PLATFORM_LINE_RE.sub("", original)
    case = new_case("missing", no_platform)
    got = b.write_pkg_manifest_platform(case, "arm64")
    text = read(case / "manifest")
    check("B11 缺 platform 行时补写为 arm",
          got == "arm" and b.read_manifest_platform(text) == "arm",
          repr(b.read_manifest_platform(text)))
    check("B12 补写不破坏其它行",
          content_lines(text) == content_lines(no_platform))

    # Windows 上 core.autocrlf=true 时工作区 manifest 是 CRLF；改写必须认得出
    # 这一行，且不能把行尾改成混排（CI 的 Linux 检出是 LF，两种都要成立）。
    crlf = original.replace("\n", "\r\n")
    case = new_case("crlf", crlf)
    got = b.write_pkg_manifest_platform(case, "amd64")
    text = read_raw(case / "manifest")
    check("B13 CRLF 工作区副本也能改写",
          got == "x86" and b.read_manifest_platform(text) == "x86",
          repr(b.read_manifest_platform(text)))
    check("B14 CRLF 行尾未被改成混合行尾",
          text.count("\r\n") == crlf.count("\r\n")
          and "\n" not in text.replace("\r\n", ""),
          f"crlf={text.count(chr(13) + chr(10))} lone_lf={text.replace(chr(13) + chr(10), '').count(chr(10))}")
    check("B15 CRLF 下除 platform 行外内容不变",
          content_lines(text) == content_lines(crlf))

    # 未知架构必须失败：静默保留 all 会打出声明错误的包
    case = new_case("unknown", original)
    try:
        b.write_pkg_manifest_platform(case, "riscv64")
        unknown_ok = False
    except SystemExit:
        unknown_ok = True
    check("B16 未知架构直接失败", unknown_ok)

    # 整个过程中仓库里那份 manifest 必须逐字节不变
    check("B17 仓库 manifest 未被写入",
          hashlib.sha256(MANIFEST.read_bytes()).hexdigest() == original_digest)


# ---------------------------------------------------------------------------
# 契约层
# ---------------------------------------------------------------------------
def contract_checks():
    src = read(BUILD_PY)

    check("C1 build.py 提供按架构写 platform 的函数",
          "def write_pkg_manifest_platform(" in src)
    check("C2 打包路径上调用它（PKG_DIR 副本 + target_arch）",
          "write_pkg_manifest_platform(PKG_DIR, target_arch)" in src)
    check("C3 调用发生在顶层文件复制之后（manifest 已就位）",
          src.index('shutil.copy2(src, PKG_DIR / f)')
          < src.index("write_pkg_manifest_platform(PKG_DIR, target_arch)"))
    check("C4 映射表固定为 amd64->x86 / arm64->arm",
          'PLATFORM_BY_ARCH = {"amd64": "x86", "arm64": "arm"}' in src)
    check("C5 注释里留档 fnOS 的三个合法取值",
          "x86 / arm / all" in src)
    # 仓库 manifest 只能被读，不能被写：写入目标永远是 pkg 副本
    check("C6 源码里没有写仓库 manifest 的路径",
          'PROJECT_DIR / "manifest", "w' not in src
          and 'PROJECT_DIR / "manifest").write' not in src)

    wf = read(WORKFLOW)
    check("C7 CI 解包核对包内 platform 与架构一致",
          "EXPECTED_PLATFORM" in wf and 'matrix.arch }}" = "arm64"' in wf)
    check("C8 CI 校验同时覆盖 amd64 的 x86 取值",
          'echo arm || echo x86' in wf)


def main() -> int:
    print("== 包内 manifest platform 按架构填写 冒烟测试 ==\n")
    SANDBOX.mkdir(parents=True, exist_ok=True)

    print("--- 契约层 ---")
    contract_checks()

    print()
    print("--- 行为层 ---")
    try:
        b = load_build_module()
    except Exception as e:  # noqa: BLE001
        check("加载 build.py 模块", False, str(e))
        b = None
    if b is not None:
        check("加载 build.py 模块", True)
        behavior_checks(b)

    print()
    if FAILS:
        print(f"{len(FAILS)} 项失败:")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
