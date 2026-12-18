#!/bin/bash -xe
#
# Common tools for the source build stages:  compiler, git, Debian
# packaging tools

apt-get update
apt-get install -y \
    build-essential \
    ca-certificates \
    curl \
    xz-utils \
    git \
    lsb-release \
    dpkg-dev \
    debhelper \
    fakeroot \
    autoconf \
    automake \
    libtool \
    pkg-config \
    kmod

# Check out a pinned commit:  `git_checkout URL COMMIT DIR`
# - COMMIT must be a full 40-character hash
# - Blobless clone keeps the full commit history (Machinekit-HAL derives
#   its package version from the commit count) while downloading file
#   contents only for the checked-out commit
cat >/usr/local/bin/git_checkout <<'EOF'
#!/bin/bash -xe
git clone --filter=blob:none --no-checkout "$1" "$3"
git -C "$3" -c advice.detachedHead=false checkout "$2"
test "$(git -C "$3" rev-parse HEAD)" = "$2"
EOF
chmod +x /usr/local/bin/git_checkout
