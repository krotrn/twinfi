# Arch Linux, started by systemd, with what twinfi's package and the runtime tests need. See run.sh.
FROM archlinux:latest
RUN pacman -Syu --noconfirm --needed \
        networkmanager wpa_supplicant hostapd dnsmasq iw iproute2 iptables nftables \
        openssl python python-jeepney usbutils pciutils bind busybox curl iputils kmod procps-ng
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
