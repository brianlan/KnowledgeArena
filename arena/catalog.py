import csv
import io
import json
import os
import secrets
from pathlib import Path

import yaml
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.views.decorators.csrf import csrf_exempt

from . import content, selection
from .common import MAX_REQUEST_BODY_BYTES, Problem, endpoint, integer, string
from .models import Card, Collection, Item, Job, Target


def collection_rows():
    return list(
        Collection.objects.annotate(
            items_total=Count(
                "items", distinct=True, filter=Q(items__archived=False)
            ),
            total=Count(
                "items__targets",
                distinct=True,
                filter=Q(items__archived=False, items__targets__archived=False),
            ),
            ready=Count(
                "items__targets",
                distinct=True,
                filter=Q(
                    items__archived=False,
                    items__targets__archived=False,
                    items__targets__cards__active=True,
                ),
            ),
        )
        .values("id", "name", "tags", "items_total", "total", "ready")
        .order_by("name")
    )


@endpoint()
def scope_items(request):
    """Lightweight item summaries within selected collections for item-level scope narrowing."""
    raw_collections = request.GET.getlist("collection")
    csv_collections = request.GET.get("collections", "").strip()
    if csv_collections:
        raw_collections.extend(
            part.strip() for part in csv_collections.split(",") if part.strip()
        )
    qs = (
        Item.objects.filter(archived=False)
        .select_related("collection")
        .annotate(
            target_count=Count(
                "targets", distinct=True, filter=Q(targets__archived=False)
            ),
            ready_count=Count(
                "targets",
                distinct=True,
                filter=Q(targets__archived=False, targets__cards__active=True),
            ),
        )
        .order_by("collection__name", "id")
    )
    if raw_collections:
        col_ids = sorted({integer(v, "collection") for v in raw_collections})
        if Collection.objects.filter(id__in=col_ids).count() != len(col_ids):
            raise Problem("A selected collection is unavailable.")
        qs = qs.filter(collection_id__in=col_ids)

    items = []
    for row in qs:
        payload = row.payload or {}
        items.append(
            {
                "id": row.id,
                "collection": row.collection_id,
                "collection_name": row.collection.name,
                "type": row.kind,
                "title": row.title,
                "source_id": row.source_id,
                "genre": payload.get("genre", ""),
                "attribution": payload.get("attribution") or None,
                "target_count": row.target_count,
                "ready_count": row.ready_count,
            }
        )
    return {"items": items}


