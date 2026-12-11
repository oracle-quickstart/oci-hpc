# GPUEXP-770: Pair DCGM Exporter with the image's DCGM version

## Context and Problem Statement

An NVIDIA GPU image can contain DCGM 4.5.2 while a compute node runs dcgm-exporter 4.8.4. The exporter may then fail and leave its metrics endpoint down. The previous installer used one `dcgm-exporter.tar.gz` cache file and chose a source directory by modification time, so an older cached source could override the release selected for the node.

Compute nodes may be added, recycled, or given a new boot volume while their shared `/config` cache remains. Nodes in one cluster may also have different DCGM versions. How should the installer select an exporter without changing the image's DCGM version?

## Considered Options

* Upgrade DCGM on each image to match the installed exporter.
* Keep a fixed DCGM-to-exporter table in the playbooks.
* Install the latest exporter release on every node.
* Find a release paired with each node's DCGM version and cache it by release tag.

## Decision Outcome

Chosen option: "Find a release paired with each node's DCGM version and cache it by release tag", because it preserves the image's DCGM version and also works when a replacement image introduces a newer DCGM version.

Each NVIDIA GPU compute node reads its own version from `dcgmi -v`. An unreadable version leaves the exporter unchanged; normal configuration warns and explicit repair fails. Normal runs keep an installed exact pair. An image binary reporting only the exporter version is also kept when NVIDIA metadata pairs that release with the node's DCGM version. Otherwise the role selects a release from NVIDIA metadata cached under that DCGM version. A release qualifies when its tag starts with the exact DCGM version or its notes name that DCGM as a tested component. If a cached index has no pair and is older than an hour, one node refreshes it under a shared lock. Cached source tarballs do not choose the release.

Package extraction is the default. One node takes a shared publication lock, finds the selected exporter version in the configured NVIDIA Ubuntu or Oracle Linux package repository, and caches the package on `/config` through `safe_cache`. It extracts and verifies the binary locally, then publishes it to the shared cache. Other nodes copy that binary to `/usr/bin/dcgm-exporter`. The package is not installed; our service and counters file remain in use. Cache paths separate OS versions, architectures, DCGM versions, and release tags.

If the selected package version is absent, or its download, extraction, or pair verification fails, the lock owner builds that same release from source. It caches the source archive and Go toolchain, compiles locally, verifies the pair, and publishes the binary under the same lock. For example, DCGM 4.2.3 selects release `4.2.3-4.2.0` even when the exporter 4.2.0 package is unavailable. `repair_dcgm_exporter_build` can also force a source build. If both package and source paths fail, normal compute-node configuration warns and continues without replacing the installed binary or package. It stops the exporter service only when its full version proves a DCGM mismatch. The explicit repair playbooks fail instead, including when no paired release is found.

If no pair is published, the role reports it and skips installation. It keeps an exporter with an unverified short version running, but stops one whose full version proves a DCGM mismatch. It does not change DCGM. A later configuration run can retry.

## Consequences

* Good, because new, added, recycled, and boot-volume-replaced nodes select an exporter for their own DCGM version.
* Good, because mixed DCGM versions use separate release-index and binary caches on shared `/config`.
* Good, because an already paired binary or valid shared binary avoids another package download.
* Bad, because a missing or unusable package makes initial installation slower while one node compiles the selected release.
* Bad, because a failed source build leaves exporter metrics unavailable until an explicit repair succeeds.
* Bad, because a short release tag needs cached or reachable release metadata to confirm its DCGM pairing.
