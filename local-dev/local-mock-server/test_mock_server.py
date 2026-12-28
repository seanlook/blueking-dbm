"""Unit tests for the DBM local mock service (no real Ansible/target hosts needed)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

LOCAL_DEV = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="dbm_mock_test_"))
FAKE_BIN = TMP / "bin"
FAKE_BIN.mkdir()
REPO_ROOT = TMP / "bkrepo"
LOG_DIR = TMP / "job_logs"
CALLS = TMP / "calls.log"

# Fake ansible-playbook: writes per-IP stdout and records invocation, then exits.
fake = FAKE_BIN / "ansible-playbook"
fake.write_text(
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "args = sys.argv[1:]\n"
    "vars_path = next(args[i+1][1:] for i, a in enumerate(args[:-1]) if a == '-e' and args[i+1].startswith('@'))\n"
    "inv_path = next(a for a in args if a.endswith('inventory.json'))\n"
    "v = json.load(open(vars_path))\n"
    "inv = json.load(open(inv_path))\n"
    "with open(os.environ['FAKE_ANSIBLE_CALLS'], 'a') as f:\n"
    "    f.write(json.dumps(v) + '\\n')\n"
    "if v['script_b64']:\n"
    "    d = os.path.join(v['log_dir'], str(v['job_id']))\n"
    "    os.makedirs(d, exist_ok=True)\n"
    "    for ip in inv['dbm_targets']['hosts']:\n"
    "        with open(os.path.join(d, ip + '.log'), 'w') as f:\n"
    "            f.write('<ctx>{\"ok\":true}</ctx>')\n",
    encoding="utf-8",
)
fake.chmod(0o755)

os.environ["PATH"] = str(FAKE_BIN) + os.pathsep + os.environ["PATH"]
os.environ["MOCK_REPO_ROOT"] = str(REPO_ROOT)
os.environ["MOCK_JOB_LOG_DIR"] = str(LOG_DIR)
os.environ["FAKE_ANSIBLE_CALLS"] = str(CALLS)

# Copy templates/values into temp so overrides can be tested without touching repo files.
values = json.loads((LOCAL_DEV / "mock_values.json").read_text(encoding="utf-8"))
values["repo"]["root_dir"] = str(REPO_ROOT)
values["ansible"]["log_dir"] = str(LOG_DIR)
values["hosts"] = [{"bk_host_id": 2001, "ip": "1.1.1.1.1"}]
values["identity"]["bk_biz_id"] = 77
values["businesses"] = [{"bk_biz_id": 77, "bk_biz_name": "demo", "db_app_abbr": "demo"}]
values["overrides"]["POST /allow/app/shield/add/"] = {"data": {"id": 99}}
values_path = TMP / "mock_values.json"
values_path.write_text(json.dumps(values), encoding="utf-8")
os.environ["MOCK_VALUES"] = str(values_path)
os.environ["MOCK_TEMPLATES"] = str(LOCAL_DEV / "dbm-mock-fixtures.json")
os.environ["MOCK_SYNC_APPCACHE"] = "false"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fastapi.testclient import TestClient  # noqa: E402
from app import app  # noqa: E402
from render import render  # noqa: E402

client = TestClient(app)


class MockServerTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)

    def test_render_no_placeholders(self):
        templates = json.loads((LOCAL_DEV / "dbm-mock-fixtures.json").read_text(encoding="utf-8"))
        rendered = render(values, templates)
        self.assertEqual(len(rendered), 82)
        self.assertNotIn("{{", json.dumps(rendered))

    def test_businesses_from_values(self):
        raw = json.loads((LOCAL_DEV / "mock_values.json").read_text(encoding="utf-8"))
        templates = json.loads((LOCAL_DEV / "dbm-mock-fixtures.json").read_text(encoding="utf-8"))
        data = render(raw, templates)["POST /cc/biz/search/bk_supplier_account"]["data"]
        self.assertEqual(data["count"], 6)
        self.assertEqual([b["bk_biz_id"] for b in data["info"]], [2, 3, 4, 5, 100, 1001])
        self.assertEqual(data["info"][4]["bk_biz_name"], "DB托管业务")

    def test_cc_static_and_overrides(self):
        r = client.post("/cc/biz/search/bk_supplier_account", json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["data"]["info"][0]["bk_biz_id"], 77)
        r = client.post("/cc/hosts/modules/read", json={})
        self.assertEqual(r.json()["data"][0]["bk_host_id"], 2001)
        r = client.post("/allow/app/shield/add/", json={})
        self.assertEqual(r.json()["data"]["id"], 99)

    def test_allow_all_shape_and_fallback(self):
        self.assertEqual(client.get("/allow/databus_collectors/").json()["data"], {"list": []})
        self.assertEqual(client.post("/allow/app/data_query/time_series_unify_query/", json={}).json()["data"],
                         {"series": []})
        self.assertEqual(client.get("/allow/some/unknown/path").json()["data"], {})

    def test_bkrepo_sync_files(self):
        body = b"hello-dbm-package"
        r = client.put("/bkrepo/generic/temporary/upload/blueking/bkdbm/mysql/demo.tgz", content=body)
        self.assertTrue(r.json()["result"])
        r = client.get("/bkrepo/generic/blueking/bkdbm/mysql/demo.tgz")
        self.assertEqual(r.content, body)
        r = client.get("/bkrepo/repository/api/node/page/blueking/bkdbm/mysql",
                       params={"pageSize": 1000, "PageNumber": 1})
        records = r.json()["data"]["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["name"], "demo.tgz")
        import hashlib
        self.assertEqual(records[0]["md5"], hashlib.md5(body).hexdigest())
        up = client.put("/bkrepo/generic/temporary/upload/blueking/bkdbm/mysql/demo.tgz", content=body).json()["data"]
        self.assertEqual(up["fullPath"], "/mysql/demo.tgz")
        self.assertEqual(up["size"], len(body))
        r = client.post("/bkrepo/repository/api/node/move", json={
            "srcFullPath": "/blueking/bkdbm/mysql/demo.tgz",
            "destFullPath": "/blueking/bkdbm/mysql/demo_final.tgz",
            "overwrite": True,
        })
        self.assertTrue(r.json()["result"])
        self.assertEqual(client.get("/bkrepo/generic/blueking/bkdbm/mysql/demo_final.tgz").content, body)
        r = client.request("GET", "/bkrepo/generic/batch/blueking/bkdbm",
                           json={"paths": ["mysql/demo_final.tgz"]})
        self.assertTrue(r.content.startswith(b"PK"))

    def test_bkrepo_page_upload_staging_to_formal(self):
        """复现页面上传路径：申请临时凭证 -> 直传 /staging -> DBM 转正 move 到正式目录"""
        import hashlib
        body = b"page-uploaded-actuator"
        staging = "/staging/page_upload/DBM/123/dbactuator.tgz"
        formal = "/page_upload/DBM/1.0.5.0.0.0/dbactuator.tgz"
        token_resp = client.post("/bkrepo/generic/temporary/token/create", json={
            "projectId": "blueking", "repoName": "bkdbm",
            "fullPathSet": [staging], "expireSeconds": 86400, "permits": 1, "type": "ALL",
        }).json()["data"][0]
        self.assertEqual(token_resp["fullPath"], staging)
        self.assertEqual(token_resp["token"], "local-upload-token")

        uploaded = client.put(
            "/bkrepo/generic/temporary/upload/blueking/bkdbm" + staging, content=body
        ).json()["data"]
        self.assertEqual(uploaded["fullPath"], staging)
        self.assertEqual(uploaded["size"], len(body))
        self.assertEqual(uploaded["md5"], hashlib.md5(body).hexdigest())

        # StorageHandler.move_staging_file_to_formal 调用 move 时传的是不含 project/bucket 的路径
        moved = client.post("/bkrepo/repository/api/node/move", json={
            "srcProjectId": "blueking", "srcRepoName": "bkdbm", "srcFullPath": staging,
            "destProjectId": "blueking", "destRepoName": "bkdbm", "destFullPath": formal,
            "overwrite": True,
        })
        self.assertTrue(moved.json()["result"])
        self.assertEqual(
            client.get("/bkrepo/generic/blueking/bkdbm" + formal).content, body
        )
        self.assertEqual(
            client.get("/bkrepo/generic/blueking/bkdbm" + staging).status_code, 404
        )

    def test_job_synchronous_execute_and_transfer(self):
        CALLS.unlink(missing_ok=True)
        payload = {
            "bk_scope_type": "biz_set",
            "bk_scope_id": 77,
            "task_name": "dbm_test",
            "account_alias": "root",
            "script_content": "ZWNobyBoZWxsbw==",  # base64("echo hello")
            "target_server": {"ip_list": [{"bk_cloud_id": 0, "ip": "1.1.1.1.1"}]},
        }
        r = client.post("/job/fast_execute_script/", json=payload)
        self.assertTrue(r.json()["result"])
        job_id = r.json()["data"]["job_instance_id"]
        # Ansible has already finished before submit returned: log file must exist.
        self.assertTrue((LOG_DIR / str(job_id) / "1.1.1.1.1.log").is_file())
        st = client.get("/job/get_job_instance_status/", params={"job_instance_id": job_id}).json()["data"]
        self.assertTrue(st["finished"])
        self.assertEqual(st["job_instance"]["status"], 3)
        log = client.get("/job/get_job_instance_ip_log/", params={
            "job_instance_id": job_id, "ip": "1.1.1.1.1"}).json()["data"]["log_content"]
        self.assertIn("<ctx>", log)

        transfer = {
            "file_target_path": "/data/install",
            "file_source_list": [{"file_list": ["blueking/bkdbm/mysql/demo_final.tgz"]}],
            "target_server": {"ip_list": [{"bk_cloud_id": 0, "ip": "1.1.1.1.1"}]},
        }
        r = client.post("/job/fast_transfer_file/", json=transfer)
        self.assertTrue(r.json()["result"])
        job_id2 = r.json()["data"]["job_instance_id"]
        self.assertEqual(job_id2, job_id + 1)
        calls = [json.loads(line) for line in CALLS.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["file_list"], ["blueking/bkdbm/mysql/demo_final.tgz"])
        self.assertEqual(client.get("/job/get_job_instance_status/",
                                    params={"job_instance_id": job_id2}).json()["data"]["job_instance"]["status"], 3)

    def test_cc_business_filter_and_cc_fields(self):
        raw = json.loads((LOCAL_DEV / "mock_values.json").read_text(encoding="utf-8"))
        templates = json.loads((LOCAL_DEV / "dbm-mock-fixtures.json").read_text(encoding="utf-8"))
        info = render(raw, templates)["POST /cc/biz/search/bk_supplier_account"]["data"]["info"]
        self.assertIn("language", info[0])
        self.assertIn("bk_biz_maintainer", info[0])
        r = client.post("/cc/biz/search/bk_supplier_account", json={
            "biz_property_filter": {"condition": "AND", "rules": [
                {"field": "bk_biz_id", "operator": "equal", "value": 77}
            ]}
        })
        data = r.json()["data"]
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["info"][0]["bk_biz_id"], 77)

    def test_appcache_sync_via_manage_biz_api(self):
        from unittest.mock import MagicMock, patch
        import appcache

        get_resp = MagicMock(status_code=200, cookies={"dbm_csrftoken": "csrf-1"})
        post_resp = MagicMock(status_code=200)
        post_resp.json.return_value = {"result": True, "code": 0, "data": None}
        with patch.dict(os.environ, {"MOCK_SYNC_APPCACHE": "true"}), \
             patch("appcache.requests.get", return_value=get_resp) as m_get, \
             patch("appcache.requests.post", return_value=post_resp) as m_post:
            ok = appcache.sync_app_cache(values, force=True)
        self.assertTrue(ok)
        self.assertEqual(m_get.call_count, 1)
        self.assertEqual([c.kwargs["json"]["bk_biz_id"] for c in m_post.call_args_list],
                         [b["bk_biz_id"] for b in values["businesses"]])
        self.assertEqual(m_post.call_args.kwargs["headers"], {"X-CSRFToken": "csrf-1"})
        self.assertEqual(m_post.call_args.kwargs["cookies"]["bk_app_code"], "bk-dbm")

        # dbm-web 未就绪时静默跳过，不阻断 mock
        import requests
        with patch.dict(os.environ, {"MOCK_SYNC_APPCACHE": "true"}), \
             patch("appcache.requests.get", side_effect=requests.ConnectionError("web not ready")):
            self.assertFalse(appcache.sync_app_cache(values, force=True))

    def test_login_stub(self):
        # c_url 常常又指向 DBM 的 /login/，登录桩必须直接回首页，避免无限套娃
        r = client.get("/login/", params={"c_url": "http://127.0.0.1:18000/login/?c_url=http://x/"},
                       follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "http://127.0.0.1:18000/")
        self.assertIn("bk_app_code=bk-dbm", r.headers.get("set-cookie", ""))
        self.assertIn("bk_app_secret=mock-token-1234567890", r.headers.get("set-cookie", ""))


if __name__ == "__main__":
    unittest.main()
