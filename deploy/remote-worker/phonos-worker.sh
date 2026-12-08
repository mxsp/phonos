#!/bin/sh
# Phonos Local Remote Worker - setup and control (Linux / macOS).
#
# Lets the Phonos Model Library deploy models onto this machine. Needs Docker and Python 3.9+.
#
#   sh phonos-worker.sh setup              install, pair with Phonos, start in the background
#   sh phonos-worker.sh start|stop|restart
#   sh phonos-worker.sh status             pairing, process, port, certificate
#   sh phonos-worker.sh logs [-f]
#   sh phonos-worker.sh autostart on|off   start with the machine (systemd / launchd / cron)
#   sh phonos-worker.sh update             fetch the latest worker from Phonos and restart
#   sh phonos-worker.sh tunnel on|off|status   link over the internet through a Cloudflare Tunnel
#   sh phonos-worker.sh reset              forget the pairing (pair again with setup)
#   sh phonos-worker.sh uninstall [--purge-models]
#
# Options: --server URL   --port N (default 2377)   --name NAME   --foreground   --yes
#          --tunnel quick|named   --tunnel-hostname HOST   --tunnel-token TOKEN   --no-lan | --lan
# A tunnel needs your explicit, typed confirmation once, and Phonos must allow internet workers.
# Everything lives in ~/.phonos-worker (override with PHONOS_WORKER_HOME).
set -u

PHONOS_URL_DEFAULT="__PHONOS_URL__"   # filled in when this script is downloaded from Phonos
WH="${PHONOS_WORKER_HOME:-$HOME/.phonos-worker}"
VENV="$WH/venv"
PY="$VENV/bin/python"
WORKER="$WH/phonos_local_worker.py"
CONF="$WH/worker.conf"
LOG="$WH/worker.log"
PIDF="$WH/worker.pid"
UNIT=phonos-worker
SCRIPT_PATH=$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")

say()  { printf '%s\n' "$*"; }
warn() { printf 'phonos-worker: %s\n' "$*" >&2; }
die()  { warn "$*"; exit 1; }

# ------------------------------------------------------------------ config (worker.conf: KEY=value lines)
SERVER="" PORT="" NAME="" TUNNEL="" TUNNEL_HOSTNAME="" TUNNEL_TOKEN="" NO_LAN=""
load_conf() {
    [ -f "$CONF" ] || return 0
    while IFS='=' read -r k v; do
        case "$k" in
            SERVER) SERVER=${SERVER:-$v} ;;
            PORT) PORT=${PORT:-$v} ;;
            NAME) NAME=${NAME:-$v} ;;
            TUNNEL) TUNNEL=${TUNNEL:-$v} ;;
            TUNNEL_HOSTNAME) TUNNEL_HOSTNAME=${TUNNEL_HOSTNAME:-$v} ;;
            TUNNEL_TOKEN) TUNNEL_TOKEN=${TUNNEL_TOKEN:-$v} ;;
            NO_LAN) NO_LAN=${NO_LAN:-$v} ;;
        esac
    done < "$CONF"
}
save_conf() {  # 0600: may hold the named tunnel's token
    umask 077
    {
        printf 'SERVER=%s\n' "$SERVER"; printf 'PORT=%s\n' "$PORT"; printf 'NAME=%s\n' "$NAME"
        printf 'TUNNEL=%s\n' "$TUNNEL"; printf 'TUNNEL_HOSTNAME=%s\n' "$TUNNEL_HOSTNAME"
        printf 'TUNNEL_TOKEN=%s\n' "$TUNNEL_TOKEN"; printf 'NO_LAN=%s\n' "$NO_LAN"
    } > "$CONF"
}

