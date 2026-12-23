# Goldentooth GitOps

> **This repository is the reference for the old Talos cluster.** The cluster is mixed today: the Pi 4B nodes and velaryon run Talos, the four Pi 5 nodes run Ubuntu, and Ubuntu nodes are replacing Talos ones (host configuration is Ansible, in the `cluster` repo). What is described here is the Talos layout and may drift from what runs.

GitOps repository for the Goldentooth Talos Kubernetes cluster.

## Structure

```
├── clusters/goldentooth/          # Flux entry points for the cluster
│   ├── flux-system/               # Flux components and sync (managed by bootstrap)
│   ├── infrastructure.yaml        # Infrastructure Kustomization (./infrastructure)
│   └── apps.yaml                  # Applications Kustomization
├── infrastructure/                # One folder per component, wired in by kustomization.yaml
│   ├── kustomization.yaml
│   └── <component>/               # cilium, gateway, prometheus-stack, loki, pki, seaweedfs, netboot, ...
├── apps/                          # One folder per app
│   ├── kustomization.yaml
│   ├── <app>.yaml                 # Flux Kustomization for an app (ollama.yaml, gatus.yaml, ...)
│   └── <app>/                     # mcp, pds, theatre, weirwood, ...
└── docs/plans/                    # Design notes
```

## Deployment Flow

1. **Infrastructure** components are deployed first (networking, storage, monitoring)
2. **Applications** are deployed after infrastructure is ready
3. **SOPS** is used for secret encryption
4. **Wave annotations** control deployment order within each phase

## Secret Management

Secrets are encrypted using SOPS with Age encryption:
- Age public key is stored in `.sops.yaml`
- Private key is stored in Kubernetes secret `sops-age` in `flux-system` namespace

## Talos Integration

This repository manages a Talos Linux Kubernetes cluster with:
- 17 nodes: the 16 Pis in `infrastructure/netboot/node-inventory.yaml` and velaryon. 12 Pi 4B (3 control plane: allyrion, bettley, cargyll; 9 workers: dalt through lipps), 4 Pi 5 workers (manderly, norcross, oakheart, payne; Ubuntu, not Talos) and velaryon, the x86 GPU worker
- Kubernetes v1.34.13 (the Talos nodes; see the comment in `infrastructure/alloy/release.yaml`)
- Cilium CNI (chart 1.16.19, `infrastructure/cilium`): replaces kube-proxy through KubePrism, VXLAN tunnelling, WireGuard encryption, Gateway API
