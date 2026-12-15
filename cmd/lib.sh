#!/bin/bash
### MoviePilot fnOS 生命周期脚本公共函数库
### 由 cmd/* 以 `. "${CMD_DIR}/lib.sh"` 方式加载，避免同一段校验/权限逻辑在多个
### 脚本里各写一份而逐渐漂移。
### 注意：cmd/install_init 在"安装前准备"阶段执行，此时包文件尚未解压，
###       因此它不能依赖本文件，必须保持自包含。

# ---------------------------------------------------------------------------
# 运行用户
# ---------------------------------------------------------------------------
# config/privilege 声明 run-as=package，fnOS 会注入专用应用用户到 TRIM_USERNAME。
# 兜底按 manifest.appname（moviepilot）推断。
mp_app_user() {
    if [ -n "${TRIM_USERNAME:-}" ] && id -u "${TRIM_USERNAME}" >/dev/null 2>&1; then
        echo "${TRIM_USERNAME}"
        return 0
    fi
    if id -u moviepilot >/dev/null 2>&1; then
        echo "moviepilot"
        return 0
    fi
    return 1
}

# ---------------------------------------------------------------------------
# 权限收紧
# ---------------------------------------------------------------------------
# app.env 内含明文超级管理员密码与 API_TOKEN，绝不能全局可读；官方开发文档也
# 明确要求"不通过放宽权限解决路径或端口配置错误"。
# 但后端以专用用户运行、必须能写 app.env 与数据库，所以只在能确定运行用户时
# 收紧；无法确定时退回宽松权限并告警——宁可放宽，也不能让后端写不进去。
#   $1 配置目录   $2 app.env   $3 是否递归（1=递归 chown，用于安装/升级后修正
#   安装阶段由 root 创建的数据库文件属主）
mp_secure_config() {
    local dir="$1" env_file="$2" recursive="${3:-0}"
    local user
    if user="$(mp_app_user)"; then
        if [ "${recursive}" = "1" ]; then
            chown -R "${user}:${user}" "${dir}" 2>/dev/null || true
        else
            chown "${user}:${user}" "${dir}" 2>/dev/null || true
            if [ -f "${env_file}" ]; then
                chown "${user}:${user}" "${env_file}" 2>/dev/null || true
            fi
        fi
        chmod 700 "${dir}" 2>/dev/null || true
        if [ -f "${env_file}" ]; then
            chmod 600 "${env_file}" 2>/dev/null || true
        fi
        return 0
    fi
    echo "[warn] 无法确定应用运行用户，退回宽松权限（config 777 / app.env 666）"
    chmod 777 "${dir}" 2>/dev/null || true
    if [ -f "${env_file}" ]; then
        chmod 666 "${env_file}" 2>/dev/null || true
    fi
    return 0
}

# 让 Python 运行时对应用运行用户可写。MoviePilot 会在运行时用 pip 向自身解释器
# 环境安装插件依赖（app/adapters/external/market.py 用 sys.executable 对应的 pip），
# 运行时目录若为 root 独占，插件安装会因 PermissionError 失败。官方 Dockerfile
# 也把 venv 整个 chmod 777，是同一个原因。
#
# 只精确处理 pip 真正会写入的两处，不做整树 chown -R：
#   * lib/pythonX.Y/site-packages —— 装包落点
#   * bin                        —— pip 生成 console script 的落点
# 自带运行时整树约 300 MB、数万个文件，全树 chown 会让安装/升级明显变慢，而
# lib/*.so、include/、share/ 这些地方 pip 根本不会碰。
mp_secure_venv() {
    local rt="$1" user
    if [ -z "${rt}" ] || [ ! -d "${rt}" ]; then
        return 0
    fi
    if user="$(mp_app_user)"; then
        for sp in "${rt}"/lib/python3.*/site-packages; do
            [ -d "${sp}" ] && chown -R "${user}:${user}" "${sp}" 2>/dev/null || true
        done
        if [ -d "${rt}/Lib/site-packages" ]; then          # 兼容 Windows 布局（理论分支）
            chown -R "${user}:${user}" "${rt}/Lib/site-packages" 2>/dev/null || true
        fi
        [ -d "${rt}/bin" ] && chown -R "${user}:${user}" "${rt}/bin" 2>/dev/null || true
    fi
    return 0
}

