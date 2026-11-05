import logging
import smtplib
import ssl
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from django.conf import settings

from app.services.pdf_service import MONTH_NAMES

logger = logging.getLogger(__name__)

# Granular SMTP Categories
CATEGORY_SALARY_SLIPS = "salary_slips"
CATEGORY_ATTENDANCE = "attendance"
CATEGORY_LEAVES = "leaves"
CATEGORY_ONBOARDING = "onboarding"
CATEGORY_SECURITY = "security"
CATEGORY_SYSTEM = "system"


def _resolve_company(company: Any = None, company_name: str = "", to_email: str = "") -> Any:
    """Helper to locate the Company instance from available references."""
    if company is not None:
        return company

    try:
        from app.models.company import Company
        if company_name:
            comp = Company.objects.filter(company_name__iexact=company_name.strip()).first()
            if comp:
                return comp

        if to_email and "@" in to_email:
            from app.models.user import User
            user = User.objects.filter(email__iexact=to_email.strip()).first()
            if user and hasattr(user, "company") and user.company:
                return user.company

            from attendance.models import AttendanceEmployee
            att_emp = AttendanceEmployee.objects.filter(email__iexact=to_email.strip()).first()
            if att_emp and getattr(att_emp, "payroll_employee", None):
                p_user = getattr(att_emp.payroll_employee, "user", None)
                if p_user and hasattr(p_user, "company") and p_user.company:
                    return p_user.company
    except Exception:
        pass

    return None


def _get_smtp_config(company: Any = None, category: str | None = None) -> dict:
    """
    Resolve outgoing SMTP parameters.
    If company has custom SMTP enabled and the category is activated, returns custom credentials.
    Otherwise returns default platform SMTP settings.
    """
    if company and getattr(company, "smtp_enabled", False):
        smtp_user = getattr(company, "smtp_user", "") or ""
        smtp_password = getattr(company, "smtp_password", "") or ""
        smtp_host = getattr(company, "smtp_host", "") or "smtp.gmail.com"
        smtp_port = getattr(company, "smtp_port", 587) or 587
        smtp_use_tls = getattr(company, "smtp_use_tls", True)
        smtp_use_ssl = getattr(company, "smtp_use_ssl", False)
        from_name = getattr(company, "smtp_from_name", "") or getattr(company, "company_name", "") or settings.APP_NAME
        categories = getattr(company, "smtp_categories", []) or []

        # If categories list is empty (default all) OR specific category is selected:
        category_allowed = not categories or not category or (category in categories)

        if smtp_user and smtp_password and category_allowed:
            reply_to = smtp_user
            if hasattr(company, "user") and hasattr(company.user, "effective_notification_email"):
                reply_to = company.user.effective_notification_email or smtp_user
            return {
                "host": smtp_host.strip(),
                "port": int(smtp_port),
                "user": smtp_user.strip(),
                "password": smtp_password.strip(),
                "use_tls": bool(smtp_use_tls),
                "use_ssl": bool(smtp_use_ssl),
                "from_name": from_name.strip(),
                "reply_to": reply_to,
                "is_custom": True,
            }

    # Platform default fallback
    reply_to = None
    if company and hasattr(company, "user") and hasattr(company.user, "effective_notification_email"):
        reply_to = company.user.effective_notification_email

    from_name = getattr(company, "company_name", "") if company else settings.APP_NAME
    return {
        "host": settings.SMTP_HOST,
        "port": int(settings.SMTP_PORT),
        "user": settings.SMTP_USER,
        "password": settings.SMTP_PASSWORD,
        "use_tls": True,
        "use_ssl": False,
        "from_name": from_name or settings.APP_NAME,
        "reply_to": reply_to,
        "is_custom": False,
    }


def _send_via_smtp_socket(cfg: dict, msg: MIMEMultipart, to_email: str) -> None:
    """Low-level socket dispatch using TLS, SSL, or plain SMTP."""
    context = ssl.create_default_context()
    timeout = 25
    if cfg["use_ssl"] or cfg["port"] == 465:
        with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=context, timeout=timeout) as server:
            server.login(cfg["user"], cfg["password"])
            server.send_message(msg)
    elif cfg["use_tls"] or cfg["port"] == 587:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=timeout) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(cfg["user"], cfg["password"])
            server.send_message(msg)
    else:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=timeout) as server:
            server.login(cfg["user"], cfg["password"])
            server.send_message(msg)


