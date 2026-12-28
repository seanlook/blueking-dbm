# DBM 外部平台依赖清单（面向真实跑通 MySQL / TendbHA 部署）

> 以 `dbm-ui/backend` 源码为准，对照 `dbm-ui/local.env` 与 `bk-tenant-dev.values.yml`。
> 范围：**仅仓库外的蓝鲸平台 / 云依赖**。DBM 自家微服务（DRS、DBConfig、DBPriv、DBResource、DNS、Partition、Simulation、HADB、Backup、DBEvent、DBHA、Grafana 等）属于 docker-compose 内部依赖，不列入 mock 清单。

## 1. 边界划分：哪些真实起，哪些 mock

### 1.1 内部服务（docker-compose 真实拉起，不 mock、不列接口）

源码在 `dbm-services/`，部署模板在 `helm-charts/bk-dbm/charts/`：

| 服务 | 作用 / 目录 | 真实部署必需性 |
|---|---|---|
| `dbm-ui`（Django SaaS + Celery worker/beat + pipeline） | `dbm-ui/`，流程引擎与 API | 必需 |
| `db-remote-service`（DRS） | `dbm-services/mysql/db-remote-service`，Web 与 dbactuator 之间的远程执行通道 | 必需，部署流程核心 |
| `dbconfig` | `dbm-services/common/db-config`，实例配置文件/配置项 | 必需，部署流程核心 |
| `db-priv` | `dbm-services/mysql/db-priv`，账号权限管理 | 必需 |
| `db-resource` | `dbm-services/common/db-resource`，资源池/主机归属 | 必需 |
| `db-dns-api` / `db-dns` / `db-nginx` | `dbm-services/common/db-dns`，域名与云区域 nginx | 单机可简化，TendbHA 域名需要 |
| `hadb-api` / `db-dbha`（dbha, dbha-v2） | `dbm-services/common/dbha*`，探活与自愈 | TendbHA 必需 |
| `backup-server` / `backup-consumer` / `db-event-consumer` | `dbm-services/common/dbm-backup-server` 等 | 备份/恢复必需，纯部署可先不起 |
| `db-partition` / `db-simulation` / `slow-query-parser-service` / `k8s-dbs` / `db-celery-service` | 对应 charts | 可选 |
| `grafana` | chart 自带，DBM 自托管 | 可真实起；也可指向 mock 并关闭监控面板 |

### 1.2 外部平台处理策略（按你的目标收敛）

**一个 `mock:9000` 服务，两套路由：**

| 策略 | 服务 | 实现 |
|---|---|---|
| **真 mock（要返回真实数据/真执行）** | `bk-repo`、`bk-cc`、`bk-job` | `/bkrepo/*`、`/cc/*`、`/job/*`，见第 2 节 |
| **统一放行桩（shape-aware allow-all）** | bkmonitor、bklog、bk-hcm、bk-user、bk-itsm、bk-base、CMSI、bk-chat、bk-nodeman、GSE、bk-sops、CLB/北极星、GCS/SCR/Uwork/Xwork、bk-notice | 全部 `*_APIGW_DOMAIN` 指到 `http://mock:9000/allow/`；默认返回 `{"result":true,"code":0,"data":{}}`，但对代码里会按下标/遍历消费 `data` 的接口按第 4.1 节补固定结构 |
| **直接关闭，不需要 mock** | `bk-iam`、`多租户`、`KMS`、`AIDev`、Kafka、监控上报、COS、腾讯云 API | `BK_IAM_SKIP=true` + `BK_IAM_VERSION=v4`、`ENABLE_MULTI_TENANT_MODE=false`、`ENABLE_KMS=false`、`ENABLE_DBM_AI=false`、`REVERSE_REPORT_MODE=DIRECT`、`BKAPP_MONITOR_REPORTER_ENABLE=false`，见第 6 节 |

**为什么 IAM 不用 mock**：`backend/iam_app/handlers/backends/__init__.py:20-26` 在 `BK_IAM_SKIP=true` 时返回 `DummyIAMBackend`，其 `is_allowed` / `multi_actions_is_allowed` / `batch_is_allowed` 全部直接返回 `True`、`policy_query` 原样返回全部对象（`backend/iam_app/handlers/backends/base.py:100-128`）。唯一要注意的是 `django migrate` 的 IAM V3 migration 不受 `BK_IAM_SKIP` 保护，必须用 `BK_IAM_VERSION=v4` 跳过。

**为什么 admin 不用登录平台**：`bk_app_code=<APP_ID>`、`bk_app_secret=<APP_TOKEN>` cookie 即获超级用户（`backend/bk_web/middleware.py:90-130`）；`ITSM_FLOW_SKIP=true` 跳审批（`backend/ticket/models/ticket.py:326`）。

第 3 节仍保留全部外部服务的接口路径清单，供 allow-all 通配路由排查与按需补数据使用。

## 2. 关键三件套实现规格（bk-cc / bk-job / bk-repo）

仓库自带测试夹具可直接当响应模板：`backend/tests/mock_data/components/cc.py`、`job.py`、`storage.py`。

### 2.1 bk-repo（本地介质目录 + HTTP 文件服务，不塞 JSON）

100+MB 的介质包不进任何 JSON 夹具。bk-repo mock 本质是**本地目录的 HTTP 文件服务**：

- 目录布局：`$MOCK_REPO_ROOT/{BKREPO_PROJECT}/{BKREPO_BUCKET}/{pkg.path}`，例如 `data/bkrepo/blueking/bkdbm/mysql/TXSQL-8.0.30/dbactuator.tgz`。介质包放一次即可（可挂载或软链宿主机目录）。
- 下载 URL 由代码直接拼出：`{BKREPO_ENDPOINT_URL}/generic/{BKREPO_PROJECT}/{BKREPO_BUCKET}/{pkg.path}`（`backend/flow/engine/bamboo/scene/common/get_file_list.py:56,793`），`pkg.path`/`pkg.md5` 来自 MySQL `Package` 表。所以只需灌 `Package` 表记录，让 `md5` 与实际文件一致；`GET /generic/...` 直接从磁盘流式返回文件字节（支持 Range），不经过 JSON。
- 元数据接口按目录即时计算：`GET /repository/api/node/page/{project}/{bucket}/{key_prefix}` 遍历本地目录，返回 `{"totalPages":1,"records":[{"folder":false,"name":...,"fullPath":...,"md5":<实时计算并缓存>,"size":...}]}`（`storage.py:58-70,242-251` 用 `md5` 校验介质）。
- 其余薄包装：`POST /generic/temporary/token/create` 按 `fullPathSet` 逐条返回 `[{"token":"local-upload-token","fullPath":<请求的路径>}]`；`PUT /generic/temporary/upload/...` 流式写同一目录并返回 `data.{fullPath,name,size,md5}`；`GET /generic/temporary/download/...`、`GET /generic/batch/...` 直接读同一目录；`POST /repository/api/node/move` 按 `srcProjectId/srcRepoName` 补前缀后做 `os.rename`。
- `STORAGE_TYPE=BLUEKING_ARTIFACTORY` 让 Django 与 `StorageHandler` 统一走 bkrepo mock；页面上传介质需要先调 `/generic/temporary/token/create` 拿临时凭证，再直传 `/generic/temporary/upload/...`，保存时调 `/repository/api/node/move` 将 `/staging/...` 转正，不能用 `FILE_SYSTEM`（否则 `StorageHandler().storage.client` 不存在）。
- **不是异步接口**：源码中所有 bkrepo 调用都是同步 `requests.get/put/post`（`storage.py:58-175`），没有任务 ID、没有 `status`/`result` 轮询、没有最终一致性等待；唯一循环是 `list_dir` 按 `totalPages` 翻页（`storage.py:43-70`）。因此 mock 只要在 HTTP 响应返回前把 `temporary_upload` 写完、`move_file` 落盘、`token/create` 签出有效 token 即可，不需要 §2.4 的同步化改造。

### 2.2 bk-cc（带状态的内存/SQLite 拓扑服务）

按 `backend/tests/mock_data/components/cc.py:20-44,70-110` 的字段格式预置业务、空闲机池 set/module、主机清单，至少要有这些接口返回真实数据：

| 接口 | 必须返回的字段与结构 | 消费点 |
|---|---|---|
| `POST /biz/search/bk_supplier_account` | `{"info":[{"bk_biz_id":2,"bk_biz_name":"demo","db_app_abbr":"demo"}],"count":1}` | `backend/db_meta/models/app.py:60,89` |
| `POST /hosts/list_hosts_without_app` | `{"info":[{bk_host_id,bk_host_innerip,bk_cloud_id,bk_os_name,idc_city_id,idc_city_name,idc_name,idc_id,bk_cpu,bk_mem,bk_disk,bk_agent_id,...}],"count":N}`；注意 `machine.py:212-215` 会 `pop("idc_name")` 等字段 | `backend/db_meta/models/machine.py:179`、`backend/db_meta/api/machine/apis.py:74` |
| `POST /findmany/cloudarea` | `{"result":true,"count":1,"info":[{"bk_cloud_id":0,"bk_cloud_name":"直连区域"}]}`（消费方取 `x["info"]`） | `backend/db_services/ipchooser/query/resource.py:484`、`backend/tests/mock_data/components/cc.py:233` |
| `POST /find/topoinst/biz/{bk_biz_id}` | `[{"bk_set_id":..., "bk_set_name":..., "children":[{"bk_module_id":...,"bk_module_name":...}]}]` | 拓扑查询 |
| `POST /set/search/bk_supplier_account/{bk_biz_id}` | `{"info":[{"bk_set_id":...,"bk_set_name":...}]}` | `backend/db_meta/utils.py:177` |
| `POST /module/search/bk_supplier_account/{bk_biz_id}/{bk_set_id}` | `{"info":[{"bk_module_id":...,"bk_set_id":...,"bk_module_name":...}]}` | `backend/db_meta/utils.py:182` |
| `GET /topo/internal/bk_supplier_account/{bk_biz_id}` | `{"bk_set_id":...,"module":[{"default":1,"bk_module_id":IDLE}, {"default":2,...}, {"default":3,...}]}`（`IDLE_HOST_MODULE=1`，`backend/db_services/ipchooser/constants.py:154`） | `backend/flow/utils/cc_manage.py:359,363` |
| `POST /hosts/modules/read` | **裸 list**（非 `{data:...}`）：`[{"bk_host_id":1,"bk_biz_id":2,"bk_module_id":IDLE}]`；`batch_find_host_biz_relations` 直接 `get_data=lambda x: x` | `backend/components/cc/client.py:222-230`、`backend/flow/utils/cc_manage.py:273,298,349` |
| `POST /hosts/app/{bk_biz_id}/list_hosts`、`POST /host/topo/relation/read` | `{"info":[...]}` / `{"data":[...]}` | `backend/flow/utils/cc_manage.py:541,565` |

