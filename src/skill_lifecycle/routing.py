"""BM25 skill router over an installed skill pack (skill-router compatible)."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from skill_lifecycle.usage import SkillUsageStats

K1, B = 1.2, 0.75
NAME_WEIGHT = 3
NAME_BOOST = 12.0
_CJK = re.compile(r"[\u3400-\u9fff]+")
_TOKEN = re.compile(r"[a-z0-9][a-z0-9+#._/-]*|[\u3400-\u9fff]+")
_FRONT = re.compile(r"^---\n(.*?)\n---\s*\n", re.S)
_SUFFIXES = (
    "ations",
    "ation",
    "ments",
    "ment",
    "ities",
    "ity",
    "ings",
    "ing",
    "ers",
    "er",
    "ed",
    "es",
    "ly",
    "al",
    "s",
)

_ZH_MAP = {
    "单细胞": "single cell rna seq",
    "聚类": "cluster",
    "降维": "dimension reduction",
    "用户故事": "user story",
    "验收": "acceptance",
    "需求": "requirement",
    "优先级": "priorit",
    "路线图": "roadmap",
    "复盘": "retro",
    "客户": "customer",
    "定价": "pricing",
    "增长": "growth",
    "商业": "business",
    "市场": "market",
    "竞品": "competitor",
    "定位": "positioning",
    "指标": "metric",
    "实验": "experiment",
    "逆向": "reverse",
    "反编译": "decompile",
    "固件": "firmware",
    "漏洞": "vulnerab",
    "利用": "exploit",
    "样本": "malware sample",
    "脱壳": "unpack",
    "协议": "protocol",
    "建模": "modeling",
    "论文": "paper",
    "写作": "writing",
    "润色": "polish",
    "摘要": "abstract",
    "引言": "introduction",
    "参考文献": "reference",
    "引用": "citation",
    "文献": "literature",
    "综述": "review",
    "审稿": "peer review",
    "图表": "chart plot",
    "可视化": "visualization",
    "统计": "statistic",
    "预测": "predict",
    "训练": "train",
    "推理": "inference",
    "部署": "deploy",
    "性能": "performance",
    "优化": "optimization",
    "安全": "security",
    "渗透": "pentest",
    "审计": "audit",
    "隐私": "privacy",
    "合规": "compliance",
    "临床": "clinical",
    "药物": "drug",
    "蛋白": "protein",
    "基因组": "genome",
    "变异": "variant",
    "测序": "sequencing",
    "微生物": "microbiome",
    "文档": "document",
    "表格": "table spreadsheet",
    "幻灯片": "slide presentation",
    "报告": "report",
    "前端": "frontend",
    "后端": "backend",
    "界面": "ui interface",
    "测试": "test",
    "代码": "code",
    "重构": "refactor",
    "数据库": "database",
    "数据": "data",
    "产品": "product",
    "面试": "interview",
    "会议": "meeting",
    "翻译": "translat",
    "图片": "image",
    "生成": "generat",
    "识别": "recogni",
    "结构": "structure",
    "对接": "dock",
    "分子": "molecul",
    "序列": "sequence",
    "表达": "expression",
    "抗体": "antibody",
    "代谢": "metabol",
    "通路": "pathway",
    "用户": "user",
    "留存": "retention",
    "转化": "conversion",
    "漏斗": "funnel",
    "订阅": "subscription",
    "收入": "revenue",
    "预算": "budget",
    "排期": "schedule",
    "迭代": "sprint",
    "敏捷": "agile",
    "需求池": "backlog",
    "竞标": "battlecard",
    "多目标": "multi objective",
    "帕累托": "pareto",
    "约束": "constraint",
    "求解": "solver",
    "季度": "quarter",
    "提取": "extract",
    "检索": "retrieval",
    "规划": "planning",
    "评估": "evaluation",
    "排名": "ranking",
    "排序": "ranking",
}


class VisibilityMode(StrEnum):
    ALL = "all"
    VISIBLE = "visible"
    HIDDEN = "hidden"


class SkillRouteHit(BaseModel):
    """One ranked skill-router hit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    score: float
    name: str
    hidden: bool
    description: str
    usage_score: float = 0.0
    calls: int = 0
    search_bias: float | None = None


