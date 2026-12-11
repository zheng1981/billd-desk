#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RustDesk Ubuntu 本地构建工具链。

在 Ubuntu（20.04/22.04/24.04，x86_64）上完成：
  环境自检 -> 安装系统依赖 -> 拉取官方源码 -> 应用定制补丁 -> 生成
  flutter_rust_bridge 桥接代码 -> 编译 Rust 核心 -> 编译 Flutter UI ->
  打包 .deb -> 汇总产物路径。

特性：
  - 与 rustdesk-custom.ps1 相同的定制项（自建服务器/公钥、固定密码、
    完全访问、禁用更新），补丁幂等，可重复执行；
  - 工具链（Rust 1.75 / Flutter 3.24.5 / vcpkg 固定提交）与源码分离缓存，
    重复构建不再下载；
  - 每一步都可单独跳过（--skip-deps/--skip-toolchain/...），便于排查；
  - --check 只做环境与补丁锚点自检，不改动任何文件。

用法示例：
  sudo python3 ubuntu/build.py \\
      --id-server hbbs.example.com:21116 \\
      --relay-server hbbr.example.com:21117 \\
      --api-server http://hbbs.example.com:21114 \\
      --public-key "SERVER_PUBLIC_KEY_BASE64" \\
      --preset-password "MyPassword"

  python3 ubuntu/build.py --check          # 环境自检
  python3 ubuntu/build.py --skip-deps --skip-toolchain   # 复用已有工具链
