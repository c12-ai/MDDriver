#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
cd -- "$root"

[[ $(uname -s) == Linux ]] || fail '请在 Linux 电脑上运行此部署包。'
arch=$(uname -m)
case "$arch" in
    x86_64 | aarch64) ;;
    *) fail "不支持此 Linux 架构：$arch。部署包支持 x86_64 和 aarch64。" ;;
esac
getconf GNU_LIBC_VERSION >/dev/null 2>&1 || fail '此部署包需要使用 glibc 的 Linux。'

python_archive="runtime/cpython-3.12.16+20261201-$arch-unknown-linux-gnu-install_only_stripped.tar.gz"
modbus_wheel="wheels/pymodbus-3.11.4-py3-none-any.whl"
amr_wheels=(wheels/flexiv_amr-1.0.1-cp312-cp312-manylinux*_"$arch".whl)
[[ ${#amr_wheels[@]} == 1 && -f ${amr_wheels[0]} ]] || fail "找不到唯一的 $arch Flexiv SDK wheel。"
for file in "$python_archive" "$modbus_wheel" robot.local.toml agv.local.toml mddriver/__main__.py; do
    [[ -f "$file" ]] || fail "部署包缺少文件：$file。请重新完整解压。"
done

python_dir="$root/.md-python-3.12.16-$arch"
python="$python_dir/bin/python3.12"
verify_python() {
    "$1" -I -c 'import importlib.metadata as m; import flexiv_amr, pymodbus; assert m.version("flexiv-amr") == "1.0.1" and m.version("pymodbus") == "3.11.4"'
}

if [[ ! -d "$python_dir" ]]; then
    echo "正在离线安装 MDDriver（$arch）…"
    install_dir=$(mktemp -d "$root/.md-install.XXXXXX")
    trap 'rm -rf -- "$install_dir"' EXIT
    tar -xzf "$python_archive" -C "$install_dir"
    local_python="$install_dir/python/bin/python3.12"
    if ! "$local_python" -I -m pip --version >/dev/null 2>&1; then
        "$local_python" -I -m ensurepip
    fi
    PIP_CONFIG_FILE=/dev/null "$local_python" -I -m pip --isolated --disable-pip-version-check install \
        --no-index --only-binary=:all: --prefix "$install_dir/python" \
        "$modbus_wheel" "${amr_wheels[0]}"
    verify_python "$local_python"
    mv -T -- "$install_dir/python" "$python_dir"
    rmdir -- "$install_dir"
    trap - EXIT
else
    verify_python "$python" || fail "无法使用部署环境 $python_dir。请在一个空目录重新解压。"
fi

echo '正在启动 MDDriver。默认工作台为 http://127.0.0.1:8082/tasks，按 Ctrl+C 停止。'
exec "$python" -E -s -u -m mddriver --managed-api --listen 0.0.0.0 --port 8082 \
    --robot-config robot.local.toml --agv-config agv.local.toml "$@"
