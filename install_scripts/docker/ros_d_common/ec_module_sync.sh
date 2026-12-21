#!/bin/bash
# ec_module_sync.sh -- make the host's EtherCAT master kernel modules match the
# IgH EtherCAT master user space (libethercat, ethercat tool, lcec) shipped in
# this robot image.  Run as root in the privileged robot container at start,
# BEFORE HAL/lcec.
#
#   ec_module_sync.sh [sync]   load the image's modules if the loaded ec_master
#                              is not the image's version (default)
#   ec_module_sync.sh restore  unload the image's modules, reload the host's own
#                              (etherlabmaster-dkms) modules as ethercatctl does
#   ec_module_sync.sh status   print loaded vs. wanted, exit 0 if they match
#
# sync, in order:
#   1. loaded ec_master version == image version and NIC on ec_igb -> exit 0
#   2. /dev/EtherCAT0 open by anyone (module refcount)             -> exit 3
#   3. get modules: prebuilt (same `uname -r` AND `uname -v`) else a DKMS
#      build in a PRIVATE dkms tree (host /var/lib/dkms and /lib/modules are
#      only read).  A build failure leaves the host master untouched -> exit 2
#   4. unload host ec_* modules, unbind the EtherCAT NIC (MASTER0_DEVICE MAC)
#      from igb, insmod image ec_master + ec_igb, wait for the device to attach
#   5. any failure in 4 -> unload image modules, rebind igb, reload the host
#      modules with the host config                                 -> exit 2
#      (exit 4 if even that fails: reboot restores the host default)
# The host's boot default (etherlabmaster-dkms 1.5.2 + ethercat.service) is
# never modified: a reboot always returns to it.
#
# Container needs: --privileged, --net=host, -v /dev:/dev, -v /lib/modules:/lib/modules:ro,
#   -v /usr/src:/usr/src:ro (DKMS fallback only),
#   -v /etc/default/ethercat:/host/etc/default/ethercat:ro (or ethercat.conf),
#   optionally a persistent -v <hostdir>:/var/cache/ec_module_sync for builds.
# Exit: 0 ok, 1 usage/precondition, 2 failed (host modules in place),
#       3 refused (master in use), 4 failed AND host restore failed.
set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

EC_IMAGE_DIR=${EC_IMAGE_DIR:-/opt/igh-ethercat}
EC_CACHE_DIR=${EC_CACHE_DIR:-/var/cache/ec_module_sync}
EC_FORCE_BUILD=${EC_FORCE_BUILD:-0}
EC_ATTACH_TIMEOUT=${EC_ATTACH_TIMEOUT:-15}
EC_SCAN_TIMEOUT=${EC_SCAN_TIMEOUT:-10}
EC_TEST_FAIL_AT=${EC_TEST_FAIL_AT:-} # test hook: unload|unbind|load_master|load_device|attach
ETHERCAT_TOOL=${ETHERCAT_TOOL:-/usr/bin/ethercat}
KVER=$(uname -r)
KBUILD=$(uname -v)

log() {
    echo "ec_module_sync: $*" >&2
    logger -t ec_module_sync -- "$*" 2>/dev/null || true
}
die() {
    log "ERROR: $2"
    exit "$1"
}

# ---------------------------------------------------------------- config
# shellcheck disable=SC1090
. "$EC_IMAGE_DIR/manifest" || die 1 "no $EC_IMAGE_DIR/manifest"
# manifest: EC_VERSION (ec_master MODULE_VERSION), EC_DKMS_NAME, EC_DKMS_VERSION,
#           EC_DEVICE_MODULE (igb)
WANT=$EC_VERSION
DEV_MOD=ec_$EC_DEVICE_MODULE

