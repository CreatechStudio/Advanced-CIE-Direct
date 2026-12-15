"""解析 entriesCheck 页面的 "CSV download (Grouping by Candidate, Entry per Row)"。

CSV 格式（2026-12 实测）:
  第 1 行: "Candidate Entries report generated <时间>"
  第 2 行: 表头（18 列）
  之后:    每行一条报考，同一考生多行；编码 ISO-8859-1

  有的考季（如 June 2027）表头少了 "Retake"（17 列），数据行却仍是 18 列（Retake 为空），
  所以按行判断：多出一列就用补上 Retake 的表头。
  还没有报考的考生只有一行，Syllabus 为空、Status "Unsubmitted"、Notes "No entries"。
"""

import csv
from dataclasses import dataclass, field


@dataclass
class Entry:
    qualification: str  # "GCE AS & A Level" / "IGCSE"
    syllabus: str  # "9709"
    option: str  # "SC"
    syllabus_name: str  # "Mathematics"
    retake: str
    withdrawn: str
    status: str
    notes: str


@dataclass
class Candidate:
    centre_no: str
    candidate_no: str
    name: str
    gender: str
    date_of_birth: str
    national_id: str
    private_school: str  # "S" = school, "P" = private
    prev_centre_no: str
    prev_candidate_no: str
    english_first_lang: str
    entries: list[Entry] = field(default_factory=list)


def parse_candidate_entries(text: str) -> dict[str, Candidate]:
    """返回 {candidate_no: Candidate}，按 CSV 原顺序。"""
    lines = text.splitlines()
    if lines and lines[0].startswith("Candidate Entries report"):
        lines = lines[1:]
    reader = csv.reader(lines)
    header = next(reader, [])
    with_retake = header
    if "Retake" not in header and "Withdrawn" in header:
        i = header.index("Withdrawn")
        with_retake = header[:i] + ["Retake"] + header[i:]
    candidates: dict[str, Candidate] = {}
    for row in reader:
        if not row:
            continue
        cols = with_retake if len(row) == len(with_retake) else header
        r = {k: v.strip() for k, v in zip(cols, row)}
        no = r["Candidate No."]
        cand = candidates.get(no)
        if cand is None:
            cand = candidates[no] = Candidate(
                centre_no=r["Centre No."],
                candidate_no=no,
                name=r["Candidate Name"],
                gender=r["Gender"],
                date_of_birth=r["Date of Birth"],
                national_id=r["National ID"],
                private_school=r["Private/School"],
                prev_centre_no=r["Prev. Centre No."],
                prev_candidate_no=r["Prev. Cand. No."],
                english_first_lang=r["English First Lang."],
            )
        if not r["Syllabus"]:  # "No entries" 占位行
            continue
        cand.entries.append(
            Entry(
                qualification=r["Qualification"],
                syllabus=r["Syllabus"],
                option=r["Option"],
                syllabus_name=r["Syllabus Name"],
                retake=r.get("Retake", ""),
                withdrawn=r["Withdrawn"],
                status=r["Status"],
                notes=r["Notes"],
            )
        )
    return candidates