其余转移/更新/创建类接口（`/hosts/modules/*`、`/set/{id}`、`/module/{id}`、`/create/proc/*`）返回 `{"result":true,"code":0,"data":{}}` 即可；若希望流程中主机归属状态保持一致，在内存表里同步更新即可。

### 2.3 bk-job（必须真执行脚本 + 真传文件，可用 Ansible）

这是唯一**不能静态桩**的外部服务。调用链：`exec_actuator_script.py:160`、`trans_flies.py:113` → `base_service.py:265-293`。

- **请求结构**：
  - `POST /fast_execute_script/`：body 含 `bk_scope_type=biz_set`、`bk_scope_id`、`task_name`、`account_alias`（默认 `root`）、`script_content`（base64）、`script_param`、`target_server.ip_list=[{bk_cloud_id,ip}]`、`timeout`。
  - `POST /fast_transfer_file/`：body 含 `file_target_path`（默认 `BK_PKG_INSTALL_PATH`，见 `backend/core/consts.py:15`）、`file_source_list=[{file_list:["<project>/<bucket>/<path>"], file_type: 1/2, file_source_code:"bk-dbm", server:{ip_list:[...]}}]`、`target_server.ip_list`、`account_alias`。`file_list` 里的路径正是 bk-repo 的相对路径。
  - `GET /get_job_instance_status/?job_instance_id=&bk_scope_type=biz_set&bk_scope_id=`、`GET /get_job_instance_ip_log/?job_instance_id=&step_instance_id=&bk_cloud_id=&ip=`。
- **响应契约**（参考 `backend/tests/mock_data/components/job.py:19-110`）：
  - `fast_execute_script` / `fast_transfer_file` → `{"result":true,"code":0,"message":"success","data":{"job_instance_id":10000,"step_instance_id":10001}}`
  - `get_job_instance_status` → `{"result":true,"code":0,"data":{"finished":true,"job_instance":{"job_instance_id":10000,"status":3},"step_instance_list":[{"step_instance_id":10001,"status":3}]}}`（3=成功）
  - `get_job_instance_ip_log` → `{"result":true,"code":0,"data":{"log_content":"<脚本真实 stdout>"}}`
- **Ansible 实现（推荐）**：mock 进程收到请求后生成 `job_instance_id`，动态生成 inventory（`target_server.ip_list` 作为 hosts，`ansible_user` 取 `account_alias`、SSH 端口/密钥取本地配置），然后调 `ansible-playbook`：

```yaml
- hosts: dbm_targets
  gather_facts: false
  vars: [{mock_repo_root: "/data/bkrepo", file_target_path: "/data/install", file_list: [], script_b64: "", log_dir: "/tmp/mock_job_logs"}]
  tasks:
    - name: distribute media from local repo
      ansible.builtin.copy:
        src: "{{ mock_repo_root }}/{{ item }}"
        dest: "{{ file_target_path }}/{{ item | basename }}"
        mode: "0644"
      loop: "{{ file_list }}"
      when: file_list | length > 0
    - name: execute decoded script
      ansible.builtin.shell: "{{ script_b64 }} | base64 -d | bash"
      register: script_out
      when: script_b64 | length > 0
    - name: persist stdout for get_job_instance_ip_log
      ansible.builtin.copy:
        content: "{{ script_out.stdout }}"
        dest: "{{ log_dir }}/{{ job_instance_id }}/{{ inventory_hostname }}.log"
      when: script_b64 | length > 0
```

  - `fast_transfer_file` 用上面的 `copy`（直接读 `$MOCK_REPO_ROOT`，避免 100+MB 文件经 mock HTTP 中转；`file_list` 形如 `blueking/bkdbm/...`，正好对应本地目录相对路径）；若目标机不可直连 mock 宿主机，可改用 `ansible.builtin.get_url` 从 `http://mock:9000/bkrepo/generic/<file>` 拉取。
  - `fast_execute_script` 把 `script_content` 交给 `shell` 执行，`script_out.stdout` 写入以 `job_instance_id` 命名的日志目录；`get_job_instance_ip_log` 按 `job_instance_id + ip` 读文件返回 `{"log_content": "..."}`。`get_job_instance_status` 在 playbook 完成后返回 `finished=true, status=3`（失败则返回 `status=4`）。
  - **关键**：`log_content` 必须原样保留 dbactuator 输出的 `<ctx>...</ctx>` 段（`base_service.py:41,324-329` 正则提取写回流程上下文，缺了后续节点拿不到 IP/端口等参数）。
- 其余 `/create_credential/`、`/create_file_source/`、`/create_account/`、`/get_account_list/`、`/push_config_file/`、`/operate_step_instance/`、`/batch_get_job_instance_ip_log/` 返回 `{"result":true,"code":0,"data":{}}`（`get_account_list` 可返回 `{"data":[]}` 或预置 root 账号）。

### 2.4 异步接口的同步化（避免 status 轮询竞态）

**总原则**：所有「发起 + 轮询」的 mock 一律**同步执行到终态后才返回发起响应**，并把终态和结果按任务 ID 存起来，供后续 `status`/`result`/`log` 查询读取；绝不能先返回成功再后台跑。

**Job 三个发起接口（关键）**：
- `POST /job/fast_transfer_file/`、`POST /job/fast_execute_script/`、`POST /job/push_config_file/`：mock 内**阻塞等待 `ansible-playbook` 进程退出**，把每台目标机的退出码与 stdout 按 `job_instance_id` 落盘，**然后才**返回 `{"job_instance_id":..., "step_instance_id":...}`。
- `GET /job/get_job_instance_status/`：读已落盘的结果，返回 `finished=true`、`job_instance.status=3`（Ansible 失败则 `4`）、`step_instance_list[0].step_instance_id`。
- `GET /job/get_job_instance_ip_log/`、`POST /job/batch_get_job_instance_ip_log/`：读该 `job_instance_id + ip` 的 stdout 原文作为 `log_content`（含 `<ctx>...</ctx>`）。
- 这样 `base_service.py:265-293` 的轮询第一次就拿到终态，流程不会在文件/脚本尚未完成时往下走。

**其它「发起 + 轮询」接口对（全量）**：

| 发起接口 | 后续轮询接口 | 同步 mock 行为 | 消费点 |
|---|---|---|---|
| `POST /allow/create_task/{template_id}/{bk_biz_id}/` + `start_task/{task_id}/{bk_biz_id}/`（SOPS） | `GET /allow/get_task_status/{task_id}/{bk_biz_id}/` | `create_task`→`{"task_id":1}`；`start_task` 同步完成本地动作；`get_task_status` 直接 `{"state":"FINISHED"}` | `base_service.py:580-592`、`L5_agent_install.py:36,60` |
| `POST /allow/api/plugin/operate/`（NodeMan V2） | `POST /allow/api/job/{job_id}/details/`（V2）或 `POST /allow/api/v3/plugin/workflow/list`（V3） | `operate_plugin` 同步完成；V2 `job_details`→`{"status":"SUCCESS"}`；V3 `plugin_workflow_list`→`{"items":[{"status":"SUCCESS"}]}`，`job_id` 与发起一致 | `bknodeman/client.py:77-88,183-191`、`install_nodeman_plugin.py:90` |
| `POST /allow/mysql_privileges/`（GCS 异步授权） | `GET /allow/check_service_status/` | 发起同步完成并返回 `{"job_id":1}`；状态固定 `{"code":0,"msg":"success"}`（`0`=SUCCEEDED，`1`=RUNNING） | `db_services/mysql/permission/authorize/handlers.py:260,267` |
| `POST /allow/app/render_image/start_render_image_task/`（BKMonitor） | `GET /allow/app/render_image/get_render_image_task_result/` | 返回 `{"task_id":1}`，结果查询直接返回已完成结构 | `db_services/plugin/monitor/views.py:45,56` |
| `POST /allow/create_biz_apply` / `create_biz_recycle`（HCM，仅在启用资源补货时） | `GET /allow/api/v1/task/get_apply_status/{order_id}`、`POST /allow/api/v1/task/get_apply_device` | 同步置为终态：`get_apply_status`→`{"info":[{"stage":"DONE","suborder_id":1}]}`、`get_apply_device`→`{"info":[{"ip":"<本地目标机IP>"}]}`，否则 `resource_replenish.py` 会一直轮询 | `resource_replenish.py:163,176`、`hcm/client.py:127-140` |
| `POST /allow/create_ticket/`、`POST /allow/ticket/create/`（ITSM，仅未设 `ITSM_FLOW_SKIP` 时） | `GET /allow/get_ticket_status/`、`get_ticket_info/`、`get_ticket_logs/`、`ticket_approval_result/` | 发起同步置为终态：`create_ticket`→`{"sn":"MOCK-SN-001","id":1}`、`get_ticket_status`→已通过、`get_ticket_info`→`{"current_steps":[]}` | `components/itsm/backends/v3.py:26-74` |
| `POST /allow/api/nameservice/clb/create_lb_and_register_target` 等（可选 `apply_clb=true`） | `clb_describe_target_health`、`clb_check_clb_register_target_by_ip` | 发起同步完成，健康查询直接返回健康态 | `flow/utils/clb_manage.py`、`db_services/plugin/nameservice/clb.py` |

