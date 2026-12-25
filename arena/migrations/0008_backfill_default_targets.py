# Backfill one default Target per existing Item and attach existing rows losslessly.

from django.db import migrations


def backfill_default_targets(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    Item = apps.get_model("arena", "Item")
    Target = apps.get_model("arena", "Target")
    Card = apps.get_model("arena", "Card")
    Progress = apps.get_model("arena", "Progress")
    Round = apps.get_model("arena", "Round")
    Feedback = apps.get_model("arena", "Feedback")
    Job = apps.get_model("arena", "Job")

    target_by_item = {}
    for item in Item.objects.using(db_alias).all().order_by("id"):
        target = Target.objects.using(db_alias).create(
            item_id=item.id,
            key="legacy:default",
            dimension="recitation" if item.kind == "passage" else "core",
            question_format="cloze",
            spec={},
            order=0,
            archived=item.archived,
            revision=item.revision,
        )
        target_by_item[item.id] = target.id

    for item_id, target_id in target_by_item.items():
        Card.objects.using(db_alias).filter(item_id=item_id).update(target_id=target_id)
        Progress.objects.using(db_alias).filter(item_id=item_id).update(
            target_id=target_id
        )
        Round.objects.using(db_alias).filter(item_id=item_id).update(
            target_id=target_id
        )
        Feedback.objects.using(db_alias).filter(item_id=item_id).update(
            target_id=target_id
        )
        Job.objects.using(db_alias).filter(
            item_id=item_id, round_id__isnull=True
        ).update(kind="card", target_id=target_id)
        Job.objects.using(db_alias).filter(
            item_id=item_id, round_id__isnull=False
        ).update(kind="duel", target_id=target_id)


class Migration(migrations.Migration):
    dependencies = [
        ("arena", "0007_target_schema_add"),
    ]

    operations = [
        migrations.RunPython(backfill_default_targets, migrations.RunPython.noop),
    ]
