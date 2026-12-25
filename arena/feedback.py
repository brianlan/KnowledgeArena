"""Preset-only user feedback with frozen debug snapshots and verified WAV evidence."""

import hashlib
import os
import tempfile
import uuid
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.http import FileResponse, JsonResponse, QueryDict
from django.db.models import Q
from django.utils import timezone

from . import content
from .common import Problem, audio_file, endpoint, integer, nickname
from .models import Card, Duel, Feedback, Review, Round, Submission, Study

REASON_CATEGORY = {
    "trivial_point": "question",
    "too_many_blanks": "question",
    "blank_too_long": "question",
    "unclear_question": "question",
    "answer_too_long": "question",
    "correct_marked_wrong": "grading",
    "partial_should_be_correct": "grading",
}
REASON_LABELS = {
    "trivial_point": "Key point not important",
    "too_many_blanks": "Too many blanks",
    "blank_too_long": "Blank is too long",
    "unclear_question": "Question wording is unclear",
    "answer_too_long": "Reference answer is too long to speak",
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
    card = (
        Card.objects.select_related("target__item__collection")
        .filter(pk=card_id)
        .first()
    )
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
        turn = (
            Round.objects.select_related("target__item__collection")
            .filter(duel=duel, pk=integer(d.get("round_id"), "round"))
            .first()
        )
    elif d.get("round_number") not in (None, ""):
        turn = (
            Round.objects.select_related("target__item__collection")
            .filter(duel=duel, number=integer(d.get("round_number"), "round"))
            .first()
        )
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


def _target_snapshot(target):
    return {
        "id": target.pk,
        "key": target.key,
        "dimension": target.dimension,
        "question_format": target.question_format,
    }


def _study_snapshot(card, review):
    return {
        "scene": "study",
        "item": _item_snapshot(card.target.item),
        "target": _target_snapshot(card.target),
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
        "item": _item_snapshot(turn.target.item),
        "target": _target_snapshot(turn.target),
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
        card_content = card.content
        target_obj = card.target
        if has_grading and (review is None or review.grade == "A"):
            raise Problem("Grading feedback needs a voice-graded review.", 409)
        digest = review.audio_digest if (review and has_grading) else ""
        snapshot = _study_snapshot(card, review)
        target = {"card": card}
    else:
        duel, turn = _duel_target(request.user, d)
        card_content = turn.content
        target_obj = turn.target
        sub = Submission.objects.filter(round=turn, user=request.user).first()
        if has_grading and (not sub or sub.status not in GRADED_STATUSES):
            raise Problem("Grading feedback needs your graded voice submission.", 409)
        digest = sub.digest if sub else ""
        snapshot = _duel_snapshot(duel, turn)
        target = {"round": turn}

    card_format = (card_content or {}).get("format", "cloze")
    policy = content.policy_for(
        target_obj.item.kind, card_format, dimension=target_obj.dimension
    )
    allowed_question = set(policy.feedback_question_reasons)
    if any(
        REASON_CATEGORY[r] == "question" and r not in allowed_question
        for r in reasons
    ):
        raise Problem("Choose feedback reasons that match this question format.")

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
            target_obj = card.target if scene == "study" else turn.target
            feedback = Feedback.objects.create(
                user=request.user,
                item=target_obj.item,
                target=target_obj,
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


def _admin_row(fb):
    duel = fb.scene == "duel"
    ref = (
        f"card {fb.card_id}"
        if not duel
        else f"duel {fb.duel_id} · round {fb.round.number}"
    )
    if not duel and fb.review_id:
        ref += f" · review {fb.review_id}"
    return {
        "id": fb.pk,
        "created_at": fb.created_at.isoformat(),
        "user": {"id": fb.user_id, "name": nickname(fb.user)},
        "scene": fb.scene,
        # scene_ref stays on the documented list interface for callers; the
        # view renders localizable labels from the numeric identifiers.
        "scene_ref": ref,
        "card_id": None if duel else fb.card_id,
        "review_id": None if duel or not fb.review_id else fb.review_id,
        "duel_id": fb.duel_id if duel else None,
        "round_number": (fb.round.number if fb.round else None) if duel else None,
        "categories": fb.categories,
        "reasons": fb.reasons,
        "status": fb.status,
        "resolved_at": fb.resolved_at.isoformat() if fb.resolved_at else None,
        "resolved_by": nickname(fb.resolved_by) if fb.resolved_by else None,
        "audio_available": fb.audio_available,
        "audio_url": (
            f"/api/admin/feedback/{fb.pk}/audio" if fb.audio_available else None
        ),
        "snapshot": fb.snapshot,
    }


def apply_feedback_filters(qs, scene="", status="", category="", reasons=()):
    """Apply the documented admin/CLI feedback filters with the flat *_csv
    helper columns (SQLite-safe and accurate without JSON lookups).

    Unknown values are ignored, matching the admin API's lenient GET
    semantics; the CLI validates before calling so it can reject them.
    """
    if scene in ("study", "duel"):
        qs = qs.filter(scene=scene)
    if status in ("open", "resolved"):
        qs = qs.filter(status=status)
    if category in ("question", "grading"):
        qs = qs.filter(categories_csv__contains=f",{category},")
    for reason in reasons:
        if reason in REASON_CATEGORY:
            qs = qs.filter(reasons_csv__contains=f",{reason},")
    return qs


@endpoint(admin=True)
def admin_list(request):
    qs = apply_feedback_filters(
        Feedback.objects.select_related("user", "resolved_by", "round").order_by(
            "-created_at", "-id"
        ),
        scene=request.GET.get("scene") or "",
        status=request.GET.get("status") or "",
        category=request.GET.get("category") or "",
        reasons=(request.GET.get("reason") or "",),
    )
    page = integer(request.GET.get("page", "1"), "page")
    total = qs.count()
    rows = list(qs[(page - 1) * 25 : page * 25])
    return {
        "feedback": [_admin_row(fb) for fb in rows],
        "total": total,
        "page": page,
        "page_size": 25,
    }


@endpoint("POST", admin=True)
def admin_set_status(request, pk):
    fb = Feedback.objects.filter(pk=pk).first()
    if not fb:
        raise Problem("Feedback not found.", 404)
    status = request.payload.get("status")
    if status not in ("open", "resolved"):
        raise Problem("Status must be open or resolved.")
    fb.status = status
    if status == "resolved":
        fb.resolved_at = timezone.now()
        fb.resolved_by = request.user
    else:
        fb.resolved_at = None
        fb.resolved_by = None
    fb.save(update_fields=["status", "resolved_at", "resolved_by"])
    return {
        "id": fb.pk,
        "status": fb.status,
        "resolved_at": fb.resolved_at.isoformat() if fb.resolved_at else None,
        "resolved_by": nickname(fb.resolved_by) if fb.resolved_by else None,
    }


def admin_audio(request, pk):
    # Custom view: streams a file instead of JSON, and enforces its own
    # authentication before touching the filesystem.
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Please sign in."}, status=401)
    if not request.user.is_staff:
        return JsonResponse({"error": "Administrator access required."}, status=403)
    fb = Feedback.objects.filter(pk=pk, audio_available=True).first()
    folder = (Path(settings.DATA) / "feedback_audio").resolve()
    path = None
    if fb and fb.audio_path:
        try:
            path = (folder / fb.audio_path).resolve()
            path.relative_to(folder)
        except (OSError, ValueError):
            path = None
    if path is None or not path.is_file():
        return JsonResponse({"error": "Recording not found."}, status=404)
    response = FileResponse(path.open("rb"), content_type="audio/wav")
    response["Cache-Control"] = "private, no-store"
    return response
