"""Repository documentation invariants. Findings have a path and actionable cause."""

import re
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path
from typing import get_args

from .contracts import registered_routes
from .markdown import Document, parse, resolve

ROOT = Path(__file__).resolve().parents[3]
POLICY = tomllib.loads(Path(__file__).with_name("policy.toml").read_text("utf-8"))


def matches(path, globs):
    return any(fnmatchcase(path, pattern) for pattern in globs)


def check_plan(doc, evidence, overview_headers=()):
    checked = set()
    status_table = False
    for line, section, row in doc.rows:
        if line in doc.headers:
            status_table = row[0] not in overview_headers
            if status_table and row[1:2] != ["状态"]:
                yield f"{doc.path}:{line}: missing 状态 column"
            continue
        if not status_table:
            continue
        key = (section, row[0])
        if key in checked:
            yield f"{doc.path}:{line}: duplicate work item {row[0]}"
        checked.add(key)
        if len(row) < 4 or not row[0] or not all(row[2:]):
            yield f"{doc.path}:{line}: work item requires scope and next verification"
            continue
        status = row[1]
        if status not in {"待开发", "开发中", "待实测", "持续复验", "受阻"}:
            yield f"{doc.path}:{line}: invalid status {status!r}, retire completed items"
        if status in {"待实测", "持续复验"} and line not in evidence:
            yield f"{doc.path}:{line}: {status} requires linked implementation, tests or results"
        if status == "待开发" and line in evidence:
            yield f"{doc.path}:{line}: implementation evidence for 待开发, split delivered and remaining scope"
    if not checked:
        yield f"{doc.path}: no tracked work items"


def check_handoff(doc, sections):
    if [title for level, title in doc.headings if level == "h2"] != sections or sum(
        level == "h1" for level, _ in doc.headings
    ) != 1:
        yield f"{doc.path}: keep one handoff with the configured sections, move old runs to evidence"


def check_domains(doc, expected, heading):
    actual = {
        name
        for _, section, row in doc.rows
        if section == heading
        for name in re.findall(r"`([a-z0-9_]+)`", row[0])
    }
    if diff := actual ^ set(expected):
        yield f"{doc.path}: PluginDomain table differs {sorted(diff)}"


def check_skills(root, files, policy):
    needed = {policy["review"]["skill"]}
    for rule in policy["rule"]:
        needed.update(rule.get("skills", []))
    for name in sorted(needed):
        filename = f".agents/skills/{name}/SKILL.md"
        if filename not in files:
            yield f"{filename}: missing routed skill"
            continue
        header = (root / filename).read_text("utf-8-sig").split("---", 2)
        if (
            len(header) < 3
            or header[0]
            or not (
                re.search(rf"^name: +{re.escape(name)} *$", header[1], re.M)
                and re.search(r"^description: +\S", header[1], re.M)
            )
        ):
            yield f"{filename}: expected matching skill name and description"
    for group in [policy["review"], *policy["rule"]]:
        for owner in group["owners"]:
            if owner not in files:
                yield f"{owner}: missing review target"


def check(root: Path, files: set[str], routes, domains, policy=POLICY):
    config = policy["documents"]
    docs: dict[str, Document] = {}
    for path in sorted(files):
        if matches(path, config["roots"]):
            docs[path] = parse(path, (root / path).read_text("utf-8-sig"))
    for path in (config["index"], config["handoff"], config["architecture"], *config["plans"]):
        if path not in docs:
            yield f"{path}: missing required document"
    yield from check_skills(root, files, policy)
    indexed = set()
    dirs = {d.as_posix() for path in files for d in Path(path).parents}
    for path, doc in list(docs.items()):
        evidence = set()
        for number, url in doc.links:
            link = resolve(path, url)
            if link is None:
                continue
            target, anchor = link
            if target not in files and target not in dirs:
                yield f"{path}:{number}: bad local link {url}"
                continue
            if path == config["index"]:
                indexed.add(target)
            if matches(target, config["evidence"]):
                evidence.add(number)
            if anchor and target.endswith(".md"):
                if target not in docs:
                    docs[target] = parse(target, (root / target).read_text("utf-8-sig"))
                if anchor not in docs[target].anchors:
                    yield f"{path}:{number}: missing heading {url}"
        if not matches(path, config["historical"]):
            yield from routes.check(doc)
        if path in config["plans"]:
            yield from check_plan(doc, evidence, config["overview_headers"])
        if path == config["handoff"]:
            yield from check_handoff(doc, config["sections"])
        if path == config["architecture"]:
            yield from check_domains(doc, domains, config["domains_heading"])
    base = str(Path(config["index"]).parent) + "/"
    for path in sorted(docs.keys() - indexed - {config["index"]}):
        if path.startswith(base) and matches(path, config["roots"]):
            yield f"{path}: add a link in {config['index']}"


def validate(root, files):
    from tuber_studio.core.plugins import PluginDomain

    return list(check(root, files, registered_routes(root), get_args(PluginDomain)))
