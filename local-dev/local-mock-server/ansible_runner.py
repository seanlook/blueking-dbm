"""Synchronous Ansible-backed implementation of the bk-job mock."""
import base64
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from bkrepo import RepoService

PLAYBOOK = """- hosts: dbm_targets
  gather_facts: false
  tasks:
    - name: distribute media from local bkrepo dir
      ansible.builtin.copy:
        src: "{{ repo_root }}/{{ item }}"
        dest: "{{ file_target_path }}/{{ item | basename }}"
        mode: "0644"
      loop: "{{ file_list }}"
      when: file_list | length > 0

    - name: execute decoded script
      ansible.builtin.shell: >-
        {{ script_b64 }} | base64 -d > /tmp/dbm_mock_job_{{ job_id }}.sh &&
        bash /tmp/dbm_mock_job_{{ job_id }}.sh {{ script_param | default('') | quote }} &&
        rm -f /tmp/dbm_mock_job_{{ job_id }}.sh
      register: script_out
      changed_when: false
      when: script_b64 | length > 0

    - name: ensure mock log dir
      ansible.builtin.file:
        path: "{{ log_dir }}/{{ job_id }}"
        state: directory
        mode: "0755"
      delegate_to: localhost
      run_once: true
      when: script_b64 | length > 0

    - name: persist stdout on mock host
      ansible.builtin.copy:
        content: "{{ script_out.stdout }}"
        dest: "{{ log_dir }}/{{ job_id }}/{{ inventory_hostname }}.log"
        mode: "0644"
      delegate_to: localhost
      when: script_b64 | length > 0
"""


class JobRunner:
    def __init__(self, values: Dict, repo: RepoService):
        self.ansible = values["ansible"]
        self.repo = repo
        self.log_dir = Path(os.getenv("MOCK_JOB_LOG_DIR") or self.ansible["log_dir"])
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._next_job = int(values["job"]["job_instance_id"])
        self._next_step = int(values["job"]["step_instance_id"])
        self._jobs: Dict[int, Dict] = {}

    def _inventory(self, ip_list: List[str]) -> Dict:
        hosts = {}
        for ip in ip_list:
            hosts[ip] = {
                "ansible_host": ip,
                "ansible_user": self.ansible["ssh_user"],
                "ansible_port": int(self.ansible["ssh_port"]),
                "ansible_ssh_private_key_file": self.ansible["ssh_private_key"],
                "ansible_ssh_common_args": "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null",
            }
        return {"dbm_targets": {"hosts": hosts}}

    @staticmethod
    def _targets(body: Dict) -> List[str]:
        out = []
        target = body.get("target_server") or {}
        for item in target.get("ip_list") or []:
            ip = item.get("ip") or item.get("bk_host_innerip")
            if ip:
                out.append(str(ip))
        return out

    def _run(self, body: Dict, file_list: List[str], script_b64: str) -> Dict:
        ips = self._targets(body)
        if not ips:
            raise ValueError("target_server.ip_list is empty")
        job_id, step_id = self._next_job, self._next_step
        self._next_job += 1
        self._next_step += 1

        workdir = Path(tempfile.mkdtemp(prefix="dbm_mock_job_"))
        try:
            inv = workdir / "inventory.json"
            vars_file = workdir / "vars.json"
            playbook = workdir / "playbook.yml"
            inv.write_text(json.dumps(self._inventory(ips)), encoding="utf-8")
            variables = {
                "repo_root": str(self.repo.root),
                "file_list": file_list,
                "file_target_path": body.get("file_target_path", "/data/install"),
                "script_b64": script_b64 or "",
                "script_param": body.get("script_param", ""),
                "log_dir": str(self.log_dir),
                "job_id": job_id,
            }
            vars_file.write_text(json.dumps(variables), encoding="utf-8")
            playbook.write_text(PLAYBOOK, encoding="utf-8")
            cmd = [
                "ansible-playbook", "-i", str(inv), "-e", "@" + str(vars_file),
                str(playbook),
            ]
            timeout = int(body.get("timeout") or 3600)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            status = 3 if proc.returncode == 0 else 4
            logs: Dict[str, str] = {}
            for ip in ips:
                log_file = self.log_dir / str(job_id) / f"{ip}.log"
                logs[ip] = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
            self._jobs[job_id] = {
                "status": status,
                "step_id": step_id,
                "logs": logs,
                "stderr": "" if proc.returncode == 0 else proc.stderr[-4000:],
            }
            return {"result": True, "code": 0, "message": "success",
                    "data": {"job_instance_name": body.get("task_name", "dbm_mock_job"),
                             "job_instance_id": job_id, "step_instance_id": step_id}}
        except FileNotFoundError as exc:
            raise RuntimeError(
                "ansible-playbook not found; install ansible-core in the mock environment"
            ) from exc
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def fast_execute_script(self, body: Dict) -> Dict:
        script_b64 = body.get("script_content") or ""
        if isinstance(script_b64, str):
            # Some callers send raw script; normalize to base64 for the playbook.
            try:
                base64.b64decode(script_b64, validate=True)
            except Exception:
                script_b64 = base64.b64encode(script_b64.encode("utf-8")).decode("ascii")
        return self._run(body, [], script_b64)

    def fast_transfer_file(self, body: Dict) -> Dict:
        files: List[str] = []
        for source in body.get("file_source_list") or []:
            for item in source.get("file_list") or []:
                files.append(str(item).lstrip("/"))
        return self._run(body, files, "")

    def status(self, job_instance_id: int) -> Dict:
        job = self._jobs.get(int(job_instance_id))
        if job is None:
            return {"finished": True, "job_instance": {"job_instance_id": job_instance_id, "status": 4},
                    "step_instance_list": [{"step_instance_id": 0, "status": 4}]}
        return {"finished": True,
                "job_instance": {"job_instance_id": job_instance_id, "status": job["status"]},
                "step_instance_list": [{"step_instance_id": job["step_id"], "status": job["status"]}]}

    def ip_log(self, job_instance_id: int, ip: Optional[str]) -> Dict:
        job = self._jobs.get(int(job_instance_id))
        log = (job["logs"].get(ip) if job and ip else None) or ""
        if not log and job and job["stderr"] and not ip:
            log = job["stderr"]
        return {"log_content": log}
