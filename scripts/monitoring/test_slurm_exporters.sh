#!/bin/bash
#
# Test script for Slurm exporters
# Generates Slurm accounting, job, user, reservation, and exporter metric data.
#
# Usage: ./test_slurm_exporters.sh [OPTIONS]
#
set -e

# Configuration
CLUSTER=${CLUSTER:-}
REST_EXPORTER_URL=${REST_EXPORTER_URL:-http://localhost:9901}  # slurm_rest_exporter.py
JOB_EXPORTER_URL=${JOB_EXPORTER_URL:-http://localhost:9902}    # slurm_job_exporter.py
TEST_PARTITION=${TEST_PARTITION:-compute}
TEST_USER=${TEST_USER:-${SUDO_USER:-$USER}}
GPUS_PER_NODE=${GPUS_PER_NODE:-auto}
TEST_CPUS_PER_TASK=${TEST_CPUS_PER_TASK:-1}
TEST_MEM_MB=${TEST_MEM_MB:-1024}
GPU_JOB_SECONDS=${GPU_JOB_SECONDS:-90}
JOB_LOG_DIR=${JOB_LOG_DIR:-/tmp}
MYSQL_DEFAULTS_FILE=${MYSQL_DEFAULTS_FILE:-}
TEST_ACCOUNT=${TEST_ACCOUNT:-training}
TEST_TIMEOUT=${TEST_TIMEOUT:-1800}
CONNECTION_WINDOW=${CONNECTION_WINDOW:-90}
EXPORTER_DB_USER=${EXPORTER_DB_USER:-slurm_exporter}
TEST_DATABASE=${TEST_DATABASE:-slurm_jobs}
PREEMPTED_JOB=
NODE_FAIL_JOB=
REQUIRE_STATE_TESTS=false
AVAILABLE_NODES=0
SUBMISSION_FAILURES=0
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CHECKS_HELPER="$SCRIPT_DIR/slurm_exporter_checks.py"
JOB_SCRIPT_DIR=${JOB_SCRIPT_DIR:-/tmp/slurm_test_jobs}
METRICS_DIR=${METRICS_DIR:-$JOB_SCRIPT_DIR}
RUN_TAG="$(date +%s)_$$_$(od -An -N8 -tx1 /dev/urandom | tr -d '[:space:]')"
STATE_DIR=${SLURM_EXPORTER_TEST_STATE_DIR:-"$HOME/.slurm-exporter-tests/legacy"}
RESERVATION_NAME=${RESERVATION_NAME:-test_resv_$RUN_TAG}

# Users to use for job submission (space-separated, must exist on all nodes)
# Default: current user. Set TEST_USERS="ubuntu alice bob" for multiple users.
TEST_USERS=${TEST_USERS:-$TEST_USER}

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log() { echo -e "${GREEN}[INFO]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
err() { echo -e "${RED}[ERROR]${NC} $1"; }
section() { echo -e "\n${BLUE}=== $1 ===${NC}"; }

ensure_state_dir() {
    (umask 077; mkdir -p "$STATE_DIR" && touch "$STATE_DIR/jobs" "$STATE_DIR/reservations")
}

gpu_count_at_most() {
    local requested=$1

    if (( GPUS_PER_NODE < requested )); then
        echo "$GPUS_PER_NODE"
    else
        echo "$requested"
    fi
}

parse_resource_options() {
    local option value
    while [ $# -gt 0 ]; do
        option=$1
        case "$option" in
            --gpus-per-node|--cpus-per-task|--mem-mb|--job-seconds|--partition|--account|--mysql-defaults-file|--database|--timeout|--connection-window|--preempted-job|--node-fail-job)
                shift
                if [ $# -eq 0 ]; then err "$option requires a value"; return 1; fi
                value=$1
                ;;
            --gpus-per-node=*|--cpus-per-task=*|--mem-mb=*|--job-seconds=*|--partition=*|--account=*|--mysql-defaults-file=*|--database=*|--timeout=*|--connection-window=*|--preempted-job=*|--node-fail-job=*)
                value=${option#*=}
                option=${option%%=*}
                ;;
            --require-state-tests) REQUIRE_STATE_TESTS=true; shift; continue ;;
            --setup-accounts|--setup-users|--create-scripts|--submit-jobs|--submit-cpu-jobs|--submit-gpu-jobs|--generate-history|--create-reservation|--check-metrics|--verify-metrics|--show-status|--cleanup|--undo-setup|--full-test|--all|--help|-h|--show-resources|--accounting-tests|--pr1095-tests)
                shift; continue ;;
            *) err "Unknown option: $option"; return 1 ;;
        esac
        if [[ -z "$value" || "$value" == --* ]]; then err "$option requires a value"; return 1; fi
        case "$option" in
            --gpus-per-node) GPUS_PER_NODE=$value ;;
            --cpus-per-task) TEST_CPUS_PER_TASK=$value ;;
            --mem-mb) TEST_MEM_MB=$value ;;
            --job-seconds) GPU_JOB_SECONDS=$value ;;
            --partition) TEST_PARTITION=$value ;;
            --account) TEST_ACCOUNT=$value ;;
            --mysql-defaults-file) MYSQL_DEFAULTS_FILE=$value ;;
            --database) TEST_DATABASE=$value ;;
            --timeout) TEST_TIMEOUT=$value ;;
            --connection-window) CONNECTION_WINDOW=$value ;;
            --preempted-job) PREEMPTED_JOB=$value ;;
            --node-fail-job) NODE_FAIL_JOB=$value ;;
        esac
        shift
    done
    if [[ "$GPUS_PER_NODE" != auto && ! "$GPUS_PER_NODE" =~ ^[1-9][0-9]*$ ]]; then
        err "--gpus-per-node must be auto or a positive integer"; return 1
    fi
    for value in "$TEST_CPUS_PER_TASK" "$TEST_MEM_MB" "$GPU_JOB_SECONDS" "$TEST_TIMEOUT" "$CONNECTION_WINDOW"; do
        if ! [[ "$value" =~ ^[1-9][0-9]*$ ]]; then err "Resource and timeout options require positive integers"; return 1; fi
    done
}

detect_resources() {
    local profile
    profile=$(python3 "$CHECKS_HELPER" profile --partition "$TEST_PARTITION" \
        --gpus-per-node "$GPUS_PER_NODE" --cpus-per-task "$TEST_CPUS_PER_TASK" --mem-mb "$TEST_MEM_MB") || return 1
    read -r TEST_CPUS_PER_TASK TEST_MEM_MB GPUS_PER_NODE AVAILABLE_NODES <<< "$profile"
    log "Partition $TEST_PARTITION: $AVAILABLE_NODES eligible node(s), $GPUS_PER_NODE GPU(s)/node; jobs request $TEST_CPUS_PER_TASK CPU(s), $TEST_MEM_MB MiB/node"
}