# ------------------------------------------------------------------ arguments
CMD="${1:-help}"
[ $# -gt 0 ] && shift
FOREGROUND=0 YES=0 FOLLOW=0 PURGE=0 ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --server) SERVER="${2:-}"; shift ;;
        --server=*) SERVER="${1#*=}" ;;
        --port) PORT="${2:-}"; shift ;;
        --port=*) PORT="${1#*=}" ;;
        --name) NAME="${2:-}"; shift ;;
        --name=*) NAME="${1#*=}" ;;
        --foreground) FOREGROUND=1 ;;
        --yes|-y) YES=1 ;;
        -f|--follow) FOLLOW=1 ;;
        --purge-models) PURGE=1 ;;
        --tunnel) TUNNEL="${2:-}"; shift ;;
        --tunnel=*) TUNNEL="${1#*=}" ;;
        --tunnel-hostname) TUNNEL_HOSTNAME="${2:-}"; shift ;;
        --tunnel-token) TUNNEL_TOKEN="${2:-}"; shift ;;
        --no-lan) NO_LAN=1 ;;
        --lan) NO_LAN=0 ;;
        -h|--help) CMD=help ;;
        -*) die "unknown option $1 (see: sh $0 help)" ;;
        *) ARG="$1" ;;
    esac
    shift
done
load_conf
case "$PHONOS_URL_DEFAULT" in __*) PHONOS_URL_DEFAULT="" ;; esac
SERVER=${SERVER:-$PHONOS_URL_DEFAULT}
SERVER=${SERVER%/}
PORT=${PORT:-2377}
NAME=${NAME:-$(hostname 2>/dev/null || echo worker)}
NAME=$(printf '%s' "$NAME" | tr -d '"\\`$\n' | cut -c1-80)
TUNNEL=${TUNNEL:-off}
NO_LAN=${NO_LAN:-0}
case "$PORT" in *[!0-9]*|"") die "--port must be a number" ;; esac
case "$TUNNEL" in off|quick|named) ;; *) die "--tunnel must be quick, named or off" ;; esac
case "$TUNNEL_HOSTNAME" in *[!A-Za-z0-9.-]*) die "--tunnel-hostname must be a plain host name" ;; esac

