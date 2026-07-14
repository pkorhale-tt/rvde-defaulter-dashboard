#!/usr/bin/env python3
"""
RVDE Defaulter Dashboard
========================
Fetches overdue Jira tickets, generates an interactive HTML dashboard,
and sends smart Slack notifications with cooldown.

Usage:
  python defaulter_dashboard.py                  # Generate dashboard only
  python defaulter_dashboard.py --notify          # Generate + send Slack notifications
  python defaulter_dashboard.py --notify --urgent # Override cooldowns, notify everyone
  python defaulter_dashboard.py --serve           # Generate + open local web server
"""

import os
import sys
import csv
import time
import json
import argparse
import webbrowser
import http.server
import threading
from datetime import datetime, timedelta
from pathlib import Path
from base64 import b64encode

try:
    import requests
    from dotenv import load_dotenv
    from jinja2 import Template
except ImportError:
    print("❌ Missing dependencies. Run: pip install -r requirements.txt")
    sys.exit(1)

# Load environment
load_dotenv()

JIRA_DOMAIN = os.getenv("JIRA_DOMAIN", "tenstorrent.atlassian.net")
JIRA_EMAIL = os.getenv("JIRA_EMAIL", "pkorhale@tenstorrent.com")
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN", "")
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")
# Soft password to unlock the in-dashboard "Manual Send" controls (browser-side gate).
MANUAL_SEND_PASSWORD = os.getenv("MANUAL_SEND_PASSWORD", "rvde2026")

SCRIPT_DIR = Path(__file__).parent
NOTIFICATION_LOG = SCRIPT_DIR / "notification_log.json"
OUTPUT_FILE = SCRIPT_DIR / "dashboard.html"
REPORTS_DIR = SCRIPT_DIR / "delivery_reports"

# Cooldown tiers (days overdue → re-notify every N days)
COOLDOWN_TIERS = {
    "severe":   {"min_days": 60,  "cooldown": 1,  "color": "#DC2626", "label": "🚨 Severe (60+ days)"},
    "critical": {"min_days": 31,  "cooldown": 3,  "color": "#EA580C", "label": "🔴 Critical (31-60 days)"},
    "overdue":  {"min_days": 15,  "cooldown": 5,  "color": "#F59E0B", "label": "🟠 Overdue (15-30 days)"},
    "warning":  {"min_days": 7,   "cooldown": 7,  "color": "#EAB308", "label": "🟡 Warning (7-14 days)"},
}


def get_auth_header():
    token = b64encode(f"{JIRA_EMAIL}:{JIRA_API_TOKEN}".encode()).decode()
    return {"Authorization": f"Basic {token}", "Content-Type": "application/json"}


def fetch_page(next_page_token=None, max_results=100):
    """Fetch a single page of Jira results using cursor-based pagination."""
    jql = (
        "project = RVDE AND duedate <= -7d AND status NOT IN "
        "(Completed, Closed, Done, Resolved, Canceled, Declined, DUPLICATE, FIXED) "
        "ORDER BY duedate ASC"
    )
    url = f"https://{JIRA_DOMAIN}/rest/api/3/search/jql"
    params = {
        "jql": jql,
        "maxResults": max_results,
        "fields": "summary,assignee,duedate,status,priority,issuetype"
    }
    if next_page_token:
        params["nextPageToken"] = next_page_token
    resp = requests.get(url, headers=get_auth_header(), params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def fetch_all_issues():
    """Fetch all overdue issues via cursor-based pagination.

    The Jira /rest/api/3/search/jql endpoint no longer returns a `total`
    count or support `startAt`; it returns `nextPageToken`/`isLast` instead,
    so we page through until `isLast` is true.
    """
    print("📡 Fetching overdue RVDE tickets from Jira...")

    all_issues = []
    next_page_token = None
    page = 0

    while True:
        data = fetch_page(next_page_token)
        issues = data.get("issues", [])
        all_issues.extend(issues)
        page += 1
        print(f"   …fetched page {page} ({len(issues)} tickets, {len(all_issues)} total)")

        if data.get("isLast") or not data.get("nextPageToken"):
            break
        next_page_token = data["nextPageToken"]

    print(f"   ✅ Fetched {len(all_issues)} overdue tickets")
    return all_issues


def process_issues(issues):
    """Process raw Jira issues into dashboard-ready data."""
    today = datetime.now()
    processed = []

    for issue in issues:
        fields = issue.get("fields", {})
        due_str = fields.get("duedate")
        if not due_str:
            continue

        due_date = datetime.strptime(due_str, "%Y-%m-%d")
        days_overdue = (today - due_date).days

        assignee_data = fields.get("assignee")
        assignee = assignee_data.get("displayName", "Unassigned") if assignee_data else "Unassigned"
        assignee_email = assignee_data.get("emailAddress", "") if assignee_data else ""

        # Determine severity tier
        tier = "warning"
        for tier_name, tier_info in COOLDOWN_TIERS.items():
            if days_overdue >= tier_info["min_days"]:
                tier = tier_name
                break

        processed.append({
            "key": issue["key"],
            "summary": fields.get("summary", ""),
            "assignee": assignee,
            "assignee_email": assignee_email,
            "due_date": due_str,
            "days_overdue": days_overdue,
            "status": fields.get("status", {}).get("name", "Unknown"),
            "priority": fields.get("priority", {}).get("name", "None") if fields.get("priority") else "None",
            "issue_type": fields.get("issuetype", {}).get("name", "Unknown") if fields.get("issuetype") else "Unknown",
            "tier": tier,
            "url": f"https://{JIRA_DOMAIN}/browse/{issue['key']}"
        })

    # Sort by days overdue descending
    processed.sort(key=lambda x: x["days_overdue"], reverse=True)
    return processed


def group_by_assignee(issues):
    """Group issues by assignee, sorted by total overdue count."""
    groups = {}
    for issue in issues:
        name = issue["assignee"]
        if name not in groups:
            groups[name] = {"assignee": name, "email": issue["assignee_email"], "issues": [], "max_overdue": 0}
        groups[name]["issues"].append(issue)
        groups[name]["max_overdue"] = max(groups[name]["max_overdue"], issue["days_overdue"])

    return sorted(groups.values(), key=lambda x: len(x["issues"]), reverse=True)


def compute_stats(issues):
    """Compute dashboard statistics."""
    tiers = {"severe": 0, "critical": 0, "overdue": 0, "warning": 0}
    statuses = {}
    priorities = {}
    types = {}

    for issue in issues:
        tiers[issue["tier"]] = tiers.get(issue["tier"], 0) + 1
        statuses[issue["status"]] = statuses.get(issue["status"], 0) + 1
        priorities[issue["priority"]] = priorities.get(issue["priority"], 0) + 1
        types[issue["issue_type"]] = types.get(issue["issue_type"], 0) + 1

    assignees = set(i["assignee"] for i in issues)
    avg_overdue = sum(i["days_overdue"] for i in issues) / len(issues) if issues else 0
    max_overdue = max((i["days_overdue"] for i in issues), default=0)

    return {
        "total": len(issues),
        "assignee_count": len(assignees),
        "avg_overdue": round(avg_overdue),
        "max_overdue": max_overdue,
        "tiers": tiers,
        "statuses": dict(sorted(statuses.items(), key=lambda x: x[1], reverse=True)),
        "priorities": dict(sorted(priorities.items(), key=lambda x: x[1], reverse=True)),
        "types": dict(sorted(types.items(), key=lambda x: x[1], reverse=True)),
    }


# ── Notification System ──────────────────────────────────────────────

def load_notification_log():
    if NOTIFICATION_LOG.exists():
        return json.loads(NOTIFICATION_LOG.read_text())
    return {}


def save_notification_log(log):
    NOTIFICATION_LOG.write_text(json.dumps(log, indent=2))


def should_notify(assignee, tier, urgent=False):
    """Check if assignee should be notified based on cooldown."""
    if urgent:
        return True

    log = load_notification_log()
    last_notified = log.get(assignee, {}).get("last_notified")
    if not last_notified:
        return True

    last_date = datetime.fromisoformat(last_notified)
    cooldown_days = COOLDOWN_TIERS.get(tier, {}).get("cooldown", 7)
    return (datetime.now() - last_date).days >= cooldown_days


def worst_tier_of(group):
    """Return the most severe tier among a person's tickets."""
    order = ["severe", "critical", "overdue", "warning"]
    for tier_name in order:
        if any(issue["tier"] == tier_name for issue in group["issues"]):
            return tier_name
    return "warning"


def build_group_message(group, urgent=False):
    """Build the Slack message text for one assignee (all tickets combined)."""
    name = group["assignee"]
    ticket_lines = []
    for issue in group["issues"][:5]:  # Top 5 worst tickets
        ticket_lines.append(
            f"  • <{issue['url']}|{issue['key']}> — {issue['summary'][:60]} "
            f"(*{issue['days_overdue']}d* overdue, {issue['status']})"
        )
    if len(group["issues"]) > 5:
        ticket_lines.append(f"  _...and {len(group['issues']) - 5} more tickets_")

    urgency = "🚨 *URGENT*" if urgent else "📋"
    return (
        f"{urgency} *RVDE Overdue Task Reminder — {name}*\n"
        f"You have *{len(group['issues'])} overdue tasks* (worst: {group['max_overdue']} days)\n\n"
        + "\n".join(ticket_lines)
    )


def write_delivery_report(rows):
    """Write a CSV report of who was/wasn't notified. Returns the file path."""
    REPORTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = REPORTS_DIR / f"delivery_report_{stamp}.csv"
    fields = [
        "assignee", "email", "ticket_count", "worst_overdue_days",
        "slack_user_id", "account_status", "delivery_status", "reason", "timestamp",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    # Console summary grouped by account/delivery status
    delivered = sum(1 for r in rows if r["delivery_status"] == "sent")
    failed = [r for r in rows if r["delivery_status"] == "failed"]
    print(f"   🧾 Delivery report: {path}")
    print(f"      ✅ Sent: {delivered}  |  ❌ Failed/undeliverable: {len(failed)}  |  Total rows: {len(rows)}")
    if failed:
        print("      ⚠️  Needs manual follow-up:")
        for r in failed:
            print(f"         - {r['assignee']} ({r['email'] or 'no email'}): {r['account_status']} — {r['reason']}")
    return path


def slack_lookup_user_by_email(email):
    """Look up a Slack user by email via the Web API.

    Returns (account_status, user_id, reason):
      account_status ∈ {active, deactivated, not_found, no_email, lookup_error}
    """
    if not email:
        return "no_email", "", "No email address on Jira account"
    try:
        resp = requests.get(
            "https://slack.com/api/users.lookupByEmail",
            headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"},
            params={"email": email},
            timeout=15,
        )
        data = resp.json()
    except Exception as e:
        return "lookup_error", "", f"API error: {e}"

    if not data.get("ok"):
        err = data.get("error", "unknown_error")
        if err == "users_not_found":
            return "not_found", "", "No Slack account for this email (likely left the company)"
        return "lookup_error", "", f"Slack error: {err}"

    user = data.get("user", {})
    if user.get("deleted"):
        return "deactivated", user.get("id", ""), "Slack account is deactivated"
    return "active", user.get("id", ""), ""


def send_dm_notifications(assignee_groups, urgent=False, ignore_cooldown=False):
    """Send per-person Slack DMs via bot token, detecting deactivated accounts,
    and write a CSV delivery report for manual follow-up."""
    log = load_notification_log()
    today = datetime.now()
    rows = []

    for group in assignee_groups:
        name = group["assignee"]
        email = group.get("email", "")
        worst_tier = worst_tier_of(group)
        base_row = {
            "assignee": name,
            "email": email,
            "ticket_count": len(group["issues"]),
            "worst_overdue_days": group["max_overdue"],
            "slack_user_id": "",
            "account_status": "",
            "delivery_status": "not_sent",
            "reason": "",
            "timestamp": today.isoformat(timespec="seconds"),
        }

        if name == "Unassigned":
            base_row.update(account_status="unassigned", reason="Tickets have no assignee")
            rows.append(base_row)
            continue

        if not should_notify(name, worst_tier, urgent or ignore_cooldown):
            cd = COOLDOWN_TIERS.get(worst_tier, {}).get("cooldown", 7)
            base_row.update(account_status="active", delivery_status="skipped_cooldown",
                            reason=f"Within {cd}-day cooldown for '{worst_tier}' tier")
            rows.append(base_row)
            continue

        account_status, user_id, reason = slack_lookup_user_by_email(email)
        base_row.update(account_status=account_status, slack_user_id=user_id, reason=reason)

        if account_status != "active":
            base_row["delivery_status"] = "failed"
            rows.append(base_row)
            continue

        try:
            resp = requests.post(
                "https://slack.com/api/chat.postMessage",
                headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}",
                         "Content-Type": "application/json; charset=utf-8"},
                json={"channel": user_id, "text": build_group_message(group, urgent)},
                timeout=15,
            )
            data = resp.json()
        except Exception as e:
            base_row.update(delivery_status="failed", reason=f"Send error: {e}")
            rows.append(base_row)
            continue

        if data.get("ok"):
            base_row.update(delivery_status="sent", reason="")
            if name not in log:
                log[name] = {"notify_count": 0}
            log[name]["last_notified"] = today.isoformat()
            log[name]["notify_count"] = log[name].get("notify_count", 0) + 1
        else:
            base_row.update(delivery_status="failed", reason=f"Slack error: {data.get('error', 'unknown')}")

        rows.append(base_row)
        time.sleep(1)  # respect Slack rate limits (~1 msg/sec)

    save_notification_log(log)
    write_delivery_report(rows)


