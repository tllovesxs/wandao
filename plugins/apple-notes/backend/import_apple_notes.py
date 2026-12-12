#!/usr/bin/env python3
"""Wandao Provider v1 entry point for local Apple Notes imports."""

import argparse
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from wandao_core.logging import WandaoLogger
from wandao_core.report import finalize_report

from markdown_import import DEFAULT_FOLDER, import_plan, open_export, plan_import, validate_note

PROVIDER = "apple-notes-import"


def default_state_dir():
    data = os.environ.get("WANDAO_PLUGIN_DATA_DIR")
    if data:
        return Path(data) / "imports"
    return Path.home() / "Library/Application Support/wandao/plugin-data/apple-notes/imports"


def run(source, folder, account, *, write=False, state_dir=None, progress=None):
    failures = []
    resource_failures = []
    report = {"totalDocs": 0, "successCount": 0, "importedDocs": 0, "skippedCount": 0,
              "preview": not write, "failures": failures, "resourceFailures": resource_failures}

    def failure(note, reason):
        path = note.relative_path.as_posix()
        failures.append({"path": path, "reason": reason})
        resource_failures.extend(
            {"type": "attachment", "path": path, "resource": ref, "reason": "找不到本地附件或路径不受支持"}
            for ref in note.missing
        )

    def record(note, result, message):
        if result == "failed":
            failure(note, message)
        else:
            report["successCount"] += 1
            report["importedDocs" if result == "saved" else "skippedCount"] += 1
        if progress is not None:
            current = report["successCount"] + len(failures)
            progress(current, report["totalDocs"], f"已处理 {current}/{report['totalDocs']} 条笔记")

    try:
        with open_export(source) as notes:
            planned = plan_import(notes, folder=folder)
            report["totalDocs"] = len(planned)
            if write:
                import_plan(planned, account=account, state_dir=state_dir or default_state_dir(), on_result=record)
            else:
                for note, path in planned:
                    try:
                        validate_note(note, path)
                    except (OSError, ValueError) as error:
                        failure(note, str(error))
                    else:
                        report["successCount"] += 1
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, subprocess.TimeoutExpired) as error:
        failures.append({"path": "", "reason": str(error)})
    report["documentFailureCount"] = len(failures)
    return finalize_report(report, provider=PROVIDER, mode="import")


def main(argv=None):
    command = argparse.ArgumentParser(description="将本地 Markdown 导入苹果备忘录")
    command.add_argument("--source", type=Path, required=True)
    command.add_argument("--folder", default=DEFAULT_FOLDER)
    command.add_argument("--account", default="")
    command.add_argument("--write", action="store_true", help="显式授权写入备忘录")
    args = command.parse_args(argv)
    logger = WandaoLogger(PROVIDER)
    result = run(args.source, args.folder, args.account.strip(), write=args.write, progress=logger.progress)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
