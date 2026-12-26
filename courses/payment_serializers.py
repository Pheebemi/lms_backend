from rest_framework import serializers
from django.contrib.auth import get_user_model
from .models import Payment, Course

User = get_user_model()


class PaymentSerializer(serializers.ModelSerializer):
    """Serializer for payment records"""
    course_title = serializers.CharField(source='course.title', read_only=True)
    student_name = serializers.CharField(source='student.full_name', read_only=True)
    amount_display = serializers.SerializerMethodField()
    
    class Meta:
        model = Payment
        fields = [
            'id', 'student', 'course', 'course_title', 'student_name',
            'amount', 'amount_display', 'currency', 'status', 'payment_method',
            'flutterwave_reference', 'flutterwave_transaction_id',
            'created_at', 'updated_at', 'paid_at', 'metadata'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_amount_display(self, obj):
        return f"₦{obj.amount:,.2f}"


class CreatePaymentSerializer(serializers.Serializer):
    """
    Which course to buy. The price comes from the course itself, so any amount
    or currency the browser sends is ignored.
    """
    course_id = serializers.UUIDField()

    def validate_course_id(self, value):
        course = Course.objects.filter(id=value, status='published').first()
        if course is None:
            raise serializers.ValidationError("Course not found.")
        if course.price <= 0:
            raise serializers.ValidationError("This course is free and does not require payment.")
        return value


class FlutterwavePaymentSerializer(serializers.Serializer):
    """
    What Flutterwave adds to the return address. Only used to look the payment
    up: whether it was paid, and how much, is asked of Flutterwave directly.
    """
    tx_ref = serializers.CharField()
    transaction_id = serializers.RegexField(r'^[0-9]+$')
