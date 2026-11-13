"""Import-safe launcher. Capture and model calls require explicit UI actions."""

import argparse
import sys

from otsc.settings import DEFAULT_CODEX_EFFORT, DEFAULT_CODEX_MODEL, DEFAULT_CODEX_TIER


def main():
    parser = argparse.ArgumentParser(description="Over The Shoulder Coder — one task, useful assistance")
    parser.add_argument("--demo", action="store_true", help="Synthetic replay; no capture, API keys, or model calls")
    parser.add_argument("--design-demo", action="store_true", help="Start the synthetic system-design example")
    parser.add_argument("--smoke-test", metavar="OUTPUT_DIR", help="Exercise native views with synthetic data and exit")
    parser.add_argument("--practice", nargs="?", const="flights", metavar="DECK_ID",
                        help="Open a bundled or local practice deck, paused; default: flights")
    parser.add_argument("--setup", metavar="SETUP_ID", help="Load a saved live-task setup, paused")
    parser.add_argument("--recovery-fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--recovery-directory", help=argparse.SUPPRESS)
    parser.add_argument("--recover-session", action="store_true", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command")
    evaluate = commands.add_parser("eval", help="Run task-specific evaluations; live inference is explicit")
    evaluation_mode = evaluate.add_mutually_exclusive_group()
    evaluation_mode.add_argument("--live", action="store_true")
    evaluation_mode.add_argument(
        "--replay", metavar="RUN_DIRECTORY", help="Recheck recorded development outputs; preserve the original run"
    )
    evaluate.add_argument("--split", choices=["development", "holdout", "all"], default="development")
    evaluate.add_argument("--limit", type=int)
    evaluate.add_argument("--cases", help="Comma-separated case IDs within the selected split")
    evaluate.add_argument("--inspection", action="store_true")
    evaluate.add_argument("--no-judge", action="store_true")
    evaluate.add_argument("--model", default=DEFAULT_CODEX_MODEL)
    evaluate.add_argument("--reasoning", default=DEFAULT_CODEX_EFFORT, help="Generator reasoning effort")
    speed = evaluate.add_mutually_exclusive_group()
    speed.add_argument("--tier", choices=("default", "priority", "ultrafast"), help=f"Codex generation tier (default: {DEFAULT_CODEX_TIER})")
    speed.add_argument("--fast", action=argparse.BooleanOptionalAction, default=None, help="Select priority or standard processing")
    evaluate.add_argument("--judge-model", default=DEFAULT_CODEX_MODEL)
    evaluate.add_argument("--output")
    evaluate.add_argument("--reference-check", help="Reuse a compatible saved judge reference check")
    operations = commands.add_parser("ops", help="Inspect local operational metadata")
    operations.add_argument("--output")
    operations.add_argument("--recovery-exercise", action="store_true")
    release = commands.add_parser("export-source", help="Prepare a clean source review archive without publishing")
    release.add_argument("--output")
    setup_import = commands.add_parser("import-setup", help="Install context and model settings from a recorded benchmark")
    setup_import.add_argument("directory")
    setup_import.add_argument("--id", required=True)
    setup_import.add_argument("--title", required=True)
    args = parser.parse_args()
    if args.setup and args.practice:
        parser.error("Choose a live task setup or a practice deck")
    if args.command == "import-setup":
        import json

        from otsc.task_setup import save_setup, setup_from_benchmark

        try:
            setup = setup_from_benchmark(args.directory, identity=args.id, title=args.title)
            path = save_setup(setup)
        except (OSError, ValueError, KeyError) as error:
            parser.error(str(error))
        print(json.dumps({"id": setup.id, "path": str(path), "context_hash": setup.context_hash}))
        return
    if args.command == "eval":
        import json
        from pathlib import Path

        from evals.runner import run_live, validate_corpus

        if args.replay:
            if not args.reference_check or not args.output:
                parser.error("--replay requires --reference-check and a new --output directory")
            from evals.replay import replay_run

            reference = json.loads(Path(args.reference_check).read_text())
            run, path = replay_run(args.replay, args.output, reference)
            print(json.dumps({"report": str(path), **run["summary"]}))
        elif args.live:
            if args.limit is not None and args.limit <= 0:
                parser.error("--limit must be positive")
            reference = json.loads(Path(args.reference_check).read_text()) if args.reference_check else None
            run_live(
                split=args.split,
                limit=args.limit,
                inspection=args.inspection,
                judge=not args.no_judge,
                model=args.model,
                reasoning=args.reasoning,
                fast_mode=args.fast is not False and args.tier != "default",
                fast_tier="ultrafast" if args.tier == "ultrafast" else DEFAULT_CODEX_TIER,
                judge_model=args.judge_model,
                output=args.output,
                reference_check=reference,
                case_ids=args.cases.split(",") if args.cases else None,
            )
        else:
            print(json.dumps({"corpus_valid": True, **validate_corpus(), "live_inference": False}, indent=2))
        return
    if args.command == "ops":
        import json

        from otsc.operations import recovery_exercise, report

        if args.recovery_exercise:
            from otsc.privacy import app_directory

            print(json.dumps(recovery_exercise(args.output or app_directory() / "recovery-exercise"), indent=2))
        else:
            print(json.dumps(report(output=args.output), indent=2))
        return
    if args.command == "export-source":
        from otsc.release import export_source

        print(export_source(args.output))
        return
    if sys.platform != "darwin":
        parser.error("The desktop app requires macOS. Core tests can run on other platforms.")
    if not (args.demo or args.design_demo or args.smoke_test) and args.recovery_fd is None:
        from otsc.settings import load_settings

        try:
            recovery_enabled = load_settings().recover_stalls
        except (OSError, ValueError):
            recovery_enabled = False  # The existing settings UI reports the load error.
        if recovery_enabled:
            from otsc.recovery import supervise

            raise SystemExit(supervise(sys.argv[1:]))
    from otsc.app import run

    run(args)


if __name__ == "__main__":
    main()