# ---------------------------------------------------------------------------
# 超级管理员密码校验（与 MoviePilot 官方 _validate_superuser_password 一致）
# ---------------------------------------------------------------------------
# 通过返回 0；失败时把原因写入全局 PW_ERR 并返回 1。
# 字符集限制的原因：密码会写入 app.env，被 dotenv 解析、被 sed 重写；含
# & | # 引号 空格 等字符时会被截断或转义，表现为"设置成功却无法登录"。
PW_ERR=""
mp_validate_password() {
    local pw="$1"
    PW_ERR=""
    local len=${#pw}
    if [ "${len}" -lt 6 ] || [ "${len}" -gt 50 ]; then
        PW_ERR="超级管理员密码长度需在 6-50 位之间"
        return 1
    fi
    local has_letter=0 has_digit=0 has_special=0
    if printf '%s' "$pw" | grep -qE '[A-Za-z]'; then has_letter=1; fi
    if printf '%s' "$pw" | grep -qE '[0-9]'; then has_digit=1; fi
    if printf '%s' "$pw" | grep -qE '[^A-Za-z0-9]'; then has_special=1; fi
    if [ $((has_letter + has_digit + has_special)) -lt 2 ]; then
        PW_ERR="超级管理员密码需至少包含字母、数字、特殊字符中的两类（如：MoviePilot@2026）"
        return 1
    fi
    if printf '%s' "$pw" | grep -qE '[^A-Za-z0-9!@%^*_.:+?-]'; then
        PW_ERR="密码包含不允许的字符（仅限字母、数字及 !@%^*_.:+?）"
        return 1
    fi
    return 0
}

# ---------------------------------------------------------------------------
# app.env 默认值补齐
# ---------------------------------------------------------------------------
# 新增功能对应的环境变量，对"已安装过旧版本"的应用不会自动出现（app.env 只在
# 安装时生成一次）。升级脚本用它把缺失的键补成默认值，已有值一律不动 ——
# 用户手动改过的配置必须保留。
#   $1 配置文件   $2 键   $3 默认值
mp_env_ensure() {
    local env_file="$1" key="$2" value="$3"
    [ -n "${env_file}" ] || return 0
    [ -f "${env_file}" ] || return 0
    if grep -q "^${key}=" "${env_file}" 2>/dev/null; then
        return 0
    fi
    echo "${key}=${value}" >> "${env_file}"
    return 0
}

# ---------------------------------------------------------------------------
# app.env 键值 upsert（存在则替换，不存在则追加）
# ---------------------------------------------------------------------------
# 与 mp_env_ensure 的分工：mp_env_ensure 只补缺失键，用于"新增功能默认值"；
# mp_env_upsert 会覆盖已有值，用于"向导里显式填写的配置"（端口、管理员账号等）。
#
# 为什么不用 sed：待写入的值可能含 / & | * . 等字符 —— 密钥是 base64（含 + / =），
# 密码/用户名也可能带特殊符号。sed 无论选哪个分隔符都要额外转义，漏一个就会写出
# 坏配置或截断值。这里改为 awk 重写、值经环境变量传入，完全不经过 sed/正则解析。
#
# 为什么用 `cat > 文件` 而不是 mv：保留原 inode 与权限位。app.env 已被收敛为
# 600/应用用户，直接 mv 覆盖会带回默认 umask 权限。
#   $1 配置文件   $2 键   $3 值
mp_env_upsert() {
    local env_file="$1" key="$2" value="$3"
    [ -n "${env_file}" ] || return 0
    [ -n "${key}" ] || return 0
    [ -f "${env_file}" ] || return 0
    if grep -q "^${key}=" "${env_file}" 2>/dev/null; then
        MP_UPSERT_KEY="${key}" MP_UPSERT_VALUE="${value}" \
            awk 'BEGIN { k = ENVIRON["MP_UPSERT_KEY"]; v = ENVIRON["MP_UPSERT_VALUE"] }
                 index($0, k "=") == 1 { print k "=" v; next }
                 { print }' "${env_file}" > "${env_file}.tmp" 2>/dev/null || {
            rm -f "${env_file}.tmp"
            return 0
        }
        cat "${env_file}.tmp" > "${env_file}" 2>/dev/null || true
        rm -f "${env_file}.tmp"
    else
        printf '%s=%s\n' "${key}" "${value}" >> "${env_file}" 2>/dev/null || true
    fi
    return 0
}

