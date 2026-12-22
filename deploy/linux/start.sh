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

python_archives=(runtime/cpython-3.12.*-"$arch"-unknown-linux-gnu-install_only*.tar.gz)
[[ ${#python_archives[@]} == 1 && -f ${python_archives[0]} ]] || fail "找不到唯一的 $arch Python 3.12 运行时（runtime/）。"
amr_wheels=(wheels/flexiv_amr-1.0.1-cp312-cp312-manylinux*_"$arch"*.whl)
[[ ${#amr_wheels[@]} == 1 && -f ${amr_wheels[0]} ]] || fail "找不到唯一的 $arch Flexiv SDK wheel。"
required_wheels=(
    pymodbus-3.11.4-py3-none-any.whl
    fastapi-*.whl uvicorn-*.whl starlette-*.whl pydantic-*.whl anyio-*.whl h11-*.whl click-*.whl idna-*.whl
    typing_extensions-*.whl typing_inspection-*.whl annotated_types-*.whl annotated_doc-*.whl
    pydantic_core-*-cp312-cp312-manylinux*_"$arch"*.whl
    numpy-*-cp312-cp312-manylinux*_"$arch"*.whl
    opencv_python_headless-*-manylinux*_"$arch"*.whl
)
for pattern in "${required_wheels[@]}"; do
    compgen -G "wheels/$pattern" >/dev/null || fail "部署包缺少 wheels/$pattern。请重新完整解压。"
done
for file in robot.local.toml agv.local.toml mddriver/__main__.py; do
    [[ -f "$file" ]] || fail "部署包缺少文件：$file。请重新完整解压。"
done

py_base=$(basename -- "${python_archives[0]}")
py_tag=${py_base%%-"$arch"-*}
python_dir="$root/.md-$py_tag-$arch"
python="$python_dir/bin/python3.12"
# Any change of the bundled wheels (or Python archive) renews the local environment.
wheel_stamp=$(cd -- wheels && stat -c '%n %s' -- *.whl | LC_ALL=C sort; printf '%s\n' "$py_base")

verify_python() {
    "$1" -I -c 'import importlib.metadata as m; import cv2, fastapi, flexiv_amr, numpy, pymodbus, sqlite3, uvicorn; assert m.version("flexiv-amr") == "1.0.1" and m.version("pymodbus") == "3.11.4"'
}

if [[ -d "$python_dir" && "$(cat -- "$python_dir/.md-wheels" 2>/dev/null || true)" != "$wheel_stamp" ]]; then
    echo '检测到部署包依赖已更新，正在重建本地环境…'
    rm -rf -- "$python_dir"
fi

if [[ ! -d "$python_dir" ]]; then
    echo "正在离线安装 MDDriver（$arch）…"
    install_dir=$(mktemp -d "$root/.md-install.XXXXXX")
    trap 'rm -rf -- "$install_dir"' EXIT
    tar -xzf "${python_archives[0]}" -C "$install_dir"
    local_python="$install_dir/python/bin/python3.12"
    if ! "$local_python" -I -m pip --version >/dev/null 2>&1; then
        "$local_python" -I -m ensurepip
    fi
    PIP_CONFIG_FILE=/dev/null "$local_python" -I -m pip --isolated --disable-pip-version-check install \
        --no-index --only-binary=:all: --find-links "$root/wheels" --prefix "$install_dir/python" \
        pymodbus==3.11.4 flexiv-amr==1.0.1 fastapi uvicorn numpy opencv-python-headless
    verify_python "$local_python"
    printf '%s\n' "$wheel_stamp" >"$install_dir/python/.md-wheels"
    mv -T -- "$install_dir/python" "$python_dir"
    rmdir -- "$install_dir"
    trap - EXIT
else
    verify_python "$python" || fail "无法使用部署环境 $python_dir。请在一个空目录重新解压。"
fi

echo '正在启动 MDDriver。默认工作台为 http://127.0.0.1:8082/tasks，按 Ctrl+C 停止。'
exec "$python" -E -s -u -m mddriver --managed-api --listen 0.0.0.0 --port 8082 \
    --robot-config robot.local.toml --agv-config agv.local.toml "$@"
