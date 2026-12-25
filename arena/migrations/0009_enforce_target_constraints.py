# Enforce non-null Target foreign keys, replace legacy constraints, and drop old Item FKs.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("arena", "0008_backfill_default_targets"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="card",
            name="one_active_card",
        ),
        migrations.RemoveConstraint(
            model_name="item",
            name="unique_collection_text",
        ),
        migrations.RemoveConstraint(
            model_name="progress",
            name="one_memory",
        ),
        migrations.RemoveConstraint(
            model_name="round",
            name="item_in_duel",
        ),
        migrations.AlterField(
            model_name="card",
            name="target",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="cards",
                to="arena.target",
            ),
        ),
        migrations.AlterField(
            model_name="progress",
            name="target",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="progress",
                to="arena.target",
            ),
        ),
        migrations.AlterField(
            model_name="round",
            name="target",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="rounds",
                to="arena.target",
            ),
        ),
        migrations.RemoveField(
            model_name="card",
            name="item",
        ),
        migrations.RemoveField(
            model_name="progress",
            name="item",
        ),
        migrations.RemoveField(
            model_name="round",
            name="item",
        ),
        migrations.AddConstraint(
            model_name="card",
            constraint=models.UniqueConstraint(
                condition=models.Q(("active", True)),
                fields=("target",),
                name="one_active_card_per_target",
            ),
        ),
        migrations.AddConstraint(
            model_name="item",
            constraint=models.UniqueConstraint(
                fields=("collection", "kind", "text"),
                name="unique_collection_kind_text",
            ),
        ),
        migrations.AddConstraint(
            model_name="item",
            constraint=models.UniqueConstraint(
                condition=models.Q(("source_id", ""), _negated=True),
                fields=("collection", "kind", "source_id"),
                name="unique_collection_kind_source_id",
            ),
        ),
        migrations.AddConstraint(
            model_name="progress",
            constraint=models.UniqueConstraint(
                fields=("user", "target"), name="one_target_memory"
            ),
        ),
        migrations.AddConstraint(
            model_name="round",
            constraint=models.UniqueConstraint(
                fields=("duel", "target"), name="target_in_duel"
            ),
        ),
    ]
