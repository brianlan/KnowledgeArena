import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

USER = settings.AUTH_USER_MODEL


class LanguagePreference(models.Model):
    DEFAULT = "zh-CN"
    CHOICES = {"zh-CN": "简体中文", "en": "English"}
    user = models.OneToOneField(USER, on_delete=models.CASCADE, primary_key=True)
    language = models.CharField(max_length=5, choices=CHOICES, default=DEFAULT)


class Collection(models.Model):
    name = models.CharField(max_length=120, unique=True)
    tags = models.JSONField(default=list)


class Item(models.Model):
    collection = models.ForeignKey(
        Collection, on_delete=models.PROTECT, related_name="items"
    )
    kind = models.CharField(max_length=12)
    source_id = models.CharField(
        max_length=120, blank=True, default="", db_index=True
    )
    title = models.CharField(max_length=240, blank=True)
    text = models.TextField()
    payload = models.JSONField(default=dict)
    archived = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "kind", "text"],
                name="unique_collection_kind_text",
            ),
            models.UniqueConstraint(
                fields=["collection", "kind", "source_id"],
                condition=~Q(source_id=""),
                name="unique_collection_kind_source_id",
            ),
        ]


class Target(models.Model):
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="targets")
    key = models.CharField(max_length=120)
    dimension = models.CharField(max_length=32, default="core")
    question_format = models.CharField(max_length=16, default="cloze")
    spec = models.JSONField(default=dict)
    order = models.PositiveIntegerField(default=0)
    archived = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["item", "key"], name="unique_item_target_key"
            )
        ]


def ensure_default_target(item):
    target = item.targets.order_by("order", "id").first()
    if target is not None:
        return target
    target, _ = Target.objects.get_or_create(
        item=item,
        key="legacy:default",
        defaults={
            "dimension": "recitation" if item.kind == "passage" else "core",
            "question_format": "cloze",
            "archived": item.archived,
            "revision": item.revision,
        },
    )
    return target


class Card(models.Model):
    target = models.ForeignKey(
        Target, on_delete=models.PROTECT, related_name="cards"
    )
    content = models.JSONField()
    meta = models.JSONField(default=dict)
    active = models.BooleanField(default=True)
    created = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["target"],
                condition=Q(active=True),
                name="one_active_card_per_target",
            )
        ]


class Progress(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE)
    target = models.ForeignKey(
        Target, on_delete=models.PROTECT, related_name="progress"
    )
    memory = models.JSONField()
    due = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "target"], name="one_target_memory"
            )
        ]


class Study(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    user = models.OneToOneField(USER, on_delete=models.CASCADE)
    cards = models.JSONField()
    position = models.PositiveIntegerField(default=0)
    skips = models.PositiveIntegerField(default=0)
    result = models.JSONField(null=True)
    claim = models.CharField(max_length=40, blank=True)
    claimed_at = models.DateTimeField(null=True)


class Review(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE)
    card = models.ForeignKey(Card, on_delete=models.PROTECT)
    grade = models.CharField(max_length=1)
    units = models.JSONField(default=list)
    elapsed_ms = models.PositiveIntegerField(null=True)
    at = models.DateTimeField(default=timezone.now, db_index=True)
    audio_digest = models.CharField(max_length=64, blank=True, default="")
    meta = models.JSONField(default=dict)


class Ticket(models.Model):
    user = models.OneToOneField(USER, on_delete=models.CASCADE)
    collections = models.JSONField()
    minimum = models.PositiveIntegerField()
    maximum = models.PositiveIntegerField()
    seen = models.DateTimeField(default=timezone.now)


class Duel(models.Model):
    a = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="duels_a")
    b = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="duels_b")
    scope = models.JSONField()
    item_scope = models.JSONField(default=list)
    size = models.PositiveIntegerField()
    mode = models.CharField(max_length=10)
    state = models.CharField(max_length=16, default="invited", db_index=True)
    ready_a = models.BooleanField(default=False)
    ready_b = models.BooleanField(default=False)
    number = models.PositiveIntegerField(default=1)
    clock = models.DateTimeField(null=True)
    winner = models.ForeignKey(
        USER, null=True, on_delete=models.PROTECT, related_name="medals"
    )
    message = models.CharField(max_length=200, blank=True)
    created = models.DateTimeField(default=timezone.now)
    pause_a_since = models.DateTimeField(null=True)
    pause_b_since = models.DateTimeField(null=True)
    pause_a_used_ms = models.PositiveIntegerField(default=0)
    pause_b_used_ms = models.PositiveIntegerField(default=0)
    reveal_resuming = models.BooleanField(default=False)
    waiting = models.BooleanField(default=False)