run_accounting_tests() {
    local args=(run --partition "$TEST_PARTITION" --account "$TEST_ACCOUNT" --user "$TEST_USER"
        --gpus-per-node "$GPUS_PER_NODE" --cpus-per-task "$TEST_CPUS_PER_TASK" --mem-mb "$TEST_MEM_MB"
        --database "$TEST_DATABASE" --job-seconds "$GPU_JOB_SECONDS" --job-exporter-url "$JOB_EXPORTER_URL" --rest-exporter-url "$REST_EXPORTER_URL" --timeout "$TEST_TIMEOUT" --connection-window "$CONNECTION_WINDOW"
        --exporter-db-user "$EXPORTER_DB_USER")
    if [[ -z "$MYSQL_DEFAULTS_FILE" ]]; then err "--accounting-tests requires --mysql-defaults-file"; return 1; fi
    args+=(--mysql-defaults-file "$MYSQL_DEFAULTS_FILE")
    [[ -z "$PREEMPTED_JOB" ]] || args+=(--preempted-job "$PREEMPTED_JOB")
    [[ -z "$NODE_FAIL_JOB" ]] || args+=(--node-fail-job "$NODE_FAIL_JOB")
    [[ "$REQUIRE_STATE_TESTS" != true ]] || args+=(--require-state-tests)
    python3 "$CHECKS_HELPER" "${args[@]}"
}

# =============================================================================
# Account Setup - Hierarchical test accounts
# =============================================================================
setup_accounts() {
    section "Setting up hierarchical Slurm accounts"

    # Create root account if needed
    log "Creating root account..."
    sudo sacctmgr -i add account root description="Root Account" organization="Test" 2>/dev/null || true

    # Level 1: Top-level teams
    log "Creating Level 1 accounts (teams)..."
    for team in ai engineering research; do
        sudo sacctmgr -i add account $team parent=root description="$team team" 2>/dev/null || true
    done

    # Level 2: Sub-teams
    log "Creating Level 2 accounts (sub-teams)..."
    sudo sacctmgr -i add account ml parent=ai description="Machine Learning" 2>/dev/null || true
    sudo sacctmgr -i add account infra parent=ai description="Infrastructure" 2>/dev/null || true
    sudo sacctmgr -i add account hpc parent=engineering description="HPC Team" 2>/dev/null || true
    sudo sacctmgr -i add account devops parent=engineering description="DevOps Team" 2>/dev/null || true
    sudo sacctmgr -i add account data parent=research description="Data Science" 2>/dev/null || true
    sudo sacctmgr -i add account analytics parent=research description="Analytics" 2>/dev/null || true

    # Level 3: Projects
    log "Creating Level 3 accounts (projects)..."
    sudo sacctmgr -i add account training parent=ml description="ML Training" 2>/dev/null || true
    sudo sacctmgr -i add account inference parent=ml description="ML Inference" 2>/dev/null || true
    sudo sacctmgr -i add account benchmark parent=hpc description="Benchmarking" 2>/dev/null || true
    sudo sacctmgr -i add account simulation parent=hpc description="Simulations" 2>/dev/null || true

    log "Accounts created successfully"
    echo ""
    sacctmgr show account format=Account%20,ParentName%15,Description%30
}

# =============================================================================
# User Setup - Add existing users to Slurm accounts
# =============================================================================
setup_users() {
    section "Setting up user associations"

    # All accounts to add users to
    local all_accounts=("training" "inference" "ml" "benchmark" "simulation" "hpc" "data" "analytics" "ai" "engineering" "research")

    # Add each user in TEST_USERS to all accounts
    for user in $TEST_USERS; do
        # Verify user exists on system
        if ! id "$user" &>/dev/null; then
            warn "User $user does not exist on this system - skipping"
            continue
        fi

        log "Adding user $user to all test accounts..."
        for account in "${all_accounts[@]}"; do
            sudo sacctmgr -i add user "$user" account="$account" 2>/dev/null || true
        done
    done

    log "User associations configured"
    echo ""
    sacctmgr show user withassoc format=User%15,Account%20,DefaultAccount%15
}

# =============================================================================
# Job Scripts - Create CPU and GPU test workloads
# =============================================================================
create_job_scripts() {
    section "Creating test job scripts"
    detect_resources

    local gpu_multi_count
    local gpu_memory_count
    gpu_multi_count=$(gpu_count_at_most 4)
    gpu_memory_count=$(gpu_count_at_most 2)

    mkdir -p "$JOB_SCRIPT_DIR"


    # Short CPU job (1-2 minutes)
    cat > "$JOB_SCRIPT_DIR/short_cpu.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=short_cpu
#SBATCH --time=00:05:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=512M
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Short CPU job started on $(hostname) at $(date)"
echo "Using $SLURM_CPUS_PER_TASK CPUs"

# Light CPU work for ~1-2 minutes
for i in {1..60}; do
    awk 'BEGIN{for(i=0;i<50000;i++)x+=sin(i)}' &
done
wait

echo "Job completed at $(date)"
EOF

    # Medium CPU job (5-10 minutes)
    cat > "$JOB_SCRIPT_DIR/medium_cpu.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=medium_cpu
#SBATCH --time=00:15:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=1G
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Medium CPU job started on $(hostname) at $(date)"

# CPU stress for ~5 minutes
end_time=$((SECONDS + 300))
while [ $SECONDS -lt $end_time ]; do
    for i in $(seq 1 $SLURM_CPUS_PER_TASK); do
        awk 'BEGIN{for(i=0;i<100000;i++)x+=sin(i)*cos(i)}' &
    done
    wait
done

echo "Job completed at $(date)"
EOF

    # Long CPU job (15-30 minutes)
    cat > "$JOB_SCRIPT_DIR/long_cpu.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=long_cpu
#SBATCH --time=00:45:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=2G
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Long CPU job started on $(hostname) at $(date)"

# Run for ~20 minutes
for round in {1..20}; do
    echo "Round $round/20 at $(date)"
    for i in $(seq 1 $SLURM_CPUS_PER_TASK); do
        awk 'BEGIN{for(i=0;i<200000;i++)x+=sin(i)*cos(i)}' &
    done
    wait
    sleep 30
done

echo "Job completed at $(date)"
EOF

    # Multi-node job (uses 2+ nodes)
    cat > "$JOB_SCRIPT_DIR/multinode.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=multinode
#SBATCH --time=00:10:00
#SBATCH --nodes=2
#SBATCH --ntasks-per-node=2
#SBATCH --cpus-per-task=2
#SBATCH --mem-per-cpu=256M
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Multi-node job started at $(date)"
echo "Nodes: $SLURM_JOB_NODELIST"
echo "Tasks: $SLURM_NTASKS"

srun hostname
srun bash -c 'for i in {1..100}; do awk "BEGIN{for(j=0;j<50000;j++)x+=sin(j)}"; done'

echo "Job completed at $(date)"
EOF

    # Array job
    cat > "$JOB_SCRIPT_DIR/array_job.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=array_test
#SBATCH --time=00:05:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=256M
#SBATCH --array=1-5
#SBATCH --output=/tmp/slurm_logs/%x_%A_%a.out
#SBATCH --error=/tmp/slurm_logs/%x_%A_%a.err

echo "Array task $SLURM_ARRAY_TASK_ID of $SLURM_ARRAY_TASK_COUNT started"
sleep $((20 + SLURM_ARRAY_TASK_ID * 10))
awk "BEGIN{for(i=0;i<$((SLURM_ARRAY_TASK_ID * 50000));i++)x+=sin(i)}"
echo "Task $SLURM_ARRAY_TASK_ID completed"
EOF

    # Job that will fail
    cat > "$JOB_SCRIPT_DIR/fail_job.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=fail_test
#SBATCH --time=00:02:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=128M
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "This job will fail intentionally"
sleep 10
exit 1
EOF

    # Memory-intensive job
    cat > "$JOB_SCRIPT_DIR/memory_job.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=memory_test
#SBATCH --time=00:10:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=2G
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Memory-intensive job started"

# Allocate and use memory
python3 -c "
import time
data = []
for i in range(50):
    data.append([x*x for x in range(100000)])
    print(f'Allocated block {i+1}/50')
    time.sleep(5)
print('Memory test completed')
" 2>/dev/null || {
    # Fallback if python not available
    dd if=/dev/zero of=/tmp/memtest_$SLURM_JOB_ID bs=1M count=500
    sleep 120
    rm -f /tmp/memtest_$SLURM_JOB_ID
}

