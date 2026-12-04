"""受限巡检授权核查测试（SubjectAccessReview 编排 + 受限建单/暂缓建单）。

用内存 FakeK8sAPI 同时模拟 Job API 与授权判定；控制器侧用真实
ControllerStore（临时 SQLite），覆盖：

* 集群级允许覆盖全部目标命名空间，且不再发命名空间级 SAR；
* 集群级拒绝后逐命名空间降级核查（局部授权）；
* 授权核查额度=1 时只实发首个集群级 SAR，其余项 unverified；
* 无获准项 -> held_authorization 暂缓建单、0 个 Job；
* 获准后创建的 Job 使用指定 ServiceAccount，且只逐命名空间巡检获准资源；
* SAR 实发次数独立计数，不占用 Job 查询/创建额度。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.authz import RESOURCES
from app.controller_db import ControllerStore
from app.k8s_client import build_job_manifest
from app.reconcile import run_round
from app.timeplan import build_plan

CANONICAL_CFG = {
    "timezone": "America/New_York",
    "local_time": "01:30",
    "dates": ["2026-11-01"],
    "namespace": "inspection",
    "initial_clock_utc": "2026-11-01T04:00:00+00:00",
    "outage_start_utc": "2026-11-01T05:00:00+00:00",
    "outage_end_utc": "2026-11-01T07:30:00+00:00",
    "catchup_deadline_utc": "2026-11-01T12:00:00+00:00",
}
RECOVERY_NOW = "2026-11-01T07:30:00+00:00"
SA_NS = "inspection"
SA_NAME = "inspector-sa"
TARGETS = ["team-a", "team-b"]


class FakeK8sAPI:
    """同时模拟 Job API 与 SAR 授权判定的内存 API。"""

    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.slot_index: dict[str, str] = {}
        # (resource, namespace|None) -> allowed
        self.policies: dict[tuple[str, str | None], bool] = {}
        self.sar_log: list[dict] = []

    def allow(self, resource: str, namespace: str | None) -> None:
        self.policies[(resource, namespace)] = True

    def deny(self, resource: str, namespace: str | None) -> None:
        self.policies[(resource, namespace)] = False

    def subject_access_review(self, *, service_account_namespace: str,
                              service_account_name: str, resource: str,
                              verb: str, namespace: str | None) -> dict:
        assert service_account_namespace == SA_NS
        assert service_account_name == SA_NAME
        assert verb == "list"
        self.sar_log.append({"resource": resource, "namespace": namespace})
        if (resource, namespace) not in self.policies:
            return {"allowed": False, "reason": "NoPolicyMatched"}
        return {
            "allowed": self.policies[(resource, namespace)],
            "reason": "PolicyMatched" if self.policies[(resource, namespace)]
            else "PolicyDenied",
        }

    def find_slot_job(self, slot: dict, namespace: str) -> dict | None:
        name = self.slot_index.get(slot["slot_uid"])
        return self.jobs[name] if name else None

    def create_job(self, slot: dict, namespace: str, manifest: dict | None = None) -> dict:
        manifest = manifest or build_job_manifest(slot, CANONICAL_CFG)
        name = slot["job_name"]
        self.jobs[name] = manifest
        self.slot_index[slot["slot_uid"]] = name
        return manifest


@pytest.fixture()
def store(tmp_path: Path):
    db = ControllerStore(tmp_path / "controller.db")
    cfg = dict(CANONICAL_CFG)
    plan = build_plan(cfg["timezone"], cfg["local_time"], cfg["dates"])
    db.save_config(cfg, cfg["initial_clock_utc"])
    db.set_clock(RECOVERY_NOW)
    db.replace_slots(plan)
    yield db
    db.close()


def _inspection(quota: int) -> dict:
    return {
        "service_account": SA_NAME,
        "target_namespaces": list(TARGETS),
        "auth_check_quota": quota,
    }


def _script(manifest: dict) -> str:
    # command = ["/bin/sh", "-c", <脚本>]
    return manifest["spec"]["template"]["spec"]["containers"][0]["command"][2]


def test_cluster_allow_covers_all_namespaces_with_fewer_sars(store: ControllerStore):
    api = FakeK8sAPI()
    # 仅集群级允许 pods 与 events
    for res in RESOURCES:
        api.allow(res, None)

    r = run_round(store, api, quota=20, now=RECOVERY_NOW, inspection=_inspection(10))
    authz = r["authorization"]
    # 只发 2 次集群级 SAR（每资源一次），无命名空间级请求
    assert authz["auth_checks_used"] == 2
    assert all(req["namespace"] is None for req in authz["requests"])
    assert all(req["verdict"] == "allowed" for req in authz["requests"])
    # 4 个条目均由集群级允许覆盖
    assert len(authz["items"]) == 4
    assert all(i["verdict"] == "allowed" and i["source"] == "cluster_allow"
               for i in authz["items"])
    assert authz["granted"] == {
        "team-a": ["events", "pods"],
        "team-b": ["events", "pods"],
    }
    # Job 正常创建（2 个计划点）
    assert r["round"]["status"] == "completed"
    assert len(api.jobs) == 2
    for manifest in api.jobs.values():
        pod_spec = manifest["spec"]["template"]["spec"]
        assert pod_spec["serviceAccountName"] == SA_NAME
        assert manifest["metadata"]["namespace"] == SA_NS
        script = _script(manifest)
        # 受限脚本不能再全集群扫描
        assert "kubectl get pods -A" not in script
        assert "kubectl get pods -n team-a" in script
        assert "kubectl get pods -n team-b" in script
        assert "kubectl get events -n team-a" in script


def test_cluster_deny_falls_back_to_per_namespace_checks(store: ControllerStore):
    api = FakeK8sAPI()
    # 集群级全部拒绝；仅 team-a 有 pods+events 局部授权，team-b 无策略
    for res in RESOURCES:
        api.deny(res, None)
        api.allow(res, "team-a")

    r = run_round(store, api, quota=20, now=RECOVERY_NOW, inspection=_inspection(10))
    authz = r["authorization"]
    # 2 次集群级 + 2 资源 × 2 命名空间 = 6 次实发 SAR
    assert authz["auth_checks_used"] == 6
    assert len(api.sar_log) == 6
    assert authz["verdict_counts"] == {"allowed": 2, "denied": 2, "unverified": 0}
    assert authz["granted"] == {
        "team-a": ["events", "pods"],
        "team-b": [],
    }
    assert authz["granted_namespaces"] == ["team-a"]
    # 有获准项 -> 建单；脚本只巡检 team-a，team-b 显式 skip
    assert r["round"]["status"] == "completed"
    assert len(api.jobs) == 2
    manifest = next(iter(api.jobs.values()))
    script = _script(manifest)
    assert "kubectl get pods -n team-a" in script
    assert "kubectl get pods -n team-b" not in script
    assert "skip namespace team-b" in script
    # 台账中 SAR 与 Job 调用分开类型，且序号连续
    kinds = [c["kind"] for c in r["calls"]]
    assert kinds.count("authz") == 6
    assert kinds.count("query") == 2 and kinds.count("create") == 2
    seqs = [c["seq"] for c in r["calls"]]
    assert seqs == list(range(1, len(seqs) + 1))


def test_auth_quota_one_only_first_cluster_sar_is_sent(store: ControllerStore):
    api = FakeK8sAPI()
    for res in RESOURCES:
        api.allow(res, "team-a")  # 即使有局部授权，额度1也发不到命名空间级

    r = run_round(store, api, quota=20, now=RECOVERY_NOW, inspection=_inspection(1))
    authz = r["authorization"]
    # 实发恰好 1 次（首个集群级 SAR，资源按 pods -> events 顺序）
    assert authz["auth_checks_used"] == 1
    assert len(api.sar_log) == 1
    assert api.sar_log[0] == {"resource": "pods", "namespace": None}
    # 首个集群级无策略 -> denied（不是 unverified）；其余全部 unverified
    verdicts = {(i["namespace"], i["resource"]): i["verdict"] for i in authz["items"]}
    assert all(v == "unverified" for v in verdicts.values())
    assert authz["verdict_counts"]["unverified"] == 4
    # requests 中只有第 1 项实发，后续均 request_sent=False
    sent = [req for req in authz["requests"] if req["request_sent"]]
    assert len(sent) == 1 and sent[0]["verdict"] == "denied"
    # 无获准项 -> 暂缓建单
    assert r["round"]["status"] == "held_authorization"
    assert len(api.jobs) == 0
    slots = store.list_slots()
    assert all(s["status"] == "held_authorization" for s in slots)
    assert all("无任何 allowed" in (s["last_error"] or "") for s in slots)


def test_no_grant_holds_and_retry_after_rbac_change(store: ControllerStore):
    api = FakeK8sAPI()  # 无任何策略 -> 全部拒绝
    r1 = run_round(store, api, quota=20, now=RECOVERY_NOW, inspection=_inspection(10))
    assert r1["round"]["status"] == "held_authorization"
    assert r1["counts"]["held_authorization"] == 2
    assert len(api.jobs) == 0
    # held_authorization 属于可重试状态：补授权后重跑即可建单
    api.allow("pods", "team-a")
    r2 = run_round(store, api, quota=20, now=RECOVERY_NOW, inspection=_inspection(10))
    authz = r2["authorization"]
    assert authz["granted"] == {"team-a": ["pods"], "team-b": []}
    assert r2["round"]["status"] == "completed"
    assert len(api.jobs) == 2
    # 只巡检 pods（events 未获准）
    script = _script(next(iter(api.jobs.values())))
    assert "kubectl get pods -n team-a" in script
    assert "kubectl get events" not in script


def test_authz_quota_is_independent_of_job_quota(store: ControllerStore):
    api = FakeK8sAPI()
    for res in RESOURCES:
        api.allow(res, None)
    # Job 额度仅 1：SAR 不占用它，第一个计划点查询后即停；SAR 仍发满 2 次
    r = run_round(store, api, quota=1, now=RECOVERY_NOW, inspection=_inspection(10))
    assert r["round"]["status"] == "quota_exhausted"
    assert r["round"]["calls_used"] == 1  # 仅 1 次 Job 查询
    assert r["round"]["auth_checks_used"] == 2  # SAR 独立计数
    job_calls = [c for c in r["calls"] if c["kind"] in ("query", "create")]
    assert len(job_calls) == 1
    assert len(api.jobs) == 0  # 额度耗尽，尚未建单


def test_partial_authorization_job_manifest_lists_only_granted(store: ControllerStore):
    api = FakeK8sAPI()
    # team-a 仅 pods；team-b 仅 events
    api.deny("pods", None)
    api.deny("events", None)
    api.allow("pods", "team-a")
    api.allow("events", "team-b")

    r = run_round(store, api, quota=20, now=RECOVERY_NOW, inspection=_inspection(10))
    authz = r["authorization"]
    assert authz["granted"] == {"team-a": ["pods"], "team-b": ["events"]}
    manifest = next(iter(api.jobs.values()))
    script = _script(manifest)
    assert "kubectl get pods -n team-a" in script
    assert "kubectl get events -n team-b" in script
    assert "kubectl get pods -n team-b" not in script
    assert "kubectl get events -n team-a" not in script
    # 授权快照写入注解
    import json
    snapshot = json.loads(manifest["metadata"]["annotations"]["drill/authz-snapshot"])
    assert snapshot == {"team-a": ["pods"], "team-b": ["events"]}
    assert manifest["spec"]["template"]["spec"]["serviceAccountName"] == SA_NAME


def test_without_inspection_legacy_behavior_unchanged(store: ControllerStore):
    api = FakeK8sAPI()
    r = run_round(store, api, quota=10, now=RECOVERY_NOW)
    assert r["authorization"] is None
    assert r["round"]["auth_check_quota"] is None
    assert r["round"]["auth_checks_used"] == 0
    assert all(c["kind"] in ("query", "create") for c in r["calls"])
    assert len(api.jobs) == 2
    manifest = next(iter(api.jobs.values()))
    assert "serviceAccountName" not in manifest["spec"]["template"]["spec"]
    script = _script(manifest)
    assert "kubectl get pods -A" in script  # 旧全权限脚本保留