# ------------------------------------------------------------------ helpers
worker_cmd() {  # worker_cmd run|exec|bg [extra args...]: runs the worker with this machine's settings
    _mode=$1; shift
    set -- --port "$PORT" --name "$NAME" --state-dir "$WH" "$@"
    [ -n "$SERVER" ] && set -- "$@" --server "$SERVER"
    if [ "$TUNNEL" != off ]; then
        set -- "$@" --tunnel "$TUNNEL" --allow-internet
        [ -n "$TUNNEL_HOSTNAME" ] && set -- "$@" --tunnel-hostname "$TUNNEL_HOSTNAME"
    fi
    [ "$NO_LAN" = 1 ] && set -- "$@" --no-lan
    # the token goes through the environment, never the command line (visible in ps)
    if [ -n "$TUNNEL_TOKEN" ]; then PHONOS_TUNNEL_TOKEN="$TUNNEL_TOKEN"; export PHONOS_TUNNEL_TOKEN; fi
    case "$_mode" in
        exec) exec "$PY" -u "$WORKER" "$@" ;;
        bg) nohup "$PY" -u "$WORKER" "$@" --log-file "$LOG" </dev/null >/dev/null 2>&1 &
            echo $! > "$PIDF" ;;
        *) "$PY" -u "$WORKER" "$@" ;;
    esac
}
run_worker() { worker_cmd run "$@"; }
pid_running() {
    [ -f "$PIDF" ] || return 1
    _pid=$(cat "$PIDF" 2>/dev/null)
    [ -n "$_pid" ] && kill -0 "$_pid" 2>/dev/null
}
is_paired() { [ -x "$PY" ] && [ -f "$WORKER" ] && "$PY" "$WORKER" --state-dir "$WH" --status >/dev/null 2>&1; }
fetch() {  # fetch URL FILE
    if command -v curl >/dev/null 2>&1; then curl -fsSL "$1" -o "$2"
    elif command -v wget >/dev/null 2>&1; then wget -q "$1" -O "$2"
    else "$(find_python)" -c 'import sys,urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$1" "$2"
    fi
}
find_python() {
    for p in python3 python3.13 python3.12 python3.11 python3.10 python3.9 python; do
        if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
            command -v "$p"; return 0
        fi
    done
    return 1
}
uses_systemd() { [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; }
sysctl_cmd() { if [ "$(id -u)" = 0 ]; then systemctl "$@"; else systemctl --user "$@"; fi; }
unit_file() {
    if [ "$(id -u)" = 0 ]; then echo "/etc/systemd/system/$UNIT.service"; else echo "$HOME/.config/systemd/user/$UNIT.service"; fi
}
service_active() { uses_systemd && [ -f "$(unit_file)" ] && sysctl_cmd is-active --quiet "$UNIT"; }
plist() { echo "$HOME/Library/LaunchAgents/de.phonos.worker.plist"; }

check_docker() {
    if command -v docker >/dev/null 2>&1; then
        if docker info >/dev/null 2>&1; then return 0; fi
        warn "Docker is installed but not reachable (is it running, and may $(id -un) use it? Try: sudo usermod -aG docker $(id -un), then log in again)."
        return 1
    fi
    for s in /var/run/docker.sock "$HOME/.docker/run/docker.sock"; do [ -S "$s" ] && return 0; done
    warn "Docker was not found. Install Docker Engine (Linux) or Docker Desktop (macOS) first: https://docs.docker.com/get-docker/"
    return 1
}

# ------------------------------------------------------------------ commands
cmd_setup() {
    say "== Phonos Local Remote Worker setup =="
    py=$(find_python) || die "Python 3.9 or newer is needed (python3). Install it with your package manager, then run setup again."
    say "Python: $py ($("$py" -c 'import platform; print(platform.python_version())'))"
    check_docker || exit 1
    say "Docker: $(docker version --format '{{.Server.Version}}' 2>/dev/null || echo reachable)"
    mkdir -p "$WH" && chmod 700 "$WH"

    if [ ! -x "$PY" ]; then
        say "Creating a private Python environment in $VENV"
        "$py" -m venv "$VENV" 2>/dev/null || die "Could not create a virtual environment. On Debian/Ubuntu install the 'python3-venv' package, then run setup again."
    fi
    "$PY" -m pip install --quiet --disable-pip-version-check --upgrade cryptography \
        || die "Installing the 'cryptography' package failed (see the pip output above)."

    get_worker_script || exit 1
    if [ "$TUNNEL" != off ]; then
        check_tunnel_settings
        ensure_cloudflared || exit 1
    fi

    if is_paired; then
        say "Already paired:"
        "$PY" "$WORKER" --state-dir "$WH" --status
        # a newly chosen tunnel still needs its one-time confirmation (asked by the worker)
        [ "$TUNNEL" != off ] && { run_worker --pair-only || die "The internet link was not confirmed."; }
    else
        say ""
        say "Pairing: confirm the code in Phonos -> Server Settings -> Model Library -> Machines in your network."
        [ "$TUNNEL" != off ] && say "(Over the internet, Phonos must allow it: Model Library -> 'Allow remote workers over the internet'.)"
        run_worker --pair-only || die "Pairing did not complete."
    fi
    # remember the server it is paired with, so background starts never need to scan
    paired_url=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("server_url",""))' "$WH/state.json" 2>/dev/null)
    SERVER=${paired_url:-$SERVER}
    save_conf
    cmd_start
    say ""
    say "Done. This machine is a deploy target in the Phonos Model Library."
    say "Start it with the machine:   sh $SCRIPT_PATH autostart on"
    say "Status / logs:               sh $SCRIPT_PATH status | logs"
}

get_worker_script() {
    here=$(dirname "$SCRIPT_PATH")
    if [ -f "$here/phonos_local_worker.py" ] && [ "$here" != "$WH" ]; then
        cp "$here/phonos_local_worker.py" "$WORKER.new"
    elif [ -f "$here/../../phonos_local_worker.py" ]; then  # running from a Phonos checkout
        cp "$here/../../phonos_local_worker.py" "$WORKER.new"
    elif [ -n "$SERVER" ]; then
        say "Downloading the worker from $SERVER"
        fetch "$SERVER/api/remote-workers/v1/script" "$WORKER.new" || { warn "Download from $SERVER failed."; return 1; }
    elif [ -f "$WORKER" ]; then
        return 0
    else
        warn "Where is Phonos? Run again with --server http://<phonos-ip>:5041"
        return 1
    fi
    grep -q "Phonos Local Remote Worker" "$WORKER.new" 2>/dev/null || { rm -f "$WORKER.new"; warn "The downloaded file is not the Phonos worker."; return 1; }
    mv "$WORKER.new" "$WORKER"
    # keep a copy of this control script next to the worker
    [ "$SCRIPT_PATH" != "$WH/phonos-worker.sh" ] && cp "$SCRIPT_PATH" "$WH/phonos-worker.sh" 2>/dev/null
    chmod 600 "$WORKER"
    return 0
}

