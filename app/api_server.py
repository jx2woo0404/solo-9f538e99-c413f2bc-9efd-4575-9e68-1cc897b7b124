"""模拟 Kubernetes API Server（Batch/v1 Job）。

仅实现演练需要的最小表面：

* ``GET  /health``
* ``GET  /apis/batch/v1/namespaces/{ns}/jobs``（支持 ``labelSelector``）
* ``POST /apis/batch/v1/namespaces/{ns}/jobs``（按 name 与 slot 标签双重去重）
* ``GET  /apis/batch/v1/namespaces/{ns}/jobs/{name}``
* ``POST /sim/reset``、``GET /sim/jobs``、``GET /sim/requests``（演练核对用）

它是**独立进程/容器**，控制器通过 HTTP 调用它；调用额度由控制器每轮计数。
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import settings
from .k8s_store import JobAlreadyExists, K8sStore

_LABEL_SLOT = "drill/slot-uid"
_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_SA_USER_RE = re.compile(r"^system:serviceaccount:([a-z0-9]([-a-z0-9]*[a-z0-9])?):([a-z0-9]([-a-z0-9]*[a-z0-9])?)$")
_RESOURCES = {"pods", "events"}
_VERBS = {"list"}

store = K8sStore(settings.API_DB)


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.init_schema()
    store.log_request("STARTUP", "/", 200, f"simulated k8s api ready, db={settings.API_DB}")
    yield


app = FastAPI(
    title="模拟 Kubernetes API Server — CronJob 补跑演练",
    version="1.0.0",
    description=(
        "本地演练用的 K8s Batch/v1 Job API 替身。控制器（app.main）通过 HTTP 调用本服务；"
        "所有请求与 Job 持久化在独立 SQLite 文件中。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception as exc:  # noqa: BLE001
        store.log_request(request.method, request.url.path, 500, repr(exc))
        raise
    if request.url.path.startswith(("/apis/", "/sim/")):
        store.log_request(request.method, request.url.path, status)
    return response


def _k8s_error(status: int, reason: str, message: str, code: int | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "kind": "Status",
            "apiVersion": "v1",
            "metadata": {},
            "status": "Failure",
            "reason": reason,
            "message": message,
            "code": code or status,
        },
    )


@app.get("/health", tags=["模拟 API"])
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "simulated-k8s-api", "jobs": store.count()}


@app.get("/sim/state", tags=["演练核对"])
def sim_state() -> dict[str, Any]:
    return {"jobs_count": store.count(), "jobs": store.list_jobs(), "requests": store.list_requests()}


@app.get("/sim/jobs", tags=["演练核对"])
def sim_jobs(namespace: str | None = None) -> dict[str, Any]:
    jobs = store.list_jobs(namespace=namespace)
    return {"count": len(jobs), "items": jobs}


@app.get("/sim/requests", tags=["演练核对"])
def sim_requests() -> dict[str, Any]:
    reqs = store.list_requests()
    return {"count": len(reqs), "items": reqs}


@app.post("/sim/reset", tags=["演练核对"])
def sim_reset() -> dict[str, Any]:
    store.reset()
    store.log_request("POST", "/sim/reset", 200,
                      "jobs and request logs cleared (rbac policies retained)")
    return {"reset": True, "jobs_count": store.count()}


# --------------------------------------------------------------- RBAC 模拟配置
@app.get("/sim/rbac", tags=["RBAC 模拟"])
def sim_rbac_list(subject_namespace: str | None = None,
                  subject_name: str | None = None) -> dict[str, Any]:
    """列出模拟 RBAC 授权策略（可按 ServiceAccount 过滤）。"""
    items = store.list_rbac_policies(subject_namespace, subject_name)
    return {"count": len(items), "items": items}


@app.post("/sim/rbac", tags=["RBAC 模拟"])
async def sim_rbac_upsert(request: Request) -> JSONResponse:
    """登记/覆盖一条模拟 RBAC 策略。

    集群级示例：
      {"subject":{"namespace":"inspection","name":"inspector-sa"},
       "scope":"cluster","resource":"pods","verb":"list","allowed":true}
    命名空间级示例（scope=namespace 时 namespace 必填）：
      {"subject":{"namespace":"inspection","name":"inspector-sa"},
       "scope":"namespace","namespace":"team-a","resource":"events",
       "verb":"list","allowed":true}
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _k8s_error(400, "BadRequest", "request body must be JSON")
    subject = body.get("subject") or {}
    subject_namespace = subject.get("namespace")
    subject_name = subject.get("name")
    scope = body.get("scope")
    namespace = body.get("namespace")
    resource = body.get("resource")
    verb = body.get("verb")
    allowed = bool(body.get("allowed", False))
    if not subject_namespace or not _NAME_RE.match(subject_namespace) or len(subject_namespace) > 63:
        return _k8s_error(422, "Invalid", "subject.namespace 缺失或不符合 RFC1123 标签")
    if not subject_name or not _NAME_RE.match(subject_name) or len(subject_name) > 63:
        return _k8s_error(422, "Invalid", "subject.name 缺失或不符合 RFC1123 标签")
    if scope not in ("cluster", "namespace"):
        return _k8s_error(422, "Invalid", "scope 必须是 cluster 或 namespace")
    if scope == "cluster" and namespace:
        return _k8s_error(422, "Invalid", "集群级策略不应携带 namespace")
    if scope == "namespace" and (not namespace or not _NAME_RE.match(namespace)):
        return _k8s_error(422, "Invalid", "命名空间级策略必须提供合法 namespace")
    if resource not in _RESOURCES:
        return _k8s_error(422, "Invalid", f"resource 仅支持 {sorted(_RESOURCES)}")
    if verb not in _VERBS:
        return _k8s_error(422, "Invalid", f"verb 仅支持 {sorted(_VERBS)}")
    try:
        policy = store.upsert_rbac_policy(
            subject_namespace=subject_namespace, subject_name=subject_name,
            scope=scope, namespace=namespace, resource=resource, verb=verb,
            allowed=allowed,
        )
    except ValueError as exc:
        return _k8s_error(422, "Invalid", str(exc))
    return JSONResponse(status_code=201, content={"policy": policy})


