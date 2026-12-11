#!/usr/bin/env bash
# 在 centos:7 (glibc 2.17) 容器内构建 RustDesk Sciter 版并产出 rpm。
#
# 由 custom-sciter-build.yml 的 linux_centos7 任务通过 docker 挂载 /workspace 调用。
# 关键取舍：
#   - CentOS 7 已 EOL，yum 源改走 vault.centos.org；devtoolset-11 提供可用的 GCC。
#   - CMake 4.3.0 与 libclang 14 使用 PyPI 的 manylinux 轮子（已验证仅依赖 glibc 2.17/2.12）。
#   - vcpkg 使用官方预编译的 vcpkg-glibc（固定提交自带 SHA512，已验证最高依赖 GLIBC_2.17）。
#   - Rust 1.75 官方静态工具链本身以 glibc 2.17 为最低版本。
#   - 上游 libsciter-gtk.so 需要 GLIBC_2.18 的 __cxa_thread_atexit_impl，CentOS 7 没有；
#     打包时把该 Verneed 改写成 GLIBC_2.17（同长度字符串 + 同步 hash），并放入只导出
#     该符号的兼容 shim；主程序静态链接 libstdc++/libgcc，避免依赖 devtoolset 的 GLIBCXX。
set -euo pipefail

BASE_VERSION="${BASE_VERSION:?BASE_VERSION 不能为空}"
RUST_VERSION="${RUST_VERSION:-1.75}"
# 环境里通常是 "1.75"，而官方 dist 目录/压缩包使用 "1.75.0"
if [[ "$RUST_VERSION" =~ ^[0-9]+\.[0-9]+$ ]]; then
  RUST_DIST_VERSION="${RUST_VERSION}.0"
else
  RUST_DIST_VERSION="$RUST_VERSION"
fi
VCPKG_COMMIT_ID="${VCPKG_COMMIT_ID:?VCPKG_COMMIT_ID 不能为空}"
PRODUCT_NAME="${PRODUCT_NAME:-RustDesk}"
WORKSPACE="${WORKSPACE:-/workspace}"

CMAKE_DIR=/opt/cmake-4.3.0
LIBCLANG_DIR=/opt/libclang-14
PATCHELF_DIR=/opt/patchelf
VCPKG_ROOT=/opt/artifacts/vcpkg

# PyPI manylinux 轮子（固定版本，带 SHA256 校验）
CMAKE_WHL_URL="https://files.pythonhosted.org/packages/59/4f/35cf245e8366651ff89db11cbefc6cae7845dfa361c2798fcdad102a33ac/cmake-4.3.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
CMAKE_WHL_SHA256="7259210f2465e602273e7e0bc45683a5b953c1dd46afb17534a63a7add9c3960"
LIBCLANG_WHL_URL="https://files.pythonhosted.org/packages/45/ff/2a6a2a536fc9a2893a6abfb8bbe317200db0475a0c474eccc9d47fa09d48/libclang-14.0.6-py2.py3-none-manylinux2010_x86_64.whl"
LIBCLANG_WHL_SHA256="206d2789e4450a37d054e63b70451a6fc1873466397443fa13de2b3d4adb2796"
PATCHELF_WHL_URL="https://files.pythonhosted.org/packages/b3/d8/b261671a4064a145ae8129c5585ac79d121d852055043d03b66ee0aa4653/patchelf-0.19.3.0-py3-none-manylinux1_x86_64.manylinux_2_5_x86_64.musllinux_1_1_x86_64.whl"
PATCHELF_WHL_SHA256="1668a30fcc414debbb1604cd0a361b2f28a33a0ff6e74a74bc71766ee746e21f"

log() { printf '\n[centos7] %s\n' "$*"; }

log "准备 CentOS 7 vault 源（原 mirrorlist 已下线）"
mkdir -p /etc/yum.repos.d
rm -f /etc/yum.repos.d/CentOS-Base.repo \
      /etc/yum.repos.d/CentOS-SCLo-scl.repo \
      /etc/yum.repos.d/CentOS-SCLo-scl-rh.repo || true
