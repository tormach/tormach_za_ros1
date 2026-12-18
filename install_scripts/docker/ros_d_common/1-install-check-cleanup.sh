#!/bin/bash -xe
WANT_ENV="docker-build docker-run"
. $(dirname $0)/../env.sh

cd ros_d_common

###########################
# Install entrypoint
###########################

# The entrypoint shell script adds passwd and group entries for the
# user
cp -a entrypoint.sh /usr/bin/entrypoint

###########################
# Install EtherCAT master module sync
###########################

# Load the image's IgH EtherCAT master kernel modules (in
# /opt/igh-ethercat) at start; see sync_ethercat_modules() in the
# entrypoint
apt-get update
apt-get install -y kmod
cp -a ec_module_sync.sh ec_module_helper.sh /usr/local/sbin/
