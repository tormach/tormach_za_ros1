#!/bin/bash -xe
#
# Build the Machinekit-HAL Debian packages from a pinned commit
#
# Output:  /debs/machinekit-hal_*.deb, /debs/machinekit-hal-dev_*.deb

: "${MACHINEKIT_HAL_REPO:?}" "${MACHINEKIT_HAL_COMMIT:?}"
SRC=/src/machinekit-hal

git_checkout "${MACHINEKIT_HAL_REPO}" "${MACHINEKIT_HAL_COMMIT}" ${SRC}
cd ${SRC}

# Generate debian/control and debian/changelog; the package version is
# 0.4.<commit count>-1.git<commit>~<suite>
apt-get update
apt-get install -y python3-sh
debian/bootstrap
python3 debian/configure.py --changelog

# Install build dependencies and build binary packages
apt-get build-dep -y ./
DEB_BUILD_OPTIONS="nocheck parallel=$(nproc)" \
    dpkg-buildpackage --build=binary --no-sign

mkdir -p /debs
mv ../machinekit-hal_*.deb ../machinekit-hal-dev_*.deb /debs/
ls -l /debs
