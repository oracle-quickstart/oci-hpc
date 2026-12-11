local g = import './g.libsonnet';
local statPanel = import './stat-panel-single.libsonnet';
local statHealthPanel = import './stat-health-panel.libsonnet';
local var = g.dashboard.variable;
local filters = 'availability_domain=~"$availability_domain",shape=~"$shape",host_group_id=~"$host_group_id",health=~"$health",lifecycle_state=~"$lifecycle_state",has_instance=~"$has_instance",recycle_level=~"$recycle_level"';
// Keep regional collection health outside Prometheus's automatic host-label filtering.
local complete = '(vector(${collection_ok:raw}) == 1)';
local collectionStatus = 'vector(${collection_ok:raw}) * (2 - vector(${metadata_ok:raw}))';
local hosts(extra='') = '(oci_compute_host_info{' + filters + extra + '} and on() ' + complete + ')';
local count(expr) = '(count(' + expr + ') or (0 * max(' + complete + ')))';
local matching = count(hosts());
local neutral = { mode: 'fixed', fixedColor: 'gray' };
local selectorNames = ['PROMETHEUS_DS', 'availability_domain', 'shape', 'host_group_id', 'health', 'lifecycle_state', 'has_instance', 'host_id', 'recycle_level'];
local filterLink(values) = {
  title: 'Filter dashboard to ${__value.raw}', targetBlank: false,
  url: '/d/oci-host-inventory/oci-bare-metal-host-inventory?'
    + std.join('&', ['${' + selector + ':queryparam}' for selector in selectorNames if !std.objectHas(values, selector)])
    + '&' + std.join('&', ['var-' + name + '=' + values[name] for name in std.objectFields(values)]),
};
local stateColors = {
  AVAILABLE: { text: 'Available', color: 'blue' }, OCCUPIED: { text: 'Occupied', color: 'blue' },
  PROVISIONING: { text: 'Provisioning', color: 'blue' }, UNAVAILABLE: { text: 'Unavailable', color: 'orange' },
  REPAIR: { text: 'Repair', color: 'orange' }, unknown: { text: 'Unknown', color: 'gray' },
};
local healthColors = {
  HEALTHY: { text: 'Healthy', color: 'green' }, UNHEALTHY: { text: 'Unhealthy', color: 'red' },
  unknown: { text: 'Unknown', color: 'gray' },
};
local target(expr, format='time_series', legend='') =
  g.query.prometheus.new('$PROMETHEUS_DS', expr)
  + g.query.prometheus.withRefId('A')
  + g.query.prometheus.withLegendFormat(legend)
  + g.query.prometheus.withInstant()
  + g.query.prometheus.withRange(false)
  + g.query.prometheus.withFormat(format);
local stat(id, title, expr, x, w, description) =
  statPanel(title, expr, { x: x, y: 0, w: w, h: 4 })
  + { id: id }
  + (if description == '' then {} else g.panel.stat.panelOptions.withDescription(description))
  + g.panel.stat.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
  + g.panel.stat.queryOptions.withTargets([target(expr)])
  + g.panel.stat.standardOptions.withUnit('short')
  + g.panel.stat.standardOptions.withDecimals(0)
  + g.panel.stat.standardOptions.withNoValue('Unavailable')
  + g.panel.stat.standardOptions.color.withMode('fixed')
  + g.panel.stat.standardOptions.color.withFixedColor('gray')
  + g.panel.stat.options.withColorMode('value')
  + g.panel.stat.options.reduceOptions.withCalcs(['lastNotNull']);
local variable(name, label) =
  var.query.new(name)
  + var.query.withDatasource('prometheus', '$PROMETHEUS_DS')
  + var.query.generalOptions.withLabel(label)
  + var.query.generalOptions.showOnDashboard.withLabelAndValue()
  + var.query.queryTypes.withLabelValues(label=name, metric='oci_compute_host_info')
  + var.query.refresh.onLoad()
  + var.query.selectionOptions.withMulti()
  + var.query.selectionOptions.withIncludeAll(customAllValue='.*')
  + {
    current: { text: ['All'], value: ['$__all'], selected: true },
    options: [{ text: 'All', value: '$__all', selected: true }],
  };
local collectionVariable(name, expr) =
  var.query.new(name)
  + var.query.withDatasource('prometheus', '$PROMETHEUS_DS')
  + var.query.generalOptions.showOnDashboard.withNothing()
  + var.query.queryTypes.withQueryResult('scalar(' + expr + ')')
  + var.query.refresh.onTime()
  + { skipUrlSync: true, current: { text: '0', value: '0' }, options: [] };
