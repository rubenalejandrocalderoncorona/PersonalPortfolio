import argparse
import codecs
import difflib
import json
import os
import sys
from importlib.metadata import PackageNotFoundError, version

from agent_trace_lint.detectors.cycle import detect_cycle
from agent_trace_lint.detectors.mismatch import ModelLoadError, detect_mismatch
from agent_trace_lint.detectors.repetition import detect_repetition
from agent_trace_lint.spans import TraceFormatError, extract_spans

try:
    __version__ = version("agent-trace-lint")
except PackageNotFoundError:
    __version__ = "unknown"

DETECTORS = {
    "repetition": detect_repetition,
    "mismatch": detect_mismatch,
    "cycle": detect_cycle,
}

DEFAULT_DETECTORS = "repetition,mismatch"


# A stuck agent can loop thousands of times; listing every span would turn one
# finding into a six-figure-character line. --format json keeps the full list.
MAX_SPAN_IDS_SHOWN = 10


def _format_span_ids(span_ids):
    shown = ", ".join(
        "<unknown>" if sid is None else str(sid) for sid in span_ids[:MAX_SPAN_IDS_SHOWN]
    )
    hidden = len(span_ids) - MAX_SPAN_IDS_SHOWN
    if hidden > 0:
        shown += f", ... (+{hidden} more; --format json lists all)"
    return shown


# Model reasoning is often several paragraphs; the first part is enough to
# recognise the step, and --format json carries the whole text.
MAX_REASONING_CHARS = 200


def _quote(name):
    """A tool name in single quotes. A name with a newline or other control
    character is shown escaped, so it can't break the report's layout."""
    text = str(name)
    return f"'{text}'" if text.isprintable() else repr(text)


def _shorten_reasoning(text):
    """(excerpt, suffix): the reasoning cut to MAX_REASONING_CHARS, and a
    marker saying how much was left out ("" if nothing was)."""
    hidden = len(text) - MAX_REASONING_CHARS
    if hidden <= 0:
        return text, ""
    return text[:MAX_REASONING_CHARS], f" ... (+{hidden} more chars; --format json has all)"


def _trace_line(finding, indent):
    """A "trace: <id>" line (with trailing newline), or "" if there's no trace_id."""
    if finding.get("trace_id") is None:
        return ""
    return f"{' ' * indent}trace: {finding['trace_id']}\n"


# Tool-call arguments are an opt-in attribute in the GenAI conventions. When
# they aren't captured every call to a tool compares equal, so the "identical
# calls" claim behind a repetition or cycle finding is unverified.
ARGUMENTS_NOT_RECORDED = "no arguments were recorded in the trace, so these calls may not be identical"


def _arguments_not_recorded(detector_name, finding):
    if detector_name == "repetition":
        return finding["arguments"] is None
    if detector_name == "cycle":
        return any(arguments is None for arguments in finding["arguments"])
    return False


def _format_repetition(finding):
    span_ids = _format_span_ids(finding["span_ids"])
    text = (
        f"  [REPEAT] {_quote(finding['tool_name'])} called {finding['repeat_count']} times in a row\n"
        f"{_trace_line(finding, 11)}"
        f"           spans: {span_ids}"
    )
    if _arguments_not_recorded("repetition", finding):
        text += f"\n           note: {ARGUMENTS_NOT_RECORDED}"
    return text


def _format_mismatch(finding):
    span_ids = _format_span_ids(finding["span_ids"])
    reasoning, cut = _shorten_reasoning(finding["reasoning"])
    return (
        f"  [MISMATCH] {_quote(finding['tool_name'])} looks unrelated to its stated reasoning "
        f"(score: {finding['score']})\n"
        f"           reasoning: {reasoning!r}{cut}\n"
        f"{_trace_line(finding, 11)}"
        f"           spans: {span_ids}\n"
        f"           note: {finding['note']}"
    )


def _format_cycle(finding):
    span_ids = _format_span_ids(finding["span_ids"])
    sequence = " -> ".join(_quote(name) for name in finding["tool_names"])
    total_calls = len(finding["span_ids"])
    text = (
        f"  [CYCLE] {sequence} repeated {finding['repeat_count']} times "
        f"({total_calls} calls)\n"
        f"{_trace_line(finding, 10)}"
        f"          spans: {span_ids}"
    )
    if _arguments_not_recorded("cycle", finding):
        text += f"\n          note: {ARGUMENTS_NOT_RECORDED}"
    return text


FORMATTERS = {
    "repetition": _format_repetition,
    "mismatch": _format_mismatch,
    "cycle": _format_cycle,
}


