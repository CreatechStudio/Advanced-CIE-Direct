"""交互式终端界面（questionary 菜单 + rich 输出）。

流程：登录 → 选考季（本次会话一直使用，可在菜单里切换）→ 主菜单。
"""

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from zipfile import BadZipFile

import httpx
import questionary
from openpyxl.utils.exceptions import InvalidFileException
from prompt_toolkit.layout import ScrollOffsets
from questionary import Choice
from questionary.prompts.common import InquirerControl
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress
from rich.table import Table

from .catalog import Catalog, options_with_components
from .client import (
    CandidateInfo,
    CIEDirect,
    EntryRef,
    LoginError,
    Series,
    SeriesDetails,
    Syllabus,
)
from .credentials import get_credentials
from .entries import Candidate
from . import updater
from .paths import SESSION_FILE
from .upload import UploadCandidate, make_plan, read_excel

console = Console()


# ---------------------------------------------------------------- 登录 / 考季
def get_client() -> tuple[CIEDirect, bool]:
    """返回 (客户端, 是否复用了旧会话)。会话失效时自动重新登录。"""
    cie = CIEDirect(SESSION_FILE)
    with console.status("检查已保存的会话..."):
        if SESSION_FILE.exists() and cie.is_logged_in():
            return cie, True
    username, password = get_credentials()
    with console.status(f"以 {username} 登录..."):
        try:
            cie.login(username, password)
        except LoginError as e:
            raise SystemExit(f"登录失败: {e}")
    return cie, False


def pick_series(cie: CIEDirect, current: Series | None = None) -> Series | None:
    with console.status("获取考季..."):
        series = cie.list_series("GQ") + cie.list_series("PQ")
    if not series:
        raise SystemExit("没有找到任何考季")
    return questionary.select(
        "选择考季（本次会话都将使用它）",
        choices=[Choice(f"{s.name}  ({s.id})", value=s) for s in series],
        default=next((c for c in series if current and c.id == current.id), None),
    ).ask()


# ---------------------------------------------------------------- 渲染
def render_series_details(d: SeriesDetails) -> None:
    for n in d.notices:
        console.print(f"[bold yellow]! {escape(n)}[/]")
    for title, rows in (("Status", d.status), ("Deadlines and dates", d.deadlines)):
        t = Table(title=title, title_justify="left", show_header=False, expand=True)
        t.add_column(style="bold", no_wrap=True)
        t.add_column()
        for r in rows:
            value = escape(r.text) or "-"
            if r.passed:
                value = f"[dim strike]{value}[/] [dim](已过)[/]"
            t.add_row(escape(r.label), value)
        console.print(t)


def render_candidate(c: Candidate) -> None:
    info = (
        f"性别 {c.gender or '-'}   出生日期 {c.date_of_birth or '-'}   "
        f"英语母语 {c.english_first_lang or '-'}   Private/School {c.private_school or '-'}\n"
        f"National ID {c.national_id or '-'}   中心 {c.centre_no}   "
        f"曾用考号 {c.prev_centre_no or '-'}/{c.prev_candidate_no or '-'}"
    )
    console.print(Panel(escape(info), title=f"[bold]{c.candidate_no}  {escape(c.name)}", title_align="left"))
    t = Table(title=f"报考 ({len(c.entries)})", title_justify="left")
    for col in ("Syllabus", "Option", "名称", "Qualification", "Retake", "Status", "备注"):
        t.add_column(col)
    for e in c.entries:
        status = e.status + (" [red](Withdrawn)[/]" if e.withdrawn else "")
        t.add_row(e.syllabus, e.option, escape(e.syllabus_name), escape(e.qualification),
                  e.retake or "-", status, escape(e.notes))
    console.print(t)


def find_candidates(cands: dict[str, Candidate], query: str) -> list[Candidate]:
    """考号（可不补零）或姓名关键字；也接受补全出来的 "1003  HUANG ZIYIN"。"""
    query = query.strip()
    first = query.split()[0] if query else ""
    if first.isdigit():
        c = cands.get(first.zfill(4))
        return [c] if c else []
    q = query.lower()
    return [c for c in cands.values() if q in c.name.lower()]


def ask_candidate(cands: dict[str, Candidate], message: str) -> Candidate | None:
    """带补全的考生输入；空输入或 Ctrl-C 返回 None。多人匹配时让用户选。"""
    if not cands:  # questionary.autocomplete 不接受空的 choices
        console.print("本考季还没有考生")
        return None
    while True:
        q = questionary.autocomplete(
            f"{message}（考号或姓名，留空回车返回）",
            choices=[f"{c.candidate_no}  {c.name}" for c in cands.values()],
        ).ask()
        if not q or not q.strip():
            return None
        found = find_candidates(cands, q)
        if len(found) == 1:
            return found[0]
        if not found:
            console.print("[red]找不到这个考生[/]")
            continue
        return questionary.select(
            f"匹配到 {len(found)} 人", choices=[Choice(f"{c.candidate_no}  {c.name}", value=c) for c in found]
        ).ask()


# ---------------------------------------------------------------- 考纲 / option 选择
def ensure_catalog(catalog: Catalog) -> None:
    if not catalog.syllabuses:
        with console.status("第一次使用，获取考纲目录（之后缓存在本地）..."):
            catalog.ensure()


