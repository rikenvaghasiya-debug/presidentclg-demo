from django.shortcuts import render, redirect
from django.http import FileResponse
from django.views import View
from django.contrib.auth import authenticate, login, logout
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from .models import (
    PG,
    Room,
    Bed,
    Tenant,
    Payment,
    Complaint,
    Notice,
    Attendance,
    UserSession,
    PasswordResetOTP,
)
from .forms import RegisterForm
from .pdf_utils import build_list_pdf, build_multi_section_pdf
from .sms_utils import normalize_phone, send_reset_sms
from django.db import models
from django.utils import timezone
from django.contrib.sessions.models import Session
from django.contrib.auth.views import (
    PasswordResetView,
    PasswordResetDoneView,
    PasswordResetConfirmView,
    PasswordResetCompleteView,
)
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.models import User
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.utils.encoding import force_bytes
import io
import os
import re
import secrets
import sqlite3
import tempfile
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta
from django.template.loader import get_template
from django.contrib.auth.views import PasswordResetView

from pathlib import Path
from django.conf import settings

print("BASE_DIR:", settings.BASE_DIR)

custom_file = (
    Path(settings.BASE_DIR)
    / "templates"
    / "registration"
    / "password_reset_form.html"
)

print("CUSTOM FILE EXISTS:", custom_file.exists())
print("CUSTOM FILE PATH:", custom_file)


# ============================================================
# FORGOT PASSWORD / PASSWORD RESET
# ============================================================


def _find_user_by_phone(phone_digits):
    """Resolve User from a 10-digit mobile number (Tenant or Admin reset phone)."""
    tenant = Tenant.objects.filter(
        phone=phone_digits,
        user__isnull=False,
    ).select_related('user').first()
    if tenant and tenant.user:
        return tenant.user

    admin_phone = normalize_phone(getattr(settings, 'ADMIN_RESET_PHONE', '8160519816'))
    if phone_digits and phone_digits == admin_phone:
        return User.objects.filter(is_staff=True, is_active=True).order_by('id').first()
    return None


def _find_user_and_phone(identifier):
    """Resolve (User, 10-digit phone) from either an Email address or a 10-digit Mobile Number."""
    identifier = (identifier or '').strip()
    admin_phone = normalize_phone(getattr(settings, 'ADMIN_RESET_PHONE', '8160519816'))

    if '@' in identifier:
        user = User.objects.filter(email__iexact=identifier, is_active=True).order_by('id').first()
        if not user:
            tenant_by_email = Tenant.objects.filter(
                email__iexact=identifier,
                user__isnull=False,
            ).select_related('user').first()
            user = tenant_by_email.user if tenant_by_email else None
        if not user:
            return None, ''
        tenant = Tenant.objects.filter(user=user).first()
        phone = normalize_phone(tenant.phone) if (tenant and tenant.phone) else admin_phone
        if len(phone) != 10:
            phone = admin_phone
        return user, phone

    phone = normalize_phone(identifier)
    if len(phone) != 10:
        return None, ''
    return _find_user_by_phone(phone), phone


def forgot_password_sms(request):
    """Handle Forgot Password via Email or Mobile Number, delivering OTP & reset link via SMS."""
    if request.method == 'POST':
        identifier = (
            request.POST.get('identifier')
            or request.POST.get('phone')
            or request.POST.get('email')
            or ''
        ).strip()

        if not identifier:
            messages.error(
                request,
                'Please enter your registered Email or 10-digit Mobile Number (e.g. 81605 19816).'
            )
            return render(request, 'custom_forgot_password.html', {'identifier_value': identifier})

        if '@' not in identifier and len(normalize_phone(identifier)) != 10:
            messages.error(
                request,
                'Please enter a valid Email address or 10-digit Mobile Number (e.g. 81605 19816).'
            )
            return render(request, 'custom_forgot_password.html', {'identifier_value': identifier})

        user, phone = _find_user_and_phone(identifier)
        if not user:
            messages.error(
                request,
                'No active account was found with that Email or Mobile Number.'
            )
            return render(request, 'custom_forgot_password.html', {'identifier_value': identifier})

        # Invalidate older unused OTPs for this user
        PasswordResetOTP.objects.filter(user=user, is_used=False).update(is_used=True)

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        PasswordResetOTP.objects.create(
            user=user,
            phone=phone,
            otp_code=otp_code,
        )

        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        reset_path = f"/reset-password/{uidb64}/{token}/"
        reset_url = request.build_absolute_uri(reset_path)

        sms_text = (
            f"PG Management Password Reset OTP: {otp_code}. "
            f"Reset link: {reset_url}"
        )
        sms_sent, sms_provider, sms_detail = send_reset_sms(phone, sms_text)

        request.session['sms_reset_phone'] = phone
        request.session['sms_reset_user_id'] = user.pk
        request.session['sms_reset_sent'] = sms_sent
        request.session['sms_reset_provider'] = sms_provider
        request.session['sms_reset_detail'] = sms_detail
        if not sms_sent:
            request.session['sms_reset_fallback_otp'] = otp_code
            request.session['sms_reset_fallback_link'] = reset_url
        else:
            request.session.pop('sms_reset_fallback_otp', None)
            request.session.pop('sms_reset_fallback_link', None)

        if sms_sent:
            messages.success(
                request,
                f'Password reset SMS sent to +91 {phone} via {sms_provider}.'
            )
        else:
            messages.warning(
                request,
                f'SMS gateway key is not set ({sms_detail}). Use the OTP or Reset Link below to complete your password reset.'
            )
        return redirect('password_reset_done')

    return render(
        request,
        'custom_forgot_password.html',
        {'default_phone': getattr(settings, 'ADMIN_RESET_PHONE', '8160519816')},
    )


def forgot_password_verify_otp(request):
    """Verify 6-digit SMS OTP and redirect to password reset confirm screen."""
    phone = request.session.get('sms_reset_phone', '')
    user_id = request.session.get('sms_reset_user_id')
    sms_sent = request.session.get('sms_reset_sent', False)
    sms_provider = request.session.get('sms_reset_provider', '')
    sms_detail = request.session.get('sms_reset_detail', '')
    fallback_otp = request.session.get('sms_reset_fallback_otp', '')
    fallback_link = request.session.get('sms_reset_fallback_link', '')

    if request.method == 'POST':
        entered_otp = request.POST.get('otp', '').strip()
        if not user_id or not phone:
            messages.error(request, 'Your reset session expired. Please enter your mobile number again.')
            return redirect('password_reset')

        cutoff = timezone.now() - timedelta(minutes=15)
        otp_obj = PasswordResetOTP.objects.filter(
            user_id=user_id,
            phone=phone,
            otp_code=entered_otp,
            is_used=False,
            created_at__gte=cutoff,
        ).order_by('-created_at').first()

        if not otp_obj:
            messages.error(request, 'Invalid or expired 6-digit OTP. Please try again.')
        else:
            otp_obj.is_used = True
            otp_obj.save(update_fields=['is_used'])
            user = otp_obj.user
            uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            return redirect('password_reset_confirm', uidb64=uidb64, token=token)

    return render(
        request,
        'custom_forgot_password_done.html',
        {
            'phone': phone,
            'sms_sent': sms_sent,
            'sms_provider': sms_provider,
            'sms_detail': sms_detail,
            'fallback_otp': fallback_otp,
            'fallback_link': fallback_link,
        },
    )


class CustomPasswordResetView(PasswordResetView):
    template_name = "custom_forgot_password.html"
    email_template_name = 'registration/password_reset_email.txt'
    html_email_template_name = 'registration/password_reset_email.html'
    subject_template_name = 'registration/password_reset_subject.txt'
    success_url = '/forgot-password/done/'
    token_generator = default_token_generator

    def form_valid(self, form):
        if not settings.EMAIL_HOST_PASSWORD:
            messages.error(
                self.request,
                'Gmail password reset is not configured yet. Please set EMAIL_HOST_PASSWORD (Gmail 16-character App Password) in your environment.'
            )
            return redirect('password_reset')
        try:
            return super().form_valid(form)
        except Exception as exc:
            messages.error(
                self.request,
                f'Unable to send reset email right now ({exc}). Please check Gmail App Password settings.'
            )
            return redirect('password_reset')


class CustomPasswordResetDoneView(PasswordResetDoneView):
    template_name = "custom_forgot_password_done.html"
# ============================================================
# CUSTOM PASSWORD RESET CONFIRM
# ============================================================

class CustomPasswordResetConfirmView(View):
    template_name = "custom_reset_password.html"
    def get(self, request, uidb64, token):
        print("🔥 CUSTOM PASSWORD RESET VIEW HIT")
        print("UID:", uidb64)
        print("TOKEN:", token)
        try:
            uid = urlsafe_base64_decode(uidb64).decode()
            user = User.objects.get(pk=uid)

        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            user = None

        # Check reset token
        if user is None or not default_token_generator.check_token(user, token):

            return render(
                request,
                self.template_name,
                {
                    'validlink': False
                }
            )

        # Valid reset link
        return render(
            request,
            self.template_name,
            {
                'validlink': True,
                'uidb64': uidb64,
                'token': token
            }
        )

    def post(self, request, uidb64, token):

        try:
            uid = urlsafe_base64_decode(uidb64).decode()
            user = User.objects.get(pk=uid)

        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            user = None

        # Check reset token again
        if user is None or not default_token_generator.check_token(user, token):

            return render(
                request,
                self.template_name,
                {
                    'validlink': False
                }
            )

        password1 = request.POST.get('new_password1', '').strip()
        password2 = request.POST.get('new_password2', '').strip()

        # Empty password
        if not password1 or not password2:

            messages.error(
                request,
                'Please enter both passwords.'
            )

            return render(
                request,
                self.template_name,
                {
                    'validlink': True,
                    'uidb64': uidb64,
                    'token': token
                }
            )

        # Password mismatch
        if password1 != password2:

            messages.error(
                request,
                'Passwords do not match.'
            )

            return render(
                request,
                self.template_name,
                {
                    'validlink': True,
                    'uidb64': uidb64,
                    'token': token
                }
            )

        # Minimum password length
        if len(password1) < 8:

            messages.error(
                request,
                'Password must contain at least 8 characters.'
            )

            return render(
                request,
                self.template_name,
                {
                    'validlink': True,
                    'uidb64': uidb64,
                    'token': token
                }
            )

        # Change password
        user.set_password(password1)
        user.save()
        UserSession.objects.filter(user=user).delete()

        admin_phone = normalize_phone(getattr(settings, 'ADMIN_RESET_PHONE', '8160519816'))
        tenant_obj = Tenant.objects.filter(user=user).first()
        user_phone = normalize_phone(tenant_obj.phone) if (tenant_obj and tenant_obj.phone) else admin_phone
        if len(user_phone) != 10:
            user_phone = admin_phone

        updated_at = timezone.localtime().strftime('%d %b %Y, %I:%M %p')
        confirm_msg = (
            f"PG Management: Password changed for user '{user.username}' "
            f"({user.email or 'no email'}) at {updated_at}."
        )
        sms_sent, sms_provider, sms_detail = send_reset_sms(user_phone, confirm_msg)
        if admin_phone and len(admin_phone) == 10 and admin_phone != user_phone:
            send_reset_sms(admin_phone, confirm_msg)

        request.session['reset_complete_info'] = {
            'username': user.username,
            'email': user.email or '-',
            'phone': user_phone,
            'updated_at': updated_at,
            'sms_sent': sms_sent,
            'sms_provider': sms_provider,
            'sms_detail': sms_detail,
        }

        messages.success(
            request,
            'Your password has been changed successfully.'
        )

        return redirect('password_reset_complete')


# ============================================================
# PASSWORD RESET COMPLETE
# ============================================================

class CustomPasswordResetCompleteView(PasswordResetCompleteView):
    template_name = "custom_reset_password_complete.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['reset_info'] = self.request.session.get('reset_complete_info')
        return ctx

# =========================================================
# VALIDATION HELPERS
# =========================================================

def validate_required(value, field_name):
    value = (value or '').strip()

    if not value:
        return f'{field_name} is required.'

    return None


def validate_name(value, field_name='Name'):
    value = (value or '').strip()

    if not value:
        return f'{field_name} is required.'

    if len(value) < 2:
        return f'{field_name} must contain at least 2 characters.'

    if len(value) > 100:
        return f'{field_name} cannot exceed 100 characters.'

    if not re.fullmatch(
        r"[A-Za-zÀ-ÖØ-öø-ÿ\s.'-]+",
        value
    ):
        return (
            f'{field_name} can contain letters, spaces, '
            f'dots, apostrophes and hyphens only.'
        )

    return None


def validate_phone(value):
    value = (value or '').strip()

    if not re.fullmatch(r'\d{10}', value):
        return 'Phone number must contain exactly 10 digits.'

    if value[0] not in '6789':
        return 'Phone number must start with 6, 7, 8 or 9.'

    return None


def validate_email(value):
    value = (value or '').strip()

    if not value:
        return 'Email is required.'

    if not re.fullmatch(
        r'^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$',
        value
    ):
        return 'Please enter a valid email address.'

    return None


