"""Revision-bound read-only worker tasks and their parent's durable resource ledger."""

from __future__ import annotations

import json
import logging
import math
import time
from contextlib import contextmanager, nullcontext
from uuid import UUID, uuid4, uuid5

from pydantic import Field

from ...core.meter import GenerationBudgetExceeded, GenerationMeter, reserve_counters, settle_counters
from ...core.models import StrictModel, content_hash, tool_function
from ...core.store import dump
from .delivery import DelegationError, evidence_index


class TaskBudget(StrictModel):
    model_calls: int = Field(gt=0, strict=True)
    input_tokens: int = Field(gt=0, strict=True)
    output_tokens: int = Field(gt=0, strict=True)


class ChildSpec(StrictModel):
    goal: str = Field(min_length=1, max_length=2000)
    budget: TaskBudget
    read_tools: list[str] = Field(default_factory=list)
    source_steps: list[str] = Field(default_factory=list)


class ChildBatch(StrictModel):
    children: list[ChildSpec] = Field(min_length=1)


class ChildResult(StrictModel):
    summary: str = Field(min_length=1, max_length=12000)
    sources: list[str]
    conflicting_sources: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)


COUNTERS = ("model_calls", "input_tokens", "output_tokens")
TERMINAL = {"completed", "failed", "cancelled"}
EMPTY = {key: 0 for key in COUNTERS}
log = logging.getLogger(__name__)


