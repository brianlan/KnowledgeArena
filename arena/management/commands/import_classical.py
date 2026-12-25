from pathlib import Path

import yaml
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from arena import catalog, content, selection
from arena.common import Problem
from arena.models import Collection

_TRANSLATION_KEYS = ("title_translation", "context_note", "full_translation", "units")
_COMPREHENSION_KEYS = (
    "structure",
    "key_details",
    "theme",
    "characters",
    "misconceptions",
    "common_misconceptions",
    "takeaways",
)


def _iter_yaml_files(root: Path) -> list[Path]:
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in (".yaml", ".yml")
    )


def _load_yaml_mapping(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise CommandError(f"Failed to read YAML {path}: {exc}")
    if not isinstance(raw, dict):
        raise CommandError(f"Expected a YAML mapping in {path}.")
    return raw


def _source_id_of(data: dict, path: Path) -> str:
    sid = data.get("source_id") if data.get("source_id") not in (None, "") else data.get("id")
    if not isinstance(sid, str) or not sid.strip():
        raise CommandError(f"Missing non-empty source_id/id in {path}.")
    return sid.strip()


def _load_paired_directory(
    trans_dir: Path, comp_dir: Path, *, skip_unpaired: bool, stderr
) -> list[tuple[str, dict]]:
    if not trans_dir.is_dir() or not comp_dir.is_dir():
        raise CommandError(
            "Paired import requires both 'translations/' and 'comprehension/' subdirectories."
        )
    trans_by_id: dict[str, tuple[Path, dict]] = {}
    for path in _iter_yaml_files(trans_dir):
        data = _load_yaml_mapping(path)
        sid = _source_id_of(data, path)
        if sid in trans_by_id:
            raise CommandError(
                f"Duplicate translation source_id {sid!r}: {trans_by_id[sid][0]} and {path}"
            )
        trans_by_id[sid] = (path, data)

    comp_by_id: dict[str, tuple[Path, dict]] = {}
    for path in _iter_yaml_files(comp_dir):
        data = _load_yaml_mapping(path)
        sid = _source_id_of(data, path)
        if sid in comp_by_id:
            raise CommandError(
                f"Duplicate comprehension source_id {sid!r}: {comp_by_id[sid][0]} and {path}"
            )
        comp_by_id[sid] = (path, data)

    only_trans = sorted(set(trans_by_id) - set(comp_by_id))
    only_comp = sorted(set(comp_by_id) - set(trans_by_id))
    if only_trans or only_comp:
        parts = []
        if only_trans:
            parts.append("missing comprehension for: " + ", ".join(only_trans))
        if only_comp:
            parts.append("missing translation for: " + ", ".join(only_comp))
        detail = "; ".join(parts)
        if not skip_unpaired:
            raise CommandError(
                f"Unpaired classical YAML files ({detail}). Pass --skip-unpaired to skip."
            )
        stderr.write(f"Warning: skipping unpaired files ({detail}).\n")

    paired_ids = sorted(set(trans_by_id) & set(comp_by_id))
    if not paired_ids:
        raise CommandError("No paired classical YAML files found.")

    docs: list[tuple[str, dict]] = []
    for sid in paired_ids:
        t_path, trans = trans_by_id[sid]
        c_path, comp = comp_by_id[sid]
        t_title = (trans.get("title") or "").strip() if isinstance(trans.get("title"), str) else ""
        c_title = (comp.get("title") or "").strip() if isinstance(comp.get("title"), str) else ""
        if t_title and c_title and t_title != c_title:
            raise CommandError(
                f"Title mismatch for source_id {sid!r}: {t_title!r} ({t_path}) vs {c_title!r} ({c_path})."
            )
        t_cat = (trans.get("category") or trans.get("genre") or "").strip()
        c_cat = (comp.get("category") or comp.get("genre") or "").strip()
        if t_cat and c_cat and t_cat != c_cat:
            raise CommandError(
                f"Category mismatch for source_id {sid!r}: {t_cat!r} ({t_path}) vs {c_cat!r} ({c_path})."
            )
        merged = {
            "type": "classical",
            "source_id": sid,
            "category": t_cat or c_cat,
            "title": t_title or c_title,
            "translation": {k: trans[k] for k in _TRANSLATION_KEYS if k in trans},
            "comprehension": {k: comp[k] for k in _COMPREHENSION_KEYS if k in comp},
        }
        if trans.get("attribution"):
            merged["attribution"] = trans["attribution"]
        elif comp.get("attribution"):
            merged["attribution"] = comp["attribution"]
        docs.append((sid, merged))
    return docs


def _load_classical_sources(
    source_path: Path, *, skip_unpaired: bool, stderr
) -> list[tuple[str, dict]]:
    if not source_path.exists():
        raise CommandError(f"Path not found: {source_path}")
    if source_path.is_file():
        data = _load_yaml_mapping(source_path)
        return [(source_path.name, data)]

    final_dir = source_path / "final"
    if final_dir.is_dir():
        final_files = _iter_yaml_files(final_dir)
        if final_files:
            return [(str(p.relative_to(source_path)), _load_yaml_mapping(p)) for p in final_files]

    trans_dir = source_path / "translations"
    comp_dir = source_path / "comprehension"
    if trans_dir.is_dir() or comp_dir.is_dir():
        return _load_paired_directory(
            trans_dir, comp_dir, skip_unpaired=skip_unpaired, stderr=stderr
        )

    files = _iter_yaml_files(source_path)
    if not files:
        raise CommandError(f"No YAML files found in {source_path}.")
    return [(str(p.relative_to(source_path)), _load_yaml_mapping(p)) for p in files]


def _resolve_target_collection(raw: str, *, dry_run: bool) -> tuple[Collection | None, str, bool]:
    name = raw.strip()
    if not name:
        raise CommandError("Specify a non-empty --collection name or ID.")
    by_name = Collection.objects.filter(name=name).first()
    by_id = (
        Collection.objects.filter(pk=int(name)).first()
        if name.isascii() and name.isdigit()
        else None
    )
    if by_name is not None and by_id is not None and by_name.pk != by_id.pk:
        raise CommandError(
            f"Ambiguous collection selector {name!r}: matches collection name "
            f"#{by_name.pk} ({by_name.name!r}) and collection ID #{by_id.pk} ({by_id.name!r})."
        )
    col = by_name or by_id
    if col is not None:
        return col, col.name, False
    if name.isascii() and name.isdigit():
        raise CommandError(f"Unknown collection ID: {name}")
    if len(name) > 120:
        raise CommandError("Collection name must be at most 120 characters.")
    if dry_run:
        return None, name, True
    col = Collection.objects.create(name=name, tags=[])
    return col, col.name, True


class Command(BaseCommand):
    help = "Import or idempotently sync classical YAML files (merged or paired translations/ + comprehension/)."

    def add_arguments(self, parser):
        parser.add_argument(
            "path",
            help="Path to a merged YAML file, a final/ directory, or a directory with translations/ and comprehension/.",
        )
        parser.add_argument(
            "--collection",
            required=True,
            help="Target collection ID or exact name (created automatically if a new name is given).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate and report planned item/target changes without writing to the database.",
        )
        parser.add_argument(
            "--skip-unpaired",
            action="store_true",
            help="Skip unpaired files when merging translations/ and comprehension/ instead of failing.",
        )

    def handle(self, *args, **opts):
        source_path = Path(opts["path"])
        docs = _load_classical_sources(
            source_path, skip_unpaired=opts["skip_unpaired"], stderr=self.stderr
        )

        parsed_entries: list[tuple[str, content.ParsedItem]] = []
        seen_source_ids: set[str] = set()
        seen_texts: dict[str, tuple[str, str]] = {}
        for label, doc in docs:
            try:
                parsed = content.parse_item({**doc, "type": "classical"})
            except Problem as exc:
                raise CommandError(f"{label}: {exc}")
            if parsed.source_id in seen_source_ids:
                raise CommandError(
                    f"Duplicate source_id {parsed.source_id!r} in import batch ({label})."
                )
            if parsed.text in seen_texts:
                prev_sid, prev_label = seen_texts[parsed.text]
                raise CommandError(
                    f"Duplicate classical source text in import batch: "
                    f"{label} ({parsed.source_id}) matches {prev_label} ({prev_sid})."
                )
            seen_source_ids.add(parsed.source_id)
            seen_texts[parsed.text] = (parsed.source_id, label)
            parsed_entries.append((label, parsed))

        dry_run = bool(opts["dry_run"])
        added = updated = skipped = 0
        t_added = t_updated = t_archived = cards_written = jobs_queued = 0

        if dry_run:
            col, col_name, will_create = _resolve_target_collection(
                opts["collection"], dry_run=True
            )
            if will_create:
                self.stdout.write(f"Dry run: would create collection {col_name!r}.")
            for label, parsed in parsed_entries:
                if col is None:
                    plan = content.plan_targets(parsed)
                    status = "added"
                    summary = selection.preview_target_diff(None, plan.targets)
                else:
                    try:
                        status, summary = catalog.upsert_classical_item(
                            col.pk, parsed, dry_run=True
                        )
                    except Problem as exc:
                        raise CommandError(f"{label}: {exc}")
                if status == "added":
                    added += 1
                elif status == "updated":
                    updated += 1
                else:
                    skipped += 1
                t_added += summary.added
                t_updated += summary.updated
                t_archived += summary.archived
                cards_written += summary.cards_written
                jobs_queued += summary.jobs_queued
                self.stdout.write(
                    f"[{status.upper()}] {parsed.source_id} 《{parsed.title}》 "
                    f"(+{summary.added} ~{summary.updated} -{summary.archived}, "
                    f"cards={summary.cards_written}, jobs={summary.jobs_queued})"
                )
            self.stdout.write(
                f"Dry run summary ({col_name}): items +{added} ~{updated} ={skipped}; "
                f"targets +{t_added} ~{t_updated} -{t_archived}; "
                f"cards={cards_written}, jobs={jobs_queued}."
            )
            return

        with transaction.atomic():
            col, col_name, created_col = _resolve_target_collection(
                opts["collection"], dry_run=False
            )
            if created_col:
                self.stdout.write(f"Created collection #{col.pk} ({col_name}).")
            for label, parsed in parsed_entries:
                try:
                    status, summary = catalog.upsert_classical_item(
                        col.pk, parsed, dry_run=False
                    )
                except Problem as exc:
                    raise CommandError(f"{label}: {exc}")
                if status == "added":
                    added += 1
                elif status == "updated":
                    updated += 1
                else:
                    skipped += 1
                t_added += summary.added
                t_updated += summary.updated
                t_archived += summary.archived
                cards_written += summary.cards_written
                jobs_queued += summary.jobs_queued
                self.stdout.write(
                    f"[{status.upper()}] {parsed.source_id} 《{parsed.title}》 "
                    f"(+{summary.added} ~{summary.updated} -{summary.archived}, "
                    f"cards={summary.cards_written}, jobs={summary.jobs_queued})"
                )

        self.stdout.write(
            f"Imported into {col_name}: items +{added} ~{updated} ={skipped}; "
            f"targets +{t_added} ~{t_updated} -{t_archived}; "
            f"cards={cards_written}, jobs={jobs_queued}."
        )
