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
import requests
from rest_framework.test import APIClient, APITestCase

from authentication.models import User
from .models import Certificate, Course, Enrollment, Lesson, Payment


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
        reply.json.return_value = {'status': 'success', 'data': {
            'id': 123, 'status': 'successful', 'amount': 15000, 'currency': 'NGN', 'tx_ref': 'REF-1',
        }}
        self.client.force_authenticate(self.ada)
        with mock.patch('courses.payment_views.requests.request', return_value=reply):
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


class FakeFlutterwave:
    """Stands in for requests.request, holding the charges Flutterwave would know about."""

    def __init__(self):
        self.charges = {}
        self.checkouts = []
        self.down = False

    def charge(self, tx_ref, amount=15000, currency='NGN', status='successful'):
        charge_id = 1000 + len(self.charges)
        self.charges[charge_id] = {
            'id': charge_id, 'tx_ref': tx_ref, 'amount': amount, 'currency': currency,
            'status': status, 'payment_type': 'card',
        }
        return str(charge_id)

    def __call__(self, method, url, headers=None, timeout=None, params=None, json=None, **kwargs):
        assert not kwargs, f'unexpected request options: {kwargs}'  # e.g. verify=False
        assert timeout
        if self.down:
            raise requests.exceptions.ConnectionError('down')
        path = url.split('/v3/')[1]
        if path == 'payments':
            self.checkouts.append(json)
            return self.reply(200, {'status': 'success', 'data': {'link': f"https://checkout.test/{json['tx_ref']}"}})
        if path == 'transactions/verify_by_reference':
            found = [c for c in self.charges.values() if c['tx_ref'] == params['tx_ref']]
        else:
            found = [c for c in self.charges.values() if path == f"transactions/{c['id']}/verify"]
        if not found:
            return self.reply(400, {'status': 'error', 'message': 'No transaction was found for this id', 'data': None})
        return self.reply(200, {'status': 'success', 'data': found[-1]})

    @staticmethod
    def reply(code, body):
        response = mock.Mock(status_code=code)
        response.json.return_value = body
        return response