require_installed() {
    [ -x "$PY" ] && [ -f "$WORKER" ] || die "Not set up yet. Run: sh $0 setup --server http://<phonos-ip>:5041"
}

cmd_start() {
    require_installed
    if service_active || pid_running; then say "Already running."; return 0; fi
    if ! is_paired; then
        [ -t 0 ] || die "Not paired yet. Run 'sh $0 setup' in a terminal to pair."
        say "Not paired yet; pairing first."
        run_worker --pair-only || die "Pairing did not complete."
    fi
    if [ "$FOREGROUND" = 1 ]; then
        worker_cmd exec
    fi
    if uses_systemd && [ -f "$(unit_file)" ]; then
        sysctl_cmd start "$UNIT" && say "Started ($UNIT service)."
        return 0
    fi
    if [ "$(uname)" = Darwin ] && [ -f "$(plist)" ]; then
        launchctl load -w "$(plist)" 2>/dev/null; say "Started (launchd)."; return 0
    fi
    worker_cmd bg
    sleep 3
    if pid_running; then
        say "Started in the background (pid $(cat "$PIDF"), port $PORT). Log: $LOG"
    else
        warn "The worker exited right away. Last log lines:"
        tail -n 15 "$LOG" >&2
        rm -f "$PIDF"
        return 1
    fi
}

cmd_stop() {
    stopped=0
    if service_active; then sysctl_cmd stop "$UNIT" && stopped=1; fi
    if [ "$(uname)" = Darwin ] && [ -f "$(plist)" ] && launchctl list 2>/dev/null | grep -q de.phonos.worker; then
        launchctl unload "$(plist)" 2>/dev/null && stopped=1
    fi
    if pid_running; then
        pid=$(cat "$PIDF")
        kill "$pid" 2>/dev/null
        i=0
        while kill -0 "$pid" 2>/dev/null && [ $i -lt 20 ]; do sleep 0.5; i=$((i + 1)); done
        kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null
        stopped=1
    fi
    rm -f "$PIDF"
    if [ $stopped = 1 ]; then say "Stopped."; else say "Not running."; fi
}

cmd_status() {
    if [ ! -x "$PY" ] || [ ! -f "$WORKER" ]; then say "Not set up. Run: sh $0 setup"; return 1; fi
    "$PY" "$WORKER" --state-dir "$WH" --status
    paired=$?
    if service_active; then say "Process: running ($UNIT service)"
    elif pid_running; then say "Process: running (pid $(cat "$PIDF"))"
    else say "Process: not running"
    fi
    if command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | grep -q ":$PORT "; then say "Port $PORT: listening"
    elif command -v netstat >/dev/null 2>&1 && netstat -ltn 2>/dev/null | grep -q ":$PORT "; then say "Port $PORT: listening"
    fi
    if uses_systemd && [ -f "$(unit_file)" ]; then say "Autostart: on (systemd: $(unit_file))"
    elif [ "$(uname)" = Darwin ] && [ -f "$(plist)" ]; then say "Autostart: on (launchd)"
    elif crontab -l 2>/dev/null | grep -q 'phonos-worker.sh start'; then say "Autostart: on (cron @reboot)"
    else say "Autostart: off"
    fi
    if [ "$TUNNEL" != off ]; then
        addr=$(tunnel_address)
        say "Tunnel: $TUNNEL · ${addr:-address not known yet}$([ "$NO_LAN" = 1 ] && echo ' · not listening on the LAN')"
    else
        say "Tunnel: off (local network only)"
    fi
    say "Data: $WH"
    return $paired
}