# ---------------------------------------------------------------------------
# 密钥补齐（生成一次后永久稳定）
# ---------------------------------------------------------------------------
# 为什么必须显式补：
#   MoviePilot 的 SECRET_KEY / RESOURCE_SECRET_KEY 默认值都是
#   `secrets.token_urlsafe(32)` —— **每次进程启动重新随机生成**。官方 Docker
#   把它写进挂在 /config 卷上的 app.env 持久化，所以不受影响；而本项目的
#   app.env 由 install_callback 的 heredoc 一次性生成，模板里没有这两个键，
#   于是每次重启密钥都在变。造成两个可见故障：
#     1) RESOURCE_SECRET_KEY 变化 -> 解不开 Fernet 加密的站点索引
#        user.sites.v3.bin -> get_authsites() 返回空 -> “站点认证”页面
#        选站点时显示 "No data available"（文件在位、ABI 也对，就是解不开）；
#     2) SECRET_KEY 变化 -> 已签发的登录令牌全部作废 -> 每次重启都要重新登录。
# 上游 tests/test_security_utils.py 明确要求 RESOURCE_SECRET_KEY 变化后旧签名
# 必须作废，所以这里**只在缺失时写入一次**，绝不在每次启动时覆盖。
#
# 密钥格式：Fernet 要求 32 字节 urlsafe-base64。`head -c 32 /dev/urandom | base64`
# 得到 44 字符（含结尾 '='），解码后 32 字节，符合要求。不能用 64 位的 hex
# （解码后 32 字节但非 base64 字母表，Fernet 会拒绝）。
#   $1 配置文件   $2 键名
mp_env_ensure_secret() {
    local env_file="$1" key="$2"
    [ -n "${env_file}" ] || return 0
    [ -n "${key}" ] || return 0
    [ -f "${env_file}" ] || return 0
    if grep -q "^${key}=" "${env_file}" 2>/dev/null; then
        return 0
    fi
    local secret
    secret="$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
    [ -n "${secret}" ] || return 0
    echo "${key}=${secret}" >> "${env_file}"
    return 0
}

