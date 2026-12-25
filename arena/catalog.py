import csv
import io
import os
import secrets

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.views.decorators.csrf import csrf_exempt

from .common import Problem, endpoint, integer, string
from .models import Card, Collection, Item, Job, Target, ensure_default_target


def collection_rows():
    return list(
        Collection.objects.annotate(
            total=Count("items", distinct=True, filter=Q(items__archived=False)),
            ready=Count(
                "items",
                distinct=True,
                filter=Q(
                    items__archived=False,
                    items__targets__archived=False,
                    items__targets__cards__active=True,
                ),
            ),
        )
        .values("id", "name", "tags", "total", "ready")
        .order_by("name")
    )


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
            | Q(collection__name__icontains=query)
        )
    page = integer(request.GET.get("page", "1"), "page")
    total = qs.count()
    rows = list(qs[(page - 1) * 25 : page * 25])
    jobs = (
        {
            j["item_id"]: j
            for j in Job.objects.filter(item__in=rows, round=None)
            .order_by("id")
            .values("item_id", "state", "error", "revision")
        }
        if admin
        else {}
    )
    cards = {}
    for c in (
        Card.objects.select_related("target")
        .filter(target__item__in=rows, target__archived=False, active=True)
        .order_by("target__order", "target_id", "id")
    ):
        cards.setdefault(c.target.item_id, c)
    items = []
    for row in rows:
        card = cards.get(row.id)
        d = {
            "id": row.id,
            "collection": row.collection_id,
            "collection_name": row.collection.name,
            "type": row.kind,
            "title": row.title,
            "text": row.text,
            "archived": row.archived,
            "ready": bool(card) and not row.archived,
        }
        if admin:
            d.update(card=card.content if card else None, job=jobs.get(row.pk))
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


def source_text(value, kind):
    if not isinstance(value, str) or not value.strip() or len(value) > 24000:
        raise Problem("Enter source text of up to 24,000 characters.")
    value = value.replace("\r\n", "\n")
    return value if kind == "passage" else value.strip()


def import_rows(d, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise Problem("Import between 1 and 1,000 rows.")
    default = d.get("collection")
    with transaction.atomic():
        added = skipped = 0
        for n, row in enumerate(rows, 1):
            try:
                if not isinstance(row, dict):
                    raise Problem("Expected an object.")
                collection = integer(row.get("collection") or default, "collection ID")
                if not Collection.objects.filter(pk=collection).exists():
                    raise Problem("Unknown collection.")
                kind = row.get("type")
                if kind not in ("knowledge", "passage"):
                    raise Problem("Type must be knowledge or passage.")
                body = source_text(row.get("text"), kind)
                title = string(row.get("title", ""), "title", 240, False)
                item, created = Item.objects.get_or_create(
                    collection_id=collection,
                    kind=kind,
                    text=body,
                    defaults={"title": title},
                )
                if created:
                    target = Target.objects.create(
                        item=item,
                        key="legacy:default",
                        dimension="recitation" if kind == "passage" else "core",
                        question_format="cloze",
                        revision=item.revision,
                    )
                    Job.objects.create(
                        kind="card",
                        item=item,
                        target=target,
                        revision=item.revision,
                    )
                    added += 1
                else:
                    skipped += 1
            except Problem as exc:
                raise Problem(f"Row {n}: {exc}")
    return {"added": added, "skipped": skipped}


@endpoint("POST", admin=True)
def import_web(request):
    if "file" in request.FILES:
        file = request.FILES["file"]
        if file.size > 4 * 1024 * 1024:
            raise Problem("CSV must be under 4 MB.")
        try:
            rows = list(
                csv.DictReader(
                    io.StringIO(file.read().decode("utf-8-sig"), newline=""),
                    strict=True,
                )
            )
        except (UnicodeError, csv.Error):
            raise Problem("Upload a valid UTF-8 CSV.")
    else:
        rows = request.payload.get("items")
    return import_rows(request.payload, rows)


@csrf_exempt
@endpoint("POST", public=True)
def import_api(request):
    key = os.getenv("ARENA_IMPORT_TOKEN")
    bearer = request.headers.get("Authorization", "")
    if not key or not secrets.compare_digest(
        bearer.encode(), ("Bearer " + key).encode()
    ):
        raise Problem("Valid administrator import token required.", 403)
    return import_rows(request.payload, request.payload.get("items"))


@endpoint("POST", admin=True)
@transaction.atomic
def update_item(request):
    d = request.payload
    item = Item.objects.filter(pk=integer(d.get("id"))).first()
    if not item:
        raise Problem("Item not found.", 404)
    action = d.get("action")
    if action not in ("refresh", "edit", "archive", "restore"):
        raise Problem("Unknown item action.")
    if item.archived and action not in ("restore", "archive"):
        raise Problem("Restore this item first.")
    if action == "edit":
        item.text = source_text(d.get("text"), item.kind)
        item.title = string(d.get("title", ""), "title", 240, False)
        collection = integer(d.get("collection", item.collection_id))
        if not Collection.objects.filter(pk=collection).exists():
            raise Problem("Unknown collection.")
        item.collection_id = collection
    item.archived = action == "archive"
    item.revision += 1
    try:
        item.save()
    except IntegrityError:
        raise Problem("This collection already contains that text.", 409)
    if action in ("archive", "restore"):
        item.targets.update(archived=(action == "archive"))
    if action != "archive":
        target = ensure_default_target(item)
        target.archived = False
        target.revision = item.revision
        target.save(update_fields=["archived", "revision"])
        Job.objects.create(
            kind="card", item=item, target=target, revision=item.revision
        )
    return {"id": item.id}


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
