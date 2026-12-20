"""Check current documents, route changes and finalize a review after integrating all contributions."""

import argparse
import json
import subprocess
import sys

from .checks import ROOT, validate
from .hooks import hook
from .review import Snapshot, confirm, files, report, revision, route


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("check")
    actions.add_parser("review").add_argument("--base", required=True, help="Git revision before the work")
    actions.add_parser("confirm").add_argument("ticket")
    actions.add_parser("route").add_argument("paths", nargs="+")
    actions.add_parser("hook")
    args = parser.parse_args()
    try:
        if args.action == "hook":
            print(json.dumps(hook(ROOT, json.load(sys.stdin.buffer))))
        elif args.action == "route":
            skills, owners = route([n.replace("\\", "/").removeprefix("./") for n in args.paths])
            print(json.dumps({"skills": skills, "owners": owners}))
        elif args.action == "confirm":
            confirm(ROOT, args.ticket)
            print("Confirmed review for current tree", args.ticket)
        else:
            if args.action == "review":
                base = revision(ROOT, args.base)
                state = Snapshot.capture(ROOT)
            problems = validate(ROOT, files(ROOT))
            for issue in problems:
                print(issue, file=sys.stderr)
            if problems:
                return 1
            print("Documentation contracts passed")
            if args.action == "review":
                report(ROOT, base, state)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
