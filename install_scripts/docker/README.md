# Docker images

This `Dockerfile` builds two images, a developer image with extra
tools meant for developing the packages in this repo, and a
distribution image with the packages in this repo built and installed.

The image builds are divided into several stages.  Stages named with
no `_build` suffix become part of at least one of the two mainline
developer and distribution images.  Those named with the `_build`
suffix are temporary stages that build artifacts to be copied into a
mainline stage.  Some notable characteristics:

- Build inputs and intermediate build objects are thrown away with the
  temporary image
  - Final image size doesn't increase
  - Private sources (robot_ui) don't leak into the final image
- Some of the builds (Qt5, Machinekit) can run in parallel
  - Increases build speed
  - Decreases dirty caches after changes
- Temporary build stages always build for stages with the same parent
  - Helps ensure that everything can be built from a mainline image

The build stage dependency structure looks like this, where
indentation indicates inheritance and "<-" indicates build artifacts
copied from a temporary build stage:

- `src_build_base`
  - `machinekit_hal_build`
  - `linux_headers_build`
    - `etherlabmaster_build`
  - `lcec_build` <- `machinekit_hal_build`, `etherlabmaster_build`
- `src_build` <- `lcec_build`, `etherlabmaster_build`
- `base`
  - `ros_base_build`
  - `ros_base` <- `ros_base_build`, `src_build`
    - `ros_devel_build`
    - `ros_custom_build`
    - `ros_custom` <- `ros_custom_build`
      - `ros_d_common_build`
      - `ros_d_common` <- `ros_d_common_build`, `src_build`
        - `ros_dist_build`
        - `ros_dist` <- `ros_dist_build` (published distribution image)
        - `ros_devel` <- `ros_devel_build`

## Machine control stack built from source

The `src_build*` stages build Machinekit-HAL, the IgH EtherCAT master
and linuxcnc-ethercat (lcec) from commits of Tormach's GitHub forks,
pinned by the `*_COMMIT` arguments at the top of the `Dockerfile`.  The
results:

- Debian packages `machinekit-hal`, `machinekit-hal-dev`,
  `libethercat`, `etherlabmaster-tools` and `linuxcnc-ethercat`,
  installed in `ros_base`
- IgH EtherCAT master kernel modules for the PathPilot controller kernel
  (`KERNEL_RELEASE`) in `/opt/igh-ethercat`, installed in
  `ros_d_common`; at container start, `ec_module_sync.sh` loads them in
  place of the host's master modules so they match the image's
  `libethercat`

The kernel modules are built against a kernel build tree recreated from
kernel.org sources, the PREEMPT_RT patch and that kernel's `.config` and
`Module.symvers` (`src_build/kernel/`), so no controller is needed to
build them.

To bump a component, push the change to the fork, set its `*_COMMIT`
argument to the new full commit hash and rebuild.  To build only these
stages and get the results in `src_build/`:

    DOCKER_BUILDKIT=1 docker build -f install_scripts/docker/Dockerfile \
        --build-arg OS_VENDOR=ubuntu --build-arg DEBIAN_SUITE=focal \
        --build-arg BASE_OS_DOCKER_IMAGE=ubuntu:focal \
        --target src_build -o type=local,dest=src_build .
