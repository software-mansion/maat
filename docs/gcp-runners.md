# GCP Experiment Runners

Experiment partitions do not run on GitHub-hosted runners. Each partition gets a freshly created
GCP VM, runs there, and the VM is deleted when the partition finishes.

## Why

Ma'at reports [step timings](./timings.md) and compares them across Cairo versions, which only means
something if the hardware underneath is the same from run to run. GitHub-hosted runners give no CPU
model guarantee — the same workflow can land on different silicon on consecutive runs, and the
resulting timing differences are indistinguishable from real compiler regressions.

GCP machine families from the second generation onwards are each backed by a single CPU platform, so
pinning the machine type pins the CPU model. We use **C4 (Intel Emerald Rapids)**: it has the best
single-thread performance available, which is what the Cairo compiler is mostly bound by, and being
the newest Intel family it will stay in service the longest before a forced re-baseline.

Two settings matter as much as the family choice:

- **`--threads-per-core=1`** disables SMT. Hyperthread siblings contend for execution ports, and that
  contention is the largest source of run-to-run timing noise. This halves usable vCPU, hence
  `c4-standard-16` (16 vCPU → 8 physical cores) rather than an 8-vCPU shape.
- **One VM per partition.** Partitions sharing a VM would contend for CPU and page cache in a way
  that varies with how the work happens to interleave, and that noise looks exactly like a
  regression.

## Cost

VMs exist only for the duration of a partition, and GCP bills per second with a one-minute minimum.
An experiment costs roughly `partitions × duration × hourly rate`; check the pricing calculator for
the current `c4-standard-16` rate in your zone.

Two safeguards against paying for VMs nobody is using:

- The `Delete VM` step runs with `if: always()`, so it fires on failure as well as success.
- `--max-run-duration=4h --instance-termination-action=DELETE` makes GCP delete the VM server-side
  regardless. This is the one that matters: the teardown step cannot run if the workflow is
  cancelled or the runner dies, and `cancel-in-progress: true` makes cancellation routine. Raise the
  duration if experiments ever legitimately run longer than four hours, or they will be killed
  mid-run.

Spot VMs would be 60–90% cheaper but are not used: the `run` job is `fail-fast: true`, so a single
preemption discards the whole experiment. Worth revisiting alongside partition-level checkpointing.

## One-time project setup

### Workload Identity Federation

