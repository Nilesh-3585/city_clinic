from django.db import migrations


def drop_old_schedule_index(apps, schema_editor):
    col = schema_editor.connection.get_collection("clinics_doctorschedule")
    for idx in col.list_indexes():
        if idx.get("unique") and dict(idx.get("key", {})) == {"doctor_id": 1, "day_of_week": 1}:
            col.drop_index(idx["name"])


class Migration(migrations.Migration):

    dependencies = [
        ("clinics", "0002_payment_refund_mode_payment_refund_reference_and_more"),  # <-- keep whatever makemigrations put here
    ]

    operations = [
        migrations.AlterUniqueTogether(
            name="doctorschedule",
            unique_together=set(),
        ),
        migrations.RunPython(drop_old_schedule_index, migrations.RunPython.noop),
    ]