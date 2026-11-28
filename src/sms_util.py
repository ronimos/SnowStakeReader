# -*- coding: utf-8 -*-
"""
Send text messages through an e-mail-to-SMS gateway using Gmail SMTP.

Credentials are read from ``.env``:

- ``SMS_SEND_ADDRESS``: Gmail address to send from.
- ``SMS_APP_PW``: Gmail app password for that account.

Recipients are e-mail-to-SMS addresses, e.g. ``<number>@vtext.com``
(Verizon). Recipient addresses live in ``contacts.json``, not in code.

Example::

    from sms_util import sms
    sms().send("<number>@vtext.com", text="Snow stake at 6 in")

Test from the command line::

    uv run python src/sms_util.py <number>@vtext.com "Test message"

Created on Sun Nov 19 16:01:25 2017, @author: Avalanche
"""
import argparse
import logging
import os
import smtplib
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

from dotenv import load_dotenv

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_TIMEOUT = 30  # seconds
SENDER_NAME = "Weather Stations Monitor"
ENV_FILE = Path(__file__).resolve().parent / ".env"


class sms:
    """Minimal Gmail SMTP sender for e-mail-to-SMS messages."""

    def __init__(self):
        load_dotenv(ENV_FILE)
        self.from_addr = os.getenv("SMS_SEND_ADDRESS")
        self.pw = os.getenv("SMS_APP_PW")
        self.from_header = formataddr((SENDER_NAME, self.from_addr or ""))

    def log_in_and_send(self, msg):
        """Log in to Gmail (STARTTLS) and send ``msg``. Raises on failure."""
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as s:
            s.ehlo()
            s.starttls()
            s.login(self.from_addr, self.pw)
            s.sendmail(self.from_addr, msg['To'], msg.as_string())

    def _deliver(self, msg):
        """Send ``msg``; log and return False on any SMTP/network error."""
        try:
            self.log_in_and_send(msg)
            return True
        except (smtplib.SMTPException, OSError) as e:
            logging.error(f"Failed to send message to {msg['To']}: {e}")
            return False

    def send(self, to, text=''):
        """Send a plain-text message. Returns True if it was sent."""
        msg = MIMEText(text)
        msg['From'] = self.from_header
        msg['To'] = to
        msg['Subject'] = ''
        return self._deliver(msg)

    def send_with_attachment(self, to, text='', file=''):
        """
        Send ``text`` with the image ``file`` attached (MMS), or plain text
        if ``file`` is empty. Returns True if it was sent.
        """
        if not file:
            return self.send(to, text=text)
        with open(file, 'rb') as f:
            attachment = f.read()
        msg = MIMEMultipart()
        msg['From'] = self.from_header
        msg['To'] = to
        msg['Subject'] = ''
        msg.attach(MIMEText(text))
        msg.attach(MIMEImage(attachment, name=os.path.basename(file)))
        return self._deliver(msg)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description="Send a test text message.")
    ap.add_argument('to', help='Recipient, e.g. <number>@vtext.com')
    ap.add_argument('text', nargs='?', default='Test from snow stake reader')
    ap.add_argument('-f', '--file', default='', help='Image to attach')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    ok = sms().send_with_attachment(args.to, text=args.text, file=args.file)
    raise SystemExit(0 if ok else 1)