def _dispatch_email(
    to_email: str,
    subject: str,
    html_body: str,
    company: Any = None,
    company_name: str = "",
    category: str | None = None,
    reply_to: str | None = None,
    attachment_bytes: bytes | None = None,
    attachment_filename: str | None = None,
    attachment_subtype: str = "pdf",
) -> bool:
    """Core email dispatch engine with custom SMTP support and automatic platform fallback."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid destination email: %r", to_email)
        return False

    resolved_company = _resolve_company(company, company_name=company_name, to_email=to_email)
    cfg = _get_smtp_config(resolved_company, category=category)

    # Prepare MIME container
    msg = MIMEMultipart()
    sender_name = cfg["from_name"] or company_name or settings.APP_NAME
    msg["From"] = f"{sender_name} <{cfg['user']}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    final_reply_to = reply_to or cfg.get("reply_to")
    if final_reply_to:
        msg["Reply-To"] = final_reply_to

    msg.attach(MIMEText(html_body, "html"))

    if attachment_bytes and attachment_filename:
        part = MIMEApplication(attachment_bytes, _subtype=attachment_subtype)
        part.add_header("Content-Disposition", "attachment", filename=attachment_filename)
        msg.attach(part)

    # 1. Attempt Custom Company SMTP
    if cfg["is_custom"]:
        try:
            _send_via_smtp_socket(cfg, msg, to_email)
            logger.info("Email sent to %s via custom company SMTP (%s) [%s]", to_email, cfg["user"], category or "general")
            return True
        except Exception as custom_err:
            logger.warning(
                "Custom SMTP (%s) failed for company %s on category %s: %s. Falling back to default platform SMTP.",
                cfg["user"],
                getattr(resolved_company, "company_name", "Unknown"),
                category or "general",
                custom_err,
            )
            # Fallback to Platform Default
            fallback_cfg = {
                "host": settings.SMTP_HOST,
                "port": int(settings.SMTP_PORT),
                "user": settings.SMTP_USER,
                "password": settings.SMTP_PASSWORD,
                "use_tls": True,
                "use_ssl": False,
                "from_name": sender_name,
                "reply_to": final_reply_to,
                "is_custom": False,
            }
            del msg["From"]
            msg["From"] = f"{sender_name} <{fallback_cfg['user']}>"
            cfg = fallback_cfg

    # 2. Platform Default SMTP (or Fallback)
    if not cfg["user"] or not cfg["password"]:
        logger.warning("Default platform SMTP not configured. Skipping email to %s", to_email)
        return False

    try:
        _send_via_smtp_socket(cfg, msg, to_email)
        logger.info("Email sent to %s via default SMTP: %s", to_email, subject)
        return True
    except smtplib.SMTPAuthenticationError:
        logger.error("Default platform SMTP authentication failed.")
        return False
    except Exception:
        logger.exception("Error sending email to %s", to_email)
        return False


def _send_email(
    to_email: str,
    subject: str,
    html_body: str,
    company: Any = None,
    company_name: str = "",
    category: str | None = None,
    reply_to: str | None = None,
) -> bool:
    """Send an HTML email with company/category resolution."""
    return _dispatch_email(
        to_email=to_email,
        subject=subject,
        html_body=html_body,
        company=company,
        company_name=company_name,
        category=category,
        reply_to=reply_to,
    )


def test_smtp_connection(
    host: str,
    port: int,
    user: str,
    password: str,
    use_tls: bool = True,
    use_ssl: bool = False,
    from_name: str = "",
    to_email: str = "",
    company_name: str = "",
) -> tuple[bool, str]:
    """Test custom SMTP credentials and send a test verification email."""
    if not host or not user or not password:
        return False, "Host, email/username, and password are required."

    target_email = to_email.strip() if to_email else user.strip()
    if "@" not in target_email:
        return False, f"Invalid test recipient email address: '{target_email}'."

    display_from = from_name.strip() or company_name.strip() or "PaySlipPro"
    msg = MIMEMultipart()
    msg["From"] = f"{display_from} <{user.strip()}>"
    msg["To"] = target_email
    msg["Subject"] = f"✓ [Test] SMTP Connection Verified - {display_from}"
    msg["Reply-To"] = user.strip()

    test_body = f"""<!DOCTYPE html>
<html>
<body style="font-family: Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 520px; margin: 0 auto; background: #ffffff; border-radius: 14px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #10b981 0%, #059669 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <h2 style="margin: 0; font-size: 20px;">✓ SMTP Connection Verified!</h2>
      <p style="margin: 6px 0 0; opacity: 0.95; font-size: 13px;">PaySlipPro Custom Email Delivery</p>
    </div>
    <div style="padding: 24px 20px; font-size: 14px; line-height: 1.6;">
      <p>Hello,</p>
      <p>This is a test notification confirming that your outgoing email server (<strong>{user}</strong> via <strong>{host}:{port}</strong>) is connected successfully to PaySlipPro for <strong>{company_name or 'your company'}</strong>.</p>
      <div style="background: #f1f5f9; border: 1px solid #e2e8f0; padding: 14px 16px; border-radius: 10px; font-size: 13px; color: #334155; margin: 16px 0;">
        <strong>Host:</strong> {host}:{port}<br>
        <strong>Sender Email:</strong> {user}<br>
        <strong>Security:</strong> {'SSL (Port 465)' if use_ssl else ('TLS / STARTTLS (Port 587)' if use_tls else 'Plain')}<br>
        <strong>Status:</strong> <span style="color: #059669; font-weight: bold;">Connected &amp; Verified</span>
      </div>
      <p style="color: #64748b; font-size: 12px; margin-bottom: 0;">You can now activate and save your preferred email categories in Company Settings.</p>
    </div>
  </div>
