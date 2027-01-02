"""Command line interface for xiaomai."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .backup import create_backup, restore_backup
from .capacity import format_capacity_report
from .domain import init_instance, read_lock, verify_instance
from .errors import XiaomaiError
from .evaluation import (
    compare_reports,
    evaluate_runtime,
    load_eval_report,
    load_eval_set,
    save_eval_report,
)
from .evolution import EvolutionReport, preview_text, snapshot_ids
from .ledger import Ledger
from .paths import InstancePaths
from .runtime import Runtime
from .server import WebhookServer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xiaomai",
        description="小麦：领域锁定、有界自我进化的智能体框架",
    )
    parser.add_argument(
        "--home",
        default=os.environ.get("XIAOMAI_HOME") or "~/.xiaomai",
        help="实例目录（默认 $XIAOMAI_HOME 或 ~/.xiaomai）",
    )
    parser.add_argument("--version", action="version", version=f"xiaomai {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    init_parser = sub.add_parser("init", help="初始化并锁定领域（只做一次）")
    init_parser.add_argument("--domain", required=True, help="领域宪章 TOML 文件路径")
    init_parser.set_defaults(func=_cmd_init)

    verify_parser = sub.add_parser("verify", help="校验领域锁与账本哈希链")
    verify_parser.set_defaults(func=_cmd_verify)

    status_parser = sub.add_parser("status", help="只读汇总实例状态")
    status_parser.set_defaults(func=_cmd_status)

    chat_parser = sub.add_parser("chat", help="单次对话")
    chat_parser.add_argument("text", nargs="+", help="用户消息")
    chat_parser.add_argument("--session", default="cli:local", help="会话 ID（默认 cli:local）")
    chat_parser.set_defaults(func=_cmd_chat)

    evolve_parser = sub.add_parser("evolve", help="运行一轮自我进化，或回滚到快照")
    evolve_parser.add_argument("--session", help="只处理指定会话")
    evolve_parser.add_argument("--dry-run", action="store_true", help="只校验并报告，不写入")
    evolve_parser.add_argument(
        "--eval-set",
        metavar="JSONL",
        help="评测门：用 golden set 比较进化前后的记忆/技能指标，不提升或回退则回滚",
    )
    evolve_parser.add_argument(
        "--eval-answers",
        action="store_true",
        help="评测门同时调用模型检查回答词（默认只跑确定性检索指标）",
    )
    evolve_parser.add_argument("--rollback", metavar="SNAPSHOT_ID", help="回滚到指定快照")
    evolve_parser.set_defaults(func=_cmd_evolve)

    prune_parser = sub.add_parser("prune", help="清理旧快照，只保留最近 N 份")
    prune_parser.add_argument(
        "--keep",
        type=int,
        default=None,
        help="保留最近 N 份快照（默认读取 config.toml 的 snapshot_keep）",
    )
    prune_parser.set_defaults(func=_cmd_prune)

    capacity_parser = sub.add_parser("capacity", help="查看容量、命中统计与淘汰候选")
    capacity_parser.add_argument("--json", action="store_true", help="输出 JSON")
    capacity_parser.set_defaults(func=_cmd_capacity)

    eval_parser = sub.add_parser("eval", help="用 golden set 离线评测记忆召回、技能与回答")
    eval_parser.add_argument("--set", required=True, help="评测集 JSONL 文件路径")
    eval_parser.add_argument("--top-k", type=int, default=5, help="召回/技能检索条数（1–10）")
    eval_parser.add_argument(
        "--answers",
        action="store_true",
        help="额外调用模型生成回答并检查预期/禁用词（默认只评检索）",
    )
    eval_parser.add_argument("--baseline", help="基线评测报告 JSON，输出逐项差值")
    eval_parser.add_argument("--output", help="评测报告保存路径（默认 evolution/evals/）")
    eval_parser.add_argument("--no-save", action="store_true", help="不保存评测报告")
    eval_parser.add_argument("--json", action="store_true", help="输出 JSON")
    eval_parser.set_defaults(func=_cmd_eval)

    backup_parser = sub.add_parser("backup", help="打包实例备份（tar.gz + SHA-256）")
    backup_parser.add_argument("--output", help="备份文件路径（默认实例目录旁）")
    backup_parser.set_defaults(func=_cmd_backup)

    restore_parser = sub.add_parser("restore", help="从备份恢复到新目录并校验")
    restore_parser.add_argument(
        "--from", dest="archive", required=True, help="备份 tar.gz 文件路径"
    )
    restore_parser.add_argument(
        "--to", help="恢复到的目录（默认使用 --home 指定的实例目录，必须不存在或为空）"
    )
    restore_parser.set_defaults(func=_cmd_restore)

    serve_parser = sub.add_parser("serve", help="启动飞书/微信 webhook 服务")
    serve_parser.set_defaults(func=_cmd_serve)
    return parser


def _cmd_init(args: argparse.Namespace, home: Path) -> int:
    info = init_instance(home, Path(args.domain))
    print(f"已初始化实例：{info['root']}")
    print(f"领域：{info['name']}（{info['slug']}）")
    print(f"领域指纹：{info['domain_hash']}")
    print(f"锁定时间：{info['locked_at']}")
    print("领域已锁定，后续不可修改；换领域请新建实例目录。")
    print("下一步：编辑 config.toml 并设置 XIAOMAI_LLM_API_KEY，然后运行 xiaomai chat 测试。")
    return 0


def _cmd_verify(args: argparse.Namespace, home: Path) -> int:
    genome = verify_instance(home)
    paths = InstancePaths.at(home)
    lock = read_lock(paths)
    count = len(Ledger(paths.ledger).entries())
    print(f"校验通过：领域={genome.name}（{genome.slug}）")
    print(f"领域指纹：{lock['domain_hash']}")
    print(f"锁定时间：{lock['locked_at']} · 账本 {count} 条（哈希链完整）")
    return 0


def _cmd_status(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    try:
        data = runtime.status()
    finally:
        runtime.close()
    domain = data["domain"]
    memory = data["memory"]
    skills = data["skills"]
    ledger = data["ledger"]
    config = data["config"]
    print(f"实例：{data['home']}")
    print(f"领域：{domain['name']}（{domain['slug']}）")
    print(f"领域指纹：{domain['domain_hash']}")
    print(f"锁定时间：{domain['locked_at']}")
    print(
        f"记忆：{memory['entries']} 条 / {memory['chars']} 字（预算 {memory['budget_chars']}）"
        f" · 置顶 {memory['pinned']} · 从未命中 {memory['never_hit']} · 命中 {memory['hits']}"
    )
    names = "、".join(skills["names"]) if skills["names"] else "无"
    print(
        f"技能：{skills['count']}/{skills['max']}（{names}）"
        f" · 从未加载 {skills['never_used']} · 加载 {skills['hits']}"
    )
    print(f"会话：{data['sessions']['count']} 个 · 快照：{data['snapshots']['count']} 份")
    pressure = "接近上限" if data["capacity"]["pressure"] else "正常"
    print(f"容量压力：{pressure}")
    print(f"账本：{ledger['entries']} 条 · 头哈希 {str(ledger['head_hash'])[:16]}…")
    print(f"模型：{config['model']} @ {config['base_url']}")
    auto = "开启" if config["auto_evolve"] else "关闭"
    print(f"自动进化：{auto}（每 {config['every_turns']} 条待处理消息）")
    channels = "、".join(config["channels"]) if config["channels"] else "未启用"
    print(f"渠道：{channels}")
    return 0


def _cmd_chat(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    try:
        reply = runtime.chat(" ".join(args.text), session_id=args.session)
    finally:
        runtime.close()
    print(reply)
    return 0


def _print_gate(gate: dict[str, Any] | None) -> None:
    if not gate:
        return
    passed = bool(gate.get("passed"))
    verdict = "通过" if passed else "未通过，已回滚"
    reason = str(gate.get("reason") or "")
    cases = gate.get("cases")
    suffix = f" · {cases} 条" if cases is not None else ""
    print(f"评测门：{verdict}{suffix}" + (f" · {reason}" if reason else ""))
    comparison = gate.get("comparison")
    if not isinstance(comparison, dict):
        return
    for key, item in comparison.items():
        if not isinstance(item, dict):
            continue
        delta = item.get("delta")
        if delta is None:
            continue
        print(f"  {key}：{item.get('baseline')} → {item.get('current')}（{float(delta):+.3f}）")


def _print_report(report: EvolutionReport, *, dry_run: bool) -> int:
    if report.status == "error":
        print(f"进化失败：{report.message}", file=sys.stderr)
        return 1
    if report.status == "empty":
        print(report.message)
        return 0
    prefix = "（dry-run，不写入）" if dry_run else ""
    print(f"进化{prefix}：校验接受 {len(report.accepted)} 条，拒绝 {len(report.rejected)} 条")
    _print_gate(report.gate)
    if report.rolled_back:
        print("生效变更：0 条（评测门未通过，已回滚）")
    if report.snapshot:
        print(f"快照：{report.snapshot}（回滚：xiaomai evolve --rollback {report.snapshot}）")
    for item in report.accepted:
        label = str(item.get("type", ""))
        target = str(item.get("name") or item.get("id") or "")
        detail = preview_text(str(item.get("text") or item.get("description") or ""))
        suffix = "（已回滚）" if report.rolled_back else ""
        print(f"  + {label} {target} {detail}{suffix}".rstrip())
    for item in report.rejected:
        reasons = "；".join(str(reason) for reason in item.get("reasons", []))
        print(f"  - {item.get('type', '')}：{reasons}")
    return 0


def _cmd_evolve(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    try:
        if args.rollback:
            report = runtime.rollback(args.rollback)
            print(report.message)
            return 0
        report = runtime.evolve(
            session_id=args.session,
            dry_run=args.dry_run,
            eval_set=Path(args.eval_set).expanduser() if args.eval_set else None,
            eval_answers=args.eval_answers,
        )
    finally:
        runtime.close()
    return _print_report(report, dry_run=args.dry_run)


def _cmd_prune(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    try:
        removed = runtime.prune_snapshots(args.keep)
        remaining = len(snapshot_ids(runtime.paths.snapshots_dir))
    finally:
        runtime.close()
    print(f"快照清理完成：删除 {len(removed)} 份，保留 {remaining} 份")
    if removed:
        print("已删除：" + "、".join(removed))
    return 0


def _cmd_capacity(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    try:
        report = runtime.capacity()
    finally:
        runtime.close()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_capacity_report(report))
    return 0


def _format_metric(value: float | None) -> str:
    return "—" if value is None else f"{value:.3f}"


def _print_eval_report(
    report: dict[str, Any],
    *,
    saved: Path | None,
    baseline: dict[str, Any] | None,
    comparison: dict[str, dict[str, float | None]] | None,
) -> None:
    meta = report["meta"]
    metrics = report["metrics"]
    if not isinstance(meta, dict) or not isinstance(metrics, dict):
        raise ValueError("评测报告结构错误")
    answer_label = "是" if meta.get("with_answers") else "否"
    print(
        f"评测集：{meta.get('set')} · {meta.get('cases')} 条 · top_k={meta.get('top_k')}"
        f" · answers={answer_label} · 模型：{meta.get('model')}"
    )
    print(f"实例领域：{meta.get('domain')} · 领域指纹 {str(meta.get('domain_hash'))[:12]}…")
    labels = (
        ("memory_recall", "记忆召回"),
        ("memory_pass_rate", "记忆通过率"),
        ("skill_hit_rate", "技能命中率"),
        ("skill_mrr", "技能 MRR"),
        ("answer_pass_rate", "回答通过率"),
        ("overall_pass_rate", "总体通过率"),
    )
    for key, label in labels:
        value = metrics.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            current: float | None = None
        else:
            current = float(value)
        line = f"{label}：{_format_metric(current)}"
        if comparison is not None:
            item = comparison.get(key, {})
            base = item.get("baseline")
            delta = item.get("delta")
            if delta is None:
                line += f"（基线 {_format_metric(base)}，无可比差值）"
            else:
                line += f"（基线 {_format_metric(base)}，{delta:+.3f}）"
        print(line)
    if baseline is not None and isinstance(baseline.get("meta"), dict):
        base_meta = baseline["meta"]
        if base_meta.get("domain_hash") != meta.get("domain_hash"):
            print("注意：基线与当前实例的领域指纹不同，对比仅作参考。")
    if saved is not None:
        print(f"报告已保存：{saved}")
    cases = report.get("cases", [])
    if isinstance(cases, list):
        failed = [
            item for item in cases if isinstance(item, dict) and item.get("pass") is False
        ]
        if failed:
            print(f"未通过用例：{len(failed)} 条")
            for item in failed:
                memory = item.get("memory", {})
                skill = item.get("skill", {})
                answer = item.get("answer", {})
                details = [
                    f"记忆召回 {_format_metric(memory.get('recall'))}",
                    f"技能排名 {skill.get('rank') or '—'}",
                ]
                if answer.get("missing"):
                    details.append("缺回答词：" + "、".join(answer["missing"]))
                if answer.get("forbidden"):
                    details.append("出现禁用词：" + "、".join(answer["forbidden"]))
                print(f"  - {item.get('id')}：" + "；".join(details))


def _cmd_eval(args: argparse.Namespace, home: Path) -> int:
    set_path = Path(args.set).expanduser()
    cases = load_eval_set(set_path)
    runtime = Runtime.open(home)
    try:
        report = evaluate_runtime(
            runtime,
            cases,
            top_k=args.top_k,
            with_answers=args.answers,
            set_path=set_path,
        )
        saved = None
        if not args.no_save:
            output = Path(args.output).expanduser() if args.output else None
            saved = save_eval_report(runtime.paths, report, output=output)
    finally:
        runtime.close()
    baseline = load_eval_report(Path(args.baseline).expanduser()) if args.baseline else None
    comparison = compare_reports(report, baseline) if baseline is not None else None
    if args.json:
        payload = dict(report)
        if comparison is not None:
            payload["comparison"] = comparison
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    _print_eval_report(report, saved=saved, baseline=baseline, comparison=comparison)
    return 0


def _cmd_backup(args: argparse.Namespace, home: Path) -> int:
    output = Path(args.output).expanduser() if args.output else None
    info = create_backup(home, output)
    print(f"备份完成：{info.archive}")
    print(f"SHA-256：{info.archive_sha256}")
    print(f"文件：{info.files} 个 · 原始大小 {info.bytes} 字节")
    print(f"校验文件：{info.checksum_file}")
    return 0


def _cmd_restore(args: argparse.Namespace, home: Path) -> int:
    destination = Path(args.to).expanduser() if args.to else home
    info = restore_backup(Path(args.archive).expanduser(), destination)
    print(f"恢复完成：{info.dest}")
    print(f"领域：{info.domain}（{info.slug}）")
    print(f"领域指纹：{info.domain_hash}")
    checksum = "通过" if info.checksum_verified else "未提供 .sha256，已做结构与领域锁校验"
    print(f"校验：{checksum}")
    print(f"文件：{info.files} 个")
    return 0


def _cmd_serve(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    server = WebhookServer(runtime)
    try:
        host, port = server.start()
        names = sorted(
            channel.name for channel in [*server.channels.values(), *server.polling_channels]
        )
        routes = "、".join(names) if names else "未启用任何渠道"
        print(f"服务已启动：http://{host}:{port} · 渠道：{routes} · Ctrl-C 停止", flush=True)
        server.wait()
    except KeyboardInterrupt:
        return 130
    finally:
        server.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    home = Path(args.home).expanduser()
    try:
        return int(args.func(args, home))
    except XiaomaiError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
