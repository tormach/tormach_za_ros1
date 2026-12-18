# syntax = docker/dockerfile:1.2
###################################
# BUILD ARGUMENTS USED FOR IMAGE SPECIFICATION
###################################
#
# These arguments must be declared in Dockerfile before any
# FROM calls defining a build stage (otherwise the argument
# will be scoped to the preceding build image/stage)

ARG OS_VENDOR
ARG DEBIAN_SUITE
ARG BASE_OS_DOCKER_IMAGE

# Machine control stack built from source, pinned by full commit hash
# (the branch names are for humans)
#
# - Machinekit-HAL:  branch rt-preempt-monotonic-time
#   - stock 0.4 build (4ec052b33) + rt-preempt/posix get_time on
#     CLOCK_MONOTONIC
ARG MACHINEKIT_HAL_REPO=https://github.com/tormach/machinekit-hal.git
ARG MACHINEKIT_HAL_COMMIT=14981b1be2427375a7d54111e8c63b5ef351f2e7
# - IgH EtherCAT master 1.7:  branch dc-offset-app-time-sent
#   - DC start and DC system time offset fixes (b3995a16, 45943b37)
#   - plus the library-only commit of branch export-tormach-api, which
#     exports the API lcec uses (ETHERLABMASTER_LIB_COMMIT)
ARG ETHERLABMASTER_REPO=https://github.com/tormach/etherlabmaster.git
ARG ETHERLABMASTER_BRANCH=dc-offset-app-time-sent
ARG ETHERLABMASTER_COMMIT=45943b37d9de6d68c385fca3f8a50c9b9f27a504
ARG ETHERLABMASTER_LIB_COMMIT=301da7b736ea4d0a53fb533c7bb26560773f6081
# - linuxcnc-ethercat (lcec) for IgH 1.7:  branch ref-clock-rejoin
#   - skip reference clock reads and hold the PLL while slaves rejoin
ARG LCEC_REPO=https://github.com/tormach/linuxcnc-ethercat.git
ARG LCEC_COMMIT=d001861be0d0398af19d0af438b49c94196afa96
# - PathPilot controller kernel the EtherCAT master modules are built for
ARG KERNEL_RELEASE=5.10.41-rt42

###################################
# SOURCE BUILD IMAGES
###################################
#
# These temporary build stages build Machinekit-HAL, the IgH EtherCAT
# master and linuxcnc-ethercat from the pinned commits above.  They
# depend only on the OS image and their own script, so they stay cached
# until a pin or script changes, and they run in parallel.  The results
# are collected in the `src_build` stage:
# - /debs:  Debian packages
# - /opt/igh-ethercat:  EtherCAT master kernel modules

FROM ${OS_VENDOR}:${DEBIAN_SUITE} AS src_build_base
ENV DEBIAN_FRONTEND=noninteractive \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8
RUN echo 'APT::Install-Recommends "0";\nAPT::Install-Suggests "0";' > \
        /etc/apt/apt.conf.d/01norecommend
COPY install_scripts/docker/src_build/0-tools.sh /tmp/src_build/
RUN /tmp/src_build/0-tools.sh

# - Machinekit-HAL
FROM src_build_base AS machinekit_hal_build
ARG MACHINEKIT_HAL_REPO
ARG MACHINEKIT_HAL_COMMIT
COPY install_scripts/docker/src_build/1-machinekit-hal.sh /tmp/src_build/
RUN /tmp/src_build/1-machinekit-hal.sh

# - Kernel build tree for the controller kernel
FROM src_build_base AS linux_headers_build
ARG KERNEL_RELEASE
COPY install_scripts/docker/src_build/kernel/ /tmp/src_build/kernel/
COPY install_scripts/docker/src_build/2-linux-headers.sh /tmp/src_build/
RUN /tmp/src_build/2-linux-headers.sh

# - IgH EtherCAT master:  user space packages and kernel modules
FROM linux_headers_build AS etherlabmaster_build
ARG ETHERLABMASTER_REPO
ARG ETHERLABMASTER_BRANCH
ARG ETHERLABMASTER_COMMIT
ARG ETHERLABMASTER_LIB_COMMIT
COPY install_scripts/docker/src_build/3-etherlabmaster.sh /tmp/src_build/
RUN /tmp/src_build/3-etherlabmaster.sh

