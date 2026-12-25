import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import ai, content, selection
from .common import Problem
from .models import Card, Job, ensure_default_target


def live(job):
    if job.item.archived:
        return False
    if job.kind == "decompose":
        return job.item.revision == job.revision
    if job.target_id is not None:
        return not job.target.archived and job.target.revision == job.revision
    return job.item.revision == job.revision


def work_one():
    now = timezone.now()
    with transaction.atomic():
        job = (
            Job.objects.select_related("item", "target")
            .filter(state__in=["queued", "running"], available__lte=now)
            .order_by("available", "id")
            .first()
        )
        if not job:
            return False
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
            # Another worker claimed this job first; retry on the next pass.
            return False
        job.lease = token
        job.attempts += 1
        job.state = "running"

        job_kind = job.kind
        item = job.item
        target = None
        previous = None
        if job_kind != "decompose":
            target = job.target or ensure_default_target(item)
            last = Card.objects.filter(target=target, active=True).first()
            previous = last.content["prompt"] if last else None

    plan_result = None
    card_content = None
    meta = None
    error = ""
    try:
        if job_kind == "decompose":
            plan_result = content.plan_targets(item, llm=ai)
        else:
            card_content, meta = content.render_card(
                item, target, previous=previous, llm=ai
            )
    except (ai.ModelError, Problem) as exc:
        error = str(exc)

    with transaction.atomic():
        job = (
            Job.objects.select_related("item", "target")
            .filter(pk=job.pk, lease=token, state="running")
            .first()
        )
        if not job:
            return True
        now = timezone.now()
        if not live(job):
            job.state = "obsolete"
            job.save(update_fields=["state"])
            return True
        if error:
            job.error = error[:240]
            job.state = "failed" if job.attempts >= 3 else "queued"
            job.available = now + timedelta(seconds=2**job.attempts)
        else:
            job.state, job.error = "done", ""
            if job.kind == "decompose":
                selection.sync_targets(job.item, plan_result.targets)
            else:
                card_target = job.target or ensure_default_target(job.item)
                Card.objects.filter(target=card_target, active=True).update(
                    active=False
                )
                Card.objects.create(
                    target=card_target, content=card_content, meta=meta or {}
                )
        job.save()
    return True
