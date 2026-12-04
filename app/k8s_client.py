"""控制器访问“模拟 Kubernetes API Server”的 HTTP 客户端。

调用语义与真实 K8s 客户端一致：先按幂等键（标签 ``drill/slot-uid``）查询，
不存在再创建；创建返回 409 视为已存在。

故障注入（演练专用，由 /api/fault 控制，一次性触发）：

* ``disconnect_before_write``：下一次创建在**发出请求之前**模拟连接断开，
  模拟 API 不会收到请求、更不会落库；控制器记录一次失败调用并在下轮重试。
* ``drop_response_after_commit``：下一次创建的 POST 真实到达模拟 API 并**提交
  落库**，但客户端丢弃成功回执、抛出“回执丢失”；控制器把计划点置为 uncertain，
  重启后靠查询对账发现 Job 已存在，绝不重复创建。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from . import settings
from .controller_db import ControllerStore


class K8sClientError(Exception):
    code = "error_client"
    http_status: int | None = None

    def __init__(self, message: str = "", *, http_status: int | None = None):
        super().__init__(message or self.__class__.__name__)
        if http_status is not None:
            self.http_status = http_status


class SimulatedDisconnect(K8sClientError):
    """创建请求未落库即断开（本模拟中请求未发出）。"""

    code = "error_disconnect_before_persist"


class ReceiptLostAfterCommit(K8sClientError):
    """创建已在 API Server 落库，但成功回执丢失。"""

    code = "error_receipt_lost_after_commit"

    def __init__(self, message: str = "", *, http_status: int = 201):
        super().__init__(message, http_status=http_status)


class AlreadyExists(K8sClientError):
    code = "already_exists"

    def __init__(self, name: str):
        super().__init__(f"Job {name} already exists", http_status=409)
        self.name = name


def build_job_manifest(
    slot: dict[str, Any],
    config: dict[str, Any],
    restricted: dict[str, Any] | None = None,
    job_namespace: str | None = None,
) -> dict[str, Any]:
    """根据计划点构造 K8s Job 清单；name 与 slot-uid 都是稳定幂等键。

    ``restricted`` 给出受限巡检选项时：
    * Job 以指定 ServiceAccount 运行（``spec.template.spec.serviceAccountName``）；
    * 巡检脚本不再使用 ``-A`` 全集群扫描，而是**逐命名空间**只执行获准的
      pods/events list 命令；
    * 授权快照（每项 allowed/unverified）写入注解，便于事后核对。

    ``job_namespace`` 可覆盖 Job 落库命名空间（受限 Job 固定落在 SA 所在命名空间）。
    """
    local_desc = (
        f"{slot['local_date']} {slot['local_clock']} {slot['tz_abbr']} "
        f"(UTC{slot['utc_offset_minutes'] // 60:+d}, fold={slot['fold']})"
    )
    namespace = job_namespace or config.get("namespace", "inspection")
    if restricted:
        granted = restricted.get("granted") or {}
        lines = [
            "set -eu; ",
            "echo '[cron-drill] restricted New York 01:30 inspection start'; "
            f"echo 'scheduled_utc={slot['utc_scheduled']}'; "
            f"echo 'slot_uid={slot['slot_uid']}'; "
            f"echo 'service_account={restricted['service_account']}'; ",
        ]
        any_grant = False
        for ns in restricted.get("target_namespaces", []):
            resources = sorted(granted.get(ns, []))
            if not resources:
                lines.append(
                    f"echo 'skip namespace {ns}: no verified list grant'; "
                )
                continue
            any_grant = True
            joined = ",".join(resources)
            lines.append(
                f"echo '== namespace {ns} (granted: {joined}) =='; "
            )
            if "events" in resources:
                lines.append(
                    f"kubectl get events -n {ns} "
                    "--sort-by=.lastTimestamp | tail -n 50; "
                )
            if "pods" in resources:
                lines.append(f"kubectl get pods -n {ns} -o wide; ")
        if not any_grant:
            lines.append("echo 'no namespace grants: nothing to inspect'; ")
        lines.append("echo '[cron-drill] restricted inspection done'")
        inspect_script = "".join(lines)
    else:
        inspect_script = (
            "set -e; "
            "echo '[cron-drill] New York 01:30 inspection start'; "
            "echo 'scheduled_utc=" + slot["utc_scheduled"] + "'; "
            "echo 'slot_uid=" + slot["slot_uid"] + "'; "
            "kubectl get nodes -o wide; "
            "kubectl get pods -A; "
            "kubectl get events -A --sort-by=.lastTimestamp | tail -n 50; "
            "echo '[cron-drill] inspection done'"
        )
    labels = {
        "app.kubernetes.io/name": "cron-inspection",
        "app.kubernetes.io/managed-by": "cron-drill-controller",
        "drill/schedule": "new-york-daily-0130",
        "drill/timezone": config.get("timezone", "America/New_York"),
        "drill/local-time": config.get("local_time", "01:30"),
        "drill/slot-uid": slot["slot_uid"],
        "drill/utc-scheduled": slot["utc_scheduled"],
        "drill/fold": str(slot["fold"]),
    }
    annotations = {
        "drill/local-occurrence": local_desc,
        "drill/round": "catch-up-reconcile",
    }
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "containers": [
            {
                "name": "inspector",
                "image": "bitnami/kubectl:1.31",
                "command": ["/bin/sh", "-c", inspect_script],
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}},
            }
        ],
    }
    if restricted:
        labels["drill/inspection-mode"] = "restricted"
        labels["drill/service-account"] = restricted["service_account"]
        labels["drill/target-namespaces"] = ",".join(restricted.get("target_namespaces", []))
        annotations["drill/authz-subject"] = (
            f"system:serviceaccount:{namespace}:{restricted['service_account']}"
        )
        annotations["drill/authz-snapshot"] = json.dumps(
            restricted.get("granted") or {}, ensure_ascii=False, sort_keys=True
        )
        pod_spec["serviceAccountName"] = restricted["service_account"]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": slot["job_name"],
            "namespace": namespace,
            "labels": labels,
            "annotations": annotations,
        },
        "spec": {
            # 对应原始 CronJob：纽约当地每天 01:30（时区由 timeZone 声明）
            "schedule": "30 1 * * *",
            "timeZone": config.get("timezone", "America/New_York"),
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": 86400,
            "template": {
                "metadata": {"labels": {"app.kubernetes.io/name": "cron-inspection"}},
                "spec": pod_spec,
            },
        },
    }


class DrillK8sClient:
    """带故障注入钩子的同步 HTTP 客户端。"""

    def __init__(self, base_url: str | None = None, store: ControllerStore | None = None):
        self.base_url = (base_url or settings.K8S_API_BASE_URL).rstrip("/")
        self.store = store
        self._http = httpx.Client(base_url=self.base_url, timeout=settings.HTTP_TIMEOUT_SECONDS)

    def close(self) -> None:
        self._http.close()

    def health(self) -> dict[str, Any]:
        resp = self._http.get("/health")
        resp.raise_for_status()
        return resp.json()

    def sim_reset(self) -> dict[str, Any]:
        """清空模拟 API 的 Job 与请求日志（每次演练初始化时调用）。"""
        resp = self._http.post("/sim/reset")
        resp.raise_for_status()
        return resp.json()

    SAR_PATH = "/apis/authorization.k8s.io/v1/subjectaccessreviews"

    def subject_access_review(
        self, *, service_account_namespace: str, service_account_name: str,
        resource: str, verb: str, namespace: str | None,
    ) -> dict[str, Any]:
        """通过真实 HTTP 发起一次 SubjectAccessReview，返回 status 字典。

        namespace=None 表示集群级（非命名空间范围）核查。传输失败抛
        K8sClientError，由调用方记入台账并计为一次已发出的核查。
        """
        payload = {
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SubjectAccessReview",
            "spec": {
                "user": (
                    f"system:serviceaccount:{service_account_namespace}:"
                    f"{service_account_name}"
                ),
                "resourceAttributes": {
                    "namespace": namespace,
                    "verb": verb,
                    "resource": resource,
                },
            },
        }
        try:
            resp = self._http.post(self.SAR_PATH, json=payload)
        except httpx.HTTPError as exc:
            raise K8sClientError(f"SubjectAccessReview 请求失败: {exc!r}") from exc
        if resp.status_code >= 400:
            raise K8sClientError(
                f"SubjectAccessReview 被拒绝受理 {resp.status_code}: {resp.text[:300]}",
                http_status=resp.status_code,
            )
        body = resp.json()
        return body.get("status", {}) or {}

    def _jobs_path(self, namespace: str) -> str:
        return f"/apis/batch/v1/namespaces/{namespace}/jobs"

    def find_slot_job(self, slot: dict[str, Any], namespace: str) -> dict[str, Any] | None:
        """按幂等标签查询计划点对应的 Job；不存在返回 None。"""
        selector = f"drill/slot-uid={slot['slot_uid']}"
        resp = self._http.get(
            self._jobs_path(namespace), params={"labelSelector": selector}
        )
        if resp.status_code >= 500:
            raise K8sClientError(
                f"API Server {resp.status_code}: {resp.text[:200]}",
                http_status=resp.status_code,
            )
        if resp.status_code >= 400:
            raise K8sClientError(
                f"查询 Job 失败 {resp.status_code}: {resp.text[:200]}",
                http_status=resp.status_code,
            )
        data = resp.json()
        items = data.get("items", []) or []
        if not items:
            return None
        # 理论上 slot-uid 唯一；若出现多条取第一条并在详情中可见
        return items[0]

    def create_job(self, slot: dict[str, Any], namespace: str,
                   manifest: dict[str, Any] | None = None) -> dict[str, Any]:
        manifest = manifest or build_job_manifest(slot, {"namespace": namespace})

        # 故障 1：请求发出前断开（未落库）
        if self.store is not None and self.store.consume_fault_if_armed(
            "disconnect_before_write"
        ):
            raise SimulatedDisconnect(
                "模拟故障：创建请求在写入 API Server 之前连接断开（请求未发出）"
            )

        path = self._jobs_path(namespace)
        try:
            resp = self._http.post(path, json=manifest)
        except httpx.HTTPError as exc:
            raise K8sClientError(f"连接 API Server 失败: {exc!r}") from exc

        if resp.status_code == 409:
            try:
                body = resp.json()
                msg = body.get("message", resp.text[:200])
            except Exception:  # noqa: BLE001
                msg = resp.text[:200]
            raise AlreadyExists(slot["job_name"]) from None

        if resp.status_code >= 400:
            raise K8sClientError(
                f"创建 Job 失败 {resp.status_code}: {resp.text[:300]}",
                http_status=resp.status_code,
            )

        try:
            job = resp.json()
        except json.JSONDecodeError as exc:
            raise K8sClientError(f"API 响应不是合法 JSON: {resp.text[:200]}") from exc

        # 故障 2：服务端已提交（201），但回执在返回途中丢失
        if self.store is not None and self.store.consume_fault_if_armed(
            "drop_response_after_commit"
        ):
            raise ReceiptLostAfterCommit(
                "模拟故障：Job 已在 API Server 建成并落库，但成功回执丢失"
            )

        return job
