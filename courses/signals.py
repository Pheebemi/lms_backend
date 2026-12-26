from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import Course, Enrollment


def _recount_students(course_id):
    """
    Set the course's student total from its enrolments.

    Recounted rather than nudged up or down so it cannot drift, and written with
    update() so enrolling someone does not look like an edit to the course.
    """
    total = Enrollment.objects.filter(course_id=course_id).count()
    Course.objects.filter(pk=course_id).update(total_students=total)


# Signals rather than save()/delete() overrides: removing enrolments in bulk from
# the admin, or deleting a student's account, never calls Enrollment.delete().
@receiver(post_save, sender=Enrollment)
def enrollment_saved(instance, created, raw=False, **kwargs):
    if created and not raw:
        _recount_students(instance.course_id)


@receiver(post_delete, sender=Enrollment)
def enrollment_deleted(instance, **kwargs):
    _recount_students(instance.course_id)