host_conf() {
    local f
    for f in ${EC_HOST_CONF:-} /host/etc/ethercat.conf /host/etc/default/ethercat \
        /etc/ethercat.conf /etc/default/ethercat; do
        [ -n "$f" ] && [ -r "$f" ] && {
            echo "$f"
            return 0
        }
    done
    return 1
}
CONF=$(host_conf) || die 1 "host EtherCAT config not found (mount /etc/default/ethercat at /host/etc/default/ethercat)"
# Parse only the variables we need, in a subshell (do not source host files blindly)
confvar() { sed -n "s/^[[:space:]]*$1=[\"']\{0,1\}\([^\"'#]*\).*/\1/p" "$CONF" | tail -1 | xargs; }
MAC=$(confvar MASTER0_DEVICE | tr 'A-F' 'a-f')
BACKUP=$(confvar MASTER0_BACKUP | tr 'A-F' 'a-f')
HOST_DEVICE_MODULES=$(confvar DEVICE_MODULES)
PCAP_SIZE_MB=$(confvar PCAP_SIZE_MB)
echo "$MAC" | grep -qE '^([0-9a-f]{2}:){5}[0-9a-f]{2}$' ||
    die 1 "MASTER0_DEVICE in $CONF is not a MAC address: '$MAC'"

loaded_version() { cat /sys/module/ec_master/version 2>/dev/null || true; }
loaded_ec_modules() { awk '/^ec_/{print $1}' /proc/modules; }

# Opens of /dev/EtherCAT0: ec_master refcount minus dependent modules; each
# open takes two references (cdev + fops owner). Works across containers /
# PID namespaces, unlike fuser.
open_handles() {
    [ -d /sys/module/ec_master ] || {
        echo 0
        return
    }
    local ref holders
    ref=$(cat /sys/module/ec_master/refcnt)
    holders=$(find /sys/module/ec_master/holders -mindepth 1 -maxdepth 1 | wc -l)
    echo $(((ref - holders + 1) / 2))
}

