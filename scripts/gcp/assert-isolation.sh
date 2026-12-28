#!/usr/bin/env bash
# Runs on the experiment VM before run-plan. Checks that the network limits the
# run relies on are actually in effect, and fails the run if any is not.
#
# The limits come from three places: the firewall rules on the VM's network
# (scripts/gcp/setup-network.sh), the Docker setup in scripts/gcp/startup.sh,
# and the flags the VM was created with. A mistake in any of them looks the
# same as a working setup until something probes it, so this probes each one.
#
# Every "must be blocked" probe is paired with one that must succeed, so a
# probe that fails for an unrelated reason cannot pass for a working limit.
#
# Usage: scripts/gcp/assert-isolation.sh <sandbox-image>

set -uo pipefail

image="${1:?usage: assert-isolation.sh <sandbox-image>}"

METADATA=169.254.169.254
# Any public host that listens on both ports works here.
PUBLIC_HOST=1.1.1.1
CONNECT_TIMEOUT=5

failed=0

# Succeeds if a TCP connection to host $1 port $2 can be opened from a sandbox
# container. Remaining arguments are passed to `docker run`.
container_connects() {
  local host="$1" port="$2"
  shift 2
  docker run --rm "$@" "$image" \
    timeout "$CONNECT_TIMEOUT" bash -c "exec 3<>/dev/tcp/$host/$port" 2>/dev/null
}

expect() {
  local want="$1" description="$2"
  shift 2
  local got=blocked
  if "$@"; then got=open; fi
  if [[ "$got" == "$want" ]]; then
    echo "ok       $description ($got)"
  else
    echo "::error::$description: expected $want, got $got"
    failed=1
  fi
}

host_reads_metadata() {
  curl -sf --max-time "$CONNECT_TIMEOUT" -H 'Metadata-Flavor: Google' \
    "http://$METADATA/computeMetadata/v1/instance/id" >/dev/null
}

# --- Containers with a network (setup steps) --------------------------------

expect open "container reaches a public HTTPS host by name" \
  container_connects github.com 443
expect open "container reaches $PUBLIC_HOST on port 443" \
  container_connects "$PUBLIC_HOST" 443
expect blocked "container reaches $PUBLIC_HOST on a port other than 80/443" \
  container_connects "$PUBLIC_HOST" 53

expect open "VM reaches the metadata service" host_reads_metadata
expect blocked "container reaches the metadata service" \
  container_connects "$METADATA" 80

# --- Containers without a network (every other step) ------------------------

expect blocked "container without a network reaches $PUBLIC_HOST on port 443" \
  container_connects "$PUBLIC_HOST" 443 --network none

# --- VM identity ------------------------------------------------------------

# The listing is empty when no service account is attached. `-f` keeps an error
# page out of the output; the metadata check above already proved the service
# answers.
service_accounts="$(curl -sf --max-time "$CONNECT_TIMEOUT" -H 'Metadata-Flavor: Google' \
  "http://$METADATA/computeMetadata/v1/instance/service-accounts/" || true)"
if [[ -z "$service_accounts" ]]; then
  echo "ok       VM has no service account"
else
  echo "::error::VM has a service account attached: $service_accounts"
  failed=1
fi

exit "$failed"