不走 mock、无需同步化的内部轮询：`mysql_backup.get_recover_result`、`mysqldtsapi.get_task_status`（经 DRS 到真实 DTS Master）。

## 3. 外部平台接口逐项清单

路径中的 `{...}` 为客户端渲染的占位符；`源码` 相对 `dbm-ui/`。除特别标注外，均走 `backend/components/base.py:91` 的 `DataAPI`。

### bk-cc 机器资产/业务拓扑（CC_APIGW_DOMAIN） [40 个接口]

mock 前缀 `/cc/`；定义见 `backend/components/cc/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `/hosts/list_hosts_without_app` | `list_hosts_without_biz` | `backend/components/cc/client.py:31` |
| POST | `/biz/search/bk_supplier_account` | `search_business` | `backend/components/cc/client.py:36` |
| POST | `/module/search/bk_supplier_account/{bk_biz_id}/{bk_set_id}` | `search_module` | `backend/components/cc/client.py:39` |
| POST | `/set/{bk_biz_id}` | `create_set` | `backend/components/cc/client.py:44` |
| POST | `/set/search/bk_supplier_account/{bk_biz_id}` | `search_set` | `backend/components/cc/client.py:49` |
| POST | `/module/{bk_biz_id}/{bk_set_id}/` | `create_module` | `backend/components/cc/client.py:54` |
| DELETE | `/module/{bk_biz_id}/{bk_set_id}/{bk_module_id}` | `delete_module` | `backend/components/cc/client.py:59` |
| POST | `/hosts/modules/across/biz` | `transfer_host_across_biz` | `backend/components/cc/client.py:64` |
| POST | `/hosts/modules/` | `transfer_host_module` | `backend/components/cc/client.py:69` |
| PUT | `/biz/bk_supplier_account/{bk_biz_id}` | `update_business` | `backend/components/cc/client.py:74` |
| PUT | `/hosts/batch` | `update_host` | `backend/components/cc/client.py:77` |
| PUT | `/hosts/property/batch` | `batch_update_host` | `backend/components/cc/client.py:78` |
| POST | `/create/objectattr/biz/{bk_biz_id}` | `create_biz_custom_field` | `backend/components/cc/client.py:81` |
| POST | `/find/objectattr` | `search_object_attribute` | `backend/components/cc/client.py:86` |
| POST | `/create/objectattr` | `create_object_attribute` | `backend/components/cc/client.py:89` |
| POST | `/hosts/modules/idle` | `transfer_host_to_idlemodule` | `backend/components/cc/client.py:94` |
| POST | `/hosts/modules/recycle` | `transfer_host_to_recyclemodule` | `backend/components/cc/client.py:99` |
| POST | `/find/topoinst/biz/{bk_biz_id}` | `search_biz_inst_topo` | `backend/components/cc/client.py:104` |
| POST | `/hosts/app/{bk_biz_id}/list_hosts` | `list_biz_hosts` | `backend/components/cc/client.py:107` |
| POST | `/hosts/app/{bk_biz_id}/list_hosts_topo` | `list_biz_hosts_topo` | `backend/components/cc/client.py:112` |
| GET | `/topo/internal/bk_supplier_account/{bk_biz_id}` | `get_biz_internal_module` | `backend/components/cc/client.py:117` |
| POST | `/host/topo/relation/read` | `find_host_topo_relation` | `backend/components/cc/client.py:123` |
| POST | `/findmany/cloudarea` | `search_cloud_area` | `backend/components/cc/client.py:128` |
| POST | `/findmany/hosts/total_mainline_topo/biz/{bk_biz_id}` | `list_host_total_mainline_topo` | `backend/components/cc/client.py:134` |
| POST | `/create/proc/service_instance` | `create_service_instance` | `backend/components/cc/client.py:139` |
| POST | `/findmany/proc/service_instance` | `list_service_instance` | `backend/components/cc/client.py:144` |
| POST | `/findmany/proc/service_instance/with_host` | `list_service_instance_by_host` | `backend/components/cc/client.py:149` |
| POST | `/findmany/proc/service_instance/details` | `list_service_instance_detail` | `backend/components/cc/client.py:154` |
| POST | `/createmany/proc/service_instance/labels` | `add_label_for_service_instance` | `backend/components/cc/client.py:159` |
| DELETE | `/deletemany/proc/service_instance/labels` | `remove_label_from_service_instance` | `backend/components/cc/client.py:164` |
| DELETE | `/deletemany/proc/service_instance` | `delete_service_instance` | `backend/components/cc/client.py:169` |
| POST | `/create/proc/process_instance` | `create_process_instance` | `backend/components/cc/client.py:174` |
| DELETE | `/delete/proc/process_instance` | `delete_process_instance` | `backend/components/cc/client.py:179` |
| POST | `/findmany/proc/process_instance` | `list_process_instance` | `backend/components/cc/client.py:184` |
| POST | `/update/proc/process_instance` | `update_process_instance` | `backend/components/cc/client.py:189` |
| POST | `/findmany/module/with_relation/biz/{bk_biz_id}` | `find_module_with_relation` | `backend/components/cc/client.py:194` |
| POST | `/findmany/module_relation/bk_biz_id/{bk_biz_id}` | `find_module_host_relation` | `backend/components/cc/client.py:199` |
| POST | `/hosts/modules/read` | `find_host_biz_relations` | `backend/components/cc/client.py:204` |
| POST | `/findmany/module/bk_biz_id/{bk_biz_id}` | `` | `backend/components/cc/client.py:210` |
| POST | `event/watch/resource/{bk_resource}` | `check_host_event` | `backend/components/cc/client.py:216` |

### bk-job 命令与文件下发（JOB_APIGW_DOMAIN） [11 个接口]

mock 前缀 `/job/`；定义见 `backend/components/job/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `fast_execute_script/` | `fast_execute_script` | `backend/components/job/client.py:23` |
| POST | `fast_transfer_file/` | `fast_transfer_file` | `backend/components/job/client.py:29` |
| POST | `push_config_file/` | `push_config_file` | `backend/components/job/client.py:34` |
| GET | `get_job_instance_status/` | `get_job_instance_status` | `backend/components/job/client.py:39` |
| GET | `get_job_instance_ip_log/` | `get_job_instance_ip_log` | `backend/components/job/client.py:44` |
| POST | `batch_get_job_instance_ip_log/` | `batch_get_job_instance_ip_log` | `backend/components/job/client.py:49` |
| POST | `create_credential/` | `create_credential` | `backend/components/job/client.py:54` |
| POST | `create_file_source/` | `create_file_source` | `backend/components/job/client.py:59` |
| POST | `create_account/` | `create_account` | `backend/components/job/client.py:64` |
| POST | `get_account_list/` | `get_account_list` | `backend/components/job/client.py:69` |
| POST | `operate_step_instance/` | `operate_step_instance` | `backend/components/job/client.py:74` |

### bkmonitor 蓝鲸监控（BKMONITORV3_APIGW_DOMAIN） [51 个接口]

