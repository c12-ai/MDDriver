"""Build the self-contained Linux offline bundle (x86_64 and aarch64) from the repository.

Run on any machine with network access:

    ./deploy/linux/package.sh                 # both architectures -> dist/mddriver-linux(.tar.gz)
    ./deploy/linux/package.sh --arch aarch64  # one architecture

Every Python package comes from the exact versions and SHA-256 hashes pinned in uv.lock. The compiled wheels are the
CPython 3.12 manylinux builds (the oldest glibc variant when several exist). The Flexiv AMR SDK wheels come from the
official flexiv_amr_sdk GitHub release, and the standalone CPython 3.12 runtimes from uv's python-build-standalone list.
Downloads are cached in wheels/ and runtime/ (both git-ignored) and reused on the next run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tarfile
import tomllib
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
ARCHES = ("x86_64", "aarch64")
AMR_RELEASE_API = "https://api.github.com/repos/flexivrobotics/flexiv_amr_sdk/releases/tags/v1.0.1"
OLD_GLIBC_MARKS = ("manylinux2014", "manylinux_2_17")
PYTHON_TAG = "-cp312-cp312-"
USER_AGENT = "mddriver-packager"
COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


@dataclass(frozen=True)
class Artifact:
    filename: str
    url: str | None = None
    sha256: str | None = None


def _wheel_hash(wheel: dict) -> str | None:
    value = wheel.get("hash", "")
    return value.removeprefix("sha256:") if value.startswith("sha256:") else None


def select_locked_wheels(lock: dict, arches: tuple[str, ...]) -> list[Artifact]:
    """The wheels uv.lock pins for CPython 3.12 on Linux, for each requested architecture."""
    chosen: list[Artifact] = []
    for package in lock["package"]:
        markers = package.get("resolution-markers", [])
        if package["name"] == "mddriver" or (markers and all("python_full_version < '3.12'" in m for m in markers)):
            continue
        wheels = [(w["url"].rsplit("/", 1)[-1], w) for w in package.get("wheels", [])]
        universal = [(name, w) for name, w in wheels if name.endswith("-none-any.whl")]
        if universal:
            name, wheel = universal[0]
            chosen.append(Artifact(name, wheel["url"], _wheel_hash(wheel)))
            continue
        for arch in arches:
            candidates = [
                (name, w)
                for name, w in wheels
                if "manylinux" in name and name.endswith(f"_{arch}.whl") and (PYTHON_TAG in name or "-abi3-" in name)
            ]
            if not candidates:
                raise RuntimeError(f"uv.lock 中 {package['name']} 没有 {arch} 的 CPython 3.12 manylinux wheel")
            candidates.sort(key=lambda item: (not any(mark in item[0] for mark in OLD_GLIBC_MARKS), item[0]))
            name, wheel = candidates[0]
            chosen.append(Artifact(name, wheel["url"], _wheel_hash(wheel)))
    return chosen


def _fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def resolve_amr_wheels(arches: tuple[str, ...], cache: Path) -> list[Artifact]:
    found: dict[str, Artifact] = {}
    for arch in arches:
        cached = sorted(cache.glob(f"flexiv_amr-1.0.1{PYTHON_TAG}manylinux*_{arch}*.whl"))
        if cached:
            found[arch] = Artifact(cached[0].name)
    missing = [arch for arch in arches if arch not in found]
    if missing:
        release = _fetch_json(AMR_RELEASE_API)
        assets: list[dict] = release.get("assets", [])
        for arch in missing:
            matches = [
                a
                for a in assets
                if a["name"].startswith("flexiv_amr-1.0.1") and PYTHON_TAG in a["name"] and "manylinux" in a["name"]
                and arch in a["name"] and a["name"].endswith(".whl")
            ]  # fmt: skip
            if not matches:
                raise RuntimeError(
                    f"flexiv_amr_sdk v1.0.1 没有 {arch} 的 cp312 manylinux wheel：{[a['name'] for a in assets]}"
                )
            asset = matches[0]
            digest = asset.get("digest") or ""
            found[arch] = Artifact(
                asset["name"], asset["browser_download_url"], digest.removeprefix("sha256:") if digest else None
            )
    return [found[arch] for arch in arches]


def _file_name(url: str) -> str:
    return unquote(url.rsplit("/", 1)[-1])


def resolve_python_runtimes(arches: tuple[str, ...], cache: Path) -> list[Artifact]:
    found: dict[str, Artifact] = {}
    for arch in arches:
        cached = sorted(cache.glob(f"cpython-3.12.*-{arch}-unknown-linux-gnu-install_only*.tar.gz"))
        if cached:
            found[arch] = Artifact(cached[-1].name)
    missing = [arch for arch in arches if arch not in found]
    if missing:
        listing = subprocess.run(
            ["uv", "python", "list", "--all-platforms", "--all-arches", "--output-format", "json"],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        entries = [item.get("url") or "" for item in json.loads(listing.stdout)]
        for arch in missing:
            suffix = f"-{arch}-unknown-linux-gnu-install_only_stripped.tar.gz"
            urls = sorted(
                (u for u in entries if _file_name(u).startswith("cpython-3.12.") and _file_name(u).endswith(suffix)),
                key=_file_name,
            )
            if not urls:
                raise RuntimeError(f"uv 的 Python 列表里没有 Linux {arch} 的 CPython 3.12")
            url = urls[-1]
            found[arch] = Artifact(_file_name(url), url)
    return [found[arch] for arch in arches]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch(artifact: Artifact, cache: Path) -> Path:
    """The artifact in `cache`, downloaded (with retries) and hash-checked when needed."""
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / artifact.filename
    if (
        target.is_file()
        and target.stat().st_size > 0
        and (artifact.sha256 is None or _sha256(target) == artifact.sha256)
    ):
        return target
    if artifact.url is None:
        raise RuntimeError(f"缓存中的 {artifact.filename} 缺失或校验失败，且没有下载地址")
    partial = target.with_name(target.name + ".part")
    last: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"下载 {artifact.filename}（第 {attempt} 次）…", flush=True)
            request = urllib.request.Request(artifact.url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as out:
                shutil.copyfileobj(response, out, 1 << 20)
            if artifact.sha256 is not None and _sha256(partial) != artifact.sha256:
                raise RuntimeError("SHA-256 校验失败")
            if artifact.filename.endswith(".tar.gz") and not tarfile.is_tarfile(partial):
                raise RuntimeError("不是有效的 tar.gz")
            partial.replace(target)
            return target
        except (OSError, RuntimeError) as error:
            last = error
            partial.unlink(missing_ok=True)
    raise RuntimeError(f"下载 {artifact.filename} 失败：{last}")


def assemble(out_dir: Path, wheels: list[Path], runtimes: list[Path]) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    start = out_dir / "start.sh"
    shutil.copy2(ROOT / "deploy/linux/start.sh", start)
    start.chmod(0o755)
    shutil.copytree(ROOT / "mddriver", out_dir / "mddriver", ignore=COPY_IGNORE)
    for name in ("robot", "agv"):
        local, example = ROOT / f"{name}.local.toml", ROOT / f"{name}.example.toml"
        shutil.copy2(example, out_dir / example.name)
        shutil.copy2(local if local.is_file() else example, out_dir / local.name)
        if not local.is_file():
            print(f"提示：没有 {local.name}，已用 {example.name} 代替，部署前请核对 IP 与站点。")
    for name in (
        "cameras.json",
        "README.md",
        "ARCHITECTURE.md",
        "webhook.example.toml",
        "e350.example.toml",
        "DOWNSTREAM.md",
    ):
        if (ROOT / name).is_file():
            shutil.copy2(ROOT / name, out_dir / name)
    for folder, files in (("wheels", wheels), ("runtime", runtimes)):
        (out_dir / folder).mkdir()
        for file in files:
            shutil.copy2(file, out_dir / folder / file.name)


def make_tarball(out_dir: Path, tarball: Path) -> None:
    tarball.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball, "w:gz", compresslevel=1) as archive:
        archive.add(out_dir, arcname=out_dir.name)


def main() -> None:
    parser = argparse.ArgumentParser(description="制作 MDDriver Linux 离线部署包")
    parser.add_argument("--arch", choices=("all", *ARCHES), default="all")
    parser.add_argument("--cache-wheels", type=Path, default=ROOT / "wheels")
    parser.add_argument("--cache-runtime", type=Path, default=ROOT / "runtime")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "dist/mddriver-linux")
    parser.add_argument("--tarball", type=Path, default=ROOT / "dist/mddriver-linux.tar.gz")
    parser.add_argument("--no-tarball", action="store_true")
    args = parser.parse_args()
    arches = ARCHES if args.arch == "all" else (args.arch,)

    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    wheel_artifacts = [*select_locked_wheels(lock, arches), *resolve_amr_wheels(arches, args.cache_wheels)]
    wheels = [fetch(artifact, args.cache_wheels) for artifact in wheel_artifacts]
    runtimes = [fetch(artifact, args.cache_runtime) for artifact in resolve_python_runtimes(arches, args.cache_runtime)]
    assemble(args.out_dir, wheels, runtimes)
    print(f"已生成 {args.out_dir}：{len(wheels)} 个 wheel，{len(runtimes)} 个 Python 运行时（{', '.join(arches)}）")
    if not args.no_tarball:
        make_tarball(args.out_dir, args.tarball)
        print(f"已生成 {args.tarball}（{args.tarball.stat().st_size / (1 << 20):.1f} MiB）")


if __name__ == "__main__":
    main()
