from django.db import migrations
from django.db.models import Count


def recount_students(apps, schema_editor):
    """The stored totals only ever counted students who enrolled by paying."""
    Course = apps.get_model('courses', 'Course')
    Enrollment = apps.get_model('courses', 'Enrollment')

    totals = dict(
        Enrollment.objects.order_by().values_list('course_id').annotate(total=Count('id'))
    )
    for pk, stored in Course.objects.values_list('pk', 'total_students'):
        actual = totals.get(pk, 0)
        if stored != actual:
            Course.objects.filter(pk=pk).update(total_students=actual)


class Migration(migrations.Migration):

    dependencies = [
        ('courses', '0008_certificate_image_file'),
    ]

    operations = [
        migrations.RunPython(recount_students, migrations.RunPython.noop),
    ]