mock 前缀 `/bkmonitorv3/`；定义见 `backend/components/bkmonitorv3/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| GET | `app/custom_event/query/` | `query_custom_event_group` | `backend/components/bkmonitorv3/client.py:34` |
| GET | `app/custom_metric/list/` | `custom_time_series` | `backend/components/bkmonitorv3/client.py:39` |
| GET | `app/custom_event/get/` | `get_custom_event_group` | `backend/components/bkmonitorv3/client.py:44` |
| GET | `app/custom_metric/detail/` | `custom_time_series_detail` | `backend/components/bkmonitorv3/client.py:49` |
| POST | `app/custom_metric/create/` | `create_custom_time_series` | `backend/components/bkmonitorv3/client.py:54` |
| POST | `app/custom_event/create/` | `create_custom_event_group` | `backend/components/bkmonitorv3/client.py:59` |
| POST | `app/alarm_strategy/save/v3/` | `save_alarm_strategy_v3` | `backend/components/bkmonitorv3/client.py:64` |
| POST | `app/alarm_strategy/switch/` | `switch_alarm_strategy` | `backend/components/bkmonitorv3/client.py:69` |
| POST | `app/alarm_strategy/update_bulk/v3/` | `update_partial_strategy_v3` | `backend/components/bkmonitorv3/client.py:74` |
| POST | `app/alarm_strategy/delete/v3/` | `delete_alarm_strategy_v3` | `backend/components/bkmonitorv3/client.py:79` |
| POST | `app/alarm_strategy/search/v3/` | `search_alarm_strategy_v3` | `backend/components/bkmonitorv3/client.py:84` |
| POST | `app/collect_config/save/` | `save_collect_config` | `backend/components/bkmonitorv3/client.py:89` |
| POST | `app/collect_config/run/` | `run_collect_config` | `backend/components/bkmonitorv3/client.py:94` |
| POST | `app/collect_config/query/` | `query_collect_config` | `backend/components/bkmonitorv3/client.py:99` |
| POST | `app/collect_config/list/` | `get_collect_config_list` | `backend/components/bkmonitorv3/client.py:104` |
| GET | `app/collect_config/detail/` | `query_collect_config_detail` | `backend/components/bkmonitorv3/client.py:109` |
| POST | `app/user_group/search/` | `search_user_groups` | `backend/components/bkmonitorv3/client.py:114` |
| POST | `app/user_group/detail/` | `search_user_group_detail` | `backend/components/bkmonitorv3/client.py:119` |
| POST | `app/legacy/delete_user_groups/` | `delete_user_groups` | `backend/components/bkmonitorv3/client.py:124` |
| POST | `app/user_group/save/` | `save_user_group` | `backend/components/bkmonitorv3/client.py:131` |
| POST | `app/duty_rule/save/` | `save_duty_rule` | `backend/components/bkmonitorv3/client.py:138` |
| POST | `app/duty_rule/search/` | `search_duty_rules` | `backend/components/bkmonitorv3/client.py:144` |
| POST | `app/duty_rule/delete/` | `delete_duty_rules` | `backend/components/bkmonitorv3/client.py:149` |
| POST | `app/assign/rule_group/save/` | `save_rule_group` | `backend/components/bkmonitorv3/client.py:154` |
| POST | `app/assign/rule_group/search/` | `search_rule_groups` | `backend/components/bkmonitorv3/client.py:160` |
| POST | `app/assign/rule_group/delete/` | `delete_rule_group` | `backend/components/bkmonitorv3/client.py:165` |
| POST | `app/event/search/` | `search_event` | `backend/components/bkmonitorv3/client.py:170` |
| POST | `app/alert/search/` | `search_alert` | `backend/components/bkmonitorv3/client.py:175` |
| POST | `app/data_query/time_series_unify_query/` | `unify_query` | `backend/components/bkmonitorv3/client.py:180` |
| GET | `app/custom_event/proxy_host_info/` | `proxy_host_info` | `backend/components/bkmonitorv3/client.py:185` |
| GET | `app/action_config/search/` | `search_action_config` | `backend/components/bkmonitorv3/client.py:190` |
| POST | `app/action_config/save/` | `save_action_config` | `backend/components/bkmonitorv3/client.py:195` |
| POST | `app/action_config/edit/` | `edit_action_config` | `backend/components/bkmonitorv3/client.py:200` |
| POST | `app/shield/add/` | `add_shield` | `backend/components/bkmonitorv3/client.py:205` |
| POST | `app/shield/disable/` | `disable_shield` | `backend/components/bkmonitorv3/client.py:210` |
| POST | `app/shield/edit/` | `edit_shield` | `backend/components/bkmonitorv3/client.py:215` |
| POST | `app/shield/search/` | `list_shield` | `backend/components/bkmonitorv3/client.py:220` |
| GET | `app/shield/detail/` | `get_shield` | `backend/components/bkmonitorv3/client.py:225` |
| POST | `app/subscribe/bulk_save/` | `bulk_save_subscribe` | `backend/components/bkmonitorv3/client.py:230` |
| POST | `app/subscribe/bulk_delete/` | `bulk_delete_subscribe` | `backend/components/bkmonitorv3/client.py:235` |
| GET | `app/subscribe/list/` | `list_subscribe` | `backend/components/bkmonitorv3/client.py:240` |
| POST | `app/render_image/start_render_image_task/` | `start_render_image_task` | `backend/components/bkmonitorv3/client.py:245` |
| GET | `app/render_image/get_render_image_task_result/` | `get_render_image_result` | `backend/components/bkmonitorv3/client.py:250` |
| POST | `app/metric/get_metric_list/` | `metric_list` | `backend/components/bkmonitorv3/client.py:255` |
| POST | `app/alarm_strategy/search/` | `search_alarm_strategy` | `backend/components/bkmonitorv3/client.py:258` |
| POST | `app/alarm_strategy/save/` | `save_alarm_strategy` | `backend/components/bkmonitorv3/client.py:263` |
| POST | `app/alarm_strategy/delete/` | `delete_alarm_strategy` | `backend/components/bkmonitorv3/client.py:268` |
| POST | `app/as_code/import_config/` | `as_code_import_config` | `backend/components/bkmonitorv3/client.py:273` |
| GET | `app/collect_plugin/list/` | `collector_plugin_list` | `backend/components/bkmonitorv3/client.py:276` |
| POST | `app/collect_plugin/plugin_import_without_frontend/` | `plugin_import_without_frontend` | `backend/components/bkmonitorv3/client.py:280` |
| POST | `` | `send_monitor_event` | `backend/components/bkmonitorv3/client.py:317` |

### bk-log 日志平台（BKLOG_APIGW_DOMAIN） [10 个接口]

mock 前缀 `/bklog/`；定义见 `backend/components/bklog/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `esquery_search/` | `esquery_search` | `backend/components/bklog/client.py:23` |
| POST | `'databus/collectors/fast_create/' if is_esb else 'databus_collectors/fast_create/'` | `fast_create` | `backend/components/bklog/client.py:28` |
| POST | `'databus/collectors/{collector_config_id}/fast_update/' if is_esb else '/databus_collectors/{collector_config_id}/fast_update/'` | `fast_update` | `backend/components/bklog/client.py:33` |
| GET | `databus_collectors/pre_check/` | `pre_check` | `backend/components/bklog/client.py:40` |
| GET | `databus_collectors/` | `list_collectors` | `backend/components/bklog/client.py:45` |
| GET | `search_index_set/` | `search_index_set` | `backend/components/bklog/client.py:48` |
| POST | `databus_collectors/{collector_config_id}/run/` | `run_databus_collectors` | `backend/components/bklog/client.py:53` |
| GET | `databus_collectors/{collector_config_id}/` | `retrieve_databus_collector` | `backend/components/bklog/client.py:58` |
| POST | `query/ts/` | `query_ts` | `backend/components/bklog/client.py:63` |
| POST | `query/ts/reference/` | `query_ts_reference` | `backend/components/bklog/client.py:68` |

### bk-iam v4 权限中心（BK_IAM_V4_APIGATEWAY） [26 个接口]

mock 前缀 `/iamv4/`；定义见 `backend/components/iamv4/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `/api/v1/open/rbac/model/systems/` | `create_system` | `backend/components/iamv4/client.py:74` |
| GET | `/api/v1/open/rbac/model/systems//` | `retrieve_system` | `backend/components/iamv4/client.py:79` |
| PUT | `/api/v1/open/rbac/model/systems//` | `update_system` | `backend/components/iamv4/client.py:84` |
| GET | `/api/v1/open/rbac/model/systems//auth-token/` | `retrieve_system_auth_token` | `backend/components/iamv4/client.py:89` |
| POST | `/api/v1/open/rbac/model/systems//resource-types/` | `batch_create_resource_type` | `backend/components/iamv4/client.py:94` |
| GET | `/api/v1/open/rbac/model/systems//resource-types/` | `list_resource_type` | `backend/components/iamv4/client.py:99` |
| PUT | `/api/v1/open/rbac/model/systems//resource-types/{resource_type_id}/` | `update_resource_type` | `backend/components/iamv4/client.py:104` |
| DELETE | `/api/v1/open/rbac/model/systems//resource-types/{resource_type_id}/` | `delete_resource_type` | `backend/components/iamv4/client.py:109` |
| POST | `/api/v1/open/rbac/model/systems//actions/` | `batch_create_action` | `backend/components/iamv4/client.py:114` |
| GET | `/api/v1/open/rbac/model/systems//actions/` | `list_action` | `backend/components/iamv4/client.py:119` |
| PUT | `/api/v1/open/rbac/model/systems//actions/{action_id}/` | `update_action` | `backend/components/iamv4/client.py:124` |
| DELETE | `/api/v1/open/rbac/model/systems//actions/{action_id}/` | `delete_action` | `backend/components/iamv4/client.py:129` |
| POST | `/api/v1/open/rbac/model/systems//roles/` | `batch_create_role` | `backend/components/iamv4/client.py:134` |
| GET | `/api/v1/open/rbac/model/systems//roles/` | `list_role` | `backend/components/iamv4/client.py:139` |
| PUT | `/api/v1/open/rbac/model/systems//roles/{role_id}/` | `update_role` | `backend/components/iamv4/client.py:144` |
| DELETE | `/api/v1/open/rbac/model/systems//roles/{role_id}/` | `delete_role` | `backend/components/iamv4/client.py:149` |
| POST | `/api/v1/open/rbac/authorization/systems//auth/` | `direct_auth` | `backend/components/iamv4/client.py:154` |
| POST | `/api/v1/open/rbac/authorization/systems//relation/authorized-resources/` | `list_authorized_resource` | `backend/components/iamv4/client.py:160` |
| POST | `/api/v1/open/rbac/mgmt/systems//authorizations/` | `add_authorization` | `backend/components/iamv4/client.py:166` |
| DELETE | `/api/v1/open/rbac/mgmt/systems//authorizations/` | `revoke_authorization` | `backend/components/iamv4/client.py:172` |
| POST | `/api/v1/open/rbac/authorization/systems//auth-by-actions/` | `direct_auth_by_actions` | `backend/components/iamv4/client.py:177` |
| POST | `/api/v1/open/rbac/authorization/systems//auth-by-resources/` | `direct_auth_by_resources` | `backend/components/iamv4/client.py:182` |
| POST | `/api/v1/open/application/permission-apply-urls/` | `generate_perm_apply_url` | `backend/components/iamv4/client.py:187` |
| PUT | `/api/v1/open/mgmt/systems//roles/{role_id}/display-resource-types/` | `update_role_display_resource_types` | `backend/components/iamv4/client.py:193` |
| POST | `/api/v1/open/rbac/model/systems//roles//actions/` | `` | `backend/components/iamv4/client.py:204` |
| DELETE | `/api/v1/open/rbac/model/systems//roles//actions/?ids=` | `` | `backend/components/iamv4/client.py:213` |

