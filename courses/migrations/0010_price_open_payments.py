from django.db import migrations
from django.db.models import F, Q


def use_course_price(apps, schema_editor):
    """
    Unsettled payments used to carry an amount sent by the browser. They can
    still be paid, so hold them to the course's own price from now on.
    """
    Payment = apps.get_model('courses', 'Payment')
    wrong = (
        Payment.objects
        .exclude(status__in=['completed', 'refunded'])
        .filter(Q(amount__lt=F('course__price')) | ~Q(currency='NGN'))
        .values_list('pk', 'course__price')
    )
    for pk, price in list(wrong):
        Payment.objects.filter(pk=pk).update(amount=price, currency='NGN')


class Migration(migrations.Migration):

    dependencies = [
        ('courses', '0009_recount_course_students'),
    ]

    operations = [
        migrations.RunPython(use_course_price, migrations.RunPython.noop),
    ]
