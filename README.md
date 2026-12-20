# homelab2

Kubernetes cluster that runs my home: Home Assistant, media, monitoring and a few local AI workloads. Three bare-metal Intel nodes on [Talos Linux](https://www.talos.dev), all control plane and all schedulable. Everything on it is deployed by [Flux](https://fluxcd.io) from this repository.

Started from [onedr0p/cluster-template](https://github.com/onedr0p/cluster-template) in January 2026. Most of what is here was added after that.

## Stack

| Layer | Tools |
| --- | --- |
| OS | Talos Linux, config rendered with talhelper |
| GitOps | Flux via flux-operator, konflate for PR diffs |
| Networking | Cilium, Multus, Envoy Gateway, external-dns, k8s-gateway, cloudflared, Tailscale |
| Certificates | cert-manager |
| Storage | Rook Ceph (`ceph-block`), OpenEBS hostpath |
| Backups | VolSync, restic to R2 every night, 7 dailies kept |
| Secrets | External Secrets with 1Password Connect, SOPS with age for bootstrap |
| Monitoring | VictoriaMetrics, VictoriaLogs, Vector, Grafana |
| Upgrades | Renovate for charts and images, tuppr for Talos and Kubernetes |

## Apps

| Namespace | Apps |
| --- | --- |
| `ai` | keystone, llmkube, ha-mcp, unifi-mcp |
| `database` | mariadb, redis operator |
| `home` | homeassistant, zigbee2mqtt, govee2mqtt, mosquitto, whisper, piper |
| `media` | sonarr, radarr, sabnzbd, qbittorrent, qui |
| `monitoring` | victoriametrics, victorialogs, vector, grafana, unpoller, smartctl-exporter, network-ups-tools, nut-exporter |
| `security` | external-secrets, onepassword-connect, volsync, snapshot-controller, atuin |
| `services` | glance, flame, invoiceninja, reflector, tuppr |

`kube-system`, `network`, `cert-manager`, `flux-system` and `storage` hold the components from the stack table.

## Layout

```text
alerts/                  alert rules in Prometheus format
dashboards/              Grafana dashboards as JSON
bootstrap/               helmfile releases installed before Flux takes over
kubernetes/apps/         one directory per namespace, one per app inside it
kubernetes/components/   Helm repositories and cluster-secrets shared by all apps
kubernetes/templates/    VolSync template for apps that need backups
kubernetes/flux/         root Kustomization
talos/                   talconfig.yaml, talenv.yaml and patches
```

## Adding an app

1. Create `kubernetes/apps/<namespace>/<app>/ks.yaml` and `app/` with the HelmRelease. Most apps use the bjw-s `app-template` chart, copy one that is close.
2. Add `./<app>/ks.yaml` to the namespace `kustomization.yaml`. A directory that is not listed there is not deployed.
3. For secrets, add an `ExternalSecret` that reads from the `onepassword-connect` ClusterSecretStore. SOPS is only for what has to exist before External Secrets is up.
4. For backups, add `../../../../templates/volsync` to the app `kustomization.yaml` and set `VOLSYNC_CLAIM` and `VOLSYNC_CAPACITY` under `postBuild.substitute` in `ks.yaml`.
5. Push to `main`. Flux picks it up, or run `task reconcile` to force it.

## Monitoring

`alerts/` and `dashboards/` are the source. The manifests under `kubernetes/apps/monitoring` are generated from them:

```sh
task monitoring:generate-alerts       # alerts/*.yaml -> VMRule
task monitoring:generate-dashboards   # dashboards/*.json -> ConfigMap
```

Both tasks wipe the output directory first, so do not edit the generated files by hand.

## Upgrades

Renovate runs every hour from GitHub Actions. Config is in `renovate.json5` and `.renovate/`.

Talos and Kubernetes versions live in `kubernetes/apps/services/tuppr/upgrades/`. tuppr rolls one node at a time and waits for every node to be Ready and Ceph to be out of `HEALTH_ERR` before it touches the next one. It does not enforce the Talos one-minor-at-a-time path, so only bump to the next minor once every node reports the current one.

Keep `talos/talenv.yaml` on the same versions, talhelper renders node config from it.

## Talos

Tools are pinned in `.mise.toml`:

```sh
mise trust
mise install
```

Change `talos/talconfig.yaml` or a patch, then:

```sh
task talos:generate-config
task talos:apply-node IP=<node ip> MODE=auto
```

## Bootstrap

Needs `age.key` in the repository root and the nodes booted into Talos maintenance mode.

```sh
task bootstrap:talos   # generate config, apply it, bootstrap etcd, fetch kubeconfig
task bootstrap:apps    # namespaces, SOPS secrets, CRDs, then Cilium, CoreDNS, Spegel, cert-manager and Flux
```

After that Flux syncs `kubernetes/apps` and the rest comes up on its own. `task talos:reset` wipes all nodes back to maintenance mode.

## License

MIT, see [LICENSE](LICENSE).