def validate_positive_decimal(value, field_name='Amount'):
    value = (value or '').strip()

    if not value:
        return f'{field_name} is required.'

    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        return f'{field_name} must be a valid number.'

    if amount <= 0:
        return f'{field_name} must be greater than 0.'

    return None


def validate_non_negative_decimal(value, field_name='Amount'):
    value = (value or '').strip()

    if not value:
        return f'{field_name} is required.'

    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        return f'{field_name} must be a valid number.'

    if amount < 0:
        return f'{field_name} cannot be negative.'

    return None


def validate_positive_integer(value, field_name='Value'):
    value = (value or '').strip()

    if not value:
        return f'{field_name} is required.'

    if not value.isdigit():
        return f'{field_name} must be a whole number.'

    if int(value) <= 0:
        return f'{field_name} must be greater than 0.'

    return None


def validate_date_not_future(value, field_name='Date'):
    value = (value or '').strip()

    if not value:
        return f'{field_name} is required.'

    try:
        entered_date = date.fromisoformat(value)
    except ValueError:
        return f'Please enter a valid {field_name.lower()}.'

    if entered_date > date.today():
        return f'{field_name} cannot be in the future.'

    return None


# =========================================================
# HOME
# =========================================================

def home(request):
    pgs = PG.objects.prefetch_related('rooms', 'rooms__beds').order_by('-id')
    pg_cards = []
    for pg in pgs:
        pg_rooms = list(pg.rooms.all())
        pg_total_beds = sum(room.total_beds for room in pg_rooms)
        pg_avail_beds = sum(room.available_beds for room in pg_rooms)
        pg_cards.append({
            'obj': pg,
            'image_url': pg.get_image_url(),
            'room_count': len(pg_rooms),
            'total_beds': pg_total_beds,
            'available_beds': pg_avail_beds,
        })

    rooms_list = Room.objects.select_related('pg').order_by('pg__name', 'room_number')
    notices_list = Notice.objects.filter(is_active=True).order_by('-created_at')[:6]

    total_beds = Bed.objects.count()
    available_beds = Bed.objects.filter(is_available=True).count()
    occupied_beds = max(total_beds - available_beds, 0)

    apk_path = Path(settings.BASE_DIR) / 'static' / 'app' / 'PGManagement.apk'
    apk_available = apk_path.exists()
    apk_size_mb = round(apk_path.stat().st_size / (1024 * 1024), 1) if apk_available else 0

    recent_tenants = []
    recent_payments = []
    my_tenant = None
    if request.user.is_authenticated:
        if request.user.is_staff:
            recent_tenants = Tenant.objects.filter(is_active=True).select_related(
                'bed__room__pg'
            ).order_by('-id')[:6]
            recent_payments = Payment.objects.select_related('tenant').order_by(
                '-payment_date', '-id'
            )[:6]
        else:
            my_tenant = Tenant.objects.filter(user=request.user).select_related(
                'bed__room__pg'
            ).first()

    context = {
        'pg_cards': pg_cards,
        'rooms_list': rooms_list[:8],
        'notices_list': notices_list,
        'pg_count': len(pg_cards),
        'room_count': Room.objects.count(),
        'total_beds': total_beds,
        'available_beds': available_beds,
        'occupied_beds': occupied_beds,
        'active_tenants_count': Tenant.objects.filter(is_active=True).count(),
        'paid_payments_count': Payment.objects.filter(status='Paid').count(),
        'active_notices_count': Notice.objects.filter(is_active=True).count(),
        'apk_available': apk_available,
        'apk_size_mb': apk_size_mb,
        'recent_tenants': recent_tenants,
        'recent_payments': recent_payments,
        'my_tenant': my_tenant,
    }
    return render(request, 'home.html', context)


# =========================================================
# TENANT DASHBOARD
# =========================================================

@login_required
def tenant_dashboard(request):

    tenant = Tenant.objects.filter(
        user=request.user
    ).select_related(
        'bed__room__pg'
    ).first()

    payments = (
        Payment.objects.filter(
            tenant=tenant
        ).order_by(
            '-payment_date'
        )
        if tenant
        else Payment.objects.none()
    )

    complaints = (
        Complaint.objects.filter(
            tenant=tenant
        ).order_by(
            '-created_at'
        )
        if tenant
        else Complaint.objects.none()
    )

    notices = Notice.objects.filter(
        is_active=True
    ).order_by(
        '-created_at'
    )

    today = timezone.localdate()

    today_attendance = (
        Attendance.objects.filter(
            tenant=tenant,
            date=today
        ).first()
        if tenant
        else None
    )

    return render(
        request,
        'tenant_dashboard.html',
        {
            'tenant': tenant,
            'payments': payments,
            'complaints': complaints,
            'notices': notices,
            'today_attendance': today_attendance,
        }
    )


# =========================================================
# TENANT PROFILE EDIT
# =========================================================

@login_required
def tenant_profile_edit(request):

    tenant = Tenant.objects.filter(
        user=request.user
    ).first()

    if not tenant:
        messages.error(
            request,
            'Tenant profile not found.'
        )
        return redirect(
            'tenant_dashboard'
        )

    if request.method == 'POST':

        full_name = request.POST.get(
            'full_name',
            ''
        ).strip()

        email = request.POST.get(
            'email',
            ''
        ).strip()

        phone = request.POST.get(
            'phone',
            ''
        ).strip()

        date_of_birth = request.POST.get(
            'date_of_birth',
            ''
        ).strip()

        address = request.POST.get(
            'address',
            ''
        ).strip()

        # =========================================
        # PROFILE PHOTO
        # =========================================

        profile_photo = request.FILES.get(
            'profile_photo'
        )

        # =========================================
        # NAME VALIDATION
        # =========================================

        error = validate_name(
            full_name,
            'Full name'
        )

        if error:
            messages.error(
                request,
                error
            )
            return redirect(
                'tenant_profile_edit'
            )

        # =========================================
        # EMAIL VALIDATION
        # =========================================

        error = validate_email(
            email
        )

        if error:
            messages.error(
                request,
                error
            )
            return redirect(
                'tenant_profile_edit'
            )

        # =========================================
        # PHONE VALIDATION
        # =========================================

        error = validate_phone(
            phone
        )

        if error:
            messages.error(
                request,
                error
            )
            return redirect(
                'tenant_profile_edit'
            )

        # =========================================
        # ADDRESS VALIDATION
        # =========================================

        error = validate_required(
            address,
            'Address'
        )

        if error:
            messages.error(
                request,
                error
            )
            return redirect(
                'tenant_profile_edit'
            )

        # =========================================
        # DOB VALIDATION
        # =========================================

        if date_of_birth:

            try:

                dob = date.fromisoformat(
                    date_of_birth
                )

                if dob > date.today():

                    messages.error(
                        request,
                        'Date of birth cannot be in the future.'
                    )

                    return redirect(
                        'tenant_profile_edit'
                    )

            except ValueError:

                messages.error(
                    request,
                    'Please enter a valid date of birth.'
                )

                return redirect(
                    'tenant_profile_edit'
                )

        # =========================================
        # UPDATE TENANT INFORMATION
        # =========================================

        tenant.full_name = full_name

        tenant.email = email

        tenant.phone = phone

        tenant.address = address


        # =========================================
        # DATE OF BIRTH
        # =========================================

        if date_of_birth:

            tenant.date_of_birth = date_of_birth

        else:

            tenant.date_of_birth = None


        # =========================================
        # SAVE PROFILE PHOTO
        # =========================================

        if profile_photo:

            tenant.profile_photo = profile_photo


        # =========================================
        # SAVE EVERYTHING
        # =========================================

        tenant.save()

        if request.user.email != email:
            request.user.email = email
            request.user.save(update_fields=['email'])


        # =========================================
        # SUCCESS MESSAGE
        # =========================================

        messages.success(
            request,
            'Profile updated successfully!'
        )

        return redirect(
            'tenant_dashboard'
        )


    # =========================================
    # GET REQUEST
    # =========================================

    return render(
        request,
        'tenant_profile_edit.html',
        {
            'tenant': tenant
        }
    )
# =========================================================
# TENANT CHANGE PASSWORD
# =========================================================

@login_required
def tenant_change_password(request):

    from django.contrib.auth import update_session_auth_hash
    from django.contrib.auth.forms import PasswordChangeForm

    if request.method == 'POST':

        form = PasswordChangeForm(
            request.user,
            request.POST
        )

        if form.is_valid():

            user = form.save()

            update_session_auth_hash(
                request,
                user
            )

            messages.success(
                request,
                'Password changed successfully!'
            )

            return redirect(
                'tenant_dashboard'
            )

    else:

        form = PasswordChangeForm(
            request.user
        )

    return render(
        request,
        'tenant_change_password.html',
        {
            'form': form
        }
    )


# =========================================================
# TENANT PAYMENT
# =========================================================

@login_required
def tenant_payment(request):

    import qrcode
    import os
    from django.conf import settings

    tenant = Tenant.objects.filter(
        user=request.user
    ).first()

    if not tenant:
        messages.error(
            request,
            'Tenant profile not found.'
        )
        return redirect(
            'tenant_dashboard'
        )

    upi_id = "yourupi@upi"

    if request.method == 'POST':

        transaction_id = request.POST.get(
            'transaction_id',
            ''
        ).strip()

        if not transaction_id:

            messages.error(
                request,
                'Please enter Transaction ID.'
            )

            return redirect(
                'tenant_payment'
            )

        if len(transaction_id) > 100:

            messages.error(
                request,
                'Transaction ID cannot exceed 100 characters.'
            )

            return redirect(
                'tenant_payment'
            )

        Payment.objects.create(
            tenant=tenant,
            amount=tenant.rent_amount,
            payment_method='UPI',
            status='Pending',
            transaction_id=transaction_id,
            description='Rent payment submitted by tenant.'
        )

        messages.success(
            request,
            'Payment details submitted successfully. '
            'Waiting for admin verification.'
        )

        return redirect(
            'tenant_dashboard'
        )

    amount = tenant.rent_amount

    upi_url = (
        f"upi://pay?"
        f"pa={upi_id}"
        f"&pn=PG%20Management"
        f"&am={amount}"
        f"&cu=INR"
    )

    qr = qrcode.QRCode(
        version=1,
        box_size=10,
        border=4
    )

    qr.add_data(
        upi_url
    )

    qr.make(
        fit=True
    )

    qr_image = qr.make_image(
        fill_color="black",
        back_color="white"
    )

    qr_folder = os.path.join(
        settings.MEDIA_ROOT,
        'qr_codes'
    )

    os.makedirs(
        qr_folder,
        exist_ok=True
    )

    qr_filename = (
        f"tenant_{tenant.id}_rent.png"
    )

    qr_path = os.path.join(
        qr_folder,
        qr_filename
    )

    qr_image.save(
        qr_path
    )

    qr_url = (
        settings.MEDIA_URL
        + 'qr_codes/'
        + qr_filename
    )

    return render(
        request,
        'tenant_payment.html',
        {
            'tenant': tenant,
            'upi_id': upi_id,
            'qr_url': qr_url,
        }
    )


# =========================================================
# TENANT COMPLAINT
# =========================================================

@login_required
def tenant_complaint_add(request):

    tenant = Tenant.objects.filter(
        user=request.user
    ).first()

    if not tenant:

        messages.error(
            request,
            'Tenant profile not found.'
        )

        return redirect(
            'tenant_dashboard'
        )

    if request.method == 'POST':

        subject = request.POST.get(
            'subject',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        priority = request.POST.get(
            'priority',
            ''
        ).strip()

        if not subject:

            messages.error(
                request,
                'Complaint subject is required.'
            )

            return redirect(
                'tenant_complaint_add'
            )

        if len(subject) > 200:

            messages.error(
                request,
                'Complaint subject cannot exceed 200 characters.'
            )

            return redirect(
                'tenant_complaint_add'
            )

        if not description:

            messages.error(
                request,
                'Complaint description is required.'
            )

            return redirect(
                'tenant_complaint_add'
            )

        if priority not in [
            'Low',
            'Medium',
            'High'
        ]:

            priority = 'Medium'

        Complaint.objects.create(
            tenant=tenant,
            subject=subject,
            description=description,
            priority=priority,
            status='Pending'
        )

        messages.success(
            request,
            'Complaint submitted successfully!'
        )

        return redirect(
            'tenant_dashboard'
        )

    return render(
        request,
        'tenant_complaint_add.html',
        {
            'tenant': tenant
        }
    )


# =========================================================
# ADMIN DASHBOARD
# =========================================================

@login_required
def admin_dashboard(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to access Admin Dashboard.'
        )

        return redirect(
            'tenant_dashboard'
        )

    today = timezone.localdate()

    active_tenants = Tenant.objects.filter(
        is_active=True
    )

    total_tenants = active_tenants.count()

    today_attendance = Attendance.objects.filter(
        date=today
    )

    attendance_records = today_attendance.select_related(
        'tenant'
    ).order_by(
        'tenant__full_name'
    )

    present_today = today_attendance.filter(
        status='Present'
    ).count()

    checked_in_today = today_attendance.filter(
        check_in__isnull=False
    ).count()

    checked_out_today = today_attendance.filter(
        check_out__isnull=False
    ).count()

    marked_tenant_ids = today_attendance.values_list(
        'tenant_id',
        flat=True
    )

    absent_tenants = active_tenants.exclude(
        id__in=marked_tenant_ids
    ).order_by(
        'full_name'
    )

    absent_count = absent_tenants.count()

    return render(
        request,
        'admin_dashboard.html',
        {
            'total_tenants': total_tenants,
            'present_today': present_today,
            'checked_in_today': checked_in_today,
            'checked_out_today': checked_out_today,
            'attendance_records': attendance_records,
            'absent_tenants': absent_tenants,
            'absent_count': absent_count,
        }
    )


# =========================================================
# PG MANAGEMENT
# =========================================================

@login_required
def pg_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to access PG Management.'
        )

        return redirect(
            'tenant_dashboard'
        )

    pgs = PG.objects.all().order_by(
        '-created_at'
    )

    return render(
        request,
        'pg_list.html',
        {
            'pgs': pgs
        }
    )


