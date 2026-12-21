#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MoviePilot fnOS 启动后的只读目录权限预检。

背景：
    fnOS 应用中心的「可访问文件」只给被授权目录本身写 system.trim_acl，
    不会给已存在的子目录补条目；父目录授权后，选择器又会把子目录置灰。
    MoviePilot 以专用用户运行，整理任务碰到子目录 EACCES 时往往只在任务
    日志里留一行，用户很难定位。

本脚本只做只读检查：
    * 读取 ${CONFIG_DIR}/user.db 中 Directories 配置的 download_path / library_path；
    * 或检查命令行/MP_PERM_CHECK_PATHS 指定的路径；
    * 只调用 stat / os.access，不创建文件、不修改 ACL；
    * 任何异常都只写日志并返回 0（fail-open），绝不阻塞或打断应用启动。

命令行：
    python3 app/bin/mp_permcheck.py [--verbose] [路径 ...]

环境变量：
    CONFIG_DIR            MoviePilot 配置目录（读取 user.db）
    MP_PERM_CHECK_PATHS   额外要检查的路径，冒号分隔
    MP_APP_USER           应用运行用户名（仅用于日志展示）
"""
import json
import os
import sqlite3
import stat
import sys
import time

PREFIX = "[perm-check]"


def _emit(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} - {PREFIX} {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass


def _app_user(uid):
    name = os.environ.get("MP_APP_USER", "").strip()
    if name:
        return name
    try:
        import pwd  # 仅 POSIX 可用
        return pwd.getpwuid(uid).pw_name
    except Exception:
        return ""


def _decode_json(raw):
    """把 SQLAlchemy JSON 列的值还原成 Python 对象。

    SQLAlchemy 的 JSON 列在 SQLite 中通常已经存成 JSON 数组，但旧版本或
    手工迁移过的库可能是二次编码的字符串；这里容忍最多两次解码。
    """
    value = raw
    for _ in range(3):
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", errors="replace")
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            value = json.loads(text)
            continue
        return value
    return value


def parse_directory_paths(raw):
    """从 Directories 配置值中提取绝对路径（下载目录 / 媒体库目录）。"""
    try:
        data = _decode_json(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    paths = []
    for item in data:
        if not isinstance(item, dict):
            continue
        for key in ("download_path", "library_path"):
            value = item.get(key)
            if not isinstance(value, str):
                continue
            value = value.strip()
            if value.startswith("/"):
                paths.append(value)
    return paths


def _paths_from_db(config_dir):
    if not config_dir:
        return []
    db_path = os.path.join(config_dir, "user.db")
    if not os.path.isfile(db_path):
        return []
    conn = None
    try:
        # 只读打开，绝不改动数据库；数据库正被后端使用时由 timeout + WAL 容忍。
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        row = conn.execute(
            "SELECT value FROM systemconfig WHERE key = 'Directories' LIMIT 1"
        ).fetchone()
        return parse_directory_paths(row[0]) if row else []
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _split_env_paths(name):
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.split(":") if p.strip()]


def discover_paths(cli_paths=None):
    """汇总待检查路径，保持顺序并去重。"""
    if cli_paths:
        candidates = list(cli_paths)
    else:
        candidates = []
        candidates.extend(_paths_from_db(os.environ.get("CONFIG_DIR", "")))
        candidates.extend(_split_env_paths("MP_PERM_CHECK_PATHS"))
        candidates.extend(_split_env_paths("TRIM_DATA_SHARE_PATHS"))
    seen = set()
    result = []
    for path in candidates:
        path = path.strip()
        if not path or not path.startswith("/") or path in seen:
            continue
        seen.add(path)
        result.append(path)
    return result


def _missing_perms(path):
    missing = []
    if not os.access(path, os.R_OK):
        missing.append("读(R_OK)")
    if not os.access(path, os.W_OK):
        missing.append("写(W_OK)")
    if not os.access(path, os.X_OK):
        missing.append("进入(X_OK)")
    return missing


def _nearest_existing_ancestor(path):
    current = os.path.dirname(path.rstrip("/")) or "/"
    while current and current != "/":
        if os.path.exists(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return "/" if os.path.exists("/") else ""


def check_path(path, uid, user):
    """只读检查单个路径，返回 True 表示可读写，False 表示有问题。"""
    who = f"{user}(uid={uid})" if user else f"uid={uid}"
    try:
        st = os.stat(path)
    except FileNotFoundError:
        ancestor = _nearest_existing_ancestor(path)
        if ancestor and ancestor != path:
            missing = _missing_perms(ancestor)
            if missing:
                _emit(
                    f"{path}: 目录不存在，且最近的已存在上级 {ancestor} 对 {who} "
                    f"缺少 {'、'.join(missing)}，后续创建子目录也会失败"
                )
                return False
            _emit(f"{path}: 目录尚不存在（上级 {ancestor} 可写，可能是尚未创建，跳过）")
        return True
    except OSError as exc:
        _emit(
            f"{path}: 无法访问（{exc.strerror or exc}），{who} 可能缺少上级目录的进入权限"
        )
        return False

    if not stat.S_ISDIR(st.st_mode):
        _emit(f"{path}: 配置的不是目录（mode=0o{stat.S_IMODE(st.st_mode):o}），请检查配置")
        return False

    missing = _missing_perms(path)
    if not missing:
        return True
    mode = f"0o{stat.S_IMODE(st.st_mode):o}"
    _emit(
        f"{path}: {who} 缺少 {'、'.join(missing)} "
        f"(mode={mode}, owner={st.st_uid}:{st.st_gid})"
    )
    return False


def _print_hint(uid, user):
    who = f"{user}(uid={uid})" if user else f"uid={uid}"
    _emit(
        "提示：fnOS 应用中心的「可访问文件」只给授权目录本身写 system.trim_acl，"
        "不会递归已有子目录；父目录授权后子目录缺少 "
        f"{who} 条目时，整理/入库会因权限不足静默失败。"
    )
    _emit(
        "处理：文件管理中对目标目录右键 → 详细信息 → 权限 → 新增，"
        "对象选应用 MoviePilot，设为读写，并选择应用到子文件夹和文件；"
        "或移除父目录授权后单独授权该子目录；手动检查可执行 ./cmd/main check-perms"
    )


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    verbose = False
    cli_paths = []
    for arg in args:
        if arg == "--verbose":
            verbose = True
        elif arg in ("-h", "--help"):
            print(__doc__.strip())
            return 0
        elif arg.startswith("-"):
            continue
        else:
            cli_paths.append(arg)

    # 非 POSIX 环境（例如开发者本机 Windows）没有 geteuid，按普通用户处理。
    euid = os.geteuid() if hasattr(os, "geteuid") else -1
    if euid == 0:
        _emit("当前进程以 root 运行，os.access 会受 CAP_DAC_OVERRIDE 影响，跳过权限预检")
        return 0

    uid = euid if euid >= 0 else os.getuid() if hasattr(os, "getuid") else -1
    user = _app_user(uid) if uid >= 0 else ""
    paths = discover_paths(cli_paths)
    if not paths:
        if verbose or cli_paths:
            _emit("未发现需要检查的目录（Directories 未配置或均为空）")
        return 0

    bad = 0
    for path in paths:
        try:
            if not check_path(path, uid, user):
                bad += 1
        except Exception as exc:
            # 单条路径失败不能影响其它路径，更不能影响启动。
            _emit(f"{path}: 检查异常（忽略）：{type(exc).__name__}: {exc}")
    if bad:
        _print_hint(uid, user)
        _emit(f"检查完成：{len(paths)} 个目录中有 {bad} 个不可读写")
    elif verbose:
        _emit(f"检查完成：{len(paths)} 个目录全部可读写")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        main()
    except Exception as exc:  # 兜底：任何未预期异常都不能让启动路径失败
        _emit(f"预检异常（忽略）：{type(exc).__name__}: {exc}")
    # 永远返回 0：调用方即使漏了 `|| true` 也不能把启动判失败。
    sys.exit(0)