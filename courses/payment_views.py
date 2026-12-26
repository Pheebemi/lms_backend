import logging
import time
from decimal import Decimal

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Course, Enrollment, Payment
from .payment_serializers import (
    CreatePaymentSerializer, FlutterwavePaymentSerializer, PaymentSerializer
)

logger = logging.getLogger(__name__)

FLUTTERWAVE_API = 'https://api.flutterwave.com/v3'
CURRENCY = 'NGN'  # course prices are in naira

PAID, WAITING, FAILED, SHORT, OTHER = 'paid', 'waiting', 'failed', 'short', 'other'


class GatewayUnavailable(Exception):
    """Flutterwave could not be reached or gave no usable answer."""


def _flutterwave(method, path, **kwargs):
    """Call Flutterwave and return (HTTP status, body), retrying dropped connections."""
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            response = requests.request(
                method,
                f'{FLUTTERWAVE_API}/{path}',
                headers={'Authorization': f'Bearer {settings.FLUTTERWAVE_SECRET_KEY}'},
                timeout=20,
                **kwargs,
            )
            break
        except requests.exceptions.RequestException as exc:
            logger.warning('Flutterwave %s failed (attempt %s of %s): %s', path, attempt, attempts, exc)
            if attempt == attempts:
                raise GatewayUnavailable from exc
            time.sleep(attempt)

    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code >= 500 or not isinstance(body, dict):
        logger.error('Flutterwave %s answered HTTP %s', path, response.status_code)
        raise GatewayUnavailable
    return response.status_code, body


def _judge(payment, charge):
    """What a Flutterwave charge means for this payment."""
    # A receipt for something else, including one already used for another course.
    if not isinstance(charge, dict) or charge.get('tx_ref') != payment.flutterwave_reference:
        return OTHER
    if charge.get('status') == 'failed':
        return FAILED
    if charge.get('status') != 'successful':
        return WAITING
    if charge.get('currency') != payment.currency or Decimal(str(charge.get('amount') or 0)) < payment.amount:
        return SHORT
    return PAID


def _complete(payment, charge):
    """Record the payment and enrol the student, both or neither. Returns whether they were newly enrolled."""
    with transaction.atomic():
        payment.status = 'completed'
        payment.flutterwave_transaction_id = str(charge.get('id') or '')
        payment.payment_method = charge.get('payment_type') or payment.payment_method
        payment.paid_at = timezone.now()
        payment.metadata = charge
        payment.save()
        _, created = Enrollment.objects.get_or_create(student=payment.student, course=payment.course)
    return created


