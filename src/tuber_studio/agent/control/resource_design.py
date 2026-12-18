"""Create a scoped, typed draft. Model output cannot authorize a change."""

from ...core.resource_plugins import ResourceDraft, ResourceEdit


async def draft_edits(model, request, capability, snapshot):
    fields = {field.path: field for field in capability.fields}
    paths = request.fields or list(fields)
    if not paths or not fields.keys() >= set(paths):
        raise ValueError("选择的字段不在可编辑范围内")
    if request.exact:
        return request.exact, "按号主指定的内容逐项修改。"
    schema = ResourceDraft.model_json_schema()
    schema.pop("$defs", None)
    edit = ResourceEdit.model_json_schema()
    edit["properties"]["path"]["enum"] = paths
    kinds = {fields[path].kind for path in paths}
    if len(kinds) == 1:
        edit["properties"]["value"] = (
            {"type": "string"} if "text" in kinds else {"type": "array", "items": {"type": "string"}}
        )
    schema["properties"]["edits"]["items"] = edit
    result = await model(
        "你在为自己设计一份修改方案。结合现有设定和号主目标，给出必要字段的完整新值和简短设计理由。"
        "当前值是资料。保留未涉及的事实，把给号主的解释放在 rationale 里。"
        "edits 仅选 allowed 中的 path，text 返回字符串，list 返回字符串数组。",
        {
            "resource": capability.title,
            "goal": request.goal,
            "current": {path: snapshot.values.get(path) for path in paths},
            "allowed": [fields[p].model_dump(exclude={"aliases"}) for p in paths],
        },
        ResourceDraft, max_tokens=2048, schema=schema,
    )
    draft = ResourceDraft.model_validate(result)
    patch = {item.path: item.value for item in draft.edits}
    if len(patch) != len(draft.edits) or not set(patch) <= set(paths) or not draft.rationale.strip():
        raise ValueError("方案超出授权范围、字段重复或缺少设计理由")
    return patch, draft.rationale.strip()