echo "Job completed"
EOF

    # Quick job for rapid testing
    cat > "$JOB_SCRIPT_DIR/quick_job.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=quick
#SBATCH --time=00:01:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=128M
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Quick job on $(hostname)"
sleep 15
echo "Done"
EOF

    if (( GPUS_PER_NODE > 0 )); then
    # ===========================================
    # GPU jobs sized for the configured GPUs per node
    # ===========================================
    log "Configuring GPU jobs for $GPUS_PER_NODE GPU(s) per node"

    # Single GPU workload (duration is configured below)
    cat > "$JOB_SCRIPT_DIR/gpu_single.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=gpu_single
#SBATCH --time=00:15:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --gres=gpu:1
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Single GPU job started on $(hostname) at $(date)"
echo "CUDA_VISIBLE_DEVICES: $CUDA_VISIBLE_DEVICES"
nvidia-smi

# GPU stress using PyTorch matrix operations
python3 << 'PYTHON'
import torch
import time

device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
print(f"Using device: {device}")

# Matrix multiplication stress test
size = 8192
duration = 600  # 10 minutes
start = time.time()

while time.time() - start < duration:
    a = torch.randn(size, size, device=device)
    b = torch.randn(size, size, device=device)
    c = torch.mm(a, b)
    torch.cuda.synchronize()
    if int(time.time() - start) % 60 == 0:
        print(f"Running for {int(time.time() - start)}s...")

print("GPU stress test completed")
PYTHON

echo "Job completed at $(date)"
EOF

    # Multi-GPU workload (up to four configured GPUs)
    cat > "$JOB_SCRIPT_DIR/gpu_multi.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=gpu_multi
#SBATCH --time=00:20:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=32
#SBATCH --mem=128G
#SBATCH --gres=gpu:__GPU_MULTI_COUNT__
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Multi-GPU job started on $(hostname) at $(date)"
echo "CUDA_VISIBLE_DEVICES: $CUDA_VISIBLE_DEVICES"
nvidia-smi

# Multi-GPU stress
python3 << 'PYTHON'
import torch
from concurrent.futures import ThreadPoolExecutor
import time
import os

def gpu_worker(gpu_id, duration):
    torch.cuda.set_device(gpu_id)
    device = torch.device(f'cuda:{gpu_id}')
    print(f"Worker started on GPU {gpu_id}")

    size = 8192
    start = time.time()
    ops = 0

    while time.time() - start < duration:
        a = torch.randn(size, size, device=device)
        b = torch.randn(size, size, device=device)
        c = torch.mm(a, b)
        torch.cuda.synchronize()
        ops += 1

    print(f"GPU {gpu_id}: completed {ops} operations")

if __name__ == '__main__':
    num_gpus = torch.cuda.device_count()
    print(f"Found {num_gpus} GPUs")

    duration = 900  # 15 minutes
    if not num_gpus:
        raise RuntimeError("No CUDA device visible to the GPU allocation")
    with ThreadPoolExecutor(max_workers=num_gpus) as workers:
        futures = [workers.submit(gpu_worker, gpu_id, duration) for gpu_id in range(num_gpus)]
        for future in futures:
            future.result()

    print("All GPU workers completed")
PYTHON

echo "Job completed at $(date)"
EOF

    # Full node GPU workload (all configured GPUs)
    cat > "$JOB_SCRIPT_DIR/gpu_fullnode.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=gpu_fullnode
#SBATCH --time=00:30:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=64
#SBATCH --mem=256G
#SBATCH --gres=gpu:__GPUS_PER_NODE__
#SBATCH --exclusive
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Full node GPU job started on $(hostname) at $(date)"
nvidia-smi

python3 << 'PYTHON'
import torch
from concurrent.futures import ThreadPoolExecutor
import time

def gpu_stress(gpu_id, duration):
    torch.cuda.set_device(gpu_id)
    device = torch.device(f'cuda:{gpu_id}')

    # Larger matrices for full utilization
    size = 10240
    start = time.time()

    while time.time() - start < duration:
        a = torch.randn(size, size, device=device)
        b = torch.randn(size, size, device=device)
        c = torch.mm(a, b)
        # Also do some memory operations
        d = c.clone()
        e = torch.sigmoid(d)
        torch.cuda.synchronize()

if __name__ == '__main__':
    num_gpus = torch.cuda.device_count()
    duration = 1200  # 20 minutes

    if not num_gpus:
        raise RuntimeError("No CUDA device visible to the GPU allocation")
    with ThreadPoolExecutor(max_workers=num_gpus) as workers:
        futures = [workers.submit(gpu_stress, gpu_id, duration) for gpu_id in range(num_gpus)]
        for future in futures:
            future.result()
PYTHON

echo "Job completed at $(date)"
EOF

    # Two-node GPU workload (one task per node handles visible GPUs)
    cat > "$JOB_SCRIPT_DIR/gpu_multinode.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=gpu_multinode
