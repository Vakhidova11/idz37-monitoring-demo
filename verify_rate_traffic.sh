#!/bin/bash
# Use an SSH wrapper for the Debian agent VM, with remote project ~/idz37.
set -euo pipefail
wrapper=${1:?pass an executable SSH wrapper for the VM}
test -x "$wrapper"
since=$("$wrapper" 'date +%s')
printf 'Test start (VM Unix time): %s\n' "$since"
printf 'Enp0s2 RX workload: SSH upload of 8 MiB\n'
dd if=/dev/zero bs=1M count=8 status=none | "$wrapper" 'wc -c'
sleep 5
printf 'Enp0s2 TX workload: SSH download of 8 MiB\n'
"$wrapper" 'dd if=/dev/zero bs=1M count=8 status=none' | wc -c
sleep 5
printf 'Block-device workload, 32 MiB direct write and read\n'
# shellcheck disable=SC2016 # Expansion is performed on the Debian VM.
"$wrapper" 'set -e; df -h /var/tmp; findmnt -no SOURCE /var/tmp || findmnt -no SOURCE /; file=$(mktemp /var/tmp/idz-rate.XXXXXX); trap "rm -f -- \"$file\"" EXIT; dd if=/dev/zero of="$file" bs=1M count=32 oflag=direct conv=fsync; sleep 6; dd if="$file" of=/dev/null bs=1M iflag=direct; sleep 6'
"$wrapper" "cd ~/idz37; python3 -u verify_rates.py $since"
