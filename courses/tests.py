import os
import tempfile
from importlib import import_module
from io import StringIO
from unittest import mock
from urllib.parse import urlparse

from django.apps import apps
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from authentication.models import User
from .models import Certificate, Course, Enrollment, Payment


def stored_files(root):
    return [os.path.join(d, f) for d, _, files in os.walk(root) for f in files]


class CertificateOnDemandTests(APITestCase):
    """Student course-completion certificates are drawn on demand, never stored."""

    @classmethod
    def setUpTestData(cls):
        tutor = User.objects.create(
            username='tutor', email='tutor@example.com', role='tutor', is_verified=True,
        )
        cls.student = User.objects.create(
            username='stu', email='stu@example.com', first_name='Jane', last_name='Doe',
            role='student', is_verified=True,
        )
        cls.course = Course.objects.create(
            title='Web Development', description='Learn the web', instructor=tutor,
        )
        cls.enrollment = Enrollment.objects.create(
            student=cls.student, course=cls.course, is_completed=True, completed_at=timezone.now(),
        )

    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        override = override_settings(MEDIA_ROOT=self.media.name)
        override.enable()
        self.addCleanup(override.disable)
        self.client.force_authenticate(self.student)

    def generate(self):
        return self.client.post(f'/api/courses/student/certificates/generate/{self.enrollment.id}/')

    def test_generating_saves_a_record_but_no_file(self):
        response = self.generate()
        self.assertEqual(response.status_code, 201)

        certificate = Certificate.objects.get()
        self.assertFalse(certificate.image_file)
        self.assertEqual(stored_files(self.media.name), [])
        self.assertIn('/certificates/render/', response.json()['certificate']['image_file_url'])

    def test_the_link_draws_a_png_on_demand_without_logging_in(self):
        url = self.generate().json()['certificate']['image_file_url']

        response = APIClient().get(urlparse(url).path)  # anonymous, like an <img src>

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertTrue(response.content.startswith(b'\x89PNG'))
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(stored_files(self.media.name), [])

    def test_tampered_link_is_not_found(self):
        url = self.generate().json()['certificate']['image_file_url']
        path = urlparse(url).path
        self.assertEqual(APIClient().get(path.replace('/render/', '/render/x')).status_code, 404)
        self.assertEqual(APIClient().get(path[:-2] + 'zz/').status_code, 404)

    def test_expired_link_is_not_found(self):
        url = self.generate().json()['certificate']['image_file_url']
        with mock.patch('courses.certificate_views.CERTIFICATE_IMAGE_MAX_AGE', -1):
            self.assertEqual(APIClient().get(urlparse(url).path).status_code, 404)

    def test_list_and_detail_return_full_working_links(self):
        self.generate()
        certificate = Certificate.objects.get()

        listed = self.client.get('/api/courses/student/certificates/').json()
        detail = self.client.get(f'/api/courses/student/certificates/{certificate.id}/').json()

        for url in (listed[0]['image_file_url'], detail['image_file_url']):
            self.assertTrue(url.startswith('http'), url)
            self.assertEqual(APIClient().get(urlparse(url).path).status_code, 200)

    def test_purge_command_deletes_old_files_and_keeps_certificates_working(self):
        self.generate()
        certificate = Certificate.objects.get()
        certificate.image_file.save('old.png', ContentFile(b'not really a png'), save=True)
        self.assertEqual(len(stored_files(self.media.name)), 1)

        call_command('purge_certificate_images', '--dry-run', stdout=StringIO())
        certificate.refresh_from_db()
        self.assertTrue(certificate.image_file)
        self.assertEqual(len(stored_files(self.media.name)), 1)

        out = StringIO()
        call_command('purge_certificate_images', stdout=out)
        certificate.refresh_from_db()
        self.assertIn('Deleted 1 certificate image file', out.getvalue())
        self.assertFalse(certificate.image_file)
        self.assertEqual(stored_files(self.media.name), [])

        url = self.client.get('/api/courses/student/certificates/').json()[0]['image_file_url']
        self.assertEqual(APIClient().get(urlparse(url).path).status_code, 200)