local breakdown(id, title, label, x) =
  g.panel.barGauge.new(title)
  + { id: id }
  + g.panel.barGauge.panelOptions.withGridPos(x=x, y=4, w=12, h=7)
  + g.panel.barGauge.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
  + g.panel.barGauge.queryOptions.withTargets([target(
    'count by (' + label + ') (' + hosts() + ')',
    legend='{{' + label + '}}'
  )])
  + { fieldConfig: { defaults: {
    min: 0, unit: 'short', decimals: 0,
    color: { mode: 'fixed', fixedColor: 'blue' }, noValue: 'No matching hosts',
    links: [filterLink({ [label]: '${__field.labels.' + label + '}' })],
  }, overrides: [
    { matcher: { id: 'byRegexp', options: 'UNHEALTHY' }, properties: [{ id: 'color', value: { mode: 'fixed', fixedColor: 'red' } }] },
    { matcher: { id: 'byRegexp', options: '^HEALTHY$' }, properties: [{ id: 'color', value: { mode: 'fixed', fixedColor: 'green' } }] },
    { matcher: { id: 'byRegexp', options: 'REPAIR|UNAVAILABLE' }, properties: [{ id: 'color', value: { mode: 'fixed', fixedColor: 'orange' } }] },
    { matcher: { id: 'byRegexp', options: 'unknown|UNKNOWN' }, properties: [{ id: 'color', value: { mode: 'fixed', fixedColor: 'gray' } }] },
  ] },
  options: {
    orientation: 'horizontal', displayMode: 'basic', showUnfilled: true,
    valueMode: 'text', namePlacement: 'left', reduceOptions: { calcs: ['lastNotNull'], values: false },
    text: { titleSize: 13, valueSize: 24 },
  },
};
local rename = {
  display_name: 'Host', host_id: 'Host OCID', region: 'Region', ad: 'AD',
  availability_domain: 'Full AD', shape: 'Shape', host_group_id: 'Host group',
  lifecycle_state: 'State', health: 'Health', has_instance: 'Has instance',
  instance_id: 'Instance OCID', recycle_level: 'Recycle configuration',
  firmware_name: 'Firmware', firmware_bundle_id: 'Firmware bundle OCID', configuration_state: 'Configuration state',
};
local table(id, title, y, detailed=false) =
  g.panel.table.new(title)
  + { id: id }
  + g.panel.table.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
  + g.panel.table.panelOptions.withDescription(if detailed then 'Full Host API identifiers and metadata for the selected host. Instance OCIDs link to the OCI console.'
    else 'Current snapshot scoped by dashboard filters. Open a host OCID for full identifiers and metadata. Full AD values are in details.')
  + g.panel.table.panelOptions.withGridPos(x=0, y=y, w=24, h=12)
  + g.panel.table.queryOptions.withTargets([target('label_replace(' + hosts(if detailed then ',host_id=~"$host_id"' else '') + ', "ad", "AD-$1", "availability_domain", ".*-AD-([0-9]+)")', 'table')])
  + { transformations: [{ id: 'organize', options: {
    excludeByName: { Time: true, Value: true, __name__: true, job: true, instance: true },
    indexByName: {
      host_id: 0, ad: 1, shape: 2, lifecycle_state: 3, health: 4, has_instance: 5,
      host_group_id: 6, display_name: 7, instance_id: 8, availability_domain: 9, region: 10,
      recycle_level: 11, firmware_name: 12, firmware_bundle_id: 13, configuration_state: 14,
    }, renameByName: rename,
  } }],
  fieldConfig: { defaults: { filterable: true, custom: { filterable: false } }, overrides: [
    { matcher: { id: 'byName', options: 'State' }, properties: [
      { id: 'filterable', value: true },
      { id: 'custom.width', value: 140 },
      { id: 'custom.cellOptions', value: { type: 'color-text' } },
      { id: 'mappings', value: [{ type: 'value', options: stateColors }] },
      { id: 'links', value: [filterLink({ lifecycle_state: '${__value.raw}' })] },
    ] },
    { matcher: { id: 'byName', options: 'Health' }, properties: [
      { id: 'filterable', value: true },
      { id: 'custom.width', value: 120 },
      { id: 'custom.cellOptions', value: { type: 'color-text' } },
      { id: 'mappings', value: [{ type: 'value', options: healthColors }] },
      { id: 'links', value: [filterLink({ health: '${__value.raw}' })] },
    ] },
    { matcher: { id: 'byName', options: 'Host' }, properties: [
      { id: 'custom.width', value: 280 },
      { id: 'mappings', value: [{ type: 'value', options: { '': { text: 'Unnamed host' } } }] },
    ] },
    { matcher: { id: 'byName', options: 'Host OCID' }, properties: [
      { id: 'custom.width', value: 640 },
    ] + (if detailed then [] else [{ id: 'links', value: [{
      title: 'Open host details', targetBlank: true,
      url: '/d/oci-host-inventory/oci-bare-metal-host-inventory?var-host_id=${__value.raw}&viewPanel=21',
    }] }]) },
    { matcher: { id: 'byName', options: 'Firmware' }, properties: [
      { id: 'mappings', value: [{ type: 'value', options: { unknown: { text: 'Missing metadata', color: 'gray' } } }] },
    ] },
    { matcher: { id: 'byName', options: 'Instance OCID' }, properties: [
      { id: 'links', value: [{ title: 'Open OCI instance', targetBlank: true,
        url: 'https://cloud.oracle.com/compute/instances/${__value.raw}?region=${__data.fields["Region"]}',
      }] },
    ] },
    { matcher: { id: 'byName', options: 'AD' }, properties: [{ id: 'custom.width', value: 80 }] },
    { matcher: { id: 'byName', options: 'Shape' }, properties: [{ id: 'custom.width', value: 190 }] },
    { matcher: { id: 'byName', options: 'Has instance' }, properties: [
      { id: 'filterable', value: true },
      { id: 'custom.width', value: 110 },
      { id: 'links', value: [filterLink({ has_instance: '${__value.raw}' })] },
    ] },
    { matcher: { id: 'byName', options: 'Host group' }, properties: [
      { id: 'filterable', value: true },
      { id: 'links', value: [filterLink({ host_group_id: '${__value.raw}' })] },
    ] },
  ] + (if detailed then [] else [
    { matcher: { id: 'byName', options: name }, properties: [{ id: 'custom.hidden', value: true }] }
    for name in ['Host', 'Instance OCID', 'Full AD', 'Region', 'Recycle configuration', 'Firmware', 'Firmware bundle OCID', 'Configuration state']
  ]) },
  options: { showHeader: true, cellHeight: 'sm', sortBy: [{ displayName: 'Host OCID', desc: false }] },
};

