# Generated manually for staged SQLite-safe lossless Target schema migration.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("arena", "0006_duel_waiting"),
    ]

    operations = [
        migrations.AddField(
            model_name="duel",
            name="item_scope",
            field=models.JSONField(default=list),
        ),
        migrations.AddField(
            model_name="item",
            name="payload",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="item",
            name="source_id",
            field=models.CharField(
                blank=True, db_index=True, default="", max_length=120
            ),
        ),
        migrations.AddField(
            model_name="job",
            name="kind",
            field=models.CharField(default="card", max_length=16),
        ),
        migrations.CreateModel(
            name="Target",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("key", models.CharField(max_length=120)),
                ("dimension", models.CharField(default="core", max_length=32)),
                ("question_format", models.CharField(default="cloze", max_length=16)),
                ("spec", models.JSONField(default=dict)),
                ("order", models.PositiveIntegerField(default=0)),
                ("archived", models.BooleanField(default=False)),
                ("revision", models.PositiveIntegerField(default=1)),
                (
                    "item",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="targets",
                        to="arena.item",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="target",
            constraint=models.UniqueConstraint(
                fields=("item", "key"), name="unique_item_target_key"
            ),
        ),
        migrations.AddField(
            model_name="card",
            name="target",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="cards",
                to="arena.target",
            ),
        ),
        migrations.AddField(
            model_name="feedback",
            name="target",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="arena.target",
            ),
        ),
        migrations.AddField(
            model_name="job",
            name="target",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                to="arena.target",
            ),
        ),
        migrations.AddField(
            model_name="progress",
            name="target",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="progress",
                to="arena.target",
            ),
        ),
        migrations.AddField(
            model_name="round",
            name="card",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="arena.card",
            ),
        ),
        migrations.AddField(
            model_name="round",
            name="target",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="rounds",
                to="arena.target",
            ),
        ),
    ]