@app.post("/sim/rbac/reset", tags=["RBAC 模拟"])
def sim_rbac_reset() -> dict[str, Any]:
    """清空全部模拟 RBAC 策略（不影响 Job）。"""
    store.reset_rbac()
    store.log_request("POST", "/sim/rbac/reset", 200, "all rbac policies cleared")
    return {"reset": True}


# ------------------------------------------------- authorization.k8s.io/v1 SAR
@app.post("/apis/authorization.k8s.io/v1/subjectaccessreviews", tags=["授权核查"])
async def subject_access_review(request: Request) -> JSONResponse:
    """模拟 Kubernetes SubjectAccessReview：按模拟 RBAC 策略返回 allowed。

    仅接受 ServiceAccount 主体（user 形如
    ``system:serviceaccount:<namespace>:<name>``），资源限于 pods/events、
    动词限于 list；未配置任何匹配策略时默认拒绝（NoPolicyMatched）。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _k8s_error(400, "BadRequest", "request body must be JSON")

    spec = body.get("spec") or {}
    user = spec.get("user", "")
    match = _SA_USER_RE.match(user or "")
    if not match:
        return _k8s_error(
            422, "Invalid",
            "仅支持 ServiceAccount 主体：spec.user 须为 "
            "system:serviceaccount:<namespace>:<name>",
        )
    subject_namespace, subject_name = match.group(1), match.group(3)
    resource_attributes = spec.get("resourceAttributes") or {}
    resource = resource_attributes.get("resource")
    verb = resource_attributes.get("verb")
    namespace = resource_attributes.get("namespace")
    if resource not in _RESOURCES or verb not in _VERBS:
        return _k8s_error(
            422, "Invalid",
            f"本模拟仅支持 resource={sorted(_RESOURCES)} 且 verb={sorted(_VERBS)} 的核查",
        )
    if namespace is not None and not _NAME_RE.match(namespace):
        return _k8s_error(422, "Invalid", f"非法命名空间名: {namespace!r}")

    decision = store.evaluate_access(
        subject_namespace=subject_namespace, subject_name=subject_name,
        resource=resource, verb=verb, namespace=namespace,
    )
    return JSONResponse(
        status_code=201,
        content={
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SubjectAccessReview",
            "status": {
                "allowed": decision["allowed"],
                "reason": decision["reason"],
                "evaluatedPolicy": decision["evaluated_policy"],
            },
        },
    )


@app.get("/apis/batch/v1/namespaces/{namespace}/jobs", tags=["K8s API"])
def list_jobs(namespace: str, labelSelector: str | None = None) -> dict[str, Any]:
    items = store.list_jobs(namespace=namespace, label_selector=labelSelector)
    return {
        "apiVersion": "batch/v1",
        "kind": "JobList",
        "metadata": {"resourceVersion": "1"},
        "items": items,
    }


@app.post("/apis/batch/v1/namespaces/{namespace}/jobs", tags=["K8s API"])
async def create_job(namespace: str, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _k8s_error(400, "BadRequest", "request body must be JSON")

    metadata = body.get("metadata") or {}
    name = metadata.get("name")
    if not name or not _NAME_RE.match(name) or len(name) > 63:
        return _k8s_error(
            422, "Invalid",
            f"Job name {name!r} 不符合 K8s 命名规则（小写字母/数字/连字符，<=63）",
        )
    if metadata.get("namespace") and metadata["namespace"] != namespace:
        return _k8s_error(422, "Invalid", "metadata.namespace 与路径 namespace 不一致")
    labels = metadata.get("labels") or {}
    if not labels.get(_LABEL_SLOT):
        return _k8s_error(422, "Invalid", f"缺少标签 {_LABEL_SLOT}（演练幂等键）")

    # 以路径 namespace 为准落库
    body.setdefault("metadata", {})["namespace"] = namespace
    try:
        job = store.insert_job(body)
    except JobAlreadyExists as exc:
        return _k8s_error(
            409, "AlreadyExists",
            f"Job {exc.name} 已存在（slot={exc.slot_uid}）；每个计划点最多一个 Job",
        )
    except ValueError as exc:
        return _k8s_error(422, "Invalid", str(exc))

    return JSONResponse(status_code=201, content=job)


@app.get("/apis/batch/v1/namespaces/{namespace}/jobs/{name}", tags=["K8s API"])
def get_job(namespace: str, name: str) -> JSONResponse:
    job = store.get_job(name)
    if job is None or job.get("metadata", {}).get("namespace") != namespace:
        return _k8s_error(404, "NotFound", f"Job {name} not found in namespace {namespace}")
    return JSONResponse(status_code=200, content=job)