@dataclass(frozen=True)
class _SkillDoc:
    name: str
    description: str
    hidden: bool
    directory: str
    term_frequencies: Counter[str]
    length: int


def _drop_plural_s(token: str) -> str:
    if len(token) >= 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _drop_suffix(token: str) -> str:
    for suffix in _SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return token


def _drop_terminal_e(token: str) -> str:
    if len(token) > 4 and token.endswith("e"):
        return token[:-1]
    return token


def stem(token: str) -> str:
    if not token.isascii():
        return token
    token = _drop_plural_s(token)
    if len(token) <= 4:
        return token
    token = _drop_suffix(token)
    return _drop_terminal_e(token)


def _cjk_grams(token: str) -> list[str]:
    return [token[index : index + 2] for index in range(len(token) - 1)]


def _zh_map_words(zh: str) -> list[str]:
    if zh not in _ZH_MAP:
        return []
    return [stem(word) for word in _ZH_MAP[zh].split()]


def _cjk_map_tokens(keys: list[str]) -> list[str]:
    tokens: list[str] = []
    for zh in keys:
        tokens.extend(_zh_map_words(zh))
    return tokens


def _cjk_tokens(token: str) -> list[str]:
    if len(token) == 1:
        return []
    grams = _cjk_grams(token)
    tokens = [token, *grams]
    tokens.extend(_cjk_map_tokens([token, *grams]))
    return tokens


def _latin_tokens(token: str) -> list[str]:
    tokens = [token, stem(token)]
    tokens.extend(
        stem(part)
        for part in re.split(r"[-_/.]", token)
        if part and part != token
    )
    return tokens


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for token in _TOKEN.findall(text.lower()):
        if _CJK.fullmatch(token):
            tokens.extend(_cjk_tokens(token))
        else:
            tokens.extend(_latin_tokens(token))
    return tokens


def _read_frontmatter(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _FRONT.match(text)
    if not match:
        return None
    return match.group(1)


def _block_scalar_description(frontmatter: str, start: int) -> str:
    lines: list[str] = []
    for line in frontmatter[start:].splitlines():
        if not line.strip():
            lines.append("")
            continue
        if not line.startswith(" "):
            break
        lines.append(line.strip())
    return " ".join(item for item in lines if item)


def _clean_description(description: str) -> str:
    if description[:1] in "\"'":
        quote = description[0]
        description = description[1:]
        if description.endswith(quote):
            description = description[:-1]
    return (
        description.replace('\\"', '"')
        .replace("\u2014", " — ")
        .strip()
    )


def _frontmatter_description(frontmatter: str) -> str:
    match = re.search(r"^description:\s*(.*)$", frontmatter, re.M)
    if not match:
        return ""
    raw = match.group(1).strip()
    description = (
        _block_scalar_description(frontmatter, match.end())
        if raw[:1] in "|>"
        else raw
    )
    return _clean_description(description)


def _frontmatter_name(frontmatter: str, fallback: str) -> str:
    match = re.search(r"^name:\s*(.+?)\s*$", frontmatter, re.M)
    if match is None:
        return fallback
    return match.group(1).strip().strip("\"'")


def _frontmatter_hidden(frontmatter: str) -> bool:
    return (
        re.search(
            r"^(?:hide|disableModelInvocation):\s*true\s*$",
            frontmatter,
            re.M | re.I,
        )
        is not None
    )


def _parse_skill_file(path: Path) -> tuple[str, str, bool] | None:
    frontmatter = _read_frontmatter(path)
    if frontmatter is None:
        return None
    description = _frontmatter_description(frontmatter)
    return (
        _frontmatter_name(frontmatter, path.parent.name),
        re.sub(r"\s+", " ", description),
        _frontmatter_hidden(frontmatter),
    )


def _skill_document_paths(root: Path) -> tuple[Path, ...]:
    paths: list[Path] = []
    for path in sorted(root.glob("*/SKILL.md")):
        directory = path.parent.name
        if directory.startswith(".") or directory.startswith("_"):
            continue
        if directory == "skill-router":
            continue
        paths.append(path)
    return tuple(paths)


def _skill_document(path: Path) -> _SkillDoc | None:
    parsed = _parse_skill_file(path)
    if parsed is None:
        return None
    name, description, hidden = parsed
    body = (name + " ") * NAME_WEIGHT + description
    tokens = tokenize(body)
    return _SkillDoc(
        name=name,
        description=description,
        hidden=hidden,
        directory=path.parent.name,
        term_frequencies=Counter(tokens),
        length=len(tokens),
    )


def _documents_from_paths(paths: tuple[Path, ...]) -> tuple[_SkillDoc, ...]:
    docs: list[_SkillDoc] = []
    for path in paths:
        document = _skill_document(path)
        if document is not None:
            docs.append(document)
    return tuple(docs)


def load_documents(root: Path) -> tuple[_SkillDoc, ...]:
    if not root.is_dir():
        return ()
    return _documents_from_paths(_skill_document_paths(root))


def _query_terms(query: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            token
            for token in tokenize(query)
            if len(token) > 1 or _CJK.fullmatch(token)
        )
    )


