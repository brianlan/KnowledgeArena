import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import ai
from .models import Card, Duel, Job, Round


def material(item):
    return {"type": item.kind, "title": item.title, "text": item.text}


def live(job):
    if job.round_id:
        # Pending questions stay live through the ready check, play and
        # reveals so later completions can still join the match.
        return job.round.duel.state in ("generating", "ready", "playing", "reveal")
    return not job.item.archived and job.item.revision == job.revision


def work_one():
    now = timezone.now()
    candidates = list(
        Job.objects.filter(
            state__in=["queued", "running"], available__lte=now
        )
        .order_by("available", "id")
        .values_list("pk", flat=True)
    )
    if not candidates:
        return False
    for pk in candidates:
        with transaction.atomic():
            job = Job.objects.select_related("round__duel", "item").filter(pk=pk).first()
            if not job or job.state not in ("queued", "running") or job.available > now:
                continue
            if not live(job):
                job.state = "obsolete"
                job.save(update_fields=["state"])
                return True
            token = uuid.uuid4().hex
            claimed = Job.objects.filter(
                pk=job.pk,
                state=job.state,
                lease=job.lease,
                attempts=job.attempts,
            ).update(
                state="running",
                lease=token,
                attempts=job.attempts + 1,
                available=now + timedelta(minutes=3),
            )
            if not claimed:
                # Another worker claimed this job first; try the next one.
                continue
            job.lease = token
            job.attempts += 1
            job.state = "running"
            source = job.source or material(job.item)
            last = (
                None
                if job.round_id
                else Card.objects.filter(item_id=job.item_id, active=True).first()
            )
            break
    else:
        return False
    try:
        content, meta = ai.generate_with_meta(
            source, last.content["prompt"] if last else None, duel=bool(job.round_id)
        )
        error = ""
    except ai.ModelError as exc:
        content, meta, error = None, None, str(exc)
    with transaction.atomic():
        job = Job.objects.select_related("round__duel").filter(
            pk=job.pk, lease=token, state="running"
        ).first()
        if not job:
            return True
        now = timezone.now()
        if not live(job):
            job.state = "obsolete"
            job.save(update_fields=["state"])
            return True
        if error:
            job.error = error
            job.state = "failed" if job.attempts >= 3 else "queued"
            job.available = now + timedelta(seconds=2**job.attempts)
        else:
            job.state, job.error = "done", ""
            if job.round_id:
                Round.objects.filter(pk=job.round_id).update(content=content, meta=meta)
            else:
                Card.objects.filter(item=job.item, active=True).update(active=False)
                Card.objects.create(item=job.item, content=content, meta=meta)
        job.save()
        if job.round_id:
            # Publish the question and the room transition in one transaction,
            # using the same transition logic as room requests and worker
            # maintenance.
            from . import duels

            duel = Duel.objects.get(pk=job.round.duel_id)
            duels.advance(
                duel,
                now,
                published_round=job.round_id if job.state == "done" else None,
            )
    return True
