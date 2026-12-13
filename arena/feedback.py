"""Preset-only user feedback with frozen debug snapshots and verified WAV evidence."""

import hashlib
import os
import tempfile
import uuid
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.http import QueryDict
from django.db.models import Q
from django.utils import timezone

from .common import Problem, audio_file, endpoint, integer
from .models import Card, Duel, Feedback, Review, Round, Submission, Study

REASON_CATEGORY = {
    "trivial_point": "question",
    "too_many_blanks": "question",
    "blank_too_long": "question",
    "correct_marked_wrong": "grading",
    "partial_should_be_correct": "grading",
}
REASON_LABELS = {
    "trivial_point": "Key point not important",
    "too_many_blanks": "Too many blanks",
    "blank_too_long": "Blank is too long",
    "correct_marked_wrong": "Correct answer marked wrong",
    "partial_should_be_correct": "Partial answer should be correct",
}
REASON_ORDER = tuple(REASON_CATEGORY)
GRADING_REASONS = frozenset(
    r for r, c in REASON_CATEGORY.items() if c == "grading"
)
GRADED_STATUSES = ("correct", "partial", "incorrect")


def _reasons(value, form):
    if form:
        if not isinstance(value, str):
            raise Problem("Choose at least one valid feedback reason.")
        raw = value.split(",")
    elif isinstance(value, list) and value:
        raw = value
    else:
        raise Problem("Choose at least one valid feedback reason.")
    for r in raw:
        if not isinstance(r, str) or r.strip() not in REASON_CATEGORY:
            raise Problem("Choose at least one valid feedback reason.")
    return list(dict.fromkeys(r.strip() for r in raw))


def _categories(reasons):
    return list(dict.fromkeys(REASON_CATEGORY[r] for r in reasons))


def _csv(values):
    return "," + ",".join(values) + "," if values else ""


def _study_target(user, d, has_grading):
    """Resolve the card plus the one effective review used for evidence.

    A historical review only proves card ownership; it is attached to the
    report via an explicit review_id or when a grading reason needs it.
    """
    card_id = integer(d.get("card_id"), "card")
    review = None
    if d.get("review_id") not in (None, ""):
        review = Review.objects.filter(
            pk=integer(d.get("review_id"), "review"), user=user, card_id=card_id
        ).first()
        if not review:
            raise Problem("Review not found.", 404)
    card = Card.objects.select_related("item__collection").filter(pk=card_id).first()
    study = Study.objects.filter(user=user).first()
    own_review = Review.objects.filter(user=user, card_id=card_id).exists()
    if not card or not (review or own_review or (study and card_id in study.cards)):
        raise Problem("Card not found.", 404)
    if review is None and has_grading:
        review = (
            Review.objects.filter(user=user, card=card)
            .exclude(grade="A")
            .order_by("-id")
            .first()
        )
    return card, review


def _duel_target(user, d):
    duel = Duel.objects.filter(Q(a=user) | Q(b=user), pk=integer(d.get("duel_id"), "duel")).first()
    if not duel:
        raise Problem("Match not found.", 404)
    if duel.state not in ("reveal", "finished"):
        raise Problem("This round is not open for feedback yet.", 409)
    turn = None
    if d.get("round_id") not in (None, ""):
        turn = Round.objects.filter(duel=duel, pk=integer(d.get("round_id"), "round")).first()
    elif d.get("round_number") not in (None, ""):
        turn = Round.objects.filter(duel=duel, number=integer(d.get("round_number"), "round")).first()
    if not turn or not turn.outcome:
        raise Problem("Round not found.", 404)
    return duel, turn


def _item_snapshot(item):
    return {
        "id": item.pk,
        "collection": item.collection.name,
        "kind": item.kind,
        "title": item.title,
        "text": item.text,
        "revision": item.revision,
    }


def _study_snapshot(card, review):
    return {
        "scene": "study",
        "item": _item_snapshot(card.item),
        "card_id": card.pk,
        "content": card.content,
        "meta": card.meta,
        "review": (
            {
                "id": review.pk,
                "grade": review.grade,
                "units": review.units,
                "elapsed_ms": review.elapsed_ms,
                "at": review.at.isoformat(),
                "audio_digest": review.audio_digest,
                "meta": review.meta,
            }
            if review
            else None
        ),
    }


