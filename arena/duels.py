import hashlib
import random
import re
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import ai
from .common import Problem, audio_file, endpoint, integer, nickname, scope
from .feedback import GRADED_STATUSES, REASON_ORDER
from .jobs import material
from .models import Duel, Feedback, Job, Round, Submission, Target, Ticket

LIVE = ("generating", "ready", "playing", "reveal")
ROUND_SECONDS = 30
REVEAL_SECONDS = 7
PARTIAL_PENALTY_SECONDS = 3
FEEDBACK_PAUSE_MAX_SECONDS = 60
FEEDBACK_RESUME_SECONDS = 3
PAUSE_MS = FEEDBACK_PAUSE_MAX_SECONDS * 1000
READY_THRESHOLD = 2


def ready_threshold(size):
    """Questions needed before both players can ready up."""
    return min(READY_THRESHOLD, size)


def _pending_jobs(duel):
    """Queued, running or retryable work that can still produce a question."""
    return Job.objects.filter(
        round__duel=duel,
        round__content__isnull=True,
        state__in=["queued", "running"],
    )


def _select_round(duel, target):
    """Make the lowest generated unplayed round occupy play number `target`.

    Only two unplayed round numbers are exchanged through a free temporary
    number so `number_in_duel` holds; round IDs, items, jobs and generated
    content stay together. Rounds already presented (below `target`) are
    never renumbered.
    """
    turn = (
        duel.rounds.filter(content__isnull=False, number__gte=target)
        .order_by("number")
        .first()
    )
    if turn is None or turn.number == target:
        return turn
    other = duel.rounds.filter(number=target).first()
    temp = max(duel.rounds.values_list("number", flat=True)) + 1
    Round.objects.filter(pk=turn.pk).update(number=temp)
    if other is not None:
        Round.objects.filter(pk=other.pk).update(number=turn.number)
    Round.objects.filter(pk=turn.pk).update(number=target)
    turn.number = target
    return turn


def _last_round(duel):
    """True when the current reveal is known to be the match's last round."""
    return (
        not duel.rounds.filter(content__isnull=False, number__gt=duel.number).exists()
        and not _pending_jobs(duel).exists()
    )


def _settlement_counts(duel):
    played = duel.rounds.exclude(outcome="").count()
    failed = (
        Job.objects.filter(round__duel=duel, state="failed")
        .values("round_id")
        .distinct()
        .count()
    )
    return {"requested": duel.size, "played": played, "failed": failed}


def involving(user):
    return Duel.objects.filter(Q(a=user) | Q(b=user))


def pool(ids):
    return Target.objects.filter(
        archived=False,
        item__collection_id__in=ids,
        item__archived=False,
        cards__active=True,
    )


def expire_invites(now):
    Duel.objects.filter(
        state="invited", created__lt=now - timedelta(minutes=10)
    ).update(state="cancelled", message="The invitation expired.")


def prepare(duel):
    ids = list(pool(duel.scope).values_list("id", flat=True))
    if len(ids) < duel.size:
        raise Problem("There are too few ready items in the selected collections.")
    selected = random.sample(ids, duel.size)
    targets = Target.objects.select_related("item").in_bulk(selected)
    for i, pk in enumerate(selected, 1):
        target = targets[pk]
        item = target.item
        turn = Round.objects.create(duel=duel, number=i, target=target)
        Job.objects.create(
            kind="duel",
            item=item,
            target=target,
            round=turn,
            revision=item.revision,
            source=material(item),
        )
    Ticket.objects.filter(user_id__in=[duel.a_id, duel.b_id]).delete()
    Duel.objects.filter(
        Q(a_id__in=[duel.a_id, duel.b_id]) | Q(b_id__in=[duel.a_id, duel.b_id]),
        state="invited",
    ).exclude(pk=duel.pk).update(
        state="cancelled", message="A player joined another match."
    )
    duel.state = "generating"
    duel.save(update_fields=["state"])


def grade_submission(kind, units):
    if not units:
        return "error"
    if "incorrect" in units:
        return "incorrect"
    if "partial" in units:
        return "partial" if kind == "knowledge" else "incorrect"
    return "correct"


def _effective_time(submission):
    if submission.status == "partial":
        return submission.stopped + timedelta(seconds=PARTIAL_PENALTY_SECONDS)
    return submission.stopped


