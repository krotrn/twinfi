# Debian, started by systemd, with what twinfi's package and the runtime tests need. See run.sh.
FROM debian:13
# dnsmasq-base: the program without the system service, which would hold port 53. iputils: ping.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        systemd systemd-sysv dbus network-manager wpasupplicant hostapd dnsmasq-base iw iproute2 iptables nftables \
        openssl python3 python3-jeepney python3-gi python3-qrcode gir1.2-gtk-4.0 gir1.2-adw-1 usbutils pciutils \
        bind9-dnsutils busybox ca-certificates curl iputils-ping kmod procps
# Images say no when a package wants to start a service; computers don't.
RUN rm -f /usr/sbin/policy-rc.d
# The lab's interfaces are the tests' own, and the computer's network isn't this container's.
RUN mkdir -p /etc/NetworkManager/conf.d \
    && printf '[keyfile]\nunmanaged-devices=*\n' > /etc/NetworkManager/conf.d/00-none.conf \
    && systemctl enable NetworkManager \
    && systemctl set-default multi-user.target \
    && systemctl mask systemd-udevd.service systemd-networkd.service systemd-networkd.socket systemd-resolved.service \
        getty.target console-getty.service systemd-logind.service \
        systemd-firstboot.service systemd-homed-firstboot.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
