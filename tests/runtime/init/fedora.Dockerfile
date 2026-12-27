# Fedora, started by systemd, with what twinfi's package and the runtime tests need. See run.sh.
FROM fedora:latest
RUN dnf install -y --setopt=install_weak_deps=False \
        systemd dbus-broker NetworkManager NetworkManager-wifi wpa_supplicant hostapd dnsmasq iw iproute iproute-tc \
        iptables-nft nftables openssl python3 python3-jeepney usbutils pciutils hicolor-icon-theme \
        bind-utils busybox curl findutils iputils kmod procps-ng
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
