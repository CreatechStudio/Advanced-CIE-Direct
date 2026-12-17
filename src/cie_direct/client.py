"""CIE Direct 的 HTTP 会话客户端（纯 httpx，不用浏览器）。

登录流程（2026-12 实测）:
  1. GET  /login             -> 200，拿到 AWSALBAPP-0（AWS 负载均衡粘性）和 __cf_bm（Cloudflare）
  2. POST /login             -> 表单字段只有 username / password，没有 CSRF 字段
       成功: 302 跳到登录前访问的页面或 /
       失败: 302 -> /login，下一页显示 "was not recognised"
  3. 登录后，JSESSIONID（HttpOnly）就是会话凭证

服务器返回的 Location 是 http://（再 301 到 https），所以这里手动跟跳转并改成 https，
避免 JSESSIONID 走一次明文 http。

会话隔一段时间就会失效：之后的请求被跳回 /login。request() 发现这种情况抛 SessionExpired，
带 @relogin_on_expiry 的操作会重新登录并从头重跑一次（多步流程的服务器端状态和 CSRFToken
都随旧会话作废，所以不能只重发最后那个请求）。
"""

from __future__ import annotations

import functools
import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .credentials import get_credentials
from .entries import Candidate, parse_candidate_entries

BASE_URL = "https://direct.cie.org.uk"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
LOGIN_FAILED_MARKER = "was not recognised"
PAGE_SIZE = 500  # 列表页 itemsPerPage 的最大值
REQUEST_INTERVAL = 0.3  # 上一个响应到下一个请求至少隔这么多秒
RETRY_WAITS = (5, 10, 20, 40)  # 429 且没有 Retry-After 时，每次重试前等待的秒数
MAX_RETRY_AFTER = 120  # Retry-After 比这还长就不等了，直接报错


class LoginError(Exception):
    pass


class SessionExpired(Exception):
    pass