cmd_logs() {
    if uses_systemd && [ -f "$(unit_file)" ]; then
        if [ "$(id -u)" = 0 ]; then j="journalctl -u $UNIT"; else j="journalctl --user -u $UNIT"; fi
        if [ "$FOLLOW" = 1 ]; then $j -f; else $j -n 50 --no-pager; fi
        return
    fi
    [ -f "$LOG" ] || { say "No log yet ($LOG)."; return 0; }
    if [ "$FOLLOW" = 1 ]; then tail -n 50 -f "$LOG"; else tail -n 50 "$LOG"; fi
}

cmd_autostart() {
    require_installed
    case "$ARG" in
        on) ;;
        off) ;;
        *) die "usage: sh $0 autostart on|off" ;;
    esac
    if uses_systemd; then
        uf=$(unit_file)
        if [ "$ARG" = on ]; then
            was_running=0; pid_running && was_running=1 && cmd_stop >/dev/null
            mkdir -p "$(dirname "$uf")"
            target=default.target; [ "$(id -u)" = 0 ] && target=multi-user.target
            {
                echo "[Unit]"
                echo "Description=Phonos Local Remote Worker"
                echo "After=network-online.target docker.service"
                echo "Wants=network-online.target"
                echo ""
                echo "[Service]"
                # through this script, so the settings (and a tunnel token) stay in worker.conf (0600)
                echo "ExecStart=/bin/sh \"$WH/phonos-worker.sh\" run"
                echo "Restart=on-failure"
                echo "RestartSec=15"
                echo ""
                echo "[Install]"
                echo "WantedBy=$target"
            } > "$uf"
            sysctl_cmd daemon-reload
            sysctl_cmd enable --now "$UNIT" && say "Autostart on: $uf"
            if [ "$(id -u)" != 0 ]; then
                say "Note: so it also runs while you are logged out, run once: sudo loginctl enable-linger $(id -un)"
            fi
        else
            sysctl_cmd disable --now "$UNIT" 2>/dev/null
            rm -f "$uf"; sysctl_cmd daemon-reload
            say "Autostart off (worker stopped; 'start' runs it in the background again)."
        fi
        return
    fi
    if [ "$(uname)" = Darwin ]; then
        pf=$(plist)
        if [ "$ARG" = on ]; then
            pid_running && cmd_stop >/dev/null
            mkdir -p "$(dirname "$pf")"
            {
                echo '<?xml version="1.0" encoding="UTF-8"?>'
                echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
                echo '<plist version="1.0"><dict>'
                echo '<key>Label</key><string>de.phonos.worker</string>'
                echo '<key>ProgramArguments</key><array>'
                printf '%s\n' /bin/sh "$WH/phonos-worker.sh" run |
                    sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/.*/<string>&<\/string>/'
                echo '</array>'
                printf '<key>StandardOutPath</key><string>%s</string><key>StandardErrorPath</key><string>%s</string>\n' "$LOG" "$LOG"
                echo '<key>RunAtLoad</key><true/><key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>'
                echo '</dict></plist>'
            } > "$pf"
            launchctl load -w "$pf" && say "Autostart on: $pf"
        else
            launchctl unload -w "$pf" 2>/dev/null; rm -f "$pf"; say "Autostart off."
        fi
        return
    fi
    # no systemd / launchd (e.g. Alpine, WSL): cron @reboot
    command -v crontab >/dev/null 2>&1 || die "No systemd, launchd or cron found; start the worker from your init system with: sh $WH/phonos-worker.sh start"
    line="@reboot sh $WH/phonos-worker.sh start >/dev/null 2>&1"
    if [ "$ARG" = on ]; then
        (crontab -l 2>/dev/null | grep -v 'phonos-worker.sh start'; echo "$line") | crontab - && say "Autostart on (cron @reboot). Make sure crond runs at boot."
    else
        crontab -l 2>/dev/null | grep -v 'phonos-worker.sh start' | crontab - && say "Autostart off."
    fi
}

