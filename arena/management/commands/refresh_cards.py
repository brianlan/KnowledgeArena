from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from arena import content, selection
from arena.common import Problem
from arena.models import Collection, Item, Job, ensure_default_target


def _resolve_collections(specs):
    ids = []
    for raw in specs:
        by_name = Collection.objects.filter(name=raw).first()
        by_id = (
            Collection.objects.filter(pk=int(raw)).first()
            if raw.isascii() and raw.isdigit()
            else None
        )
        if by_name is not None and by_id is not None and by_name.pk != by_id.pk:
            raise CommandError(
                f"Ambiguous collection selector {raw!r}: matches collection name "
                f"#{by_name.pk} ({by_name.name!r}) and collection ID #{by_id.pk} "
                f"({by_id.name!r}). Use an unambiguous name or --item IDs."
            )
        col = by_name or by_id
        if col is None:
            raise CommandError(f"Unknown collection: {raw}")
        ids.append(col.pk)
    return ids


def _resolve_items(item_ids):
    ids = []
    for item_id in item_ids:
        item = Item.objects.filter(pk=item_id).first()
        if item is None:
            raise CommandError(f"Item not found: {item_id}")
        if item.archived:
            raise CommandError(f"Item is archived: {item_id}")
        ids.append(item.pk)
    return ids


class Command(BaseCommand):
    help = "Safely enqueue card regeneration jobs or redecompose active learning items."

    def add_arguments(self, parser):
        parser.add_argument(
            "--kind",
            choices=["knowledge", "passage", "classical", "all"],
            default="knowledge",
            help="Item type to refresh (default: knowledge).",
        )
        parser.add_argument(
            "--collection",
            action="append",
            default=[],
            help="Collection ID or exact name (repeatable).",
        )
        parser.add_argument(
            "--item",
            action="append",
            type=int,
            default=[],
            help="Specific active item ID to refresh (repeatable).",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help="Target all non-archived items matching --kind.",
        )
        parser.add_argument(
            "--redecompose",
            action="store_true",
            help="Re-decompose matching items into targets (sync for passage/classical, queued decompose jobs for knowledge).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List matching items without modifying revisions or creating jobs.",
        )

    def handle(self, *args, **opts):
        has_filters = bool(opts["collection"] or opts["item"])
        if not opts["all"] and not has_filters:
            raise CommandError("Specify --all, --collection, or --item.")
        if opts["all"] and has_filters:
            raise CommandError("Do not combine --all with --collection or --item.")

        collection_ids = _resolve_collections(opts["collection"])
        item_ids = _resolve_items(opts["item"])

        qs = (
            Item.objects.filter(archived=False)
            .select_related("collection")
            .order_by("id")
        )
        if opts["kind"] != "all":
            qs = qs.filter(kind=opts["kind"])
        if collection_ids:
            qs = qs.filter(collection_id__in=collection_ids)
        if item_ids:
            qs = qs.filter(id__in=item_ids)

        if opts["dry_run"]:
            items = list(qs)
            for item in items:
                label = item.title or item.text.replace("\n", " ")[:60]
                self.stdout.write(
                    f"#{item.id} [{item.kind}] {item.collection.name}: {label}"
                )
            if opts["redecompose"]:
                self.stdout.write(
                    f"Dry run: {len(items)} item(s) would be redecomposed."
                )
            else:
                self.stdout.write(
                    f"Dry run: {len(items)} item(s) would be queued for refresh."
                )
            return

        if opts["redecompose"]:
            with transaction.atomic():
                items = list(qs)
                synced_items = 0
                decompose_jobs = 0
                t_added = t_updated = t_archived = 0
                for item in items:
                    item.revision += 1
                    item.save(update_fields=["revision"])
                    if item.kind == "knowledge":
                        Job.objects.create(
                            kind="decompose",
                            item=item,
                            target=None,
                            revision=item.revision,
                        )
                        decompose_jobs += 1
                    else:
                        try:
                            plan = content.plan_targets(item)
                        except Problem as exc:
                            raise CommandError(f"Item #{item.id}: {exc}")
                        summary = selection.sync_targets(item, plan.targets)
                        synced_items += 1
                        t_added += summary.added
                        t_updated += summary.updated
                        t_archived += summary.archived
            self.stdout.write(
                f"Redecomposed {synced_items} item(s) synchronously "
                f"(targets +{t_added} ~{t_updated} -{t_archived}); "
                f"queued {decompose_jobs} decompose job(s)."
            )
            return

        with transaction.atomic():
            items = list(qs)
            jobs_queued = 0
            for item in items:
                item.revision += 1
                item.save(update_fields=["revision"])
                targets = list(
                    item.targets.filter(archived=False).order_by("order", "id")
                )
                if not targets:
                    if item.kind == "knowledge":
                        targets = [ensure_default_target(item)]
                    else:
                        try:
                            plan = content.plan_targets(item)
                        except Problem as exc:
                            raise CommandError(f"Item #{item.id}: {exc}")
                        summary = selection.sync_targets(
                            item, plan.targets, replace_cards=True
                        )
                        jobs_queued += summary.jobs_queued
                        continue
                for target in targets:
                    target.revision += 1
                    target.save(update_fields=["revision"])
                    Job.objects.create(
                        kind="card",
                        item=item,
                        target=target,
                        revision=target.revision,
                    )
                    jobs_queued += 1

        self.stdout.write(f"Queued {jobs_queued} refresh job(s).")