class StudentCountTests(APITestCase):
    """Every enrolment counts towards a course's students; only real payments count as earnings."""

    @classmethod
    def setUpTestData(cls):
        def person(name, role):
            return User.objects.create(
                username=name, email=f'{name}@example.com', first_name=name, last_name='X',
                role=role, is_verified=True,
            )
        cls.tutor = person('tutor', 'tutor')
        cls.other_tutor = person('other', 'tutor')
        cls.ada, cls.musa = person('ada', 'student'), person('musa', 'student')

        def course(title, price=0, instructor=cls.tutor):
            return Course.objects.create(
                title=title, description=title, instructor=instructor, price=price, status='published',
            )
        cls.free = course('Free course')
        cls.paid = course('Paid course', price=15000)
        cls.elsewhere = course('Someone else', instructor=cls.other_tutor)

    def enroll(self, student, course):
        self.client.force_authenticate(student)
        return self.client.post('/api/courses/enroll/', {'course_id': str(course.id)}, format='json')

    def stats(self):
        self.client.force_authenticate(self.tutor)
        return self.client.get('/api/courses/tutor/dashboard/').json()

    def count(self, course):
        return Course.objects.get(pk=course.pk).total_students

    def test_free_enrolments_are_counted(self):
        self.assertEqual(self.enroll(self.ada, self.free).status_code, 201)
        self.enroll(self.musa, self.free)
        self.enroll(self.musa, self.free)  # already enrolled: must not count twice
        self.assertEqual(self.count(self.free), 2)
        self.assertEqual(self.stats()['total_students'], 2)

        self.client.force_authenticate(None)
        listed = self.client.get(f'/api/courses/courses/{self.free.id}/').json()
        self.assertEqual(listed['total_students'], 2)

    def test_a_student_on_two_courses_is_one_student(self):
        self.enroll(self.ada, self.free)
        Enrollment.objects.create(student=self.ada, course=self.paid)
        self.enroll(self.musa, self.elsewhere)
        self.assertEqual(self.stats()['total_students'], 1)

    def test_count_drops_when_enrolments_or_accounts_are_removed(self):
        self.enroll(self.ada, self.free)
        self.enroll(self.musa, self.free)
        Enrollment.objects.filter(student=self.ada).delete()  # how the admin deletes in bulk
        self.assertEqual(self.count(self.free), 1)
        self.musa.delete()
        self.assertEqual(self.count(self.free), 0)

    def test_enrolling_does_not_touch_the_courses_updated_time(self):
        before = Course.objects.get(pk=self.free.pk).updated_at
        self.enroll(self.ada, self.free)
        self.assertEqual(Course.objects.get(pk=self.free.pk).updated_at, before)

    def test_paying_for_a_course_counts_the_student_once(self):
        payment = Payment.objects.create(
            student=self.ada, course=self.paid, amount=15000, status='pending', flutterwave_reference='REF-1',
        )
        reply = mock.Mock(status_code=200)
        reply.json.return_value = {'status': 'success', 'data': {'status': 'successful', 'amount': 15000}}
        self.client.force_authenticate(self.ada)
        with mock.patch('courses.payment_views.requests.get', return_value=reply):
            response = self.client.post('/api/courses/payments/verify/', {
                'tx_ref': 'REF-1', 'transaction_id': '123', 'status': 'successful', 'amount': 0, 'currency': 'NGN',
            }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'completed')
        self.assertEqual(self.count(self.paid), 1)
        self.assertEqual(float(self.stats()['total_earnings']), 15000)

    def test_earnings_are_only_what_was_really_paid(self):
        Enrollment.objects.create(student=self.ada, course=self.paid)  # on a paid course, but never paid
        self.assertEqual(float(self.stats()['total_earnings']), 0)
        Payment.objects.create(student=self.ada, course=self.paid, amount=12000, status='completed', flutterwave_reference='A')
        Payment.objects.create(student=self.musa, course=self.paid, amount=15000, status='pending', flutterwave_reference='B')
        Payment.objects.create(student=self.musa, course=self.paid, amount=15000, status='refunded', flutterwave_reference='C')
        Payment.objects.create(student=self.musa, course=self.paid, amount=99999, status='completed', payment_method='mock_card', flutterwave_reference='MOCK-D')
        self.assertEqual(float(self.stats()['total_earnings']), 12000)

    def test_migration_repairs_existing_totals(self):
        Enrollment.objects.create(student=self.ada, course=self.free)
        Enrollment.objects.create(student=self.musa, course=self.free)
        Course.objects.filter(pk=self.free.pk).update(total_students=0)
        Course.objects.filter(pk=self.paid.pk).update(total_students=7)
        import_module('courses.migrations.0009_recount_course_students').recount_students(apps, None)
        self.assertEqual(self.count(self.free), 2)
        self.assertEqual(self.count(self.paid), 0)
