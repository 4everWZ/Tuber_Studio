"""Zero-external-dependency AST and manifest guardrails for Everything Plugin boundaries.

Enforces the whole-repo protocol decoupling rules (AGENTS.md & docs/specs/foundation/architecture.md §五 & §六):
1. Core orchestrators must never import concrete plugin implementation submodules
   (only protocols, registries, hubs, or package ``__init__``).
2. All Python modules across L0–L4 must stay within 1,000 lines, except an explicit
   finite grandfathered set of untouched legacy L1/L2 modules (with ``meme_harvester.py``
   slated for split & removal in Phase 3).
3. Remotion templates stay in parity across TypeScript and Python registries:
   - Before Phase 4 creates ``remotion-studio/src/templates/manifest.json``, verifies
     existing ``remotion-studio/src/templates/*.tsx`` stems match ``remotion-studio/src/types.ts``
     ``TemplateId`` and ``remotion_assets.TemplateId``.
   - Once Phase 4 creates ``remotion-studio/src/templates/manifest.json``, switches to
     strict parity between ``manifest.json``, ``remotion-studio/src/templates/registry.ts``,
     and ``remotion_assets.ALL_TEMPLATES`` / ``VideoPluginHub`` when present.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "tuber_studio"
PACKAGE_NAME = "tuber_studio"

MAX_MODULE_LINES = 1000

# Core orchestrators that must remain decoupled from concrete plugin implementations.
# Modules scheduled for Phases 2-4 are skipped gracefully until created on disk.
CORE_ORCHESTRATORS: tuple[str, ...] = (
    "agent/agenda/service.py",
    "agent/agenda/planning.py",
    "agent/heartbeat/service.py",
    "agent/heartbeat/digest.py",
    "agent/heartbeat/observation_hook.py",
    "operations/channels/dynamics/evaluator.py",
    "operations/channels/dynamics/attachments.py",
    "operations/channels/attachments/images.py",
    "persona/assets/visual_director.py",
    "persona/assets/harvester/kernel.py",
    "agent/skills/remotion_planner.py",
    "agent/skills/remotion_sources.py",
    "agent/skills/remotion_project.py",
    "agent/skills/remotion_publication.py",
    "agent/skills/remotion_video.py",
    "agent/skills/remotion_audio_qc.py",
    "agent/skills/creation/service.py",
    "agent/skills/creation/feedback.py",
    "agent/skills/creation/experiments.py",
    "agent/skills/video_activity.py",
    "live/replay/service.py",
    "live/replay/capture.py",
    "live/replay/clips.py",
)

# Package prefixes whose concrete implementation submodules (<prefix>.<impl>) must not
# be imported by core orchestrators. Only registries/protocols/hubs/__init__ are allowed.
CONCRETE_PLUGIN_PACKAGE_PREFIXES: tuple[str, ...] = (
    f"{PACKAGE_NAME}.agent.observations",
    f"{PACKAGE_NAME}.persona.assets.harvester.sources",
    f"{PACKAGE_NAME}.infra.media.image_backends",
    f"{PACKAGE_NAME}.agent.skills.video_plugins.showcase",
)

ALLOWED_PLUGIN_LEAF_MODULES: frozenset[str] = frozenset(
    {
        "__init__",
        "registry",
        "hub",
        "protocol",
        "protocols",
    }
)

# Explicit finite grandfathered allowlist for untouched pre-existing legacy L1/L2 modules > 1,000 lines.
# Never add new entries; split any grandfathered module when touched.
GRANDFATHERED_OVERSIZED_MODULES: frozenset[str] = frozenset(
    {
        "infra/platforms/bilibili/browsing.py",  # 1,868 lines (legacy L1)
        "infra/platforms/bilibili/client.py",  # 1,161 lines (legacy L1)
        "persona/memory/fts_index.py",  # 1,490 lines (legacy L2)
        "persona/memory/unified.py",  # 1,022 lines (legacy L2)
    }
)

_TS_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_TS_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_TS_STRING_LITERAL_RE = re.compile(r"""["']([A-Za-z][A-Za-z0-9_-]*)["']""")
_TS_TEMPLATE_ID_BLOCK_RE = re.compile(r"export\s+type\s+TemplateId\s*=\s*([^;]+);", re.DOTALL)
_TS_EXPORT_CONST_OBJECT_RE = re.compile(r"export\s+const\s+\w+[^=]*=\s*\{", re.DOTALL)


def _discover_python_tree(
    src_pkg: Path,
    package_name: str = PACKAGE_NAME,
) -> tuple[set[str], set[str]]:
    known_modules: set[str] = set()
    known_dirs: set[str] = {package_name}
    if not src_pkg.is_dir():
        return known_modules, known_dirs

    for path in sorted(src_pkg.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        parts = list(path.relative_to(src_pkg).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        known_modules.add(".".join([package_name, *parts]))

    for directory in sorted(src_pkg.rglob("*")):
        if directory.is_dir() and "__pycache__" not in directory.parts:
            known_dirs.add(".".join([package_name, *directory.relative_to(src_pkg).parts]))

    return known_modules, known_dirs


def _resolve_import_from_targets(
    source_module: str,
    is_pkg_init: bool,
    node: ast.ImportFrom,
    known_modules: set[str],
    known_dirs: set[str],
    package_name: str = PACKAGE_NAME,
) -> list[str]:
    pkg_parts = source_module.split(".") if is_pkg_init else source_module.split(".")[:-1]
    mod = node.module or ""

    if node.level > 0:
        up = node.level - 1
        if up > len(pkg_parts):
            return []
        base = pkg_parts[: len(pkg_parts) - up]
        full = ".".join((*base, mod) if mod else base)
    else:
        full = mod

    if not (full == package_name or full.startswith(f"{package_name}.")):
        return []

    targets: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            targets.append(full)
            continue
        candidate = f"{full}.{alias.name}" if full else alias.name
        if candidate in known_modules or candidate in known_dirs:
            targets.append(candidate)
        else:
            targets.append(full)
    return targets


def _forbidden_plugin_prefix(target_module: str) -> str | None:
    for module in (
        "agent.skills.video_activity", "live.session.agenda", "operations.agenda",
        "live.replay.extensions", "live.replay.highlights", "infra.media.replay_codec",
        "agent.skills.creation.sources", "agent.skills.creation.factors",
        "infra.platforms.bilibili.video_feedback",
    ):
        if target_module == f"{PACKAGE_NAME}.{module}" or target_module.startswith(f"{PACKAGE_NAME}.{module}."):
            return module
    for prefix in CONCRETE_PLUGIN_PACKAGE_PREFIXES:
        if target_module.startswith(f"{prefix}."):
            remainder = target_module[len(prefix) + 1 :]
            leaf = remainder.split(".", 1)[0]
            if leaf not in ALLOWED_PLUGIN_LEAF_MODULES:
                return prefix
    return None


def check_orchestrator_plugin_imports(
    src_pkg: Path,
    orchestrators: tuple[str, ...] = CORE_ORCHESTRATORS,
) -> list[str]:
    """Verify existing core orchestrators do not import concrete plugin implementation submodules."""
    known_modules, known_dirs = _discover_python_tree(src_pkg)
    violations: list[str] = []

    for rel_path in orchestrators:
        path = src_pkg / rel_path
        if not path.is_file():
            continue

        parts = list(Path(rel_path).with_suffix("").parts)
        is_pkg_init = parts[-1] == "__init__"
        if is_pkg_init:
            parts = parts[:-1]
        source_module = ".".join([PACKAGE_NAME, *parts])

        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [
                    alias.name
                    for alias in node.names
                    if alias.name == PACKAGE_NAME or alias.name.startswith(f"{PACKAGE_NAME}.")
                ]
            elif isinstance(node, ast.ImportFrom):
                targets = _resolve_import_from_targets(
                    source_module,
                    is_pkg_init,
                    node,
                    known_modules,
                    known_dirs,
                )

            for target in targets:
                if _forbidden_plugin_prefix(target) is not None:
                    violations.append(
                        f"{rel_path}:{node.lineno}: core orchestrator must not import concrete plugin "
                        f"implementation `{target}`; depend on registry/hub/protocol instead"
                    )

    return violations


def check_all_module_line_limits(
    src_pkg: Path,
    *,
    max_lines: int = MAX_MODULE_LINES,
    grandfathered: frozenset[str] = GRANDFATHERED_OVERSIZED_MODULES,
) -> list[str]:
    """Enforce <= max_lines across all L0-L4 Python modules, allowing only grandfathered legacy files."""
    if not src_pkg.is_dir():
        return [f"Missing package directory: {src_pkg}"]

    violations: list[str] = []
    for path in sorted(src_pkg.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel_path = path.relative_to(src_pkg).as_posix()
        if rel_path in grandfathered:
            continue
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        if line_count > max_lines:
            violations.append(f"{rel_path}: {line_count} lines (must be <= {max_lines})")

    return violations


def _strip_ts_comments(source: str) -> str:
    without_block = _TS_BLOCK_COMMENT_RE.sub("", source)
    return _TS_LINE_COMMENT_RE.sub("", without_block)


def _extract_balanced_braces(text: str, open_brace_idx: int) -> str | None:
    depth = 0
    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : idx]
    return None


def _extract_ts_registry_ids(registry_path: Path) -> set[str]:
    content = _strip_ts_comments(registry_path.read_text(encoding="utf-8"))
    ids: set[str] = set()

    for match in _TS_EXPORT_CONST_OBJECT_RE.finditer(content):
        body = _extract_balanced_braces(content, match.end() - 1)
        if body is None:
            continue
        # Only parse top-level keys/shorthand entries of the exported registry object.
        depth = 0
        current: list[str] = []
        entries: list[str] = []
        for ch in body:
            if ch in "{[(":
                depth += 1
                current.append(ch)
            elif ch in "}])":
                depth = max(0, depth - 1)
                current.append(ch)
            elif ch == "," and depth == 0:
                entries.append("".join(current).strip())
                current = []
            else:
                current.append(ch)
        if tail := "".join(current).strip():
            entries.append(tail)

        for entry in entries:
            if ":" in entry:
                key = entry.split(":", 1)[0].strip().strip("\"'")
            else:
                key = entry.strip().strip("\"'")
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key):
                ids.add(key)

    if not ids:
        for match in re.finditer(r"""\bid\s*:\s*["']([A-Za-z][A-Za-z0-9_-]*)["']""", content):
            ids.add(match.group(1))

    return ids


def _extract_manifest_ids(manifest_path: Path) -> tuple[set[str], list[str]]:
    errors: list[str] = []
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return set(), [f"{manifest_path.as_posix()}: invalid JSON ({exc})"]

    items: list[object] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("templates"), list):
            items = payload["templates"]
        elif isinstance(payload.get("entries"), list):
            items = payload["entries"]
        elif isinstance(payload.get("templates"), dict):
            items = [{"id": k} for k in payload["templates"]]
        else:
            items = [{"id": k} for k in payload if not str(k).startswith("$")]
    else:
        return set(), [f"{manifest_path.as_posix()}: root JSON value must be list or object"]

    ids: set[str] = set()
    for idx, item in enumerate(items):
        if isinstance(item, str):
            tid = item.strip()
        elif isinstance(item, dict):
            tid = str(item.get("id") or "").strip()
        else:
            errors.append(f"{manifest_path.as_posix()}: entry #{idx} must be object or string")
            continue

        if not tid:
            errors.append(f"{manifest_path.as_posix()}: entry #{idx} is missing a non-empty `id`")
            continue
        if tid in ids:
            errors.append(f"{manifest_path.as_posix()}: duplicate template id `{tid}`")
            continue
        ids.add(tid)

    if not ids and not errors:
        errors.append(f"{manifest_path.as_posix()}: manifest contains zero template entries")
    return ids, errors


def _extract_python_string_collection(py_path: Path, target_names: tuple[str, ...]) -> dict[str, set[str]]:
    """Extract literal string sets from module-level assignments (e.g. ALL_TEMPLATES or TemplateId = Literal[...])."""
    if not py_path.is_file():
        return {}
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: dict[str, set[str]] = {}

    for stmt in tree.body:
        name: str | None = None
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name = stmt.target.id
            value = stmt.value

        if name not in target_names or value is None:
            continue

        if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
            items = {
                elt.value
                for elt in value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            if items:
                found[name] = items
        elif (
            isinstance(value, ast.Subscript)
            and isinstance(value.value, ast.Name)
            and value.value.id == "Literal"
        ):
            slice_node = value.slice
            elts = slice_node.elts if isinstance(slice_node, ast.Tuple) else [slice_node]
            items = {
                elt.value for elt in elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            if items:
                found[name] = items

    return found


def _extract_ts_template_id_union(types_path: Path) -> set[str]:
    if not types_path.is_file():
        return set()
    content = _strip_ts_comments(types_path.read_text(encoding="utf-8"))
    match = _TS_TEMPLATE_ID_BLOCK_RE.search(content)
    if not match:
        return set()
    return set(_TS_STRING_LITERAL_RE.findall(match.group(1)))


def check_remotion_template_parity(repo_root: Path) -> list[str]:
    """Verify Remotion templates stay in sync between TS sources and Python template definitions.

    Before Phase 4 introduces ``remotion-studio/src/templates/manifest.json``, verifies
    that existing ``remotion-studio/src/templates/*.tsx`` stems stay in parity with
    ``remotion-studio/src/types.ts`` ``TemplateId`` and ``remotion_assets.TemplateId``.
    Once ``manifest.json`` is present in Phase 4, enforces strict parity across
    ``manifest.json``, ``registry.ts``, and ``remotion_assets.ALL_TEMPLATES`` /
    ``video_plugins`` when present.
    """
    templates_dir = repo_root / "remotion-studio" / "src" / "templates"
    if not templates_dir.is_dir():
        return [f"Missing Remotion templates directory: {templates_dir}"]

    manifest_path = templates_dir / "manifest.json"
    registry_path = templates_dir / "registry.ts"
    remotion_assets_path = repo_root / "src" / "tuber_studio" / "agent" / "skills" / "remotion_assets.py"
    remotion_planner_path = repo_root / "src" / "tuber_studio" / "agent" / "skills" / "remotion_planner.py"
    video_hub_path = repo_root / "src" / "tuber_studio" / "agent" / "skills" / "video_plugins" / "hub.py"
    video_builtins_path = (
        repo_root / "src" / "tuber_studio" / "agent" / "skills" / "video_plugins" / "builtin_templates.py"
    )

    if manifest_path.is_file():
        manifest_ids, violations = _extract_manifest_ids(manifest_path)
        if not registry_path.is_file():
            violations.append(
                f"Missing {registry_path.relative_to(repo_root).as_posix()} required alongside manifest.json"
            )
            return violations

        registry_ids = _extract_ts_registry_ids(registry_path)
        if not registry_ids:
            violations.append(
                f"{registry_path.relative_to(repo_root).as_posix()}: no registered template ids found"
            )
        elif manifest_ids != registry_ids:
            missing_in_reg = sorted(manifest_ids - registry_ids)
            extra_in_reg = sorted(registry_ids - manifest_ids)
            violations.append(
                "manifest.json vs registry.ts mismatch: "
                f"missing_in_registry={missing_in_reg}, extra_in_registry={extra_in_reg}"
            )

        assets_consts = _extract_python_string_collection(
            remotion_assets_path, ("ALL_TEMPLATES", "TemplateId")
        )
        if "ALL_TEMPLATES" in assets_consts and assets_consts["ALL_TEMPLATES"] != manifest_ids:
            violations.append(
                "manifest.json vs remotion_assets.ALL_TEMPLATES mismatch: "
                f"manifest_only={sorted(manifest_ids - assets_consts['ALL_TEMPLATES'])}, "
                f"python_only={sorted(assets_consts['ALL_TEMPLATES'] - manifest_ids)}"
            )

        for py_candidate, label in (
            (video_hub_path, "video_plugins/hub.py"),
            (video_builtins_path, "video_plugins/builtin_templates.py"),
        ):
            hub_consts = _extract_python_string_collection(
                py_candidate, ("ALL_TEMPLATES", "BUILTIN_TEMPLATE_IDS", "TEMPLATE_IDS")
            )
            for const_name, hub_ids in hub_consts.items():
                if hub_ids != manifest_ids:
                    violations.append(
                        f"manifest.json vs {label}.{const_name} mismatch: "
                        f"manifest_only={sorted(manifest_ids - hub_ids)}, "
                        f"hub_only={sorted(hub_ids - manifest_ids)}"
                    )
        return violations

    # Pre-Phase-4 parity check: TSX template stems <-> types.ts TemplateId <-> remotion_assets.TemplateId
    tsx_stems = {p.stem for p in sorted(templates_dir.glob("*.tsx"))}
    if not tsx_stems:
        return [f"No .tsx template files found in {templates_dir}"]

    violations: list[str] = []
    ts_types_path = repo_root / "remotion-studio" / "src" / "types.ts"
    ts_ids = _extract_ts_template_id_union(ts_types_path)
    if ts_ids != tsx_stems:
        violations.append(
            "remotion-studio templates/*.tsx vs types.ts TemplateId mismatch: "
            f"tsx_only={sorted(tsx_stems - ts_ids)}, types_only={sorted(ts_ids - tsx_stems)}"
        )

    assets_consts = _extract_python_string_collection(remotion_assets_path, ("TemplateId", "ALL_TEMPLATES"))
    py_ids = assets_consts.get("ALL_TEMPLATES") or assets_consts.get("TemplateId") or set()
    if py_ids != tsx_stems:
        violations.append(
            "remotion-studio templates/*.tsx vs remotion_assets.TemplateId mismatch: "
            f"tsx_only={sorted(tsx_stems - py_ids)}, python_only={sorted(py_ids - tsx_stems)}"
        )

    planner_consts = _extract_python_string_collection(remotion_planner_path, ("ALL_TEMPLATES",))
    if "ALL_TEMPLATES" in planner_consts and planner_consts["ALL_TEMPLATES"] != tsx_stems:
        violations.append(
            "remotion-studio templates/*.tsx vs remotion_planner.ALL_TEMPLATES mismatch: "
            f"tsx_only={sorted(tsx_stems - planner_consts['ALL_TEMPLATES'])}, "
            f"planner_only={sorted(planner_consts['ALL_TEMPLATES'] - tsx_stems)}"
        )

    return violations


# ---------------------------------------------------------------------------
# Repository guardrail tests
# ---------------------------------------------------------------------------


def test_core_orchestrators_do_not_import_concrete_plugins():
    violations = check_orchestrator_plugin_imports(SRC_ROOT)
    assert not violations, "Core orchestrator plugin-import violations:\n" + "\n".join(violations)


def test_no_new_oversized_python_modules():
    violations = check_all_module_line_limits(SRC_ROOT)
    assert not violations, "Oversized Python module violations:\n" + "\n".join(violations)


def test_grandfathered_oversized_allowlist_excludes_l0_l3_l4():
    forbidden_prefixes = ("core/", "operations/", "live/", "agent/", "app/")
    bad = [rel for rel in GRANDFATHERED_OVERSIZED_MODULES if rel.startswith(forbidden_prefixes)]
    assert not bad, f"GRANDFATHERED_OVERSIZED_MODULES must only contain legacy L1/L2 files: {bad}"


def test_remotion_does_not_reinterpret_gallery_or_memory_tables():
    for path in (SRC_ROOT / "agent" / "skills").glob("remotion*.py"):
        source = path.read_text(encoding="utf-8")
        assert not re.search(
            r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:meme_assets|meme_grants|memories|observation_items)\b",
            source, re.IGNORECASE,
        ), path.name


def test_remotion_manifest_and_ts_registry_parity_when_present():
    violations = check_remotion_template_parity(REPO_ROOT)
    assert not violations, "Remotion template/manifest parity violations:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# Mock-tree self-tests proving every guardrail catches violations
# ---------------------------------------------------------------------------


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def _build_mock_src_pkg(tmp_path: Path) -> Path:
    _write_files(
        tmp_path,
        {
            "src/tuber_studio/__init__.py": "",
            "src/tuber_studio/agent/observations/__init__.py": "class ObservationHub:\n    pass\n",
            "src/tuber_studio/agent/observations/hub.py": "class ObservationHub:\n    pass\n",
            "src/tuber_studio/agent/observations/registry.py": "class ObservationRegistry:\n    pass\n",
            "src/tuber_studio/agent/observations/ai_feeds.py": "PLUGIN = 1\n",
            "src/tuber_studio/agent/heartbeat/service.py": (
                "from ..observations.hub import ObservationHub\n"
                "from ..observations import ObservationHub as HubAlias\n"
            ),
            "src/tuber_studio/persona/assets/harvester/__init__.py": "",
            "src/tuber_studio/persona/assets/harvester/kernel.py": (
                "from .sources.registry import SourceRegistry\n"
            ),
            "src/tuber_studio/persona/assets/harvester/sources/__init__.py": "",
            "src/tuber_studio/persona/assets/harvester/sources/registry.py": (
                "class SourceRegistry:\n    pass\n"
            ),
            "src/tuber_studio/persona/assets/harvester/sources/bilibili.py": "SOURCE = 1\n",
            "src/tuber_studio/infra/media/image_backends/__init__.py": "",
            "src/tuber_studio/infra/media/image_backends/registry.py": "class ImageRegistry:\n    pass\n",
            "src/tuber_studio/infra/media/image_backends/omni_gateway.py": "BACKEND = 1\n",
            "src/tuber_studio/operations/channels/attachments/images.py": (
                "from ....infra.media.image_backends import registry\n"
            ),
            "src/tuber_studio/agent/skills/video_plugins/__init__.py": "",
            "src/tuber_studio/agent/skills/video_plugins/hub.py": "class VideoPluginHub:\n    pass\n",
            "src/tuber_studio/agent/skills/video_plugins/showcase/__init__.py": "",
            "src/tuber_studio/agent/skills/video_plugins/showcase/title_card.py": "TPL = 1\n",
            "src/tuber_studio/agent/skills/remotion_planner.py": (
                "from .video_plugins.hub import VideoPluginHub\n"
            ),
        },
    )
    return tmp_path / "src" / "tuber_studio"


def test_mock_orchestrator_allows_registries_hubs_and_init(tmp_path):
    src_pkg = _build_mock_src_pkg(tmp_path)
    assert check_orchestrator_plugin_imports(src_pkg) == []


@pytest.mark.parametrize(
    ("rel_path", "bad_import"),
    [
        ("agent/heartbeat/service.py", "from ..observations import ai_feeds\n"),
        ("agent/heartbeat/observation_hook.py", "import tuber_studio.agent.observations.ai_feeds\n"),
        ("persona/assets/harvester/kernel.py", "from .sources import bilibili\n"),
        (
            "operations/channels/dynamics/attachments.py",
            "from ....infra.media.image_backends.omni_gateway import render\n",
        ),
        (
            "persona/assets/visual_director.py",
            "from ...infra.media.image_backends import omni_gateway\n",
        ),
        (
            "agent/skills/remotion_video.py",
            "from .video_plugins.showcase import title_card\n",
        ),
        (
            "agent/skills/remotion_planner.py",
            "import tuber_studio.agent.skills.video_plugins.showcase.title_card\n",
        ),
    ],
)
def test_mock_orchestrator_forbids_concrete_plugin_imports(tmp_path, rel_path, bad_import):
    src_pkg = _build_mock_src_pkg(tmp_path)
    _write_files(src_pkg, {rel_path: bad_import})
    violations = check_orchestrator_plugin_imports(src_pkg)
    assert any(rel_path in msg for msg in violations)


def test_mock_oversized_module_limit_rejects_new_l0_to_l4_god_files(tmp_path):
    src_pkg = _build_mock_src_pkg(tmp_path)
    _write_files(
        src_pkg,
        {
            "core/ok_boundary.py": "x = 1\n" * 1000,
            "core/huge_l0.py": "x = 1\n" * 1001,
            "infra/huge_l1.py": "x = 1\n" * 1001,
            "persona/huge_l2.py": "x = 1\n" * 1001,
            "operations/huge_l3.py": "x = 1\n" * 1001,
            "app/huge_l4.py": "x = 1\n" * 1001,
            "persona/memory/fts_index.py": "x = 1\n" * 1500,
        },
    )
    violations = check_all_module_line_limits(src_pkg)
    assert not any("core/ok_boundary.py" in msg for msg in violations)
    assert not any("persona/memory/fts_index.py" in msg for msg in violations)
    for bad_rel in (
        "core/huge_l0.py",
        "infra/huge_l1.py",
        "persona/huge_l2.py",
        "operations/huge_l3.py",
        "app/huge_l4.py",
    ):
        assert any(bad_rel in msg for msg in violations)


def test_mock_remotion_parity_pre_and_post_manifest(tmp_path):
    pre_root = tmp_path / "pre"
    _write_files(
        pre_root,
        {
            "remotion-studio/src/templates/TitleCard.tsx": "export const TitleCard = () => null;\n",
            "remotion-studio/src/templates/QuoteSpotlight.tsx": "export const QuoteSpotlight = () => null;\n",
            "remotion-studio/src/types.ts": 'export type TemplateId = "TitleCard" | "QuoteSpotlight";\n',
            "src/tuber_studio/agent/skills/remotion_assets.py": (
                'from typing import Literal\nTemplateId = Literal["TitleCard", "QuoteSpotlight"]\n'
            ),
        },
    )
    assert check_remotion_template_parity(pre_root) == []

    _write_files(
        pre_root,
        {
            "remotion-studio/src/templates/ExtraCard.tsx": "export const ExtraCard = () => null;\n",
        },
    )
    assert check_remotion_template_parity(pre_root) != []

    post_root = tmp_path / "post"
    _write_files(
        post_root,
        {
            "remotion-studio/src/templates/manifest.json": json.dumps(
                {"templates": [{"id": "TitleCard"}, {"id": "QuoteSpotlight"}]}
            ),
            "remotion-studio/src/templates/registry.ts": (
                "export const TEMPLATE_REGISTRY = {\n  TitleCard,\n  QuoteSpotlight,\n};\n"
            ),
            "src/tuber_studio/agent/skills/remotion_assets.py": (
                'ALL_TEMPLATES = ("TitleCard", "QuoteSpotlight")\n'
            ),
            "src/tuber_studio/agent/skills/video_plugins/hub.py": (
                'ALL_TEMPLATES = ("TitleCard", "QuoteSpotlight")\n'
            ),
        },
    )
    assert check_remotion_template_parity(post_root) == []

    _write_files(
        post_root,
        {
            "remotion-studio/src/templates/registry.ts": (
                "export const TEMPLATE_REGISTRY = { TitleCard };\n"
            ),
        },
    )
    assert any("manifest.json vs registry.ts" in msg for msg in check_remotion_template_parity(post_root))