def resolve(turn, deadline, now):
    submissions = list(turn.submissions.all())
    for s in submissions:
        if s.status in ("upload", "grading") and s.expires <= now:
            s.status = "missed" if s.status == "upload" else "error"
            s.save(update_fields=["status"])

    contenders = [
        s
        for s in submissions
        if s.status in ("upload", "grading", "error", "correct", "partial")
    ]
    contenders.sort(
        key=lambda s: (
            _effective_time(s),
            1 if s.status == "partial" else 0,
            s.stopped,
            s.id,
        )
    )
    if contenders:
        first = contenders[0]
        if first.status in ("upload", "grading"):
            return "", None
        if first.status == "error":
            return "void", None
        if (
            first.status == "partial"
            and len(submissions) < 2
            and now < min(deadline, _effective_time(first))
        ):
            return "", None
        return "point", first.user_id

    if deadline <= now or len(submissions) == 2:
        return "no_point", None
    return "", None


def _pause_side(duel, user):
    return "a" if user.pk == duel.a_id else "b"


def _cap_at(since, used_ms):
    return since + timedelta(milliseconds=max(0, PAUSE_MS - used_ms))


def release_pause(duel, user, round_number=None):
    """Release the user's active reveal pause (shared by resume and submit).

    The transition is a conditional (compare-and-set) update guarded by the
    reported round: two concurrent releases can never double-count a budget
    or skip the shared resume buffer, and a late report for an earlier round
    cannot unpause the current reveal.
    """
    if duel.state != "reveal":
        return
    if round_number is not None and round_number != duel.number:
        return
    side = _pause_side(duel, user)
    since = getattr(duel, f"pause_{side}_since")
    if since is None:
        return
    now = timezone.now()
    used = min(
        PAUSE_MS,
        getattr(duel, f"pause_{side}_used_ms")
        + int((now - since).total_seconds() * 1000),
    )
    settled = Duel.objects.filter(
        pk=duel.pk,
        state="reveal",
        number=duel.number,
        **{f"pause_{side}_since": since},
    ).update(**{f"pause_{side}_used_ms": used, f"pause_{side}_since": None})
    if not settled:
        return  # a concurrent request released this pause first
    # Schedule the shared 3s buffer only when neither side remains paused;
    # the WHERE clause keeps this exact under concurrent releases.
    Duel.objects.filter(
        pk=duel.pk,
        state="reveal",
        number=duel.number,
        pause_a_since=None,
        pause_b_since=None,
    ).update(
        clock=now + timedelta(seconds=FEEDBACK_RESUME_SECONDS),
        reveal_resuming=True,
    )
    duel.refresh_from_db()


