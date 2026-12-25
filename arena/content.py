"""Unified content-strategy layer for knowledge, passage, and classical items.

Exposes four public entry points — parse_item, plan_targets, render_card,
policy_for — plus validate_card_content and small immutable data containers.
This module stays ORM-free so callers and tests exercise it directly on plain
data and optional injected LLM adapters.
"""

from dataclasses import dataclass, field
import hashlib
import re

from django.conf import settings

from .ai import (
    ModelError,
    _BOOK_MARK_STRIP,
    _check_open_qa_leaks,
    _norm_compare,
    _prompt_reveals_attribution,
    _select_attribution_fields,
    _validate_decomposed_targets,
    _validate_knowledge_target_refresh,
    _validate_recitation_card,
)
from .common import Problem

KINDS = ("knowledge", "passage", "classical")
CLASSICAL_GENRES = ("古诗词", "文言文")
QUESTION_FORMATS = ("cloze", "open_qa")
MAX_TEXT_LENGTH = 24000
MAX_TITLE_LENGTH = 240
MAX_SOURCE_ID_LENGTH = 120
MAX_ATTR_LENGTH = 120

CLOZE_QUESTION_REASONS = ("trivial_point", "too_many_blanks", "blank_too_long")
OPEN_QA_QUESTION_REASONS = ("trivial_point", "unclear_question", "answer_too_long")

_BLANK_MARKER_RE = re.compile(r"_{3,}")
_SENTENCE_SPLIT_RE = re.compile(
    r'[^。！？；!?;\n]+(?:[。！？；!?;]+[”’"\')】》）』」]*)?'
)
_TRAILING_PUNCT = "，。！？；：、,.;:!?"
_MATCHING_QUOTES = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"', "'": "'"}
_NOTE_QUOTE_RE = re.compile(r'“([^”]+)”|「([^」]+)」|『([^』]+)』|"([^"]+)"')
_POSITION_PATTERN = re.compile(
    r"(最后一个|前[一二两三四五六七八九十\d]+个|后[一二两三四五六七八九十\d]+个|"
    r"第[一二两三四五六七八九十\d]+个|前一个|后一个)"
)
_CN_NUMS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_CN_ORDINAL_WORDS = {1: "第一", 2: "第二", 3: "第三", 4: "第四", 5: "第五", 6: "第六", 7: "第七", 8: "第八", 9: "第九", 10: "第十"}


@dataclass(frozen=True)
class ParsedItem:
    kind: str
    title: str
    text: str
    source_id: str = ""
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TargetSpec:
    key: str
    dimension: str
    question_format: str
    spec: dict = field(default_factory=dict)
    order: int = 0
    card: dict | None = None
    meta: dict | None = None
    needs_llm: bool = False


@dataclass(frozen=True)
class PlanResult:
    targets: list[TargetSpec] = field(default_factory=list)
    async_plan: bool = False
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GradingPolicy:
    kind: str
    question_format: str
    allow_partial_in_duel: bool
    hide_title_on_front: bool
    feedback_question_reasons: tuple[str, ...]
    judge_mode: str

    def quick_seconds(self, card_content: dict | None = None) -> float:
        if self.question_format == "open_qa":
            return float(settings.OPEN_QA_QUICK_SECONDS)
        answers = (card_content or {}).get("answers") or []
        blanks = max(1, len(answers))
        return float(settings.QUICK_SECONDS) + (blanks - 1) * float(
            settings.EXTRA_BLANK_SECONDS
        )


def validate_card_content(
    question_format: str,
    data: dict,
    *,
    max_blanks: int = 3,
    min_key_points: int = 0,
    max_key_points: int | None = None,
) -> dict:
    """Validate and normalize a cloze or open_qa card content dictionary."""
    if question_format not in QUESTION_FORMATS:
        raise ValueError(f"Unsupported question format: {question_format!r}")
    if not isinstance(data, dict):
        raise ValueError("Card content must be a mapping.")
    prompt = data.get("prompt")
    explanation = data.get("explanation")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Card prompt must be a non-empty string.")
    if not isinstance(explanation, str) or not explanation.strip():
        raise ValueError("Card explanation must be a non-empty string.")

    if question_format == "cloze":
        normalized_prompt = re.sub(r"_{3,}", "___", prompt).strip()
        answers = data.get("answers")
        if not (
            isinstance(answers, list)
            and 1 <= len(answers) <= max_blanks
            and all(isinstance(a, str) and a.strip() for a in answers)
        ):
            raise ValueError(
                f"Cloze card requires 1 to {max_blanks} non-empty answers."
            )
        if normalized_prompt.count("___") != len(answers):
            raise ValueError(
                "Cloze prompt blank count does not match answers count."
            )
        return {
            "format": "cloze",
            "prompt": normalized_prompt,
            "answers": [a.strip() for a in answers],
            "explanation": explanation.strip(),
        }

    # open_qa
    normalized_prompt = prompt.strip()
    if "___" in normalized_prompt:
        raise ValueError("Open Q&A prompt must not contain ___ blank placeholders.")
    reference = data.get("reference")
    if not isinstance(reference, str) or not reference.strip():
        raise ValueError("Open Q&A card requires a non-empty reference answer.")
    raw_points = data.get("key_points")
    if raw_points is None:
        if min_key_points > 0:
            raise ValueError(
                f"Open Q&A card requires at least {min_key_points} key_points."
            )
        raw_points = []
    if not isinstance(raw_points, list) or not all(
        isinstance(p, str) for p in raw_points
    ):
        raise ValueError("Open Q&A key_points must be a list of strings.")
    key_points = [p.strip() for p in raw_points if p.strip()]
    if len(key_points) < min_key_points:
        raise ValueError(
            f"Open Q&A card requires at least {min_key_points} key_points."
        )
    if max_key_points is not None and len(key_points) > max_key_points:
        raise ValueError(
            f"Open Q&A card allows at most {max_key_points} key_points."
        )
    return {
        "format": "open_qa",
        "prompt": normalized_prompt,
        "reference": reference.strip(),
        "key_points": key_points,
        "explanation": explanation.strip(),
    }


