#!/bin/bash
# ec_module_helper.sh -- FIELD TEST ONLY.  Run ec_module_sync.sh (sync|restore|status)
# in a short-lived privileged helper container started from THIS image.
#
# Why a helper: the product launcher starts the robot container with
# --privileged --network host -v /dev:/dev and /var/run/docker.sock, but
# without the host's /lib/modules or /etc/default/ethercat.  ec_module_sync.sh
# needs both READ-ONLY (host config for the EtherCAT MAC, host modules to
# restore the 1.5.2 master on failure).  The helper gets exactly the mounts
# the prototype was tested with; --mount (not -v) so a missing host path is
# an error instead of being created on the host.
#
# Usable from inside the robot container (as root; finds its own image by the
# container's name/ID) or on the host:  EC_SYNC_IMAGE=<image> ec_module_helper.sh restore
set -uo pipefail
ACTION=${1:-sync}
case "$ACTION" in sync | restore | restore-if-needed | status | watch) ;; *)
    echo "usage: $0 [sync|restore|restore-if-needed|status|watch]" >&2
    exit 1
    ;;
esac

self_image() {
    local id
    for id in "$(hostname)" "$(sed -n 's#.*/docker[/-]\([0-9a-f]\{64\}\).*#\1#p' /proc/self/cgroup | head -1)"; do
        [ -n "$id" ] && docker inspect -f '{{.Image}}' "$id" 2>/dev/null && return 0
    done
    return 1
}
IMG=${EC_SYNC_IMAGE:-$(self_image)} ||
    {
        echo "ec_module_helper: cannot find this container's image; set EC_SYNC_IMAGE" >&2
        exit 1
    }

MOUNTS=(--mount type=bind,source=/dev,target=/dev
    --mount type=bind,source=/lib/modules,target=/lib/modules,readonly
    --mount type=bind,source=/etc/default/ethercat,target=/host/etc/default/ethercat,readonly
    --mount type=bind,source=/var/run/dbus/system_bus_socket,target=/var/run/dbus/system_bus_socket)

if [ "$ACTION" = watch ]; then
    # Start a detached watcher that restores the host master when THIS
    # container ends for any reason (normal exit, crash, docker kill). The
    # robot container's own exit path also restores; the second run finds
    # nothing to do.
    SELF=$(hostname)
    WNAME=ec-module-watch
    docker rm -f "$WNAME" >/dev/null 2>&1
    exec docker run -d --rm --name "$WNAME" --privileged --network host "${MOUNTS[@]}" \
        --mount type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock \
        --entrypoint bash "$IMG" -c "docker wait '$SELF' >/dev/null 2>&1; sleep 1; exec /usr/local/sbin/ec_module_sync.sh restore-if-needed >>/dev/shm/ec_module_sync/watch.log 2>&1" >/dev/null
fi

NAME=ec-module-sync-$$
exec docker run --rm --name "$NAME" --privileged --network host "${MOUNTS[@]}" \
    --entrypoint /usr/local/sbin/ec_module_sync.sh "$IMG" "$ACTION"