class Round(models.Model):
    duel = models.ForeignKey(Duel, on_delete=models.CASCADE, related_name="rounds")
    number = models.PositiveIntegerField()
    target = models.ForeignKey(
        Target, on_delete=models.PROTECT, related_name="rounds"
    )
    card = models.ForeignKey(Card, null=True, on_delete=models.PROTECT)
    content = models.JSONField(null=True)
    meta = models.JSONField(default=dict)
    winner = models.ForeignKey(USER, null=True, on_delete=models.PROTECT)
    outcome = models.CharField(max_length=16, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["duel", "number"], name="number_in_duel"),
            models.UniqueConstraint(fields=["duel", "target"], name="target_in_duel"),
        ]


class Submission(models.Model):
    round = models.ForeignKey(
        Round, on_delete=models.CASCADE, related_name="submissions"
    )
    user = models.ForeignKey(USER, on_delete=models.PROTECT)
    digest = models.CharField(max_length=64, default="")
    stopped = models.DateTimeField(default=timezone.now)
    expires = models.DateTimeField()
    status = models.CharField(max_length=12, default="upload")
    units = models.JSONField(default=list)
    meta = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["round", "user"], name="one_submission")
        ]


class Feedback(models.Model):
    user = models.ForeignKey(USER, on_delete=models.CASCADE)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="feedback")
    target = models.ForeignKey(Target, null=True, on_delete=models.PROTECT)
    scene = models.CharField(max_length=5, db_index=True)
    card = models.ForeignKey(Card, null=True, on_delete=models.PROTECT)
    review = models.ForeignKey(Review, null=True, on_delete=models.PROTECT)
    duel = models.ForeignKey(Duel, null=True, on_delete=models.PROTECT)
    round = models.ForeignKey(Round, null=True, on_delete=models.PROTECT)
    submission = models.ForeignKey(Submission, null=True, on_delete=models.PROTECT)
    resolved_by = models.ForeignKey(
        USER, null=True, on_delete=models.PROTECT, related_name="resolved_feedback"
    )
    categories = models.JSONField(default=list)
    reasons = models.JSONField(default=list)
    categories_csv = models.CharField(max_length=64, blank=True, default="")
    reasons_csv = models.CharField(max_length=128, blank=True, default="")
    snapshot = models.JSONField()
    audio_path = models.CharField(max_length=120, blank=True)
    audio_sha256 = models.CharField(max_length=64, blank=True)
    audio_available = models.BooleanField(default=False)
    status = models.CharField(max_length=8, default="open", db_index=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    resolved_at = models.DateTimeField(null=True)


class Job(models.Model):
    kind = models.CharField(max_length=16, default="card")
    item = models.ForeignKey(Item, on_delete=models.CASCADE)
    target = models.ForeignKey(Target, null=True, on_delete=models.CASCADE)
    round = models.OneToOneField(Round, null=True, on_delete=models.CASCADE)
    revision = models.PositiveIntegerField()
    state = models.CharField(max_length=12, default="queued", db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    available = models.DateTimeField(default=timezone.now)
    lease = models.CharField(max_length=40, blank=True)
    error = models.CharField(max_length=240, blank=True)
    source = models.JSONField(null=True)
