"""One command, with the existing per-operation contracts preserved."""

import argparse
import sys

from . import __version__


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="harness77", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("command", choices=("lint", "format-selection", "lsp", "references", "dependencies", "impact", "compiler-protocol", "extract", "build", "ert-diff",
                                            "run", "run-diff",
                                            "catalog", "form-extract", "form-menu", "print-form", "triage", "visual", "mcp", "md-extract", "md-read",
                                            "md-build", "md-plan", "suite", "history", "handoff", "project-rules",
                                            "behavior-baseline", "accept-patch", "readiness",
                                            "doctor", "stand-init", "tis-check", "tis-upgrade", "project-init", "fixture-render", "fixture-refresh",
                                            "fixture-recover", "connect", "data-plan", "agent", "context", "method-help",
                                            "project-links", "find-example"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command == "lint":
        from .lint77 import main as operation
    elif args.command == "format-selection":
        from .format_selection77 import main as operation
    elif args.command == "agent":
        from .agent77 import main as operation
    elif args.command == "context":
        from .context77 import main as operation
    elif args.command == "method-help":
        from .method_help77 import main as operation
    elif args.command == "project-links":
        from .project_links77 import main as operation
    elif args.command == "find-example":
        from .find_example77 import main as operation
    elif args.command == "lsp":
        from .lsp77 import main as operation
    elif args.command == "references":
        from .references77 import main as operation
    elif args.command == "dependencies":
        from .dependencies77 import main as operation
    elif args.command == "impact":
        from .impact77 import main as operation
    elif args.command == "compiler-protocol":
        from .compiler_protocol77 import main as operation
    elif args.command == "run":
        from .run77 import main as operation
    elif args.command == "run-diff":
        from .run_diff77 import main as operation
    elif args.command == "ert-diff":
        from .ert_diff77 import main as operation
    elif args.command == "suite":
        from .suite77 import main as operation
    elif args.command == "history":
        from .history77 import main as operation
    elif args.command == "handoff":
        from .handoff77 import main as operation
    elif args.command == "project-rules":
        from .project_rules77 import main as operation
    elif args.command == "behavior-baseline":
        from .behavior_baseline77 import main as operation
    elif args.command == "accept-patch":
        from .accept_patch77 import main as operation
    elif args.command == "readiness":
        from .readiness77 import main as operation
    elif args.command == "doctor":
        from .doctor77 import main as operation
    elif args.command == "stand-init":
        from .stand_init77 import main as operation
    elif args.command == "data-plan":
        from .data_plan77 import main as operation
    elif args.command in ("tis-check", "tis-upgrade"):
        from .tis77 import main as tis_main
        return tis_main(args.command, args.arguments)
    elif args.command == "project-init":
        from .project_init77 import main as operation
    elif args.command == "fixture-render":
        from .fixture_render77 import main as operation
    elif args.command in ("fixture-refresh", "fixture-recover"):
        from .fixture_refresh77 import main as fixture_update
        return fixture_update(args.arguments, recovery=args.command == "fixture-recover")
    elif args.command == "connect":
        from .connect77 import main as operation
    elif args.command == "catalog":
        from .catalog77 import main as operation
    elif args.command == "form-extract":
        from .form77 import main as operation
    elif args.command == "form-menu":
        from .form_menu77 import main as operation
    elif args.command == "print-form":
        from .print_forms77 import main as operation
    elif args.command == "triage":
        from .triage77 import main as operation
    elif args.command == "visual":
        from .visual77 import main as operation
    elif args.command == "mcp":
        from .mcp77 import main as operation
    elif args.command in ("md-extract", "md-read", "md-build", "md-plan"):
        from .md77 import main as md_main
        return md_main(args.command, args.arguments)
    else:
        from .artifacts import main as artifact_main
        return artifact_main(args.command, args.arguments)
    return operation(args.arguments)
