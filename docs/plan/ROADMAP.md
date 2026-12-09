# NukeLab Roadmap

**Current baseline** is `v2.4.0`. The release adds single-run batch jobs, optional paid settlement, and an operator view for proof-backed recovery. Batch job submission and paid plans start disabled. Operators can enable a cohort after completing deployment checks.

## Product priorities

| Work | Status | Next outcome |
| --- | --- | --- |
| Scientific batch jobs | Partial | Owner jobs, proof-backed recovery, optional paid settlement, and XFS enforcement passed disposable Docker verification. Complete target-host mixed-load and private-volume recovery checks before expanding the pilot. [Batch jobs](../architecture/BATCH-JOBS.md) |
| Scoped workload secrets | Deferred | Not implemented. Define credential ownership, authorized injection, rotation, and redaction before workloads can access private data or services. |

## Operational readiness

| Work | Status | Next outcome |
| --- | --- | --- |
| Registry verification rollout | In Progress | Configure target registry credentials and allowlists, verify approved revisions, and retain exact-digest artifacts required by `preload_only` deployments. |
| Data recovery drills | In Progress | An off-host copy of the production database passed an isolated migration and rollback rehearsal. Verify private-volume recovery and cutover with a fresh snapshot in the target environment. [Backup and restore](../operations/BACKUP-RESTORE.md) |
| Deployment health verification | Partial | `./nukelabctl doctor --post-upgrade` now verifies a running deployment read-only: service containers, public API health and release version, image identity, Alembic head compatibility, Celery worker/Beat presence, unresolved recovery rows, and optional batch-job tables. Run the verifier on the target host after the pinned cutover and during a full application rollback rehearsal. [Upgrade runbook](../operations/PRODUCTION-DEPLOYMENT.md#upgrade-runbook) |
| Repository rules | Partial | Confirm required `CI Gate` and `Security Gate` checks, signed commits on `main`, and protected release tags. The CI signing check remains advisory. [Security workflow](../../.github/workflows/security.yml) |
| Podman verification | Partial | Verify exact-digest registry pulls, hardening, and crash recovery on Podman. The recorded runtime exercises used Docker. |
| Independent security assessment | Future | Complete an external assessment and retest before public launch, alongside verification of the deployment and recovery procedure. [Assessment plan](../security/PENETRATION-TEST-PLAN.md) |

## Deferred work

- **Batch retries and parameter sweeps** follow reliable single-job execution.
- **Blue-green cutover and automatic rollback** remain deferred. Pinned upgrades and snapshot-based rollback are available today.
- **Vault or sealed-secrets integration** follows agreement on workload credential requirements.
- **Kubernetes migration** follows measured saturation of a large single host (32+ cores, 128 GB+ RAM) and evidence that workloads need to be distributed.
- **Marketplace and plugins** remain deferred.

## Delivery history

- [Changelog](../../CHANGELOG.md) for changes by release.
- [Implementation phases](IMPLEMENTATION-PHASES.md) for delivered capabilities and verification coverage.
- [Decision log](DECISION-LOG.md) for architecture and process decisions.