</body>
</html>"""
    msg.attach(MIMEText(test_body, "html"))

    cfg = {
        "host": host.strip(),
        "port": int(port),
        "user": user.strip(),
        "password": password.strip(),
        "use_tls": bool(use_tls),
        "use_ssl": bool(use_ssl),
    }

    try:
        _send_via_smtp_socket(cfg, msg, target_email)
        return True, f"Verification email sent successfully to {target_email}!"
    except smtplib.SMTPAuthenticationError:
        return False, (
            f"Authentication failed for '{user}'. "
            "If using Gmail, 2-Step Verification must be enabled, and you must use a 16-character 'App Password' "
            "(Google Account > Security > 2-Step Verification > App Passwords), NOT your normal account password."
        )
    except (smtplib.SMTPConnectError, TimeoutError, ConnectionRefusedError) as conn_err:
        return False, f"Could not connect to {host}:{port}: {conn_err}. Please verify the host name and port."
    except Exception as ex:
        return False, f"SMTP error: {str(ex)}"


def send_password_reset_email(to_email: str, reset_code: str) -> bool:
    """Send password reset code to user via email."""
    html_body = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #000000; color: white; padding: 20px; text-align: center; border-radius: 8px 8px 0 0;">
            <h2 style="margin: 0;">Password Reset</h2>
        </div>
        <div style="padding: 20px; border: 1px solid #ddd; border-top: none; border-radius: 0 0 8px 8px;">
            <p>You requested a password reset. Use the code below to reset your password:</p>
            <div style="background: #f5f5f5; border: 2px solid #000; border-radius: 8px; padding: 20px; text-align: center; margin: 20px 0;">
                <span style="font-size: 32px; font-weight: bold; letter-spacing: 6px; color: #000;">{reset_code}</span>
            </div>
            <p>This code expires in <strong>15 minutes</strong>.</p>
            <p>If you did not request this, please ignore this email.</p>
        </div>
        <p style="font-size: 11px; color: #999; text-align: center; margin-top: 10px;">
            This is an automated email. Please do not reply directly.
        </p>
    </div>
    """
    return _send_email(to_email, "Password Reset Code", html_body, category=CATEGORY_SECURITY)