# ------------------------------------------------------------------ Cloudflare Tunnel
check_tunnel_settings() {
    if [ "$TUNNEL" = named ]; then
        [ -n "$TUNNEL_HOSTNAME" ] || die "--tunnel named needs --tunnel-hostname (the public host routed to http://localhost:$((PORT + 1)))"
        if [ -z "$TUNNEL_TOKEN" ]; then
            [ -t 0 ] || die "--tunnel named needs --tunnel-token (from the Cloudflare dashboard)"
            printf 'Tunnel token (from the Cloudflare dashboard, not shown): '
            stty -echo 2>/dev/null; read -r TUNNEL_TOKEN; stty echo 2>/dev/null; echo
            [ -n "$TUNNEL_TOKEN" ] || die "No token given."
        fi
    fi
}

ensure_cloudflared() {
    [ -x "$WH/bin/cloudflared" ] && return 0
    command -v cloudflared >/dev/null 2>&1 && return 0
    case "$(uname -m)" in
        x86_64|amd64) a=amd64 ;; aarch64|arm64) a=arm64 ;; armv7l|armv6l) a=arm ;; i386|i686) a=386 ;;
        *) warn "No cloudflared build for $(uname -m); install it yourself: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"; return 1 ;;
    esac
    base=https://github.com/cloudflare/cloudflared/releases/latest/download
    case "$(uname -s)" in
        Linux) url="$base/cloudflared-linux-$a" ;;
        Darwin) url="$base/cloudflared-darwin-$a.tgz" ;;
        *) warn "Install cloudflared yourself for $(uname -s)."; return 1 ;;
    esac
    confirm "cloudflared is needed for the tunnel. Download the official Cloudflare release ($url) into $WH/bin?"
    mkdir -p "$WH/bin"
    case "$url" in
        *.tgz) fetch "$url" "$WH/bin/cloudflared.tgz" && tar -xzf "$WH/bin/cloudflared.tgz" -C "$WH/bin" && rm -f "$WH/bin/cloudflared.tgz" ;;
        *) fetch "$url" "$WH/bin/cloudflared.new" && mv "$WH/bin/cloudflared.new" "$WH/bin/cloudflared" ;;
    esac || { warn "Downloading cloudflared failed."; return 1; }
    chmod 755 "$WH/bin/cloudflared"
    if ! "$WH/bin/cloudflared" --version >/dev/null 2>&1; then
        rm -f "$WH/bin/cloudflared"; warn "The downloaded cloudflared does not run on this machine."; return 1
    fi
    say "Installed $("$WH/bin/cloudflared" --version 2>&1 | head -n 1)"
}

tunnel_address() {  # last address a quick tunnel reported, or the named host
    if [ "$TUNNEL" = named ]; then echo "https://$TUNNEL_HOSTNAME"; return; fi
    { cat "$LOG" 2>/dev/null; } | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -n 1
}

cmd_tunnel() {
    require_installed
    was=0; { service_active || pid_running; } && was=1
    case "$ARG" in
        on)
            [ "$TUNNEL" = off ] && TUNNEL=quick
            check_tunnel_settings
            ensure_cloudflared || exit 1
            say "Opening an internet link needs your confirmation (asked once by the worker)."
            run_worker --pair-only || die "The internet link was not confirmed; nothing changed."
            save_conf
            say "Tunnel: $TUNNEL$([ "$TUNNEL" = named ] && echo " ($TUNNEL_HOSTNAME)")."
            say "Phonos must allow it too: Model Library -> Machines in your network -> 'Allow remote workers over the internet'."
            if [ $was = 1 ]; then cmd_stop >/dev/null; cmd_start; else say "Start the worker with: sh $0 start"; fi
            ;;
        off)
            TUNNEL=off TUNNEL_HOSTNAME="" TUNNEL_TOKEN="" NO_LAN=0
            rm -f "$WH/internet-consent.json"
            save_conf
            say "Tunnel off, the internet confirmation is withdrawn. The worker is reachable on your local network only."
            if [ $was = 1 ]; then cmd_stop >/dev/null; cmd_start; fi
            ;;
        status|"")
            if [ "$TUNNEL" = off ]; then say "Tunnel: off (local network only)"; return 0; fi
            say "Tunnel: $TUNNEL$([ -n "$TUNNEL_HOSTNAME" ] && echo " · $TUNNEL_HOSTNAME")$([ "$NO_LAN" = 1 ] && echo ' · not listening on the LAN')"
            if [ -f "$WH/internet-consent.json" ]; then say "Internet link confirmed: yes"; else say "Internet link confirmed: no (run: sh $0 tunnel on)"; fi
            addr=$(tunnel_address); say "Address: ${addr:-not known yet}"
            if [ -x "$WH/bin/cloudflared" ] || command -v cloudflared >/dev/null 2>&1; then say "cloudflared: installed"; else say "cloudflared: missing"; fi
            ;;
        *) die "usage: sh $0 tunnel on|off|status [--tunnel quick|named --tunnel-hostname HOST --tunnel-token TOKEN --no-lan]" ;;
    esac
}

