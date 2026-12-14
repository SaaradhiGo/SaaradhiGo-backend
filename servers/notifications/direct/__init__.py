"""Direct sends: the one way out for sign-in codes, safety SMS, device push and email.

These skip the outbox (no quiet hours, preferences or campaigns) because they are transactional
and latency-sensitive: `sms` (OTP, trip shares, SOS, on-call pages), `push` (FCM) and `email`
(the allowlist/delivery gate). tests/test_direct_send_guard.py keeps every sender in here.
"""