@endpoint()
def library(request):
    admin = request.user.is_staff and request.GET.get("manage") == "1"
    qs = Item.objects.select_related("collection").order_by("-id")
    if not admin:
        qs = qs.filter(archived=False)
    if request.GET.get("collection"):
        qs = qs.filter(collection_id=integer(request.GET["collection"]))
    if query := request.GET.get("q", "").strip():
        qs = qs.filter(
            Q(text__icontains=query)
            | Q(title__icontains=query)
            | Q(source_id__icontains=query)
            | Q(collection__name__icontains=query)
        )
    page = integer(request.GET.get("page", "1"), "page")
    total = qs.count()
    rows = list(qs[(page - 1) * 25 : page * 25])
    row_ids = [r.id for r in rows]

    targets_by_item: dict[int, list[Target]] = {rid: [] for rid in row_ids}
    if row_ids:
        for target in Target.objects.filter(item_id__in=row_ids).order_by(
            "order", "id"
        ):
            targets_by_item[target.item_id].append(target)

    active_cards_by_target: dict[int, Card] = {}
    if row_ids:
        for card in Card.objects.filter(
            target__item_id__in=row_ids, active=True
        ).order_by("id"):
            active_cards_by_target[card.target_id] = card

    item_jobs: dict[int, dict] = {}
    target_jobs: dict[int, dict] = {}
    if admin and row_ids:
        for j in (
            Job.objects.filter(item_id__in=row_ids, round=None)
            .order_by("id")
            .values("item_id", "target_id", "kind", "state", "error", "revision")
        ):
            item_jobs[j["item_id"]] = {
                "kind": j["kind"],
                "state": j["state"],
                "error": j["error"],
                "revision": j["revision"],
            }
            if j["target_id"] is not None:
                target_jobs[j["target_id"]] = {
                    "kind": j["kind"],
                    "state": j["state"],
                    "error": j["error"],
                    "revision": j["revision"],
                }

    items = []
    for row in rows:
        row_targets = targets_by_item.get(row.id, [])
        active_targets = [t for t in row_targets if not t.archived]
        target_count = len(active_targets)
        ready_count = (
            0
            if row.archived
            else sum(1 for t in active_targets if t.id in active_cards_by_target)
        )
        preview_card = None
        for t in active_targets:
            if t.id in active_cards_by_target:
                preview_card = active_cards_by_target[t.id]
                break
        if preview_card is None and row.archived:
            for t in row_targets:
                if t.id in active_cards_by_target:
                    preview_card = active_cards_by_target[t.id]
                    break

        payload = row.payload or {}
        d = {
            "id": row.id,
            "collection": row.collection_id,
            "collection_name": row.collection.name,
            "type": row.kind,
            "source_id": row.source_id,
            "title": row.title,
            "text": row.text,
            "genre": payload.get("genre", ""),
            "attribution": payload.get("attribution") or None,
            "archived": row.archived,
            "target_count": target_count,
            "ready_count": ready_count,
            "ready": ready_count > 0 and not row.archived,
        }
        if admin:
            d.update(
                card=preview_card.content if preview_card else None,
                job=item_jobs.get(row.pk),
                targets=[
                    {
                        "id": t.id,
                        "key": t.key,
                        "dimension": t.dimension,
                        "format": t.question_format,
                        "archived": t.archived,
                        "ready": (
                            t.id in active_cards_by_target
                            and not t.archived
                            and not row.archived
                        ),
                        "card": (
                            active_cards_by_target[t.id].content
                            if t.id in active_cards_by_target
                            else None
                        ),
                        "job": target_jobs.get(t.id),
                    }
                    for t in row_targets
                ],
            )
        items.append(d)
    return {
        "collections": collection_rows(),
        "items": items,
        "total": total,
        "page": page,
    }


@endpoint("POST", admin=True)
@transaction.atomic
def save_collection(request):
    d = request.payload
    name = string(d.get("name"), "collection name", 120)
    tags = d.get("tags", [])
    if not isinstance(tags, list) or len(tags) > 30:
        raise Problem("Enter up to 30 tags.")
    tags = list(dict.fromkeys(string(t, "tag", 64) for t in tags))
    obj = (
        Collection.objects.filter(pk=integer(d["id"])).first()
        if d.get("id")
        else Collection()
    )
    if obj is None:
        raise Problem("Collection not found.", 404)
    obj.name, obj.tags = name, tags
    try:
        obj.save()
    except IntegrityError:
        raise Problem("This collection name already exists.", 409)
    return {"id": obj.pk}


def _is_single_classical_mapping(data) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("type") == "classical":
        return True
    return isinstance(data.get("translation"), dict) and isinstance(
        data.get("comprehension"), dict
    )


def _classical_render_changed(existing: Item, parsed: content.ParsedItem) -> bool:
    return selection.canonical_json(
        content._item_context(
            existing.kind, existing.title, existing.text, existing.payload or {}
        )
    ) != selection.canonical_json(
        content._item_context(
            parsed.kind, parsed.title, parsed.text, parsed.payload or {}
        )
    )


