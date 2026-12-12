from datetime import date

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.template.loader import get_template
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Attendance, Bed, Complaint, Notice, PG, Payment, Room, Tenant


class LocalSQLiteAndPDFExportTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='admin_tester',
            email='admin@example.com',
            password='Password123!',
            is_staff=True,
        )
        self.tenant_user = User.objects.create_user(
            username='tenant_tester',
            email='tenant@example.com',
            password='Password123!',
        )
        self.other_user = User.objects.create_user(
            username='other_tester',
            email='other@example.com',
            password='Password123!',
        )

        self.pg = PG.objects.create(
            name='Sunrise PG',
            address='123 Main Road',
            city='Ahmedabad',
            contact_number='9876543210',
            email='sunrise@example.com',
            description='Clean & safe PG accommodation',
        )
        self.room = Room.objects.create(
            pg=self.pg,
            room_number='101',
            floor=1,
            room_type='Double',
            total_beds=2,
            available_beds=1,
        )
        self.bed = Bed.objects.create(
            room=self.room,
            bed_number='B1',
            is_available=False,
        )
        self.tenant = Tenant.objects.create(
            user=self.tenant_user,
            full_name='Aarav Patel',
            email='tenant@example.com',
            phone='9876501234',
            gender='Male',
            date_of_birth=date(2002, 5, 14),
            address='Navrangpura, Ahmedabad',
            bed=self.bed,
            joining_date=date(2026, 1, 10),
            rent_amount=8500,
            security_deposit=5000,
            is_active=True,
        )
        self.other_tenant = Tenant.objects.create(
            user=self.other_user,
            full_name='Other Tenant',
            email='other@example.com',
            phone='9876599999',
            gender='Male',
            address='Satellite, Ahmedabad',
            joining_date=date(2026, 2, 1),
            rent_amount=7000,
            security_deposit=4000,
            is_active=True,
        )
        self.payment = Payment.objects.create(
            tenant=self.tenant,
            amount=8500,
            payment_method='UPI',
            status='Paid',
            description='Monthly rent',
        )
        self.complaint = Complaint.objects.create(
            tenant=self.tenant,
            subject='Wi-Fi speed slow',
            description='Internet disconnects occasionally in Room 101',
            priority='Medium',
            status='Pending',
        )
        self.notice = Notice.objects.create(
            title='Water Tank Cleaning',
            message='Water supply will pause from 10 AM to 12 PM.',
            is_active=True,
        )
        self.attendance = Attendance.objects.create(
            tenant=self.tenant,
            status='Present',
        )

    def _assert_valid_pdf_response(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('attachment; filename=', response['Content-Disposition'])
        self.assertTrue(response.content.startswith(b'%PDF-'))

    def test_database_configured_for_local_sqlite(self):
        db_cfg = settings.DATABASES['default']
        self.assertEqual(db_cfg['ENGINE'], 'django.db.backends.sqlite3')
        self.assertTrue((settings.BASE_DIR / 'db.sqlite3').exists())
        self.assertIn('localhost', settings.ALLOWED_HOSTS)
        self.assertIn('127.0.0.1', settings.ALLOWED_HOSTS)
        self.assertIn('presidentclg-demo.onrender.com', settings.ALLOWED_HOSTS)
        self.assertIn('presidentclg-pg-live.vercel.app', settings.ALLOWED_HOSTS)
        self.assertIn('https://*.vercel.app', settings.CSRF_TRUSTED_ORIGINS)
        self.assertIn('https://*.onrender.com', settings.CSRF_TRUSTED_ORIGINS)

    def test_vercel_and_render_csrf_origins_allow_post(self):
        from django.test import Client

        for origin in [
            'https://presidentclg-pg-live.vercel.app',
            'https://preview-abc123.vercel.app',
            'https://presidentclg-demo.onrender.com',
        ]:
            with self.subTest(origin=origin):
                csrf_client = Client(enforce_csrf_checks=True)
                get_resp = csrf_client.get(
                    reverse('login'),
                    HTTP_HOST='presidentclg-demo.onrender.com',
                    HTTP_X_FORWARDED_PROTO='https',
                )
                self.assertEqual(get_resp.status_code, 200)
                csrf_token = csrf_client.cookies['csrftoken'].value
                post_resp = csrf_client.post(
                    reverse('login'),
                    data={
                        'csrfmiddlewaretoken': csrf_token,
                        'username': self.tenant_user.username,
                        'password': 'Password123!',
                    },
                    HTTP_HOST='presidentclg-demo.onrender.com',
                    HTTP_X_FORWARDED_PROTO='https',
                    HTTP_ORIGIN=origin,
                    HTTP_REFERER=f"{origin}/login/",
                )
                self.assertNotEqual(post_resp.status_code, 403)

    def test_android_app_apk_download(self):
        resp = self.client.get(reverse('download_android_app'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/vnd.android.package-archive')
        self.assertIn('PGManagement.apk', resp['Content-Disposition'])
        content = b''.join(resp.streaming_content)
        self.assertTrue(content.startswith(b'PK'))
        self.assertGreater(len(content), 1_000_000)

    def test_forgot_password_email_template_and_delivery(self):
        tpl = get_template('registration/password_reset_email.html')
        self.assertIn('templates\\registration\\password_reset_email.html', str(tpl.origin.name).replace('/', '\\'))

        # Without EMAIL_HOST_PASSWORD, redirects gracefully instead of 500 error
        with override_settings(EMAIL_HOST_PASSWORD=''):
            no_pw_resp = self.client.post(
                reverse('password_reset_email'),
                data={'email': self.tenant_user.email},
            )
            self.assertRedirects(no_pw_resp, reverse('password_reset'))

        # With EMAIL_HOST_PASSWORD configured, sends both text and HTML email
        with override_settings(
            EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
            EMAIL_HOST_PASSWORD='app-password-configured',
        ):
            ok_resp = self.client.post(
                reverse('password_reset_email'),
                data={'email': self.tenant_user.email},
            )
            self.assertRedirects(ok_resp, reverse('password_reset_done'))
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].to, [self.tenant_user.email])
            self.assertIn('Reset My Password', mail.outbox[0].alternatives[0][0])

    def test_mobile_sms_forgot_password_otp_flow(self):
        from .models import PasswordResetOTP

        # 1. Works with mobile number (e.g. 81605 19816)
        resp = self.client.post(
            reverse('password_reset'),
            data={'identifier': '81605 19816'},
        )
        self.assertRedirects(resp, reverse('password_reset_done'))
        otp_obj = PasswordResetOTP.objects.filter(
            user=self.admin_user,
            phone='8160519816',
            is_used=False,
        ).first()
        self.assertIsNotNone(otp_obj)

        verify_resp = self.client.post(
            reverse('password_reset_done'),
            data={'otp': otp_obj.otp_code},
        )
        self.assertEqual(verify_resp.status_code, 302)
        reset_url = verify_resp['Location']
        self.assertIn('/reset-password/', reset_url)

        # 2. Works with any user's email -> resolves their phone, verifies OTP, resets password, and allows login
        email_resp = self.client.post(
            reverse('password_reset'),
            data={'identifier': self.tenant_user.email},
        )
        self.assertRedirects(email_resp, reverse('password_reset_done'))
        tenant_otp = PasswordResetOTP.objects.filter(
            user=self.tenant_user,
            phone=self.tenant.phone,
            is_used=False,
        ).first()
        self.assertIsNotNone(tenant_otp)

        verify_tenant = self.client.post(
            reverse('password_reset_done'),
            data={'otp': tenant_otp.otp_code},
        )
        self.assertEqual(verify_tenant.status_code, 302)
        confirm_page = self.client.get(verify_tenant['Location'])
        self.assertEqual(confirm_page.status_code, 200)
        self.assertContains(confirm_page, 'toggleResetField')

        set_pw = self.client.post(
            verify_tenant['Location'],
            data={'new_password1': 'NewStrongPass99!', 'new_password2': 'NewStrongPass99!'},
        )
        self.assertRedirects(set_pw, reverse('password_reset_complete'))

        complete_page = self.client.get(reverse('password_reset_complete'))
        self.assertContains(complete_page, self.tenant_user.username)
        self.assertContains(complete_page, self.tenant.phone)

        login_ok = self.client.post(
            reverse('login'),
            data={'username': self.tenant_user.username, 'password': 'NewStrongPass99!'},
        )
        self.assertRedirects(login_ok, reverse('tenant_dashboard'))

    def test_single_active_session_blocks_second_login(self):
        from django.test import Client

        c1 = Client()
        c2 = Client()

        r1 = c1.post(
            reverse('login'),
            data={'username': self.tenant_user.username, 'password': 'Password123!'},
        )
        self.assertRedirects(r1, reverse('tenant_dashboard'))

        # Second concurrent login attempt must be blocked
        r2 = c2.post(
            reverse('login'),
            data={'username': self.tenant_user.username, 'password': 'Password123!'},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertContains(r2, 'already logged in')

        # After logout from first client, second client can log in
        c1.get(reverse('logout'))
        r3 = c2.post(
            reverse('login'),
            data={'username': self.tenant_user.username, 'password': 'Password123!'},
        )
        self.assertRedirects(r3, reverse('tenant_dashboard'))

    def test_pg_images_distinct_and_home_shows_live_data_without_apk_button_and_sikka_payment(self):
        pg2 = PG.objects.create(
            name='Moonlight PG',
            address='456 West Road',
            city='Surat',
            contact_number='9876543211',
        )
        self.assertNotEqual(self.pg.get_image_url(), pg2.get_image_url())

        home_resp = self.client.get(reverse('home'))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, self.pg.name)
        self.assertContains(home_resp, pg2.name)
        self.assertContains(home_resp, self.room.room_number)
        self.assertContains(home_resp, self.notice.title)
        self.assertNotContains(home_resp, 'download-app')
        self.assertNotContains(home_resp, 'Download APK')
        self.assertNotContains(home_resp, 'Download PGManagement.apk')

        self.client.force_login(self.tenant_user)
        pay_resp = self.client.post(
            reverse('tenant_make_payment'),
            data={'amount': '8500', 'payment_method': 'UPI', 'utr': 'UTR123456789'},
        )
        self.assertEqual(pay_resp.status_code, 200)
        self.assertContains(pay_resp, 'Payment Successful!')
        self.assertContains(pay_resp, 'success-sikka-coin')

    def test_admin_download_db_snapshot_permissions(self):
        # Tenant must not download raw sqlite db
        self.client.force_login(self.tenant_user)
        denied_resp = self.client.get(reverse('admin_download_db'))
        self.assertRedirects(denied_resp, reverse('tenant_dashboard'))

        # Admin can download consistent sqlite db snapshot
        self.client.force_login(self.admin_user)
        ok_resp = self.client.get(reverse('admin_download_db'))
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp['Content-Type'], 'application/x-sqlite3')
        self.assertIn('db.sqlite3', ok_resp['Content-Disposition'])
        content = b''.join(ok_resp.streaming_content)
        self.assertTrue(content.startswith(b'SQLite format 3\x00'))

    def test_admin_pdf_downloads(self):
        self.client.force_login(self.admin_user)
        admin_routes = [
            'admin_dashboard_pdf',
            'pg_list_pdf',
            'room_list_pdf',
            'bed_list_pdf',
            'tenant_list_pdf',
            'payment_list_pdf',
            'complaint_list_pdf',
            'notice_list_pdf',
            'attendance_list_pdf',
            'all_data_pdf',
        ]
        for route in admin_routes:
            with self.subTest(route=route):
                resp = self.client.get(reverse(route))
                self._assert_valid_pdf_response(resp)

        receipt_resp = self.client.get(
            reverse('payment_receipt_pdf', args=[self.payment.id])
        )
        self._assert_valid_pdf_response(receipt_resp)

    def test_tenant_pdf_downloads(self):
        self.client.force_login(self.tenant_user)
        tenant_routes = [
            'tenant_dashboard_pdf',
            'tenant_profile_pdf',
            'tenant_payments_pdf',
            'tenant_attendance_pdf',
        ]
        for route in tenant_routes:
            with self.subTest(route=route):
                resp = self.client.get(reverse(route))
                self._assert_valid_pdf_response(resp)

        receipt_resp = self.client.get(
            reverse('payment_receipt_pdf', args=[self.payment.id])
        )
        self._assert_valid_pdf_response(receipt_resp)

    def test_tenant_cannot_access_admin_pdfs_or_other_receipts(self):
        self.client.force_login(self.other_user)
        resp = self.client.get(reverse('pg_list_pdf'))
        self.assertRedirects(resp, reverse('tenant_dashboard'))

        other_receipt = self.client.get(
            reverse('payment_receipt_pdf', args=[self.payment.id])
        )
        self.assertRedirects(other_receipt, reverse('tenant_dashboard'))
