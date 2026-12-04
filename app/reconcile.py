"""控制器调和循环：以“轮（round）”为单位推进补跑。

每一轮：

1. 先做**本地过期清扫**：已到点但未建成、且当前虚拟时钟已超过补跑截止时刻的
   计划点，直接标记 ``skipped_expired``（不消耗 API 额度）。
2. 按 UTC 顺序取出到点且可重试的计划点（scheduled / failed / uncertain /
   held_authorization）。
3. 每个计划点先 ``查询``（按 slot-uid 标签）再决定是否 ``创建``；
   每一次 Job API 调用（查询或创建）都计入本轮 ``quota``，额度用尽立即停止，
   剩余计划点/未完成动作留到下一轮（下一轮可重新设置额度）。
4. 故障语义：
   - 创建前断开        -> 计划点 ``failed``，下轮重新查询后创建；
   - 建成后丢回执      -> 计划点 ``uncertain``，下轮先查询对账，发现已存在即
                          标记 ``created``，不再创建（每时刻最多一个 Job）；
   - 409 AlreadyExists -> 同样对账为 created。
5. **受限巡检（可选）**：轮次携带 ``inspection`` 时，先以独立的
   ``auth_check_quota`` 发起 SubjectAccessReview 核查（见 :mod:`app.authz`），
   核查不占用 Job 额度；至少一项获准才创建使用该 ServiceAccount 的受限 Job，
   且只逐命名空间巡检获准资源；没有获准项时本轮可重试计划点暂缓建单，
   标记 ``held_authorization`` 并记录原因。
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from .authz import AuthzEngine
from .controller_db import ControllerStore
from .k8s_client import (
    AlreadyExists,
    K8sClientError,
    ReceiptLostAfterCommit,
    SimulatedDisconnect,
    build_job_manifest,
)
from .timeplan import parse_iso_utc, to_iso_utc

TERMINAL_STATUSES = {"created", "skipped_expired"}
RETRYABLE_STATUSES = {"scheduled", "failed", "uncertain", "held_authorization"}


class K8sClientProtocol(Protocol):
    def find_slot_job(self, slot: dict[str, Any], namespace: str) -> dict[str, Any] | None: ...

    def create_job(self, slot: dict[str, Any], namespace: str,
                   manifest: dict[str, Any] | None = ...) -> dict[str, Any]: ...

    def subject_access_review(
        self, *, service_account_namespace: str, service_account_name: str,
        resource: str, verb: str, namespace: str | None,
    ) -> dict[str, Any]: ...


def _config_deadline(config: dict[str, Any]) -> Any:
    return parse_iso_utc(config["catchup_deadline_utc"])


def run_round(
    store: ControllerStore,
    client: K8sClientProtocol,
    quota: int,
    now: Any,
    note: str | None = None,
    inspection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行一轮调和，返回轮次详情（含调用台账与各计划点结果）。

    ``inspection`` 为受限巡检选项（service_account / target_namespaces /
    auth_check_quota）；为 None 时保持原有“全权限补跑”行为不变。
    """
    if quota < 1:
        raise ValueError("quota 必须 >= 1")
    now_dt = parse_iso_utc(now) if not hasattr(now, "tzinfo") else now
    now_iso = to_iso_utc(now_dt)
    config = store.get_config()
    if config is None:
        raise RuntimeError("演练尚未初始化：请先 POST /api/drill/config")
    default_namespace = config.get("namespace", "inspection")
    deadline = _config_deadline(config)

    auth_quota = inspection["auth_check_quota"] if inspection else None
    round_id = store.create_round(
        quota=quota, virtual_start=now_iso, note=note,
        auth_check_quota=auth_quota,
    )
    used = 0
    seq_holder = [0]
    outcomes: list[dict[str, Any]] = []
    counts = {"created": 0, "reconciled": 0, "skipped_expired": 0,
              "failed": 0, "uncertain": 0, "waiting_quota": 0,
              "held_authorization": 0}
    round_status = "completed"
    authz_snapshot: dict[str, Any] | None = None

    def next_seq() -> int:
        seq_holder[0] += 1
        return seq_holder[0]

    # ------------------------------------------------- 1) 过期清扫（本地决策）
    for slot in store.list_slots():
        if slot["status"] in TERMINAL_STATUSES:
            continue
        sched = parse_iso_utc(slot["utc_scheduled"])
        if sched <= now_dt and now_dt > deadline:
            store.update_slot(
                slot["slot_uid"],
                status="skipped_expired",
                last_result="expired",
                last_error=f"当前虚拟时间 {now_iso} 已超过补跑截止 {to_iso_utc(deadline)}",
            )
            counts["skipped_expired"] += 1
            outcomes.append({
                "slot_uid": slot["slot_uid"],
                "job_name": slot["job_name"],
                "utc_scheduled": slot["utc_scheduled"],
                "action": "expire_without_api_call",
                "status": "skipped_expired",
                "calls_in_slot": 0,
            })

    # ------------------------------------------------- 2) 候选计划点
    candidates = [
        s for s in store.list_slots()
        if parse_iso_utc(s["utc_scheduled"]) <= now_dt
        and s["status"] in RETRYABLE_STATUSES
    ]
    candidates.sort(key=lambda s: s["utc_scheduled"])

    # ------------------------------------------------- 3) 受限巡检授权核查
    # 只在确实存在可处理计划点时才发起 SAR（没有候选时不产生授权请求）。
    # 授权调用与 Job 调用共享全轮 seq 空间：授权阶段先占用前若干序号，
    # 之后的查询/创建继续递增（used 只统计 Job API 调用，不含 SAR）。
    restricted_manifest_args: dict[str, Any] | None = None
    job_namespace = default_namespace
    if inspection and candidates:
        engine = AuthzEngine(
            store=store, client=client, round_id=round_id,
            service_account_namespace=default_namespace,
            service_account_name=inspection["service_account"],
            target_namespaces=inspection["target_namespaces"],
            quota=inspection["auth_check_quota"],
            now_iso=now_iso,
            seq_holder=seq_holder,
        )
        authz_snapshot = engine.run()
        if authz_snapshot["any_grant"]:
            restricted_manifest_args = {
                "service_account": inspection["service_account"],
                "target_namespaces": inspection["target_namespaces"],
                "granted": authz_snapshot["granted"],
            }
        else:
            # 没有任何获准项：本轮全部候选暂缓建单（不再消耗 Job 额度）
            reason = (
                "授权核查无任何 allowed 项（"
                f"allowed={authz_snapshot['verdict_counts']['allowed']} "
                f"denied={authz_snapshot['verdict_counts']['denied']} "
                f"unverified={authz_snapshot['verdict_counts']['unverified']}），"
                f"实发 SAR {authz_snapshot['auth_checks_used']}/"
                f"{authz_snapshot['auth_check_quota']}；暂缓建单，"
                "可调整 RBAC 或追加授权额度后重跑本轮次"
            )
            for slot in candidates:
                store.update_slot(
                    slot["slot_uid"], status="held_authorization",
                    last_result="held_no_authorization", last_error=reason,
                )
                counts["held_authorization"] += 1
                outcomes.append({
                    "slot_uid": slot["slot_uid"],
                    "job_name": slot["job_name"],
                    "utc_scheduled": slot["utc_scheduled"],
                    "action": "held_without_authorization",
                    "status": "held_authorization",
                    "calls_in_slot": 0,
                    "reason": reason,
                })
            round_status = "held_authorization"
            candidates = []

    # ------------------------------------------------- 4) 逐点查询/创建
    for slot in candidates:
        if used >= quota:
            round_status = "quota_exhausted"
            counts["waiting_quota"] += 1
            outcomes.append({
                "slot_uid": slot["slot_uid"],
                "job_name": slot["job_name"],
                "utc_scheduled": slot["utc_scheduled"],
                "action": "not_started_due_to_quota",
                "status": slot["status"],
                "calls_in_slot": 0,
            })
            continue

        outcome = _process_slot(
            store=store, client=client, slot=slot,
            job_namespace=job_namespace,
            restricted=restricted_manifest_args,
            round_id=round_id, quota=quota,
            used_holder=[used], seq_holder=seq_holder, now_iso=now_iso,
        )
        used = outcome.pop("_calls_used")
        outcomes.append(outcome)
        if outcome.get("outcome") == "waiting_for_quota":
            round_status = "quota_exhausted"
        key = outcome.get("count_key")
        if key:
            counts[key] = counts.get(key, 0) + 1

    summary = (
        f"quota={quota} calls_used={used} "
        f"created={counts['created']} reconciled={counts['reconciled']} "
        f"skipped_expired={counts['skipped_expired']} "
        f"failed={counts['failed']} uncertain={counts['uncertain']} "
        f"waiting_quota={counts['waiting_quota']} "
        f"held_authorization={counts['held_authorization']} status={round_status}"
    )
    if authz_snapshot is not None:
        summary += (
            f" | auth_checks={authz_snapshot['auth_checks_used']}/"
            f"{authz_snapshot['auth_check_quota']} "
            f"granted_ns={authz_snapshot['granted_namespaces']}"
        )
    store.finish_round(
        round_id, status=round_status, calls_used=used, summary=summary,
        virtual_end=now_iso,
        auth_checks_used=(authz_snapshot or {}).get("auth_checks_used", 0),
        authz_snapshot=authz_snapshot,
    )

    return {
        "round": store.get_round(round_id),
        "calls": store.list_calls(round_id),
        "outcomes": outcomes,
        "counts": counts,
        "authorization": authz_snapshot,
        "summary": summary,
    }