def _filter_documents(
    docs: tuple[_SkillDoc, ...], visibility: VisibilityMode
) -> tuple[_SkillDoc, ...]:
    if visibility is VisibilityMode.VISIBLE:
        return tuple(doc for doc in docs if not doc.hidden)
    if visibility is VisibilityMode.HIDDEN:
        return tuple(doc for doc in docs if doc.hidden)
    return docs


def _bm25_token_score(
    token: str,
    *,
    doc: _SkillDoc,
    count: int,
    average_length: float,
    document_frequency: Mapping[str, int],
) -> float:
    frequency = doc.term_frequencies.get(token, 0)
    if not frequency:
        return 0.0
    inverse = math.log(
        1
        + (count - document_frequency[token] + 0.5)
        / (document_frequency[token] + 0.5)
    )
    return (
        inverse
        * frequency
        * (K1 + 1)
        / (frequency + K1 * (1 - B + B * doc.length / average_length))
    )


def _name_boost(doc: _SkillDoc, query_tokens: set[str]) -> float:
    name_parts = [
        part
        for part in re.split(r"[-_\s]+", doc.name.lower())
        if len(part) >= 3
    ]
    if not name_parts:
        return 0.0
    hits = sum(1 for part in name_parts if stem(part) in query_tokens)
    return NAME_BOOST * hits / len(name_parts)


def _bm25_score(
    doc: _SkillDoc,
    *,
    query_terms: tuple[str, ...],
    query_tokens: set[str],
    count: int,
    average_length: float,
    document_frequency: Mapping[str, int],
) -> float:
    score = 0.0
    for token in query_terms:
        score += _bm25_token_score(
            token,
            doc=doc,
            count=count,
            average_length=average_length,
            document_frequency=document_frequency,
        )
    return score + _name_boost(doc, query_tokens)


def _average_document_length(docs: tuple[_SkillDoc, ...]) -> float:
    return sum(doc.length for doc in docs) / len(docs) or 1.0


def _document_frequencies(
    docs: tuple[_SkillDoc, ...],
    query_tokens: set[str],
) -> dict[str, int]:
    return {
        token: sum(1 for doc in docs if token in doc.term_frequencies)
        for token in query_tokens
    }


def _positive_scores(
    docs: tuple[_SkillDoc, ...],
    *,
    query_terms: tuple[str, ...],
    query_tokens: set[str],
    count: int,
    average_length: float,
    document_frequency: dict[str, int],
) -> list[tuple[float, _SkillDoc]]:
    scored: list[tuple[float, _SkillDoc]] = []
    for doc in docs:
        score = _bm25_score(
            doc,
            query_terms=query_terms,
            query_tokens=query_tokens,
            count=count,
            average_length=average_length,
            document_frequency=document_frequency,
        )
        if score > 0:
            scored.append((score, doc))
    return scored


def _score_documents(
    docs: tuple[_SkillDoc, ...],
    query_terms: tuple[str, ...],
) -> list[tuple[float, _SkillDoc]]:
    count = len(docs)
    average_length = _average_document_length(docs)
    query_tokens = set(query_terms)
    document_frequency = _document_frequencies(docs, query_tokens)
    return _positive_scores(
        docs,
        query_terms=query_terms,
        query_tokens=query_tokens,
        count=count,
        average_length=average_length,
        document_frequency=document_frequency,
    )


