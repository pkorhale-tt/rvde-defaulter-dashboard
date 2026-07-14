# RVDE Defaulter Dashboard 🚨

A Python-powered dashboard that identifies overdue Jira tasks (7+ days past due date) in the RVDE project, grouped by assignee, with smart Slack notifications.

## ⚡ Speed Comparison

| Tool | 522 tickets | Why |
|------|:-----------:|-----|
| Google Apps Script | ~60 sec (timeout) | Sequential API calls |
| **Python (this)** | **~5-8 sec** | Parallel API calls |

## 🚀 Quick Setup (5 minutes)

### Step 1: Install dependencies
```bash
pip install -r requirements.txt
```

### Step 2: Configure
```bash
cp .env.example .env
```
Edit `.env` and paste your Jira API token:
```
JIRA_DOMAIN=tenstorrent.atlassian.net
JIRA_EMAIL=pkorhale@tenstorrent.com
JIRA_API_TOKEN=your_actual_token_here
SLACK_WEBHOOK_URL=your_slack_webhook_or_leave_empty
```

### Step 3: Run
```bash
# Generate dashboard only
python defaulter_dashboard.py

# Generate + open in browser
python defaulter_dashboard.py --serve

# Generate + send Slack notifications
python defaulter_dashboard.py --notify

# Urgent: override cooldowns, notify everyone
python defaulter_dashboard.py --notify --urgent
```

## 📁 Output Files

| File | Purpose |
|------|---------|
| `dashboard.html` | Interactive HTML dashboard (share this!) |
| `notification_log.json` | Tracks who was notified and when |

## 📡 Notification Strategy

| Tier | Days Overdue | Re-notify Every |
|------|:-----------:|:---------------:|
| 🟡 Warning | 7-14 days | Every 7 days |
| 🟠 Overdue | 15-30 days | Every 5 days |
| 🔴 Critical | 31-60 days | Every 3 days |
| 🚨 Severe | 60+ days | Daily |

## ⏰ Automate with GitHub Actions

Create `.github/workflows/defaulter-check.yml`:
```yaml
name: RVDE Defaulter Check
on:
  schedule:
    - cron: '30 3 * * 1-5'  # 9:00 AM IST, Mon-Fri
  workflow_dispatch:

jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - run: pip install -r requirements.txt
      - run: python defaulter_dashboard.py --notify
        env:
          JIRA_API_TOKEN: ${{ secrets.JIRA_API_TOKEN }}
          SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}
```

Then add `JIRA_API_TOKEN` and `SLACK_WEBHOOK_URL` as repository secrets.

## 🔄 Ownership Transfer (before leaving)

1. Push repo to a shared GitHub org/team
2. New owner updates `JIRA_EMAIL` in `.env`
3. New owner generates their own Jira API token
4. Update GitHub Actions secrets
5. Done — 5 minutes!