def ask_syllabus(catalog: Catalog, message: str = "考纲号") -> Syllabus | None:
    """带补全的考纲输入（考纲号或名称关键字）；空输入或 Ctrl-C 返回 None。"""
    ensure_catalog(catalog)
    choices = [f"{s.code}  {s.name}  ({s.qualification})" for s in catalog.syllabuses.values()]
    while True:
        q = questionary.autocomplete(f"{message}（留空回车返回）", choices=choices).ask()
        if not q or not q.strip():
            return None
        if s := catalog.get(q.split()[0]):
            return s
        hits = [s for s in catalog.syllabuses.values() if q.strip().lower() in s.name.lower()]
        if len(hits) == 1:
            return hits[0]
        console.print("[red]目录里没有这个考纲[/]（考纲有变化时可在报考菜单里刷新考纲目录）")


def option_text(o) -> str:
    """option 代码一行，下面每个 component 缩进一行（菜单里 option 前有 3 格指针，所以缩进 3 + 4）。"""
    return "\n".join([o.code, *(" " * 7 + t for _, t in o.components)])


def option_select(message: str, options: list, extra: tuple[Choice, ...] = ()) -> questionary.Question:
    q = questionary.select(message, choices=[*(Choice(option_text(o), o.code) for o in options), *extra])
    # 光标只在 option 的第一行；列表超出屏幕时多滚几行，让选中的 option 的 component 都看得到
    w = next(w for w in q.application.layout.find_all_windows() if isinstance(w.content, InquirerControl))
    w.scroll_offsets = ScrollOffsets(bottom=max(len(o.components) for o in options))
    return q


def ask_option(catalog: Catalog, syl: Syllabus, current: str | None = None) -> str | None:
    """直接选 option，或勾选 component 由程序找出包含它们的 option。current 为考生现在的 option（不再列出）。"""
    with console.status(f"获取 {syl.code} 的 option..."):
        try:
            options = [o for o in catalog.options(syl.code) if o.code != current]
        except RuntimeError as e:
            console.print(f"[red]{escape(str(e))}[/]")
            return None
    if not options:
        console.print("[red]没有可选的 option[/]")
        return None
    by_component = "__components__"
    while True:
        ans = option_select(
            f"{syl.code} {syl.name} 的 option", options, (Choice("按 component 选...", by_component),),
        ).ask()
        if ans != by_component:
            return ans
        components = dict(sorted({c: t for o in options for c, t in o.components}.items()))
        picked = questionary.checkbox(
            "勾选要考的 component", choices=[Choice(t, c) for c, t in components.items()],
            instruction="（空格勾选，回车确认）",
        ).ask()
        if not picked:
            continue
        hits = options_with_components(options, set(picked))
        if not hits:
            console.print("[red]没有同时包含这些 component 的 option[/]")
            continue
        if len(hits) == 1:
            console.print(f"匹配到 option [bold]{escape(option_text(hits[0]))}[/]")
            return hits[0].code
        return option_select(f"{len(hits)} 个 option 包含这些 component", hits).ask()


def render_entry_refs(title: str, refs: list[EntryRef], catalog: Catalog) -> None:
    t = Table(title=escape(title), title_justify="left")
    for col in ("Syllabus", "名称", "Option", "Status"):
        t.add_column(col)
    for r in sorted(refs, key=lambda r: r.syllabus):
        s = catalog.syllabuses.get(r.syllabus)
        status = r.status + (" [red](Withdrawn)[/]" if r.withdrawn else "")
        t.add_row(r.syllabus, escape(s.name if s else ""), r.option, status)
    if not refs:
        t.add_row("-", "（还没有报考）", "-", "-")
    console.print(t)


def render_blocked(blocked: list[tuple[EntryRef, str]]) -> None:
    if not blocked:
        return
    console.print(f"[bold yellow]{len(blocked)} 条报考已删除、等待提交，程序无法恢复；"
                  "请在 Direct 网页上点 Undo Remove，再重新上传：[/]")
    for ref, want in blocked:
        console.print(f"  {ref.candidate_no} {ref.syllabus} {ref.option}（Excel 里是 {want}）")


# ---------------------------------------------------------------- Statement of Entry
def list_printers() -> list[str]:
    if not shutil.which("lpstat"):  # Windows 没有 CUPS
        return []
    out = subprocess.run(["lpstat", "-p"], capture_output=True, text=True).stdout
    return [line.split()[1] for line in out.splitlines() if line.startswith("printer ")]


def download_statement(
    cie: CIEDirect, series_id: int, candidate_no: str, out_dir: Path,
    open_it: bool = False, printer: str | None = None,
) -> Path | None:
    with console.status(f"生成 {candidate_no} 的 Statement of Entry..."):
        try:
            name, pdf = cie.statement_of_entry_pdf(series_id, candidate_no)
        except (LookupError, RuntimeError) as e:
            console.print(f"[red]失败: {escape(str(e))}[/]")
            return None
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / name
    path.write_bytes(pdf)
    console.print(f"[green]已保存[/] {path}", soft_wrap=True)
    if open_it:
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
    if printer:
        r = subprocess.run(["lp", "-d", printer, str(path)], capture_output=True, text=True)
        if r.returncode == 0:
            console.print(f"[green]已发送到打印机[/] {printer}  {escape(r.stdout.strip())}")
        else:
            console.print(f"[red]打印失败: {escape(r.stderr.strip())}[/]")
    return path


