#!/bin/sh
# Immutable tunnel-agent bundle bootstrap. Tunnel lanes never download binaries.
set -eu
: "${TUNNEL_AGENT_API:=https://tunnel-api.mehrnet.com/api}"
if [ -z "${TUNNEL_AGENT_CAPSULE:-}" ]; then
  : "${TUNNEL_AGENT_ENROLLMENT:?set TUNNEL_AGENT_ENROLLMENT from TunnelOwnersBot}"
fi
ROOT="${TUNNEL_AGENT_ROOT:-/opt/tunnel-agent}"
ETC_DIR="${TUNNEL_AGENT_ETC_DIR:-/etc/tunnel-agent}"
STATE_DIR="${TUNNEL_AGENT_STATE_DIR:-/opt/tunnel-agent/state}"
SERVICE_NAME="${TUNNEL_AGENT_SERVICE_NAME:-tunnel-agent}"
INSTANCE="${TUNNEL_AGENT_INSTANCE:-}"
AGENT_ROOT=$ROOT
AGENT_ETC=$ETC_DIR
AGENT_STATE=$STATE_DIR
INSTANCE_MOUNTS=
if [ -n "$INSTANCE" ]; then
  case "$INSTANCE" in
    default|*[!a-z0-9-]*|-*|*-) echo "invalid tunnel-agent instance name" >&2; exit 1 ;;
  esac
  if [ "${#INSTANCE}" -gt 40 ] || [ -n "${TUNNEL_AGENT_ROOT:-}${TUNNEL_AGENT_ETC_DIR:-}${TUNNEL_AGENT_STATE_DIR:-}${TUNNEL_AGENT_SERVICE_NAME:-}" ]; then
    echo "instance mode cannot use custom path or service overrides" >&2
    exit 1
  fi
  ROOT="/opt/tunnel-agent-instances/$INSTANCE"
  ETC_DIR="/etc/tunnel-agent-instances/$INSTANCE"
  STATE_DIR="$ROOT/state"
  SERVICE_NAME="tunnel-agent@$INSTANCE"
  INSTANCE_MOUNTS="BindPaths=$ROOT:$AGENT_ROOT $ETC_DIR:$AGENT_ETC"
fi
CAPSULE_PUBLIC_KEY='59O+lw4EIergZadHvVPK4RW688eIfIupFEBf0cdcTkc='
if [ "$(id -u)" -ne 0 ]; then
  echo "run the bootstrap as root (for example: curl ... | sudo sh)" >&2
  exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "tunnel-agent bootstrap currently requires a systemd Linux host" >&2
  exit 1
fi
case "$(uname -m)" in
  x86_64|amd64) architecture=amd64 ;;
  aarch64|arm64) architecture=arm64 ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac

case "$TUNNEL_AGENT_API" in
  https://*) ;;
  *) echo "TUNNEL_AGENT_API must use HTTPS" >&2; exit 1 ;;
esac

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT HUP INT TERM

fetch_to() {
  fetch_url=$1
  fetch_destination=$2
  if command -v curl >/dev/null 2>&1; then
    curl --fail --location --silent --show-error --output "$fetch_destination" "$fetch_url"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$fetch_destination" "$fetch_url"
  else
    echo "curl or wget is required for bootstrap" >&2
    return 127
  fi
}

post_to() {
  url=$1
  payload=$2
  destination=$3
  accept=${4:-application/json}
  if command -v curl >/dev/null 2>&1; then
    curl --fail --silent --show-error --request POST \
      --header 'content-type: application/json' \
      --header "accept: $accept" \
      --data "$payload" \
      --output "$destination" "$url"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$destination" \
      --header='content-type: application/json' \
      --header="accept: $accept" \
      --post-data="$payload" "$url"
  else
    echo "curl or wget is required for bootstrap" >&2
    return 127
  fi
}

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    echo "sha256sum or shasum is required for bootstrap" >&2
    return 127
  fi
}

file_bytes() {
  wc -c < "$1" | tr -d '[:space:]'
}

