#!/usr/bin/env bash
# Preserve the host settings changed by a source-installed daemon.
# This must remain usable without the application's virtual environment.

set -u

install_root=/opt/auto-cpufreq
state_dir="$install_root/.power-state"
bluetooth_config=/etc/bluetooth/main.conf
units=(power-profiles-daemon.service tuned-ppd.service tuned.service)

fail() {
    echo "Error: $*" >&2
    exit 1
}

secure_root() {
    local mode
    [ ! -L "$install_root" ] && [ -d "$install_root" ] \
        && [ "$(stat -c %u "$install_root")" = 0 ] || return 1
    mode="$(stat -c %a "$install_root")" || return 1
    (( (8#$mode & 022) == 0 ))
}

secure_state() {
    [ ! -L "$state_dir" ] && [ -d "$state_dir" ] \
        && [ "$(stat -c '%u:%a' "$state_dir")" = 0:700 ]
}

systemd_running() {
    [ "$(ps h -o comm 1)" = systemd ]
}

# systemctl show returns stable property names even when a service is absent.
read_unit() {
    local output key value status
    unit_id= load_state= active_state= file_state=
    output="$(systemctl show -p Id -p LoadState -p ActiveState -p UnitFileState "$1")"
    status=$?
    while IFS='=' read -r key value; do
        case "$key" in
            Id) unit_id="$value";;
            LoadState) load_state="$value";;
            ActiveState) active_state="$value";;
            UnitFileState) file_state="$value";;
        esac
    done <<< "$output"
    [ "$load_state" = not-found ] && return 0
    [ "$status" = 0 ] && [ -n "$unit_id" ] && [ -n "$load_state" ] && [ -n "$active_state" ]
}

read_record() {
    local record="$state_dir/$1" extra
    [ ! -L "$record" ] && [ -f "$record" ] \
        && [ "$(stat -c '%u:%a' "$record")" = 0:600 ] || return 1
    read -r previous phase extra < "$record" || return 1
    case "$previous" in active|inactive|failed) ;; *) return 1;; esac
    case "$phase" in ''|restoring) ;; *) return 1;; esac
    [ -z "$extra" ] && cmp -s "$record" <(printf '%s\n' "$previous${phase:+ $phase}")
}

write_record() {
    local temporary
    temporary="$(mktemp "$install_root/.power-unit.XXXXXXXX")" || return 1
    if ! printf '%s\n' "$2" > "$temporary" || ! mv -T "$temporary" "$state_dir/$1"; then
        rm -f -- "$temporary"
        return 1
    fi
}

disable_unit() {
    local unit="$1" previous phase
    read_unit "$unit" || return 1
    if [ -e "$state_dir/$unit" ] || [ -L "$state_dir/$unit" ]; then
        read_record "$unit" && [ -z "$phase" ] || return 1
        # Migration must not replace the original snapshot or re-mask a
        # service the administrator unmasked. Refuse a competing active unit.
        if [ "$file_state" = masked ]; then
            case "$active_state" in
                active|activating|reloading|deactivating) systemctl stop "$unit" || return 1; return 0;;
            esac
        fi
        case "$active_state" in inactive|failed) return 0;; *) return 1;; esac
    fi
    if [ "$load_state" = not-found ]; then
        case "$active_state" in
            inactive|failed) return 0;;
            *) echo "Error: $unit has no unit file but has not stopped. Inspect it before installing auto-cpufreq." >&2; return 1;;
        esac
    fi

    # An alias of another service can be handled via its canonical name once.
    if [ "$unit_id" != "$unit" ]; then
        case "$unit_id" in
            power-profiles-daemon.service|tuned-ppd.service|tuned.service) return 0;;
            *) echo "Error: Unexpected service alias $unit -> $unit_id." >&2; return 1;;
        esac
    fi
    case "$active_state" in
        active|inactive|failed) ;;
        *) echo "Error: $unit is changing state; try again once it has settled." >&2; return 1;;
    esac
    if [ "$load_state" = masked ] || [[ "$file_state" = masked* ]]; then
        # Do not unmask or start a service that the administrator masked.
        if [ "$active_state" = active ]; then
            echo "Error: $unit is masked but running; stop it before installing auto-cpufreq." >&2
            return 1
        fi
        return 0
    fi
    [ "$load_state" = loaded ] || return 1

    # Record before changing anything so a failed mask/stop or interruption
    # leaves enough information to recover. Masking retains enablement links.
    write_record "$unit" "$active_state" || return 1
    echo "* Temporarily masking $unit"
    systemctl mask "$unit" || return 1
    # It may have been D-Bus activated after the initial snapshot.
    read_unit "$unit" || return 1
    case "$active_state" in
        active|activating|reloading|deactivating) systemctl stop "$unit" || return 1;;
        inactive|failed) ;;
        *) return 1;;
    esac
}