#SBATCH --time=00:30:00
#SBATCH --nodes=2
#SBATCH --ntasks-per-node=__GPUS_PER_NODE__
#SBATCH --cpus-per-task=8
#SBATCH --mem=256G
#SBATCH --gres=gpu:__GPUS_PER_NODE__
#SBATCH --exclusive
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Multi-node GPU job started at $(date)"
echo "Nodes: $SLURM_JOB_NODELIST"
echo "Tasks: $SLURM_NTASKS"

srun bash -c '
echo "Task $SLURM_PROCID on $(hostname) GPU $CUDA_VISIBLE_DEVICES"
nvidia-smi -L

python3 << PYTHON
import torch
import time

devices = [torch.device(f"cuda:{i}") for i in range(torch.cuda.device_count())]
if not devices:
    raise RuntimeError("No CUDA device visible to the GPU allocation")

size = 8192
duration = 1200  # 20 minutes
start = time.time()

while time.time() - start < duration:
    for device in devices:
        a = torch.randn(size, size, device=device)
        b = torch.randn(size, size, device=device)
        c = torch.mm(a, b)
        torch.cuda.synchronize(device)

print("All visible GPUs on $(hostname) completed")
PYTHON
'

echo "Job completed at $(date)"
EOF

    # GPU memory stress job
    cat > "$JOB_SCRIPT_DIR/gpu_memory.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=gpu_memory
#SBATCH --time=00:15:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --gres=gpu:__GPU_MEMORY_COUNT__
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "GPU memory stress job on $(hostname)"
nvidia-smi

python3 << 'PYTHON'
import torch
import time