# PCI address of the EtherCAT NIC: a netdev with the MAC, else a device the
# previous run recorded / that ec_igb holds (ec_igb hides the netdev).
# Swap state (EtherCAT NIC PCI address, its stock name and admin state). On the
# host's /dev/shm (bind-mounted /dev): shared by containers, gone at reboot,
# exactly as long as the swap itself lasts.
STATE=${EC_STATE_DIR:-/dev/shm/ec_module_sync}
nic_pci() {
    local n
    for n in /sys/class/net/*; do
        [ "$(cat "$n/address" 2>/dev/null)" = "$MAC" ] || continue
        [ -e "$n/device" ] && {
            basename "$(readlink -f "$n/device")"
            return 0
        }
    done
    [ -r "$STATE/nic_pci" ] && [ -e "/sys/bus/pci/devices/$(cat "$STATE/nic_pci")" ] &&
        {
            cat "$STATE/nic_pci"
            return 0
        }
    return 1
}
nic_driver() { # driver bound to PCI device $1, empty if none
    local l=/sys/bus/pci/devices/$1/driver
    [ -n "$1" ] && [ -e "$l" ] && basename "$(readlink -f "$l")" || true
}

master_attached() {
    "$ETHERCAT_TOOL" master 2>/dev/null | grep -qi "Main: $MAC (attached)"
}

status() {
    local cur pci
    cur=$(loaded_version)
    pci=$(nic_pci || echo "?")
    log "kernel $KVER; loaded ec_master '${cur:-none}' (modules: $(loaded_ec_modules | xargs));" \
        "image wants '$WANT' + $DEV_MOD; NIC $MAC pci $pci driver $(nic_driver "$pci"); open handles $(open_handles)"
    [ "$cur" = "$WANT" ] && [ -d "/sys/module/$DEV_MOD" ] && [ "$(nic_driver "$pci")" = "$DEV_MOD" ]
}

fail_test() {
    [ "$EC_TEST_FAIL_AT" = "$1" ] && {
        log "TEST: injected failure at '$1'"
        return 0
    }
    return 1
}

# ---------------------------------------------------------------- modules
# Echo the directory holding ec_master.ko/ec_igb.ko for this kernel.
get_modules() {
    local pre=$EC_IMAGE_DIR/prebuilt/$KVER
    if [ "$EC_FORCE_BUILD" != 1 ] && [ -r "$pre/kernel.txt" ] &&
        [ "$(sed -n 's/^KBUILD=//p' "$pre/kernel.txt")" = "$KBUILD" ]; then
        log "using modules prebuilt for $KVER ($KBUILD)"
        echo "$pre"
        return 0
    fi
    [ "$EC_FORCE_BUILD" = 1 ] && log "EC_FORCE_BUILD=1: ignoring prebuilt modules" ||
        log "no prebuilt modules for $KVER ($KBUILD); building with DKMS"
    build_modules
}

build_modules() {
    local tree=$EC_CACHE_DIR/dkms out=$EC_CACHE_DIR/modules/$KVER
    local args=(-m "$EC_DKMS_NAME" -v "$EC_DKMS_VERSION" -k "$KVER"
        --dkmstree "$tree" --sourcetree "$EC_IMAGE_DIR/dkms-src")
    local built=$tree/$EC_DKMS_NAME/$EC_DKMS_VERSION/$KVER/$(uname -m)/module
    if [ "$EC_FORCE_BUILD" != 1 ] && [ -r "$out/kernel.txt" ] &&
        [ "$(sed -n 's/^KBUILD=//p' "$out/kernel.txt")" = "$KBUILD" ]; then
        log "using modules built earlier in $out"
        echo "$out"
        return 0
    fi
    command -v dkms >/dev/null || {
        log "dkms not installed in image"
        return 1
    }
    [ -e "/lib/modules/$KVER/build/Makefile" ] ||
        {
            log "kernel headers for $KVER not found (/lib/modules/$KVER/build -> $(readlink "/lib/modules/$KVER/build"));" \
                "mount the host's /lib/modules and /usr/src read-only"
            return 1
        }
    rm -rf "$tree" "$out"
    mkdir -p "$tree" "$out"
    local t0=$SECONDS logf=$EC_CACHE_DIR/dkms-build-$KVER.log
    log "dkms build $EC_DKMS_NAME/$EC_DKMS_VERSION for $KVER (private tree $tree, log $logf)"
    if ! { dkms add "${args[@]}" && nice -n 19 dkms build "${args[@]}"; } >"$logf" 2>&1; then
        log "DKMS build FAILED after $((SECONDS - t0)) s; last lines of $logf:"
        tail -15 "$logf" >&2
        tail -n 15 "$tree/$EC_DKMS_NAME/$EC_DKMS_VERSION/build/make.log" >&2 2>/dev/null || true
        return 1
    fi
    cp "$built"/ec_master.ko "$built"/"$DEV_MOD".ko "$out"/ 2>/dev/null || {
        # dkms may store compressed modules
        log "built modules not found in $built"
        return 1
    }
    strip --strip-debug "$out"/*.ko 2>/dev/null || true
    printf 'KVER=%s\nKBUILD=%s\n' "$KVER" "$KBUILD" >"$out/kernel.txt"
    log "DKMS build OK in $((SECONDS - t0)) s"
    echo "$out"
}

# ---------------------------------------------------------------- bus scan
# After (re)loading the master, wait until the bus scan has settled, so that
# whatever runs next (drive detection, lcec) sees every slave. No link (cabinet
# off, cable out) is not an error: return at once.
wait_bus_scan() {
    local tool=$ETHERCAT_TOOL t n prev=-1 same=0 link=""
    for t in $(# link negotiation after attach takes several seconds
        seq 24
    ); do
        link=$("$tool" master 2>/dev/null | sed -n 's/^ *Link: *//p' | head -1)
        [ "$link" = UP ] && break
        sleep 0.5
    done
    [ "$link" = UP ] || {
        log "EtherCAT link is ${link:-unknown} (cabinet off or cable out?); not waiting for slaves"
        return 0
    }
    for t in $(seq $((EC_SCAN_TIMEOUT * 4))); do
        # count only slaves whose SII has been read (name column filled)
        n=$("$tool" slaves 2>/dev/null | awk 'NF >= 5' | wc -l)
        if [ "$n" -gt 0 ] && [ "$n" = "$prev" ]; then
            same=$((same + 1))
            [ $same -ge 4 ] && {
                log "bus scan done: $n slaves"
                return 0
            }
        else
            same=0
        fi
        prev=$n
        sleep 0.25
    done
    log "WARNING: bus scan not settled after ${EC_SCAN_TIMEOUT} s ($n slaves)"
}