cat > /etc/yum.repos.d/CentOS-Base.repo <<'EOF'
[base]
name=CentOS-7 - Base
baseurl=https://vault.centos.org/7.9.2009/os/x86_64/
gpgcheck=0
sslverify=0
enabled=1
[updates]
name=CentOS-7 - Updates
baseurl=https://vault.centos.org/7.9.2009/updates/x86_64/
gpgcheck=0
sslverify=0
enabled=1
[extras]
name=CentOS-7 - Extras
baseurl=https://vault.centos.org/7.9.2009/extras/x86_64/
gpgcheck=0
sslverify=0
enabled=1
EOF
cat > /etc/yum.repos.d/CentOS-SCLo.repo <<'EOF'
[centos-sclo-rh]
name=CentOS-7 - SCLo rh
baseurl=https://vault.centos.org/7.9.2009/sclo/x86_64/rh/
gpgcheck=0
sslverify=0
enabled=1
[centos-sclo-sclo]
name=CentOS-7 - SCLo sclo
baseurl=https://vault.centos.org/7.9.2009/sclo/x86_64/sclo/
gpgcheck=0
sslverify=0
enabled=1
EOF

# 先升级 ca-certificates，否则镜像内旧 CA 可能不信任 PyPI/Let's Encrypt
yum -y update ca-certificates

log "安装编译依赖与 devtoolset-11"
yum -y install \
  autoconf automake bzip2-devel cairo-devel ca-certificates curl dbus-devel \
  devtoolset-11-gcc devtoolset-11-gcc-c++ devtoolset-11-libstdc++-devel \
  gdk-pixbuf2-devel git glib2-devel gstreamer1-devel \
  gstreamer1-plugins-base-devel gtk3-devel libX11-devel libXext-devel \
  libXfixes-devel libXinerama-devel libXrandr-devel libdrm-devel libuuid-devel \
  libva-devel libvdpau-devel libxcb-devel make patch perl pkgconfig \
  pulseaudio-libs-devel rpm-build tar unzip wget which xz xz-devel zip zlib-devel \
  alsa-lib-devel atk-devel python3 \
  perl-core perl-Data-Dumper perl-Digest-SHA perl-IPC-Cmd
# 部分 SCL 包依赖 devtoolset-11-runtime，yum 会自动解析

log "安装 CMake 4.3.0（PyPI manylinux2014 轮子，仅依赖 glibc 2.17）"
mkdir -p "$CMAKE_DIR"
curl -fsSL --retry 3 -o /tmp/cmake.whl "$CMAKE_WHL_URL"
echo "$CMAKE_WHL_SHA256  /tmp/cmake.whl" | sha256sum -c -
python3 -m zipfile -e /tmp/cmake.whl "$CMAKE_DIR"
export PATH="$CMAKE_DIR/cmake/data/bin:$PATH"
cmake --version

log "安装 libclang 14（供 bindgen 0.59/0.72 使用，manylinux2010 轮子）"
mkdir -p "$LIBCLANG_DIR"
curl -fsSL --retry 3 -o /tmp/libclang.whl "$LIBCLANG_WHL_URL"
echo "$LIBCLANG_WHL_SHA256  /tmp/libclang.whl" | sha256sum -c -
rm -rf /tmp/libclang-unpack
mkdir -p /tmp/libclang-unpack
python3 -m zipfile -e /tmp/libclang.whl /tmp/libclang-unpack
cp /tmp/libclang-unpack/libclang-14.0.6.data/platlib/clang/native/libclang.so "$LIBCLANG_DIR/"
export LIBCLANG_PATH="$LIBCLANG_DIR"

log "安装 patchelf 0.19（静态二进制，用于给 libsciter 加兼容层依赖）"
mkdir -p "$PATCHELF_DIR"
curl -fsSL --retry 3 -o /tmp/patchelf.whl "$PATCHELF_WHL_URL"
echo "$PATCHELF_WHL_SHA256  /tmp/patchelf.whl" | sha256sum -c -
rm -rf /tmp/patchelf-unpack
mkdir -p /tmp/patchelf-unpack
python3 -m zipfile -e /tmp/patchelf.whl /tmp/patchelf-unpack
cp /tmp/patchelf-unpack/patchelf-0.19.3.0.data/scripts/patchelf "$PATCHELF_DIR/"
chmod +x "$PATCHELF_DIR/patchelf"
export PATH="$PATCHELF_DIR:$PATH"
patchelf --version

