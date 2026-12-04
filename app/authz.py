"""受限巡检的授权核查引擎（SubjectAccessReview 编排）。

控制器在创建受限补跑 Job 之前，先核查目标 ServiceAccount 对
``pods`` / ``events`` 的 ``list`` 授权：

1. **先集群级**：对每个资源发起一次非命名空间范围的 SAR；
   集群级允许即覆盖所有目标命名空间（该资源不再逐命名空间核查）；
2. **集群级拒绝后降级**：仍对每个目标命名空间单独发起命名空间级 SAR；
3. **额度独立计数**：每一个**实际发出**的 SAR 消耗 1 个 ``auth_check_quota``，
   与 Job 查询/创建额度互不占用；额度不足而未发出的核查项记为
   ``unverified``（未核实），不计入实发次数；
4. 传输失败的 SAR 仍属“已发出”，正常扣费，结论记为 ``unverified``。

结论三态：``allowed``（允许）/ ``denied``（拒绝）/ ``unverified``（未核实）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from .controller_db import ControllerStore
from .k8s_client import K8sClientError

RESOURCES = ("pods", "events")
VERB = "list"
SAR_PATH = "/apis/authorization.k8s.io/v1/subjectaccessreviews"


class AuthzClientProtocol(Protocol):
    def subject_access_review(
        self, *, service_account_namespace: str, service_account_name: str,
        resource: str, verb: str, namespace: str | None,
    ) -> dict[str, Any]: ...


@dataclass
class AuthzEngine:
    """单轮授权核查：持有独立额度并把每次实发 SAR 写入轮次台账。"""

    store: ControllerStore
    client: AuthzClientProtocol
    round_id: int
    service_account_namespace: str
    service_account_name: str
    target_namespaces: list[str]
    quota: int
    now_iso: str
    used: int = 0
    seq_holder: list[int] = field(default_factory=lambda: [0])

    def _next_seq(self) -> int:
        self.seq_holder[0] += 1
        return self.seq_holder[0]
    def _fire_sar(self, *, resource: str, namespace: str | None,
                  scope: str) -> dict[str, Any]:
        """发起一次 SAR 并落台账；额度不足时不发请求、返回 unverified。"""
        scope_label = "cluster" if namespace is None else f"ns:{namespace}"
        if self.used >= self.quota:
            return {
                "scope": scope,
                "namespace": namespace,
                "resource": resource,
                "verb": VERB,
                "verdict": "unverified",
                "allowed": None,
                "request_sent": False,
                "http_status": None,
                "reason": "AuthCheckQuotaExhausted",
                "detail": f"授权核查额度 {self.quota} 已用尽，本次核查未发出",
            }

        body = {
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SubjectAccessReview",
            "spec": {
                "user": (
                    f"system:serviceaccount:{self.service_account_namespace}:"
                    f"{self.service_account_name}"
                ),
                "resourceAttributes": {
                    "namespace": namespace,
                    "verb": VERB,
                    "resource": resource,
                },
            },
        }
        seq = self._next_seq()
        call_id = self.store.add_call(
            round_id=self.round_id, seq=seq, kind="authz", op="subject_access_review",
            slot_uid=None, method="POST", path=SAR_PATH,
            request_body=json.dumps(body, ensure_ascii=False),
            virtual_time=self.now_iso,
        )
        self.used += 1
        try:
            status = self.client.subject_access_review(
                service_account_namespace=self.service_account_namespace,
                service_account_name=self.service_account_name,
                resource=resource, verb=VERB, namespace=namespace,
            )
        except K8sClientError as exc:
            self.store.finish_call(
                call_id, result="authz_unverified", http_status=exc.http_status,
                detail=str(exc),
            )
            return {
                "scope": scope, "namespace": namespace, "resource": resource,
                "verb": VERB, "verdict": "unverified", "allowed": None,
                "request_sent": True, "http_status": exc.http_status,
                "reason": "TransportError", "detail": str(exc),
            }
        allowed = bool(status.get("allowed"))
        reason = status.get("reason") or ("Allowed" if allowed else "Denied")
        self.store.finish_call(
            call_id,
            result="authz_allowed" if allowed else "authz_denied",
            http_status=201,
            detail=reason,
        )
        return {
            "scope": scope, "namespace": namespace, "resource": resource,
            "verb": VERB,
            "verdict": "allowed" if allowed else "denied",
            "allowed": allowed,
            "request_sent": True,
            "http_status": 201,
            "reason": reason,
            "detail": None,
        }

    def run(self) -> dict[str, Any]:
        """执行完整核查序列，返回可持久化的授权快照。"""
        requests_log: list[dict[str, Any]] = []
        cluster: dict[str, dict[str, Any]] = {}
        # 逐项（资源 × 命名空间）的最终结论
        items: list[dict[str, Any]] = []
        # 每个目标命名空间最终获准的资源列表
        granted: dict[str, list[str]] = {ns: [] for ns in self.target_namespaces}

        for resource in RESOURCES:
            # 1) 集群级核查（先于任何命名空间级）
            cluster_result = self._fire_sar(resource=resource, namespace=None,
                                            scope="cluster")
            cluster[resource] = cluster_result
            requests_log.append(cluster_result)

            if cluster_result["verdict"] == "allowed":
                # 集群级允许覆盖所选命名空间：不再逐命名空间发 SAR
                for ns in self.target_namespaces:
                    items.append({
                        "namespace": ns, "resource": resource, "verb": VERB,
                        "verdict": "allowed", "allowed": True,
                        "source": "cluster_allow",
                        "request_sent": False,
                        "detail": "集群级 list 授权允许，覆盖该命名空间",
                    })
                    granted[ns].append(resource)
                continue

            # 2) 集群级拒绝/未核实 -> 仍逐命名空间单独核查
            for ns in self.target_namespaces:
                ns_result = self._fire_sar(resource=resource, namespace=ns,
                                           scope="namespace")
                requests_log.append(ns_result)
                items.append({
                    "namespace": ns,
                    "resource": resource,
                    "verb": VERB,
                    "verdict": ns_result["verdict"],
                    "allowed": ns_result["allowed"],
                    "source": "namespace_sar",
                    "request_sent": ns_result["request_sent"],
                    "http_status": ns_result.get("http_status"),
                    "reason": ns_result.get("reason"),
                    "detail": ns_result.get("detail"),
                })
                if ns_result["verdict"] == "allowed":
                    granted[ns].append(resource)

        granted = {ns: sorted(res) for ns, res in granted.items()}
        granted_namespaces = sorted(ns for ns, res in granted.items() if res)
        any_grant = bool(granted_namespaces)
        verdict_counts = {"allowed": 0, "denied": 0, "unverified": 0}
        for item in items:
            verdict_counts[item["verdict"]] += 1

        return {
            "service_account_namespace": self.service_account_namespace,
            "service_account_name": self.service_account_name,
            "subject": (
                f"system:serviceaccount:{self.service_account_namespace}:"
                f"{self.service_account_name}"
            ),
            "target_namespaces": list(self.target_namespaces),
            "resources": list(RESOURCES),
            "verb": VERB,
            "auth_check_quota": self.quota,
            "auth_checks_used": self.used,
            "quota_exhausted": self.used >= self.quota,
            "cluster_checks": cluster,
            "items": items,
            "verdict_counts": verdict_counts,
            "granted": granted,
            "granted_namespaces": granted_namespaces,
            "any_grant": any_grant,
            "requests": requests_log,
        }