def _opt_str(value, name: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise Problem(f"Enter a valid {name} (up to {limit} characters).")
    cleaned = value.strip()
    if len(cleaned) > limit or (required and not cleaned):
        raise Problem(f"Enter a valid {name} (up to {limit} characters).")
    return cleaned


def _opt_list(value, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise Problem(f"{name} must be a list.")
    return value


def _reject_blank_markers(value: str, name: str) -> None:
    if value and _BLANK_MARKER_RE.search(value):
        raise Problem(f"{name} must not contain '___' blank placeholders.")


def _escape_key_part(value: str, *, max_len: int = 80) -> str:
    escaped = (
        value.replace("%", "%25")
        .replace(":", "%3A")
        .replace("#", "%23")
    )
    if len(escaped) > max_len:
        digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
        escaped = f"{escaped[: max_len - 9]}~{digest}"
    return escaped


def _render_via_llm(
    item,
    target,
    *,
    previous=None,
    llm=None,
    max_blanks: int = 3,
    min_key_points: int = 0,
    max_key_points: int | None = None,
) -> tuple[dict, dict]:
    if llm is None:
        from . import ai as llm
    kind, title, text, _, payload = _item_fields(item)
    key, dimension, question_format, spec = _target_fields(target)
    raw_card, meta = llm.render_target_card(
        kind,
        _item_context(kind, title, text, payload),
        {
            "key": key,
            "dimension": dimension,
            "question_format": question_format,
            "spec": spec,
        },
        previous=previous,
    )
    try:
        card = validate_card_content(
            question_format,
            raw_card,
            max_blanks=max_blanks,
            min_key_points=min_key_points,
            max_key_points=max_key_points,
        )
    except ValueError as exc:
        raise ModelError(str(exc)) from exc
    if question_format == "open_qa" and dimension in ("note", "misconception"):
        _check_open_qa_leaks(
            dimension, spec, card["prompt"], card["reference"], card["key_points"]
        )
    return card, meta


def _normalize_attribution(raw_attr, fallback: dict | None = None) -> dict:
    source = raw_attr
    if source is None and fallback:
        picked = {
            k: fallback.get(k)
            for k in ("author", "period", "source")
            if fallback.get(k) not in (None, "")
        }
        source = picked or None
    if source in (None, ""):
        return {}
    if not isinstance(source, dict):
        raise Problem("Attribution must be an object with author, period, or source.")
    result = {}
    for key in ("author", "period", "source"):
        val = _opt_str(source.get(key), key, MAX_ATTR_LENGTH, required=False)
        if val:
            result[key] = val
    return result


def _item_fields(item) -> tuple[str, str, str, str, dict]:
    if isinstance(item, dict):
        kind = item.get("kind") or item.get("type") or ""
        return (
            kind,
            item.get("title") or "",
            item.get("text") or "",
            item.get("source_id") or "",
            item.get("payload") or {},
        )
    return (
        item.kind,
        item.title,
        item.text,
        getattr(item, "source_id", "") or "",
        getattr(item, "payload", None) or {},
    )


def _target_fields(target) -> tuple[str, str, str, dict]:
    if isinstance(target, dict):
        return (
            target["key"],
            target["dimension"],
            target["question_format"],
            target.get("spec") or {},
        )
    return (
        target.key,
        target.dimension,
        target.question_format,
        target.spec or {},
    )


def _clean_answer(text: str) -> str:
    stripped = text.strip().rstrip("。.")
    return stripped or text.strip()


def _item_context(kind: str, title: str, text: str, payload: dict) -> dict:
    ctx = {"type": kind, "title": title, "text": text}
    if kind == "classical":
        ctx["genre"] = payload.get("genre", "")
        if payload.get("attribution"):
            ctx["attribution"] = payload["attribution"]
    elif kind == "passage" and payload.get("attribution"):
        ctx["attribution"] = payload["attribution"]
    return ctx


class _KnowledgeAdapter:
    def parse(self, raw: dict) -> ParsedItem:
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
            raise Problem("Enter source text of up to 24,000 characters.")
        cleaned = text.replace("\r\n", "\n").strip()
        title = _opt_str(raw.get("title"), "title", MAX_TITLE_LENGTH)
        source_id = _opt_str(raw.get("source_id"), "source_id", MAX_SOURCE_ID_LENGTH)
        return ParsedItem(
            kind="knowledge",
            title=title,
            text=cleaned,
            source_id=source_id,
            payload={},
        )

    def plan(self, item, *, llm=None) -> PlanResult:
        if llm is None:
            return PlanResult(targets=[], async_plan=True)
        _, title, text, _, _ = _item_fields(item)
        raw_targets, meta = llm.decompose_knowledge(
            {"type": "knowledge", "title": title, "text": text}
        )
        validated = _validate_decomposed_targets(raw_targets, source_text=text)
        used_keys = set()
        specs = []
        for idx, entry in enumerate(validated, 1):
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", entry["key"]).strip("_").lower()[:48]
            base_key = f"core:{slug}" if slug else f"core:{idx}"
            key = base_key
            suffix = 2
            while key in used_keys:
                key = f"{base_key}_{suffix}"
                suffix += 1
            used_keys.add(key)

            card = validate_card_content("cloze", entry, max_blanks=3)
            spec = {
                "core_focus": entry["core_focus"],
                "concept_type": entry["concept_type"],
                "answers": list(card["answers"]),
            }
            if entry.get("source_quote"):
                spec["source_quote"] = entry["source_quote"]
            if entry.get("group_items"):
                spec["group_items"] = list(entry["group_items"])
            card_meta = {
                **(meta or {}),
                "concept_type": entry["concept_type"],
                "core_focus": entry["core_focus"],
            }
            specs.append(
                TargetSpec(
                    key=key,
                    dimension="core",
                    question_format="cloze",
                    spec=spec,
                    order=idx - 1,
                    card=card,
                    meta=card_meta,
                    needs_llm=False,
                )
            )
        return PlanResult(targets=specs, async_plan=False, meta=meta or {})

    def render(self, item, target, *, previous=None, llm=None) -> tuple[dict, dict]:
        _, _, _, spec = _target_fields(target)
        card, meta = _render_via_llm(
            item, target, previous=previous, llm=llm, max_blanks=3
        )
        _validate_knowledge_target_refresh(spec, card, previous=previous)
        return card, meta


def _has_word_char(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _split_passage_spans(text: str) -> list[tuple[int, int, str]]:
    """Split a passage into (start, end, answer_span) tuples for sentence recall."""
    spans: list[tuple[int, int, str]] = []
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        start, end = match.span()
        # Trim outer whitespace, trailing punctuation, and matching quotes together
        # so stored offsets always match the returned span verbatim.
        while start < end:
            prev = (start, end)
            while start < end and text[start].isspace():
                start += 1
            while end > start and (
                text[end - 1].isspace() or text[end - 1] in _TRAILING_PUNCT
            ):
                end -= 1
            if (
                end - start >= 2
                and text[start] in _MATCHING_QUOTES
                and text[end - 1] == _MATCHING_QUOTES[text[start]]
            ):
                start += 1
                end -= 1
            if (start, end) == prev:
                break
        span = text[start:end]
        if span and _has_word_char(span):
            spans.append((start, end, span))

    if len(spans) >= 2:
        return spans

    # Single-line / single-sentence passage: mask an inner word-bearing clause/span
    # so prompt != "___" and the answer is never pure punctuation.
    if len(spans) == 1:
        start, end, span = spans[0]
        clause_splits = [m.start() for m in re.finditer(r"[，、,;:]", span)]
        for cut_idx in reversed(clause_splits):
            cut = cut_idx + 1
            sub = span[cut:].strip()
            if _has_word_char(sub) and _has_word_char(span[:cut]):
                offset = span.find(sub, cut)
                # Trim trailing non-word punctuation from sub while keeping offsets synced.
                sub_start = start + offset
                sub_end = sub_start + len(sub)
                while sub_end > sub_start and not text[sub_end - 1].isalnum():
                    sub_end -= 1
                while sub_start < sub_end and not text[sub_start].isalnum():
                    sub_start += 1
                if sub_end > sub_start and _has_word_char(text[sub_start:sub_end]):
                    return [(sub_start, sub_end, text[sub_start:sub_end])]
        word_tokens = [
            m for m in re.finditer(r"\S+", span) if _has_word_char(m.group(0))
        ]
        if len(word_tokens) >= 2:
            half = len(word_tokens) // 2
            sub_start = start + word_tokens[half].start()
            sub_end = start + word_tokens[-1].end()
            while sub_end > sub_start and not text[sub_end - 1].isalnum():
                sub_end -= 1
            while sub_start < sub_end and not text[sub_start].isalnum():
                sub_start += 1
            if (
                sub_end > sub_start
                and _has_word_char(text[start:sub_start])
                and _has_word_char(text[sub_start:sub_end])
            ):
                return [(sub_start, sub_end, text[sub_start:sub_end])]
        # Trim outer non-word punctuation from the single span so punctuation stays context.
        core_start, core_end = start, end
        while core_start < core_end and not text[core_start].isalnum():
            core_start += 1
        while core_end > core_start and not text[core_end - 1].isalnum():
            core_end -= 1
        core = text[core_start:core_end]
        word_positions = [i for i, ch in enumerate(core) if ch.isalnum()]
        if len(word_positions) >= 2:
            split_idx = word_positions[len(word_positions) // 2]
            sub_start = core_start + split_idx
            return [(sub_start, core_end, text[sub_start:core_end])]
        return [(core_start, core_end, core)]
    return []


def _render_passage_recitation(text: str, title: str, spec: dict) -> dict:
    span = spec["span"]
    start = spec.get("start")
    end = spec.get("end")
    if (
        isinstance(start, int)
        and isinstance(end, int)
        and not isinstance(start, bool)
        and not isinstance(end, bool)
        and 0 <= start < end <= len(text)
        and text[start:end] == span
    ):
        prompt = text[:start] + "___" + text[end:]
    elif span in text and span != text:
        prompt = text.replace(span, "___", 1)
    else:
        prompt = "背诵原文：___"
    if prompt.strip() == "___":
        prompt = "背诵原文：___"
    explanation = f"原文为「{span}」。"
    if title:
        explanation = f"出自《{title}》，原文为「{span}」。"
    return validate_card_content(
        "cloze",
        {"prompt": prompt, "answers": [span], "explanation": explanation},
        max_blanks=1,
    )


def _strip_answer_tokens(text: str, answers: list[str]) -> str:
    cleaned = text
    for ans in answers:
        core = ans.strip().strip(_BOOK_MARK_STRIP)
        if not core:
            continue
        pattern = rf"[《“\"‘「『（(]*{re.escape(core)}[》”\"’」』）)]*"
        cleaned = re.sub(pattern, " ", cleaned, flags=re.I)
        if len(core) >= 2 and core.endswith(("朝", "代")):
            stem = core[:-1]
            cleaned = re.sub(rf"[《“\"‘「『（(]*{re.escape(stem)}[》”\"’」』）)]*", " ", cleaned, flags=re.I)
    return cleaned


def _non_leaking_passage_cue(title: str, text: str, answers: list[str]) -> str:
    if title:
        title_cue = f"《{title}》"
        if not _prompt_reveals_attribution(title_cue, answers):
            return title_cue
    for line in text.splitlines():
        cleaned = line.strip().rstrip(_TRAILING_PUNCT)
        if not cleaned or not _has_word_char(cleaned):
            continue
        candidate = f"「{cleaned[:24]}」"
        if not _prompt_reveals_attribution(candidate, answers):
            return candidate
        for clause in re.split(r"[，。！？；：、,.;:!?]+", cleaned):
            clause = clause.strip()
            if clause and _has_word_char(clause):
                clause_cue = f"「{clause[:24]}」"
                if not _prompt_reveals_attribution(clause_cue, answers):
                    return clause_cue
        stripped = _strip_answer_tokens(cleaned, answers).strip(" \t·：:，。！？；、,.;:!?-—")
        if stripped and _has_word_char(stripped):
            excerpt_cue = f"「{stripped[:24]}」"
            if not _prompt_reveals_attribution(excerpt_cue, answers):
                return excerpt_cue
    return "这段原文"


def _render_passage_attribution(title: str, text: str, attr: dict) -> dict:
    tested_fields, answers = _select_attribution_fields(attr)
    cue = _non_leaking_passage_cue(title, text, answers)
    author = (attr.get("author") or "").strip()
    period = (attr.get("period") or "").strip()
    source = (attr.get("source") or "").strip()
    period_suffix = "" if period.endswith(("代", "朝")) else "代"

    if tested_fields == ["period", "author"]:
        prompt = f"{cue}的作者是___{period_suffix}的___。"
        explanation = f"{cue}的作者是{period}{period_suffix}的{author}"
        if source:
            explanation += f"（出自{source}）"
        explanation += "。"
    elif tested_fields == ["author"]:
        prompt = f"{cue}的作者是___。"
        explanation = f"{cue}的作者是{author}"
        if source:
            explanation += f"（出自{source}）"
        explanation += "。"
    elif tested_fields == ["source"]:
        prompt = f"{cue}出自___。"
        explanation = f"{cue}出自{source}"
        if period:
            explanation += f"（{period}{period_suffix}）"
        explanation += "。"
    else:
        prompt = f"{cue}创作于___{period_suffix}。"
        explanation = f"{cue}创作于{period}{period_suffix}。"

    return validate_card_content(
        "cloze",
        {"prompt": prompt, "answers": answers, "explanation": explanation},
        max_blanks=2,
    )


class _PassageAdapter:
    def parse(self, raw: dict) -> ParsedItem:
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
            raise Problem("Enter source text of up to 24,000 characters.")
        normalized = text.replace("\r\n", "\n")
        _reject_blank_markers(normalized, "Passage source text")
        title = _opt_str(raw.get("title"), "title", MAX_TITLE_LENGTH)
        _reject_blank_markers(title, "Passage title")
        source_id = _opt_str(raw.get("source_id"), "source_id", MAX_SOURCE_ID_LENGTH)
        attr = _normalize_attribution(raw.get("attribution"), fallback=raw)
        if not _split_passage_spans(normalized):
            raise Problem("Passage text must contain at least one recitable sentence.")
        payload = {"attribution": attr} if attr else {}
        return ParsedItem(
            kind="passage",
            title=title,
            text=normalized,
            source_id=source_id,
            payload=payload,
        )

    def plan(self, item, *, llm=None) -> PlanResult:
        _, title, text, _, payload = _item_fields(item)
        _reject_blank_markers(text, "Passage source text")
        _reject_blank_markers(title, "Passage title")
        spans = _split_passage_spans(text)
        if not spans:
            raise Problem("Passage text must contain at least one recitable sentence.")
        specs: list[TargetSpec] = []
        for idx, (start, end, span) in enumerate(spans, 1):
            spec = {"span": span, "start": start, "end": end}
            card = _render_passage_recitation(text, title, spec)
            specs.append(
                TargetSpec(
                    key=f"line:{idx}",
                    dimension="recitation",
                    question_format="cloze",
                    spec=spec,
                    order=idx - 1,
                    card=card,
                    meta={"generator": "template", "dimension": "recitation"},
                    needs_llm=False,
                )
            )
        attr = (payload or {}).get("attribution") or {}
        tested_fields, _ = _select_attribution_fields(attr)
        if tested_fields:
            card = _render_passage_attribution(title, text, attr)
            specs.append(
                TargetSpec(
                    key="attribution",
                    dimension="attribution",
                    question_format="cloze",
                    spec={"attribution": dict(attr)},
                    order=len(specs),
                    card=card,
                    meta={"generator": "template", "dimension": "attribution"},
                    needs_llm=False,
                )
            )
        return PlanResult(targets=specs, async_plan=False)

    def render(self, item, target, *, previous=None, llm=None) -> tuple[dict, dict]:
        _, title, text, _, payload = _item_fields(item)
        _, dimension, _, spec = _target_fields(target)
        if previous is None:
            if dimension == "attribution":
                attr = spec.get("attribution") or (payload or {}).get("attribution") or {}
                card = _render_passage_attribution(title, text, attr)
                return card, {"generator": "template", "dimension": "attribution"}
            if "span" in spec:
                card = _render_passage_recitation(text, title, spec)
                return card, {"generator": "template", "dimension": "recitation"}
        max_blanks = 1 if dimension == "recitation" else 2 if dimension == "attribution" else 3
        card, meta = _render_via_llm(
            item, target, previous=previous, llm=llm, max_blanks=max_blanks
        )
        if dimension == "recitation" and spec.get("span"):
            _validate_recitation_card(text, spec, card, previous=previous)
        elif dimension == "attribution":
            attr = spec.get("attribution") or (payload or {}).get("attribution") or {}
            _, expected = _select_attribution_fields(attr)
            if expected and card["answers"] != expected:
                raise ModelError(
                    "The generated attribution card did not preserve the target attribution fields."
                )
            if _prompt_reveals_attribution(card["prompt"], card["answers"]):
                raise ModelError("The generated attribution prompt revealed an answer.")
            if previous and _norm_compare(card["prompt"]) == _norm_compare(previous):
                raise ModelError("The refreshed attribution prompt did not change wording.")
        return card, meta


def _cn_ordinal(n: int) -> str:
    return _CN_ORDINAL_WORDS.get(n, f"第{n}") + "个"


def _parse_pos_nums(marker: str, total_occ: int) -> set[int]:
    if marker in ("最后一个", "后一个"):
        return {total_occ} if total_occ >= 1 else set()
    if marker == "前一个":
        return {1} if total_occ >= 1 else set()
    m = re.match(r"^第([一二两三四五六七八九十\d]+)个$", marker)
    if m:
        token = m.group(1)
        val = int(token) if token.isdigit() else _CN_NUMS.get(token)
        return {val} if val and 1 <= val <= total_occ else set()
    m_pre = re.match(r"^前([一二两三四五六七八九十\d]+)个$", marker)
    if m_pre:
        token = m_pre.group(1)
        val = int(token) if token.isdigit() else _CN_NUMS.get(token)
        if val and val >= 1:
            return set(range(1, min(val, total_occ) + 1))
    m_post = re.match(r"^后([一二两三四五六七八九十\d]+)个$", marker)
    if m_post:
        token = m_post.group(1)
        val = int(token) if token.isdigit() else _CN_NUMS.get(token)
        if val and val >= 1:
            return set(range(max(1, total_occ - val + 1), total_occ + 1))
    return set()


def _extract_gloss_context_quote(orig: str, term: str, meaning: str, note: str) -> str:
    """Extract a contextual quote ONLY if it uniquely locates one occurrence of term."""
    if not note:
        return ""
    clean_meaning = _clean_answer(meaning)
    candidates = []
    for m in _NOTE_QUOTE_RE.finditer(note):
        quote = next((g for g in m.groups() if g), "").strip()
        if (
            quote
            and len(quote) > len(term)
            and len(quote) < len(orig)
            and quote.count(term) == 1
            and quote in orig
        ):
            if len(clean_meaning) >= 2 and clean_meaning in quote:
                continue
            candidates.append(quote)
    if not candidates:
        return ""
    candidates.sort(key=len)
    return candidates[0]


def _extract_gloss_position(term: str, meaning: str, pinyin: str, note: str) -> str:
    if not note:
        return ""
    matches = list(_POSITION_PATTERN.finditer(note))
    if not matches:
        return ""
    if len(matches) == 1:
        return matches[0].group(1)
    # Multiple markers (e.g., "前四个…最后一个…"): prefer the clause matching this gloss.
    clauses = re.split(r"[，。；;]+", note)
    if pinyin:
        for clause in clauses:
            m = _POSITION_PATTERN.search(clause)
            if m and pinyin in clause:
                return m.group(1)
    meaning_key = _clean_answer(meaning)
    tokens = [t for t in re.split(r"[、，,;；“”\"']+", meaning_key) if t]
    for min_len in (2, 1):
        for clause in clauses:
            m = _POSITION_PATTERN.search(clause)
            if m and any(len(tok) >= min_len and tok in clause for tok in tokens):
                return m.group(1)
    return matches[-1].group(1)


def _plan_unit_gloss_specs(uid: str, orig: str, glosses: list[dict]) -> list[tuple[str, dict]]:
    """Resolve collision-free keys and unambiguous cues once during planning."""
    escaped_uid = _escape_key_part(uid, max_len=32)
    term_totals: dict[str, int] = {}
    for g in glosses:
        term_totals[g["term"]] = term_totals.get(g["term"], 0) + 1

    # Pass 1: resolve explicit / note-derived disambiguators and track claimed occurrences.
    prelim: list[dict] = []
    claimed_by_term: dict[str, set[int]] = {}
    for gloss in glosses:
        term = gloss["term"]
        meaning = gloss["meaning"]
        pinyin = gloss.get("pinyin", "")
        note = gloss.get("note", "")
        occ_starts = [m.start() for m in re.finditer(re.escape(term), orig)]
        occ_count = len(occ_starts)

        context_quote = (gloss.get("context_quote") or "").strip()
        if context_quote and (context_quote.count(term) != 1 or context_quote not in orig):
            context_quote = ""
        if not context_quote and occ_count > 1:
            context_quote = _extract_gloss_context_quote(orig, term, meaning, note)

        position = (gloss.get("position") or "").strip()
        occ_idx: int | None = gloss.get("occurrence")
        if not position and isinstance(occ_idx, int) and 1 <= occ_idx <= occ_count:
            position = _cn_ordinal(occ_idx)
        if not position and not context_quote and occ_count > 1:
            position = _extract_gloss_position(term, meaning, pinyin, note)

        claimed = claimed_by_term.setdefault(term, set())
        if occ_idx and 1 <= occ_idx <= occ_count:
            claimed.add(occ_idx)
        elif context_quote:
            q_start = orig.find(context_quote)
            if q_start >= 0:
                q_end = q_start + len(context_quote)
                for i, pos in enumerate(occ_starts, 1):
                    if q_start <= pos and pos + len(term) <= q_end:
                        claimed.add(i)
        elif position:
            claimed.update(_parse_pos_nums(position, occ_count))

        prelim.append(
            {
                "gloss": gloss,
                "occ_count": occ_count,
                "context_quote": context_quote,
                "position": position,
                "sense_label": "",
            }
        )

    # Pass 2: ensure every multi-occurrence or repeated-gloss term gets a unique cue.
    seen_terms: dict[str, int] = {}
    used_disambig: dict[str, set[tuple[str, str, str]]] = {}
    results: list[tuple[str, dict]] = []
    for entry in prelim:
        gloss = entry["gloss"]
        term = gloss["term"]
        occ_count = entry["occ_count"]
        count = seen_terms.get(term, 0) + 1
        seen_terms[term] = count

        context_quote = entry["context_quote"]
        position = entry["position"]
        sense_label = entry["sense_label"]
        used = used_disambig.setdefault(term, set())

        needs_cue = occ_count > 1 or term_totals[term] > 1
        if needs_cue:
            if not context_quote and not position:
                claimed = claimed_by_term.setdefault(term, set())
                unclaimed = [i for i in range(1, occ_count + 1) if i not in claimed]
                if unclaimed:
                    pick = unclaimed[0]
                    claimed.add(pick)
                    position = _cn_ordinal(pick)
                else:
                    sense_label = f"义项{count}"
            elif (context_quote, position, sense_label) in used:
                claimed = claimed_by_term.setdefault(term, set())
                unclaimed = [i for i in range(1, occ_count + 1) if i not in claimed]
                if unclaimed:
                    pick = unclaimed[0]
                    claimed.add(pick)
                    context_quote = ""
                    position = _cn_ordinal(pick)
                else:
                    context_quote = ""
                    position = ""
                    sense_label = f"义项{count}"

        used.add((context_quote, position, sense_label))
        escaped_term = _escape_key_part(term, max_len=64)
        key = (
            f"gloss:u{escaped_uid}:{escaped_term}"
            if count == 1
            else f"gloss:u{escaped_uid}:{escaped_term}#{count}"
        )
        spec = {
            "unit_id": uid,
            "original": orig,
            "term": term,
            "meaning": gloss["meaning"],
            "category": gloss.get("category", ""),
            "pinyin": gloss.get("pinyin", ""),
            "note": gloss.get("note", ""),
        }
        if context_quote:
            spec["context_quote"] = context_quote
        if position:
            spec["position"] = position
        if sense_label:
            spec["sense_label"] = sense_label
        results.append((key, spec))
    return results


def _render_classical_gloss(title: str, spec: dict) -> dict:
    orig = spec["original"].strip()
    term = spec["term"].strip()
    meaning = spec["meaning"].strip()
    pinyin = (spec.get("pinyin") or "").strip()
    note = (spec.get("note") or "").strip()
    category = (spec.get("category") or "").strip()
    context_quote = (spec.get("context_quote") or "").strip()
    position = (spec.get("position") or "").strip()
    sense_label = (spec.get("sense_label") or "").strip()

    if context_quote:
        prompt = f"《{title}》：“{orig}”中“{context_quote}”里的“{term}”的意思是___。"
    elif position:
        prompt = f"《{title}》：“{orig}”中{position}“{term}”的意思是___。"
    elif sense_label:
        prompt = f"《{title}》：“{orig}”句中“{term}”（{sense_label}）的意思是___。"
    else:
        prompt = f"《{title}》：“{orig}”句中“{term}”的意思是___。"

    answer = _clean_answer(meaning)
    parts = [f"“{term}”：{meaning}"]
    if pinyin:
        parts.append(f"读音：{pinyin}")
    if category:
        parts.append(f"词类：{category}")
    if note:
        parts.append(f"提示：{note}")
    explanation = "\n".join(parts)
    return validate_card_content(
        "cloze",
        {"prompt": prompt, "answers": [answer], "explanation": explanation},
        max_blanks=1,
    )


def _render_classical_unit_translation(title: str, genre: str, spec: dict) -> dict:
    orig = spec["original"].strip()
    trans = spec["translation"].strip()
    kind_label = "诗句" if genre == "古诗词" else "文言"
    prompt = f"请用现代汉语翻译《{title}》中的这段{kind_label}：\n“{orig}”"
    key_points = list(spec.get("key_points") or [])
    explanation_parts = [f"参考译文：{trans}"]
    if key_points:
        explanation_parts.append("重点字词：" + "；".join(key_points))
    context_note = (spec.get("context_note") or "").strip()
    if context_note:
        explanation_parts.append(f"背景提示：{context_note}")
    full_trans = (spec.get("full_translation") or "").strip()
    if full_trans and full_trans != trans:
        explanation_parts.append(f"全文译文：{full_trans}")
    return validate_card_content(
        "open_qa",
        {
            "prompt": prompt,
            "reference": trans,
            "key_points": key_points,
            "explanation": "\n".join(explanation_parts),
        },
    )


def _render_classical_key_detail(title: str, spec: dict) -> dict:
    focus = spec["focus"].strip()
    insight = spec["insight"].strip()
    quote = (spec.get("evidence_quote") or "").strip()
    prompt = focus if f"《{title}》" in focus else f"《{title}》：{focus}"
    if quote and quote.rstrip("。.") not in focus:
        prompt = f"{prompt}\n相关原文：“{quote}”"
    explanation = insight
    if quote:
        explanation = f"{insight}\n原文依据：“{quote}”"
    return validate_card_content(
        "open_qa",
        {
            "prompt": prompt,
            "reference": insight,
            "key_points": [],
            "explanation": explanation,
        },
    )


def _render_classical_theme(title: str, spec: dict) -> dict:
    core = spec["core_message"].strip()
    bg = (spec.get("background") or "").strip()
    prompt = f"《{title}》主要表达了怎样的中心思想或情感？"
    explanation = f"{core}\n写作背景：{bg}" if bg else core
    return validate_card_content(
        "open_qa",
        {
            "prompt": prompt,
            "reference": core,
            "key_points": [],
            "explanation": explanation,
        },
    )


def _render_classical_character(title: str, spec: dict) -> dict:
    name = spec["name"].strip()
    traits = [t.strip() for t in (spec.get("traits") or []) if isinstance(t, str) and t.strip()]
    analysis = (spec.get("analysis") or "").strip()
    prompt = f"在《{title}》中，{name}展现出怎样的人物形象或品质？"
    reference = analysis or "、".join(traits)
    explanation_parts = []
    if traits:
        explanation_parts.append(f"人物特点：{'、'.join(traits)}")
    if analysis:
        explanation_parts.append(analysis)
    return validate_card_content(
        "open_qa",
        {
            "prompt": prompt,
            "reference": reference,
            "key_points": traits,
            "explanation": "\n".join(explanation_parts) or reference,
        },
    )


class _ClassicalAdapter:
    def parse(self, raw: dict) -> ParsedItem:
        translation = raw.get("translation")
        comprehension = raw.get("comprehension")
        if not isinstance(translation, dict):
            raise Problem("Classical item requires a translation mapping.")
        if not isinstance(comprehension, dict):
            raise Problem("Classical item requires a comprehension mapping.")

        t_sid = _opt_str(translation.get("source_id"), "source_id", MAX_SOURCE_ID_LENGTH)
        c_sid = _opt_str(comprehension.get("source_id"), "source_id", MAX_SOURCE_ID_LENGTH)
        if t_sid and c_sid and t_sid != c_sid:
            raise Problem("Translation and comprehension source_id do not match.")
        raw_sid = _opt_str(raw.get("source_id"), "source_id", MAX_SOURCE_ID_LENGTH)
        raw_id = _opt_str(raw.get("id"), "id", MAX_SOURCE_ID_LENGTH)
        source_id = raw_sid or raw_id or t_sid or c_sid
        if not source_id:
            raise Problem(f"Enter a valid source_id (up to {MAX_SOURCE_ID_LENGTH} characters).")

        t_cat = _opt_str(translation.get("category"), "genre", 32)
        c_cat = _opt_str(comprehension.get("category"), "genre", 32)
        if t_cat and c_cat and t_cat != c_cat:
            raise Problem("Translation and comprehension category do not match.")
        raw_cat = _opt_str(raw.get("category"), "category", 32)
        raw_genre = _opt_str(raw.get("genre"), "genre", 32)
        genre = raw_cat or raw_genre or t_cat or c_cat
        if genre not in CLASSICAL_GENRES:
            raise Problem("Classical genre/category must be 古诗词 or 文言文.")

        raw_title = _opt_str(raw.get("title"), "title", MAX_TITLE_LENGTH)
        t_title = _opt_str(translation.get("title"), "title", MAX_TITLE_LENGTH)
        c_title = _opt_str(comprehension.get("title"), "title", MAX_TITLE_LENGTH)
        title = raw_title or t_title or c_title
        if not title:
            raise Problem(f"Enter a valid title (up to {MAX_TITLE_LENGTH} characters).")
        _reject_blank_markers(title, "Classical title")

        attr = _normalize_attribution(
            raw.get("attribution")
            if raw.get("attribution") is not None
            else translation.get("attribution")
        )

        raw_units = translation.get("units")
        if not isinstance(raw_units, list) or not raw_units:
            raise Problem("Classical translation requires a non-empty units list.")

        norm_units = []
        seen_unit_ids = set()
        for idx, unit in enumerate(raw_units, 1):
            if not isinstance(unit, dict):
                raise Problem(f"Classical translation unit #{idx} must be an object.")
            uid = unit.get("id")
            if isinstance(uid, bool) or not isinstance(uid, (int, str)):
                raise Problem(f"Classical translation unit #{idx} requires a string or integer id.")
            uid_str = str(uid).strip()
            if not uid_str or len(uid_str) > 32:
                raise Problem(f"Classical translation unit #{idx} requires a valid id.")
            if uid_str in seen_unit_ids:
                raise Problem(f"Duplicate classical unit id: {uid_str}.")
            seen_unit_ids.add(uid_str)
            original = unit.get("original")
            if not isinstance(original, str) or not original.strip():
                raise Problem(f"Classical unit {uid_str} requires non-empty original text.")
            clean_original = original.replace("\r\n", "\n").strip()
            _reject_blank_markers(clean_original, f"Classical unit {uid_str} original text")

            unit_trans = unit.get("translation")
            if unit_trans is not None and not isinstance(unit_trans, str):
                raise Problem(f"Classical unit {uid_str} translation must be a string.")

            norm_notes = []
            raw_notes = _opt_list(unit.get("notes"), f"Classical unit {uid_str} notes")
            for note in raw_notes:
                if not isinstance(note, dict):
                    raise Problem(f"Classical unit {uid_str} note must be an object.")
                ntype = _opt_str(note.get("type"), "note type", 64, required=True)
                nexp = _opt_str(note.get("explanation"), "note explanation", 2000, required=True)
                norm_notes.append({"type": ntype, "explanation": nexp})

            norm_glosses = []
            raw_glosses = _opt_list(unit.get("glosses"), f"Classical unit {uid_str} glosses")
            for gloss in raw_glosses:
                if not isinstance(gloss, dict):
                    raise Problem(f"Classical unit {uid_str} gloss must be an object.")
                term = _opt_str(gloss.get("term"), "gloss term", 64, required=True)
                _reject_blank_markers(term, f"Classical unit {uid_str} gloss term")
                meaning = _opt_str(
                    gloss.get("meaning"), "gloss meaning", 1000, required=True
                )
                entry = {"term": term, "meaning": meaning}
                for opt_k, lim in (
                    ("category", 64),
                    ("pinyin", 120),
                    ("note", 1000),
                    ("context_quote", 120),
                    ("position", 32),
                ):
                    opt_v = _opt_str(gloss.get(opt_k), opt_k, lim)
                    if opt_v:
                        if opt_k in ("context_quote", "position"):
                            _reject_blank_markers(opt_v, f"Classical gloss {opt_k}")
                        entry[opt_k] = opt_v
                if gloss.get("occurrence") is not None:
                    occ = gloss.get("occurrence")
                    if isinstance(occ, bool) or not isinstance(occ, int) or occ < 1:
                        raise Problem(
                            f"Classical unit {uid_str} gloss occurrence must be a positive integer."
                        )
                    entry["occurrence"] = occ
                norm_glosses.append(entry)

            norm_unit = {
                "id": uid_str,
                "original": clean_original,
                "translation": (unit_trans or "").strip(),
                "notes": norm_notes,
                "glosses": norm_glosses,
            }
            if unit.get("paragraph") is not None:
                para = unit.get("paragraph")
                if isinstance(para, bool) or not isinstance(para, (int, str)):
                    raise Problem(
                        f"Classical unit {uid_str} paragraph must be an integer or string."
                    )
                norm_unit["paragraph"] = para
            norm_units.append(norm_unit)

        norm_translation = {
            "units": norm_units,
        }
        for opt_k in ("title_translation", "context_note", "full_translation"):
            val = _opt_str(translation.get(opt_k), opt_k, 8000)
            if val:
                norm_translation[opt_k] = val

        norm_comprehension = _normalize_comprehension(comprehension, seen_unit_ids)

        raw_source = raw.get("source")
        canonical_text = ""
        if raw_source is not None:
            if not isinstance(raw_source, dict):
                raise Problem("Classical source must be an object.")
            src_text = raw_source.get("text")
            if src_text is not None:
                if not isinstance(src_text, str):
                    raise Problem("Classical source text must be a string.")
                canonical_text = src_text.replace("\r\n", "\n").strip()
        if not canonical_text:
            canonical_text = "\n".join(u["original"] for u in norm_units)
        if not canonical_text or len(canonical_text) > MAX_TEXT_LENGTH:
            raise Problem("Enter source text of up to 24,000 characters.")
        _reject_blank_markers(canonical_text, "Classical source text")

        payload = {
            "genre": genre,
            "translation": norm_translation,
            "comprehension": norm_comprehension,
        }
        if attr:
            payload["attribution"] = attr

        parsed = ParsedItem(
            kind="classical",
            title=title,
            text=canonical_text,
            source_id=source_id,
            payload=payload,
        )
        if not self.plan(parsed).targets:
            raise Problem(
                "Classical item must produce at least one testable target."
            )
        return parsed

    def plan(self, item, *, llm=None) -> PlanResult:
        _, title, _, _, payload = _item_fields(item)
        _reject_blank_markers(title, "Classical title")
        genre = payload.get("genre", "")
        translation = payload.get("translation") or {}
        comprehension = payload.get("comprehension") or {}
        units = translation.get("units") or []
        unit_originals = {str(u["id"]): u["original"] for u in units}
        context_note = (translation.get("context_note") or "").strip()
        full_translation = (translation.get("full_translation") or "").strip()

        specs: list[TargetSpec] = []
        order = 0

        # 1. Translation-side targets per unit: glosses, unit_translation, notes.
        for unit in units:
            uid = str(unit["id"])
            escaped_uid = _escape_key_part(uid, max_len=32)
            orig = unit["original"]
            _reject_blank_markers(orig, f"Classical unit {uid} original text")
            glosses = unit.get("glosses") or []

            for key, spec in _plan_unit_gloss_specs(uid, orig, glosses):
                _reject_blank_markers(spec["term"], f"Classical unit {uid} gloss term")
                card = _render_classical_gloss(title, spec)
                specs.append(
                    TargetSpec(
                        key=key,
                        dimension="gloss",
                        question_format="cloze",
                        spec=spec,
                        order=order,
                        card=card,
                        meta={"generator": "template", "dimension": "gloss"},
                        needs_llm=False,
                    )
                )
                order += 1

            unit_trans = (unit.get("translation") or "").strip()
            if unit_trans:
                key_points = [
                    f"{g['term']}：{_clean_answer(g['meaning'])}" for g in glosses[:5]
                ]
                spec = {
                    "unit_id": uid,
                    "original": orig,
                    "translation": unit_trans,
                    "key_points": key_points,
                }
                if context_note:
                    spec["context_note"] = context_note
                if full_translation:
                    spec["full_translation"] = full_translation
                card = _render_classical_unit_translation(title, genre, spec)
                specs.append(
                    TargetSpec(
                        key=f"unit_trans:u{escaped_uid}",
                        dimension="unit_translation",
                        question_format="open_qa",
                        spec=spec,
                        order=order,
                        card=card,
                        meta={"generator": "template", "dimension": "unit_translation"},
                        needs_llm=False,
                    )
                )
                order += 1

            for n_idx, note in enumerate(unit.get("notes") or []):
                spec = {
                    "unit_id": uid,
                    "original": orig,
                    "note_type": note["type"],
                    "explanation": note["explanation"],
                }
                specs.append(
                    TargetSpec(
                        key=f"note:u{escaped_uid}:{n_idx}",
                        dimension="note",
                        question_format="open_qa",
                        spec=spec,
                        order=order,
                        card=None,
                        meta=None,
                        needs_llm=True,
                    )
                )
                order += 1

        # 2. Comprehension-side core targets: key_details, theme, characters, misconceptions.
        # (structure and takeaways are intentionally excluded as standalone targets in v1.)
        for d_idx, detail in enumerate(comprehension.get("key_details") or []):
            _reject_blank_markers(detail["focus"], "Classical key_detail focus")
            _reject_blank_markers(
                detail.get("evidence_quote", ""), "Classical key_detail evidence_quote"
            )
            spec = {
                "focus": detail["focus"],
                "insight": detail["insight"],
                "evidence_quote": detail.get("evidence_quote", ""),
                "evidence_unit_ids": list(detail.get("evidence_unit_ids") or []),
            }
            card = _render_classical_key_detail(title, spec)
            specs.append(
                TargetSpec(
                    key=f"detail:{d_idx}",
                    dimension="key_detail",
                    question_format="open_qa",
                    spec=spec,
                    order=order,
                    card=card,
                    meta={"generator": "template", "dimension": "key_detail"},
                    needs_llm=False,
                )
            )
            order += 1

        theme = comprehension.get("theme") or {}
        if theme.get("core_message"):
            background = (
                theme.get("background")
                or context_note
                or ""
            ).strip()
            spec = {
                "core_message": theme["core_message"],
                "background": background,
                "evidence_unit_ids": list(theme.get("evidence_unit_ids") or []),
            }
            card = _render_classical_theme(title, spec)
            specs.append(
                TargetSpec(
                    key="theme",
                    dimension="theme",
                    question_format="open_qa",
                    spec=spec,
                    order=order,
                    card=card,
                    meta={"generator": "template", "dimension": "theme"},
                    needs_llm=False,
                )
            )
            order += 1

        for c_idx, char in enumerate(comprehension.get("characters") or []):
            _reject_blank_markers(char["name"], "Classical character name")
            spec = {
                "name": char["name"],
                "traits": list(char.get("traits") or []),
                "analysis": char.get("analysis", ""),
                "evidence_unit_ids": list(char.get("evidence_unit_ids") or []),
            }
            card = _render_classical_character(title, spec)
            specs.append(
                TargetSpec(
                    key=f"character:{c_idx}",
                    dimension="character",
                    question_format="open_qa",
                    spec=spec,
                    order=order,
                    card=card,
                    meta={"generator": "template", "dimension": "character"},
                    needs_llm=False,
                )
            )
            order += 1

        for m_idx, mis in enumerate(comprehension.get("misconceptions") or []):
            ev_ids = [str(x) for x in (mis.get("evidence_unit_ids") or [])]
            ev_quotes = [unit_originals[eid] for eid in ev_ids if eid in unit_originals]
            spec = {
                "myth": mis["myth"],
                "correction": mis["correction"],
                "evidence_unit_ids": list(mis.get("evidence_unit_ids") or []),
                "evidence_quotes": ev_quotes,
            }
            specs.append(
                TargetSpec(
                    key=f"misconception:{m_idx}",
                    dimension="misconception",
                    question_format="open_qa",
                    spec=spec,
                    order=order,
                    card=None,
                    meta=None,
                    needs_llm=True,
                )
            )
            order += 1

        return PlanResult(targets=specs, async_plan=False)

    def render(self, item, target, *, previous=None, llm=None) -> tuple[dict, dict]:
        _, title, _, _, payload = _item_fields(item)
        _, dimension, _, spec = _target_fields(target)
        genre = (payload or {}).get("genre", "")

        template_card = None
        if dimension == "gloss":
            template_card = _render_classical_gloss(title, spec)
        elif dimension == "unit_translation":
            template_card = _render_classical_unit_translation(title, genre, spec)
        elif dimension == "key_detail":
            template_card = _render_classical_key_detail(title, spec)
        elif dimension == "theme":
            template_card = _render_classical_theme(title, spec)
        elif dimension == "character":
            template_card = _render_classical_character(title, spec)

        if previous is None and template_card is not None:
            return template_card, {"generator": "template", "dimension": dimension}

        requires_points = dimension in ("note", "misconception")
        card, meta = _render_via_llm(
            item,
            target,
            previous=previous,
            llm=llm,
            max_blanks=1 if dimension == "gloss" else 3,
            min_key_points=1 if requires_points else 0,
            max_key_points=3 if requires_points else None,
        )
        if previous and _norm_compare(card["prompt"]) == _norm_compare(previous):
            raise ModelError("The refreshed classical prompt did not change wording.")
        if template_card is not None:
            card = _anchor_classical_rephrase(dimension, title, spec, template_card, card)
        return card, meta


def _anchor_classical_rephrase(
    dimension: str, title: str, spec: dict, template_card: dict, card: dict
) -> dict:
    """Keep fixed source quote, grading answers/reference, and back context on rephrase."""
    prompt = card["prompt"]
    norm_prompt = _norm_compare(prompt)
    if dimension == "gloss":
        term = spec["term"].strip()
        if term not in prompt:
            raise ModelError("The refreshed gloss prompt dropped the tested term.")
        if card["answers"] != template_card["answers"]:
            raise ModelError("The refreshed gloss card changed the target meaning.")
        if spec.get("context_quote") and spec["context_quote"] not in prompt:
            raise ModelError("The refreshed gloss prompt dropped the locating quote.")
        if spec.get("position") and spec["position"] not in prompt:
            raise ModelError("The refreshed gloss prompt dropped the occurrence cue.")
        expected_norm = _norm_compare(template_card["answers"][0])
        if len(expected_norm) >= 2 and expected_norm in norm_prompt:
            raise ModelError("The refreshed gloss prompt revealed the answer.")
        return {
            **template_card,
            "prompt": prompt,
        }

    if dimension == "unit_translation":
        orig = spec["original"].strip()
        if _norm_compare(orig) not in norm_prompt:
            raise ModelError(
                "The refreshed translation prompt did not keep the assigned unit's original text."
            )
        if _norm_compare(card["reference"]) != _norm_compare(template_card["reference"]):
            raise ModelError(
                "The refreshed translation card changed the assigned unit's grading reference."
            )
        ref_norm = _norm_compare(template_card["reference"])
        if len(ref_norm) >= 4 and ref_norm in norm_prompt:
            raise ModelError("The refreshed translation prompt revealed the translation.")
        return {
            **template_card,
            "prompt": prompt,
        }

    if dimension == "character":
        name = spec["name"].strip()
        if name not in prompt:
            raise ModelError("The refreshed character prompt dropped the character name.")
    elif dimension == "theme" and title and title not in prompt:
        raise ModelError("The refreshed theme prompt dropped the work title.")

    if _norm_compare(card["reference"]) != _norm_compare(template_card["reference"]):
        raise ModelError("The refreshed classical card changed the target grading reference.")
    ref_norm = _norm_compare(template_card["reference"])
    if len(ref_norm) >= 4 and ref_norm in norm_prompt:
        raise ModelError("The refreshed classical prompt revealed the reference answer.")
    return {
        **template_card,
        "prompt": prompt,
    }


def _opt_unit_ids(value, name: str, valid_unit_ids: set[str]) -> list:
    raw = _opt_list(value, name)
    normalized = []
    for entry in raw:
        if isinstance(entry, bool) or not isinstance(entry, (int, str)):
            raise Problem(f"{name} entries must be unit IDs.")
        uid_str = str(entry).strip()
        if not uid_str or uid_str not in valid_unit_ids:
            raise Problem(f"{name} references unknown unit id: {uid_str!r}.")
        normalized.append(entry if isinstance(entry, int) else uid_str)
    return normalized


def _normalize_comprehension(comp: dict, valid_unit_ids: set[str]) -> dict:
    result = {}

    raw_details = _opt_list(comp.get("key_details"), "Classical comprehension key_details")
    details = []
    for d in raw_details:
        if not isinstance(d, dict):
            raise Problem("Each key_detail entry must be an object.")
        focus = _opt_str(d.get("focus"), "key_detail focus", 1000, required=True)
        _reject_blank_markers(focus, "Classical key_detail focus")
        insight = _opt_str(d.get("insight"), "key_detail insight", 2000, required=True)
        entry = {"focus": focus, "insight": insight}
        quote = _opt_str(d.get("evidence_quote"), "evidence_quote", 1000)
        if quote:
            _reject_blank_markers(quote, "Classical key_detail evidence_quote")
            entry["evidence_quote"] = quote
        if d.get("evidence_unit_ids") is not None:
            entry["evidence_unit_ids"] = _opt_unit_ids(
                d.get("evidence_unit_ids"), "key_detail evidence_unit_ids", valid_unit_ids
            )
        details.append(entry)
    if details:
        result["key_details"] = details

    raw_theme = comp.get("theme")
    if raw_theme is not None:
        if not isinstance(raw_theme, dict):
            raise Problem("Classical comprehension theme must be an object.")
        core = _opt_str(raw_theme.get("core_message"), "theme core_message", 2000)
        if core:
            theme_entry = {"core_message": core}
            bg = _opt_str(raw_theme.get("background"), "theme background", 2000)
            if bg:
                theme_entry["background"] = bg
            if raw_theme.get("evidence_unit_ids") is not None:
                theme_entry["evidence_unit_ids"] = _opt_unit_ids(
                    raw_theme.get("evidence_unit_ids"),
                    "theme evidence_unit_ids",
                    valid_unit_ids,
                )
            result["theme"] = theme_entry

    raw_chars = _opt_list(comp.get("characters"), "Classical comprehension characters")
    chars = []
    for c in raw_chars:
        if not isinstance(c, dict):
            raise Problem("Each character entry must be an object.")
        name = _opt_str(c.get("name"), "character name", 120, required=True)
        _reject_blank_markers(name, "Classical character name")
        traits = _opt_list(c.get("traits"), "Character traits")
        if not all(isinstance(t, str) for t in traits):
            raise Problem("Character traits must be a list of strings.")
        clean_traits = [t.strip() for t in traits if t.strip()]
        analysis = _opt_str(c.get("analysis"), "character analysis", 2000)
        if not clean_traits and not analysis:
            raise Problem("Each character entry requires traits or analysis.")
        entry = {"name": name, "traits": clean_traits, "analysis": analysis}
        if c.get("evidence_unit_ids") is not None:
            entry["evidence_unit_ids"] = _opt_unit_ids(
                c.get("evidence_unit_ids"), "character evidence_unit_ids", valid_unit_ids
            )
        chars.append(entry)
    if chars:
        result["characters"] = chars

    raw_mis = _opt_list(
        comp.get("misconceptions"), "Classical comprehension misconceptions"
    )
    misconceptions = []
    for m in raw_mis:
        if not isinstance(m, dict):
            raise Problem("Each misconception entry must be an object.")
        myth = _opt_str(m.get("myth"), "misconception myth", 1000, required=True)
        correction = _opt_str(
            m.get("correction"), "misconception correction", 2000, required=True
        )
        entry = {"myth": myth, "correction": correction}
        if m.get("evidence_unit_ids") is not None:
            entry["evidence_unit_ids"] = _opt_unit_ids(
                m.get("evidence_unit_ids"),
                "misconception evidence_unit_ids",
                valid_unit_ids,
            )
        misconceptions.append(entry)
    if misconceptions:
        result["misconceptions"] = misconceptions

    # Preserve non-v1 sections cleanly in payload for future extensibility / display.
    for passthrough in ("structure", "takeaways"):
        if comp.get(passthrough) is not None:
            result[passthrough] = comp[passthrough]

    return result


_REGISTRY = {
    "knowledge": _KnowledgeAdapter(),
    "passage": _PassageAdapter(),
    "classical": _ClassicalAdapter(),
}


def _adapter_for(kind):
    if not isinstance(kind, str):
        raise Problem("Type must be knowledge, passage, or classical.")
    adapter = _REGISTRY.get(kind)
    if adapter is None:
        raise Problem("Type must be knowledge, passage, or classical.")
    return adapter


def parse_item(raw: dict) -> ParsedItem:
    """Validate and normalize raw import data for any supported knowledge kind."""
    if not isinstance(raw, dict):
        raise Problem("Expected an object.")
    kind = raw.get("type")
    if (
        kind in (None, "")
        and isinstance(raw.get("translation"), dict)
        and isinstance(raw.get("comprehension"), dict)
    ):
        kind = "classical"
    return _adapter_for(kind).parse(raw)


def plan_targets(item, *, llm=None) -> PlanResult:
    """Decompose an item into ordered TargetSpec entries without touching the DB."""
    kind, _, _, _, _ = _item_fields(item)
    return _adapter_for(kind).plan(item, llm=llm)


def render_card(item, target, *, previous=None, llm=None) -> tuple[dict, dict]:
    """Render and validate a Card content dict + metadata for one Target."""
    kind, _, _, _, _ = _item_fields(item)
    return _adapter_for(kind).render(item, target, previous=previous, llm=llm)


def policy_for(
    kind: str, question_format: str = "cloze", *, dimension: str | None = None
) -> GradingPolicy:
    """Return the unified grading, timing, display, and feedback policy."""
    if not isinstance(kind, str) or kind not in _REGISTRY:
        raise ValueError(f"Unsupported kind: {kind!r}")
    if not isinstance(question_format, str) or question_format not in QUESTION_FORMATS:
        raise ValueError(f"Unsupported question format: {question_format!r}")

    allow_partial = kind in ("knowledge", "classical")
    hide_title = kind in ("knowledge", "passage")
    feedback_reasons = (
        OPEN_QA_QUESTION_REASONS
        if question_format == "open_qa"
        else CLOZE_QUESTION_REASONS
    )
    if question_format == "open_qa":
        judge_mode = "open_qa"
    elif kind == "passage":
        judge_mode = "exact_term" if dimension == "attribution" else "verbatim"
    else:
        judge_mode = "semantic_cloze"

    return GradingPolicy(
        kind=kind,
        question_format=question_format,
        allow_partial_in_duel=allow_partial,
        hide_title_on_front=hide_title,
        feedback_question_reasons=feedback_reasons,
        judge_mode=judge_mode,
    )
