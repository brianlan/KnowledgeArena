"""Unified content-strategy layer for knowledge, passage, and classical items.

Exposes four public entry points — parse_item, plan_targets, render_card,
policy_for — plus validate_card_content and small immutable data containers.
This module stays ORM-free so callers and tests exercise it directly on plain
data and optional injected LLM adapters.
"""

from dataclasses import dataclass, field
import re

from django.conf import settings

from .ai import ModelError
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

_SENTENCE_SPLIT_RE = re.compile(r"[^。！？；!?;。\n]+[。！？；!?;]?")
_TRAILING_PUNCT = "，。！？；：、,.;:!?"
_MATCHING_QUOTES = {"“": "”", "‘": "’", '"': '"', "'": "'"}
_POSITION_CLUES = ("最后一个", "第一个", "第二个", "第三个", "前一个", "后一个")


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
    question_format: str, data: dict, *, max_blanks: int = 3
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
    raw_points = data.get("key_points", [])
    if raw_points is None:
        raw_points = []
    if not isinstance(raw_points, list) or not all(
        isinstance(p, str) for p in raw_points
    ):
        raise ValueError("Open Q&A key_points must be a list of strings.")
    key_points = [p.strip() for p in raw_points if p.strip()]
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
        if not isinstance(raw_targets, list) or not 1 <= len(raw_targets) <= 4:
            raise ModelError("Knowledge decomposition must return 1 to 4 targets.")
        used_keys = set()
        specs = []
        for idx, entry in enumerate(raw_targets, 1):
            if not isinstance(entry, dict):
                raise ModelError("Invalid decomposed knowledge target.")
            raw_key = str(entry.get("key") or "").strip()
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_key).strip("_").lower()[:48]
            base_key = f"core:{slug}" if slug else f"core:{idx}"
            key = base_key
            suffix = 2
            while key in used_keys:
                key = f"{base_key}_{suffix}"
                suffix += 1
            used_keys.add(key)
            try:
                card = validate_card_content("cloze", entry, max_blanks=3)
            except ValueError as exc:
                raise ModelError(str(exc)) from exc
            spec = {
                "core_focus": str(entry.get("core_focus") or "").strip(),
                "concept_type": str(entry.get("concept_type") or "single").strip(),
            }
            card_meta = {
                **(meta or {}),
                "concept_type": spec["concept_type"],
                "core_focus": spec["core_focus"],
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
            card = validate_card_content(question_format, raw_card, max_blanks=3)
        except ValueError as exc:
            raise ModelError(str(exc)) from exc
        return card, meta


def _split_passage_spans(text: str) -> list[tuple[int, int, str]]:
    """Split a passage into (start, end, answer_span) tuples for sentence recall."""
    spans: list[tuple[int, int, str]] = []
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        seg_start, seg_end = match.span()
        raw = match.group(0)
        # Trim outer whitespace and trailing sentence/clause punctuation from the answer.
        lead = len(raw) - len(raw.lstrip())
        trail_ws = len(raw) - len(raw.rstrip())
        start = seg_start + lead
        end = seg_end - trail_ws
        while end > start and text[end - 1] in _TRAILING_PUNCT:
            end -= 1
        while (
            end - start >= 2
            and text[start] in _MATCHING_QUOTES
            and text[end - 1] == _MATCHING_QUOTES[text[start]]
        ):
            start += 1
            end -= 1
        span = text[start:end].strip()
        if span:
            spans.append((start, end, span))

    if len(spans) >= 2:
        return spans

    # Single-line / single-sentence passage: mask an inner clause so prompt != "___".
    if len(spans) == 1:
        start, end, span = spans[0]
        clause_splits = [m.start() for m in re.finditer(r"[，、,;:]", span)]
        if clause_splits:
            cut = clause_splits[-1] + 1
            sub = span[cut:].strip()
            if sub and span[:cut].strip():
                offset = span.find(sub, cut)
                return [(start + offset, start + offset + len(sub), sub)]
        words = list(re.finditer(r"\S+", span))
        if len(words) >= 2:
            half = len(words) // 2
            sub_start = start + words[half].start()
            sub_end = start + words[-1].end()
            return [(sub_start, sub_end, text[sub_start:sub_end])]
        if len(span) >= 2:
            half = len(span) // 2
            return [(start + half, end, span[half:])]
        return [(start, end, span)]
    return []


def _render_passage_recitation(text: str, title: str, spec: dict) -> dict:
    span = spec["span"]
    start = spec.get("start")
    end = spec.get("end")
    if (
        isinstance(start, int)
        and isinstance(end, int)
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


def _render_passage_attribution(title: str, text: str, attr: dict) -> dict:
    cue = f"《{title}》" if title else f"「{_first_clause(text)}」"
    author = attr.get("author", "")
    period = attr.get("period", "")
    source = attr.get("source", "")
    period_suffix = "" if period.endswith(("代", "朝")) else "代"

    if period and author and source:
        prompt = f"{cue}出自___，作者是___{period_suffix}的___。"
        answers = [source, period, author]
        explanation = f"{cue}出自{source}，作者是{period}{period_suffix}的{author}。"
    elif period and author:
        prompt = f"{cue}的作者是___{period_suffix}的___。"
        answers = [period, author]
        explanation = f"{cue}的作者是{period}{period_suffix}的{author}。"
    elif source and author:
        prompt = f"{cue}出自___，作者是___。"
        answers = [source, author]
        explanation = f"{cue}出自{source}，作者是{author}。"
    elif author:
        prompt = f"{cue}的作者是___。"
        answers = [author]
        explanation = f"{cue}的作者是{author}。"
    elif source:
        prompt = f"{cue}出自___。"
        answers = [source]
        explanation = f"{cue}出自{source}。"
    else:
        prompt = f"{cue}创作于___{period_suffix}。"
        answers = [period]
        explanation = f"{cue}创作于{period}{period_suffix}。"

    return validate_card_content(
        "cloze",
        {"prompt": prompt, "answers": answers, "explanation": explanation},
        max_blanks=3,
    )


def _first_clause(text: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip().rstrip(_TRAILING_PUNCT)
        if cleaned:
            return cleaned[:24]
    return text.strip()[:24]


class _PassageAdapter:
    def parse(self, raw: dict) -> ParsedItem:
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
            raise Problem("Enter source text of up to 24,000 characters.")
        normalized = text.replace("\r\n", "\n")
        title = _opt_str(raw.get("title"), "title", MAX_TITLE_LENGTH)
        source_id = _opt_str(raw.get("source_id"), "source_id", MAX_SOURCE_ID_LENGTH)
        attr = _normalize_attribution(raw.get("attribution"), fallback=raw)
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
        spans = _split_passage_spans(text)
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
        if any(attr.get(k) for k in ("author", "period", "source")):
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
        kind, title, text, _, payload = _item_fields(item)
        key, dimension, question_format, spec = _target_fields(target)
        if previous is None:
            if dimension == "attribution":
                attr = spec.get("attribution") or (payload or {}).get("attribution") or {}
                card = _render_passage_attribution(title, text, attr)
                return card, {"generator": "template", "dimension": "attribution"}
            if "span" in spec:
                card = _render_passage_recitation(text, title, spec)
                return card, {"generator": "template", "dimension": "recitation"}
        if llm is None:
            from . import ai as llm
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
        max_blanks = 1 if dimension == "recitation" else 3
        try:
            card = validate_card_content(
                question_format, raw_card, max_blanks=max_blanks
            )
        except ValueError as exc:
            raise ModelError(str(exc)) from exc
        return card, meta


def _render_classical_gloss(title: str, spec: dict) -> dict:
    orig = spec["original"].strip()
    term = spec["term"].strip()
    meaning = spec["meaning"].strip()
    pinyin = (spec.get("pinyin") or "").strip()
    note = (spec.get("note") or "").strip()
    category = (spec.get("category") or "").strip()

    clue = ""
    if orig.count(term) > 1 and note:
        for marker in _POSITION_CLUES:
            if marker in note:
                clue = marker
                break

    if clue:
        prompt = f"《{title}》：“{orig}”中{clue}“{term}”的意思是___。"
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
        source_id = _opt_str(
            raw.get("source_id") or raw.get("id") or t_sid or c_sid,
            "source_id",
            MAX_SOURCE_ID_LENGTH,
            required=True,
        )
        t_cat = _opt_str(translation.get("category"), "genre", 32)
        c_cat = _opt_str(comprehension.get("category"), "genre", 32)
        if t_cat and c_cat and t_cat != c_cat:
            raise Problem("Translation and comprehension category do not match.")
        genre = _opt_str(
            raw.get("category") or raw.get("genre") or t_cat or c_cat,
            "genre",
            32,
            required=True,
        )
        if genre not in CLASSICAL_GENRES:
            raise Problem("Classical genre/category must be 古诗词 or 文言文.")
        title = _opt_str(
            raw.get("title") or translation.get("title") or comprehension.get("title"),
            "title",
            MAX_TITLE_LENGTH,
            required=True,
        )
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
            if uid is None or (isinstance(uid, str) and not uid.strip()):
                raise Problem(f"Classical translation unit #{idx} requires an id.")
            uid_str = str(uid).strip()
            if uid_str in seen_unit_ids:
                raise Problem(f"Duplicate classical unit id: {uid_str}.")
            seen_unit_ids.add(uid_str)
            original = unit.get("original")
            if not isinstance(original, str) or not original.strip():
                raise Problem(f"Classical unit {uid_str} requires non-empty original text.")

            unit_trans = unit.get("translation")
            if unit_trans is not None and not isinstance(unit_trans, str):
                raise Problem(f"Classical unit {uid_str} translation must be a string.")

            norm_notes = []
            raw_notes = unit.get("notes") or []
            if not isinstance(raw_notes, list):
                raise Problem(f"Classical unit {uid_str} notes must be a list.")
            for note in raw_notes:
                if not isinstance(note, dict):
                    raise Problem(f"Classical unit {uid_str} note must be an object.")
                ntype = _opt_str(note.get("type"), "note type", 64, required=True)
                nexp = _opt_str(note.get("explanation"), "note explanation", 2000, required=True)
                norm_notes.append({"type": ntype, "explanation": nexp})

            norm_glosses = []
            raw_glosses = unit.get("glosses") or []
            if not isinstance(raw_glosses, list):
                raise Problem(f"Classical unit {uid_str} glosses must be a list.")
            for gloss in raw_glosses:
                if not isinstance(gloss, dict):
                    raise Problem(f"Classical unit {uid_str} gloss must be an object.")
                term = _opt_str(gloss.get("term"), "gloss term", 64, required=True)
                meaning = _opt_str(
                    gloss.get("meaning"), "gloss meaning", 1000, required=True
                )
                entry = {"term": term, "meaning": meaning}
                for opt_k, lim in (("category", 64), ("pinyin", 120), ("note", 1000)):
                    opt_v = _opt_str(gloss.get(opt_k), opt_k, lim)
                    if opt_v:
                        entry[opt_k] = opt_v
                norm_glosses.append(entry)

            norm_unit = {
                "id": uid_str,
                "original": original.replace("\r\n", "\n").strip(),
                "translation": (unit_trans or "").strip(),
                "notes": norm_notes,
                "glosses": norm_glosses,
            }
            if unit.get("paragraph") is not None:
                norm_unit["paragraph"] = unit["paragraph"]
            norm_units.append(norm_unit)

        norm_translation = {
            "units": norm_units,
        }
        for opt_k in ("title_translation", "context_note", "full_translation"):
            v = translation.get(opt_k)
            if isinstance(v, str) and v.strip():
                norm_translation[opt_k] = v.strip()

        norm_comprehension = _normalize_comprehension(comprehension)

        raw_source = raw.get("source")
        if (
            isinstance(raw_source, dict)
            and isinstance(raw_source.get("text"), str)
            and raw_source["text"].strip()
        ):
            canonical_text = raw_source["text"].replace("\r\n", "\n").strip()
        else:
            canonical_text = "\n".join(u["original"] for u in norm_units)
        if not canonical_text or len(canonical_text) > MAX_TEXT_LENGTH:
            raise Problem("Enter source text of up to 24,000 characters.")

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
        genre = payload.get("genre", "")
        translation = payload.get("translation") or {}
        comprehension = payload.get("comprehension") or {}
        units = translation.get("units") or []
        unit_originals = {str(u["id"]): u["original"] for u in units}

        specs: list[TargetSpec] = []
        order = 0

        # 1. Translation-side targets per unit: glosses, unit_translation, notes.
        for unit in units:
            uid = str(unit["id"])
            orig = unit["original"]
            glosses = unit.get("glosses") or []

            seen_terms: dict[str, int] = {}
            for gloss in glosses:
                term = gloss["term"]
                count = seen_terms.get(term, 0) + 1
                seen_terms[term] = count
                key = f"gloss:u{uid}:{term}" if count == 1 else f"gloss:u{uid}:{term}#{count}"
                spec = {
                    "unit_id": uid,
                    "original": orig,
                    "term": term,
                    "meaning": gloss["meaning"],
                    "category": gloss.get("category", ""),
                    "pinyin": gloss.get("pinyin", ""),
                    "note": gloss.get("note", ""),
                }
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
                card = _render_classical_unit_translation(title, genre, spec)
                specs.append(
                    TargetSpec(
                        key=f"unit_trans:u{uid}",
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
                        key=f"note:u{uid}:{n_idx}",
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
                or translation.get("context_note")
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
        kind, title, text, _, payload = _item_fields(item)
        key, dimension, question_format, spec = _target_fields(target)
        genre = (payload or {}).get("genre", "")

        if previous is None:
            if dimension == "gloss":
                return _render_classical_gloss(title, spec), {
                    "generator": "template",
                    "dimension": "gloss",
                }
            if dimension == "unit_translation":
                return _render_classical_unit_translation(title, genre, spec), {
                    "generator": "template",
                    "dimension": "unit_translation",
                }
            if dimension == "key_detail":
                return _render_classical_key_detail(title, spec), {
                    "generator": "template",
                    "dimension": "key_detail",
                }
            if dimension == "theme":
                return _render_classical_theme(title, spec), {
                    "generator": "template",
                    "dimension": "theme",
                }
            if dimension == "character":
                return _render_classical_character(title, spec), {
                    "generator": "template",
                    "dimension": "character",
                }

        if llm is None:
            from . import ai as llm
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
            card = validate_card_content(question_format, raw_card, max_blanks=3)
        except ValueError as exc:
            raise ModelError(str(exc)) from exc
        return card, meta


def _normalize_comprehension(comp: dict) -> dict:
    result = {}

    raw_details = comp.get("key_details") or []
    if not isinstance(raw_details, list):
        raise Problem("Classical comprehension key_details must be a list.")
    details = []
    for d in raw_details:
        if not isinstance(d, dict):
            raise Problem("Each key_detail entry must be an object.")
        focus = _opt_str(d.get("focus"), "key_detail focus", 1000, required=True)
        insight = _opt_str(d.get("insight"), "key_detail insight", 2000, required=True)
        entry = {"focus": focus, "insight": insight}
        quote = _opt_str(d.get("evidence_quote"), "evidence_quote", 1000)
        if quote:
            entry["evidence_quote"] = quote
        if isinstance(d.get("evidence_unit_ids"), list):
            entry["evidence_unit_ids"] = d["evidence_unit_ids"]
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
            if isinstance(raw_theme.get("evidence_unit_ids"), list):
                theme_entry["evidence_unit_ids"] = raw_theme["evidence_unit_ids"]
            result["theme"] = theme_entry

    raw_chars = comp.get("characters") or []
    if not isinstance(raw_chars, list):
        raise Problem("Classical comprehension characters must be a list.")
    chars = []
    for c in raw_chars:
        if not isinstance(c, dict):
            raise Problem("Each character entry must be an object.")
        name = _opt_str(c.get("name"), "character name", 120, required=True)
        traits = c.get("traits") or []
        if not isinstance(traits, list) or not all(isinstance(t, str) for t in traits):
            raise Problem("Character traits must be a list of strings.")
        clean_traits = [t.strip() for t in traits if t.strip()]
        analysis = _opt_str(c.get("analysis"), "character analysis", 2000)
        if not clean_traits and not analysis:
            raise Problem("Each character entry requires traits or analysis.")
        entry = {"name": name, "traits": clean_traits, "analysis": analysis}
        if isinstance(c.get("evidence_unit_ids"), list):
            entry["evidence_unit_ids"] = c["evidence_unit_ids"]
        chars.append(entry)
    if chars:
        result["characters"] = chars

    raw_mis = comp.get("misconceptions") or []
    if not isinstance(raw_mis, list):
        raise Problem("Classical comprehension misconceptions must be a list.")
    misconceptions = []
    for m in raw_mis:
        if not isinstance(m, dict):
            raise Problem("Each misconception entry must be an object.")
        myth = _opt_str(m.get("myth"), "misconception myth", 1000, required=True)
        correction = _opt_str(
            m.get("correction"), "misconception correction", 2000, required=True
        )
        entry = {"myth": myth, "correction": correction}
        if isinstance(m.get("evidence_unit_ids"), list):
            entry["evidence_unit_ids"] = m["evidence_unit_ids"]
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


def _adapter_for(kind: str):
    adapter = _REGISTRY.get(kind)
    if adapter is None:
        raise Problem("Type must be knowledge, passage, or classical.")
    return adapter


def parse_item(raw: dict) -> ParsedItem:
    """Validate and normalize raw import data for any supported knowledge kind."""
    if not isinstance(raw, dict):
        raise Problem("Expected an object.")
    kind = raw.get("type")
    if not kind and isinstance(raw.get("translation"), dict) and isinstance(
        raw.get("comprehension"), dict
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
    if kind not in _REGISTRY:
        raise ValueError(f"Unsupported kind: {kind!r}")
    if question_format not in QUESTION_FORMATS:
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
