#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开发者证书签名（提交应用中心上架必需）的冒烟测试（Windows 也能跑）。

要钉住的问题：
    fnOS 应用中心只收**用当前开发者证书签名**的 .fpk，官方明确 `--nosign` 包只能
    本地调试。build.py 以前固定加 --nosign（当时只走 GitHub Releases 手动安装），
    现在改成按"有没有可用证书"自动决定，于是有三类错误必须被测试挡住：

      1. 以为签了、其实没签 —— 发布出去才发现上架材料没有签名；
      2. 签了但包被改过 —— 签名覆盖包内每个文件的 sha256，打包后任何改写（补可
         执行位、重压 app.tgz）都会让签名作废，应用中心判「安装文件校验失败」；
      3. Windows 上硬签 —— fnpack 在 Windows 上把文件写成 0666，自带运行时
         app/python/bin/python3 没有可执行位，装到 NAS 上能装不能跑；补可执行位
         又会破坏签名，两条路互斥。

测试分两层：
  行为层：用假的 fnpack 输出驱动 resolve_signing 的六种决策；用合成的 .fpk 验证
          inspect_fpk 能查出改动、check_bundled_runtime_exec 能查出 0666。
  契约层：静态断言 build.py / workflow 仍然提供 --sign、--nosign、FNPACK_KEY、
          FNPACK_CRT 和 CI 的签名核对步骤（防止有人把它们删掉）。
依赖：仅标准库。不需要 fnpack、证书或网络。
"""
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_PY = ROOT / "build.py"
WORKFLOW = ROOT / ".github" / "workflows" / "build-and-release.yml"
README = ROOT / "README.md"

FAILS = []

CERT_STATUS_READY = """Developer certificate is ready.

Subject:
  CN: fnOS Development: dev_0123456789 (1234567890)
  O: fnOS
  OU: P1

Issuer:
  CN: fnOS App Center CA

Validity:
  Not Before: 2026-12-03
  Not After:  2027-12-03

Fingerprint:
  SHA256: AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99

Files:
  Key:   /home/dev/.fnpack/certificates/developer.key
  Cert:  /home/dev/.fnpack/certificates/developer.crt
"""

CERT_STATUS_MISSING = """Developer certificate is not configured.

Run `fnpack cert import -key <developer.key> -crt <developer.crt>` first.
"""

BUILD_HELP_SIGNING = """Build command (fnpack build) will package the application source into an fpk file.

Flags:
      --cert string        Developer certificate file used to sign the package.
      --key string         Private key file used to sign the package.
      --nosign             Skip package signing.
"""

BUILD_HELP_OLD = """Build command (fnpack build) will package the application source into an fpk file.

Flags:
  -d, --directory string   Directory of the application source (default ".")