log "安装 Rust ${RUST_DIST_VERSION} 官方静态工具链（最低 glibc 2.17）"
cd /tmp
curl -fsSL --retry 3 -o "rust-${RUST_DIST_VERSION}.tar.gz" \
  "https://static.rust-lang.org/dist/rust-${RUST_DIST_VERSION}-x86_64-unknown-linux-gnu.tar.gz"
tar -xzf "rust-${RUST_DIST_VERSION}.tar.gz"
(
  cd "rust-${RUST_DIST_VERSION}-x86_64-unknown-linux-gnu"
  ./install.sh
)
rm -rf "rust-${RUST_DIST_VERSION}.tar.gz" "rust-${RUST_DIST_VERSION}-x86_64-unknown-linux-gnu"
export PATH="/usr/local/bin:$PATH"
rustc --version
cargo --version

log "启用 devtoolset-11（GCC 11，仅用于构建期）"
# scl enable 的脚本在 set -u 下可能引用未定义变量，这里临时关闭
set +u
# shellcheck disable=SC1091
source /opt/rh/devtoolset-11/enable
set -u
export CC=/opt/rh/devtoolset-11/root/usr/bin/gcc
export CXX=/opt/rh/devtoolset-11/root/usr/bin/g++
gcc --version | head -n 1
g++ --version | head -n 1

log "构建 NASM 3.01（CentOS 7 自带 2.10 过旧，aom/ffmpeg 汇编需要）"
curl -fsSL --retry 3 -o /tmp/nasm.tar.xz \
  "https://www.nasm.us/pub/nasm/releasebuilds/3.01/nasm-3.01.tar.xz"
echo "b7324cbe86e767b65f26f467ed8b12ad80e124e3ccb89076855c98e43a9eddd4  /tmp/nasm.tar.xz" | sha256sum -c -
rm -rf /tmp/nasm-3.01
tar -xJf /tmp/nasm.tar.xz -C /tmp
(
  cd /tmp/nasm-3.01
  ./configure --prefix=/usr/local
  make -j2
  make install
)
nasm -v

log "构建 Ninja 1.13.2（静态 libstdc++，避免 vcpkg 下载的 ninja 依赖新 GLIBCXX）"
curl -fsSL --retry 3 -o /tmp/ninja.tar.gz \
  "https://github.com/ninja-build/ninja/archive/refs/tags/v1.13.2.tar.gz"
echo "974d6b2f4eeefa25625d34da3cb36bdcebe7fbce40f4c16ac0835fd1c0cbae17  /tmp/ninja.tar.gz" | sha256sum -c -
rm -rf /tmp/ninja-1.13.2 /tmp/ninja-build
tar -xzf /tmp/ninja.tar.gz -C /tmp
cmake -S /tmp/ninja-1.13.2 -B /tmp/ninja-build \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CXX_FLAGS="-static-libstdc++ -static-libgcc"
cmake --build /tmp/ninja-build -j 2
cp /tmp/ninja-build/ninja /usr/local/bin/ninja
ninja --version

log "拉取 vcpkg 固定提交并下载 vcpkg-glibc（绕开旧 curl/git 的兼容问题）"
rm -rf "$VCPKG_ROOT"
mkdir -p "$VCPKG_ROOT" /opt/artifacts
# 直接取 codeload 源码包，避免 CentOS 7 自带 git 1.8.3 与 GitHub 的兼容性风险
curl -fsSL --retry 3 -o /tmp/vcpkg.tar.gz \
  "https://codeload.github.com/microsoft/vcpkg/tar.gz/${VCPKG_COMMIT_ID}"
tar -xzf /tmp/vcpkg.tar.gz -C "$VCPKG_ROOT" --strip-components=1
rm -f /tmp/vcpkg.tar.gz
# shellcheck disable=SC1091
. "$VCPKG_ROOT/scripts/vcpkg-tool-metadata.txt"
vcpkg_url="https://github.com/microsoft/vcpkg-tool/releases/download/${VCPKG_TOOL_RELEASE_TAG}/vcpkg-glibc"
curl -fsSL --retry 3 -o "$VCPKG_ROOT/vcpkg.part" "$vcpkg_url"
echo "${VCPKG_GLIBC_SHA}  $VCPKG_ROOT/vcpkg.part" | sha512sum -c -
chmod +x "$VCPKG_ROOT/vcpkg.part"
mv "$VCPKG_ROOT/vcpkg.part" "$VCPKG_ROOT/vcpkg"
"$VCPKG_ROOT/vcpkg" version
export VCPKG_ROOT
export VCPKG_DEFAULT_HOST_TRIPLET=x64-linux
export VCPKG_MAX_CONCURRENCY=2

