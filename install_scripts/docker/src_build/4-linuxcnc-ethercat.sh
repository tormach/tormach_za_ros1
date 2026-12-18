#!/bin/bash -xe
#
# Build the linuxcnc-ethercat (lcec) Debian package from a pinned commit
# against the Machinekit-HAL and IgH EtherCAT master packages built in
# the earlier stages (in /debs)
#
# Output:  /debs/linuxcnc-ethercat_*.deb

: "${LCEC_REPO:?}" "${LCEC_COMMIT:?}"
SRC=/src/linuxcnc-ethercat

apt-get update
cd /debs
# Build dependencies:  libexpat, IgH EtherCAT master
apt-get install -y libexpat1-dev ./libethercat_*.deb ./etherlabmaster-dev_*.deb
# Build dependencies:  Machinekit-HAL.  Its python3-avahi dependency is
# not in Ubuntu focal (it comes from the Machinekit Cloudsmith repo in
# the robot image) and is not needed to build lcec, so leave it out.
# Last apt-get call:  apt refuses to run with the unmet dependency.
MK_DEBS="$(ls machinekit-hal_*.deb machinekit-hal-dev_*.deb)"
MK_DEPS=$(for deb in ${MK_DEBS}; do dpkg-deb -f ${deb} Depends | tr , '\n'; done |
    grep -v -E '^ *(python3-avahi|machinekit-hal)( |$)' | paste -sd,)
apt-get satisfy -y "${MK_DEPS}"
dpkg --ignore-depends=python3-avahi -i ${MK_DEBS}

git_checkout "${LCEC_REPO}" "${LCEC_COMMIT}" ${SRC}
cd ${SRC}

# Package version:  the upstream changelog version plus the commit
VERSION="$(dpkg-parsechangelog -S Version)+git.${LCEC_COMMIT:0:7}"
{
    echo "linuxcnc-ethercat (${VERSION}) unstable; urgency=medium"
    echo
    echo "  * Build of ${LCEC_REPO} commit ${LCEC_COMMIT}"
    echo
    echo " -- $(git log -1 --format='%an <%ae>')  $(git log -1 --format=%aD)"
    echo
    cat debian/changelog
} >debian/changelog.new
mv debian/changelog.new debian/changelog

# Build-Depends are installed above
dpkg-buildpackage --build=binary --no-sign --no-check-builddeps

mv ../linuxcnc-ethercat_*.deb /debs/
ls -l /debs