def _duel_snapshot(duel, turn):
    return {
        "scene": "duel",
        "item": _item_snapshot(turn.item),
        "duel_id": duel.pk,
        "round_id": turn.pk,
        "duel_state": duel.state,
        "content": turn.content,
        "meta": turn.meta,
        "round": {
            "number": turn.number,
            "outcome": turn.outcome,
            "winner_id": turn.winner_id,
            "submissions": [
                {
                    "user_id": s.user_id,
                    "status": s.status,
                    "units": s.units,
                    "stopped": s.stopped.isoformat(),
                    "expires": s.expires.isoformat(),
                    "digest": s.digest,
                    "meta": s.meta,
                }
                for s in turn.submissions.order_by("user_id")
            ],
        },
    }


def _store_audio(user, target, digest, audio):
    """Return (relative filename, wrote_new_file) for verified audio."""
    folder = Path(settings.DATA) / "feedback_audio"
    saved = Feedback.objects.filter(
        user=user, audio_sha256=digest, audio_available=True, **target
    ).first()
    if saved:
        return saved.audio_path, False
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4()}.wav"
    fd, tmp_name = tempfile.mkstemp(dir=folder, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(audio)
        os.replace(tmp_name, folder / name)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return name, True


@endpoint("POST")
def submit(request):
    d = request.payload
    form = isinstance(d, QueryDict)
    scene = d.get("scene")
    if scene not in ("study", "duel"):
        raise Problem("Choose study or duel feedback.")
    reasons = _reasons(d.get("reasons"), form)
    has_grading = any(r in GRADING_REASONS for r in reasons)
    audio = audio_file(request) if request.FILES.get("audio") else None
    if audio and not has_grading:
        raise Problem("Audio is only accepted with grading feedback.")

    if scene == "study":
        card, review = _study_target(request.user, d, has_grading)
        if has_grading and (review is None or review.grade == "A"):
            raise Problem("Grading feedback needs a voice-graded review.", 409)
        digest = review.audio_digest if (review and has_grading) else ""
        snapshot = _study_snapshot(card, review)
        target = {"card": card}
    else:
        duel, turn = _duel_target(request.user, d)
        sub = Submission.objects.filter(round=turn, user=request.user).first()
        if has_grading and (not sub or sub.status not in GRADED_STATUSES):
            raise Problem("Grading feedback needs your graded voice submission.", 409)
        digest = sub.digest if sub else ""
        snapshot = _duel_snapshot(duel, turn)
        target = {"round": turn}

    if audio:
        if not digest:
            raise Problem("No stored recording digest exists to verify this audio.")
        if hashlib.sha256(audio).hexdigest() != digest:
            raise Problem("The upload does not match the graded recording.", 409)

    audio_name, wrote = "", False
    try:
        with transaction.atomic():
            reported = set()
            for fb in Feedback.objects.filter(
                user=request.user, scene=scene, **target
            ):
                reported.update(fb.reasons)
            fresh = [r for r in reasons if r not in reported]
            if not fresh:
                raise Problem("These reasons were already reported.", 409)
            # Recordings are retained only on rows that still report a grading reason.
            keep_audio = bool(audio) and any(r in GRADING_REASONS for r in fresh)
            categories = _categories(fresh)
            if keep_audio:
                audio_name, wrote = _store_audio(request.user, target, digest, audio)
            feedback = Feedback.objects.create(
                user=request.user,
                item=card.item if scene == "study" else turn.item,
                scene=scene,
                card=target.get("card"),
                review=review if scene == "study" else None,
                duel=duel if scene == "duel" else None,
                round=target.get("round"),
                submission=sub if scene == "duel" else None,
                categories=categories,
                reasons=fresh,
                categories_csv=_csv(categories),
                reasons_csv=_csv(fresh),
                snapshot=snapshot,
                audio_path=audio_name,
                audio_sha256=digest if keep_audio else "",
                audio_available=keep_audio,
                status="open",
            )
            if scene == "duel":
                # Re-read the duel inside this write transaction: the release
                # is the same atomic current-round transition the resume
                # action uses, so two concurrent submits cannot double-count
                # a pause budget or skip the shared resume buffer, and a
                # report for an earlier round never unpauses the current
                # reveal.
                from . import duels

                room_duel = Duel.objects.get(pk=duel.pk)
                duels.advance(room_duel, timezone.now())
                duels.release_pause(
                    room_duel, request.user, round_number=turn.number
                )
    except Exception:
        if wrote:
            (Path(settings.DATA) / "feedback_audio" / audio_name).unlink(missing_ok=True)
        raise
    reported.update(fresh)
    order = {r: i for i, r in enumerate(REASON_ORDER)}
    return {
        "id": feedback.pk,
        "reported_reasons": sorted(reported, key=order.__getitem__),
    }
