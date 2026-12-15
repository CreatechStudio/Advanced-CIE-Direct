"""考纲目录：考纲号 → 名称 / 资格 / option 及其 component。

数据来自 Syllabuses 页的各资格页签和 assessments/show JSON 接口，按考季缓存在 <系统临时目录>/cie-direct/cache/catalog_<考季>.json。
考纲列表第一次用到时整体抓取；各考纲的 option 用到哪个取哪个。
"""

import json
from dataclasses import asdict
from datetime import datetime

from .client import CIEDirect, Option, Syllabus
from .paths import CACHE_DIR


class Catalog:
    def __init__(self, cie: CIEDirect, series_id: int) -> None:
        self.cie = cie
        self.series_id = series_id
        self.path = CACHE_DIR / f"catalog_{series_id}.json"
        self.fetched = ""
        self.syllabuses: dict[str, Syllabus] = {}
        self._options: dict[str, list[Option]] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text())
            self.fetched = data.get("fetched", "")
            self.syllabuses = {k: Syllabus(**v) for k, v in data["syllabuses"].items()}
            self._options = {
                k: [Option(o["code"], o["title"], [tuple(c) for c in o["components"]]) for o in v]
                for k, v in data["options"].items()
            }

    def save(self) -> None:
        CACHE_DIR.mkdir(exist_ok=True)
        self.path.write_text(json.dumps({
            "fetched": self.fetched,
            "syllabuses": {k: asdict(v) for k, v in self.syllabuses.items()},
            "options": {k: [asdict(o) for o in v] for k, v in self._options.items()},
        }, ensure_ascii=False, indent=1))

    def refresh(self) -> None:
        """重新抓取全部考纲列表，清空 option 缓存。"""
        found: dict[str, Syllabus] = {}
        for qid, qname in self.cie.list_qualifications(self.series_id).items():
            for s in self.cie.list_syllabuses(self.series_id, qid, qname):
                found.setdefault(s.code, s)
        self.syllabuses = dict(sorted(found.items()))
        self._options = {}
        self.fetched = datetime.now().isoformat(timespec="seconds")
        self.save()

    def ensure(self) -> None:
        if not self.syllabuses:
            self.refresh()

    def get(self, code: str) -> Syllabus | None:
        self.ensure()
        return self.syllabuses.get(normalize_code(code))

    def options(self, code: str) -> list[Option]:
        code = normalize_code(code)
        if code not in self._options:
            self._options[code] = self.cie.options(self.series_id, code)
            self.save()
        return self._options[code]


def normalize_code(code: str) -> str:
    """Excel 里 0455 可能变成数字 455，补回 4 位。"""
    code = str(code).strip().upper()
    return code.zfill(4) if code.isdigit() else code


def options_with_components(options: list[Option], components: set[str]) -> list[Option]:
    """包含全部所选 component 的 option，component 最少（最贴合）的排前面。"""
    hits = [o for o in options if components <= {c for c, _ in o.components}]
    return sorted(hits, key=lambda o: len(o.components))