# - linuxcnc-ethercat (lcec)
FROM src_build_base AS lcec_build
ARG LCEC_REPO
ARG LCEC_COMMIT
COPY --from=machinekit_hal_build /debs/ /debs/
COPY --from=etherlabmaster_build /debs/ /debs/
COPY install_scripts/docker/src_build/4-linuxcnc-ethercat.sh /tmp/src_build/
RUN /tmp/src_build/4-linuxcnc-ethercat.sh

# - Results
FROM scratch AS src_build
COPY --from=lcec_build \
    /debs/machinekit-hal_*.deb \
    /debs/machinekit-hal-dev_*.deb \
    /debs/libethercat_*.deb \
    /debs/etherlabmaster-tools_*.deb \
    /debs/linuxcnc-ethercat_*.deb \
    /debs/
COPY --from=etherlabmaster_build /opt/igh-ethercat/ /opt/igh-ethercat/

###################################
# BASE PUBLISHED IMAGE
###################################
#
# This stage is the common root of all published stages

FROM ${OS_VENDOR}:${DEBIAN_SUITE} AS base

# HTTP proxy for wget, etc.
ARG HTTP_PROXY
ENV http_proxy ${HTTP_PROXY}

ARG OS_VENDOR
ENV OS_VENDOR ${OS_VENDOR}

ARG DEBIAN_SUITE
ENV DEBIAN_SUITE ${DEBIAN_SUITE}

# Configure & update apt
# - Silence some Apt warnings & enable pkg cache
ENV DEBIAN_FRONTEND noninteractive
RUN echo 'APT::Install-Recommends "0";\nAPT::Install-Suggests "0";' > \
        /etc/apt/apt.conf.d/01norecommend \
    && echo 'APT::Get::Assume-Yes "true";' > \
        /etc/apt/apt.conf.d/02assumeyes \
    && rm -f /etc/apt/apt.conf.d/docker-clean
# - Set HTTP proxy for Apt
RUN test -z "${HTTP_PROXY}" || \
    echo "Acquire::http::Proxy \"${HTTP_PROXY}\";" \
    | tee /etc/apt/apt.conf.d/42proxy
# - fix apt-get hash sum problems with proxy
RUN bash -c "( \
        echo Acquire::http::Pipeline-Depth 0\\;; \
        echo Acquire::http::No-Cache true\\;; \
        echo Acquire::BrokenProxy    true\\;; \
        ) | tee /etc/apt/apt.conf.d/99fixbadproxy"
# - Upgrade packages
RUN --mount=type=cache,target=/var/cache/apt \
    apt-get update \
    && apt-get upgrade -y
# - Silence more Apt warnings
RUN --mount=type=cache,target=/var/cache/apt \
    apt-get update \
    && apt-get install -y \
        libfile-fcntllock-perl \
        apt-utils

# Cookie variable for container build environment
ENV ENV_COOKIE docker-build

# $DOCKER_SCRIPTS_DIR
WORKDIR /tmp/install

# Settings
COPY install_scripts/docker/env.sh .

# ROS distro, e.g. melodic
ARG ROS_DISTRO
ENV ROS_DISTRO ${ROS_DISTRO}

COPY install_scripts/docker/base/ base/

# Update system & install general dependencies
RUN --mount=type=cache,target=/var/cache/apt \
    base/1-system.sh

ENV \
    # Set locale for tools such as "black" to work correctly
    LC_ALL=en_US.UTF-8 \
    LANG=en_US.UTF-8


###################################
# ROS BASE PUBLISHED IMAGE
###################################
#
# This stage adds Qt5, upstream ROS deps and Machinekit to the
# published image

FROM base AS ros_base
COPY install_scripts/docker/ros_base/ ros_base/

# update to force ROS package reinstall
ENV PACKAGE_UPDATE_SERIAL=1