cmd_update() {
    require_installed
    was=0; { service_active || pid_running; } && was=1
    "$PY" -m pip install --quiet --disable-pip-version-check --upgrade cryptography
    get_worker_script || exit 1
    say "Worker updated."
    if [ $was = 1 ]; then cmd_stop >/dev/null; cmd_start; fi
}

confirm() {
    [ "$YES" = 1 ] && return 0
    [ -t 0 ] || die "$1 Re-run with --yes to confirm."
    printf '%s [y/N] ' "$1"
    read -r ans
    case "$ans" in y|Y|yes|YES) return 0 ;; *) say "Cancelled."; exit 1 ;; esac
}

cmd_reset() {
    require_installed
    confirm "Forget the pairing with Phonos on this machine?"
    cmd_stop >/dev/null
    rm -f "$WH/state.json"
    say "Pairing forgotten. Remove the machine in Phonos (Model Library -> Machines) if it is still listed,"
    say "then pair again with: sh $0 setup"
}

cmd_uninstall() {
    if [ "$PURGE" = 1 ]; then
        confirm "Uninstall the worker AND delete every Phonos model container and its downloaded weights on this machine?"
    else
        confirm "Uninstall the worker (model containers and weights stay; add --purge-models to delete them)?"
    fi
    cmd_stop >/dev/null
    ARG=off
    if uses_systemd && [ -f "$(unit_file)" ]; then cmd_autostart >/dev/null 2>&1; fi
    if [ "$(uname)" = Darwin ] && [ -f "$(plist)" ]; then cmd_autostart >/dev/null 2>&1; fi
    if command -v crontab >/dev/null 2>&1 && crontab -l 2>/dev/null | grep -q 'phonos-worker.sh start'; then
        crontab -l 2>/dev/null | grep -v 'phonos-worker.sh start' | crontab -
    fi
    if [ "$PURGE" = 1 ] && command -v docker >/dev/null 2>&1; then
        ids=$(docker ps -aq --filter label=phonos.model)
        [ -n "$ids" ] && docker rm -f $ids >/dev/null && say "Removed model containers."
        vols=$(docker volume ls -q | grep '^phonos-model-' || true)
        [ -n "$vols" ] && docker volume rm $vols >/dev/null && say "Removed model weights volumes."
        imgs=$(docker images -q 'phonos/model-*' | sort -u)
        [ -n "$imgs" ] && docker rmi -f $imgs >/dev/null 2>&1 && say "Removed model images."
    fi
    rm -rf "$WH"
    say "Uninstalled. Remove the machine in Phonos (Model Library -> Machines) as well."
}

cmd_help() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

case "$CMD" in
    setup|install) cmd_setup ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    restart) cmd_stop >/dev/null; cmd_start ;;
    status) cmd_status ;;
    logs|log) cmd_logs ;;
    autostart) cmd_autostart ;;
    update) cmd_update ;;
    tunnel) cmd_tunnel ;;
    run) require_installed; worker_cmd exec ;;  # used by systemd / launchd: worker in the foreground
    reset) cmd_reset ;;
    uninstall) cmd_uninstall ;;
    help|*) cmd_help ;;
esac