The workflow authenticates with WIF, so there are no long-lived service account keys in GitHub.
Create a pool and provider for the repository, and a service account for the workflow to impersonate.
See [`google-github-actions/auth`](https://github.com/google-github-actions/auth#setup) for the
current setup steps.

### Service account roles

Grant the service account:

| Role | Why |
| --- | --- |
| `roles/compute.instanceAdmin.v1` | Create and delete experiment VMs, and grant login access on them |
| `roles/iap.tunnelResourceAccessor` | Open the IAP SSH tunnel |
| `roles/compute.networkViewer` | Read the network, firewall rules, routes and routers for `setup-network.sh --check` |

**Do not grant the service account a login role on the project.** The workflow grants it
`roles/compute.osAdminLogin` itself, on each VM right after creating it, so the service account can
only log in to its own experiment VMs. That grant is deleted together with the VM. A project-wide
login role would let the service account log in to every VM in the project.

The workflow uses the admin variant because `roles/compute.osLogin` is not enough — it runs
`sudo usermod`, which needs root.

### Network

Run once per project, and again whenever the script changes:

```shell
ZONE=europe-west4-a scripts/gcp/setup-network.sh
```

This creates the isolated network the VMs run in, and replaces any firewall rule that no longer
matches the script. The experiment workflow runs the same script with `--check` before creating
VMs, and stops if the live network differs from it. So a change to the script has to be applied
to the project before the change reaches `main`. See [Network isolation](#network-isolation) for
what it builds and why.

### Repository variables

Set under *Settings → Secrets and variables → Actions → Variables*:

| Variable | Required | Description |
| --- | --- | --- |
| `GCP_WIF_PROVIDER` | yes | Full workload identity provider resource name |
| `GCP_SERVICE_ACCOUNT` | yes | Service account email the workflow impersonates |
| `GCP_ZONE` | yes | Zone to create VMs in, e.g. `europe-west4-a` |
| `GCP_MACHINE_TYPE` | no | Defaults to `c4-standard-16` |
| `EXPECTED_CPU_MODEL` | no | Pins the CPU model; see below |

Check C4 availability in your zone before picking one — it is not in every region yet:

```shell
gcloud compute machine-types list --filter="name=c4-standard-16 AND zone~'europe-west'"
```

If C4 is unavailable, **C3** (Intel Sapphire Rapids) is the fallback: wider zone coverage, also a
single-CPU family, slightly older.

The 4 partition jobs create their VMs concurrently, so the project's C4 vCPU quota in the target
region must cover all of them at once — `PARTITIONS_COUNT × 16` (64 vCPUs at the default partition
count) for `c4-standard-16`. Machine-type availability (above) only confirms the shape exists in the
zone, not that your project is allowed to run four of them simultaneously. Request the quota bump
under *IAM & Admin → Quotas* before the first real run; the workflow retries transient capacity
errors a few times, but a genuine quota shortfall still fails every partition.

## Network isolation

Experiment VMs run arbitrary third-party code. Every package Ma'at builds comes from the Cairo
ecosystem, and `scarb build` executes build scripts and procedural macros from those packages. Treat
a VM as hostile and keep it away from anything else in the project.

`scripts/gcp/setup-network.sh` builds the network boundary, and the VM and its containers add their
own limits. It is enforced in several independent places, so no single mistake opens it up:

| Layer | Effect |
| --- | --- |
| Dedicated custom-mode VPC (`maat-net`) | VPCs do not route to one another unless peered. Nothing on this network can reach the default network, or any other, over internal IPs. |
| Egress deny for `10/8`, `172.16/12`, `192.168/16`, `100.64.0.0/10`, `198.18.0.0/15`, `240.0.0.0/4` | VMs cannot reach *any* internal address — including each other, and including anything that would become reachable if this VPC were ever peered by mistake. |
| Egress allowed only to TCP 80/443, plus DNS to `8.8.8.8` and `8.8.4.4` | A VM can download images, packages and sources, and nothing else. |
| Ingress from `35.235.240.0/20` only | Only IAP can connect in, and IAP authenticates before forwarding. Everything else is denied. |
| `--no-service-account --no-scopes` | The VM holds no GCP credentials, so it cannot call the API even for resources it could route to. |
| No network for steps after setup | Only setup steps (checkout, patching, `maat-fetch`) run in a container with a network. Every later step — builds, lints, tests, the language server — runs with `--network none` and `SCARB_OFFLINE=true`. |
| Link-local range dropped for containers | Containers cannot reach the instance metadata service. `scripts/gcp/startup.sh` adds the rule and points Docker at public DNS instead. |
| Reduced container privileges | Step containers keep only the `CHOWN`, `DAC_OVERRIDE` and `FOWNER` capabilities and run with `no-new-privileges`. |

The egress deny covers the VM's own subnet, so the four partition VMs cannot see each other either.
That is deliberate: partitions are meant to be independent, and it removes a route for one
compromised build to affect another's timings.

Two constraints to preserve if you edit any of this:

- **Never peer `maat-net`**, and never attach a Cloud Router, VPN, or Interconnect to it. Peering is
  what would make the layer-1 guarantee moot; the egress deny is what stops that being fatal.
- **Do not enable Private Google Access** on the subnet. The VMs have no service account and no
  business reaching the GCP API.

Egress to the metadata server (`169.254.169.254`) is permitted by GCP regardless of firewall rules,
which is what lets OS Login and the startup script work on the VM itself. With no service account
attached it holds no tokens, and containers are kept away from it by the rule in `startup.sh`.

Because steps after setup have no network, a project whose build or tests download something will
fail there. That is intended: anything a project needs has to be fetched by `maat-fetch`, which
runs `scarb fetch` and then `cargo fetch` for every proc macro package.

The registry login used to pull the sandbox image is removed from the VM as soon as the pull
finishes.

### Verifying the boundary

Two checks run on every experiment, and either one failing stops the partition before any project
is built:

- `scripts/gcp/setup-network.sh --check` compares the live network with the script: the exact set
  of firewall rules, no peerings, no Cloud Router, no extra routes, Private Google Access off.
- `scripts/gcp/assert-isolation.sh` runs on the VM and probes from inside sandbox containers:
  public HTTPS works, other ports do not, the metadata service is unreachable, a container without
  a network reaches nothing, and the VM has no service account.

Neither can see firewall policies set above the project. Those are evaluated before the rules here
and can override them, so check for them by hand when setting a project up:

```shell
gcloud compute networks get-effective-firewalls maat-net
```

To confirm from a VM that internal egress is dead against a real target:

```shell
gcloud compute ssh maat-debug --zone="$ZONE" --tunnel-through-iap

# Should hang and time out. Use the internal IP of something you actually run:
nc -zv -w 5 <internal-ip-of-something-you-run> 22 ; echo "exit=$?"
```

## Pinning the CPU model

`scripts/gcp/assert-cpu.sh` runs on each VM before the partition starts. It prints the CPU the VM
actually landed on, and fails the run if it is not the expected one — a wrong CPU makes every timing
in the report meaningless, and losing the run beats publishing a phantom regression.

`EXPECTED_CPU_MODEL` is unset initially, in which case the guard only observes and warns. To pin it:

1. Run an experiment.
2. Find `cpu model:` in the *Verify the VM landed on the expected CPU* step's log.
3. Set `EXPECTED_CPU_MODEL` to that exact string.

It is deliberately not hardcoded — the model string is a property of the fleet in your zone, not
something to guess at.

The guard also fails if SMT is enabled, which catches a machine type that silently ignored
`--threads-per-core=1`.

## Noise floor

Ephemeral VMs land on a different physical host every run, with different neighbours. Pinning the
machine type fixes the CPU model but not the contention, so expect a few percent of run-to-run drift
even with everything above in place. Eliminating that would need a sole-tenant node, which bills
around the clock and defeats the purpose of ephemeral VMs.

For detecting compiler regressions this is fine — the question is "did this step get 40% slower", not
2%. Just don't read small timing deltas as signal.

## Local SSD

`scripts/gcp/startup.sh` puts Docker's data root on local SSD when the machine type provides one
(any `*-lssd` shape), striping across devices if there are several. Step timings include container
start and cache population, so disk latency variance lands directly in the compared numbers.

The default `c4-standard-16` has no local SSD and the script falls back to the boot disk. To use one,
set `GCP_MACHINE_TYPE` to the `-lssd` variant — verify the exact shape name and its availability in
your zone first, as C4 local SSD shapes are not offered everywhere.

## Possible improvements

- **Custom image.** Every VM currently spends 2–3 minutes installing Docker and uv, and that setup
  varies with apt mirror weather. Baking an image would cut it to boot time.
- **Record the CPU model in the report.** The guard checks the CPU but the report does not carry it,
  so a report cannot be audited after the fact for what it ran on.
