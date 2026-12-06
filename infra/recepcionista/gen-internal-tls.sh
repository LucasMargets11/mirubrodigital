#!/usr/bin/env bash
# PROD-13B — CA interna y certificados del TLS privado Mi Rubro ↔ recepcionista.
#
#   bash infra/recepcionista/gen-internal-tls.sh [DIR]                 CA nueva + certificados
#   bash infra/recepcionista/gen-internal-tls.sh --renew CA_DIR [DIR]  solo certificados (13D)
#
# - CA ECDSA P-256 con nameConstraints críticos: solo puede firmar nombres bajo
#   mirubro.internal (aunque alguien la agregue a un almacén de confianza, no
#   sirve para suplantar dominios públicos). 5 años.
# - Dos certificados de servidor (serverAuth, 825 días):
#     recepcionista.mirubro.internal   (Mi Rubro → bot)
#     mirubro-api.mirubro.internal     (bot → Mi Rubro)
# - Nunca sobrescribe una CA: si DIR ya tiene una, sale con error.
#
# PROD-13D: correr en la estación del operador, NUNCA en el servidor. ca.key
# solo hace falta para emitir/renovar: queda en la bóveda offline y al
# servidor viajan solo ca.crt y los pares recepcionista/mirubro-api. Si DIR
# es el del servidor, mover ca.key fuera antes de desplegar: deploy.sh
# (check-secrets) se niega a desplegar con una clave de CA presente.
#
# --renew CA_DIR: emite certificados de servidor nuevos con la CA existente
# (CA_DIR = la copia offline con ca.crt + ca.key; DIR debe tener el MISMO
# ca.crt). Las claves de servidor son nuevas. Los anteriores quedan en
# DIR/previous-<fecha>/ hasta confirmar. ca.key nunca se copia a DIR.
# El directorio tls/ está en .gitignore.
set -euo pipefail
export MSYS_NO_PATHCONV=1

RENEW=
if [ "${1:-}" = --renew ]; then
  RENEW=1
  CA_DIR="$(cd "${2:?uso: --renew CA_DIR [DIR]}" && pwd)"
  # Git Bash: openssl nativo de Windows no entiende /c/... (MSYS_NO_PATHCONV)
  if command -v cygpath >/dev/null 2>&1; then CA_DIR="$(cygpath -m "$CA_DIR")"; fi
  shift 2
fi
DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tls}"
mkdir -p "$DIR"
cd "$DIR"
umask 077
# Si algo falla a mitad de camino no quedan claves ni pedidos sueltos
trap 'rm -f ./*.key.tmp ./*.crt.tmp ./*.csr ./*.cnf' EXIT

issue() { # nombre-de-archivo dns ca.crt ca.key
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
  openssl ecparam -name prime256v1 -genkey -noout -out "$1.key.tmp"
  openssl req -new -key "$1.key.tmp" -config "$1.cnf" -out "$1.csr"
  # serial aleatorio: sin archivo .srl junto a la CA
  openssl x509 -req -in "$1.csr" -CA "$3" -CAkey "$4" -set_serial "0x$(openssl rand -hex 16)" \
    -sha256 -days 825 -extfile "$1.cnf" -extensions v3 -out "$1.crt.tmp"
  rm -f "$1.csr" "$1.cnf"
  openssl verify -CAfile "$3" "$1.crt.tmp" >/dev/null
  mv -f "$1.key.tmp" "$1.key"
  mv -f "$1.crt.tmp" "$1.crt"
}

if [ -n "$RENEW" ]; then
  [ -f "$CA_DIR/ca.crt" ] && [ -f "$CA_DIR/ca.key" ] || { echo "gen-internal-tls: $CA_DIR sin ca.crt + ca.key" >&2; exit 1; }
  [ "$CA_DIR" != "$(pwd)" ] && [ "$CA_DIR" != "$(pwd -W 2>/dev/null || pwd)" ] || { echo "gen-internal-tls: CA_DIR y DIR deben ser distintos (ca.key nunca en DIR)" >&2; exit 1; }
  [ -f ca.crt ] && cmp -s ca.crt "$CA_DIR/ca.crt" \
    || { echo "gen-internal-tls: $DIR/ca.crt no es la CA de $CA_DIR (rotar la CA = generar todo de nuevo)" >&2; exit 1; }
  backup="previous-$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir "$backup"
  cp -p recepcionista.crt recepcionista.key mirubro-api.crt mirubro-api.key "$backup/" 2>/dev/null || true
  issue recepcionista recepcionista.mirubro.internal "$CA_DIR/ca.crt" "$CA_DIR/ca.key"
  issue mirubro-api mirubro-api.mirubro.internal "$CA_DIR/ca.crt" "$CA_DIR/ca.key"
  chmod 600 ./*.key "$backup"/*.key 2>/dev/null || true
  chmod 644 ./*.crt
  echo "gen-internal-tls: certificados renovados en $DIR (anteriores en $backup/)"
  echo "  Copiar al servidor recepcionista.{crt,key} y mirubro-api.{crt,key};"
  echo "  luego: docker restart mirubro-recepcionista-tls"
  exit 0
fi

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
issue recepcionista recepcionista.mirubro.internal ca.crt ca.key
issue mirubro-api mirubro-api.mirubro.internal ca.crt ca.key
rm -f ca.cnf
# Caddy corre como este mismo uid/gid (RECEPCIONISTA_TLS_UID/GID del compose):
# las claves quedan 600 y solo las lee el dueño
chmod 600 ./*.key
chmod 644 ./*.crt

echo "gen-internal-tls: listo en $DIR"
echo "  ca.crt (público) · recepcionista.{crt,key} · mirubro-api.{crt,key}"
echo "  ca.key: a la bóveda offline y BORRARLO de $DIR (deploy.sh lo rechaza)."
echo "  compose.env: RECEPCIONISTA_TLS_UID=$(id -u) RECEPCIONISTA_TLS_GID=$(id -g)"
