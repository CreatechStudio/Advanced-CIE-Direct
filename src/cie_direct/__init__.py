"""入口：不带参数进入交互界面（tui.py）；子命令用于脚本 / 一次性操作。"""

import argparse
from pathlib import Path

import httpx
from rich.markup import escape

from . import tui, updater
from .client import RateLimited
from .entries import parse_candidate_entries
from .paths import DEBUG_DIR, SESSION_FILE
from .tui import (
    console,
    download_statement,
    find_candidates,
    get_client,
    install_update,
    pick_series,
    render_candidate,
)

DISCLAIMER = (
    "免责声明：本程序只是一个兴趣项目，不保证稳定性与可用性，使用后果自负。最终报考结果与考试相关信息以 CIE Direct 或其他官方渠道为准。\n"
    "Disclaimer: This is a hobby project with no guarantee of stability or availability. Use it at your own risk. "
    "For final entry results and exam information, always refer to CIE Direct or other official sources."
)


def series_id_or_pick(cie, series_id: int | None) -> int:
    if series_id:
        return series_id
    s = pick_series(cie)
    if s is None:
        raise SystemExit(0)
    return s.id


# ---- login：登录诊断 ----
def cmd_login(args) -> None:
    cie, reused = get_client()
    print(f"已有会话仍然有效，复用 {SESSION_FILE}" if reused else "登录成功")
    resp = cie.request("GET", "/")
    print(f"落地页: {resp.url}  ({resp.status_code})")
    print("Cookies:")
    for c in cie.http.cookies.jar:
        print(f"  {c.name:14} domain={c.domain:20} {c.value[:24]}...")

    csrf = cie.find_csrf(resp.text)
    print(f"CSRF meta:   {csrf.meta or '无'}")
    print(f"CSRF hidden: {csrf.hidden_inputs or '无'}")
    print(f"CSRF cookie: {csrf.cookies or '无'}")

    DEBUG_DIR.mkdir(exist_ok=True)
    (DEBUG_DIR / "landing.html").write_text(resp.text)
    print(f"落地页 HTML 已存到 {DEBUG_DIR / 'landing.html'}")


# ---- series：考试季列表与详情 ----
def cmd_series(args) -> None:
    cie, _ = get_client()
    for s in cie.list_series(args.types):
        console.rule(f"[bold cyan]{s.name}[/] ({s.id})")
        tui.render_series_details(cie.series_details(s.id))


# ---- entries：考生报考详情 ----
def cmd_entries(args) -> None:
    cie, _ = get_client()
    series_id = series_id_or_pick(cie, args.series_id)
    csv_text = cie.download_entries_csv(series_id)
    if args.save:
        Path(args.save).write_text(csv_text, encoding="utf-8")
        print(f"CSV 已保存到 {args.save}")

    cands = parse_candidate_entries(csv_text)
    print(f"Series {series_id}: {len(cands)} 名考生，{sum(len(c.entries) for c in cands.values())} 条报考")
    for q in args.candidate or []:
        found = find_candidates(cands, q)
        if not found:
            print(f"找不到考生: {q}")
        for c in found:
            render_candidate(c)


# ---- statement：Electronic Statement of Entry（单个考生 PDF）----
def cmd_statement(args) -> None:
    cie, _ = get_client()
    series_id = series_id_or_pick(cie, args.series_id)
    for no in args.candidate:
        download_statement(cie, series_id, no, Path(args.dir).expanduser(),
                           open_it=not args.no_open, printer=args.print)


# ---- update：从 GitHub Releases 更新自己 ----
def cmd_update(args) -> None:
    console.print(f"当前版本 v{updater.current_version()}")
    try:
        with console.status("检查更新..."):
            rel = updater.check()
    except (httpx.HTTPError, updater.UpdateError) as e:
        console.print(f"[red]检查更新失败: {escape(str(e))}[/]")
        raise SystemExit(1) from e
    if rel is None:
        console.print("已是最新版本")
        return
    console.print(f"发现新版本 v{rel.version}  {rel.url}")
    if not args.check and not install_update(rel):
        raise SystemExit(1)


def main() -> None:
    updater.cleanup()
    parser = argparse.ArgumentParser(prog="cie-direct", description="不带子命令时进入交互界面")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {updater.current_version()}")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("login", help="登录并打印 cookie / CSRF 诊断信息")

    p = sub.add_parser("series", help="列出考试季及其详情")
    p.add_argument("--types", default="GQ", choices=["GQ", "PQ"])

    p = sub.add_parser("entries", help="下载报考 CSV，查看指定考生（交互查询请直接运行 cie-direct）")
    p.add_argument("series_id", type=int, nargs="?", help="如 23290；不填则交互选择")
    p.add_argument("-c", "--candidate", action="append", help="考号或姓名关键字，可重复")
    p.add_argument("--save", help="把 CSV 另存到这个路径")

    p = sub.add_parser("statement", aliases=["soe"], help="下载考生的 Electronic Statement of Entry PDF")
    p.add_argument("series_id", type=int, nargs="?", help="如 23290；不填则交互选择")
    p.add_argument("-c", "--candidate", action="append", required=True, help="考号，可重复")
    p.add_argument("--dir", default="~/Downloads", help="保存目录，默认 ~/Downloads")
    p.add_argument("--no-open", action="store_true", help="下载后不自动打开")
    p.add_argument("--print", metavar="PRINTER", help="下载后发送到这台打印机（lpstat -p 查看名称）")

    p = sub.add_parser("update", help="从 GitHub 下载并安装新版本")
    p.add_argument("--check", action="store_true", help="只检查，不安装")

    args = parser.parse_args()
    commands = {
        "login": cmd_login,
        "series": cmd_series,
        "entries": cmd_entries,
        "statement": cmd_statement,
        "soe": cmd_statement,
        "update": cmd_update,
    }
    console.print(DISCLAIMER, style="yellow")
    try:
        if args.cmd != "update":
            tui.offer_update()
        if args.cmd is None:
            tui.run()
        else:
            commands[args.cmd](args)
    except RateLimited as e:
        console.print(f"[red]{escape(str(e))}[/]")
        console.print("操作已中断，请过一会儿再试。批量上传到一半的，重新上传同一个 Excel 会接着处理剩下的差异。")
        raise SystemExit(1) from e
    except KeyboardInterrupt:
        console.print("\n已退出")
