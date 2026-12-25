from django.db import migrations
from django.db.models import Q


def delete_legacy_duel_jobs(apps, schema_editor):
    Job = apps.get_model("arena", "Job")
    Job.objects.using(schema_editor.connection.alias).filter(
        Q(round__isnull=False) | Q(kind="duel")
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("arena", "0009_enforce_target_constraints"),
    ]

    operations = [
        migrations.RunPython(delete_legacy_duel_jobs, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="job",
            name="round",
        ),
    ]
