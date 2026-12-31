"""Command line interface for xiaomai."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .domain import init_instance, read_lock, verify_instance
from .errors import XiaomaiError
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
    )
    names = "、".join(skills["names"]) if skills["names"] else "无"
    print(f"技能：{skills['count']}/{skills['max']}（{names}）")
    print(f"会话：{data['sessions']['count']} 个")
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


def _print_report(report: EvolutionReport, *, dry_run: bool) -> int:
    if report.status == "error":
        print(f"进化失败：{report.message}", file=sys.stderr)
        return 1
    if report.status == "empty":
        print(report.message)
        return 0
    prefix = "（dry-run，不写入）" if dry_run else ""
    print(f"进化{prefix}：接受 {len(report.accepted)} 条，拒绝 {len(report.rejected)} 条")
    if report.snapshot:
        print(f"快照：{report.snapshot}（回滚：xiaomai evolve --rollback {report.snapshot}）")
    for item in report.accepted:
        label = str(item.get("type", ""))
        target = str(item.get("name") or item.get("id") or "")
        detail = preview_text(str(item.get("text") or item.get("description") or ""))
        print(f"  + {label} {target} {detail}".rstrip())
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
        report = runtime.evolve(session_id=args.session, dry_run=args.dry_run)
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


def _cmd_serve(args: argparse.Namespace, home: Path) -> int:
    runtime = Runtime.open(home)
    server = WebhookServer(runtime)
    try:
        host, port = server.start()
        routes = "、".join(sorted(server.channels)) if server.channels else "未启用任何渠道"
        print(f"服务已启动：http://{host}:{port} · 路由：{routes} · Ctrl-C 停止", flush=True)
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