@login_required
def pg_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add PG.'
        )

        return redirect(
            'tenant_dashboard'
        )

    if request.method == 'POST':

        name = request.POST.get(
            'name',
            ''
        ).strip()

        address = request.POST.get(
            'address',
            ''
        ).strip()

        city = request.POST.get(
            'city',
            ''
        ).strip()

        contact_number = request.POST.get(
            'contact_number',
            ''
        ).strip()

        email = request.POST.get(
            'email',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        # PG Name
        error = validate_name(
            name,
            'PG name'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_add.html'
            )

        # Address
        error = validate_required(
            address,
            'Address'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_add.html'
            )

        # City
        error = validate_name(
            city,
            'City'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_add.html'
            )

        # Phone
        error = validate_phone(
            contact_number
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_add.html'
            )

        # Email
        if email:

            error = validate_email(
                email
            )

            if error:

                messages.error(
                    request,
                    error
                )

                return render(
                    request,
                    'pg_add.html'
                )

        # Duplicate PG
        if PG.objects.filter(
            name__iexact=name
        ).exists():

            messages.error(
                request,
                'A PG with this name already exists.'
            )

            return render(
                request,
                'pg_add.html'
            )

        pg_image = request.FILES.get('image')

        PG.objects.create(
            name=name,
            address=address,
            city=city,
            contact_number=contact_number,
            email=email if email else None,
            description=description if description else None,
            image=pg_image if pg_image else None,
        )

        messages.success(
            request,
            'PG added successfully!'
        )

        return redirect(
            'pg_list'
        )

    return render(
        request,
        'pg_add.html'
    )


@login_required
def pg_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit PG.'
        )

        return redirect(
            'tenant_dashboard'
        )

    pg = PG.objects.filter(
        id=pk
    ).first()

    if not pg:

        messages.error(
            request,
            'PG not found.'
        )

        return redirect(
            'pg_list'
        )

    if request.method == 'POST':

        name = request.POST.get(
            'name',
            ''
        ).strip()

        address = request.POST.get(
            'address',
            ''
        ).strip()

        city = request.POST.get(
            'city',
            ''
        ).strip()

        contact_number = request.POST.get(
            'contact_number',
            ''
        ).strip()

        email = request.POST.get(
            'email',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        # PG Name
        error = validate_name(
            name,
            'PG name'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_edit.html',
                {
                    'pg': pg
                }
            )

        # Address
        error = validate_required(
            address,
            'Address'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_edit.html',
                {
                    'pg': pg
                }
            )

        # City
        error = validate_name(
            city,
            'City'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_edit.html',
                {
                    'pg': pg
                }
            )

        # Phone
        error = validate_phone(
            contact_number
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'pg_edit.html',
                {
                    'pg': pg
                }
            )

        # Email
        if email:

            error = validate_email(
                email
            )

            if error:

                messages.error(
                    request,
                    error
                )

                return render(
                    request,
                    'pg_edit.html',
                    {
                        'pg': pg
                    }
                )

        # Duplicate PG
        duplicate_pg = PG.objects.filter(
            name__iexact=name
        ).exclude(
            id=pg.id
        ).exists()

        if duplicate_pg:

            messages.error(
                request,
                'Another PG with this name already exists.'
            )

            return render(
                request,
                'pg_edit.html',
                {
                    'pg': pg
                }
            )

        pg.name = name
        pg.address = address
        pg.city = city
        pg.contact_number = contact_number
        pg.email = email if email else None
        pg.description = description if description else None
        pg_image = request.FILES.get('image')
        if pg_image:
            pg.image = pg_image

        pg.save()

        messages.success(
            request,
            'PG updated successfully!'
        )

        return redirect(
            'pg_list'
        )

    return render(
        request,
        'pg_edit.html',
        {
            'pg': pg
        }
    )


@login_required
def pg_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete PG.'
        )

        return redirect(
            'tenant_dashboard'
        )

    pg = PG.objects.filter(
        id=pk
    ).first()

    if not pg:

        messages.error(
            request,
            'PG not found.'
        )

        return redirect(
            'pg_list'
        )

    if request.method == 'POST':

        pg.delete()

        messages.success(
            request,
            'PG deleted successfully!'
        )

        return redirect(
            'pg_list'
        )

    return render(
        request,
        'pg_delete.html',
        {
            'pg': pg
        }
    )


# =========================================================
# REGISTER
# =========================================================

def register_view(request):

    if request.user.is_authenticated:
        return redirect(
            'home'
        )

    if request.method == 'POST':

        form = RegisterForm(
            request.POST
        )

        if form.is_valid():

            form.save()

            messages.success(
                request,
                'Registration successful! You can now login.'
            )

            return redirect(
                'login'
            )

    else:

        form = RegisterForm()

    return render(
        request,
        'register.html',
        {
            'form': form
        }
    )


# =========================================================
# LOGIN
# =========================================================

def login_view(request):

    if request.user.is_authenticated:
        if request.user.is_staff:
            return redirect('admin_dashboard')
        return redirect('tenant_dashboard')

    if request.method == 'POST':

        username = request.POST.get(
            'username',
            ''
        ).strip()

        password = request.POST.get(
            'password',
            ''
        )

        if not username:

            messages.error(
                request,
                'Username is required.'
            )

            return render(
                request,
                'login.html'
            )

        if not password:

            messages.error(
                request,
                'Password is required.'
            )

            return render(
                request,
                'login.html'
            )

        user = authenticate(
            request,
            username=username,
            password=password
        )

        if user is not None:

            active_session = UserSession.objects.filter(user=user).first()
            if active_session:
                session_alive = Session.objects.filter(
                    session_key=active_session.session_key,
                    expire_date__gt=timezone.now(),
                ).exists()
                if session_alive and active_session.session_key != request.session.session_key:
                    messages.error(
                        request,
                        'This account is already logged in on another device/session. You cannot log in twice at the same time—please log out from the active session first.'
                    )
                    return render(request, 'login.html')
                if not session_alive:
                    active_session.delete()

            login(
                request,
                user
            )
            if not request.session.session_key:
                request.session.save()
            UserSession.objects.update_or_create(
                user=user,
                defaults={'session_key': request.session.session_key},
            )

            messages.success(
                request,
                f'Welcome, {user.first_name or user.username}!'
            )

            if user.is_staff:
                return redirect(
                    'admin_dashboard'
                )

            return redirect(
                'tenant_dashboard'
            )

        messages.error(
            request,
            'Invalid username or password.'
        )

    return render(
        request,
        'login.html'
    )


# =========================================================
# LOGOUT
# =========================================================

def logout_view(request):

    if request.user.is_authenticated:
        UserSession.objects.filter(user=request.user).delete()

    logout(request)

    messages.success(
        request,
        'You have been logged out successfully.'
    )

    return redirect(
        'home'
    )


# =========================================================
# ROOM MANAGEMENT
# =========================================================

@login_required
def room_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to access Room Management.'
        )

        return redirect(
            'tenant_dashboard'
        )

    rooms = Room.objects.all().order_by(
        'pg',
        'room_number'
    )

    return render(
        request,
        'room_list.html',
        {
            'rooms': rooms
        }
    )


# =========================================================
# ROOM ADD - VALIDATED
# =========================================================