log "安装 vcpkg 依赖（ffmpeg/aom/libvpx/libyuv/opus/mfx-dispatch）"
cd "$WORKSPACE"
export USE_AOM_391=1
if ! "$VCPKG_ROOT/vcpkg" install --triplet x64-linux \
    --x-install-root="$VCPKG_ROOT/installed"; then
  find "$VCPKG_ROOT" -name '*.log' -exec sh -c 'echo "== $1 =="; tail -n 200 "$1"' _ {} \;
  exit 1
fi

log "编译 RustDesk Sciter 版（静态链接 libstdc++/libgcc）"
export VCPKG_ROOT
export RUSTFLAGS="${RUSTFLAGS:-} -C link-arg=-static-libstdc++ -C link-arg=-static-libgcc"
mkdir -p ~/.cargo
printf '[source.crates-io]\nregistry = "sparse+https://index.crates.io/"\n' > ~/.cargo/config
python3 ./res/inline-sciter.py
cargo build --locked --features inline,hwcodec,unix-file-copy-paste --release --bins --jobs 2

mkdir -p Release
cp ./target/release/rustdesk ./Release/rustdesk
# 固定到已验证的 sciter-sdk 提交（4.4.8.23），避免 master 变动导致 ELF 补丁锚点失效
curl -fsSL --retry 3 -o ./Release/libsciter-gtk.so \
  https://raw.githubusercontent.com/c-smile/sciter-sdk/0298f1b34e9a0ff1dffb889d82c506a5da8bfb1e/bin.lnx/x64/libsciter-gtk.so
echo "a1682fbf55e004f1862d6ace31b5220121d20906bdbf308d0a9237b451e4db86  ./Release/libsciter-gtk.so" | sha256sum -c -

log "构建 GLIBC_2.18 兼容 shim（仅补 __cxa_thread_atexit_impl）"
cat > /tmp/glibc218-compat.c <<'EOF'
#include <stddef.h>

/* CentOS 7 / glibc 2.17 的 libstdc++ 自带这个兜底实现。 */
extern int __cxa_thread_atexit(void (*dtor)(void *), void *obj, void *dso_handle);

int __cxa_thread_atexit_impl(void (*dtor)(void *), void *obj, void *dso_handle)
{
    return __cxa_thread_atexit(dtor, obj, dso_handle);
}
EOF
cat > /tmp/glibc218-compat.map <<'EOF'
GLIBC_2.17 {
  global:
    __cxa_thread_atexit_impl;
  local:
    *;
};
EOF
# 用系统 gcc 4.8.5/libstdc++ 4.8.5 编译，确保 shim 自身不引入新的 GLIBCXX 版本
/usr/bin/gcc -shared -fPIC -O2 -o ./Release/libglibc218-compat.so \
  /tmp/glibc218-compat.c \
  -Wl,--version-script=/tmp/glibc218-compat.map \
  /usr/lib64/libstdc++.so.6

log "给 libsciter-gtk.so 注入兼容层依赖并把 GLIBC_2.18 版本需求改写为 GLIBC_2.17"
# 说明：glibc 的启动检查按 vn_file 指到的 libc.so.6 校验版本节点，
# 只 LD_PRELOAD 一个 shim 不够；这里把 Verneed 里的 GLIBC_2.18 改成同长度的
# GLIBC_2.17，并同步改写 hash，再由随包 shim 提供 __cxa_thread_atexit_impl。
patchelf --add-needed libglibc218-compat.so ./Release/libsciter-gtk.so
patchelf --set-rpath '$ORIGIN' ./Release/libsciter-gtk.so
python3 - ./Release/libsciter-gtk.so <<'PY'
import struct
import sys

path = sys.argv[1]
d = bytearray(open(path, 'rb').read())

if d[:4] != b'\x7fELF' or d[4] != 2 or d[5] != 1:
    raise SystemExit('只支持 ELF64 little-endian')

e_shoff = struct.unpack_from('<Q', d, 0x28)[0]
e_shentsize = struct.unpack_from('<H', d, 0x3a)[0]
e_shnum = struct.unpack_from('<H', d, 0x3c)[0]
e_shstrndx = struct.unpack_from('<H', d, 0x3e)[0]

