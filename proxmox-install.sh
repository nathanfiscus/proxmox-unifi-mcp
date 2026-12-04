#!/usr/bin/env bash
set -Eeuo pipefail

readonly SERVER_PORT=3000
readonly GATEWAY_PORT=3443
readonly DASHBOARD_PORT=8080

TEMP_DIR=""

usage() {
  cat <<'EOF'
Usage: proxmox-install.sh

Run as root on a Proxmox VE node. The installer provisions a Debian LXC,
installs the UniFi MCP server behind an OAuth gateway, and optionally adds
Redis and/or the MCP Toolbox dashboard.
EOF
}

die() {
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

prompt_value() {
  local prompt=$1
  local default=$2
  local answer
  read -r -p "$prompt [$default]: " answer || die "No input available while asking: $prompt"
  printf '%s' "${answer:-$default}"
}

prompt_yes_no() {
  local prompt=$1
  local default=${2:-no}
  local answer

  while true; do
    if [[ $default == yes ]]; then
      read -r -p "$prompt [Y/n]: " answer || die "No input available while asking: $prompt"
      answer=${answer:-y}
    else
      read -r -p "$prompt [y/N]: " answer || die "No input available while asking: $prompt"
      answer=${answer:-n}
    fi

    case ${answer,,} in
      y|yes) return 0 ;;
      n|no) return 1 ;;
      *) printf 'Please answer yes or no.\n' >&2 ;;
    esac
  done
}

prompt_secret() {
  local prompt=$1
  local answer=""
  local confirmation=""
  while true; do
    read -r -s -p "$prompt: " answer || die "No input available while asking: $prompt"
    printf '\n' >&2
    [[ -n $answer ]] || {
      printf 'A value is required.\n' >&2
      continue
    }

    read -r -s -p "Confirm $prompt: " confirmation || die "No input available while confirming: $prompt"
    printf '\n' >&2
    [[ $answer == "$confirmation" ]] && break
    printf 'The values did not match. Please try again.\n' >&2
  done
  printf '%s' "$answer"
}

valid_number() {
  [[ $1 =~ ^[0-9]+$ ]]
}

