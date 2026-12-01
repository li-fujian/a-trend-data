# Cloud market-data distribution implementation plan

**Goal:** Reuse the existing immutable market-data versions for independently retryable LAN/cloud publication and private SSH reception, preserving the portable Python client.

**Architecture:** Durable local packages under `cache/.data-share/releases` are the producer's distribution source. Migrate the existing LAN version without recompressing. Mirror it independently to SMB and `ssh://tencent-codex/home/ubuntu/a-trend-data-share`. A narrowly scoped helper in the same standalone script reads distribution artifacts and receives hash-checked resumable uploads over SSH. Receivers support ordered filesystem/SSH sources, refuse older installed versions, and keep a local launcher/profile for use away from the LAN.

**Tech Stack:** Existing Python 3.10+ standard-library tool; installed OpenSSH clients and server Python. Existing SSH keys remain private. No public listener, additional service, dependency, or scheduled task.

## Tasks

1. Refactor artifact reads/downloads behind filesystem and SSH source helpers; add safe SSH URL parsing, bounded metadata requests, resumable package transfer, and protocol checks.
2. Add remote artifact inventory/upload/commit operations. Validate hashes and complete version chains before advancing `latest.json`; preserve partial transfers for retries and preserve the previous latest on failure.
3. Make CLI publication create one durable local version and independently mirror to requested targets. Seed the local distribution from the existing share, preserve producer stat acceleration, and report each destination's actual success/failure.
4. Add ordered source fallback, rollback prevention, portable source profiles, and locally installed receiver launchers. Preserve all existing LAN and data-integrity behavior.
5. Add regression tests for transport, resume, publication failure isolation, stale-source fallback, and profile portability; run the full suite.
6. Upload the actual existing version to Tencent Cloud, validate remote materialization and all hashes, pull through the real SSH transport, test zero-package repeats and fallback, and use isolated fixtures for append/revision/interruption. Delete only verified temporary test directories.
7. Update usage and handoff documentation with actual counts, coverage, measured timings, second-computer SSH prerequisites, and remaining boundaries.

## Boundaries

- Cloud distribution root: `/home/ubuntu/a-trend-data-share`; materialized JSON root: `/home/ubuntu/a-trend-data`. They are separate paths.
- No change to broker ledgers, private memory, SSH daemon policy, other projects, source TongdaXin files, or investment rules.
- Do not put private keys or passwords in packages or profiles. Other computers need their own authorized SSH credentials and known-host verification before private cloud access.
- No automatic pruning of retained distribution versions. Partial files are bounded by their expected package size and content hash.
- File replacement remains individually atomic; market-wide consumers run only after successful synchronization.
- Reuse real data as-is and preserve independently dated 0AMV. Simulated new days/revisions only enter isolated test directories.

## Completion evidence

All seven tasks completed on 2026-11-23. The existing `20261122T142153-b758b892` version was preserved, mirrored to Tencent Cloud, and materialized into the separate cloud JSON directory. All 5,595 cloud files passed a full disk hash verification. A fresh Windows receiver fetched the actual 280.72 MiB package through private SSH in 867.394 seconds; no-change reception took 8.206 seconds with zero package bytes and zero data rewrites. Real isolated SSH fixtures exercised both transfer resumes, appends, missed releases, same-date revisions, unavailable-source fallback and JSON materialization. The final suite passed 65 tests. All temporary receivers and remote fixture directories were safely removed. Operational commands, per-computer SSH prerequisites, actual coverage and WAN timing are documented in `docs/cloud-share-sync.md`.