"""

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------------------
# 版本与常量（默认对齐当前定制基线 1.5.6）
# 注意：RustDesk 官方仓库尚未发布 1.5.6 tag；本地拉取官方源码时请使用
#       --version 1.5.5，或在官方发布后改为对应 tag。此常量同时用于发布版本展示。
# ---------------------------------------------------------------------------
DEFAULT_VERSION = "1.5.6"
DEFAULT_RUST_VERSION = "1.75.0"
DEFAULT_FLUTTER_VERSION = "3.24.5"
DEFAULT_BRIDGE_FLUTTER_VERSION = "3.22.3"  # 桥接代码用 3.22.3 生成（官方 bridge 任务）
DEFAULT_VCPKG_COMMIT = "120deac3062162151622ca4860575a33844ba10b"  # 1.4.9 回退值，实际以源码 workflow 为准
CARGO_EXPAND_VERSION = "1.0.95"
FRB_VERSION = "1.80.1"
VCPKG_CMAKE_VERSION = "4.3.0"
BUILD_FEATURES = "hwcodec,flutter,unix-file-copy-paste"

# 官方 flutter-build.yml (build-rustdesk-linux) 使用的 apt 依赖
APT_PACKAGES = [
    "build-essential", "clang", "cmake", "curl", "gcc", "g++", "git",
    "libayatana-appindicator3-dev", "libasound2-dev", "libclang-dev",
    "libdbus-1-dev", "libglib2.0-dev", "libgstreamer1.0-dev",
    "libgstreamer-plugins-base1.0-dev", "libgtk-3-dev", "liblzma-dev",
    "libpam0g-dev", "libpulse-dev", "libssl-dev", "libunwind-dev", "libva-dev",
    "libxcb-randr0-dev", "libxcb-shape0-dev", "libxcb-xfixes0-dev",
    "libxdo-dev", "libxfixes-dev", "llvm-dev", "nasm", "ninja-build",
    "pkg-config", "python3", "rpm", "unzip", "wget", "xz-utils", "zip",
    "autoconf", "automake", "libtool", "patch",
]

ROOT = Path(__file__).resolve().parent.parent
UBUNTU_DIR = Path(__file__).resolve().parent

sys.path.insert(0, str(UBUNTU_DIR))
import apply_patches  # noqa: E402


class BuildError(Exception):
    """构建流程中的可预期错误。"""


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def step(title):
    print("\n==== %s ====" % title, flush=True)


def run(cmd, cwd=None, env=None, check=True):
    """执行外部命令；失败时抛出 BuildError（不隐藏原始输出）。"""
    cmd = [str(c) for c in cmd]
    log("$ " + " ".join(cmd))
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env)
    if check and proc.returncode != 0:
        raise BuildError("命令执行失败（退出码 %d）：%s" % (proc.returncode, " ".join(cmd)))
    return proc.returncode


def which(name):
    return shutil.which(name)


def sudo_prefix():
    if os.geteuid() == 0:
        return []
    return ["sudo"]


def http_download(url, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    log("下载 %s" % url)
    with urllib.request.urlopen(url, timeout=120) as resp, open(dest, "wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_report = 0
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if total and done - last_report >= 100 * 1024 * 1024:
                last_report = done
                log("  ... %.0f%% (%d MB)" % (done * 100.0 / total, done // (1024 * 1024)))
    log("下载完成：%s (%.1f MB)" % (dest, dest.stat().st_size / 1024.0 / 1024.0))


def extract_tar_xz(archive, dest_dir):
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    log("解压 %s" % archive)
    with tarfile.open(str(archive), "r:xz") as tar:
        tar.extractall(str(dest_dir))
    entries = list(dest_dir.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest_dir


# ---------------------------------------------------------------------------
# 环境自检
# ---------------------------------------------------------------------------
def _os_release():
    info = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    info[k] = v.strip('"')
    except OSError:
        pass
    return info


def _mem_total_gb():
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024.0 / 1024.0
    except OSError:
        pass
    return 0.0


def _disk_free_gb(path):
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(str(probe)).free / 1024.0 / 1024.0 / 1024.0
    except OSError:
        return 0.0


def preflight(args, check_only=False):
    """返回 (阻塞问题列表, 警告列表)。"""
    issues, warnings = [], []
    system = platform.system()
    machine = platform.machine()

    log("系统：%s %s (%s)" % (system, platform.release(), machine))
    if system != "Linux":
        issues.append(
            "当前宿主不是 Linux（%s）。本工具链需在 Ubuntu 上执行；"
            "Windows 请启用 WSL2 并安装 Ubuntu 22.04 后在其中运行。" % system
        )
        return issues, warnings

    rel = _os_release()
    distro = rel.get("ID", "").lower()
    version = rel.get("VERSION_ID", "")
    log("发行版：%s %s" % (distro or "unknown", version))
    if distro not in ("ubuntu", "debian"):
        warnings.append("非 Ubuntu/Debian 发行版（%s），apt 依赖安装可能失败。" % distro)
    elif distro == "ubuntu" and version not in ("20.04", "22.04", "24.04", "24.10"):
        warnings.append("未在 Ubuntu %s 上验证，建议使用 22.04 / 24.04。" % version)

    if machine not in ("x86_64", "amd64"):
        issues.append("当前仅内置 x86_64 构建（检测到 %s）；ARM64 需 flutter-elinux 方案。" % machine)

    mem = _mem_total_gb()
    log("内存：%.1f GB" % mem)
    if mem and mem < 8:
        warnings.append("内存仅 %.1f GB，建议 >= 8 GB 或增加 swap（vcpkg 编译 ffmpeg 较吃内存）。" % mem)

    for label, path in (("工作目录", args.work_dir.parent), ("工具链缓存", args.cache_dir)):
        free = _disk_free_gb(path)
        log("磁盘可用（%s）：%.1f GB" % (label, free))
        if free < args.min_free_gb:
            issues.append(
                "%s 可用空间 %.1f GB，低于建议的 %d GB（vcpkg/Flutter/Rust 构建产物较大）。"
                % (label, free, args.min_free_gb)
            )

    required = ["git", "python3", "tar", "dpkg-deb"]
    for tool in required:
        if not which(tool):
            issues.append("缺少命令：%s（执行依赖安装步骤会自动补齐）" % tool)

    if not check_only:
        return issues, warnings
    return issues, warnings


# ---------------------------------------------------------------------------
# 依赖与工具链
# ---------------------------------------------------------------------------
def install_deps(args):
    step("安装系统依赖（apt）")
    if os.geteuid() != 0 and not which("sudo"):
        raise BuildError("需要 root 权限安装依赖，或以 root 运行，或先安装 sudo。")
    sudo = sudo_prefix()
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    dpkg_opts = [
        "-o", "Dpkg::Options::=--force-confdef",
        "-o", "Dpkg::Options::=--force-confold",
    ]
    # 镜像可能带有失效的 PPA / apt-mirrors 配置，update 失败时先用现有索引继续
    code = run(
        sudo + ["apt-get", "update", "-y", "-o", "Acquire::Retries=3"],
        env=env, check=False,
    )
    if code != 0:
        log("apt-get update 失败（退出码 %d），先使用现有索引继续" % code)

    # 清理镜像里可能存在的 hold 与半安装状态
    run(sudo + ["apt-mark", "unhold", "libunwind-dev", "libunwind8"],
        env=env, check=False)
    run(sudo + ["dpkg", "--configure", "-a"], env=env, check=False)
    run(sudo + ["apt-get", "-f", "install", "-y", "--allow-downgrades"] + dpkg_opts,
        env=env, check=False)

    base = sudo + ["apt-get", "install", "-y"] + dpkg_opts
    # Ubuntu 22.04 的 libgstreamer1.0-dev 依赖 libunwind-dev，先单独装，
    # 避免一次解析整包列表时被一个依赖卡死
    run(base + ["--no-install-recommends", "libunwind-dev"],
        env=env, check=False)
    ok = run(
        base + ["--no-install-recommends"] + APT_PACKAGES,
        env=env, check=False,
    )
    if ok != 0:
        log("依赖安装失败（退出码 %d），执行 apt-get -f install 后重试" % ok)
        run(sudo + ["apt-get", "-f", "install", "-y", "--allow-downgrades"] + dpkg_opts,
            env=env, check=False)
        ok = run(base + ["--allow-downgrades"] + APT_PACKAGES, env=env, check=False)
    if ok != 0:
        raise BuildError(
            "系统依赖安装失败（退出码 %d）。若为 libunwind-dev / "
            "libgstreamer1.0-dev 冲突，请在服务器执行："
            "sudo apt-mark unhold libunwind-dev libunwind8; "
            "sudo apt-get -f install -y; "
            "sudo apt-get install -y libunwind-dev" % ok
        )
    # 与官方一致：RustDesk 使用自编译 opus，移除系统 libopus-dev 避免误用
    run(sudo + ["apt-get", "remove", "-y", "libopus-dev"],
        env=env, check=False)


def _cargo_bin(name):
    exe = Path.home() / ".cargo" / "bin" / name
    return str(exe) if exe.exists() else (which(name) or "")


def ensure_rust(args):
    step("准备 Rust %s" % args.rust_version)
    rustup = _cargo_bin("rustup")
    if not rustup:
        log("未找到 rustup，安装 rustup（不改变默认 toolchain）...")
        init = args.cache_dir / "rustup-init.sh"
        http_download("https://sh.rustup.rs", init)
        run(["sh", str(init), "-y", "--default-toolchain", "none", "--profile", "minimal"])
        rustup = _cargo_bin("rustup")
        if not rustup:
            raise BuildError("rustup 安装后仍未找到，请检查 ~/.cargo/bin。")
    run([rustup, "toolchain", "install", args.rust_version, "--profile", "minimal", "--component", "rustfmt"])
    cargo = _cargo_bin("cargo")
    if not cargo:
        raise BuildError("未找到 cargo。")
    run([cargo, "+%s" % args.rust_version, "--version"])


def _apply_diff_idempotent(repo_dir, diff_path):
    """在 Flutter SDK 内应用官方 patch，已应用则跳过。"""
    repo_dir = Path(repo_dir)
    diff_path = str(diff_path)
    if (repo_dir / ".git").exists():
        if run(["git", "-C", str(repo_dir), "apply", "--reverse", "--check", diff_path],
               check=False) == 0:
            log("Flutter 补丁已应用，跳过：%s" % Path(diff_path).name)
            return
        run(["git", "-C", str(repo_dir), "apply", diff_path])
    else:
        if run(["patch", "-p1", "-d", str(repo_dir), "--dry-run", "-R", "-i", diff_path],
               check=False) == 0:
            log("Flutter 补丁已应用，跳过：%s" % Path(diff_path).name)
            return
        run(["patch", "-p1", "-d", str(repo_dir), "-i", diff_path])


def ensure_flutter(args, version, cache_name, diff_path=None):
    sdk = args.cache_dir / cache_name
    flutter = sdk / "bin" / "flutter"
    if not flutter.is_file():
        archive = args.cache_dir / ("flutter_linux_%s-stable.tar.xz" % version)
        if not archive.is_file():
            http_download(
                "https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/"
                "flutter_linux_%s-stable.tar.xz" % version,
                archive,
            )
        extracted = extract_tar_xz(archive, args.cache_dir / ("_extract_" + cache_name))
        if sdk.exists():
            shutil.rmtree(str(sdk))
        extracted.rename(sdk)
    else:
        log("Flutter %s 已存在：%s" % (version, sdk))

    os.chmod(str(flutter), 0o755)
    if diff_path and Path(diff_path).is_file():
        _apply_diff_idempotent(sdk, diff_path)

    env = build_env(args, flutter_sdk=sdk)
    run([str(flutter), "--version"], env=env)
    return sdk


def ensure_cargo_tools(args):
    step("准备桥接代码生成工具（cargo-expand / flutter_rust_bridge_codegen）")
    tools_root = args.cache_dir / "cargo-tools"
    bin_dir = tools_root / "bin"
    cargo = _cargo_bin("cargo")
    env = build_env(args)

    if not (bin_dir / "cargo-expand").is_file():
        run([cargo, "+%s" % args.rust_version, "install", "cargo-expand",
             "--version", CARGO_EXPAND_VERSION, "--locked", "--root", str(tools_root)], env=env)
    else:
        log("cargo-expand 已存在，跳过")

    if not (bin_dir / "flutter_rust_bridge_codegen").is_file():
        run([cargo, "+%s" % args.rust_version, "install", "flutter_rust_bridge_codegen",
             "--version", FRB_VERSION, "--features", "uuid", "--locked",
             "--root", str(tools_root)], env=env)
    else:
        log("flutter_rust_bridge_codegen 已存在，跳过")

    return bin_dir


def _cmake_version(exe):
    proc = subprocess.run([str(exe), "--version"], capture_output=True, text=True)
    match = re.search(r"cmake version (\d+)\.(\d+)", proc.stdout or "")
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


def _verify_cmake(exe, label):
    exe = Path(exe)
    if not exe.is_file():
        log("%s 不存在：%s" % (label, exe))
        return False
    version = _cmake_version(exe)
    if version >= (4, 3):
        log("%s 校验通过：%s（%d.%d）" % (label, exe, version[0], version[1]))
        return True
    log("%s 校验失败：%s（版本 %s）" % (label, exe, version))
    return False


def _install_cmake_venv(target):
    """在缓存目录创建 venv 安装 cmake，避免 pip --target 的包装脚本 import 失败。"""
    venv_dir = target / "venv"
    exe = venv_dir / "bin" / "cmake"
    if _verify_cmake(exe, "venv CMake"):
        return exe
    if venv_dir.exists():
        shutil.rmtree(str(venv_dir))
    run(["python3", "-m", "venv", str(venv_dir)], check=False)
    pip = venv_dir / "bin" / "pip"
    if not pip.is_file():
        log("venv 创建失败或缺少 pip：%s" % venv_dir)
        return None
    code = run([
        str(pip), "install", "--disable-pip-version-check", "--no-input",
        "cmake==%s" % VCPKG_CMAKE_VERSION,
    ], check=False)
    if code != 0:
        log("venv 内 pip 安装 CMake 失败（退出码 %d）" % code)
        return None
    # 真正执行一次，确认 Python 包装脚本能 import cmake
    code = run([str(exe), "--version"], check=False)
    if code != 0 or not _verify_cmake(exe, "venv CMake"):
        return None
    return exe


def _install_cmake_binary(args, target):
    """回退方案：下载 Kitware 官方 CMake 二进制包。"""
    bin_dir = target / "binary" / "bin"
    exe = bin_dir / "cmake"
    if _verify_cmake(exe, "官方二进制 CMake"):
        return exe
    machine = platform.machine().lower()
    arch = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
    name = "cmake-%s-linux-%s" % (VCPKG_CMAKE_VERSION, arch)
    url = ("https://github.com/Kitware/CMake/releases/download/v%s/%s.tar.gz"
           % (VCPKG_CMAKE_VERSION, name))
    archive = args.cache_dir / (name + ".tar.gz")
    download_dir = target / "download"
    if download_dir.exists():
        shutil.rmtree(str(download_dir))
    download_dir.mkdir(parents=True, exist_ok=True)
    try:
        http_download(url, archive)
        log("解压 %s" % archive)
        with tarfile.open(str(archive), "r:gz") as tar:
            tar.extractall(str(download_dir))
    except Exception as exc:  # noqa: BLE001 - 下载/解压失败统一走回退报错
        log("下载或解压官方 CMake 失败：%s" % exc)
        return None
    finally:
        if archive.exists():
            archive.unlink()
    entries = [p for p in download_dir.iterdir() if p.is_dir()]
    if len(entries) != 1:
        log("官方 CMake 压缩包结构异常：%s" % entries)
        return None
    final_dir = target / "binary"
    if final_dir.exists():
        shutil.rmtree(str(final_dir))
    shutil.move(str(entries[0]), str(final_dir))
    shutil.rmtree(str(download_dir), ignore_errors=True)
    exe = final_dir / "bin" / "cmake"
    if not _verify_cmake(exe, "官方二进制 CMake"):
        return None
    return exe


def ensure_vcpkg_cmake(args):
    """vcpkg 2026.07 的 SPDX 脚本需要 CMake >= 4.3，系统版本过旧时单独装一份。

    只在 vcpkg 安装阶段用它，避免影响后续 cargo 构建使用的系统 CMake。
    先尝试 venv，失败后回退到 Kitware 官方二进制包，两者都校验 cmake --version。
    """
    system = which("cmake")
    if system and _cmake_version(system) >= (4, 3):
        log("系统 CMake 满足 vcpkg 要求：%s" % system)
        return None
    target = args.cache_dir / ("cmake-" + VCPKG_CMAKE_VERSION)
    target.mkdir(parents=True, exist_ok=True)
    log("系统 CMake 低于 4.3，安装 CMake %s 供 vcpkg 使用" % VCPKG_CMAKE_VERSION)
    exe = _install_cmake_venv(target)
    if not exe:
        log("venv 方式失败，回退到官方 CMake 二进制包")
        exe = _install_cmake_binary(args, target)
    if not exe:
        raise BuildError(
            "无法安装可用的 CMake >= 4.3（vcpkg 的 SPDX 脚本需要，否则报 "
            "string sub-command JSON ... STRING_ENCODE）。"
            "请手动安装后重试，例如：python3 -m venv /tmp/cmake-venv && "
            "/tmp/cmake-venv/bin/pip install cmake==%s"
            % VCPKG_CMAKE_VERSION
        )
    return exe.parent


def ensure_vcpkg(args):
    step("准备 vcpkg（固定提交 %s）" % args.vcpkg_commit[:10])
    root = args.vcpkg_root
    if not (root / ".git").is_dir():
        if root.exists():
            shutil.rmtree(str(root))
        run(["git", "clone", "https://github.com/microsoft/vcpkg", str(root)])
    else:
        run(["git", "-C", str(root), "fetch", "origin"], check=False)

    current = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    if current != args.vcpkg_commit:
        run(["git", "-C", str(root), "checkout", "-f", args.vcpkg_commit])
    else:
        log("vcpkg 已处于目标提交")

    if not (root / "vcpkg").is_file():
        run(["sh", "bootstrap-vcpkg.sh", "-disableMetrics"], cwd=root)
    return root


def install_vcpkg_deps(args, source_dir, vcpkg_root):
    stamp = vcpkg_root / "installed" / ".rustdesk-ready"
    if stamp.is_file() and stamp.read_text().strip() == args.vcpkg_commit:
        log("vcpkg 依赖已就绪，跳过")
        return
    step("用 vcpkg 编译第三方依赖（ffmpeg/opus/aom 等，耗时较长）")
    cmake_bin = ensure_vcpkg_cmake(args)
    env = build_env(
        args, vcpkg_root=vcpkg_root,
        extra_paths=[cmake_bin] if cmake_bin else None,
    )
    env["VCPKG_FORCE_SYSTEM_BINARIES"] = "1"
    run([
        str(vcpkg_root / "vcpkg"), "install",
        "--triplet", "x64-linux",
        "--x-install-root=%s" % (vcpkg_root / "installed"),
    ], cwd=source_dir, env=env)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(args.vcpkg_commit)
    # 清理 vcpkg 构建中间产物，释放磁盘
    run(["git", "-C", str(vcpkg_root), "clean", "-fdx", "buildtrees", "packages", "downloads"], check=False)


def build_env(args, flutter_sdk=None, vcpkg_root=None, extra_paths=None):
    env = os.environ.copy()
    paths = []
    if flutter_sdk:
        paths.append(str(Path(flutter_sdk) / "bin"))
    paths.append(str(Path.home() / ".cargo" / "bin"))
    paths.append(str(args.cache_dir / "cargo-tools" / "bin"))
    if extra_paths:
        paths.extend(str(p) for p in extra_paths)
    env["PATH"] = os.pathsep.join(paths + [env.get("PATH", "")])
    env["RUSTUP_TOOLCHAIN"] = args.rust_version
    env["CARGO_INCREMENTAL"] = "0"
    env["FLUTTER_SUPPRESS_ANALYTICS"] = "true"
    if vcpkg_root:
        env["VCPKG_ROOT"] = str(vcpkg_root)
    return env


# ---------------------------------------------------------------------------
# 源码
# ---------------------------------------------------------------------------
def sync_source(args):
    step("获取源码 rustdesk@%s" % args.version)
    work = args.work_dir
    repo = args.repo
    if args.clean and work.exists():
        log("清理旧源码目录：%s" % work)
        shutil.rmtree(str(work))

    if not (work / ".git").is_dir():
        if work.exists():
            shutil.rmtree(str(work))
        run(["git", "clone", "--depth", "1", "--branch", args.version, repo, str(work)])
    else:
        run(["git", "-C", str(work), "fetch", "--depth", "1", "origin", "tag", args.version], check=False)
        run(["git", "-C", str(work), "fetch", "--tags", "--force", "origin"], check=False)
        run(["git", "-C", str(work), "checkout", "-f", args.version])
        run(["git", "-C", str(work), "reset", "--hard", args.version])

    run(["git", "-C", str(work), "submodule", "sync", "--recursive"], check=False)
    if run(["git", "-C", str(work), "submodule", "update", "--init", "--recursive", "--depth", "1"],
           check=False) != 0:
        log("浅克隆子模块失败，改为完整拉取子模块")
        run(["git", "-C", str(work), "submodule", "update", "--init", "--recursive"])

    if not (work / "libs" / "hbb_common" / "src" / "config.rs").is_file():
        raise BuildError(
            "子模块 hbb_common 未就绪。请在源码目录执行："
            "git submodule update --init --recursive"
        )
    log("源码就绪：%s" % work)
    return work


def resolve_source(args):
    """优先使用 --source-dir（已检出/已定制源码），否则拉取官方源码。"""
    if args.source_dir:
        source_dir = Path(args.source_dir).expanduser().resolve()
        if not (source_dir / "Cargo.toml").is_file():
            raise BuildError("--source-dir 不是有效的 RustDesk 源码目录：%s" % source_dir)
        if not (source_dir / "libs" / "hbb_common" / "src" / "config.rs").is_file():
            raise BuildError(
                "源码目录缺少 libs/hbb_common/src/config.rs，请确认子模块已展开：%s"
                % source_dir
            )
        log("使用已有源码目录：%s" % source_dir)
        return source_dir
    return sync_source(args)


def resolve_pins(args, source_dir):
    """vcpkg 提交随官方版本变化（1.4.9 与 1.5.3 不同），从源码 workflow 自动读取。"""
    commit = args.vcpkg_commit
    workflow = source_dir / ".github" / "workflows" / "flutter-build.yml"
    if not commit and workflow.is_file():
        text = workflow.read_text(encoding="utf-8", errors="replace")
        match = re.search(r'^\s*VCPKG_COMMIT_ID:\s*"([0-9a-fA-F]{40})"', text, re.MULTILINE)
        if match:
            commit = match.group(1)
            log("从源码 workflow 读取 vcpkg 提交：%s" % commit)
    if not commit:
        commit = DEFAULT_VCPKG_COMMIT
        log("未读取到 vcpkg 提交，使用内置默认值：%s" % commit)
    args.vcpkg_commit = commit


# ---------------------------------------------------------------------------
# 补丁 / 桥接代码 / 编译
# ---------------------------------------------------------------------------
def apply_patch_step(args, source_dir):
    step("应用定制补丁")
    print(
        "  深度隐藏参数：hide_cm=%s hide_stop_service=%s hide_tray=%s "
        "hide_service_start=%s hide_unlock_security=%s hide_unlock_network=%s"
        % (
            not args.no_hide_cm,
            args.hide_stop_service,
            args.hide_tray,
            args.hide_service_start,
            args.hide_unlock_security,
            args.hide_unlock_network,
        )
    )
    cfg = argparse.Namespace(
        id_server=args.id_server,
        relay_server=args.relay_server,
        api_server=args.api_server,
        public_key=args.public_key,
        preset_password=args.preset_password,
        product_name=args.product_name,
        window_title=args.window_title,
        display_version=args.display_version,
        lock_password=args.lock_password,
        access_mode=args.access_mode,
        approve_mode=args.approve_mode,
        verification_method=args.verification_method,
        hide_cm=not args.no_hide_cm,
        hide_stop_service=args.hide_stop_service,
        hide_service_start=args.hide_service_start,
        hide_unlock_security=args.hide_unlock_security,
        hide_unlock_network=args.hide_unlock_network,
        hide_tray=args.hide_tray,
        enable_check_update=args.enable_check_update,
        show_scam_warning=args.show_scam_warning,
    )
    try:
        results = apply_patches.apply_all(source_dir, cfg, check_only=False)
    except apply_patches.PatchError as exc:
        raise BuildError(str(exc))
    for path, name, status in results:
        try:
            shown_path = os.path.relpath(str(path), str(source_dir))
        except ValueError:
            shown_path = str(path)
        print("  [%s] %s :: %s" % (status, name, shown_path))
    placeholders = ("your-server.example.com", "YOUR_SERVER_PUBLIC_KEY_BASE64")
    if any(v in (args.id_server, args.api_server, args.public_key) for v in placeholders):
        log("警告：仍在使用占位服务器/公钥，产物可编译但无法连接真实服务器。")
    return cfg


def bridge_ready(source_dir):
    # 必需产物：Rust 侧桥接代码 + Dart 侧桥接文件。
    # generated_bridge.freezed.dart 由 codegen 的版本决定是否生成，不强制要求。
    required = [
        source_dir / "src" / "bridge_generated.rs",
        source_dir / "src" / "bridge_generated.io.rs",
        source_dir / "flutter" / "lib" / "generated_bridge.dart",
    ]
    return all(p.is_file() for p in required)


def generate_bridge(args, source_dir, bridge_flutter_sdk, tools_bin, force=False):
    step("生成 flutter_rust_bridge 桥接代码")
    if bridge_ready(source_dir) and not force:
        log("桥接代码已存在，跳过（--force-bridge 可强制重建）")
        return

    pubspec = source_dir / "flutter" / "pubspec.yaml"
    pubspec_lock = source_dir / "flutter" / "pubspec.lock"
    backup = pubspec.read_bytes()
    lock_backup = pubspec_lock.read_bytes() if pubspec_lock.is_file() else None
    try:
        text = pubspec.read_bytes().decode("utf-8")
        pubspec.write_bytes(text.replace("extended_text: 14.0.0", "extended_text: 13.0.0").encode("utf-8"))

        env = build_env(args, flutter_sdk=bridge_flutter_sdk, extra_paths=[tools_bin])
        flutter = Path(bridge_flutter_sdk) / "bin" / "flutter"
        run([str(flutter), "pub", "get"], cwd=source_dir / "flutter", env=env)
        run([
            str(Path(tools_bin) / "flutter_rust_bridge_codegen"),
            "--rust-input", "./src/flutter_ffi.rs",
            "--dart-output", "./flutter/lib/generated_bridge.dart",
            "--c-output", "./flutter/macos/Runner/bridge_generated.h",
        ], cwd=source_dir, env=env)
        hdr = source_dir / "flutter" / "macos" / "Runner" / "bridge_generated.h"
        if hdr.is_file():
            shutil.copy2(str(hdr), str(source_dir / "flutter" / "ios" / "Runner" / "bridge_generated.h"))
    finally:
        pubspec.write_bytes(backup)
        if lock_backup is not None:
            pubspec_lock.write_bytes(lock_backup)

    if not bridge_ready(source_dir):
        raise BuildError("桥接代码生成后仍缺少输出文件，请检查 flutter_rust_bridge_codegen 日志。")
    log("桥接代码生成完成")


def patch_crate_type(source_dir):
    """与官方 Linux CI 一致：只构建 cdylib，减少编译产物。"""
    cargo_toml = source_dir / "Cargo.toml"
    text = cargo_toml.read_bytes().decode("utf-8")
    new = text.replace('["cdylib", "staticlib", "rlib"]', '["cdylib"]')
    if new != text:
        cargo_toml.write_bytes(new.encode("utf-8"))
        log("Cargo.toml：crate-type 已收敛为 cdylib")


def build_cargo(args, source_dir, vcpkg_root):
    step("编译 Rust 核心（cargo build --release，features=%s）" % BUILD_FEATURES)
    env = build_env(args, vcpkg_root=vcpkg_root)
    cmd = [
        _cargo_bin("cargo"), "build", "--locked", "--lib", "--release",
        "--features", BUILD_FEATURES, "--jobs", str(args.jobs),
    ]
    run(cmd, cwd=source_dir, env=env)
    lib = source_dir / "target" / "release" / "liblibrustdesk.so"
    if not lib.is_file():
        raise BuildError("未生成 %s" % lib)
    log("Rust 核心产物：%s (%.1f MB)" % (lib, lib.stat().st_size / 1024.0 / 1024.0))


def source_build_py_supports(source_dir, flag):
    """源码树里的官方 build.py 是否支持某个参数（各版本参数有增删）。"""
    build_py = source_dir / "build.py"
    if not build_py.is_file():
        return False
    text = build_py.read_bytes().decode("utf-8", "replace")
    return ("'%s'" % flag) in text or ('"%s"' % flag) in text


def build_deb(args, source_dir, flutter_sdk, vcpkg_root):
    step("编译 Flutter UI 并打包 .deb")
    env = build_env(args, flutter_sdk=flutter_sdk, vcpkg_root=vcpkg_root)
    env["DEB_ARCH"] = "amd64"
    flutter = Path(flutter_sdk) / "bin" / "flutter"
    run([str(flutter), "pub", "get"], cwd=source_dir / "flutter", env=env)

    package_cmd = [sys.executable, "build.py", "--flutter", "--skip-cargo"]
    # 新版官方 build.py 在 Linux Flutter 打包时默认启用 drm,drm-wake，并会校验暂存的二进制
    # 确实带 drm 特性；--skip-cargo 打包的却是本工具链按 BUILD_FEATURES 预编译的产物。
    # 产物不含 drm 时必须显式传 --no-drm，让打包步骤按真实产物处理（校验保留，不做删除）。
    if "drm" not in BUILD_FEATURES.split(",") and source_build_py_supports(source_dir, "--no-drm"):
        package_cmd.append("--no-drm")
        log("预编译产物不含 drm 特性，打包时传递 --no-drm")
    run(package_cmd, cwd=source_dir, env=env)

    debs = sorted(source_dir.glob("rustdesk-*.deb"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not debs:
        raise BuildError("未找到打包产物 rustdesk-*.deb")
    return debs[0]


def collect(args, deb):
    step("汇总产物")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    dest = args.out_dir / deb.name
    shutil.copy2(str(deb), str(dest))
    digest = hashlib_sha256(dest)
    size_mb = dest.stat().st_size / 1024.0 / 1024.0
    log("产物：%s (%.1f MB)" % (dest, size_mb))
    log("SHA256：%s" % digest)
    return dest


def hashlib_sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(str(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def make_parser():
    p = argparse.ArgumentParser(
        description="RustDesk Ubuntu 本地构建工具链（修改 + 编译 + 打包 .deb）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--version",
        default=DEFAULT_VERSION,
        help="RustDesk 官方源码 tag；官方尚未发布 1.5.6 时请显式传 --version 1.5.5",
    )
    p.add_argument("--repo", default="https://github.com/rustdesk/rustdesk", help="官方源码仓库")
    p.add_argument("--work-dir", help="源码工作目录（默认 <项目>/build/rustdesk-<version>）")
    p.add_argument(
        "--source-dir",
        help="直接使用已有源码目录（如 GitHub Actions 检出的仓库），跳过 git 拉取",
    )
    p.add_argument("--out-dir", help="产物输出目录（默认 <项目>/dist）")
    p.add_argument("--cache-dir", help="工具链缓存目录（默认 ~/.cache/rustdesk-ubuntu-build）")

    p.add_argument("--id-server", default="your-server.example.com:21116", help="hbbs/ID 服务器")
    p.add_argument("--relay-server", default="your-server.example.com:21117", help="hbbr 中继服务器")
    p.add_argument("--api-server", default="http://your-server.example.com:21114", help="API 服务器")
    p.add_argument("--public-key", default="YOUR_SERVER_PUBLIC_KEY_BASE64", help="服务器公钥（Base64）")
    p.add_argument("--preset-password", default="YourPasswordHere", help="内置固定永久密码")
    p.add_argument("--product-name", default="", help="产品名称（空=保持 RustDesk 不变）")
    p.add_argument("--logo", default="", help="品牌 LOGO 路径（PNG/JPG/ICO），同步生成界面左上角图标")
    p.add_argument("--flutter", action="store_true", help="兼容参数：构建 Flutter 桌面端（默认行为）")
    p.add_argument("--window-title", default="", help="窗口标题（空=跟随产品名）")
    p.add_argument("--display-version", default="", help="关于页展示的版本号（空=使用源码版本）")
    p.add_argument("--lock-password", action="store_true", help="锁定永久密码（UI 不可修改）")
    p.add_argument("--access-mode", default="full", choices=["full", "input", "view"])
    p.add_argument("--approve-mode", default="password", choices=["password", "click", "both"])
    p.add_argument(
        "--verification-method", default="use-both",
        choices=["use-permanent-password", "use-temporary-password", "use-both"],
    )
    p.add_argument("--no-hide-cm", action="store_true", help="不隐藏连接管理窗口")
    p.add_argument("--hide-stop-service", action="store_true", help="深度隐藏：隐藏停止服务按钮")
    p.add_argument("--hide-service-start", action="store_true", help="深度隐藏：隐藏服务启动按钮")
    p.add_argument("--hide-unlock-security", action="store_true", help="深度隐藏：隐藏解锁安全设置按钮")
    p.add_argument("--hide-unlock-network", action="store_true", help="深度隐藏：隐藏解锁网络设置按钮")
    p.add_argument("--hide-tray", action="store_true", help="深度隐藏：隐藏系统托盘图标")
    p.add_argument("--enable-check-update", action="store_true", help="保留更新检查")
    p.add_argument("--show-scam-warning", action="store_true", help="显示移动端防诈提示")

    p.add_argument("--rust-version", default=DEFAULT_RUST_VERSION)
    p.add_argument("--flutter-version", default=DEFAULT_FLUTTER_VERSION)
    p.add_argument("--bridge-flutter-version", default=DEFAULT_BRIDGE_FLUTTER_VERSION)
    p.add_argument("--vcpkg-commit", default=None, help="vcpkg 提交（默认从源码 workflow 自动读取）")
    p.add_argument("--vcpkg-root", help="已有 vcpkg 目录（默认缓存目录下自动准备）")
    p.add_argument("--jobs", type=int, default=os.cpu_count() or 4, help="cargo 并行任务数")
    p.add_argument("--min-free-gb", type=int, default=30, help="构建前要求的最小可用磁盘（GB）")

    p.add_argument("--check", action="store_true", help="仅做环境/锚点自检，不构建")
    p.add_argument(
        "--sync-only", action="store_true",
        help="仅拉取/更新源码后退出（不编译，可在 Windows 上执行）",
    )
    p.add_argument("--skip-deps", action="store_true", help="跳过 apt 依赖安装")
    p.add_argument("--skip-toolchain", action="store_true", help="跳过 Rust/Flutter/vcpkg 准备")
    p.add_argument("--skip-patches", action="store_true", help="跳过源码补丁")
    p.add_argument("--skip-bridge", action="store_true", help="跳过桥接代码生成")
    p.add_argument("--skip-cargo", action="store_true", help="复用已有 Rust 产物，只做 Flutter + 打包")
    p.add_argument("--force-bridge", action="store_true", help="强制重新生成桥接代码")
    p.add_argument("--clean", action="store_true", help="构建前删除源码工作目录（含 target）")
    return p


def fill_defaults(args):
    args.work_dir = Path(args.work_dir) if args.work_dir else ROOT / "build" / ("rustdesk-%s" % args.version)
    args.out_dir = Path(args.out_dir) if args.out_dir else ROOT / "dist"
    args.cache_dir = Path(args.cache_dir) if args.cache_dir else Path.home() / ".cache" / "rustdesk-ubuntu-build"
    args.vcpkg_root = Path(args.vcpkg_root) if args.vcpkg_root else args.cache_dir / "vcpkg"
    return args


def check_mode(args):
    step("环境自检")
    issues, warnings = preflight(args, check_only=True)
    for w in warnings:
        print("  [警告] %s" % w)

    if platform.system() == "Linux":
        log("Rust toolchain：%s" % (args.rust_version if _cargo_bin("rustup") else "未安装（构建时自动安装）"))
        log("Flutter build SDK：%s" % (args.cache_dir / ("flutter-" + args.flutter_version)))
        log("vcpkg：%s" % args.vcpkg_root)
        if (args.work_dir / "libs" / "hbb_common" / "src" / "config.rs").is_file():
            try:
                cfg = argparse.Namespace(
                    id_server=args.id_server, relay_server=args.relay_server,
                    api_server=args.api_server, public_key=args.public_key,
                    preset_password=args.preset_password, lock_password=args.lock_password,
                    product_name=args.product_name, window_title=args.window_title,
                    display_version=args.display_version,
                    access_mode=args.access_mode, approve_mode=args.approve_mode,
                    verification_method=args.verification_method,
                    hide_cm=not args.no_hide_cm,
                    hide_stop_service=args.hide_stop_service,
                    hide_service_start=args.hide_service_start,
                    hide_unlock_security=args.hide_unlock_security,
                    hide_unlock_network=args.hide_unlock_network,
                    hide_tray=args.hide_tray,
                    enable_check_update=args.enable_check_update,
                    show_scam_warning=args.show_scam_warning,
                )
                results = apply_patches.apply_all(args.work_dir, cfg, check_only=True)
                print("  补丁锚点预检：")
                for path, name, status in results:
                    print("    [%s] %s" % (status, name))
            except apply_patches.PatchError as exc:
                issues.append(str(exc))
        else:
            log("源码尚未拉取，跳过补丁锚点预检")

    if issues:
        print("\n自检未通过：")
        for item in issues:
            print("  - %s" % item)
        return 1
    print("\n自检通过，可以开始构建。")
    return 0


def main():
    args = fill_defaults(make_parser().parse_args())
    if args.check:
        return check_mode(args)

    if args.sync_only:
        # 仅同步源码：git clone/更新不依赖 Linux，可在任意宿主执行
        source_dir = sync_source(args)
        resolve_pins(args, source_dir)
        step("源码同步完成")
        print("  源码目录：%s" % source_dir)
        return 0

    issues, warnings = preflight(args)
    if issues:
        print("\n构建前置条件不满足：", file=sys.stderr)
        for item in issues:
            print("  - %s" % item, file=sys.stderr)
        print(
            "\n说明：本工具链需在 Ubuntu 上运行。Windows 下可启用 WSL2 安装 Ubuntu 22.04，"
            "或使用原生 Ubuntu 机器/虚拟机后再执行。",
            file=sys.stderr,
        )
        return 1
    for w in warnings:
        log("警告：%s" % w)

    if not args.skip_deps:
        install_deps(args)
    else:
        log("跳过系统依赖安装")

    source_dir = resolve_source(args)
    resolve_pins(args, source_dir)

    if not args.skip_toolchain:
        ensure_rust(args)
        diff = source_dir / ".github" / "patches" / "flutter_3.24.4_dropdown_menu_enableFilter.diff"
        flutter_sdk = ensure_flutter(args, args.flutter_version, "flutter-" + args.flutter_version, diff)
        bridge_sdk = ensure_flutter(args, args.bridge_flutter_version, "flutter-" + args.bridge_flutter_version)
        tools_bin = ensure_cargo_tools(args)
        vcpkg_root = ensure_vcpkg(args)
    else:
        log("跳过工具链准备")
        flutter_sdk = args.cache_dir / ("flutter-" + args.flutter_version)
        bridge_sdk = args.cache_dir / ("flutter-" + args.bridge_flutter_version)
        tools_bin = args.cache_dir / "cargo-tools" / "bin"
        vcpkg_root = args.vcpkg_root
        for label, path in (("Flutter build SDK", flutter_sdk / "bin" / "flutter"),
                            ("vcpkg", vcpkg_root / "vcpkg")):
            if not Path(path).is_file():
                raise BuildError("--skip-toolchain 但缺少 %s：%s" % (label, path))

    if not args.skip_patches:
        apply_patch_step(args, source_dir)

    logo_arg = getattr(args, "logo", "") or ""
    if logo_arg:
        step("生成品牌图标")
        logo_path = Path(logo_arg).expanduser()
        if not logo_path.is_file():
            raise BuildError("--logo 文件不存在：%s" % logo_path)
        try:
            logo_result = apply_patches.apply_logo(
                source_dir,
                logo_path.read_bytes(),
                logo_path.name,
                sciter=False,
            )
        except apply_patches.PatchError as exc:
            raise BuildError("LOGO 图标生成失败：%s" % exc)
        log(
            "LOGO：%s %dx%d，已生成 %d 个平台图标"
            % (
                logo_result.get("format") or "未知格式",
                logo_result.get("width") or 0,
                logo_result.get("height") or 0,
                len(logo_result.get("files") or []),
            )
        )
        evidence, errors = apply_patches.verify_logo_assets(source_dir)
        for line in evidence:
            print("  " + line)
        if errors:
            raise BuildError("LOGO 资源验证失败：%s" % "；".join(errors))
    else:
        log("未指定 --logo：跳过品牌图标生成，界面左上角仍为上游图标。")

    install_vcpkg_deps(args, source_dir, vcpkg_root)

    if not args.skip_bridge:
        generate_bridge(args, source_dir, bridge_sdk, tools_bin, force=args.force_bridge)

    if not args.skip_cargo:
        patch_crate_type(source_dir)
        build_cargo(args, source_dir, vcpkg_root)
    else:
        log("跳过 cargo 编译（复用 target/release/liblibrustdesk.so）")

    deb = build_deb(args, source_dir, flutter_sdk, vcpkg_root)
    dest = collect(args, deb)
    step("构建完成")
    print("  Ubuntu 安装包：%s" % dest)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BuildError as exc:
        print("\n构建失败：%s" % exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        sys.exit(130)