restore_unit() {
    local unit="$1" record previous phase
    record="$state_dir/$unit"
    [ ! -e "$record" ] && [ ! -L "$record" ] && return 0
    read_record "$unit" || return 1

    systemd_running && read_unit "$unit" || return 1
    # Only undo a persistent mask. Honor a runtime mask independently added
    # by an administrator since installation.
    if [ "$file_state" = masked ]; then
        echo "* Restoring $unit"
        # Persist this before unmasking: retry must still start the previously
        # active service if interruption occurs between unmask and start.
        write_record "$unit" "$previous restoring" || return 1
        phase=restoring
        systemctl unmask "$unit" || return 1
        read_unit "$unit" || return 1
    fi
    if [ "$phase" = restoring ] && [ "$previous" = active ] && [ "$active_state" != active ]; then
        if [ "$load_state" = not-found ]; then
            echo "Warning: $unit is no longer installed; skipping restart." >&2
        elif [ "$load_state" = masked ] || [[ "$file_state" = masked* ]]; then
            echo "Warning: $unit remains masked; skipping restart." >&2
        elif [ "$unit_id" != "$unit" ]; then
            echo "Warning: $unit is now an alias for $unit_id; skipping restart." >&2
        else
            systemctl start "$unit" || return 1
        fi
    fi
    rm -f -- "$record"
}

# Replace the contents atomically, with the existing file's mode and labels.
# Never follow a symlink or overwrite edits made since the snapshot.
replace_bluetooth() (
    local expected="$1" replacement="$2" temp
    [ ! -L "$bluetooth_config" ] && [ -f "$bluetooth_config" ] \
        && cmp -s -- "$expected" "$bluetooth_config" || return 1
    temp="$(mktemp "$(dirname "$bluetooth_config")/.auto-cpufreq.XXXXXXXX")" || return 1
    trap 'rm -f -- "$temp"' EXIT
    cp --preserve=all -- "$bluetooth_config" "$temp" \
        && cat "$replacement" > "$temp" \
        && cmp -s -- "$expected" "$bluetooth_config" \
        && mv -T -- "$temp" "$bluetooth_config"
)

