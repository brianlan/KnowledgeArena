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
        return job.round.duel.state == "generating"
    return not job.item.archived and job.item.revision == job.revision


def work_one():
    now = timezone.now()
    with transaction.atomic():
        job = (
            Job.objects.filter(state__in=["queued", "running"], available__lte=now)
            .order_by("available", "id")
            .first()
        )
        if not job:
            return False
        if not live(job):
            job.state = "obsolete"
            job.save(update_fields=["state"])
            return True
        job.attempts += 1
        token = job.lease = uuid.uuid4().hex
        job.state = "running"
        job.available = now + timedelta(minutes=3)
        job.save()
        source = job.source or material(job.item)
        last = (
            None
            if job.round_id
            else Card.objects.filter(item_id=job.item_id, active=True).first()
        )
    try:
        content, meta = ai.generate_with_meta(
            source, last.content["prompt"] if last else None, duel=bool(job.round_id)
        )
        error = ""
    except ai.ModelError as exc:
        content, meta, error = None, None, str(exc)
    with transaction.atomic():
        job = Job.objects.filter(pk=job.pk, lease=token, state="running").first()
        if not job:
            return True
        if not live(job):
            job.state = "obsolete"
        elif error:
            job.error = error
            job.state = "failed" if job.attempts >= 3 else "queued"
            job.available = timezone.now() + timedelta(seconds=2**job.attempts)
            if job.state == "failed" and job.round_id:
                Duel.objects.filter(pk=job.round.duel_id, state="generating").update(
                    state="cancelled",
                    message="Question generation failed. Start a new match to try again.",
                )
        else:
            job.state, job.error = "done", ""
            if job.round_id:
                Round.objects.filter(pk=job.round_id).update(content=content, meta=meta)
                duel = job.round.duel
                if not duel.rounds.filter(content__isnull=True).exists():
                    duel.state = "ready"
                    duel.clock = timezone.now() + timedelta(minutes=5)
                    duel.save(update_fields=["state", "clock"])
            else:
                Card.objects.filter(item=job.item, active=True).update(active=False)
                Card.objects.create(item=job.item, content=content, meta=meta)
        job.save()
    return True
