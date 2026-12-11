#!/usr/bin/env python3
"""Resource discovery and opt-in live acceptance checks for Slurm monitoring.

Uses Slurm commands and the mysql/mariadb client, with no additional Python
packages. Database operations are read-only. Only jobs submitted by this run
are cancelled on exit. Externally supplied fault-state jobs are read-only inputs.
"""
import argparse
import getpass
import json
import math
import os
import pwd
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
import urllib.request


def command(args, *, text=None, check=True, timeout=30):
    result = subprocess.run(args, input=text, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f'{args[0]} failed: {result.stderr.strip() or result.stdout.strip()}')
    return result.stdout.strip()


def positive(value):
    if not re.fullmatch(r'[1-9][0-9]*', str(value)):
        raise argparse.ArgumentTypeError('expected a positive integer')
    return int(value)


def gpu_count(gres):
    total = 0
    for item in gres.split(','):
        fields = item.split('(', 1)[0].split(':')
        if fields[0] == 'gpu' and fields[-1].isdigit():
            total += int(fields[-1])
    return total


def resource_profile(partition, gpus='auto', cpus=1, memory=1024):
    output = command(['sinfo', '-N', '-h', '-p', partition, '-o', '%N|%c|%m|%G|%t'])
    nodes = {}
    for line in output.splitlines():
        fields = line.split('|')
        if len(fields) != 5:
            raise RuntimeError('Unexpected sinfo response; expected node, CPU, memory, GRES and state')
        name, cpu, mem, gres, state = fields
        if state.lower().startswith(('down', 'drain', 'fail', 'maint', 'inval', 'unknown')):
            continue
        nodes[name] = (int(cpu), int(mem), gpu_count(gres))
    if not nodes:
        raise RuntimeError(f'No usable nodes in partition {partition!r}')
    limits = dict(re.findall(r'(\w+)=(\S+)', command(['scontrol', 'show', 'partition', partition, '-o'])))
    if limits.get('State') != 'UP':
        raise RuntimeError(f'Partition {partition!r} is not UP')
    if int(limits.get('MinNodes', '0')) > 1:
        raise RuntimeError('Single-node tests require a partition with MinNodes <= 1')
    cpu_limit = min(row[0] for row in nodes.values())
    if limits.get('MaxCPUsPerNode', '').isdigit():
        cpu_limit = min(cpu_limit, int(limits['MaxCPUsPerNode']))
    memory_limit = min(row[1] for row in nodes.values())
    # Leave memory for system services; sbatch --test-only checks remaining policies.
    memory_limit = int(memory_limit * 0.9)
    detected = min(row[2] for row in nodes.values())
    if gpus != 'auto' and not re.fullmatch(r'[0-9]+', str(gpus)):
        raise RuntimeError('GPU count must be auto or a nonnegative integer')
    requested = detected if gpus == 'auto' else int(gpus)
    if requested > detected:
        raise RuntimeError(f'Requested {requested} GPUs per node, but partition minimum is {detected}')
    if cpus > cpu_limit or memory > memory_limit:
        raise RuntimeError(f'CPU/memory request {cpus} CPUs/{memory} MiB exceeds partition budget {cpu_limit} CPUs/{memory_limit} MiB')
    node_limit = len(nodes)
    if limits.get('MaxNodes', '').isdigit():
        node_limit = min(node_limit, int(limits['MaxNodes']))
    return dict(cpus=cpus, memory=memory, gpus=requested, nodes=node_limit)


def normalize_scripts(directory, profile, seconds, log_directory):
    for path in Path(directory).glob('*.sh'):
        data = path.read_text()
        data = re.sub(r'^#SBATCH --cpus-per-task=.*$', f"#SBATCH --cpus-per-task={profile['cpus']}", data, flags=re.M)
        data = re.sub(r'^#SBATCH --mem(?:-per-cpu)?=.*$', f"#SBATCH --mem={profile['memory']}M", data, flags=re.M)
        data = re.sub(r'^#SBATCH --ntasks-per-node=.*$', '#SBATCH --ntasks-per-node=1', data, flags=re.M)
        data = data.replace('/tmp/slurm_logs/', log_directory.rstrip('/') + '/slurm_test_')
        # Batch failures must propagate instead of being hidden by the final echo.
        lines = data.splitlines()
        first_body = next((i for i, line in enumerate(lines[1:], 1) if line and not line.startswith('#')), len(lines))
        lines[first_body:first_body] = ['set -euo pipefail', 'export OMP_NUM_THREADS="${SLURM_CPUS_PER_TASK:-1}"']
        data = '\n'.join(lines) + '\n'
        if path.name.startswith('gpu_'):
            data = re.sub(r'duration = \d+', f'duration = {seconds}', data)
            data = data.replace('range(600)', f'range({seconds})').replace('range(120)', f'range({seconds})')
            minutes = max(2, math.ceil(seconds / 60) + 2)
            data = re.sub(r'^#SBATCH --time=.*$', f'#SBATCH --time={minutes}', data, flags=re.M)
        path.write_text(data)


