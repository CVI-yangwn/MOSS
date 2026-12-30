#!/bin/bash
# Generate a local CA, trust it on this host, and issue MOSS's HTTPS cert.

set -euo pipefail

PROJECT_DIR="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
CERTS_DIR="${CERTS_DIR:-$PROJECT_DIR/certs}"
HOST_IP="${MOSS_HOST_IP:-$(hostname -i 2>/dev/null | awk '{print $1}' || echo "127.0.0.1")}"

CA_KEY="$CERTS_DIR/moss_local_ca.key"
CA_CERT="$CERTS_DIR/moss_local_ca.crt"
SERVER_KEY="$CERTS_DIR/key.pem"
SERVER_CERT="$CERTS_DIR/cert.pem"
SERVER_CSR="$CERTS_DIR/server.csr"
SERVER_EXT="$CERTS_DIR/server.ext"

mkdir -p "$CERTS_DIR"

cert_matches_host() {
    [ -f "$SERVER_CERT" ] || return 1
    openssl x509 -in "$SERVER_CERT" -noout -issuer 2>/dev/null \
        | grep -q "MOSS Local Root CA" || return 1
    openssl x509 -in "$SERVER_CERT" -noout -ext subjectAltName 2>/dev/null \
        | grep -q "IP Address:${HOST_IP}"
}

if [ ! -f "$CA_KEY" ] || [ ! -f "$CA_CERT" ]; then
    openssl genrsa -out "$CA_KEY" 4096 >/dev/null 2>&1
    openssl req -x509 -new -nodes -key "$CA_KEY" -sha256 -days 3650 \
        -out "$CA_CERT" \
        -subj "/CN=MOSS Local Root CA" \
        -addext "basicConstraints=critical,CA:TRUE,pathlen:1" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" \
        -addext "subjectKeyIdentifier=hash" >/dev/null 2>&1
fi

if ! cert_matches_host; then
    openssl genrsa -out "$SERVER_KEY" 2048 >/dev/null 2>&1
    openssl req -new -key "$SERVER_KEY" -out "$SERVER_CSR" \
        -subj "/CN=${HOST_IP}" >/dev/null 2>&1
    cat > "$SERVER_EXT" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=IP:${HOST_IP},IP:127.0.0.1,DNS:localhost
EOF
    openssl x509 -req -in "$SERVER_CSR" \
        -CA "$CA_CERT" -CAkey "$CA_KEY" -CAcreateserial \
        -out "$SERVER_CERT" -days 825 -sha256 -extfile "$SERVER_EXT" >/dev/null 2>&1
fi

if [ "$(id -u)" = "0" ] && command -v update-ca-certificates >/dev/null 2>&1; then
    install -m 0644 "$CA_CERT" /usr/local/share/ca-certificates/moss-local-ca.crt
    update-ca-certificates >/dev/null 2>&1 || true
fi

if command -v certutil >/dev/null 2>&1; then
    NSS_DB="$HOME/.pki/nssdb"
    mkdir -p "$NSS_DB"
    if [ ! -f "$NSS_DB/cert9.db" ]; then
        certutil -N -d "sql:$NSS_DB" --empty-password >/dev/null 2>&1 || true
    fi
    certutil -D -d "sql:$NSS_DB" -n "MOSS Local Root CA" >/dev/null 2>&1 || true
    certutil -A -d "sql:$NSS_DB" -n "MOSS Local Root CA" -t "C,," -i "$CA_CERT" >/dev/null 2>&1 || true
fi

echo "$SERVER_CERT"