# Allocate large tensors to use GPU memory
tensors = []
for gpu_id in range(torch.cuda.device_count()):
    device = torch.device(f'cuda:{gpu_id}')
    free_bytes, _ = torch.cuda.mem_get_info(device)
    elements = max(1, int(free_bytes * 0.20) // 4)
    t = torch.empty(elements, dtype=torch.float32, device=device).normal_()
    tensors.append(t)
    print(f"GPU {gpu_id}: allocated {elements * 4} bytes (20% of free VRAM)")

# Keep memory allocated and do some work
for i in range(600):  # 10 minutes
    for t in tensors:
        t.mul_(1.000001)
    if i % 60 == 0:
        print(f"Running for {i}s...")
    time.sleep(1)
PYTHON

echo "Job completed at $(date)"
EOF

    # Quick GPU test job
    cat > "$JOB_SCRIPT_DIR/gpu_quick.sh" << 'EOF'
#!/bin/bash
#SBATCH --job-name=gpu_quick
#SBATCH --time=00:05:00
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=16G
#SBATCH --gres=gpu:1
#SBATCH --output=/tmp/slurm_logs/%x_%j.out
#SBATCH --error=/tmp/slurm_logs/%x_%j.err

echo "Quick GPU test on $(hostname)"
nvidia-smi

python3 << 'PYTHON'
import torch
import time

device = torch.device('cuda')
size = 4096

for i in range(120):  # 2 minutes
    a = torch.randn(size, size, device=device)
    b = torch.randn(size, size, device=device)
    c = torch.mm(a, b)
    torch.cuda.synchronize()
    time.sleep(1)

print("Quick GPU test done")
PYTHON
EOF

    sed -i.bak "s/__GPU_MULTI_COUNT__/$gpu_multi_count/g" "$JOB_SCRIPT_DIR/gpu_multi.sh"
    sed -i.bak "s/__GPU_MEMORY_COUNT__/$gpu_memory_count/g" "$JOB_SCRIPT_DIR/gpu_memory.sh"
    sed -i.bak "s/__GPUS_PER_NODE__/$GPUS_PER_NODE/g" \
        "$JOB_SCRIPT_DIR/gpu_fullnode.sh" \
        "$JOB_SCRIPT_DIR/gpu_multinode.sh"
    rm -f "$JOB_SCRIPT_DIR"/*.bak
    else
        local script
        for script in gpu_single gpu_multi gpu_fullnode gpu_multinode gpu_memory gpu_quick; do
            rm -f "$JOB_SCRIPT_DIR/$script.sh"
        done
        log "CPU-only partition: no GPU scripts generated"
    fi

    python3 "$CHECKS_HELPER" normalize --script-dir "$JOB_SCRIPT_DIR" --partition "$TEST_PARTITION" \
        --gpus-per-node "$GPUS_PER_NODE" --cpus-per-task "$TEST_CPUS_PER_TASK" --mem-mb "$TEST_MEM_MB" \
        --job-seconds "$GPU_JOB_SECONDS" --log-dir "$JOB_LOG_DIR"

    chmod +x "$JOB_SCRIPT_DIR"/*.sh
    log "Job scripts created in $JOB_SCRIPT_DIR"
    ls -la "$JOB_SCRIPT_DIR"
}

# =============================================================================
# Helper: Submit job as specific user
# =============================================================================
submit_as_user() {
    local user=$1
    local account=$2
    local script=$3
    local extra_args=${4:-}
    local job_name="smtest_${RUN_TAG}_$(basename "$script" .sh)"
    local output job_id

    local command_prefix=()
    local extra=()
    if [[ "$user" != "$(id -un)" ]]; then
        command_prefix=(sudo -n -u "$user")
    fi
    read -r -a extra <<< "$extra_args"
    ensure_state_dir || { err "Cannot prepare test state in $STATE_DIR"; return 1; }
    if ! "${command_prefix[@]}" sbatch --test-only --job-name="$job_name" --account="$account" --partition="$TEST_PARTITION" "${extra[@]}" "$script"; then
        err "Preflight rejected $script for user=$user account=$account; no job submitted"
        ((++SUBMISSION_FAILURES))
        return 1
    fi
    if ! output=$("${command_prefix[@]}" sbatch --parsable --job-name="$job_name" --account="$account" --partition="$TEST_PARTITION" "${extra[@]}" "$script"); then
        ((++SUBMISSION_FAILURES))
        return 1
    fi
    job_id=${output%%;*}
    if [[ ! $job_id =~ ^[0-9]+$ ]]; then
        err "Could not record submitted job ID: $output; inspect the queue manually"
        ((++SUBMISSION_FAILURES))
        return 1
    fi
    if ! printf '%s|%s|%s\n' "$job_id" "$user" "$job_name" >> "$STATE_DIR/jobs"; then
        err "Could not record job $job_id in $STATE_DIR/jobs; inspect it manually"
        ((++SUBMISSION_FAILURES))
        return 1
    fi
    log "Submitted job $job_id ($job_name)"
}

# =============================================================================
# Helper: Get user from TEST_USERS list (cycles through)
# =============================================================================
get_test_user() {
    local index=$1
    local users_array=($TEST_USERS)
    local count=${#users_array[@]}
    echo "${users_array[$((index % count))]}"
}

# =============================================================================
# Helper: Detect GPU resources
# =============================================================================
has_gpu_resources() {
    (( GPUS_PER_NODE > 0 ))
}

# =============================================================================
# Submit Jobs - Generate workload data with GPU jobs
# =============================================================================
submit_jobs() {
    section "Submitting test jobs (CPU + GPU)"

    create_job_scripts


    log "Using users: $TEST_USERS"

    SUBMISSION_FAILURES=0
    local submitted=0
    local user_idx=0

    # Define accounts to use
    local gpu_accounts=("training" "ml" "benchmark" "simulation" "data")
    local cpu_accounts=("training" "inference" "benchmark" "hpc" "data" "analytics")

    # =====================================================
    # GPU Jobs - Cycle through users and accounts
    # =====================================================
    if has_gpu_resources; then
        log "Submitting GPU jobs..."

        for account in "${gpu_accounts[@]}"; do
            local user=$(get_test_user $user_idx)
            log "$user: GPU jobs (account=$account)"

            submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_single.sh" && ((++submitted)) || true
            submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_multi.sh" && ((++submitted)) || true
            submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_quick.sh" && ((++submitted)) || true

            ((++user_idx))
        done

        # Full node and multi-node jobs
        user=$(get_test_user 0)
        log "$user: Full node GPU job (account=training)"
        submit_as_user "$user" "training" "$JOB_SCRIPT_DIR/gpu_fullnode.sh" && ((++submitted)) || true

        user=$(get_test_user 1)
        log "$user: Multi-node GPU job (account=benchmark)"
        if (( AVAILABLE_NODES >= 2 )); then
            submit_as_user "$user" "benchmark" "$JOB_SCRIPT_DIR/gpu_multinode.sh" && ((++submitted)) || true
        else
            warn "Skipping multi-node job: fewer than two eligible nodes or partition MaxNodes < 2"
        fi
    else
        warn "No GPU resources detected by sinfo; skipping GPU job submissions"
    fi

    # =====================================================
    # CPU Jobs - Cycle through users and accounts
    # =====================================================
    log "Submitting CPU jobs..."

    user_idx=0
    for account in "${cpu_accounts[@]}"; do
        local user=$(get_test_user $user_idx)
        log "$user: CPU jobs (account=$account)"

        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/short_cpu.sh" && ((++submitted)) || true
        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/medium_cpu.sh" && ((++submitted)) || true

        ((++user_idx))
    done

    # Multi-node CPU job
    user=$(get_test_user 0)
    if (( AVAILABLE_NODES >= 2 )); then
        submit_as_user "$user" "hpc" "$JOB_SCRIPT_DIR/multinode.sh" && ((++submitted)) || true
    else
        warn "Skipping multi-node job: fewer than two eligible nodes or partition MaxNodes < 2"
    fi

    # Array job
    user=$(get_test_user 1)
    submit_as_user "$user" "training" "$JOB_SCRIPT_DIR/array_job.sh" && ((++submitted)) || true

    # =====================================================
    # Failing jobs for metrics variety
    # =====================================================
    log "Submitting jobs that will fail (for error metrics)..."
    user=$(get_test_user 0)
    submit_as_user "$user" "training" "$JOB_SCRIPT_DIR/fail_job.sh" && ((++submitted)) || true
    submit_as_user "$user" "benchmark" "$JOB_SCRIPT_DIR/fail_job.sh" && ((++submitted)) || true

    log "Submitted $submitted jobs"
    echo ""
    echo "=== Job Queue ==="
    squeue -o "%.8i %.12j %.10u %.12a %.8T %.10M %.6D %.4C %R" | head -30
    if (( SUBMISSION_FAILURES > 0 )); then
        err "$SUBMISSION_FAILURES job submission(s) failed preflight/submission"
        return 1
    fi
}

# =============================================================================
# Submit CPU-only Jobs
# =============================================================================
submit_cpu_jobs() {
    section "Submitting CPU-only test jobs"

    create_job_scripts


    log "Using users: $TEST_USERS"

    SUBMISSION_FAILURES=0
    local submitted=0
    local user_idx=0
    local cpu_accounts=("training" "inference" "benchmark" "hpc" "data" "analytics")

    for account in "${cpu_accounts[@]}"; do
        local user=$(get_test_user $user_idx)
        log "$user: CPU jobs (account=$account)"

        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/short_cpu.sh" && ((++submitted)) || true
        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/medium_cpu.sh" && ((++submitted)) || true

        ((++user_idx))
    done

    local user
    user=$(get_test_user 0)
    submit_as_user "$user" "hpc" "$JOB_SCRIPT_DIR/long_cpu.sh" && ((++submitted)) || true
    if (( AVAILABLE_NODES >= 2 )); then
        submit_as_user "$user" "hpc" "$JOB_SCRIPT_DIR/multinode.sh" && ((++submitted)) || true
    else
        warn "Skipping multi-node job: fewer than two eligible nodes or partition MaxNodes < 2"
    fi

    user=$(get_test_user 1)
    submit_as_user "$user" "data" "$JOB_SCRIPT_DIR/memory_job.sh" && ((++submitted)) || true
    submit_as_user "$user" "training" "$JOB_SCRIPT_DIR/array_job.sh" && ((++submitted)) || true

    log "Submitting CPU jobs that will fail intentionally (for error metrics)..."
    user=$(get_test_user 0)
    submit_as_user "$user" "training" "$JOB_SCRIPT_DIR/fail_job.sh" && ((++submitted)) || true
    submit_as_user "$user" "benchmark" "$JOB_SCRIPT_DIR/fail_job.sh" && ((++submitted)) || true

    log "Submitted $submitted CPU-only jobs"
    echo ""
    echo "=== Job Queue ==="
    squeue -o "%.8i %.12j %.10u %.12a %.8T %.10M %.6D %.4C %R" | head -30
    if (( SUBMISSION_FAILURES > 0 )); then
        err "$SUBMISSION_FAILURES job submission(s) failed preflight/submission"
        return 1
    fi
}

# =============================================================================
# Submit GPU-only Jobs - Heavy GPU workload
# =============================================================================
submit_gpu_jobs() {
    section "Submitting GPU-intensive jobs only"

    create_job_scripts

    if ! has_gpu_resources; then
        warn "No GPU resources detected by sinfo; nothing to submit"
        return 1
    fi

    log "Using users: $TEST_USERS"

    SUBMISSION_FAILURES=0
    local submitted=0
    local accounts=("training" "ml" "benchmark" "simulation" "data")

    log "Submitting heavy GPU workloads to maximize utilization..."

    # Full node jobs
    local user=$(get_test_user 0)
    submit_as_user "$user" "training" "$JOB_SCRIPT_DIR/gpu_fullnode.sh" && ((++submitted)) || warn "Failed"

    user=$(get_test_user 1)
    submit_as_user "$user" "benchmark" "$JOB_SCRIPT_DIR/gpu_fullnode.sh" && ((++submitted)) || warn "Failed"

    # Multi-node job spanning both nodes
    user=$(get_test_user 0)
    if (( AVAILABLE_NODES >= 2 )); then
        submit_as_user "$user" "ml" "$JOB_SCRIPT_DIR/gpu_multinode.sh" && ((++submitted)) || warn "Failed"
    else
        warn "Skipping multi-node job: fewer than two eligible nodes or partition MaxNodes < 2"
    fi

    # Queue up more GPU jobs cycling through users and accounts
    local user_idx=0
    for account in "${accounts[@]}"; do
        user=$(get_test_user $user_idx)
        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_multi.sh" && ((++submitted)) || true
        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_single.sh" && ((++submitted)) || true
        submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_memory.sh" && ((++submitted)) || true
        ((++user_idx))
    done

    log "Submitted $submitted GPU jobs"
    squeue -o "%.8i %.12j %.10u %.12a %.8T %.10M %.6D %.4C %.8b %R"
    if (( SUBMISSION_FAILURES > 0 )); then
        err "$SUBMISSION_FAILURES job submission(s) failed preflight/submission"
        return 1
    fi
}

# =============================================================================
# Generate Historical Data - Create past job records
# =============================================================================
generate_history() {
    section "Generating historical job data"

    create_job_scripts

    log "Using users: $TEST_USERS"
    log "Submitting batch of jobs for historical data..."

    local accounts=("training" "inference" "ml" "benchmark" "simulation" "hpc" "data" "analytics")
    local user_idx=0

    for account in "${accounts[@]}"; do
        local user=$(get_test_user $user_idx)
        log "Submitting 5 jobs: user=$user account=$account"

        for i in {1..5}; do
            submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/quick_job.sh"
            if has_gpu_resources; then
                submit_as_user "$user" "$account" "$JOB_SCRIPT_DIR/gpu_quick.sh"
            fi
        done

        ((++user_idx))
    done

    log "Historical data jobs submitted. Wait for completion to see in sacct."
    squeue -o "%.8i %.12j %.10u %.12a %.8T %.6D %R" | head -40
}

# =============================================================================
# Create Reservation
# =============================================================================
create_reservation() {
    section "Creating test reservation"

    local node
    node=$(sinfo -N -h -p "$TEST_PARTITION" -o "%N" | head -1)

    if [ -z "$node" ]; then
        warn "No nodes available for reservation"
        return 0
    fi

    local users
    users=$(echo "$TEST_USERS" | sed 's/[[:space:]][[:space:]]*/,/g')

    local start details field actual_name="" actual_start="" actual_node="" actual_users=""
    start=$(date +%Y-%m-%dT%H:%M:%S)

    ensure_state_dir || { err "Cannot prepare test state in $STATE_DIR"; return 1; }
    if scontrol create reservation="$RESERVATION_NAME" \
        starttime="$start" duration=60 \
        nodes="$node" users="$users" \
        flags=maint; then
        if ! details=$(LC_ALL=C scontrol show reservation "$RESERVATION_NAME" -o); then
            err "Could not verify created reservation $RESERVATION_NAME; inspect it manually"
            return 1
        fi
        for field in $details; do
            case "$field" in
                ReservationName=*) actual_name=${field#*=} ;;
                StartTime=*) actual_start=${field#*=} ;;
                Nodes=*) actual_node=${field#*=} ;;
                Users=*) actual_users=${field#*=} ;;
            esac
        done
        if [[ $actual_name != "$RESERVATION_NAME" || -z $actual_start || -z $actual_node || -z $actual_users ]]; then
            err "Incomplete identity for reservation $RESERVATION_NAME; inspect it manually"
            return 1
        fi
        if ! printf '%s|%s|%s|%s\n' "$actual_name" "$actual_start" "$actual_node" "$actual_users" >> "$STATE_DIR/reservations"; then
            err "Could not record reservation $RESERVATION_NAME; inspect it manually"
            return 1
        fi
        log "Created reservation '$RESERVATION_NAME' on node $node for users $users"
    else
        warn "Failed to create reservation '$RESERVATION_NAME' (may need Slurm admin privileges)"
        return 1
    fi
}

