#!/usr/bin/env python3
"""Poll NVML once per interval; HTTP scrapes only read completed snapshots."""

import logging
import os
import signal
import socket
import threading
import time

import pynvml as nvml
from prometheus_client import REGISTRY, start_http_server
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

LOG = logging.getLogger(__name__)
LABELS = ["hostname", "gpu", "link", "gpu_uuid"]
# Cumulative KiB, matching the former CLI metrics. Never reset/configure shared
# hardware counters: DCGM and other monitoring may also use them.
TRAFFIC_FIELDS = {
    "nvlink_data_tx_kib": nvml.NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_TX,
    "nvlink_data_rx_kib": nvml.NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_RX,
    "nvlink_raw_tx_kib": nvml.NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_TX,
    "nvlink_raw_rx_kib": nvml.NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_RX,
}
UNSUPPORTED = (nvml.NVML_ERROR_NOT_SUPPORTED, nvml.NVML_ERROR_INVALID_ARGUMENT)


def field_number(field):
    if field.nvmlReturn != nvml.NVML_SUCCESS:
        raise nvml.NVMLError(field.nvmlReturn)
    members = {
        nvml.NVML_VALUE_TYPE_DOUBLE: "dVal",
        nvml.NVML_VALUE_TYPE_UNSIGNED_INT: "uiVal",
        nvml.NVML_VALUE_TYPE_UNSIGNED_LONG: "ulVal",
        nvml.NVML_VALUE_TYPE_UNSIGNED_LONG_LONG: "ullVal",
        nvml.NVML_VALUE_TYPE_SIGNED_LONG_LONG: "sllVal",
    }
    return getattr(field.value, members[field.valueType])


class NvlinkCollector:
    def __init__(self, max_age=180):
        self.hostname = socket.gethostname()
        self.max_age = max_age
        self.devices = None
        self.lock = threading.Lock()
        self.snapshot = []
        self.last_poll = 0
        self.last_success = 0
        self.duration = 0
        self.success = 0
        self.errors = 0

    def discover(self):
        devices = []
        for index in range(nvml.nvmlDeviceGetCount()):
            handle = nvml.nvmlDeviceGetHandleByIndex(index)
            uuid = nvml.nvmlDeviceGetUUID(handle)
            if isinstance(uuid, bytes):
                uuid = uuid.decode()
            links = []
            for link in range(nvml.NVML_NVLINK_MAX_LINKS):
                try:
                    nvml.nvmlDeviceGetNvLinkState(handle, link)
                    links.append(link)
                except nvml.NVMLError as error:
                    if error.value not in UNSUPPORTED:
                        raise
            devices.append((index, uuid, handle, links))
        self.devices = devices

    def poll(self):
        started = time.monotonic()
        traffic = {
            name: CounterMetricFamily(name, "Cumulative NVLink traffic in KiB", labels=LABELS)
            for name in TRAFFIC_FIELDS
        }
        link_up = GaugeMetricFamily("nvlink_link_up", "NVLink is active", labels=LABELS)
        supported = GaugeMetricFamily(
            "nvlink_counter_supported", "NVML supports this counter (0 is not a zero count)",
            labels=LABELS + ["counter"],
        )
        ok = True
        failures = 0
        try:
            if self.devices is None:
                self.discover()
            for index, uuid, handle, links in self.devices:
                active_links = []
                for link in links:
                    labels = [self.hostname, str(index), str(link), uuid]
                    try:
                        active = nvml.nvmlDeviceGetNvLinkState(handle, link)
                        link_up.add_metric(labels, int(active))
                        if active:
                            active_links.append(link)
                    except nvml.NVMLError as error:
                        LOG.warning("GPU %s link %s collection failed: %s", uuid, link, error)
                        failures += 1
                        ok = False
                        if error.value in (nvml.NVML_ERROR_GPU_IS_LOST, nvml.NVML_ERROR_INVALID_ARGUMENT):
                            self.devices = None
                if not active_links:
                    continue
                # One traffic request per GPU. DCGM owns hardware error counters.
                try:
                    values = nvml.nvmlDeviceGetFieldValues(
                        handle, [(field, link) for link in active_links for field in TRAFFIC_FIELDS.values()],
                    )
                except nvml.NVMLError as error:
                    LOG.warning("GPU %s traffic collection failed: %s", uuid, error)
                    failures += 1
                    ok = False
                    if error.value in (nvml.NVML_ERROR_GPU_IS_LOST, nvml.NVML_ERROR_INVALID_ARGUMENT):
                        self.devices = None
                    continue
                names = {field: name for name, field in TRAFFIC_FIELDS.items()}
                for field in values:
                    name = names[field.fieldId]
                    labels = [self.hostname, str(index), str(field.scopeId), uuid]
                    supported.add_metric(labels + [name], int(field.nvmlReturn not in UNSUPPORTED))
                    if field.nvmlReturn in UNSUPPORTED:
                        continue
                    try:
                        value = field_number(field)
                    except nvml.NVMLError as error:
                        LOG.warning("GPU %s link %s field %s failed: %s", uuid, field.scopeId, name, error)
                        failures += 1
                        ok = False
                        if error.value in (nvml.NVML_ERROR_GPU_IS_LOST, nvml.NVML_ERROR_INVALID_ARGUMENT):
                            self.devices = None
                        continue
                    if field.timestamp <= 0 or time.time() - field.timestamp / 1e6 > self.max_age:
                        ok = False
                        failures += 1
                        continue
                    traffic[name].add_metric(labels, value)
        except nvml.NVMLError as error:
            LOG.warning("NVLink device discovery failed: %s", error)
            self.devices = None
            failures += 1
            ok = False
        with self.lock:
            self.snapshot = list(traffic.values()) + [link_up, supported]
            self.duration = time.monotonic() - started
            self.last_poll = time.time()
            self.success = int(ok)
            self.errors += failures
            if ok:
                self.last_success = self.last_poll

    def collect(self):
        with self.lock:
            fresh = self.last_poll > 0 and time.time() - self.last_poll <= self.max_age
            metrics = list(self.snapshot) if fresh else []
            for name, help_text, value in (
                ("nvlink_collection_success", "Last collection succeeded and is fresh", self.success if fresh else 0),
                ("nvlink_collection_duration_seconds", "Last NVML collection duration", self.duration),
                ("nvlink_last_success_timestamp_seconds", "Last complete collection time", self.last_success),
            ):
                metric = GaugeMetricFamily(name, help_text, labels=["hostname"])
                metric.add_metric([self.hostname], value)
                metrics.append(metric)
            errors = CounterMetricFamily("nvlink_collection_errors", "NVML collection failures", labels=["hostname"])
            errors.add_metric([self.hostname], self.errors)
            metrics.append(errors)
        yield from metrics


def main():
    logging.basicConfig(level=logging.INFO)
    interval = int(os.environ.get("NVLINK_POLL_INTERVAL_SECONDS", "60"))
    if interval <= 0:
        raise ValueError("NVLINK_POLL_INTERVAL_SECONDS must be positive")
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    collector = NvlinkCollector(max_age=3 * interval)
    REGISTRY.register(collector)
    start_http_server(9600)
    nvml.nvmlInit()
    try:
        while not stop.is_set():
            collector.poll()
            stop.wait(interval)
    finally:
        nvml.nvmlShutdown()


if __name__ == "__main__":
    main()