disable_bluetooth() (
    command -v bluetoothctl >/dev/null 2>&1 || return 0
    if [ -L "$bluetooth_config" ] || [ ! -f "$bluetooth_config" ]; then
        echo "Warning: Skipping Bluetooth boot settings; inspect $bluetooth_config." >&2
        return 0
    fi
    local temp
    temp="$(mktemp -d "$install_root/.power-bluetooth.XXXXXXXX")" || return 1
    trap 'rm -rf -- "$temp"' EXIT
    cp -- "$bluetooth_config" "$temp/before" || return 1
    # Keep the rest of main.conf intact, including the original comments.
    awk '
        /^[[:space:]]*\[/ {
            if (policy && !configured) print "AutoEnable=false"
            policy = (tolower($0) ~ /^[[:space:]]*\[policy\][[:space:]]*$/)
            if (policy) { seen = 1; configured = 0 }
        }
        policy && /^[[:space:]]*AutoEnable[[:space:]]*=/ {
            if ($0 ~ /^[[:space:]]*AutoEnable[[:space:]]*=[[:space:]]*false[[:space:]]*$/) print
            else print "AutoEnable=false"
            configured = 1
            next
        }
        { print }
        END {
            if (!seen) { print ""; print "[Policy]" }
            if (!seen || (policy && !configured)) print "AutoEnable=false"
        }
    ' "$temp/before" > "$temp/after" || return 1
    cmp -s -- "$temp/before" "$temp/after" && return 0

    mv -T -- "$temp" "$state_dir/bluetooth" || return 1
    echo "* Turn off Bluetooth on boot"
    replace_bluetooth "$state_dir/bluetooth/before" "$state_dir/bluetooth/after"
)

restore_bluetooth() {
    local saved="$state_dir/bluetooth"
    [ ! -e "$saved" ] && [ ! -L "$saved" ] && return 0
    [ ! -L "$saved" ] && [ -d "$saved" ] \
        && [ ! -L "$saved/before" ] && [ -f "$saved/before" ] \
        && [ ! -L "$saved/after" ] && [ -f "$saved/after" ] || return 1
    if [ ! -L "$bluetooth_config" ] && [ -f "$bluetooth_config" ]; then
        if cmp -s -- "$saved/after" "$bluetooth_config"; then
            echo "* Restoring Bluetooth boot settings"
            replace_bluetooth "$saved/after" "$saved/before" || return 1
        elif ! cmp -s -- "$saved/before" "$bluetooth_config"; then
            echo "Warning: $bluetooth_config was edited since installation; leaving it unchanged. Review AutoEnable under [Policy]." >&2
        fi
    else
        echo "Warning: $bluetooth_config changed type or was removed; leaving it unchanged." >&2
    fi
    forget_bluetooth
}

forget_bluetooth() {
    local saved="$state_dir/bluetooth"
    [ ! -e "$saved" ] && [ ! -L "$saved" ] && return 0
    [ ! -L "$saved" ] && [ -d "$saved" ] || return 1
    # Remove the completed record together, so interruption during cleanup
    # cannot leave an incomplete snapshot to be mistaken for a pending edit.
    local retired
    retired="$(mktemp -d "$install_root/.power-restored.XXXXXXXX")" || return 1
    if ! mv -T -- "$saved" "$retired"; then
        rmdir -- "$retired"
        return 1
    fi
    rm -rf -- "$retired"
}

[ "$EUID" = 0 ] || fail "Run this helper as root."
case "${1:-}" in
    disable)
        secure_root || fail "Unmanaged source installation: $install_root"
        if [ -e "$state_dir" ] || [ -L "$state_dir" ]; then
            [ "${2:-}" = --preserve ] && secure_state \
                || fail "Pending power setting changes in $state_dir; remove the daemon before retrying."
        else
            # Even an empty state distinguishes a new deployment from a legacy
            # installation whose original host settings are unknown.
            mkdir -m 700 "$state_dir" && secure_state || fail "Could not create $state_dir"
        fi
        if systemd_running; then
            for unit in "${units[@]}"; do
                disable_unit "$unit" || fail "Could not disable $unit. Restore the recorded settings before retrying."
            done
        fi
        if [ "${2:-}" != --preserve ]; then
            disable_bluetooth || fail "Could not change Bluetooth boot settings."
        fi
        ;;
    forget-bluetooth)
        secure_root || fail "Unmanaged source installation: $install_root"
        if [ -e "$state_dir" ] || [ -L "$state_dir" ]; then
            secure_state && forget_bluetooth || fail "Could not record the explicit Bluetooth preference."
        fi
        ;;
    restore)
        [ ! -L "$install_root" ] || fail "Unmanaged source installation: $install_root"
        if [ ! -e "$state_dir" ] && [ ! -L "$state_dir" ]; then
            echo "Warning: No recorded power settings. If this was a legacy installation, review TuneD, tuned-ppd, power-profiles-daemon and Bluetooth AutoEnable before re-enabling anything." >&2
            exit 0
        fi
        secure_root && secure_state || fail "Unmanaged power setting state: $state_dir"
        # Restore TuneD before its dependent tuned-ppd service.
        for (( i=${#units[@]}-1; i>=0; i-- )); do
            restore_unit "${units[i]}" || fail "Could not restore ${units[i]}; retry removal."
        done
        restore_bluetooth || fail "Could not restore Bluetooth boot settings; retry removal."
        rmdir -- "$state_dir" || fail "Unexpected files in $state_dir; inspect before retrying."
        ;;
    *) fail "Expected disable, restore or forget-bluetooth.";;
esac
