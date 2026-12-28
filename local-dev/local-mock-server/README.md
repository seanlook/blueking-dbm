# DBM Local Mock Service

统一伪装 DBM 依赖的外部蓝鲸平台（bk-cc / bk-job / bk-repo + shape-aware allow-all），供本地 docker-compose 开发使用，不修改 DBM 原始代码。

## 选型

FastAPI + Uvicorn：原生 `FileResponse` 流式返回 100+MB 介质包、自动处理 JSON、并发请求下 Ansible 同步执行不阻塞其它查询。

## 快速启动

整个本地栈见 `local-dev/`；日常只需维护 `local-dev/mock_values.json`（业务/拓扑 ID、主机列表、介质目录、SSH 配置）与 `local-dev/docker-compose.yaml`（镜像地址），`local-dev/dbm-mock-fixtures.json` 是带 `{{x.y}}` 占位符的响应模板，一般不用改。

```bash
pip install -r local-dev/local-mock-server/requirements.txt
cd local-dev/local-mock-server && python app.py           # http://127.0.0.1:9000
```

Docker：

```bash
docker build -t dbm-local-mock local-dev/local-mock-server
docker run -d --name mock -p 9000:9000 \
  -v "$PWD/local-dev/mock_values.json:/app/config/mock_values.json:ro" \
  -v "$PWD/local-dev/dbm-mock-fixtures.json:/app/config/dbm-mock-fixtures.json:ro" \
  -v "$PWD/local-dev/data:/data/bkrepo" \
  dbm-local-mock
```

## 关键行为

- **bk-repo**（`/bkrepo/...`）：同步本地目录文件服务，`$MOCK_REPO_ROOT/{project}/{bucket}/{pkg.path}`；列目录实时计算 MD5；上传/移动在返回前落盘。
- **bk-job**（`/job/...`）：`fast_execute_script` / `fast_transfer_file` / `push_config_file` **阻塞等 `ansible-playbook` 退出并落盘 status + stdout 后才返回 `job_instance_id`**；`get_job_instance_status` / `get_job_instance_ip_log` 读已落盘结果，无竞态。`log_content` 原样保留 `<ctx>...</ctx>`。
- **allow-all**（`/allow/...`）：按模板返回结构化的 `data`（如 `{"list":[]}`、`{"series":[]}`、`{"id":1}`）；未命中返回 `{"result":true,"code":0,"data":{}}` 并打印 `UNMATCHED` 日志，便于补齐新形状。
- **业务纳管**：`appcache.py` 以 admin cookie 调 DBM 自己的 `POST /apis/configuration/db_admin/manage_biz/`，把 `mock_values.json` 的 `businesses` 标为 `managed`（DBM 自己写 `db_meta_appcache`），使前端业务下拉可见；`MOCK_DBM_API_URL` 默认 `http://dbm-web:8000`，`MOCK_SYNC_APPCACHE=false` 可关闭。

## 测试

```bash
cd local-dev/local-mock-server && python -m unittest test_mock_server.py -v
```

## 依赖文档

- 完整依赖与接口清单：`docs/plans/dbm-external-dependencies-and-mock-guide.md`
- 最小输入：`local-dev/mock_values.json`
- 响应模板：`local-dev/dbm-mock-fixtures.json`
- 一键编排：`local-dev/docker-compose.yaml`
