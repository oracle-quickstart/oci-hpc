#!/usr/bin/python
"""Apply an OOM score adjustment to existing service processes."""

DOCUMENTATION = r"""
module: oom_score_adjust
short_description: Apply an OOM score adjustment to existing service processes
description:
  - Update processes in the cgroups of the specified systemd services.
  - Include descendant cgroups. Leave stopped services unchanged.
  - Keep systemd overrides for future service starts.
options:
  services:
    description: Systemd services whose existing processes receive the adjustment.
    type: list
    elements: str
    required: true
  score:
    description: The OOM score adjustment, from -1000 through 1000.
    type: int
    required: true
"""

import errno
import os

from ansible.module_utils.basic import AnsibleModule


def service_cgroup(contents):
    """Prefer the systemd v1 hierarchy on hybrid systems."""
    unified = None
    for line in contents.splitlines():
        hierarchy, controllers, path = line.split(":", 2)
        if "name=systemd" in controllers.split(","):
            return path
        if hierarchy == "0" and not controllers:
            unified = path
    return unified


def adjust_processes(groups, score, check_mode=False, proc_root="/proc"):
    changed_pids = []
    if not groups:
        return changed_pids
    for pid in os.listdir(proc_root):
        if not pid.isdigit():
            continue
        try:
            # Keep the directory open so PID reuse cannot target another process.
            directory = os.open(os.path.join(proc_root, pid), os.O_RDONLY | os.O_DIRECTORY)
            try:
                fd = os.open("cgroup", os.O_RDONLY, dir_fd=directory)
                with os.fdopen(fd) as membership:
                    group = service_cgroup(membership.read())
                if group is None or not any(
                    group == parent or group.startswith(parent + "/") for parent in groups
                ):
                    continue
                flags = os.O_RDONLY if check_mode else os.O_RDWR
                fd = os.open("oom_score_adj", flags, dir_fd=directory)
                with os.fdopen(fd, "r" if check_mode else "r+") as adjustment:
                    if int(adjustment.read()) == score:
                        continue
                    if not check_mode:
                        adjustment.seek(0)
                        adjustment.write(str(score) + "\n")
                        adjustment.flush()
                        adjustment.seek(0)
                        if int(adjustment.read()) != score:
                            raise ValueError("OOM adjustment did not persist for PID " + pid)
                    changed_pids.append(int(pid))
            finally:
                os.close(directory)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ESRCH):
                raise
    return changed_pids


def main():
    module = AnsibleModule(
        argument_spec={
            "services": {"type": "list", "elements": "str", "required": True},
            "score": {"type": "int", "required": True},
        },
        supports_check_mode=True,
    )
    score = module.params["score"]
    if not -1000 <= score <= 1000:
        module.fail_json(msg="score must be between -1000 and 1000")
    services = module.params["services"]
    if not services:
        module.exit_json(changed=False, changed_pids=[])
    # No builtin module exposes systemd ControlGroup or updates live OOM scores.
    _, output, _ = module.run_command(
        [module.get_bin_path("systemctl", required=True), "show", "--property=ControlGroup", "--"]
        + services,
        check_rc=True,
    )
    groups = [line.split("=", 1)[1] for line in output.splitlines() if line.startswith("ControlGroup=")]
    groups = [group for group in groups if group]
    if any(group == "/" or not group.startswith("/") for group in groups):
        module.fail_json(msg="Refusing an invalid or root service cgroup")
    try:
        changed_pids = adjust_processes(groups, score, module.check_mode)
    except (OSError, ValueError) as error:
        module.fail_json(msg=str(error))
    module.exit_json(changed=bool(changed_pids), changed_pids=changed_pids)


if __name__ == "__main__":
    main()
