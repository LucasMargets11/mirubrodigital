#!/usr/bin/env bash
# PROD-13B — CA interna y certificados del TLS privado Mi Rubro ↔ recepcionista.
#
#   bash infra/recepcionista/gen-internal-tls.sh [DIR]     (DIR: infra/recepcionista/tls)
#
# - CA ECDSA P-256 con nameConstraints críticos: solo puede firmar nombres bajo
#   mirubro.internal (aunque alguien la agregue a un almacén de confianza, no
#   sirve para suplantar dominios públicos). 5 años.
# - Dos certificados de servidor (serverAuth, 825 días):
#     recepcionista.mirubro.internal   (Mi Rubro → bot)
#     mirubro-api.mirubro.internal     (bot → Mi Rubro)
# - Nunca sobrescribe: si DIR ya tiene una CA, sale con error.
#
# ca.key solo hace falta para emitir/renovar: guardarlo FUERA del servidor
# (gestor de secretos del equipo) y borrarlo del host después de generar.
# El directorio tls/ está en .gitignore.
set -euo pipefail
export MSYS_NO_PATHCONV=1

DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tls}"
mkdir -p "$DIR"
cd "$DIR"
umask 077
if [ -e ca.crt ] || [ -e ca.key ]; then
  echo "gen-internal-tls: $DIR ya tiene una CA; no se sobrescribe" >&2
  exit 1
fi

cat > ca.cnf <<'EOF'
[req]
distinguished_name = dn
prompt = no
x509_extensions = v3_ca
[dn]
O = Mi Rubro
CN = Mi Rubro Internal CA
[v3_ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
nameConstraints = critical,permitted;DNS:mirubro.internal
EOF
openssl ecparam -name prime256v1 -genkey -noout -out ca.key
openssl req -new -x509 -key ca.key -sha256 -days 1825 -config ca.cnf -out ca.crt

issue() { # nombre-de-archivo dns
  cat > "$1.cnf" <<EOF
[req]
distinguished_name = dn
prompt = no
[dn]
O = Mi Rubro
CN = $2
[v3]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:$2
authorityKeyIdentifier = keyid
subjectKeyIdentifier = hash
EOF
  openssl ecparam -name prime256v1 -genkey -noout -out "$1.key"
  openssl req -new -key "$1.key" -config "$1.cnf" -out "$1.csr"
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial \
    -sha256 -days 825 -extfile "$1.cnf" -extensions v3 -out "$1.crt"
  rm -f "$1.csr" "$1.cnf"
  openssl verify -CAfile ca.crt "$1.crt" >/dev/null
}
issue recepcionista recepcionista.mirubro.internal
issue mirubro-api mirubro-api.mirubro.internal
rm -f ca.cnf ca.srl
# Caddy corre como este mismo uid/gid (RECEPCIONISTA_TLS_UID/GID del compose):
# las claves quedan 600 y solo las lee el dueño
chmod 600 ./*.key
chmod 644 ./*.crt

echo "gen-internal-tls: listo en $DIR"
echo "  ca.crt (público) · recepcionista.{crt,key} · mirubro-api.{crt,key}"
echo "  Mover ca.key fuera del servidor."
echo "  compose.env: RECEPCIONISTA_TLS_UID=$(id -u) RECEPCIONISTA_TLS_GID=$(id -g)"