safe_chunk_name() {
  case "$1" in
    ''|*/*|*..*|*[!A-Za-z0-9._+-]*) return 1 ;;
    *) return 0 ;;
  esac
}

safe_bundle_url() {
  case "$1" in
    https://*) ;;
    # This domestic mirror is HTTP-only. Its manifest and every downloaded
    # chunk remain bound to the signed capsule's archive SHA-256.
    http://dl.mehr-mir.ir/*) ;;
    *) return 1 ;;
  esac
  case "$1" in
    *[[:space:],\\]*|*'#'*) return 1 ;;
    *) return 0 ;;
  esac
}

base62_number() {
  text=$1 number=0
  while [ -n "$text" ]; do
    character=${text%"${text#?}"}; text=${text#?}
    case "$character" in
      [0-9]) digit=$character ;;
      [A-Z]) digit=$(( $(printf '%d' "'$character") - 55 )) ;;
      [a-z]) digit=$(( $(printf '%d' "'$character") - 61 )) ;;
      *) return 1 ;;
    esac
    number=$((number * 62 + digit))
  done
  printf '%s\n' "$number"
}

decode_capsule() {
  encoded=${1#ta1}; output=$2
  [ "${#encoded}" -ge 5 ] && [ $(( (${#encoded} - 5) % 7 )) -eq 0 ] || return 1
  length=$(base62_number "$(printf '%s' "$encoded" | cut -c 1-5)") || return 1
  [ "$length" -gt 0 ] && [ "$length" -le 32768 ] || return 1
  body=$(printf '%s' "$encoded" | cut -c 6-); raw="$output.raw"; : > "$raw"
  while [ -n "$body" ]; do
    block=${body%"${body#???????}"}; body=${body#???????}
    value=$(base62_number "$block") || return 1
    [ "$value" -le 1099511627775 ] || return 1
    for shift in 32 24 16 8 0; do
      byte=$(( (value >> shift) & 255 )); octal=$(printf '%03o' "$byte")
      printf '%b' "\\$octal" >> "$raw"
    done
  done
  [ "$(file_bytes "$raw")" -ge "$length" ] || return 1
  dd if="$raw" of="$output" bs=1 count="$length" 2>/dev/null
}

base64_url_decode() {
  value=$1 output=$2; value=$(printf '%s' "$value" | tr '_-' '/+')
  case $((${#value} % 4)) in 0) ;; 2) value="${value}==" ;; 3) value="${value}=" ;; *) return 1;; esac
  printf '%s' "$value" | base64 -d > "$output"
}

json_string() {
  sed -n "s/.*\"$1\":\"\\([^\"]*\\)\".*/\\1/p" "$2" | sed -n '1p'
}

prepare_capsule() {
  case "$TUNNEL_AGENT_CAPSULE" in ta1*) ;; *) echo "bootstrap capsule has an invalid prefix" >&2; exit 1;; esac
  envelope="$tmpdir/capsule-envelope"; payload="$tmpdir/capsule-payload"; signature="$tmpdir/capsule-signature"
  decode_capsule "$TUNNEL_AGENT_CAPSULE" "$envelope" || { echo "bootstrap capsule cannot be decoded" >&2; exit 1; }
  payload_b64=$(json_string p "$envelope"); signature_b64=$(json_string s "$envelope")
  if ! base64_url_decode "$payload_b64" "$payload" || ! base64_url_decode "$signature_b64" "$signature"; then
    echo "bootstrap capsule is malformed" >&2
    exit 1
  fi
  cat > "$tmpdir/capsule-public.pem" <<EOF
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA${CAPSULE_PUBLIC_KEY}
-----END PUBLIC KEY-----
EOF
  openssl pkeyutl -verify -pubin -inkey "$tmpdir/capsule-public.pem" -rawin -in "$payload" -sigfile "$signature" >/dev/null 2>&1 || { echo "bootstrap capsule signature is invalid" >&2; exit 1; }
  capsule_node_id=$(json_string n "$payload"); capsule_revision=$(sed -n 's/.*"i":\([0-9][0-9]*\).*/\1/p' "$payload" | sed -n '1p'); capsule_version=$(sed -n 's/.*"v":\([0-9][0-9]*\).*/\1/p' "$payload" | sed -n '1p')
  case "$capsule_version:$capsule_node_id:$capsule_revision" in 1:????????-????-????-????-????????????:*) ;; *) echo "bootstrap capsule payload is invalid" >&2; exit 1;; esac
  case "$architecture" in
    amd64) bundle_version=$(json_string xv "$payload"); bundle_sha256=$(json_string xh "$payload"); bundle_urls=$(json_string xu "$payload") ;;
    arm64) bundle_version=$(json_string av "$payload"); bundle_sha256=$(json_string ah "$payload"); bundle_urls=$(json_string au "$payload") ;;
  esac
  [ -n "$bundle_urls" ] || { echo "bootstrap capsule has no bundle mirror" >&2; exit 1; }
}