class RateLimited(Exception):
    """一直收到 429。不继承 RuntimeError：批量操作逐条捕获 RuntimeError 后会继续下一条，限流时应整个停下。"""


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After 是秒数或 HTTP 日期；没有或看不懂返回 None。"""
    if not value:
        return None
    if value.strip().isdigit():
        return int(value)
    try:
        at = parsedate_to_datetime(value)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max(0.0, (at - datetime.now(timezone.utc)).total_seconds())


def relogin_on_expiry(fn):
    """会话失效时重新登录，再把整个操作重跑一次。"""

    @functools.wraps(fn)
    def wrapper(self: "CIEDirect", *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except SessionExpired:
            self.relogin()
            return fn(self, *args, **kwargs)

    return wrapper


@dataclass
class Series:
    id: int  # 如 23360
    name: str  # 如 "June 2027 Series"
    url: str  # sessionDetails 页面


@dataclass
class Link:
    text: str
    url: str


@dataclass
class DetailRow:
    label: str  # 如 "Candidates"、"Entries"、"Late Entries - 1st Level Fees"
    text: str  # 如 "730 Candidates"、"due by Sun 21 Feb 2027"
    passed: bool  # 页面用 <del> 划掉 = 已过期
    links: list[Link] = field(default_factory=list)


@dataclass
class SeriesDetails:
    id: int
    name: str  # 如 "November 2026"
    status: list[DetailRow]  # Status 表
    deadlines: list[DetailRow]  # Deadlines and dates 表
    notices: list[str]  # 如 "Forecast Grades required - view"


@dataclass
class CandidateInfo:
    """新建 / 修改考生表单里本工具会填写的字段。"""

    candidate_no: str  # 4 位；新建时留空 = 服务器自动分配
    name: str
    dob: date | None  # None = 表单上勾了 "Date of birth not known"
    gender: str  # "M" / "F" / "N"（Not specified）
    prev_centre_no: str = ""
    prev_candidate_no: str = ""

    def form_fields(self) -> dict[str, str]:
        fields = {
            "candidateNo": self.candidate_no,
            "candidate.name": self.name,
            "candidate.previousCentreId": self.prev_centre_no,
            "candidate.previousCandidateNumber": self.prev_candidate_no,
        }
        if self.dob:
            fields |= {"dobDay": str(self.dob.day), "dobMonth": str(self.dob.month), "dobYear": str(self.dob.year)}
        if self.gender:
            fields["candidate.gender"] = self.gender
        return fields

    @classmethod
    def from_form(cls, v: dict[str, str]) -> CandidateInfo:
        d, m, y = (int(v.get(k) or 0) for k in ("dobDay", "dobMonth", "dobYear"))
        return cls(
            candidate_no=v.get("candidateNo", ""),
            name=v.get("candidate.name", ""),
            dob=date(y, m, d) if d and m and y else None,
            gender=v.get("candidate.gender", ""),
            prev_centre_no=v.get("candidate.previousCentreId", ""),
            prev_candidate_no=v.get("candidate.previousCandidateNumber", ""),
        )


@dataclass
class Syllabus:
    code: str  # "9709"
    name: str  # "Mathematics"
    qualification: str  # "GCE AS & A Level"
    qualification_id: int  # Syllabuses 页签上的 qualificationId，如 -2（A Level）、18（IGCSE）


@dataclass
class Option:
    code: str  # "AC"
    title: str  # "GCE A LEVEL Opt AC"
    components: list[tuple[str, str]]  # [("15", "Pure Mathematics 1 (15)"), ...]


@dataclass
class EntryRef:
    """Direct 上一条已有的报考，带上 Amend / Remove 需要的内部 id。"""

    candidate_no: str
    candidate_id: str
    syllabus: str
    option: str
    entry_id: str  # candidateEntryId
    status: str = ""  # "Complete" / "Amendment to submit"；只有考生页读取时填写
    withdrawn: bool = False  # 已点 Remove、还没提交：不能 Add / Amend / Remove，只能 Undo Remove


def form_values(form) -> dict[str, str]:
    """像浏览器那样序列化表单的当前值（不含提交按钮、未勾选的单选/复选框）。"""
    data: dict[str, str] = {}
    for el in form.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        if not name:
            continue
        if el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            data[name] = opt.get("value", opt.get_text()) if opt else ""
        elif el.get("type") in ("radio", "checkbox"):
            if el.has_attr("checked"):
                data[name] = el.get("value", "on")
        elif el.get("type") not in ("submit", "button", "image", "reset"):
            data[name] = el.get("value", "") if el.name == "input" else el.get_text()
    return data


@dataclass
class CsrfInfo:
    """登录后页面里能找到的 CSRF 相关信息（可能全为空）。"""

    meta: dict[str, str] = field(default_factory=dict)  # <meta name="_csrf" ...>
    hidden_inputs: dict[str, str] = field(default_factory=dict)  # <input type=hidden name=...csrf/token...>
    cookies: dict[str, str] = field(default_factory=dict)  # XSRF-TOKEN 等

    @property
    def token(self) -> str | None:
        for src in (self.meta, self.hidden_inputs, self.cookies):
            for k, v in src.items():
                if "header" not in k.lower():
                    return v
        return None


class CIEDirect:
    def __init__(self, session_file: Path | None = None) -> None:
        self.session_file = session_file
        self.http = httpx.Client(
            base_url=BASE_URL,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-GB,en;q=0.9",
            },
            follow_redirects=False,
            timeout=30,
        )
        self._last_response = float("-inf")  # 上一个响应的 time.monotonic()
        self._creds: tuple[str, str] | None = None  # 登录成功后留在内存里，供重新登录使用
        if session_file and session_file.exists():
            for c in json.loads(session_file.read_text()):
                self.http.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])

    # ---- 底层：请求间隔和 429 重试 ----
    # 429 表示服务器没有处理这个请求，所以 POST 也可以原样重发。
    def _send(self, method: str, url: str, **kw) -> httpx.Response:
        for backoff in (*RETRY_WAITS, None):
            time.sleep(max(0.0, self._last_response + REQUEST_INTERVAL - time.monotonic()))
            resp = self.http.request(method, url, **kw)
            self._last_response = time.monotonic()
            if resp.status_code != 429:
                return resp
            wait = parse_retry_after(resp.headers.get("retry-after"))
            if wait is None:
                wait = backoff
            if backoff is None or wait > MAX_RETRY_AFTER:
                break
            print(f"请求过于频繁（429），等 {wait:.0f} 秒后重试...")
            time.sleep(wait)
        hint = f"，服务器要求等 {wait:.0f} 秒" if wait else ""
        raise RateLimited(f"CIE Direct 限制了请求频率（429）{hint}")

    # ---- 底层：手动跟跳转，把 http:// 改成 https:// ----
    # 每次请求后都保存 cookie：AWSALBAPP-0（负载均衡粘性）每个响应都会变，
    # 跨进程用旧值会被分到别的后端，多步流程（如 Statement of Entry）会报 techerror。
    def request(self, method: str, url: str, **kw) -> httpx.Response:
        resp = self._send(method, url, **kw)
        for _ in range(10):
            if not resp.is_redirect:
                self.save_session()
                if resp.url.path == "/login" and httpx.URL(url).path not in ("/login", "/logout"):
                    raise SessionExpired(f"{method} {url} 被跳回登录页")
                return resp
            loc = urljoin(str(resp.url), resp.headers["location"])
            if loc.startswith("http://direct.cie.org.uk"):
                loc = "https://" + loc[len("http://") :]
            resp = self._send("GET", loc)
        raise RuntimeError("too many redirects")

    # ---- 登录 / 会话 ----
    def login(self, username: str, password: str) -> httpx.Response:
        self.request("GET", "/login")  # 预热：拿负载均衡和 Cloudflare cookie
        resp = self.request(
            "POST",
            "/login",
            data={"username": username, "password": password},
            headers={"Origin": BASE_URL, "Referer": f"{BASE_URL}/login"},
        )
        if resp.url.path == "/login" or LOGIN_FAILED_MARKER in resp.text:
            raise LoginError("用户名或密码不被接受（或账户被锁定）")
        self._creds = (username, password)
        self.save_session()
        return resp

    def relogin(self) -> None:
        print("会话已失效，重新登录...")
        self.http.cookies.clear()
        self.login(*(self._creds or get_credentials()))

    def is_logged_in(self) -> bool:
        resp = self._send("GET", "/")
        return not (resp.is_redirect and "/login" in resp.headers.get("location", ""))

    def logout(self) -> None:
        self.request("GET", "/logout")
        if self.session_file and self.session_file.exists():
            self.session_file.unlink()

    def save_session(self) -> None:
        if not self.session_file:
            return
        data = [
            {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
            for c in self.http.cookies.jar
        ]
        self.session_file.write_text(json.dumps(data, indent=2))
        self.session_file.chmod(0o600)

    # ---- Final Entries ----
    @relogin_on_expiry
    def list_series(self, types: str = "GQ") -> list[Series]:
        """Dashboard 上的考试季。types: "GQ"（默认）或 "PQ"（PDQ）。"""
        resp = self.request("GET", "/finalentries/s/mainDashboard", params={"types": types})
        soup = BeautifulSoup(resp.text, "html.parser")
        return [
            Series(
                id=int(a["id"].removeprefix("sessionDetails_")),
                name=a.get_text(strip=True),
                url=urljoin(BASE_URL, a["href"]),
            )
            for a in soup.select('a[id^="sessionDetails_"]')
        ]

    @relogin_on_expiry
    def series_details(self, series_id: int) -> SeriesDetails:
        resp = self.request("GET", f"/finalentries/s/{series_id}/sessionDetails")
        soup = BeautifulSoup(resp.text, "html.parser")
        base = str(resp.url)

        def text(el) -> str:
            return " ".join(el.get_text(" ", strip=True).split())

        def parse_rows(tbody_id: str) -> tuple[list[DetailRow], list[str]]:
            rows, notices = [], []
            tbody = soup.find("tbody", id=tbody_id)
            for tr in tbody.find_all("tr", recursive=False) if tbody else []:
                th, td = tr.find("th"), tr.find("td")
                if td is None or "rowBlank" in (tr.get("class") or []):
                    continue
                if th is None or not text(th):  # 无标签的提示行
                    notices.append(text(td))
                    continue
                rows.append(
                    DetailRow(
                        label=text(th),
                        text=text(td),
                        passed=th.find("del") is not None or td.find("del") is not None,
                        links=[
                            Link(text(a), urljoin(base, a["href"].strip()))
                            for a in td.find_all("a", href=True)
                        ],
                    )
                )
            return rows, notices

        status, notices = parse_rows("entries")
        deadlines, more = parse_rows("deadlines")
        h2 = soup.select_one("#quickLinks h2")
        if h2 and h2.span:
            h2.span.extract()  # 去掉 "Series:" 前缀
        return SeriesDetails(
            id=series_id,
            name=text(h2) if h2 else "",
            status=status,
            deadlines=deadlines,
            notices=notices + more,
        )

    @relogin_on_expiry
    def download_entries_csv(self, series_id: int) -> str:
        """entriesCheck 页上的 "CSV download (Grouping by Candidate, Entry per Row)"。"""
        resp = self.request(
            "GET",
            "/finalentries/s/generateCandidateEntryPerRowCsvReport.htm",
            params={"sessionId": series_id},
        )
        if "text/csv" not in resp.headers.get("content-type", ""):
            raise RuntimeError(f"没拿到 CSV（{resp.status_code} {resp.url}），会话可能已过期")
        return resp.content.decode("iso-8859-1")

    def candidate_entries(self, series_id: int) -> dict[str, Candidate]:
        return parse_candidate_entries(self.download_entries_csv(series_id))

    @relogin_on_expiry
    def statement_of_entry_pdf(self, series_id: int, candidate_no: str) -> tuple[str, bytes]:
        """Reports > Electronic Statement of Entry > Select Candidates，单个考生的 PDF。

        返回 (文件名, PDF 字节)。选择的考生保存在服务器端会话里，所以各步必须连续执行。
        """
        candidate_no = candidate_no.zfill(4)
        group = "/finalentries/s/candidateDetailsReportCustomGroup.htm"
        fmt = "/finalentries/s/candidateDetailsReportFormatChoice.htm"

        def hidden(form) -> dict[str, str]:
            return {i["name"]: i.get("value", "") for i in form.find_all("input", type="hidden")}

        # 1. 清空之前的选择  2. 按考号搜索，拿内部 candidateId 和 CSRFToken
        self.request("GET", group, params={"sessionId": series_id, "new": "true"})
        resp = self.request(
            "GET", group, params={"sessionId": series_id, "searchStr": candidate_no, "itemsPerPage": 500}
        )
        soup = BeautifulSoup(resp.text, "html.parser")
        candidate_id = next(
            (
                box["value"]
                for box in soup.select('input[name="candidateId"]')
                if box.find_parent("tr").find("span").get_text(strip=True) == candidate_no
            ),
            None,
        )
        if candidate_id is None:
            raise LookupError(f"Series {series_id} 中找不到考号 {candidate_no}")

        # 3. Add to Report
        data = hidden(soup.find("form", id="customGroupForm"))
        data.update(candidateId=candidate_id, addToReport="Add to Report", filter="0", searchStr=candidate_no)
        resp = self.request("POST", group, data=data, headers={"Referer": str(resp.url), "Origin": BASE_URL})

        # 4. Create Report -> 格式选择页  5. 提交 singlePDF，直接返回 PDF
        resp = self.request(
            "GET",
            fmt,
            params={"sessionId": series_id, "selectedCandidates": "", "mode": "custom"},
            headers={"Referer": str(resp.url)},
        )
        form = BeautifulSoup(resp.text, "html.parser").find("form", action=lambda a: a and "FormatChoice" in a)
        if form is None:
            raise RuntimeError("没进入格式选择页（服务器可能返回了 techerror）")
        data = hidden(form) | {"format": "singlePDF"}
        resp = self.request(
            "POST", fmt, params={"sessionId": series_id}, data=data,
            headers={"Referer": str(resp.url), "Origin": BASE_URL},
        )
        if not resp.content.startswith(b"%PDF"):
            raise RuntimeError(f"没拿到 PDF（{resp.headers.get('content-type')}）")

        # 服务器给的文件名如 CN216_23290_candidate_report.pdf，加上考号区分
        cd = resp.headers.get("content-disposition", "")
        server_name = cd.split("filename=")[-1].strip('"') if "filename=" in cd else f"{series_id}_report.pdf"
        return server_name.removesuffix(".pdf") + f"_{candidate_no}.pdf", resp.content

    # ---- 考生：新建 / 修改 / 删除 ----
    # 新建和修改是同一个表单 form#createCand，修改页预先填好了当前值。
    def _submit_candidate_form(self, url: str, info: CandidateInfo, extra: dict[str, str] | None = None) -> str:
        """像浏览器那样提交表单：保留页面上已有的值，只覆盖 info 里的字段。

        成功返回结果页的标题文字；服务器校验失败抛 ValueError（带页面上的错误信息）。
        """
        resp = self.request("GET", url)
        form = BeautifulSoup(resp.text, "html.parser").find("form", id="createCand")
        if form is None:
            raise RuntimeError(f"没打开考生表单页（{resp.url}）")
        data = form_values(form) | info.form_fields() | (extra or {})
        if info.dob:
            data.pop("dobNotKnown", None)
        resp = self.request("POST", str(resp.url), data=data, headers={"Referer": str(resp.url), "Origin": BASE_URL})
        soup = BeautifulSoup(resp.text, "html.parser")

        def text(el) -> str:
            return " ".join(el.get_text(" ", strip=True).split())

        main = soup.find(id="main") or soup
        # 表单又出现 = 校验没过。总提示是 div.message.error，各字段错误是 span.required > b（2026-12 实测）
        if soup.find("form", id="createCand") is not None:
            errors = [text(e) for e in main.select("div.message.error .title, span.required b") if text(e)]
            raise ValueError("; ".join(dict.fromkeys(errors)) or f"服务器没有接受（{resp.url}），原因未知")
        heading = main.find(["h2", "h3"])
        return f"{text(heading) if heading else ''}  ({resp.url})".strip()

    @relogin_on_expiry
    def create_candidate(self, series_id: int, info: CandidateInfo) -> str:
        """Add Candidates > Create new Candidate。Status 固定为 School；candidate_no 留空由服务器自动分配。"""
        return self._submit_candidate_form(
            f"/finalentries/s/{series_id}/candidateCreate", info, {"candidate.schoolPrivateIndicator": "S"}
        )

    @relogin_on_expiry
    def candidate_ids(self, series_id: int, search: str = "") -> dict[str, str]:
        """Candidates 列表，返回 {考号: 内部 candidateId}（如 {"9999": "31271032"}）。

        search 为空时逐页（每页 500）取全部。注意：按考号搜索并不总能搜到
        （2026-12 实测 June 2027 的 9999 按姓名能搜到、按考号搜不到），所以别只靠搜索判断不存在。
        """
        ids: dict[str, str] = {}
        for page in range(100):
            params = {"itemsPerPage": PAGE_SIZE, "pageNumber": page} | ({"searchStr": search} if search else {})
            resp = self.request("GET", f"/finalentries/s/{series_id}/candidates/", params=params)
            soup = BeautifulSoup(resp.text, "html.parser")
            found = {sp.get_text(strip=True): sp["id"].removeprefix("num_") for sp in soup.select("span[id^=num_]")}
            if not found.keys() - ids.keys():
                break
            ids |= found
        return ids

    def candidate_id(self, series_id: int, candidate_no: str) -> str:
        """考号 -> 内部 candidateId：先按考号搜索，搜不到再翻完整列表。"""
        candidate_no = candidate_no.zfill(4)
        cid = self.candidate_ids(series_id, candidate_no).get(candidate_no)
        cid = cid or self.candidate_ids(series_id).get(candidate_no)
        if cid is None:
            raise LookupError(f"Series {series_id} 中找不到考号 {candidate_no}")
        return cid

    @relogin_on_expiry
    def get_candidate(self, series_id: int, candidate_no: str) -> tuple[str, CandidateInfo]:
        """读 Edit Details 表单里的当前值，返回 (内部 candidateId, 当前信息)。"""
        cid = self.candidate_id(series_id, candidate_no)
        resp = self.request("GET", "/finalentries/s/candidateEdit.htm", params={"candidateId": cid, "sessionId": series_id})
        form = BeautifulSoup(resp.text, "html.parser").find("form", id="createCand")
        if form is None:
            raise RuntimeError(f"没打开 Edit Details 页（{resp.url}）")
        return cid, CandidateInfo.from_form(form_values(form))

    @relogin_on_expiry
    def edit_candidate(self, series_id: int, candidate_id: str, info: CandidateInfo) -> str:
        """考生详情页 > Edit Details。表单上其它字段（English first language、National ID、Status 等）保持原值。"""
        return self._submit_candidate_form(
            f"/finalentries/s/candidateEdit.htm?candidateId={candidate_id}&sessionId={series_id}", info
        )

    @relogin_on_expiry
    def remove_candidates(self, series_id: int, candidate_nos: list[str]) -> None:
        """Candidates 列表里勾选考生 > Remove from Series（连同其所有报考一起删除）。

        网页上确认后，JS 把 action 设为 "removeJS" 再提交 form#candidatesViewForm。
        提交后重新搜索每个考号，确认它们确实不在了。
        """
        list_url = f"/finalentries/s/{series_id}/candidates/"
        ids = [self.candidate_id(series_id, no) for no in candidate_nos]
        resp = self.request("GET", list_url)
        form = BeautifulSoup(resp.text, "html.parser").find("form", id="candidatesViewForm")
        if form is None:
            raise RuntimeError(f"没打开 Candidates 列表页（{resp.url}）")
        data = {i["name"]: i.get("value", "") for i in form.find_all("input", type="hidden")}
        data |= {"action": "removeJS", "candidateId": ids}
        self.request("POST", list_url, data=data, headers={"Referer": str(resp.url), "Origin": BASE_URL})
        remaining = self.candidate_ids(series_id)
        left = [no.zfill(4) for no in candidate_nos if no.zfill(4) in remaining]
        if left:
            raise RuntimeError(f"提交后这些考号仍在 Series 中: {', '.join(left)}")

    # ---- 考纲目录 ----
    @relogin_on_expiry
    def list_qualifications(self, series_id: int) -> dict[int, str]:
        """Syllabuses 页上的资格页签，如 {18: "IGCSE", -2: "GCE AS & A Level"}（不含 "Syllabuses with Entries" 和 "Last year's"）。"""
        resp = self.request("GET", f"/finalentries/s/{series_id}/entries/")
        soup = BeautifulSoup(resp.text, "html.parser")
        quals: dict[int, str] = {}
        for a in soup.select(f'a[href^="/finalentries/s/{series_id}/entries/?qualificationId="]'):
            qid = int(parse_qs(urlsplit(a["href"]).query)["qualificationId"][0])
            if qid not in (-1, -4):
                quals[qid] = a.get_text(strip=True)
        return quals

    @relogin_on_expiry
    def list_syllabuses(self, series_id: int, qualification_id: int, qualification: str = "") -> list[Syllabus]:
        """某个资格页签下的全部考纲；qualification_id=-1 为 "Syllabuses with Entries"（已有报考的考纲）。

        只有 -1 / -2 这类混合页签有 Qualification 列；单一资格页签（如 IGCSE）用传入的 qualification。
        """
        found: dict[str, Syllabus] = {}
        for page in range(100):
            resp = self.request(
                "GET", f"/finalentries/s/{series_id}/entries/",
                params={"qualificationId": qualification_id, "itemsPerPage": PAGE_SIZE, "pageNumber": page},
            )
            soup = BeautifulSoup(resp.text, "html.parser")
            new = 0
            for tr in soup.select('tr[id^="trAssessment"]'):
                code = tr["id"].removeprefix("trAssessment")
                if code in found:
                    continue
                new += 1
                tds = tr.find_all("td", recursive=False)  # 页面没闭合 <tr>，html.parser 会把后面的行嵌进来
                qual = tds[0].get_text(strip=True) if len(tds) >= 4 else qualification
                found[code] = Syllabus(code, tds[-2].get_text(strip=True), qual, qualification_id)
            if new < PAGE_SIZE:  # 请求超出最后一页会得到 techerror，所以不满一页就停
                break
        return list(found.values())

    @relogin_on_expiry
    def assessment(self, series_id: int, code: str, candidate_id: str | None = None) -> dict:
        """网页展开 "Add Entry" 时调用的 JSON 接口：考纲名称、各 option 及其 component、表单附加字段开关。

        这个接口认服务器会话里的"当前考季"（2026-12 实测：从 Dashboard 回来后直接调会 404），
        所以失败时先打开该考季的 Syllabuses 页再试一次。
        """
        params = {"sessionId": series_id, "assCode": code} | ({"candidateId": candidate_id} if candidate_id else {})
        for attempt in range(2):
            resp = self.request(
                "GET", "/finalentries/s/assessments/show", params=params,
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            )
            if "json" in resp.headers.get("content-type", "") or attempt:
                break
            self.request("GET", f"/finalentries/s/{series_id}/entries/")
        if "json" not in resp.headers.get("content-type", ""):
            raise RuntimeError(f"考纲 {code} 的 option 没取到（{resp.status_code} {resp.url}）")
        return resp.json()["assessment"]

    def options(self, series_id: int, code: str) -> list[Option]:
        return [
            Option(o["optionCode"], o.get("optionTitle") or "",
                   [(c["componentCode"], c["componentTitle"]) for c in o.get("components") or []])
            for o in self.assessment(series_id, code)["options"]
        ]

    # ---- 报考：读取 ----
    @relogin_on_expiry
    def candidate_entry_refs(self, series_id: int, candidate_id: str, candidate_no: str = "") -> list[EntryRef]:
        """考生详情页 Entries 表（实时，不经 CSV）。

        按 Remove 链接找报考：只有一个 option 的考纲没有 Amend 链接（2026-12 实测）。
        已删除但还没提交的报考没有 Remove 链接，只有 Undo Remove 表单（2026-12 实测）。
        """
        resp = self.request("GET", f"/finalentries/s/{series_id}/candidates/{candidate_id}/")
        soup = BeautifulSoup(resp.text, "html.parser")
        refs = []
        for el in soup.select('a[href*="candidateEntryDelete.htm"], form[action*="candidateEntryUndoRemove.htm"]'):
            tds = el.find_parent("tr").find_all("td")
            withdrawn = el.name == "form"
            if withdrawn:
                entry_id = el.select_one('input[name="candidateEntryId"]')["value"]
            else:
                entry_id = parse_qs(urlsplit(el["href"]).query)["candidateEntryId"][0]
            refs.append(EntryRef(candidate_no, candidate_id, tds[1].get_text(strip=True),
                                 tds[3].get_text(strip=True), entry_id, tds[4].get_text(strip=True), withdrawn))
        return refs

    @relogin_on_expiry
    def syllabus_entry_refs(self, series_id: int, code: str) -> list[EntryRef]:
        """考纲页（Syllabuses > 9709）上的全部报考，逐页（每页 500）取。

        按 Remove 链接找报考：只有一个 option 的考纲没有 Transfer 链接（2026-12 实测）。
        已删除但还没提交的报考没有 Remove 链接，只有 Undo Remove 按钮（2026-12 实测）。
        """
        refs: dict[str, EntryRef] = {}
        for page in range(100):
            resp = self.request(
                "GET", f"/finalentries/s/{series_id}/entries/{code}/",
                params={"itemsPerPage": PAGE_SIZE, "pageNumber": page},
            )
            soup = BeautifulSoup(resp.text, "html.parser")
            new = 0
            for el in soup.select(
                'a[href*="candidatesRemoveFromSyllabusConfirm.htm"], input[name^="entryUndoRemove_"]'
            ):
                tr = el.find_parent("tr")
                withdrawn = el.name == "input"
                if withdrawn:
                    entry_id = el["name"].removeprefix("entryUndoRemove_")
                    href = tr.select_one('a[href*="/candidates/"]')["href"]
                    candidate_id = href.split("/candidates/")[1].split("/")[0]
                    option = tr.find_all("td")[3].get_text(strip=True)
                else:
                    q = {k: v[0] for k, v in parse_qs(urlsplit(el["href"]).query).items()}
                    entry_id, candidate_id, option = q["candidateEntryId"], q["candidateId"], q["optionCode"]
                if entry_id in refs:
                    continue
                new += 1
                no = tr.select_one("span.colCentre").get_text(strip=True)
                refs[entry_id] = EntryRef(no, candidate_id, code, option, entry_id, withdrawn=withdrawn)
            if new < PAGE_SIZE:
                break
        return list(refs.values())

    # ---- 报考：按考生 ----
    @staticmethod
    def _page_errors(html: str) -> list[str]:
        main = BeautifulSoup(html, "html.parser").find(id="main")
        if main is None:
            return []
        # 删掉考生最后一条报考后会跳回考生页，页上的 "Candidate has no entries" 也是 message error 样式，
        # 但它只是状态提醒（考生至少要有一条报考，否则应从考季删除），不是提交失败（2026-12 实测）
        return [
            " ".join(e.get_text(" ", strip=True).split()) for e in main.select("div.message.error")
            if "candidateDetails.no_entries" not in str(e)
        ]

    @relogin_on_expiry
    def add_candidate_entry(self, series_id: int, candidate_id: str, syllabus: Syllabus, option: str) -> None:
        """考生页 > Add Entry > 选考纲 > 展开 > 某个 option 的 Add Entry。

        表单由页面 JS（displayAssessmentOptions）按 JSON 拼出来，这里照着拼。retake 不勾。
        """
        base = f"/finalentries/s/{series_id}/candidates/{candidate_id}/addSyllabusChoose"
        resp = self.request("GET", base, params={"qualificationId": syllabus.qualification_id, "mode": "all"})
        token = BeautifulSoup(resp.text, "html.parser").find("input", attrs={"name": "CSRFToken"})
        if token is None:
            raise RuntimeError(f"没打开 Add Entry 页（{resp.url}）")
        a = self.assessment(series_id, syllabus.code, candidate_id)
        if option not in {o["optionCode"] for o in a["options"]}:
            raise ValueError(f"{syllabus.code} 没有 option {option}")
        data = {
            "qualificationId": str(syllabus.qualification_id), "optionCode": option, "assCode": syllabus.code,
            "mode": "all", "sortDirection": "asc", "sortBy": "key.assCode", "filter": "0", "itemsPerPage": "500",
            "searchStr": "", "pageNumber": "0", "sessionId": str(series_id), "CSRFToken": token["value"],
        }
        # 页面 JS 用 == "true" 判断这些开关（布尔 true 在 JS 里 != "true"），这里保持一致
        if a.get("offerTeachingGroupCode") == "true":
            data["teachingGroupCode"] = ""
            if a.get("checkpoint") == "true":
                data["dob"] = a.get("candidateDob") or ""
                if a.get("candidateLanguageIndicator"):
                    data["languageIndicator"] = a["candidateLanguageIndicator"]
        resp = self.request("POST", base, data=data, headers={"Referer": str(resp.url), "Origin": BASE_URL})
        if errors := self._page_errors(resp.text):
            raise ValueError("; ".join(errors))

    @relogin_on_expiry
    def amend_candidate_entry(self, series_id: int, candidate_id: str, entry_id: str, option: str) -> None:
        """考生页 Entries 表的 Amend：改同一考纲下的 option。"""
        url = (f"/finalentries/s/candidateEntryAmend.htm?candidateEntryId={entry_id}"
               f"&sessionId={series_id}&candidateId={candidate_id}")
        resp = self.request("GET", url)
        form = BeautifulSoup(resp.text, "html.parser").find("form", id="amendForm")
        if form is None:
            raise RuntimeError(f"没打开 Amend 页（{resp.url}）")
        if option not in {r["value"] for r in form.select('input[name="optionCode"]')}:
            raise ValueError(f"Amend 页上没有 option {option}")
        data = form_values(form) | {"optionCode": option}
        resp = self.request("POST", str(resp.url), data=data, headers={"Referer": str(resp.url), "Origin": BASE_URL})
        if errors := self._page_errors(resp.text):
            raise ValueError("; ".join(errors))

    @relogin_on_expiry
    def remove_candidate_entry(self, series_id: int, entry_id: str) -> None:
        """考生页 Entries 表的 Remove（网页上确认后直接 GET 这个链接）。"""
        resp = self.request("GET", "/finalentries/s/candidateEntryDelete.htm",
                            params={"candidateEntryId": entry_id, "sessionId": series_id})
        if errors := self._page_errors(resp.text):
            raise ValueError("; ".join(errors))

    # ---- 报考：按考纲 / option ----
    @relogin_on_expiry
    def add_syllabus_entries(self, series_id: int, code: str, option: str, candidate_ids: set[str]) -> set[str]:
        """Syllabuses > 展开考纲 > 某 option 的 Add Entries > 勾选考生 > Add Entry。

        候选列表每页最多 500 人，表单只带本页的考生，所以逐页提交。
        只有页面上给了勾选框的考生（还没报这个考纲的）能加；返回实际提交的 candidateId。
        """
        url = f"/finalentries/s/{series_id}/entries/{code}/{option}/add"
        submitted: set[str] = set()
        for page in range(100):
            resp = self.request("GET", url, params={
                "sortDirection": "asc", "sortBy": "candidateNumber", "filter": 0, "searchStr": "",
                "itemsPerPage": PAGE_SIZE, "pageNumber": page,
            })
            form = BeautifulSoup(resp.text, "html.parser").find("form", id="syllAddCandTable")
            if form is None:
                if page:  # 上一页正好满 500 人，这一页超出范围
                    break
                raise RuntimeError(f"没打开 {code} {option} 的 Add Entries 页（{resp.url}）")
            rows = [i["value"] for i in form.select('input[name="hidden_candidateId"]')]
            pick = {b["value"] for b in form.select('input[type="checkbox"][name="candidateId"]')} & candidate_ids
            if pick:
                data = form_values(form) | {
                    "hidden_candidateId": rows, "candidateId": sorted(pick),
                    "addToSyllabus": "Add Entry", "uuid": str(int(time.time() * 1000)),
                }
                post = self.request("POST", str(resp.url), data=data,
                                    headers={"Referer": str(resp.url), "Origin": BASE_URL})
                if errors := self._page_errors(post.text):
                    raise ValueError("; ".join(errors))
                submitted |= pick
            if len(rows) < PAGE_SIZE:  # 请求超出最后一页会得到 techerror
                break
        return submitted

    # ---- CSRF 探测 ----
    def find_csrf(self, html: str) -> CsrfInfo:
        soup = BeautifulSoup(html, "html.parser")
        info = CsrfInfo()
        for m in soup.find_all("meta", attrs={"name": True}):
            if "csrf" in m["name"].lower():
                info.meta[m["name"]] = m.get("content", "")
        for i in soup.find_all("input", attrs={"type": "hidden", "name": True}):
            n = i["name"].lower()
            if "csrf" in n or "token" in n:
                info.hidden_inputs[i["name"]] = i.get("value", "")
        for c in self.http.cookies.jar:
            if "csrf" in c.name.lower() or "xsrf" in c.name.lower():
                info.cookies[c.name] = c.value
        return info
