"""Check documented paths and methods against the registered application, offline."""

import re
from collections import defaultdict
from itertools import product

from .markdown import Document

REFERENCE = re.compile(
    r"(?<![\w.}])(?:(?P<methods>(?:GET|PUT|POST|PATCH|DELETE|HEAD|OPTIONS|404)(?:/(?:GET|PUT|POST|PATCH|DELETE|HEAD|OPTIONS))*)\s+)?"
    r"(?P<url>/api/(?:[a-zA-Z0-9._/*-]|\{[\w,-]+\})+)"
)


def expand(path: str):
    """Expand brace lists in route summaries but keep literal parameter names."""
    groups = re.split(r"\{([\w-]+(?:,[\w-]+)+)\}", path)
    choices = [g.split(",") if i % 2 else [g] for i, g in enumerate(groups)]
    for combination in product(*choices):
        yield "".join(combination)


class Routes:
    def __init__(self, routes):
        self.methods = defaultdict(set)
        for path, methods in routes:
            self.methods[path].update(methods)
        self.templates = [(path.split("/"), methods) for path, methods in self.methods.items() if "{" in path]

    def lookup(self, path: str):
        if path in self.methods:
            return self.methods[path]
        if path.endswith("*"):
            return {m for p, ms in self.methods.items() if p.startswith(path[:-1]) for m in ms}
        parts = path.split("/")
        for template, methods in self.templates:
            if len(parts) == len(template) and all(
                value == field or (value and "{" not in value and field.startswith("{"))
                for value, field in zip(parts, template)
            ):
                return methods
        return set()

    def check(self, doc: Document):
        for number, line in doc.lines:
            for match in REFERENCE.finditer(line):
                value = match["url"].rstrip(".")
                if value == "/api/v1" and not match["methods"]:
                    continue
                for route in expand(value):
                    methods = self.lookup(route)
                    if match["methods"] == "404":
                        if methods:
                            yield f"{doc.path}:{number}: retired API is registered {route}"
                    elif not methods:
                        yield f"{doc.path}:{number}: unknown API {route}"
                    elif match["methods"]:
                        for method in match["methods"].split("/"):
                            if method not in methods:
                                yield f"{doc.path}:{number}: invalid method {method} {route} ({sorted(methods)})"


def registered_routes(root):
    from tuber_studio.app.openapi import isolated_contract_app

    with isolated_contract_app(root=root) as app:
        # OpenAPI expands included routers. Callbacks on the app itself can opt out of the schema.
        entries = [(p, {m.upper() for m in ms}) for p, ms in app.openapi()["paths"].items()]
        entries.extend((r.path, r.methods) for r in app.routes if getattr(r, "methods", None))
        return Routes(entries)