class SubagentCoordinator:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.parent_tools = lambda task: runtime.tools
        self.release_context = None
        self.output_limit = None
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_parent_budgets(
                id TEXT NOT NULL, revision INTEGER NOT NULL, scope TEXT NOT NULL,
                caps TEXT NOT NULL, spent TEXT NOT NULL, PRIMARY KEY(id,revision));
            CREATE TABLE IF NOT EXISTS agent_subagents(
                id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, parent_revision INTEGER NOT NULL,
                scope TEXT NOT NULL, grant_json TEXT NOT NULL, caps TEXT NOT NULL, spent TEXT NOT NULL,
                released INTEGER NOT NULL DEFAULT 0, context_released INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS agent_subagents_parent ON agent_subagents(parent_id,parent_revision,released);
            CREATE TABLE IF NOT EXISTS agent_subagent_model_requests(
                id TEXT PRIMARY KEY, subject TEXT NOT NULL, subject_revision INTEGER NOT NULL,
                reserved_input INTEGER NOT NULL, reserved_output INTEGER NOT NULL, settled INTEGER NOT NULL DEFAULT 0,
                actual_input INTEGER, actual_output INTEGER);
        """)
        columns = {row[1] for row in self.store.db.execute("PRAGMA table_info(agent_subagent_model_requests)")}
        for field in ("actual_input", "actual_output"):
            if field not in columns:
                self.store.execute(f"ALTER TABLE agent_subagent_model_requests ADD COLUMN {field} INTEGER")

    @contextmanager
    def transaction(self):
        with self.store._lock:
            db = self.store.db
            if db.in_transaction:
                yield db
            else:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db

    def child(self, identity):
        return self.store.one("SELECT * FROM agent_subagents WHERE id=?", (identity,))

    def budget(self, task):
        return self.store.one("SELECT * FROM agent_parent_budgets WHERE id=? AND revision=?",
                              (task["id"], task["revision"]))

    def children(self, task):
        return self.store.all("SELECT s.*,t.goal,t.status,t.revision,t.message,t.updated FROM agent_subagents s "
                              "JOIN agent_tasks t USING(id) WHERE s.parent_id=? AND s.parent_revision=? "
                              "ORDER BY t.created,t.id", (task["id"], task["revision"]))

    def earlier_children(self, task):
        rows = self.store.all("SELECT s.*,t.goal,t.status,t.revision,t.message,t.updated FROM agent_subagents s "
                              "JOIN agent_tasks t USING(id) WHERE parent_id=? AND parent_revision<>? "
                              "ORDER BY parent_revision DESC,t.created,t.id", (task["id"], task["revision"]))
        return [self._child_view(row) | {"parent_revision": row["parent_revision"]} for row in rows]

    def eligible_tools(self, parent):
        if parent.get("plan") == {"backend": "fixed"} or any(
            step["tool"] == "owner_browser_grant" for step in parent["steps"]
        ):
            return set()
        allowed = self.parent_tools(parent)
        return {name for name, tool in self.runtime.tools.items() if name in allowed and self._read_only(tool)}

    @staticmethod
    def _read_only(tool):
        return bool(tool and tool.public_subagent_read and tool.parallel_read and tool.reusable
                    and not (tool.review or tool.fixed_only or tool.checkpoint_submission or tool.stop))

    def _authorized(self, task):
        if not self.runtime.can_control(task):
            raise PermissionError("任务原授权已失效")
        if task["status"] in TERMINAL:
            raise PermissionError("任务已经结束")

    def _usage(self, task, record):
        spent = json.loads(record["spent"])
        reserved = EMPTY.copy()
        for child in self.children(task):
            used = json.loads(child["spent"])
            spent = {key: spent[key] + used[key] for key in COUNTERS}
            if not child["released"]:
                cap = json.loads(child["caps"])
                reserved = {key: reserved[key] + max(0, cap[key] - used[key]) for key in COUNTERS}
        return spent, reserved

    def configure(self, task, caps, *, creating=False):
        caps = TaskBudget.model_validate(caps).model_dump()
        if creating and (previous := self.budget(task)):
            if json.loads(previous["caps"]) != caps:
                raise ValueError("同一请求使用了不同预算")
            return self.snapshot(task)
        self._authorized(task)
        if self.child(task["id"]):
            raise ValueError("子代理不能创建预算或继续分派")
        if not creating and task["id"] in self.runtime.active:
            raise ValueError("请在当前任务释放执行槽后调整预算")
        with self.transaction() as db:
            fresh = self.runtime.current(task["id"])
            if not fresh or fresh["revision"] != task["revision"] or fresh["scope"] != task["scope"]:
                raise ValueError("父任务修订已变化")
            self._authorized(fresh)
            previous = self.budget(task)
            if previous:
                spent, reserved = self._usage(task, previous)
                if any(spent[key] + reserved[key] > caps[key] for key in COUNTERS):
                    raise ValueError("新预算不足以覆盖已用和已分配额度")
                if creating and json.loads(previous["caps"]) != caps:
                    raise ValueError("同一请求使用了不同预算")
                db.execute("UPDATE agent_parent_budgets SET caps=? WHERE id=? AND revision=?",
                           (dump(caps), task["id"], task["revision"]))
            else:
                db.execute("INSERT INTO agent_parent_budgets VALUES(?,?,?,?,?)",
                           (task["id"], task["revision"], dump(task["scope"]), dump(caps), dump(EMPTY)))
        return self.snapshot(task)

    def snapshot(self, task):
        if not (record := self.budget(task)):
            return None
        caps = json.loads(record["caps"])
        used, reserved = self._usage(task, record)
        subjects = [task["id"], *(row["id"] for row in self.children(task))]
        unknown = self.store.one("SELECT COUNT(*) AS requests, "
                                 "COALESCE(SUM(CASE WHEN actual_input IS NULL THEN reserved_input ELSE 0 END),0) AS input_tokens,"
                                 "COALESCE(SUM(CASE WHEN actual_output IS NULL THEN reserved_output ELSE 0 END),0) AS output_tokens "
                                 "FROM agent_subagent_model_requests WHERE subject IN (SELECT value FROM json_each(?)) "
                                 "AND ((subject=? AND subject_revision=?) OR subject<>?) AND (actual_input IS NULL OR actual_output IS NULL)",
                                 (dump(subjects), task["id"], task["revision"], task["id"]))
        return {"caps": caps, "used": used, "reserved": reserved,
                "unconfirmed_usage": unknown,
                "available": {key: caps[key] - used[key] - reserved[key] for key in COUNTERS},
                "read_tools": sorted(self.eligible_tools(task)),
                "source_steps": [{"id": identity, "tool": step["tool"],
                                  "label": str(step["result"].get("title") or step["result"].get("url") or identity)}
                                 for identity, step in self._parent_source_steps(task).items()],
                "children": [self._child_view(row) for row in self.children(task)]}

    @staticmethod
    def _child_view(row):
        return {key: row[key] for key in ("id", "goal", "status", "revision", "message", "updated")} | {
            "budget": json.loads(row["caps"]), "used": json.loads(row["spent"]), "released": bool(row["released"]),
            "read_tools": json.loads(row["grant_json"])["read_tools"],
        }

    def spawn_available(self, task):
        if self.child(task["id"]) or not self.budget(task):
            return False
        budget = self.snapshot(task)
        return all(budget["available"][key] > 0 for key in COUNTERS)

    def _parent_source_steps(self, parent):
        superseded = (parent.get("plan") or {}).get("superseded_goals", []) if isinstance(parent.get("plan"), dict) else []
        previous_revision = superseded[-1]["revision"] if superseded else -1
        return {step["id"]: step for step in parent["steps"] if step["revision"] > previous_revision
                and step.get("result") and not step["result"].get("error")
                and self._read_only(self.runtime.tools.get(step["tool"]))}

    def available_source_steps(self, parent):
        return list(self._parent_source_steps(parent))

    def create_batch(self, parent, children, *, step_id, call_id=None, response_id=None, manual=False):
        if self.child(parent["id"]):
            raise PermissionError("子代理不得嵌套派发")
        specs = [ChildSpec.model_validate(item) for item in children]
        if not specs:
            raise ValueError("至少指定一个子任务")
        allowed = self.eligible_tools(parent)
        available_sources = self._parent_source_steps(parent)
        scope = dump(parent["scope"])
        batch = {"id": step_id, "revision": parent["revision"], "tool": "spawn_subagents",
                 "arguments": {"children": [spec.model_dump() for spec in specs]}}
        if call_id:
            batch.update(call_id=call_id, response_id=response_id)
        identities = [str(uuid5(UUID(step_id), str(index))) for index in range(len(specs))]
        with self.transaction() as db:
            fresh = self.runtime.current(parent["id"])
            if not fresh or fresh["revision"] != parent["revision"]:
                raise ValueError("父任务修订已变化")
            if existing := next((s for s in fresh["steps"] if s["id"] == step_id), None):
                if existing["arguments"] != batch["arguments"]:
                    raise ValueError("子任务请求编号已用于其他目的")
                return identities
            self._authorized(fresh)
            if manual and parent["id"] in self.runtime.active:
                raise ValueError("父任务正在执行，请等待检查点或暂停")
            if fresh["updated"] != parent["updated"]:
                raise ValueError("父任务已更新，请重新分配")
            budget = self.budget(fresh)
            if not budget:
                raise ValueError("父任务尚未分配资源预算")
            used, reserved = self._usage(parent, budget)
            requested = {key: sum(spec.budget.model_dump()[key] for spec in specs) for key in COUNTERS}
            reserve_counters({key: used[key] + reserved[key] for key in COUNTERS}, json.loads(budget["caps"]), requested)
            for identity, spec in zip(identities, specs):
                if not spec.goal.strip() or len(set(spec.read_tools)) != len(spec.read_tools) or not set(spec.read_tools) <= allowed:
                    raise ValueError("子代理工具范围须为父任务可用的公开只读工具")
                if len(set(spec.source_steps)) != len(spec.source_steps) or not set(spec.source_steps) <= available_sources.keys():
                    raise ValueError("子代理证据须绑定父任务的已核验公开回执")
                if ("web_search" in spec.read_tools and any(s["tool"] in {"owner_attachment", "authorized_inbox_text", "recall_memory"}
                                                           for s in fresh["steps"])):
                    raise ValueError("含私人来源的任务不能委派开放网络搜索")
                now = time.time()
                grant = {"read_tools": spec.read_tools, "source_steps": spec.source_steps,
                         "source_stamps": {identity: content_hash(available_sources[identity]) for identity in spec.source_steps}}
                original_plan = fresh.get("plan") if isinstance(fresh.get("plan"), dict) else {}
                plan = {"backend": "subagent", "parent_id": parent["id"], "parent_revision": parent["revision"],
                        "prior_goals": original_plan.get("prior_goals", [])}
                for field in ("video_selection", "video_parts"):
                    if field in original_plan:
                        plan[field] = original_plan[field]
                if research_day := (original_plan.get("delegation_brief") or {}).get("research_day"):
                    plan["delegation_brief"] = {"research_day": research_day}
                paused = fresh["status"] == "paused"
                resume_status = json.loads(fresh["pending_control"])["resume_status"] if paused else fresh["status"]
                scheduled = resume_status == "scheduled" and fresh["due"] > now
                db.execute("INSERT INTO agent_tasks(id,scope,goal,revision,status,steps,message,due,created,updated,plan,pending_control) "
                           "VALUES(?,?,?,1,?,'[]','',?,?,?,?,?)",
                           (identity, scope, spec.goal, "paused" if paused else "scheduled" if scheduled else "queued",
                            fresh["due"] if scheduled else now, now, now, dump(plan),
                            dump({"resume_status": "scheduled" if scheduled else "queued", "resume_message": "",
                                  "pause_owner": parent["id"]}) if paused else None))
                db.execute("INSERT INTO agent_subagents(id,parent_id,parent_revision,scope,grant_json,caps,spent) VALUES(?,?,?,?,?,?,?)",
                           (identity, parent["id"], parent["revision"], scope, dump(grant), dump(spec.budget.model_dump()), dump(EMPTY)))
            batch["checkpoint"] = {"subagents": identities, "safe_to_pause": True}
            status = fresh["status"] if fresh["status"] in {"paused", "scheduled"} else "waiting"
            changed = db.execute("UPDATE agent_tasks SET status=?,steps=?,message=?,due=?,updated=? "
                                 "WHERE id=? AND revision=? AND updated=?",
                                 (status, dump([*fresh["steps"], batch]), "等待子代理交回结果。",
                                  fresh["due"] if status == "scheduled" else time.time(),
                                  max(time.time(), math.nextafter(fresh["updated"], math.inf)),
                                  fresh["id"], fresh["revision"], fresh["updated"]))
            if changed.rowcount != 1:
                raise ValueError("父任务已更新，未派发子代理")
        self.runtime.wake.set()
        return identities

    def collect(self, task):
        batches = [s for s in task["steps"] if s["revision"] == task["revision"]
                   and s["tool"] == "spawn_subagents" and "result" not in s]
        if not batches:
            return False
        children = {row["id"]: row for row in self.children(task)}
        for batch in batches:
            ids = batch["checkpoint"]["subagents"]
            if any(identity not in children or not children[identity]["released"] for identity in ids):
                return True
        updates = {}
        for batch in batches:
            items = [self._child_view(children[identity]) for identity in batch["checkpoint"]["subagents"]]
            for item in items:
                record = self.runtime.current(item["id"])
                if record and record["status"] == "completed":
                    item["result"] = (record["plan"] or {}).get("result")
            updates[batch["id"]] = {k: v for k, v in batch.items() if k != "checkpoint"} | {"result": {"children": items}}
        self.runtime._save(task, status="queued", due=time.time(), message="子代理结果已返回父任务。",
                           steps=[updates.get(s["id"], s) for s in task["steps"]])
        return True

    @staticmethod
    def ending_batch(step):
        return {k: v for k, v in step.items() if k != "checkpoint"} | {
            "result": {"status": "cancelled", "children": step["checkpoint"]["subagents"]}}

    def parent_receipts(self, task):
        """Reference child receipts in the parent's window without duplicating persisted steps."""
        receipts = []
        for row in self.children(task):
            if row["status"] != "completed" or row["released"] != 1 or not self._result_available(task, row):
                continue
            child = self.runtime.current(row["id"])
            if not child or child["scope"] != task["scope"]:
                continue
            result = (child.get("plan") or {}).get("result") or {}
            cited = set(result.get("sources", ())) | set(result.get("conflicting_sources", ()))
            for step in child["steps"]:
                tool = self.runtime.tools.get(step["tool"])
                bound = any(key == step["id"] or key.startswith(step["id"] + ":") for key in cited)
                if bound and self._read_only(tool) and step.get("result") and not step["result"].get("error"):
                    receipts.append({k: v for k, v in step.items() if k not in {"call_id", "response_id"}} |
                                    {"revision": task["revision"], "source_document": True, "subagent_id": child["id"]})
        return receipts

    def _result_available(self, task, record):
        if record["parent_revision"] != task["revision"] or record["scope"] != dump(task["scope"]):
            return False
        if not self.runtime.can_control(task):
            return False
        try:
            self._authorized_sources(task, record)
        except DelegationError:
            return False
        return all(self._read_only(self.runtime.tools.get(name)) for name in json.loads(record["grant_json"])["read_tools"])

    def visible_batch(self, task, step):
        """A persisted historical result does not authorize its subsequent projection."""
        children = (step.get("result") or {}).get("children")
        if not isinstance(children, list) or any(not isinstance(item, dict) for item in children):
            return step
        projected = []
        for item in children:
            record = self.child(item["id"])
            if record and self._result_available(task, record):
                projected.append(item)
            else:
                projected.append({"id": item["id"], "status": "unavailable", "message": "来源或工具授权已变化，结果暂不可用。"})
        return step | {"result": step["result"] | {"children": projected}}

    def _parent_for_child(self, task, record):
        parent = self.runtime.current(record["parent_id"])
        if (not parent or parent["revision"] != record["parent_revision"] or parent["scope"] != task["scope"]
                or parent["status"] in TERMINAL or parent["status"] == "paused"
                or (parent["status"] == "scheduled" and parent["due"] > time.time())
                or not self.runtime.can_control(parent) or record["released"]):
            raise PermissionError("父任务修订、授权或执行状态已变化")
        return parent

    def allows_tool(self, task, name):
        if not (record := self.child(task["id"])):
            return True
        parent = self._parent_for_child(task, record)
        self._authorized_sources(parent, record)
        return name in json.loads(record["grant_json"])["read_tools"] and name in self.eligible_tools(parent)

    def _authorized_sources(self, parent, record):
        grant = json.loads(record["grant_json"])
        source_map = self._parent_source_steps(parent)
        if any(identity not in source_map or content_hash(source_map[identity]) != grant["source_stamps"].get(identity)
               for identity in grant["source_steps"]):
            raise DelegationError("父任务的证据来源已变化")
        return [source_map[key] for key in grant["source_steps"]]

    async def advance_child(self, task):
        record = self.child(task["id"])
        parent = self._parent_for_child(task, record)
        grant = json.loads(record["grant_json"])
        sources = self._authorized_sources(parent, record)
        if not self.runtime._save(task, status="running"):
            return
        task = self.runtime.current(task["id"])
        if not task:
            return
        context = [*sources, *task["steps"]]
        pending = [step for step in task["steps"] if "result" not in step]
        if pending:
            step = next((item for item in pending if item.get("due", 0) <= time.time()), None)
            if not step:
                self.runtime._save(task, status="waiting", due=min(s["due"] for s in pending))
                return
            if not self.allows_tool(task, step["tool"]):
                raise PermissionError("子代理工具已撤权")
            parent_goal = "\n".join([*((parent.get("plan") or {}).get("prior_goals", [])
                                      if isinstance(parent.get("plan"), dict) else []), parent["goal"]])
            updated, status, due = await self.runtime._invoke(task, step, context, parent_goal)
            self._parent_for_child(task, self.child(task["id"]))
            self.runtime._save(task, status="queued" if "result" in updated else "waiting", due=due,
                               steps=[updated | {"due": due} if item["id"] == step["id"] else item for item in task["steps"]])
            return
        client = self.runtime.responses_client()
        if not client:
            self.runtime._save(task, status="waiting", due=time.time() + 30, message="等待推理服务。")
            return
        allowed = {name: self.runtime.tools[name] for name in grant["read_tools"] if self.allows_tool(task, name)}
        tools = [tool_function(name, tool.description, tool.arguments) for name, tool in allowed.items()]
        tools.append(tool_function("submit_subagent_result", "向原父任务交回结论、证据引用与未决项。", ChildResult))
        evidence = evidence_index(context)
        messages = [{"role": "system", "content": "只完成这一项子任务。使用当前获准的公开只读工具。"
                     "提交结论、真实证据ID、冲突证据和未决项给父任务。没有证据就说明缺口。"},
                    {"role": "user", "content": dump({"goal": task["goal"], "evidence": evidence, "receipts": context})}]
        spent = json.loads(record["spent"])
        remaining = json.loads(record["caps"])["output_tokens"] - spent["output_tokens"]
        if remaining <= 0:
            raise GenerationBudgetExceeded("子代理输出预算已用完")
        output = min(remaining, self.output_limit()) if self.output_limit else remaining
        binding = {"studio_task": task} if getattr(client, "_accepts_studio_task", False) else {}
        response = await client(input=messages, tools=tools, tool_choice="required", max_output_tokens=output, **binding)
        current_grant = self.child(task["id"])
        self._authorized_sources(self._parent_for_child(task, current_grant), current_grant)
        if not response.calls:
            raise DelegationError("子代理未提交工具调用或结果")
        if len(response.calls) == 1 and response.calls[0].name == "submit_subagent_result":
            product = ChildResult.model_validate(response.calls[0].arguments)
            if not set(product.sources + product.conflicting_sources) <= evidence.keys():
                raise DelegationError("子代理引用了未经核实的证据")
            self.runtime._save(task, status="completed", message=product.summary,
                               plan=task["plan"] | {"result": product.model_dump()})
            return
        if any(call.name not in allowed for call in response.calls):
            raise DelegationError("子代理请求了未授权的工具")
        steps = []
        for call in response.calls:
            args = allowed[call.name].arguments.model_validate(call.arguments).model_dump(mode="json")
            ident = str(uuid5(UUID(task["id"]), f"{task['revision']}:{call.call_id}"))
            if any(item["id"] == ident for item in task["steps"] + steps):
                raise DelegationError("子代理重复使用工具调用编号")
            steps.append({"id": ident, "revision": task["revision"], "tool": call.name, "arguments": args,
                          "call_id": call.call_id, "response_id": response.id})
        self.runtime._save(task, status="queued", due=time.time(), steps=[*task["steps"], *steps])

    def meter(self, task):
        if self.child(task["id"]) or self.budget(task):
            return GenerationMeter(self, (task["id"], task["revision"]))
        return nullcontext()

    def parent_output(self, task):
        if (budget := self.snapshot(task)) is None:
            return None
        remaining = budget["available"]["output_tokens"]
        if remaining <= 0:
            raise GenerationBudgetExceeded("父任务输出预算已用完")
        return min(remaining, self.output_limit()) if self.output_limit else remaining

    def _subject(self, subject):
        identity, revision = subject
        child = self.child(identity)
        record = child or self.store.one("SELECT * FROM agent_parent_budgets WHERE id=? AND revision=?", subject)
        if not record:
            raise GenerationBudgetExceeded("任务资源授权不存在")
        return child, record

    def _save_spent(self, db, subject, child, spent):
        if child:
            db.execute("UPDATE agent_subagents SET spent=? WHERE id=?", (dump(spent), subject[0]))
        else:
            db.execute("UPDATE agent_parent_budgets SET spent=? WHERE id=? AND revision=?", (dump(spent), *subject))

    def reserve_budget(self, subject, **amounts):
        identity, revision = subject
        with self.transaction() as db:
            child, record = self._subject(subject)
            task = self.runtime.current(identity)
            if not task or task["revision"] != revision or task["status"] == "paused":
                raise GenerationBudgetExceeded("任务已暂停或修订已过期")
            self._authorized(task)
            if child:
                self._authorized_sources(self._parent_for_child(task, child), child)
            else:
                used, reserved = self._usage(task, record)
                reserve_counters({key: used[key] + reserved[key] for key in COUNTERS}, json.loads(record["caps"]), amounts)
            updated = reserve_counters(json.loads(record["spent"]), json.loads(record["caps"]), amounts)
            self._save_spent(db, subject, child, updated)
            reference = uuid4().hex
            db.execute("INSERT INTO agent_subagent_model_requests(id,subject,subject_revision,reserved_input,reserved_output,settled) VALUES(?,?,?,?,?,0)",
                       (reference, identity, revision, amounts["input_tokens"], amounts["output_tokens"]))
        return reference

    def settle_request(self, subject, reference, actual_input, actual_output):
        with self.transaction() as db:
            request = self.store.one("SELECT * FROM agent_subagent_model_requests WHERE id=? AND subject=? AND subject_revision=?",
                                     (reference, *subject))
            if not request:
                raise ValueError("找不到模型用量预约")
            if request["settled"]:
                return
            child, record = self._subject(subject)
            spent = settle_counters(json.loads(record["spent"]), "input_tokens", request["reserved_input"], actual_input)
            spent = settle_counters(spent, "output_tokens", request["reserved_output"], actual_output)
            self._save_spent(db, subject, child, spent)
            db.execute("UPDATE agent_subagent_model_requests SET settled=1,actual_input=?,actual_output=? WHERE id=? AND settled=0",
                       (actual_input, actual_output, reference))

    def release_request(self, subject, reference):
        with self.transaction() as db:
            request = self.store.one("SELECT * FROM agent_subagent_model_requests WHERE id=? AND subject=? AND subject_revision=?",
                                     (reference, *subject))
            if not request or request["settled"]:
                return
            child, record = self._subject(subject)
            spent = settle_counters(json.loads(record["spent"]), "model_calls", 1, 0)
            spent = settle_counters(spent, "input_tokens", request["reserved_input"], 0)
            spent = settle_counters(spent, "output_tokens", request["reserved_output"], 0)
            self._save_spent(db, subject, child, spent)
            db.execute("UPDATE agent_subagent_model_requests SET settled=1,actual_input=0,actual_output=0 WHERE id=? AND settled=0",
                       (reference,))

    def transition(self, db, task, changes):
        """Update parent/child lifetime in the same compare-and-swap as task status."""
        status = changes.get("status")
        if not status:
            return
        identity, revision = task["id"], task["revision"]
        if self.child(identity):
            if status in TERMINAL:
                db.execute("UPDATE agent_subagents SET released=1 WHERE id=? AND released=0", (identity,))
            return
        children = [row for row in self.children(task) if not row["released"]]
        if status in TERMINAL or changes.get("revision", revision) != revision:
            for row in children:
                self._invalidate_child(db, row["id"])
        elif status == "paused":
            for row in children:
                if row["status"] == "paused":
                    continue
                db.execute("UPDATE agent_tasks SET status='paused',pending_control=?,updated=? WHERE id=?",
                           (dump({"resume_status": "queued" if row["status"] == "running" else row["status"],
                                  "resume_message": row["message"], "pause_owner": identity}),
                            max(time.time(), math.nextafter(row["updated"], math.inf)), row["id"]))
        elif task["status"] == "paused":
            db.execute("UPDATE agent_tasks SET status=COALESCE(json_extract(pending_control,'$.resume_status'),'queued'),"
                       "due=CASE WHEN json_extract(pending_control,'$.resume_status')='scheduled' THEN due ELSE ? END,"
                       "pending_control=NULL,updated=? WHERE id IN "
                       "(SELECT id FROM agent_subagents WHERE parent_id=? AND parent_revision=? AND released=0) "
                       "AND status='paused' AND json_extract(pending_control,'$.pause_owner')=?",
                       (time.time(), time.time(), identity, revision, identity))

    def _invalidate_child(self, db, identity):
        db.execute("UPDATE agent_tasks SET status='cancelled',revision=revision+1,"
                   "message='父任务修订或授权已变化，停止子代理。',pending_control=NULL,updated=? "
                   "WHERE id=? AND status NOT IN ('completed','failed','cancelled')", (time.time(), identity))
        db.execute("UPDATE agent_subagents SET released=1 WHERE id=? AND released=0", (identity,))

    def invalidate_revoked(self, scope):
        query = ("SELECT s.id FROM agent_subagents s LEFT JOIN agent_tasks t ON t.id=s.parent_id "
                 "WHERE s.released=0 AND (s.scope<>? OR t.id IS NULL OR t.revision<>s.parent_revision OR "
                 "t.status IN ('completed','failed','cancelled'))")
        if self.store.one(query + " LIMIT 1", (dump(scope),)):
            with self.transaction() as db:
                for row in self.store.all(query, (dump(scope),)):
                    self._invalidate_child(db, row["id"])
        self.interrupt_invalid()
        if self.release_context:
            for row in self.store.all("SELECT s.id,s.scope,t.revision,t.status FROM agent_subagents s JOIN agent_tasks t USING(id) "
                                      "WHERE s.released=1 AND s.context_released=0"):
                try:
                    self.release_context(row["id"], json.loads(row["scope"]), 1)
                except Exception as error:
                    log.warning("子代理临时窗口待清理: %s", type(error).__name__)
                else:
                    self.store.execute("UPDATE agent_subagents SET context_released=1 WHERE id=?", (row["id"],))

    def interrupt_invalid(self):
        for identity, running in tuple(self.runtime.active.items()):
            if self.child(identity):
                row = self.store.one("SELECT status FROM agent_tasks WHERE id=?", (identity,))
                if row and row["status"] in TERMINAL | {"paused"} and not running.done():
                    running.cancel()