bundle_complete() {
  bundle_path=$1
  [ -x "$bundle_path/bin/tunnel-agent" ] && [ -x "$bundle_path/hpnssh/bin/hpnssh" ] && \
    [ -x "$bundle_path/hpnssh/sbin/hpnsshd" ] && [ -x "$bundle_path/bin/wstunnel" ] && \
    [ -x "$bundle_path/bin/rathole" ] && [ -x "$bundle_path/lb/tunnel-lb2" ] && \
    [ -x "$bundle_path/lb/lb-health.py" ] && [ -f "$bundle_path/lb/lb_health_lib.py" ] && \
    [ -x "$bundle_path/lb/export-lb-telemetry.py" ] && [ -x "$bundle_path/lb/tunnel-soak.py" ]
}

is_chunk_manifest() {
  case "$(sed -n '1p' "$1")" in
    TUNNEL_AGENT_BUNDLE_PARTS=1|TUNNEL_AGENT_BUNDLE_PARTS=2) return 0 ;;
    *) return 1 ;;
  esac
}

download_chunked_bundle() {
  source_url=$1
  manifest=$2
  destination=$3
  expected_sha=$4
  source_base=${source_url%/*}
  manifest_format=''
  manifest_sha=''
  manifest_bytes=''
  part_count=0
  seen_names="$tmpdir/chunk-names"

  safe_bundle_url "$source_base" || { echo "chunked bundle has an unsafe base URL" >&2; return 1; }

  : > "$destination"
  : > "$seen_names"
  first_line=true
  while IFS= read -r line || [ -n "$line" ]; do
    if [ "$first_line" = true ]; then
      case "$line" in
        TUNNEL_AGENT_BUNDLE_PARTS=1) manifest_format=1 ;;
        TUNNEL_AGENT_BUNDLE_PARTS=2) manifest_format=2 ;;
        *) return 1 ;;
      esac
      first_line=false
      continue
    fi
    case "$line" in
      ARCHIVE_SHA256=*)
        [ -z "$manifest_sha" ] || { echo "duplicate archive SHA in chunk manifest" >&2; return 1; }
        manifest_sha=${line#ARCHIVE_SHA256=}
        ;;
      ARCHIVE_BYTES=*)
        [ -z "$manifest_bytes" ] || { echo "duplicate archive size in chunk manifest" >&2; return 1; }
        manifest_bytes=${line#ARCHIVE_BYTES=}
        ;;
      PART\ *)
        fields=${line#PART }
        part_sha=${fields%% *}
        [ "$part_sha" != "$fields" ] || { echo "invalid chunk manifest part" >&2; return 1; }
        fields=${fields#* }
        part_bytes=${fields%% *}
        [ "$part_bytes" != "$fields" ] || { echo "invalid chunk manifest part" >&2; return 1; }
        part_source=${fields#* }
        case "$part_source" in *[[:space:]]*) echo "invalid chunk source" >&2; return 1;; esac
        if [ "${#part_sha}" -ne 64 ] || ! printf '%s' "$part_sha" | grep -Eq '^[0-9a-f]{64}$' || \
           { [ "$manifest_format" = 1 ] && ! safe_chunk_name "$part_source"; } || \
           { [ "$manifest_format" = 2 ] && ! safe_bundle_url "$part_source"; }; then
          echo "invalid chunk manifest part" >&2
          return 1
        fi
        case "$part_bytes" in ''|*[!0-9]*) echo "invalid chunk size" >&2; return 1;; esac
        if grep -F -x -- "$part_source" "$seen_names" >/dev/null 2>&1; then
          echo "duplicate chunk source in manifest" >&2
          return 1
        fi
        printf '%s\n' "$part_source" >> "$seen_names"
        if [ "$manifest_format" = 1 ]; then
          part_url="$source_base/$part_source"
        else
          part_url="$part_source"
        fi
        part_file="$tmpdir/chunk-$part_count"
        if ! fetch_to "$part_url" "$part_file"; then
          echo "chunk download failed: $part_source" >&2
          return 1
        fi
        if [ "$(file_bytes "$part_file")" != "$part_bytes" ] || [ "$(sha256_file "$part_file")" != "$part_sha" ]; then
          echo "chunk validation failed: $part_source" >&2
          return 1
        fi
        cat "$part_file" >> "$destination"
        part_count=$((part_count + 1))
        ;;
      *)
        echo "invalid chunk manifest record" >&2
        return 1
        ;;
    esac
  done < "$manifest"

  if [ "$part_count" -eq 0 ] || [ "$manifest_sha" != "$expected_sha" ] || \
     [ "${#manifest_sha}" -ne 64 ] || ! printf '%s' "$manifest_sha" | grep -Eq '^[0-9a-f]{64}$'; then
    echo "chunk manifest does not match the expected archive" >&2
    return 1
  fi
  case "$manifest_bytes" in ''|*[!0-9]*) echo "invalid archive size in chunk manifest" >&2; return 1;; esac
  if [ "$(file_bytes "$destination")" != "$manifest_bytes" ] || [ "$(sha256_file "$destination")" != "$expected_sha" ]; then
    echo "reconstructed bundle validation failed" >&2
    return 1
  fi
}

read_env_value() {
  key=$1
  file=$2
  sed -n "s/^${key}=\([^[:space:]]*\)$/\1/p" "$file" | sed -n '1p'
}

if [ -n "${TUNNEL_AGENT_CAPSULE:-}" ]; then
  prepare_capsule
  agent_arguments='--offline'
else
  bootstrap_response="$tmpdir/bootstrap.env"
  bootstrap_payload=$(printf '{"grant":"%s","architecture":"%s"}' "$TUNNEL_AGENT_ENROLLMENT" "$architecture")
  post_to "$TUNNEL_AGENT_API/v1/bootstrap" "$bootstrap_payload" "$bootstrap_response" text/x-tunnel-agent-env
  bundle_version=$(read_env_value TUNNEL_AGENT_BUNDLE_VERSION "$bootstrap_response")
  bundle_sha256=$(read_env_value TUNNEL_AGENT_BUNDLE_SHA256 "$bootstrap_response")
  bundle_urls=$(read_env_value TUNNEL_AGENT_BUNDLE_URLS "$bootstrap_response")
  agent_arguments="--api-file ${AGENT_ETC}/api-url --node-id-file ${AGENT_ETC}/node-id --node-token-file ${AGENT_ETC}/node-token"
fi

case "$bundle_version" in
  ''|*[!A-Za-z0-9._+-]*) echo "bootstrap returned invalid bundle version" >&2; exit 1 ;;
esac
if [ "${#bundle_sha256}" -ne 64 ] || ! printf '%s' "$bundle_sha256" | grep -Eq '^[0-9a-f]{64}$'; then
  echo "bootstrap returned invalid bundle SHA-256" >&2
  exit 1
fi
if [ -z "$bundle_urls" ]; then
  echo "bootstrap returned no bundle mirror" >&2
  exit 1
fi

package="$tmpdir/tunnel-agent.tar.gz"
downloaded=false
urls_file="$tmpdir/bundle-urls"
printf '%s\n' "$bundle_urls" | tr ',' '\n' > "$urls_file"
while IFS= read -r url; do
  [ -n "$url" ] || continue
  safe_bundle_url "$url" || { echo "bootstrap returned an unsafe bundle URL" >&2; exit 1; }
  source_file="$tmpdir/bundle-source"
  rm -f "$package" "$source_file"
  if ! fetch_to "$url" "$source_file"; then
    echo "bundle mirror failed: $url" >&2
    continue
  fi
  if is_chunk_manifest "$source_file"; then
    if ! download_chunked_bundle "$url" "$source_file" "$package" "$bundle_sha256"; then
      echo "chunked bundle mirror failed: $url" >&2
      continue
    fi
  else
    mv "$source_file" "$package"
  fi
  actual=$(sha256_file "$package")
  if [ "$actual" != "$bundle_sha256" ]; then
    echo "bundle checksum mismatch: $url" >&2
    continue
  fi
  downloaded=true
  break
done < "$urls_file"

if [ "$downloaded" != true ]; then
  echo "no bundle mirror supplied the expected archive" >&2
  exit 1
fi

stage="$tmpdir/stage"
mkdir -p "$stage"
tar -xzf "$package" -C "$stage"
bundle_dir="$stage/tunnel-agent"
if ! bundle_complete "$bundle_dir"; then
  echo "bundle is missing one or more required tunnel binaries" >&2
  exit 1
fi

release_dir="$ROOT/releases/$bundle_version"
install -d -m 0755 "$ROOT/releases" "$STATE_DIR" "$ETC_DIR"
if [ -e "$release_dir" ]; then
  if ! bundle_complete "$release_dir"; then
    echo "existing bundle version is incomplete: $release_dir" >&2
    exit 1
  fi
  if [ -s "$ETC_DIR/node-id" ] && [ -s "$ETC_DIR/manifest.json" ] && \
     { [ -n "${TUNNEL_AGENT_CAPSULE:-}" ] || { [ -s "$ETC_DIR/node-token" ] && [ -s "$ETC_DIR/api-url" ]; }; }; then
    echo "tunnel-agent bundle ${bundle_version} is already installed and enrolled"
    exit 0
  fi
  bundle_dir="$release_dir"
else
  mv "$bundle_dir" "$release_dir"
fi
ln -s "releases/$bundle_version" "$ROOT/current.next"
mv -Tf "$ROOT/current.next" "$ROOT/current"
if [ ! -e "$ROOT/lb" ]; then ln -s "current/lb" "$ROOT/lb"; fi

umask 077
identity="$ETC_DIR/identity_ed25519"
if [ ! -s "$identity" ]; then
  "$ROOT/current/hpnssh/bin/hpnssh-keygen" -q -t ed25519 -N '' -f "$identity"
fi
if [ -n "${TUNNEL_AGENT_CAPSULE:-}" ]; then
  "$ROOT/current/bin/tunnel-agent" bootstrap-capsule --capsule "$TUNNEL_AGENT_CAPSULE" --etc-dir "$ETC_DIR" --state-dir "$STATE_DIR" --config "$ETC_DIR/manifest.json"
  node_id=$capsule_node_id
  chmod 0600 "$ETC_DIR/node-id" "$ETC_DIR/manifest.json" "$ETC_DIR/relay-state.json" "$ETC_DIR/cluster-control-authorized_keys" "$identity" "$STATE_DIR/document-revision"
else
  public_key=$(tr -d '\n' < "$identity.pub"); hostname=$(hostname 2>/dev/null | tr -cd 'A-Za-z0-9.-' || printf unknown); enroll_response="$tmpdir/enroll.env"
  enroll_payload=$(printf '{"grant":"%s","hostname":"%s","public_key":"%s"}' "$TUNNEL_AGENT_ENROLLMENT" "$hostname" "$public_key")
  post_to "$TUNNEL_AGENT_API/v1/enroll" "$enroll_payload" "$enroll_response" text/x-tunnel-agent-env
  node_id=$(read_env_value TUNNEL_AGENT_NODE_ID "$enroll_response"); node_token=$(read_env_value TUNNEL_AGENT_NODE_TOKEN "$enroll_response"); document_revision=$(read_env_value TUNNEL_AGENT_DOCUMENT_REVISION "$enroll_response"); manifest_b64=$(read_env_value TUNNEL_AGENT_MANIFEST_B64 "$enroll_response")
  case "$node_id" in ????????-????-????-????-????????????) ;; *) echo "enrollment returned invalid node id" >&2; exit 1 ;; esac
  case "$node_token" in "$node_id".*) ;; *) echo "enrollment returned invalid node token" >&2; exit 1 ;; esac
  case "$document_revision" in ''|*[!0-9]*) echo "enrollment returned invalid document revision" >&2; exit 1 ;; esac
  [ -n "$manifest_b64" ] || { echo "enrollment returned no tunnel manifest" >&2; exit 1; }
  printf '%s' "$manifest_b64" | base64 -d > "$ETC_DIR/manifest.json"; printf '%s\n' "$node_id" > "$ETC_DIR/node-id"; printf '%s\n' "$node_token" > "$ETC_DIR/node-token"; printf '%s\n' "$TUNNEL_AGENT_API" > "$ETC_DIR/api-url"; printf '%s\n' "$document_revision" > "$STATE_DIR/document-revision"
  chmod 0600 "$ETC_DIR/api-url" "$ETC_DIR/node-id" "$ETC_DIR/node-token" "$ETC_DIR/manifest.json" "$identity" "$STATE_DIR/document-revision"
fi

cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=Tunnel Agent static bundle runtime
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
ExecStartPre=${AGENT_ROOT}/current/bin/tunnel-agent validate --config ${AGENT_ETC}/manifest.json --state-dir ${AGENT_STATE}
ExecStart=${AGENT_ROOT}/current/bin/tunnel-agent agent --config ${AGENT_ETC}/manifest.json --state-dir ${AGENT_STATE} ${agent_arguments}
Restart=always
RestartSec=5
PrivateTmp=true
ReadWritePaths=${AGENT_ROOT} ${AGENT_ETC}
${INSTANCE_MOUNTS}

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"
if systemctl is-active --quiet "${SERVICE_NAME}.service"; then
  systemctl restart "${SERVICE_NAME}.service"
else
  systemctl start "${SERVICE_NAME}.service"
fi
"$ROOT/current/bin/tunnel-agent" --version
echo "installed tunnel-agent bundle ${bundle_version} for ${architecture}; node ${node_id} is enrolled"
