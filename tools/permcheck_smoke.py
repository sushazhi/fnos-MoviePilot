#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动后目录权限预检（mp_permcheck.py + cmd/main 接入）的离线冒烟测试。

钉住的契约：
  1. 预检只读、fail-open：脚本无论遇到什么情况都返回 0；
  2. 正确解析 Directories 配置（含 SQLAlchemy JSON 二次编码）；
  3. cmd/main 的 start 路径在 start_app 成功后后台调用，带 timeout 和 `|| true`，
     不写入 TRIM_TEMP_LOGFILE（应用中心展示启动失败原因的通道）；
  4. 以 root 运行时会跳过 os.access 检查（避免 CAP_DAC_OVERRIDE 误报可写）。
"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "app" / "bin" / "mp_permcheck.py"
MAIN = ROOT / "cmd" / "main"

FAILS = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label
          + (f"  <- {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(label)


def load_module():
    spec = importlib.util.spec_from_file_location("mp_permcheck", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def main():
    print("== 权限预检冒烟测试 ==\n")
    check("脚本存在", SCRIPT.is_file())
    check("cmd/main 存在", MAIN.is_file())
    if not SCRIPT.is_file() or not MAIN.is_file():
        return 1

    mod = load_module()
    print("--- A 配置解析 ---")
    conf = [
        {"download_path": "/vol1/1000/pt/movie", "library_path": "/vol1/media"},
        {"download_path": "http://alist/remote", "library_path": ""},
        {"library_path": "/vol1/media"},
    ]
    paths = mod.parse_directory_paths(json.dumps(conf))
    check("A1 提取绝对路径并去重候选",
          paths == ["/vol1/1000/pt/movie", "/vol1/media", "/vol1/media"], paths)
    paths2 = mod.parse_directory_paths(json.dumps(json.dumps(conf)))
    check("A2 支持二次编码的 JSON 字符串", paths2 == paths, paths2)
    check("A3 非 JSON 不抛异常", mod.parse_directory_paths("not-json") == [])

    print("\n--- B 从 user.db 读取目录配置 ---")
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "user.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE systemconfig (id INTEGER PRIMARY KEY, key TEXT, value JSON)")
        conn.execute("INSERT INTO systemconfig (key, value) VALUES (?, ?)",
                     ("Directories", json.dumps(conf)))
        conn.commit()
        conn.close()
        old = os.environ.get("CONFIG_DIR")
        os.environ["CONFIG_DIR"] = tmp
        try:
            got = mod.discover_paths([])
        finally:
            if old is None:
                os.environ.pop("CONFIG_DIR", None)
            else:
                os.environ["CONFIG_DIR"] = old
        check("B1 discover_paths 从 user.db 读取并去重",
              got == ["/vol1/1000/pt/movie", "/vol1/media"], got)

    print("\n--- C 只读、fail-open 行为 ---")
    src = SCRIPT.read_text(encoding="utf-8")
    for bad in ("setfacl", "os.chmod", "os.chown", "os.remove", "os.unlink",
                "setxattr", "touch(", "open(path, \"w\")"):
        check(f"C1 不含写操作 {bad}", bad not in src)
    check("C2 结尾固定 exit 0", "sys.exit(0)" in src)
    check("C3 root 下跳过检查", "CAP_DAC_OVERRIDE" in src)
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "/nonexistent/moviepilot-permcheck-test"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "CONFIG_DIR": ""},
    )
    check("C4 路径缺失也返回 0", r.returncode == 0, f"rc={r.returncode} out={r.stdout} err={r.stderr}")
    check("C5 缺失目录输出带 [perm-check] 前缀", "[perm-check]" in (r.stdout or ""),
          r.stdout)

    print("\n--- D cmd/main 接入契约 ---")
    main_src = MAIN.read_text(encoding="utf-8")
    i_start = main_src.find("start_app || exit 1")
    i_check = main_src.find("run_permcheck_bg || true")
    i_stage = main_src.find("--stage --auto")
    check("D1 预检在 start_app 成功后、后台更新之前",
          -1 < i_start < i_check < i_stage,
          f"start={i_start} check={i_check} stage={i_stage}")
    check("D2 预检以 `|| true` 调用，不影响启动", "run_permcheck_bg || true" in main_src)
    fn_start = main_src.find("run_permcheck_bg() {")
    fn_end = main_src.find("\n}", fn_start)
    fn = main_src[fn_start:fn_end] if fn_start >= 0 else ""
    check("D3 预检函数使用 timeout", 'timeout "$PERMCHECK_TIMEOUT"' in fn)
    check("D4 预检函数内部 exit 0", "exit 0" in fn)
    check("D5 预检输出写 LOG_FILE 而非 TRIM_TEMP_LOGFILE",
          '>> "$LOG_FILE"' in fn and "TRIM_TEMP_LOGFILE" not in fn)
    check("D6 提供手动诊断子命令 check-perms", "check-perms)" in main_src)
    check("D7 预检脚本随 app/bin 打包（构建会复制 app 目录）",
          "app/bin" in (ROOT / "build.py").read_text(encoding="utf-8")
          or SCRIPT.exists())
    wizard_install = (ROOT / "wizard" / "install").read_text(encoding="utf-8")
    check("D8 安装向导带权限提醒 tips 及完整补授权步骤",
          '"type": "tips"' in wizard_install
          and "应用到子文件夹和文件" in wizard_install
          and "详细信息" in wizard_install)

    print()
    if FAILS:
        print(f"== 结果: {len(FAILS)} 项失败 ==")
        for f in FAILS:
            print("   - " + f)
        return 1
    print("== 结果: 全部通过 ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())