def _escape_annotation_data(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_annotation_property(text):
    return _escape_annotation_data(text).replace(":", "%3A").replace(",", "%2C")


def _summarize(detector_name, finding):
    """One line describing a finding, for output with no room for multiple lines."""
    span_ids = _format_span_ids(finding["span_ids"])
    if detector_name == "repetition":
        text = f"{_quote(finding['tool_name'])} called {finding['repeat_count']} times in a row"
    elif detector_name == "cycle":
        sequence = " -> ".join(_quote(name) for name in finding["tool_names"])
        text = f"{sequence} repeated {finding['repeat_count']} times ({len(finding['span_ids'])} calls)"
    else:
        reasoning, cut = _shorten_reasoning(finding["reasoning"])
        text = (
            f"{_quote(finding['tool_name'])} looks unrelated to its stated reasoning "
            f"(score {finding['score']}): {reasoning}{cut}"
        )
    if _arguments_not_recorded(detector_name, finding):
        text += f" -- {ARGUMENTS_NOT_RECORDED}"
    where = f"spans: {span_ids}"
    if finding.get("trace_id") is not None:
        where = f"trace: {finding['trace_id']}, {where}"
    return f"{text} ({where})"


def _print_github_annotations(all_results):
    """Print findings as GitHub Actions workflow commands (::error ...)."""
    total = 0
    for path, results in all_results.items():
        for detector_name, findings in results.items():
            for finding in findings:
                total += 1
                properties = [] if path == "-" else [f"file={_escape_annotation_property(path)}"]
                properties.append(f"title={_escape_annotation_property('agent-trace-lint: ' + detector_name)}")
                message = _escape_annotation_data(_summarize(detector_name, finding))
                print(f"::error {','.join(properties)}::{message}")
    if total == 0:
        print("no issues detected")


def _print_report(results):
    total = sum(len(findings) for findings in results.values())
    if total == 0:
        print("no issues detected")
        return

    print(f"found {total} issue(s):\n")
    for detector_name, findings in results.items():
        for finding in findings:
            print(FORMATTERS[detector_name](finding))
            print()


def _parse_json_or_lines(text):
    """Parse one JSON document, or newline-delimited JSON objects.

    The OpenTelemetry Collector's file exporter writes one OTLP export per
    line (.jsonl), which isn't a single valid JSON document. If the whole
    text fails to parse but every non-empty line is a JSON object, return
    those objects as a list; otherwise re-raise the original error.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError as original:
        lines = [line for line in text.splitlines() if line.strip()]
        if len(lines) > 1:
            try:
                records = [json.loads(line) for line in lines]
            except json.JSONDecodeError:
                raise original from None
            if all(isinstance(r, dict) for r in records):
                return records
        raise


def _decode_trace_bytes(data):
    """Decode trace bytes: UTF-16 if it has a BOM (what PowerShell's `>`
    writes), otherwise UTF-8 with an optional BOM. Never the platform's
    default encoding, which would make the same file read differently per
    machine."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def _read_trace_text(path):
    if path != "-":
        with open(path, "rb") as f:
            return _decode_trace_bytes(f.read())
    # Real stdin has a byte buffer; a substituted text stream (tests) may not.
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return _decode_trace_bytes(buffer.read())
    return sys.stdin.read().removeprefix("\ufeff")


def _load_trace(path):
    """Return (trace, None) on success or (None, error message) on failure."""
    try:
        text = _read_trace_text(path)
        if not text.strip():
            # An exporter that died before writing leaves an empty file;
            # "Expecting value: line 1 column 1" doesn't say that.
            source = "stdin" if path == "-" else path
            return None, f"{source} is empty; expected a JSON trace"
        return _parse_json_or_lines(text), None
    except UnicodeDecodeError as exc:
        source = "stdin" if path == "-" else path
        return None, f"could not decode {source} as UTF-8 or UTF-16 ({exc.reason})"
    except FileNotFoundError:
        message = f"trace file not found: {path}"
        if any(char in path for char in "*?["):
            # A shell leaves a glob that matches nothing as literal text.
            message += " (if this is a glob, it matched no files)"
        return None, message
    except IsADirectoryError:
        return None, f"{path} is a directory; pass the trace files inside it, e.g. {path.rstrip('/')}/*.json"
    except OSError as exc:
        return None, f"could not read {path}: {exc.strerror or exc}"
    except json.JSONDecodeError as exc:
        source = "stdin" if path == "-" else path
        return None, f"invalid JSON in {source}: {exc}"


def _unique_paths(paths):
    """Drop repeats of the same file, keeping the first spelling and the order.

    Overlapping globs (`traces/*.json traces/a.json`) or `a.json ./a.json`
    would otherwise check a file twice and print its report twice.
    """
    seen = set()
    unique = []
    for path in paths:
        key = os.path.realpath(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _has_genai_attributes(spans):
    return any(
        str(key).startswith("gen_ai.")
        for span in spans
        for key in (span.get("attributes") or {})
    )


# (flag, attribute on args, default, the detector the flag tunes)
_DETECTOR_OPTIONS = (
    ("--repeat-min", "repeat_min", 2, "repetition"),
    ("--cycle-repeats", "cycle_repeats", 3, "cycle"),
    ("--mismatch-threshold", "mismatch_threshold", 0.3, "mismatch"),
)


def _warn_about_unused_options(args, detector_names):
    """Say so when a flag is changed for a detector that is not running.

    `--cycle-repeats 5` without `--detectors ...,cycle` looks like cycle
    detection is on, but the flag does nothing.
    """
    for flag, attribute, default, detector in _DETECTOR_OPTIONS:
        if getattr(args, attribute) != default and detector not in detector_names:
            print(
                f"warning: {flag} has no effect because the {detector} detector is not "
                f"running (add it with --detectors {','.join(detector_names + [detector])})",
                file=sys.stderr,
            )


def _warn_nothing_checked(message, path, output_format):
    """Warn that a file passed without anything being looked at.

    In GitHub Actions a plain stderr line stays buried in the log of a green
    step, so --format github makes it an annotation instead.
    """
    if output_format != "github":
        print(f"warning: {message}", file=sys.stderr)
        return
    properties = [] if path == "-" else [f"file={_escape_annotation_property(path)}"]
    properties.append("title=agent-trace-lint")
    print(f"::warning {','.join(properties)}::{_escape_annotation_data(message)}")


def _run_check(args):
    trace_paths = args.trace_paths
    if "-" in trace_paths and len(trace_paths) > 1:
        print("error: - (stdin) can't be combined with other trace paths", file=sys.stderr)
        return 2
    trace_paths = _unique_paths(trace_paths)

    # dict.fromkeys drops repeats (--detectors mismatch,mismatch) but keeps order,
    # so a detector, especially the model-backed one, never runs twice.
    detector_names = list(
        dict.fromkeys(name.strip() for name in args.detectors.split(",") if name.strip())
    )
    if not detector_names:
        print("error: no detectors specified", file=sys.stderr)
        return 2

    unknown = [name for name in detector_names if name not in DETECTORS]
    if unknown:
        hints = []
        for name in unknown:
            # Detector names are matched exactly, so "Repetition" and
            # "repetiton" fail; say which one was probably meant.
            close = difflib.get_close_matches(name.lower(), DETECTORS, n=1)
            if close:
                hints.append(f"{name} -> did you mean {close[0]}?")
        hint = f" ({'; '.join(hints)})" if hints else ""
        print(
            f"error: unknown detector(s): {', '.join(unknown)}{hint} (choices: {', '.join(DETECTORS)})",
            file=sys.stderr,
        )
        return 2

    if args.repeat_min < 2:
        print("error: --repeat-min must be at least 2", file=sys.stderr)
        return 2

    if args.cycle_repeats < 2:
        print("error: --cycle-repeats must be at least 2", file=sys.stderr)
        return 2

    if not (-1.0 <= args.mismatch_threshold <= 1.0):
        print(
            "error: --mismatch-threshold must be between -1.0 and 1.0 "
            "(it's a cosine similarity, not a percentage)",
            file=sys.stderr,
        )
        return 2

    _warn_about_unused_options(args, detector_names)

    detector_kwargs = {
        "mismatch": {"threshold": args.mismatch_threshold},
        "repetition": {"n": args.repeat_min},
        "cycle": {"min_repeats": args.cycle_repeats},
    }

    # Worst outcome across files wins: 2 (error) > 1 (findings) > 0 (clean).
    exit_code = 0
    all_results = {}
    for path in trace_paths:
        trace, error = _load_trace(path)
        if error:
            print(f"error: {error}", file=sys.stderr)
            exit_code = 2
            continue

        source = "stdin" if path == "-" else path
        try:
            results = {
                name: DETECTORS[name](trace, **detector_kwargs.get(name, {}))
                for name in detector_names
            }
        except ModelLoadError as exc:
            print(
                f"error: {exc} (use --detectors repetition to skip the mismatch detector)",
                file=sys.stderr,
            )
            return 2
        except (TraceFormatError, TypeError, AttributeError) as exc:
            print(f"error: malformed trace in {source}: {exc}", file=sys.stderr)
            exit_code = 2
            continue

        spans = extract_spans(trace)
        if not spans:
            # An empty export (exporter wrote nothing, wrong file) looks the
            # same as a healthy agent, so say that nothing was checked.
            _warn_nothing_checked(f"no spans found in {source}; nothing was checked", path, args.format)
        elif not _has_genai_attributes(spans):
            # Ordinary HTTP/database spans from an app without GenAI
            # instrumentation would also report "no issues".
            _warn_nothing_checked(
                f"{source} has {len(spans)} span(s) but none carry gen_ai.* "
                "attributes, so there was nothing to check (is GenAI instrumentation on?)",
                path,
                args.format,
            )

        all_results[path] = results
        if any(results.values()):
            exit_code = max(exit_code, 1)

    if args.format == "github":
        _print_github_annotations(all_results)
    elif args.format == "json":
        if len(trace_paths) == 1:
            if all_results:
                print(json.dumps(all_results[trace_paths[0]], indent=2))
        else:
            print(json.dumps(all_results, indent=2))
    else:
        for path, results in all_results.items():
            if len(trace_paths) > 1:
                print(f"== {path} ==")
            _print_report(results)

    if args.exit_zero and exit_code == 1:
        return 0
    return exit_code


def main():
    parser = argparse.ArgumentParser(
        prog="agent-trace-lint",
        description=(
            "Lint OpenTelemetry GenAI traces of AI agents for stuck loops "
            "(repeated tool calls) and steps that don't match the agent's "
            "stated reasoning."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("hello", help="print a message to confirm the tool runs")

    check_parser = subparsers.add_parser(
        "check",
        help="check trace files for repeated calls, loops and mismatched steps",
        epilog=(
            "exit codes: 0 clean, 1 findings reported (0 with --exit-zero), "
            "2 error (bad path, invalid JSON, bad flag value, or the embedding "
            "model failing to load) -- with multiple trace paths, the worst "
            "of these across all of them."
        ),
    )
    check_parser.add_argument(
        "trace_paths",
        nargs="+",
        metavar="trace_path",
        help="path(s) to trace JSON file(s), or - to read a single trace from stdin",
    )
    check_parser.add_argument(
        "--format",
        choices=["text", "json", "github"],
        default="text",
        help=(
            "output format (default: text); github prints GitHub Actions "
            "annotations so findings appear on the workflow run and PR checks"
        ),
    )
    check_parser.add_argument(
        "--detectors",
        default=DEFAULT_DETECTORS,
        help=(
            f"comma-separated list of detectors to run (default: {DEFAULT_DETECTORS}; "
            f"available: {', '.join(DETECTORS)} -- cycle is opt-in because a "
            "legitimate polling loop looks like one)"
        ),
    )
    check_parser.add_argument(
        "--exit-zero",
        action="store_true",
        help=(
            "exit 0 even when findings are reported (report-only mode, for "
            "rolling the linter out without failing builds); errors such as a "
            "bad path or invalid JSON still exit 2"
        ),
    )
    check_parser.add_argument(
        "--repeat-min",
        type=int,
        default=2,
        help=(
            "minimum length of a back-to-back identical tool-call run that "
            "counts as a repetition (default: 2) -- raise it if your agent "
            "legitimately retries a call once or twice before moving on"
        ),
    )
    check_parser.add_argument(
        "--cycle-repeats",
        type=int,
        default=3,
        help=(
            "how many times a short sequence of calls must repeat back to back "
            "for the cycle detector to flag it (default: 3, minimum 2)"
        ),
    )
    check_parser.add_argument(
        "--mismatch-threshold",
        type=float,
        default=0.3,
        help=(
            "cosine similarity below which the mismatch detector flags a step "
            "(default: 0.3) -- lower it to reduce false positives, raise it to "
            "catch more subtle mismatches"
        ),
    )

    # argparse's nargs="+" positional stops consuming trace_paths at the
    # first option it sees, so "check a.json --format json b.json" leaves
    # b.json stranded as an "unrecognized argument" even though it's a
    # perfectly valid trace path. parse_known_args() + manually reclaiming
    # non-flag leftovers lets trace paths and options be freely interleaved.
    args, extras = parser.parse_known_args()

    if args.command == "check":
        stray_flags = [e for e in extras if e != "-" and e.startswith("-")]
        if stray_flags:
            parser.error(f"unrecognized arguments: {' '.join(stray_flags)}")
        args.trace_paths.extend(extras)
    elif extras:
        parser.error(f"unrecognized arguments: {' '.join(extras)}")

    if args.command == "hello":
        print("agent-trace-lint is alive")
    elif args.command == "check":
        sys.exit(_run_check(args))
    else:
        # Exiting 0 here would let a CI step like `agent-trace-lint $ARGS`
        # (with $ARGS empty) pass green without checking anything.
        parser.error("a command is required, e.g. `agent-trace-lint check <trace_path>`")


if __name__ == "__main__":
    main()
