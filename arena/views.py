from datetime import datetime, time, timedelta

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.db.models import Count
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie

from .catalog import collection_rows
from .common import Problem, endpoint, nickname
from .models import Duel, LanguagePreference, Progress, Review


def guest_language(request):
    lang = request.COOKIES.get("arena_language")
    return lang if lang in LanguagePreference.CHOICES else LanguagePreference.DEFAULT


def display_language(request):
    if request.user.is_authenticated:
        pref = getattr(request.user, "languagepreference", None)
        return pref.language if pref else LanguagePreference.DEFAULT
    return guest_language(request)


@ensure_csrf_cookie
def shell(request):
    return render(request, "index.html", {"language": display_language(request)})


@endpoint(public=True)
def me(request):
    u = request.user
    return {
        "user": {
            "id": u.id,
            "name": nickname(u),
            "admin": u.is_staff,
            "language": display_language(request),
        }
        if u.is_authenticated
        else None
    }


@endpoint("POST", public=True)
def signin(request):
    username, password = (
        request.payload.get("username"),
        request.payload.get("password"),
    )
    if not isinstance(username, str) or not isinstance(password, str):
        raise Problem("Enter your username and password.")
    user = authenticate(request, username=username, password=password)
    if not user:
        raise Problem("Incorrect username or password.", 401)
    LanguagePreference.objects.get_or_create(
        user=user, defaults={"language": guest_language(request)}
    )
    login(request, user)
    return {"id": user.id}


@endpoint("POST")
def set_language(request):
    lang = request.payload.get("language")
    if not isinstance(lang, str) or lang not in LanguagePreference.CHOICES:
        raise Problem("Choose a supported language.")
    LanguagePreference.objects.update_or_create(
        user=request.user, defaults={"language": lang}
    )
    return {"language": lang}


@endpoint("POST")
def signout(request):
    logout(request)
    return {"ok": True}


@endpoint()
def home(request):
    user = request.user
    today = timezone.localdate()
    day_start = timezone.make_aware(datetime.combine(today, time.min))
    days = [today - timedelta(days=i) for i in reversed(range(7))]
    reviews = Review.objects.filter(user=user)
    stats = {
        r["grade"]: r["n"] for r in reviews.values("grade").annotate(n=Count("id"))
    }
    spoken = sum(stats.get(g, 0) for g in "BCDE")
    from django.db.models.functions import TruncDate

    recent = {
        r["day"]: r["n"]
        for r in reviews.filter(at__gte=day_start - timedelta(days=6))
        .annotate(day=TruncDate("at"))
        .values("day")
        .annotate(n=Count("id"))
    }
    due = Progress.objects.filter(
        user=user,
        target__archived=False,
        target__item__archived=False,
        target__cards__active=True,
        due__lt=day_start + timedelta(days=1),
    ).count()
    return {
        "due": due,
        "accuracy": round(100 * (stats.get("D", 0) + stats.get("E", 0)) / spoken)
        if spoken
        else None,
        "forgot": stats.get("A", 0),
        "reviews": sum(recent.values()),
        "spoken": spoken,
        "days": [{"date": d.isoformat(), "count": recent.get(d, 0)} for d in days],
        "medals": user.medals.count(),
        "collections": collection_rows(),
        "invitations": Duel.objects.filter(
            b=user, state="invited", created__gte=timezone.now() - timedelta(minutes=10)
        ).count(),
    }


@endpoint()
def leaderboard(request):
    users = (
        User.objects.filter(is_active=True)
        .annotate(total=Count("medals"))
        .order_by("-total", "first_name", "id")
    )
    rows, previous, rank = [], None, 0
    for index, user in enumerate(users, 1):
        if user.total != previous:
            rank, previous = index, user.total
        rows.append(
            {"rank": rank, "id": user.pk, "name": nickname(user), "medals": user.total}
        )
    return {"players": rows}
