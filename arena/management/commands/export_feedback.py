"""Export filtered user feedback as UTF-8 JSONL plus WAV recordings."""

import json
import os
import shutil
from datetime import datetime, time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from arena.common import nickname
from arena.feedback import REASON_CATEGORY, REASON_ORDER, apply_feedback_filters
from arena.models import Feedback


class Command(BaseCommand):
    help = (
        "Export filtered feedback snapshots as UTF-8 JSONL plus WAV audio "
        "recordings into an offline bundle directory."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            required=True,
            help="Target directory (created if missing); receives feedback.jsonl and audio/.",
        )
        parser.add_argument(
            "--scene", choices=["study", "duel"], help="Only export one scene."
        )
        parser.add_argument(
            "--category",
            choices=["question", "grading"],
            help="Only export one reason category.",
        )
        parser.add_argument(
            "--reason",
            action="append",
            default=[],
            help="Preset reason code to include (repeatable; all given reasons must be present).",
        )
        parser.add_argument(
            "--status", choices=["open", "resolved"], help="Only export one status."
        )
        parser.add_argument(
            "--since",
            help="Inclusive YYYY-MM-DD lower bound on created_at (server time zone).",
        )
        parser.add_argument(
            "--no-audio", action="store_true", help="Skip copying WAV files."
        )

    def handle(self, *args, **opts):
        for reason in opts["reason"]:
            if reason not in REASON_CATEGORY:
                raise CommandError(
                    f"Unknown reason {reason!r}. Known reasons: {', '.join(REASON_ORDER)}"
                )
        since = None
        if opts["since"] is not None:
            raw = opts["since"]
            try:
                day = datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                raise CommandError("--since must use the YYYY-MM-DD format.")
            # strptime also accepts unpadded values such as 2026-1-5; require
            # the canonical form by round-tripping the parsed date.
            if day.isoformat() != raw:
                raise CommandError(
                    "--since must be a canonical YYYY-MM-DD date (e.g. 2026-12-01)."
                )
            since = timezone.make_aware(
                datetime.combine(day, time.min), timezone.get_current_timezone()
            )

        qs = apply_feedback_filters(
            Feedback.objects.select_related("user").order_by("id"),
            scene=opts["scene"] or "",
            status=opts["status"] or "",
            category=opts["category"] or "",
            reasons=opts["reason"],
        )
        if since:
            qs = qs.filter(created_at__gte=since)

        out = Path(opts["output"])
        try:
            # Owner-only bits survive any umask.
            out.mkdir(parents=True, mode=0o700)
        except FileExistsError:
            pass
        # The target may have appeared concurrently; validate what exists now.
        if not out.is_dir():
            raise CommandError(f"Output path exists and is not a directory: {out}")
        if out.stat().st_mode & 0o077:
            raise CommandError(
                f"Output directory {out} exists but is not private (owner-only); "
                "choose a fresh private directory."
            )
        if any(out.iterdir()):
            raise CommandError(
                f"Output directory {out} is not empty; choose a fresh directory "
                "instead of reusing a previous export."
            )
        audio_dir = out / "audio"
        folder = (Path(settings.DATA) / "feedback_audio").resolve()

        total = copied = missing = 0
        reason_counts = {}
        # The exclusive manifest creation claims the destination before any
        # audio copy, so overlapping exports can never mix or replace output.
        try:
            fd = os.open(
                out / "feedback.jsonl",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            raise CommandError(
                f"Output directory {out} is already claimed by another export; "
                "choose a fresh directory."
            )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for fb in qs:
                total += 1
                for reason in fb.reasons:
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1
                row = {
                    "id": fb.pk,
                    "created_at": fb.created_at.isoformat(),
                    "user_id": fb.user_id,
                    "user_name": nickname(fb.user),
                    "scene": fb.scene,
                    "categories": fb.categories,
                    "reasons": fb.reasons,
                    "status": fb.status,
                    "resolved_at": fb.resolved_at.isoformat() if fb.resolved_at else None,
                    "audio_available": fb.audio_available,
                    "audio_sha256": fb.audio_sha256,
                    "audio_file": None,
                    "snapshot": fb.snapshot,
                }
                if fb.audio_available and not opts["no_audio"]:
                    source = None
                    if fb.audio_path:
                        # Strictly contain the source inside feedback_audio,
                        # same guard the admin audio stream uses.
                        try:
                            candidate = (folder / fb.audio_path).resolve()
                            candidate.relative_to(folder)
                            source = candidate
                        except (OSError, ValueError):
                            source = None
                    if source is not None and source.is_file():
                        audio_dir.mkdir(exist_ok=True, mode=0o700)
                        dest = audio_dir / f"feedback-{fb.pk}-{source.name}"
                        shutil.copy2(source, dest)
                        # Recordings are private; ignore a wider source mode.
                        dest.chmod(0o600)
                        row["audio_file"] = f"audio/{dest.name}"
                        copied += 1
                    else:
                        missing += 1
                        row["audio_missing_on_disk"] = True
                        self.stderr.write(
                            f"Warning: feedback #{fb.pk} references audio {fb.audio_path!r} "
                            "that is missing on disk; exported without it."
                        )
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

        self.stdout.write(
            f"Exported {total} feedback record(s) to {out / 'feedback.jsonl'}"
        )
        self.stdout.write(f"Audio files copied: {copied}")
        if missing:
            self.stdout.write(f"Audio files missing on disk (warned): {missing}")
        for reason in REASON_ORDER:
            if reason_counts.get(reason):
                self.stdout.write(f"  {reason}: {reason_counts[reason]}")