def send_slack_notification(assignee_groups, urgent=False, ignore_cooldown=False):
    """Send Slack notifications, choosing DMs (bot token) when available,
    otherwise falling back to the single-channel webhook. Both paths write a CSV report."""
    if SLACK_BOT_TOKEN:
        print("   🔐 Using Slack bot token → sending per-person DMs with delivery report")
        send_dm_notifications(assignee_groups, urgent=urgent, ignore_cooldown=ignore_cooldown)
        return

    if not SLACK_WEBHOOK_URL:
        print("⚠️  No SLACK_BOT_TOKEN or SLACK_WEBHOOK_URL set. Skipping notifications.")
        return

    print("   📢 Using webhook → posting to a single channel (cannot detect deactivated accounts)")
    log = load_notification_log()
    today = datetime.now()
    rows = []

    for group in assignee_groups:
        name = group["assignee"]
        worst_tier = worst_tier_of(group)
        base_row = {
            "assignee": name,
            "email": group.get("email", ""),
            "ticket_count": len(group["issues"]),
            "worst_overdue_days": group["max_overdue"],
            "slack_user_id": "",
            "account_status": "n/a (webhook)",
            "delivery_status": "not_sent",
            "reason": "",
            "timestamp": today.isoformat(timespec="seconds"),
        }

        if name == "Unassigned":
            base_row.update(account_status="unassigned", reason="Tickets have no assignee")
            rows.append(base_row)
            continue

        if not should_notify(name, worst_tier, urgent or ignore_cooldown):
            base_row.update(delivery_status="skipped_cooldown", reason=f"Within cooldown for '{worst_tier}' tier")
            rows.append(base_row)
            continue

        try:
            resp = requests.post(SLACK_WEBHOOK_URL, json={"text": build_group_message(group, urgent)}, timeout=10)
            resp.raise_for_status()
            base_row["delivery_status"] = "sent"
            if name not in log:
                log[name] = {"notify_count": 0}
            log[name]["last_notified"] = today.isoformat()
            log[name]["notify_count"] = log[name].get("notify_count", 0) + 1
        except Exception as e:
            base_row.update(delivery_status="failed", reason=f"Webhook error: {e}")
            print(f"   ❌ Failed to notify {name}: {e}")

        rows.append(base_row)

    save_notification_log(log)
    write_delivery_report(rows)


# ── HTML Dashboard Generator ─────────────────────────────────────────

def generate_dashboard(issues, assignee_groups, stats):
    """Generate the interactive HTML dashboard."""
    print("🎨 Generating dashboard...")

    notification_log = load_notification_log()
    now = datetime.now().strftime("%B %d, %Y at %I:%M %p")

    template_str = get_dashboard_template()
    template = Template(template_str)

    # Compact per-ticket map for client-side manual sending
    ticket_map = {
        i["key"]: {
            "key": i["key"],
            "assignee": i["assignee"],
            "summary": i["summary"],
            "days_overdue": i["days_overdue"],
            "status": i["status"],
            "url": i["url"],
        }
        for i in issues
    }

    html = template.render(
        generated_at=now,
        stats=stats,
        assignee_groups=assignee_groups,
        issues=issues,
        tiers=COOLDOWN_TIERS,
        notification_log=notification_log,
        jira_domain=JIRA_DOMAIN,
        slack_webhook=SLACK_WEBHOOK_URL,
        manual_password=MANUAL_SEND_PASSWORD,
        ticket_map=ticket_map,
    )

    OUTPUT_FILE.write_text(html, encoding="utf-8")
    print(f"   ✅ Dashboard saved to: {OUTPUT_FILE}")
    return OUTPUT_FILE


