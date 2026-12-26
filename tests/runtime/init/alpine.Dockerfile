# Alpine, started by its own init (OpenRC), with what twinfi and the runtime tests need. See run.sh.
FROM alpine:latest
RUN apk add --no-cache openrc dbus networkmanager networkmanager-wifi networkmanager-cli wpa_supplicant \
        hostapd dnsmasq iw iproute2 iptables nftables openssl py3-jeepney pm-utils \
        bash coreutils curl findutils kmod procps python3 \
    && rc-update add dbus default \
    && rc-update add networkmanager default
# The lab's interfaces are the tests' own, and the computer's network isn't this container's.
RUN printf '[keyfile]\nunmanaged-devices=*\n' > /etc/NetworkManager/conf.d/00-none.conf
CMD ["/sbin/init"]
