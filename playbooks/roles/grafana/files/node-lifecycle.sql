-- Grafana query: variables and time bounds are interpolated by Grafana.
-- Keep all retained deployments until after finding the next start for a serial.
WITH records AS (
    SELECT CONCAT('current:', n.id) AS record_key, n.ocid, 0 AS is_archived,
           n.status, n.controller_status, n.compute_status,
           n.serial, n.cluster_name, n.started_time, n.terminated_time, n.last_time_reachable, n.first_time_reachable
    FROM nodes AS n
    WHERE n.role = 'compute'
      AND NOT EXISTS (
          SELECT 1 FROM terminated_nodes AS t WHERE t.ocid = n.ocid
      )
    UNION ALL
    SELECT CONCAT('archived:', t.id) AS record_key, t.ocid, 1 AS is_archived,
           t.status, t.controller_status, t.compute_status,
           t.serial, t.cluster_name, t.started_time, t.terminated_time, t.last_time_reachable, t.first_time_reachable
    FROM terminated_nodes AS t
    WHERE t.role = 'compute'
), parsed AS (
    SELECT record_key, ocid, is_archived,
           CASE
               WHEN LOWER(TRIM(serial)) IN ('', 'unknown', 'none', 'null', 'not specified', 'n/a')
                   THEN NULL
               ELSE TRIM(serial)
           END AS serial,
           COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)') AS cluster_name,
           STR_TO_DATE(NULLIF(TRIM(started_time), ''), '%Y-%m-%d %H:%i:%s') AS recorded_started_at,
           NULLIF(TRIM(started_time), '') IS NULL AS missing_start,
           STR_TO_DATE(NULLIF(TRIM(first_time_reachable), ''), '%Y-%m-%d %H:%i:%s') AS first_reachable_at,
           STR_TO_DATE(NULLIF(TRIM(terminated_time), ''), '%Y-%m-%d %H:%i:%s') AS recorded_terminated_at,
           NULLIF(TRIM(terminated_time), '') IS NULL AS missing_termination,
           STR_TO_DATE(NULLIF(TRIM(last_time_reachable), ''), '%Y-%m-%d %H:%i:%s') AS last_reachable_at,
           -- Archive membership and explicit lifecycle state survive a missing date.
           (is_archived = 1
            OR NULLIF(TRIM(terminated_time), '') IS NOT NULL
            OR COALESCE(status IN ('terminating', 'terminated'), 0)
            OR COALESCE(controller_status IN ('terminating', 'terminated'), 0)
            OR COALESCE(compute_status IN ('terminating', 'terminated'), 0)) AS is_terminated
    FROM records
), starts AS (
    SELECT parsed.*,
           CASE
               WHEN NOT missing_start THEN recorded_started_at
               WHEN first_reachable_at <= UTC_TIMESTAMP()
                    AND (recorded_terminated_at IS NULL OR first_reachable_at <= recorded_terminated_at)
                   THEN first_reachable_at
               ELSE NULL
           END AS started_at,
           CASE
               WHEN recorded_started_at IS NOT NULL THEN 'recorded start'
               WHEN missing_start AND first_reachable_at <= UTC_TIMESTAMP()
                    AND (recorded_terminated_at IS NULL OR first_reachable_at <= recorded_terminated_at)
                   THEN 'first reachable estimate'
               ELSE 'unknown'
           END AS start_date_basis
    FROM parsed
), lifetimes AS (
    SELECT starts.*,
           CASE
               WHEN NOT missing_termination THEN recorded_terminated_at
               WHEN is_terminated AND last_reachable_at <= UTC_TIMESTAMP()
                    AND (started_at IS NULL OR last_reachable_at >= started_at)
                   THEN last_reachable_at
               ELSE NULL
           END AS terminated_at,
           CASE
               WHEN NOT is_terminated THEN 'not applicable'
               WHEN recorded_terminated_at IS NOT NULL THEN 'recorded termination'
               WHEN missing_termination AND last_reachable_at <= UTC_TIMESTAMP()
                    AND (started_at IS NULL OR last_reachable_at >= started_at)
                   THEN 'last reachable estimate'
               ELSE 'unknown'
           END AS date_basis
    FROM starts
), start_times AS (
    -- One bucket per serial/start time, retaining identity to exclude self matches.
    SELECT serial, started_at, COUNT(*) AS deployments, MIN(record_key) AS record_key,
           LEAD(started_at) OVER (PARTITION BY serial ORDER BY started_at) AS following_start
    FROM lifetimes
    WHERE serial IS NOT NULL AND started_at IS NOT NULL
    GROUP BY serial, started_at
), events AS (
    SELECT serial, started_at AS event_at, 1 AS is_start, NULL AS record_key,
           record_key AS start_record_key, deployments, following_start
    FROM start_times
    UNION ALL
    SELECT serial, terminated_at AS event_at, 0 AS is_start, record_key,
           NULL AS start_record_key, NULL AS deployments, NULL AS following_start
    FROM lifetimes
    WHERE serial IS NOT NULL AND terminated_at IS NOT NULL
), timeline AS (
    -- Walk backwards: each start bucket begins a group for earlier terminations.
    -- Starts precede equal-time terminations so zero-day gaps remain valid.
    SELECT events.*,
           COUNT(CASE WHEN is_start = 1 THEN 1 END) OVER (
               PARTITION BY serial ORDER BY event_at DESC, is_start DESC, record_key
               ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           ) AS start_group
    FROM events
), next_starts AS (
    -- The first event in each group supplies the next start without a range join.
    SELECT record_key, is_start,
           FIRST_VALUE(CASE WHEN is_start = 1 THEN event_at END) OVER next_deployment AS next_start,
           FIRST_VALUE(start_record_key) OVER next_deployment AS start_record_key,
           FIRST_VALUE(deployments) OVER next_deployment AS deployments,
           FIRST_VALUE(following_start) OVER next_deployment AS following_start
    FROM timeline
    WINDOW next_deployment AS (
        PARTITION BY serial, start_group ORDER BY event_at DESC, is_start DESC, record_key
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    )
), intervals AS (
    SELECT h.*,
           CASE WHEN n.deployments = 1 AND n.start_record_key = h.record_key
                THEN n.following_start ELSE n.next_start END AS next_started_at
    FROM lifetimes AS h
    LEFT JOIN next_starts AS n ON n.record_key = h.record_key AND n.is_start = 0
)
SELECT
    COALESCE(NULLIF(TRIM(ocid), ''), record_key) AS `Deployment ID`,
    cluster_name AS `Cluster`,
    COALESCE(serial, '(unknown)') AS `Serial number`,
    CASE WHEN is_archived = 1 THEN 'terminated_nodes' ELSE 'nodes' END AS `Source`,
    CASE WHEN is_terminated THEN 'terminated' ELSE 'running' END AS `State`,
    UNIX_TIMESTAMP(started_at) * 1000 AS `Start date`,
    UNIX_TIMESTAMP(terminated_at) * 1000 AS `Terminated date`,
    start_date_basis AS `Start date basis`,
    date_basis AS `Termination date basis`,
    CASE
        WHEN started_at IS NULL OR started_at > UTC_TIMESTAMP() THEN NULL
        WHEN is_terminated AND terminated_at >= started_at
            AND terminated_at <= UTC_TIMESTAMP()
            THEN ROUND((UNIX_TIMESTAMP(terminated_at) - UNIX_TIMESTAMP(started_at)) / 86400.0, 2)
        WHEN NOT is_terminated
            THEN ROUND((UNIX_TIMESTAMP(UTC_TIMESTAMP()) - UNIX_TIMESTAMP(started_at)) / 86400.0, 2)
        ELSE NULL
    END AS `Up days`,
    CASE
        WHEN NOT is_terminated OR terminated_at IS NULL
            OR terminated_at > UTC_TIMESTAMP()
            OR (started_at IS NOT NULL AND terminated_at < started_at) THEN NULL
        WHEN next_started_at IS NOT NULL AND next_started_at <= UTC_TIMESTAMP()
            THEN ROUND((UNIX_TIMESTAMP(next_started_at) - UNIX_TIMESTAMP(terminated_at)) / 86400.0, 2)
        -- An unidentified node cannot be matched to its next deployment.
        WHEN serial IS NULL THEN NULL
        ELSE ROUND((UNIX_TIMESTAMP(UTC_TIMESTAMP()) - UNIX_TIMESTAMP(terminated_at)) / 86400.0, 2)
    END AS `Down days`
FROM intervals
WHERE ('__all' IN (${cluster:sqlstring}) OR cluster_name IN (${cluster:sqlstring}))
  AND (${serial:sqlstring} = '' OR serial = ${serial:sqlstring})
  -- All retained history bypasses only the time filter, not cluster or serial filters.
  AND (${history:sqlstring} = 'all' OR (
      (started_at IS NULL OR started_at <= FROM_UNIXTIME($__to / 1000.0))
      AND (terminated_at IS NULL OR terminated_at >= FROM_UNIXTIME($__from / 1000.0))
  ))
ORDER BY serial, started_at DESC, record_key;