sections = []
for i in range(e_shnum):
    off = e_shoff + i * e_shentsize
    name, typ, flags, addr, sh_off, size, link, info, align, entsize = \
        struct.unpack_from('<IIQQQQIIQQ', d, off)
    sections.append(dict(name=name, typ=typ, off=sh_off, size=size))
shstr = sections[e_shstrndx]


def cstr(base, off):
    end = d.index(0, base + off)
    return d[base + off:end].decode('utf-8', 'replace')


by_name = {cstr(shstr['off'], s['name']): s for s in sections}
dynstr = by_name['.dynstr']
verneed = by_name['.gnu.version_r']
dynsym = by_name['.dynsym']
versym = by_name['.gnu.version']


def elf_hash(text):
    h = 0
    for b in text.encode():
        h = ((h << 4) + b) & 0xffffffff
        g = h & 0xf0000000
        if g:
            h ^= g >> 24
            h &= ~g
    return h & 0xffffffff


# 找到 __cxa_thread_atexit_impl 在 .gnu.version 中的索引
sym_ndx = None
for i in range(dynsym['size'] // 24):
    st_name, st_info, st_other, st_shndx, st_value, st_size = \
        struct.unpack_from('<IBBHQQ', d, dynsym['off'] + i * 24)
    if cstr(dynstr['off'], st_name) == '__cxa_thread_atexit_impl':
        sym_ndx = struct.unpack_from('<H', d, versym['off'] + i * 2)[0] & 0x7fff
        break
if sym_ndx is None:
    raise SystemExit('未找到 __cxa_thread_atexit_impl 符号')

patched = 0
o = verneed['off']
end = o + verneed['size']
while o < end:
    vn_version, vn_cnt, vn_file, vn_aux, vn_next = \
        struct.unpack_from('<HHIII', d, o)
    aux = o + vn_aux
    for _ in range(vn_cnt):
        h, flags, other, vna_name, vna_next = struct.unpack_from('<IHHII', d, aux)
        name = cstr(dynstr['off'], vna_name)
        if name == 'GLIBC_2.18':
            if (other & 0x7fff) != sym_ndx:
                raise SystemExit('GLIBC_2.18 版本节点未对应 __cxa_thread_atexit_impl')
            if cstr(dynstr['off'], vn_file) != 'libc.so.6':
                raise SystemExit('GLIBC_2.18 的 vn_file 不是 libc.so.6')
            new_name = b'GLIBC_2.17\x00'
            d[dynstr['off'] + vna_name:dynstr['off'] + vna_name + len(new_name)] = new_name
            struct.pack_into('<I', d, aux, elf_hash('GLIBC_2.17'))
            patched += 1
        if vna_next == 0:
            break
        aux += vna_next
    if vn_next == 0:
        break
    o += vn_next

if patched != 1:
    raise SystemExit('预期改写 1 个 GLIBC_2.18 版本需求，实际 %d 个' % patched)

open(path, 'wb').write(d)
print('已将 libsciter-gtk.so 的 GLIBC_2.18 依赖改写为 GLIBC_2.17')
PY
if readelf --version-info ./Release/libsciter-gtk.so | grep -q 'GLIBC_2.18'; then
  echo "ERROR: libsciter-gtk.so 仍存在 GLIBC_2.18 版本依赖" >&2
  exit 1
fi
if ! patchelf --print-needed ./Release/libsciter-gtk.so | grep -q '^libglibc218-compat.so$'; then
  echo "ERROR: libsciter-gtk.so 未注入 libglibc218-compat.so 依赖" >&2
  exit 1
fi

log "校验产物符号版本（RustDesk 主程序必须不超过 CentOS 7 基线）"
check_ceiling() {
  local label="$1" base="$2" highest="$3"
  if [ -z "$highest" ]; then
    return 0
  fi
  local top
  top=$(printf '%s\n%s\n' "$highest" "$base" | sort -V | tail -n 1)
  if [ "$top" != "$base" ]; then
    echo "ERROR: $label 最高版本 $highest 超过 CentOS 7 基线 $base" >&2
    return 1
  fi
}
bin=./Release/rustdesk
glibc_max=$(readelf --version-info "$bin" | grep -oE 'GLIBC_[0-9]+(\.[0-9]+)+' | sort -Vu | tail -n 1 || true)
gxx_max=$(readelf --version-info "$bin" | grep -oE 'GLIBCXX_[0-9]+(\.[0-9]+)+' | sort -Vu | tail -n 1 || true)
cxxabi_max=$(readelf --version-info "$bin" | grep -oE 'CXXABI_[0-9]+(\.[0-9]+)+' | sort -Vu | tail -n 1 || true)
gcc_max=$(readelf --version-info "$bin" | grep -oE 'GCC_[0-9]+(\.[0-9]+)+' | sort -Vu | tail -n 1 || true)
echo "rustdesk: max GLIBC=${glibc_max:-none} GLIBCXX=${gxx_max:-none} CXXABI=${cxxabi_max:-none} GCC=${gcc_max:-none}"
check_ceiling GLIBC GLIBC_2.17 "$glibc_max"
check_ceiling GLIBCXX GLIBCXX_3.4.19 "$gxx_max"
check_ceiling CXXABI CXXABI_1.3.7 "$cxxabi_max"
check_ceiling GCC GCC_4.8.0 "$gcc_max"
if env -u LD_LIBRARY_PATH ldd "$bin" | grep -q '/opt/rh'; then
  echo "ERROR: rustdesk 仍依赖 devtoolset 运行库：$(env -u LD_LIBRARY_PATH ldd "$bin" | grep '/opt/rh')" >&2
  exit 1
fi
if env -u LD_LIBRARY_PATH ldd "$bin" | grep -E 'not found'; then
  echo "ERROR: rustdesk 存在找不到的运行时库" >&2
  exit 1
fi

log "用兼容 shim 校验 libsciter-gtk.so 在 glibc 2.17 下可解析"
# 清空 devtoolset 的 LD_LIBRARY_PATH，模拟目标 CentOS 7 的运行时环境
sciter_ldd=$(env -u LD_LIBRARY_PATH ldd -r "$PWD/Release/libsciter-gtk.so" 2>&1 || true)
if ! printf '%s\n' "$sciter_ldd" | grep -q 'libglibc218-compat.so =>'; then
  echo "ERROR: libsciter-gtk.so 未通过 \$ORIGIN 找到兼容 shim" >&2
  printf '%s\n' "$sciter_ldd" >&2
  exit 1
fi
if printf '%s\n' "$sciter_ldd" | grep -E 'undefined symbol|not found'; then
  echo "ERROR: libsciter-gtk.so 仍有未解析符号" >&2
  exit 1
fi

# ldd 在 trace 模式下会跳过 GLIBC 版本检查，这里用真实 dlopen 再验证一次
cat > /tmp/sciter-load-test.c <<'EOF'
#include <dlfcn.h>
#include <stdio.h>

int main(int argc, char **argv)
{
    void *handle = dlopen(argv[1], RTLD_LAZY);
    if (!handle) {
        fprintf(stderr, "dlopen failed: %s\n", dlerror());
        return 1;
    }
    void *sym = dlsym(handle, "__cxa_thread_atexit_impl");
    if (!sym) {
        fprintf(stderr, "dlsym failed: %s\n", dlerror());
        return 1;
    }
    printf("libsciter dlopen/dlsym ok (%p)\n", sym);
    return 0;
}
EOF
/usr/bin/gcc -O2 -o /tmp/sciter-load-test /tmp/sciter-load-test.c -ldl
env -u LD_LIBRARY_PATH /tmp/sciter-load-test "$PWD/Release/libsciter-gtk.so"
echo "libsciter-gtk.so 符号检查通过"

log "生成 RPM（CentOS 7 的 rpm 4.11 不支持 Recommends，故单独写 spec）"
cat > "$WORKSPACE/rustdesk-centos7.spec" <<'SPEC'
Name: rustdesk
Version: @@VERSION@@
Release: 0.el7
Summary: RustDesk remote desktop client (Sciter build, CentOS 7)
License: GPL-3.0
URL: https://rustdesk.com
Vendor: rustdesk <info@rustdesk.com>
Requires: gtk3 libxcb libXfixes alsa-lib libva gstreamer1-plugins-base
Requires: glib2 pango cairo gdk-pixbuf2 libX11 libdrm pulseaudio-libs dbus-libs libuuid zlib libstdc++ libgcc
AutoReqProv: no

%description
RustDesk remote desktop client built inside a CentOS 7 container (glibc 2.17).
The package rewrites libsciter-gtk.so's GLIBC_2.18 version requirement to
GLIBC_2.17 and bundles a shim providing __cxa_thread_atexit_impl.

%prep
# no source

%build
# no build

%install
mkdir -p %{buildroot}/usr/bin
mkdir -p %{buildroot}/usr/share/rustdesk/files
mkdir -p %{buildroot}/usr/share/icons/hicolor/256x256/apps
mkdir -p %{buildroot}/usr/share/icons/hicolor/scalable/apps
mkdir -p %{buildroot}/usr/share/applications
install -m 755 %{_sourcedir}/Release/rustdesk %{buildroot}/usr/share/rustdesk/rustdesk
install %{_sourcedir}/Release/libsciter-gtk.so %{buildroot}/usr/share/rustdesk/libsciter-gtk.so
install %{_sourcedir}/Release/libglibc218-compat.so %{buildroot}/usr/share/rustdesk/libglibc218-compat.so
install %{_sourcedir}/res/rustdesk.service %{buildroot}/usr/share/rustdesk/files/rustdesk.service
install %{_sourcedir}/res/rustdesk.desktop %{buildroot}/usr/share/rustdesk/files/rustdesk.desktop
install %{_sourcedir}/res/rustdesk-link.desktop %{buildroot}/usr/share/rustdesk/files/rustdesk-link.desktop
install %{_sourcedir}/res/128x128@2x.png %{buildroot}/usr/share/icons/hicolor/256x256/apps/rustdesk.png
install %{_sourcedir}/res/scalable.svg %{buildroot}/usr/share/icons/hicolor/scalable/apps/rustdesk.svg
ln -s ../share/rustdesk/rustdesk %{buildroot}/usr/bin/rustdesk

%files
/usr/bin/rustdesk
/usr/share/rustdesk/rustdesk
/usr/share/rustdesk/libsciter-gtk.so
/usr/share/rustdesk/libglibc218-compat.so
/usr/share/rustdesk/files/rustdesk.service
/usr/share/rustdesk/files/rustdesk.desktop
/usr/share/rustdesk/files/rustdesk-link.desktop
/usr/share/icons/hicolor/256x256/apps/rustdesk.png
/usr/share/icons/hicolor/scalable/apps/rustdesk.svg

%pre
case "$1" in
  1) ;;
  2) systemctl stop rustdesk || true ;;
