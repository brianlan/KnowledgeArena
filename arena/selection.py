from __future__ import annotations

import json
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone

from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from .common import Problem, integer
from .content import TargetSpec
from .models import Card, Collection, Item, Job, Progress, Round, Target

_EPOCH_MIN = datetime.min.replace(tzinfo=dt_timezone.utc)


@dataclass
class Scope:
    collections: list[int]
    items: list[int] = field(default_factory=list)


@dataclass
class SyncSummary:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    archived: int = 0
    cards_written: int = 0
    jobs_queued: int = 0


def canonical_json(value) -> str:
    """Serialize JSON-compatible data deterministically for equality checks."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def resolve_scope(data: dict) -> Scope:
    """Validate collections (required) and optional items narrowing within them."""
    if not isinstance(data, dict):
        raise Problem("Select at least one collection.")

    raw_collections = data.get("collections")
    if not isinstance(raw_collections, list) or not raw_collections:
        raise Problem("Select at least one collection.")
    collection_ids = sorted({integer(v, "collection") for v in raw_collections})
    if Collection.objects.filter(id__in=collection_ids).count() != len(collection_ids):
        raise Problem("A selected collection is unavailable.")

    raw_items = data.get("items")
    item_ids: list[int] = []
    if raw_items is not None:
        if not isinstance(raw_items, list):
            raise Problem("Invalid item selection.")
        if raw_items:
            item_ids = sorted({integer(v, "item") for v in raw_items})
            valid_count = Item.objects.filter(
                id__in=item_ids,
                archived=False,
                collection_id__in=collection_ids,
            ).count()
            if valid_count != len(item_ids):
                raise Problem("A selected item is unavailable in the chosen collections.")

    return Scope(collections=collection_ids, items=item_ids)


def ready_targets(scope: Scope) -> QuerySet[Target]:
    """Return active, non-archived Target rows in scope that have an active Card."""
    active_card = Card.objects.filter(target_id=OuterRef("pk"), active=True)
    qs = Target.objects.filter(
        archived=False,
        item__archived=False,
        item__collection_id__in=scope.collections,
    ).filter(Exists(active_card))
    if scope.items:
        qs = qs.filter(item_id__in=scope.items)
    return qs


def preview_target_diff(
    item: Item | None, specs: list[TargetSpec], *, replace_cards: bool = False
) -> SyncSummary:
    """Compute the exact sync diff without writing to the database (for dry runs)."""
    seen_keys: set[str] = set()
    for spec_obj in specs:
        if spec_obj.key in seen_keys:
            raise Problem(f"Duplicate target key: {spec_obj.key}")
        seen_keys.add(spec_obj.key)

    summary = SyncSummary()
    if item is None:
        for spec_obj in specs:
            summary.added += 1
            if spec_obj.card is not None:
                summary.cards_written += 1
            else:
                summary.jobs_queued += 1
        return summary

    existing_by_key = {t.key: t for t in Target.objects.filter(item=item)}
    active_card_targets = set(
        Card.objects.filter(target__item=item, active=True).values_list(
            "target_id", flat=True
        )
    )
    pending_jobs = set(
        Job.objects.filter(
            item=item,
            kind="card",
            round=None,
            target__isnull=False,
            state__in=["queued", "running"],
        ).values_list("target_id", "revision")
    )

    for spec_obj in specs:
        existing = existing_by_key.get(spec_obj.key)
        if existing is None:
            summary.added += 1
            if spec_obj.card is not None:
                summary.cards_written += 1
            else:
                summary.jobs_queued += 1
            continue

        same_content = (
            canonical_json(existing.spec) == canonical_json(spec_obj.spec)
            and existing.question_format == spec_obj.question_format
            and existing.dimension == spec_obj.dimension
        )
        if same_content:
            if existing.archived:
                summary.updated += 1
            else:
                summary.unchanged += 1
            has_card = existing.pk in active_card_targets
            has_pending = (existing.pk, existing.revision) in pending_jobs
            if replace_cards or (not has_card and not has_pending):
                if spec_obj.card is not None:
                    summary.cards_written += 1
                else:
                    summary.jobs_queued += 1
        else:
            summary.updated += 1
            if spec_obj.card is not None:
                summary.cards_written += 1
            else:
                summary.jobs_queued += 1

    for key, existing in existing_by_key.items():
        if key not in seen_keys and not existing.archived:
            summary.archived += 1

    return summary


def sync_targets(
    item: Item, specs: list[TargetSpec], *, replace_cards: bool = False
) -> SyncSummary:
    """Atomically diff TargetSpecs onto an Item by stable key, preserving FSRS Progress."""
    seen_keys: set[str] = set()
    for spec_obj in specs:
        if spec_obj.key in seen_keys:
            raise Problem(f"Duplicate target key: {spec_obj.key}")
        seen_keys.add(spec_obj.key)

    summary = SyncSummary()
    with transaction.atomic():
        existing_by_key = {
            t.key: t for t in Target.objects.select_for_update().filter(item=item)
        }
        active_card_targets = set(
            Card.objects.filter(target__item=item, active=True).values_list(
                "target_id", flat=True
            )
        )
        pending_jobs = set(
            Job.objects.filter(
                item=item,
                kind="card",
                round=None,
                target__isnull=False,
                state__in=["queued", "running"],
            ).values_list("target_id", "revision")
        )

        for spec_obj in specs:
            existing = existing_by_key.get(spec_obj.key)
            if existing is None:
                target = Target.objects.create(
                    item=item,
                    key=spec_obj.key,
                    dimension=spec_obj.dimension,
                    question_format=spec_obj.question_format,
                    spec=spec_obj.spec,
                    order=spec_obj.order,
                    archived=False,
                    revision=1,
                )
                if spec_obj.card is not None:
                    Card.objects.create(
                        target=target,
                        content=spec_obj.card,
                        meta=spec_obj.meta or {},
                        active=True,
                    )
                    summary.cards_written += 1
                else:
                    Job.objects.create(
                        kind="card",
                        item=item,
                        target=target,
                        revision=target.revision,
                    )
                    summary.jobs_queued += 1
                summary.added += 1
                continue

            same_content = (
                canonical_json(existing.spec) == canonical_json(spec_obj.spec)
                and existing.question_format == spec_obj.question_format
                and existing.dimension == spec_obj.dimension
            )
            if same_content:
                was_archived = existing.archived
                changed_fields: list[str] = []
                if existing.archived:
                    existing.archived = False
                    changed_fields.append("archived")
                if existing.order != spec_obj.order:
                    existing.order = spec_obj.order
                    changed_fields.append("order")

                has_card = existing.pk in active_card_targets
                has_pending = (existing.pk, existing.revision) in pending_jobs
                needs_card = replace_cards or (
                    not has_card and (spec_obj.card is not None or not has_pending)
                )

                if needs_card and (replace_cards or has_pending):
                    existing.revision += 1
                    changed_fields.append("revision")
                if changed_fields:
                    existing.save(update_fields=changed_fields)

                if needs_card:
                    if spec_obj.card is not None:
                        if has_card:
                            Card.objects.filter(target=existing, active=True).update(
                                active=False
                            )
                        Card.objects.create(
                            target=existing,
                            content=spec_obj.card,
                            meta=spec_obj.meta or {},
                            active=True,
                        )
                        summary.cards_written += 1
                    else:
                        Job.objects.create(
                            kind="card",
                            item=item,
                            target=existing,
                            revision=existing.revision,
                        )
                        summary.jobs_queued += 1

                if was_archived:
                    summary.updated += 1
                else:
                    summary.unchanged += 1
                continue

            # Existing target whose spec, dimension, or question_format changed:
            # preserve Progress, increment revision, and refresh card / queue job.
            existing.dimension = spec_obj.dimension
            existing.question_format = spec_obj.question_format
            existing.spec = spec_obj.spec
            existing.order = spec_obj.order
            existing.archived = False
            existing.revision += 1
            existing.save(
                update_fields=[
                    "dimension",
                    "question_format",
                    "spec",
                    "order",
                    "archived",
                    "revision",
                ]
            )
            if spec_obj.card is not None:
                if existing.pk in active_card_targets:
                    Card.objects.filter(target=existing, active=True).update(
                        active=False
                    )
                Card.objects.create(
                    target=existing,
                    content=spec_obj.card,
                    meta=spec_obj.meta or {},
                    active=True,
                )
                summary.cards_written += 1
            else:
                Job.objects.create(
                    kind="card",
                    item=item,
                    target=existing,
                    revision=existing.revision,
                )
                summary.jobs_queued += 1
            summary.updated += 1

        for key, existing in existing_by_key.items():
            if key not in seen_keys and not existing.archived:
                existing.archived = True
                existing.save(update_fields=["archived"])
                summary.archived += 1

    return summary


def select_study_cards(
    user, scope: Scope, count: int = 20, *, rng=None
) -> list[int]:
    """Select active Card IDs for solo study: due first, then cross-item round-robin fresh."""
    if count <= 0:
        return []
    rand = rng if rng is not None else random
    now = timezone.now()

    memory = Progress.objects.filter(user=user, target_id=OuterRef("target_id"))
    cards = Card.objects.filter(
        active=True,
        target__archived=False,
        target__item__archived=False,
        target__item__collection_id__in=scope.collections,
    )
    if scope.items:
        cards = cards.filter(target__item_id__in=scope.items)

    picked = list(
        cards.filter(Exists(memory.filter(due__lte=now)))
        .order_by(Subquery(memory.values("due")[:1]), "target_id", "id")
        .values_list("id", flat=True)[:count]
    )

    remaining = count - len(picked)
    if remaining > 0:
        buckets: dict[int, list[int]] = {}
        for card_id, item_id in (
            cards.filter(~Exists(memory))
            .order_by("target__item_id", "id")
            .values_list("id", "target__item_id")
        ):
            buckets.setdefault(item_id, []).append(card_id)

        for bucket in buckets.values():
            rand.shuffle(bucket)

        active_items = list(buckets.keys())
        while remaining > 0 and active_items:
            rand.shuffle(active_items)
            next_items: list[int] = []
            for item_id in active_items:
                if remaining <= 0:
                    break
                bucket = buckets[item_id]
                picked.append(bucket.pop())
                remaining -= 1
                if bucket:
                    next_items.append(item_id)
            active_items = next_items

    rand.shuffle(picked)
    return picked


def select_duel_targets(
    player_ids: Sequence[int], scope: Scope, size: int, *, rng=None
) -> list[Target]:
    """Select `size` distinct ready Targets maximizing per-pair coverage and cross-item spread."""
    if size <= 0:
        return []
    rand = rng if rng is not None else random

    candidates = list(
        ready_targets(scope).select_related("item").order_by("id")
    )
    if len(candidates) < size:
        raise Problem(
            f"Not enough ready questions in scope (need {size}, found {len(candidates)})."
        )

    pid_list = sorted({int(pid) for pid in player_ids})
    candidate_ids = [t.pk for t in candidates]
    exposure: dict[int, tuple[int, datetime, int]] = {}
    if pid_list and candidate_ids:
        rows = (
            Round.objects.filter(target_id__in=candidate_ids)
            .exclude(outcome="")
            .filter(Q(duel__a_id__in=pid_list) | Q(duel__b_id__in=pid_list))
            .values("target_id")
            .annotate(
                exposure_count=Count("id"),
                last_played_at=Max("duel__created"),
                last_round_id=Max("id"),
            )
        )
        exposure = {
            r["target_id"]: (
                r["exposure_count"],
                r["last_played_at"] or _EPOCH_MIN,
                r["last_round_id"] or 0,
            )
            for r in rows
        }

    # Group candidates by exposure_count tier so all never-tested targets are covered
    # before any repeat, then spread picks round-robin across distinct parent Items.
    tiers: dict[int, dict[int, list[tuple[tuple[datetime, int, float], Target]]]] = {}
    for target in candidates:
        exp_count, last_played, last_round_id = exposure.get(
            target.pk, (0, _EPOCH_MIN, 0)
        )
        rank = (last_played, last_round_id, rand.random())
        tiers.setdefault(exp_count, {}).setdefault(target.item_id, []).append(
            (rank, target)
        )

    picked: list[Target] = []
    item_picks: dict[int, int] = {}

    for exp_count in sorted(tiers.keys()):
        if len(picked) >= size:
            break
        item_buckets = tiers[exp_count]
        for bucket in item_buckets.values():
            bucket.sort(key=lambda pair: pair[0])

        while len(picked) < size and item_buckets:
            # Always take the next target from the item with the fewest picks so far in this
            # duel, breaking ties by the best candidate rank (oldest played, then random).
            best_item_id = min(
                item_buckets.keys(),
                key=lambda item_id: (
                    item_picks.get(item_id, 0),
                    item_buckets[item_id][0][0],
                ),
            )
            _, chosen = item_buckets[best_item_id].pop(0)
            picked.append(chosen)
            item_picks[best_item_id] = item_picks.get(best_item_id, 0) + 1
            if not item_buckets[best_item_id]:
                del item_buckets[best_item_id]

    rand.shuffle(picked)
    return picked