def advance(duel, now, published_round=None):
    # Re-read the room so a stale request instance can never advance from an
    # old snapshot, skip a round, reset a live clock or reopen a closed room.
    duel.refresh_from_db()
    if duel.state == "ready" and duel.clock and duel.clock <= now:
        duel.state, duel.message = "cancelled", "The ready check expired."
        duel.save(update_fields=["state", "message"])
    if duel.state == "generating":
        if duel.rounds.exclude(content=None).count() >= ready_threshold(duel.size):
            duel.state = "ready"
            duel.clock = now + timedelta(minutes=5)
            duel.save(update_fields=["state", "clock"])
        elif not _pending_jobs(duel).exists():
            duel.state, duel.message = (
                "cancelled",
                "Question generation failed. Start a new match to try again.",
            )
            duel.save(update_fields=["state", "message"])
    if duel.state == "reveal":
        # Settle pauses whose 60s per-round cap expired, even for players who
        # disconnected or went AFK, so a room can never stay stuck.
        released = None
        settled = []
        for side in ("a", "b"):
            since = getattr(duel, f"pause_{side}_since")
            cap = (
                None
                if since is None
                else _cap_at(since, getattr(duel, f"pause_{side}_used_ms"))
            )
            if cap is not None and cap <= now:
                settled += [f"pause_{side}_used_ms", f"pause_{side}_since"]
                setattr(duel, f"pause_{side}_used_ms", PAUSE_MS)
                setattr(duel, f"pause_{side}_since", None)
                released = cap if released is None else max(released, cap)
        if settled:
            duel.save(update_fields=settled)
        if duel.pause_a_since is not None or duel.pause_b_since is not None:
            return
        if released is not None:
            duel.clock = released + timedelta(seconds=FEEDBACK_RESUME_SECONDS)
            duel.reveal_resuming = True
            duel.save(update_fields=["clock", "reveal_resuming"])
    while duel.state in ("playing", "reveal"):
        if duel.state == "playing":
            turn = duel.rounds.get(number=duel.number)
            deadline = duel.clock + timedelta(seconds=ROUND_SECONDS)
            outcome, winner = resolve(turn, deadline, now)
            if not outcome:
                return
            turn.outcome, turn.winner_id = outcome, winner
            turn.save(update_fields=["outcome", "winner"])
            duel.state = "reveal"
            duel.waiting = False
            # A room with no connected players still follows its original timetable.
            settled = now if turn.submissions.exists() else deadline
            duel.clock = settled + timedelta(seconds=REVEAL_SECONDS)
        elif duel.clock > now:
            return
        else:
            turn = _select_round(duel, duel.number + 1)
            if turn is not None:
                duel.number += 1
                duel.state = "playing"
                if duel.waiting and not duel.reveal_resuming:
                    # The next question arrived during a generation wait: the
                    # resumed 30-second window starts at actual availability.
                    duel.clock = now
                elif (
                    published_round is not None
                    and turn.pk == published_round
                    and duel.clock <= now
                ):
                    # The question arrived after reveal expiry before the room
                    # was observed waiting: start at actual availability too.
                    duel.clock = now
                duel.waiting = False
            elif _pending_jobs(duel).exists():
                if not duel.waiting:
                    duel.waiting = True
                    duel.reveal_resuming = False
                    duel.save(update_fields=["waiting", "reveal_resuming"])
                elif duel.reveal_resuming:
                    # The feedback resume buffer ended while still waiting.
                    duel.reveal_resuming = False
                    duel.save(update_fields=["reveal_resuming"])
                return
            else:
                # Work is exhausted: settle on the rounds actually played.
                duel.waiting = False
                played = duel.rounds.exclude(outcome="")
                sa = played.filter(winner_id=duel.a_id).count()
                sb = played.filter(winner_id=duel.b_id).count()
                if not played.exclude(outcome="void").exists():
                    duel.state, duel.message = (
                        "cancelled",
                        "All rounds were void. No medal was awarded.",
                    )
                    duel.winner_id = None
                else:
                    duel.state = "finished"
                    duel.winner_id = (
                        duel.a_id if sa > sb else duel.b_id if sb > sa else None
                    )
        if duel.state != "reveal":
            # Leaving a reveal clears all per-round pause state.
            duel.pause_a_since = duel.pause_b_since = None
            duel.pause_a_used_ms = duel.pause_b_used_ms = 0
            duel.reveal_resuming = False
        duel.save(
            update_fields=[
                "state",
                "clock",
                "number",
                "message",
                "winner",
                "waiting",
                "pause_a_since",
                "pause_b_since",
                "pause_a_used_ms",
                "pause_b_used_ms",
                "reveal_resuming",
            ]
        )


def maintain_rooms():
    now = timezone.now()
    expire_invites(now)
    paused = Q(pause_a_since__isnull=False) | Q(pause_b_since__isnull=False)
    ids = Duel.objects.filter(
        Q(state="generating")
        | Q(state__in=["ready", "playing"], clock__lte=now)
        | Q(state="reveal")
        & (Q(clock__lte=now) | paused)
    ).values_list("pk", flat=True)
    for pk in list(ids):
        with transaction.atomic():
            advance(Duel.objects.get(pk=pk), now)


def available(user):
    for duel in involving(user).filter(state__in=LIVE):
        advance(duel, timezone.now())
        if duel.state in LIVE:
            return False
    return True


def summary(duel):
    return {
        "id": duel.pk,
        "a": {"id": duel.a_id, "name": nickname(duel.a)},
        "b": {"id": duel.b_id, "name": nickname(duel.b)},
        "mode": duel.mode,
        "size": duel.size,
        "state": duel.state,
        "winner": duel.winner_id,
        "message": duel.message,
    }


