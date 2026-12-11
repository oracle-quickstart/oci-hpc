#!/usr/bin/env python3
"""Export the customer-facing OCI Host API inventory for this region."""

import argparse
import logging
import time

import oci
from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily

LOG = logging.getLogger(__name__)
LABELS = ["region", "availability_domain", "shape", "host_id", "host_group_id"]
INFO_LABELS = [
    "display_name", "health", "lifecycle_state", "configuration_state",
    "instance_id", "has_instance", "recycle_level", "firmware_bundle_id",
    "firmware_name",
]


class HostCollector:
    def __init__(self, client, tenancy_id, region):
        self.client = client
        self.tenancy_id = tenancy_id
        self.region = region
        self.snapshot = ((), False, 0)
        self.bundle_names = {}
        # OCI SDK renamed get_compute_hosts to get_compute_host.
        self.get_host = getattr(client, "get_compute_host", None)
        if self.get_host is None:
            self.get_host = client.get_compute_hosts

    def describe(self):
        return []

    def refresh(self, interval):
        """Publish list inventory with optional metadata; retain it if listing fails.

        Scrapes serve the retained snapshot without triggering OCI calls.
        """
        try:
            self._refresh(interval)
        except Exception:
            LOG.exception("Unable to collect regional inventory; retaining the last published snapshot")
            self.snapshot = (self.snapshot[0], False, self.snapshot[2])

    def _refresh(self, interval):
        started = time.monotonic()
        hosts = oci.pagination.list_call_get_all_results(
            self.client.list_compute_hosts,
            self.tenancy_id,
            compute_host_in_subtree=True,
        ).data

        inventory = GaugeMetricFamily(
            "oci_compute_host_info", "Customer bare metal host inventory.",
            labels=LABELS + INFO_LABELS,
        )
        hosts = [host for host in hosts if host.shape.startswith("BM.")]
        spacing = interval / (len(hosts) + 1)
        # Space host/bundle calls for a worst-case budget of 2N + 1 requests:
        # N host lookups, at most N uncached bundles, plus the inventory listing.
        # SDK retries and listing pagination retain the SDK's retry/paging behavior.
        min_gap = interval / (2 * len(hosts) + 1)
        last_request = time.monotonic()

        def wait_for_slot(deadline):
            nonlocal last_request
            # Do not burst to catch up after slow requests or SDK retries.
            deadline = max(deadline, last_request + min_gap)
            time.sleep(max(0, deadline - time.monotonic()))
            last_request = time.monotonic()

        if hosts:
            LOG.info("Collecting %d bare metal hosts across a %s-second window", len(hosts), interval)
        bundles = dict(self.bundle_names)
        detail_failures = 0
        bundle_failures = 0
        for index, summary in enumerate(hosts, 1):
            wait_for_slot(started + index * spacing)
            detail = None
            try:
                detail = self.get_host(summary.id).data
                if detail is None:
                    raise ValueError("Host detail response has no data")
            except Exception:
                detail_failures += 1
                if detail_failures == 1:
                    LOG.warning("Unable to enrich host %s; using list inventory", summary.id, exc_info=True)

            bundle_id = getattr(detail, "firmware_bundle_id", None) or ""
            if bundle_id and bundle_id not in bundles:
                wait_for_slot(started + (index + 0.5) * spacing)
                try:
                    name = getattr(self.client.get_firmware_bundle(bundle_id).data, "display_name", None)
                    if name:
                        self.bundle_names[bundle_id] = name
                    bundles[bundle_id] = name or "unknown"
                except Exception:
                    bundle_failures += 1
                    if bundle_failures == 1:
                        LOG.warning("Unable to retrieve firmware bundle %s", bundle_id, exc_info=True)
                    bundles[bundle_id] = "unknown"

            recycle_details = getattr(detail, "recycle_details", None) or getattr(summary, "recycle_details", None)
            recycle_level = getattr(recycle_details, "recycle_level", None) or "unknown"
            labels = [
                self.region, summary.availability_domain, summary.shape, summary.id,
                summary.compute_host_group_id or "unassigned",
            ]
            inventory.add_metric(labels + [
                summary.display_name or "", summary.health or "unknown",
                summary.lifecycle_state or "unknown",
                getattr(detail, "configuration_state", None) or "unknown",
                summary.instance_id or "", "yes" if summary.instance_id else "no",
                recycle_level or "unknown", bundle_id, bundles.get(bundle_id, "unknown"),
            ], 1)

        metadata_ok = detail_failures == 0 and bundle_failures == 0
        if not metadata_ok:
            LOG.warning("Metadata incomplete: %d host-detail failures, %d firmware-bundle failures", detail_failures, bundle_failures)
        metadata = GaugeMetricFamily(
            "oci_compute_host_metadata_up", "Whether host-detail and firmware lookups succeeded for the published inventory.",
            labels=["region"],
        )
        metadata.add_metric([self.region], int(metadata_ok))
        self.snapshot = ((inventory, metadata), True, time.time())
        LOG.info("Collection finished: %d hosts in %.1f seconds; metadata_complete=%s", len(hosts), time.monotonic() - started, metadata_ok)

    def collect(self):
        families, success, last_success = self.snapshot
        yield from families
        up = GaugeMetricFamily(
            "oci_compute_host_collection_up", "Whether regional host-list inventory was collected successfully.",
            labels=["region"],
        )
        up.add_metric([self.region], int(success))
        yield up
        timestamp = GaugeMetricFamily(
            "oci_compute_host_last_success_timestamp_seconds",
            "Time of the last successful inventory collection, including an empty inventory; metadata may be incomplete.",
            labels=["region"],
        )
        timestamp.add_metric([self.region], last_success)
        yield timestamp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9818)
    parser.add_argument("--interval", type=int, default=600)
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO)
    signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    region = signer.region
    client = oci.core.ComputeClient(
        {"region": region}, signer=signer, timeout=(10, 30),
        retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
    )
    collector = HostCollector(client, signer.tenancy_id, region)
    registry = CollectorRegistry()
    registry.register(collector)
    start_http_server(args.port, addr="127.0.0.1", registry=registry)
    while True:
        started = time.monotonic()
        collector.refresh(args.interval)
        elapsed = time.monotonic() - started
        if elapsed > args.interval:
            LOG.warning("Collection exceeded its %s-second window: %.1f seconds", args.interval, elapsed)
        time.sleep(max(0, args.interval - elapsed))


if __name__ == "__main__":
    main()