def upsert_classical_item(
    collection_id: int, parsed: content.ParsedItem, *, dry_run: bool = False
) -> tuple[str, selection.SyncSummary]:
    """Idempotently upsert one parsed classical item by (collection, 'classical', source_id)."""
    existing = Item.objects.filter(
        collection_id=collection_id,
        kind="classical",
        source_id=parsed.source_id,
    ).first()
    plan = content.plan_targets(parsed)

    if dry_run:
        if existing is None:
            if Item.objects.filter(
                collection_id=collection_id, kind="classical", text=parsed.text
            ).exists():
                raise Problem(
                    "A classical item with the same text already exists under a different source_id.",
                    409,
                )
            return "added", selection.preview_target_diff(None, plan.targets)
        render_changed = _classical_render_changed(existing, parsed)
        item_changed = (
            render_changed
            or existing.text != parsed.text
            or selection.canonical_json(existing.payload)
            != selection.canonical_json(parsed.payload)
            or existing.archived
        )
        summary = selection.preview_target_diff(
            existing, plan.targets, replace_cards=render_changed
        )
        status = (
            "updated"
            if (
                item_changed
                or summary.added
                or summary.updated
                or summary.archived
                or summary.cards_written
                or summary.jobs_queued
            )
            else "skipped"
        )
        return status, summary

    if existing is None:
        try:
            item = Item.objects.create(
                collection_id=collection_id,
                kind="classical",
                source_id=parsed.source_id,
                title=parsed.title,
                text=parsed.text,
                payload=parsed.payload,
            )
        except IntegrityError:
            raise Problem(
                "A classical item with the same text already exists under a different source_id.",
                409,
            )
        summary = selection.sync_targets(item, plan.targets)
        return "added", summary

    render_changed = _classical_render_changed(existing, parsed)
    item_changed = (
        render_changed
        or existing.text != parsed.text
        or selection.canonical_json(existing.payload)
        != selection.canonical_json(parsed.payload)
        or existing.archived
    )
    if item_changed:
        existing.title = parsed.title
        existing.text = parsed.text
        existing.payload = parsed.payload
        existing.archived = False
        existing.revision += 1
        try:
            existing.save(
                update_fields=["title", "text", "payload", "archived", "revision"]
            )
        except IntegrityError:
            raise Problem(
                "A classical item with the same text already exists under a different source_id.",
                409,
            )
    summary = selection.sync_targets(
        existing, plan.targets, replace_cards=render_changed
    )
    if (
        item_changed
        or summary.added
        or summary.updated
        or summary.archived
        or summary.cards_written
        or summary.jobs_queued
    ):
        return "updated", summary
    return "skipped", summary