def send_salary_slip_email(
    to_email: str,
    employee_name: str,
    month: int,
    year: int,
    pdf_bytes: bytes,
    company_name: str = "",
    company: Any = None,
) -> bool:
    """Send salary slip PDF to employee via email.

    Args:
        to_email: Employee's email address.
        employee_name: Employee's full name for the greeting.
        month: Salary slip month (1-12).
        year: Salary slip year.
        pdf_bytes: Generated PDF content.
        company_name: Company name for the email body.
        company: Optional Company model instance.

    Returns:
        True if email sent successfully, False otherwise.
    """
    if not to_email or "@" not in to_email:
        logger.warning("Invalid email address: %s", to_email)
        return False

    month_name = MONTH_NAMES[month] if 1 <= month <= 12 else str(month)
    sender_name = company_name or getattr(company, "company_name", "") or settings.APP_NAME

    # Professional HTML email body
    html_body = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #1e3a5f; color: white; padding: 20px; text-align: center; border-radius: 8px 8px 0 0;">
            <h2 style="margin: 0;">{sender_name}</h2>
        </div>
        <div style="padding: 20px; border: 1px solid #ddd; border-top: none; border-radius: 0 0 8px 8px;">
            <p>Dear <strong>{employee_name}</strong>,</p>
            <p>Please find attached your salary slip for <strong>{month_name} {year}</strong>.</p>
            <p>If you have any questions regarding your salary, please contact the HR department.</p>
            <br>
            <p>Best regards,<br><strong>HR Department</strong><br>{sender_name}</p>
        </div>
        <p style="font-size: 11px; color: #999; text-align: center; margin-top: 10px;">
            This is an automated email. Please do not reply directly.
        </p>
    </div>
    """

    emp_name_clean = employee_name.replace(" ", "_")
    pdf_filename = f"{emp_name_clean}_SalarySlip_{month_name}{year}.pdf"

    return _dispatch_email(
        to_email=to_email,
        subject=f"Salary Slip - {month_name} {year}",
        html_body=html_body,
        company=company,
        company_name=company_name,
        category=CATEGORY_SALARY_SLIPS,
        attachment_bytes=pdf_bytes,
        attachment_filename=pdf_filename,
        attachment_subtype="pdf",
    )


def send_employee_registration_invitation_email(
    to_email: str,
    employee_name: str,
    employee_code: str,
    portal_url: str,
    company_name: str = "",
    invitation_token: str = "",
) -> bool:
    """Send Biometric & Attendance portal onboarding invitation email to employee."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid email address for invitation: %s", to_email)
        return False

    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Welcome to {sender_name} - Biometric & Attendance Portal Registration"

    import urllib.parse
    base_portal = portal_url.split('?')[0].rstrip('/')
    if not invitation_token:
        return False
    registration_url = f"{base_portal}?tab=onboard&invite={urllib.parse.quote(invitation_token)}#invite={urllib.parse.quote(invitation_token)}"
    from html import escape
    sender_name, employee_name, employee_code, to_email = (
        escape(str(value)) for value in (sender_name, employee_name, employee_code, to_email)
    )
    registration_url = escape(registration_url, quote=True)

    html_body = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b; }}
        .card {{ max-width: 580px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06); }}
        .header {{ background: linear-gradient(135deg, #4f46e5 0%, #3b82f6 100%); color: #ffffff; padding: 28px 24px; text-align: center; }}
        .body {{ padding: 28px 24px; }}
        .badge-box {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 16px 20px; margin: 20px 0; }}
        .btn {{ display: inline-block; background: linear-gradient(135deg, #4f46e5 0%, #3b82f6 100%); color: #ffffff !important; text-decoration: none; padding: 14px 28px; border-radius: 12px; font-weight: 800; font-size: 14px; box-shadow: 0 4px 12px rgba(79,70,229,0.3); }}
        .footer {{ background: #f8fafc; border-top: 1px solid #e2e8f0; padding: 14px; text-align: center; font-size: 11px; color: #94a3b8; }}
      </style>
    </head>
    <body>
      <div class="card">
        <div class="header">
          <h1 style="margin: 0; font-size: 22px; font-weight: 800;">{sender_name}</h1>
          <p style="margin: 4px 0 0 0; font-size: 13px; opacity: 0.95;">Attendance & Biometric Portal Registration</p>
        </div>
        <div class="body">
          <p style="margin-top: 0; font-size: 15px;">Dear <strong>{employee_name}</strong>,</p>
          <p style="font-size: 14px; color: #475569; line-height: 1.6;">
            Welcome to <strong>{sender_name}</strong>! You have been registered in our employee management system.
            Your profile details have already been prepared. Please complete your registration by capturing your biometric face photo and creating your password.
          </p>

          <div class="badge-box">
            <p style="margin: 0 0 10px 0; font-size: 11px; font-weight: 800; text-transform: uppercase; color: #64748b; letter-spacing: 0.5px;">Your Pre-Filled Employee Credentials</p>
            <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
              <tr>
                <td style="padding: 4px 0; color: #64748b;">Employee ID:</td>
                <td style="padding: 4px 0; text-align: right;"><strong style="font-family: monospace; background: #e2e8f0; padding: 2px 8px; border-radius: 6px; color: #0f172a;">{employee_code}</strong></td>
              </tr>
              <tr>
                <td style="padding: 4px 0; color: #64748b;">Registered Email:</td>
                <td style="padding: 4px 0; text-align: right;"><strong style="color: #0f172a;">{to_email}</strong></td>
              </tr>
            </table>
          </div>

          <div style="text-align: center; margin: 28px 0 20px 0;">
            <a href="{registration_url}" target="_blank" class="btn">
              Set Up Biometric & Attendance Portal 🚀
            </a>
          </div>

          <p style="font-size: 12px; color: #94a3b8; text-align: center; margin: 12px 0 24px 0;">
            Or open this link directly in your browser: <br>
            <a href="{registration_url}" style="color: #4f46e5; word-break: break-all;">{registration_url}</a>
          </p>

          <hr style="border: none; border-top: 1px solid #f1f5f9; margin: 20px 0;">
          <p style="font-size: 13px; color: #64748b; margin-bottom: 0; line-height: 1.5;">
            Best regards,<br>
            <strong>HR & Administration Team</strong><br>
            {sender_name}
          </p>
        </div>
        <div class="footer">
          This is an automated invitation email from {sender_name}. Please do not reply directly.
        </div>
      </div>
    </body>
    </html>
    """
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ONBOARDING)


def send_leave_request_notification_email(
    to_email: str,
    employee_name: str,
    employee_email: str,
    request_type: str,
    start_date: str,
    end_date: str,
    duration_hours: float | None,
    reason: str,
    request_id: int,
    company_name: str = "",
    base_api_url: str = "http://localhost:8000",
    from_time: str = "",
    to_time: str = "",
) -> bool:
    """Send leave request approval email notification to MD/Admin."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid admin email for leave notification: %s", to_email)
        return False

    sender_name = company_name or getattr(settings, "APP_NAME", "Pavishna Tech Solutions")
    type_labels = {
        'SICK': 'Sick Leave',
        'CASUAL': 'Casual Leave',
        'HALF_DAY': 'Half Day Leave',
        'PERMISSION': 'Permission Request'
    }
    type_label = type_labels.get(request_type.upper(), request_type)
    subject = f"🔔 Leave Request - {employee_name} ({type_label})"

    # Format duration and request badge colors
    req_upper = request_type.upper()
    if req_upper == 'PERMISSION':
        if from_time and to_time:
            duration_str = f"{from_time} – {to_time} ({duration_hours or 2} Hours)"
        else:
            duration_str = f"{duration_hours or 2} Hours"
        badge_bg = '#3b1d54'
        badge_color = '#d8b4fe'
        badge_border = '#7e22ce'
    elif req_upper == 'HALF_DAY':
        duration_str = "Half Day (0.5 Day)"
        badge_bg = '#452203'
        badge_color = '#fcd34d'
        badge_border = '#b45309'
    elif req_upper == 'SICK':
        try:
            from datetime import datetime
            d1 = datetime.strptime(start_date, '%Y-%m-%d')
            d2 = datetime.strptime(end_date, '%Y-%m-%d')
            days_count = max(1, (d2 - d1).days + 1)
            duration_str = f"{days_count} Day{'s' if days_count > 1 else ''}"
        except Exception:
            duration_str = "1 Day"
        badge_bg = '#3b1d28'
        badge_color = '#fca5a5'
        badge_border = '#b91c1c'
    else:
        try:
            from datetime import datetime
            d1 = datetime.strptime(start_date, '%Y-%m-%d')
            d2 = datetime.strptime(end_date, '%Y-%m-%d')
            days_count = max(1, (d2 - d1).days + 1)
            duration_str = f"{days_count} Day{'s' if days_count > 1 else ''}"
        except Exception:
            duration_str = "1 Day"
        badge_bg = '#1e295d'
        badge_color = '#93c5fd'
        badge_border = '#2563eb'

    from html import escape
    try:
        from datetime import datetime
        d_start = datetime.strptime(start_date, '%Y-%m-%d')
        date_param = f"&month={d_start.month}&year={d_start.year}"
    except Exception:
        date_param = ""

    frontend_base = getattr(settings, "FRONTEND_URL", "http://localhost:5173").rstrip('/')
    action_url = escape(f"{frontend_base}/attendance?leave_request={request_id}{date_param}", quote=True)
    employee_name_esc, employee_email_esc, reason_esc, sender_name_esc = (
        escape(str(value)) for value in (employee_name, employee_email, reason, sender_name)
    )
    type_label_esc, start_date_esc, end_date_esc, duration_str_esc = (
        escape(str(value)) for value in (type_label, start_date, end_date, duration_str)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>New Leave Request</title>
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b0f19; margin: 0; padding: 24px 12px; color: #f1f5f9; -webkit-font-smoothing: antialiased;">
  <!-- Outer Table Wrapper for 100% email client centering -->
  <table role="presentation" border="0" cellpadding="0" cellspacing="0" width="100%" style="background-color: #0b0f19; width: 100%;">
    <tr>
      <td align="center" style="padding: 0;">
        <!-- Main Card Container -->
        <table role="presentation" border="0" cellpadding="0" cellspacing="0" width="100%" style="max-width: 460px; margin: 0 auto; background-color: #111827; border: 1px solid #1f2937; border-radius: 16px; overflow: hidden; box-shadow: 0 16px 36px rgba(0,0,0,0.5);">
          <!-- Header Banner -->
          <tr>
            <td align="center" style="background: linear-gradient(135deg, #6366f1 0%, #8b5cf6 100%); padding: 24px 20px; color: #ffffff; text-align: center;">
              <div style="font-size: 21px; font-weight: 800; letter-spacing: -0.2px; line-height: 1.3; margin: 0 0 4px 0;">
                &#x1F4CB; New Leave Request
              </div>
              <div style="font-size: 13px; font-weight: 500; opacity: 0.95; color: #f3e8ff;">
                {sender_name_esc}
              </div>
            </td>
          </tr>
          <!-- Body Content -->
          <tr>
            <td style="padding: 24px 20px;">
              <div style="font-size: 15px; font-weight: 700; color: #ffffff; margin-bottom: 4px;">
                Dear MD,
              </div>
              <div style="font-size: 13px; color: #94a3b8; margin-bottom: 20px; line-height: 1.5;">
                A new leave request needs your approval:
              </div>

              <!-- Information Details Grid -->
              <table role="presentation" border="0" cellpadding="0" cellspacing="0" width="100%" style="border-collapse: separate; border-spacing: 0; background-color: #1e293b; border: 1px solid #334155; border-radius: 12px; overflow: hidden; margin-bottom: 24px;">
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-bottom: 1px solid #334155; border-right: 1px solid #334155; vertical-align: middle; white-space: nowrap;">
                    &#x1F464;&nbsp; Employee
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #ffffff; font-size: 13px; font-weight: 700; border-bottom: 1px solid #334155; vertical-align: middle; word-break: break-word;">
                    {employee_name_esc}
                  </td>
                </tr>
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-bottom: 1px solid #334155; border-right: 1px solid #334155; vertical-align: middle; white-space: nowrap;">
                    &#x1F4E7;&nbsp; Email
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #60a5fa; font-size: 13px; font-weight: 600; border-bottom: 1px solid #334155; vertical-align: middle; word-break: break-word;">
                    <a href="mailto:{employee_email_esc}" style="color: #60a5fa !important; text-decoration: none; font-weight: 600;">{employee_email_esc}</a>
                  </td>
                </tr>
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-bottom: 1px solid #334155; border-right: 1px solid #334155; vertical-align: middle; white-space: nowrap;">
                    &#x1F4DD;&nbsp; Type
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #ffffff; font-size: 13px; font-weight: 600; border-bottom: 1px solid #334155; vertical-align: middle;">
                    <span style="display: inline-block; background-color: {badge_bg}; color: {badge_color}; border: 1px solid {badge_border}; padding: 3px 10px; border-radius: 6px; font-size: 12px; font-weight: 700;">
                      {type_label_esc}
                    </span>
                  </td>
                </tr>
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-bottom: 1px solid #334155; border-right: 1px solid #334155; vertical-align: middle; white-space: nowrap;">
                    &#x1F4C5;&nbsp; From
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #ffffff; font-size: 13px; font-weight: 700; border-bottom: 1px solid #334155; vertical-align: middle;">
                    {start_date_esc}
                  </td>
                </tr>
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-bottom: 1px solid #334155; border-right: 1px solid #334155; vertical-align: middle; white-space: nowrap;">
                    &#x1F4C5;&nbsp; To
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #ffffff; font-size: 13px; font-weight: 700; border-bottom: 1px solid #334155; vertical-align: middle;">
                    {end_date_esc}
                  </td>
                </tr>
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-bottom: 1px solid #334155; border-right: 1px solid #334155; vertical-align: middle; white-space: nowrap;">
                    &#x23F1;&#xFE0F;&nbsp; Days/Hours
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #38bdf8; font-size: 13px; font-weight: 700; border-bottom: 1px solid #334155; vertical-align: middle;">
                    {duration_str_esc}
                  </td>
                </tr>
                <tr>
                  <td style="width: 36%; min-width: 120px; padding: 12px 14px; background-color: #162032; color: #94a3b8; font-size: 12px; font-weight: 700; border-right: 1px solid #334155; vertical-align: top; white-space: nowrap;">
                    &#x1F4AC;&nbsp; Reason
                  </td>
                  <td style="padding: 12px 16px; background-color: #1e293b; color: #f8fafc; font-size: 13px; font-weight: 500; line-height: 1.5; vertical-align: top; word-break: break-word;">
                    {reason_esc}
                  </td>
                </tr>
              </table>

              <!-- Action Section Header -->
              <div style="text-align: center; margin: 0 0 14px 0;">
                <span style="font-size: 13px; font-weight: 800; color: #e2e8f0; letter-spacing: 0.3px;">
                  Take Action:
                </span>
              </div>

              <!-- Two Equal Action Buttons in a Rigid Table Layout (Guaranteed 16px Gap) -->
              <table role="presentation" border="0" cellpadding="0" cellspacing="0" width="100%" style="margin: 0 auto; max-width: 380px;">
                <tr>
                  <td align="center" width="50%" style="padding: 0 8px 0 0;">
                    <a href="{action_url}" target="_blank" style="display: block; width: 100%; box-sizing: border-box; background-color: #10b981; color: #ffffff !important; text-decoration: none; padding: 13px 14px; border-radius: 10px; font-weight: 800; font-size: 13px; text-align: center; letter-spacing: 0.5px; box-shadow: 0 4px 14px rgba(16, 185, 129, 0.4);">
                      &#x2705;&nbsp; APPROVE
                    </a>
                  </td>
                  <td align="center" width="50%" style="padding: 0 0 0 8px;">
                    <a href="{action_url}" target="_blank" style="display: block; width: 100%; box-sizing: border-box; background-color: #ef4444; color: #ffffff !important; text-decoration: none; padding: 13px 14px; border-radius: 10px; font-weight: 800; font-size: 13px; text-align: center; letter-spacing: 0.5px; box-shadow: 0 4px 14px rgba(239, 68, 68, 0.4);">
                      &#x274C;&nbsp; REJECT
                    </a>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <!-- Footer -->
          <tr>
            <td align="center" style="background-color: #0b0f19; border-top: 1px solid #1f2937; padding: 14px 20px; text-align: center; font-size: 11px; color: #64748b;">
              {sender_name_esc} &bull; HR System
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_LEAVES)


def send_leave_decision_email(
    to_email: str,
    employee_name: str,
    request_type: str,
    start_date: str,
    end_date: str,
    status: str,
    admin_remarks: str = "",
    company_name: str = "",
) -> bool:
    """Notify the employee once HR approves or rejects their leave/permission request."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid employee email for leave decision notice: %s", to_email)
        return False

    from html import escape

    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    type_labels = {
        'SICK': 'Sick Leave', 'CASUAL': 'Casual Leave',
        'HALF_DAY': 'Half Day Leave', 'PERMISSION': 'Permission Request',
    }
    type_label = type_labels.get(request_type.upper(), request_type)
    approved = status.upper() == 'APPROVED'
    subject = f"{'✅ Approved' if approved else '❌ Rejected'}: Your {type_label} Request"
    badge_bg, badge_color, badge_border = ('#064e3b', '#6ee7b7', '#059669') if approved else ('#450a0a', '#fca5a5', '#dc2626')

    employee_name_esc, type_label_esc, start_date_esc, end_date_esc, sender_name_esc, remarks_esc = (
        escape(str(v)) for v in (employee_name, type_label, start_date, end_date, sender_name, admin_remarks or '-')
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #4f46e5 0%, #3b82f6 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Leave &amp; Permission Request Update</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear <strong>{employee_name_esc}</strong>,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">Your request has been reviewed:</p>
      <div style="text-align: center; margin: 16px 0;">
        <span style="display: inline-block; background-color: {badge_bg}; color: {badge_color}; border: 1px solid {badge_border}; padding: 6px 16px; border-radius: 8px; font-size: 14px; font-weight: 800;">
          {'APPROVED' if approved else 'REJECTED'}
        </span>
      </div>
      <table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Type</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{type_label_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">From</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{start_date_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">To</td><td style="padding: 10px 14px; text-align: right; font-weight: 700;">{end_date_esc}</td></tr>
      </table>
      {f'<p style="font-size: 12px; color: #64748b; margin-top: 16px;"><strong>Admin remarks:</strong> {remarks_esc}</p>' if admin_remarks else ''}
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_LEAVES)


def send_missed_checkout_email(
    to_email: str, employee_name: str, date_str: str, check_in: str, company_name: str = "",
) -> bool:
    """Notify HR that an employee punched in but never punched out that day."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for missed-checkout notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Missed Punch-Out: {employee_name} on {date_str}"
    employee_name_esc, date_str_esc, check_in_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, check_in or '-', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #f59e0b 0%, #d97706 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-Out Alert</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        <strong>{employee_name_esc}</strong> checked in but never checked out. Please review and correct their
        check-out time from the Attendance page.
      </p>
      <table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Date</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{date_str_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Check-In</td><td style="padding: 10px 14px; text-align: right; font-weight: 700;">{check_in_esc}</td></tr>
      </table>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkin_email(
    to_email: str, employee_name: str, date_str: str, expected_time: str = "", company_name: str = "",
) -> bool:
    """Notify HR that an employee has missed punching in for their scheduled shift."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for missed-checkin notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Missed Punch-In Alert: {employee_name} on {date_str}"
    employee_name_esc, date_str_esc, expected_time_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, expected_time or 'Shift Start', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-In Alert</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        <strong>{employee_name_esc}</strong> has not recorded a Check-In for today's shift. Please check if the employee
        is present or adjust their attendance record from the Attendance Management page.
      </p>
      <table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Date</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{date_str_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Scheduled In Time</td><td style="padding: 10px 14px; text-align: right; font-weight: 700;">{expected_time_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Current Status</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; color: #dc2626;">Missing Check-In</td></tr>
      </table>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkin_reminder_email(
    to_email: str, employee_name: str, date_str: str, expected_time: str = "", company_name: str = "",
) -> bool:
    """Remind the employee themselves that they have not punched in yet today."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid employee email for missed-checkin reminder: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Reminder: You haven't punched in today ({date_str})"
    employee_name_esc, date_str_esc, expected_time_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, expected_time or 'Shift Start', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-In Reminder</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear <strong>{employee_name_esc}</strong>,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        Our system noticed that you haven't punched in for work today (<strong>{date_str_esc}</strong>, scheduled at <strong>{expected_time_esc}</strong>).
        If you are at the office, please punch in right away via the Attendance Portal or contact HR if you are on leave or forgot.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkout_reminder_email(
    to_email: str, employee_name: str, date_str: str, check_in: str, company_name: str = "",
) -> bool:
    """Remind the employee themselves that they forgot to punch out."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid employee email for missed-checkout reminder: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Reminder: You didn't punch out on {date_str}"
    employee_name_esc, date_str_esc, check_in_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, check_in or '-', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #f59e0b 0%, #d97706 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-Out</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear <strong>{employee_name_esc}</strong>,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        You checked in on <strong>{date_str_esc}</strong> at <strong>{check_in_esc}</strong> but we didn't see a
        check-out. HR has been notified and will correct your record - please reach out to them if the check-in
        itself looks wrong.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkin_email(
    to_email: str, employee_name: str, date_str: str, expected_time: str = "", company_name: str = "",
) -> bool:
    """Notify HR that an employee has missed punching in for their scheduled shift."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for missed-checkin notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Missed Punch-In Alert: {employee_name} on {date_str}"
    employee_name_esc, date_str_esc, expected_time_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, expected_time or 'Shift Start', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-In Alert</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        <strong>{employee_name_esc}</strong> has not recorded a Check-In for today's shift. Please check if the employee
        is present or adjust their attendance record from the Attendance Management page.
      </p>
      <table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Date</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{date_str_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Scheduled In Time</td><td style="padding: 10px 14px; text-align: right; font-weight: 700;">{expected_time_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Current Status</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; color: #dc2626;">Missing Check-In</td></tr>
      </table>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkin_reminder_email(
    to_email: str, employee_name: str, date_str: str, expected_time: str = "", company_name: str = "",
) -> bool:
    """Remind the employee themselves that they have not punched in yet today."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid employee email for missed-checkin reminder: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Reminder: You haven't punched in today ({date_str})"
    employee_name_esc, date_str_esc, expected_time_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, expected_time or 'Shift Start', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-In Reminder</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear <strong>{employee_name_esc}</strong>,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        Our system noticed that you haven't punched in for work today (<strong>{date_str_esc}</strong>, scheduled at <strong>{expected_time_esc}</strong>).
        If you are at the office, please punch in right away via the Attendance Portal or contact HR if you are on leave or forgot.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkin_email(
    to_email: str, employee_name: str, date_str: str, expected_time: str = "", company_name: str = "",
) -> bool:
    """Notify HR that an employee has missed punching in for their scheduled shift."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for missed-checkin notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Missed Punch-In Alert: {employee_name} on {date_str}"
    employee_name_esc, date_str_esc, expected_time_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, expected_time or 'Shift Start', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-In Alert</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        <strong>{employee_name_esc}</strong> has not recorded a Check-In for today's shift. Please check if the employee
        is present or adjust their attendance record from the Attendance Management page.
      </p>
      <table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Date</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{date_str_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Scheduled In Time</td><td style="padding: 10px 14px; text-align: right; font-weight: 700;">{expected_time_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Current Status</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; color: #dc2626;">Missing Check-In</td></tr>
      </table>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


def send_missed_checkin_reminder_email(
    to_email: str, employee_name: str, date_str: str, expected_time: str = "", company_name: str = "",
) -> bool:
    """Remind the employee themselves that they have not punched in yet today."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid employee email for missed-checkin reminder: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    subject = f"Reminder: You haven't punched in today ({date_str})"
    employee_name_esc, date_str_esc, expected_time_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, date_str, expected_time or 'Shift Start', sender_name)
    )

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Missed Punch-In Reminder</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear <strong>{employee_name_esc}</strong>,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        Our system noticed that you haven't punched in for work today (<strong>{date_str_esc}</strong>, scheduled at <strong>{expected_time_esc}</strong>).
        If you are at the office, please punch in right away via the Attendance Portal or contact HR if you are on leave or forgot.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ATTENDANCE)


_PLAN_EXPIRY_COPY = {
    "7d": ("Plan Expiring Soon", "will expire in {when}"),
    "48h": ("Plan Expiring Tomorrow", "expires tomorrow"),
    "24h": ("Plan Expiring Today", "expires today"),
    "expired": ("Plan Expired", "has expired"),
}


def send_plan_expiry_notice_email(
    to_email: str, plan_name: str, stage: str, expires_at_str: str, when: str = "", company_name: str = "",
) -> bool:
    """Notify HR that the subscription plan is expiring soon or has expired."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for plan-expiry notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    heading, phrase_template = _PLAN_EXPIRY_COPY.get(stage, _PLAN_EXPIRY_COPY["7d"])
    phrase = phrase_template.format(when=when or "a few days")
    plan_name_esc, expires_at_esc, sender_name_esc = (
        escape(str(v)) for v in (plan_name, expires_at_str, sender_name)
    )
    subject = f"{heading}: {plan_name} Plan"

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #f43f5e 0%, #be123c 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">{heading}</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        Your <strong>{plan_name_esc}</strong> plan {phrase} (on {expires_at_esc}). Renew from Settings to avoid any
        work interruption.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_SYSTEM)


def send_slip_generation_summary_email(
    to_email: str, count: int, month_name: str, year: int, company_name: str = "",
) -> bool:
    """Notify HR that a bulk salary-slip generation run has completed."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for slip-generation summary: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    month_name_esc, sender_name_esc = (escape(str(v)) for v in (month_name, sender_name))
    subject = f"{count} Salary Slip{'s' if count != 1 else ''} Generated - {month_name} {year}"

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #10b981 0%, #047857 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Salary Slips Generated</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        <strong>{count}</strong> salary slip{'s' if count != 1 else ''} {'were' if count != 1 else 'was'} generated
        for <strong>{month_name_esc} {year}</strong>.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_SALARY_SLIPS)


def send_slip_generated_email(
    to_email: str, employee_name: str, month_name: str, year: int, company_name: str = "",
) -> bool:
    """Notify HR that a single employee's salary slip was generated."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for single slip-generation notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    employee_name_esc, month_name_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, month_name, sender_name)
    )
    subject = f"Salary Slip Generated - {employee_name} ({month_name} {year})"

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #10b981 0%, #047857 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Salary Slip Generated</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        A salary slip for <strong>{employee_name_esc}</strong> was generated for <strong>{month_name_esc} {year}</strong>.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_SALARY_SLIPS)


def send_slip_emailed_notice_email(
    to_email: str, employee_name: str, month_name: str, year: int, company_name: str = "",
) -> bool:
    """Notify HR that a salary slip was emailed out to an employee."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for slip-emailed notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    employee_name_esc, month_name_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, month_name, sender_name)
    )
    subject = f"Salary Slip Emailed - {employee_name} ({month_name} {year})"

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #0ea5e9 0%, #0369a1 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">Salary Slip Emailed</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <p style="font-size: 13px; color: #475569; line-height: 1.6;">
        The salary slip for <strong>{employee_name_esc}</strong> ({month_name_esc} {year}) was emailed to their
        registered address.
      </p>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_SALARY_SLIPS)


def send_employee_added_notice_email(
    to_email: str, employee_name: str, employee_code: str, designation: str = "", company_name: str = "",
) -> bool:
    """Notify HR that a new employee record was created."""
    if not to_email or "@" not in to_email:
        logger.warning("Invalid HR email for employee-added notice: %s", to_email)
        return False

    from html import escape
    sender_name = company_name or getattr(settings, "APP_NAME", "Pay Slip Pro")
    employee_name_esc, employee_code_esc, designation_esc, sender_name_esc = (
        escape(str(v)) for v in (employee_name, employee_code, designation or "-", sender_name)
    )
    subject = f"New Employee Added - {employee_name} ({employee_code})"

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
  <div style="max-width: 460px; margin: 0 auto; background-color: #ffffff; border-radius: 16px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(0,0,0,0.06);">
    <div style="background: linear-gradient(135deg, #6366f1 0%, #4338ca 100%); color: #ffffff; padding: 24px 20px; text-align: center;">
      <div style="font-size: 20px; font-weight: 800;">{sender_name_esc}</div>
      <div style="font-size: 13px; opacity: 0.95; margin-top: 4px;">New Employee Added</div>
    </div>
    <div style="padding: 24px 20px;">
      <p style="margin-top: 0; font-size: 14px;">Dear HR,</p>
      <table style="width: 100%; border-collapse: collapse; font-size: 13px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Name</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{employee_name_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b; border-bottom: 1px solid #e2e8f0;">Employee Code</td><td style="padding: 10px 14px; text-align: right; font-weight: 700; border-bottom: 1px solid #e2e8f0;">{employee_code_esc}</td></tr>
        <tr><td style="padding: 10px 14px; color: #64748b;">Designation</td><td style="padding: 10px 14px; text-align: right; font-weight: 700;">{designation_esc}</td></tr>
      </table>
      <p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Best regards,<br><strong>HR &amp; Administration Team</strong><br>{sender_name_esc}</p>
    </div>
  </div>
</body>
</html>"""
    return _send_email(to_email, subject, html_body, company_name=company_name, category=CATEGORY_ONBOARDING)
