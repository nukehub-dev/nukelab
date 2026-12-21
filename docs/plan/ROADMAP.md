# NukeLab Roadmap

**Current release baseline** is `v2.6.0`. It hardens digest-pinned upgrades (`upgrade --prepare` captures effective running previous-release identity and secret-redacted site overlays; preflight names each service's effective image source; rollback verifies/restores overlays and pins), adds read-only `./nukelabctl storage` visibility and protected-resource-aware scoped cleanup, and provides an actionable missing-environment-image recovery path (deploy-new-server with preserved volumes plus admin revision artifact availability) without silently substituting pinned images. It builds on `v2.5.1` (runtime `NUKE_DIR` export, non-root CPU preload directory fix, typed unavailable-image errors) and `v2.5.0` (batch jobs, server pause/snapshots, auth hardening/TOTP, `./nukelabctl upgrade`, and release image provenance/SBOM/Cosign verification for all eight images; `v2.5.1` and `v2.6.0` tagged releases verified all eight images as well). Batch submission and paid plans still start disabled; operators enable a cohort after completing deployment checks.

## Product priorities

| Work | Status | Next outcome |
| --- | --- | --- |
| Scientific batch jobs | Partial | Owner jobs, proof-backed recovery, optional paid settlement, and XFS enforcement passed disposable Docker verification; the 2.5.0 surfaces (GPU, sweeps, scheduling, templates, multi-volume) shipped behind the existing flags. Complete target-host mixed-load, private-volume recovery, real-GPU, and Podman checks before expanding the pilot. [Batch jobs](../architecture/BATCH-JOBS.md) |
| Scoped workload secrets | Partial | Pilot shipped flag-off in 2.5.0 (JWT-only API, dedicated AES-GCM keys, version-pinned delivery, proof-based cleanup). Next: enable on staging with dedicated keys and verify delivery/cleanup on a real runtime before any Vault integration decision. |

## Operational readiness

| Work | Status | Next outcome |
| --- | --- | --- |
| Environment image lifecycle | Partial | Pinned servers fail closed with typed `artifact_missing` plus bounded recovery metadata; server views offer a prefilled deploy-new path from the current template with eligible data volumes, and admin revisions expose local artifact availability before cleanup. A guided in-place refresh operation remains deferred. |
| Registry verification rollout | In Progress | Configure target registry credentials and allowlists, verify approved revisions, and retain exact-digest artifacts required by `preload_only` deployments. |
| Data recovery drills | In Progress | An off-host copy of the production database passed an isolated migration and rollback rehearsal. Verify private-volume recovery and cutover with a fresh snapshot in the target environment. [Backup and restore](../operations/BACKUP-RESTORE.md) |
| Deployment health verification | Partial | The shipped `./nukelabctl upgrade` controller drives the read-only verifiers (API version, service images, schema, current worker heartbeat, recovery rows) through the rehearsed cutover; it now captures/restores digest-pinned site overlays and effective running previous identity, and the manual runbook remains the reference/fallback. First live controller cutover completed on production (`v2.4.1` to `v2.5.0`); the strict `2.5.1 -> 2.6.0` rehearsal passed with a digest-pinned overlay and image-only fallback, and the tagged `v2.6.0` release verified build provenance, SBOM attestations, and Cosign signatures for all eight images. [Upgrade runbook](../operations/PRODUCTION-DEPLOYMENT.md#upgrade-runbook) |
| Repository rules | Partial | Confirm required `CI Gate` and `Security Gate` checks, signed commits on `main`, and protected release tags. The CI signing check remains advisory. [Security workflow](../../.github/workflows/security.yml) |
| Podman verification | Partial | Verify exact-digest registry pulls, hardening, crash recovery, CDI GPU jobs, and pause on Podman. The recorded runtime exercises used Docker. |
| Independent security assessment | Future | Complete an external assessment and retest before public launch, alongside verification of the deployment and recovery procedure. [Assessment plan](../security/PENETRATION-TEST-PLAN.md) |

## Deferred work

- **Blue-green cutover and automatic rollback** remain deferred. The upgrade
  controller automates the maintenance-window phases and image-only rollback on
  a compatible schema; database restoration stays operator-selected.
- **Vault or sealed-secrets integration** remains deferred; evaluate the shipped
  flag-off pilot on staging first.
- **Guided in-place server environment refresh** remains deferred; missing
  pinned artifacts fail closed and direct users to deploy a new server from the
  current template while preserving eligible data volumes.
- **WebAuthn/passkeys** follow TOTP; **admin queue mutations and per-owner
  round-robin**, and **admin sweep-group endpoints**, remain deferred.
- **Kubernetes migration** follows measured saturation of a large single host (32+ cores, 128 GB+ RAM) and evidence that workloads need to be distributed.
- **Marketplace and plugins** remain deferred.

## Delivery history

- [Changelog](../../CHANGELOG.md) for changes by release.
- [Implementation phases](IMPLEMENTATION-PHASES.md) for delivered capabilities and verification coverage.
- [Decision log](DECISION-LOG.md) for architecture and process decisions.
