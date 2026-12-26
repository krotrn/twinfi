# Void Linux, started by its own init (runit), with what twinfi and the runtime tests need. See run.sh.
FROM ghcr.io/void-linux/void-glibc-full:latest
RUN xbps-install -Syu xbps && xbps-install -Syu \
    && xbps-install -y dbus NetworkManager wpa_supplicant hostapd dnsmasq iw iproute2 iptables nftables \
        openssl python3-jeepney bash busybox curl findutils iputils kmod procps-ng python3 \
    && ln -s /etc/sv/dbus /etc/sv/NetworkManager /etc/runit/runsvdir/default/
# The lab's interfaces are the tests' own, and the computer's network isn't this container's.
RUN mkdir -p /etc/NetworkManager/conf.d \
    && printf '[keyfile]\nunmanaged-devices=*\n' > /etc/NetworkManager/conf.d/00-none.conf
CMD ["/sbin/init"]
