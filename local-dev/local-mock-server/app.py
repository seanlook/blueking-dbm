"""Unified local mock service for DBM external platform dependencies.

Loads local-dev/mock_values.json + local-dev/dbm-mock-fixtures.json, serves
bk-repo files from a local directory, executes bk-job requests synchronously
through Ansible, and returns shape-aware allow-all responses for everything else.
"""
import json
import logging
import os
from typing import Tuple

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from ansible_runner import JobRunner
from appcache import sync_app_cache
from bkrepo import RepoService
from render import OK, load, normalize_path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dbm-mock")

app = FastAPI(title="DBM Local Mock", docs_url=None, redoc_url=None)
values, routes = load()
repo = RepoService(values)
job_runner = JobRunner(values, repo)
# dbm-migrate 可能尚未建表，首次失败会在后续 /cc/ 请求中重试
sync_app_cache(values)


def _ok(data, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"result": True, "code": 0, "message": "success", "data": data},
                        status_code=status_code)


def _err(message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse({"result": False, "code": status_code, "message": message, "data": None},
                        status_code=status_code)


async def _json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _split_repo_path(rest: str, min_parts: int = 3) -> Tuple[str, str, str]:
    """Split '<project>/<bucket>/<key>' from a /bkrepo/... path tail."""
    parts = [p for p in rest.split("/") if p]
    if len(parts) < min_parts:
        raise ValueError("invalid bkrepo path")
    return parts[0], parts[1], "/".join(parts[2:])


def _filter_businesses(resp: dict, body: dict) -> dict:
    """Honor biz_property_filter.bk_biz_id equal rules (used by manage_biz)."""
    rules = ((body.get("biz_property_filter") or {}).get("rules") or [])
    wanted = {str(r["value"]) for r in rules
              if r.get("field") == "bk_biz_id" and r.get("operator") == "equal" and "value" in r}
    if not wanted:
        return resp
    data = resp.get("data") or {}
    info = [b for b in data.get("info", []) if str(b.get("bk_biz_id")) in wanted]
    return {**resp, "data": {**data, "count": len(info), "info": info}}


def _with_repo_prefix(full_path: str, project: str, bucket: str) -> str:
    """bk-repo 的 move 接口传的是不含 project/bucket 的仓库内路径，补上本地目录前缀"""
    full_path = full_path or ""
    prefix = f"/{project}/{bucket}/"
    if full_path.startswith(prefix):
        return full_path
    return prefix + full_path.lstrip("/")


async def handle_bkrepo(request: Request, path: str) -> Response | None:
    method = request.method
    # /bkrepo/generic/temporary/token/create —— 页面上传前由 DBM 后端申请临时凭证
    if method == "POST" and path == "/bkrepo/generic/temporary/token/create":
        body = await _json_body(request)
        paths = body.get("fullPathSet") or ["/"]
        tokens = []
        for p in paths:
            full = p if p.startswith("/") else "/" + p
            tokens.append({
                "token": "local-upload-token",
                "fullPath": full,
                "projectId": body.get("projectId"),
                "repoName": body.get("repoName"),
                "expireSeconds": body.get("expireSeconds", 86400),
                "permits": body.get("permits", 1),
                "type": body.get("type", "ALL"),
            })
        return JSONResponse({"result": True, "code": 0, "message": "success", "data": tokens})

    # /bkrepo/generic/temporary/download/{project}/{bucket}/{key}
    prefix = "/bkrepo/generic/temporary/download/"
    if method == "GET" and path.startswith(prefix):
        try:
            project, bucket, key = _split_repo_path(path[len(prefix):])
        except ValueError:
            return _err("invalid download path")
        f = repo.get_file(f"{project}/{bucket}/{key}")
        return FileResponse(f, media_type="application/octet-stream", filename=f.name) if f else _err("file not found", 404)

    # /bkrepo/generic/temporary/upload/{project}/{bucket}/{key}
    # 返回 bkrepo 原生 shape：前端从 response.data.fullPath/md5/name/size 取暂存区文件信息
    prefix = "/bkrepo/generic/temporary/upload/"
    if method == "PUT" and path.startswith(prefix):
        try:
            project, bucket, key = _split_repo_path(path[len(prefix):])
        except ValueError:
            return _err("invalid upload path")
        stored = await repo.put_async_stream(f"{project}/{bucket}/{key}", request.stream())
        return JSONResponse({
            "result": True,
            "code": 0,
            "message": None,
            "data": {
                "name": stored.name,
                "fullPath": "/" + key,
                "path": "/" + key,
                "size": stored.stat().st_size,
                "md5": repo.file_md5(stored),
            },
        })

    # /bkrepo/generic/batch/{project}/{bucket}  (must precede generic download)
    prefix = "/bkrepo/generic/batch/"
    if method == "GET" and path.startswith(prefix):
        parts = [p for p in path[len(prefix):].split("/") if p]
        if len(parts) < 2:
            return _err("invalid batch path")
        body = await _json_body(request)
        content = repo.batch_zip(parts[0], parts[1], body.get("paths") or [])
        return Response(content=content, media_type="application/zip")

    # /bkrepo/generic/{project}/{bucket}/{key}
    prefix = "/bkrepo/generic/"
    if method == "GET" and path.startswith(prefix):
        try:
            project, bucket, key = _split_repo_path(path[len(prefix):])
        except ValueError:
            return _err("invalid download path")
        f = repo.get_file(f"{project}/{bucket}/{key}")
        return FileResponse(f, media_type="application/octet-stream", filename=f.name) if f else _err("file not found", 404)

    # /bkrepo/repository/api/node/page/{project}/{bucket}/{key_prefix}
    prefix = "/bkrepo/repository/api/node/page/"
    if method == "GET" and path.startswith(prefix):
        try:
            project, bucket, key_prefix = _split_repo_path(path[len(prefix):], min_parts=2)
        except ValueError:
            return _err("invalid list path")
        q = request.query_params
        try:
            page_size = int(q.get("pageSize") or 1000)
            page_number = int(q.get("PageNumber") or q.get("pageNumber") or 1)
        except ValueError:
            return _err("invalid pagination params")
        return _ok(repo.list_dir(project, bucket, key_prefix, page_size, page_number))

    # /bkrepo/repository/api/node/move
    if method == "POST" and path == "/bkrepo/repository/api/node/move":
        body = await _json_body(request)
        src_project = body.get("srcProjectId") or values["repo"]["project"]
        src_bucket = body.get("srcRepoName") or values["repo"]["bucket"]
        dst_project = body.get("destProjectId") or src_project
        dst_bucket = body.get("destRepoName") or src_bucket
        moved = repo.move(
            _with_repo_prefix(body.get("srcFullPath", ""), src_project, src_bucket),
            _with_repo_prefix(body.get("destFullPath", ""), dst_project, dst_bucket),
            bool(body.get("overwrite", False)),
        )
        return _ok(True) if moved else _err("move failed", 404)

    return None


async def handle_job(request: Request, path: str) -> Response | None:
    method = request.method
    if method == "POST" and path in ("/job/fast_execute_script/", "/job/fast_transfer_file/",
                                     "/job/push_config_file/"):
        body = await _json_body(request)
        try:
            if path == "/job/fast_execute_script/":
                return JSONResponse(job_runner.fast_execute_script(body))
            return JSONResponse(job_runner.fast_transfer_file(body))
        except (ValueError, RuntimeError) as exc:
            log.exception("job execution failed")
            return _err(str(exc), 500)

    if method == "GET" and path == "/job/get_job_instance_status/":
        try:
            job_id = int(request.query_params.get("job_instance_id", 0))
        except ValueError:
            return _err("invalid job_instance_id")
        return _ok(job_runner.status(job_id))

    if method == "GET" and path == "/job/get_job_instance_ip_log/":
        try:
            job_id = int(request.query_params.get("job_instance_id", 0))
        except ValueError:
            return _err("invalid job_instance_id")
        ip = request.query_params.get("ip")
        return _ok(job_runner.ip_log(job_id, ip))

    if method == "POST" and path == "/job/batch_get_job_instance_ip_log/":
        body = await _json_body(request)
        try:
            job_id = int(body.get("job_instance_id", 0))
        except ValueError:
            return _err("invalid job_instance_id")
        ip = body.get("ip")
        return _ok(job_runner.ip_log(job_id, ip))

    return None


@app.get("/login", include_in_schema=False)
@app.get("/login/", include_in_schema=False)
async def login_stub(request: Request) -> Response:
    """Local bk-login replacement: grant admin session and bounce back to DBM."""
    # 始终回到 DBM 首页：c_url 往往又指向 DBM 的 /login/，直接跳回去会无限套娃
    target = os.getenv("MOCK_DBM_URL", "http://127.0.0.1:18000/")
    resp = RedirectResponse(url=target, status_code=302)
    resp.set_cookie("bk_app_code", os.getenv("MOCK_APP_ID", "bk-dbm"), path="/")
    resp.set_cookie("bk_app_secret", os.getenv("MOCK_APP_TOKEN", "mock-token-1234567890"), path="/")
    return resp


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def dispatch(request: Request, full_path: str) -> Response:
    path = normalize_path("/" + full_path)
    method = request.method

    if path.startswith("/bkrepo/"):
        resp = await handle_bkrepo(request, path)
        if resp is not None:
            return resp

    if path.startswith("/job/"):
        resp = await handle_job(request, path)
        if resp is not None:
            return resp

    # manage_biz 会按 bk_biz_id 精确查询 CC 业务，需按过滤条件返回对应业务
    if method == "POST" and path == "/cc/biz/search/bk_supplier_account":
        resp = routes.lookup(method, path)
        if resp is not None:
            return JSONResponse(_filter_businesses(resp, await _json_body(request)))

    # DBM 业务下拉依赖 AppCache.status == 'managed'；dbm-web 就绪后首次查 CMDB 时调用 manage_biz
    if method == "POST" and path.startswith("/cc/"):
        sync_app_cache(values)

    resp = routes.lookup(method, path)
    if resp is not None:
        return JSONResponse(resp)

    log.warning("UNMATCHED %s %s -> allow-all", method, path)
    return JSONResponse(OK)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("MOCK_HOST", "0.0.0.0"), port=int(os.getenv("MOCK_PORT", "9000")))
