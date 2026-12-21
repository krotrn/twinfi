#!/bin/sh
# busybox udhcpc's script for the runtime tests' phones: writes the lease to
# $TWINFI_RT_LEASE as KEY=VALUE lines and leaves the interface to the test.
case "$1" in
    bound | renew)
        {
            echo "ip=${ip:-}"
            echo "subnet=${subnet:-}"
            echo "router=${router:-}"
            echo "dns=${dns:-}"
        } >"$TWINFI_RT_LEASE.tmp"
        mv "$TWINFI_RT_LEASE.tmp" "$TWINFI_RT_LEASE"
        ;;
esac
exit 0