# ---------------------------------------------------------------------------
# app.env 引导（全新安装 / 覆盖安装共用）
# ---------------------------------------------------------------------------
# 为什么这里必须区分"文件是否已存在"：
#   app.env 不只是部署参数，它同时是 MoviePilot 自己的配置落点（后端通过 dotenv
#   的 set_key 把用户设置写回这里：媒体服务器、目录、站点、通知渠道、分类策略…），
#   并承载两个密钥。无条件重建它 = 清空密钥 + 清空用户配置，实测后果：
#     - RESOURCE_SECRET_KEY 变化 -> Fernet 站点索引 user.sites.v3.bin 解不开
#       （站点页/站点认证无数据），且只认资源 Cookie 的 EventSource 接口
#       （system/message、system/logging）持续 401；
#     - SECRET_KEY 变化 -> 已签发登录令牌全部作废，前端收到 401 直接登出，
#       表现为"能登录但各页面列表为空"。
#   fnOS 的"重新安装"同样会走 install_callback，所以覆盖安装路径绝不能重建。
# 语义：
#   * 文件不存在（全新安装） -> 写整份模板，并生成两个密钥
#   * 文件已存在（覆盖安装） -> 只补齐缺失键；只有"向导里显式填写"的值才覆盖
# 向导显式值经环境变量读取（wizard_port / wizard_nginx_port / wizard_superuser /
# wizard_superuser_password / wizard_api_token），与 install_init 使用的键一致。
# stdout 输出 "fresh" / "kept"，供调用方记录日志。
#   $1 app.env 路径   $2 CONFIG_DIR
mp_env_bootstrap() {
    local env_file="$1" config_dir="$2"
    [ -n "${env_file}" ] || return 1

    local api_token port nginx_port
    api_token="${wizard_api_token:-}"
    if [ -z "${api_token}" ] || [ ${#api_token} -lt 16 ]; then
        api_token="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-32)"
    fi
    port="${wizard_port:-3002}"
    nginx_port="${wizard_nginx_port:-3005}"

    if [ -f "${env_file}" ]; then
        # 覆盖安装：保留既有配置与密钥，只补缺失项
        mp_env_ensure_secret "${env_file}" "SECRET_KEY"
        mp_env_ensure_secret "${env_file}" "RESOURCE_SECRET_KEY"
        mp_env_ensure "${env_file}" "CONFIG_DIR" "${config_dir}"
        mp_env_ensure "${env_file}" "HOST" "127.0.0.1"
        mp_env_ensure "${env_file}" "PORT" "${port}"
        mp_env_ensure "${env_file}" "NGINX_PORT" "${nginx_port}"
        mp_env_ensure "${env_file}" "DB_TYPE" "sqlite"
        mp_env_ensure "${env_file}" "API_TOKEN" "${api_token}"
        # GITHUB_PROXY 的默认值只在**首次生成** app.env 的 here-doc 里写，
        # 升级安装时刻意不 ensure —— 否则会把用户（或旧版本）已配好的加速前缀
        # 覆盖回代码默认值。缺项时由 mp_updater.py 的 DEFAULT_PROXIES 兜底，
        # 不会因为这里没写就失去加速。
        mp_env_ensure "${env_file}" "MP_AUTO_UPDATE" "1"
        mp_env_ensure "${env_file}" "MP_UPDATE_CHANNEL" "release"
        mp_env_ensure "${env_file}" "MP_UPDATE_INTERVAL" "21600"
        mp_env_ensure "${env_file}" "MP_UPDATE_DEPS" "1"
        # 站点资源（认证扩展 + 站点索引）是独立发布通道，默认同样跟着重启同步。
        mp_env_ensure "${env_file}" "MP_AUTO_UPDATE_RESOURCE" "1"
        # 网关免登录是新增能力，默认关闭：老 app.env 里没有这个键，代理读不到就
        # 按关闭处理（行为与升级前完全一致）。只补缺失键，不覆盖用户已开的值。
        mp_env_ensure "${env_file}" "MP_GATEWAY_AUTOLOGIN" "0"
        # 只有向导里真的填了才覆盖：留空表示"沿用原有配置"，
        # 早期实现会把留空的管理员密码直接写成空值（等于清掉配置）。
        if [ -n "${wizard_port:-}" ]; then
            mp_env_upsert "${env_file}" "PORT" "${wizard_port}"
        fi
        if [ -n "${wizard_gateway_autologin:-}" ]; then
            case "${wizard_gateway_autologin}" in
                1) mp_env_upsert "${env_file}" "MP_GATEWAY_AUTOLOGIN" "1" ;;
                *) mp_env_upsert "${env_file}" "MP_GATEWAY_AUTOLOGIN" "0" ;;
            esac
        fi
        if [ -n "${wizard_nginx_port:-}" ]; then
            mp_env_upsert "${env_file}" "NGINX_PORT" "${wizard_nginx_port}"
        fi
        if [ -n "${wizard_superuser:-}" ]; then
            mp_env_upsert "${env_file}" "SUPERUSER" "${wizard_superuser}"
        fi
        if [ -n "${wizard_superuser_password:-}" ]; then
            mp_env_upsert "${env_file}" "SUPERUSER_PASSWORD" "${wizard_superuser_password}"
        fi
        if [ -n "${wizard_api_token:-}" ] && [ ${#wizard_api_token} -ge 16 ]; then
            mp_env_upsert "${env_file}" "API_TOKEN" "${wizard_api_token}"
        fi
        echo "kept"
        return 0
    fi

    local secret resource_secret
    secret="$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
    resource_secret="$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
    # 向导值归一化：非 0/1 一律落成 0（安全侧），避免把脏值写进代理的开关解析。
    local gateway_autologin
    case "${wizard_gateway_autologin:-0}" in
        1) gateway_autologin=1 ;;
        *) gateway_autologin=0 ;;
    esac
    cat > "${env_file}" <<EOF
# MoviePilot fnOS 环境配置
CONFIG_DIR=${config_dir}
HOST=127.0.0.1
PORT=${port}
NGINX_PORT=${nginx_port}
DB_TYPE=sqlite
API_TOKEN=${api_token}
# 安全密钥：必须持久化，随机默认值会导致站点资源解密失败与登录态失效
SECRET_KEY=${secret}
RESOURCE_SECRET_KEY=${resource_secret}
SUPERUSER=${wizard_superuser:-admin}
SUPERUSER_PASSWORD=${wizard_superuser_password:-}
# GitHub 加速代理：后端启动时下载/更新资源包（sites.so 等）走国内镜像，避免直连超时。
# 单值通道，上游 MoviePilot 的资源包下载也读它，所以只能写一条；更长的降级链见
# mp_updater.py 的 DEFAULT_PROXIES（先直连、超时再按镜像顺序降级）。
GITHUB_PROXY=https://gh-proxy.com/
# 额外加速前缀（更新器专用，逗号分隔，按顺序降级）：内置列表失效时改这里即可，无需改代码
# 2026-12-15 实测：ghfast.top / ghproxy.imciel.com 20s 内连 TCP 都建不起来，已移除
GITHUB_PROXY_MIRRORS=https://gh-proxy.com/,https://v4.gh-proxy.org/
# 自动更新：应用每次启动（重启）前检查上游 Release 并就地升级，无需重新构建安装包
MP_AUTO_UPDATE=1
# 更新通道：release=仅正式版 / prerelease=含测试版 / off=关闭
MP_UPDATE_CHANNEL=release
# 检查间隔（秒）：避免每次重启都去查一次 GitHub
MP_UPDATE_INTERVAL=21600
# 是否顺带同步 Python 依赖：新版本引入新依赖时必须开启
MP_UPDATE_DEPS=1
# 站点资源同步：认证扩展（sites.*）与站点索引（user.sites.v3.bin）由
# jxxghp/MoviePilot-Resources 独立发布，与主程序版本无关；开启后每次启动前
# 一并检查。索引与扩展必须成对替换，失败会自动回滚且不影响启动。
MP_AUTO_UPDATE_RESOURCE=1
# 网关免登录（可选，默认关闭）：网关代理由 app.env 的 SUPERUSER / SUPERUSER_PASSWORD
# 代登录一次，点开应用直接进 MoviePilot，不再显示登录页。
# 注意：开启后任何能打开本应用（即已通过飞牛网关登录）的人都会拿到超管权限，
# 多用户 NAS 或把飞牛面板暴露到公网时请保持关闭；在 MoviePilot 界面里改过密码后，
# 这里的 SUPERUSER_PASSWORD 也要同步修改，否则免登录会自动降级回登录页。
MP_GATEWAY_AUTOLOGIN=${gateway_autologin}
EOF
    echo "fresh"
    return 0
}

