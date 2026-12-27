# openSUSE Tumbleweed, started by systemd, with what twinfi's package and the runtime tests need. See run.sh.
FROM opensuse/tumbleweed
RUN zypper --non-interactive refresh \
    && zypper --non-interactive install --no-recommends \
        systemd dbus-1 NetworkManager NetworkManager-wifi wpa_supplicant hostapd dnsmasq iw iproute2 \
        iptables nftables openssl python3 python3-jeepney usbutils pciutils hicolor-icon-theme \
        bind-utils busybox curl findutils iputils kmod procps
# The lab's interfaces are the tests' own, and the computer's network isn't this container's.
RUN mkdir -p /etc/NetworkManager/conf.d \
    && printf '[keyfile]\nunmanaged-devices=*\n' > /etc/NetworkManager/conf.d/00-none.conf \
    && systemctl enable NetworkManager \
    && systemctl set-default multi-user.target \
    && systemctl mask systemd-udevd.service systemd-networkd.service systemd-networkd.socket systemd-resolved.service \
        getty.target console-getty.service systemd-logind.service \
        systemd-firstboot.service systemd-homed-firstboot.service
STOPSIGNAL SIGRTMIN+3
CMD ["/usr/lib/systemd/systemd"]