def get_dashboard_template():
    return '''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>RVDE Defaulter Dashboard</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #f6f4fc; --bg2: #eee9fa;
    --surface: rgba(255, 255, 255, 0.75); --surface-solid: #ffffff; --surface2: rgba(139, 109, 255, 0.07);
    --text: #1c1830; --text2: #625d7a; --text3: #948eae;
    --accent: #7857ff; --accent2: #6b46f0; --accent-dim: rgba(120,87,255,0.10);
    --severe: #e11d48; --critical: #ea580c; --overdue: #d97706; --warning: #ca8a04;
    --green: #16a34a; --border: rgba(120,87,255,0.20); --border2: rgba(28,24,48,0.08);
    --glow: 0 12px 34px rgba(120,87,255,0.18);
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  body {
    font-family: 'Inter', system-ui, sans-serif;
    background: var(--bg); color: var(--text);
    -webkit-font-smoothing: antialiased;
    background-image:
      radial-gradient(900px circle at 12% -5%, rgba(120,87,255,0.12), transparent 45%),
      radial-gradient(1000px circle at 95% 0%, rgba(183,148,255,0.14), transparent 40%),
      radial-gradient(800px circle at 50% 120%, rgba(150,120,240,0.10), transparent 45%);
    background-attachment: fixed;
    min-height: 100vh;
  }
  ::selection { background: rgba(139,109,255,0.35); }
  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: rgba(139,109,255,0.3); border-radius: 10px; border: 2px solid transparent; background-clip: padding-box; }
  ::-webkit-scrollbar-thumb:hover { background: rgba(139,109,255,0.5); background-clip: padding-box; }

  .header {
    position: relative; overflow: hidden;
    padding: 28px 40px;
    display: flex; justify-content: space-between; align-items: center;
    background: linear-gradient(120deg, rgba(255,255,255,0.85) 0%, rgba(238,233,250,0.6) 100%);
    border-bottom: 1px solid var(--border);
    backdrop-filter: blur(12px);
  }
  .header::before {
    content: ""; position: absolute; top: -50%; left: -10%; width: 60%; height: 200%;
    background: radial-gradient(circle, rgba(120,87,255,0.12), transparent 60%);
    pointer-events: none;
  }
  .brand { display: flex; align-items: center; gap: 16px; position: relative; z-index: 1; }
  .brand-mark {
    width: 44px; height: 44px; border-radius: 12px; flex-shrink: 0;
    background: linear-gradient(135deg, #8b6dff, #b794ff);
    display: grid; place-items: center;
    box-shadow: 0 6px 20px rgba(139,109,255,0.45);
    position: relative;
  }
  .brand-mark svg { width: 26px; height: 26px; }
  .header h1 { font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
  .header h1 span {
    background: linear-gradient(90deg, #7857ff, #a06bff);
    -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
  }
  .header .meta { color: var(--text2); font-size: 13px; }
  .header .subtitle { color: var(--text3); font-size: 12.5px; margin-top: 3px; }
  .header-right { text-align: right; position: relative; z-index: 1; }
  .pill-live {
    display: inline-flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 600;
    color: var(--accent2); background: var(--accent-dim); padding: 5px 12px; border-radius: 20px;
    border: 1px solid var(--border); margin-bottom: 8px;
  }
  .pill-live .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px var(--green); animation: pulse 2s infinite; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }

  .tabs {
    display: flex; gap: 4px; padding: 0 40px;
    background: rgba(255,255,255,0.7); border-bottom: 1px solid var(--border);
    backdrop-filter: blur(12px); position: sticky; top: 0; z-index: 20;
  }
  .tab {
    padding: 14px 22px; cursor: pointer; color: var(--text2);
    border-bottom: 2px solid transparent; margin-bottom: -1px;
    font-weight: 500; font-size: 14px; transition: all 0.2s; position: relative;
  }
  .tab:hover { color: var(--text); }
  .tab.active { color: var(--accent2); border-bottom-color: var(--accent); }

  .tab-content { display: none; padding: 28px 40px; max-width: 1500px; margin: 0 auto; animation: fade 0.35s ease; }
  .tab-content.active { display: block; }
  @keyframes fade { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }

  .kpi-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 16px; margin-bottom: 28px;
  }
  .kpi {
    position: relative; overflow: hidden;
    background: var(--surface); border-radius: 16px; padding: 22px;
    border: 1px solid var(--border2); backdrop-filter: blur(10px);
    transition: transform 0.2s, border-color 0.2s, box-shadow 0.2s;
  }
  .kpi::after {
    content: ""; position: absolute; inset: 0; border-radius: 16px; padding: 1px;
    background: linear-gradient(135deg, rgba(139,109,255,0.35), transparent 50%);
    -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
    -webkit-mask-composite: xor; mask-composite: exclude; pointer-events: none; opacity: 0;
    transition: opacity 0.2s;
  }
  .kpi:hover { transform: translateY(-3px); box-shadow: var(--glow); }
  .kpi:hover::after { opacity: 1; }
  .kpi .value { font-size: 34px; font-weight: 800; letter-spacing: -0.03em; line-height: 1; }
  .kpi .label { color: var(--text2); font-size: 12.5px; margin-top: 8px; font-weight: 500; }
  .kpi .icon { position: absolute; top: 18px; right: 18px; font-size: 18px; opacity: 0.5; }
  .kpi.severe .value { color: var(--severe); }
  .kpi.critical .value { color: var(--critical); }
  .kpi.overdue .value { color: var(--overdue); }
  .kpi.warning .value { color: var(--warning); }
  .kpi.accent .value { background: linear-gradient(90deg, #7857ff, #a06bff); -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent; }

  .charts-grid {
    display: grid; grid-template-columns: 1fr 1fr; gap: 18px; margin-bottom: 24px;
  }
  .chart-card {
    background: var(--surface); border-radius: 16px; padding: 22px;
    border: 1px solid var(--border2); backdrop-filter: blur(10px);
    transition: border-color 0.2s;
  }
  .chart-card:hover { border-color: var(--border); }
  .chart-card h3 { font-size: 13px; color: var(--text2); margin-bottom: 14px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; display: flex; align-items: center; gap: 8px; }
  .chart-card h3::before { content: ""; width: 3px; height: 14px; border-radius: 3px; background: linear-gradient(var(--accent2), var(--accent)); }
  .chart-container { height: 290px; }

  .controls {
    display: flex; gap: 12px; margin-bottom: 20px; align-items: center; flex-wrap: wrap;
  }
  .search-box {
    flex: 1; min-width: 260px; padding: 12px 18px; border-radius: 12px;
    border: 1px solid var(--border); background: var(--surface-solid); color: var(--text);
    font-size: 14px; outline: none; transition: all 0.2s; font-family: inherit;
  }
  .search-box::placeholder { color: var(--text3); }
  .search-box:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-dim); }
  .filter-btn {
    padding: 10px 16px; border-radius: 12px; border: 1px solid var(--border);
    background: var(--surface-solid); color: var(--text2); cursor: pointer;
    font-size: 13px; font-weight: 500; transition: all 0.2s; font-family: inherit;
  }
  .filter-btn:hover { color: var(--text); border-color: var(--accent); }
  .filter-btn.active { background: linear-gradient(135deg, #8b6dff, #7857ff); color: white; border-color: transparent; box-shadow: 0 4px 14px rgba(139,109,255,0.4); }

  .assignee-group {
    background: var(--surface); border-radius: 14px; margin-bottom: 12px;
    border: 1px solid var(--border2); overflow: hidden; backdrop-filter: blur(10px);
    transition: border-color 0.2s;
  }
  .assignee-group:hover { border-color: var(--border); }
  .assignee-header {
    padding: 16px 22px; cursor: pointer; display: flex;
    justify-content: space-between; align-items: center; gap: 16px;
    transition: background 0.2s;
  }
  .assignee-header:hover { background: var(--surface2); }
  .assignee-left { display: flex; align-items: center; gap: 14px; min-width: 0; }
  .avatar {
    width: 38px; height: 38px; border-radius: 10px; flex-shrink: 0;
    display: grid; place-items: center; font-weight: 700; font-size: 14px; color: #fff;
    background: linear-gradient(135deg, #7857ff, #b794ff);
  }
  .assignee-name { font-weight: 600; font-size: 15px; }
  .assignee-badges { display: flex; gap: 8px; align-items: center; flex-shrink: 0; }
  .badge {
    padding: 5px 11px; border-radius: 20px; font-size: 12px; font-weight: 600; white-space: nowrap;
  }
  .badge.severe { background: rgba(255,77,109,0.15); color: var(--severe); }
  .badge.critical { background: rgba(255,138,61,0.15); color: var(--critical); }
  .badge.overdue { background: rgba(255,194,61,0.15); color: var(--overdue); }
  .badge.warning { background: rgba(224,208,64,0.15); color: var(--warning); }
  .badge.count { background: var(--accent-dim); color: var(--accent2); }
  .chevron { color: var(--text3); transition: transform 0.25s; font-size: 12px; }

  .assignee-tickets { display: none; padding: 4px 22px 18px; }
  .assignee-tickets.open { display: block; }

  .table-wrap { border-radius: 12px; overflow: hidden; border: 1px solid var(--border2); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  thead th { position: sticky; top: 0; }
  th { text-align: left; padding: 11px 14px; color: var(--text2); font-weight: 600; background: rgba(120,87,255,0.07); font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.05em; border-bottom: 1px solid var(--border); }
  td { padding: 11px 14px; border-bottom: 1px solid var(--border2); color: var(--text); }
  tbody tr { transition: background 0.15s; }
  tbody tr:hover { background: rgba(120,87,255,0.05); }
  tbody tr:last-child td { border-bottom: none; }
  td a { color: var(--accent2); text-decoration: none; font-weight: 600; font-family: 'JetBrains Mono', monospace; font-size: 12px; }
  td a:hover { color: var(--accent); text-decoration: underline; }

  .tier-dot {
    width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 7px;
    box-shadow: 0 0 6px currentColor;
  }

  .notification-info {
    font-size: 12px; color: var(--text3); margin-top: 3px;
  }

  .strategy-section {
    background: var(--surface); border-radius: 16px; padding: 26px;
    border: 1px solid var(--border2); margin-bottom: 18px; backdrop-filter: blur(10px);
  }
  .strategy-section h3 { color: var(--accent2); margin-bottom: 14px; font-size: 16px; display: flex; align-items: center; gap: 10px; }
  .strategy-table { width: 100%; border-radius: 12px; overflow: hidden; border: 1px solid var(--border2); }
  .strategy-table td, .strategy-table th { padding: 12px 18px; }
  .strategy-table tr:hover { background: rgba(139,109,255,0.05); }

  .cmd-box {
    background: #1c1830; border: 1px solid var(--border); border-radius: 12px;
    padding: 18px; font-family: 'JetBrains Mono', monospace; font-size: 12.5px; line-height: 1.9; color: #d9d2f5;
    margin: 10px 0; overflow-x: auto;
  }

  .footer { text-align: center; color: var(--text3); font-size: 12px; padding: 24px 24px 90px; }

  /* ── Manual Send mode ── */
  #manualBtn.armed { background: linear-gradient(135deg, #16a34a, #22c55e); color: #fff; border-color: transparent; box-shadow: 0 4px 14px rgba(22,163,74,0.4); }

  .mm-cell, .mm-inline { display: none; }
  body.manual-mode .mm-cell { display: table-cell; }
  body.manual-mode .mm-inline { display: inline-flex; }

  input[type="checkbox"].sel {
    appearance: none; -webkit-appearance: none; width: 18px; height: 18px; flex-shrink: 0;
    border: 2px solid var(--accent); border-radius: 5px; cursor: pointer; position: relative;
    background: var(--surface-solid); transition: all 0.15s; vertical-align: middle;
  }
  input[type="checkbox"].sel:checked { background: linear-gradient(135deg, #7857ff, #a06bff); border-color: transparent; }
  input[type="checkbox"].sel:checked::after {
    content: "✓"; color: #fff; font-size: 12px; font-weight: 800; position: absolute;
    top: 50%; left: 50%; transform: translate(-50%, -50%);
  }
  input[type="checkbox"].sel:indeterminate { background: var(--accent-dim); }
  input[type="checkbox"].sel:indeterminate::after {
    content: "–"; color: var(--accent); font-size: 14px; font-weight: 800; position: absolute;
    top: 50%; left: 50%; transform: translate(-50%, -50%);
  }
  .assignee-header .sel { margin-right: 4px; }

  .manual-banner {
    display: none; align-items: center; gap: 8px; margin-bottom: 14px; padding: 10px 16px;
    border-radius: 12px; font-size: 13px; color: var(--accent2); font-weight: 500;
    background: var(--accent-dim); border: 1px solid var(--border);
  }
  body.manual-mode .manual-banner { display: flex; }

  /* Sticky action bar */
  .action-bar {
    position: fixed; left: 50%; bottom: 24px; transform: translate(-50%, 120%);
    display: flex; align-items: center; gap: 16px; z-index: 60;
    background: var(--surface-solid); border: 1px solid var(--border); border-radius: 16px;
    padding: 12px 16px 12px 20px; box-shadow: 0 12px 40px rgba(120,87,255,0.28);
    transition: transform 0.28s cubic-bezier(.2,.8,.2,1);
  }
  .action-bar.show { transform: translate(-50%, 0); }
  .action-bar .count { font-weight: 700; font-size: 14px; }
  .action-bar .count span { color: var(--accent); }
  .btn {
    border: none; border-radius: 10px; padding: 10px 18px; font-size: 14px; font-weight: 600;
    cursor: pointer; font-family: inherit; transition: all 0.15s;
  }
  .btn-primary { background: linear-gradient(135deg, #7857ff, #a06bff); color: #fff; box-shadow: 0 4px 14px rgba(120,87,255,0.4); }
  .btn-primary:hover { filter: brightness(1.08); }
  .btn-primary:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
  .btn-ghost { background: transparent; color: var(--text2); border: 1px solid var(--border); }
  .btn-ghost:hover { color: var(--text); }

  /* Password / confirm modal */
  .modal-overlay {
    display: none; position: fixed; inset: 0; z-index: 100; align-items: center; justify-content: center;
    background: rgba(20,16,40,0.55); backdrop-filter: blur(4px);
  }
  .modal-overlay.show { display: flex; }
  .modal {
    background: var(--surface-solid); border: 1px solid var(--border); border-radius: 18px;
    padding: 28px; width: 90%; max-width: 400px; box-shadow: 0 24px 70px rgba(0,0,0,0.35);
  }
  .modal h3 { font-size: 18px; margin-bottom: 8px; display: flex; align-items: center; gap: 10px; }
  .modal p { color: var(--text2); font-size: 13.5px; margin-bottom: 18px; line-height: 1.5; }
  .modal input[type="password"] {
    width: 100%; padding: 12px 16px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--bg2); color: var(--text); font-size: 15px; outline: none; margin-bottom: 8px; font-family: inherit;
  }
  .modal input[type="password"]:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-dim); }
  .modal .err { color: var(--severe); font-size: 12.5px; min-height: 16px; margin-bottom: 10px; }
  .modal-actions { display: flex; gap: 10px; justify-content: flex-end; }
  .modal .summary-list { max-height: 220px; overflow-y: auto; margin-bottom: 16px; border: 1px solid var(--border2); border-radius: 10px; }
  .modal .summary-list div { padding: 8px 14px; font-size: 13px; border-bottom: 1px solid var(--border2); display: flex; justify-content: space-between; }
  .modal .summary-list div:last-child { border-bottom: none; }

  /* Toast */
  .toast-wrap { position: fixed; right: 20px; bottom: 20px; z-index: 120; display: flex; flex-direction: column; gap: 10px; }
  .toast {
    background: var(--surface-solid); border: 1px solid var(--border); border-left: 4px solid var(--accent);
    border-radius: 12px; padding: 14px 18px; min-width: 280px; max-width: 380px;
    box-shadow: 0 12px 34px rgba(0,0,0,0.25); animation: slideIn 0.3s ease;
  }
  .toast.ok { border-left-color: var(--green); }
  .toast.err { border-left-color: var(--severe); }
  .toast .t-title { font-weight: 700; font-size: 14px; margin-bottom: 4px; }
  .toast .t-body { font-size: 13px; color: var(--text2); }
  .toast a { color: var(--accent2); font-weight: 600; cursor: pointer; }
  @keyframes slideIn { from { transform: translateX(120%); opacity: 0; } to { transform: translateX(0); opacity: 1; } }

  @media (max-width: 768px) {
    .charts-grid { grid-template-columns: 1fr; }
    .kpi-grid { grid-template-columns: repeat(2, 1fr); }
    .header { padding: 18px 20px; flex-direction: column; gap: 14px; align-items: flex-start; }
    .header-right { text-align: left; }
    .tabs { padding: 0 12px; overflow-x: auto; }
    .tab-content { padding: 18px; }
  }
</style>
</head>
<body>

<div class="header">
  <div class="brand">
    <div class="brand-mark">
      <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
        <path d="M4 5.5L12 2l8 3.5v6c0 5-3.4 8.6-8 10.5-4.6-1.9-8-5.5-8-10.5v-6z" fill="rgba(255,255,255,0.18)"/>
        <path d="M12 7v6M12 16.2v.1" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>
      </svg>
    </div>
    <div>
      <h1>RVDE <span>Defaulter Dashboard</span></h1>
      <div class="subtitle">Overdue task intelligence · Tenstorrent</div>
    </div>
  </div>
  <div class="header-right">
    <div class="pill-live"><span class="dot"></span> Live · {{ stats.total }} tickets · {{ stats.assignee_count }} assignees</div>
    <div class="meta">Last updated: {{ generated_at }}</div>
  </div>
</div>

<div class="tabs">
  <div class="tab active" onclick="switchTab('overview', this)">Overview</div>
  <div class="tab" onclick="switchTab('defaulters', this)">Defaulters</div>
  <div class="tab" onclick="switchTab('all-tickets', this)">All Tickets</div>
  <div class="tab" onclick="switchTab('strategy', this)">Notification Strategy</div>
</div>

<!-- OVERVIEW TAB -->
<div id="tab-overview" class="tab-content active">
  <div class="kpi-grid">
    <div class="kpi accent"><div class="icon">📋</div><div class="value">{{ stats.total }}</div><div class="label">Total Overdue</div></div>
    <div class="kpi severe"><div class="icon">🚨</div><div class="value">{{ stats.tiers.severe }}</div><div class="label">Severe · 60+ days</div></div>
    <div class="kpi critical"><div class="icon">🔴</div><div class="value">{{ stats.tiers.critical }}</div><div class="label">Critical · 31-60 days</div></div>
    <div class="kpi overdue"><div class="icon">🟠</div><div class="value">{{ stats.tiers.overdue }}</div><div class="label">Overdue · 15-30 days</div></div>
    <div class="kpi warning"><div class="icon">🟡</div><div class="value">{{ stats.tiers.warning }}</div><div class="label">Warning · 7-14 days</div></div>
    <div class="kpi accent"><div class="icon">👥</div><div class="value">{{ stats.assignee_count }}</div><div class="label">Unique Assignees</div></div>
    <div class="kpi accent"><div class="icon">📈</div><div class="value">{{ stats.avg_overdue }}d</div><div class="label">Avg Days Overdue</div></div>
    <div class="kpi severe"><div class="icon">⏰</div><div class="value">{{ stats.max_overdue }}d</div><div class="label">Worst Overdue</div></div>
  </div>

  <div class="charts-grid">
    <div class="chart-card">
      <h3>Severity Distribution</h3>
      <div id="chart-severity" class="chart-container"></div>
    </div>
    <div class="chart-card">
      <h3>Top 15 Defaulters</h3>
      <div id="chart-defaulters" class="chart-container"></div>
    </div>
    <div class="chart-card">
      <h3>Status Breakdown</h3>
      <div id="chart-status" class="chart-container"></div>
    </div>
    <div class="chart-card">
      <h3>Priority Distribution</h3>
      <div id="chart-priority" class="chart-container"></div>
    </div>
  </div>
</div>

<!-- DEFAULTERS TAB -->
<div id="tab-defaulters" class="tab-content">
  <div class="controls">
    <input type="text" class="search-box" id="searchDefaulters" placeholder="🔍 Search by name, ticket ID, or summary..." oninput="filterDefaulters()">
    <button class="filter-btn active" onclick="setTierFilter('all', this)">All</button>
    <button class="filter-btn" onclick="setTierFilter('severe', this)">🚨 Severe</button>
    <button class="filter-btn" onclick="setTierFilter('critical', this)">🔴 Critical</button>
    <button class="filter-btn" onclick="setTierFilter('overdue', this)">🟠 Overdue</button>
    <button class="filter-btn" onclick="setTierFilter('warning', this)">🟡 Warning</button>
    <button class="filter-btn" id="manualBtn" onclick="onManualClick()">✉️ Manual Send</button>
  </div>

  <div class="manual-banner">
    <span>✅ Manual send is unlocked. Tick people (or expand to tick individual tickets), then press <b>Send Reminders</b>.</span>
    <button class="btn btn-primary" style="margin-left:auto; padding:7px 14px; font-size:13px;" onclick="selectAll()">☑️ Select All</button>
    <button class="btn btn-ghost" style="padding:7px 14px; font-size:13px;" onclick="clearSelection()">Clear</button>
  </div>

  <div id="defaulters-list">
    {% for group in assignee_groups %}
    <div class="assignee-group" data-assignee="{{ group.assignee|lower }}" data-tiers="{{ group.issues|map(attribute='tier')|list|join(',') }}">
      <div class="assignee-header" onclick="toggleGroup(this)">
        <div class="assignee-left">
          <input type="checkbox" class="sel sel-person mm-inline" data-assignee="{{ group.assignee }}"
                 onclick="event.stopPropagation(); togglePerson(this)" title="Select all this person's tickets">
          <div class="avatar">{{ group.assignee[:2]|upper }}</div>
          <div>
            <div class="assignee-name">{{ group.assignee }}</div>
            {% if notification_log.get(group.assignee) %}
            <div class="notification-info">
              📨 Last notified: {{ notification_log[group.assignee].get('last_notified', 'Never')[:10] }}
              · {{ notification_log[group.assignee].get('notify_count', 0) }} notifications
            </div>
            {% endif %}
          </div>
        </div>
        <div class="assignee-badges">
          <span class="badge count">{{ group.issues|length }} tickets</span>
          <span class="badge {% if group.max_overdue >= 60 %}severe{% elif group.max_overdue >= 31 %}critical{% elif group.max_overdue >= 15 %}overdue{% else %}warning{% endif %}">
            {{ group.max_overdue }}d max
          </span>
          <span class="chevron">▼</span>
        </div>
      </div>
      <div class="assignee-tickets">
        <div class="table-wrap">
        <table>
          <thead><tr><th class="mm-cell"></th><th>Ticket</th><th>Summary</th><th>Due Date</th><th>Days Overdue</th><th>Status</th><th>Priority</th></tr></thead>
          <tbody>
          {% for issue in group.issues %}
          <tr>
            <td class="mm-cell"><input type="checkbox" class="sel sel-ticket" data-key="{{ issue.key }}" data-assignee="{{ group.assignee }}" onclick="toggleTicket(this)"></td>
            <td><a href="{{ issue.url }}" target="_blank">{{ issue.key }}</a></td>
            <td>{{ issue.summary[:70] }}{% if issue.summary|length > 70 %}...{% endif %}</td>
            <td>{{ issue.due_date }}</td>
            <td>
              <span class="tier-dot" style="background:{{ tiers[issue.tier].color }}; color:{{ tiers[issue.tier].color }}"></span>
              {{ issue.days_overdue }}
            </td>
            <td>{{ issue.status }}</td>
            <td>{{ issue.priority }}</td>
          </tr>
          {% endfor %}
          </tbody>
        </table>
        </div>
      </div>
    </div>
    {% endfor %}
  </div>
</div>

<!-- ALL TICKETS TAB -->
<div id="tab-all-tickets" class="tab-content">
  <div class="controls">
    <input type="text" class="search-box" id="searchTickets" placeholder="🔍 Search tickets..." oninput="filterTickets()">
  </div>
  <div class="table-wrap" style="overflow-x:auto;">
    <table id="tickets-table">
      <thead><tr><th>Ticket</th><th>Summary</th><th>Assignee</th><th>Due Date</th><th>Days Overdue</th><th>Status</th><th>Priority</th><th>Type</th></tr></thead>
      <tbody>
      {% for issue in issues %}
      <tr data-search="{{ issue.key|lower }} {{ issue.summary|lower }} {{ issue.assignee|lower }}">
        <td><a href="{{ issue.url }}" target="_blank">{{ issue.key }}</a></td>
        <td>{{ issue.summary[:60] }}{% if issue.summary|length > 60 %}...{% endif %}</td>
        <td>{{ issue.assignee }}</td>
        <td>{{ issue.due_date }}</td>
        <td>
          <span class="tier-dot" style="background:{{ tiers[issue.tier].color }}; color:{{ tiers[issue.tier].color }}"></span>
          {{ issue.days_overdue }}
        </td>
        <td>{{ issue.status }}</td>
        <td>{{ issue.priority }}</td>
        <td>{{ issue.issue_type }}</td>
      </tr>
      {% endfor %}
      </tbody>
    </table>
  </div>
</div>

<!-- STRATEGY TAB -->
<div id="tab-strategy" class="tab-content">
  <div class="strategy-section">
    <h3>🧠 Smart Notification Cooldown Strategy</h3>
    <p style="color:var(--text2); margin-bottom:16px;">
      Notifications are sent based on how overdue a task is. More overdue = more frequent reminders.
    </p>
    <table class="strategy-table">
      <thead><tr><th>Tier</th><th>Days Overdue</th><th>Re-notify Every</th><th>Logic</th></tr></thead>
      <tbody>
      <tr><td>🟡 Warning</td><td>7–14 days</td><td>Every 7 days</td><td>New, not urgent yet</td></tr>
      <tr><td>🟠 Overdue</td><td>15–30 days</td><td>Every 5 days</td><td>Needs attention</td></tr>
      <tr><td>🔴 Critical</td><td>31–60 days</td><td>Every 3 days</td><td>Serious, escalate</td></tr>
      <tr><td>🚨 Severe</td><td>60+ days</td><td>Daily</td><td>Immediate action needed</td></tr>
      </tbody>
    </table>
  </div>

  <div class="strategy-section">
    <h3>🖥️ How to Run</h3>
    <div class="cmd-box">
# Generate dashboard only (no notifications)<br>
python defaulter_dashboard.py<br><br>

# Generate dashboard + send Slack notifications (with cooldown)<br>
python defaulter_dashboard.py --notify<br><br>

# Urgent: override all cooldowns, notify everyone<br>
python defaulter_dashboard.py --notify --urgent<br><br>

# Generate + open in browser<br>
python defaulter_dashboard.py --serve
    </div>
  </div>

  <div class="strategy-section">
    <h3>⏰ Automate with GitHub Actions</h3>
    <p style="color:var(--text2);">Add a scheduled workflow to run daily at 9 AM IST automatically.</p>
    <div class="cmd-box">
# .github/workflows/defaulter-check.yml<br>
name: RVDE Defaulter Check<br>
on:<br>
&nbsp;&nbsp;schedule:<br>
&nbsp;&nbsp;&nbsp;&nbsp;- cron: '30 3 * * 1-5'  # 9 AM IST, Mon-Fri<br>
&nbsp;&nbsp;workflow_dispatch:  # Manual trigger<br>
    </div>
  </div>
</div>

<script>
// ── Manual Send data + state ──
const RVDE = {
  webhook: {{ slack_webhook|tojson }},
  pw: {{ manual_password|tojson }},
  tickets: {{ ticket_map|tojson }}
};
let manualUnlocked = false;
const selectedKeys = new Set();

function onManualClick() {
  if (document.body.classList.contains('manual-mode')) { exitManualMode(); return; }
  if (manualUnlocked) { enterManualMode(); return; }
  document.getElementById('pwErr').textContent = '';
  document.getElementById('pwInput').value = '';
  document.getElementById('pwModal').classList.add('show');
  setTimeout(() => document.getElementById('pwInput').focus(), 50);
}
function closePwModal() { document.getElementById('pwModal').classList.remove('show'); }
function submitPassword() {
  const val = document.getElementById('pwInput').value;
  if (val === RVDE.pw) { manualUnlocked = true; closePwModal(); enterManualMode(); }
  else { document.getElementById('pwErr').textContent = '❌ Incorrect password. Try again.'; }
}
function enterManualMode() {
  document.body.classList.add('manual-mode');
  document.getElementById('manualBtn').classList.add('armed');
  document.getElementById('manualBtn').textContent = '✕ Exit Manual';
  updateBar();
}
function exitManualMode() {
  document.body.classList.remove('manual-mode');
  document.getElementById('manualBtn').classList.remove('armed');
  document.getElementById('manualBtn').textContent = '✉️ Manual Send';
  clearSelection();
}

function toggleTicket(cb) {
  if (cb.checked) selectedKeys.add(cb.dataset.key); else selectedKeys.delete(cb.dataset.key);
  syncPersonCheckbox(cb.closest('.assignee-group'));
  updateBar();
}
function togglePerson(cb) {
  const group = cb.closest('.assignee-group');
  group.querySelectorAll('.sel-ticket').forEach(t => {
    t.checked = cb.checked;
    if (cb.checked) selectedKeys.add(t.dataset.key); else selectedKeys.delete(t.dataset.key);
  });
  cb.indeterminate = false;
  updateBar();
}
function syncPersonCheckbox(group) {
  const tickets = [...group.querySelectorAll('.sel-ticket')];
  const person = group.querySelector('.sel-person');
  const checked = tickets.filter(t => t.checked).length;
  person.checked = checked === tickets.length && tickets.length > 0;
  person.indeterminate = checked > 0 && checked < tickets.length;
}
function selectAll() {
  document.querySelectorAll('.sel-ticket').forEach(t => { t.checked = true; selectedKeys.add(t.dataset.key); });
  document.querySelectorAll('.sel-person').forEach(p => { p.checked = true; p.indeterminate = false; });
  updateBar();
}
function clearSelection() {
  selectedKeys.clear();
  document.querySelectorAll('.sel-ticket, .sel-person').forEach(c => { c.checked = false; c.indeterminate = false; });
  updateBar();
}
function updateBar() {
  const n = selectedKeys.size;
  document.getElementById('selCount').textContent = n;
  document.getElementById('sendBtn').disabled = n === 0;
  document.getElementById('actionBar').classList.toggle('show', document.body.classList.contains('manual-mode') && n > 0);
}

function groupSelectedByAssignee() {
  const by = {};
  selectedKeys.forEach(k => {
    const t = RVDE.tickets[k];
    if (!t) return;
    (by[t.assignee] = by[t.assignee] || []).push(t);
  });
  return by;
}
function openConfirm() {
  const by = groupSelectedByAssignee();
  const names = Object.keys(by);
  document.getElementById('confirmText').textContent =
    `This will send ${names.length} Slack message(s) covering ${selectedKeys.size} ticket(s).`;
  document.getElementById('confirmList').innerHTML =
    names.map(n => `<div><span>${n}</span><span>${by[n].length} ticket(s)</span></div>`).join('');
  document.getElementById('confirmModal').classList.add('show');
}
function closeConfirm() { document.getElementById('confirmModal').classList.remove('show'); }

function buildMessage(name, tickets) {
  tickets.sort((a, b) => b.days_overdue - a.days_overdue);
  const lines = tickets.slice(0, 5).map(t =>
    `  • <${t.url}|${t.key}> — ${(t.summary || '').slice(0, 60)} (*${t.days_overdue}d* overdue, ${t.status})`);
  if (tickets.length > 5) lines.push(`  _...and ${tickets.length - 5} more tickets_`);
  const worst = Math.max(...tickets.map(t => t.days_overdue));
  return `📋 *RVDE Overdue Task Reminder — ${name}*\\nYou have *${tickets.length} overdue task(s)* (worst: ${worst} days)\\n\\n` + lines.join('\\n');
}

async function sendSelected() {
  closeConfirm();
  if (!RVDE.webhook || RVDE.webhook.indexOf('paste_your') !== -1 || RVDE.webhook.indexOf('http') !== 0) {
    toast('err', 'No Slack webhook configured', 'Set SLACK_WEBHOOK_URL and regenerate the dashboard.');
    return;
  }
  const by = groupSelectedByAssignee();
  const names = Object.keys(by);
  const btn = document.getElementById('confirmSendBtn');
  btn.disabled = true;
  const results = [];
  const stamp = new Date().toISOString();
  for (const name of names) {
    const tickets = by[name];
    try {
      await fetch(RVDE.webhook, { method: 'POST', mode: 'no-cors', body: JSON.stringify({ text: buildMessage(name, tickets) }) });
      results.push({ assignee: name, tickets: tickets.length, status: 'sent', reason: 'Posted to channel (delivery not confirmable from browser)', timestamp: stamp });
    } catch (e) {
      results.push({ assignee: name, tickets: tickets.length, status: 'failed', reason: e.message, timestamp: stamp });
    }
  }
  btn.disabled = false;
  const sent = results.filter(r => r.status === 'sent').length;
  const failed = results.length - sent;
  const csvUrl = makeCsv(results);
  toast(failed ? 'err' : 'ok',
    `Sent ${sent} message(s)` + (failed ? `, ${failed} failed` : ''),
    `Covered ${selectedKeys.size} ticket(s). <a onclick="downloadCsv('${csvUrl}')">⬇ Download report CSV</a>`);
  clearSelection();
}

function makeCsv(rows) {
  const header = 'assignee,ticket_count,status,reason,timestamp\\n';
  const body = rows.map(r =>
    `"${r.assignee}",${r.tickets},${r.status},"${(r.reason || '').replace(/"/g, "'")}",${r.timestamp}`).join('\\n');
  return URL.createObjectURL(new Blob([header + body], { type: 'text/csv' }));
}
function downloadCsv(url) {
  const a = document.createElement('a');
  a.href = url; a.download = 'manual_send_report_' + Date.now() + '.csv';
  a.click();
}

function toast(kind, title, body) {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.innerHTML = `<div class="t-title">${title}</div><div class="t-body">${body}</div>`;
  document.getElementById('toastWrap').appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity 0.4s'; setTimeout(() => el.remove(), 400); }, 9000);
}

// Tab switching
function switchTab(tabId, el) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(t => t.classList.remove('active'));
  document.getElementById('tab-' + tabId).classList.add('active');
  (el || event.target).classList.add('active');
  window.dispatchEvent(new Event('resize'));
}

// Toggle assignee group
function toggleGroup(header) {
  const tickets = header.nextElementSibling;
  tickets.classList.toggle('open');
  const arrow = header.querySelector('.chevron');
  if (arrow) arrow.style.transform = tickets.classList.contains('open') ? 'rotate(180deg)' : 'rotate(0deg)';
}

// Filter defaulters
let activeTierFilter = 'all';
function setTierFilter(tier, btn) {
  activeTierFilter = tier;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  filterDefaulters();
}

function filterDefaulters() {
  const query = document.getElementById('searchDefaulters').value.toLowerCase();
  document.querySelectorAll('.assignee-group').forEach(group => {
    const name = group.dataset.assignee;
    const tiers = group.dataset.tiers;
    const matchesSearch = !query || name.includes(query) || group.innerHTML.toLowerCase().includes(query);
    const matchesTier = activeTierFilter === 'all' || tiers.includes(activeTierFilter);
    group.style.display = matchesSearch && matchesTier ? 'block' : 'none';
  });
}

function filterTickets() {
  const query = document.getElementById('searchTickets').value.toLowerCase();
  document.querySelectorAll('#tickets-table tr:not(:first-child)').forEach(row => {
    row.style.display = !query || row.dataset.search.includes(query) ? '' : 'none';
  });
}

// Charts
document.addEventListener('DOMContentLoaded', function() {
  const AXIS = '#625d7a', SPLIT = 'rgba(120,87,255,0.14)', FONT = 'Inter', PIE_BORDER = '#ffffff';
  const tooltipStyle = {
    backgroundColor: 'rgba(255,255,255,0.97)', borderColor: 'rgba(120,87,255,0.4)',
    borderWidth: 1, textStyle: { color: '#1c1830', fontFamily: FONT },
    extraCssText: 'backdrop-filter: blur(8px); border-radius: 10px; box-shadow: 0 8px 24px rgba(120,87,255,0.18);'
  };

  // Severity donut
  const sevChart = echarts.init(document.getElementById('chart-severity'));
  sevChart.setOption({
    tooltip: { trigger: 'item', ...tooltipStyle },
    legend: { bottom: 0, textStyle: { color: AXIS, fontFamily: FONT }, icon: 'circle', itemWidth: 8, itemHeight: 8 },
    series: [{
      type: 'pie', radius: ['48%', '72%'], center: ['50%', '44%'], avoidLabelOverlap: true,
      itemStyle: { borderColor: PIE_BORDER, borderWidth: 3, borderRadius: 6 },
      label: { show: false },
      emphasis: { scale: true, scaleSize: 6, label: { show: true, color: '#1c1830', fontFamily: FONT, fontWeight: 700, formatter: '{c}' } },
      data: [
        { value: {{ stats.tiers.severe }}, name: 'Severe (60+d)', itemStyle: { color: '#e11d48' }},
        { value: {{ stats.tiers.critical }}, name: 'Critical (31-60d)', itemStyle: { color: '#ea580c' }},
        { value: {{ stats.tiers.overdue }}, name: 'Overdue (15-30d)', itemStyle: { color: '#d97706' }},
        { value: {{ stats.tiers.warning }}, name: 'Warning (7-14d)', itemStyle: { color: '#ca8a04' }},
      ]
    }]
  });

  // Top defaulters bar
  const defChart = echarts.init(document.getElementById('chart-defaulters'));
  const topGroups = {{ assignee_groups[:15]|map(attribute='assignee')|list|tojson }};
  const topCounts = {{ assignee_groups[:15]|map(attribute='issues')|map('length')|list|tojson }};
  const barGrad = new echarts.graphic.LinearGradient(0, 0, 1, 0, [
    { offset: 0, color: '#7857ff' }, { offset: 1, color: '#b794ff' }
  ]);
  defChart.setOption({
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' }, ...tooltipStyle },
    grid: { left: 8, right: 40, top: 10, bottom: 8, containLabel: true },
    xAxis: { type: 'value', minInterval: 1, axisLabel: { color: AXIS, fontFamily: FONT }, splitLine: { lineStyle: { color: SPLIT }}},
    yAxis: { type: 'category', data: topGroups.reverse(), axisLabel: { color: '#1c1830', fontSize: 11, fontFamily: FONT, width: 130, overflow: 'truncate' }, axisLine: { lineStyle: { color: SPLIT }}, axisTick: { show: false }},
    series: [{ type: 'bar', data: topCounts.reverse(), barWidth: '60%', label: { show: true, position: 'right', color: AXIS, fontFamily: FONT, fontWeight: 600 }, itemStyle: { color: barGrad, borderRadius: [0,5,5,0] }}]
  });

  // Status breakdown
  const statusChart = echarts.init(document.getElementById('chart-status'));
  const statusData = {{ stats.statuses|tojson }};
  const statGrad = new echarts.graphic.LinearGradient(0, 0, 0, 1, [
    { offset: 0, color: '#b794ff' }, { offset: 1, color: '#7857ff' }
  ]);
  statusChart.setOption({
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' }, ...tooltipStyle },
    grid: { left: '6%', right: '5%', top: '6%', bottom: '25%' },
    xAxis: { type: 'category', data: Object.keys(statusData), axisLabel: { color: AXIS, rotate: 30, fontSize: 11, fontFamily: FONT }, axisLine: { lineStyle: { color: SPLIT }}},
    yAxis: { type: 'value', axisLabel: { color: AXIS, fontFamily: FONT }, splitLine: { lineStyle: { color: SPLIT }}},
    series: [{ type: 'bar', data: Object.values(statusData), barWidth: '55%', itemStyle: { color: statGrad, borderRadius: [5,5,0,0] }}]
  });

  // Priority breakdown
  const prioChart = echarts.init(document.getElementById('chart-priority'));
  const prioData = {{ stats.priorities|tojson }};
  // Match by P-level prefix; anything unknown gets a distinct vibrant color.
  const prioPrefix = { 'P0': '#e11d48', 'P1': '#f43f5e', 'P2': '#f97316', 'P3': '#eab308', 'P4': '#22c55e', 'P5': '#06b6d4' };
  const fallbackPalette = ['#7857ff', '#a06bff', '#3b82f6', '#06b6d4', '#ec4899', '#14b8a6', '#f59e0b', '#8b5cf6'];
  let fbIdx = 0;
  function prioColor(name) {
    if (/^none$/i.test(name) || /unassigned/i.test(name)) return '#b8b2cf';
    const m = name.match(/P(\\d)/i);
    if (m && prioPrefix['P' + m[1]]) return prioPrefix['P' + m[1]];
    const lower = name.toLowerCase();
    if (lower.includes('highest') || lower.includes('showstopper') || lower.includes('blocker')) return '#e11d48';
    if (lower.includes('high') || lower.includes('critical')) return '#f97316';
    if (lower.includes('medium') || lower.includes('major')) return '#eab308';
    if (lower.includes('low') || lower.includes('minor')) return '#22c55e';
    return fallbackPalette[fbIdx++ % fallbackPalette.length];
  }
  // Prettify long names like "P2_Critical_with_workaround" -> "P2 Critical With Workaround"
  function prioLabel(name) {
    return name.replace(/_/g, ' ').replace(/\\b\\w/g, c => c.toUpperCase());
  }
  prioChart.setOption({
    tooltip: { trigger: 'item', formatter: p => prioLabel(p.name) + ': <b>' + p.value + '</b> (' + p.percent + '%)', ...tooltipStyle },
    legend: { type: 'scroll', bottom: 0, textStyle: { color: AXIS, fontFamily: FONT, fontSize: 11 }, icon: 'circle', itemWidth: 8, itemHeight: 8, formatter: prioLabel },
    series: [{
      type: 'pie', radius: ['48%', '72%'], center: ['50%', '42%'], avoidLabelOverlap: true,
      itemStyle: { borderColor: PIE_BORDER, borderWidth: 3, borderRadius: 6 },
      label: { show: false },
      emphasis: { scale: true, scaleSize: 6, label: { show: true, color: '#1c1830', fontFamily: FONT, fontWeight: 700, formatter: '{c}' } },
      data: Object.entries(prioData).map(([k,v]) => ({ value: v, name: k, itemStyle: { color: prioColor(k) }}))
    }]
  });

  window.addEventListener('resize', () => {
    sevChart.resize(); defChart.resize(); statusChart.resize(); prioChart.resize();
  });
});
</script>

<!-- Manual-send action bar -->
<div class="action-bar" id="actionBar">
  <div class="count"><span id="selCount">0</span> selected</div>
  <button class="btn btn-ghost" onclick="clearSelection()">Clear</button>
  <button class="btn btn-ghost" onclick="exitManualMode()">Cancel</button>
  <button class="btn btn-primary" id="sendBtn" onclick="openConfirm()" disabled>🔔 Send Reminders</button>
</div>

<!-- Password modal -->
<div class="modal-overlay" id="pwModal">
  <div class="modal">
    <h3>🔒 Authorization required</h3>
    <p>Manual reminders can only be sent by authorized users. Enter the send password to continue.</p>
    <input type="password" id="pwInput" placeholder="Enter password" onkeydown="if(event.key==='Enter')submitPassword()">
    <div class="err" id="pwErr"></div>
    <div class="modal-actions">
      <button class="btn btn-ghost" onclick="closePwModal()">Cancel</button>
      <button class="btn btn-primary" onclick="submitPassword()">Unlock</button>
    </div>
  </div>
</div>

<!-- Confirm modal -->
<div class="modal-overlay" id="confirmModal">
  <div class="modal">
    <h3>🔔 Send reminders?</h3>
    <p id="confirmText"></p>
    <div class="summary-list" id="confirmList"></div>
    <div class="modal-actions">
      <button class="btn btn-ghost" onclick="closeConfirm()">Cancel</button>
      <button class="btn btn-primary" id="confirmSendBtn" onclick="sendSelected()">Yes, send now</button>
    </div>
  </div>
</div>

<div class="toast-wrap" id="toastWrap"></div>

<div class="footer">RVDE Defaulter Dashboard · Generated {{ generated_at }} · Data from {{ jira_domain }}</div>
</body>
</html>'''