# ---------------------------------------------------------------- 更新
def install_update(rel: updater.Release) -> bool:
    try:
        with Progress(console=console, transient=True) as progress:
            task = progress.add_task(f"下载 v{rel.version}", total=None)
            path = updater.install(rel, lambda done, total: progress.update(task, completed=done, total=total or None))
    except (httpx.HTTPError, updater.UpdateError) as e:
        console.print(f"[red]更新失败: {escape(str(e))}[/]")
        return False
    console.print(f"[green]已更新到 v{rel.version}[/] {path}  重新运行后生效")
    return True


def offer_update() -> None:
    """每次运行时检查新版本（仅打包后的程序），有则询问是否立即更新；检查失败不影响使用。

    非交互运行（输入不是终端，如脚本调用）只提示，不询问。
    """
    if not updater.is_frozen():
        return
    try:
        rel = updater.check(timeout=3)
    except (httpx.HTTPError, updater.UpdateError, ValueError, KeyError):
        return
    if rel is None:
        return
    msg = f"发现新版本 v{rel.version}（当前 v{updater.current_version()}）"
    if not sys.stdin.isatty():
        console.print(f"[yellow]{msg}，运行 cie-direct update 更新[/]")
        return
    if questionary.confirm(f"{msg}，现在更新？").ask():
        if install_update(rel):
            raise SystemExit(0)


# ---------------------------------------------------------------- 主程序
def menu_select(message: str, choices: list[Choice]) -> questionary.Question:
    """带字母快捷键的菜单：按快捷键直接选中执行（questionary 自带的快捷键只移动光标，还要再按回车）。"""
    q = questionary.select(message, choices=choices, use_shortcuts=True, use_jk_keys=False)
    ic = next(c for c in q.application.layout.find_all_controls() if isinstance(c, InquirerControl))
    for i, c in enumerate(ic.choices):
        if c.shortcut_key and not c.disabled:
            @q.application.key_bindings.add(c.shortcut_key, eager=True)
            def _(event, i=i):
                ic.pointed_at, ic.is_answered = i, True
                event.app.exit(result=ic.get_pointed_at().value)
    return q


def submenu(message: str, choices: list[Choice]) -> None:
    """子菜单：Choice 的 value 是要执行的函数；执行完回到本菜单，选「返回」(b) 或 Ctrl-C 回上一级。"""
    while True:
        action = menu_select(message, [*choices, Choice("返回", "back", shortcut_key="b")]).ask()
        if action in (None, "back"):
            return
        action()


