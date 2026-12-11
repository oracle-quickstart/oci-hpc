local g = import './g.libsonnet';
local datasource = { type: 'mysql', uid: '${CLUSTERDB_DS}' };
local sql = importstr './node-lifecycle.sql';

local dateOverride(name) = {
  matcher: { id: 'byName', options: name },
  properties: [{ id: 'unit', value: 'dateTimeAsIso' }],
};
local daysOverride(name) = {
  matcher: { id: 'byName', options: name },
  properties: [{ id: 'decimals', value: 2 }, { id: 'unit', value: 'none' }],
};

g.dashboard.new('Node Lifecycle')
+ g.dashboard.withUid('node-lifecycle')
+ g.dashboard.withTags(['nodes', 'lifecycle', 'mysql'])
+ g.dashboard.withDescription(|||
  Compute-node deployments from the controller's clusterDB. One row per instance
  deployment; a serial can appear more than once. Source identifies the original
  nodes or terminated_nodes table. Archived records, termination
  timestamps, or terminating/terminated management states mean terminated. Running
  means no recorded termination evidence, not verified health. Missing termination
  dates use a valid last-reachable time only for terminated records. Missing start dates use valid first-reachable times. Separate start
  and termination date basis columns identify estimates. Times are approximate.
  History defaults to All retained history, ignoring the time picker. Select
  Selected time range to filter lifetimes; the picker defaults to the last year.
  Durations use the full lifetime and current UTC time, not the selected range's end.
|||)
+ g.dashboard.withTimezone('utc')
+ g.dashboard.withRefresh('5m')
+ g.dashboard.time.withFrom('now-1y')
+ g.dashboard.time.withTo('now')
+ g.dashboard.withVariables([
  {
    name: 'history',
    label: 'History',
    type: 'custom',
    query: 'All retained history : all, Selected time range : range',
    current: { text: 'All retained history', value: 'all' },
    options: [
      { text: 'All retained history', value: 'all', selected: true },
      { text: 'Selected time range', value: 'range', selected: false },
    ],
    multi: false,
    includeAll: false,
  },
  {
    name: 'CLUSTERDB_DS',
    label: 'ClusterDB datasource',
    type: 'datasource',
    query: 'mysql',
    current: { text: 'ClusterDB', value: 'clusterdb' },
    refresh: 1,
  },
  {
    name: 'cluster',
    label: 'Cluster',
    type: 'query',
    datasource: datasource,
    query: |||
      SELECT '__all' AS __value, 'All' AS __text
      UNION
      SELECT DISTINCT COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)'),
                      COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)')
      FROM nodes WHERE role = 'compute'
      UNION
      SELECT DISTINCT COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)'),
                      COALESCE(NULLIF(TRIM(cluster_name), ''), '(unknown)')
      FROM terminated_nodes WHERE role = 'compute'
      ORDER BY __text
    |||,
    multi: true,
    // A real All option remains valid when no compute clusters exist yet.
    includeAll: false,
    current: { text: ['All'], value: ['__all'] },
    refresh: 1,
    sort: 1,
  },
  {
    name: 'serial',
    label: 'Serial (exact match; blank = all)',
    type: 'textbox',
    query: '',
    current: { text: '', value: '' },
  },
])
+ g.dashboard.withPanels([
  g.panel.table.new('Node Lifecycle')
  + { description: |||
    Up days: start to termination, or now for running nodes.
    Down days: termination to the next start of the same serial anywhere in this
    clusterDB, or now if it has not returned. Missing/invalid durations display —. A terminated row can have an unknown end
    date if no valid fallback exists; its up/down days remain blank. Missing starts
    use first reachability, including when finding the next deployment. Date basis
    columns label estimates. Last reachability can precede actual termination substantially.
    All retained history ignores the time picker; Selected time range uses effective dates.
    All matching rows are available by scrolling; pagination is disabled.
    Inventory absence does not prove hardware downtime. Archived states and dates
    reflect mgmt's observations, not confirmed OCI termination completion.
  ||| }
  + g.panel.table.queryOptions.withTargets([{
    datasource: datasource,
    rawSql: sql,
    rawQueryText: sql,
    editorMode: 'code',
    rawQuery: true,
    format: 'table',
    refId: 'A',
  }])
  + g.panel.table.queryOptions.withTransformations([{
    id: 'organize',
    options: { excludeByName: { 'Deployment ID': true, 'Cluster': true } },
  }])
  + g.panel.table.gridPos.withW(24)
  + g.panel.table.gridPos.withH(30)
  + g.panel.table.gridPos.withY(0)
  + {
    datasource: datasource,
    options+: { showHeader: true, cellHeight: 'sm', enablePagination: false, footer: { show: false } },
    fieldConfig+: {
      defaults+: { noValue: '—', custom+: { filterable: true } },
      overrides: [
        dateOverride('Start date'),
        dateOverride('Terminated date'),
        daysOverride('Up days'),
        daysOverride('Down days'),
        {
          matcher: { id: 'byName', options: 'State' },
          properties: [{
            id: 'mappings',
            value: [{
              type: 'value',
              options: {
                running: { text: 'running', color: 'green', index: 0 },
                terminated: { text: 'terminated', color: 'red', index: 1 },
              },
            }],
          }],
        },
      ],
    },
  },
])
