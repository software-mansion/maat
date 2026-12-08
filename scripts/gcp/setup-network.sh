#!/usr/bin/env bash
# Creates, reconciles, or checks the isolated network experiment VMs run in.
#
# Experiment VMs execute arbitrary code from the Cairo ecosystem -- every
# package Ma'at builds is third-party, and `scarb build` runs build scripts and
# procedural macros. They must not be able to reach anything else in the
# project.
#
# The isolation has three parts:
#
#   1. A dedicated custom-mode VPC. VPCs do not route to each other unless
#      explicitly peered, so nothing here can reach the default network (or any
#      other) over internal IPs. Do not peer this network, and do not attach a
#      Cloud Router, VPN, or Interconnect to it.
#   2. Egress limited to what a run needs: HTTP(S) to public addresses and DNS
#      to the resolvers containers use. Everything else is denied, and private
#      address space is denied on every port -- which stops VMs reaching
#      internal IPs anywhere, including each other, even if someone later peers
#      this network by mistake.
#   3. Ingress from the IAP range only, so nothing can connect in.
#
# Combined with `--no-service-account --no-scopes` on the instance (see the
# experiment workflow), a VM has no credentials for the GCP API either.
#
# Read the "Network isolation" section of docs/gcp-runners.md before changing
# any of this -- in particular for what this does NOT cover.
#
# Usage:
#   ZONE=europe-west4-a scripts/gcp/setup-network.sh           create or reconcile
#   ZONE=europe-west4-a scripts/gcp/setup-network.sh --check   verify only
#
# Without --check, anything missing is created and any firewall rule that
# differs from the table below is replaced. With --check nothing is changed and
# the script fails if the live network differs in any way; the experiment
# workflow runs this before creating VMs.

set -euo pipefail
export LC_ALL=C

: "${ZONE:?set ZONE, e.g. ZONE=europe-west4-a}"

mode=apply
case "${1:-}" in
  "") ;;
  --check) mode=check ;;
  *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac

REGION="${ZONE%-*}"
# Not configurable: the experiment workflow hardcodes these same names.
NETWORK="maat-net"
SUBNET="maat-subnet"
# Any range works: this VPC is never peered, so it cannot collide with anything.
SUBNET_RANGE="${SUBNET_RANGE:-10.200.0.0/24}"
TAG="maat-runner"

# Every private or otherwise non-public range. Includes this subnet's own
# range, so experiment VMs cannot reach each other -- partitions must stay
# independent. The ranges beyond RFC 1918 (shared address space, benchmarking,
# reserved) are ones a peered network could plausibly use internally.
PRIVATE_RANGES="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,198.18.0.0/15,240.0.0.0/4"
# The resolvers Docker is configured with in scripts/gcp/startup.sh.
DNS_RESOLVERS="8.8.8.8/32,8.8.4.4/32"

# The complete set of firewall rules on the network, one per line:
#
#   name | direction | priority | action | protocols and ports | ranges | target tags
#
# Ranges are sources for INGRESS and destinations for EGRESS. Lower priority
# numbers win.
#
#   allow-iap-ssh        IAP is the only way in. The range is IAP's fixed
#                        forwarding range; traffic from it is already
#                        authenticated by IAP.
#   deny-ingress         Redundant with the implied deny, but survives someone
#                        adding a broad allow rule at default priority.
#   deny-egress-private  Wins over the allow rules below for private ranges.
#   allow-egress-dns     Name resolution for containers.
#   allow-egress-web     Image, package and source downloads.
#   deny-egress          GCP's implied egress rule is ALLOW, so without this
#                        the two allow rules above would restrict nothing.
#
# Egress to the metadata server (169.254.169.254) is always permitted by GCP
# regardless of firewall rules, so OS Login and the startup script still work.
RULES="
${NETWORK}-allow-iap-ssh|INGRESS|1000|ALLOW|tcp:22|35.235.240.0/20|${TAG}
${NETWORK}-deny-ingress|INGRESS|65000|DENY|all|0.0.0.0/0|
${NETWORK}-deny-egress-private|EGRESS|1000|DENY|all|${PRIVATE_RANGES}|
${NETWORK}-allow-egress-dns|EGRESS|2000|ALLOW|tcp:53,udp:53|${DNS_RESOLVERS}|
${NETWORK}-allow-egress-web|EGRESS|2000|ALLOW|tcp:80,tcp:443|0.0.0.0/0|
${NETWORK}-deny-egress|EGRESS|65000|DENY|all|0.0.0.0/0|
"

# Rules earlier versions of this script created that are no longer wanted.
RETIRED_RULES="${NETWORK}-allow-egress-internet"

problems=0
problem() {
  echo "PROBLEM: $*" >&2
  problems=$((problems + 1))
}

sort_list() {
  printf '%s' "$1" | tr ',' '\n' | sort | paste -sd, -
}

# Prints the wanted rules in the same form live_rules prints the live ones.
wanted_rules() {
  local name direction priority action rules ranges tags
  while IFS='|' read -r name direction priority action rules ranges tags; do
    [[ -n "$name" ]] || continue
    echo "$name|$direction|$priority|$action|$(sort_list "$rules")|$(sort_list "$ranges")|$(sort_list "$tags")|"
  done <<<"$RULES"
}

