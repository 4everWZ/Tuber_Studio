"""Contract examples use synthetic paths and Markdown, without touching any running services."""

import pytest

from tools.ci.doc_guard.checks import check, check_domains, check_handoff, check_plan
from tools.ci.doc_guard.contracts import Routes
from tools.ci.doc_guard.markdown import parse


@pytest.fixture
def routes():
    return Routes(
        [
            ("/api/v1/notes", {"GET", "PUT"}),
            ("/api/v1/notes/{id}/open", {"POST"}),
            ("/api/v1/notes/{id}/close", {"POST"}),
        ]
    )


@pytest.mark.parametrize(
    "valid",
    [
        "`GET/PUT /api/v1/notes`",
        "POST /api/v1/notes/42/close",
        "/api/v1/notes/*",
        "POST /api/v1/notes/{id}/{open,close}",
        "调用 `404 /api/v1/retired`",
        "GET https://example.invalid/api/outside",
        "GET ${EXTERNAL}/api/outside",
    ],
)
def test_valid_paths_methods_and_examples(routes, valid):
    assert not list(routes.check(parse("guide.md", valid)))


@pytest.mark.parametrize(
    "broken",
    [
        "`GET /api/notes`",
        "POST /api/v1/notes",
        "/api/v1/notes/{wrong}/close",
        "GET/POST /api/v1/notes",
        "DELETE /api/v1/notes/42/open",
        "404 /api/v1/notes",
        "POST /api/v1/notes/{id}/{open,absent}",
        "/api/v1/old/*",
    ],
)
def test_stale_endpoints_report_the_example_line(routes, broken):
    failures = list(routes.check(parse("guide.md", f"Example\n\n```sh\n{broken}\n```")))
    assert len(failures) == 1 and failures[0].startswith("guide.md:4:")


def test_markdown_and_policy(tmp_path, routes):
    policy = {
        "documents": dict(
            index="docs/README.md",
            roots=["docs/*.md", "skills/*.md"],
            historical=["docs/design/*"],
            handoff="docs/transfer.md",
            sections=["Today"],
            architecture="docs/spec.md",
            domains_heading="Plugins",
            plans=[],
            evidence=[],
            overview_headers=[],
        ),
        "review": {"skill": "review", "owners": ["docs/spec.md"]},
        "rule": [],
    }
    corpus = {
        "docs/README.md": "[doc](spec.md#中文-test) [transfer](transfer.md) [design](design/a.md)",
        "docs/transfer.md": "# Handoff\n\n## Today\n\n[another][1]\n\n[1]: spec.md#中文-test-1",
        "docs/spec.md": (
            "# 中文 Test\n\n## 中文 Test\n\n## Plugins\n\n| Name |\n|---|\n| `feature` |\n"
            "\n![asset](../icons/a%20b.png)\n\n`[example](missing.md)`\n\n"
            "```md\n[not a link](nowhere.md)\n```"
        ),
        "docs/design/a.md": "Historical GET /api/retired",
        "icons/a b.png": "fixture",
        ".agents/skills/review/SKILL.md": "---\nname: review\ndescription: Check docs\n---\n",
        "skills/reference.md": "[link](../docs/spec.md#plugins)",
    }

    def scan():
        for filename, body in corpus.items():
            p = tmp_path / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        return list(check(tmp_path, set(corpus), routes, ["feature"], policy))

    assert not scan()
    corpus["docs/orphan.md"] = "[escape](../../outside) [wrong case](Spec.md)"
    corpus["skills/reference.md"] += " [lost](../docs/spec.md#missing)"
    corpus["docs/spec.md"] += "\n[bad](../ignored-local.md)"
    (tmp_path / "ignored-local.md").touch()
    del corpus[".agents/skills/review/SKILL.md"]
    policy["rule"].append({"owners": ["docs/missing.md"]})
    failures = scan()
    assert sum("bad local link" in err for err in failures) == 3
    for problem in ["missing heading", "add a link", "missing routed skill", "missing review target"]:
        assert any(problem in err for err in failures)


def test_current_transfer_does_not_accumulate_old_deployment_sections():
    doc = parse("handoff.md", "# Transfer\n\n## Baseline\n\n## Rollback")
    assert not list(check_handoff(doc, ["Baseline", "Rollback"]))
    doc.headings.append(("h2", "Last deployment"))
    assert list(check_handoff(doc, ["Baseline", "Rollback"]))


def test_domains_are_checked_in_their_own_table():
    doc = parse("architecture.md", "## Protocols\n\n| Name |\n|---|\n| `fresh` |\n\nOld `lost`")
    assert not list(check_domains(doc, ["fresh"], "Protocols"))
    assert list(check_domains(doc, ["fresh", "lost"], "Protocols"))


@pytest.mark.parametrize(
    ("status", "evidence", "ok"),
    [
        ("待开发", set(), True),
        ("待开发", {3}, False),
        ("开发中", {3}, True),
        ("已完成", {3}, False),
        ("待实测", set(), False),
        ("持续复验", {3}, True),
    ],
)
def test_plan_separates_evidence_and_unfinished_work(status, evidence, ok):
    table = f"| Scope | 状态 | Work | Verify |\n|---|---|---|---|\n| A | {status} | X | Y |"
    assert bool(list(check_plan(parse("plan.md", table), evidence))) != ok
    assert list(check_plan(parse("plan.md", table.replace("状态", "旧标题")), evidence))
    assert list(check_plan(parse("plan.md", table + "\n| A | 开发中 | X | Y |"), evidence))
