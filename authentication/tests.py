from unittest import mock

from django.core.cache import cache
from rest_framework.test import APITestCase

from .models import User


class AccountRoleTests(APITestCase):
    """People choose student or tutor when signing up. Nothing else, and not later."""

    def setUp(self):
        cache.clear()  # sign-up is rate limited per address
        sender = mock.patch('authentication.views.send_otp_email')
        sender.start()
        self.addCleanup(sender.stop)

    def sign_up(self, **extra):
        return self.client.post('/api/auth/register/', {
            'username': 'new', 'email': 'new@example.com', 'first_name': 'New', 'last_name': 'Person',
            'password': 'Zq7!mmPwLong', 'password_confirm': 'Zq7!mmPwLong', **extra,
        }, format='json')

    def test_students_and_tutors_can_sign_up(self):
        for role in ('student', 'tutor'):
            response = self.sign_up(role=role, username=role, email=f'{role}@example.com')
            self.assertEqual(response.status_code, 201, response.content)
            self.assertEqual(User.objects.get(username=role).role, role)

    def test_signing_up_without_a_role_makes_a_student(self):
        self.assertEqual(self.sign_up().status_code, 201)
        self.assertEqual(User.objects.get().role, 'student')

    def test_staff_roles_cannot_be_chosen(self):
        for role in ('management', 'admin'):
            self.assertEqual(self.sign_up(role=role).status_code, 400)
        self.assertFalse(User.objects.exists())

    def test_the_profile_page_cannot_change_role_or_verification(self):
        user = User.objects.create(username='stu', email='stu@example.com', role='student')
        self.client.force_authenticate(user)
        response = self.client.patch('/api/auth/profile/', {
            'first_name': 'Renamed', 'role': 'management', 'is_verified': True,
        }, format='json')
        user.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual((user.first_name, user.role, user.is_verified), ('Renamed', 'student', False))
        self.assertEqual(self.client.get('/api/management/records/').status_code, 403)
