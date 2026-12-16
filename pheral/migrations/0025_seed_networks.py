from django.db import migrations

NETWORKS = [
    ("MTN", "mtn", "MTN Airtime", "MTN Data"),
    ("Glo", "glo", "GLO Airtime", "GLO Data"),
    ("Airtel", "airtel", "Airtel Airtime", "Airtel Data"),
    ("9mobile", "9mobile", "9mobile Airtime", "9mobile Data"),
]


def seed(apps, schema_editor):
    """Create the four Nigerian networks if they're missing. The Flutterwave codes are filled in from the admin."""
    NetworkProvider = apps.get_model("pheral", "NetworkProvider")
    for name, code, airtime, data in NETWORKS:
        if NetworkProvider.objects.filter(code=code).exists() or NetworkProvider.objects.filter(name=name).exists():
            continue
        NetworkProvider.objects.create(
            name=name, code=code, flutterwave_airtime_biller=airtime, flutterwave_data_biller=data, is_active=True,
        )


class Migration(migrations.Migration):
    dependencies = [("pheral", "0024_user_hide_presence")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
