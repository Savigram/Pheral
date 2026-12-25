from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pheral", "0030_ads_pay_first")]
    operations = [
        migrations.AddField(model_name="ad", name="pay_method", field=models.CharField(blank=True, max_length=10)),
        migrations.AddField(model_name="ad", name="pocket_ref", field=models.CharField(blank=True, max_length=30)),
        migrations.AlterField(
            model_name="pheraltransaction", name="transaction_type",
            field=models.CharField(
                choices=[("transfer", "Transfer"), ("top_up", "Top Up"), ("withdrawal", "Withdrawal"), ("fx", "Currency Conversion"),
                         ("group_transfer", "Group Transfer"), ("hire_payment", "Hire Payment"), ("refund", "Refund"),
                         ("airtime", "Airtime"), ("data", "Data"), ("card_funding", "Card Funding"), ("star", "Pheral Star"), ("ad", "Ad")],
                max_length=30),
        ),
    ]