# ── Manual / ad-hoc selection ─────────────────────────────────────────

def find_groups_by_query(assignee_groups, query):
    """Find assignee groups matching a name (case-insensitive substring) or exact email."""
    q = query.strip().lower()
    exact_email = [g for g in assignee_groups if (g.get("email") or "").lower() == q]
    if exact_email:
        return exact_email
    return [g for g in assignee_groups if q in g["assignee"].lower()]


def single_ticket_group(issues, key):
    """Build a one-ticket 'group' (for the ticket's assignee) so it can be sent like any other."""
    key = key.strip().upper()
    match = next((i for i in issues if i["key"].upper() == key), None)
    if not match:
        return None
    return {
        "assignee": match["assignee"],
        "email": match.get("assignee_email", ""),
        "issues": [match],
        "max_overdue": match["days_overdue"],
    }


def interactive_pick(assignee_groups):
    """Show a numbered list of defaulters and let the user pick one or more to notify."""
    print("\n👥 Select who to notify (top defaulters):\n")
    for idx, g in enumerate(assignee_groups, 1):
        print(f"  [{idx:>2}] {g['assignee']:<28} {len(g['issues']):>3} tickets  "
              f"(worst {g['max_overdue']}d)  {g.get('email') or 'no email'}")
    print("\n  Enter numbers separated by commas (e.g. 1,3,5), or 'q' to cancel.")
    raw = input("  > ").strip()
    if not raw or raw.lower() == "q":
        return []
    chosen = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit() and 1 <= int(part) <= len(assignee_groups):
            chosen.append(assignee_groups[int(part) - 1])
    return chosen