# Prints every firewall rule on the network. The last field is "disabled" for
# a disabled rule, so a disabled rule never compares equal to a wanted one.
live_rules() {
  gcloud compute firewall-rules list --format=json | jq -r --arg network "$NETWORK" '
    .[]
    | select(.network | endswith("/networks/" + $network))
    | [
        .name,
        .direction,
        (.priority | tostring),
        (if .allowed then "ALLOW" else "DENY" end),
        ((.allowed // .denied // [])
          | map(.IPProtocol as $protocol
                | if .ports then (.ports | map("\($protocol):\(.)")) else [$protocol] end)
          | flatten | sort | join(",")),
        ((.sourceRanges // .destinationRanges // []) | sort | join(",")),
        ((.targetTags // []) | sort | join(",")),
        (if .disabled then "disabled" else "" end)
      ]
    | join("|")'
}

create_rule() {
  local name direction priority action rules ranges tags
  IFS='|' read -r name direction priority action rules ranges tags _ <<<"$1"
  local args=(
    "--network=$NETWORK" "--direction=$direction" "--priority=$priority"
    "--action=$action" "--rules=$rules"
  )
  if [[ "$direction" == INGRESS ]]; then
    args+=("--source-ranges=$ranges")
  else
    args+=("--destination-ranges=$ranges")
  fi
  if [[ -n "$tags" ]]; then
    args+=("--target-tags=$tags")
  fi
  # Denied egress is what a misbehaving build produces, so keep a record of it.
  if [[ "$direction" == EGRESS && "$action" == DENY ]]; then
    args+=(--enable-logging)
  fi
  gcloud compute firewall-rules create "$name" "${args[@]}"
}

exists() {
  # shellcheck disable=SC2048,SC2086
  gcloud compute $1 describe "$2" ${3:-} --format='value(name)' >/dev/null 2>&1
}

# --- Network and subnet -----------------------------------------------------

if exists networks "$NETWORK"; then
  echo "network $NETWORK exists"
elif [[ "$mode" == check ]]; then
  problem "network $NETWORK does not exist"
else
  gcloud compute networks create "$NETWORK" \
    --subnet-mode=custom \
    --description="Isolated network for Ma'at experiment VMs. Do not peer."
fi

if exists "networks subnets" "$SUBNET" "--region=$REGION"; then
  echo "subnet $SUBNET exists"
elif [[ "$mode" == check ]]; then
  problem "subnet $SUBNET does not exist in $REGION"
else
  # Private Google Access stays off: VMs have no service account and no business
  # talking to the GCP API.
  gcloud compute networks subnets create "$SUBNET" \
    --network="$NETWORK" \
    --region="$REGION" \
    --range="$SUBNET_RANGE" \
    --no-enable-private-ip-google-access
fi

# --- Firewall rules ---------------------------------------------------------

wanted="$(wanted_rules)"
live="$(live_rules)"

while IFS= read -r rule; do
  name="${rule%%|*}"
  current="$(grep -- "^$name|" <<<"$live" || true)"
  if [[ "$current" == "$rule" ]]; then
    echo "firewall rule $name is up to date"
  elif [[ "$mode" == check ]]; then
    problem "firewall rule $name differs: want '$rule', have '${current:-<missing>}'"
  else
    if [[ -n "$current" ]]; then
      echo "firewall rule $name differs, replacing it"
      gcloud compute firewall-rules delete "$name" --quiet
    fi
    create_rule "$rule"
  fi
done <<<"$wanted"

while IFS= read -r rule; do
  [[ -n "$rule" ]] || continue
  name="${rule%%|*}"
  if grep -q -- "^$name|" <<<"$wanted"; then
    continue
  fi
  if [[ "$mode" == apply && " $RETIRED_RULES " == *" $name "* ]]; then
    echo "firewall rule $name is retired, deleting it"
    gcloud compute firewall-rules delete "$name" --quiet
  else
    # Never deleted automatically: someone added it on purpose, and whether it
    # should stay is a decision for a person.
    problem "unexpected firewall rule on $NETWORK: $rule"
  fi
done <<<"$live"

# --- Things that must not exist --------------------------------------------

network_json="$(gcloud compute networks describe "$NETWORK" --format=json 2>/dev/null || echo '{}')"
if [[ "$(jq -r '.autoCreateSubnetworks // false' <<<"$network_json")" != false ]]; then
  problem "network $NETWORK is not custom-mode"
fi
peerings="$(jq -r '[.peerings[]?.name] | join(", ")' <<<"$network_json")"
if [[ -n "$peerings" ]]; then
  problem "network $NETWORK is peered: $peerings"
fi

subnet_json="$(gcloud compute networks subnets describe "$SUBNET" --region="$REGION" --format=json 2>/dev/null || echo '{}')"
if [[ "$(jq -r '.privateIpGoogleAccess // false' <<<"$subnet_json")" != false ]]; then
  problem "subnet $SUBNET has Private Google Access enabled"
fi

routers="$(gcloud compute routers list --format=json | jq -r --arg network "$NETWORK" '
  [.[] | select(.network | endswith("/networks/" + $network)) | .name] | join(", ")')"
if [[ -n "$routers" ]]; then
  problem "network $NETWORK has a Cloud Router attached: $routers"
fi

# The only routes a standalone network has lead to its own subnets or to the
# default internet gateway.
routes="$(gcloud compute routes list --format=json | jq -r --arg network "$NETWORK" '
  [.[]
   | select(.network | endswith("/networks/" + $network))
   | select((.nextHopNetwork // "") == ""
            and ((.nextHopGateway // "") | endswith("/default-internet-gateway") | not))
   | .name]
  | join(", ")')"
if [[ -n "$routes" ]]; then
  problem "network $NETWORK has unexpected routes: $routes"
fi

echo
if [[ "$problems" -gt 0 ]]; then
  echo "$problems problem(s) found on $NETWORK." >&2
  exit 1
fi

if [[ "$mode" == check ]]; then
  echo "$NETWORK matches this script."
  exit 0
fi

echo "Done. Rules on $NETWORK:"
live_rules | sort -t'|' -k2,2 -k3,3n | column -t -s'|'