g.dashboard.new('OCI Bare Metal Host Inventory')
+ g.dashboard.withUid('oci-host-inventory')
+ g.dashboard.withDescription('Current Host API snapshot for customer allocated bare metal hosts in the monitoring region. All counts and inventory follow the dashboard filters. Availability and health alone do not establish launch readiness.')
+ g.dashboard.withSchemaVersion(39)
+ { version: 1 }
+ g.dashboard.withEditable(true)
+ g.dashboard.withTags(['OCI', 'bare metal', 'capacity'])
+ g.dashboard.withTimezone('browser')
+ g.dashboard.withRefresh('1m')
+ g.dashboard.time.withFrom('now-15m')
+ g.dashboard.time.withTo('now')
+ g.dashboard.timepicker.withHidden(true)
+ g.dashboard.withVariables([
    var.datasource.new('PROMETHEUS_DS', 'prometheus')
    + var.datasource.generalOptions.showOnDashboard.withNothing(),
    collectionVariable('collection_ok', '(max(oci_compute_host_collection_up) * max(up{job="oci-host-api"})) or vector(0)'),
    collectionVariable('metadata_ok', 'min(oci_compute_host_metadata_up) or vector(-1)') {
      current: { text: '-1', value: '-1' },
    },
    collectionVariable('collection_last_success', 'max(oci_compute_host_last_success_timestamp_seconds) or vector(0)'),
    variable('availability_domain', 'AD'), variable('shape', 'Shape'), variable('host_group_id', 'Host group'),
    variable('health', 'Health'), variable('lifecycle_state', 'State'), variable('has_instance', 'Has instance'),
    variable('recycle_level', 'Recycle configuration'),
    var.adhoc.new('Filters', 'prometheus', '$PROMETHEUS_DS') + {
      filters: [],
      baseFilters: [{ key: '__name__', operator: '=', value: 'oci_compute_host_info' }],
    },
    variable('host_id', 'Host details') { hide: 2 },
  ])
