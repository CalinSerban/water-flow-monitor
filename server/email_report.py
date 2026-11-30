"""
Sends the end-of-stay consumption report via Resend
(https://resend.com — free tier, HTTP API, no SMTP setup).

Needs RESEND_API_KEY (and optionally FROM_EMAIL) in the environment —
see .env.example. Without a verified sending domain on Resend, you can
only send to the email address your Resend account is registered
with; verify a domain to send to arbitrary guest addresses.
"""

from __future__ import annotations

import os
from datetime import datetime

import requests

RESEND_URL = "https://api.resend.com/emails"


def send_consumption_report(
    to_email: str,
    location_name: str,
    check_in: datetime,
    check_out: datetime,
    total_liters: float,
) -> None:
    api_key = os.environ.get("RESEND_API_KEY")
    if not api_key:
        raise RuntimeError("RESEND_API_KEY is not set (copy .env.example to .env and fill it in)")

    from_email = os.environ.get("FROM_EMAIL", "Water Monitor <onboarding@resend.dev>")

    subject = f"Water consumption report — {location_name}"
    html = f"""
    <div style="font-family: 'Segoe UI', Roboto, sans-serif; max-width: 480px; color:#1a1a1a;">
      <h2 style="margin-bottom:0.25rem;">💧 Water consumption report</h2>
      <p style="color:#666; margin-top:0;">{location_name}</p>
      <table style="width:100%; border-collapse:collapse; margin-top:1rem;">
        <tr>
          <td style="padding:6px 0; color:#777;">Check-in</td>
          <td style="padding:6px 0; text-align:right;">{check_in:%Y-%m-%d %H:%M}</td>
        </tr>
        <tr>
          <td style="padding:6px 0; color:#777;">Check-out</td>
          <td style="padding:6px 0; text-align:right;">{check_out:%Y-%m-%d %H:%M}</td>
        </tr>
        <tr>
          <td style="padding:14px 0 0; font-weight:600; border-top:1px solid #eee;">Total consumption</td>
          <td style="padding:14px 0 0; text-align:right; font-weight:700; font-size:1.4rem; border-top:1px solid #eee;">
            {total_liters:.2f} L
          </td>
        </tr>
      </table>
    </div>
    """

    response = requests.post(
        RESEND_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"from": from_email, "to": [to_email], "subject": subject, "html": html},
        timeout=10,
    )
    response.raise_for_status()
