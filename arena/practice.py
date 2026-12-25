import hashlib
import random
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone
from fsrs import Card as Memory
from fsrs import Rating, Scheduler

from . import ai
from .common import Problem, audio_file, endpoint, integer, scope
from .feedback import REASON_ORDER
from .models import Card, Feedback, Progress, Review, Study

scheduler = Scheduler()
LABELS = {
    "A": "Needs a refresh",
    "B": "Needs practice",
    "C": "Partial recall",
    "D": "Correct recall",
    "E": "Quick recall",
}


def eligible(user, collections, count=20):
    memory = Progress.objects.filter(user=user, target_id=OuterRef("target_id"))
    cards = Card.objects.filter(
        active=True,
        target__archived=False,
        target__item__archived=False,
        target__item__collection_id__in=collections,
    )
    picked = list(
        cards.filter(Exists(memory.filter(due__lte=timezone.now())))
        .order_by(Subquery(memory.values("due")[:1]), "id")
        .values_list("id", flat=True)[:count]
    )
    if len(picked) < count:
        fresh = list(cards.filter(~Exists(memory)).values_list("id", flat=True))
        picked += random.sample(fresh, min(len(fresh), count - len(picked)))
    random.shuffle(picked)
    return picked


def reported_reasons(user, card):
    order = {reason: index for index, reason in enumerate(REASON_ORDER)}
    codes = set()
    rows = Feedback.objects.filter(user=user, scene="study", card=card).only("reasons")
    for row in rows:
        codes.update(row.reasons)
    return sorted(codes, key=order.__getitem__)


def result_review(study, card):
    """The review that produced study.result, tolerating results saved before
    review_id existed: the back was produced by the most recent same-grade
    review for this user/card (a study card is graded at most once per session)."""
    result = study.result or {}
    if result.get("review_id"):
        review = Review.objects.filter(
            pk=result["review_id"], user=study.user, card=card
        ).first()
        if review:
            return review
    return (
        Review.objects.filter(user=study.user, card=card, grade=result.get("grade"))
        .order_by("-at", "-pk")
        .first()
    )


def snapshot(study):
    while study.position < len(study.cards):
        card = Card.objects.select_related("target__item__collection").get(
            pk=study.cards[study.position]
        )
        item = card.target.item
        if (not item.archived and not card.target.archived) or study.result:
            data = {
                "id": study.pk,
                "position": study.position,
                "total": len(study.cards),
                "skips": study.skips,
                "prompt": card.content["prompt"],
                "type": item.kind,
                "collection": item.collection.name,
                "back": study.result,
                "card_id": card.pk,
                "reported_reasons": reported_reasons(study.user, card),
            }
            if study.result:
                data["title"] = item.title
                review = result_review(study, card)
                if review:
                    data["review_id"] = review.pk
                data["can_grade_feedback"] = bool(review) and study.result["grade"] != "A"
            return data
        study.position += 1
        study.save(update_fields=["position"])
    return {
        "id": study.pk,
        "done": True,
        "total": len(study.cards),
        "skips": study.skips,
    }


@endpoint("POST")
@transaction.atomic
def start(request):
    count = (
        integer(request.payload["count"], "question count", 1, 100)
        if "count" in request.payload
        else 20
    )
    ids = eligible(request.user, scope(request.payload), count)
    Study.objects.filter(user=request.user).delete()
    return snapshot(Study.objects.create(user=request.user, cards=ids))


@endpoint()
@transaction.atomic
def current(request):
    study = Study.objects.filter(user=request.user).first()
    return snapshot(study) if study else {"done": True}


def grade(units, elapsed):
    if "incorrect" in units:
        return "B"
    if "partial" in units:
        return "C"
    threshold = settings.QUICK_SECONDS + (len(units) - 1) * settings.EXTRA_BLANK_SECONDS
    return "E" if elapsed <= threshold * 1000 else "D"


def record(study, card, letter, units, elapsed, digest="", meta=None):
    now = timezone.now()
    progress, _ = Progress.objects.get_or_create(
        user=study.user, target=card.target, defaults={"memory": {}, "due": now}
    )
    memory = (
        Memory.from_dict(progress.memory)
        if progress.memory
        else Memory(card_id=card.target_id)
    )
    rating = {"D": Rating.Good, "E": Rating.Easy}.get(letter, Rating.Again)
    memory, _ = scheduler.review_card(memory, rating, review_datetime=now)
    progress.memory, progress.due = memory.to_dict(), memory.due
    progress.save()
    review = Review.objects.create(
        user=study.user,
        card=card,
        grade=letter,
        units=units,
        elapsed_ms=elapsed,
        at=now,
        audio_digest=digest,
        meta=meta or {},
    )
    study.result = {
        **card.content,
        "grade": letter,
        "label": LABELS[letter],
        "units": units,
        "due": memory.due.isoformat(),
        "review_id": review.pk,
    }
    study.claim = ""
    study.save()


@endpoint("POST")
def act(request):
    d = request.payload
    action = d.get("action")
    audio = audio_file(request) if action == "speak" else None
    elapsed = integer(d.get("elapsed"), "elapsed time", 0, 86400000) if audio else None
    with transaction.atomic():
        study = Study.objects.filter(user=request.user).first()
        if (
            not study
            or str(study.pk) != d.get("id")
            or integer(d.get("position"), lower=0) != study.position
        ):
            raise Problem("This study session has moved on. Reload the card.", 409)
        if study.position >= len(study.cards):
            return snapshot(study)
        card = Card.objects.select_related("target__item").get(
            pk=study.cards[study.position]
        )
        item = card.target.item
        if (item.archived or card.target.archived) and not study.result:
            return snapshot(study)
        if action == "next" and study.result or action == "skip" and not study.result:
            if study.claim and study.claimed_at > timezone.now() - timedelta(minutes=2):
                raise Problem("Your answer is being graded.", 409)
            study.skips += int(action == "skip")
            study.position += 1
            study.result, study.claim = None, ""
            study.save()
            return snapshot(study)
        if study.result:
            data = snapshot(study)
            if action == "speak":
                # A late Speak upload did not produce the displayed review.
                data["audio_accepted"] = False
            return data
        if study.claim and study.claimed_at > timezone.now() - timedelta(minutes=2):
            raise Problem("Your answer is being graded.", 409)
        if action == "forgot":
            record(study, card, "A", [], None)
            return snapshot(study)
        if action != "speak":
            raise Problem("Choose Skip, Speak or Forgot.")
        token = study.claim = uuid.uuid4().hex
        study.claimed_at = timezone.now()
        study.save(update_fields=["claim", "claimed_at"])
    try:
        units, meta = ai.judge_with_meta(item.kind, card.content, audio)
    except ai.ModelError:
        Study.objects.filter(pk=study.pk, claim=token).update(claim="")
        raise
    digest = hashlib.sha256(audio).hexdigest()
    with transaction.atomic():
        study = Study.objects.filter(pk=study.pk, claim=token).first()
        if not study:
            raise Problem("The study session has changed.", 409)
        record(
            study,
            card,
            grade(units, elapsed),
            units,
            elapsed,
            digest=digest,
            meta=meta,
        )
        data = snapshot(study)
        data["audio_accepted"] = True
        return data
