#!/bin/bash -xe
#
# Recreate the kernel build tree ("headers") of the PathPilot controller
# kernel from kernel.org sources plus that kernel's .config and
# Module.symvers (in kernel/), so out-of-tree modules can be built for
# it on any machine
#
# Output:  /usr/src/linux-headers-${KERNEL_RELEASE}, laid out like the
# kernel's own linux-headers Debian package (`make bindeb-pkg`)

: "${KERNEL_RELEASE:?}" # e.g. 5.10.41-rt42
KERNEL_FILES=$(dirname "$0")/kernel
KVER=${KERNEL_RELEASE%-rt*}   # 5.10.41
KMAJ=${KVER%%.*}              # 5
KMIN=${KVER#*.}; KMIN=${KMIN%%.*} # 10
SRC=/usr/src/linux-${KERNEL_RELEASE}-src
DEST=/usr/src/linux-headers-${KERNEL_RELEASE}

# Kernel build dependencies
apt-get update
apt-get install -y bc bison flex libelf-dev libssl-dev

# Download and verify sources:  kernel.org tarball plus the PREEMPT_RT
# patch (sha256 from the kernel.org sha256sums.asc files)
cd /tmp
URL=https://cdn.kernel.org/pub/linux/kernel
curl -fsSLO ${URL}/v${KMAJ}.x/linux-${KVER}.tar.xz
curl -fsSLO ${URL}/projects/rt/${KMAJ}.${KMIN}/older/patch-${KERNEL_RELEASE}.patch.xz
sha256sum -c ${KERNEL_FILES}/sha256sums-${KERNEL_RELEASE}

# Unpack, patch and configure
mkdir ${SRC}
tar -C ${SRC} --strip-components=1 -xf linux-${KVER}.tar.xz
rm linux-${KVER}.tar.xz
cd ${SRC}
xzcat /tmp/patch-${KERNEL_RELEASE}.patch.xz | patch -p1 -s
rm /tmp/patch-${KERNEL_RELEASE}.patch.xz
xzcat ${KERNEL_FILES}/config-${KERNEL_RELEASE}.xz >.config
xzcat ${KERNEL_FILES}/Module.symvers-${KERNEL_RELEASE}.xz >Module.symvers
make olddefconfig
make -j"$(nproc)" modules_prepare
test "$(make -s kernelrelease)" = "${KERNEL_RELEASE}"

# Keep only what out-of-tree module builds need; this follows
# deploy_kernel_headers() in scripts/package/builddeb
mkdir -p ${DEST}
{
    find . arch/x86 -maxdepth 1 -name 'Makefile*'
    find include scripts -type f -o -type l
    find arch/x86 -name module.lds -o -name Kbuild.platforms -o -name Platform
    find $(find arch/x86 -name include -o -name scripts -type d) -type f
    find arch/x86/include Module.symvers -type f
    echo tools/objtool/objtool
    echo .config
} | sort -u | tar -c -T - -f - | tar -x -C ${DEST} -f -

cd /
rm -rf ${SRC}
du -sh ${DEST}