@dataclass
class App:
    cie: CIEDirect
    series: Series
    out_dir: Path = Path("~/Downloads").expanduser()
    soe_open: bool = True
    soe_print: bool = False
    printer: str | None = None
    upload_path: str = "~/Downloads/"
    _cands: dict[int, dict[str, Candidate]] = field(default_factory=dict)
    _catalogs: dict[int, Catalog] = field(default_factory=dict)

    def catalog(self) -> Catalog:
        """当前考季的考纲目录（缓存在临时目录的 cie-direct/cache/）。"""
        if self.series.id not in self._catalogs:
            self._catalogs[self.series.id] = Catalog(self.cie, self.series.id)
        return self._catalogs[self.series.id]

    def candidates(self) -> dict[str, Candidate]:
        """当前考季的报考 CSV，本次会话内缓存。"""
        if self.series.id not in self._cands:
            with console.status("下载报考 CSV..."):
                self._cands[self.series.id] = self.cie.candidate_entries(self.series.id)
        return self._cands[self.series.id]

    def run(self) -> None:
        while True:
            console.rule(f"[bold cyan]{escape(self.series.name)}[/] ({self.series.id})")
            action = menu_select("选择操作", [
                Choice("报考", self.entries_menu, shortcut_key="e"),               # Entries
                Choice("考生信息维护", self.candidates_menu, shortcut_key="c"),    # Candidates
                Choice("考季详情", self.view_details, shortcut_key="d"),           # Details
                Choice("切换考季", self.switch_series, shortcut_key="s"),          # Switch
                Choice("刷新报考数据", self.refresh, shortcut_key="r"),            # Refresh
                Choice("退出", "quit", shortcut_key="q"),                          # Quit
            ]).ask()
            if action in (None, "quit"):
                return
            action()

    def entries_menu(self) -> None:
        submenu("报考", [
            Choice("按考生报考（添加 / 改 option / 删除）", self.entries_by_candidate, shortcut_key="a"),  # cAndidate
            Choice("按考纲报考（只添加，含 Excel 批量上传）", self.syllabus_menu, shortcut_key="o"),       # Option
            Choice("查看报考", self.view_entries, shortcut_key="v"),                        # View
            Choice("下载 Statement of Entry（PDF）", self.statement_of_entry, shortcut_key="s"),  # Statement
            Choice("刷新考纲目录", self.refresh_catalog, shortcut_key="c"),                 # Catalog
        ])

    def syllabus_menu(self) -> None:
        submenu("按考纲报考", [
            Choice("选考纲和 option，勾选考生添加", self.add_by_syllabus, shortcut_key="a"),   # Add
            Choice("批量上传 Excel（按考纲 upsert）", self.upload_excel, shortcut_key="u"),   # Upload
        ])

    def refresh_catalog(self) -> None:
        with console.status("重新获取考纲目录..."):
            self.catalog().refresh()
        console.print(f"[green]已更新[/] {len(self.catalog().syllabuses)} 个考纲")

    # ---- 按考生报考 ----
    def entries_by_candidate(self) -> None:
        catalog = self.catalog()
        cands = self.candidates()
        while c := ask_candidate(cands, "给哪个考生报考"):
            with console.status(f"读取 {c.candidate_no} 的报考..."):
                try:
                    cid = self.cie.candidate_id(self.series.id, c.candidate_no)
                except LookupError as e:
                    console.print(f"[red]{escape(str(e))}[/]")
                    continue
            self.edit_candidate_entries(c, cid, catalog)

    def edit_candidate_entries(self, c: Candidate, cid: str, catalog: Catalog) -> None:
        who = f"{c.candidate_no} {c.name}"
        ensure_catalog(catalog)  # 下面的报考表要显示考纲名称
        while True:
            with console.status(f"读取 {c.candidate_no} 的报考..."):
                refs = self.cie.candidate_entry_refs(self.series.id, cid, c.candidate_no)
            render_entry_refs(f"{who} 的报考（Direct 实时）", refs, catalog)
            if not refs:
                console.print("[yellow]Direct 要求考生至少有一条报考，否则要从本考季删除该考生[/]")
            syl = ask_syllabus(catalog, f"{who}：要添加或修改的考纲")
            if syl is None:
                return
            ref = next((r for r in refs if r.syllabus == syl.code), None)
            if ref and ref.withdrawn:
                console.print(f"[yellow]{syl.code} {ref.option} 已删除、等待提交，不能再添加或修改；"
                              "要恢复请在 Direct 网页上点 Undo Remove[/]")
                continue
            try:
                if ref is None:
                    opt = ask_option(catalog, syl)
                    if not opt or not questionary.confirm(
                        f"给 {who} 添加 {syl.code} {syl.name} option {opt}？", default=True).ask():
                        continue
                    with console.status("提交中..."):
                        self.cie.add_candidate_entry(self.series.id, cid, syl, opt)
                    console.print(f"[green]已添加[/] {syl.code} {opt}")
                else:
                    action = questionary.select(f"{who} 已报 {syl.code} option {ref.option}", choices=[
                        Choice("改 option（Amend）", "amend"),
                        Choice("删除这条报考（Remove）", "remove"),
                        Choice("返回", "back"),
                    ]).ask()
                    if action == "amend":
                        opt = ask_option(catalog, syl, current=ref.option)
                        if not opt or not questionary.confirm(
                            f"把 {who} 的 {syl.code} 从 {ref.option} 改成 {opt}？", default=True).ask():
                            continue
                        with console.status("提交中..."):
                            self.cie.amend_candidate_entry(self.series.id, cid, ref.entry_id, opt)
                        console.print(f"[green]已修改[/] {syl.code} {ref.option} → {opt}")
                    elif action == "remove":
                        if not questionary.confirm(
                            f"删除 {who} 的 {syl.code} {syl.name}（{ref.option}）？", default=False).ask():
                            continue
                        with console.status("提交中..."):
                            self.cie.remove_candidate_entry(self.series.id, ref.entry_id)
                        console.print(f"[green]已删除[/] {syl.code}")
                    else:
                        continue
            except (ValueError, RuntimeError) as e:
                console.print(f"[red]失败: {escape(str(e))}[/]")
            self._cands.pop(self.series.id, None)  # 报考 CSV 下次查看时重新下载

    # ---- 按考纲报考 ----
    def add_by_syllabus(self) -> None:
        """Syllabuses > 考纲 > option 的 Add Entries > 勾选考生 > Add Entry。只能添加，不改不删。"""
        catalog = self.catalog()
        syl = ask_syllabus(catalog)
        if syl is None:
            return
        opt = ask_option(catalog, syl)
        if not opt:
            return
        cands = self.candidates()
        with console.status("读取考生和已有报考..."):
            ids = self.cie.candidate_ids(self.series.id)
            refs = self.cie.syllabus_entry_refs(self.series.id, syl.code)
        entered = {r.candidate_no for r in refs}
        withdrawn = sorted(r.candidate_no for r in refs if r.withdrawn)
        if n := len(entered) - len(withdrawn):
            console.print(f"{n} 人已报 {syl.code}，不在下面的列表里（改 option 或删除请用「按考生报考」）")
        if withdrawn:
            console.print(f"[yellow]{len(withdrawn)} 人的 {syl.code} 已删除、等待提交，也不在列表里"
                          f"（要恢复请在 Direct 网页上点 Undo Remove）: {', '.join(withdrawn)}[/]")
        avail = [no for no in sorted(ids) if no not in entered]
        if not avail:
            console.print("没有可添加的考生")
            return
        picked = questionary.checkbox(
            f"给哪些考生报 {syl.code} {opt}",
            choices=[Choice(f"{no}  {cands[no].name if no in cands else ''}", no) for no in avail],
            use_search_filter=True, use_jk_keys=False, instruction="（输入可筛选，空格勾选，回车确认）",
        ).ask()
        if not picked:
            return
        if not questionary.confirm(
            f"给这 {len(picked)} 名考生添加 {syl.code} {syl.name} option {opt}？", default=True).ask():
            return
        with console.status("提交中..."):
            try:
                self.cie.add_syllabus_entries(self.series.id, syl.code, opt, {ids[no] for no in picked})
            except (ValueError, RuntimeError) as e:
                console.print(f"[red]失败: {escape(str(e))}[/]")
                return
            finally:
                self._cands.pop(self.series.id, None)
            after = {r.candidate_no: r.option for r in self.cie.syllabus_entry_refs(self.series.id, syl.code)}
        ok = [no for no in picked if after.get(no) == opt]
        console.print(f"[green]已添加 {len(ok)} 人[/]")
        if failed := sorted(set(picked) - set(ok)):
            console.print(f"[red]没加上: {', '.join(failed)}[/]")

    def upload_excel(self) -> None:
        """读 Excel，按考纲 upsert：Excel 里的考生在所选考纲上的报考改成和 Excel 一致。"""
        path = questionary.path("报考 Excel 文件", default=self.upload_path).ask()
        if not path:
            return
        self.upload_path = path
        try:
            cands, problems = read_excel(Path(path).expanduser())
        except (OSError, ValueError, BadZipFile, InvalidFileException) as e:  # 文件不存在、不是 xlsx、表头不对
            console.print(f"[red]读取失败: {escape(str(e))}[/]")
            return
        console.print(f"Excel: {len(cands)} 名考生，{sum(len(c.entries) for c in cands.values())} 条报考")

        # 1. 考纲号和 option 是否有效
        catalog = self.catalog()
        codes = sorted({s for c in cands.values() for s in c.entries})
        with console.status("核对考纲和 option...") as status:
            catalog.ensure()
            valid: dict[str, set[str]] = {}
            for code in codes:
                if code in catalog.syllabuses:
                    status.update(f"核对 {code} 的 option...")
                    valid[code] = {o.code for o in catalog.options(code)}
        for c in cands.values():
            for syl, opt in list(c.entries.items()):
                if syl not in valid:
                    problems.append(f"{c.candidate_no}：考纲 {syl} 不在本考季的考纲目录里，跳过")
                elif opt not in valid[syl]:
                    problems.append(f"{c.candidate_no}：{syl} 没有 option {opt}（可选 {', '.join(sorted(valid[syl]))}），跳过")
                else:
                    continue
                del c.entries[syl]
        if problems:
            console.print(f"[bold yellow]{len(problems)} 个问题：[/]")
            for p in problems[:40]:
                console.print(f"  {escape(p)}")
            if len(problems) > 40:
                console.print(f"  ……还有 {len(problems) - 40} 个")
            if not questionary.confirm("跳过这些条目继续？", default=False).ask():
                return

        # 2. 考生是否都在 Direct 上
        with console.status("获取 Direct 上的考生列表..."):
            ids = self.cie.candidate_ids(self.series.id)
        missing = [c for no, c in cands.items() if no not in ids]
        if missing:
            ids = self.handle_missing_candidates(missing)
            if ids is None:
                return

        # 3. 选考纲
        desired = {no: c.entries for no, c in cands.items() if no in ids}
        counts: dict[str, int] = {}
        for entries in desired.values():
            for syl in entries:
                counts[syl] = counts.get(syl, 0) + 1
        mode = questionary.select("上传哪些考纲", choices=[
            Choice(f"全部（Excel 里的 {len(counts)} 个考纲，加上 Direct 上已有报考的考纲）", "all"),
            Choice("选择部分考纲", "some"),
        ]).ask()
        if mode is None:
            return
        if mode == "all":
            with console.status("获取已有报考的考纲..."):
                scope = set(counts) | {s.code for s in self.cie.list_syllabuses(self.series.id, -1)}
        else:
            picked = questionary.checkbox("选择考纲", choices=[
                Choice(f"{code}  {catalog.syllabuses[code].name}（{n} 人）", code) for code, n in sorted(counts.items())
            ], instruction="（空格勾选，回车确认）").ask()
            if not picked:
                return
            scope = set(picked)

        # 4. 拉取已有报考，算出差异
        with console.status("拉取已有报考...") as status:
            existing = []
            for code in sorted(scope):
                status.update(f"拉取 {code} 的已有报考...")
                existing += self.cie.syllabus_entry_refs(self.series.id, code)
        plan = make_plan(desired, existing, scope)
        render_blocked(plan.blocked)
        if plan.empty():
            console.print("没有其他需要改动的报考" if plan.blocked
                          else "[green]Direct 上的报考已经和 Excel 一致，不需要改动[/]")
            return
        t = Table(title="将要执行", title_justify="left")
        for col in ("考纲", "名称", "新增", "改 option", "删除"):
            t.add_column(col)
        for code, (a, m, r) in plan.counts().items():
            s = catalog.syllabuses.get(code)
            t.add_row(code, escape(s.name if s else ""), str(a or "-"), str(m or "-"), f"[red]{r}[/]" if r else "-")
        console.print(t)
        console.print(Panel(
            f"这会[bold]覆盖[/] Excel 中 {len(desired)} 名考生在上面这些考纲上的全部现有报考：\n"
            "  · Direct 上有、Excel 里没有的报考会被[bold red]删除[/]\n"
            "  · option 不同的会被改成 Excel 里的 option\n"
            "Excel 里没有的考生不受影响。Retake 不处理。",
            title="[bold red]注意", border_style="red",
        ))
        if not questionary.confirm("确认上传？", default=False).ask():
            console.print("已取消")
            return

        # 5. 执行
        errors: list[str] = []
        total = len(plan.adds) + len(plan.amends) + len(plan.removes)
        with Progress(console=console) as progress:
            task = progress.add_task("上传", total=total)
            for (syl, opt), nos in plan.adds.items():
                progress.update(task, description=f"添加 {syl} {opt}（{len(nos)} 人）")
                try:
                    self.cie.add_syllabus_entries(self.series.id, syl, opt, {ids[no] for no in nos})
                except (ValueError, RuntimeError) as e:
                    errors.append(f"添加 {syl} {opt}: {e}")
                progress.advance(task)
            for ref, opt in plan.amends:
                progress.update(task, description=f"修改 {ref.candidate_no} {ref.syllabus} → {opt}")
                try:
                    self.cie.amend_candidate_entry(self.series.id, ref.candidate_id, ref.entry_id, opt)
                except (ValueError, RuntimeError) as e:
                    errors.append(f"修改 {ref.candidate_no} {ref.syllabus} → {opt}: {e}")
                progress.advance(task)
            for ref in plan.removes:
                progress.update(task, description=f"删除 {ref.candidate_no} {ref.syllabus}")
                try:
                    self.cie.remove_candidate_entry(self.series.id, ref.entry_id)
                except (ValueError, RuntimeError) as e:
                    errors.append(f"删除 {ref.candidate_no} {ref.syllabus}: {e}")
                progress.advance(task)
        self._cands.pop(self.series.id, None)
        for e in errors:
            console.print(f"[red]{escape(e)}[/]")

        # 6. 复核
        with console.status("复核上传结果...") as status:
            existing = []
            for code in sorted(scope):
                status.update(f"复核 {code}...")
                existing += self.cie.syllabus_entry_refs(self.series.id, code)
        left = make_plan(desired, existing, scope)
        render_blocked(left.blocked)
        if left.empty():
            console.print("上传完成，除上面等待提交的报考外，已和 Excel 一致" if left.blocked
                          else "[green]上传完成，Direct 上的报考已和 Excel 一致[/]")
        else:
            console.print("[bold red]上传后仍有不一致：[/]")
            for (syl, opt), nos in left.adds.items():
                console.print(f"  缺少 {syl} {opt}: {', '.join(nos)}")
            for ref, opt in left.amends:
                console.print(f"  {ref.candidate_no} {ref.syllabus} 仍是 {ref.option}（应为 {opt}）")
            for ref in left.removes:
                console.print(f"  {ref.candidate_no} {ref.syllabus} {ref.option} 未删除")

    def handle_missing_candidates(self, missing: list[UploadCandidate]) -> dict[str, str] | None:
        """Excel 里有、Direct 上没有的考生：忽略或创建。返回最新的 {考号: candidateId}；取消返回 None。"""
        t = Table(title=f"{len(missing)} 名考生不在 Direct 上", title_justify="left")
        for col in ("考号", "姓名", "性别", "出生日期", "报考数"):
            t.add_column(col)
        for c in missing[:40]:
            t.add_row(c.candidate_no, escape(c.name), c.gender, c.dob.isoformat() if c.dob else "-", str(len(c.entries)))
        if len(missing) > 40:
            t.add_row("…", f"还有 {len(missing) - 40} 人", "", "", "")
        console.print(t)
        action = questionary.select("怎么处理", choices=[
            Choice("忽略他们，继续上传其他考生", "ignore"),
            Choice("先在 Direct 上创建这些考生（Status: School）", "create"),
            Choice("取消", "cancel"),
        ]).ask()
        if action in (None, "cancel"):
            return None
        if action == "create":
            failed = []
            with Progress(console=console) as progress:
                task = progress.add_task("创建考生", total=len(missing))
                for c in missing:
                    progress.update(task, description=f"创建 {c.candidate_no} {c.name}")
                    try:
                        self.cie.create_candidate(self.series.id, c.info())
                    except (ValueError, RuntimeError) as e:
                        failed.append(f"{c.candidate_no} {c.name}: {e}")
                    progress.advance(task)
            self._cands.pop(self.series.id, None)
            for f in failed:
                console.print(f"[red]创建失败 {escape(f)}[/]")
        with console.status("重新获取考生列表..."):
            ids = self.cie.candidate_ids(self.series.id)
        if still := [c.candidate_no for c in missing if c.candidate_no not in ids]:
            console.print(f"以下 {len(still)} 人不在 Direct 上，本次跳过: {', '.join(still)}")
        return ids

    def candidates_menu(self) -> None:
        submenu("考生信息维护", [
            Choice("添加考生", self.add_candidate, shortcut_key="a"),                       # Add
            Choice("修改考生信息", self.edit_candidate, shortcut_key="e"),                  # Edit
            Choice("删除考生（Remove from Series）", self.remove_candidates, shortcut_key="d"),  # Delete
        ])

    def view_entries(self) -> None:
        cands = self.candidates()
        total = sum(len(c.entries) for c in cands.values())
        console.print(f"{len(cands)} 名考生，{total} 条报考")
        while c := ask_candidate(cands, "查询考生"):
            render_candidate(c)

    def refresh(self) -> None:
        self._cands.pop(self.series.id, None)
        self.candidates()
        console.print("[green]报考数据已刷新[/]")

    def view_details(self) -> None:
        with console.status("获取考季详情..."):
            d = self.cie.series_details(self.series.id)
        render_series_details(d)

    def switch_series(self) -> None:
        s = pick_series(self.cie, self.series)
        if s:
            self.series = s

    def statement_of_entry(self) -> None:
        opts = questionary.checkbox(
            "下载后",
            choices=[
                Choice("自动打开", "open", checked=self.soe_open),
                Choice("自动打印", "print", checked=self.soe_print),
            ],
            instruction="（空格勾选，回车确认）",
        ).ask()
        if opts is None:
            return
        self.soe_open, self.soe_print = "open" in opts, "print" in opts
        if self.soe_print:
            printers = list_printers()
            if not printers:
                console.print("[red]没有找到打印机，本次不打印[/]")
                self.soe_print = False
            elif len(printers) == 1:
                self.printer = printers[0]
            else:
                self.printer = questionary.select(
                    "选择打印机", choices=printers, default=self.printer if self.printer in printers else None
                ).ask()
                self.soe_print = self.printer is not None
            if self.soe_print:
                console.print(f"打印机: [bold]{self.printer}[/]")
        console.print(f"PDF 保存到 {self.out_dir}")

        cands = self.candidates()
        while c := ask_candidate(cands, "Statement of Entry 考生"):
            download_statement(
                self.cie, self.series.id, c.candidate_no, self.out_dir,
                open_it=self.soe_open, printer=self.printer if self.soe_print else None,
            )

    def add_candidate(self) -> None:
        """Create new Candidate：只填考号、姓名、生日、性别，Status 固定 School。"""
        info = ask_candidate_info(self.candidates())
        if info is None:
            return
        render_info_table(f"将在 {self.series.name} 中新建考生", info, extra=[("Status", "School")])
        if not questionary.confirm("提交到 CIE Direct？", default=False).ask():
            console.print("已取消")
            return
        with console.status("提交中..."):
            try:
                result = self.cie.create_candidate(self.series.id, info)
            except (ValueError, RuntimeError) as e:
                console.print(f"[red]失败: {escape(str(e))}[/]")
                return
        self._cands.pop(self.series.id, None)  # 下次查询时重新下载
        console.print(f"[green]已提交[/] {escape(result)}", soft_wrap=True)

    def edit_candidate(self) -> None:
        """考生详情页 > Edit Details：改考号、姓名、生日、性别、曾用中心号/考号，其余字段保持原值。"""
        cands = self.candidates()
        c = ask_candidate(cands, "修改哪个考生")
        if c is None:
            return
        with console.status(f"读取 {c.candidate_no} 的当前信息..."):
            try:
                cid, current = self.cie.get_candidate(self.series.id, c.candidate_no)
            except (LookupError, RuntimeError) as e:
                console.print(f"[red]失败: {escape(str(e))}[/]")
                return
        info = ask_candidate_info(cands, current)
        if info is None:
            return
        if info == current:
            console.print("没有改动")
            return
        render_info_table(f"修改 {current.candidate_no} {current.name}", info, old=current)
        if not questionary.confirm("提交修改？", default=False).ask():
            console.print("已取消")
            return
        with console.status("提交中..."):
            try:
                result = self.cie.edit_candidate(self.series.id, cid, info)
            except (ValueError, RuntimeError) as e:
                console.print(f"[red]失败: {escape(str(e))}[/]")
                return
        self._cands.pop(self.series.id, None)
        console.print(f"[green]已修改[/] {escape(result)}", soft_wrap=True)

    def remove_candidates(self) -> None:
        """Candidates 列表勾选考生 > Remove from Series：考生连同其全部报考从本考季删除。"""
        cands = self.candidates()
        selected: list[Candidate] = []
        while c := ask_candidate(cands, f"要删除的考生（已选 {len(selected)} 人）"):
            if c in selected:
                console.print("已经选过了")
            else:
                selected.append(c)
                console.print(f"已选 {c.candidate_no} {escape(c.name)}（{len(c.entries)} 条报考）")
        if not selected:
            return
        t = Table(title=f"将从 {escape(self.series.name)} 中删除", title_justify="left")
        for col in ("考号", "姓名", "报考数"):
            t.add_column(col)
        for c in selected:
            t.add_row(c.candidate_no, escape(c.name), str(len(c.entries)))
        console.print(t)
        console.print("[bold red]这些考生的信息和全部报考都会从本考季删除，无法撤销。[/]")
        if not questionary.confirm(f"确认删除这 {len(selected)} 名考生？", default=False).ask():
            console.print("已取消")
            return
        with console.status("删除中..."):
            try:
                self.cie.remove_candidates(self.series.id, [c.candidate_no for c in selected])
            except (LookupError, RuntimeError) as e:
                console.print(f"[red]失败: {escape(str(e))}[/]")
                return
            finally:
                self._cands.pop(self.series.id, None)
        console.print(f"[green]已删除[/] {', '.join(c.candidate_no for c in selected)}")