class PaymentTests(APITestCase):
    """A paid course opens only for someone who paid its full price for it."""

    @classmethod
    def setUpTestData(cls):
        def person(name, role):
            return User.objects.create(
                username=name, email=f'{name}@example.com', first_name=name, last_name='X',
                role=role, is_verified=True,
            )
        cls.tutor, cls.other_tutor = person('tutor', 'tutor'), person('other', 'tutor')
        cls.ada, cls.musa = person('ada', 'student'), person('musa', 'student')
        cls.admin = person('boss', 'admin')

        def course(title, price, **extra):
            return Course.objects.create(**{
                'title': title, 'description': title, 'instructor': cls.tutor, 'price': price,
                'status': 'published', **extra,
            })
        cls.free, cls.paid = course('Free', 0), course('Paid', 15000)
        cls.dear, cls.draft = course('Dear', 90000), course('Draft', 5000, status='draft')
        for c in (cls.free, cls.paid):
            Lesson.objects.create(
                course=c, title='One', order=1, lesson_type='video', is_published=True,
                video_url='https://www.youtube.com/watch?v=abcdefghijk',
            )

    def setUp(self):
        self.gateway = FakeFlutterwave()
        for target in (
            mock.patch('courses.payment_views.requests.request', self.gateway),
            mock.patch('courses.payment_views.time.sleep'),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.client.force_authenticate(self.ada)

    def enrolled(self, student, course):
        return Enrollment.objects.filter(student=student, course=course).exists()

    def buy(self, course, **extra):
        return self.client.post('/api/courses/payments/initiate/', {'course_id': str(course.id), **extra}, format='json')

    def verify(self, tx_ref, transaction_id):
        # The extra fields are what the website sends; none of them may be believed.
        return self.client.post('/api/courses/payments/verify/', {
            'tx_ref': tx_ref, 'transaction_id': transaction_id, 'status': 'successful', 'amount': 0, 'currency': 'NGN',
        }, format='json')

    # --- honest students ---

    def test_paying_the_price_opens_the_course(self):
        started = self.buy(self.paid, amount=15000, currency='NGN')
        self.assertEqual(started.status_code, 200, started.content)
        ref = started.json()['flutterwave_reference']
        self.assertEqual(started.json()['payment_url'], f'https://checkout.test/{ref}')
        done = self.verify(ref, self.gateway.charge(ref))
        self.assertEqual(done.status_code, 200, done.content)
        self.assertTrue(self.enrolled(self.ada, self.paid))
        payment = Payment.objects.get()
        self.assertEqual((payment.status, payment.payment_method), ('completed', 'card'))

    def test_reloading_the_return_page_is_harmless(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        charge = self.gateway.charge(ref)
        self.verify(ref, charge)
        self.gateway.down = True
        again = self.verify(ref, charge)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Payment.objects.get().status, 'completed')
        self.assertEqual(Enrollment.objects.count(), 1)

    def test_an_abandoned_checkout_can_be_started_again(self):
        first = self.buy(self.paid).json()
        second = self.buy(self.paid)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()['payment_url'].startswith('https://checkout.test/'))
        self.assertNotEqual(second.json()['flutterwave_reference'], first['flutterwave_reference'])

    def test_someone_who_paid_but_never_came_back_is_not_charged_twice(self):
        self.gateway.charge(self.buy(self.paid).json()['flutterwave_reference'])
        again = self.buy(self.paid).json()
        self.assertTrue(again['already_paid'])
        self.assertTrue(again['payment_url'].endswith(f'/student/courses/{self.paid.id}'))
        self.assertEqual(len(self.gateway.checkouts), 1)
        self.assertTrue(self.enrolled(self.ada, self.paid))

    def test_a_slow_bank_transfer_is_not_written_off(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        charge = self.gateway.charge(ref, status='pending')
        waiting = self.verify(ref, charge)
        self.assertEqual((waiting.status_code, waiting.json()['pending']), (409, True))
        self.assertEqual(Payment.objects.get().status, 'pending')
        self.gateway.charges[int(charge)]['status'] = 'successful'
        self.assertEqual(self.verify(ref, charge).status_code, 200)
        self.assertTrue(self.enrolled(self.ada, self.paid))

    def test_a_declined_card_can_be_followed_by_a_good_one(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        self.assertEqual(self.verify(ref, self.gateway.charge(ref, status='failed')).status_code, 400)
        self.assertFalse(self.enrolled(self.ada, self.paid))
        self.assertEqual(self.verify(ref, self.gateway.charge(ref)).status_code, 200)

    def test_flutterwave_being_down_loses_nothing(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        charge = self.gateway.charge(ref)
        self.gateway.down = True
        self.assertEqual(self.verify(ref, charge).status_code, 502)
        self.assertEqual(Payment.objects.get().status, 'pending')
        self.assertEqual(self.buy(self.paid).status_code, 502)
        self.gateway.down = False
        self.assertEqual(self.verify(ref, charge).status_code, 200)

    # --- everyone else ---

    def test_a_paid_course_cannot_be_enrolled_in_for_free(self):
        response = self.client.post('/api/courses/enroll/', {'course_id': str(self.paid.id)}, format='json')
        self.assertEqual(response.status_code, 402)
        self.assertFalse(self.enrolled(self.ada, self.paid))
        response = self.client.post('/api/courses/enroll/', {'course_id': str(self.free.id)}, format='json')
        self.assertEqual(response.status_code, 201)

    def test_the_browser_does_not_set_the_price(self):
        self.buy(self.paid, amount=1, currency='UGX')
        sent = self.gateway.checkouts[0]
        self.assertEqual((sent['amount'], sent['currency']), (15000, 'NGN'))

    def test_paying_too_little_or_in_another_currency_opens_nothing(self):
        for charge in ({'amount': 1}, {'amount': 14999.99}, {'currency': 'UGX'}, {'amount': None}):
            ref = self.buy(self.paid).json()['flutterwave_reference']
            self.assertEqual(self.verify(ref, self.gateway.charge(ref, **charge)).status_code, 400, charge)
        self.assertFalse(self.enrolled(self.ada, self.paid))

    def test_one_receipt_does_not_open_a_second_course(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        receipt = self.gateway.charge(ref, amount=100000)
        self.verify(ref, receipt)
        other = self.buy(self.dear).json()['flutterwave_reference']
        self.assertEqual(self.verify(other, receipt).status_code, 400)
        self.assertFalse(self.enrolled(self.ada, self.dear))

    def test_someone_elses_payment_cannot_be_claimed(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        receipt = self.gateway.charge(ref)
        self.client.force_authenticate(self.musa)
        self.assertEqual(self.verify(ref, receipt).status_code, 404)
        self.assertFalse(self.enrolled(self.musa, self.paid))

    def test_a_removed_student_cannot_reuse_an_old_payment(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        receipt = self.gateway.charge(ref)
        self.verify(ref, receipt)
        Enrollment.objects.all().delete()
        self.assertEqual(self.verify(ref, receipt).status_code, 409)
        Payment.objects.update(status='refunded')
        self.assertEqual(self.verify(ref, receipt).status_code, 409)
        self.assertFalse(self.enrolled(self.ada, self.paid))

    def test_odd_requests_are_refused(self):
        ref = self.buy(self.paid).json()['flutterwave_reference']
        self.assertEqual(self.verify(ref, '1000/../../x').status_code, 400)
        self.assertEqual(self.verify(ref, '999999').status_code, 400)
        self.assertEqual(self.buy(self.draft).status_code, 400)
        self.assertEqual(self.buy(self.free).status_code, 400)

    def test_the_practice_checkout_is_gone(self):
        for step in ('initiate', 'verify'):
            self.assertEqual(self.client.post(f'/api/courses/mock-payments/{step}/', {}, format='json').status_code, 404)

    def test_paid_videos_are_not_in_the_public_overview(self):
        self.client.force_authenticate(None)
        def video(course):
            return self.client.get(f'/api/courses/courses/{course.id}/').json()['lessons'][0]['video_id']
        self.assertIsNone(video(self.paid))
        self.assertEqual(video(self.free), 'abcdefghijk')

    def test_who_can_open_a_paid_lesson(self):
        lesson = self.paid.lessons.get()
        urls = (f'/api/courses/lessons/{lesson.id}/', f'/api/courses/courses/{self.paid.id}/lessons/')
        def codes(user):
            self.client.force_authenticate(user)
            return [self.client.get(u).status_code for u in urls]
        self.assertEqual(codes(self.ada), [403, 403])
        self.assertEqual(codes(self.other_tutor), [403, 403])
        self.assertEqual(codes(self.tutor), [200, 200])
        self.assertEqual(codes(self.admin), [200, 200])
        Enrollment.objects.create(student=self.ada, course=self.paid)
        self.assertEqual(codes(self.ada), [200, 200])

    def test_migration_holds_open_payments_to_the_course_price(self):
        def payment(ref, **extra):
            return Payment.objects.create(**{
                'student': self.ada, 'course': self.paid, 'amount': 1, 'status': 'pending',
                'flutterwave_reference': ref, **extra,
            })
        cheap, foreign = payment('A'), payment('B', amount=20000, currency='UGX')
        settled, fine = payment('C', status='completed'), payment('D', amount=20000)
        import_module('courses.migrations.0010_price_open_payments').use_course_price(apps, None)
        for p in (cheap, foreign, settled, fine):
            p.refresh_from_db()
        self.assertEqual([(int(p.amount), p.currency) for p in (cheap, foreign, settled, fine)],
                         [(15000, 'NGN'), (15000, 'NGN'), (1, 'NGN'), (20000, 'NGN')])
        self.assertEqual(self.verify('A', self.gateway.charge('A', amount=1)).status_code, 400)
