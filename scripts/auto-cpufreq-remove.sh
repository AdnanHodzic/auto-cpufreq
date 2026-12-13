#!/usr/bin/env bash
#
# auto-cpufreq daemon removal script
# reference: https://github.com/AdnanHodzic/auto-cpufreq
# Thanks to https://github.com/errornonamer for openrc fix

SHARE_DIR=/opt/auto-cpufreq/current/share
[ -d "$SHARE_DIR/scripts" ] || SHARE_DIR=/usr/local/share/auto-cpufreq

source_mode=false
check_only=false
state_only=false
health_only=false
for option in "$@"; do
    case "$option" in
      --source) source_mode=true;;
      --check) check_only=true;;
      --state) state_only=true;;
      --health) state_only=true; health_only=true;;
      *) echo "Error: Unknown daemon removal option: $option" >&2; exit 1;;
    esac
done
if $state_only; then
    exec 3>&1 1>&2
fi
if { $check_only || $state_only; } && ! $source_mode; then
    echo "Error: --check, --state and --health require --source."
    exit 1
fi

if $check_only && $state_only; then
    echo "Error: --check cannot be combined with --state or --health."
    exit 1
fi

if ! $state_only; then
  MID="$((`tput cols` / 2))"
  echo
  printf "%0.s─" $(seq $(( (MID-(${#1}/2)-2) / 2 )))
  printf " Running auto-cpufreq daemon removal script "
  printf "%0.s─" $(seq $(( (MID-(${#1}/2)-2) / 2 )))
  echo; echo
fi

# root check
if ((EUID != 0)) && ! { $source_mode && $health_only; }; then
  echo; echo "Must be run as root (i.e: 'sudo $0')."; echo
  exit 1
fi

# A checkout used for recovery need not contain the installed venv. Compare
# definitions against the installed resources or the exact checkout templates,
# including the pre-versioned systemd unit used with /opt/auto-cpufreq/venv.
checkout_scripts="$(dirname "$(readlink -f -- "$0")")"
function service_file_is_managed {
    local target="$1" name="$2" template base active_release
    [ -f "$target" ] && [ ! -L "$target" ] || return 1
    if ! $source_mode; then
      cmp -s -- "$SHARE_DIR/scripts/$name" "$target"
      return $?
    fi
    # Do not use a current link resolving outside the managed releases tree
    # as evidence of ownership for an installed service file.
    active_release="$(readlink -f /opt/auto-cpufreq/current 2>/dev/null)"
    if [ "$(dirname "$active_release")" = /opt/auto-cpufreq/releases ] \
      && [ ! -L /opt/auto-cpufreq ] && [ ! -L /opt/auto-cpufreq/releases ]; then
      template="$active_release/share/scripts/$name"
      [ "$(readlink -f "$template" 2>/dev/null)" = "$template" ] && cmp -s -- "$template" "$target" && return 0
    fi
    template="/usr/local/share/auto-cpufreq/scripts/$name"
    [ "$(readlink -f "$template" 2>/dev/null)" = "$template" ] && cmp -s -- "$template" "$target" && return 0
    cmp -s -- "$checkout_scripts/$name" "$target" && return 0
    if [ "$name" = auto-cpufreq.service ]; then
      # Three historical templates: pre-#739 went online before startup;
      # #975 moved the venv into the current generation.
      for base in /opt/auto-cpufreq /opt/auto-cpufreq/current; do
        cmp -s -- "$target" <(historical_systemd_unit "$base") && return 0
      done
      cmp -s -- "$target" <(historical_systemd_unit /opt/auto-cpufreq | sed '/^Description=/a After=network.target network-online.target') && return 0
    fi
    return 1
}

function historical_systemd_unit {
    local base="$1"
    cat <<EOF
[Unit]
Description=auto-cpufreq - Automatic CPU speed & power optimizer for Linux

[Service]
Type=simple
User=root
WorkingDirectory=$base/venv
Environment=PYTHONPATH=$base
ExecStart=$base/venv/bin/python $base/venv/bin/auto-cpufreq --daemon
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
}

# Check ownership without changing anything. An absent service is success,
# 10 denotes a recognized source deployment, and 1 denotes a conflict.
function source_check_result {
    if $state_only; then
      if [ "$1" = absent ]; then
        printf '%s\n' absent >&3
      elif [ -n "${2:-}" ]; then
        printf '%s\n' "$2" >&3
      else
        echo "Error: Cannot determine or preserve the installed daemon state."
        exit 1
      fi
      exit 0
    fi
    $check_only || return 0
    if [ "$1" = present ]; then exit 10; else exit 0; fi
}

function query_systemd_state {
    local state status=0 key value
    state="$(systemctl show --no-pager -p LoadState -p FragmentPath -p DropInPaths -p ActiveState -p UnitFileState -p SubState auto-cpufreq.service)" || status=$?
    fragment=
    dropins=
    active=
    load_state=
    unit_file_state=
    sub_state=
    while IFS='=' read -r key value; do
      case "$key" in
        FragmentPath) fragment="$value";;
        DropInPaths) dropins="$value";;
        ActiveState) active="$value";;
        LoadState) load_state="$value";;
        UnitFileState) unit_file_state="$value";;
        SubState) sub_state="$value";;
      esac
    done <<< "$state"
    if [ "$status" -ne 0 ] && ! { [ "$load_state" = not-found ] && [ "$active" = inactive ] && [ -z "$fragment" ]; }; then
      return "$status"
    fi
    if [ -z "$active" ] || [ -z "$load_state" ]; then
      echo "Error: Cannot determine systemd service state."
      return 1
    fi
}

# First argument is the init name, second argument is the stop command, third argument is the disable command and the fourth is the "service" path
function auto_cpufreq_remove {
    echo -e "\n* Stopping auto-cpufreq daemon ($1) service"
    [ -z "${2:-}" ] || $2 || return $?
    echo -e "\n* Disabling auto-cpufreq daemon ($1) at boot"
    [ -z "${3:-}" ] || $3 || return $?
    echo -e "\n* Removing auto-cpufreq daemon ($1) unit file"
    rm -f -- "$4" || return $?
}

function directory_contains_only {
    local allowed allowed_name entry
    local directory="$1"
    shift

    for entry in "$directory"/* "$directory"/.[!.]* "$directory"/..?*; do
      [ -e "$entry" ] || [ -L "$entry" ] || continue
      allowed=false
      for allowed_name in "$@"; do
        if [ "${entry##*/}" = "$allowed_name" ]; then
          allowed=true
          break
        fi
      done
      $allowed || return 1
    done
    return 0
}

function runit_service_is_managed {
    local service_dir="$1"

    [ -e "$service_dir" ] || [ -L "$service_dir" ] || return 0
    [ -d "$service_dir" ] && [ ! -L "$service_dir" ] || return 1
    directory_contains_only "$service_dir" run supervise || return 1

    if [ -e "$service_dir/run" ] || [ -L "$service_dir/run" ]; then
      service_file_is_managed "$service_dir/run" auto-cpufreq-runit || return 1
    fi

    [ ! -e "$service_dir/supervise" ] \
      && [ ! -L "$service_dir/supervise" ] \
      || [ -d "$service_dir/supervise" ]
}

function s6_service_is_managed {
    local service_dir="$1"
    local service_file

    [ -e "$service_dir" ] || [ -L "$service_dir" ] || return 0
    [ -d "$service_dir" ] && [ ! -L "$service_dir" ] || return 1
    directory_contains_only "$service_dir" run type || return 1

    for service_file in run type; do
      if [ -e "$service_dir/$service_file" ] \
        || [ -L "$service_dir/$service_file" ]; then
        service_file_is_managed "$service_dir/$service_file" "auto-cpufreq-s6/$service_file" || return 1
      fi
    done
    return 0
}

function openrc_disable {
    local current_membership current_runlevel current_runlevels
    local current_separator current_service delete_status
    local membership runlevel runlevels separator service
    local still_registered

    membership="$(rc-update show)" || return $?
    while read -r service separator runlevels; do
      [ "$service" = "auto-cpufreq" ] && [ "$separator" = "|" ] || continue
      # Remove only memberships that still exist. OpenRC reports failure when
      # asked to delete an already-absent service, which must remain retry-safe.
      for runlevel in $runlevels; do
        rc-update del auto-cpufreq "$runlevel"
        delete_status=$?
        [ "$delete_status" -eq 0 ] && continue

        # Another removal may complete between show and del. Suppress only
        # that completed step; retain real OpenRC failures.
        current_membership="$(rc-update show)" || return $?
        still_registered=false
        while read -r current_service current_separator current_runlevels; do
          [ "$current_service" = "auto-cpufreq" ] \
            && [ "$current_separator" = "|" ] || continue
          for current_runlevel in $current_runlevels; do
            [ "$current_runlevel" = "$runlevel" ] && still_registered=true
          done
        done <<< "$current_membership"
        $still_registered && return "$delete_status"
      done
    done <<< "$membership"
    return 0
}

function state_conflict {
    echo "Error: Cannot preserve $1 daemon state: $2"
    exit 1
}

# Health uses the same ownership and intent query as --state, but rejects
# a service which actually failed even if its requested state is "active".
function report_failed {
    if $health_only; then
      echo "Error: auto-cpufreq ($1) is failing."
      exit 1
    fi
}

# Exit 11 only when the unprivileged health query cannot access a supervisor.
# Ownership conflicts and failed services keep their existing error status.
function supervisor_unavailable {
    if $health_only && ((EUID != 0)); then
      exit 11
    fi
    exit 1
}

function supervisor_query_failed {
    echo "$1" >&2
    case "${1,,}" in
      *"permission denied"*|*"access denied"*|*"operation not permitted"*)
        supervisor_unavailable;;
    esac
    exit 1
}

case "$(ps h -o comm 1)" in
  dinit)
    enabled=disabled
    if $source_mode; then
      for link in /etc/dinit.d/*.d/auto-cpufreq; do
        [ -e "$link" ] || [ -L "$link" ] || continue
        [ "$link" = /etc/dinit.d/boot.d/auto-cpufreq ] && [ -L "$link" ] \
          && [ "$(readlink -m -- "$link")" = /etc/dinit.d/auto-cpufreq ] \
          || state_conflict dinit "custom dependency link: $link"
        enabled=enabled
      done
    fi
    if [ -e /etc/dinit.d/auto-cpufreq ] || [ -L /etc/dinit.d/auto-cpufreq ]; then
      if $source_mode && ! service_file_is_managed /etc/dinit.d/auto-cpufreq auto-cpufreq-dinit; then
        echo "Error: Refusing to remove an unmanaged dinit service."
        exit 1
      fi
      if $state_only; then
        command -v dinitctl >/dev/null || exit 1
        listing="$(LC_ALL=C dinitctl --system list 2>&1)" || supervisor_query_failed "$listing"
        running=inactive
        while IFS= read -r line; do
          case "$line" in
            *" auto-cpufreq"|*" auto-cpufreq "*)
              indicator="${line%% auto-cpufreq*}"
              case "$indicator" in
                *'<<'*|*'>>'*) state_conflict dinit "service is changing state";;
                *'+'*) running=active;;
                *'X'*) report_failed dinit; if [ "$enabled" = enabled ]; then running=active; fi;;
                *'-'*) ;;
                *) state_conflict dinit "unknown service status";;
              esac;;
          esac
        done <<< "$listing"
        # dinitctl enable also starts the service via the active boot service.
        [ "$enabled-$running" != enabled-inactive ] || state_conflict dinit "enabled but stopped"
        source_check_result present "$enabled-$running"
      fi
      source_check_result present
      dinit_disable="dinitctl disable auto-cpufreq"
      if $source_mode && [ ! -e /etc/dinit.d/boot.d/auto-cpufreq ] && [ ! -L /etc/dinit.d/boot.d/auto-cpufreq ]; then
        dinit_disable=""
      fi
      auto_cpufreq_remove "dinit" "dinitctl stop --ignore-unstarted auto-cpufreq" "$dinit_disable" "/etc/dinit.d/auto-cpufreq" || exit $?
    else
      if $source_mode && { [ -e /etc/dinit.d/boot.d/auto-cpufreq ] || [ -L /etc/dinit.d/boot.d/auto-cpufreq ]; }; then
        echo "Error: A dinit enablement link remains without a verifiable service definition. Inspect it before retrying."
        exit 1
      fi
      source_check_result absent
      echo -e "\n* auto-cpufreq dinit service is already removed"
    fi
  ;;
  init)
    if [ -e /etc/init.d/auto-cpufreq ] || [ -L /etc/init.d/auto-cpufreq ]; then
      if $source_mode && ! service_file_is_managed /etc/init.d/auto-cpufreq auto-cpufreq-openrc; then
        echo "Error: Refusing to remove an unmanaged OpenRC service."
        exit 1
      fi
      if $source_mode; then
        enabled=disabled
        for link in /etc/runlevels/*/auto-cpufreq; do
          [ -e "$link" ] || [ -L "$link" ] || continue
          [ "$link" = /etc/runlevels/default/auto-cpufreq ] && [ -L "$link" ] \
            && [ "$(readlink -f -- "$link")" = /etc/init.d/auto-cpufreq ] \
            || state_conflict OpenRC "custom runlevel membership: $link"
          enabled=enabled
        done
        membership="$(rc-update show)" || exit $?
        while read -r service separator runlevels; do
          [ "$service" = auto-cpufreq ] && [ "$separator" = '|' ] || continue
          [ "$enabled" = enabled ] && [ "$runlevels" = default ] \
            || state_conflict OpenRC "custom runlevel membership: $runlevels"
        done <<< "$membership"
      fi
      if $state_only; then
        service_status=0
        rc-service auto-cpufreq status >/dev/null || service_status=$?
        case "$service_status" in
          0) running=active;;
          3) running=inactive;;
          32) report_failed OpenRC; if [ "$enabled" = enabled ]; then running=active; else running=inactive; fi;;
          *) state_conflict OpenRC "unknown status ($service_status)";;
        esac
        source_check_result present "$enabled-$running"
      fi
      source_check_result present
      auto_cpufreq_remove "openrc" "rc-service --ifexists --ifstarted auto-cpufreq stop" "openrc_disable" "/etc/init.d/auto-cpufreq" || exit $?
    else
      if $source_mode; then
        for link in /etc/runlevels/*/auto-cpufreq; do
          if [ -e "$link" ] || [ -L "$link" ]; then
            echo "Error: An OpenRC enablement link remains without a verifiable service definition: $link"
            exit 1
          fi
        done
      fi
      source_check_result absent
      echo -e "\n* auto-cpufreq OpenRC service is already removed"
    fi
  ;;
  runit)
    # First argument is the "sv" path, second argument is the "service" path
    rm_sv() {
      local active_link="$2/service/auto-cpufreq"
      local service_dir="$1/sv/auto-cpufreq"

      # Verify every persistent entry before stopping the service. Refusing an
      # altered definition keeps host-owned runit configuration recoverable.
      if ! runit_service_is_managed "$service_dir"; then
        echo "Error: Refusing to remove an unmanaged runit service path: $service_dir"
        return 1
      fi
      if [ -e "$active_link" ] || [ -L "$active_link" ]; then
        if [ ! -L "$active_link" ] \
          || [ "$(readlink "$active_link")" != "$service_dir" ]; then
          echo "Error: Refusing to remove an unmanaged runit service link: $active_link"
          return 1
        fi
      fi
      if [ -e "$active_link" ] || [ -L "$active_link" ] || [ -d "$service_dir" ]; then
        if $state_only; then
          local status status_code=0
          [ -f "$service_dir/run" ] || state_conflict runit "incomplete service definition"
          if [ -L "$active_link" ]; then
            command -v sv >/dev/null || exit 1
            if $health_only && ((EUID != 0)) && [ -d "$service_dir/supervise" ] \
              && [ ! -x "$service_dir/supervise" ]; then
              supervisor_unavailable
            fi
            status="$(LC_ALL=C sv status "$active_link" 2>&1)" || supervisor_query_failed "$status"
            case "$status" in
              run:*", want down"*|down:*)
                [[ "$status" = down:*", want up"* ]] || state_conflict runit "enabled but stopped"
                report_failed runit;;
              run:*", paused"*|run:*", got TERM"*|run:*", normally down"*)
                state_conflict runit "service is paused, terminating or normally down";;
              run:*) ;;
              *) state_conflict runit "unknown status: $status";;
            esac
            source_check_result present enabled-active
          fi
          if [ -d "$service_dir/supervise" ]; then
            if $health_only && ((EUID != 0)) && [ ! -x "$service_dir/supervise" ]; then
              supervisor_unavailable
            fi
            status="$(LC_ALL=C sv status "$service_dir" 2>&1)" || status_code=$?
            case "${status,,}" in
              *"permission denied"*|*"access denied"*|*"operation not permitted"*)
                supervisor_unavailable;;
            esac
            if [ "$status_code" -eq 0 ] || [[ "$status" != *'runsv not running'* ]]; then
              state_conflict runit "service is still supervised without its enablement link"
            fi
          fi
          source_check_result present disabled-inactive
        fi
        source_check_result present
      else
        source_check_result absent
      fi
      if [ -e "$active_link" ] || [ -L "$active_link" ]; then
        echo -e "\n* Stopping auto-cpufreq daemon (runit) service"
        if [ -d "$service_dir" ]; then
          sv stop "$active_link" || return $?
        fi
        echo -e "\n* Disabling auto-cpufreq daemon (runit) at boot"
        rm -f -- "$active_link" || return $?
      elif [ -d "$service_dir/supervise" ] && sv status "$service_dir" >/dev/null 2>&1; then
        # The active link disappeared before its supervisor exited.
        sv stop "$service_dir" || return $?
      fi
      if [ -d "$service_dir" ]; then
        echo -e "\n* Removing auto-cpufreq daemon (runit) unit file"
        # Remove only entries owned by this service. If another entry appears
        # after validation, rmdir fails instead of recursively deleting it.
        rm -rf -- "$service_dir/supervise" || return $?
        rm -f -- "$service_dir/run" || return $?
        rmdir -- "$service_dir" || return $?
      fi
    }

    if [ -f /etc/os-release ]; then
      . /etc/os-release
      case $ID in
        void) rm_sv /etc /var || exit $?;;
        artix) rm_sv /etc/runit /run/runit || exit $?;;
        *)
          echo -e "\n* Runit init detected but your distro is not supported\n"
          echo -e "\n* Please open an issue on https://github.com/AdnanHodzic/auto-cpufreq\n"
          exit 1
        ;;
      esac
    else
      echo -e "\n* Runit init detected but /etc/os-release is unavailable\n"
      exit 1
    fi
  ;;
  systemd)
    systemd_unit=/etc/systemd/system/auto-cpufreq.service
    systemd_wants=/etc/systemd/system/multi-user.target.wants/auto-cpufreq.service
    owned_unit=false
    owned_link=false
    if [ -e "$systemd_unit" ] || [ -L "$systemd_unit" ]; then
      if ! service_file_is_managed "$systemd_unit" auto-cpufreq.service; then
        echo "Error: Refusing to remove a replaced or unmanaged systemd unit: $systemd_unit"
        exit 1
      fi
      owned_unit=true
    fi
    if $source_mode; then
      # A package-owned or administrator-overridden unit must never be
      # stopped or disabled through the source installer.
      for vendor_unit in /usr/lib/systemd/system/auto-cpufreq.service /lib/systemd/system/auto-cpufreq.service; do
        if [ -e "$vendor_unit" ] || [ -L "$vendor_unit" ]; then
          echo "Error: Found a native systemd unit: $vendor_unit. Remove it with its package manager first."
          exit 1
        fi
      done
      query_systemd_state || exit $?
      if [ -n "$fragment" ] && [ "$fragment" != "$systemd_unit" ]; then
        echo "Error: Refusing to remove or replace a systemd unit managed elsewhere: $fragment"
        exit 1
      fi
      # Fedora and other distributions ship service-wide default drop-ins.
      # Leave these untouched; only per-unit (or dash-prefix) overrides
      # prevent proving this definition is still the one we deployed.
      read -r -a dropin_paths <<< "$dropins"
      for dropin in "${dropin_paths[@]}"; do
        case "$dropin" in
          */service.d/*) ;;
          *) echo "Error: Refusing to remove or replace a systemd unit with administrator drop-ins: $dropin"; exit 1;;
        esac
      done
      if ! $owned_unit && [ -z "$fragment" ] && [ "$load_state" != not-found ]; then
        echo "Error: A systemd unit is loaded without a verifiable source file."
        exit 1
      fi
      if ! $owned_unit && [ "$active" != inactive ] && [ "$active" != failed ]; then
        echo "Error: auto-cpufreq is still running without a verifiable source unit. Stop and inspect it before retrying."
        exit 1
      fi
      if [ -e "$systemd_wants" ] || [ -L "$systemd_wants" ]; then
        if [ ! -L "$systemd_wants" ] || [ "$(readlink -m -- "$systemd_wants")" != "$systemd_unit" ]; then
          echo "Error: Refusing to remove an unmanaged systemd enablement link: $systemd_wants"
          exit 1
        fi
        owned_link=true
      fi
      for link in /etc/systemd/system/*.wants/auto-cpufreq.service /etc/systemd/system/*.requires/auto-cpufreq.service \
        /run/systemd/system/*.wants/auto-cpufreq.service /run/systemd/system/*.requires/auto-cpufreq.service; do
        [ "$link" = "$systemd_wants" ] && continue
        if [ -e "$link" ] || [ -L "$link" ]; then
          echo "Error: Custom auto-cpufreq enablement: $link"
          exit 1
        fi
      done
      # Explicit runtime-only, masked or aliased states are not managed
      # persistent enablement, even during a retry with saved daemon intent.
      case "$unit_file_state" in
        enabled-runtime|linked|linked-runtime|masked|masked-runtime|alias)
          state_conflict systemd "$unit_file_state";;
      esac
      if $owned_unit || $owned_link || [ "$fragment" = "$systemd_unit" ]; then
        if $state_only; then
          # Preserve the persistent enablement and current intent separately.
          # Runtime-only links, masks, aliases and transitional states cannot
          # be reconstructed by the source installer.
          desired_enabled=disabled
          if $owned_link; then desired_enabled=enabled; fi
          if [ "$unit_file_state" != "$desired_enabled" ] \
            && ! { ! $owned_unit && $owned_link && [ -z "$unit_file_state" ]; }; then
            echo "Error: Cannot preserve systemd unit-file state: $unit_file_state"
            exit 1
          fi
          case "$active" in
            active) desired_active=active;;
            inactive) desired_active=inactive;;
            failed)
              report_failed systemd
              if $owned_link; then desired_active=active; else desired_active=inactive; fi;;
            activating)
              if [ "$sub_state" = auto-restart ] && $owned_link; then
                report_failed systemd
                desired_active=active
              else
                echo "Error: auto-cpufreq is changing state. Retry when it settles."
                exit 1
              fi;;
            *) echo "Error: Cannot preserve systemd active state: $active"; exit 1;;
          esac
          source_check_result present "$desired_enabled-$desired_active"
        fi
        source_check_result present
      else
        source_check_result absent
        exit 0
      fi
    fi

    if $owned_unit; then
      # Reset counters while the owned service is still loaded. A new inactive
      # service may not be loaded at all, so reset-failed after deployment
      # would be unreliable. State/check exits above never execute this step.
      if $source_mode && { [ "$active" = failed ] || [ "$active" = active ] \
        || [ "$sub_state" = auto-restart ]; }; then
        systemctl reset-failed auto-cpufreq.service || exit $?
      fi
      echo -e "\n* Stopping auto-cpufreq daemon (systemd) service"
      if ! $source_mode || [ "$load_state" != not-found ] || [ "$active" != inactive ]; then
        systemctl stop auto-cpufreq || exit $?
      fi
      if $source_mode; then
        query_systemd_state || exit $?
        if [ "$active" != inactive ] && [ "$active" != failed ]; then
          echo "Error: auto-cpufreq did not stop; preserving its service definition."
          exit 1
        fi
      fi
      # disable reloads systemd, which may unload the now-inactive unit.
      echo -e "\n* Disabling auto-cpufreq daemon (systemd) at boot"
      systemctl disable auto-cpufreq || exit $?
      echo -e "\n* Removing auto-cpufreq daemon (systemd) unit file"
      rm -f -- "$systemd_unit" || exit $?
    else
      # A retry may see only the original, now-dangling enablement link.
      if $owned_link; then
        if [ "$active" = failed ]; then systemctl reset-failed auto-cpufreq.service || exit $?; fi
        rm -f -- "$systemd_wants" || exit $?
      fi
      echo -e "\n* auto-cpufreq systemd unit is already removed"
    fi

    echo -e "\n* Reloading systemd manager configuration"
    systemctl daemon-reload || exit $?
    if $source_mode; then
      query_systemd_state || exit $?
      if [ "$active" != inactive ] && [ "$active" != failed ]; then
        echo "Error: auto-cpufreq did not stop."
        exit 1
      fi
    fi
  ;;
  s6-svscan)
    s6_service_dir=/etc/s6/sv/auto-cpufreq
    s6_removing_dir=/etc/s6/sv/.auto-cpufreq-removing
    s6_bundle_entry=/etc/s6/adminsv/default/contents.d/auto-cpufreq
    # Use the same stable directory inode as installation; the lock vanishes
    # with the process, while a pending removal survives for the next retry.
    if $health_only && ((EUID != 0)); then
      # Do not require an exclusive lock for an unprivileged read-only query.
      [ -d /etc/s6/sv ] || exit 1
      [ -r /etc/s6/sv ] && [ -x /etc/s6/sv ] || supervisor_unavailable
    else
      exec 8</etc/s6/sv || exit $?
      lock_mode=-n
      $health_only && lock_mode=-sn
      if ! flock "$lock_mode" 8; then
        echo "Error: Cannot lock the s6 source directory; flock is required and no other auto-cpufreq s6 operation may be running."
        exit 1
      fi
    fi
    if ! s6_service_is_managed "$s6_removing_dir"; then
      echo "Error: Inspect the preserved s6 removal directory before retrying: $s6_removing_dir"
      exit 1
    fi
    if { [ -e "$s6_removing_dir" ] || [ -L "$s6_removing_dir" ]; } \
      && { [ -e "$s6_service_dir" ] || [ -L "$s6_service_dir" ]; }; then
      echo "Error: Both an s6 definition and an unfinished removal exist. Preserve and inspect both paths: $s6_service_dir $s6_removing_dir"
      exit 1
    fi
    # Do not remove the bundle membership before proving that the source
    # definition still consists only of files deployed by auto-cpufreq.
    if ! s6_service_is_managed "$s6_service_dir"; then
      echo "Error: Refusing to remove an unmanaged s6 service path: $s6_service_dir"
      exit 1
    fi
    if $source_mode; then
      enabled=disabled
      for entry in /etc/s6/adminsv/*/contents.d/auto-cpufreq; do
        [ -e "$entry" ] || [ -L "$entry" ] || continue
        [ "$entry" = "$s6_bundle_entry" ] && [ -f "$entry" ] && [ ! -L "$entry" ] && [ ! -s "$entry" ] \
          || state_conflict s6 "custom bundle membership: $entry"
        enabled=enabled
      done
    fi
    if [ -d "$s6_service_dir" ] || [ -d "$s6_removing_dir" ] || [ -e "$s6_bundle_entry" ] || [ -L "$s6_bundle_entry" ]; then
      if $state_only; then
        [ ! -d "$s6_removing_dir" ] && [ -f "$s6_service_dir/run" ] && [ -f "$s6_service_dir/type" ] \
          || state_conflict s6 "unfinished lifecycle operation"
        command -v s6-rc >/dev/null || exit 1
        live="$(LC_ALL=C s6-rc -a list 8<&- 2>&1)" || {
          # 111 is a system call failure; 4 is an invalid service database.
          [ "$?" = 111 ] && supervisor_query_failed "$live"
          echo "$live" >&2
          exit 1
        }
        running=inactive
        if grep -qx auto-cpufreq <<< "$live"; then running=active; fi
        source_check_result present "$enabled-$running"
      fi
      source_check_result present
    else
      source_check_result absent
      if $source_mode; then exit 0; fi
    fi
    if [ -e "$s6_bundle_entry" ] || [ -L "$s6_bundle_entry" ]; then
      echo -e "\n* Disabling auto-cpufreq daemon (s6) at boot"
      s6-service delete default auto-cpufreq 8<&- || exit $?
    fi
    if [ -d "$s6_service_dir" ]; then
      echo -e "\n* Removing auto-cpufreq daemon (s6) unit file"
      # Retire the whole definition before deleting any part of it. The s6
      # compiler ignores dot directories, including partially deleted ones.
      # Rename stays on the same filesystem and preserves unexpected entries.
      mv -T -- "$s6_service_dir" "$s6_removing_dir" || exit $?
    fi

    # Retain the pending directory until the database accepts the removal.
    # A crash or failed reload can then be retried without installing anew.
    echo -e "\n* Update daemon service bundle (s6)"
    s6-db-reload 8<&- || exit $?
    if [ -d "$s6_removing_dir" ]; then
      if ! s6_service_is_managed "$s6_removing_dir"; then
        echo "Error: Inspect the preserved s6 removal directory before retrying: $s6_removing_dir"
        exit 1
      fi
      rm -f -- "$s6_removing_dir/run" "$s6_removing_dir/type" || exit $?
      rmdir -- "$s6_removing_dir" || exit $?
    fi
  ;;
  *)
    if $source_mode; then
      found_service=false
      for service_path in /etc/systemd/system/auto-cpufreq.service /etc/dinit.d/auto-cpufreq /etc/init.d/auto-cpufreq /etc/sv/auto-cpufreq /etc/runit/sv/auto-cpufreq /etc/s6/sv/auto-cpufreq /etc/s6/sv/.auto-cpufreq-removing /usr/local/bin/auto-cpufreq-remove; do
        if [ -e "$service_path" ] || [ -L "$service_path" ]; then found_service=true; break; fi
      done
      if ! $found_service; then
        source_check_result absent
        exit 0
      fi
    fi
    echo -e "\n* Unsupported init system detected, could not remove the daemon"
    echo -e "\n* Please open an issue on https://github.com/AdnanHodzic/auto-cpufreq\n"
    exit 1
  ;;
esac