# ---------------------------------------------------------------- host shutdown script
# The stock host runs ethercat-setup.sh at every shutdown. It picks the
# EtherCAT port as the 2nd line of `ip link show | grep '^[0-9]: enp'`, i.e.
# among enp* interfaces with a ONE-DIGIT ifindex, and rewrites
# MASTER0_DEVICE in /etc/default/ethercat with its MAC. While ec_igb owns the
# NIC it has no netdev at all, and after a restore igb re-creates it with a new
# (two-digit) ifindex; either way the script would pick the wrong port and the
# next boot has no robot. Keep a dummy placeholder with the EtherCAT MAC at a
# free one-digit ifindex, so the script finds the right MAC. Dummies vanish at
# reboot; ec_generic only looks at netdevs when it loads (create AFTER it).
PH_NAME=${EC_PLACEHOLDER_NAME:-enpecat0}
counted_enp() { # "<ifindex> <name> <mac>" of the netdevs the host script counts
    local l
    ip -o link show 2>/dev/null | while read -r l; do
        set -- $l
        case "$1$2" in [0-9]:enp*:*) echo "${1%:} ${2%:} $(echo "$l" | sed -n 's#.*link/ether \([0-9a-f:]*\).*#\1#p')" ;; esac
    done
}
placeholder_del() {
    ip link show dev "$PH_NAME" >/dev/null 2>&1 && ip link del dev "$PH_NAME" 2>/dev/null
    return 0
}
placeholder_ensure() {
    placeholder_del
    local others max idx
    if counted_enp | awk -v m="$MAC" '$3 == m {f=1} END {exit !f}'; then
        log "host shutdown script sees the EtherCAT port; no placeholder needed"
        return 0
    fi
    others=$(counted_enp | awk -v m="$MAC" '$3 != m' | wc -l)
    [ "$others" -le 1 ] || {
        log "WARNING: $others other enp ports; host shutdown script will not reconfigure (ok)"
        return 0
    }
    max=$(counted_enp | awk '{print $1}' | sort -n | tail -1)
    max=${max:-1}
    for idx in $(seq $((max + 1)) 9); do
        [ -n "$(ip -o link show 2>/dev/null | awk -F': ' -v i="$idx" '$1 == i')" ] && continue
        modprobe dummy numdummies=0 2>/dev/null || true
        if ip link add name "$PH_NAME" index "$idx" address "$MAC" type dummy 2>/dev/null; then
            log "placeholder $PH_NAME (ifindex $idx, $MAC) keeps the host shutdown script on the EtherCAT port"
            return 0
        fi
    done
    log "WARNING: could not create the placeholder; the host shutdown script may pick the wrong EtherCAT port (reboot twice to recover)"
}

# Host shutting down? Then leave the modules alone: the reboot brings the host
# master back, and swapping now would race the host's shutdown script.
host_stopping() {
    local st
    st=$(busctl get-property org.freedesktop.systemd1 /org/freedesktop/systemd1 \
        org.freedesktop.systemd1.Manager SystemState 2>/dev/null | awk '{print $2}' | tr -d '"')
    [ "$st" = stopping ]
}

