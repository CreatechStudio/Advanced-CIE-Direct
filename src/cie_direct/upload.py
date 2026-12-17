"""批量上传：读报考 Excel，和 Direct 上已有报考对比，算出要 add / amend / remove 的条目。

Excel 格式（CIE Manager Report）：
  Candidate Number, Candidate Name, Sex, Day of DOB, Month of DOB, Year of DOB（两位）, Status,
  Previous Center Number, Previous Candidate Number,
  Syllabus Code 1, Option Code 1, Retake? 1, ... Syllabus Code 12, Option Code 12, Retake? 12
Retake 暂不处理。
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from openpyxl import load_workbook

from .catalog import normalize_code
from .client import CandidateInfo, EntryRef


@dataclass
class UploadCandidate:
    candidate_no: str
    name: str
    gender: str
    dob: date | None
    prev_centre_no: str
    prev_candidate_no: str
    entries: dict[str, str] = field(default_factory=dict)  # 考纲 -> option

    def info(self) -> CandidateInfo:
        return CandidateInfo(self.candidate_no, self.name, self.dob, self.gender,
                             self.prev_centre_no, self.prev_candidate_no)


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _dob(day: str, month: str, year: str) -> date | None:
    try:
        d, m, y = int(day), int(month), int(year)
    except ValueError:
        return None
    if y < 100:  # 两位年份：不晚于今年的算 20xx
        y += 2000 if 2000 + y < date.today().year else 1900
    try:
        return date(y, m, d)
    except ValueError:
        return None


def read_excel(path: Path) -> tuple[dict[str, UploadCandidate], list[str]]:
    """返回 ({考号: 考生}, 问题列表)。同一考生同一考纲出现多次且 option 不同时，保留第一个并记入问题。"""
    ws = load_workbook(path, read_only=True, data_only=True).worksheets[0]
    rows = ws.iter_rows(values_only=True)
    header = [_cell(h) for h in next(rows, [])]
    col = {h: i for i, h in enumerate(header)}
    if "Candidate Number" not in col:
        raise ValueError(f"第一行没有 Candidate Number 列：{header[:6]}")
    pairs = sorted(
        (int(m[1]), col[h], col.get(f"Option Code {m[1]}"))
        for h in header if (m := re.fullmatch(r"Syllabus Code (\d+)", h))
    )

    def get(row, name: str) -> str:
        return _cell(row[col[name]]) if name in col and col[name] < len(row) else ""

    cands: dict[str, UploadCandidate] = {}
    problems: list[str] = []
    for n, row in enumerate(rows, start=2):
        no = get(row, "Candidate Number")
        if not no:
            continue
        if not no.isdigit() or len(no) > 4:
            problems.append(f"第 {n} 行：考号 {no!r} 不是 4 位以内数字，跳过")
            continue
        no = no.zfill(4)
        c = cands.get(no)
        if c is None:
            prev_no = get(row, "Previous Candidate Number")
            c = cands[no] = UploadCandidate(
                candidate_no=no,
                name=get(row, "Candidate Name"),
                gender=get(row, "Sex").upper()[:1],
                dob=_dob(get(row, "Day of DOB"), get(row, "Month of DOB"), get(row, "Year of DOB")),
                prev_centre_no=get(row, "Previous Center Number").upper(),
                prev_candidate_no=prev_no.zfill(4) if prev_no.isdigit() else prev_no,
            )
        for _, si, oi in pairs:
            syl = _cell(row[si]) if si < len(row) else ""
            opt = _cell(row[oi]).upper() if oi is not None and oi < len(row) else ""
            if not syl:
                continue
            syl = normalize_code(syl)
            if not opt:
                problems.append(f"第 {n} 行 {no}：{syl} 没有 option，跳过")
            elif syl in c.entries and c.entries[syl] != opt:
                problems.append(f"第 {n} 行 {no}：{syl} 同时有 {c.entries[syl]} 和 {opt}，用 {c.entries[syl]}")
            else:
                c.entries.setdefault(syl, opt)
    return cands, problems


@dataclass
class Plan:
    adds: dict[tuple[str, str], list[str]] = field(default_factory=dict)  # (考纲, option) -> [考号]
    amends: list[tuple[EntryRef, str]] = field(default_factory=list)  # (现有报考, 新 option)
    removes: list[EntryRef] = field(default_factory=list)
    blocked: list[tuple[EntryRef, str]] = field(default_factory=list)  # (已删除等待提交的报考, 想要的 option)，处理不了

    def counts(self) -> dict[str, tuple[int, int, int]]:
        """{考纲: (add, amend, remove)}"""
        out: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
        for (syl, _), nos in self.adds.items():
            out[syl][0] += len(nos)
        for ref, _ in self.amends:
            out[ref.syllabus][1] += 1
        for ref in self.removes:
            out[ref.syllabus][2] += 1
        return {k: tuple(v) for k, v in sorted(out.items())}

    def empty(self) -> bool:
        return not (self.adds or self.amends or self.removes)


def make_plan(desired: dict[str, dict[str, str]], existing: list[EntryRef], scope: set[str]) -> Plan:
    """desired: {考号: {考纲: option}}，只含要处理的考生；existing: Direct 上 scope 内考纲的现有报考。

    在 scope 内的考纲上，让这些考生的报考和 desired 一致：没有的 add，option 不同的 amend，多出来的 remove。
    不在 desired 里的考生不动。已删除、等待提交的报考：不想要的算已删除；想要的加不回来，记入 blocked。
    """
    have = {(r.candidate_no, r.syllabus): r for r in existing if r.syllabus in scope}
    plan = Plan()
    adds: dict[tuple[str, str], list[str]] = defaultdict(list)
    for no, entries in desired.items():
        for syl in scope:
            want, ref = entries.get(syl), have.get((no, syl))
            if ref and ref.withdrawn:
                if want:
                    plan.blocked.append((ref, want))
            elif want and ref is None:
                adds[(syl, want)].append(no)
            elif want and ref.option != want:
                plan.amends.append((ref, want))
            elif not want and ref is not None:
                plan.removes.append(ref)
    plan.adds = dict(sorted(adds.items()))
    return plan
