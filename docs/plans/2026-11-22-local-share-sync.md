# Local share sync implementation plan

> Execute in this chat using the already authorized scope: local producer and LAN share only.

**Goal:** Publish this computer's verified market caches to a LAN share and let another computer bootstrap or incrementally synchronize with Python's standard library.

**Architecture:** A single producer publishes immutable ZIP packages and hash-checked manifests, then advances `latest.json`. The first package is a full snapshot. Later packages contain byte-exact append patches or whole replacements for changed series. Receivers combine missing versions before writing each destination once; their state is independent of TongdaXin's machine-local update state.

**Tech Stack:** Python 3.10+, pathlib, json, hashlib, zipfile, OS file locks; SMB as a filesystem transport. No server, database, pip dependency, or cloud deployment.

## Tasks

1. Add regression fixtures for bootstrap, append, missed releases, historical revision, newly listed securities, unchanged runs, failed download/hash checks, interrupted apply recovery, paths, locks, and independently dated 0AMV.
2. Implement standalone `scripts/sync_data.py` with `publish`, `pull`, and `status`. Publish a portable copy, a Windows launcher, and receiver instructions into the share. Keep the existing offline updater unchanged; offer explicit `publish --update` composition.
3. Document producer and receiver commands, data coverage, full-snapshot checkpoints, integrity, recovery, and remaining limitations. Ignore new local runtime state.
4. Run meaningful sync tests and the existing repository test suite. Complete the current local TongdaXin conversion, then publish a real full snapshot to `\\192.168.0.127\HomeFiles\a-trend-data`.
5. Pull into an isolated temporary receiver, verify all file hashes, test a no-change rerun, and remove only that verified temporary directory. Report actual coverage, counts, sizes, timing, and the exact other-computer acceptance command.

## Decisions and boundaries

- Share only `cache/kline/{sh,sz,bj}NNNNNN.json`, `cache/market/sh_sz_turnover.json`, `cache/compass/0AMV.json`, and the optional stock-universe file. Preserve each series' actual date; the universe never filters K-line coverage.
- Preserve inherited older history at the producer. Refuse a first-time receiver operation that would silently shorten an existing series' date coverage. Receivers should initially use a separate data directory if their existing data has a different origin.
- No automatic deletion of source-missing or extra receiver files. No daily historical-file backups, copying of `.local-update`, or changes to the cloud host.
- Locks prevent concurrent publishers/receivers; producer also takes the existing local-update lock. Immutable package publication is atomic at the latest-pointer boundary. Receiver file replacements are atomic individually; consumers must start after a successful synchronization to obtain a consistent whole-market batch.
- Checkpoint snapshots are explicit (`publish --snapshot`); automatic retention/pruning and cloud transport are deferred. Existing packages stay available for offline clients.
- Source bytes, package hashes, manifest hashes, patch prerequisites, and final per-file hashes are validated. Never extract arbitrary archive paths.
- The real first update and initial bootstrap are benchmarked; no unmeasured promises of second-level completion.

## Completion evidence

All five tasks completed on 2026-11-22. The repository suite passed 50 tests. The real share contains version `20261122T142153-b758b892`, its 280.72 MiB snapshot, the standalone receiver and Windows launcher. A temporary receiver using the shared script pulled and verified all 5,595 files; a no-change run downloaded and rewrote zero data. Temporary test data was removed. Timing and coverage are recorded in `docs/local-share-sync.md` and local runtime `cache/.data-share/acceptance-latest.json`. The remaining handoff is the user's real second-computer acceptance; cloud distribution is outside this implementation.