# =============================================================================
# Check Metrics
# =============================================================================
check_metrics() {
    section "Checking exporter metrics"
    mkdir -p "$METRICS_DIR"

    echo ""
    echo "=== REST Exporter ($REST_EXPORTER_URL) ==="
    if curl -fsS --connect-timeout 5 --max-time 10 "$REST_EXPORTER_URL/metrics" > "$METRICS_DIR/rest_metrics.txt" 2>/dev/null; then
        log "REST exporter is responding"

        echo ""
        echo "Node metrics:"
        grep -E "^slurm_node_state_count|^slurm_cpus_total|^slurm_gpus_total|^slurm_nodes_total" "$METRICS_DIR/rest_metrics.txt" 2>/dev/null | head -10

        echo ""
        echo "Job metrics:"
        grep -E "^slurm_jobs_running|^slurm_jobs_pending|^slurm_job_info" "$METRICS_DIR/rest_metrics.txt" 2>/dev/null | head -10

        echo ""
        echo "Partition metrics:"
        grep -E "^slurm_partition_" "$METRICS_DIR/rest_metrics.txt" 2>/dev/null | head -10

        echo ""
        echo "Account metrics:"
        grep -E "^slurm_account_" "$METRICS_DIR/rest_metrics.txt" 2>/dev/null | head -10

        echo ""
        echo "User metrics:"
        grep -E "^slurm_alloc_.*_user_count" "$METRICS_DIR/rest_metrics.txt" 2>/dev/null | head -10

        echo ""
        echo "Reservation metrics:"
        grep -E "^slurm_.*reservation" "$METRICS_DIR/rest_metrics.txt" 2>/dev/null | head -10
    else
        warn "REST exporter not responding at $REST_EXPORTER_URL"
    fi

    echo ""
    echo "=== Job Exporter ($JOB_EXPORTER_URL) ==="
    if curl -fsS --connect-timeout 5 --max-time 10 "$JOB_EXPORTER_URL/metrics" > "$METRICS_DIR/job_metrics.txt" 2>/dev/null; then
        log "Job exporter is responding"
        grep -E "^slurm_" "$METRICS_DIR/job_metrics.txt" 2>/dev/null | head -20
    else
        warn "Job exporter not responding at $JOB_EXPORTER_URL"
    fi
}

