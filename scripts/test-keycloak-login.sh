#!/usr/bin/env bash
# CI integration test only. The realm file contains an unresolved placeholder.
set -euo pipefail
umask 077
realm=$1
image=quay.io/keycloak/keycloak@$(jq -er .keycloak.linux_amd64 infra/terraform/test-diagnostic/supply.json)
export KC_BOOTSTRAP_ADMIN_USERNAME=acq-test-admin
KC_BOOTSTRAP_ADMIN_PASSWORD=$(openssl rand -hex 20)
ACQ_DEMO_PASSWORD=$(openssl rand -hex 20)
export KC_BOOTSTRAP_ADMIN_PASSWORD ACQ_DEMO_PASSWORD
chmod 644 "$realm"
container=$(docker run -d --rm --publish 127.0.0.1::8080 \
  -e KC_BOOTSTRAP_ADMIN_USERNAME -e KC_BOOTSTRAP_ADMIN_PASSWORD -e ACQ_DEMO_PASSWORD \
  --mount "type=bind,src=$realm,dst=/opt/keycloak/data/import/acq-test-realm.json,readonly" \
  "$image" start-dev --import-realm)
trap 'docker stop -t 3 "$container" >/dev/null' EXIT
base=http://$(docker port "$container" 8080/tcp)
curl -qfs --retry 30 --retry-delay 2 --retry-all-errors --retry-max-time 80 --max-time 5 \
  "$base/realms/acq-test/.well-known/openid-configuration" -o /dev/null
node scripts/test-keycloak-login.mjs "$base"
