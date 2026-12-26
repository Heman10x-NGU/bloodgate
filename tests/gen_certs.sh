#!/usr/bin/env bash
# Makes a throwaway CA and a "localhost" server certificate for the TLS mock, plus an expired one.
# Output goes to tests/certs/, which git ignores. Nothing here is a real credential.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p certs
cd certs
[ -f ca.pem ] && [ -f good.pem ] && exit 0
openssl ecparam -name prime256v1 -genkey -noout -out ca.key 2>/dev/null
openssl req -x509 -new -key ca.key -sha256 -days 3650 -subj "/CN=bloodgate test CA" -out ca.pem 2>/dev/null
printf 'subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n' > ext
for name in good expired; do
  openssl ecparam -name prime256v1 -genkey -noout -out $name.key 2>/dev/null
  openssl req -new -key $name.key -subj "/CN=localhost" -out $name.csr 2>/dev/null
done
openssl x509 -req -in good.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 825 -sha256 -extfile ext -out good.pem 2>/dev/null
# A certificate that expired long ago: valid for one day in 2020.
openssl x509 -req -in expired.csr -CA ca.pem -CAkey ca.key -CAcreateserial -sha256 -extfile ext \
  -not_before 20200101000000Z -not_after 20200102000000Z -out expired.pem 2>/dev/null
echo "certs ready in tests/certs"
