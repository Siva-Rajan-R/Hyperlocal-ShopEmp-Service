import os
import asyncio
import smtplib
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from icecream import ic
from core.configs.settings_config import SETTINGS
from hyperlocal_platform.core.enums.environment_enum import EnvironmentEnum

logger = logging.getLogger(__name__)

SMTP_HOST = SETTINGS.SMTP_HOST
SMTP_PORT = SETTINGS.SMTP_PORT
SMTP_USER = SETTINGS.SMTP_USER
SMTP_PASS = SETTINGS.SMTP_PASS
BACKEND_BASE_URL = SETTINGS.BACKEND_BASE_URL
FRONTEND_BASE_URL = SETTINGS.FRONTEND_BASE_URL


async def send_verification_email(email: str, name: str, token: str, temp_password: str = None):
    verification_link = f"{BACKEND_BASE_URL}/employees/verify/token?token={token}"
    logger.info(f"VERIFICATION URL: {verification_link}")
    if temp_password:
        logger.info(f"TEMPORARY PASSWORD: {temp_password}")
    
    subject = "Verify Your Employee Account — RetailerPro"
    
    password_text = f"\nYour temporary password is: {temp_password}\nPlease change it after logging in." if temp_password else ""

    body = f"""Hi {name},

You have been invited to join the shop. Please click the link below to accept the invitation and verify your account:
{verification_link}
{password_text}

If you did not request this, please ignore this email.
"""

    if not SMTP_USER or not SMTP_PASS:
        ic("--- [DEV MODE / NO SMTP] Sending Verification Email ---")
        ic(f"To: {email}")
        ic(f"Subject: {subject}")
        ic(f"Link: {verification_link}")
        ic("-----------------------------------------------------")
        return True

    def _send():
        try:
            msg = MIMEMultipart()
            msg['From'] = SMTP_USER
            msg['To'] = email
            msg['Subject'] = subject
            msg.attach(MIMEText(body, 'plain'))
            
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
            ic(f"Verification email sent to {email} successfully.")
            return True
        except Exception as e:
            ic(f"Failed to send email to {email}: {e}")
            logger.error(f"Failed to send email to {email}: {e}")
            return False

    return await asyncio.to_thread(_send)


