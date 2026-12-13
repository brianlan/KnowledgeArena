from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("arena", "0004_feedback"),
    ]

    operations = [
        migrations.AddField(
            model_name="duel",
            name="pause_a_since",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="duel",
            name="pause_b_since",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="duel",
            name="pause_a_used_ms",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="duel",
            name="pause_b_used_ms",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="duel",
            name="reveal_resuming",
            field=models.BooleanField(default=False),
        ),
    ]
