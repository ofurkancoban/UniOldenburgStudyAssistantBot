# Privacy notice

Students read the same notice in the bot with /privacy, also before they have access. The in-bot text (`privacy_notice_text` in `unibot/auth.py`) and this file say the same thing; change both together.

## Who

This bot is an independent student project, not run by or connected to the University of Oldenburg or the Studierendenwerk. Each running copy is run by its operator, whose contact the bot shows in the notice (`OPERATOR_CONTACT`, else the first administrator's Telegram @username). The operator answers every question about your data.

## What is kept, and why

- Your Telegram ID, name and username: to know who you are and to write to you.
- Your university session, encrypted (never your password): to read your courses, files, announcements, dates, grades, exam registrations and fee status for you. The login page is the university's own, opened through the bot's server, so your username and password pass through that server on their way to the university; they are not stored or logged.
- What you add yourself: tasks, reminders, settings, weather place, home address, meal and outfit preferences. Personal records are encrypted with a key of your own.
- Course content (files, announcements, forum posts) reaches other students only if they follow the same course.

## Who else handles it

- Telegram carries every message.
- Requests to the university can go through a Cloudflare relay (Worker), and the login page through a Cloudflare tunnel.
- AI features, only while you allow them on the Privacy screen: GWDG (academic cloud) and OpenRouter. Voice messages go to GWDG Whisper or Google speech recognition.
- Open-Meteo gets your weather place; OpenStreetMap sees a home address once to find it, and VBN gets it rounded to about 100 m.

## How long

- Until you delete it: Delete my data on the Privacy screen removes everything at once and signs you out.
- Nightly database backups (one encrypted copy off the server) are kept for 7 days, so deleted data is gone from them a week later.
- Technical logs, which can contain your Telegram ID, are overwritten as they fill up.

## Your rights

Download my data gives you everything stored about you, Delete my data erases it, and /stop pauses the bot. Under the GDPR you may also ask the operator for access, correction, restriction or deletion at any time.
