"""
Email Sender - Sends daily lead notifications via Gmail SMTP
"""

import smtplib
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

logger = logging.getLogger(__name__)

HIGH_PRIORITY_THRESHOLD = 80


class EmailSender:
    def __init__(self, smtp_server, smtp_port, sender_email, app_password):
        self.smtp_server = smtp_server
        self.smtp_port = smtp_port
        self.sender_email = sender_email
        self.app_password = app_password

    def send_lead_notification(self, to_emails, results, date, sheet_url=""):
        """Send daily lead notification email. Includes a big obvious
        link to the Google Sheet so the team can click through straight
        from Gmail."""
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"[Leads Agent] Daily Lead Report - {date}"
            msg["From"] = self.sender_email
            msg["To"] = ", ".join(to_emails)

            # Build email content
            html_content = self._build_html_email(results, date, sheet_url)
            text_content = self._build_text_email(results, date, sheet_url)

            msg.attach(MIMEText(text_content, "plain"))
            msg.attach(MIMEText(html_content, "html"))

            # Send email
            with smtplib.SMTP(self.smtp_server, self.smtp_port) as server:
                server.starttls()
                server.login(self.sender_email, self.app_password)
                server.send_message(msg)

            logger.info(f"Email sent to {len(to_emails)} recipients")
            return True

        except Exception as e:
            logger.error(f"Email send failed: {e}")
            return False

    def _build_html_email(self, results, date, sheet_url=""):
        """Build HTML email body"""
        total_new = sum(r["new"] for r in results.values())
        total_all = sum(r["total"] for r in results.values())

        sheet_button_html = ""
        if sheet_url:
            sheet_button_html = f"""
            <div style="text-align: center; margin: 25px 0;">
                <a href="{sheet_url}"
                   style="display: inline-block; background: #2c7be5; color: white;
                          padding: 14px 28px; text-decoration: none; border-radius: 5px;
                          font-size: 16px; font-weight: bold;">
                    📊 Open Google Sheet with All Leads
                </a>
            </div>
            <p style="text-align: center; font-size: 12px; color: #7f8c8d;">
                <a href="{sheet_url}" style="color: #2c7be5;">{sheet_url}</a>
            </p>
            """

        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; margin: 20px; }}
                .header {{ background: #2c3e50; color: white; padding: 20px; border-radius: 5px; }}
                .summary {{ background: #ecf0f1; padding: 20px; margin: 20px 0; border-radius: 5px; }}
                .source {{ margin: 15px 0; padding: 15px; border-left: 4px solid #3498db; background: #f9f9f9; }}
                .source.success {{ border-left-color: #27ae60; }}
                .source.failed {{ border-left-color: #e74c3c; }}
                .stats {{ display: flex; gap: 20px; }}
                .stat {{ background: white; padding: 10px 20px; border-radius: 5px; text-align: center; }}
                .stat-number {{ font-size: 24px; font-weight: bold; color: #2c3e50; }}
                .new-badge {{ background: #27ae60; color: white; padding: 2px 8px; border-radius: 10px; font-size: 12px; }}
            </style>
        </head>
        <body>
            <div class="header">
                <h1>Daily Lead Report</h1>
                <p>{date} | Total: {total_all} leads | New: {total_new} leads</p>
            </div>

            {sheet_button_html}

            <div class="summary">
                <h2>Summary</h2>
                <div class="stats">
                    <div class="stat">
                        <div class="stat-number">{total_new}</div>
                        <div>New Leads</div>
                    </div>
                    <div class="stat">
                        <div class="stat-number">{total_all}</div>
                        <div>Total Leads</div>
                    </div>
                </div>
            </div>

            <h2>By Source</h2>
        """

        for source, data in results.items():
            status_class = "success" if data["status"] == "success" else "failed"
            status_text = "Success" if data["status"] == "success" else "Failed"

            html += f"""
            <div class="source {status_class}">
                <h3>{source.upper()} <span class="new-badge">{status_text}</span></h3>
                <p><strong>{data["new"]} new</strong> / {data["total"]} total leads</p>
            </div>
            """

        html += """
            <div style="margin-top: 30px; padding: 15px; background: #fff3cd; border-radius: 5px;">
                <p><strong>Note:</strong> This is an automated report from the Lead Generation Agent.</p>
                <p>Configure your Google Sheets to view detailed lead data.</p>
            </div>
        </body>
        </html>
        """

        return html

    def _build_text_email(self, results, date, sheet_url=""):
        """Build plain text email body"""
        total_new = sum(r["new"] for r in results.values())
        total_all = sum(r["total"] for r in results.values())

        text = f"""
DAILY LEAD REPORT - {date}
{"=" * 50}
"""
        if sheet_url:
            text += f"""
>>> OPEN THE GOOGLE SHEET: {sheet_url}

"""

        text += f"""
SUMMARY
-------
Total Leads: {total_all}
New Leads: {total_new}

BY SOURCE
---------
"""

        for source, data in results.items():
            status = "OK" if data["status"] == "success" else "FAILED"
            text += f"{source.upper()}: [{status}] {data['new']} new / {data['total']} total\n"

        text += """
---
This is an automated report from the Lead Generation Agent.
"""

        return text

    def send_high_priority_alert(self, to_emails, leads, source):
        """Send immediate alert for high-priority leads"""
        if not leads:
            return True

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = (
                f"[Leads Alert] {len(leads)} High-Priority {source.upper()} Leads Found!"
            )
            msg["From"] = self.sender_email
            msg["To"] = ", ".join(to_emails)

            html_content = self._build_priority_alert_html(leads, source)
            text_content = self._build_priority_alert_text(leads, source)

            msg.attach(MIMEText(text_content, "plain"))
            msg.attach(MIMEText(html_content, "html"))

            with smtplib.SMTP(self.smtp_server, self.smtp_port) as server:
                server.starttls()
                server.login(self.sender_email, self.app_password)
                server.send_message(msg)

            logger.info(
                f"Priority alert sent to {len(to_emails)} recipients for {len(leads)} leads"
            )
            return True

        except Exception as e:
            logger.error(f"Priority alert failed: {e}")
            return False

    def _build_priority_alert_html(self, leads, source):
        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; margin: 20px; }}
                .header {{ background: #e74c3c; color: white; padding: 20px; border-radius: 5px; }}
                .alert-badge {{ background: #c0392b; padding: 5px 10px; border-radius: 3px; font-size: 12px; }}
                .lead-item {{ background: #f9f9f9; margin: 10px 0; padding: 15px; border-left: 4px solid #e74c3c; }}
                .lead-title {{ font-size: 16px; font-weight: bold; color: #2c3e50; }}
                .lead-meta {{ color: #7f8c8d; font-size: 12px; margin-top: 5px; }}
                .priority-score {{ background: #e74c3c; color: white; padding: 3px 8px; border-radius: 3px; font-weight: bold; }}
            </style>
        </head>
        <body>
            <div class="header">
                <h1>🚨 High-Priority Lead Alert</h1>
                <p>{len(leads)} new high-priority leads from {source.upper()}</p>
            </div>
            
            <h2>Priority Leads</h2>
        """

        for lead in leads[:10]:
            html += f"""
            <div class="lead-item">
                <div class="lead-title">{lead.get("project_name", "N/A")}</div>
                <div class="lead-meta">
                    <span class="priority-score">Score: {lead.get("scored_priority", "N/A")}</span>
                    | {lead.get("district", "N/A")} | {lead.get("company", "N/A")}
                </div>
            </div>
            """

        if len(leads) > 10:
            html += f"<p><em>And {len(leads) - 10} more...</em></p>"

        html += """
            <div style="margin-top: 30px; padding: 15px; background: #fff3cd; border-radius: 5px;">
                <p><strong>Note:</strong> This is an immediate alert for high-priority leads (score >= 80).</p>
            </div>
        </body>
        </html>
        """
        return html

    def _build_priority_alert_text(self, leads, source):
        text = f"HIGH-PRIORITY LEAD ALERT - {source.upper()}\n"
        text += "=" * 50 + f"\n\n{len(leads)} new high-priority leads found:\n\n"

        for lead in leads[:10]:
            text += f"- {lead.get('project_name', 'N/A')}\n"
            text += f"  Score: {lead.get('scored_priority', 'N/A')} | {lead.get('district', 'N/A')}\n"

        if len(leads) > 10:
            text += f"\nAnd {len(leads) - 10} more...\n"

        return text
