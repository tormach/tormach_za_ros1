#!/bin/bash -xe
#
# Build the IgH EtherCAT master from a pinned commit:  user space
# library and `ethercat` tool as Debian packages, and the kernel modules
# for the PathPilot controller kernel
#
# Output:
# - /debs/libethercat_*.deb, etherlabmaster-dev_*.deb,
#   etherlabmaster-tools_*.deb (same package names as the earlier
#   Cloudsmith packages, so rosdep keys and lcec's dependencies resolve)
# - /opt/igh-ethercat/:  manifest and prebuilt/${KERNEL_RELEASE}/*.ko,
#   loaded at container start by ec_module_sync.sh

: "${ETHERLABMASTER_REPO:?}" "${ETHERLABMASTER_COMMIT:?}"
: "${ETHERLABMASTER_BRANCH:?}" "${ETHERLABMASTER_LIB_COMMIT:?}"
: "${KERNEL_RELEASE:?}"
KERNEL_FILES=$(dirname "$0")/kernel
SRC=/src/etherlabmaster
KDIR=/usr/src/linux-headers-${KERNEL_RELEASE}
SHORT=${ETHERLABMASTER_COMMIT:0:8}

git_checkout "${ETHERLABMASTER_REPO}" "${ETHERLABMASTER_COMMIT}" ${SRC}
cd ${SRC}
# Add the library-only commit (exported API used by lcec) on top
git cherry-pick --no-commit "${ETHERLABMASTER_LIB_COMMIT}"
# Version string reported by the modules and the tool, e.g.
# "1.7.0 dc-offset-app-time-sent-45943b37"
echo "${ETHERLABMASTER_BRANCH}-${SHORT}" >revision

./bootstrap
./configure \
    --prefix=/usr \
    --libdir=/usr/lib/x86_64-linux-gnu \
    --sysconfdir=/etc \
    --with-linux-dir=${KDIR} \
    --enable-generic \
    --enable-igb \
    --disable-8139too \
    --disable-e1000 \
    --disable-e1000e \
    --disable-r8169 \
    --disable-eoe
make -j"$(nproc)"
make -j"$(nproc)" modules

###########################
# Kernel modules
###########################

OUT=/opt/igh-ethercat/prebuilt/${KERNEL_RELEASE}
mkdir -p ${OUT}
cp master/ec_master.ko devices/ec_generic.ko devices/igb/ec_igb.ko ${OUT}/
strip --strip-debug ${OUT}/*.ko
# ec_module_sync.sh loads these only on a kernel with the same
# `uname -r` and `uname -v`
cat >${OUT}/kernel.txt <<EOF
KVER=${KERNEL_RELEASE}
KBUILD=$(cat ${KERNEL_FILES}/uname-v-${KERNEL_RELEASE})
EOF
EC_VERSION=$(modinfo -F version ${OUT}/ec_master.ko)
cat >/opt/igh-ethercat/manifest <<EOF
# IgH EtherCAT master shipped in this image (read by ec_module_sync.sh)
EC_VERSION="${EC_VERSION}"
EC_DKMS_NAME=igh-ethercat
EC_DKMS_VERSION=${EC_VERSION%% *}+${SHORT}
EC_DEVICE_MODULE=igb
EOF
cat /opt/igh-ethercat/manifest ${OUT}/kernel.txt

###########################
# User space Debian packages
###########################

ROOT=/tmp/ec-root
make install DESTDIR=${ROOT}
VERSION=${EC_VERSION%% *}+git.${SHORT}
LIBDIR=usr/lib/x86_64-linux-gnu

# make_deb NAME DEPENDS DESCRIPTION FILE...  (FILE: path or glob in ${ROOT})
make_deb() {
    local name=$1 depends=$2 description=$3
    shift 3
    local pkg=/tmp/pkg/${name}
    mkdir -p ${pkg}/DEBIAN
    (cd ${ROOT} && cp -a --parents $* ${pkg}/)
    cat >${pkg}/DEBIAN/control <<EOF
Package: ${name}
Source: etherlabmaster
Version: ${VERSION}
Architecture: $(dpkg --print-architecture)
Maintainer: Tormach PathPilot Robot source build
Depends: ${depends}
Description: ${description}
 IgH EtherCAT master ${EC_VERSION}
 Built from ${ETHERLABMASTER_REPO}
 commit ${ETHERLABMASTER_COMMIT} + ${ETHERLABMASTER_LIB_COMMIT}
EOF
    mkdir -p /debs
    dpkg-deb --root-owner-group --build ${pkg} /debs/
}

# Library package:  shlibs file for dependent packages' dpkg-shlibdeps,
# and refresh the dynamic linker cache on install (as debhelper does)
mkdir -p /tmp/pkg/libethercat/DEBIAN
echo "libethercat 1 libethercat (>= ${VERSION})" >/tmp/pkg/libethercat/DEBIAN/shlibs
echo "activate-noawait ldconfig" >/tmp/pkg/libethercat/DEBIAN/triggers
make_deb libethercat "libc6" \
    "IgH EtherCAT master user space library" \
    "${LIBDIR}/libethercat.so.1*"
make_deb etherlabmaster-dev "libethercat (= ${VERSION})" \
    "IgH EtherCAT master development files" \
    usr/include ${LIBDIR}/libethercat.so ${LIBDIR}/pkgconfig
make_deb etherlabmaster-tools "libc6, libstdc++6, libgcc-s1" \
    "IgH EtherCAT master command line tools" \
    usr/bin/ethercat usr/bin/ethercat_mbg
ls -l /debs