# =============================================================================
# Verify Metrics
# =============================================================================
verify_metrics() {
    section "Verifying expected metrics"
    mkdir -p "$METRICS_DIR"

    local METRICS_FILE="$METRICS_DIR/rest_metrics.txt"
    curl -fsS --connect-timeout 5 --max-time 10 "$REST_EXPORTER_URL/metrics" > "$METRICS_FILE" 2>/dev/null

    if [ ! -s "$METRICS_FILE" ]; then
        err "Could not fetch metrics from REST exporter"
        return 1
    fi

    local EXPECTED_METRICS=(
        "slurm_node_state_count"
        "slurm_cpus_total"
        "slurm_nodes_total"
        "slurm_jobs_running"
        "slurm_jobs_pending"
        "slurm_partition_jobs_cpus_total"
        "slurm_partition_idle_cpus_total"
        "slurm_alloc_cpus_user_count"
        "slurm_collection_seconds"
    )

    local OPTIONAL_METRICS=(
        "slurm_effective_cpus_total"
        "slurm_gpus_total"
        "slurm_job_info"
        "slurm_partition_jobs_nodes_total"
        "slurm_partition_jobs_gpus_total"
        "slurm_partition_idle_nodes_total"
        "slurm_partition_node_state_count"
        "slurm_alloc_gpus_user_count"
        "slurm_alloc_nodes_user_count"
        "slurm_active_reservations_nodes_total"
        "slurm_active_reservations_cpus_total"
        "slurm_reservation_idle_cpus_total"
        "slurm_account_jobs"
        "slurm_account_gpus"
    )

    local PASS=0
    local FAIL=0

    for metric in "${EXPECTED_METRICS[@]}"; do
        if grep -q "^${metric}" "$METRICS_FILE"; then
            echo -e "${GREEN}✓${NC} $metric"
            ((++PASS))
        else
            echo -e "${RED}✗${NC} $metric (missing)"
            ((++FAIL))
        fi
    done

    echo ""
    log "Core results: $PASS passed, $FAIL missing"

    echo ""
    echo "Optional metrics:"
    for metric in "${OPTIONAL_METRICS[@]}"; do
        if grep -q "^${metric}" "$METRICS_FILE"; then
            echo -e "${GREEN}✓${NC} $metric"
        else
            echo -e "${YELLOW}-${NC} $metric (not present)"
        fi
    done

    if [ $FAIL -eq 0 ]; then
        log "All core metrics verified!"
    else
        warn "Some metrics missing. Ensure slurmrestd is running and jobs are active."
        return 1
    fi
}

# =============================================================================
# Show Slurm Status
# =============================================================================
show_status() {
    section "Slurm Cluster Status"

    echo ""
    echo "=== Nodes ==="
    sinfo -N -l 2>/dev/null || sinfo

    echo ""
    echo "=== Partitions ==="
    sinfo -s

    echo ""
    echo "=== Queue ==="
    squeue

    echo ""
    echo "=== Recent Jobs (sacct) ==="
    sacct -S "$(date -d '1 hour ago' '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || date -v-1H '+%Y-%m-%dT%H:%M:%S')" \
          --format=JobID,JobName,User,Account,State,ExitCode,Elapsed,NCPUs,NNodes 2>/dev/null | head -20

    echo ""
    echo "=== Accounts ==="
    sacctmgr show account format=Account%20,ParentName%15 2>/dev/null | head -20
}

# =============================================================================
# Cleanup
# =============================================================================
cleanup() {
    section "Cleaning up recorded test jobs and reservations"
    local job_id user job_name queue row_id row_user row_name safe
    local reservation start node users details failed=0
    local command_prefix=()

    if [[ -f "$STATE_DIR/jobs" ]]; then
        while IFS='|' read -r job_id user job_name; do
            if [[ ! $job_id =~ ^[0-9]+$ || -z $user || $job_name != smtest_* ]]; then
                warn "Ignoring invalid job record in $STATE_DIR/jobs"
                continue
            fi
            if ! queue=$(LC_ALL=C squeue --array -h -j "$job_id" -o '%i|%u|%j' 2>&1); then
                if [[ $queue == *"Invalid job id specified"* ]]; then
                    continue
                fi
                warn "Cannot verify job $job_id; leaving it untouched"
                failed=1
                continue
            fi
            [[ -n $queue ]] || continue
            safe=true
            while IFS='|' read -r row_id row_user row_name; do
                if [[ ( $row_id != "$job_id" && $row_id != "${job_id}_"* ) ||
                      $row_user != "$user" || $row_name != "$job_name" ]]; then
                    safe=false
                fi
            done <<< "$queue"
            if [[ $safe != true ]]; then
                warn "Job $job_id no longer matches its recorded identity; leaving it untouched"
                continue
            fi
            command_prefix=()
            if [[ $user != "$(id -un)" ]]; then
                command_prefix=(sudo -n -u "$user")
            fi
            if ! "${command_prefix[@]}" scancel "$job_id"; then
                warn "Failed to cancel recorded job $job_id"
                failed=1
            fi
        done < "$STATE_DIR/jobs"
    fi

    if [[ -f "$STATE_DIR/reservations" ]]; then
        while IFS='|' read -r reservation start node users; do
            [[ -n $reservation && -n $start && -n $node && -n $users ]] || continue
            if ! details=$(LC_ALL=C scontrol show reservation "$reservation" -o 2>&1); then
                if [[ $details == "Reservation $reservation not found" ]]; then
                    continue
                fi
                warn "Cannot verify reservation $reservation; leaving it untouched"
                failed=1
                continue
            fi
            if [[ " $details " == *" ReservationName=$reservation "* &&
                  " $details " == *" StartTime=$start "* &&
                  " $details " == *" Nodes=$node "* &&
                  " $details " == *" Users=$users "* ]]; then
                if ! scontrol delete reservation="$reservation"; then
                    warn "Failed to delete recorded reservation $reservation"
                    failed=1
                fi
            else
                warn "Reservation $reservation no longer matches its recorded identity; leaving it untouched"
            fi
        done < "$STATE_DIR/reservations"
    fi

    log "Generated scripts and accounting objects are retained for manual review"
    log "Recorded state: $STATE_DIR"
    return "$failed"
}

# =============================================================================
# Undo Setup - Remove test accounts from Slurm (keeps users)
# =============================================================================
undo_setup() {
    cleanup
    warn "Shared Slurm accounts and user associations cannot be safely identified for automatic removal; review them manually"
}

# =============================================================================
# Full Test Cycle
# =============================================================================
run_full_test() {
    section "Running full test cycle"

    setup_accounts
    setup_users
    submit_jobs
    log "Reservation tests are separate (--create-reservation); full-test leaves nodes available for its jobs"

    log "Waiting 30 seconds for jobs to start..."
    sleep 30

    check_metrics
    verify_metrics
    show_status
}

