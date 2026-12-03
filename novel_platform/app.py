"""novel_platform.app — 网文写作平台 foundation 服务（纯标准库）。

启动契约（冻结口径）：
  python -m novel_platform
  环境变量：NOVEL_PLATFORM_TOKEN（Bearer 令牌；或数据根 config/local.json）、
           NOVEL_DATA_ROOT（必填）、NOVEL_HOST（默认 127.0.0.1）、
           NOVEL_PORT（默认 8080，0=OS 分配）。
安全：默认仅 loopback；无令牌配置拒绝启动；关认证+非 loopback 组合拒绝启动。
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ZONE_RUNTIME = "runtime-workspaces"
ZONE_CANDIDATE = "candidate-store"
ZONE_REPO = "repos"

ALLOWED_SOURCE_TYPES = {"original", "book_teardown"}

GIT_ID = ["-c", "user.name=novel-platform", "-c", "user.email=platform@localhost",
          "-c", "core.autocrlf=false"]

API_VERSION = "v1"
SKILL_VERSION = "1.0.0"


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:20]}"


class ApiError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details if isinstance(details, dict) else {}


def err_validation(message, details):
    return ApiError(422, "request.validation_failed", message, details)


class Store:
    """平台状态（作品/候选/确认/发布/审计/幂等），持久化到数据根 platform/state.json。"""

    def __init__(self, data_root):
        self.data_root = os.path.abspath(data_root)
        self.lock = threading.RLock()
        self.state = {"works": {}, "candidates": {}, "confirmations": {},
                      "releases": {}, "idempotency": {}}
        self._state_dir = os.path.join(self.data_root, "platform")
        self._state_path = os.path.join(self._state_dir, "state.json")
        for zone in (ZONE_RUNTIME, ZONE_CANDIDATE, ZONE_REPO, "exports", "platform"):
            os.makedirs(os.path.join(self.data_root, zone), exist_ok=True)
        self._load()

    def _load(self):
        if os.path.isfile(self._state_path):
            with open(self._state_path, "r", encoding="utf-8") as f:
                self.state = json.load(f)

    def save(self):
        data = json.dumps(self.state, ensure_ascii=False)
        tmp = self._state_path + ".tmp"
        for attempt in range(20):
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(data)
                os.replace(tmp, self._state_path)
                return
            except PermissionError:
                # Windows 上杀毒/索引器可能短暂占用目标文件，重试后回退直写
                time.sleep(0.05)
        with open(self._state_path, "w", encoding="utf-8") as f:
            f.write(data)

    # ---- 三区路径（仅服务端内部使用，绝不进入任何 API 响应/审计） ----
    def zone(self, kind, work_id):
        return os.path.join(self.data_root, kind, work_id)

    def repo_path(self, work_id):
        return self.zone(ZONE_REPO, work_id)

    def candidate_dir(self, work_id):
        return self.zone(ZONE_CANDIDATE, work_id)

    def runtime_dir(self, work_id):
        return self.zone(ZONE_RUNTIME, work_id)

    # ---- git ----
    def git(self, work_id, *args, check=True):
        p = subprocess.run(["git", "-C", self.repo_path(work_id)] + list(args),
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and p.returncode != 0:
            raise ApiError(500, "git.operation_failed",
                           "权威仓操作失败", {"op": args[0] if args else "", "rc": p.returncode})
        return p.returncode, p.stdout.strip()

    def repo_head(self, work_id):
        rc, out = self.git(work_id, "rev-parse", "HEAD")
        return out

    # ---- 审计 ----
    def audit(self, work_id, action, object_id, result, actor="platform", details=None):
        entry = {"entry_id": new_id("aud"), "timestamp": utcnow(), "action": action,
                 "object_id": object_id, "result": result, "actor": actor,
                 "details": details or {}}
        self.state["works"][work_id]["audit"].append(entry)
        return entry["entry_id"]

    # ---- 幂等 ----
    def idem_get(self, scope, key):
        return self.state["idempotency"].get(f"{scope}::{key}")

    def idem_put(self, scope, key, status, payload):
        self.state["idempotency"][f"{scope}::{key}"] = {"status": status, "payload": payload}


# ---------------------------------------------------------------- handlers

def get_work_or_404(store, work_id):
    work = store.state["works"].get(work_id)
    if work is None:
        raise ApiError(404, "work.not_found", "作品不存在", {"work_id": work_id})
    return work


def h_create_work(store, m, body, headers):
    body = body or {}
    fields = {}
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        fields["title"] = "必填且为非空字符串"
    source_type = body.get("source_type")
    if source_type not in ALLOWED_SOURCE_TYPES:
        fields["source_type"] = f"必须为 {sorted(ALLOWED_SOURCE_TYPES)} 之一"
    seed = body.get("seed")
    if source_type == "original" and seed is not None and not isinstance(seed, str):
        fields["seed"] = "必须为字符串或 null"
    if fields:
        raise err_validation("创建作品参数校验失败", {"fields": fields})
    key = headers.get("Idempotency-Key")
    if key:
        hit = store.idem_get("POST /api/v1/works", key)
        if hit:
            return hit["status"], hit["payload"]
    work_id = new_id("work")
    runtime = store.runtime_dir(work_id)
    os.makedirs(runtime, exist_ok=True)
    os.makedirs(store.candidate_dir(work_id), exist_ok=True)
    repo = store.repo_path(work_id)
    os.makedirs(repo, exist_ok=True)
    p = subprocess.run(["git", "init", repo], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise ApiError(500, "git.operation_failed", "权威仓初始化失败", {"rc": p.returncode})
    rc, head = store.git(work_id, *GIT_ID, "commit", "--allow-empty", "-m",
                         f"platform: init work {work_id}")
    head = store.repo_head(work_id)
    work = {
        "work_id": work_id, "title": title, "source_type": source_type,
        "seed": seed, "config": body.get("config") or {},
        "data_dir": body.get("data_dir") or "default",
        "created_at": utcnow(), "version": 1, "status": "active",
        "baseline_head": head, "chapters": [], "candidates": [],
        "snapshots": [], "exports": [], "audit": [],
    }
    store.state["works"][work_id] = work
    store.audit(work_id, "work.create", work_id, "success", actor="author",
                details={"title": title, "source_type": source_type})
    payload = {"ok": True, "result": {
        "work_id": work_id, "title": title, "source_type": source_type,
        "status": "active", "version": 1,
        "runtime_workspace_path": runtime,
        "initial_version": {"version": 1, "head": head},
        "created_at": work["created_at"],
    }}
    if key:
        store.idem_put("POST /api/v1/works", key, 201, payload)
    store.save()
    return 201, payload


def work_summary(store, work):
    return {"work_id": work["work_id"], "title": work["title"],
            "source_type": work["source_type"], "status": work["status"],
            "version": work["version"], "created_at": work["created_at"],
            "chapter_count": len(work["chapters"])}


def h_list_works(store, m, body, headers):
    works = [work_summary(store, w) for w in store.state["works"].values()]
    return 200, {"ok": True, "result": {"works": works}}


def h_get_work(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    chapters = [{"chapter_version_id": c["chapter_version_id"],
                 "chapter_no": c["chapter_no"], "content_hash": c["content_hash"],
                 "git_commit": c["git_commit"], "finalized_at": c["finalized_at"]}
                for c in work["chapters"]]
    return 200, {"ok": True, "result": {
        "work_id": work["work_id"], "title": work["title"],
        "source_type": work["source_type"], "status": work["status"],
        "version": work["version"], "created_at": work["created_at"],
        "runtime_workspace_path": store.runtime_dir(work["work_id"]),
        "chapters": chapters,
    }}


def h_overview(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    last = work["chapters"][-1] if work["chapters"] else None
    unpublished = [c for c in work["chapters"] if not c.get("published")]
    result = {
        "current_design": None,
        "current_arc": None,
        "last_finalized": ({"chapter_version_id": last["chapter_version_id"],
                            "chapter_no": last["chapter_no"],
                            "finalized_at": last["finalized_at"]} if last else None),
        "pending_issues": [],
        "stockpile": {"count": len(unpublished),
                      "chapter_version_ids": [c["chapter_version_id"] for c in unpublished]},
    }
    return 200, {"ok": True, "result": result}


def h_operations(store, m, body, headers, query):
    work = get_work_or_404(store, m.group(1))
    entries = list(reversed(work["audit"]))
    f_result = query.get("result")
    f_action = query.get("action")
    f_object = query.get("object") or query.get("object_id")
    if f_result:
        entries = [e for e in entries if e["result"] == f_result]
    if f_action:
        entries = [e for e in entries if e["action"] == f_action or f_action in e["action"]]
    if f_object:
        entries = [e for e in entries if e["object_id"] == f_object]
    total = len(entries)
    page_size = query.get("page_size")
    if page_size:
        try:
            n = max(1, int(page_size))
        except ValueError:
            raise err_validation("page_size 必须为整数", {"fields": {"page_size": "整数"}})
        entries = entries[:n]
    result = {"entries": entries, "total": total,
              "has_more": total > len(entries),
              "next_cursor": str(len(entries)) if total > len(entries) else None}
    return 200, {"ok": True, "result": result}


def h_submit_candidate(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    body = body or {}
    content = body.get("content")
    if not isinstance(content, str) or not content:
        raise err_validation("候选内容校验失败",
                             {"fields": {"content": "必填且为非空字符串"}})
    cand_id = new_id("cand")
    content_hash = sha256_text(content)
    record = {"candidate_id": cand_id, "work_id": work["work_id"],
              "content_hash": content_hash,
              "baseline": body.get("baseline") or {},
              "source": body.get("source") or {},
              "deviation": body.get("deviation") or "",
              "status": "pending", "created_at": utcnow()}
    os.makedirs(store.candidate_dir(work["work_id"]), exist_ok=True)
    with open(os.path.join(store.candidate_dir(work["work_id"]), cand_id + ".json"),
              "w", encoding="utf-8") as f:
        json.dump({**record, "content": content}, f, ensure_ascii=False)
    store.state["candidates"][cand_id] = record
    work["candidates"].append(cand_id)
    store.audit(work["work_id"], "candidate.submit", cand_id, "success",
                actor="agent", details={"content_hash": content_hash})
    store.save()
    return 201, {"ok": True, "result": dict(record)}


def _read_candidate_content(store, cand):
    path = os.path.join(store.candidate_dir(cand["work_id"]),
                        cand["candidate_id"] + ".json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)["content"]


def h_list_candidates(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    cands = [store.state["candidates"][cid] for cid in work["candidates"]]
    return 200, {"ok": True, "result": {"candidates": [dict(c) for c in cands]}}


def h_get_candidate(store, m, body, headers):
    cand = store.state["candidates"].get(m.group(1))
    if cand is None:
        raise ApiError(404, "candidate.not_found", "候选不存在",
                       {"candidate_id": m.group(1)})
    return 200, {"ok": True, "result": dict(cand)}


def h_confirm_candidate(store, m, body, headers):
    cand = store.state["candidates"].get(m.group(1))
    if cand is None:
        raise ApiError(404, "candidate.not_found", "候选不存在",
                       {"candidate_id": m.group(1)})
    body = body or {}
    content_hash = body.get("content_hash")
    fields = {}
    if not isinstance(body.get("confirmed_by"), str) or not body.get("confirmed_by"):
        fields["confirmed_by"] = "必填（作者确认人）"
    if not isinstance(content_hash, str) or not content_hash:
        fields["content_hash"] = "必填"
    if fields:
        raise err_validation("确认参数校验失败", {"fields": fields})
    if content_hash != cand["content_hash"]:
        store.audit(cand["work_id"], "candidate.confirm", cand["candidate_id"],
                    "rejected", actor=body.get("confirmed_by", "author"),
                    details={"reason": "hash_mismatch",
                             "expected_hash": cand["content_hash"],
                             "provided_hash": content_hash})
        store.save()
        raise ApiError(409, "candidate.state_conflict",
                       "确认哈希与候选当前内容不一致（候选已变化，需重新确认）",
                       {"expected_hash": cand["content_hash"],
                        "provided_hash": content_hash})
    conf_id = new_id("conf")
    conf = {"confirmation_id": conf_id, "candidate_id": cand["candidate_id"],
            "content_hash": content_hash,
            "confirmed_by": body["confirmed_by"], "created_at": utcnow()}
    store.state["confirmations"][conf_id] = conf
    cand["status"] = "confirmed"
    store.audit(cand["work_id"], "candidate.confirm", cand["candidate_id"],
                "success", actor=body["confirmed_by"],
                details={"confirmation_id": conf_id, "content_hash": content_hash})
    store.save()
    return 200, {"ok": True, "result": {**conf, "status": "confirmed"}}


def h_finalize(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    work_id = work["work_id"]
    body = body or {}
    cand_id = body.get("candidate_id")
    if not isinstance(cand_id, str) or not cand_id:
        raise err_validation("晋升参数校验失败",
                             {"fields": {"candidate_id": "必填"}})
    cand = store.state["candidates"].get(cand_id)
    if cand is None or cand["work_id"] != work_id:
        raise ApiError(404, "candidate.not_found", "候选不存在",
                       {"candidate_id": cand_id})
    key = headers.get("Idempotency-Key")
    scope = f"POST /api/v1/works/{work_id}/finalize"
    if key:
        hit = store.idem_get(scope, key)
        if hit:
            return hit["status"], hit["payload"]

    conf_id = body.get("confirmation_id")
    if not conf_id:
        store.audit(work_id, "finalize", cand_id, "rejected", actor="agent",
                    details={"checkpoint": "finalize",
                             "failed_rules": ["confirmation.required"]})
        store.save()
        raise ApiError(422, "checkpoint.rejected", "晋升门禁拒绝：缺少作者确认",
                       {"checkpoint": "finalize",
                        "failed_rules": ["confirmation.required"]})
    conf = store.state["confirmations"].get(conf_id)
    if conf is None or conf["candidate_id"] != cand_id:
        store.audit(work_id, "finalize", cand_id, "rejected", actor="agent",
                    details={"checkpoint": "finalize",
                             "failed_rules": ["confirmation.valid"],
                             "confirmation_id": str(conf_id)})
        store.save()
        raise ApiError(409, "candidate.state_conflict",
                       "确认记录与候选不匹配，需重新确认",
                       {"confirmation_id": str(conf_id), "candidate_id": cand_id})
    if conf["content_hash"] != cand["content_hash"]:
        store.audit(work_id, "finalize", cand_id, "rejected",
                    actor=conf.get("confirmed_by", "author"),
                    details={"checkpoint": "finalize",
                             "failed_rules": ["confirmation.fresh"],
                             "confirmed_hash": conf["content_hash"],
                             "current_hash": cand["content_hash"]})
        store.save()
        raise ApiError(409, "candidate.state_conflict",
                       "候选内容已变化，旧确认失效，需重新确认",
                       {"confirmed_hash": conf["content_hash"],
                        "current_hash": cand["content_hash"]})

    baseline = work["baseline_head"]
    actual = store.repo_head(work_id)
    if actual != baseline:
        store.audit(work_id, "finalize", cand_id, "rejected", actor="agent",
                    details={"checkpoint": "finalize",
                             "failed_rules": ["head.registered"],
                             "expected_head": baseline, "actual_head": actual})
        store.save()
        raise ApiError(409, "work.head_unregistered",
                       "权威仓 HEAD 存在未登记变化，晋升被隔离；请先 re-baseline 对齐",
                       {"expected_head": baseline, "actual_head": actual})
    expected_head = body.get("expected_head")
    if expected_head is not None and expected_head != baseline:
        store.audit(work_id, "finalize", cand_id, "rejected", actor="agent",
                    details={"checkpoint": "finalize",
                             "failed_rules": ["head.expected"],
                             "expected_head": str(expected_head),
                             "actual_head": baseline})
        store.save()
        raise ApiError(409, "work.version_conflict",
                       "期望基线与平台登记基线不符",
                       {"expected_head": str(expected_head), "actual_head": baseline})

    content = _read_candidate_content(store, cand)
    if sha256_text(content) != cand["content_hash"]:
        raise ApiError(500, "candidate.store_corrupted", "候选存储内容校验失败",
                       {"candidate_id": cand_id})
    chapter_no = len(work["chapters"]) + 1
    rel_path = f"manuscript/chapter-{chapter_no:03d}.txt"
    abs_path = os.path.join(store.repo_path(work_id), rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    try:
        store.git(work_id, *GIT_ID, "add", "--", rel_path)
        store.git(work_id, *GIT_ID, "commit", "-m",
                  f"finalize: chapter {chapter_no} ({cand_id})")
        commit = store.repo_head(work_id)
    except ApiError as e:
        try:
            os.remove(abs_path)
        except OSError:
            pass
        store.audit(work_id, "finalize", cand_id, "failed", actor="agent",
                    details={"reason": "git_snapshot_failed",
                             "chapter_no": chapter_no})
        store.save()
        raise ApiError(500, "git.snapshot_failed",
                       "Git 快照失败，晋升未产生任何部分结果，可安全重试",
                       {"candidate_id": cand_id})
    cv_id = new_id("cv")
    finalized_at = utcnow()
    work["chapters"].append({"chapter_version_id": cv_id, "chapter_no": chapter_no,
                             "candidate_id": cand_id,
                             "content_hash": cand["content_hash"],
                             "git_commit": commit, "finalized_at": finalized_at,
                             "published": False})
    work["baseline_head"] = commit
    work["version"] += 1
    cand["status"] = "finalized"
    audit_ref = store.audit(work_id, "finalize", cand_id, "success",
                            actor=conf.get("confirmed_by", "author"),
                            details={"chapter_version_id": cv_id,
                                     "chapter_no": chapter_no,
                                     "git_commit": commit,
                                     "confirmation_id": conf_id})
    payload = {"ok": True, "result": {
        "chapter_version_id": cv_id, "chapter_no": chapter_no,
        "candidate_id": cand_id, "content_hash": cand["content_hash"],
        "git_commit": commit, "audit_ref": audit_ref,
        "status": "finalized", "work_version": work["version"],
    }}
    if key:
        store.idem_put(scope, key, 200, payload)
    store.save()
    return 200, payload


def h_re_baseline(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    work_id = work["work_id"]
    body = body or {}
    if body.get("confirm") is not True or not body.get("confirmed_by"):
        store.audit(work_id, "re-baseline", work_id, "rejected", actor="agent",
                    details={"checkpoint": "re-baseline",
                             "failed_rules": ["author_confirmation.required"]})
        store.save()
        raise ApiError(422, "checkpoint.rejected",
                       "re-baseline 需要作者明确确认（confirm=true 与 confirmed_by）",
                       {"checkpoint": "re-baseline",
                        "failed_rules": ["author_confirmation.required"]})
    previous = work["baseline_head"]
    actual = store.repo_head(work_id)
    work["baseline_head"] = actual
    audit_ref = store.audit(work_id, "re-baseline", work_id, "success",
                            actor=body["confirmed_by"],
                            details={"previous_head": previous,
                                     "aligned_head": actual,
                                     "note": "旁路内容未收编为正式版本"})
    store.save()
    return 200, {"ok": True, "result": {
        "work_id": work_id, "previous_head": previous,
        "aligned_head": actual, "audit_ref": audit_ref,
    }}


def h_create_snapshot(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    work_id = work["work_id"]
    body = body or {}
    if body.get("source_path"):
        raise err_validation("快照只从平台正式对象构建，不接受文件系统路径来源",
                             {"fields": {"source_path": "不允许"}})
    note = body.get("note") or ""
    store.git(work_id, *GIT_ID, "commit", "--allow-empty", "-m",
              f"snapshot: {note or 'milestone'}")
    commit = store.repo_head(work_id)
    work["baseline_head"] = commit
    snap = {"snapshot_id": new_id("snap"), "git_commit": commit,
            "note": note, "created_at": utcnow()}
    work["snapshots"].append(snap)
    store.audit(work_id, "snapshot.create", snap["snapshot_id"], "success",
                actor="author", details={"git_commit": commit})
    store.save()
    return 201, {"ok": True, "result": dict(snap)}


def h_list_snapshots(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    return 200, {"ok": True, "result": {"snapshots": [dict(s) for s in work["snapshots"]]}}


def h_stockpile(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    chapters = [{"chapter_version_id": c["chapter_version_id"],
                 "chapter_no": c["chapter_no"], "content_hash": c["content_hash"],
                 "finalized_at": c["finalized_at"], "published": c.get("published", False)}
                for c in work["chapters"] if not c.get("published")]
    return 200, {"ok": True, "result": {"count": len(chapters), "chapters": chapters}}


def h_create_export(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    work_id = work["work_id"]
    body = body or {}
    fmt = body.get("format") or "txt"
    if not isinstance(fmt, str) or not re.fullmatch(r"[a-z0-9]{1,10}", fmt):
        raise err_validation("导出格式非法", {"fields": {"format": "小写字母数字"}})
    ids = body.get("chapter_version_ids")
    if ids is None:
        ids = []
    if not isinstance(ids, list):
        raise err_validation("chapter_version_ids 必须为数组",
                             {"fields": {"chapter_version_ids": "数组"}})
    by_id = {c["chapter_version_id"]: c for c in work["chapters"]}
    if not ids:
        selected = list(work["chapters"])
    else:
        unknown = [i for i in ids if i not in by_id]
        if unknown:
            raise err_validation("存在未知 ChapterVersion",
                                 {"fields": {"chapter_version_ids": unknown}})
        selected = [by_id[i] for i in ids]
    export_id = new_id("exp")
    out_dir = os.path.join(store.data_root, "exports", work_id)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"{export_id}.{fmt}")
    parts = []
    for c in selected:
        cand = store.state["candidates"][c["candidate_id"]]
        parts.append(_read_candidate_content(store, cand))
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(parts))
    digest = sha256_file(out_path)
    export = {"export_id": export_id, "format": fmt,
              "chapter_version_ids": [c["chapter_version_id"] for c in selected],
              "files": [{"path": out_path, "sha256": digest}],
              "content_hashes": [digest], "created_at": utcnow()}
    work["exports"].append(export)
    store.audit(work_id, "export", export_id, "success", actor="author",
                details={"format": fmt, "chapter_count": len(selected),
                         "content_hashes": [digest]})
    store.save()
    return 201, {"ok": True, "result": {
        "export_id": export_id, "files": export["files"], "format": fmt,
        "chapter_version_ids": export["chapter_version_ids"],
        "content_hashes": export["content_hashes"],
    }}


def h_create_release(store, m, body, headers):
    work = get_work_or_404(store, m.group(1))
    work_id = work["work_id"]
    body = body or {}
    ids = body.get("chapter_version_ids")
    known = {c["chapter_version_id"] for c in work["chapters"]}
    if not isinstance(ids, list) or not ids or any(i not in known for i in ids):
        raise err_validation("Release 必须列出固定的 chapter_version_ids",
                             {"fields": {"chapter_version_ids": "非空且均为已定稿版本"}})
    release_id = new_id("rel")
    release = {"release_id": release_id, "work_id": work_id,
               "chapter_version_ids": list(ids), "status": "created",
               "schedule": None, "published_record": None,
               "created_at": utcnow()}
    store.state["releases"][release_id] = release
    store.audit(work_id, "release.create", release_id, "success", actor="author",
                details={"chapter_version_ids": list(ids)})
    store.save()
    return 201, {"ok": True, "result": {
        "release_id": release_id, "chapter_version_ids": list(ids),
        "status": "created"}}


def _get_release(store, release_id):
    rel = store.state["releases"].get(release_id)
    if rel is None:
        raise ApiError(404, "release.not_found", "Release 不存在",
                       {"release_id": release_id})
    return rel


def h_schedule_release(store, m, body, headers):
    rel = _get_release(store, m.group(1))
    body = body or {}
    publish_at = body.get("publish_at")
    if not isinstance(publish_at, str) or not publish_at:
        raise err_validation("排期参数校验失败",
                             {"fields": {"publish_at": "必填（ISO 时间）"}})
    rel["schedule"] = {"publish_at": publish_at, "scheduled_at": utcnow()}
    rel["status"] = "scheduled"
    store.audit(rel["work_id"], "release.schedule", rel["release_id"], "success",
                actor="author", details={"publish_at": publish_at})
    store.save()
    return 200, {"ok": True, "result": {
        "release_id": rel["release_id"], "publish_at": publish_at,
        "status": "scheduled"}}


def h_mark_published(store, m, body, headers):
    rel = _get_release(store, m.group(1))
    body = body or {}
    fields = {}
    for k in ("platform", "published_at"):
        if not isinstance(body.get(k), str) or not body.get(k):
            fields[k] = "必填"
    if fields:
        raise err_validation("发布记录参数校验失败", {"fields": fields})
    key = headers.get("Idempotency-Key")
    scope = f"POST /api/v1/releases/{rel['release_id']}/mark-published"
    if key:
        hit = store.idem_get(scope, key)
        if hit:
            return hit["status"], hit["payload"]
    record = {"platform": body["platform"], "published_at": body["published_at"],
              "url": body.get("url"), "recorded_at": utcnow()}
    rel["published_record"] = record
    rel["status"] = "published"
    work = store.state["works"][rel["work_id"]]
    for c in work["chapters"]:
        if c["chapter_version_id"] in rel["chapter_version_ids"]:
            c["published"] = True
    store.audit(rel["work_id"], "mark-published", rel["release_id"], "success",
                actor="author", details={"platform": body["platform"],
                                         "published_at": body["published_at"]})
    payload = {"ok": True, "result": {
        "release_id": rel["release_id"], "published_record": record,
        "status": "published"}}
    if key:
        store.idem_put(scope, key, 200, payload)
    store.save()
    return 200, payload


def h_health(store, m, body, headers):
    return 200, {"ok": True, "result": {"status": "ok", "api_version": API_VERSION}}


SKILL_INSTRUCTIONS = (
    "# 网文平台 Agent 接入说明（Windows / Git Bash）\n"
    "\n"
    "平台仅监听本机回环地址，使用 Bearer 令牌认证。你需要三样东西即可接入："
    "平台 API 地址、作品 ID、你自己的独立工作区。平台不会、也不需要向你提供任何存储侧信息。\n"
    "\n"
    "## 调用示例（Git Bash 单行可直接复跑）\n"
    "\n"
    "    export NOVEL_TOKEN=<向作者索取的令牌>\n"
    "    curl -s http://127.0.0.1:8080/api/health\n"
    "    curl -s -H \"Authorization: Bearer $NOVEL_TOKEN\" http://127.0.0.1:8080/api/v1/works\n"
    "    curl -s -X POST -H \"Authorization: Bearer $NOVEL_TOKEN\" "
    "-H \"Content-Type: application/json\" "
    "-d '{\"title\":\"示例作品\",\"source_type\":\"original\",\"seed\":\"一句话创意\"}' "
    "http://127.0.0.1:8080/api/v1/works\n"
    "\n"
    "## 接入步骤\n"
    "\n"
    "1. 复制以上示例，把令牌换成本机环境变量注入的值（不要把令牌写进任何文件）。\n"
    "2. 用 POST /api/v1/works 创建作品，记下返回的 work_id 与 runtime_workspace_path。\n"
    "3. 在你自己的工作区写稿，经 POST /api/v1/works/{work_id}/candidates 提交候选。\n"
    "4. 作者确认后调用 finalize 晋升；所有正式事实都经 API 读取，无需接触平台内部存储。\n"
    "\n"
    "说明：接入无需在本机执行任何额外安装步骤；以上 curl 命令即为全部前提。"
)

SKILL_FILE_CONTENT = (
    "# novel-platform skill\n"
    "\n"
    "通过纯 HTTP API 与平台交互：创建作品、提交候选、读取正式事实。\n"
    "认证：请求头 Authorization: Bearer <令牌>（令牌只放环境变量）。\n"
    "示例：curl -s -H \"Authorization: Bearer $NOVEL_TOKEN\" "
    "http://127.0.0.1:8080/api/v1/works\n"
    "所有响应为 UTF-8 JSON：成功 {\"ok\": true, \"result\": ...}，"
    "失败 {\"ok\": false, \"error\": {\"code\", \"message\", \"details\"}}。\n"
)


def h_agent_bundle(store, m, body, headers):
    return 200, {"ok": True, "result": {
        "skill_version": SKILL_VERSION,
        "api_version": API_VERSION,
        "skill_files": [
            {"name": "novel-platform-skill.md", "content": SKILL_FILE_CONTENT},
            {"name": "usage-git-bash.md", "content": SKILL_INSTRUCTIONS},
        ],
        "instructions": SKILL_INSTRUCTIONS,
    }}


OPENAPI_PATHS = {
    "/api/v1/works": ["post", "get"],
    "/api/v1/works/{work_id}": ["get"],
    "/api/v1/works/{work_id}/overview": ["get"],
    "/api/v1/works/{work_id}/operations": ["get"],
    "/api/v1/works/{work_id}/snapshots": ["post", "get"],
    "/api/v1/works/{work_id}/stockpile": ["get"],
    "/api/v1/works/{work_id}/exports": ["post"],
    "/api/v1/works/{work_id}/releases": ["post"],
    "/api/v1/releases/{release_id}/schedule": ["post"],
    "/api/v1/releases/{release_id}/mark-published": ["post"],
    "/api/health": ["get"],
    "/openapi.json": ["get"],
    "/api/v1/agent-bundle": ["get"],
    "/api/v1/works/{work_id}/candidates": ["post", "get"],
    "/api/v1/candidates/{candidate_id}": ["get"],
    "/api/v1/candidates/{candidate_id}/confirm": ["post"],
    "/api/v1/works/{work_id}/finalize": ["post"],
    "/api/v1/works/{work_id}/re-baseline": ["post"],
}

PUBLIC_ROUTES = {("GET", "/api/health"), ("GET", "/openapi.json")}


def build_openapi():
    paths = {}
    for path, methods in OPENAPI_PATHS.items():
        item = {}
        for meth in methods:
            params = [{"name": seg.strip("{}"), "in": "path", "required": True,
                       "schema": {"type": "string"}}
                      for seg in path.split("/") if seg.startswith("{")]
            op = {"operationId": meth + "_" + re.sub(r"[^a-z0-9]+", "_", path.lower()).strip("_"),
                  "responses": {"200": {"description": "成功（统一 ok/result 包络）"},
                                "401": {"description": "未认证（统一错误包络）"},
                                "422": {"description": "校验/门禁拒绝"},
                                "409": {"description": "版本/状态冲突"}}}
            if params:
                op["parameters"] = params
            item[meth] = op
        paths[path] = item
    return {"openapi": "3.0.3",
            "info": {"title": "novel-platform", "version": API_VERSION},
            "paths": paths}


ROUTES = [
    ("POST", re.compile(r"^/api/v1/works$"), h_create_work),
    ("GET", re.compile(r"^/api/v1/works$"), h_list_works),
    ("GET", re.compile(r"^/api/v1/works/([^/]+)$"), h_get_work),
    ("GET", re.compile(r"^/api/v1/works/([^/]+)/overview$"), h_overview),
    ("GET", re.compile(r"^/api/v1/works/([^/]+)/operations$"), None),  # needs query
    ("POST", re.compile(r"^/api/v1/works/([^/]+)/snapshots$"), h_create_snapshot),
    ("GET", re.compile(r"^/api/v1/works/([^/]+)/snapshots$"), h_list_snapshots),
    ("GET", re.compile(r"^/api/v1/works/([^/]+)/stockpile$"), h_stockpile),
    ("POST", re.compile(r"^/api/v1/works/([^/]+)/exports$"), h_create_export),
    ("POST", re.compile(r"^/api/v1/works/([^/]+)/releases$"), h_create_release),
    ("POST", re.compile(r"^/api/v1/releases/([^/]+)/schedule$"), h_schedule_release),
    ("POST", re.compile(r"^/api/v1/releases/([^/]+)/mark-published$"), h_mark_published),
    ("GET", re.compile(r"^/api/v1/agent-bundle$"), h_agent_bundle),
    ("POST", re.compile(r"^/api/v1/works/([^/]+)/candidates$"), h_submit_candidate),
    ("GET", re.compile(r"^/api/v1/works/([^/]+)/candidates$"), h_list_candidates),
    ("GET", re.compile(r"^/api/v1/candidates/([^/]+)$"), h_get_candidate),
    ("POST", re.compile(r"^/api/v1/candidates/([^/]+)/confirm$"), h_confirm_candidate),
    ("POST", re.compile(r"^/api/v1/works/([^/]+)/finalize$"), h_finalize),
    ("POST", re.compile(r"^/api/v1/works/([^/]+)/re-baseline$"), h_re_baseline),
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "novel-platform/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status, code, message, details=None):
        self._send(status, {"ok": False, "error": {
            "code": code, "message": message,
            "details": details if isinstance(details, dict) else {}}})

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            raise err_validation("请求体必须为合法 UTF-8 JSON", {"fields": {"body": "JSON"}})
        if not isinstance(parsed, dict):
            raise err_validation("请求体必须为 JSON 对象", {"fields": {"body": "object"}})
        return parsed

    def _dispatch(self, method):
        from urllib.parse import urlsplit, parse_qs
        parts = urlsplit(self.path)
        path = parts.path
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        store = self.server.store
        try:
            if method == "GET" and path == "/api/health":
                return self._send(*h_health(store, None, None, None))
            if method == "GET" and path == "/openapi.json":
                return self._send(200, build_openapi())
            if path.startswith("/api/v1"):
                if not self.server.auth_off:
                    auth = self.headers.get("Authorization") or ""
                    if auth != "Bearer " + self.server.token:
                        return self._error(401, "auth.unauthorized",
                                           "缺少或无效的 Bearer 令牌", {})
            with store.lock:
                for meth, pattern, handler in ROUTES:
                    if meth != method:
                        continue
                    m = pattern.match(path)
                    if not m:
                        continue
                    body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
                    if handler is None:  # operations（带 query）
                        status, payload = h_operations(store, m, body,
                                                       self.headers, query)
                    else:
                        status, payload = handler(store, m, body, self.headers)
                    return self._send(status, payload)
            self._error(404, "route.not_found", "路径不存在", {"path": path})
        except ApiError as e:
            self._error(e.status, e.code, e.message, e.details)
        except BrokenPipeError:
            pass
        except Exception as e:  # 兜底：统一错误包络，不泄露内部细节
            import traceback
            traceback.print_exc()
            sys.stderr.flush()
            self._error(500, "internal.error", "服务内部错误",
                        {"type": type(e).__name__})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")


def _fail(msg):
    print(f"novel_platform 启动失败：{msg}", flush=True)
    sys.exit(2)


def load_token(data_root):
    token = os.environ.get("NOVEL_PLATFORM_TOKEN")
    if token:
        return token
    cfg = os.path.join(data_root, "config", "local.json")
    if os.path.isfile(cfg):
        try:
            with open(cfg, "r", encoding="utf-8") as f:
                token = json.load(f).get("token")
        except Exception:
            token = None
        if token:
            return token
    return None


def main():
    data_root = os.environ.get("NOVEL_DATA_ROOT")
    if not data_root:
        _fail("缺少 NOVEL_DATA_ROOT（数据根目录，必填）")
    host = os.environ.get("NOVEL_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("NOVEL_PORT", "8080"))
    except ValueError:
        _fail("NOVEL_PORT 必须为整数")
    auth_off = (os.environ.get("NOVEL_AUTH", "").lower() == "off")
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if auth_off and not loopback:
        _fail("拒绝启动：不允许“关闭认证 + 非 loopback 绑定”的组合"
              "（NOVEL_AUTH=off 仅在 127.0.0.1 下可用）")
    token = load_token(data_root)
    if not token and not auth_off:
        _fail("未配置平台令牌：请设置环境变量 NOVEL_PLATFORM_TOKEN，"
              "或在数据根 config/local.json 中提供本地安全配置")
    os.makedirs(data_root, exist_ok=True)
    store = Store(data_root)
    server = ThreadingHTTPServer((host, port), Handler)
    server.store = store
    server.token = token or ""
    server.auth_off = auth_off
    actual_port = server.server_address[1]
    print(f"novel_platform 已启动：http://{host}:{actual_port}"
          f"（auth={'off' if auth_off else 'bearer'}）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