GENDERS = {"M": "Male", "F": "Female", "N": "Not specified"}


def ask_candidate_info(cands: dict[str, Candidate], current: CandidateInfo | None = None) -> CandidateInfo | None:
    """新建（current 为 None）或修改考生时的输入；修改时各项默认为当前值。Ctrl-C 返回 None。"""
    own_no = current.candidate_no if current else None

    def check_no(v: str) -> bool | str:
        v = v.strip()
        if not v:
            return True if current is None else "修改时考号不能为空"
        if not re.fullmatch(r"\d{1,4}", v):
            return "考号是最多 4 位数字"
        no = v.zfill(4)
        return f"考号 {no} 已被 {cands[no].name} 使用" if no in cands and no != own_no else True

    def check_dob(v: str) -> bool | str:
        if not v.strip() and current is not None and current.dob is None:
            return True  # 原来就是 "Date of birth not known"，留空保持
        return True if parse_dob(v) else "格式如 2010-05-03，年份 1925 至今年之前"

    no_prompt = "考号（4 位数字，留空由系统自动分配）" if current is None else "考号"
    candidate_no = questionary.text(no_prompt, default=own_no or "", validate=check_no).ask()
    if candidate_no is None:
        return None
    name = questionary.text(
        "姓名", default=current.name if current else "",
        validate=lambda v: True if 0 < len(v.strip()) <= 60 else "必填，最多 60 个字符",
    ).ask()
    if name is None:
        return None
    dob = questionary.text(
        "出生日期（YYYY-MM-DD）",
        default=current.dob.isoformat() if current and current.dob else "", validate=check_dob,
    ).ask()
    if dob is None:
        return None
    gender = questionary.select(
        "性别", choices=[Choice(label, value) for value, label in GENDERS.items()],
        default=next((c for c in GENDERS if current and c == current.gender), None),
    ).ask()
    if gender is None:
        return None
    prev_centre = questionary.text(
        "曾用中心号 Previous Centre Number（可选）", default=current.prev_centre_no if current else "",
        validate=lambda v: len(v.strip()) <= 5 or "最多 5 个字符",
    ).ask()
    if prev_centre is None:
        return None
    prev_no = questionary.text(
        "曾用考号 Previous Candidate Number（可选）", default=current.prev_candidate_no if current else "",
        validate=lambda v: not v.strip() or bool(re.fullmatch(r"\d{1,4}", v.strip())) or "最多 4 位数字",
    ).ask()
    if prev_no is None:
        return None
    return CandidateInfo(
        candidate_no=candidate_no.strip() and candidate_no.strip().zfill(4),
        name=name.strip(),
        dob=parse_dob(dob),
        gender=gender,
        prev_centre_no=prev_centre.strip().upper(),
        prev_candidate_no=prev_no.strip() and prev_no.strip().zfill(4),
    )