# ---------------------------------------------------------------- restore
# Back to the host's own modules, as `ethercatctl start` would load them.
restore_host() {
    local pci=${1:-} m rc=0
    log "restoring host EtherCAT master modules"
    placeholder_del
    if [ -z "$pci" ] && [ -d "/sys/bus/pci/drivers/$DEV_MOD" ]; then
        pci=$(basename "$(find "/sys/bus/pci/drivers/$DEV_MOD" -maxdepth 1 -name '0000:*' | head -1)" 2>/dev/null)
    fi
    for m in $(loaded_ec_modules | grep -v '^ec_master$'); do rmmod "$m" || rc=1; done
    [ -d /sys/module/ec_master ] && { rmmod ec_master || rc=1; }
    [ $rc = 0 ] || {
        log "could not unload ec_* modules (in use?)"
        return 1
    }
    # NIC back to its stock driver
    if [ -n "$pci" ] && [ -e "/sys/bus/pci/devices/$pci" ] && [ -z "$(nic_driver "$pci")" ]; then
        modprobe igb && { echo "$pci" >/sys/bus/pci/drivers/igb/bind 2>/dev/null ||
            [ "$(nic_driver "$pci")" = igb ]; } || {
            log "could not rebind $pci to igb"
            rc=1
        }
        restore_ifname "$pci"
    fi
    local pcap=""
    [ -n "$PCAP_SIZE_MB" ] && pcap="pcap_size=$((PCAP_SIZE_MB * 1048576))"
    # shellcheck disable=SC2086
    modprobe ec_master main_devices="$MAC" backup_devices="$BACKUP" $pcap ||
        {
            log "modprobe host ec_master failed"
            return 1
        }
    for m in $HOST_DEVICE_MODULES; do
        if [ "$m" != generic ] && [ "$m" != ccat ] && grep -q "^$m " /proc/modules; then
            rmmod "$m" || rc=1
        fi
        modprobe "ec_$m" || {
            log "modprobe host ec_$m failed"
            rc=1
        }
    done
    local name
    name=$(cat "$STATE/nic_name" 2>/dev/null)
    if [ "$(cat "$STATE/nic_up" 2>/dev/null)" = 1 ] && [ -n "$name" ]; then
        ip link set dev "$name" up || log "WARNING: could not set $name up"
    fi
    log "host modules loaded: ec_master '$(loaded_version)' ($(modinfo -n ec_master 2>/dev/null)); modules: $(loaded_ec_modules | xargs)"
    # This image's ethercat tool cannot talk to the host master, so wait for
    # the link on the restored netdev and give the host master time to scan,
    # so that the launcher started next finds the robot.
    local nd t
    nd=$(basename "$(find "/sys/bus/pci/devices/$pci/net" -mindepth 1 -maxdepth 1 2>/dev/null | head -1)" 2>/dev/null)
    if [ -n "$nd" ]; then
        for t in $(seq 30); do
            [ "$(cat "/sys/class/net/$nd/carrier" 2>/dev/null)" = 1 ] && break
            sleep 0.5
        done
        if [ "$(cat "/sys/class/net/$nd/carrier" 2>/dev/null)" = 1 ]; then
            sleep "${EC_HOST_SCAN_WAIT:-3}"
            log "EtherCAT link up on $nd; host master had ${EC_HOST_SCAN_WAIT:-3} s to scan"
        else
            log "EtherCAT link on $nd still down (cabinet off or cable out?)"
        fi
    fi
    placeholder_ensure
    return $rc
}

# The netdev igb creates on rebind is named ethN; host udev renames it to the
# predictable name only if nobody has it up yet, and NetworkManager (or
# ec_generic) usually wins that race. Rename it back ourselves while down.
restore_ifname() {
    local pci=$1 want cur t
    want=$(cat "$STATE/nic_name" 2>/dev/null)
    ifname() { basename "$(find "/sys/bus/pci/devices/$pci/net" -mindepth 1 -maxdepth 1 2>/dev/null | head -1)" 2>/dev/null; }
    for t in $(# give igb + udev up to 2 s (udev renames if it wins)
        seq 20
    ); do
        cur=$(ifname)
        [ -n "$cur" ] && [ "$cur" = "$want" ] && break
        sleep 0.1
    done
    [ -n "$cur" ] || {
        log "WARNING: no netdev for $pci after rebinding igb"
        return 0
    }
    [ -z "$want" ] && {
        log "WARNING: NIC came back as '$cur'; original name unknown (no $STATE)"
        return 0
    }
    for t in 1 2 3 4 5; do
        cur=$(ifname)
        [ "$cur" = "$want" ] && {
            log "NIC $pci back as $want"
            return 0
        }
        { ip link set dev "$cur" down && ip link set dev "$cur" name "$want"; } 2>/dev/null
        sleep 0.2
    done
    log "WARNING: NIC $pci is '$(ifname)', could not rename it back to '$want'"
}

