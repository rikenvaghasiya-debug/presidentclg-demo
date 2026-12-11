"""SMS delivery helpers for mobile password reset."""

import os
import re
import requests


def normalize_phone(raw_phone):
    """Strip spaces/country code and return last 10 digits when valid."""
    digits = re.sub(r'\D', '', raw_phone or '')
    if len(digits) == 12 and digits.startswith('91'):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]
    return digits


def send_reset_sms(phone_10_digits, message):
    """
    Send password reset SMS via Fast2SMS or Twilio when credentials are set.

    Returns (sent: bool, provider: str, detail: str).
    """
    fast2sms_key = os.environ.get('FAST2SMS_API_KEY', '').strip()
    if fast2sms_key:
        try:
            resp = requests.post(
                'https://www.fast2sms.com/dev/bulkV2',
                headers={
                    'authorization': fast2sms_key,
                    'Content-Type': 'application/json',
                },
                json={
                    'route': 'q',
                    'message': message,
                    'language': 'english',
                    'flash': 0,
                    'numbers': phone_10_digits,
                },
                timeout=15,
            )
            data = resp.json() if resp.content else {}
            if resp.ok and data.get('return') is True:
                return True, 'Fast2SMS', ''
            return False, 'Fast2SMS', data.get('message', f'HTTP {resp.status_code}')
        except Exception as exc:
            return False, 'Fast2SMS', str(exc)

    twilio_sid = os.environ.get('TWILIO_ACCOUNT_SID', '').strip()
    twilio_token = os.environ.get('TWILIO_AUTH_TOKEN', '').strip()
    twilio_from = os.environ.get('TWILIO_FROM_NUMBER', '').strip()
    if twilio_sid and twilio_token and twilio_from:
        try:
            resp = requests.post(
                f'https://api.twilio.com/2010-04-01/Accounts/{twilio_sid}/Messages.json',
                auth=(twilio_sid, twilio_token),
                data={
                    'From': twilio_from,
                    'To': f'+91{phone_10_digits}',
                    'Body': message,
                },
                timeout=15,
            )
            if resp.status_code in (200, 201):
                return True, 'Twilio', ''
            return False, 'Twilio', f'HTTP {resp.status_code}: {resp.text[:160]}'
        except Exception as exc:
            return False, 'Twilio', str(exc)

    return (
        False,
        'not_configured',
        'No live SMS gateway key (FAST2SMS_API_KEY or TWILIO_ACCOUNT_SID) is configured in environment variables.',
    )