// Preserve panel IDs referenced by drill-down links.
+ g.dashboard.withPanels([
    stat(1, 'Matching hosts', matching, 0, 6, 'Allocated hosts matching every dashboard filter. All selects the entire regional inventory.'),
    stat(2, 'With instance', count(hosts(',has_instance="yes"')), 6, 6, 'Matching hosts with an instance OCID.') {
      fieldConfig+: { defaults+: { links: [filterLink({ has_instance: 'yes' })] } },
    },
    stat(13, 'Available, healthy, no instance', count(hosts(',lifecycle_state="AVAILABLE",health="HEALTHY",has_instance="no"')), 12, 6, 'API state AVAILABLE, Host API health HEALTHY and no instance. This does not establish launch readiness.') {
      fieldConfig+: { defaults+: {
        color: { mode: 'fixed', fixedColor: 'green' },
        links: [filterLink({ lifecycle_state: 'AVAILABLE', health: 'HEALTHY', has_instance: 'no' })],
      } },
    },
    stat(14, 'Unhealthy', count(hosts(',health="UNHEALTHY"')), 18, 6, 'Matching hosts reported UNHEALTHY by the Host API.') {
      fieldConfig+: { defaults+: { color: { mode: 'thresholds' },
        links: [filterLink({ health: 'UNHEALTHY' })],
        thresholds: { mode: 'absolute', steps: [{ color: 'gray', value: null }, { color: 'red', value: 1 }] },
      } },
    },
    breakdown(8, 'Lifecycle state · hosts', 'lifecycle_state', 0),
    g.panel.table.new('State × health')
    + { id: 9 }
    + g.panel.table.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
    + g.panel.table.panelOptions.withDescription('Host counts by lifecycle state and Host API health, scoped to dashboard filters. Unknown health has its own column. Zero cells mean no matching hosts; collection failure returns no data. Footer sums each numeric column.')
    + g.panel.table.panelOptions.withGridPos(x=12, y=4, w=12, h=7)
    + g.panel.table.queryOptions.withTargets([target(
        'count by (lifecycle_state, health) (' + hosts() + ')'
        + std.join('', [
          ' or on(lifecycle_state, health) label_replace(0 * count by (lifecycle_state) (' + hosts() + '), "health", "' + health + '", "lifecycle_state", ".*")'
          for health in ['HEALTHY', 'UNHEALTHY']
        ])
        + ' or on(lifecycle_state, health) label_replace(count by (lifecycle_state) (' + hosts() + '), "health", "Total", "lifecycle_state", ".*")',
        'table'
      )])
    + { transformations: [
        { id: 'groupingToMatrix', options: {
          columnField: 'health', rowField: 'lifecycle_state', valueField: 'Value', emptyValue: 'null',
        } },
        { id: 'organize', options: {
          indexByName: { 'lifecycle_state\\health': 0, HEALTHY: 1, UNHEALTHY: 2, Total: 3 },
          renameByName: { 'lifecycle_state\\health': 'State' },
        } },
      ],
      fieldConfig: { defaults: {
        custom: { align: 'right' }, decimals: 0, min: 0, noValue: '—', unit: 'short',
      }, overrides: [{
        matcher: { id: 'byName', options: 'State' }, properties: [
          { id: 'mappings', value: [{ type: 'value', options: stateColors }] },
          { id: 'custom.width', value: 145 },
        ],
      }] + [{
        matcher: { id: 'byName', options: health }, properties: [
          { id: 'displayName', value: healthColors[health].text },
          { id: 'color', value: { mode: 'fixed', fixedColor: healthColors[health].color } },
          { id: 'custom.cellOptions', value: { type: 'color-text' } },
          { id: 'links', value: [filterLink({ lifecycle_state: '${__data.fields["State"]}', health: health })] },
        ],
      } for health in ['HEALTHY', 'UNHEALTHY']] },
      options: {
        showHeader: true, cellHeight: 'sm', sortBy: [{ displayName: 'State', desc: false }],
        footer: { show: true, countRows: false, fields: '', reducer: ['sum'] },
      },
    },
    statHealthPanel('Collection', collectionStatus, { x: 0, y: 11, w: 6, h: 3 }, {
      '0': { text: 'Failed / incomplete', color: 'red' }, '1': { text: 'OK', color: 'green' },
      '2': { text: 'Metadata incomplete', color: 'orange' },
      '3': { text: 'Metadata unknown', color: 'gray' },
    })
    + { id: 5 }
    + g.panel.stat.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
    + g.panel.stat.queryOptions.withTargets([target(collectionStatus)])
    + g.panel.stat.standardOptions.withNoValue('Unavailable')
    + g.panel.stat.options.withColorMode('value')
    + { options+: { text: { valueSize: 24 } } }
    + g.panel.stat.options.reduceOptions.withCalcs(['lastNotNull']),
    stat(6, 'Last complete collection', 'time() - (vector(${collection_last_success:raw}) > 0)', 6, 6, '')
    + g.panel.stat.panelOptions.withGridPos(y=11, h=3)
    + g.panel.stat.standardOptions.withUnit('s')
    + g.panel.stat.standardOptions.withNoValue('No complete collection')
    + { fieldConfig+: { defaults+: { color: { mode: 'thresholds' } } } }
    + g.panel.stat.standardOptions.thresholds.withSteps([{ color: 'gray', value: null }, { color: 'orange', value: 1200 }]),
    g.panel.text.new('About this snapshot')
    + { id: 15 }
    + g.panel.text.panelOptions.withGridPos(x=12, y=11, w=12, h=3)
    + { options: { mode: 'markdown', content: '**Host API data is ~15 min delayed.** Collection runs every **10 min**, with requests spread across the window; a complete snapshot is published afterward. **Health** is Host API health, separate from guest/Slurm. **Missing metadata** is not firmware drift.' },
    },
    table(7, 'Matching hosts · inventory', 14),
    g.panel.table.new('Firmware metadata · hosts')
    + { id: 10 }
    + g.panel.table.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
    + g.panel.table.panelOptions.withDescription('Missing metadata means no firmware name was supplied. It is not evidence of firmware drift.')
    + g.panel.table.panelOptions.withGridPos(x=0, y=26, w=12, h=7)
    + g.panel.table.queryOptions.withTargets([target('count by (firmware_name) (label_replace(' + hosts() + ', "firmware_name", "Missing metadata", "firmware_name", "^unknown$"))', 'table')])
    + { transformations: [{ id: 'organize', options: { excludeByName: { Time: true }, renameByName: { firmware_name: 'Firmware', Value: 'Hosts' } } }],
      fieldConfig: { defaults: { decimals: 0, color: neutral }, overrides: [] }, options: { showHeader: true },
    },
    g.panel.table.new('Recycle configuration · hosts')
    + { id: 11 }
    + g.panel.table.queryOptions.withDatasource('prometheus', '$PROMETHEUS_DS')
    + g.panel.table.panelOptions.withDescription('Click a recycle configuration to filter the dashboard using the top selector. SKIP_RECYCLE enables quick recycle; FULL_RECYCLE performs a full wipe. Unknown is missing metadata.')
    + g.panel.table.panelOptions.withGridPos(x=12, y=26, w=12, h=7)
    + g.panel.table.queryOptions.withTargets([target('count by (recycle_level) (' + hosts() + ')', 'table')])
    + { transformations: [{ id: 'organize', options: { excludeByName: { Time: true }, renameByName: { Value: 'Hosts' } } }],
      fieldConfig: { defaults: { decimals: 0, color: neutral }, overrides: [{
        matcher: { id: 'byName', options: 'recycle_level' }, properties: [
          { id: 'displayName', value: 'Recycle configuration' },
          { id: 'filterable', value: true },
          { id: 'custom.filterable', value: false },
          { id: 'links', value: [filterLink({ recycle_level: '${__value.raw}' })] },
        ],
      }, {
        matcher: { id: 'byName', options: 'Hosts' }, properties: [
          { id: 'filterable', value: false },
          { id: 'links', value: [filterLink({ recycle_level: '${__data.fields["recycle_level"]}' })] },
        ],
      }] }, options: { showHeader: true },
    },
    g.panel.row.new('Host details · full identifiers and metadata')
    + { id: 20 }
    + g.panel.row.gridPos.withX(0)
    + g.panel.row.gridPos.withY(33)
    + g.panel.row.gridPos.withW(24)
    + g.panel.row.gridPos.withH(1)
    + g.panel.row.withCollapsed(true)
    + g.panel.row.withPanels([table(21, 'Host details', 34, true)]),
  ], setPanelIDs=false)