def render_info_table(
    title: str, info: CandidateInfo, old: CandidateInfo | None = None, extra: list[tuple[str, str]] = (),
) -> None:
    """显示考生信息；给了 old 时显示 原值 → 新值，改动的行标黄。"""

    def rows(i: CandidateInfo) -> list[tuple[str, str]]:
        return [
            ("考号", i.candidate_no or "（自动分配）"),
            ("姓名", i.name),
            ("出生日期", i.dob.isoformat() if i.dob else "（未知）"),
            ("性别", GENDERS.get(i.gender, i.gender or "-")),
            ("曾用中心号", i.prev_centre_no or "-"),
            ("曾用考号", i.prev_candidate_no or "-"),
        ]

    t = Table(title=escape(title), title_justify="left", show_header=old is not None)
    t.add_column("", style="bold")
    if old is None:
        t.add_column("")
        for label, value in rows(info) + list(extra):
            t.add_row(label, escape(value))
    else:
        t.add_column("原值")
        t.add_column("新值")
        for (label, before), (_, after) in zip(rows(old), rows(info)):
            style = "bold yellow" if before != after else None
            t.add_row(label, escape(before), escape(after), style=style)
    console.print(t)


def parse_dob(v: str) -> date | None:
    """接受 2010-05-03 / 2010/5/3 / 2010.5.3；年份须在网页下拉框范围内（1925 至今年之前）。"""
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", v.strip())
    if not m:
        return None
    try:
        d = date(*map(int, m.groups()))
    except ValueError:
        return None
    return d if 1925 <= d.year < date.today().year else None


def run() -> None:
    console.print(Panel.fit("[bold]CIE Direct[/]  ·  https://direct.cie.org.uk", border_style="cyan"))
    cie, reused = get_client()
    console.print("[green]已复用保存的会话[/]" if reused else "[green]登录成功[/]")
    series = pick_series(cie)
    if series is None:
        return
    App(cie, series).run()