### bk-hcm 机器生产平台（HCM_APIGW_DOMAIN） [11 个接口]

mock 前缀 `/hcm/`；定义见 `backend/components/hcm/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `/api/v1/woa/config/findmany/config/cvm/device/detail/` | `list_cvm_device` | `backend/components/hcm/client.py:31` |
| POST | `/api/v1/woa/bizs/{bk_biz_id}/dissolve/hosts/status/check/` | `dissolve_check` | `backend/components/hcm/client.py:36` |
| POST | `/api/v1/woa/bizs/{bk_biz_id}/task/hosts/uwork_tickets/status/check/` | `uwork_check` | `backend/components/hcm/client.py:41` |
| POST | `/api/v1/woa/bizs/{bk_biz_id}/task/create/recycle/order` | `create_biz_recycle` | `backend/components/hcm/client.py:46` |
| POST | `/api/v1/woa/bizs/{bk_biz_id}/task/create/apply` | `create_biz_apply` | `backend/components/hcm/client.py:51` |
| POST | `/api/v1/woa/system/bizs/{bk_biz_id}/task/modify/apply` | `modify_biz_apply` | `backend/components/hcm/client.py:56` |
| GET | `/api/v1/task/get_apply_status/{order_id}` | `get_apply_status` | `backend/components/hcm/client.py:61` |
| POST | `/api/v1/task/get_apply_device` | `get_apply_device` | `backend/components/hcm/client.py:66` |
| POST | `/api/v1/woa/system/config/findmany/cvm/capacity` | `get_cvm_capacity` | `backend/components/hcm/client.py:71` |
| POST | `/api/v1/woa/bizs/{bk_biz_id}/task/terminate/apply` | `update_ticket_apply_terminate` | `backend/components/hcm/client.py:76` |
| POST | `/api/v1/woa/bizs/{bk_biz_id}/task/start/apply` | `update_ticket_apply_start` | `backend/components/hcm/client.py:81` |

### bk-user 用户管理（USER_MANAGE_APIGW_DOMAIN） [4 个接口]

mock 前缀 `/usermanage/`；定义见 `backend/components/usermanage/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| GET | `'list_users/' if is_esb else 'tenant/users/'` | `list_user` | `backend/components/usermanage/client.py:38` |
| GET | `'retrieve_user/' if is_esb else 'tenant/users/{bk_username}/'` | `retrieve_user` | `backend/components/usermanage/client.py:44` |
| GET | `tenant/virtual-users/-/lookup/` | `batch_lookup_virtual_user` | `backend/components/usermanage/client.py:49` |
| 'GET' IF IS_ESB ELSE 'POST' | `'list_users/?exact_lookups={bk_usernames}' if is_esb else 'tenant/users/-/display_info/'` | `batch_query_user_display_info` | `backend/components/usermanage/client.py:54` |

### bk-itsm 审批（ITSM_APIGW_DOMAIN + ITSM_V4_APIGW_DOMAIN） [20 个接口]

mock 前缀 `/itsm/`；定义见 `backend/components/itsm/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `token/verify/` | `verify_token` | `backend/components/itsm/client.py:27` |
| POST | `create_ticket/` | `create_ticket` | `backend/components/itsm/client.py:32` |
| GET | `get_ticket_status/` | `get_ticket_status` | `backend/components/itsm/client.py:37` |
| POST | `operate_node/` | `operate_node` | `backend/components/itsm/client.py:42` |
| POST | `operate_ticket/` | `operate_ticket` | `backend/components/itsm/client.py:43` |
| GET | `get_ticket_info/` | `get_ticket_info` | `backend/components/itsm/client.py:44` |
| POST | `ticket_approval_result/` | `ticket_approval_result` | `backend/components/itsm/client.py:45` |
| GET | `get_ticket_logs/` | `get_ticket_logs` | `backend/components/itsm/client.py:50` |
| GET | `get_service_catalogs/` | `get_service_catalogs` | `backend/components/itsm/client.py:55` |
| GET | `get_services/` | `get_services` | `backend/components/itsm/client.py:60` |
| POST | `create_service_catalog/` | `create_service_catalog` | `backend/components/itsm/client.py:61` |
| POST | `import_service/` | `import_service` | `backend/components/itsm/client.py:66` |
| POST | `update_service/` | `update_service` | `backend/components/itsm/client.py:67` |
| POST | `system/migrate/` | `migrate_system` | `backend/components/itsm/client.py:197` |
| POST | `ticket/create/` | `create_ticket` | `backend/components/itsm/client.py:202` |
| GET | `ticket/detail/` | `get_ticket_detail` | `backend/components/itsm/client.py:208` |
| GET | `ticket/logs/` | `get_ticket_logs` | `backend/components/itsm/client.py:213` |
| POST | `ticket/handle/` | `handle_ticket` | `backend/components/itsm/client.py:218` |
| POST | `tickets/revoked/` | `revoke_ticket` | `backend/components/itsm/client.py:223` |
| POST | `handle_approval_node/` | `handle_approval_node` | `backend/components/itsm/client.py:228` |

### bk-base 数据平台（BKBASE_APIGW_DOMAIN） [2 个接口]

mock 前缀 `/bkbase/`；定义见 `backend/components/bkbase/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `v4/report_data/` | `report_data` | `backend/components/bkbase/client.py:56` |
| POST | `v4/metrics/cmdb/host_extra_dimensions/` | `report_host_metrics` | `backend/components/bkbase/client.py:61` |

### CMSI 通知（CMSI_APIGW_DOMAIN） [6 个接口]

mock 前缀 `/cmsi/`；定义见 `backend/components/cmsi/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `send_msg/` | `common_send_msg` | `backend/components/cmsi/client.py:36` |
| GET | `'get_msg_type/' if self.is_esb else 'channels/'` | `get_msg_type` | `backend/components/cmsi/client.py:41` |
| POST | `send_voice/` | `send_voice` | `backend/components/cmsi/client.py:46` |
| POST | `send_sms/` | `send_sms` | `backend/components/cmsi/client.py:51` |
| POST | `send_weixin/` | `send_weixin` | `backend/components/cmsi/client.py:56` |
| POST | `send_mail/` | `send_mail` | `backend/components/cmsi/client.py:61` |

### bk-chat 消息（BKCHAT_APIGW_DOMAIN） [2 个接口]

mock 前缀 `/bkchat/`；定义见 `backend/components/bkchat/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `dbm_ticket_send/` | `send_ticket_msg` | `backend/components/bkchat/client.py:23` |
| POST | `send_custom_msg/` | `send_custom_msg` | `backend/components/bkchat/client.py:29` |

### bk-nodeman 节点管理（BKNODEMAN_APIGW_DOMAIN / BKNODEMGR_APIGW_DOMAIN） [7 个接口]

mock 前缀 `/nodeman/`；定义见 `backend/components/bknodeman/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `api/plugin/operate/` | `operate_plugin` | `backend/components/bknodeman/client.py:76` |
| 'GET' IF IS_ESB ELSE 'POST' | `'api/job/details/' if is_esb else 'api/job/{job_id}/details/'` | `job_details` | `backend/components/bknodeman/client.py:77` |
| POST | `core/api/ipchooser_host/details/` | `ipchooser_host_details` | `backend/components/bknodeman/client.py:82` |
| POST | `api/v3/package/release/plugin/list` | `release_plugin_list` | `backend/components/bknodeman/client.py:112` |
| POST | `api/v3/plugin/install` | `plugin_install` | `backend/components/bknodeman/client.py:115` |
| POST | `api/v3/plugin/workflow/list` | `plugin_workflow_list` | `backend/components/bknodeman/client.py:116` |
| POST | `api/v3/topo/host/list` | `topo_host_list` | `backend/components/bknodeman/client.py:119` |

### GSE 管控（GSE_APIGW_DOMAIN） [2 个接口]

mock 前缀 `/gse/`；定义见 `backend/components/gse/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `get_agent_status/` | `get_agent_status` | `backend/components/gse/client.py:26` |
| POST | `list_agent_state/` | `list_agent_state` | `backend/components/gse/client.py:32` |

### bk-sops 标准运维（SOPS_APIGW_DOMAIN） [4 个接口]

