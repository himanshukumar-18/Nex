# Generated manually for Step 17.4 structured test reporting

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("sandbox", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="sandboxexecution",
            name="test_report",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Structured test counts and bounded failure details parsed alongside stdout/stderr (Step 17.4).",
            ),
        ),
    ]