@endpoint()
@transaction.atomic
def lobby(request):
    now = timezone.now()
    expire_invites(now)
    Ticket.objects.filter(seen__lt=now - timedelta(seconds=90)).delete()
    ticket = Ticket.objects.filter(user=request.user).first()
    if ticket:
        ticket.seen = now
        ticket.save(update_fields=["seen"])
    available(request.user)
    query = involving(request.user).select_related("a", "b").order_by("-id")
    return {
        "ticket": (
            {
                "minimum": ticket.minimum,
                "maximum": ticket.maximum,
                "collections": ticket.collections,
            }
            if ticket
            else None
        ),
        "rooms": [summary(d) for d in query.filter(state__in=(*LIVE, "invited"))],
        "history": [
            summary(d) for d in query.filter(state__in=("finished", "cancelled"))[:8]
        ],
        "players": [
            {"id": u.id, "name": nickname(u)}
            for u in User.objects.filter(is_active=True).exclude(pk=request.user.pk)
        ],
    }


@endpoint("POST")
@transaction.atomic
def enter(request):
    d = request.payload
    mode = d.get("mode")
    if mode == "leave":
        Ticket.objects.filter(user=request.user).delete()
        return {"ok": True}
    if not available(request.user):
        raise Problem("Finish your active match first.", 409)
    ids = scope(d)
    if mode == "invite":
        other = (
            User.objects.filter(pk=integer(d.get("player")), is_active=True)
            .exclude(pk=request.user.pk)
            .first()
        )
        size = integer(d.get("size"), "question count", 1, 100)
        if not other or not available(other):
            raise Problem("This player is unavailable.")
        if pool(ids).count() < size:
            raise Problem("The selected collections have too few ready items.")
        expire_invites(timezone.now())
        existing = Duel.objects.filter(a=request.user, b=other, state="invited").first()
        if existing:
            raise Problem("You already have a pending invitation for this player.", 409)
        duel = Duel.objects.create(
            a=request.user, b=other, size=size, scope=ids, mode="invite"
        )
        return {"room": duel.pk}
    if mode != "match":
        raise Problem("Choose an invitation or matchmaking.")
    low = integer(d.get("minimum"), "minimum questions", 1, 100)
    high = integer(d.get("maximum"), "maximum questions", low, 100)
    if pool(ids).count() < low:
        raise Problem("The selected collections have too few ready items.")
    others = (
        Ticket.objects.filter(
            seen__gt=timezone.now() - timedelta(seconds=90),
            minimum__lte=high,
            maximum__gte=low,
        )
        .exclude(user=request.user)
        .order_by("?")
    )
    for other in others:
        shared = sorted(set(ids).intersection(other.collections))
        maximum = min(high, other.maximum, pool(shared).count())
        minimum = max(low, other.minimum)
        if maximum >= minimum and available(other.user):
            duel = Duel.objects.create(
                a=other.user,
                b=request.user,
                scope=shared,
                size=random.randint(minimum, maximum),
                mode="match",
            )
            prepare(duel)
            return {"room": duel.pk}
    Ticket.objects.update_or_create(
        user=request.user,
        defaults={
            "collections": ids,
            "minimum": low,
            "maximum": high,
            "seen": timezone.now(),
        },
    )
    return {"queued": True}


def own_room(user, pk):
    duel = involving(user).filter(pk=pk).select_related("a", "b").first()
    if not duel:
        raise Problem("Match not found.", 404)
    return duel


def _reported(user, turn):
    reasons = set()
    for fb in Feedback.objects.filter(user=user, scene="duel", round=turn):
        reasons.update(fb.reasons)
    order = {r: i for i, r in enumerate(REASON_ORDER)}
    return sorted(reasons, key=order.__getitem__)


def _reported_map(user, duel):
    """Reported reasons per round for one participant, in a single query."""
    grouped = {}
    for round_id, reasons in Feedback.objects.filter(
        user=user, scene="duel", round__duel=duel
    ).values_list("round_id", "reasons"):
        grouped.setdefault(round_id, set()).update(reasons)
    order = {r: i for i, r in enumerate(REASON_ORDER)}
    return {rid: sorted(rs, key=order.__getitem__) for rid, rs in grouped.items()}