# ── Main ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="RVDE Defaulter Dashboard")
    parser.add_argument("--notify", action="store_true", help="Send Slack notifications to everyone (with cooldown)")
    parser.add_argument("--urgent", action="store_true", help="Override cooldowns (use with --notify)")
    parser.add_argument("--serve", action="store_true", help="Open dashboard in browser")
    parser.add_argument("--send-to", metavar="NAME_OR_EMAIL",
                        help="Manually notify one person now (match by name or email), ignoring cooldown")
    parser.add_argument("--send-ticket", metavar="KEY",
                        help="Manually notify the assignee about a single ticket now, e.g. RVDE-1234")
    parser.add_argument("--pick", action="store_true",
                        help="Interactively choose which defaulters to notify now")
    args = parser.parse_args()

    if not JIRA_API_TOKEN:
        print("❌ JIRA_API_TOKEN not set. Copy .env.example to .env and fill in your token.")
        sys.exit(1)

    # Fetch and process
    start = time.time()
    issues_raw = fetch_all_issues()
    elapsed = time.time() - start
    print(f"   ⏱️  Fetched in {elapsed:.1f} seconds")

    issues = process_issues(issues_raw)
    assignee_groups = group_by_assignee(issues)
    stats = compute_stats(issues)

    # Generate dashboard
    output = generate_dashboard(issues, assignee_groups, stats)

    # Manual / ad-hoc sends (bypass cooldown since they are explicit)
    if args.send_ticket:
        group = single_ticket_group(issues, args.send_ticket)
        if not group:
            print(f"❌ Ticket '{args.send_ticket}' not found among overdue tickets.")
        elif group["assignee"] == "Unassigned":
            print(f"⚠️  {args.send_ticket} is unassigned — nobody to notify.")
        else:
            print(f"📨 Manually notifying {group['assignee']} about {args.send_ticket.upper()}...")
            send_slack_notification([group], ignore_cooldown=True)

    if args.send_to:
        matches = find_groups_by_query(assignee_groups, args.send_to)
        if not matches:
            print(f"❌ No overdue defaulter matches '{args.send_to}'.")
        elif len(matches) > 1:
            names = ", ".join(g["assignee"] for g in matches)
            print(f"⚠️  '{args.send_to}' matched multiple people: {names}. Be more specific (or use --pick).")
        else:
            print(f"📨 Manually notifying {matches[0]['assignee']}...")
            send_slack_notification(matches, ignore_cooldown=True)

    if args.pick:
        chosen = interactive_pick(assignee_groups)
        if chosen:
            print(f"📨 Notifying {len(chosen)} selected person(s)...")
            send_slack_notification(chosen, ignore_cooldown=True)
        else:
            print("   Nothing selected — no messages sent.")

    # Scheduled notification to everyone (respects cooldown)
    if args.notify:
        print("📨 Sending notifications...")
        send_slack_notification(assignee_groups, urgent=args.urgent)

    # Serve
    if args.serve:
        port = 8080
        os.chdir(SCRIPT_DIR)
        handler = http.server.SimpleHTTPRequestHandler
        server = http.server.HTTPServer(("", port), handler)
        print(f"\n🌐 Dashboard: http://localhost:{port}/dashboard.html")
        webbrowser.open(f"http://localhost:{port}/dashboard.html")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n👋 Server stopped")
    else:
        print(f"\n✅ Done! Open: {output}")
        print("   Or run: python defaulter_dashboard.py --serve")


if __name__ == "__main__":
    main()
