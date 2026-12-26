# shellcheck shell=bash
# For the scripts beside it: checks that say what they saw, and an end that fails if one did.
failures=0

told() { # told RESULT WHAT
    if [ "$1" = 0 ]; then
        echo "ok    $2"
    else
        echo "FAIL  $2"
        failures=$((failures + 1))
    fi
}

check() { # check WHAT COMMAND...
    local what=$1
    shift
    "$@"
    told $? "$what"
}

wait_for() { # wait_for WHAT SECONDS COMMAND...
    local what=$1 until=$((SECONDS + $2))
    shift 2
    while ! "$@"; do
        if [ "$SECONDS" -ge "$until" ]; then
            told 1 "$what"
            return
        fi
        sleep 0.5
    done
    told 0 "$what"
}

finish() {
    if [ "$failures" -ne 0 ]; then
        echo "$failures failed. The desktop's log:"
        tail -n 60 /tmp/shell.log
        exit 1
    fi
}