def import_rows(d, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise Problem("Import between 1 and 1,000 rows.")
    default = d.get("collection") if isinstance(d, dict) else None
    with transaction.atomic():
        added = updated = skipped = 0
        targets_added = targets_updated = targets_archived = 0
        for n, row in enumerate(rows, 1):
            try:
                if not isinstance(row, dict):
                    raise Problem("Expected an object.")
                if None in row:
                    raise Problem("Unexpected extra CSV columns.")
                raw_col = row.get("collection")
                collection_id = integer(
                    raw_col if raw_col not in (None, "") else default,
                    "collection ID",
                )
                if not Collection.objects.filter(pk=collection_id).exists():
                    raise Problem("Unknown collection.")

                parsed = content.parse_item(row)

                if parsed.kind == "classical":
                    status, summary = upsert_classical_item(collection_id, parsed)
                    if status == "added":
                        added += 1
                    elif status == "updated":
                        updated += 1
                    else:
                        skipped += 1
                    targets_added += summary.added
                    targets_updated += summary.updated
                    targets_archived += summary.archived
                elif parsed.kind == "passage":
                    dup = Item.objects.filter(
                        collection_id=collection_id,
                        kind="passage",
                        text=parsed.text,
                    ).exists()
                    if not dup and parsed.source_id:
                        dup = Item.objects.filter(
                            collection_id=collection_id,
                            kind="passage",
                            source_id=parsed.source_id,
                        ).exists()
                    if dup:
                        skipped += 1
                        continue
                    item = Item.objects.create(
                        collection_id=collection_id,
                        kind="passage",
                        source_id=parsed.source_id,
                        title=parsed.title,
                        text=parsed.text,
                        payload=parsed.payload,
                    )
                    plan = content.plan_targets(item)
                    summary = selection.sync_targets(item, plan.targets)
                    added += 1
                    targets_added += summary.added
                    targets_updated += summary.updated
                    targets_archived += summary.archived
                else:
                    dup = Item.objects.filter(
                        collection_id=collection_id,
                        kind="knowledge",
                        text=parsed.text,
                    ).exists()
                    if not dup and parsed.source_id:
                        dup = Item.objects.filter(
                            collection_id=collection_id,
                            kind="knowledge",
                            source_id=parsed.source_id,
                        ).exists()
                    if dup:
                        skipped += 1
                        continue
                    item = Item.objects.create(
                        collection_id=collection_id,
                        kind="knowledge",
                        source_id=parsed.source_id,
                        title=parsed.title,
                        text=parsed.text,
                        payload=parsed.payload,
                    )
                    Job.objects.create(
                        kind="decompose",
                        item=item,
                        target=None,
                        revision=item.revision,
                    )
                    added += 1
            except Problem as exc:
                raise Problem(f"Row {n}: {exc}", exc.status)
    return {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "targets_added": targets_added,
        "targets_updated": targets_updated,
        "targets_archived": targets_archived,
    }


def _extract_payload_rows(request, data):
    raw_col = data.get("collection") if isinstance(data, dict) else None
    default_col = (
        raw_col
        if raw_col not in (None, "")
        else (request.GET.get("collection") or request.headers.get("X-Collection"))
    )
    meta = {"collection": default_col}
    if isinstance(data, list):
        return meta, data
    if isinstance(data, dict):
        if "items" in data:
            return meta, data.get("items")
        if _is_single_classical_mapping(data):
            return meta, [data]
    return meta, None


def _parse_uploaded_file(file, fallback_collection):
    if file.size > MAX_REQUEST_BODY_BYTES:
        raise Problem("Upload must be under 4 MB.")
    suffix = Path(file.name or "").suffix.lower()
    try:
        raw_text = file.read().decode("utf-8-sig")
    except UnicodeError:
        raise Problem("Upload a valid UTF-8 file.")

    if suffix in (".yaml", ".yml"):
        try:
            parsed = yaml.safe_load(raw_text)
        except (yaml.YAMLError, RecursionError):
            raise Problem("Invalid YAML.")
        if isinstance(parsed, list):
            return {"collection": fallback_collection}, parsed
        if isinstance(parsed, dict):
            col = parsed.get("collection") or fallback_collection
            if "items" in parsed:
                return {"collection": col}, parsed.get("items")
            if _is_single_classical_mapping(parsed):
                return {"collection": col}, [parsed]
        raise Problem("Expected a YAML mapping or list of items.")

    if suffix == ".json":
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            raise Problem("Invalid JSON.")
        if isinstance(parsed, list):
            return {"collection": fallback_collection}, parsed
        if isinstance(parsed, dict):
            col = parsed.get("collection") or fallback_collection
            if "items" in parsed:
                return {"collection": col}, parsed.get("items")
            if _is_single_classical_mapping(parsed):
                return {"collection": col}, [parsed]
        raise Problem("Expected a JSON object or array of items.")

    try:
        rows = list(csv.DictReader(io.StringIO(raw_text, newline=""), strict=True))
    except csv.Error:
        raise Problem("Upload a valid UTF-8 CSV.")
    return {"collection": fallback_collection}, rows


@endpoint("POST", admin=True)
def import_web(request):
    if "file" in request.FILES:
        fallback_col = (
            request.POST.get("collection")
            or request.GET.get("collection")
            or request.headers.get("X-Collection")
        )
        meta, rows = _parse_uploaded_file(request.FILES["file"], fallback_col)
        return import_rows(meta, rows)
    meta, rows = _extract_payload_rows(request, request.payload)
    return import_rows(meta, rows)


@csrf_exempt
@endpoint("POST", public=True)
def import_api(request):
    key = os.getenv("ARENA_IMPORT_TOKEN")
    bearer = request.headers.get("Authorization", "")
    if not key or not secrets.compare_digest(
        bearer.encode(), ("Bearer " + key).encode()
    ):
        raise Problem("Valid administrator import token required.", 403)
    meta, rows = _extract_payload_rows(request, request.payload)
    return import_rows(meta, rows)


def _extract_edit_attribution(d: dict, existing_payload: dict):
    if "attribution" in d:
        return d.get("attribution")
    if any(k in d for k in ("author", "period", "source")):
        return {
            k: d.get(k)
            for k in ("author", "period", "source")
            if d.get(k) not in (None, "")
        } or None
    return (existing_payload or {}).get("attribution")


@endpoint("POST", admin=True)
@transaction.atomic
def update_item(request):
    d = request.payload
    item = Item.objects.filter(pk=integer(d.get("id"))).first()
    if not item:
        raise Problem("Item not found.", 404)
    action = d.get("action")
    if action not in ("refresh", "edit", "archive", "restore", "redecompose"):
        raise Problem("Unknown item action.")
    if item.archived and action not in ("restore", "archive"):
        raise Problem("Restore this item first.")

    if action == "archive":
        update_fields = ["archived", "revision"]
        if item.kind == "knowledge" and not item.archived:
            active_ids = list(
                item.targets.filter(archived=False).values_list("id", flat=True)
            )
            item.payload = {
                **(item.payload or {}),
                "_archived_active_targets": active_ids,
            }
            update_fields.append("payload")
        item.archived = True
        item.revision += 1
        item.save(update_fields=update_fields)
        item.targets.update(archived=True)
        return {"id": item.id}

    if action == "restore":
        item.archived = False
        item.revision += 1
        if item.kind in ("passage", "classical"):
            item.save(update_fields=["archived", "revision"])
            plan = content.plan_targets(item)
            selection.sync_targets(item, plan.targets)
            return {"id": item.id}

        payload = dict(item.payload or {})
        has_snapshot = "_archived_active_targets" in payload
        saved_ids = payload.pop("_archived_active_targets", None)
        update_fields = ["archived", "revision"]
        if has_snapshot:
            item.payload = payload
            update_fields.append("payload")
        item.save(update_fields=update_fields)

        if not has_snapshot or not isinstance(saved_ids, list):
            Job.objects.create(
                kind="decompose", item=item, target=None, revision=item.revision
            )
            return {"id": item.id}

        restore_targets = list(
            item.targets.filter(pk__in=saved_ids).order_by("order", "id")
        )
        if not restore_targets:
            if not item.targets.exists():
                Job.objects.create(
                    kind="decompose", item=item, target=None, revision=item.revision
                )
            return {"id": item.id}

        Target.objects.filter(pk__in=[t.pk for t in restore_targets]).update(
            archived=False
        )
        active_card_targets = set(
            Card.objects.filter(
                target_id__in=[t.pk for t in restore_targets], active=True
            ).values_list("target_id", flat=True)
        )
        pending_jobs = set(
            Job.objects.filter(
                item=item,
                kind="card",
                round=None,
                target_id__in=[t.pk for t in restore_targets],
                state__in=["queued", "running"],
            ).values_list("target_id", "revision")
        )
        for target in restore_targets:
            if (
                target.id not in active_card_targets
                and (target.id, target.revision) not in pending_jobs
            ):
                target.revision += 1
                target.save(update_fields=["revision"])
                Job.objects.create(
                    kind="card",
                    item=item,
                    target=target,
                    revision=target.revision,
                )
        return {"id": item.id}

    if action == "edit":
        collection_id = integer(d.get("collection", item.collection_id), "collection")
        if not Collection.objects.filter(pk=collection_id).exists():
            raise Problem("Unknown collection.")

        if item.kind == "classical":
            if "translation" in d or "comprehension" in d:
                raw_edit = {
                    k: v for k, v in d.items() if k not in ("id", "action", "collection")
                }
                raw_edit["type"] = "classical"
                raw_edit["source_id"] = d.get("source_id") or item.source_id
                parsed = content.parse_item(raw_edit)
                render_changed = _classical_render_changed(item, parsed)
                item.collection_id = collection_id
                item.title = parsed.title
                item.text = parsed.text
                item.payload = parsed.payload
                item.revision += 1
                try:
                    item.save()
                except IntegrityError:
                    raise Problem("This collection already contains that text.", 409)
                plan = content.plan_targets(item)
                selection.sync_targets(item, plan.targets, replace_cards=render_changed)
            else:
                if "text" in d and isinstance(d["text"], str):
                    if d["text"].replace("\r\n", "\n").strip() != item.text.strip():
                        raise Problem(
                            "Edit classical source text by re-importing structured YAML/JSON."
                        )
                new_title = (
                    string(d.get("title"), "title", 240)
                    if "title" in d
                    else item.title
                )
                title_changed = new_title != item.title
                item.collection_id = collection_id
                item.title = new_title
                item.revision += 1
                try:
                    item.save()
                except IntegrityError:
                    raise Problem("This collection already contains that text.", 409)
                if title_changed:
                    plan = content.plan_targets(item)
                    selection.sync_targets(item, plan.targets, replace_cards=True)
            return {"id": item.id}

        raw_edit = {
            "type": item.kind,
            "title": d.get("title", ""),
            "text": d.get("text"),
            "source_id": item.source_id,
        }
        if item.kind == "passage":
            attr = _extract_edit_attribution(d, item.payload)
            if attr is not None:
                raw_edit["attribution"] = attr
        parsed = content.parse_item(raw_edit)
        title_changed = item.title != parsed.title
        item.collection_id = collection_id
        item.title = parsed.title
        item.text = parsed.text
        item.payload = parsed.payload
        item.revision += 1
        try:
            item.save()
        except IntegrityError:
            raise Problem("This collection already contains that text.", 409)

        if item.kind == "passage":
            plan = content.plan_targets(item)
            selection.sync_targets(item, plan.targets, replace_cards=title_changed)
        else:
            Job.objects.create(
                kind="decompose", item=item, target=None, revision=item.revision
            )
        return {"id": item.id}

    if action == "redecompose":
        item.revision += 1
        item.save(update_fields=["revision"])
        if item.kind == "knowledge":
            Job.objects.create(
                kind="decompose", item=item, target=None, revision=item.revision
            )
            return {"id": item.id, "queued": 1}
        plan = content.plan_targets(item)
        summary = selection.sync_targets(item, plan.targets)
        return {
            "id": item.id,
            "targets_added": summary.added,
            "targets_updated": summary.updated,
            "targets_archived": summary.archived,
        }

    # action == "refresh"
    item.revision += 1
    item.save(update_fields=["revision"])
    targets = list(item.targets.filter(archived=False).order_by("order", "id"))
    if not targets:
        if item.kind == "knowledge":
            Job.objects.create(
                kind="decompose", item=item, target=None, revision=item.revision
            )
        else:
            plan = content.plan_targets(item)
            selection.sync_targets(item, plan.targets, replace_cards=True)
    else:
        for target in targets:
            target.revision += 1
            target.save(update_fields=["revision"])
            Job.objects.create(
                kind="card", item=item, target=target, revision=target.revision
            )
    return {"id": item.id}


@endpoint("POST", admin=True)
@transaction.atomic
def update_target(request):
    d = request.payload
    target = (
        Target.objects.select_related("item")
        .filter(pk=integer(d.get("id")))
        .first()
    )
    if not target:
        raise Problem("Target not found.", 404)
    action = d.get("action")
    if action not in ("refresh", "archive", "restore"):
        raise Problem("Unknown target action.")
    if target.item.archived and action in ("refresh", "restore"):
        raise Problem("Restore the parent item first.")
    if target.archived and action == "refresh":
        raise Problem("Restore this target first.")

    if action == "archive":
        target.archived = True
        target.revision += 1
        target.save(update_fields=["archived", "revision"])
        if target.item.archived:
            payload = dict(target.item.payload or {})
            saved_ids = payload.get("_archived_active_targets")
            if isinstance(saved_ids, list) and target.id in saved_ids:
                payload["_archived_active_targets"] = [
                    tid for tid in saved_ids if tid != target.id
                ]
                target.item.payload = payload
                target.item.save(update_fields=["payload"])
    elif action == "restore":
        target.archived = False
        target.save(update_fields=["archived"])
        has_card = Card.objects.filter(target=target, active=True).exists()
        has_pending = Job.objects.filter(
            item=target.item,
            target=target,
            kind="card",
            round=None,
            revision=target.revision,
            state__in=["queued", "running"],
        ).exists()
        if not has_card and not has_pending:
            Job.objects.create(
                kind="card",
                item=target.item,
                target=target,
                revision=target.revision,
            )
    else:
        target.revision += 1
        target.save(update_fields=["revision"])
        Job.objects.create(
            kind="card",
            item=target.item,
            target=target,
            revision=target.revision,
        )
    return {
        "id": target.id,
        "item_id": target.item_id,
        "archived": target.archived,
        "revision": target.revision,
    }


@endpoint("POST", admin=True)
def member(request):
    d = request.payload
    username = string(d.get("username"), "username", 150)
    nickname = string(d.get("nickname"), "nickname", 100)
    password = d.get("password")
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise Problem("Use a password of 8 to 128 characters.")
    try:
        User.objects.create_user(
            username=username, password=password, first_name=nickname
        )
    except IntegrityError:
        raise Problem("Username is already taken.", 409)
    return {"ok": True}