mock 前缀 `/sops/`；定义见 `backend/components/sops/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `'create_task/' if is_esb else 'create_task/{template_id}/{bk_biz_id}/'` | `create_task` | `backend/components/sops/client.py:25` |
| POST | `'start_task/' if is_esb else 'start_task/{task_id}/{bk_biz_id}/'` | `start_task` | `backend/components/sops/client.py:30` |
| GET | `'get_task_status/' if is_esb else 'get_task_status/{task_id}/{bk_biz_id}/'` | `get_task_status` | `backend/components/sops/client.py:35` |
| GET | `'get_task_node_detail/' if is_esb else 'get_task_node_detail/{task_id}/{bk_biz_id}/'` | `get_task_node_detail` | `backend/components/sops/client.py:40` |

### CLB / 北极星名字服务（NAMESERVICE_APIGW_DOMAIN） [16 个接口]

mock 前缀 `/nameservice/`；定义见 `backend/components/db_name_service/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `/api/nameservice/clb/create_lb_and_register_target` | `clb_create_lb_and_register_target` | `backend/components/db_name_service/client.py:35` |
| POST | `/api/nameservice/clb/deregister_part_target` | `clb_deregister_part_target` | `backend/components/db_name_service/client.py:46` |
| POST | `/api/nameservice/clb/register_part_target` | `clb_register_part_target` | `backend/components/db_name_service/client.py:57` |
| POST | `/api/nameservice/clb/get_target_private_ips` | `clb_get_target_private_ips` | `backend/components/db_name_service/client.py:68` |
| POST | `/api/nameservice/clb/check_clb_register_target_by_ip` | `clb_check_clb_register_target_by_ip` | `backend/components/db_name_service/client.py:81` |
| POST | `/api/nameservice/clb/deregister_target_and_del_lb` | `clb_deregister_target_and_del_lb` | `backend/components/db_name_service/client.py:92` |
| POST | `/api/nameservice/clb/listener_change_scheduler` | `clb_listener_change_scheduler` | `backend/components/db_name_service/client.py:104` |
| POST | `/api/nameservice/clb/listener_change_session_expire_time` | `clb_listener_change_session_expire_time` | `backend/components/db_name_service/client.py:116` |
| POST | `/api/nameservice/clb/change_target_weight` | `clb_change_target_weight` | `backend/components/db_name_service/client.py:128` |
| POST | `/api/nameservice/clb/describe_target_health` | `clb_describe_target_health` | `backend/components/db_name_service/client.py:141` |
| POST | `/api/nameservice/polaris/create_service_alias_and_bind_targets` | `polaris_create_service_alias_and_bind_targets` | `backend/components/db_name_service/client.py:160` |
| POST | `/api/nameservice/polaris/unbind_part_targets` | `polaris_unbind_part_targets` | `backend/components/db_name_service/client.py:171` |
| POST | `/api/nameservice/polaris/bind_part_targets` | `polaris_bind_part_targets` | `backend/components/db_name_service/client.py:182` |
| POST | `/api/nameservice/polaris/describe_targets` | `polaris_describe_targets` | `backend/components/db_name_service/client.py:193` |
| POST | `/api/nameservice/polaris/unbind_targets_and_delete_alias_service` | `polaris_unbind_targets_and_delete_alias_service` | `backend/components/db_name_service/client.py:204` |
| POST | `/api/nameservice/clb/upgrade_to_snat_pro` | `clb_upgrade_to_snat_pro` | `backend/components/db_name_service/client.py:216` |

### GCS（GCS_APIGW_DOMAIN） [3 个接口]

mock 前缀 `/gcs/`；定义见 `backend/components/gcs/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `mysql_privileges/` | `cloud_privileges_asyn_bydbname` | `backend/components/gcs/client.py:23` |
| GET | `check_service_status/` | `cloud_service_status` | `backend/components/gcs/client.py:27` |
| POST | `blueking_grant/` | `blueking_grant` | `backend/components/gcs/client.py:39` |

### SCR（SCR_APIGW_DOMAIN） [1 个接口]

mock 前缀 `/scr/`；定义见 `backend/components/scr/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `gcscmdb/common/query/` | `common_query` | `backend/components/scr/client.py:23` |

### Uwork（UWORK_APIGW_DOMAIN） [1 个接口]