"""


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label
          + (f"  <- {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(label)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def load_build_module():
    """把 build.py 作为模块加载（不执行 main）。"""
    spec = importlib.util.spec_from_file_location("mp_build_signing", BUILD_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 合成 .fpk：外层 gzip tar，内含 app.tgz 与 META-INF 三件套
# ---------------------------------------------------------------------------
def make_fpk(path, files, checksummed=None, py_mode=0o755, meta=True):
    """造一个 .fpk。files 是实际写入的成员，checksummed 是 checksums.json 里记的。

    checksummed 与 files 不同即可模拟"打包后被改过"（签名对不上的那种）。
    """
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w:gz") as app:
        data = b"#!/bin/sh\nexit 0\n"
        info = tarfile.TarInfo("python/bin/python3")
        info.size = len(data)
        info.mode = py_mode
        app.addfile(info, io.BytesIO(data))
    app_tgz = inner.getvalue()

    written = dict(files)
    summed = dict(checksummed if checksummed is not None else files)
    written["app.tgz"] = app_tgz
    summed["app.tgz"] = app_tgz

    der = b"smoke-cert-der"
    pem = (b"-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(der)
           + b"-----END CERTIFICATE-----\n")
    cert_sha = hashlib.sha256(der).hexdigest()
    checksums = {"version": 1, "hash": "sha256", "files": [
        {"path": name, "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in summed.items()]}
    signature = {"version": 1, "algorithm": "RSA-SHA256",
                 "certificate_sha256": cert_sha, "signature": "AA=="}

    with tarfile.open(path, "w:gz") as outer:
        for name, data in written.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            outer.addfile(info, io.BytesIO(data))
        if meta:
            for name, data in {
                "META-INF/developer.crt": pem,
                "META-INF/checksums.json": json.dumps(checksums).encode(),
                "META-INF/signature.json": json.dumps(signature).encode(),
            }.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                outer.addfile(info, io.BytesIO(data))
    return cert_sha


# ---------------------------------------------------------------------------
# 行为层
# ---------------------------------------------------------------------------
def status_checks(b):
    print("--- A. 解析 fnpack cert status ---")
    info = b.parse_cert_status(CERT_STATUS_READY)
    check("A1 ready 时识别为已配置证书", info["ready"] is True)
    check("A2 取出证书主体（CT 名里的开发者 ID）",
          "dev_0123456789" in info["subject"], info["subject"])
    check("A3 取得到期日",
          str(info["not_after"]) == "2027-12-03", str(info["not_after"]))
    check("A4 指纹去掉冒号转小写（与 PEM 的 DER 摘要对齐）",
          info["fingerprint"] == "aabbccddeeff00112233445566778899"
                                 "aabbccddeeff00112233445566778899",
          info["fingerprint"])

    info = b.parse_cert_status(CERT_STATUS_MISSING)
    check("A5 未导入证书时 ready=False", info["ready"] is False)
    check("A6 未导入证书时字段退化为空而不是抛异常",
          info["subject"] == "" and info["not_after"] is None)

    info = b.parse_cert_status("")
    check("A7 空输出不抛异常", info["ready"] is False)


def fpk_checks(b):
    print()
    print("--- B. .fpk 签名与完整性检查 ---")
    base = {"manifest": b"appname = demo\n", "cmd/main": b"#!/bin/sh\n"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)

        good = tmp / "good.fpk"
        cert_sha = make_fpk(good, base)
        got = b.inspect_fpk(good)
        check("B1 签名包被识别（三件套齐全）",
              got["signed"] is True and not got["problems"], str(got["problems"]))
        check("B2 逐个文件的 sha256 都被核对过", got["files"] == len(base) + 1,
              str(got["files"]))
        check("B3 包内证书摘要与 signature.json 一致",
              got["cert_sha256"] == cert_sha)

        tampered = tmp / "tampered.fpk"
        make_fpk(tampered, {"manifest": b"appname = evil\n",
                            "cmd/main": b"#!/bin/sh\n"}, checksummed=base)
        got = b.inspect_fpk(tampered)
        check("B4 打包后改过文件 → 报 sha256 不符",
              any("sha256" in p for p in got["problems"]), str(got["problems"]))

        unsigned = tmp / "unsigned.fpk"
        make_fpk(unsigned, base, meta=False)
        got = b.inspect_fpk(unsigned)
        check("B5 未签名包 signed=False 且不报错",
              got["signed"] is False and not got["problems"], str(got["problems"]))

        partial = tmp / "partial.fpk"
        with tarfile.open(partial, "w:gz") as outer:
            data = json.dumps({"version": 1}).encode()
            info = tarfile.TarInfo("META-INF/signature.json")
            info.size = len(data)
            outer.addfile(info, io.BytesIO(data))
        got = b.inspect_fpk(partial)
        check("B6 三件套不全时报缺文件",
              got["signed"] is True and any("不全" in p for p in got["problems"]),
              str(got["problems"]))

        exec_ok = tmp / "exec_ok.fpk"
        make_fpk(exec_ok, base, py_mode=0o755)
        check("B7 解释器 0755 → 可执行位检查通过",
              b.check_bundled_runtime_exec(exec_ok) == "")

        exec_bad = tmp / "exec_bad.fpk"
        make_fpk(exec_bad, base, py_mode=0o666)
        problem = b.check_bundled_runtime_exec(exec_bad)
        check("B8 解释器 0666（Windows 构建产物）→ 报缺可执行位",
              "可执行位" in problem, problem)


def decision_checks(b):
    """用假的 fnpack 输出驱动 resolve_signing，覆盖六种决策。"""
    print()
    print("--- C. 签名决策（假 fnpack） ---")
    real_output = b._fnpack_output
    real_platform = b.get_platform

    def with_env(help_text, status_text, platform_name):
        def fake_output(_bin, *args):
            if "--help" in args:
                return help_text
            if "status" in args or "import" in args:
                return status_text
            return ""
        b._fnpack_output = fake_output
        b.get_platform = lambda: platform_name

    try:
        with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "linux")
        r = b.resolve_signing("fnpack")
        check("C1 Linux + 有证书 + auto → 签名",
              r["signed"] is True and r["args"] == [], str(r))

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_MISSING, "linux")
        r = b.resolve_signing("fnpack")
        check("C2 Linux + 无证书 + auto → 退回 --nosign",
              r["signed"] is False and r["args"] == ["--nosign"]
              and "未导入" in r["reason"], str(r))

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "linux")
        r = b.resolve_signing("fnpack", "nosign")
        check("C3 显式 --nosign → 不签名（即使有证书）",
              r["signed"] is False and r["args"] == ["--nosign"], str(r))

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_MISSING, "linux")
        try:
            b.resolve_signing("fnpack", "sign")
            failed = False
        except SystemExit as exc:
            failed = exc.code != 0
        check("C4 --sign 但没有证书 → 报错退出（不静默降级）", failed)

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "windows")
        r = b.resolve_signing("fnpack")
        check("C5 Windows + 有证书 + auto → 退回 --nosign 并说明原因",
              r["signed"] is False and r["args"] == ["--nosign"]
              and "Windows" in r["reason"], str(r))

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "windows")
        try:
            b.resolve_signing("fnpack", "sign")
            failed = False
        except SystemExit as exc:
            failed = exc.code != 0
        check("C6 Windows + --sign → 直接拒绝（0666 会让签名包装不上）", failed)

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "windows")
        os.environ["FNPACK_ALLOW_WINDOWS_SIGN"] = "1"
        try:
            r = b.resolve_signing("fnpack", "sign")
            forced = r["signed"] is True
        finally:
            os.environ.pop("FNPACK_ALLOW_WINDOWS_SIGN", None)
        check("C7 逃生舱 FNPACK_ALLOW_WINDOWS_SIGN=1 能放行（仅供验链路）", forced)

        with_env(BUILD_HELP_OLD, CERT_STATUS_MISSING, "linux")
        try:
            b.resolve_signing("fnpack", "sign")
            failed = False
        except SystemExit as exc:
            failed = exc.code != 0
        check("C8 fnpack 1.2.x（不支持签名）时 --sign 报错", failed)

        with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "linux")
        try:
            b.resolve_signing("fnpack", "auto", key_arg="/nonexistent.key")
            failed = False
        except SystemExit as exc:
            failed = exc.code != 0
        check("C9 只给私钥不给证书 → 报错退出", failed)

        # 给了 key+cert：先导入本机证书库（这里用假 import + 假 status）
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "developer.key"
            crt = Path(tmp) / "developer.crt"
            key.write_text("-----BEGIN PRIVATE KEY-----\nAA\n-----END PRIVATE KEY-----\n",
                           encoding="utf-8")
            crt.write_text("-----BEGIN CERTIFICATE-----\nAA\n-----END CERTIFICATE-----\n",
                           encoding="utf-8")
            with_env(BUILD_HELP_SIGNING, CERT_STATUS_READY, "linux")
            r = b.resolve_signing("fnpack", "sign", key_arg=str(key), cert_arg=str(crt))
            check("C10 --key/--cert 走导入再签名",
                  r["signed"] is True and r["cert"]["ready"] is True, str(r))

            with_env(BUILD_HELP_SIGNING, CERT_STATUS_MISSING, "linux")
            try:
                b.resolve_signing("fnpack", "auto", key_arg=str(key), cert_arg=str(crt))
                failed = False
            except SystemExit as exc:
                failed = exc.code != 0
            check("C11 材料导入失败（status 仍 not configured）→ 报错退出", failed)
    finally:
        b._fnpack_output = real_output
        b.get_platform = real_platform


# ---------------------------------------------------------------------------
# 契约层
# ---------------------------------------------------------------------------
def contract_checks():
    print("--- D. 契约层 ---")
    src = read(BUILD_PY)
    check("D1 build.py 提供签名决策函数", "def resolve_signing(" in src)
    check("D2 build.py 提供签名产物复核函数", "def inspect_fpk(" in src)
    check("D3 CLI 同时提供 --sign 与 --nosign",
          '"--sign"' in src and '"--nosign"' in src)
    check("D4 支持 --key/--cert 与环境变量 FNPACK_KEY/FNPACK_CRT",
          '"--key"' in src and '"--cert"' in src
          and 'SIGNING_ENV = ("FNPACK_KEY", "FNPACK_CRT")' in src)
    check("D5 打包命令按决策拼参数（不再写死 --nosign）",
          '"build", *signing["args"], "."' in src)
    check("D6 构建完调用复核（否则签没签没人知道）",
          "report_signing(out, signing, include_runtime)" in src)
    check("D7 证书剩余不足 30 天时告警",
          "CERT_EXPIRY_WARN_DAYS = 30" in src and "重新签发" in src)
    check("D8 Windows 上拒绝签名并给出 Linux/CI 指引",
          "FNPACK_ALLOW_WINDOWS_SIGN" in src and "WSL" in src)

    wf = read(WORKFLOW)
    check("D9 CI 从 secrets 取私钥与证书", "secrets.FNPACK_KEY" in wf
          and "secrets.FNPACK_CRT" in wf)
    check("D10 证书只落到 RUNNER_TEMP（不进 cache / 仓库）",
          'SIG_DIR="$RUNNER_TEMP/signing"' in wf
          and not re.search(r"actions/cache[\s\S]{0,200}signing", wf))
    check("D11 有证书时构建加 --sign（强制签名）",
          'SIGN_FLAG="--sign"' in wf)
    check("D12 CI 独立复核包内 META-INF/signature.json",
          "META-INF/signature.json" in wf and "Verify signature inside .fpk" in wf)
    check("D13 缺证书时打 warning，不静默产出未签名包",
          "::warning::" in wf and "不能提交应用中心上架" in wf)
    # 默认不签名：缺 secret 时 tag 构建也继续（只告警），不再因为"证书没配"直接失败。
    check("D14 缺证书时默认不签名，tag 构建也不失败",
          "发布构建（$GITHUB_REF）必须带开发者证书签名" not in wf
          and "::warning::未配置 FNPACK_KEY" in wf
          and "SIGNED_PACKAGE=0" in wf)

    doc = read(README)
    check("D15 README 写明签名包只能在 Linux/macOS 构建",
          "签名包只能在 Linux/macOS 上构建" in doc)
    check("D16 README 写明 CI 需要的两个 secret",
          "FNPACK_KEY" in doc and "FNPACK_CRT" in doc)
    check("D17 README 写明证书一年有效、到期重新签发",
          "一年有效" in doc and "重新签发" in doc)


def main() -> int:
    print("== 开发者证书签名 冒烟测试 ==\n")
    print("--- 契约层 ---")
    contract_checks()

    print()
    try:
        b = load_build_module()
        loaded = True
    except Exception as e:  # noqa: BLE001
        check("加载 build.py 模块", False, str(e))
        loaded = False
        b = None
    if loaded:
        check("加载 build.py 模块", True)
        status_checks(b)
        fpk_checks(b)
        decision_checks(b)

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