esac

%post
cp /usr/share/rustdesk/files/rustdesk.service /etc/systemd/system/rustdesk.service
cp /usr/share/rustdesk/files/rustdesk.desktop /usr/share/applications/
cp /usr/share/rustdesk/files/rustdesk-link.desktop /usr/share/applications/
systemctl daemon-reload || true
systemctl enable rustdesk || true
systemctl start rustdesk || true
update-desktop-database || true

%preun
case "$1" in
  0)
    systemctl stop rustdesk || true
    systemctl disable rustdesk || true
    rm -f /etc/systemd/system/rustdesk.service || true
  ;;
esac

%postun
case "$1" in
  0)
    rm -f /usr/share/applications/rustdesk.desktop || true
    rm -f /usr/share/applications/rustdesk-link.desktop || true
    update-desktop-database || true
  ;;
esac

%changelog
SPEC
sed -i "s/@@VERSION@@/${BASE_VERSION}/g" "$WORKSPACE/rustdesk-centos7.spec"

rm -rf "$WORKSPACE/.rpmbuild"
mkdir -p "$WORKSPACE/.rpmbuild"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
rpmbuild --define "_topdir $WORKSPACE/.rpmbuild" \
  --define "_sourcedir $WORKSPACE" \
  -bb "$WORKSPACE/rustdesk-centos7.spec"

mkdir -p "$WORKSPACE/dist"
cp "$WORKSPACE"/.rpmbuild/RPMS/x86_64/rustdesk-*.rpm \
  "$WORKSPACE/dist/rustdesk-${BASE_VERSION}-x86_64-centos7.rpm"
ls -l "$WORKSPACE/dist"

log "完成：$(basename "$WORKSPACE/dist/rustdesk-${BASE_VERSION}-x86_64-centos7.rpm")"