mock 前缀 `/uwork/`；定义见 `backend/components/uwork/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `/xray-srv-process-reception/queryMergedFaultInfo` | `uwork_list` | `backend/components/uwork/client.py:23` |

### Xwork（XWORK_APIGW_DOMAIN） [1 个接口]

mock 前缀 `/xwork/`；定义见 `backend/components/xwork/client.py`。

| 方法 | URL path | 属性 | 源码 |
|---|---|---|---|
| POST | `/fault_task/search` | `xwork_list` | `backend/components/xwork/client.py:35` |

### bk-iam V3 / SDK（不在 `components/*/client.py`）

| 接口/用法 | 开关 | 源码 |
|---|---|---|
| `migrate` 时 `IAMMigrator.migrate()` 向 V3 权限中心注册系统/资源/动作；`/api/v2/open/management/...` 用户组管理 | `BK_IAM_VERSION=v4` 跳过 V3 migration；`BK_IAM_SKIP=true` 跳过鉴权与授权 | `backend/iam_app/migrations/0001_initial.py:13-19`、`0002_bk_dbm_202310271104.py:13-19`、`backend/iam_app/handlers/client.py:12-57` |
| V4 资源回调 `GET /apis/iam/v4/resource/`（IAM 回调 DBM，非出向） | `BK_IAM_SKIP=true` | `backend/config/default.py:448-454` |
| 前端 403 跳转 `IAM_APP_URL` 申请权限 | 不触发 403 | `frontend/src/components/apply-permission/Catch.vue:66` |

### bk-repo 制品库（直连 requests / `bkstorages`）

| 方法 | URL path | 用途 / 源码 |
|---|---|---|
| `GET` | `/generic/temporary/download/{project}/{bucket}/{key}?token=` | 临时 token 下载；`backend/core/storages/storage.py:105-107` |
| `PUT` | `/generic/temporary/upload/{project}/{bucket}/{key}?token=` | 临时 token 上传（前端直传同路径）；`storage.py:121-123`、`frontend/src/components/db-upload/utils/bkrepo.ts:70-101` |
| `POST` | `/generic/temporary/token/create` | 签发临时凭证；`storage.py:162-175` |
| `GET` | `/repository/api/node/page/{project}/{bucket}/{key_prefix}` | 列目录/取 MD5；`storage.py:58-70` |
| `GET` | `/generic/batch/{project}/{bucket}` | 批量下载；`storage.py:87-89` |
| `POST` | `/repository/api/node/move` | 移动文件；`storage.py:136-146` |
| `GET` | `/generic/{project}/{bucket}/{key}/?download=` | 公开桶下载 URL；`storage.py:79` |
| SDK | `BKGenericRepoClient` 上传/下载/分片 | `bkstorages`，`storage.py:18-19,179-229`；`STORAGE_TYPE=FILE_SYSTEM` 可切本地，但介质包仍需可下载 |

### UserManage 虚拟用户直连、bk-notice（直连 requests / SDK）

| 方法 | URL path / 用法 | 源码 |
|---|---|---|
| `GET` | `{USER_MANAGE_APIGW_DOMAIN}/tenant/virtual-users/-/lookup/?lookup_field=login_name&lookups=bk_admin` | `backend/components/utils/handlers.py:51`（多租户关闭时不触发） |
| `POST` | `bk_notice_sdk` `api_call("register_application")` | `backend/dbm_init/services.py:520-538` |

## 4. 统一 mock 服务契约

- 所有外部 `*_APIGW_DOMAIN` 指向同一 `http://mock:9000`：真 mock 走 `/cc/`、`/job/`、`/bkrepo/`，其余全部走 `/allow/` 通配放行；按前缀路由即可避免 `/api/v1/...` 等路径重名。
- URL 拼接 `f"{base.rstrip('/')}/{url.lstrip('/')}"`（`backend/components/base.py:137`）；`{bk_biz_id}` 等由客户端渲染；mock 端应归一化多斜杠。
- 标准响应 `HTTP 200` + `{"result":true,"code":0,"data":...,"message":"","request_id":"mock"}`；`safe_response`（`base.py:571`）补齐字段。GET 走 query，写操作走 JSON body，超时 30s、重试 3 次，`verify=False`。
- 例外：`IAMV4DataAPI`（`components/iamv4/client.py:36`）只需 `{"data":...,"request_id":"mock"}`；Xwork `raw=True` 要 `{"ServiceResult":{"Data":[]}}`；bkbase 敏感检测要 `{"success":true,"detections":[]}`。
- Job 的 `raw=True` 特殊契约（部署关键）：`fast_execute_script` / `fast_transfer_file` → `{"result":true,"data":{"job_instance_id":1,"step_instance_id":1}}`；`get_job_instance_status` → `{"result":true,"data":{"finished":true,"job_instance":{"status":3},"step_instance_list":[{"step_instance_id":1}]}}`；`get_job_instance_ip_log` → `{"result":true,"data":{"log_content":"<ctx>...</ctx>"}}`。
- 常用需真实结构的接口：`CCApi.search_business`→`{"info":[{"bk_biz_id":2,"bk_biz_name":"demo"}]}`；`CCApi.search_biz_inst_topo`/`findmany`→`[]`；`JobApi.get_account_list`→`{"data":[]}`；`BKMonitorV3Api.proxy_host_info`→`[]`；`UserManage` 虚拟用户直连 → `{"data":[{"bk_username":"admin"}]}`。

### 4.1 `/allow/` 不能返回 `data:{}` 的接口（源码实测）

`DataAPI.__call__` 默认 `return response.data`（`backend/components/base.py:192-205`），调用方直接拿到 JSON 里的 `data`。以下接口会对 `data` 取下标、遍历或 `.get()`，**必须按路径覆写 `data`**，其余才可安全用 `{}`：

**A. 部署 / 流程主路径（优先补）**

| 方法 | URL path | `data` 必须返回 | 消费点 |
|---|---|---|---|
| `GET` | `/allow/databus_collectors/` | `{"list": []}` | `flow/utils/cc_manage.py:754-756,799`：`data["list"]` 遍历；部署选机/转移流程会调 `operate_host_collectors` |
| `GET` | `/allow/databus_collectors/pre_check/` | `{"allowed": true}` | `db_monitor/utils.py:237` |
| `POST` | `/allow/app/shield/add/` | `{"id": 1}` | `add_alarm_shield.py:173`：`trans_data.alarm_shield_id = res["id"]`（迁移/切换/回滚类流程） |
| `GET` | `/allow/app/shield/detail/` | `{"description":"mock","begin_time":"...","cycle_config":{},"shield_notice":false,"notice_config":{},"category":"scope"}` | `disable_alarm_shield.py:28-42`：取 `description`/`begin_time`/`cycle_config`/`shield_notice`/`notice_config`/`category` |
| `POST` | `/allow/app/shield/search/` | `{"shield_list": []}` | `db_monitor/views/shield.py:94` |
| `POST` | `/allow/databus_collectors/{id}/run/`、`/allow/app/collect_config/run/` | `{}` 可以 | 仅捕获 `ApiError`，不取字段 |

**B. 监控 / 页面 / 周期任务（按需补，避免 500）**

| 方法 | URL path | `data` 必须返回 | 消费点 |
|---|---|---|---|
| `POST` | `/allow/app/data_query/time_series_unify_query/` | `{"series": []}` | `db_monitor/tasks.py:163` 等 29 处：`["series"]` / `.get("series")` |
| `POST` | `/allow/app/alert/search/` | `{"overview": {"count": 0}, "alerts": []}` | `configuration/tasks/todo_remind_tasks.py:168` `data["overview"].get("count")`；`db_monitor/views/event.py:123` 遍历 `["alerts"]` |
| `POST` | `/allow/esquery_search/` | `{"hits": {"hits": []}}` | `components/bklog/handler.py:68`：`resp["hits"]["hits"]` |
| `GET` | `/allow/app/custom_metric/list/`、`/allow/app/custom_event/query/` | `{"list": []}` | `dbm_init/services.py:276,314`；不跑 `services_init` 时可不补 |
| `GET` | `/allow/app/custom_metric/detail/`、`/allow/app/custom_event/get/` | `{"access_token":"mock","bk_data_id":1}` | `dbm_init/services.py:303,347` |
| `POST` | `/allow/app/custom_metric/create/`、`/allow/app/custom_event/create/` | `{"time_series_group_id":1}` / `{"bk_event_group_id":1}` | `dbm_init/services.py:288,326` |
| `GET` | `/allow/app/custom_event/proxy_host_info/` | `[]` | `dbm_init/services.py:362` 遍历 |
| `POST` | `/allow/app/collect_config/query/` | `{"config_list": [], "total": 0}` | `db_monitor/models/collect.py:108` |
| `POST` | `/allow/app/alarm_strategy/search/` | `{"strategy_config_list": [], "scenario_list": []}` | `db_monitor/utils.py:31`、`export_alarm.py:119` |
| `POST` | `/allow/app/shield/*`、`save_*`（action/alarm_strategy/collect_config/duty_rule/user_group） | `{"id": 1}` | `db_monitor/utils.py:176`、`db_monitor/models/alarm.py:215,350`、`collect.py:148` |
| `GET/POST` | `/allow/...` 的 `search_duty_rules`、`search_event`、`search_user_groups`、`list_full_subscribe` | `[]` 或 `{"list": []}` | `db_monitor/models/alarm.py:168,209,1585`、`db_monitor/views/subscribe.py:127` |
| `GET` | `/allow/channels/`（CMSI `get_msg_type`，ESB 模式为 `get_msg_type/`） | `[]` | `core/notify/handlers.py:493` 遍历 |
| `POST` | `/allow/create_task/{template_id}/{bk_biz_id}/`、`GET /allow/get_task_status/{task_id}/{bk_biz_id}/` | `{"task_id": 1}` / `{"state": "FINISHED"}` | 仅 L5/Windows 外设安装流程 `L5_agent_install.py:36`、`base_service.py:587` |

**C. 明确不需要补的**：`send_event`、`send_msg`、`send_custom_msg`、`run_collect_config`、`delete_*`、`disable_shield`、`edit_shield`、`create_credential`、`create_file_source` 等纯写/通知接口，`{}` 即可。`ITSM` 在 `ITSM_FLOW_SKIP=true` 下不走；`CLB/北极星` 在申请单 `apply_clb=false` 下不走（若开启，`clb_*` 的 `data` 需要 `{"code": 0, "data": {...}}`，见 `flow/utils/clb_manage.py:41-132`）。

**建议实现**：`/allow/` 按 URL 后缀做一张上面的「结构覆写表」，未命中时返回 `{"result":true,"code":0,"data":{}}` 并打印未命中路径，本地联调时一眼就能发现还缺哪个形状。

**可直接导入的 JSON 夹具模板**：`local-dev/dbm-mock-fixtures.json` 按组件分组（`components.bk-cc` / `bk-job` / `bk-repo` / `bkmonitor` / `bklog` / `cmsi` / `sops` / `bknodeman` / `gcs` / `hcm` / `itsm` / `clb_nameservice`，共 82 条 `routes`；每组带 `env`/`wire_prefix`/`mode`/`sync` 说明，bk-repo 与 bk-job 另有 `dynamic_handlers`）。加载时遍历所有 `components[*].routes` 即可，路由 key 格式不变。

### 4.2 最小输入与渲染（`mock_values.json`）

你只需要维护 `local-dev/mock_values.json`（业务/拓扑 ID、主机列表、介质目录、Ansible SSH 配置、任务 ID 起始值，以及可选 `overrides`）；`dbm-mock-fixtures.json` 中的 `{{x.y}}` 是占位符，渲染规则：

- 字符串中的 `{{x.y}}` 做标量替换；字段值整体为 `"{{x.y}}"` 时替换为对应 JSON 结构（派生值见下）。
- `hosts.info` / `hosts.count` / `hosts.relations` / `hosts.topo_info` / `hosts.relation_read` / `topo.tree` / `topo.internal_module` 由 `hosts` + `topology` 派生。
- `overrides` 中 `"METHOD /prefix/path": {"data": ...}` 覆盖该路由的 `data`。

参考渲染实现（放进你的 mock 服务即可）：

```python
import json, re

def render(values, templates):
    t, biz, cloud = values["topology"], values["identity"]["bk_biz_id"], values["identity"]["bk_cloud_id"]
    idle_set, mysql_set = t["idle_set_id"], t["mysql_set_id"]
    hosts = [{
        "bk_host_id": h["bk_host_id"], "bk_host_innerip": h["ip"], "bk_host_outerip": h["ip"],
        "bk_cloud_id": cloud, "bk_cloud_name": "直连区域",
        "bk_os_name": "Tencent linux release 1.2 (Final)", "bk_os_type": "linux",
        "bk_svr_device_cls_name": "D2-4-50-10", "bk_cpu": 16, "bk_mem": 32768, "bk_disk": 2000,
        "bk_agent_id": f'agent-{h["bk_host_id"]}', "bk_cloud_inst_id": "", "bk_idc_area": t["bk_idc_area"],
        "bk_idc_area_id": 5, "idc_city_id": t["idc_city_id"], "idc_city_name": t["idc_city_name"],
        "idc_id": 1, "idc_name": t["idc_name"], "rack": t["rack"], "rack_id": "104599",
        "sub_zone": "上海-宝信", "sub_zone_id": "154", "net_device_id": "", "bk_state": "正常"
    } for h in values["hosts"]]
    relations = [{"bk_host_id": h["bk_host_id"], "bk_biz_id": biz,
                  "bk_set_id": idle_set, "bk_module_id": t["idle_module_id"]} for h in values["hosts"]]
    topo_info = [{"host": host, "topo": [
        {"bk_inst_id": idle_set, "bk_inst_name": "空闲机池", "bk_obj_id": "set"},
        {"bk_inst_id": t["idle_module_id"], "bk_inst_name": "空闲机", "bk_obj_id": "module"}]} for host in hosts]
    ctx = {"identity": values["identity"], "topology": t, "job": values["job"],
           "shield": values["shield"], "repo": values["repo"], "ansible": values["ansible"],
           "hosts": {"0": {"ip": hosts[0]["bk_host_innerip"]} if hosts else {},
                     "info": hosts, "count": len(hosts), "relations": relations,
                     "topo_info": topo_info,
                     "relation_read": {"count": len(hosts), "data": [
                         dict(r, bk_set_name="空闲机池", bk_module_name="空闲机") for r in relations]}},
           "topo": {"tree": [{"bk_inst_id": idle_set, "bk_inst_name": "空闲机池", "bk_obj_id": "set", "child": [
                        {"bk_inst_id": t["idle_module_id"], "bk_inst_name": "空闲机", "bk_obj_id": "module"},
                        {"bk_inst_id": t["fault_module_id"], "bk_inst_name": "故障机", "bk_obj_id": "module"},
                        {"bk_inst_id": t["recycle_module_id"], "bk_inst_name": "待回收", "bk_obj_id": "module"}]},
                        {"bk_inst_id": mysql_set, "bk_inst_name": "MySQL集群", "bk_obj_id": "set", "child": [
                        {"bk_inst_id": t["mysql_module_id"], "bk_inst_name": "MySQL", "bk_obj_id": "module"}]}],
                    "internal_module": {"bk_set_id": idle_set, "bk_set_name": "空闲机池", "module": [
                        {"bk_module_id": t["idle_module_id"], "bk_set_id": idle_set, "bk_module_name": "空闲机", "default": 1},
                        {"bk_module_id": t["fault_module_id"], "bk_set_id": idle_set, "bk_module_name": "故障机", "default": 2},
                        {"bk_module_id": t["recycle_module_id"], "bk_set_id": idle_set, "bk_module_name": "待回收", "default": 3}]}}}
    pat = re.compile(r"\{\{([\w.]+)\}\}")
    def get(path):
        cur = ctx
        for part in path.split("."): cur = cur[part]
        return cur
    def sub(node):
        if isinstance(node, str):
            m = pat.fullmatch(node)
            return get(m.group(1)) if m else pat.sub(lambda x: str(get(x.group(1))), node)
        if isinstance(node, dict): return {k: sub(v) for k, v in node.items()}
        if isinstance(node, list): return [sub(x) for x in node]
        return node
    routes = {}
    for comp in templates["components"].values():
        for key, resp in comp.get("routes", {}).items(): routes[key] = sub(resp)
    for key, override in values.get("overrides", {}).items():
        routes.setdefault(key, {"result": True, "code": 0, "message": "success"})
        routes[key]["data"] = override.get("data", override)
    return routes
```

渲染后的 `routes` 即第 4 节可直接按 `METHOD + 归一化 path` 查表返回的完整响应体。

## 5. 其他直连外部平台（不在 `components/*/client.py`）

| 服务 | 接口/用法 | 开关或规避 | 源码 |
|---|---|---|---|
| bk-notice 通知中心 | `api_call("register_application")`；通知入口注册 | 不跑 `services_init register_application` | `backend/urls.py:91`、`backend/dbm_init/services.py:520-538` |
| bkoauth / SSM | `POST {OAUTH_API_URL}/api/v1/auth/access-tokens`（open）、`GET {OAUTH_API_URL}/auth_api/token/` | cookie 绕过登录，不触发 | `backend/components/bk.py:104-134`、`backend/env/__init__.py:161-165` |
| 监控自定义上报 | `POST {BKAPP_MONITOR_REPORTER_URL}`，settings import 期起后台线程 | `BKAPP_MONITOR_REPORTER_ENABLE=false` | `config/default.py:790-794`、`backend/bk_dataview/prometheus/reporter.py:17-42` |
| Kafka 反向上报 | 5 个 `KafkaProducer`，`REVERSE_REPORT_KAFKA_OPTIONS` | `REVERSE_REPORT_MODE=DIRECT` | `backend/env/__init__.py:356-364`、`backend/db_proxy/reverse_api/common/impl/sync_report/kafka_mode/kafka_report.py:25-46` |
| 腾讯云 COS | `qcloud_cos.CosS3Client`：`create_bucket`/`bucket_exists`/`put_bucket_tagging`/`put_bucket_policy`/`list_buckets`/`delete_bucket` | 仅 Doris 备份桶流程 | `backend/components/cos/client.py:34-152` |
| 腾讯云监控 / 标签 | `POST https://monitor.internal.tencentcloudapi.com/`（`DescribeAlarmHistories`）、`tag.*.tencentcloudapi.com` | 仅周期任务，不起 beat | `backend/db_periodic_task/local_tasks/tencent_cloud_alarm/client.py:24,49,106,129,169` |
| AIDev 网关 | `BK_AIDEV_APIGW_ENDPOINT` + `MESSAGE_REDIS_URL` | `ENABLE_DBM_AI=false` | `backend/dbm_aiagent/config.py:18-26` |
| bkmonitor/grafana 代理 | `/api/users/lookup`、`/api/admin/users/`、`/api/orgs/*`、`/api/datasources/*`、`/api/dashboards/db`，Basic Auth `admin/admin` | Grafana 可真实起 chart 自带镜像，或 `GRAFANA_URL` 指 mock | `backend/bk_dataview/grafana/client.py:18,25-134`、`views.py:43,344` |
| 前端外链 | `BK_LOGIN_URL`、`BK_IAM_URL`、`BK_USER_MANAGE_URL`、`BK_CMDB_URL`、`BKMONITOR_URL`、`BK_HCM_URL` | 登录用 cookie 绕过；外链可留空/指 mock | `frontend/src/App.vue:40-50`、`services/http/middleware/response.ts:29-40`、`backend/configuration/views/system.py:126-170` |

