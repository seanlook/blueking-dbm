# DBM 本地开发模式

不改 DBM 原始代码，用一套 `docker-compose` 拉起 DBM 自身服务 + MySQL/Redis，并用一个统一 mock 服务伪装所有外部蓝鲸平台依赖，使本地可以真实跑通 MySQL 单机 / TendbHA 部署流程。

## 目录

```text
local-dev/
├── docker-compose.yaml       # 编排：基础存储、内部服务、dbm-ui、mock
├── app.env                   # 唯一环境变量文件（密码、镜像 tag、登录地址、开关）
├── mock_values.json          # 日常维护：业务、拓扑 ID、主机、介质路径、Ansible SSH、overrides
├── dbm-mock-fixtures.json    # 响应模板（{{x.y}} 占位符），一般不用改
├── local-mock-server/        # mock 服务代码与 Dockerfile
├── data/                     # bk-repo 介质根目录：data/{project}/{bucket}/...（自动创建）
├── storage/                  # MySQL、Redis 持久化数据：storage/mysql、storage/redis
└── logs/                     # bk-job 同步执行 stdout（自动创建）
```

## 前置条件

- Docker + Docker Compose v2（本机需能拉取 `mysql:8.0`、`redis:7.2-alpine` 及 `IMAGE_REGISTRY` 下的 DBM 镜像）
- 本地编译 DRS 需要 Go（项目环境在 `~/.g/go/bin/go`，要求 >= 1.25）
- 宿主机防火墙 / 云安全组放行 `18000`（dbm-web）和 `9000`（mock）

## 首次启动

1. 按需修改 `app.env`：
   - `LOCAL_PASSWORD`：MySQL root/业务账号与 Redis 的统一密码
   - `IMAGE_REGISTRY`：真实可拉取的镜像仓库前缀；各 `*_TAG` 为服务版本
   - `WEB_PORT`：宿主机访问 dbm-web 的端口（默认 `18000`）
   - 外部 URL 里的 IP（当前示例 `127.0.0.1`）：必须与浏览器实际访问的 host 一致，改 VM/IP 时统一替换，否则登录态不会带到 DBM

2. 构建两个本地镜像（DRS 与原仓库 Dockerfile 对齐，需先编出 Linux/amd64 二进制）：

```bash
export PATH="$HOME/.g/go/bin:$PATH"
cd dbm-services/mysql/db-remote-service
make release-bin VERSION=dev
docker build -t dbm-local-drs:latest .

cd ../../local-dev/local-mock-server
docker build -t dbm-local-mock:latest .
```

3. 启动整栈：

```bash
cd local-dev
docker compose --env-file app.env up -d
```

`db-init` 自动创建 `bk_dbm`、`bk_dbm_report`、`bk_dbm_stats` 及各内部服务库；`dbm-migrate` 执行数据库迁移后才启动 web/celery/pipeline。

## 访问

浏览器打开 `http://<VM_IP>:18000/`（默认 IP 见 `app.env`）。未登录时 DBM 会 302 到 `mock:9000/login/`，登录桩自动下发 admin 登录态并跳回首页，**无需手工造 cookie**。

验证跳转链：

```bash
curl -sI -L --max-redirs 5 http://<VM_IP>:18000/ | grep -iE 'HTTP/|location:|set-cookie:'
```

## 日常使用

| 要改什么 | 改哪里 |
|---|---|
| 业务列表、拓扑 ID、主机 IP、介质路径、Ansible SSH 账号、单接口临时返回 | `mock_values.json` |
| 密码、端口、镜像仓库/版本、外部 IP、功能开关 | `app.env` |
| 新增/调整固定响应模板 | `dbm-mock-fixtures.json` 或 `mock_values.json` 的 `overrides` |
| 服务编排、挂载、端口映射 | `docker-compose.yaml` |

改完 `mock_values.json` / `dbm-mock-fixtures.json` 后只需重启 mock（两个文件以只读方式挂载）：

```bash
cd local-dev && docker compose --env-file app.env up -d --force-recreate mock
```

改了 `app.env` 后需重建相关容器：`docker compose --env-file app.env up -d`；改了 `local-mock-server/` 代码则需重新 `docker build -t dbm-local-mock:latest .` 再重建容器。

常用命令：

```bash
docker compose --env-file app.env ps
docker compose --env-file app.env logs -f dbm-web
docker compose --env-file app.env logs -f mock
docker compose --env-file app.env down
```

## mock 行为说明