# ---------------------------------------------------------------------------
# Python 运行时解析
# ---------------------------------------------------------------------------
# 新版本使用 fnOS 提供的 CPython 3.14 + 持久化独立 venv。
# 保留 app/python 与 app/venv 检测仅用于旧包/异常升级兼容。
MP_FNOS_PYTHON_CANDIDATES=(
    "/var/apps/python314/target/bin/python3"
    "/var/apps/python314/target/bin/python3.14"
    "/usr/bin/python3.14"
    "/usr/local/bin/python3.14"
)

mp_fnos_python() {
    local py
    for py in "${MP_FNOS_PYTHON_CANDIDATES[@]}"; do
        if [ -x "${py}" ] && "${py}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,14) else 1)' >/dev/null 2>&1; then
            echo "${py}"
            return 0
        fi
    done
    return 1
}

mp_runtime_dir() {
    if [ -x "${TRIM_APPDEST:-}/python/bin/python3" ]; then
        echo "${TRIM_APPDEST}/python"
        return 0
    fi
    if [ -x "${TRIM_APPDEST:-}/venv/bin/python" ]; then
        echo "${TRIM_APPDEST}/venv"
        return 0
    fi
    if [ -x "${TRIM_PKGVAR:-}/venv/bin/python3" ] || [ -x "${TRIM_PKGVAR:-}/venv/bin/python" ]; then
        echo "${TRIM_PKGVAR}/venv"
        return 0
    fi
    return 1
}

mp_app_python() {
    local rt
    if rt="$(mp_runtime_dir)"; then
        if [ -x "${rt}/bin/python3" ]; then
            echo "${rt}/bin/python3"
        elif [ -x "${rt}/bin/python" ]; then
            echo "${rt}/bin/python"
        else
            return 1
        fi
        return 0
    fi
    return 1
}

# 代理只使用标准库，可直接由系统 Python 3.14 运行；应用后端始终使用 venv。
mp_any_python() {
    local rt py
    if rt="$(mp_runtime_dir)" && [ -x "${rt}/bin/python3" ]; then
        echo "${rt}/bin/python3"
        return 0
    fi
    if py="$(mp_fnos_python)"; then
        echo "${py}"
        return 0
    fi
    command -v python3 2>/dev/null
}