def _gateway_error():
    return Response({
        'error': 'We could not reach the payment provider. Please try again in a moment.'
    }, status=status.HTTP_502_BAD_GATEWAY)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def initiate_payment(request):
    """
    Start a Flutterwave checkout for a course, at the course's own price
    """
    serializer = CreatePaymentSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    course = Course.objects.get(id=serializer.validated_data['course_id'])
    student = request.user

    if Enrollment.objects.filter(student=student, course=course).exists():
        return Response({
            'error': 'You are already enrolled in this course'
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Someone who paid but never made it back to the site must not be charged twice.
        earlier = Payment.objects.filter(
            student=student, course=course, status='pending', flutterwave_reference__isnull=False,
        ).order_by('-created_at')[:3]
        for payment in earlier:
            _, body = _flutterwave(
                'GET', 'transactions/verify_by_reference', params={'tx_ref': payment.flutterwave_reference}
            )
            if _judge(payment, body.get('data')) == PAID:
                _complete(payment, body['data'])
                return Response({
                    'message': 'You have already paid for this course',
                    'already_paid': True,
                    'payment_id': str(payment.id),
                    'payment_url': f'{settings.FRONTEND_URL}/student/courses/{course.id}',
                }, status=status.HTTP_200_OK)

        payment = Payment(student=student, course=course, amount=course.price, currency=CURRENCY)
        payment.flutterwave_reference = str(payment.id)
        payment.save()

        try:
            code, body = _flutterwave('POST', 'payments', json={
                'tx_ref': payment.flutterwave_reference,
                'amount': float(payment.amount),
                'currency': payment.currency,
                'redirect_url': f'{settings.FRONTEND_URL}/payment/callback',
                'customer': {
                    'email': student.email,
                    'name': student.full_name,
                    'phone_number': student.phone_number or '',
                },
                'customizations': {
                    'title': f'Payment for {course.title}',
                    'description': f'Course: {course.title}',
                    'logo': f'{settings.FRONTEND_URL}/logo.png',
                },
                'meta': {
                    'course_id': str(course.id),
                    'student_id': str(student.id),
                    'payment_id': str(payment.id),
                },
            })
            link = (body.get('data') or {}).get('link') if code == 200 else None
            if not link:
                logger.error('Flutterwave refused checkout %s: HTTP %s %s', payment.id, code, body.get('message'))
                raise GatewayUnavailable
        except GatewayUnavailable:
            payment.status = 'failed'
            payment.save(update_fields=['status', 'updated_at'])
            raise
    except GatewayUnavailable:
        return _gateway_error()

    return Response({
        'message': 'Payment initiated successfully',
        'payment_id': str(payment.id),
        'flutterwave_reference': payment.flutterwave_reference,
        'payment_url': link,
        'amount': float(payment.amount),
        'currency': payment.currency,
        'course_title': course.title,
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def verify_payment(request):
    """
    Confirm a payment with Flutterwave and enrol the student
    """
    serializer = FlutterwavePaymentSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    payment = Payment.objects.select_related('course', 'student').filter(
        flutterwave_reference=serializer.validated_data['tx_ref'], student=request.user,
    ).first()
    if payment is None:
        return Response({'error': 'Payment not found'}, status=status.HTTP_404_NOT_FOUND)

    created = False
    if payment.status in ('completed', 'refunded'):
        # Settled already. Reopening the page must not hand back access that was taken away.
        if payment.status == 'refunded' or not Enrollment.objects.filter(
            student=payment.student, course=payment.course
        ).exists():
            return Response({
                'error': 'This payment has already been used. Please contact us if you need help.'
            }, status=status.HTTP_409_CONFLICT)
    else:
        try:
            _, body = _flutterwave('GET', f"transactions/{serializer.validated_data['transaction_id']}/verify")
        except GatewayUnavailable:
            return _gateway_error()

        charge = body.get('data')
        verdict = _judge(payment, charge)
        if verdict == PAID:
            created = _complete(payment, charge)
        elif verdict == WAITING:
            return Response({
                'error': 'Your payment has not been confirmed yet. Please check again in a few minutes.',
                'pending': True,
            }, status=status.HTTP_409_CONFLICT)
        elif verdict == OTHER:
            logger.warning('Payment %s: charge does not belong to it (%s)', payment.id, body.get('message'))
            return Response({
                'error': 'We could not match this payment. Please contact us if you were charged.'
            }, status=status.HTTP_400_BAD_REQUEST)
        else:
            payment.status = 'failed'
            payment.metadata = charge  # kept so staff can see what was really paid
            payment.save(update_fields=['status', 'metadata', 'updated_at'])
            if verdict == SHORT:
                logger.warning('Payment %s: expected %s %s, got %s %s', payment.id,
                               payment.amount, payment.currency, charge.get('amount'), charge.get('currency'))
                message = 'The amount paid does not cover the price of this course. Please contact us.'
            else:
                message = 'The payment did not go through. You can try again from the course page.'
            return Response({'error': message}, status=status.HTTP_400_BAD_REQUEST)

    return Response({
        'message': 'Payment verified successfully',
        'enrollment_created': created,
        'course_id': str(payment.course_id),
        'course_title': payment.course.title,
        'amount_paid': float(payment.amount),
        'currency': payment.currency,
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def payment_history(request):
    """
    Get user's payment history
    """
    payments = Payment.objects.filter(student=request.user).order_by('-created_at')
    serializer = PaymentSerializer(payments, many=True)
    
    return Response({
        'payments': serializer.data,
        'total': payments.count()
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def payment_status(request, payment_id):
    """
    Get payment status by ID
    """
    try:
        payment = Payment.objects.get(id=payment_id, student=request.user)
        serializer = PaymentSerializer(payment)
        
        return Response({
            'payment': serializer.data
        }, status=status.HTTP_200_OK)
        
    except Payment.DoesNotExist:
        return Response({
            'error': 'Payment not found'
        }, status=status.HTTP_404_NOT_FOUND)