fail_restore() { # fail_restore <pci> <message>
    log "FAILED: $2 -- restoring host modules"
    if restore_host "$1"; then
        die 2 "$2. Host EtherCAT master restored to '$(loaded_version)'; robot software built for '$WANT' cannot use it."
    fi
    die 4 "$2, and restoring the host modules failed too. Reboot the controller to get the host's default EtherCAT master back."
}

# ---------------------------------------------------------------- sync
sync_modules() {
    local cur pci drv dir h
    if status; then
        log "image EtherCAT master already loaded"
        wait_bus_scan
        placeholder_ensure
        return 0
    fi
    cur=$(loaded_version)
    h=$(open_handles)
    if [ "$h" -gt 0 ]; then
        die 3 "EtherCAT master '$cur' is in use ($h open(s) of /dev/EtherCAT0$(
            command -v fuser >/dev/null && fuser /dev/EtherCAT0 2>/dev/null | sed 's/^/, pids visible here:/'
        ));\
 not replacing it. Stop the program using it (other robot container, ethercat tool) and retry."
    fi
    pci=$(nic_pci) || die 1 "no network device with EtherCAT MAC $MAC (MASTER0_DEVICE in $CONF); the container must run with --net=host"
    drv=$(nic_driver "$pci")
    # Never take over a NIC that carries IP traffic
    local n
    for n in /sys/bus/pci/devices/$pci/net/*; do
        [ -e "$n" ] || continue
        n=$(basename "$n")
        # The stock host config gives the EtherCAT port a NetworkManager
        # link-local address (169.254/16, fe80::); only a routable address
        # means the port carries real network traffic.
        if ip -o addr show dev "$n" scope global 2>/dev/null | grep -v ' inet 169\.254\.' | grep -q ' inet6\? '; then
            die 1 "EtherCAT NIC $n ($MAC) has a network address ($(ip -o addr show dev "$n" scope global | awk '{print $4}' | xargs)); refusing to take it over"
        fi
    done
    case "$drv" in igb | "$DEV_MOD" | "") ;; *) die 1 "EtherCAT NIC $pci uses driver '$drv', expected igb" ;; esac
    mkdir -p "$STATE"
    echo "$pci" >"$STATE/nic_pci"
    if [ "$drv" != "$DEV_MOD" ]; then # remember the stock netdev name / admin state for restore
        n=$(basename "$(find "/sys/bus/pci/devices/$pci/net" -mindepth 1 -maxdepth 1 | head -1)")
        echo "$n" >"$STATE/nic_name"
        ip -o link show dev "$n" | grep -q '[<,]UP[,>]' && echo 1 >"$STATE/nic_up" || echo 0 >"$STATE/nic_up"
    fi

    # Modules first: a failed build must not disturb the running host master.
    dir=$(get_modules) || die 2 "no usable EtherCAT modules for kernel $KVER; host EtherCAT master '${cur:-none}' left untouched"
    [ "$(modinfo -F version "$dir/ec_master.ko")" = "$WANT" ] ||
        die 2 "$dir/ec_master.ko is not version '$WANT'; host master left untouched"

    log "replacing ec_master '${cur:-none}' ($(loaded_ec_modules | xargs)) with '$WANT' + $DEV_MOD on $pci ($MAC)"
    local m
    for m in $(loaded_ec_modules | grep -v '^ec_master$'); do
        rmmod "$m" || fail_restore "$pci" "rmmod $m failed"
    done
    if [ -d /sys/module/ec_master ]; then rmmod ec_master || fail_restore "$pci" "rmmod ec_master failed"; fi
    fail_test unload && fail_restore "$pci" "test failure after unload"
    drv=$(nic_driver "$pci")
    if [ -n "$drv" ] && [ "$drv" != "$DEV_MOD" ]; then
        echo "$pci" >"/sys/bus/pci/drivers/$drv/unbind" || fail_restore "$pci" "unbind $pci from $drv failed"
    fi
    fail_test unbind && fail_restore "$pci" "test failure after unbind"
    modprobe -a dca i2c_algo_bit 2>/dev/null || true # ec_igb deps (in-tree)
    fail_test load_master && fail_restore "$pci" "test failure before loading ec_master"
    local pcap=""
    [ -n "$PCAP_SIZE_MB" ] && pcap="pcap_size=$((PCAP_SIZE_MB * 1048576))"
    # shellcheck disable=SC2086
    insmod "$dir/ec_master.ko" main_devices="$MAC" backup_devices="$BACKUP" $pcap ||
        fail_restore "$pci" "insmod $dir/ec_master.ko failed (kernel log: $(dmesg 2>/dev/null | tail -1))"
    fail_test load_device && fail_restore "$pci" "test failure before loading $DEV_MOD"
    insmod "$dir/$DEV_MOD.ko" || fail_restore "$pci" "insmod $dir/$DEV_MOD.ko failed"
    local t
    for t in $(seq $((EC_ATTACH_TIMEOUT * 2))); do
        [ "$(nic_driver "$pci")" = "$DEV_MOD" ] && [ -c /dev/EtherCAT0 ] && master_attached && break
        sleep 0.5
    done
    fail_test attach && fail_restore "$pci" "test failure at attach"
    [ "$(nic_driver "$pci")" = "$DEV_MOD" ] || fail_restore "$pci" "$DEV_MOD did not bind $pci"
    master_attached || fail_restore "$pci" "master did not attach $MAC within ${EC_ATTACH_TIMEOUT} s"
    [ "$(loaded_version)" = "$WANT" ] || fail_restore "$pci" "loaded version '$(loaded_version)' != '$WANT'"
    wait_bus_scan
    placeholder_ensure
    log "OK: ec_master '$WANT' + $DEV_MOD running on $MAC ($pci); host boot default unchanged (reboot returns to it)"
}

[ "$(id -u)" = 0 ] || die 1 "must run as root"
# lock on the host /dev/shm (bind-mounted /dev): shared by all containers
exec 9>"/dev/shm/ec_module_sync.lock" && flock -w 60 9 || die 1 "another ec_module_sync is running"
case "${1:-sync}" in
sync) sync_modules ;;
restore)
    host_stopping && {
        log "host is shutting down; not restoring (the reboot does)"
        exit 0
    }
    h=$(open_handles)
    [ "$h" -gt 0 ] && die 3 "EtherCAT master in use ($h open(s) of /dev/EtherCAT0); not restoring"
    restore_host "$(nic_pci || true)" || die 4 "restore failed; reboot the controller to get the host's default EtherCAT master back"
    log "OK: host EtherCAT master '$(loaded_version)' restored"
    ;;
restore-if-needed)
    host_stopping && {
        log "host is shutting down; not restoring (the reboot does)"
        exit 0
    }
    # only if THIS image's modules are loaded (the watcher after a crash)
    if [ "$(loaded_version)" != "$WANT" ] && ! [ -d "/sys/module/$DEV_MOD" ]; then
        log "host EtherCAT master '$(loaded_version)' already loaded; nothing to restore"
        exit 0
    fi
    h=$(open_handles)
    [ "$h" -gt 0 ] && die 3 "EtherCAT master in use ($h open(s) of /dev/EtherCAT0); not restoring"
    restore_host "$(nic_pci || true)" || die 4 "restore failed; reboot the controller to get the host's default EtherCAT master back"
    log "OK: host EtherCAT master '$(loaded_version)' restored"
    ;;
status) status ;;
*)
    sed -n '2,13p' "$0" | sed 's/^# \?//'
    exit 1
    ;;
esac
