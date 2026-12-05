# Alabama Men's Basketball 2026-27 Live Calendar

Auto-updating iCalendar feed and schedule page for the 2026-27 Alabama Men's Basketball season, sourced directly from [Alabama Athletics](https://rolltide.com/sports/mens-basketball/schedule).

## Live Links
- Schedule & Subscribe Page: https://rolltidehero.github.io/alabama-mbb-calendar/
- Direct `.ics` Subscription URL: https://rolltidehero.github.io/alabama-mbb-calendar/alabama-mbb-2026-27.ics
- Webcal Link: webcal://rolltidehero.github.io/alabama-mbb-calendar/alabama-mbb-2026-27.ics

## Automation
- `update_calendar.py`: Single self-contained Python script (standard library only) that fetches the official schedule, searches YouTube for live streams (`Alabama vs [opponent] live`) and highlights/replays, detects TV channel confirmations, tip-off time updates, SEC Tournament bracket announcements, and dispatches alerts.
- `.github/workflows/update-calendar.yml`: Runs every Monday, twice daily from March 7–25 for SEC Tournament bracket updates, and every 30 minutes during game hours (`--gameday-only`) to catch live YouTube streams at tip-off.

## Notification Alerts
Alerts trigger automatically whenever a TV channel is confirmed/changed, a tip-off time is confirmed/changed, an SEC Tournament matchup is announced, or a live YouTube stream is found:
- **GitHub Issue Alerts (Active by default)**: Automatically comments on an open `Alabama MBB Live Alerts` issue (which triggers GitHub email/mobile notifications when watching this repo).
- **Optional Instant Push / Webhooks**: Add any of these GitHub repository secrets under Settings -> Secrets and variables -> Actions:
  - `NTFY_TOPIC` (e.g., `your-secret-topic` or full ntfy URL)
  - `DISCORD_WEBHOOK_URL`
  - `PUSHOVER_TOKEN` and `PUSHOVER_USER`
  - `WEBHOOK_URL` (generic JSON webhook for Home Assistant, Slack, Gotify, etc.)
- **Test Alerts Anytime**: Run Actions -> Update Alabama MBB Calendar -> Run workflow -> check `Send a test notification alert`.
