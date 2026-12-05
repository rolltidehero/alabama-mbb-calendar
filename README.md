# Alabama Men's Basketball 2026-27 Live Calendar

Auto-updating iCalendar feed and schedule page for the 2026-27 Alabama Men's Basketball season, sourced directly from [Alabama Athletics](https://rolltide.com/sports/mens-basketball/schedule).

## Live Links
- Schedule & Subscribe Page: https://rolltidehero.github.io/alabama-mbb-calendar/
- Direct `.ics` Subscription URL: https://rolltidehero.github.io/alabama-mbb-calendar/alabama-mbb-2026-27.ics
- Webcal Link: webcal://rolltidehero.github.io/alabama-mbb-calendar/alabama-mbb-2026-27.ics

## Automation
- `update_calendar.py`: Single self-contained Python script (standard library only) that fetches the official schedule, detects TV channel confirmations, tip-off time updates, final scores, and SEC Tournament bracket announcements, and rebuilds the `.ics`, HTML page, and Markdown table.
- `.github/workflows/update-calendar.yml`: Runs every Monday (and twice daily from March 7–25 for SEC Tournament bracket updates) and pushes changes automatically to GitHub Pages.
