import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from branding import APP_NAME
from sources.files import preview_file
from storage import Archive, BEIJING, Filters


def parser():
    cmd = argparse.ArgumentParser(description=APP_NAME)
    cmd.add_argument("--db", type=Path, help="使用指定的归档数据库")
    actions = cmd.add_subparsers(dest="action")
    load = actions.add_parser("import", help="预览或导入选定的 JSON / JSONL")
    load.add_argument("files", nargs="+", type=Path)
    load.add_argument("--account", default="")
    load.add_argument("--session", default="")
    load.add_argument("--dataset", choices=("messages", "moments"))
    load.add_argument("--confirm", action="store_true", help="确认写入归档")
    for name in ("search", "stats", "export", "summary", "weekly"):
        action = actions.add_parser(name)
        action.add_argument("--dataset", choices=("messages", "moments"), default="messages")
        action.add_argument("--account", default="")
        action.add_argument("--scope", action="append", default=[])
        action.add_argument("--start", default="")
        action.add_argument("--end", default="")
        action.add_argument("--keyword", default="")
        action.add_argument("--kind", default="")
        if name in {"export", "summary", "weekly"}:
            action.add_argument("--out", type=Path, required=True)
        if name == "summary":
            action.add_argument("--model", default="")
            action.add_argument("--provider", choices=("Ollama", "DeepSeek", "千问", "OpenAI", "自定义"), default="Ollama")
            action.add_argument("--base-url", default="", help="自定义 Chat Completions 服务地址")
    context = actions.add_parser("context")
    context.add_argument("ref")
    actions.add_parser("inspect-ui", help="列出微信公开无障碍控件")
    actions.add_parser("list", help="列出会话及朋友圈作者")
    return cmd


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def dispatch(args):
    from services.reports import (ApiSummary, Ollama, coverage, export_records, report_markdown, statistics,
                                  summarize, weekly, write_output)

    if args.action == "inspect-ui":
        from sources.windows import inspect_windows

        emit(inspect_windows())
        return
    if args.action == "import":
        previews = [preview_file(path, args.account, args.dataset, args.session) for path in args.files]
        for preview in previews:
            print(preview.description())
        if args.confirm:
            archive = Archive(args.db)
            for preview in previews:
                print(f"新增 {archive.ingest(preview.dataset, preview.records)} 条")
        return

    archive = Archive(args.db)
    if args.action == "context":
        emit(archive.context(args.ref))
        return
    if args.action == "list":
        emit({key: archive.scopes(key) for key in ("messages", "moments")})
        return
    dataset = "moments" if args.action == "weekly" else args.dataset
    if args.action == "weekly" and not args.start and not args.end:
        today = datetime.now(BEIJING).date()
        args.start = (today - timedelta(days=6)).isoformat()
        args.end = today.isoformat()
    filters = Filters(args.account, tuple(args.scope), args.start, args.end, args.keyword, args.kind)
    rows = archive.query(dataset, filters)
    if args.action == "search":
        emit({"coverage": coverage(rows), "records": rows})
    elif args.action == "stats":
        emit(statistics(rows))
    elif args.action == "export":
        export_records(dataset, rows, args.out)
    else:
        if args.action == "weekly":
            report = weekly(rows)
        else:
            model = (Ollama(args.model) if args.provider == "Ollama"
                     else ApiSummary(args.provider, args.model, args.base_url))
            report = summarize(rows, model)
        write_output(args.out, report_markdown(report) if args.out.suffix.lower() == ".md" else report)
        archive.save_summary(dataset, filters, report["model"], report)


def main():
    if "--smoke-test" in sys.argv[1:]:
        from ui import smoke_test

        return smoke_test(windows="--windows" in sys.argv[1:], ocr="--ocr" in sys.argv[1:])
    cmd = parser()
    args = cmd.parse_args()
    if not args.action:
        from ui import run

        return run(Archive(args.db))
    try:
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding="utf-8")
        dispatch(args)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"操作失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