# ROS
# - Install ROS base packages
RUN --mount=type=cache,target=/var/cache/apt \
    ros_base/1-install-ros.sh

# Machinekit-HAL, IgH EtherCAT master user space and linuxcnc-ethercat,
# built from source; rosdep finds them installed
COPY --from=src_build /debs/ src_build_debs/
RUN --mount=type=cache,target=/var/cache/apt \
    apt-get update \
    && apt-get install -y ./src_build_debs/*.deb \
    && rm -rf src_build_debs


###################################
# ROS CUSTOM BUILD IMAGE
###################################
#
# This temporary build stage builds external customized (e.g. rviz) or
# new (e.g. hal_ros_control) ROS packages not in upstream ROS

FROM ros_base AS ros_custom_build
# update whenever we need to update the external packages
ENV PACKAGE_UPDATE_SERIAL=24
COPY install_scripts/docker/ros_custom/ ros_custom/

# Set up ROS workspace and download custom package sources
RUN --mount=type=cache,target=/var/cache/apt,id=ros_custom \
    --mount=type=ssh \
    ros_custom/1-setup.sh
# Install ROS workspace package deps
RUN --mount=type=cache,target=/var/cache/apt,id=ros_custom \
    --mount=type=ssh \
    ros_custom/2-install-deps.sh
#  Build ROS workspace and install packages
RUN --mount=type=cache,target=/ccache/ \
    ros_custom/3-build.sh

###################################
# ROS CUSTOM PUBLISHED IMAGE
###################################
#
# This stage adds customized ROS packages, built from source, to the
# published image
#
# The result has all dependencies needed to build the packages in this
# repo

FROM ros_base AS ros_custom

COPY --from=ros_custom_build /root/ros_catkin_ws/ros-export/opt /opt
COPY --from=ros_custom_build /root/ros_catkin_ws/ros-export/usr/local /usr/local
COPY --from=ros_custom_build /root/.ssh/config /root/.ssh/config

# Copy scripts used in later stages
COPY install_scripts/docker/ros_custom/ ros_custom/
# Install ROS package deps
RUN --mount=type=cache,target=/var/cache/apt,id=ros_custom \
    ros_custom/run_rosdep.sh

###################################
# ROS DEVEL/DIST COMMON BUILD IMAGE
###################################
#
# This stage computes a final build dependency list for the packages
# in this repo
#
# Since it copies src/ into the image, this stage is an out-of-band
# build stage, so the sources don't end up in the final image layers

FROM ros_custom as ros_d_common_build

# Copy repo package sources and generate (but don't install)
# dependency list
COPY src/ /root/ros_catkin_ws/src/
RUN ros_custom/run_rosdep.sh no_install

###################################
# ROS DEVEL/DIST COMMON PUBLISHED IMAGE
###################################
#
# This stage performs final steps common to both devel and dist images:
# - Install build dependencies for the packages in this repo
# - Set up common environment
#
# Since it is the last common layer at the top of the stack, it can
# also be used as a an easy way to add things in both images without a
# massive rebuild (but this shouldn't be abused!).

FROM ros_custom as ros_d_common
COPY install_scripts/docker/ros_d_common/ ros_d_common/

# Install build deps generated in ros_d_common_build stage
COPY --from=ros_d_common_build \
    /tmp/install/base/install_local_package_deps.sh \
    base/install_local_package_deps.sh
RUN --mount=type=cache,target=/var/cache/apt,id=ros_d_common \
    --mount=type=ssh \
    apt-get update \
    && bash -xe base/install_local_package_deps.sh
# Replace any source-built packages clobbered by .deb packages
COPY --from=ros_custom_build /root/ros_catkin_ws/ros-export/opt /opt

# Install misc. resources
# - IgH EtherCAT master kernel modules built from source
COPY --from=src_build /opt/igh-ethercat/ /opt/igh-ethercat/
# - Entrypoint script and EtherCAT master module sync
RUN --mount=type=cache,target=/var/cache/apt,id=ros_d_common \
    ros_d_common/1-install-check-cleanup.sh
# - X server for Virtual PathPilot
#     FIXME This should go earlier...
RUN --mount=type=cache,target=/var/cache/apt,id=ros_d_common \
    ros_d_common/2-xvfb.sh
# - Editors
RUN --mount=type=cache,target=/var/cache/apt,id=ros_d_common \
    ros_d_common/3-editor.sh
#  - Other misc. configuration
RUN --mount=type=cache,target=/var/cache/apt,id=ros_d_common \
    --mount=type=ssh \
    ros_d_common/4-misc.sh

# Run-time environment
ENTRYPOINT ["/usr/bin/entrypoint"]
# - If no args to `docker run`, start an interactive shell
CMD ["/bin/bash", "--login", "-i"]

# - Robot model and robot package
ARG ROBOT_MODEL=za
ARG ROBOT_PACKAGE=za6_robot

ENV \
    # Disable Python .local import path
    PYTHONNOUSERSITE=True \
    # Cookie variable for container run environment
    ENV_COOKIE=docker-run \
    # Robot model and package
    ROBOT_MODEL=${ROBOT_MODEL} \
    ROBOT_PACKAGE=${ROBOT_PACKAGE} \
    # ROS log output formatting:  show node and logger names
    ROSCONSOLE_FORMAT='[${severity}] [${time}] [${node}] [${logger}]: ${message}' \
    ROSCONSOLE_STDOUT_LINE_BUFFERED=1 \
    PPRUSER=virtualpathpilot \
    QT_API=pyside6

# Set up Virtual PathPilot user
RUN ros_d_common/5-user-setup.sh

# Set up the UDEV
RUN ros_d_common/6-udev-setup.sh

###################################
# ROS DISTRIBUTION BUILD IMAGE
###################################
#
# This temporary stage builds the packages from this repo
#
# Since it copies src/ into the image, this stage is an out-of-band
# build stage, so the sources don't end up in the final image layers

FROM ros_d_common AS ros_dist_build
COPY src/ /root/ros_catkin_ws/src/

# Init ROS workspace and download sources
RUN ros_custom/setup_workspace.sh
# Install apt and pip deps required by ROS packages
RUN --mount=type=cache,target=/var/cache/apt,id=ros_dist \
    --mount=type=ssh \
    ros_custom/run_rosdep.sh
# Build & install ROS robot package and deps
RUN --mount=type=cache,target=/ccache/ \
    ros_custom/run_catkin_build.sh with_destdir

###################################
# BASE OS PACKAGES BUILD IMAGE
###################################
#
# This stage builds the Debian packages from this repo
#
# Since the Debian packages should be always build in minimal
# environment and using the correct set of programs from a Debian
# suite, stage must be an out-of-band build stage

FROM ${BASE_OS_DOCKER_IMAGE} as base_os_package_build
COPY install_scripts/robot_starter /tmp/debbuild/robot_starter
COPY install_scripts/docker/base_os_package_build/ base_os_package_build/

ENV TERM=dumb

# Apt config:  silence warnings and set defaults
ENV DEBIAN_FRONTEND=noninteractive
ENV DEBCONF_NONINTERACTIVE_SEEN=true
ENV LC_ALL=C.UTF-8
ENV LANGUAGE=C.UTF-8
ENV LANG=C.UTF-8

# Turn off recommends on container OS
RUN printf "%s;\n%s;\n"                 \
    'APT::Install-Recommends "0"'       \
    'APT::Install-Suggests "0"'         \
    > /etc/apt/apt.conf.d/01norecommend

# Prepare the Debian packaging environment
RUN --mount=type=cache,target=/var/cache/apt,id=package_build \
    base_os_package_build/0-debian-ubuntu-packaging-tools.sh
# Build the 'pathpilotrobotstarter' package
RUN --mount=type=cache,target=/var/cache/apt,id=package_build \
    base_os_package_build/1-build-robot-starter-package.sh


###################################
# ROS DISTRIBUTION IMAGE
###################################
#
# This stage copies the built Debian packages from this repo
# into the published image for distribution
#
# The result is the final distribution image

FROM ros_d_common AS ros_dist

# Copy packages built from this repo
COPY --from=ros_dist_build /root/ros_catkin_ws/ros-export/opt /opt
COPY --from=base_os_package_build /opt/pathpilot/robot /opt/pathpilot/robot

# Install DIST image final stuff
COPY install_scripts/docker/ros_dist/ ros_dist/
RUN ros_dist/0-robot-program-examples.sh

# Final cleanup
WORKDIR /home/virtualpathpilot
RUN rm -rf /tmp/install

# Distribution release version
ARG RELEASE_VERSION
ENV RELEASE_VERSION=${RELEASE_VERSION}
LABEL com.tormach.pathpilot.robot.version=${RELEASE_VERSION}

# Image type
ENV IMAGE_TYPE=dist
LABEL com.tormach.pathpilot.robot.image.type=dist
# This is needed because of backward compatibility - launch-pathpilot-launcher
# distributed to Beta users requires the IMAGE_TYPE label
LABEL IMAGE_TYPE=dist

# Set image version
ARG IMAGE_VERSION
ENV IMAGE_VERSION=${IMAGE_VERSION}
LABEL com.tormach.pathpilot.robot.image.version=${IMAGE_VERSION}

# Set git SHA from which image was build
ARG GIT_REV
ENV GIT_REV=${GIT_REV}
LABEL com.tormach.pathpilot.robot.git.rev=${GIT_REV}

# Set OCI registry
ENV DOCKER_REGISTRY=docker.pathpilot.com

# Set prompt
RUN echo "ros-${IMAGE_TYPE}@${IMAGE_VERSION}" > /etc/debian_chroot

# Show ccache stats
RUN --mount=type=cache,target=/ccache/ \
    ccache -s && ccache -z


###################################
# ROS DEVEL BUILD IMAGE
###################################
#
# This temporary build stage builds extra development tools
#
# This temporary stage builds the tools
#
# Since the tools have become quite complex and are added only to the
# devel image at the last stage, this is now in a separate build stage
# based on earlier, less-often-changed layers to avoid major rebuilds
# after small changes.

FROM ros_base AS ros_devel_build
COPY install_scripts/docker/ros_devel/ ros_devel/

# Build devel stuff
RUN --mount=type=cache,target=/var/cache/apt,id=ros_devel \
    ros_devel/0-build.sh


###################################
# ROS DEVEL IMAGE
###################################
#
# This build stage copies development tools from the devel build stage
#
# The result is the final development image

FROM ros_d_common AS ros_devel

# Devel-specific environment
ENV \
    # Speed builds with ccache
    PATH=/usr/lib/ccache:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin \
    # ROS across multiple Docker sessions
    ROS_IP=127.0.0.1 \
    ROS_MASTER_URI=http://127.0.0.1:11311

# Install devel stuff
COPY install_scripts/docker/ros_devel/ ros_devel/
COPY --from=ros_devel_build /usr/local /usr/local
RUN --mount=type=cache,target=/var/cache/apt,id=ros_devel \
    ros_devel/1-tools.sh

# Distribution release version
ARG RELEASE_VERSION
ENV RELEASE_VERSION=${RELEASE_VERSION}
LABEL com.tormach.pathpilot.robot.version=${RELEASE_VERSION}

# Image type
ENV IMAGE_TYPE=devel
LABEL com.tormach.pathpilot.robot.image.type=devel

# Set image version
ARG IMAGE_VERSION
ENV IMAGE_VERSION=${IMAGE_VERSION}
LABEL com.tormach.pathpilot.robot.image.version=${IMAGE_VERSION}

# Set git SHA from which image was build
ARG GIT_REV
ENV GIT_REV=${GIT_REV}
LABEL com.tormach.pathpilot.robot.git.rev=${GIT_REV}

# Set OCI registry
ENV DOCKER_REGISTRY=docker.io

# Set prompt
RUN echo "ros-${IMAGE_TYPE}@${IMAGE_VERSION}" > /etc/debian_chroot

# Show ccache stats
RUN --mount=type=cache,target=/ccache/ \
    ccache -s && ccache -z