# 确保包的临时目录可用，并把它交给应用运行用户。
#
# 背景（线上事故）：fnOS 的 TRIM_PKGTMP 指向 /vol{n}/@apptemp/{appname}，这个目录
# **不保证存在**；而它的父目录 /vol{n}/@apptemp 是 root:755，应用以专用用户运行
# （见 config/privilege 的 run-as: package），根本无权在其中补建子目录。于是
# cmd/main 里 `mkdir -p "$TRIM_PKGTMP"` 静默失败，后续把该目录当作重定向落点：
#   * `nohup supervisor.py >> "$SUPER_STDIO_LOG"` —— 重定向失败，bash 直接放弃执行
#     整条命令，主管进程从未启动，界面只显示"主管进程启动失败"且日志无任何线索；
#   * 更新器 stdio 落点同样失败，启动前的 `mp_updater --auto` 因此常年 rc=1。
#
# install / upgrade 阶段以 root 运行，是唯一能正确建出这个目录并把属主交给运行
# 用户的时机；先建好，运行期就不会再落到那条失败路径上。
# 返回：0 = 目录就绪（回显路径）；1 = 无法创建（调用方自行兜底）
mp_ensure_pkgtmp() {
    local dir="${TRIM_PKGTMP:-}" user
    [ -n "$dir" ] || return 1
    mkdir -p "$dir" 2>/dev/null || return 1
    if user="$(mp_app_user)" && chown -R "${user}:${user}" "$dir" 2>/dev/null; then
        # 属主已交给运行用户，可以收紧到 700
        chmod 700 "$dir" 2>/dev/null || true
    else
        # 认不出运行用户时**不能**chmod 700：那会让 root 独占目录，反而重现
        # "应用无法写入临时目录"这个故障。与 mp_secure_config 同一原则：
        # 宁可靠宽松权限保证可用，也不能让应用写不进去。
        chmod 777 "$dir" 2>/dev/null || true
    fi
    echo "$dir"
    return 0
}

# ---------------------------------------------------------------------------
# 安装/升级后的首次启动跳过联网更新检查
# ---------------------------------------------------------------------------
# fnOS 应用中心在 install / upgrade 回调结束后会**自动启动**应用（不是用户点的）。
# 这一刻程序目录刚被整包替换，version.py 就是包里那份，联网查询注定返回"已是最新"，
# 而检查本身是四级降级 + 120s 整体预算 -- 在 GitHub 直连不通的网络上要逐级走完才
# 失败，期间启动脚本卡在 run_updater，极易拖过应用中心的启动超时（实测 10 分钟），
# 表现为应用永久"启用中" / "执行应用启动脚本失败"。
#
# 规则：
#   * 装包（安装 / 升级）后的那次自动启动不检查（回调里先留标记，start 取走即删）
#   * 用户主动的重启 / 启动照常检查（没有标记，走原有 --auto 逻辑）
#   * 标记带时间戳，`MP_SKIP_UPDATE_TTL`（默认 900s）过期作废：回调写完却没人来取
#     （例如用户选了"仅安装不启动"）时，不会把下一次真正的手动重启也吞掉
mp_skip_update_marker() {
    echo "${TRIM_PKGVAR:-/tmp}/${APP_NAME:-moviepilot}.skip-update-once"
}

mp_skip_update_mark() {
    local marker user
    marker="$(mp_skip_update_marker)"
    mkdir -p "$(dirname "${marker}")" 2>/dev/null || return 1
    printf '%s\n' "$(date +%s)" > "${marker}" 2>/dev/null || return 1
    if user="$(mp_app_user 2>/dev/null)"; then
        chown "${user}:${user}" "${marker}" 2>/dev/null || true
    fi
    chmod 600 "${marker}" 2>/dev/null || true
    return 0
}

# 有有效标记就返回 0（并删除标记：只跳过一次），否则返回 1。
mp_skip_update_take() {
    local marker ts now ttl
    marker="$(mp_skip_update_marker)"
    [ -f "${marker}" ] || return 1
    ts="$(cat "${marker}" 2>/dev/null)"
    rm -f "${marker}" 2>/dev/null || true
    case "${ts}" in
        ''|*[!0-9]*) return 1 ;;
    esac
    now="$(date +%s)"
    ttl="${MP_SKIP_UPDATE_TTL:-900}"
    case "${ttl}" in
        ''|*[!0-9]*) ttl=900 ;;
    esac
    [ $((now - ts)) -le "${ttl}" ] || return 1
    return 0
}