# =============================================================================
# Usage
# =============================================================================
usage() {
    cat << EOF
Slurm Exporter Test Script

Usage: $0 [OPTIONS]

Options:
    --setup-accounts    Create hierarchical Slurm accounts
    --setup-users       Create test users and account associations
    --create-scripts    Create job submission scripts (CPU + GPU)
    --submit-jobs       Submit test jobs (CPU + GPU) as different users
    --submit-cpu-jobs   Submit CPU-only jobs
    --submit-gpu-jobs   Submit GPU-intensive jobs only (maximize utilization)
    --gpus-per-node N   GPUs/node, or auto (default: detect selected partition)
    --cpus-per-task N   CPUs per task for generated jobs (default: 1)
    --mem-mb N          Memory per node in MiB (default: 1024)
    --job-seconds N     GPU workload / requeue sample seconds (default: 90)
    --partition NAME   Select partition (default: compute)
    --account NAME     Account for accounting acceptance jobs (default: training)
    --show-resources   Report the selected partition's resource profile
    --accounting-tests Submit isolated acceptance jobs and verify their DB records
    --mysql-defaults-file PATH  MySQL client credentials file (mode 0600)
    --database NAME    Monitoring database (default: slurm_jobs)
    --timeout N        Acceptance deadline in seconds (default: 1800)
    --connection-window N  Observe session release for N seconds (default: 90)
    --preempted-job ID  Read-only verification of an existing PREEMPTED job
    --node-fail-job ID  Read-only verification of an existing NODE_FAIL job
    --require-state-tests  Fail unless both fault-state jobs are supplied
    --generate-history  Submit many jobs to build historical data
    --create-reservation Create test reservation (requires Slurm admin)
    --check-metrics     Check exporter metrics endpoints
    --verify-metrics    Verify expected metrics are present
    --show-status       Show current Slurm cluster status
    --cleanup           Cancel recorded jobs and remove verified test reservations
    --undo-setup        Run cleanup; retain shared accounts and associations
    --full-test         Run complete test cycle
    --all               Alias for --full-test
    --help, -h          Show this help message

Environment Variables:
    CLUSTER             Legacy label; submissions use the current Slurm configuration
    REST_EXPORTER_URL   REST exporter URL (default: http://localhost:9901)
    JOB_EXPORTER_URL    Job exporter URL (default: http://localhost:9902)
    TEST_PARTITION      Partition for test jobs (default: compute)
    TEST_USER           Primary test user (default: current user)
    TEST_USERS          Space-separated users for jobs (default: TEST_USER)
                        Example: TEST_USERS="ubuntu alice bob"
    GPUS_PER_NODE       GPUs per node (default: auto; CLI overrides)
    TEST_CPUS_PER_TASK CPUs per task (default: 1)
    TEST_MEM_MB         Memory per node in MiB (default: 1024)
    GPU_JOB_SECONDS     GPU workload / requeue sample seconds (default: 90)
    JOB_SCRIPT_DIR      Generated scripts directory (default: /tmp/slurm_test_jobs)
    JOB_LOG_DIR         Existing worker log directory (default: /tmp)
    MYSQL_DEFAULTS_FILE MySQL credentials file for accounting tests
    TEST_ACCOUNT        Existing account for accounting tests (default: training)
    EXPORTER_DB_USER    Database account used by exporters (default: slurm_exporter)
    RESERVATION_NAME    Test reservation name (default: unique per invocation)
    SLURM_EXPORTER_TEST_STATE_DIR  Recorded legacy test resources (default: ~/.slurm-exporter-tests/legacy)

Examples:
    # Setup accounts and add ubuntu user to all accounts
    sudo $0 --setup-accounts --setup-users

    # Submit jobs as the current user by default
    $0 --submit-jobs

    # Submit CPU-only jobs
    $0 --submit-cpu-jobs

    # Submit GPU-heavy workload only
    $0 --gpus-per-node 4 --submit-gpu-jobs

    # Single-GPU VM resource-safe smoke workloads (PyTorch/CUDA required)
    $0 --partition compute --gpus-per-node 1 --submit-gpu-jobs

    # Verify accounting collection after deployment
    $0 --partition compute --account training --mysql-defaults-file ~/.slurm-monitoring.cnf --accounting-tests

    # Use multiple users (must exist on all nodes)
    TEST_USERS="ubuntu alice bob" $0 --setup-users --submit-jobs

    # Generate historical data
    $0 --generate-history

    # Check exporters
    $0 --check-metrics --verify-metrics

    # Cleanup test accounts
    sudo $0 --undo-setup

Account Hierarchy Created:
    root
    |-- ai
    |   |-- ml
    |   |   |-- training
    |   |   \`-- inference
    |   \`-- infra
    |-- engineering
    |   |-- hpc
    |   |   |-- benchmark
    |   |   \`-- simulation
    |   \`-- devops
    \`-- research
        |-- data
        \`-- analytics
EOF
}

# =============================================================================
# Main
# =============================================================================
if [ $# -eq 0 ]; then
    usage
    exit 0
fi

# Parse the GPU node size before executing actions so option order does not matter.
parse_resource_options "$@" || exit 1

while [ $# -gt 0 ]; do
    case "$1" in
        --setup-accounts)
            setup_accounts
            ;;
        --setup-users)
            setup_users
            ;;
        --create-scripts)
            create_job_scripts
            ;;
        --submit-jobs)
            submit_jobs
            ;;
        --submit-cpu-jobs)
            submit_cpu_jobs
            ;;
        --submit-gpu-jobs)
            submit_gpu_jobs
            ;;
        --gpus-per-node|--cpus-per-task|--mem-mb|--job-seconds|--partition|--account|--mysql-defaults-file|--database|--timeout|--connection-window|--preempted-job|--node-fail-job)
            shift
            ;;
        --gpus-per-node=*|--cpus-per-task=*|--mem-mb=*|--job-seconds=*|--partition=*|--account=*|--mysql-defaults-file=*|--database=*|--timeout=*|--connection-window=*|--preempted-job=*|--node-fail-job=*|--require-state-tests)
            ;;
        --show-resources)
            detect_resources
            ;;
        --accounting-tests|--pr1095-tests)
            run_accounting_tests
            ;;
        --generate-history)
            generate_history
            ;;
        --create-reservation)
            create_reservation
            ;;
        --check-metrics)
            check_metrics
            ;;
        --verify-metrics)
            verify_metrics
            ;;
        --show-status)
            show_status
            ;;
        --cleanup)
            cleanup
            ;;
        --undo-setup)
            undo_setup
            ;;
        --full-test)
            run_full_test
            ;;
        --all)
            run_full_test
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            err "Unknown option: $1"
            usage
            exit 1
            ;;
    esac
    shift
done