async def send_employee_credentials_email(
    email: str,
    name: str,
    password: str = None,
    shop_name: str = "Retail Store",
    role: str = "STAFF",
    login_url: str = None
):
    target_login_url = login_url or f"{FRONTEND_BASE_URL}/login" if FRONTEND_BASE_URL else "http://localhost:5173/login"
    subject = f"Welcome to {shop_name} — Your Employee Login Credentials"

    password_display = password if password else "Use your existing account password"

    plain_body = f"""Hello {name},

Welcome to {shop_name}! Your employee account has been successfully verified and activated.

Here are your account login details:
---------------------------------------------
Portal Link: {target_login_url}
Email: {email}
Password: {password_display}
Role: {role}
---------------------------------------------

For security, please log in and change your password immediately.

Best regards,
{shop_name} & RetailerPro Team
"""

    html_body = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>{subject}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; color: #1e293b; }}
    .container {{ max-width: 560px; margin: 0 auto; background: #ffffff; border-radius: 16px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); }}
    .header {{ background: linear-gradient(135deg, #2563eb, #1d4ed8, #1e40af); padding: 28px 24px; text-align: center; color: #ffffff; }}
    .header h1 {{ margin: 0; font-size: 20px; font-weight: 800; letter-spacing: -0.5px; }}
    .header p {{ margin: 6px 0 0 0; font-size: 12px; color: #bfdbfe; text-transform: uppercase; font-weight: 700; letter-spacing: 1px; }}
    .content {{ padding: 28px 24px; }}
    .greeting {{ font-size: 15px; font-weight: 600; color: #0f172a; margin-bottom: 8px; }}
    .desc {{ font-size: 13px; line-height: 1.6; color: #475569; margin-bottom: 20px; }}
    .card {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 12px; padding: 18px 20px; margin-bottom: 24px; }}
    .card-row {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid #e2e8f0; font-size: 13px; }}
    .card-row:last-child {{ border-bottom: none; }}
    .card-label {{ color: #64748b; font-weight: 600; }}
    .card-value {{ color: #0f172a; font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }}
    .password-badge {{ background: #dbeafe; color: #1e40af; padding: 2px 8px; border-radius: 6px; font-weight: 800; }}
    .btn {{ display: block; text-align: center; background: #2563eb; color: #ffffff !important; text-decoration: none; font-weight: 700; font-size: 14px; padding: 12px 24px; border-radius: 10px; margin-top: 10px; }}
    .footer {{ padding: 18px 24px; background: #f1f5f9; text-align: center; font-size: 11px; color: #94a3b8; border-top: 1px solid #e2e8f0; }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <h1>RetailerPro Hub</h1>
      <p>Employee Account Activated</p>
    </div>
    <div class="content">
      <div class="greeting">Hello {name},</div>
      <p class="desc">
        Welcome to <strong>{shop_name}</strong>! Your employee account has been successfully verified. You can now access your shop dashboard, counter billing, and inventory using the credentials below:
      </p>

      <div class="card">
        <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
          <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 8px 0; color: #64748b; font-weight: 600;">Store</td>
            <td style="padding: 8px 0; text-align: right; color: #0f172a; font-weight: 700;">{shop_name}</td>
          </tr>
          <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 8px 0; color: #64748b; font-weight: 600;">Role</td>
            <td style="padding: 8px 0; text-align: right; color: #2563eb; font-weight: 700;">{role}</td>
          </tr>
          <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 8px 0; color: #64748b; font-weight: 600;">Email (Username)</td>
            <td style="padding: 8px 0; text-align: right; color: #0f172a; font-weight: 700; font-family: monospace;">{email}</td>
          </tr>
          <tr>
            <td style="padding: 8px 0; color: #64748b; font-weight: 600;">Password</td>
            <td style="padding: 8px 0; text-align: right; color: #1e40af; font-weight: 800; font-family: monospace; background: #eff6ff; border-radius: 4px; padding-right: 6px;">{password_display}</td>
          </tr>
        </table>
      </div>

      <a href="{target_login_url}" class="btn" target="_blank">Log In to Your Store Portal</a>

      <p style="font-size: 11px; color: #64748b; margin-top: 18px; line-height: 1.5;">
        🔒 <em>Security Tip: For your security, please update your password after your first login.</em>
      </p>
    </div>
    <div class="footer">
      This is an automated notification sent to {email}. If you have any questions, contact your shop administrator.
    </div>
  </div>
</body>
</html>
"""

    if not SMTP_USER or not SMTP_PASS:
        ic("--- [DEV MODE / NO SMTP] Sending Employee Credentials Email ---")
        ic(f"To: {email}")
        ic(f"Subject: {subject}")
        ic(f"Shop: {shop_name}")
        ic(f"Role: {role}")
        ic(f"Password: {password_display}")
        ic(f"Login URL: {target_login_url}")
        ic("-----------------------------------------------------")
        return True

    def _send():
        try:
            msg = MIMEMultipart("alternative")
            msg['From'] = SMTP_USER
            msg['To'] = email
            msg['Subject'] = subject
            msg.attach(MIMEText(plain_body, 'plain'))
            msg.attach(MIMEText(html_body, 'html'))
            
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
            ic(f"Employee credentials email sent to {email} successfully.")
            return True
        except Exception as e:
            ic(f"Failed to send credentials email to {email}: {e}")
            logger.error(f"Failed to send credentials email to {email}: {e}")
            return False

    return await asyncio.to_thread(_send)


async def send_subscription_invoice_email(
    email: str,
    name: str = "Store Owner",
    shop_name: str = "Your Store",
    receipt_id: str = "INV-001",
    payment_id: str = "PAY-001",
    plan_name: str = "Basic",
    billing_cycle: str = "monthly",
    amount: float = 999.0,
    renewal_date: str = "",
    limits: dict = None,
    addons: list = None
):
    cycle_display = "Monthly" if billing_cycle.lower() == "monthly" else "Annual"
    portal_url = f"{FRONTEND_BASE_URL}/settings?tab=subscription" if FRONTEND_BASE_URL else "http://localhost:5173/settings?tab=subscription"
    subject = f"Invoice & Payment Receipt for {shop_name} — {plan_name} Plan ({receipt_id})"

    limits = limits or {}
    max_skus = limits.get("max_skus", "500")
    max_users = limits.get("max_users", "2")
    max_locations = limits.get("max_locations", "1")

    addons_list = addons or []
    addons_rows_html = ""
    addons_rows_plain = ""
    for add in addons_list:
        add_name = add.get("name", "Add-on")
        add_price = float(add.get("price", 0))
        add_qty = add.get("quantity", 1)
        addons_rows_html += f"""
        <tr style="border-bottom: 1px solid #f1f5f9;">
          <td style="padding: 10px 0; color: #334155; font-size: 13px;">{add_qty}x {add_name}</td>
          <td style="padding: 10px 0; text-align: right; color: #0f172a; font-weight: 600; font-size: 13px;">&#8377;{add_price:,.2f}</td>
        </tr>
        """
        addons_rows_plain += f"- {add_qty}x {add_name}: INR {add_price:,.2f}\n"

    plain_body = f"""Hello {name},

Thank you for your payment! Here is your official subscription invoice receipt for {shop_name}.

INVOICE SUMMARY
---------------------------------------------
Receipt / Invoice No : {receipt_id}
Razorpay Payment ID  : {payment_id}
Shop Name            : {shop_name}
Plan                 : {plan_name} ({cycle_display})
Amount Paid          : INR {amount:,.2f}
Payment Status       : PAID / SUCCESSFUL
Next Renewal Date    : {renewal_date or 'Next cycle'}
---------------------------------------------

ITEMS:
- {plan_name} Plan ({cycle_display})
{addons_rows_plain}
TOTAL PAID: INR {amount:,.2f}

INCLUDED PLAN LIMITS:
- Up to {max_skus} SKUs
- Up to {max_users} Staff / Users
- {max_locations} Location(s)

You can view your subscription details and download full billing history anytime at:
{portal_url}

Thank you for choosing InventQ!
Best regards,
InventQ & RetailerPro Team
"""

    html_body = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>{subject}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f1f5f9; margin: 0; padding: 24px; color: #1e293b; }}
    .container {{ max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 16px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05); }}
    .header {{ background: linear-gradient(135deg, #1e40af, #2563eb); padding: 32px 28px; color: #ffffff; }}
    .header-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }}
    .brand {{ font-size: 22px; font-weight: 800; letter-spacing: -0.5px; color: #ffffff; }}
    .badge {{ background: #22c55e; color: #ffffff; font-size: 11px; font-weight: 800; padding: 4px 10px; border-radius: 999px; text-transform: uppercase; letter-spacing: 0.5px; }}
    .header h2 {{ margin: 8px 0 4px; font-size: 20px; font-weight: 700; color: #ffffff; }}
    .header p {{ margin: 0; font-size: 13px; color: #bfdbfe; }}
    .content {{ padding: 28px; }}
    .greeting {{ font-size: 15px; font-weight: 600; color: #0f172a; margin-bottom: 6px; }}
    .subtext {{ font-size: 13px; color: #64748b; margin-bottom: 24px; line-height: 1.5; }}
    .meta-box {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 18px 20px; margin-bottom: 24px; }}
    .table-inv {{ width: 100%; border-collapse: collapse; margin-bottom: 20px; }}
    .table-inv th {{ text-align: left; padding: 10px 0; font-size: 11px; font-weight: 700; color: #64748b; text-transform: uppercase; border-bottom: 2px solid #e2e8f0; }}
    .total-row {{ font-size: 16px; font-weight: 800; color: #0f172a; border-top: 2px solid #cbd5e1; padding-top: 12px; }}
    .limits-card {{ background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 10px; padding: 14px 16px; margin-bottom: 24px; }}
    .limits-title {{ font-size: 12px; font-weight: 700; color: #1e40af; text-transform: uppercase; margin-bottom: 6px; }}
    .limits-list {{ font-size: 12.5px; color: #1e3a8a; margin: 0; padding-left: 18px; }}
    .limits-list li {{ margin-bottom: 4px; }}
    .btn {{ display: block; text-align: center; background: #2563eb; color: #ffffff !important; text-decoration: none; font-weight: 700; font-size: 14px; padding: 12px 24px; border-radius: 10px; box-shadow: 0 4px 6px -1px rgba(37,99,235,0.2); }}
    .footer {{ padding: 20px 28px; background: #f8fafc; text-align: center; font-size: 11px; color: #94a3b8; border-top: 1px solid #e2e8f0; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div class="header-top">
        <div class="brand">InventQ</div>
        <span class="badge">&#10003; Payment Received</span>
      </div>
      <h2>Subscription Tax Invoice</h2>
      <p>Official receipt for <strong>{shop_name}</strong></p>
    </div>

    <div class="content">
      <div class="greeting">Hello {name},</div>
      <div class="subtext">
        Thank you for your business. Your payment for <strong>{shop_name}</strong> has been successfully processed and your subscription is active.
      </div>

      <div class="meta-box">
        <table style="width: 100%; border-collapse: collapse; font-size: 12.5px;">
          <tr>
            <td style="padding: 5px 0; color: #64748b;"><strong>Shop / Business:</strong></td>
            <td style="padding: 5px 0; text-align: right; color: #0f172a; font-weight: 700;">{shop_name}</td>
          </tr>
          <tr>
            <td style="padding: 5px 0; color: #64748b;"><strong>Invoice / Receipt:</strong></td>
            <td style="padding: 5px 0; text-align: right; color: #2563eb; font-weight: 700; font-family: monospace;">{receipt_id}</td>
          </tr>
          <tr>
            <td style="padding: 5px 0; color: #64748b;"><strong>Payment Reference:</strong></td>
            <td style="padding: 5px 0; text-align: right; color: #0f172a; font-family: monospace;">{payment_id}</td>
          </tr>
          <tr>
            <td style="padding: 5px 0; color: #64748b;"><strong>Plan &amp; Cycle:</strong></td>
            <td style="padding: 5px 0; text-align: right; color: #0f172a; font-weight: 600;">{plan_name} ({cycle_display})</td>
          </tr>
          <tr>
            <td style="padding: 5px 0; color: #64748b;"><strong>Next Renewal:</strong></td>
            <td style="padding: 5px 0; text-align: right; color: #0f172a; font-weight: 600;">{renewal_date or 'Auto-renews next cycle'}</td>
          </tr>
        </table>
      </div>

      <table class="table-inv">
        <thead>
          <tr>
            <th>Description</th>
            <th style="text-align: right;">Amount</th>
          </tr>
        </thead>
        <tbody>
          <tr style="border-bottom: 1px solid #f1f5f9;">
            <td style="padding: 10px 0; color: #0f172a; font-weight: 600; font-size: 13.5px;">
              {plan_name} Plan ({cycle_display})
              <div style="font-size: 11px; color: #64748b; font-weight: 400; margin-top: 2px;">
                Includes store operations, inventory management, billing POS, &amp; reporting.
              </div>
            </td>
            <td style="padding: 10px 0; text-align: right; color: #0f172a; font-weight: 700; font-size: 13.5px;">
              &#8377;{amount:,.2f}
            </td>
          </tr>
          {addons_rows_html}
          <tr>
            <td class="total-row">Total Paid</td>
            <td class="total-row" style="text-align: right; color: #2563eb;">&#8377;{amount:,.2f}</td>
          </tr>
        </tbody>
      </table>

      <div class="limits-card">
        <div class="limits-title">Active Plan Entitlements:</div>
        <ul class="limits-list">
          <li><strong>SKUs Capacity:</strong> Up to {max_skus} Products / SKUs</li>
          <li><strong>Team Members:</strong> {max_users} Users</li>
          <li><strong>Locations:</strong> {max_locations} Active Store Location(s)</li>
        </ul>
      </div>

      <a href="{portal_url}" class="btn" target="_blank">Manage Store &amp; View Invoices</a>
    </div>

    <div class="footer">
      This is an automated payment confirmation sent to {email} for store: <strong>{shop_name}</strong>.<br>
      InventQ Technologies • GST Compliant Retail Cloud Infrastructure
    </div>
  </div>
</body>
</html>
"""

    if not SMTP_USER or not SMTP_PASS:
        ic("--- [DEV MODE / NO SMTP] Sending Subscription Invoice Email ---")
        ic(f"To: {email}")
        ic(f"Subject: {subject}")
        ic(f"Shop: {shop_name}")
        ic(f"Plan: {plan_name} ({cycle_display})")
        ic(f"Amount: {amount}")
        ic(f"Receipt ID: {receipt_id}")
        ic("-----------------------------------------------------")
        return True

    def _send():
        try:
            msg = MIMEMultipart("alternative")
            msg['From'] = SMTP_USER
            msg['To'] = email
            msg['Subject'] = subject
            msg.attach(MIMEText(plain_body, 'plain'))
            msg.attach(MIMEText(html_body, 'html'))

            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
            ic(f"Subscription invoice email sent to {email} successfully.")
            return True
        except Exception as e:
            ic(f"Failed to send subscription invoice email to {email}: {e}")
            logger.error(f"Failed to send subscription invoice email to {email}: {e}")
            return False

    return await asyncio.to_thread(_send)


async def send_shop_deletion_otp_email(
    email: str,
    shop_name: str,
    otp: str,
    user_name: str = "Store Owner",
    shop_id: str = ""
) -> bool:
    subject = f"URGENT: Shop Deletion Verification Code for {shop_name} — InventQ Security"

    plain_body = f"""Hello {user_name},

A request has been initiated to permanently delete your shop: {shop_name} (ID: {shop_id or 'N/A'}).

Your one-time verification code is: {otp}

CRITICAL SECURITY NOTICE:
--------------------------------------------------
- This code will expire in 10 minutes.
- Confirming deletion will immediately unpublish your digital store, disconnect Point of Sale terminals, and cancel active subscription plans.
- Pursuant to Rule 3(1)(h) of the Information Technology Rules, 2021 and the Digital Personal Data Protection (DPDP) Act, 2023, your store logs and commercial GST records will enter a 180-day statutory preservation escrow before permanent cryptographic erasure.
- If you DID NOT request this deletion, DO NOT share this code with anyone. Log into your account immediately, change your password, and report this to support@inventq.in.
--------------------------------------------------

Best regards,
InventQ Security & Merchant Protection Team
https://inventq.in
"""

    html_body = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Security Alert: Shop Deletion OTP</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
      margin: 0; padding: 0; background-color: #f8fafc; color: #1e293b;
    }}
    .wrapper {{
      max-width: 580px; margin: 30px auto; background: #ffffff;
      border: 1px solid #e2e8f0; border-radius: 16px; overflow: hidden;
      box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
    }}
    .header {{
      background: linear-gradient(135deg, #dc2626 0%, #991b1b 100%);
      padding: 28px 32px; color: #ffffff; text-align: center;
    }}
    .header h1 {{ margin: 0; font-size: 20px; font-weight: 800; letter-spacing: -0.02em; }}
    .header p {{ margin: 6px 0 0; font-size: 13px; opacity: 0.9; }}
    .content {{ padding: 32px; }}
    .alert-box {{
      background: #fef2f2; border: 1px solid #fecaca; border-radius: 12px;
      padding: 16px; margin-bottom: 24px; color: #991b1b; font-size: 13px; line-height: 1.5;
    }}
    .otp-card {{
      background: #f1f5f9; border: 2px dashed #cbd5e1; border-radius: 14px;
      padding: 24px; text-align: center; margin: 24px 0;
    }}
    .otp-label {{ font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em; color: #64748b; }}
    .otp-code {{
      font-size: 38px; font-weight: 900; letter-spacing: 0.3em;
      color: #0f172a; margin: 10px 0; font-family: 'Courier New', monospace;
    }}
    .otp-timer {{ font-size: 12px; color: #dc2626; font-weight: 600; }}
    .policy-box {{
      background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px;
      padding: 18px; margin-top: 24px; font-size: 12px; line-height: 1.6; color: #475569;
    }}
    .policy-title {{ font-weight: 700; color: #1e293b; margin-bottom: 6px; font-size: 12.5px; }}
    .footer {{
      padding: 20px 32px; background: #f8fafc; border-top: 1px solid #e2e8f0;
      text-align: center; font-size: 11px; color: #94a3b8;
    }}
  </style>
</head>
<body>
  <div class="wrapper">
    <div class="header">
      <h1>&#9888; Security Alert: Shop Deletion Request</h1>
      <p>InventQ Identity &amp; Store Protection</p>
    </div>

    <div class="content">
      <p style="font-size: 14px; margin-top: 0;">Hello <strong>{user_name}</strong>,</p>
      
      <p style="font-size: 13.5px; line-height: 1.5; color: #334155;">
        A request was submitted to permanently delete the shop <strong>{shop_name}</strong>{f' (ID: {shop_id})' if shop_id else ''}. To authorize this action, please enter the one-time verification code below into your merchant console:
      </p>

      <div class="otp-card">
        <div class="otp-label">One-Time Deletion Verification Code</div>
        <div class="otp-code">{otp}</div>
        <div class="otp-timer">&#9200; Valid for 10 minutes only</div>
      </div>

      <div class="alert-box">
        <strong>Consequences of Shop Deletion:</strong><br>
        &bull; Your digital store and catalog will be immediately unpublished from the marketplace.<br>
        &bull; Active subscriptions and auto-renewals will be cancelled.<br>
        &bull; Staff logins and employee access will be revoked immediately.
      </div>

      <div class="policy-box">
        <div class="policy-title">Statutory Compliance (IT Rules 2021 &amp; DPDP Act 2023)</div>
        Upon verification, your shop will undergo a <strong>Soft Deletion</strong>. In accordance with Rule 3(1)(h) of the Information Technology Rules, 2021 and Section 36 of the CGST Act 2017, audit logs, authentication records, and mandatory tax invoices are preserved in secure escrow for a 180-day statutory retention window before final cryptographic purge.
      </div>

      <p style="font-size: 12.5px; color: #64748b; margin-top: 24px; line-height: 1.5;">
        <strong>Did not request this?</strong> If you did not initiate this deletion request, your credentials may be compromised. Please change your password immediately and contact <a href="mailto:support@inventq.in" style="color: #2563eb;">support@inventq.in</a>.
      </p>
    </div>

    <div class="footer">
      This is an automated security transmission sent to {email}.<br>
      InventQ Platform &bull; Antaris Software Solutions &bull; India
    </div>
  </div>
</body>
</html>
"""

    if not SMTP_USER or not SMTP_PASS:
        ic("--- [DEV MODE / NO SMTP CONFIGURED] Sending Shop Deletion OTP Email ---")
        ic(f"To: {email}")
        ic(f"Shop: {shop_name}")
        ic(f"OTP: {otp}")
        ic("--------------------------------------------------")
        return True

    def _send():
        try:
            msg = MIMEMultipart("alternative")
            msg['From'] = SMTP_USER
            msg['To'] = email
            msg['Subject'] = subject
            msg.attach(MIMEText(plain_body, 'plain'))
            msg.attach(MIMEText(html_body, 'html'))

            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.send_message(msg)
            ic(f"Shop deletion OTP email dispatched to {email} successfully.")
            return True
        except Exception as e:
            ic(f"Failed to dispatch shop deletion OTP email to {email}: {e}")
            logger.error(f"Failed to dispatch shop deletion OTP email to {email}: {e}")
            return False

    return await asyncio.to_thread(_send)


