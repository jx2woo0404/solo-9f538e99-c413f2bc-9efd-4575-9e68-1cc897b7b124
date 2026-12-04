"""模拟 Kubernetes API Server 的 SQLite 存储（Job 对象 + 请求日志）。

与控制器数据库是**两个独立的 SQLite 文件**，对应两个容器/进程：
控制器重启不会清空这里已经“建成”的 Job —— 这正是丢回执场景下
控制器重启后能通过查询对账、避免重复创建的基础。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_real_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobAlreadyExists(Exception):
    def __init__(self, name: str, slot_uid: str):
        super().__init__(f"Job {name} already exists (slot={slot_uid})")
        self.name = name
        self.slot_uid = slot_uid


class K8sStore:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self.init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS k8s_jobs (
                    name TEXT PRIMARY KEY,
                    namespace TEXT NOT NULL,
                    slot_uid TEXT NOT NULL UNIQUE,
                    manifest TEXT NOT NULL,
                    created_real TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS k8s_request_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    real_time TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    status INTEGER,
                    detail TEXT
                );

                CREATE TABLE IF NOT EXISTS rbac_policies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject_namespace TEXT NOT NULL,
                    subject_name TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    namespace TEXT,
                    resource TEXT NOT NULL,
                    verb TEXT NOT NULL,
                    allowed INTEGER NOT NULL,
                    updated_real TEXT NOT NULL,
                    UNIQUE(subject_namespace, subject_name, scope, namespace, resource, verb)
                );
                """
            )

    # ------------------------------------------------------------ RBAC 策略
    def upsert_rbac_policy(
        self, *, subject_namespace: str, subject_name: str, scope: str,
        namespace: str | None, resource: str, verb: str, allowed: bool,
    ) -> dict[str, Any]:
        """登记/覆盖一条模拟 RBAC 授权策略。

        scope=cluster 时 namespace 必须为 None（集群级授权，覆盖所有命名空间）；
        scope=namespace 时 namespace 必填（仅对该命名空间生效）。
        """
        if scope not in ("cluster", "namespace"):
            raise ValueError("scope 必须是 cluster 或 namespace")
        if scope == "cluster" and namespace:
            raise ValueError("集群级策略的 namespace 必须为空")
        if scope == "namespace" and not namespace:
            raise ValueError("命名空间级策略必须提供 namespace")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO rbac_policies(
                    subject_namespace, subject_name, scope, namespace, resource, verb,
                    allowed, updated_real
                ) VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(subject_namespace, subject_name, scope, namespace, resource, verb)
                DO UPDATE SET allowed=excluded.allowed, updated_real=excluded.updated_real
                """,
                (subject_namespace, subject_name, scope, namespace, resource, verb,
                 1 if allowed else 0, now_real_iso()),
            )
        return self._rbac_row(
            subject_namespace, subject_name, scope, namespace, resource, verb
        )  # type: ignore[return-value]

    def list_rbac_policies(
        self, subject_namespace: str | None = None, subject_name: str | None = None
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM rbac_policies "
            "WHERE (? IS NULL OR subject_namespace=?) AND (? IS NULL OR subject_name=?) "
            "ORDER BY subject_namespace, subject_name, scope, namespace, resource, verb"
        )
        with self._lock:
            rows = self._conn.execute(
                sql, (subject_namespace, subject_namespace, subject_name, subject_name)
            ).fetchall()
        return [dict(r) for r in rows]

    def reset_rbac(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM rbac_policies")

    def evaluate_access(
        self, *, subject_namespace: str, subject_name: str,
        resource: str, verb: str, namespace: str | None,
    ) -> dict[str, Any]:
        """模拟 Kubernetes 授权判定：命中策略按策略 allowed 返回，否则默认拒绝。

        namespace 为空表示集群级（非命名空间范围）核查；命名空间级核查同时
        参考集群级策略与该命名空间策略，集群级允许覆盖命名空间级配置。
        """
        with self._lock:
            if namespace:
                row = self._conn.execute(
                    """
                    SELECT * FROM rbac_policies
                    WHERE subject_namespace=? AND subject_name=? AND resource=? AND verb=?
                      AND ((scope='cluster' AND namespace IS NULL)
                           OR (scope='namespace' AND namespace=?))
                    ORDER BY scope DESC
                    """,
                    (subject_namespace, subject_name, resource, verb, namespace),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM rbac_policies
                    WHERE subject_namespace=? AND subject_name=? AND resource=? AND verb=?
                      AND scope='cluster' AND namespace IS NULL
                    """,
                    (subject_namespace, subject_name, resource, verb),
                ).fetchone()
        if row is None:
            return {
                "allowed": False,
                "reason": "NoPolicyMatched",
                "evaluated_policy": None,
            }
        policy = dict(row)
        return {
            "allowed": bool(policy["allowed"]),
            "reason": "PolicyMatched" if policy["allowed"] else "PolicyDenied",
            "evaluated_policy": policy,
        }

    def _rbac_row(
        self, subject_namespace: str, subject_name: str, scope: str,
        namespace: str | None, resource: str, verb: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rbac_policies WHERE subject_namespace=? AND subject_name=? "
                "AND scope=? AND namespace IS ? AND resource=? AND verb=?",
                (subject_namespace, subject_name, scope, namespace, resource, verb),
            ).fetchone()
        return dict(row) if row else None


    # ---------------------------------------------------------------- jobs
    def insert_job(self, manifest: dict[str, Any]) -> dict[str, Any]:
        meta = manifest.get("metadata", {}) or {}
        name = meta.get("name")
        namespace = meta.get("namespace", "default")
        labels = meta.get("labels", {}) or {}
        slot_uid = labels.get("drill/slot-uid")
        if not name:
            raise ValueError("metadata.name is required")
        if not slot_uid:
            raise ValueError("metadata.labels['drill/slot-uid'] is required for drill jobs")
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO k8s_jobs(name, namespace, slot_uid, manifest, created_real) "
                    "VALUES (?,?,?,?,?)",
                    (name, namespace, slot_uid, json.dumps(manifest, ensure_ascii=False),
                     now_real_iso()),
                )
            except sqlite3.IntegrityError as exc:
                row = self._conn.execute(
                    "SELECT name, slot_uid FROM k8s_jobs WHERE name=? OR slot_uid=?",
                    (name, slot_uid),
                ).fetchone()
                if row:
                    raise JobAlreadyExists(row["name"], row["slot_uid"]) from exc
                raise JobAlreadyExists(name, slot_uid) from exc
        return self.get_job(name)  # type: ignore[return-value]

    def get_job(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM k8s_jobs WHERE name=?", (name,)).fetchone()
        return self._row_to_job(row) if row else None

    def find_by_slot(self, slot_uid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM k8s_jobs WHERE slot_uid=?", (slot_uid,)
            ).fetchone()
        return self._row_to_job(row) if row else None

    def list_jobs(self, namespace: str | None = None,
                  label_selector: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM k8s_jobs WHERE 1=1"
        params: list[Any] = []
        if namespace:
            sql += " AND namespace=?"
            params.append(namespace)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY name", params).fetchall()
        jobs = [self._row_to_job(r) for r in rows]
        if label_selector:
            jobs = [j for j in jobs if self._match_selector(j, label_selector)]
        return jobs

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) AS c FROM k8s_jobs").fetchone()["c"])

    def reset(self) -> None:
        """清空 Job 与请求日志；RBAC 策略保留（授权配置独立于演练场景）。"""
        with self._lock:
            self._conn.execute("DELETE FROM k8s_jobs")
            self._conn.execute("DELETE FROM k8s_request_log")

    # ------------------------------------------------------------- request log
    def log_request(self, method: str, path: str, status: int | None,
                    detail: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO k8s_request_log(real_time, method, path, status, detail) "
                "VALUES (?,?,?,?,?)",
                (now_real_iso(), method, path, status, detail),
            )

    def list_requests(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM k8s_request_log ORDER BY id ASC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        manifest = json.loads(row["manifest"])
        created = row["created_real"]
        manifest.setdefault("metadata", {})["creationTimestamp"] = created
        # 演练中的巡检 Job 创建后即视为成功
        manifest["status"] = {
            "phase": "Succeeded",
            "active": 0,
            "succeeded": 1,
            "failed": 0,
            "completionTime": created,
        }
        return manifest

    @staticmethod
    def _match_selector(job: dict[str, Any], selector: str) -> bool:
        """支持简单的 ``key=value``（可逗号分隔多个，按 AND）标签选择器。"""
        labels = (job.get("metadata", {}) or {}).get("labels", {}) or {}
        for clause in selector.split(","):
            clause = clause.strip()
            if not clause:
                continue
            if "=" not in clause:
                # 仅处理等值；存在性选择器可按需扩展
                if clause not in labels:
                    return False
                continue
            key, value = clause.split("=", 1)
            if labels.get(key.strip()) != value.strip():
                return False
        return True