def _process_slot(
    *,
    store: ControllerStore,
    client: K8sClientProtocol,
    slot: dict[str, Any],
    job_namespace: str,
    restricted: dict[str, Any] | None,
    round_id: int,
    quota: int,
    used_holder: list[int],
    seq_holder: list[int],
    now_iso: str,
) -> dict[str, Any]:
    """处理单个计划点；通过 ``used_holder[0]`` 回写本轮 Job API 已用调用数。

    ``seq_holder`` 是全轮共享序号（授权 SAR 与 Job 查询/创建统一编号）。
    ``restricted`` 非空时创建受限巡检 Job（指定 ServiceAccount、只巡检获准资源）。
    """
    uid = slot["slot_uid"]
    query_path = f"/apis/batch/v1/namespaces/{job_namespace}/jobs"

    def used() -> int:
        return used_holder[0]

    def bump_used() -> int:
        used_holder[0] += 1
        return used_holder[0]

    def next_seq() -> int:
        seq_holder[0] += 1
        return seq_holder[0]

    # ---------------------------------------------------------- 查询
    if used() >= quota:
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "waiting_for_quota", "status": slot["status"],
            "calls_in_slot": 0, "_calls_used": used(), "count_key": "waiting_quota",
        }

    bump_used()
    call_id = store.add_call(
        round_id=round_id, seq=next_seq(), kind="query", op="list_jobs", slot_uid=uid,
        method="GET", path=query_path, request_body=None, virtual_time=now_iso,
    )
    existing: dict[str, Any] | None = None
    try:
        existing = client.find_slot_job(slot, job_namespace)
        store.finish_call(call_id, result="ok_found" if existing else "ok_empty", http_status=200)
    except K8sClientError as exc:
        store.finish_call(call_id, result=exc.code, http_status=exc.http_status, detail=str(exc))
        store.update_slot(
            uid, status="failed", attempts=slot["attempts"] + 1,
            last_error=str(exc), last_result=exc.code,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "query_failed", "status": "failed",
            "calls_in_slot": 1, "_calls_used": used(), "count_key": "failed",
            "error": str(exc),
        }

    if existing is not None:
        actual_name = (existing.get("metadata", {}) or {}).get("name", slot["job_name"])
        store.update_slot(
            uid, status="created", job_name_actual=actual_name,
            created_round_id=round_id, last_result="reconciled_by_query",
            last_error=None,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "created_reconciled", "status": "created",
            "job_name_actual": actual_name, "calls_in_slot": 1,
            "_calls_used": used(), "count_key": "reconciled",
        }

    # ---------------------------------------------------------- 创建
    if used() >= quota:
        # 查询恰好花掉最后一个额度：创建留到下一轮
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "waiting_for_quota", "status": slot["status"],
            "calls_in_slot": 1, "_calls_used": used(), "count_key": "waiting_quota",
        }

    bump_used()
    manifest = build_job_manifest(
        slot, store.get_config() or {},
        restricted=restricted, job_namespace=job_namespace,
    )
    create_path = f"/apis/batch/v1/namespaces/{job_namespace}/jobs"
    call_id = store.add_call(
        round_id=round_id, seq=next_seq(), kind="create", op="create_job", slot_uid=uid,
        method="POST", path=create_path,
        request_body=json.dumps(manifest, ensure_ascii=False), virtual_time=now_iso,
    )
    try:
        job = client.create_job(slot, job_namespace, manifest)
        name = (job.get("metadata", {}) or {}).get("name", slot["job_name"])
        store.finish_call(call_id, result="ok", http_status=201)
        store.update_slot(
            uid, status="created", job_name_actual=name, created_round_id=round_id,
            attempts=slot["attempts"] + 1, last_result="created", last_error=None,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "created", "status": "created", "job_name_actual": name,
            "calls_in_slot": 2, "_calls_used": used(), "count_key": "created",
        }
    except SimulatedDisconnect as exc:
        store.finish_call(
            call_id, result=exc.code, http_status=None, detail=str(exc), request_sent=False,
        )
        store.update_slot(
            uid, status="failed", attempts=slot["attempts"] + 1,
            last_error=str(exc), last_result=exc.code,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "disconnect_before_persist", "status": "failed",
            "calls_in_slot": 2, "_calls_used": used(), "count_key": "failed",
            "error": str(exc),
        }
    except ReceiptLostAfterCommit as exc:
        store.finish_call(
            call_id, result=exc.code, http_status=exc.http_status or 201, detail=str(exc),
        )
        store.update_slot(
            uid, status="uncertain", attempts=slot["attempts"] + 1,
            last_error=str(exc), last_result=exc.code,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "receipt_lost_uncertain", "status": "uncertain",
            "calls_in_slot": 2, "_calls_used": used(), "count_key": "uncertain",
            "error": str(exc),
        }
    except AlreadyExists as exc:
        store.finish_call(call_id, result="already_exists", http_status=409, detail=str(exc))
        store.update_slot(
            uid, status="created", job_name_actual=slot["job_name"],
            created_round_id=round_id, attempts=slot["attempts"] + 1,
            last_result="created_via_409", last_error=None,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "created_already_exists", "status": "created",
            "job_name_actual": slot["job_name"],
            "calls_in_slot": 2, "_calls_used": used(), "count_key": "reconciled",
        }
    except K8sClientError as exc:
        store.finish_call(call_id, result=exc.code, http_status=exc.http_status, detail=str(exc))
        store.update_slot(
            uid, status="failed", attempts=slot["attempts"] + 1,
            last_error=str(exc), last_result=exc.code,
        )
        return {
            "slot_uid": uid, "job_name": slot["job_name"],
            "utc_scheduled": slot["utc_scheduled"],
            "outcome": "create_failed", "status": "failed",
            "calls_in_slot": 2, "_calls_used": used(), "count_key": "failed",
            "error": str(exc),
        }
