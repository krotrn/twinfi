#!/usr/bin/env bash
# Lists twinfi's files on this computer but for its settings, usage history and log, which an
# uninstall keeps: the same before an install and after the uninstall.
set -euo pipefail

sudo find /etc /usr /opt -xdev \( -iname '*twinfi*' -o -iname '*apsta*' \) \
    -not -path '/etc/twinfi*' -not -path '/etc/netns/*' -not -path '/usr/src/*' \
    -not -path '*/9?-twinfi-runtime*.conf' | sort