def room_data(duel, user):
    now = timezone.now()
    advance(duel, now)
    data = {
        **summary(duel),
        "number": duel.number,
        "time": now,
        "clock": duel.clock,
        "ready_a": duel.ready_a,
        "ready_b": duel.ready_b,
        "collections": list(duel_collections(duel)),
        "score_a": duel.rounds.filter(winner_id=duel.a_id).count(),
        "score_b": duel.rounds.filter(winner_id=duel.b_id).count(),
        "required": ready_threshold(duel.size),
        "waiting_for_question": duel.waiting,
    }
    if duel.state in ("generating", "ready"):
        data["generated"] = duel.rounds.exclude(content=None).count()
        data["pending"] = _pending_jobs(duel).count()
    if duel.state in ("finished", "cancelled"):
        data.update(_settlement_counts(duel))
    if duel.state in ("playing", "reveal", "finished"):
        turn = duel.rounds.select_related("target__item__collection").get(
            number=duel.number
        )
        data["deadline"] = (
            duel.clock + timedelta(seconds=ROUND_SECONDS)
            if duel.state == "playing"
            else None
        )
        if duel.state != "playing" or now >= duel.clock:
            data["prompt"] = turn.content["prompt"]
            data["collection"] = turn.target.item.collection.name
            sub = turn.submissions.filter(user=user).first()
            data["submission"] = sub.status if sub else None
        if duel.state in ("reveal", "finished"):
            data["back"] = turn.content
            data["outcome"], data["point"] = turn.outcome, turn.winner_id
            data["units"] = sub.units if sub else []
            data["status"] = sub.status if sub else None
            other_sub = turn.submissions.exclude(user=user).first()
            data["opponent_status"] = other_sub.status if other_sub else None
            winner_sub = (
                (sub if turn.winner_id == user.id else other_sub)
                if turn.winner_id
                else None
            )
            data["winner_status"] = winner_sub.status if winner_sub else None
        if duel.state == "reveal":
            data["last_round"] = _last_round(duel)
            side = _pause_side(duel, user)
            other = "b" if side == "a" else "a"
            since = getattr(duel, f"pause_{side}_since")
            used = getattr(duel, f"pause_{side}_used_ms")
            other_since = getattr(duel, f"pause_{other}_since")
            other_used = getattr(duel, f"pause_{other}_used_ms")
            my_cap = _cap_at(since, used) if since is not None else None
            other_cap = (
                _cap_at(other_since, other_used) if other_since is not None else None
            )
            caps = [c for c in (my_cap, other_cap) if c]
            shared = max(caps) if caps else None
            data["round_id"] = turn.pk
            data["submission_id"] = sub.pk if sub else None
            data["gradable"] = bool(sub and sub.status in GRADED_STATUSES)
            data["reported_reasons"] = _reported(user, turn)
            data["pause"] = {
                "me_paused": since is not None,
                "opponent_paused": other_since is not None,
                # Both clients track the same shared countdown: the latest
                # active cap ends the shared pause. The personal budget stays
                # separate in me_remaining_ms.
                "cap_at": shared.isoformat() if shared else None,
                "me_remaining_ms": (
                    max(0, int((my_cap - now).total_seconds() * 1000))
                    if my_cap
                    else max(0, PAUSE_MS - used)
                ),
                "resuming": duel.reveal_resuming,
            }
        if duel.state == "finished":
            mine = {
                s.round_id: s
                for s in Submission.objects.filter(round__duel=duel, user=user)
            }
            theirs = {
                s.round_id: s
                for s in Submission.objects.filter(round__duel=duel).exclude(user=user)
            }
            # One query for this player's reported reasons across the match;
            # per-round ordering and participant scoping are preserved.
            reported = _reported_map(user, duel)
            rounds = []
            for r in duel.rounds.exclude(outcome="").order_by("number"):
                win = None
                if r.winner_id:
                    win = mine.get(r.pk) if r.winner_id == user.id else theirs.get(r.pk)
                rounds.append(
                    {
                        "round_id": r.pk,
                        "number": r.number,
                        "prompt": r.content["prompt"] if r.content else None,
                        "back": r.content,
                        "outcome": r.outcome,
                        "point": r.winner_id,
                        "units": mine[r.pk].units if r.pk in mine else [],
                        "status": mine[r.pk].status if r.pk in mine else None,
                        "opponent_status": (
                            theirs[r.pk].status if r.pk in theirs else None
                        ),
                        "winner_status": win.status if win else None,
                        "submission_id": mine[r.pk].pk if r.pk in mine else None,
                        "gradable": bool(
                            r.pk in mine and mine[r.pk].status in GRADED_STATUSES
                        ),
                        "reported_reasons": reported.get(r.pk, []),
                    }
                )
            data["rounds"] = rounds
    return data