def _max_usage_score(
    scored: list[tuple[float, _SkillDoc]],
    usage_by_name: Mapping[str, SkillUsageStats],
) -> float:
    return max(
        (
            usage_by_name[doc.name].usage_score
            for _, doc in scored
            if doc.name in usage_by_name
        ),
        default=0.0,
    )


def _usage_ratio(
    doc_name: str,
    usage_by_name: Mapping[str, SkillUsageStats],
    max_usage: float,
) -> float:
    if doc_name in usage_by_name:
        return usage_by_name[doc_name].usage_score / max_usage
    return 0.0


def _boosted_scores(
    scored: list[tuple[float, _SkillDoc]],
    usage_by_name: Mapping[str, SkillUsageStats],
    usage_weight: float,
    max_usage: float,
) -> list[tuple[float, _SkillDoc]]:
    return [
        (
            score
            * (
                1
                + usage_weight
                * _usage_ratio(doc.name, usage_by_name, max_usage)
            ),
            doc,
        )
        for score, doc in scored
    ]


def _apply_usage_boost(
    scored: list[tuple[float, _SkillDoc]],
    usage_by_name: Mapping[str, SkillUsageStats],
    usage_weight: float,
) -> list[tuple[float, _SkillDoc]]:
    if usage_weight <= 0:
        return scored
    max_usage = _max_usage_score(scored, usage_by_name)
    if max_usage <= 0:
        return scored
    return _boosted_scores(
        scored,
        usage_by_name,
        usage_weight,
        max_usage,
    )


def _route_hit(
    score: float,
    doc: _SkillDoc,
    usage_by_name: Mapping[str, SkillUsageStats],
) -> SkillRouteHit:
    stats = usage_by_name.get(doc.name)
    return SkillRouteHit(
        score=score,
        name=doc.name,
        hidden=doc.hidden,
        description=doc.description,
        usage_score=0.0 if stats is None else stats.usage_score,
        calls=0 if stats is None else stats.calls,
        search_bias=None if stats is None else stats.search_bias,
    )


def _validate_usage_weight(usage_weight: float) -> None:
    if usage_weight < 0:
        raise ValueError("usage_weight must be non-negative")


def _query_docs(
    skills_root: Path | str,
    query: str,
    visibility: VisibilityMode,
) -> tuple[tuple[_SkillDoc, ...], tuple[str, ...]]:
    docs = load_documents(Path(skills_root).expanduser())
    if not docs:
        return (), ()
    query_terms = _query_terms(query)
    if not query_terms:
        return (), ()
    docs = _filter_documents(docs, visibility)
    if not docs:
        return (), ()
    return docs, query_terms


def _ranked_scores(
    docs: tuple[_SkillDoc, ...],
    query_terms: tuple[str, ...],
    usage: Mapping[str, SkillUsageStats] | None,
    usage_weight: float,
) -> list[tuple[float, _SkillDoc]]:
    scored = _apply_usage_boost(
        _score_documents(docs, query_terms),
        {} if usage is None else usage,
        usage_weight,
    )
    scored.sort(key=lambda item: (-item[0], item[1].name))
    return scored


def search_skills(
    skills_root: Path | str,
    query: str,
    *,
    top: int = 5,
    mode: VisibilityMode | str = VisibilityMode.ALL,
    usage: Mapping[str, SkillUsageStats] | None = None,
    usage_weight: float = 0.0,
) -> tuple[SkillRouteHit, ...]:
    """Rank installed skills with BM25 over name (3x) + description."""
    visibility = VisibilityMode(mode)
    _validate_usage_weight(usage_weight)
    if top <= 0:
        return ()
    docs, query_terms = _query_docs(skills_root, query, visibility)
    if not docs:
        return ()
    scored = _ranked_scores(docs, query_terms, usage, usage_weight)
    usage_by_name = {} if usage is None else usage
    return tuple(
        _route_hit(score, doc, usage_by_name)
        for score, doc in scored[:top]
    )