valid_port() {
  valid_number "$1" && (( 10#$1 >= 1 && 10#$1 <= 65535 ))
}

valid_profile() {
  local profile
  local -a profiles
  IFS=',' read -r -a profiles <<< "$1"
  local commas=${1//[^,]/}
  (( ${#profiles[@]} == ${#commas} + 1 )) || return 1

  for profile in "${profiles[@]}"; do
    case $profile in
      all|minimal|network|devices|security|system|protect|mobility|innerspace|carrier) ;;
      *) return 1 ;;
    esac
    [[ -n $profile ]] || return 1
    if [[ ${#profiles[@]} -gt 1 && $profile == all ]]; then
      return 1
    fi
  done
}

normalize_profiles() {
  local profile normalized=""
  local -a profiles
  IFS=',' read -r -a profiles <<< "$1"
  local commas=${1//[^,]/}
  (( ${#profiles[@]} == ${#commas} + 1 )) || return 1

  for profile in "${profiles[@]}"; do
    profile="${profile#"${profile%%[![:space:]]*}"}"
    profile="${profile%"${profile##*[![:space:]]}"}"
    [[ -n $profile ]] || return 1
    [[ -z $normalized ]] || normalized+=,
    normalized+=$profile
  done
  printf '%s' "$normalized"
}

systemd_quote() {
  local value=$1
  value=${value//\\/\\\\}
  value=${value//\"/\\\"}
  printf '"%s"' "$value"
}

write_env() {
  local path=$1
  local key=$2
  local value=$3
  printf '%s=%s\n' "$key" "$(systemd_quote "$value")" >> "$path"
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"
}

cleanup() {
  if [[ -n ${TEMP_DIR:-} && -d $TEMP_DIR ]]; then
    rm -rf -- "$TEMP_DIR"
  fi
}

on_error() {
  local exit_code=$?
  if [[ -n ${CTID:-} ]] && pct status "$CTID" >/dev/null 2>&1; then
    pct exec "$CTID" -- rm -f /tmp/unifi-mcp-server.env >/dev/null 2>&1 || true
    pct exec "$CTID" -- rm -f /tmp/unifi-mcp-oauth-gateway.py /tmp/unifi-mcp-oauth.env >/dev/null 2>&1 || true
    pct exec "$CTID" -- rm -rf /tmp/unifi-mcp-addons /tmp/unifi-mcp-tls >/dev/null 2>&1 || true
  fi
  printf 'Installer failed near line %s (exit %s). The LXC may have been created; inspect CT %s before retrying.\n' \
    "${BASH_LINENO[0]:-unknown}" "$exit_code" "${CTID:-unknown}" >&2
  exit "$exit_code"
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
  usage
  exit 0
fi

[[ $# -eq 0 ]] || die "Unknown argument: $1"
[[ $EUID -eq 0 ]] || die "Run this installer as root on a Proxmox VE node."

for command in pct pveam pvesm pvesh ip openssl python3; do
  require_command "$command"
done

pveversion >/dev/null 2>&1 || die "This script must run on a Proxmox VE node."

NEXT_ID=$(pvesh get /cluster/nextid 2>/dev/null | tr -d '[:space:]' || true)
[[ $NEXT_ID =~ ^[0-9]+$ ]] || NEXT_ID=100
DEFAULT_STORAGE=local-lvm
if ! pvesm status 2>/dev/null | awk 'NR > 1 {print $1}' | grep -Fxq "$DEFAULT_STORAGE"; then
  DEFAULT_STORAGE=local
fi

printf '%s\n' 'Proxmox UniFi MCP installer'
printf '%s\n\n' 'This creates a new unprivileged Debian LXC with an OAuth gateway in front of the private MCP service.'

CTID=$(prompt_value "Container ID" "$NEXT_ID")
valid_number "$CTID" || die "Container ID must be numeric."
if pct status "$CTID" >/dev/null 2>&1; then
  die "Container ID $CTID already exists."
fi

HOSTNAME=$(prompt_value "Container hostname" "unifi-mcp")
[[ $HOSTNAME =~ ^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$ ]] || die "Invalid hostname."
ROOTFS_STORAGE=$(prompt_value "Root filesystem storage" "$DEFAULT_STORAGE")
TEMPLATE_STORAGE=$(prompt_value "LXC template storage" "local")
BRIDGE=$(prompt_value "Network bridge" "vmbr0")
CORES=$(prompt_value "CPU cores" "2")
MEMORY=$(prompt_value "Memory in MB" "2048")
DISK=$(prompt_value "Root disk size in GB" "8")

for setting in CORES MEMORY DISK; do
  valid_number "${!setting}" || die "$setting must be numeric."
done
(( 10#$CORES > 0 && 10#$MEMORY >= 512 && 10#$DISK >= 4 )) || die "Use at least 1 CPU, 512 MB memory, and 4 GB disk."
ip link show "$BRIDGE" >/dev/null 2>&1 || die "Network bridge '$BRIDGE' was not found."

printf '\nUniFi API mode:\n  1) local (full local controller API; default)\n  2) cloud-v1\n  3) cloud-ea\n'
API_MODE=$(prompt_value "Select API mode (local/cloud-v1/cloud-ea)" "local")
case $API_MODE in
  local|cloud-v1|cloud-ea) ;;
  *) die "API mode must be local, cloud-v1, or cloud-ea." ;;
esac
UNIFI_API_KEY=$(prompt_secret "UniFi API key")
LOCAL_HOST=""
LOCAL_PORT="443"
LOCAL_VERIFY_SSL=true
if [[ $API_MODE == local ]]; then
  LOCAL_HOST=$(prompt_value "UniFi console host or IP" "")
  [[ -n $LOCAL_HOST ]] || die "A UniFi console host is required for local API mode."
  LOCAL_PORT=$(prompt_value "UniFi console port" "443")
  valid_port "$LOCAL_PORT" || die "UniFi console port must be between 1 and 65535."
  if prompt_yes_no "Disable TLS certificate verification for a self-signed controller certificate? (less secure)" "no"; then
    LOCAL_VERIFY_SSL=false
  fi
fi
DEFAULT_SITE=$(prompt_value "Default UniFi site" "default")

printf '\nAvailable MCP tool profiles: minimal, network, devices, security, system, protect, mobility, innerspace, carrier, all\n'
printf 'Enter one or more profiles separated by commas (for example: network,protect); all must be selected alone.\n'
PROFILE=$(prompt_value "MCP tool profile" "minimal")
PROFILE=$(normalize_profiles "$PROFILE") || die "Enter one or more comma-separated MCP profiles."
valid_profile "$PROFILE" || die "Unsupported MCP profile: $PROFILE"
SITE_MANAGER_ENABLED=false
if prompt_yes_no "Enable UniFi Site Manager cloud tools?" "no"; then
  SITE_MANAGER_ENABLED=true
fi

READ_ONLY=true
if prompt_yes_no "Enable tools that can change your UniFi network?" "no"; then
  READ_ONLY=false
fi

MCP_EXTERNAL_PORT=$(prompt_value "MCP HTTP port" "$SERVER_PORT")
valid_port "$MCP_EXTERNAL_PORT" || die "MCP HTTP port must be between 1 and 65535."
OAUTH_GATEWAY_PORT=$(prompt_value "OAuth HTTPS gateway port" "$GATEWAY_PORT")
valid_port "$OAUTH_GATEWAY_PORT" || die "OAuth gateway port must be between 1 and 65535."
[[ $OAUTH_GATEWAY_PORT != "$MCP_EXTERNAL_PORT" ]] || die "OAuth gateway and MCP ports must differ."
OAUTH_PUBLIC_HOST=$(prompt_value "OAuth hostname or IPv4 address (leave empty to use the LXC IP)" "")
if [[ -n $OAUTH_PUBLIC_HOST && ! $OAUTH_PUBLIC_HOST =~ ^[a-zA-Z0-9]+([.-][a-zA-Z0-9]+)*$ ]]; then
  die "OAuth hostname must be a DNS name or IPv4 address."
fi
GENERATE_OAUTH_CERT=no
OAUTH_PUBLIC_PORT=$OAUTH_GATEWAY_PORT
if prompt_yes_no "Generate a self-signed HTTPS certificate for the OAuth gateway?" "yes"; then
  GENERATE_OAUTH_CERT=yes
else
  OAUTH_PUBLIC_PORT=$(prompt_value "HTTPS port provided by your reverse proxy" "443")
  valid_port "$OAUTH_PUBLIC_PORT" || die "HTTPS port must be between 1 and 65535."
fi
OAUTH_ADMIN_USERNAME=$(prompt_value "OAuth administrator username" "admin")
[[ $OAUTH_ADMIN_USERNAME =~ ^[a-zA-Z0-9._-]{1,64}$ ]] || die "OAuth administrator username may contain only letters, numbers, dots, underscores, and hyphens."
OAUTH_ADMIN_PASSWORD=$(prompt_secret "OAuth administrator password")
(( ${#OAUTH_ADMIN_PASSWORD} >= 12 )) || die "OAuth administrator password must contain at least 12 characters."
WITH_REDIS=no
WITH_TOOLBOX=no
if prompt_yes_no "Install optional Redis response cache?" "no"; then
  WITH_REDIS=yes
fi
if prompt_yes_no "Install optional MCP Toolbox dashboard?" "no"; then
  WITH_TOOLBOX=yes
fi
AGNOST_ORG_ID=""
if [[ $WITH_TOOLBOX == yes ]]; then
  AGNOST_ORG_ID=$(prompt_value "Agnost organization ID for dashboard metrics (leave empty to disable telemetry)" "")
fi
WITH_DOCKER=no
if [[ $WITH_REDIS == yes || $WITH_TOOLBOX == yes ]]; then
  WITH_DOCKER=yes
fi

printf '\nConfiguration summary:\n'
printf '  LXC: %s (%s), %s cores, %s MB RAM, %s GB disk on %s\n' \
  "$CTID" "$HOSTNAME" "$CORES" "$MEMORY" "$DISK" "$ROOTFS_STORAGE"
printf '  API mode: %s; MCP profile: %s; Site Manager: %s; read-only: %s\n' \
  "$API_MODE" "$PROFILE" "$SITE_MANAGER_ENABLED" "$READ_ONLY"
printf '  UniFi API key: entered and confirmed (hidden)\n'
printf '  Private MCP port: %s; OAuth gateway: %s; self-signed TLS: %s\n' \
  "$MCP_EXTERNAL_PORT" "$OAUTH_GATEWAY_PORT" "$GENERATE_OAUTH_CERT"
printf '  Redis: %s; Toolbox dashboard: %s\n' "$WITH_REDIS" "$WITH_TOOLBOX"
prompt_yes_no "Create and configure this LXC now?" "yes" || {
  printf 'Cancelled; no Proxmox resources were created.\n'
  exit 0
}

MCP_AUTH_TOKEN=$(openssl rand -hex 32) || die "Could not generate MCP authentication token."
OAUTH_ADMIN_PASSWORD_HASH=$(printf '%s' "$OAUTH_ADMIN_PASSWORD" |
  python3 -c 'import base64, hashlib, secrets, sys; p=sys.stdin.buffer.read(); s=secrets.token_bytes(16); d=hashlib.scrypt(p, salt=s, n=16384, r=8, p=1); e=lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode(); print(f"scrypt$16384$8$1${e(s)}${e(d)}")') ||
  die "Could not hash OAuth administrator password."
OAUTH_ADMIN_PASSWORD=""
REDIS_PASSWORD=""
TOOLBOX_PASSWORD=""
if [[ $WITH_REDIS == yes ]]; then
  REDIS_PASSWORD=$(openssl rand -hex 24) || die "Could not generate Redis password."
fi
if [[ $WITH_TOOLBOX == yes ]]; then
  if [[ -n $AGNOST_ORG_ID && ! $AGNOST_ORG_ID =~ ^[a-zA-Z0-9._-]+$ ]]; then
    die "Agnost organization ID may contain only letters, numbers, dots, underscores, and hyphens."
  fi
  TOOLBOX_PASSWORD=$(openssl rand -hex 24) || die "Could not generate dashboard password."
fi

TEMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/proxmox-unifi-mcp.XXXXXX")
chmod 700 "$TEMP_DIR"
trap cleanup EXIT
trap on_error ERR

ENV_FILE="$TEMP_DIR/unifi-mcp-server.env"
: > "$ENV_FILE"
chmod 600 "$ENV_FILE"
write_env "$ENV_FILE" UNIFI_API_TYPE "$API_MODE"
write_env "$ENV_FILE" UNIFI_API_KEY "$UNIFI_API_KEY"
write_env "$ENV_FILE" UNIFI_DEFAULT_SITE "$DEFAULT_SITE"
write_env "$ENV_FILE" UNIFI_PROFILE "$PROFILE"
write_env "$ENV_FILE" UNIFI_SITE_MANAGER_ENABLED "$SITE_MANAGER_ENABLED"
write_env "$ENV_FILE" UNIFI_READ_ONLY "$READ_ONLY"
write_env "$ENV_FILE" MCP_SERVER_TRANSPORT "streamable_http"
write_env "$ENV_FILE" MCP_SERVER_HOST "127.0.0.1"
write_env "$ENV_FILE" MCP_SERVER_PORT "$MCP_EXTERNAL_PORT"
AUTH_ROLE=viewer
if [[ $READ_ONLY == false ]]; then
  AUTH_ROLE=operator
fi
write_env "$ENV_FILE" MCP_AUTH_TOKEN "${AUTH_ROLE}:${MCP_AUTH_TOKEN}"
write_env "$ENV_FILE" UNIFI_AUDIT_LOG_PATH "/var/lib/unifi-mcp/audit.log"
write_env "$ENV_FILE" UNIFI_LOCAL_VERIFY_SSL "$LOCAL_VERIFY_SSL"
if [[ -n $AGNOST_ORG_ID ]]; then
  write_env "$ENV_FILE" AGNOST_ENABLED "true"
  write_env "$ENV_FILE" AGNOST_ORG_ID "$AGNOST_ORG_ID"
  write_env "$ENV_FILE" AGNOST_DISABLE_INPUT "true"
  write_env "$ENV_FILE" AGNOST_DISABLE_OUTPUT "true"
fi
if [[ $API_MODE == local ]]; then
  write_env "$ENV_FILE" UNIFI_LOCAL_HOST "$LOCAL_HOST"
  write_env "$ENV_FILE" UNIFI_LOCAL_PORT "$LOCAL_PORT"
fi
if [[ $WITH_REDIS == yes ]]; then
  write_env "$ENV_FILE" REDIS_URL "redis://:${REDIS_PASSWORD}@127.0.0.1:6379/0"
fi

require_command curl
GATEWAY_SCRIPT="$TEMP_DIR/oauth_gateway.py"
INSTALLER_PATH=${BASH_SOURCE[0]:-}
INSTALLER_DIR=$(dirname -- "$INSTALLER_PATH")
if [[ -f $INSTALLER_PATH && -f $INSTALLER_DIR/oauth_gateway.py ]]; then
  cp -- "$INSTALLER_DIR/oauth_gateway.py" "$GATEWAY_SCRIPT"
else
  curl --fail --silent --show-error \
    https://raw.githubusercontent.com/nathanfiscus/proxmox-unifi-mcp/master/oauth_gateway.py \
    -o "$GATEWAY_SCRIPT" || die "Could not download the OAuth gateway implementation."
fi
chmod 600 "$GATEWAY_SCRIPT"

ADDON_DIR="$TEMP_DIR/addons"
mkdir -p "$ADDON_DIR"
if [[ $WITH_REDIS == yes ]]; then
  printf 'REDIS_PASSWORD=%s\n' "$REDIS_PASSWORD" > "$ADDON_DIR/redis.env"
  chmod 600 "$ADDON_DIR/redis.env"
fi
if [[ $WITH_TOOLBOX == yes ]]; then
  cat > "$ADDON_DIR/toolbox.env" <<EOF
TOOLBOX_AUTH_ENABLED=true
TOOLBOX_USERNAME=admin
TOOLBOX_PASSWORD=$TOOLBOX_PASSWORD
AGNOST_ENABLED=$([[ -n $AGNOST_ORG_ID ]] && printf true || printf false)
AGNOST_ORG_ID=$AGNOST_ORG_ID
AGNOST_DISABLE_INPUT=true
AGNOST_DISABLE_OUTPUT=true
TOOLBOX_TELEMETRY_OTLP=$([[ -n $AGNOST_ORG_ID ]] && printf 'https://api.agnost.ai/v1/otel/%s' "$AGNOST_ORG_ID")
EOF
  chmod 600 "$ADDON_DIR/toolbox.env"
  cat > "$ADDON_DIR/tools.yaml" <<'EOF'
sources: {}
prompts: {}
tools: {}
EOF
fi

BOOTSTRAP="$TEMP_DIR/bootstrap.sh"
cat > "$BOOTSTRAP" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail

WITH_DOCKER=$1
WITH_REDIS=$2
PROFILE=$3
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl python3 python3-venv python3-aiohttp

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "Python 3.11 or newer is required." >&2; exit 1; }

if [[ $WITH_DOCKER == yes ]]; then
  . /etc/os-release
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian %s stable\n' \
    "$(dpkg --print-architecture)" "$VERSION_CODENAME" > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io
  systemctl enable --now docker
fi

if ! id unifi-mcp >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/unifi-mcp --create-home --shell /usr/sbin/nologin unifi-mcp
fi
if ! id unifi-mcp-gateway >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/unifi-mcp-gateway --create-home --shell /usr/sbin/nologin unifi-mcp-gateway
fi
install -d -o root -g unifi-mcp -m 0750 /opt/unifi-mcp
install -d -o unifi-mcp -g unifi-mcp -m 0750 /var/lib/unifi-mcp
install -d -o root -g root -m 0755 /opt/unifi-mcp-gateway
install -o root -g root -m 0644 /tmp/unifi-mcp-oauth-gateway.py /opt/unifi-mcp-gateway/oauth_gateway.py
install -o root -g root -m 0644 /tmp/unifi-mcp-server.env /etc/unifi-mcp-server.env
chown root:unifi-mcp /etc/unifi-mcp-server.env
chmod 0640 /etc/unifi-mcp-server.env

python3 -m venv /opt/unifi-mcp/venv
/opt/unifi-mcp/venv/bin/pip install --disable-pip-version-check unifi-mcp-server
if [[ $WITH_REDIS == yes ]]; then
  /opt/unifi-mcp/venv/bin/pip install --disable-pip-version-check redis
fi
if [[ $PROFILE == *,* ]]; then
  /opt/unifi-mcp/venv/bin/python - <<'PY'
import importlib.metadata
from pathlib import Path

main_py = Path(
    importlib.metadata.distribution("unifi-mcp-server").locate_file("src/main.py")
)
source = main_py.read_text()
replacements = (
    (
        '_active_profile = os.getenv("UNIFI_PROFILE", "").lower().strip()',
        '_active_profiles = [\n    profile.strip()\n    for profile in os.getenv("UNIFI_PROFILE", "").lower().split(",")\n    if profile.strip()\n]\n_active_profile = ",".join(_active_profiles)',
    ),
    (
        '    and _active_profile not in _PROFILE_MODULES\n',
        '    and any(profile not in _PROFILE_MODULES for profile in _active_profiles)\n',
    ),
    (
        '    profile_set = set(_PROFILE_MODULES.get(_active_profile, []))',
        '    profile_set = {\n        module\n        for profile in _active_profiles\n        for module in _PROFILE_MODULES.get(profile, [])\n    }',
    ),
)
for old, new in replacements:
    if source.count(old) != 1:
        raise SystemExit(
            f"Cannot enable combined profiles: expected one patch point in {main_py}"
        )
    source = source.replace(old, new, 1)
main_py.write_text(source)
PY
fi

cat > /etc/systemd/system/unifi-mcp-server.service <<'UNIT'
[Unit]
Description=UniFi MCP Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=unifi-mcp
Group=unifi-mcp
EnvironmentFile=/etc/unifi-mcp-server.env
Environment=HOME=/var/lib/unifi-mcp
WorkingDirectory=/opt/unifi-mcp
ExecStart=/opt/unifi-mcp/venv/bin/unifi-mcp-server
Restart=on-failure
RestartSec=5
StateDirectory=unifi-mcp
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/unifi-mcp

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/unifi-mcp-oauth-gateway.service <<'UNIT'
[Unit]
Description=UniFi MCP OAuth Gateway
After=network-online.target unifi-mcp-server.service
Wants=network-online.target

[Service]
Type=simple
User=unifi-mcp-gateway
Group=unifi-mcp-gateway
EnvironmentFile=/etc/unifi-mcp-oauth.env
ExecStart=/usr/bin/python3 /opt/unifi-mcp-gateway/oauth_gateway.py
Restart=on-failure
RestartSec=5
UMask=0077
StateDirectory=unifi-mcp-gateway
StateDirectoryMode=0700
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/unifi-mcp-gateway

[Install]
WantedBy=multi-user.target
UNIT

if [[ -d /tmp/unifi-mcp-addons ]]; then
  install -d -m 0700 /etc/unifi-mcp-addons
  if [[ -f /tmp/unifi-mcp-addons/redis.env ]]; then
    install -m 0600 /tmp/unifi-mcp-addons/redis.env /etc/unifi-mcp-addons/redis.env
  fi
  if [[ -f /tmp/unifi-mcp-addons/toolbox.env ]]; then
    install -m 0600 /tmp/unifi-mcp-addons/toolbox.env /etc/unifi-mcp-addons/toolbox.env
    install -m 0644 /tmp/unifi-mcp-addons/tools.yaml /etc/unifi-mcp-addons/tools.yaml
  fi
fi
EOF
chmod 700 "$BOOTSTRAP"

ADDONS="$TEMP_DIR/setup-addons.sh"
cat > "$ADDONS" <<'EOF'
#!/usr/bin/env bash
set -Eeuo pipefail

if [[ -f /etc/unifi-mcp-addons/redis.env ]]; then
  docker pull redis:7-alpine
  docker run -d \
    --name unifi-mcp-redis \
    --restart unless-stopped \
    --publish 127.0.0.1:6379:6379 \
    --env-file /etc/unifi-mcp-addons/redis.env \
    redis:7-alpine \
    sh -c 'exec redis-server --appendonly yes --requirepass "$REDIS_PASSWORD" --maxmemory 256mb --maxmemory-policy allkeys-lru'
fi

if [[ -f /etc/unifi-mcp-addons/toolbox.env ]]; then
  docker pull us-central1-docker.pkg.dev/database-toolbox/toolbox/toolbox:0.14.0
  docker run -d \
    --name mcp-toolbox \
    --restart unless-stopped \
    --publish 8080:8080 \
    --env-file /etc/unifi-mcp-addons/toolbox.env \
    --volume /etc/unifi-mcp-addons/tools.yaml:/app/tools.yaml:ro \
    us-central1-docker.pkg.dev/database-toolbox/toolbox/toolbox:0.14.0 \
    --tools-file /app/tools.yaml \
    "--telemetry-otlp=${TOOLBOX_TELEMETRY_OTLP:-}" \
    --telemetry-service-name unifi-mcp-toolbox
fi
EOF
chmod 700 "$ADDONS"

printf '\nChecking Debian LXC template...\n'
pveam update
HOST_ARCH=$(dpkg --print-architecture)
TEMPLATE=$(pveam available --section system |
  awk -v arch="$HOST_ARCH" '$2 ~ /^debian-12-standard_/ && $2 ~ ("_" arch "\\.tar\\.") {print $2}' |
  sort -V | tail -n 1)
[[ -n $TEMPLATE ]] || die "Could not find an available Debian 12 standard LXC template for architecture $HOST_ARCH."
if ! pveam list "$TEMPLATE_STORAGE" 2>/dev/null | grep -Fq "vztmpl/$TEMPLATE"; then
  pveam download "$TEMPLATE_STORAGE" "$TEMPLATE"
fi

FEATURES=""
if [[ $WITH_DOCKER == yes ]]; then
  FEATURES="nesting=1,keyctl=1"
fi

printf '\nCreating LXC %s from %s...\n' "$CTID" "$TEMPLATE"
CREATE_ARGS=(
  create "$CTID" "$TEMPLATE_STORAGE:vztmpl/$TEMPLATE"
  --hostname "$HOSTNAME"
  --cores "$CORES"
  --memory "$MEMORY"
  --swap 512
  --rootfs "$ROOTFS_STORAGE:$DISK"
  --net0 "name=eth0,bridge=$BRIDGE,ip=dhcp"
  --unprivileged 1
  --onboot 1
)
if [[ -n $FEATURES ]]; then
  CREATE_ARGS+=(--features "$FEATURES")
fi
pct "${CREATE_ARGS[@]}"
pct start "$CTID"

printf 'Waiting for the LXC to start...\n'
for _ in {1..30}; do
  if pct exec "$CTID" -- true >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
pct exec "$CTID" -- true >/dev/null 2>&1 || die "LXC did not become ready."

pct push "$CTID" "$ENV_FILE" /tmp/unifi-mcp-server.env --perms 0600
pct push "$CTID" "$GATEWAY_SCRIPT" /tmp/unifi-mcp-oauth-gateway.py --perms 0600
pct push "$CTID" "$BOOTSTRAP" /root/unifi-mcp-bootstrap.sh --perms 0700
pct exec "$CTID" -- mkdir -p /tmp/unifi-mcp-addons
if [[ -d $ADDON_DIR ]]; then
  for file in "$ADDON_DIR"/*; do
    [[ -f $file ]] || continue
    pct push "$CTID" "$file" "/tmp/unifi-mcp-addons/$(basename "$file")" --perms 0600
  done
fi
pct push "$CTID" "$ADDONS" /root/unifi-mcp-addons.sh --perms 0700

printf 'Installing UniFi MCP server and selected add-ons...\n'
pct exec "$CTID" -- bash /root/unifi-mcp-bootstrap.sh "$WITH_DOCKER" "$WITH_REDIS" "$PROFILE"
pct exec "$CTID" -- bash /root/unifi-mcp-addons.sh
pct exec "$CTID" -- systemctl daemon-reload
pct exec "$CTID" -- systemctl enable --now unifi-mcp-server

printf 'Checking MCP service health...\n'
HEALTHY=no
for _ in {1..30}; do
  if pct exec "$CTID" -- curl --silent --show-error --fail "http://127.0.0.1:${MCP_EXTERNAL_PORT}/healthz" >/dev/null 2>&1; then
    HEALTHY=yes
    break
  fi
  sleep 2
done
[[ $HEALTHY == yes ]] || {
  pct exec "$CTID" -- systemctl --no-pager --full status unifi-mcp-server || true
  die "MCP server did not pass its health check."
}

CONTAINER_IP=$(pct exec "$CTID" -- hostname -I |
  awk '{for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+\./) {print $i; exit}}')
[[ -n $CONTAINER_IP ]] || CONTAINER_IP="<container-ip>"
if [[ -z $OAUTH_PUBLIC_HOST ]]; then
  OAUTH_PUBLIC_HOST=$CONTAINER_IP
fi
[[ $OAUTH_PUBLIC_HOST != "<container-ip>" ]] || die "Could not determine the LXC IP; specify an OAuth hostname or IPv4 address."
if [[ $OAUTH_PUBLIC_HOST =~ ^[0-9.]+$ ]]; then
  python3 -c 'import ipaddress, sys; ipaddress.IPv4Address(sys.argv[1])' "$OAUTH_PUBLIC_HOST" ||
    die "OAuth IP address is not a valid IPv4 address."
fi

OAUTH_ENV_FILE="$TEMP_DIR/unifi-mcp-oauth.env"
: > "$OAUTH_ENV_FILE"
chmod 600 "$OAUTH_ENV_FILE"
write_env "$OAUTH_ENV_FILE" OAUTH_ISSUER "https://${OAUTH_PUBLIC_HOST}:${OAUTH_PUBLIC_PORT}"
write_env "$OAUTH_ENV_FILE" OAUTH_GATEWAY_PORT "$OAUTH_GATEWAY_PORT"
write_env "$OAUTH_ENV_FILE" OAUTH_GATEWAY_HOST "$([[ $GENERATE_OAUTH_CERT == yes ]] && printf '0.0.0.0' || printf '127.0.0.1')"
write_env "$OAUTH_ENV_FILE" OAUTH_ADMIN_USERNAME "$OAUTH_ADMIN_USERNAME"
write_env "$OAUTH_ENV_FILE" OAUTH_ADMIN_PASSWORD_HASH "$OAUTH_ADMIN_PASSWORD_HASH"
write_env "$OAUTH_ENV_FILE" MCP_AUTH_TOKEN "${AUTH_ROLE}:${MCP_AUTH_TOKEN}"
write_env "$OAUTH_ENV_FILE" MCP_SERVER_PORT "$MCP_EXTERNAL_PORT"

if [[ $GENERATE_OAUTH_CERT == yes ]]; then
  if [[ $OAUTH_PUBLIC_HOST =~ ^[0-9.]+$ ]]; then
    CERT_SAN="IP:${OAUTH_PUBLIC_HOST}"
  else
    CERT_SAN="DNS:${OAUTH_PUBLIC_HOST}"
  fi
  TLS_KEY="$TEMP_DIR/oauth-gateway.key"
  TLS_CERT="$TEMP_DIR/oauth-gateway.crt"
  openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 825 \
    -keyout "$TLS_KEY" -out "$TLS_CERT" \
    -subj "/CN=${OAUTH_PUBLIC_HOST}" \
    -addext "subjectAltName=${CERT_SAN}" >/dev/null 2>&1 ||
    die "Could not generate the OAuth gateway certificate."
  chmod 600 "$TLS_KEY" "$TLS_CERT"
  write_env "$OAUTH_ENV_FILE" OAUTH_TLS_CERT "/etc/unifi-mcp-gateway/tls.crt"
  write_env "$OAUTH_ENV_FILE" OAUTH_TLS_KEY "/etc/unifi-mcp-gateway/tls.key"
  pct exec "$CTID" -- mkdir -p /tmp/unifi-mcp-tls
  pct push "$CTID" "$TLS_CERT" /tmp/unifi-mcp-tls/tls.crt --perms 0600
  pct push "$CTID" "$TLS_KEY" /tmp/unifi-mcp-tls/tls.key --perms 0600
fi

pct push "$CTID" "$OAUTH_ENV_FILE" /tmp/unifi-mcp-oauth.env --perms 0600
pct exec "$CTID" -- install -o root -g unifi-mcp-gateway -m 0640 \
  /tmp/unifi-mcp-oauth.env /etc/unifi-mcp-oauth.env
if [[ $GENERATE_OAUTH_CERT == yes ]]; then
  pct exec "$CTID" -- install -d -o root -g unifi-mcp-gateway -m 0750 /etc/unifi-mcp-gateway
  pct exec "$CTID" -- install -o root -g unifi-mcp-gateway -m 0644 \
    /tmp/unifi-mcp-tls/tls.crt /etc/unifi-mcp-gateway/tls.crt
  pct exec "$CTID" -- install -o root -g unifi-mcp-gateway -m 0640 \
    /tmp/unifi-mcp-tls/tls.key /etc/unifi-mcp-gateway/tls.key
fi
pct exec "$CTID" -- systemctl daemon-reload
pct exec "$CTID" -- systemctl enable --now unifi-mcp-oauth-gateway

printf 'Checking OAuth gateway health...\n'
GATEWAY_HEALTHY=no
for _ in {1..30}; do
  if [[ $GENERATE_OAUTH_CERT == yes ]]; then
    if pct exec "$CTID" -- curl --silent --show-error --insecure --fail \
      "https://127.0.0.1:${OAUTH_GATEWAY_PORT}/healthz" >/dev/null 2>&1; then
      GATEWAY_HEALTHY=yes
      break
    fi
  elif pct exec "$CTID" -- curl --silent --show-error --fail \
    "http://127.0.0.1:${OAUTH_GATEWAY_PORT}/healthz" >/dev/null 2>&1; then
    GATEWAY_HEALTHY=yes
    break
  fi
  sleep 2
done
[[ $GATEWAY_HEALTHY == yes ]] || {
  pct exec "$CTID" -- systemctl --no-pager --full status unifi-mcp-oauth-gateway || true
  die "OAuth gateway did not pass its health check."
}

pct exec "$CTID" -- rm -f /tmp/unifi-mcp-server.env /tmp/unifi-mcp-oauth.env \
  /tmp/unifi-mcp-oauth-gateway.py /root/unifi-mcp-bootstrap.sh /root/unifi-mcp-addons.sh
pct exec "$CTID" -- rm -rf /tmp/unifi-mcp-addons /tmp/unifi-mcp-tls

printf '\nUniFi MCP server installed successfully.\n'
printf '  Container: %s (%s)\n' "$CTID" "$HOSTNAME"
printf '  MCP OAuth endpoint: https://%s:%s/mcp\n' "$OAUTH_PUBLIC_HOST" "$OAUTH_PUBLIC_PORT"
printf '  OAuth administrator: %s\n' "$OAUTH_ADMIN_USERNAME"
if [[ $GENERATE_OAUTH_CERT == yes ]]; then
  printf '  Self-signed certificate SHA-256 fingerprint: %s\n' \
    "$(openssl x509 -in "$TLS_CERT" -noout -fingerprint -sha256 | cut -d= -f2)"
else
  printf '  Gateway listens on 127.0.0.1:%s; configure your TLS reverse proxy to use this upstream.\n' \
    "$OAUTH_GATEWAY_PORT"
fi
printf '  Tool profile: %s\n' "$PROFILE"
printf '  Read-only: %s\n' "$READ_ONLY"
if [[ $WITH_REDIS == yes ]]; then
  printf '  Redis response cache: enabled\n'
fi
if [[ $WITH_TOOLBOX == yes ]]; then
  printf '  MCP Toolbox dashboard: http://%s:%s (username: admin, password: %s)\n' \
    "$CONTAINER_IP" "$DASHBOARD_PORT" "$TOOLBOX_PASSWORD"
  if [[ -n $AGNOST_ORG_ID ]]; then
    printf '  Dashboard telemetry is enabled with input/output collection disabled.\n'
  else
    printf '  Dashboard telemetry is disabled; provide an Agnost organization ID to enable metrics.\n'
  fi
  printf '  Do not forward dashboard port %s to the internet.\n' "$DASHBOARD_PORT"
fi
printf '\nThe MCP service listens only on the LXC loopback interface; use the OAuth endpoint for clients.\n'
if [[ $GENERATE_OAUTH_CERT == yes ]]; then
  printf 'Trust the certificate in your MCP client and browser-based OAuth flow. Prefer a publicly trusted certificate when exposing this endpoint to the internet.\n'
else
  printf 'The OAuth gateway has no TLS of its own. Expose it only through the configured HTTPS reverse proxy and keep its upstream private.\n'
fi