## 6. docker-compose 环境变量（外部指向 mock，内部指向 compose 服务）

```dotenv
# 身份与开关（无需 bk-login / OAuth / KMS / IAM / ITSM）
APP_ID=bk-dbm
APP_TOKEN=mock-token-1234567890
DEFAULT_USERNAME=admin
RUN_VER=open
BK_IAM_SKIP=true
BK_IAM_VERSION=v4
ITSM_FLOW_SKIP=true
ENABLE_MULTI_TENANT_MODE=false
ENABLE_KMS=false
ENABLE_DBM_AI=false
BKAPP_MONITOR_REPORTER_ENABLE=false
ENABLE_OTEL_TRACE=false
STORAGE_TYPE=BLUEKING_ARTIFACTORY
REVERSE_REPORT_MODE=DIRECT
DOMAIN_SKIP_PROXY=true
DRS_SKIP_SSL=true
ENABLE_EXTERNAL_PROXY=false
ENABLE_OPEN_EXTERNAL_PROXY=false

# 真实 MySQL + Redis
REDIS_HOST=redis
DB_HOST=mysql
REPORT_DB_HOST=mysql
STATS_DB_HOST=mysql

# ===== 内部服务：指向 docker-compose 服务名（不 mock） =====
DBCONFIG_APIGW_DOMAIN=http://dbconfig:8080/
DRS_APIGW_DOMAIN=http://db-remote-service:8080/
MYSQL_PRIV_MANAGER_APIGW_DOMAIN=http://db-priv:8080/
DBRESOURCE_APIGW_DOMAIN=http://db-resource:8080/
DNS_APIGW_DOMAIN=http://db-dns-api:8080/
PARTITION_APIGW_DOMAIN=http://db-partition:8080/
MYSQL_SIMULATION_DOMAIN=http://db-simulation:8080/
HADB_APIGW_DOMAIN=http://hadb-api:8080/
HADBV2_APIGW_DOMAIN=http://hadb-api:8080/
BACKUP_APIGW_DOMAIN=http://backup-server:7000/
GRAFANA_URL=http://grafana:3000

# ===== 外部平台：三个真 mock，其余统一 /allow/ 放行 =====
MOCK=http://mock:9000
CC_APIGW_DOMAIN=${MOCK}/cc/
JOB_APIGW_DOMAIN=${MOCK}/job/
BKREPO_ENDPOINT_URL=${MOCK}/bkrepo

ALLOW=${MOCK}/allow/
BK_COMPONENT_API_URL=${ALLOW}
BKMONITORV3_APIGW_DOMAIN=${ALLOW}
BKLOG_APIGW_DOMAIN=${ALLOW}
BK_IAM_V4_APIGATEWAY=${ALLOW}
BK_IAM_APIGATEWAY=${ALLOW}
BK_IAM_V3_INNER_HOST=${ALLOW}
HCM_APIGW_DOMAIN=${ALLOW}
USER_MANAGE_APIGW_DOMAIN=${ALLOW}
ITSM_APIGW_DOMAIN=${ALLOW}
ITSM_V4_APIGW_DOMAIN=${ALLOW}
CMSI_APIGW_DOMAIN=${ALLOW}
BKCHAT_APIGW_DOMAIN=${ALLOW}
BKBASE_APIGW_DOMAIN=${ALLOW}
BKNODEMAN_APIGW_DOMAIN=${ALLOW}
GSE_APIGW_DOMAIN=${ALLOW}
SOPS_APIGW_DOMAIN=${ALLOW}
NAMESERVICE_APIGW_DOMAIN=${ALLOW}
GCS_APIGW_DOMAIN=${ALLOW}
GCS_DIRECT_APIGW_DOMAIN=${ALLOW}
SCR_APIGW_DOMAIN=${ALLOW}
UWORK_APIGW_DOMAIN=${ALLOW}
XWORK_APIGW_DOMAIN=${ALLOW}
BKAPP_MONITOR_REPORTER_URL=${ALLOW}
OAUTH_API_URL=${ALLOW}
```

> dotenv 不展开变量时把 `${MOCK}` 直接写成 `http://mock:9000`。`bk-tenant-dev.values.yml` 中的 `global.kms`、`externalKafka`、`tenant-router`、`serviceInit.*` 是 Helm 部署编排：本地全部关闭，只保留 MySQL/Redis 与上述内部服务。

## 7. 登录与启动步骤

1. 起 `mysql`、`redis`、内部服务容器、`mock:9000`。
2. 写入 `local.env`（`config/__init__.py:24` 默认读 `dbm-ui/local.env`，可用 `ENV_FILE` 覆盖）。
3. `python manage.py migrate --settings=config.dev`（`BK_IAM_VERSION=v4` 跳过 IAM V3 migration）。
4. 起 Web 与 Celery worker/beat；不要执行 `services_init all` / `sync_saas_apigw`。
5. 请求带 cookie `bk_app_code=bk-dbm; bk_app_secret=mock-token-1234567890` 即管理员身份（`backend/bk_web/middleware.py:90-130`，生效变量为 `APP_ID`/`APP_TOKEN`）。

## 8. 可接受的功能缺失

真实 IAM 鉴权与审批流、CMDB/监控/日志平台真实数据、bk-repo 之外的介质生产、AIDev/MCP、通知发送、腾讯云 COS 备份、云区域反向上报；前提是第 2 节的 Job / CC / BKRepo 保真度满足，MySQL 单机与 TendbHA 部署主流程可走通。