def sql_text(value):
    """Hex literals avoid shell quoting and SQL-mode-dependent string escaping."""
    return "CONVERT(X'" + str(value).encode().hex() + "' USING utf8mb4)"


class Acceptance:
    def __init__(self, args):
        self.args = args
        self.profile = resource_profile(args.partition, args.gpus_per_node, args.cpus_per_task, args.mem_mb)
        self.run_id = uuid.uuid4().hex[:10]
        self.results = Path(args.results_dir).expanduser() / self.run_id
        self.results.mkdir(parents=True, mode=0o700)
        self.owned = []
        self.user_prefix = [] if args.user == pwd.getpwuid(os.geteuid()).pw_name else ['sudo', '-n', '-u', args.user]
        self.cases = {}
        self.deadline = time.monotonic() + args.timeout
        client = shutil.which('mysql') or shutil.which('mariadb')
        if not client:
            raise RuntimeError('Install the mysql or mariadb client to run database acceptance checks')
        config = Path(args.mysql_defaults_file).expanduser()
        if not config.is_file():
            raise RuntimeError('The MySQL defaults file does not exist')
        if config.stat().st_mode & 0o077:
            raise RuntimeError('The MySQL defaults file must have mode 0600 (no group/other access)')
        self.mysql = [client, '--defaults-file=' + str(config), '--batch', '--raw',
                      '--skip-column-names', '--default-character-set=utf8mb4', '--database=' + args.database]

    def sql(self, query):
        output = command(self.mysql, text='SET SESSION TRANSACTION READ ONLY;\n' + query + ';\n')
        return [line.split('\t') for line in output.splitlines() if line]

    def scalar(self, query):
        rows = self.sql(query)
        return rows[0][0] if rows else None

    def record(self, name, status, detail=''):
        self.cases[name] = dict(status=status, detail=detail)
        print(f'{status}: {name}' + (f' — {detail}' if detail else ''), flush=True)
        self.save()

    def save(self):
        (self.results / 'results.json').write_text(json.dumps(dict(run_id=self.run_id, owned_job_ids=self.owned, cases=self.cases), indent=2) + '\n')

    def wait(self, label, predicate):
        last_notice = 0
        while time.monotonic() < self.deadline:
            if predicate():
                return
            if time.monotonic() - last_notice > 30:
                print('Waiting for ' + label, flush=True)
                last_notice = time.monotonic()
            time.sleep(min(self.args.poll_interval, max(0, self.deadline - time.monotonic())))
        queue = command(self.user_prefix + ['squeue', '--array', '-h', '-j', ','.join(self.owned), '-o', '%i|%T|%r'], check=False) if self.owned else ''
        raise RuntimeError(f'Timed out waiting for {label}. Current test queue:\n{queue}')

    def schema(self):
        columns = {(table, name): (kind.lower(), nullable) for table, name, kind, nullable in self.sql(
            "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name IN ('jobs','job_queue','job_accounting_history')")}
        required = [('jobs', name) for name in ('display_id', 'accounting_id', 'aggregated_sample_id', 'report_time')]
        required += [('job_accounting_history', name) for name in ('accounting_id', 'display_id', 'job_id', 'raw_job_id', 'user', 'account')]
        required += [('job_queue', 'display_id')]
        if any(key not in columns for key in required):
            raise RuntimeError('Monitoring schema is missing required tables/columns; upgrade before running workload tests')
        for table in ('jobs', 'job_accounting_history'):
            if not columns[(table, 'accounting_id')][0].startswith('bigint') or 'unsigned' not in columns[(table, 'accounting_id')][0]:
                raise RuntimeError(table + '.accounting_id must be BIGINT UNSIGNED')
        for name, nullable in [('job_id', 'YES'), ('display_id', 'NO'), ('raw_job_id', 'NO')]:
            if columns[('job_accounting_history', name)][1] != nullable:
                raise RuntimeError('History identity column has incorrect nullability: ' + name)
        for table in ('jobs', 'job_queue'):
            if columns.get((table, 'name'), ('',))[0] not in ('text', 'mediumtext', 'longtext'):
                raise RuntimeError(table + '.name must support long names using TEXT')
        indexes = self.sql("SELECT TABLE_NAME,INDEX_NAME,GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) FROM information_schema.statistics WHERE table_schema=DATABASE() GROUP BY table_name,index_name")
        if not any(table == 'job_accounting_history' and name == 'PRIMARY' and keys == 'accounting_id,display_id' for table, name, keys in indexes):
            raise RuntimeError('History requires PRIMARY KEY (accounting_id,display_id)')
        for expected in [('job_utilization', 'hostname,timestamp'), ('jobs', 'end_time'), ('jobs', 'state,end_time'), ('jobs', 'report_time'), ('job_accounting_history', 'job_id,submit_time'), ('job_accounting_history', 'end_time'), ('job_queue', 'state')]:
            if not any((table, keys) == expected for table, _, keys in indexes):
                raise RuntimeError('Required query index missing: ' + str(expected))
        self.record('schema_and_indexes', 'PASS')

    def submit(self, label, body, *, array=None, hold=False, gpu=False, name=None):
        argv = ['sbatch', '--parsable', '--partition=' + self.args.partition, '--account=' + self.args.account,
                '--job-name=' + (name or 'exp_' + self.run_id + '_' + label), '--nodes=1', '--ntasks=1',
                '--cpus-per-task=' + str(self.profile['cpus']), '--mem=' + str(self.profile['memory']) + 'M',
                '--time=' + str(math.ceil((self.args.timeout + 60) / 60)), '--requeue', '--output=/tmp/slurm_exporter_' + self.run_id + '_%A_%a.out']
        if array:
            argv.append('--array=' + array)
        if hold:
            argv.append('--hold')
        if gpu:
            if self.profile['gpus'] < 1:
                raise RuntimeError('The utilization/requeue test requires a GPU partition')
            argv.append('--gres=gpu:1')
        argv = self.user_prefix + argv
        script = '#!/bin/bash\nset -euo pipefail\n' + body + '\n'
        # Validate the same resource request before creating a job.
        sbatch_index = argv.index('sbatch')
        command(argv[:sbatch_index + 1] + ['--test-only'] + argv[sbatch_index + 1:], text=script)
        job_id = command(argv, text=script).split(';', 1)[0]
        if not re.fullmatch(r'[0-9]+', job_id):
            raise RuntimeError('sbatch did not return a numeric job ID: ' + job_id)
        self.owned.append(job_id)
        self.save()
        print(f'Submitted {label}: {job_id}', flush=True)
        return job_id

    def accounting(self, job_ids):
        output = command(['sacct', '-a', '-X', '--array', '--duplicates', '-n', '-P', '-j', ','.join(job_ids),
                          '--format=JobIDRaw%20,JobID%64,State%32,DBIndex,Submit,Start,End,JobName%512,User,Account'])
        records = []
        for line in output.splitlines():
            fields = line.split('|')
            if len(fields) < 10:
                raise RuntimeError('Incomplete sacct response')
            if '.' in fields[0]:
                continue
            raw, display, state, dbindex, submit, start, end, name, user, account = fields[:10]
            if not raw.isdigit() or not dbindex.isdigit() or not display:
                raise RuntimeError('Invalid Slurm accounting identity')
            records.append(dict(raw=raw, display=display, state=state.split()[0].rstrip('+'), dbindex=dbindex,
                                submit=submit, start=start, end=end, name=name, user=user, account=account))
        return records

    def queue_count(self, parent):
        return int(self.scalar("SELECT COUNT(*) FROM job_queue WHERE display_id IN (" + ','.join(sql_text(parent + '_' + str(i)) for i in range(3)) + ')') or 0)

    def history_matches(self, records):
        ended = [row for row in records if row['end'] not in ('Unknown', 'None', 'N/A', '')]
        if not ended:
            return False
        # One source key can occur repeatedly in sacct output. Match its latest row.
        latest = {(row['dbindex'], row['display']): row for row in sorted(ended, key=lambda row: (row['submit'], row['end']))}
        for row in latest.values():
            if not row['dbindex'].isdigit():
                raise RuntimeError('sacct returned an invalid DBIndex')
            query = ("SELECT CAST(accounting_id AS CHAR),display_id,state,DATE_FORMAT(end_time,'%Y-%m-%dT%H:%i:%s'),`user`,account,CAST(raw_job_id AS CHAR),DATE_FORMAT(submit_time,'%Y-%m-%dT%H:%i:%s'),DATE_FORMAT(start_time,'%Y-%m-%dT%H:%i:%s') FROM job_accounting_history WHERE accounting_id="
                     + row['dbindex'] + ' AND display_id=' + sql_text(row['display']))
            expected = [row[key] for key in ('dbindex', 'display', 'state', 'end', 'user', 'account', 'raw', 'submit', 'start')]
            expected = ['NULL' if value in ('Unknown', 'None', 'N/A', '') else value for value in expected]
            if self.sql(query) != [expected]:
                return False
        return True

    def latest_matches(self, display, expected):
        return int(self.scalar('SELECT COUNT(*) FROM jobs WHERE display_id=' + sql_text(display) + ' AND state=' + sql_text(expected)) or 0) == 1

    def allocation_matches(self, row):
        query = ("SELECT CAST(job_id AS CHAR),CAST(accounting_id AS CHAR),state,"
                 "DATE_FORMAT(submit_time,'%Y-%m-%dT%H:%i:%s'),DATE_FORMAT(start_time,'%Y-%m-%dT%H:%i:%s'),"
                 "DATE_FORMAT(end_time,'%Y-%m-%dT%H:%i:%s') FROM jobs WHERE display_id=" + sql_text(row['display']))
        expected = [row[key] for key in ('raw', 'dbindex', 'state', 'submit', 'start', 'end')]
        expected = ['NULL' if value in ('Unknown', 'None', 'N/A', '') else value for value in expected]
        return self.sql(query) == [expected]

    def endpoints(self):
        for label, url, prefix in [('rest', self.args.rest_exporter_url, 'slurm_'),
                                   ('job', self.args.job_exporter_url, 'slurm_job_')]:
            with urllib.request.urlopen(url.rstrip('/') + '/metrics', timeout=10) as response:
                metrics = response.read().decode()
            if not any(line.startswith(prefix) for line in metrics.splitlines()):
                raise RuntimeError(label + ' exporter returned no expected metric series')
        self.record('exporter_endpoints', 'PASS')
        unit = command(['systemctl', 'show', 'slurm-db-compact.service', '-p', 'ExecStart', '--value'])
        if not unit or '--optimize' in unit or '--allow-table-rebuild' in unit:
            raise RuntimeError('Fresh-deployment compactor must not schedule automatic table rebuilds')
        self.record('compactor_configuration', 'PASS', 'No table rebuild scheduled; no compaction was run')

    def check_connections(self):
        current = self.scalar('SELECT CURRENT_USER()').rsplit('@', 1)[0]
        grants = '\n'.join(row[0] for row in self.sql('SHOW GRANTS'))
        if current != self.args.exporter_db_user and not re.search(r'\b(PROCESS|ALL PRIVILEGES)\b', grants):
            self.record('idle_connections', 'SKIP', 'PROCESS visibility or the exporter database user is required')
            return
        end = min(self.deadline, time.monotonic() + self.args.connection_window)
        if end - time.monotonic() < self.args.connection_window - 1:
            raise RuntimeError('Not enough timeout budget for the connection observation window')
        retained = None
        while True:
            ids = {row[0] for row in self.sql('SELECT ID FROM information_schema.processlist WHERE USER=' + sql_text(self.args.exporter_db_user) + ' AND DB=DATABASE() AND ID<>CONNECTION_ID()')}
            retained = ids if retained is None else retained & ids
            if time.monotonic() >= end:
                break
            time.sleep(min(self.args.poll_interval, end - time.monotonic()))
        if retained:
            raise RuntimeError('Exporter-user database sessions persisted throughout the idle observation window: ' + ','.join(sorted(retained)))
        self.record('idle_connections', 'PASS', 'No exporter-user session survived the entire observation window')

    def run(self):
        self.schema()
        self.endpoints()
        if self.args.require_state_tests and not (self.args.preempted_job and self.args.node_fail_job):
            raise RuntimeError('--require-state-tests needs both --preempted-job and --node-fail-job')
        fault_records = {}
        for state, job_id in [('PREEMPTED', self.args.preempted_job), ('NODE_FAIL', self.args.node_fail_job)]:
            if job_id:
                records = [row for row in self.accounting([job_id]) if row['state'] == state]
                if not records:
                    raise RuntimeError('Supplied job has no ' + state + ' accounting attempt')
                fault_records[state] = records
        completed = self.submit('completed', 'sleep 2')
        failed = self.submit('failed', 'sleep 2; exit 23')
        long_name = 'exp_' + self.run_id + '_' + 'long_name_' * 32
        long_job = self.submit('long_name', 'sleep 2', name=long_name, hold=True)
        ended_array = self.submit('array_completed', 'sleep 3', array='0-2%1')
        active_array = self.submit('array_running', 'sleep ' + str(self.args.timeout), array='0-2%1')
        held_array = self.submit('array_never_started', 'sleep 2', array='0-2', hold=True)
        requeued = self.submit('requeue_utilization', '''if [ "${SLURM_RESTART_COUNT:-0}" -gt 0 ]; then duration=__SAMPLE_SECONDS__; else duration=__HOLD_SECONDS__; fi
python3 - "$duration" <<'WORK'
import math,time,sys
payload=bytearray(16*1024*1024)
end=time.monotonic()+int(sys.argv[1])
while time.monotonic()<end:
    sum(math.sqrt(i) for i in range(10000))
    time.sleep(0.1)
WORK'''.replace('__HOLD_SECONDS__', str(self.args.timeout)).replace('__SAMPLE_SECONDS__', str(self.args.job_seconds)), array='0-0', gpu=True)
        rq_display = requeued + '_0'
        def captured():
            return (self.queue_count(active_array) == 3 and self.queue_count(held_array) == 3
                    and int(self.scalar('SELECT COUNT(*) FROM job_queue WHERE display_id=' + sql_text(long_job)
                                        + ' AND BINARY name=BINARY ' + sql_text(long_name)) or 0) == 1
                    and int(self.scalar('SELECT COUNT(*) FROM jobs WHERE display_id IN (' + ','.join(sql_text(active_array + '_' + str(i)) for i in range(3)) + ") AND state='RUNNING'") or 0) > 0
                    and self.latest_matches(rq_display, 'RUNNING')
                    and int(self.scalar('SELECT COUNT(*) FROM job_utilization WHERE job_id=(SELECT job_id FROM jobs WHERE display_id=' + sql_text(rq_display) + ')') or 0) > 0)
        self.wait('expanded array snapshots, running allocation and utilization samples', captured)
        if int(self.scalar('SELECT COUNT(*) FROM jobs WHERE display_id IN (' + ','.join(sql_text(held_array + '_' + str(i)) for i in range(3)) + ')') or 0):
            raise RuntimeError('Never-allocated pending tasks were incorrectly stored as allocations')
        self.record('running_and_pending_arrays', 'PASS')
        command(self.user_prefix + ['scontrol', 'release', long_job])
        command(self.user_prefix + ['scancel', active_array, held_array])
        command(self.user_prefix + ['scontrol', 'requeuehold', rq_display])
        def cancelled_and_held():
            records = self.accounting([active_array, held_array])
            displays = {row['display'] for row in records if row['state'] == 'CANCELLED'}
            expected = {parent + '_' + str(i) for parent in (active_array, held_array) for i in range(3)}
            return expected <= displays and self.history_matches([row for row in records if row['display'] in expected]) and self.latest_matches(rq_display, 'PENDING')
        self.wait('cancelled sibling history and pending requeue', cancelled_and_held)
        invalid = self.scalar('SELECT COUNT(*) FROM job_accounting_history WHERE display_id IN (' + ','.join(sql_text(held_array + '_' + str(i)) for i in range(3)) + ') AND (job_id IS NOT NULL OR start_time IS NOT NULL)')
        if int(invalid or 0):
            raise RuntimeError('Never-started terminal siblings must have NULL allocation IDs and start times')
        self.record('terminal_array_identity', 'PASS', 'All three never-started siblings are independently retained')
        self.record('pending_requeue', 'PASS')
        command(self.user_prefix + ['scontrol', 'release', rq_display])
        terminal_ids = [completed, failed, long_job, ended_array, requeued]
        def ended():
            records = self.accounting(terminal_ids)
            expected = {completed: 'COMPLETED', failed: 'FAILED', long_job: 'COMPLETED', rq_display: 'COMPLETED'}
            for display, state in expected.items():
                matching = [row for row in records if row['display'] == display]
                if not matching:
                    return False
                latest = max(matching, key=lambda row: (row['submit'], int(row['dbindex']), row['end']))
                if latest['state'] != state or not self.allocation_matches(latest):
                    return False
            if len({row['display'] for row in records if row['display'].startswith(ended_array + '_') and row['state'] == 'COMPLETED'}) != 3:
                return False
            return self.history_matches(records)
        self.wait('final accounting states and completed array history', ended)
        long_records = [row for row in self.accounting([long_job]) if row['display'] == long_job]
        if not long_records:
            raise RuntimeError('The long-name job has no accounting record')
        latest_long = max(long_records, key=lambda row: (row['submit'], int(row['dbindex']), row['end']))
        if self.scalar('SELECT name FROM jobs WHERE job_id=' + long_job) != latest_long['name']:
            raise RuntimeError('The job name does not match Slurm accounting')
        self.record('completed_failed_and_long_names', 'PASS')
        self.record('completed_arrays_and_requeue_outcome', 'PASS')
        self.wait('utilization aggregation watermark', lambda: int(self.scalar('SELECT COUNT(*) FROM jobs j WHERE j.display_id=' + sql_text(rq_display) + ' AND j.aggregated_sample_id>0 AND j.avg_gpu_util=0 AND j.aggregated_sample_id>=(SELECT MAX(id) FROM job_utilization WHERE job_id=j.job_id AND timestamp>=j.start_time AND timestamp<=j.end_time)') or 0) == 1)
        self.record('zero_gpu_utilization_aggregation', 'PASS', 'CPU-only sample path on a GPU allocation; positive GPU load is not claimed')
        for state, job_id in [('PREEMPTED', self.args.preempted_job), ('NODE_FAIL', self.args.node_fail_job)]:
            if not job_id:
                self.record(state, 'SKIP', 'Supply an existing fault-test job ID; no nodes or QoS are changed')
                continue
            records = fault_records[state]
            self.wait(state + ' history preservation', lambda: self.history_matches(records))
            self.record(state, 'PASS')
        self.check_connections()

    def cleanup(self):
        if self.owned:
            command(self.user_prefix + ['scancel', *self.owned], check=False)
        self.save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('profile', 'normalize', 'run'))
    parser.add_argument('--partition', default='compute')
    parser.add_argument('--gpus-per-node', default='auto')
    parser.add_argument('--cpus-per-task', type=positive, default=1)
    parser.add_argument('--mem-mb', type=positive, default=1024)
    parser.add_argument('--job-seconds', type=positive, default=90)
    parser.add_argument('--script-dir')
    parser.add_argument('--log-dir', default='/tmp')
    parser.add_argument('--mysql-defaults-file')
    parser.add_argument('--database', default='slurm_jobs')
    parser.add_argument('--job-exporter-url', default='http://localhost:9902')
    parser.add_argument('--rest-exporter-url', default='http://localhost:9901')
    parser.add_argument('--account', default='training')
    parser.add_argument('--user', default=os.environ.get('SUDO_USER') or getpass.getuser())
    parser.add_argument('--timeout', type=positive, default=1800)
    parser.add_argument('--poll-interval', type=positive, default=5)
    parser.add_argument('--connection-window', type=positive, default=90)
    parser.add_argument('--exporter-db-user', default='slurm_exporter')
    parser.add_argument('--results-dir', default='~/slurm-exporter-tests')
    parser.add_argument('--preempted-job', type=positive)
    parser.add_argument('--node-fail-job', type=positive)
    parser.add_argument('--require-state-tests', action='store_true')
    args = parser.parse_args()
    if args.action in ('profile', 'normalize'):
        profile = resource_profile(args.partition, args.gpus_per_node, args.cpus_per_task, args.mem_mb)
        if args.action == 'normalize':
            if not args.script_dir:
                parser.error('--script-dir is required for normalize')
            normalize_scripts(args.script_dir, profile, args.job_seconds, args.log_dir)
        else:
            print(profile['cpus'], profile['memory'], profile['gpus'], profile['nodes'])
        return 0
    if not args.mysql_defaults_file:
        parser.error('--mysql-defaults-file is required for run')
    # IDs supplied as integers must become command/SQL strings without float conversion.
    args.preempted_job = str(args.preempted_job) if args.preempted_job else None
    args.node_fail_job = str(args.node_fail_job) if args.node_fail_job else None
    suite = Acceptance(args)
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    try:
        suite.run()
    except KeyboardInterrupt:
        suite.record('acceptance', 'FAIL', 'Interrupted; cancelling only this run’s jobs')
        return 130
    except Exception as error:
        suite.record('acceptance', 'FAIL', str(error))
        return 1
    finally:
        suite.cleanup()
        print('Results:', suite.results / 'results.json')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        print('ERROR:', error, file=sys.stderr)
        raise SystemExit(1)