def duel_collections(duel):
    from .models import Collection

    return Collection.objects.filter(id__in=duel.scope).values_list("name", flat=True)


@endpoint()
@transaction.atomic
def room(request, pk):
    expire_invites(timezone.now())
    return room_data(own_room(request.user, pk), request.user)


@endpoint("POST")
@transaction.atomic
def command(request, pk):
    expire_invites(timezone.now())
    duel = own_room(request.user, pk)
    action = request.payload.get("action")
    advance(duel, timezone.now())
    if action == "accept" and duel.state == "invited" and request.user.pk == duel.b_id:
        if not available(duel.a) or not available(duel.b):
            raise Problem("A player is already in a match.", 409)
        prepare(duel)
    elif action == "cancel" and duel.state == "invited":
        duel.state, duel.message = "cancelled", "Invitation closed."
        duel.save(update_fields=["state", "message"])
    elif action == "ready" and duel.state == "ready":
        if request.user.pk == duel.a_id:
            duel.ready_a = True
        else:
            duel.ready_b = True
        if duel.ready_a and duel.ready_b:
            _select_round(duel, duel.number)
            duel.state, duel.clock = "playing", timezone.now() + timedelta(seconds=3)
            duel.waiting = False
        duel.save()
    elif action == "stop":
        n = integer(request.payload.get("number"))
        if duel.state != "playing" or n != duel.number:
            raise Problem("This round has closed.", 409)
        now = timezone.now()
        if not duel.clock <= now < duel.clock + timedelta(seconds=ROUND_SECONDS):
            raise Problem("The answer window is closed.", 409)
        turn = duel.rounds.get(number=n)
        digest = request.payload.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise Problem("A recording digest is required.")
        sub, created = Submission.objects.get_or_create(
            round=turn,
            user=request.user,
            defaults={
                "stopped": now,
                "expires": now + timedelta(seconds=20),
                "digest": digest,
            },
        )
        if not created and sub.digest != digest:
            raise Problem("An answer was already submitted.", 409)
        return {"submission": sub.pk}
    elif action == "feedback_pause":
        n = integer(request.payload.get("number"))
        if duel.state != "reveal" or n != duel.number:
            raise Problem("Feedback is available after the match ends.", 409)
        side = _pause_side(duel, request.user)
        if getattr(duel, f"pause_{side}_since") is None:
            remaining = PAUSE_MS - getattr(duel, f"pause_{side}_used_ms")
            if remaining <= 0:
                raise Problem("Your pause budget for this round is used up.", 409)
            setattr(duel, f"pause_{side}_since", timezone.now())
            duel.save(update_fields=[f"pause_{side}_since"])
        return room_data(duel, request.user)
    elif action == "feedback_resume":
        n = integer(request.payload.get("number"))
        if duel.state != "reveal" or n != duel.number:
            raise Problem("Feedback is available after the match ends.", 409)
        release_pause(duel, request.user, round_number=n)
        return room_data(duel, request.user)
    else:
        raise Problem("This action is unavailable.", 409)
    return room_data(duel, request.user)


@endpoint("POST")
def submit_audio(request, pk):
    audio = audio_file(request)
    sid = integer(request.payload.get("submission"))
    with transaction.atomic():
        duel = own_room(request.user, pk)
        sub = (
            Submission.objects.select_related("round__target__item")
            .filter(pk=sid, user=request.user, round__duel=duel)
            .first()
        )
        if (
            not sub
            or sub.status != "upload"
            or sub.expires <= timezone.now()
            or sub.round.outcome
        ):
            raise Problem("This submission has closed.", 409)
        if sub.digest and hashlib.sha256(audio).hexdigest() != sub.digest:
            raise Problem("The upload does not match the submitted recording.", 409)
        sub.status, sub.expires = "grading", timezone.now() + timedelta(minutes=4)
        sub.save(update_fields=["status", "expires"])
    units, meta = [], {}
    kind = sub.round.target.item.kind
    for attempt in range(2):
        try:
            units, meta = ai.judge_with_meta(kind, sub.round.content, audio)
            break
        except ai.ModelError:
            if attempt == 1:
                break
    with transaction.atomic():
        status = grade_submission(kind, units)
        Submission.objects.filter(pk=sub.pk, status="grading").update(
            status=status, units=units, meta=meta
        )
        return room_data(own_room(request.user, pk), request.user)