@login_required
def room_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add Room.'
        )

        return redirect(
            'tenant_dashboard'
        )

    pgs = PG.objects.all().order_by(
        'name'
    )

    if request.method == 'POST':

        pg_id = request.POST.get(
            'pg',
            ''
        ).strip()

        room_number = request.POST.get(
            'room_number',
            ''
        ).strip()

        floor = request.POST.get(
            'floor',
            ''
        ).strip()

        room_type = request.POST.get(
            'room_type',
            ''
        ).strip()

        total_beds = request.POST.get(
            'total_beds',
            ''
        ).strip()

        available_beds = request.POST.get(
            'available_beds',
            ''
        ).strip()

        # =====================================================
        # PG VALIDATION
        # =====================================================

        if not pg_id:

            messages.error(
                request,
                'Please select a PG.'
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        pg = PG.objects.filter(
            id=pg_id
        ).first()

        if not pg:

            messages.error(
                request,
                'Invalid PG selected.'
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # ROOM NUMBER VALIDATION
        # =====================================================

        error = validate_required(
            room_number,
            'Room number'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        if len(room_number) > 20:

            messages.error(
                request,
                'Room number cannot exceed 20 characters.'
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # DUPLICATE ROOM VALIDATION
        # =====================================================

        if Room.objects.filter(
            pg=pg,
            room_number__iexact=room_number
        ).exists():

            messages.error(
                request,
                'This room number already exists in the selected PG.'
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # FLOOR VALIDATION
        # =====================================================

        error = validate_positive_integer(
            floor,
            'Floor'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # ROOM TYPE VALIDATION
        # =====================================================

        valid_room_types = [
            choice[0]
            for choice in Room.ROOM_TYPES
        ]

        if room_type not in valid_room_types:

            messages.error(
                request,
                'Please select a valid room type.'
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # TOTAL BEDS VALIDATION
        # =====================================================

        error = validate_positive_integer(
            total_beds,
            'Total beds'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # AVAILABLE BEDS VALIDATION
        # =====================================================

        error = validate_positive_integer(
            available_beds,
            'Available beds'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        total_beds_int = int(
            total_beds
        )

        available_beds_int = int(
            available_beds
        )

        # =====================================================
        # AVAILABLE BEDS <= TOTAL BEDS
        # =====================================================

        if available_beds_int > total_beds_int:

            messages.error(
                request,
                'Available beds cannot be greater than total beds.'
            )

            return render(
                request,
                'room_add.html',
                {
                    'pgs': pgs
                }
            )

        # =====================================================
        # CREATE ROOM
        # =====================================================

        Room.objects.create(
            pg=pg,
            room_number=room_number,
            floor=int(floor),
            room_type=room_type,
            total_beds=total_beds_int,
            available_beds=available_beds_int
        )

        messages.success(
            request,
            'Room added successfully!'
        )

        return redirect(
            'room_list'
        )

    return render(
        request,
        'room_add.html',
        {
            'pgs': pgs
        }
    )


# =========================================================
# ROOM EDIT - VALIDATED
# =========================================================

@login_required
def room_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit Room.'
        )

        return redirect(
            'tenant_dashboard'
        )

    room = Room.objects.filter(
        id=pk
    ).first()

    if not room:

        messages.error(
            request,
            'Room not found.'
        )

        return redirect(
            'room_list'
        )

    pgs = PG.objects.all().order_by(
        'name'
    )

    if request.method == 'POST':

        pg_id = request.POST.get(
            'pg',
            ''
        ).strip()

        room_number = request.POST.get(
            'room_number',
            ''
        ).strip()

        floor = request.POST.get(
            'floor',
            ''
        ).strip()

        room_type = request.POST.get(
            'room_type',
            ''
        ).strip()

        total_beds = request.POST.get(
            'total_beds',
            ''
        ).strip()

        available_beds = request.POST.get(
            'available_beds',
            ''
        ).strip()

        # =====================================================
        # PG VALIDATION
        # =====================================================

        if not pg_id:

            messages.error(
                request,
                'Please select a PG.'
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        pg = PG.objects.filter(
            id=pg_id
        ).first()

        if not pg:

            messages.error(
                request,
                'Invalid PG selected.'
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # ROOM NUMBER VALIDATION
        # =====================================================

        error = validate_required(
            room_number,
            'Room number'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        if len(room_number) > 20:

            messages.error(
                request,
                'Room number cannot exceed 20 characters.'
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # DUPLICATE ROOM VALIDATION
        # =====================================================

        duplicate_room = Room.objects.filter(
            pg=pg,
            room_number__iexact=room_number
        ).exclude(
            id=room.id
        ).exists()

        if duplicate_room:

            messages.error(
                request,
                'Another room with this room number already exists in the selected PG.'
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # FLOOR VALIDATION
        # =====================================================

        error = validate_positive_integer(
            floor,
            'Floor'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # ROOM TYPE VALIDATION
        # =====================================================

        valid_room_types = [
            choice[0]
            for choice in Room.ROOM_TYPES
        ]

        if room_type not in valid_room_types:

            messages.error(
                request,
                'Please select a valid room type.'
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # TOTAL BEDS VALIDATION
        # =====================================================

        error = validate_positive_integer(
            total_beds,
            'Total beds'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # AVAILABLE BEDS VALIDATION
        # =====================================================

        error = validate_positive_integer(
            available_beds,
            'Available beds'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        total_beds_int = int(
            total_beds
        )

        available_beds_int = int(
            available_beds
        )

        # =====================================================
        # AVAILABLE BEDS <= TOTAL BEDS
        # =====================================================

        if available_beds_int > total_beds_int:

            messages.error(
                request,
                'Available beds cannot be greater than total beds.'
            )

            return render(
                request,
                'room_edit.html',
                {
                    'room': room,
                    'pgs': pgs
                }
            )

        # =====================================================
        # UPDATE ROOM
        # =====================================================

        room.pg = pg
        room.room_number = room_number
        room.floor = int(floor)
        room.room_type = room_type
        room.total_beds = total_beds_int
        room.available_beds = available_beds_int

        room.save()

        messages.success(
            request,
            'Room updated successfully!'
        )

        return redirect(
            'room_list'
        )

    return render(
        request,
        'room_edit.html',
        {
            'room': room,
            'pgs': pgs
        }
    )


@login_required
def room_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete Room.'
        )

        return redirect(
            'tenant_dashboard'
        )

    room = Room.objects.filter(
        id=pk
    ).first()

    if not room:

        messages.error(
            request,
            'Room not found.'
        )

        return redirect(
            'room_list'
        )

    if request.method == 'POST':

        room.delete()

        messages.success(
            request,
            'Room deleted successfully!'
        )

        return redirect(
            'room_list'
        )

    return render(
        request,
        'room_delete.html',
        {
            'room': room
        }
    )


# =========================================================
# BED MANAGEMENT
# =========================================================

@login_required
def bed_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to access Bed Management.'
        )

        return redirect(
            'tenant_dashboard'
        )

    beds = Bed.objects.all().order_by(
        'room__pg',
        'room__room_number',
        'bed_number'
    )

    return render(
        request,
        'bed_list.html',
        {
            'beds': beds
        }
    )


@login_required
def bed_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add Bed.'
        )

        return redirect(
            'tenant_dashboard'
        )

    rooms = Room.objects.all().order_by(
        'pg__name',
        'room_number'
    )

    if request.method == 'POST':

        room_id = request.POST.get(
            'room',
            ''
        ).strip()

        bed_number = request.POST.get(
            'bed_number',
            ''
        ).strip()

        is_available = (
            request.POST.get(
                'is_available'
            ) == 'True'
        )

        if not room_id:

            messages.error(
                request,
                'Please select a room.'
            )

            return render(
                request,
                'bed_add.html',
                {
                    'rooms': rooms
                }
            )

        room = Room.objects.filter(
            id=room_id
        ).first()

        if not room:

            messages.error(
                request,
                'Invalid room selected.'
            )

            return render(
                request,
                'bed_add.html',
                {
                    'rooms': rooms
                }
            )

        error = validate_required(
            bed_number,
            'Bed number'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'bed_add.html',
                {
                    'rooms': rooms
                }
            )

        if len(bed_number) > 20:

            messages.error(
                request,
                'Bed number cannot exceed 20 characters.'
            )

            return render(
                request,
                'bed_add.html',
                {
                    'rooms': rooms
                }
            )

        if Bed.objects.filter(
            room=room,
            bed_number__iexact=bed_number
        ).exists():

            messages.error(
                request,
                'This bed number already exists in the selected room.'
            )

            return render(
                request,
                'bed_add.html',
                {
                    'rooms': rooms
                }
            )

        Bed.objects.create(
            room=room,
            bed_number=bed_number,
            is_available=is_available
        )

        messages.success(
            request,
            'Bed added successfully!'
        )

        return redirect(
            'bed_list'
        )

    return render(
        request,
        'bed_add.html',
        {
            'rooms': rooms
        }
    )


@login_required
def bed_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit Bed.'
        )

        return redirect(
            'tenant_dashboard'
        )

    bed = Bed.objects.filter(
        id=pk
    ).first()

    if not bed:

        messages.error(
            request,
            'Bed not found.'
        )

        return redirect(
            'bed_list'
        )

    rooms = Room.objects.all().order_by(
        'pg__name',
        'room_number'
    )

    if request.method == 'POST':

        room_id = request.POST.get(
            'room',
            ''
        ).strip()

        bed_number = request.POST.get(
            'bed_number',
            ''
        ).strip()

        is_available = (
            request.POST.get(
                'is_available'
            ) == 'True'
        )

        if not room_id:

            messages.error(
                request,
                'Please select a room.'
            )

            return render(
                request,
                'bed_edit.html',
                {
                    'bed': bed,
                    'rooms': rooms
                }
            )

        room = Room.objects.filter(
            id=room_id
        ).first()

        if not room:

            messages.error(
                request,
                'Invalid room selected.'
            )

            return render(
                request,
                'bed_edit.html',
                {
                    'bed': bed,
                    'rooms': rooms
                }
            )

        error = validate_required(
            bed_number,
            'Bed number'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'bed_edit.html',
                {
                    'bed': bed,
                    'rooms': rooms
                }
            )

        if len(bed_number) > 20:

            messages.error(
                request,
                'Bed number cannot exceed 20 characters.'
            )

            return render(
                request,
                'bed_edit.html',
                {
                    'bed': bed,
                    'rooms': rooms
                }
            )

        duplicate_bed = Bed.objects.filter(
            room=room,
            bed_number__iexact=bed_number
        ).exclude(
            id=bed.id
        ).exists()

        if duplicate_bed:

            messages.error(
                request,
                'Another bed with this number already exists in the selected room.'
            )

            return render(
                request,
                'bed_edit.html',
                {
                    'bed': bed,
                    'rooms': rooms
                }
            )

        bed.room = room
        bed.bed_number = bed_number
        bed.is_available = is_available

        bed.save()

        messages.success(
            request,
            'Bed updated successfully!'
        )

        return redirect(
            'bed_list'
        )

    return render(
        request,
        'bed_edit.html',
        {
            'bed': bed,
            'rooms': rooms
        }
    )


@login_required
def bed_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete Bed.'
        )

        return redirect(
            'tenant_dashboard'
        )

    bed = Bed.objects.filter(
        id=pk
    ).first()

    if not bed:

        messages.error(
            request,
            'Bed not found.'
        )

        return redirect(
            'bed_list'
        )

    if request.method == 'POST':

        bed.delete()

        messages.success(
            request,
            'Bed deleted successfully!'
        )

        return redirect(
            'bed_list'
        )

    return render(
        request,
        'bed_delete.html',
        {
            'bed': bed
        }
    )


# =========================================================
# TENANT MANAGEMENT
# =========================================================

@login_required
def tenant_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to access Tenant Management.'
        )

        return redirect(
            'tenant_dashboard'
        )

    tenants = Tenant.objects.select_related(
        'user',
        'bed',
        'bed__room',
        'bed__room__pg'
    ).all().order_by(
        '-created_at'
    )

    return render(
        request,
        'tenant_list.html',
        {
            'tenants': tenants
        }
    )


@login_required
def tenant_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add Tenant.'
        )

        return redirect(
            'tenant_dashboard'
        )

    from django.contrib.auth.models import User

    users = User.objects.filter(
        is_staff=False,
        is_active=True
    ).order_by(
        'username'
    )

    beds = Bed.objects.filter(
        is_available=True
    ).select_related(
        'room',
        'room__pg'
    ).order_by(
        'room__pg__name',
        'room__room_number',
        'bed_number'
    )

    if request.method == 'POST':

        user_id = request.POST.get(
            'user'
        )

        full_name = request.POST.get(
            'full_name',
            ''
        ).strip()

        email = request.POST.get(
            'email',
            ''
        ).strip()

        phone = request.POST.get(
            'phone',
            ''
        ).strip()

        gender = request.POST.get(
            'gender',
            ''
        ).strip()

        date_of_birth = request.POST.get(
            'date_of_birth',
            ''
        ).strip()

        address = request.POST.get(
            'address',
            ''
        ).strip()

        bed_id = request.POST.get(
            'bed'
        ) or None

        joining_date = request.POST.get(
            'joining_date',
            ''
        ).strip()

        rent_amount = request.POST.get(
            'rent_amount',
            ''
        ).strip()

        security_deposit = request.POST.get(
            'security_deposit',
            ''
        ).strip()

        # User validation
        if not user_id:

            messages.error(
                request,
                'Please select a user.'
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        if not User.objects.filter(
            id=user_id,
            is_staff=False,
            is_active=True
        ).exists():

            messages.error(
                request,
                'Invalid user selected.'
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Name validation
        error = validate_name(
            full_name,
            'Full name'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Email validation
        error = validate_email(
            email
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Phone validation
        error = validate_phone(
            phone
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Gender validation
        valid_genders = [
            choice[0]
            for choice in Tenant.GENDER_CHOICES
        ]

        if gender not in valid_genders:

            messages.error(
                request,
                'Please select a valid gender.'
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Address validation
        error = validate_required(
            address,
            'Address'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # DOB validation
        if date_of_birth:

            try:

                dob = date.fromisoformat(
                    date_of_birth
                )

                if dob > date.today():

                    messages.error(
                        request,
                        'Date of birth cannot be in the future.'
                    )

                    return render(
                        request,
                        'tenant_add.html',
                        {
                            'users': users,
                            'beds': beds
                        }
                    )

            except ValueError:

                messages.error(
                    request,
                    'Please enter a valid date of birth.'
                )

                return render(
                    request,
                    'tenant_add.html',
                    {
                        'users': users,
                        'beds': beds
                    }
                )

        # Joining date validation
        error = validate_date_not_future(
            joining_date,
            'Joining date'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Rent validation
        error = validate_positive_decimal(
            rent_amount,
            'Rent amount'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Security deposit validation
        if not security_deposit:
            security_deposit = '0'

        error = validate_non_negative_decimal(
            security_deposit,
            'Security deposit'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # User already linked to Tenant
        if Tenant.objects.filter(
            user_id=user_id
        ).exists():

            messages.error(
                request,
                'This user already has a tenant profile.'
            )

            return render(
                request,
                'tenant_add.html',
                {
                    'users': users,
                    'beds': beds
                }
            )

        # Bed validation
        bed = None

        if bed_id:

            bed = Bed.objects.filter(
                id=bed_id,
                is_available=True
            ).first()

            if not bed:

                messages.error(
                    request,
                    'Selected bed is not available.'
                )

                return render(
                    request,
                    'tenant_add.html',
                    {
                        'users': users,
                        'beds': beds
                    }
                )

            if Tenant.objects.filter(
                bed_id=bed.id
            ).exists():

                messages.error(
                    request,
                    'This bed is already assigned to another tenant.'
                )

                return render(
                    request,
                    'tenant_add.html',
                    {
                        'users': users,
                        'beds': beds
                    }
                )

        Tenant.objects.create(
            user_id=user_id,
            full_name=full_name,
            email=email,
            phone=phone,
            gender=gender,
            date_of_birth=date_of_birth or None,
            address=address,
            bed=bed,
            joining_date=joining_date,
            rent_amount=rent_amount,
            security_deposit=security_deposit,
            is_active=True
        )

        if bed:

            bed.is_available = False
            bed.save()

        messages.success(
            request,
            'Tenant added successfully!'
        )

        return redirect(
            'tenant_list'
        )

    return render(
        request,
        'tenant_add.html',
        {
            'users': users,
            'beds': beds
        }
    )


@login_required
def tenant_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit Tenant.'
        )

        return redirect(
            'tenant_dashboard'
        )

    tenant = Tenant.objects.filter(
        id=pk
    ).first()

    if not tenant:

        messages.error(
            request,
            'Tenant not found.'
        )

        return redirect(
            'tenant_list'
        )

    beds = Bed.objects.filter(
        is_available=True
    ).select_related(
        'room',
        'room__pg'
    )

    if tenant.bed:

        beds = Bed.objects.filter(
            models.Q(is_available=True)
            | models.Q(id=tenant.bed.id)
        ).select_related(
            'room',
            'room__pg'
        )

    if request.method == 'POST':

        old_bed = tenant.bed

        new_bed_id = request.POST.get(
            'bed'
        ) or None

        full_name = request.POST.get(
            'full_name',
            ''
        ).strip()

        email = request.POST.get(
            'email',
            ''
        ).strip()

        phone = request.POST.get(
            'phone',
            ''
        ).strip()

        gender = request.POST.get(
            'gender',
            ''
        ).strip()

        date_of_birth = request.POST.get(
            'date_of_birth',
            ''
        ).strip()

        address = request.POST.get(
            'address',
            ''
        ).strip()

        joining_date = request.POST.get(
            'joining_date',
            ''
        ).strip()

        rent_amount = request.POST.get(
            'rent_amount',
            ''
        ).strip()

        security_deposit = request.POST.get(
            'security_deposit',
            ''
        ).strip()

        # Name
        error = validate_name(
            full_name,
            'Full name'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # Email
        error = validate_email(
            email
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # Phone
        error = validate_phone(
            phone
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # Gender
        valid_genders = [
            choice[0]
            for choice in Tenant.GENDER_CHOICES
        ]

        if gender not in valid_genders:

            messages.error(
                request,
                'Please select a valid gender.'
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # Address
        error = validate_required(
            address,
            'Address'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # DOB
        if date_of_birth:

            try:

                dob = date.fromisoformat(
                    date_of_birth
                )

                if dob > date.today():

                    messages.error(
                        request,
                        'Date of birth cannot be in the future.'
                    )

                    return render(
                        request,
                        'tenant_edit.html',
                        {
                            'tenant': tenant,
                            'beds': beds
                        }
                    )

            except ValueError:

                messages.error(
                    request,
                    'Please enter a valid date of birth.'
                )

                return render(
                    request,
                    'tenant_edit.html',
                    {
                        'tenant': tenant,
                        'beds': beds
                    }
                )

        # Joining date
        error = validate_date_not_future(
            joining_date,
            'Joining date'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # Rent
        error = validate_positive_decimal(
            rent_amount,
            'Rent amount'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # Security deposit
        if not security_deposit:
            security_deposit = '0'

        error = validate_non_negative_decimal(
            security_deposit,
            'Security deposit'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'tenant_edit.html',
                {
                    'tenant': tenant,
                    'beds': beds
                }
            )

        # New bed validation
        new_bed = None

        if new_bed_id:

            new_bed = Bed.objects.filter(
                id=new_bed_id
            ).first()

            if not new_bed:

                messages.error(
                    request,
                    'Invalid bed selected.'
                )

                return render(
                    request,
                    'tenant_edit.html',
                    {
                        'tenant': tenant,
                        'beds': beds
                    }
                )

            if (
                new_bed.id !=
                (old_bed.id if old_bed else None)
                and not new_bed.is_available
            ):

                messages.error(
                    request,
                    'Selected bed is already occupied.'
                )

                return render(
                    request,
                    'tenant_edit.html',
                    {
                        'tenant': tenant,
                        'beds': beds
                    }
                )

            if Tenant.objects.filter(
                bed_id=new_bed.id
            ).exclude(
                id=tenant.id
            ).exists():

                messages.error(
                    request,
                    'This bed is already assigned to another tenant.'
                )

                return render(
                    request,
                    'tenant_edit.html',
                    {
                        'tenant': tenant,
                        'beds': beds
                    }
                )

        tenant.full_name = full_name
        tenant.email = email
        tenant.phone = phone
        tenant.gender = gender
        tenant.date_of_birth = date_of_birth or None
        tenant.address = address
        tenant.bed = new_bed
        tenant.joining_date = joining_date
        tenant.rent_amount = rent_amount
        tenant.security_deposit = security_deposit
        tenant.is_active = True

        tenant.save()

        # Old bed available
        if old_bed and (
            not new_bed
            or old_bed.id != new_bed.id
        ):

            old_bed.is_available = True
            old_bed.save()

        # New bed occupied
        if new_bed:

            new_bed.is_available = False
            new_bed.save()

        messages.success(
            request,
            'Tenant updated successfully!'
        )

        return redirect(
            'tenant_list'
        )

    return render(
        request,
        'tenant_edit.html',
        {
            'tenant': tenant,
            'beds': beds
        }
    )


@login_required
def tenant_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete Tenant.'
        )

        return redirect(
            'tenant_dashboard'
        )

    tenant = Tenant.objects.filter(
        id=pk
    ).first()

    if not tenant:

        messages.error(
            request,
            'Tenant not found.'
        )

        return redirect(
            'tenant_list'
        )

    if request.method == 'POST':

        if tenant.bed:

            bed = tenant.bed
            bed.is_available = True
            bed.save()

        tenant.delete()

        messages.success(
            request,
            'Tenant deleted successfully!'
        )

        return redirect(
            'tenant_list'
        )

    return render(
        request,
        'tenant_delete.html',
        {
            'tenant': tenant
        }
    )


# =========================================================
# PAYMENT MANAGEMENT
# =========================================================

@login_required
def payment_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to view payments.'
        )

        return redirect(
            'tenant_dashboard'
        )

    payments = Payment.objects.select_related(
        'tenant'
    ).order_by(
        '-payment_date'
    )

    return render(
        request,
        'payment_list.html',
        {
            'payments': payments
        }
    )


@login_required
def payment_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add Payment.'
        )

        return redirect(
            'tenant_dashboard'
        )

    tenants = Tenant.objects.filter(
        is_active=True
    ).order_by(
        'full_name'
    )

    if request.method == 'POST':

        tenant_id = request.POST.get(
            'tenant'
        )

        amount = request.POST.get(
            'amount',
            ''
        ).strip()

        payment_method = request.POST.get(
            'payment_method',
            ''
        ).strip()

        status = request.POST.get(
            'status',
            ''
        ).strip()

        transaction_id = request.POST.get(
            'transaction_id',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        if not tenant_id:

            messages.error(
                request,
                'Please select a tenant.'
            )

            return render(
                request,
                'payment_add.html',
                {
                    'tenants': tenants
                }
            )

        tenant = Tenant.objects.filter(
            id=tenant_id,
            is_active=True
        ).first()

        if not tenant:

            messages.error(
                request,
                'Invalid tenant selected.'
            )

            return render(
                request,
                'payment_add.html',
                {
                    'tenants': tenants
                }
            )

        error = validate_positive_decimal(
            amount,
            'Payment amount'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'payment_add.html',
                {
                    'tenants': tenants
                }
            )

        if payment_method not in [
            'Cash',
            'UPI',
            'Card'
        ]:

            messages.error(
                request,
                'Please select a valid payment method.'
            )

            return render(
                request,
                'payment_add.html',
                {
                    'tenants': tenants
                }
            )

        if status not in [
            'Paid',
            'Pending'
        ]:

            messages.error(
                request,
                'Please select a valid payment status.'
            )

            return render(
                request,
                'payment_add.html',
                {
                    'tenants': tenants
                }
            )

        if transaction_id and len(transaction_id) > 100:

            messages.error(
                request,
                'Transaction ID cannot exceed 100 characters.'
            )

            return render(
                request,
                'payment_add.html',
                {
                    'tenants': tenants
                }
            )

        Payment.objects.create(
            tenant=tenant,
            amount=amount,
            payment_method=payment_method,
            status=status,
            transaction_id=transaction_id or None,
            description=description or None
        )

        messages.success(
            request,
            'Payment added successfully!'
        )

        return redirect(
            'payment_list'
        )

    return render(
        request,
        'payment_add.html',
        {
            'tenants': tenants
        }
    )


@login_required
def payment_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit Payment.'
        )

        return redirect(
            'tenant_dashboard'
        )

    payment = Payment.objects.filter(
        id=pk
    ).first()

    if not payment:

        messages.error(
            request,
            'Payment not found.'
        )

        return redirect(
            'payment_list'
        )

    tenants = Tenant.objects.filter(
        is_active=True
    ).order_by(
        'full_name'
    )

    if request.method == 'POST':

        tenant_id = request.POST.get(
            'tenant'
        )

        amount = request.POST.get(
            'amount',
            ''
        ).strip()

        payment_method = request.POST.get(
            'payment_method',
            ''
        ).strip()

        status = request.POST.get(
            'status',
            ''
        ).strip()

        transaction_id = request.POST.get(
            'transaction_id',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        tenant = Tenant.objects.filter(
            id=tenant_id,
            is_active=True
        ).first()

        if not tenant:

            messages.error(
                request,
                'Invalid tenant selected.'
            )

            return render(
                request,
                'payment_edit.html',
                {
                    'payment': payment,
                    'tenants': tenants
                }
            )

        error = validate_positive_decimal(
            amount,
            'Payment amount'
        )

        if error:

            messages.error(
                request,
                error
            )

            return render(
                request,
                'payment_edit.html',
                {
                    'payment': payment,
                    'tenants': tenants
                }
            )

        if payment_method not in [
            'Cash',
            'UPI',
            'Card'
        ]:

            messages.error(
                request,
                'Please select a valid payment method.'
            )

            return render(
                request,
                'payment_edit.html',
                {
                    'payment': payment,
                    'tenants': tenants
                }
            )

        if status not in [
            'Paid',
            'Pending'
        ]:

            messages.error(
                request,
                'Please select a valid payment status.'
            )

            return render(
                request,
                'payment_edit.html',
                {
                    'payment': payment,
                    'tenants': tenants
                }
            )

        if transaction_id and len(transaction_id) > 100:

            messages.error(
                request,
                'Transaction ID cannot exceed 100 characters.'
            )

            return render(
                request,
                'payment_edit.html',
                {
                    'payment': payment,
                    'tenants': tenants
                }
            )

        payment.tenant = tenant
        payment.amount = amount
        payment.payment_method = payment_method
        payment.status = status
        payment.transaction_id = transaction_id or None
        payment.description = description or None

        payment.save()

        messages.success(
            request,
            'Payment updated successfully!'
        )

        return redirect(
            'payment_list'
        )

    return render(
        request,
        'payment_edit.html',
        {
            'payment': payment,
            'tenants': tenants
        }
    )


@login_required
def payment_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete Payment.'
        )

        return redirect(
            'tenant_dashboard'
        )

    payment = Payment.objects.filter(
        id=pk
    ).first()

    if not payment:

        messages.error(
            request,
            'Payment not found.'
        )

        return redirect(
            'payment_list'
        )

    if request.method == 'POST':

        payment.delete()

        messages.success(
            request,
            'Payment deleted successfully!'
        )

        return redirect(
            'payment_list'
        )

    return render(
        request,
        'payment_delete.html',
        {
            'payment': payment
        }
    )


@login_required
def payment_mark_paid(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to verify payments.'
        )

        return redirect(
            'tenant_dashboard'
        )

    payment = Payment.objects.filter(
        pk=pk
    ).first()

    if not payment:

        messages.error(
            request,
            'Payment not found.'
        )

        return redirect(
            'payment_list'
        )

    payment.status = 'Paid'

    payment.save()

    messages.success(
        request,
        'Payment marked as Paid successfully!'
    )

    return redirect(
        'payment_list'
    )


# =========================================================
# PAYMENT RECEIPT
# =========================================================

@login_required
def payment_receipt(request, pk):

    payment = Payment.objects.select_related(
        'tenant'
    ).filter(
        pk=pk,
        tenant__user=request.user
    ).first()

    if not payment:

        messages.error(
            request,
            'Payment receipt not found.'
        )

        return redirect(
            'tenant_dashboard'
        )

    return render(
        request,
        'payment_receipt.html',
        {
            'payment': payment
        }
    )
# =========================================================
# TENANT PAYMENT
# =========================================================

@login_required
def tenant_payment(request):

    tenant = Tenant.objects.filter(
        user=request.user,
        is_active=True
    ).first()

    if not tenant:
        messages.error(
            request,
            'Tenant profile not found.'
        )
        return redirect(
            'tenant_dashboard'
        )

    return render(
        request,
        'tenant_payment.html',
        {
            'tenant': tenant
        }
    )

@login_required
def tenant_make_payment(request):

    tenant = Tenant.objects.filter(
        user=request.user,
        is_active=True
    ).first()

    if not tenant:
        messages.error(
            request,
            'Tenant profile not found.'
        )
        return redirect('tenant_dashboard')

    if request.method != 'POST':
        return redirect('tenant_payment')

    amount = request.POST.get('amount', '').strip()
    payment_method = request.POST.get('payment_method', '').strip()
    utr = request.POST.get('utr', '').strip()

    error = validate_positive_decimal(
        amount,
        'Payment amount'
    )

    if error:
        messages.error(request, error)
        return redirect('tenant_payment')

    if payment_method not in ['Cash', 'UPI', 'Card']:
        messages.error(
            request,
            'Please select a valid payment method.'
        )
        return redirect('tenant_payment')

    # UPI payments require the real UTR/reference number.
    if payment_method == 'UPI':
        if not utr:
            messages.error(
                request,
                'Please enter your UPI transaction reference/UTR.'
            )
            return redirect('tenant_payment')

        if len(utr) > 100:
            messages.error(
                request,
                'UTR cannot exceed 100 characters.'
            )
            return redirect('tenant_payment')

        payment = Payment.objects.create(
            tenant=tenant,
            amount=amount,
            payment_method='UPI',
            status='Pending',
            transaction_id=utr,
            description='UPI QR payment - awaiting admin verification'
        )

        messages.success(
            request,
            'Payment details submitted. Your payment is pending admin verification.'
        )

    else:
        # Cash/Card entries retain the existing behavior.
        payment = Payment.objects.create(
            tenant=tenant,
            amount=amount,
            payment_method=payment_method,
            status='Paid',
            description=f'{payment_method} payment'
        )

    return render(
        request,
        'payment_success.html',
        {
            'payment': payment
        }
    )
# =========================================================
# COMPLAINT MANAGEMENT
# =========================================================

def complaint_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to view complaints.'
        )

        return redirect(
            'tenant_dashboard'
        )

    complaints = Complaint.objects.select_related(
        'tenant'
    ).order_by(
        '-created_at'
    )

    return render(
        request,
        'complaint_list.html',
        {
            'complaints': complaints
        }
    )


@login_required
def complaint_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add Complaint.'
        )

        return redirect(
            'tenant_dashboard'
        )

    tenants = Tenant.objects.filter(
        is_active=True
    ).order_by(
        'full_name'
    )

    if request.method == 'POST':

        tenant_id = request.POST.get(
            'tenant'
        )

        subject = request.POST.get(
            'subject',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        priority = request.POST.get(
            'priority',
            ''
        ).strip()

        status = request.POST.get(
            'status',
            ''
        ).strip()

        tenant = Tenant.objects.filter(
            id=tenant_id,
            is_active=True
        ).first()

        if not tenant:

            messages.error(
                request,
                'Please select a valid tenant.'
            )

            return render(
                request,
                'complaint_add.html',
                {
                    'tenants': tenants
                }
            )

        if not subject:

            messages.error(
                request,
                'Complaint subject is required.'
            )

            return render(
                request,
                'complaint_add.html',
                {
                    'tenants': tenants
                }
            )

        if len(subject) > 200:

            messages.error(
                request,
                'Complaint subject cannot exceed 200 characters.'
            )

            return render(
                request,
                'complaint_add.html',
                {
                    'tenants': tenants
                }
            )

        if not description:

            messages.error(
                request,
                'Complaint description is required.'
            )

            return render(
                request,
                'complaint_add.html',
                {
                    'tenants': tenants
                }
            )

        if priority not in [
            'Low',
            'Medium',
            'High'
        ]:

            messages.error(
                request,
                'Please select a valid priority.'
            )

            return render(
                request,
                'complaint_add.html',
                {
                    'tenants': tenants
                }
            )

        if status not in [
            'Pending',
            'In Progress',
            'Resolved'
        ]:

            messages.error(
                request,
                'Please select a valid complaint status.'
            )

            return render(
                request,
                'complaint_add.html',
                {
                    'tenants': tenants
                }
            )

        Complaint.objects.create(
            tenant=tenant,
            subject=subject,
            description=description,
            priority=priority,
            status=status
        )

        messages.success(
            request,
            'Complaint added successfully!'
        )

        return redirect(
            'complaint_list'
        )

    return render(
        request,
        'complaint_add.html',
        {
            'tenants': tenants
        }
    )


@login_required
def complaint_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit complaints.'
        )

        return redirect(
            'tenant_dashboard'
        )

    complaint = Complaint.objects.filter(
        pk=pk
    ).select_related(
        'tenant'
    ).first()

    if not complaint:

        messages.error(
            request,
            'Complaint not found.'
        )

        return redirect(
            'complaint_list'
        )

    if request.method == 'POST':

        subject = request.POST.get(
            'subject',
            ''
        ).strip()

        description = request.POST.get(
            'description',
            ''
        ).strip()

        priority = request.POST.get(
            'priority',
            ''
        ).strip()

        status = request.POST.get(
            'status',
            ''
        ).strip()

        if not subject:

            messages.error(
                request,
                'Complaint subject is required.'
            )

            return redirect(
                'complaint_edit',
                pk=pk
            )

        if len(subject) > 200:

            messages.error(
                request,
                'Complaint subject cannot exceed 200 characters.'
            )

            return redirect(
                'complaint_edit',
                pk=pk
            )

        if not description:

            messages.error(
                request,
                'Complaint description is required.'
            )

            return redirect(
                'complaint_edit',
                pk=pk
            )

        if priority not in [
            'Low',
            'Medium',
            'High'
        ]:

            messages.error(
                request,
                'Please select a valid priority.'
            )

            return redirect(
                'complaint_edit',
                pk=pk
            )

        if status not in [
            'Pending',
            'In Progress',
            'Resolved'
        ]:

            messages.error(
                request,
                'Please select a valid complaint status.'
            )

            return redirect(
                'complaint_edit',
                pk=pk
            )

        complaint.subject = subject
        complaint.description = description
        complaint.priority = priority
        complaint.status = status

        complaint.save()

        messages.success(
            request,
            'Complaint updated successfully!'
        )

        return redirect(
            'complaint_list'
        )

    return render(
        request,
        'complaint_edit.html',
        {
            'complaint': complaint
        }
    )


@login_required
def complaint_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete Complaint.'
        )

        return redirect(
            'tenant_dashboard'
        )

    complaint = Complaint.objects.filter(
        id=pk
    ).first()

    if not complaint:

        messages.error(
            request,
            'Complaint not found.'
        )

        return redirect(
            'complaint_list'
        )

    if request.method == 'POST':

        complaint.delete()

        messages.success(
            request,
            'Complaint deleted successfully!'
        )

        return redirect(
            'complaint_list'
        )

    return render(
        request,
        'complaint_delete.html',
        {
            'complaint': complaint
        }
    )


# =========================================================
# NOTICE MANAGEMENT
# =========================================================

@login_required
def notice_list(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to view notices.'
        )

        return redirect(
            'tenant_dashboard'
        )

    notices = Notice.objects.order_by(
        '-created_at'
    )

    return render(
        request,
        'notice_list.html',
        {
            'notices': notices
        }
    )


@login_required
def notice_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add notices.'
        )

        return redirect(
            'tenant_dashboard'
        )

    if request.method == 'POST':

        title = request.POST.get(
            'title',
            ''
        ).strip()

        message = request.POST.get(
            'message',
            ''
        ).strip()

        is_active = (
            request.POST.get(
                'is_active'
            ) == 'on'
        )

        if not title:

            messages.error(
                request,
                'Notice title is required.'
            )

            return redirect(
                'notice_add'
            )

        if len(title) > 200:

            messages.error(
                request,
                'Notice title cannot exceed 200 characters.'
            )

            return redirect(
                'notice_add'
            )

        if not message:

            messages.error(
                request,
                'Notice message is required.'
            )

            return redirect(
                'notice_add'
            )

        Notice.objects.create(
            title=title,
            message=message,
            is_active=is_active
        )

        messages.success(
            request,
            'Notice created successfully!'
        )

        return redirect(
            'notice_list'
        )

    return render(
        request,
        'notice_add.html'
    )


@login_required
def notice_edit(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to edit notices.'
        )

        return redirect(
            'tenant_dashboard'
        )

    notice = Notice.objects.filter(
        pk=pk
    ).first()

    if not notice:

        messages.error(
            request,
            'Notice not found.'
        )

        return redirect(
            'notice_list'
        )

    if request.method == 'POST':

        title = request.POST.get(
            'title',
            ''
        ).strip()

        message = request.POST.get(
            'message',
            ''
        ).strip()

        is_active = (
            request.POST.get(
                'is_active'
            ) == 'on'
        )

        if not title:

            messages.error(
                request,
                'Notice title is required.'
            )

            return redirect(
                'notice_edit',
                pk=pk
            )

        if len(title) > 200:

            messages.error(
                request,
                'Notice title cannot exceed 200 characters.'
            )

            return redirect(
                'notice_edit',
                pk=pk
            )

        if not message:

            messages.error(
                request,
                'Notice message is required.'
            )

            return redirect(
                'notice_edit',
                pk=pk
            )

        notice.title = title
        notice.message = message
        notice.is_active = is_active

        notice.save()

        messages.success(
            request,
            'Notice updated successfully!'
        )

        return redirect(
            'notice_list'
        )

    return render(
        request,
        'notice_edit.html',
        {
            'notice': notice
        }
    )


@login_required
def notice_delete(request, pk):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to delete Notice.'
        )

        return redirect(
            'tenant_dashboard'
        )

    notice = Notice.objects.filter(
        id=pk
    ).first()

    if not notice:

        messages.error(
            request,
            'Notice not found.'
        )

        return redirect(
            'notice_list'
        )

    if request.method == 'POST':

        notice.delete()

        messages.success(
            request,
            'Notice deleted successfully!'
        )

        return redirect(
            'notice_list'
        )

    return render(
        request,
        'notice_delete.html',
        {
            'notice': notice
        }
    )


# =========================================================
# TENANT CHECK-IN
# =========================================================

@login_required
def tenant_check_in(request):

    tenant = Tenant.objects.filter(
        user=request.user
    ).first()

    if not tenant:

        messages.error(
            request,
            'Tenant profile not found.'
        )

        return redirect(
            'tenant_dashboard'
        )

    today = timezone.localdate()

    attendance, created = Attendance.objects.get_or_create(
        tenant=tenant,
        date=today,
        defaults={
            'check_in': timezone.now(),
            'status': 'Present'
        }
    )

    if not created and attendance.check_in is None:

        attendance.check_in = timezone.now()
        attendance.status = 'Present'

        attendance.save()

        messages.success(
            request,
            'Check-In successful!'
        )

    elif not created:

        messages.info(
            request,
            'You have already checked in today.'
        )

    else:

        messages.success(
            request,
            'Check-In successful!'
        )

    return redirect(
        'tenant_dashboard'
    )


# =========================================================
# TENANT CHECK-OUT
# =========================================================

@login_required
def tenant_check_out(request):

    tenant = Tenant.objects.filter(
        user=request.user
    ).first()

    if not tenant:

        messages.error(
            request,
            'Tenant profile not found.'
        )

        return redirect(
            'tenant_dashboard'
        )

    today = timezone.localdate()

    attendance = Attendance.objects.filter(
        tenant=tenant,
        date=today
    ).first()

    if not attendance:

        messages.error(
            request,
            'Please Check-In first.'
        )

        return redirect(
            'tenant_dashboard'
        )

    if attendance.check_out:

        messages.info(
            request,
            'You have already checked out today.'
        )

    else:

        attendance.check_out = timezone.now()
        attendance.save()

        messages.success(
            request,
            'Check-Out successful!'
        )

    return redirect(
        'tenant_dashboard'
    )


# =========================================================
# TENANT ATTENDANCE HISTORY
# =========================================================

@login_required
def tenant_attendance_history(request):

    tenant = Tenant.objects.filter(
        user=request.user
    ).first()

    if not tenant:

        messages.error(
            request,
            'Tenant profile not found.'
        )

        return redirect(
            'tenant_dashboard'
        )

    attendance_records = Attendance.objects.filter(
        tenant=tenant
    ).order_by(
        '-date',
        '-check_in'
    )

    return render(
        request,
        'tenant_attendance_history.html',
        {
            'tenant': tenant,
            'attendance_records': attendance_records,
        }
    )


# =========================================================
# ADMIN MANUAL ATTENDANCE
# =========================================================

@login_required
def attendance_add(request):

    if not request.user.is_staff:

        messages.error(
            request,
            'You are not authorized to add attendance.'
        )

        return redirect(
            'tenant_dashboard'
        )

    from datetime import datetime

    tenants = Tenant.objects.filter(
        is_active=True
    ).order_by(
        'full_name'
    )

    if request.method == 'POST':

        tenant_id = request.POST.get(
            'tenant',
            ''
        ).strip()

        attendance_date = request.POST.get(
            'date',
            ''
        ).strip()

        check_in = request.POST.get(
            'check_in',
            ''
        ).strip()

        check_out = request.POST.get(
            'check_out',
            ''
        ).strip()

        status = request.POST.get(
            'status',
            ''
        ).strip()

        # =====================================================
        # REQUIRED VALIDATION
        # =====================================================

        if not tenant_id:

            messages.error(
                request,
                'Please select a tenant.'
            )

            return redirect(
                'attendance_add'
            )

        if not attendance_date:

            messages.error(
                request,
                'Date is required.'
            )

            return redirect(
                'attendance_add'
            )

        if not status:

            messages.error(
                request,
                'Status is required.'
            )

            return redirect(
                'attendance_add'
            )

        # =====================================================
        # TENANT VALIDATION
        # =====================================================

        tenant = Tenant.objects.filter(
            id=tenant_id,
            is_active=True
        ).first()

        if not tenant:

            messages.error(
                request,
                'Invalid tenant selected.'
            )

            return redirect(
                'attendance_add'
            )

        # =====================================================
        # DATE VALIDATION
        # =====================================================

        try:

            attendance_date_obj = date.fromisoformat(
                attendance_date
            )

        except ValueError:

            messages.error(
                request,
                'Please enter a valid attendance date.'
            )

            return redirect(
                'attendance_add'
            )

        if attendance_date_obj > date.today():

            messages.error(
                request,
                'Attendance date cannot be in the future.'
            )

            return redirect(
                'attendance_add'
            )

        # =====================================================
        # STATUS VALIDATION
        # =====================================================

        if status not in [
            'Present',
            'Absent'
        ]:

            messages.error(
                request,
                'Please select a valid attendance status.'
            )

            return redirect(
                'attendance_add'
            )

        # =====================================================
        # DUPLICATE ATTENDANCE
        # =====================================================

        existing_attendance = Attendance.objects.filter(
            tenant=tenant,
            date=attendance_date_obj
        ).first()

        if existing_attendance:

            messages.error(
                request,
                'Attendance for this tenant and date already exists.'
            )

            return redirect(
                'attendance_add'
            )

        # =====================================================
        # PARSE CHECK-IN
        # =====================================================

        check_in_datetime = None

        if check_in:

            try:

                check_in_datetime = datetime.strptime(
                    check_in,
                    '%Y-%m-%dT%H:%M'
                )

            except ValueError:

                messages.error(
                    request,
                    'Please enter a valid Check-In date and time.'
                )

                return redirect(
                    'attendance_add'
                )

        # =====================================================
        # PARSE CHECK-OUT
        # =====================================================

        check_out_datetime = None

        if check_out:

            try:

                check_out_datetime = datetime.strptime(
                    check_out,
                    '%Y-%m-%dT%H:%M'
                )

            except ValueError:

                messages.error(
                    request,
                    'Please enter a valid Check-Out date and time.'
                )

                return redirect(
                    'attendance_add'
                )

        # =====================================================
        # CHECK-OUT MUST BE AFTER CHECK-IN
        # =====================================================

        if (
            check_in_datetime
            and check_out_datetime
            and check_out_datetime <= check_in_datetime
        ):

            messages.error(
                request,
                'Check-Out time must be after Check-In time.'
            )

            return redirect(
                'attendance_add'
            )

        # =====================================================
        # ABSENT VALIDATION
        # =====================================================

        if status == 'Absent':

            if check_in_datetime or check_out_datetime:

                messages.error(
                    request,
                    'Absent attendance should not have Check-In or Check-Out time.'
                )

                return redirect(
                    'attendance_add'
                )

        # =====================================================
        # CREATE ATTENDANCE
        # =====================================================

        attendance = Attendance(
            tenant=tenant,
            date=attendance_date_obj,
            status=status,
            check_in=check_in_datetime,
            check_out=check_out_datetime
        )

        attendance.save()

        messages.success(
            request,
            'Attendance added successfully!'
        )

        return redirect(
            'admin_dashboard'
        )

    return render(
        request,
        'attendance_add.html',
        {
            'tenants': tenants
        }
    )


# =========================================================
# PDF EXPORT HELPERS & VIEWS
# =========================================================


def _fmt_dt(value):
    if not value:
        return '-'
    return timezone.localtime(value).strftime('%d %b %Y, %I:%M %p')


def _fmt_date(value):
    if not value:
        return '-'
    return value.strftime('%d %b %Y')


def _require_staff_or_redirect(request, message):
    if request.user.is_staff:
        return None
    messages.error(request, message)
    return redirect('tenant_dashboard')


def _pg_table_data():
    pgs = PG.objects.prefetch_related('rooms').order_by('-created_at')
    headers = ['PG Name', 'City', 'Address', 'Contact', 'Email', 'Rooms', 'Description']
    col_ratios = [1.4, 1.0, 2.0, 1.1, 1.5, 0.7, 2.0]
    rows = [
        [
            pg.name,
            pg.city,
            pg.address,
            pg.contact_number,
            pg.email or '-',
            pg.rooms.count(),
            pg.description or '-',
        ]
        for pg in pgs
    ]
    return pgs, headers, rows, col_ratios


def _room_table_data():
    rooms = Room.objects.select_related('pg').order_by('pg__name', 'room_number')
    headers = ['PG Name', 'Room No', 'Floor', 'Room Type', 'Total Beds', 'Available Beds']
    col_ratios = [1.8, 1.0, 0.8, 1.1, 1.0, 1.1]
    rows = [
        [
            room.pg.name,
            room.room_number,
            room.floor,
            room.room_type,
            room.total_beds,
            room.available_beds,
        ]
        for room in rooms
    ]
    return rooms, headers, rows, col_ratios


def _bed_table_data():
    beds = Bed.objects.select_related('room__pg', 'tenant').order_by(
        'room__pg__name', 'room__room_number', 'bed_number'
    )
    headers = ['PG Name', 'Room No', 'Bed No', 'Status', 'Assigned Tenant']
    col_ratios = [1.8, 1.0, 1.0, 1.1, 1.8]
    rows = []
    for bed in beds:
        assigned = getattr(bed, 'tenant', None)
        rows.append([
            bed.room.pg.name,
            bed.room.room_number,
            bed.bed_number,
            'Available' if bed.is_available else 'Occupied',
            assigned.full_name if assigned else '-',
        ])
    return beds, headers, rows, col_ratios


def _tenant_table_data():
    tenants = Tenant.objects.select_related(
        'user', 'bed__room__pg'
    ).order_by('-created_at')
    headers = [
        'Full Name', 'Username', 'Email', 'Phone', 'Gender / DOB',
        'Address', 'PG / Room / Bed', 'Joining Date', 'Rent / Deposit', 'Status'
    ]
    col_ratios = [1.3, 1.0, 1.6, 1.0, 1.1, 1.6, 1.6, 1.0, 1.2, 0.8]
    rows = []
    for t in tenants:
        if t.bed:
            allocation = (
                f"{t.bed.room.pg.name} | "
                f"Room {t.bed.room.room_number} | "
                f"Bed {t.bed.bed_number}"
            )
        else:
            allocation = 'Not Assigned'
        gender_dob = f"{t.gender} / {_fmt_date(t.date_of_birth)}"
        rent_info = f"Rs. {t.rent_amount} / Rs. {t.security_deposit}"
        rows.append([
            t.full_name,
            t.user.username if t.user else '-',
            t.email,
            t.phone,
            gender_dob,
            t.address,
            allocation,
            _fmt_date(t.joining_date),
            rent_info,
            'Active' if t.is_active else 'Inactive',
        ])
    return tenants, headers, rows, col_ratios


def _payment_table_data(queryset=None):
    payments = queryset if queryset is not None else Payment.objects.select_related('tenant').order_by('-payment_date', '-id')
    headers = ['Transaction ID', 'Tenant', 'Amount', 'Method', 'Status', 'Date', 'Description']
    col_ratios = [1.5, 1.5, 1.0, 0.9, 0.9, 1.1, 1.8]
    rows = [
        [
            p.transaction_id or '-',
            p.tenant.full_name,
            f"Rs. {p.amount}",
            p.payment_method,
            p.status,
            _fmt_date(p.payment_date),
            p.description or '-',
        ]
        for p in payments
    ]
    return payments, headers, rows, col_ratios


def _complaint_table_data(queryset=None):
    complaints = queryset if queryset is not None else Complaint.objects.select_related('tenant').order_by('-created_at')
    headers = ['Tenant', 'Subject', 'Description', 'Priority', 'Status', 'Created', 'Resolved']
    col_ratios = [1.3, 1.5, 2.2, 0.9, 1.0, 1.2, 1.2]
    rows = [
        [
            c.tenant.full_name,
            c.subject,
            c.description,
            c.priority,
            c.status,
            _fmt_dt(c.created_at),
            _fmt_dt(c.resolved_at),
        ]
        for c in complaints
    ]
    return complaints, headers, rows, col_ratios


def _notice_table_data(queryset=None):
    notices = queryset if queryset is not None else Notice.objects.all().order_by('-created_at')
    headers = ['Title', 'Message', 'Status', 'Created At']
    col_ratios = [1.8, 3.5, 0.9, 1.4]
    rows = [
        [
            n.title,
            n.message,
            'Active' if n.is_active else 'Inactive',
            _fmt_dt(n.created_at),
        ]
        for n in notices
    ]
    return notices, headers, rows, col_ratios


def _attendance_table_data(queryset=None):
    records = queryset if queryset is not None else Attendance.objects.select_related('tenant').order_by('-date', 'tenant__full_name')
    headers = ['Tenant', 'Date', 'Check-In', 'Check-Out', 'Status']
    col_ratios = [2.0, 1.2, 1.5, 1.5, 1.0]
    rows = [
        [
            r.tenant.full_name,
            _fmt_date(r.date),
            _fmt_dt(r.check_in),
            _fmt_dt(r.check_out),
            r.status,
        ]
        for r in records
    ]
    return records, headers, rows, col_ratios


def _tenant_kv_sections(tenant, user):
    user_pairs = [
        ('Full Name', tenant.full_name),
        ('Username', user.username),
        ('Email', tenant.email),
        ('Phone', tenant.phone),
        ('Gender', tenant.gender),
        ('Date of Birth', _fmt_date(tenant.date_of_birth)),
        ('Address', tenant.address),
        ('Joining Date', _fmt_date(tenant.joining_date)),
        ('Account Status', 'Active' if tenant.is_active else 'Inactive'),
    ]
    rent_pairs = [
        ('Monthly Rent', f"Rs. {tenant.rent_amount}"),
        ('Security Deposit', f"Rs. {tenant.security_deposit}"),
    ]
    if tenant.bed and tenant.bed.room and tenant.bed.room.pg:
        pg = tenant.bed.room.pg
        pg_pairs = [
            ('PG Name', pg.name),
            ('City', pg.city),
            ('PG Address', pg.address),
            ('Contact Number', pg.contact_number),
            ('PG Email', pg.email or '-'),
            ('Description', pg.description or '-'),
            ('Room Number', tenant.bed.room.room_number),
            ('Floor', tenant.bed.room.floor),
            ('Room Type', tenant.bed.room.room_type),
            ('Bed Number', tenant.bed.bed_number),
        ]
    else:
        pg_pairs = [
            ('Allocation Status', 'No PG / Room / Bed assigned yet'),
        ]
    return [
        {'kind': 'kv', 'title': 'User Information', 'pairs': user_pairs},
        {'kind': 'kv', 'title': 'PG & Room Details', 'pairs': pg_pairs},
        {'kind': 'kv', 'title': 'Rent & Security Details', 'pairs': rent_pairs},
    ]


@login_required
def admin_dashboard_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Admin reports.')
    if denied:
        return denied

    today = timezone.localdate()
    active_tenants = Tenant.objects.filter(is_active=True)
    today_attendance = Attendance.objects.filter(date=today).select_related('tenant').order_by('tenant__full_name')
    marked_ids = today_attendance.values_list('tenant_id', flat=True)
    absent_tenants = active_tenants.exclude(id__in=marked_ids).order_by('full_name')

    _, att_headers, att_rows, att_ratios = _attendance_table_data(today_attendance)
    absent_rows = [
        [t.full_name, t.phone, t.email, 'Not Marked']
        for t in absent_tenants
    ]

    return build_multi_section_pdf(
        filename=f"admin_dashboard_{today.isoformat()}.pdf",
        title="Admin Dashboard & Today's Attendance Report",
        subtitle=f"Daily operations report for {_fmt_date(today)}",
        summary_items=[
            ('Active Tenants', active_tenants.count()),
            ('Present Today', today_attendance.filter(status='Present').count()),
            ('Checked In', today_attendance.filter(check_in__isnull=False).count()),
            ('Not Marked', absent_tenants.count()),
        ],
        sections=[
            {
                'kind': 'table',
                'title': "Today's Attendance Records",
                'headers': att_headers,
                'rows': att_rows,
                'col_ratios': att_ratios,
            },
            {
                'kind': 'table',
                'title': 'Active Tenants Not Marked Today',
                'headers': ['Full Name', 'Phone', 'Email', 'Status'],
                'rows': absent_rows,
                'col_ratios': [2.0, 1.3, 2.2, 1.2],
            },
        ],
    )


@login_required
def pg_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download PG Details.')
    if denied:
        return denied

    pgs, headers, rows, col_ratios = _pg_table_data()
    return build_list_pdf(
        filename='pg_details_report.pdf',
        title='PG Details Report',
        subtitle='Complete directory of Paying Guest properties stored on localhost',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total PGs', len(rows)),
            ('Cities', pgs.values('city').distinct().count()),
        ],
        landscape_mode=True,
        section_title='PG Properties',
    )


@login_required
def room_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Room Details.')
    if denied:
        return denied

    rooms, headers, rows, col_ratios = _room_table_data()
    total_beds = sum(r.total_beds for r in rooms)
    avail_beds = sum(r.available_beds for r in rooms)
    return build_list_pdf(
        filename='rooms_report.pdf',
        title='Room Management Report',
        subtitle='All rooms, floors, types, and bed capacities',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Rooms', len(rows)),
            ('Total Beds', total_beds),
            ('Available Beds', avail_beds),
        ],
        section_title='Rooms List',
    )


@login_required
def bed_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Bed Details.')
    if denied:
        return denied

    beds, headers, rows, col_ratios = _bed_table_data()
    available = sum(1 for b in beds if b.is_available)
    return build_list_pdf(
        filename='beds_report.pdf',
        title='Bed Management Report',
        subtitle='Bed allocations and availability across all PGs',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Beds', len(rows)),
            ('Available', available),
            ('Occupied', len(rows) - available),
        ],
        section_title='Beds List',
    )


@login_required
def tenant_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download User/Tenant Information.')
    if denied:
        return denied

    tenants, headers, rows, col_ratios = _tenant_table_data()
    active_count = sum(1 for t in tenants if t.is_active)
    return build_list_pdf(
        filename='tenants_user_information_report.pdf',
        title='User & Tenant Information Report',
        subtitle='Complete tenant profiles, contact details, room allocations, and rent details',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Tenants', len(rows)),
            ('Active', active_count),
            ('Inactive', len(rows) - active_count),
        ],
        landscape_mode=True,
        section_title='Registered Tenants & User Information',
    )


@login_required
def payment_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Payment Reports.')
    if denied:
        return denied

    payments, headers, rows, col_ratios = _payment_table_data()
    paid_total = sum(p.amount for p in payments if p.status == 'Paid')
    pending_count = sum(1 for p in payments if p.status != 'Paid')
    return build_list_pdf(
        filename='payments_report.pdf',
        title='Payment Management Report',
        subtitle='All recorded rent payments and transaction history',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Payments', len(rows)),
            ('Total Paid Amount', f"Rs. {paid_total}"),
            ('Pending Count', pending_count),
        ],
        landscape_mode=True,
        section_title='Payment Transactions',
    )


@login_required
def complaint_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Complaint Reports.')
    if denied:
        return denied

    complaints, headers, rows, col_ratios = _complaint_table_data()
    resolved = sum(1 for c in complaints if c.status == 'Resolved')
    return build_list_pdf(
        filename='complaints_report.pdf',
        title='Complaint Management Report',
        subtitle='Tenant complaints, priorities, and resolution statuses',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Complaints', len(rows)),
            ('Resolved', resolved),
            ('Open', len(rows) - resolved),
        ],
        landscape_mode=True,
        section_title='Complaints Log',
    )


@login_required
def notice_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Notices.')
    if denied:
        return denied

    notices, headers, rows, col_ratios = _notice_table_data()
    active = sum(1 for n in notices if n.is_active)
    return build_list_pdf(
        filename='notices_report.pdf',
        title='Notices & Announcements Report',
        subtitle='All PG notices and announcements',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Notices', len(rows)),
            ('Active Notices', active),
        ],
        section_title='Notices List',
    )


@login_required
def attendance_list_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download Attendance Reports.')
    if denied:
        return denied

    records, headers, rows, col_ratios = _attendance_table_data()
    present = sum(1 for r in records if r.status == 'Present')
    return build_list_pdf(
        filename='attendance_report.pdf',
        title='Attendance History Report',
        subtitle='Complete daily tenant check-in and check-out attendance log',
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Records', len(rows)),
            ('Present', present),
            ('Absent', len(rows) - present),
        ],
        section_title='Attendance Records',
    )


@login_required
def all_data_pdf(request):
    denied = _require_staff_or_redirect(request, 'You are not authorized to download the full system backup PDF.')
    if denied:
        return denied

    pgs, pg_h, pg_r, pg_c = _pg_table_data()
    rooms, rm_h, rm_r, rm_c = _room_table_data()
    beds, bd_h, bd_r, bd_c = _bed_table_data()
    tenants, tn_h, tn_r, tn_c = _tenant_table_data()
    payments, py_h, py_r, py_c = _payment_table_data()
    complaints, cp_h, cp_r, cp_c = _complaint_table_data()
    notices, nt_h, nt_r, nt_c = _notice_table_data()
    attendance, at_h, at_r, at_c = _attendance_table_data()

    return build_multi_section_pdf(
        filename='pg_management_complete_data.pdf',
        title='PG Management System - Complete Database PDF',
        subtitle='All PG Details, Rooms, Beds, User/Tenant Info, Payments, Complaints, Notices, and Attendance',
        summary_items=[
            ('PGs', pgs.count()),
            ('Rooms / Beds', f"{rooms.count()} / {beds.count()}"),
            ('Tenants', tenants.count()),
            ('Payments', payments.count()),
        ],
        landscape_mode=True,
        sections=[
            {'kind': 'table', 'title': '1. PG Details', 'headers': pg_h, 'rows': pg_r, 'col_ratios': pg_c},
            {'kind': 'table', 'title': '2. Rooms', 'headers': rm_h, 'rows': rm_r, 'col_ratios': rm_c},
            {'kind': 'table', 'title': '3. Beds', 'headers': bd_h, 'rows': bd_r, 'col_ratios': bd_c},
            {'kind': 'table', 'title': '4. User & Tenant Information', 'headers': tn_h, 'rows': tn_r, 'col_ratios': tn_c},
            {'kind': 'table', 'title': '5. Payments', 'headers': py_h, 'rows': py_r, 'col_ratios': py_c},
            {'kind': 'table', 'title': '6. Complaints', 'headers': cp_h, 'rows': cp_r, 'col_ratios': cp_c},
            {'kind': 'table', 'title': '7. Notices', 'headers': nt_h, 'rows': nt_r, 'col_ratios': nt_c},
            {'kind': 'table', 'title': '8. Attendance Records', 'headers': at_h, 'rows': at_r, 'col_ratios': at_c},
        ],
    )


@login_required
def tenant_profile_pdf(request):
    tenant = Tenant.objects.filter(user=request.user).select_related(
        'user', 'bed__room__pg'
    ).first()
    if not tenant:
        messages.error(request, 'Tenant profile not found.')
        return redirect('tenant_dashboard')

    return build_multi_section_pdf(
        filename='my_user_information_and_pg_details.pdf',
        title='My User Information & PG Details',
        subtitle=f"Personal profile and accommodation details for {tenant.full_name}",
        summary_items=[
            ('Tenant', tenant.full_name),
            ('Monthly Rent', f"Rs. {tenant.rent_amount}"),
            ('Security Deposit', f"Rs. {tenant.security_deposit}"),
            ('Status', 'Active' if tenant.is_active else 'Inactive'),
        ],
        sections=_tenant_kv_sections(tenant, request.user),
    )


@login_required
def tenant_dashboard_pdf(request):
    tenant = Tenant.objects.filter(user=request.user).select_related(
        'user', 'bed__room__pg'
    ).first()
    if not tenant:
        messages.error(request, 'Tenant profile not found.')
        return redirect('tenant_dashboard')

    payments_qs = Payment.objects.filter(tenant=tenant).order_by('-payment_date', '-id')
    complaints_qs = Complaint.objects.filter(tenant=tenant).order_by('-created_at')
    attendance_qs = Attendance.objects.filter(tenant=tenant).order_by('-date')
    notices_qs = Notice.objects.filter(is_active=True).order_by('-created_at')

    _, py_h, py_r, py_c = _payment_table_data(payments_qs)
    _, cp_h, cp_r, cp_c = _complaint_table_data(complaints_qs)
    _, at_h, at_r, at_c = _attendance_table_data(attendance_qs)
    _, nt_h, nt_r, nt_c = _notice_table_data(notices_qs)

    sections = _tenant_kv_sections(tenant, request.user) + [
        {'kind': 'table', 'title': 'Payment History', 'headers': py_h, 'rows': py_r, 'col_ratios': py_c},
        {'kind': 'table', 'title': 'My Complaints', 'headers': cp_h, 'rows': cp_r, 'col_ratios': cp_c},
        {'kind': 'table', 'title': 'Attendance History', 'headers': at_h, 'rows': at_r, 'col_ratios': at_c},
        {'kind': 'table', 'title': 'Active Notices', 'headers': nt_h, 'rows': nt_r, 'col_ratios': nt_c},
    ]

    return build_multi_section_pdf(
        filename='my_pg_dashboard_summary.pdf',
        title='My Complete PG Summary',
        subtitle=f"User Information, PG Details, Payments, Complaints, Attendance & Notices for {tenant.full_name}",
        summary_items=[
            ('Payments', payments_qs.count()),
            ('Complaints', complaints_qs.count()),
            ('Attendance Days', attendance_qs.count()),
            ('Active Notices', notices_qs.count()),
        ],
        sections=sections,
    )


@login_required
def tenant_payments_pdf(request):
    tenant = Tenant.objects.filter(user=request.user).first()
    if not tenant:
        messages.error(request, 'Tenant profile not found.')
        return redirect('tenant_dashboard')

    payments_qs = Payment.objects.filter(tenant=tenant).order_by('-payment_date', '-id')
    payments, headers, rows, col_ratios = _payment_table_data(payments_qs)
    paid_total = sum(p.amount for p in payments if p.status == 'Paid')

    return build_list_pdf(
        filename='my_payment_history.pdf',
        title='My Payment History',
        subtitle=f"Rent payment transactions for {tenant.full_name}",
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Transactions', len(rows)),
            ('Total Paid', f"Rs. {paid_total}"),
            ('Monthly Rent', f"Rs. {tenant.rent_amount}"),
        ],
        section_title='Payment Transactions',
    )


@login_required
def tenant_attendance_pdf(request):
    tenant = Tenant.objects.filter(user=request.user).first()
    if not tenant:
        messages.error(request, 'Tenant profile not found.')
        return redirect('tenant_dashboard')

    attendance_qs = Attendance.objects.filter(tenant=tenant).order_by('-date')
    records, headers, rows, col_ratios = _attendance_table_data(attendance_qs)
    present_count = sum(1 for r in records if r.status == 'Present')

    return build_list_pdf(
        filename='my_attendance_history.pdf',
        title='My Attendance History',
        subtitle=f"Check-in and check-out records for {tenant.full_name}",
        headers=headers,
        rows=rows,
        col_ratios=col_ratios,
        summary_items=[
            ('Total Days', len(rows)),
            ('Present', present_count),
            ('Absent', len(rows) - present_count),
        ],
        section_title='Attendance Log',
    )


@login_required
def payment_receipt_pdf(request, pk):
    qs = Payment.objects.select_related('tenant__bed__room__pg', 'tenant__user')
    if request.user.is_staff:
        payment = qs.filter(pk=pk).first()
    else:
        payment = qs.filter(pk=pk, tenant__user=request.user).first()

    if not payment:
        messages.error(request, 'Payment receipt not found.')
        return redirect('payment_list' if request.user.is_staff else 'tenant_dashboard')

    tenant = payment.tenant
    if tenant.bed and tenant.bed.room and tenant.bed.room.pg:
        pg_info = (
            f"{tenant.bed.room.pg.name} - "
            f"Room {tenant.bed.room.room_number}, Bed {tenant.bed.bed_number}"
        )
    else:
        pg_info = 'Not Assigned'

    txn = payment.transaction_id or f"PAY-{payment.pk}"
    return build_multi_section_pdf(
        filename=f"payment_receipt_{txn}.pdf",
        title='Official Payment Receipt',
        subtitle='Paying Guest Management System - Computer Generated Receipt',
        summary_items=[
            ('Transaction ID', txn),
            ('Amount', f"Rs. {payment.amount}"),
            ('Method', payment.payment_method),
            ('Status', payment.status),
        ],
        sections=[
            {
                'kind': 'kv',
                'title': 'Receipt & Payment Details',
                'pairs': [
                    ('Transaction ID', txn),
                    ('Payment Date', _fmt_date(payment.payment_date)),
                    ('Amount Paid', f"Rs. {payment.amount}"),
                    ('Payment Method', payment.payment_method),
                    ('Status', payment.status),
                    ('Description', payment.description or 'Monthly PG Rent Payment'),
                ],
            },
            {
                'kind': 'kv',
                'title': 'Tenant & PG Details',
                'pairs': [
                    ('Tenant Name', tenant.full_name),
                    ('Email', tenant.email),
                    ('Phone', tenant.phone),
                    ('PG / Room / Bed', pg_info),
                ],
            },
        ],
    )


def download_android_app(request):
    """Serve the compiled PG Management Android APK for direct download."""
    apk_path = Path(settings.BASE_DIR) / 'static' / 'app' / 'PGManagement.apk'
    if not apk_path.exists():
        messages.error(request, 'Android APK file is not available right now.')
        return redirect('home')

    response = FileResponse(
        apk_path.open('rb'),
        as_attachment=True,
        filename='PGManagement.apk',
        content_type='application/vnd.android.package-archive',
    )
    return response


@login_required
def admin_download_db(request):
    """Allow staff admins to download a consistent SQLite snapshot (db.sqlite3) for localhost sync."""
    denied = _require_staff_or_redirect(
        request,
        'You are not authorized to download the live SQLite database.',
    )
    if denied:
        return denied

    db_path = Path(settings.DATABASES['default']['NAME'])
    if str(db_path) == ':memory:' or not db_path.exists():
        fallback_path = Path(settings.BASE_DIR) / 'db.sqlite3'
        db_path = fallback_path

    if not db_path.exists():
        messages.error(request, 'Database file not found.')
        return redirect('admin_dashboard')

    tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.sqlite3')
    tmp_path = tmp_file.name
    tmp_file.close()

    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(str(db_path))
        dst_conn = sqlite3.connect(tmp_path)
        src_conn.backup(dst_conn)
    finally:
        if dst_conn:
            dst_conn.close()
        if src_conn:
            src_conn.close()

    with open(tmp_path, 'rb') as f:
        data = f.read()
    try:
        os.remove(tmp_path)
    except OSError:
        pass

    response = FileResponse(
        io.BytesIO(data),
        as_attachment=True,
        filename='db.sqlite3',
        content_type='application/x-sqlite3',
    )
    return response


def dashboard_redirect(request):
    """Route authenticated users to their Admin or Tenant dashboard."""
    if not request.user.is_authenticated:
        return redirect('login')
    if request.user.is_staff:
        return redirect('admin_dashboard')
    return redirect('tenant_dashboard')


def go_payments(request):
    """Route authenticated users to Admin Payment List or Tenant Pay Rent page."""
    if not request.user.is_authenticated:
        return redirect('login')
    if request.user.is_staff:
        return redirect('payment_list')
    return redirect('tenant_payment')


def go_profile(request):
    """Route authenticated users to Admin Tenants page or Tenant Profile Edit page."""
    if not request.user.is_authenticated:
        return redirect('login')
    if request.user.is_staff:
        return redirect('tenant_list')
    return redirect('tenant_profile_edit')