- **bk-cc**（`/cc/*`）：真实数据，业务列表来自 `mock_values.json` 的 `businesses`，主机/拓扑由其派生；转移类写操作在 mock 内同步更新内存关系。mock 还会通过 DBM 自己的 `POST /apis/configuration/db_admin/manage_biz/` 纳管 `businesses`（由 DBM 写 `db_meta_appcache` 的 `status='managed'`），左上角业务下拉直接可见；`dbm-web` 就绪前会静默重试，设 `MOCK_SYNC_APPCACHE=false` 可关闭。
- **bk-job**（`/job/*`）：`fast_execute_script` / `fast_transfer_file` / `push_config_file` 通过 Ansible **同步执行到终态**并返回 `job_instance_id`，落盘 stdout/status 后再返回，避免后续 status 轮询竞态；`get_job_instance_status` / `get_job_instance_ip_log` 只读已落盘结果，保留 `<ctx>...</ctx>`。
- **bk-repo**（`/bkrepo/*`）：本地目录文件服务，映射规则为 `local-dev/data/{project}/{bucket}/{pkg.path}`（容器内 `/data/bkrepo/...`）；默认 `project=blueking`、`bucket=bkdbm`，即介质放到 `local-dev/data/blueking/bkdbm/<pkg.path>`。例如 `repo.packages` 中的 `mysql/actuator/DBM/1.0.5.0.0.0/dbactuator.tgz` 对应 `local-dev/data/blueking/bkdbm/mysql/actuator/DBM/1.0.5.0.0.0/dbactuator.tgz`。介质不写进 JSON，流式返回 100+MB 文件，列目录实时算 MD5，上传/移动/批量 zip 均同步完成；MySQL `Package` 表的 `path`/`md5` 需与实际文件一致。
- **页面上传新介质**：版本管理页上传走 DBM 原有两段式流程，无需改 DBM 源码。前端先调 DBM `/apis/core/storage/create_bkrepo_access_token/`（后端请求 mock `POST /bkrepo/generic/temporary/token/create` 拿 token），再由浏览器直传 `BKREPO_FRONTEND_URL` 的 `PUT /bkrepo/generic/temporary/upload/...` 落到 `local-dev/data/blueking/bkdbm/staging/...`；保存时 DBM 自己调 mock `POST /bkrepo/repository/api/node/move` 把暂存文件移到正式目录，并写 MySQL `Package` 表记录 `path`/`md5`/`size`。后端容器走 `BKREPO_ENDPOINT_URL=http://mock:9000/bkrepo`，浏览器走 `BKREPO_FRONTEND_URL=http://127.0.0.1:9000/bkrepo`，换宿主 IP 时两者都要同步改，并保证 mock 的 `9000` 端口对外可达。
- **Ansible 下发**：目标机免密由 `${HOME}/.ssh:/root/.ssh:ro` 挂载，私钥路径与 `mock_values.json` 的 `ansible.ssh_private_key` 对应（默认 `/root/.ssh/id_rsa`）；`ansible.ssh_user` / `ssh_port` 按目标机填写。
- **其余外部平台**（`/allow/*`）：shape-aware allow-all，按模板返回 `{"list":[]}`、`{"series":[]}`、`{"id":1}` 等结构；未命中返回 `{"result":true,"code":0,"data":{}}` 并打印 `UNMATCHED` 日志，据此补模板。
- **直接关闭**：IAM（`BK_IAM_SKIP=true` + `BK_IAM_VERSION=v4`）、多租户、KMS、AIDev、Kafka、监控上报、审批流。

## 常见问题

- **端口冲突**：`dbm-web` 绑定 `${WEB_PORT}:8000`，默认 18000；换端口同时改 `app.env` 的 `WEB_PORT`、`DBM_EXTERNAL_ADDRESS`、`BK_SAAS_HOST` 及外部 URL 中的端口。
- **MySQL 8.0 兼容**：已设 `--default-authentication-plugin=mysql_native_password` 和空 `--sql-mode=`；若 `local-dev/data/mysql` 曾以其它密码初始化过，需删除该目录重新初始化。
- **AES key 报错**：`APP_TOKEN` 同时作为 bkcrypto AES-128 密钥来源（取前 16 字节），长度必须 >= 16，不要缩短 `app.env` 中的 `APP_TOKEN`。
- **登录死循环 / 跳到 `http://login/`**：`BK_PAAS_HOST`、`BK_LOGIN_URL` 等必须指向 mock 的 `9000`，且与浏览器访问 DBM 的 host 一致；不要指到 DBM 自己的 `18000/login/`。
- **可选服务**：`backup-server`、`db-partition`、`db-simulation`、`grafana` 在 `extra` profile 下，需要时用 `docker compose --env-file app.env --profile extra up -d` 拉起。

## 参考

- 依赖清单与接口说明：`docs/plans/dbm-external-dependencies-and-mock-guide.md`
- mock 服务自身说明：`local-dev/local-mock-server/README.md`
