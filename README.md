# 🎓 Uni Oldenburg Study Assistant Bot

<div align="center">

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Bot-2CA5E0?style=for-the-badge&logo=telegram&logoColor=white)
![Architecture](https://img.shields.io/badge/Stud.IP-JSON%3AAPI-blue?style=for-the-badge)

</div>

The ultimate Telegram companion for students at the **University of Oldenburg**. This bot seamlessly bridges the gap between the **Stud.IP** portal and your daily messaging app, providing real-time intelligence on your academic life.

---

## 🔌 How It Talks to Stud.IP

Courses, files and folders, announcements, messages and forum posts are read from Stud.IP's own JSON:API (`/jsonapi.php/v1`), using the same logged-in session as the web pages, so no API registration is needed. Each of them falls back to reading the HTML page if the API ever fails. Signing in (the university SSO, done by the student in the /login Mini App), enrolment and everything from StuMS (exam dates, registration, grades) still go through the web pages, since there is no API for them.

All outgoing requests to Stud.IP, StuMS, and NetIQ SSO can optionally be routed through a **Cloudflare Worker reverse proxy** (`CLOUDFLARE_WORKER_URL`). This routes bot requests through Cloudflare's rotating edge IPs to preserve privacy and mask the VPS host IP, while preserving session cookies and redirects. If unset, the bot falls back directly to transparent native requests.

Alternatively set `UNI_PROXY_URL` (for example `socks5://127.0.0.1:40000`, which is **Cloudflare WARP in proxy mode**: `warp-cli mode proxy`, `warp-cli proxy port 40000`, `warp-cli connect`) and every request to the university, including the OAuth token refresh, leaves through that SOCKS5 proxy instead. The server's own address then never reaches the university, there is no daily request limit like the Worker's, and the Worker is not used even when `CLOUDFLARE_WORKER_URL` is still set. There is no fallback: when the proxy is down the requests fail (and `/healthcheck` shows "University proxy: NOT reachable") instead of leaving from the server. Needs `aiohttp-socks` (in `requirements.txt`).

Every request to a university host goes through one transport (`studip_http.py` + `StudIPSession.request`), shared by all users: redirects are followed hop by hop with the exact cookies a browser would send to that host and path, parallel requests per host are capped, background requests are spaced out, and a host that answers 429/503 is paused instead of retried. StuMS checks first reuse the existing StuMS session (kept warm by the keep-alive) and only run the SSO handoff when StuMS reports "Login notwendig", so a student account is not signed in over and over. If the university SSO session itself has expired, the bot asks the student to use **🎓 Sign In to StuMS** in `/login` once.

**Multi-user:** each student's StuMS checks (registrations, grades, fees, exam dates) run with their own session, their own cache file (`exam_reminder_cache_<telegram_id>.json`) and are sent only to them, one student after another with a short random pause. Stud.IP inbox messages are private too (`messages_cache_<telegram_id>.json`). Course content (announcements, files, forum) is fetched once and fanned out to the students of that course.

---

## ✨ Power Features

### 📅 Smart Scheduling & Reminders
*   **Morning Summary (07:00 AM)**: Get a daily briefing delivered to your chat, automatically **pinned** so it's always one tap away at the top of the chat - pinning isn't automatic in Telegram (a pinned message stays pinned forever otherwise), so yesterday's summary is unpinned first each morning before today's is pinned, keeping exactly one summary pinned at a time. Everything AI-generated in it (lunch pick, outfit try-on image, voice narration) is prepared from 06:30, then the whole summary is sent at once at exactly 07:00 instead of trickling in while it's being generated. If the bot starts after 07:00, it prepares and sends right away.
    *   **⏳ Exam countdown**: every registered exam you still have ahead of you gets its own line - name and "in N days" (or "tomorrow"/"today") - right in the same pinned summary, not just the nearest one. Updates automatically every morning along with everything else.
    *   **Today's Schedule**: A clean list of your lectures and locations.
    *   **🌤️ Weather**: Free, keyless [Open-Meteo](https://open-meteo.com) data for **📍** whatever location you've set via `/status → "📍 Set Location"` (just type a city/place name - it's geocoded automatically; defaults to Uni Oldenburg's coordinates if you've never set one), focused on the 8–11 AM leaving-home window specifically (not a whole-day average - a stormy afternoon shouldn't spoil a clear morning read, or hide a wet one). What matters is whether it'll be dry, rainy, sunny etc. and what to bring - not the exact degree count - so it comes with a one-line prep tip (umbrella, warm coat, ...). Skipped quietly if the weather service is unreachable. Also shown on the interactive **📅 Today** view (not just this automatic summary), feeds **💬 Voice Q&A** (below), and adjusts **Lecture Reminders** (below) for a wet first class of the day.
    *   **✅ Today's Tasks**: Any personal task/reminder due today (see ✅ Personal Tasks & Reminders below) is listed right alongside the schedule - only shown when there's actually one due that day.
    *   **🍽️ Lunch pick**: the same AI-judged dish pick as **"What should I eat?"** (see 🍽️ Enhanced Mensa Menu below), folded straight into the summary - no separate ask needed. Comes with the dish name/location in the text, a photo of the dish when one can be matched (captioned with the dish name and its counter, so the photo makes sense on its own), and it's woven naturally into the spoken briefing below too.
    *   **Mensa Menu**: The full cafeteria menu with allergens and special labels (e.g., ⭐ Limited).
    *   **🔊 Spoken briefing, automatically**: right after the text summary, a second message arrives as an actual voice note - a warm, upbeat narration of the day (weather, schedule, today's tasks, *and* the lunch pick, all woven in naturally, clothing advice included) that a free OpenRouter LLM writes fresh every morning (not a fixed template - the opening line and phrasing are different every time), turned into speech by the same free TTS pipeline as **🔊 Listen** (see 🎙️ Voice Commands). No tap needed; if generation or conversion fails, it's skipped quietly and the text summary above still went out. If you've set your name via **/status → "👤 Set Your Name"**, the narration greets you by it.
*   **Lecture Reminders**: Automatically receive a notification **30 minutes before** each class starts. No more running late across campus! For the day's **first** class specifically, a wet forecast (see 🌤️ Weather above) widens that to **~45 minutes** and adds a heads-up to grab an umbrella - later classes are just a walk across campus, so only the actual leaving-home commute gets the extra lead time.
*   **🚶 Leave-home alert**: under `/status → 🌤️ Weather & Location → 🏠 Set home address or stop` (also `/settings → Daily life`), a student can save a street address or just the name of their nearest bus stop. OpenStreetMap (Nominatim) turns it into a map position, which is stored in their encrypted record. On a day whose first class is on campus (the room says which campus; the home campus from `/settings` counts only when the room doesn't, and online classes are skipped), VBN's journey planner finds the latest connection that still arrives 5 minutes before the class. A message comes **20 minutes before** they must leave, with the line, stop, times and live delay when VBN has it. The connection is looked up once within 3 hours of the class and again just before the alert. VBN serves its API over plain HTTP only, so it gets the home position rounded to about 100 m. Needs `VBN_API_KEY` (free from api@vbn.de); without it the setting is hidden. Connection data: VBN, CC BY-SA 4.0.
*   **🕒 Free Time**: The **📅 Today** view, the **📆 Week Plan** and the morning summary list your free time: before the first class, between two classes, after the last one, or the whole planned day when there are no classes. Each student sets the rules under `/settings → 🕒 Free time`: the **planned day** (09:00 to 19:00 by default, in 30 minute steps), the **shortest window** worth showing (30, 45, 60 or 90 minutes; 60 by default), the **reminder** (15, 30 or 60 minutes before a window, or off; 30 by default), **weekends** (not planned by default), the **lunch break** (30, 45 or 60 minutes between 11:30 and 14:00, or none; 45 by default) and recurring **busy times** such as a job or sport, sent as text ("Tue 14:00-18:00 Work", "Weekdays 17:30-19:00 Job"). Classes, Stud.IP calendar entries and busy times are never offered as free time. On today's view, free time already over is dropped and a running window shows the time left. A **🔔 Free Time Reminder** gives the time, length, which classes it sits between and any campus travel. The bot only says when you are free, never what or where to study. The **🔊 Listen** weekly narration mentions the longest one or two naturally too.

### 📊 Real-time Monitoring (Unified Watcher)
The bot runs a state-of-the-art background loop that tracks:
*   **📢 Announcements**: Instant forwarding of course updates and news.
*   **📁 File Manager**: Detects new uploads. Download files **directly** with one click. A course is scanned once with one member's account and the alert (with the file) goes to everyone following it, so folders only some members see (hand-in, group, hidden and timed folders) are left out of that scan.
*   **💬 Forum Discussions**: Stay in the loop with new posts and full conversation history.
*   **📨 Direct Messages**: Never miss an important message from lecturers or peers. The inbox is checked every 60 seconds on its own, so a new message usually reaches Telegram within about a minute.
*   **🟢 WhatsApp Integration**: Forward any announcement or message directly to a target WhatsApp group with the tap of a button. The bot runs a local Node.js microservice to handle secure WhatsApp sessions.
*   **👀 Watch Previous Semester Too**: `/status` has a toggle (off by default) that extends Announcements, File Manager, and Forum Discussions above to also watch the semester right before your current one, not just your active courses (Direct Messages aren't course-scoped, so this doesn't change those). Useful if a retake course or a module you're still following doesn't show up in the new term. Flip it anytime from `/status`; takes effect on the next check cycle, no restart needed.

### 🍽️ Enhanced Mensa Menu
A beautiful, emoji-rich menu with:
- Pricing for students/guests.
- Full allergen and additive guide.
- **Smart Filtering**: Identification of Vegan (🌿 V+), Vegetarian (🥗 V), and meat types.
- **🚫 Food Preferences**: Tell the bot what you don't eat (by tapping **"⚙️ Food Preferences"** on the menu, or just saying it out loud - see 🎙️ Voice Commands below) and it hides matching dishes from every menu view from then on, checking both official allergen/ingredient codes (e.g. pork, fish, nuts) and free-text ingredients (e.g. "mushrooms") that aren't in the official code table. The same **"⚙️ Food Preferences"** screen lists everything currently avoided with a one-tap **"Allow again"** button per item (plus **"🗑 Clear all"**), or just say "I eat fish now" / "stop avoiding mushrooms" to undo it by voice.
- **🍽️ "What should I eat?"**: tap the button on the menu, or ask out loud - a free OpenRouter LLM judges and picks **one** recommended dish from today's Counter/Culinarium options (not the full menu list - this is a single pick, not a browse), weighing **the ingredients you like** (tap **"👍 Add liked ingredients"** on the ⚙️ Food Preferences screen and type e.g. "chicken, pasta, tofu"; English words also find the German dish names), **variety** (what you were recommended in the last two weeks is held back, and asking again gives something else), price, and likely nutritional value together. The pick is made for you alone, from your own tastes and your own history, also in the morning summary (nothing is shared between students), so it is no longer the same dish for everyone every day. Dishes with ingredients you avoid never appear. Comes as a quick text line naming which Counter (1-4) or Culinarium section it's at plus the dish name, a **photo of the dish** when one can be matched on the Studierendenwerk's public Speiseplan site, then the pick's reasoning as text (no voice message). Always excludes pork, alcohol, wine, and gelatine on top of whatever's in your **🚫 Food Preferences**, and never a weather-based suggestion - purely about the food itself.
- **📸 "Show Dish Photos"**: photos are opt-in, not automatic - the full text menu is always just the text menu. Tap **"📸 Show Dish Photos"** (above ⚙️ Food Preferences, on any day view including ⬅️/➡️ navigation) to get a photo for every dish on *that* day that could be matched on the Studierendenwerk's public Speiseplan site, each as its own message captioned with the dish's name, Counter/Culinarium location, description, allergens, and price. Best-effort: a fetch/match failure for a dish just means no photo for it, never a hard error.
- **⏰ Food Alarm** (the **"⏰ Food Alarm"** button on both canteens' menus, `unibot/food_alarm.py`): watch dishes you love with one-tap **🍕 Pizza** and **🥙 Döner** buttons (döner also matches kebab and dürüm) or **"➕ Add a dish"** for any word of your own (up to 10, e.g. lasagne, burger; the same English/German forms as liked ingredients). The public Speiseplan of Mensa Uhlhornsweg and Wechloy is read every 3 hours for the weekdays it already shows (about a week and a half ahead). A matching dish is announced **once, when it first shows up** (date, how many days away, canteen, price; several in one message), and on the day it is served a **reminder comes between 09:00 and 13:30**. Your diet and avoided ingredients still apply, quiet hours and the night hold it back, and the screen lists what is already on the plan. Students who watch nothing cause no requests.

### 👔 AI Wardrobe & Daily Outfit Suggestion
Catalog your clothes once, get a weather-aware outfit picked for you every morning - with an AI-generated image of yourself wearing it:
- **📸 "Add Clothing Item"** (`/status` → **"👔 My Wardrobe"**): send a photo of one piece of clothing and it's auto-tagged (type, color, warmth) by a free vision model and saved permanently - no need to resend it each day. Delete items or **"🗑 Clear all"** any time from the same screen.
- **🖼️ "Set Reference Photo"**: one fixed full-body photo of yourself, reused every morning for the try-on image. Resend it any time via `/status` to update it.
- **Automatic, in the Morning Summary**: toggle **"👔 Daily Outfit Suggestion"** on in `/status` and every morning, alongside the weather/lunch pick, a free OpenRouter LLM picks a coherent, temperature-banded outfit from your wardrobe (full layering below 5°C, shorts preferred above 18°C, a jacket whenever the morning starts below 10°C even if the afternoon warms up, added automatically if the model forgets it, etc.), always including a shoes item and a cap/beanie if your wardrobe has one. Among the weather-appropriate options it picks the pieces whose colors go together (neutrals as the base, at most one bold color or loud pattern, earth tones and tonal outfits, shoes/cap echoing a color from the top), and the message is just the chosen pieces as a bullet list. With `GWDG_API_KEY` set, the pick runs on GWDG's `deepseek-v4-flash-0731` (the best picks in a comparison of GWDG's models, usually in 2-7 s), otherwise or on failure it uses `OUTFIT_OPENROUTER_MODEL` (default `nvidia/nemotron-3-ultra-550b-a55b:free`, with its thinking phase off: it followed the layering rules in every test in 2-3 s, where the default model broke them or took minutes), falling back to `OPENROUTER_MODEL`. An image of your reference photo wearing the whole outfit (top/outerwear, bottom, shoes and cap/beanie, matched from their actual photos) is generated in one call via Google's Gemini image model **Nano Banana 2** on fal.ai (paid, $0.08/image at 1K) when `FAL_KEY` is set, picked after a live side-by-side comparison showed it matches the real items (cut, length, beanie shape/logo) better than FASHN, at lower cost and about a third of the time. Each image shows you in one of eight full-body poses picked at random (walking, three-quarter turn, hand in pocket, etc., none that hide garments, shoes or headwear) with a calm, closed-mouth expression, keeping the background and lighting of the reference photo. If that fails and `GWDG_API_KEY` is set, GWDG's free image editor (Qwen-Image-Edit-2511) dresses the reference photo from a text description of the garments written by GWDG's vision model (working from text keeps the person, while given the garment photos directly it swaps in a different person; the garments come out close but less exact than Nano Banana). After that it falls back to FASHN's try-on model (fal.ai, ~$0.075/image, chaining upper- and lower-body passes), then Hugging Face's free `OOTDiffusion` Space, then Cloudflare Workers AI's `FLUX.2`; on those fallbacks shoes/headwear are added in one more text-described pass via `FLUX.1-Kontext-Dev`. Falls back to a text-only outfit description if nothing could be generated. Skipped quietly (no nag message) until you've added at least one item and a reference photo. Quality depends heavily on the reference photo being a real, plain-background, front-facing, full-body shot. Today's pick is cached and resent (free) if triggered again the same day, and recently-worn items are soft-avoided for variety the next day.
- **👔 "Suggest Outfit Now"**: the same pick + try-on image on demand, any time - tap it from **"👔 My Wardrobe"** (shown once you have at least one item and a reference photo) without waiting for tomorrow's morning summary, and independent of whether the automatic toggle is on.
- **Rotation, likes and "Another one"**: every outfit comes with **👍 I like it** and **🔁 Another one** buttons. A like makes those pieces slightly more likely later, "Another one" picks again and steers away from today's pieces. The pick also rotates the wardrobe: pieces worn longest ago (up to 21 days of history) are preferred, and the model is told today's class times and whether both campuses are involved (times and campuses only, never course names).
- **Fixing and importing items**: **✏️ Fix item types** in the wardrobe screen corrects the type, subtype or warmth the vision model guessed. `/wardrobe_import` followed by up to 20 https image links (one per line) tags, describes and adds them; only public https hosts are fetched (no redirects, images up to 8 MB).
- **Laundry, gaps and history**: tops and bottoms count as dirty from the day after they were in an outfit and are left out of the picks until you mark them washed (**🧺 Laundry** in the wardrobe screen); the outfit message warns when only one clean top or bottom is left, and an all-dirty type still gets a pick. **🔎 What's missing?** lists what the wardrobe lacks for the temperature bands (shorts, sweater, coat, jacket, shoes, headwear) and items that look like duplicates (an import also flags them). **📜 History** shows the last 14 days and the most liked pieces.
- **Evening preview and rain alert** (both in the Outfit & Wardrobe menu): the evening preview (off by default, 20:00 to 22:00) sends tomorrow's pick as text only, from tomorrow's forecast and classes, without recording it as worn. The midday rain alert (on by default, 12:00 to 15:00) tells you once if the morning forecast was dry but the afternoon turned wet.
- **Image provider statistics**: each generated outfit image counts which provider delivered (Nano Banana, GWDG, FASHN and so on). The daily digest shows today's and yesterday's counts, text pick fallbacks and the paid image spend of the last 30 days, and the administrators get a message (at most every 6 hours) when every provider failed and the outfit went out as text only.

### 🎓 Exam & Grade Intelligence (StuMS/HISinOne)
The bot goes beyond Stud.IP and reverse-engineers the university's separate **StuMS/HISinOne** exam portal to close the entire loop - *register → remind → sit the exam → get the result*:
*   **📖 Registration Watcher**: Detects the moment an exam's registration window opens, and warns you **7 / 3 / 1 days** before it closes.
*   **✅❌ Register / Deregister In-Chat**: Browse open registrations and your current ones via **"🎓 Exam Registration"**, and (de)register with one tap - a confirmation step guards against accidental taps.
*   **📅 Exam Date Reminders**: Once registered, get pinged **3 / 1 / 0 days** before the exam, plus a heads-up a few hours before if a start time is set.
*   **🏆 Grade Notifications**: The instant a result is released (passed / not passed), you get a private message with your grade - and a separate, grade-**free** announcement that's safe to forward to a shared WhatsApp group.
*   **📜 Transcript Summary**: A running credit-weighted average grade and total ECTS, computed from your finalized results (**"📜 Transcript"** button).
*   **📚 My Exam Dates vs. 📋 All Exams**: "My Exam Dates" matches your active Stud.IP courses to their real StuMS module codes (name-matching alone is unreliable across the two systems) so you only see what's relevant; "All Exams" lists every upcoming date across your whole curriculum.

### 📝 Course Enrollment (Enroll / Sign Out)
Manage your own Stud.IP course enrolments (Veranstaltungsanmeldung) directly from the chat, scoped to your own degree programme (M.Sc. Applied Economics and Data Science) - no need to hunt through the website:
*   **➕ Enroll Course**: Lists every course component currently open for self-service enrolment, grouped by module - a module needing both a Lecture and a separate Seminar/Exercise shows each as its own row, since they're independent enrolments. Same-module rows share a color-emoji prefix (🔴🟠🟡🟢🔵🟣… then 🟥🟧🟨🟩…) so it's obvious at a glance which components belong together. Tap one, confirm, and you're enrolled.
    *   **Include Previous Semester**: a toggle button right on the list (off by default) also scans the semester right before the one you're viewing and merges its open components in - useful for a retake slot still open on a prior term's course instance. When on, each module header is tagged with its semester (e.g. `[Winter semester 2026/2027]`) so same-named modules from two different terms never get confused with each other. The setting persists until you flip it again.
*   **🚪 Sign Out of a Course**: Lists your currently enrolled courses (labeled `[Lecture]` / `[Exercise]` / `[Seminar]` where known) so you can withdraw from one with a tap and a confirmation.
*   **📆 Set Default Semester**: Pick one semester in `/status` and Files, Enroll Course, and Sign Out all skip straight to it instead of asking every time; each of those lists still offers a **📆 Change Semester** button at the bottom to view a different one just for that session.
*   **Read-only browsing, by design**: figuring out which courses are open is done entirely by reading Stud.IP's own "unrestricted access" badge on the module listing page and cross-checking your real enrolled-course list - it never touches the actual enrolment endpoint until you explicitly tap **Enroll → Yes**, so simply browsing or switching semesters can never enrol you in anything by accident.
*   **⚡ Fast Enroll**: schedule a one-shot enrolment attempt for a course link ahead of time (e.g. the moment a registration window opens), via `/status` → **"⚡ Fast Enroll"**.
*   All three actions live together under `/status` → **"🎓 Course Enrollment"**.

### ✅ Personal Tasks & Reminders
A lightweight to-do list that lives inside the bot:
*   Add a plain **to-do** or a **timed reminder** in free text. If the date/time is already in the same message (typed or spoken - e.g. "yarın rapor teslim et saat 15:00", "submit the report by next Friday"), a free OpenRouter LLM picks it up in one shot and skips the follow-up question entirely; otherwise you're asked "when is this due?" with the plain formats - `tomorrow 15:00`, `in 2 hours`, `20.09 09:00`.
*   **📘 Course tagging**: after setting the text and time, optionally tag the task to one of your currently-enrolled Stud.IP courses - shown in the task list as `[Course Name]`.
*   **📘 By Course**: pick a course to see its tagged tasks and upcoming StuMS exam dates together in one view.
*   Manage everything from **"📋 My Tasks"**: mark done, delete, or cancel a pending reminder.
*   Reminders fire automatically once due - no forced-reply prompts, so the bot's keyboard never disappears mid-flow. Comes with **✔️ Done** and snooze buttons (**+15 min**, **+1 hour**, **Tomorrow**) right on the reminder itself - no need to go dig it back up in **"📋 My Tasks"**.
*   Combines with **🔔 Upcoming** (under the Calendar message) for one chronologically-sorted view of task reminders, exam dates, and registration deadlines together.
*   **📝 "Add as Task" on new announcements**: every new Stud.IP announcement notification gets a **"📝 Add as Task"** button, right below **"📲 Forward to WA"**. Tapping it has a free OpenRouter LLM rephrase the announcement into a short to-do ("Review posted lecture slides", "Submit Problem Set 3", ...) and, if the text mentions an actual deadline, fills in the due date/time too - then saves it straight to your task list, tagged to the course, no typing needed. Purely informational announcements still get a sensible general to-do (just without a reminder time), since the button is only converted on tap, not pre-filtered.
*   **📝 AI-suggested tasks from forum posts**: new forum post notifications only get the same kind of button when a free OpenRouter LLM detects an actual deadline in the post (a submission date, an exam date, "by Friday", etc) - silently skipped otherwise, so a routine discussion reply doesn't get an irrelevant task suggestion.

### 🎙️ Voice Commands (AI Intent Routing)
Every voice note is transcribed first (via the free Google Web Speech API, no API key needed - **Turkish and English are both tried automatically**, `langdetect` picks whichever transcript actually matches its language) and shown back to you for a quick **✅ Yes / ✏️ Try again** confirmation before anything happens.

*   **Mid-wizard, it just answers the question** - e.g. speaking a due time while the bot is waiting for one behaves exactly like typing it.
*   **Otherwise, a free-tier LLM (via [OpenRouter](https://openrouter.ai)) classifies what you meant** and routes it to the matching action - no need to open a menu first:

    | You say (English or Turkish) | What happens |
    | :--- | :--- |
    | "remind me about the Computational Intelligence exam 3 days before" | 📌 Looks up that exam's real date (your registered sitting if known, otherwise the curriculum-wide date) and **saves the reminder task directly** - no follow-up questions asked. |
    | "sign me up for Computational Economics" | Finds the matching open course and offers a one-tap **Enroll?** confirmation. |
    | "unenroll me from Linear Algebra" | Same, for signing out of an enrolled course. |
    | "register me for the Macroeconomics exam" / "deregister me from my exam" | Same, for exam registration / deregistration. |
    | "show me my grades" | Opens **📜 Transcript**. |
    | "what are my upcoming exams" | Opens **📚 My Exam Dates**. |
    | "what's on the menu today" | Shows today's Mensa menu (filtered per your food preferences). |
    | "what should I eat today" | 🍽️ Picks **one** recommended dish instead of showing the full menu - see 🍽️ "What should I eat?" above. |
    | "I don't eat pork or mushrooms" | Saves those as food preferences, including the official allergen codes behind words like pork, fish or egg (see 🍽️ Enhanced Mensa Menu above). |
| "I like chicken and pasta" | Remembers them as ingredients you like: your lunch picks lean towards them (see 🍽️ "What should I eat?" above). |
| "I eat fish now" / "stop avoiding mushrooms" | Takes those off your do-not-eat list again. |
    | "I eat fish now" / "stop avoiding mushrooms" | Undoes an earlier food preference for that item. |
    | "show bot status" | Runs `/status`. |
    | "list the last file of Development Economics" | Finds that course's most recently uploaded file and offers a one-tap **📥 Download**. |
    | "list the files of Development Economics" | Lists every file/folder at that course's top level, each with its own tap-to-open/download button. |
    | "show every exam date in the curriculum" | Opens **📋 All Exams**. |
    | "what's coming up" | Opens **🔔 Upcoming** (tasks, exam dates, and deadlines together). |
    | "what's my schedule today" / "show this week's schedule" | Opens **📅 Today** / **📆 Week Plan**. |
    | "read me this week's schedule out loud" | 🔊 Same as above, but narrates the whole week instead of just today. |
    | "set my default semester" | Opens the semester picker used by **📆 Set Default Semester**. |
    | "run a manual sync" | Same as **🔁 Check** - force-refreshes messages/announcements/files/forum now. |
    | "list my scheduled fast enroll jobs" | Shows your pending **⚡ Fast Enroll** jobs. |
    | "read me today's schedule out loud" | 🔊 Synthesizes today's plan into an actual voice message (see below) instead of showing it as text. |
    | "what's my GPA" / "how many credits do I have left" / "am I free this week" | 💬 Open-ended questions get a real answer - see **Voice Q&A** below - rather than being forced into one of the fixed actions above. |
    | anything else the bot can't place at all | Asks **"Want me to save it as a task instead?"** rather than silently guessing. |
    | something ambiguous between two known actions (e.g. just "exam") | Offers up to two **"did you mean...?"** buttons for the closest-matching actions, plus a plain-task fallback - tapping one runs that action exactly as if you'd said it clearly the first time. |

    Destructive actions (enroll, sign out, exam register/deregister) are **never** executed directly from voice - the bot only figures out which button you meant and presents it pre-selected; tapping it still goes through the normal confirmation.

*   **🔊 Hear your daily plan**: tap **"🔊 Listen"** on the **📅 Today** schedule, or just say "read me today's schedule" - a free LLM (via OpenRouter) first writes a warm, freshly-improvised spoken narration of the day, including any tasks due that day (never a fixed template), which is then turned into a real voice message via a free OpenRouter text-to-speech model (`fish-audio/s2.1-pro-free:free` by default), converted to Telegram's voice-message format with `ffmpeg`. Falls back to a plain deterministic description (and, if TTS itself is unavailable, to plain text) so it never just does nothing. The same narration goes out automatically every morning alongside the Morning Summary - see 📅 Smart Scheduling & Reminders above.
*   **🔊 Hear your week**: same idea, for the **📆 Week Plan** - tap its **"🔊 Listen"** button or say "read me this week's schedule". The narration walks through the week day by day, calls out the busiest and lightest days, and weaves in anything due that week.
*   **👤 Personalized by name**: set your name once via **/status → "👤 Set Your Name"** and every narration - manual or automatic - greets you by it. All `ALLOWED_USER_IDS` share one name (they're the same person's other devices); if that ever changes, each stores its own separately (`get_user_name`).
*   **💬 Voice Q&A**: ask an open-ended question - "what's my GPA", "how many credits do I have left", "am I free this week", "what should I wear today", "kaç görevim kaldı" - and the bot pulls together a live snapshot of your actual schedule, registered exams, transcript, personal tasks, and today's weather (see 🌤️ Weather above), hands it to a free OpenRouter LLM, and answers using only that data (it says so honestly if the answer isn't in there rather than guessing). The answer arrives **both as a text message and as a spoken voice note**. Prefers a specific action (e.g. **📅 Today**, **📜 Transcript**) when the question is really just "show me X"; this is for questions that need combining or reasoning across your data instead.
*   **📄 Scanned course files**: with `GWDG_API_KEY` set, scanned PDFs and handwritten notes, which give the regular PDF reader next to no text, are read with GWDG's Docling OCR for the **🎧 audio summary** of a course file. Spoken questions are answered from your schedule, exams, grades, tasks and the weather; the bot does not read your course material for them.

> [!NOTE]
> Voice-note transcription requires **ffmpeg** on the server (`apt install ffmpeg` / `brew install ffmpeg`) to convert Telegram's audio format. `setup.sh` warns if it's missing.
>
> Intent routing (and 🔊 Listen's text-to-speech) requires an **`OPENROUTER_API_KEY`** (free to create at [openrouter.ai](https://openrouter.ai/keys)) - without one, every voice note just falls back to plain task creation, and 🔊 Listen falls back to plain text. OpenRouter's `:free` models cap free accounts at 50 requests/day; a one-time $10 credit purchase (never actually spent on `:free` models) permanently raises that to 1,000/day - worth doing once real usage picks up.

---

### 🧰 Everyday extras

- **📅 Calendar link** (`/status`, Calendar sync): one live link (or a `.ics` file) with your **lectures** (cancelled ones marked and not blocking the time), the **exams you registered for** (all-day when StuMS has no time yet), your free time between classes and your lunch breaks, for this and the next week. The link is a secret: anyone who has it sees your timetable, **🔑 New link** replaces it.
- **🧾 Summarize** under a long announcement or forum post (200 characters or more): one to three sentences about it. Made only when you tap the button, only with your AI permission and only for courses you follow, like **📝 Add as Task**.
- **📦 Download my data** (Privacy screen): everything stored about you as one readable JSON file, once an hour. Login cookies and tokens are not in it, and nothing of any other student.
- **👍 I like it / 🔁 Another one** under a lunch pick: a liked dish teaches the picks its ingredients (never one you avoid), "Another one" gives a different dish.
- **📘 Weekly study plan, exam revision**: for every registered exam the plan week holds revision time that grows as the exam nears (60 minutes at three weeks, up to 240 in the last three days); past papers count towards it, and a course without past papers gets plain revision.
- **🤖 AI limits**: each student may make `AI_CALLS_PER_HOUR` (60) and `AI_CALLS_PER_DAY` (300) AI calls; the counts survive a restart and the admin dashboard lists the heaviest users.
- **🧮 AI usage**: every answer from GWDG or OpenRouter reports its tokens, and the bot counts them per feature (audio summary, spoken answers, outfit pick, ...) and per provider, by day, for 35 days. Voice messages are counted by characters and transcriptions by number, since they are not billed in tokens. The admin dashboard (`/admin`) shows the last 7 days with each feature's share, and the daily health digest shows yesterday's total and top three features. Only counts are kept, never who asked or what was sent.
- **🔇 Voice limit**: a student gets at most 2 voice messages a day that they ask for (🎧 file audio summary, 🔊 Listen on the daily or weekly plan, spoken answers to voice questions). After that the plan and answers come as text with a short note, and the audio summary button says to try again tomorrow; nothing is sent to an AI service for them once the limit is reached. The morning summary's automatic voice does not count, and administrators have no limit.
- **👥 Users on the admin dashboard**: accounts are shown by their Telegram name and username (kept up to date on every interaction), or by their ID when Telegram never sent a name. **🗑️ Delete User** in a student's profile (with a confirmation step) removes the account and everything the bot keeps about them, tasks included, and replaces the database backups with one snapshot taken after the deletion; the student is told, and can join again only with a new invite code. Administrators and accounts set in the environment, and the administrator's own account, can't be deleted.

## 🛠️ Installation & Deployment

**Recommended Setup (Unix/Mac):**

```bash
git clone https://github.com/ofurkancoban/UniOldenburgStudyAssistantBot.git
cd UniOldenburgStudyAssistantBot
chmod +x setup.sh
./setup.sh
```

**What the script does for you:**
1.  **Environment Isolation**: Creates and activates a Python `.venv`.
2.  **Dependency Resolution**: Installs Python requirements and the WhatsApp service's locked Node.js dependencies. Node.js 20.9+ and npm are required.
3.  **Configuration**: Creates `.env` from `.env.example` if it is missing, then starts the bot.

### Staging and the nightly check

- **`scripts/staging.sh`** runs a second copy of the bot on the same server to try a change before production: `setup` once (separate checkout, virtualenv, database, ports, no public tunnel), then `deploy` (pushes HEAD to the `staging` branch, updates and restarts the copy and waits for a healthy start) and `status`. It needs its own Telegram bot (`@BotFather`, `/newbot`) and refuses to start with the production bot's token. When it looks right, release with `scripts/deploy.sh`.
- **Nightly canary** (`unibot/canary.py`, after 04:00): checks that the public StuMS, NetIQ and Stud.IP pages and the Mensa widget still look like the pages the parsers were written for, and, with a signed-in administrator's account, that StuMS sign-in and the study planner, results, enrolments and study service pages still parse. A change is alerted to the administrators the same night (health check "Nightly page check", also in `/healthcheck`), instead of when a student misses an alert.

### Deploy updates to the VPS

The production VPS is updated from the `main` branch with `scripts/deploy.sh`. Configure the ignored local file `.deploy.env` once; it must contain the SSH target and can override the defaults:

```bash
DEPLOY_HOST=root@your-vps-host
DEPLOY_DIR=/root/UniAssistant
PM2_APP=UniAssistant
NODE_BIN=/root/.nvm/versions/node/v22.16.0/bin
```

After committing the changes you want to release, run:

```bash
scripts/deploy.sh
```

The script requires a clean working tree, runs Ruff and mypy plus the project's unit tests, pushes the current commit to `main`, updates the VPS, and waits for Telegram polling and completed healthy controller and deadline-reminder cycles from the new process. Health and rollback checks each allow 900 seconds by default (`HEALTH_TIMEOUT` and `ROLLBACK_TIMEOUT`). Only log bytes written after the restart count. If verification fails, the previous commit is restored. Use `scripts/deploy.sh --worker` when the same release also changes `cloudflare_worker/worker.js`: the script records the active Worker versions and traffic percentages first, then restores that deployment if the release fails. This requires Wrangler's `deployments status --json` and `versions deploy` commands ([Wrangler reference](https://developers.cloudflare.com/workers/wrangler/commands/workers/)). The server must have no tracked local changes. Rollback to older bot code requires a completed controller cycle from that process, since older versions have no separate deadline loop.

Time-sensitive task and calendar reminders run in their own loop. AI study plans and course indexing run separately, with bounded job durations, so slow material processing does not hold up reminder polling.

---

### Backups and disaster recovery

The server writes a database backup every night at 03:00 (`backups/`, the last 7 are kept). Every student's private records in it are encrypted with keys derived from the server's **`.vault_key`**, so **a backup without that key cannot be read**, and both live on the same disk. `scripts/pull_backup.sh` copies them to another machine:

- It downloads `.vault_key` (checked against the server's checksum) and every database backup the machine does not have yet (each one checked as a valid archive), into `~/Library/Application Support/UniAssistantBackup` (mode 0700, not synced by iCloud). Copies older than 14 days are deleted, so a student whose data was deleted is not kept in backups for long. A failure shows a macOS notification.
- A launchd job (`~/Library/LaunchAgents/com.uniassistant.backup.plist`) runs it every day at 04:15 (after waking, if the machine slept). Run it by hand any time with `scripts/pull_backup.sh`. Its settings are in `UniAssistantBackup/config.env` (`DEPLOY_HOST`, `DEPLOY_DIR`).
- **To restore on a new server:** put `vault_key` into the checkout as `.vault_key` (mode 0600), `gunzip` a backup to `bot_data.sqlite3`, set `TELEGRAM_TOKEN` and the rest of `.env`, start the bot. A restored copy was tested: all of its private records decrypted with the pulled key.
- **Google Drive copy, made by the server itself** (so it does not depend on the Mac being on): `scripts/offsite_backup.sh` runs on the server every night at 03:30. It encrypts the newest database backup and `.vault_key` with `age` for the **public** key in `.offsite_age_recipient` and uploads them with `rclone` (remote `gdrive`, scope `drive.file`: it only sees the files it created) to the Drive folder `UniAssistantBackup`, keeping 7 days. The **private** key is not on the server: it is `offsite_age_private_key.txt` in the Mac folder above, and must also be kept in a password manager. Without it the Drive copy cannot be opened by anyone, including Google. The result is in `backups/offsite_status.json`; `/healthcheck` and the daily digest show it, and the administrators are alerted when a night's upload fails or is more than 36 hours old. To restore: download the `.age` files from Drive and decrypt them with `age -d -i offsite_age_private_key.txt file.age > file`.
- That folder holds the key **and** the data it opens: keep FileVault on, do not sync or share the folder, and treat the Mac like the server.

## ⚙️ Configuration (`.env`)

```ini
# --- Telegram ---
# No Stud.IP password is kept here: each student signs in through the /login Mini App
TELEGRAM_TOKEN=your_bot_token

# --- Authentication ---
ALLOWED_USER_IDS=123456,789012  # Administrators from the environment (comma separated); students join with an invite code
USE_STUDIP_OAUTH=false          # true: JSON:API calls also carry an OAuth2 bearer token
# SESSION_ENCRYPTION_KEY=...    # Optional: else a random key is created in .vault_key
# OPERATOR_CONTACT=@you         # Optional: shown in the login warning and /privacy; default is the first admin's @username

# --- /login Mini App (see DEPLOY_LOGIN.md) ---
# CLOUDFLARE_TUNNEL=quick       # or LOGIN_PUBLIC_URL=https://bot.example.com

# --- WhatsApp Integration ---
# WA_GROUP_ID is set from within the bot (see below), not typed here.
PORT=3838  # Port for the WhatsApp Microservice (127.0.0.1 only, token-protected)

# --- Voice Command Intent Routing (optional) ---
OPENROUTER_API_KEY=your_openrouter_key_here   # https://openrouter.ai/keys - omit to disable, tasks-only voice input still works
OPENROUTER_MODEL=cohere/north-mini-code:free  # any OpenRouter model id; defaults to this free one
OUTFIT_OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free  # model for the daily outfit pick
GWDG_API_KEY=your_gwdg_api_key_here  # optional, GWDG/KISSKI academic AI (free): tried first for text, outfit picks and photo tagging, OpenRouter/Cloudflare as fallback
# GWDG_TEXT_MODEL=gemma-4-31b-it            # text tasks (voice intents, summaries, extraction, narration)
# GWDG_OUTFIT_MODEL=deepseek-v4-flash-0731  # daily outfit pick
# GWDG_VISION_MODEL=gemma-4-31b-it          # clothing-photo tagging and garment descriptions for the GWDG try-on fallback
# GWDG_WHISPER_MODEL=whisper-large-v3       # voice note transcription (Google Web Speech as fallback)

# --- 👔 AI Wardrobe ---
# fal.ai (paid, ~$0.075/image) - primary try-on provider when set; a live
# comparison against the free Spaces below showed it preserves the actual
# garment (cut, logo sharpness) noticeably better. fal.ai/dashboard/keys
FAL_KEY=your_fal_ai_key_here
# FAL_GEMINI_TRYON_MODEL=fal-ai/nano-banana-2/edit   # primary try-on (Google Gemini image model); set empty to skip
# FAL_TRYON_MODEL=fal-ai/fashn/tryon/v1.6            # fallback try-on
CLOUDFLARE_ACCOUNT_ID=your_cloudflare_account_id_here        # dashboard.cloudflare.com, 10,000 free Neurons/day
CLOUDFLARE_API_TOKEN=your_cloudflare_workers_ai_token_here    # My Profile -> API Tokens -> Custom Token -> Workers AI permission
# CLOUDFLARE_VISION_MODEL=@cf/mistralai/mistral-small-3.1-24b-instruct  # auto-tags uploaded clothing photos when GWDG is unset or fails
# CLOUDFLARE_IMAGE_MODEL=@cf/black-forest-labs/flux-2-dev     # last-resort fallback try-on image
# HF_SPACE_VTON=levihsu/OOTDiffusion              # free fallback try-on model if FAL_KEY is unset/fails (supports upper+lower body)
# HF_SPACE_ACCESSORIES=black-forest-labs/FLUX.1-Kontext-Dev  # adds shoes/headwear via general image editing
HF_TOKEN=your_free_huggingface_read_token_here    # huggingface.co/settings/tokens - effectively required for the free fallback, anonymous ZeroGPU quota is too low
```

> [!NOTE]
> No iCal link is needed: the schedule, cancellations and topics come from Stud.IP's JSON:API, and rooms are read from each course's details page (cached for a day).

---

## 🤖 Available Commands

| Command | Description |
| :--- | :--- |
| `/start` | Start the bot and login. |
| `/menu` | The main hub. Access Courses, Files, and Calendar. |
| `/check` | Manual sync of all watchers (Files, News, Posts). |
| `/status` | View system health, uptime, last sync timestamps, and access **Course Enrollment (Fast Enroll / Enroll Course / Sign Out), Default Semester, Exam Registration, Transcript, and WhatsApp settings**. |
| `/invite` | (Admin) Create, list or revoke invite codes. When a student joins with a code, every administrator gets a message with the student's name, Telegram username and the code's label, with **🚫 Block Account** (blocks at once; a second admin tapping it never unblocks) and **👤 View Profile** buttons. |
| `/healthcheck` | On-demand, full check of every subsystem the bot depends on: Stud.IP login, WhatsApp connection, Open-Meteo (weather), a real live OpenRouter (AI) call, GWDG with what's left of its daily/monthly quota, and free disk space on the server (fails below 5 GB), plus the currently-running git commit, so "is everything actually working" is one command instead of SSHing into the server. The same checks also run automatically every 30 minutes in the background (minus the live OpenRouter call, to not spend API quota that often) and **proactively message you** the moment something breaks (🔴) or recovers (🟢), no need to go looking for it. Every day from 09:00 the admins also get a **daily health digest**: errors and warnings of the last 24 hours grouped by message, university requests per host (throttled, 5xx, network errors) since the previous digest, Cloudflare Worker failovers and the Stud.IP/StuMS state of every signed-in account. |

Every morning at 09:00 the administrators get a **short daily report**: "✅ Everything works." on a quiet day, otherwise only what needs them, one plain sentence each (a student who has to sign in to Stud.IP or StuMS again, calendar reminders that failed and why, a backup that did not run, an unexpected restart, other errors). The full digest (log lines, university requests, backups, sessions, AI and image use) is behind its **📋 Details** button.

### ⌨️ Persistent Keyboard

| Button | Action |
| :--- | :--- |
| ⬇️ Files | Pick a semester, then browse its courses and download files. |
| 🔁 Check | Manual sync of all watchers. |
| ℹ️ Status | Bot health + Course Enrollment / Default Semester / Exam Registration / Transcript / WhatsApp submenus. |
| 🍽️ Menu | Today's Mensa menu. |
| ✅ Tasks | Add or manage personal to-dos and reminders. |
| 📅 Calendar | Today's schedule, with **📆 Week Plan**, **📚 My Exam Dates**, and **🔔 Upcoming** shortcuts. |

---

## 📱 WhatsApp Integration Setup

The microservice (`whatsapp_service/`) talks to WhatsApp via **[Baileys](https://github.com/WhiskeySockets/Baileys)** - a direct implementation of WhatsApp's multi-device protocol over a WebSocket, not a browser. No Chromium/Puppeteer involved, ~50MB lighter at idle, and no "headless browser internals changed and broke everything" class of bug.

1. **Auto-Start**: When you launch the bot (`python studip_bot.py`), it automatically starts the WhatsApp microservice in the background. The service only listens on `127.0.0.1` and rejects every request without the shared `X-WA-Service-Token` header; the bot generates that token per run and passes it to the process it starts (set `WA_SERVICE_TOKEN` in `.env` only if you run `server.js` separately).
2. **First Time Login (QR)**: The bot will generate a WhatsApp QR code and send it to you via Telegram as an image. Scan it with your phone's WhatsApp (Linked Devices) - same scan-a-code flow as linking WhatsApp Web, just without an actual browser behind it.
3. **Pick the Target Group**: Use the `/status` menu → **"📱 WhatsApp"** → **"🔍 Detect WA Groups"**. Send or receive any message in the target group first (so the service logs its exact ID), then tap it in the list to set it active - the group is always set by the exact ID captured this way, not a typed name, since name-based lookup is fragile (collisions, drift) and could silently fail to find the right group.
4. **Session Persistence**: Your session is saved to `whatsapp_service/baileys_auth/` (a folder of credential files - gitignored, never commit it). If you need a new QR code (e.g., you logged out), simply tap **"📲 Request WA QR"** in the `/status` menu.
5. **Test Message**: **"🧪 Send WA Test Message"** in the `/status` → **"📱 WhatsApp"** menu (and on every "🟢 WhatsApp reconnected" alert) sends a short test message to your own WhatsApp chat, never to the group, to confirm sending works end to end.
6. **Crash-Safe Session Files**: Every session file is written to a temp file, fsynced and then renamed into place (`whatsapp_service/auth_state.js`), so a full disk or a crash mid-write can never leave a half-written or empty file behind. `creds.json` is also mirrored to `creds.json.bak` after each save and restored from it automatically if it is ever unreadable. If neither can be read, the old files are moved to `baileys_auth.broken-<timestamp>/` instead of being overwritten, and you get a Telegram alert either way.

> [!TIP]
> Every **"📲 Forward to WA"** button requires a **Yes/No confirmation** tap before anything is sent, to prevent an accidental forward into a shared group. Grade notifications go a step further: the message with your actual grade never carries a forward button at all - only a separate, grade-free announcement does. Auto-generated "Enrolment in course" messages also skip the forward button, since they're never meant for a shared group.

---

## 🏗️ Technical Architecture

```mermaid
%%{init: {'theme': 'dark'}}%%
graph TD
    A["Telegram"] <--> B["unibot package"]
    B --> C["studip_session (aiohttp)"]
    B --> K["exam_reminder.py (reminders)"]
    K --> P["stums_client.py (fetch) + stums_parsers.py (parse)"]
    P -->|Shared SSO session| C
    C -->|CLOUDFLARE_WORKER_URL| W["Cloudflare Worker (Rotating Edge IPs)"]
    W --> D["Stud.IP (JSON:API / HTML pages)"]
    W --> L["StuMS / HISinOne Portal"]
    C -.->|Direct fallback| D
    C -.->|Direct fallback| L
    B --> H[("bot_data.sqlite3")]
    B -.->|Forward & Status| I["Node.js WhatsApp Microservice (Baileys)"]
    I --> J["WhatsApp multi-device protocol (WebSocket)"]
    B -.->|Voice note| M["GWDG Whisper / Google Web Speech"]
    B -.->|Intents, summaries, plans| N["GWDG / OpenRouter LLMs"]
```

`studip_bot.py` is only the entry point (PM2 and the self-restart start it). The bot itself is the `unibot` package, one module per area, layered so that a module only imports modules listed before it in `unibot/__init__.py` (`MODULE_ORDER`):

| Layer | Modules |
| :--- | :--- |
| Foundation | `config` (all `.env` settings, checked at startup by `validate_settings()`), `db`, `state`, `storage`, `formatting`, `telegram_ui` |
| Stud.IP and services | `auth`, `studip_api`, `ai`, `documents`, `weather`, `mensa`, `food_alarm`, `wardrobe`, `commute`, `schedule`, `whatsapp` |
| Features | `monitoring` (on top of `monitoring_fetch`, `monitoring_diff`, `monitoring_alerts`), `exams`, `study_plan`, `tasks`, `enrollment`, `morning`, `voice`, `system`, `menus` |
| Runtime | `watcher` (background loop), `app` (startup and handler registration) |

Shared runtime state (the Stud.IP session, the login server, watcher flags) lives in `unibot/state.py` and is always read as `state.<name>`, so every module sees the current value.

**Persistent data** (caches, settings, tasks, wardrobe) is stored in one SQLite database, `bot_data.sqlite3` (`unibot/db.py`), one row per document, each save a single transaction. Existing JSON files from older versions are imported automatically the first time they are read and then renamed to `.imported`. Every night (from 03:00) the bot writes a consistent, gzipped copy to `backups/bot_data_<date>.sqlite3.gz` and keeps the last 7; the daily admin digest shows the newest one. Logins inside stay encrypted, so a restore also needs `.vault_key` (and `.env`): stop the bot, `gunzip -c backups/bot_data_<date>.sqlite3.gz > bot_data.sqlite3`, start it again. Keep a copy of `.vault_key` and `.env` somewhere other than the server.

> **exam_reminder.py** shares the same authenticated session as the bot (Stud.IP's SSO trust extends to the StuMS/HISinOne exam portal) to track registrations, exam dates, and grades, so no separate login is required.
>
> Voice notes go through GWDG's Whisper (`whisper-large-v3`, with your course names as a vocabulary hint), falling back to Google's Web Speech API, then a free LLM classifies the intent. Both steps are optional and fall back to plain-text behavior if unavailable.
>
> **WhatsApp Microservice** (`whatsapp_service/`) runs on [Baileys](https://github.com/WhiskeySockets/Baileys), not a browser: it speaks WhatsApp's multi-device protocol directly over a WebSocket. Session credentials persist to `whatsapp_service/baileys_auth/`.

---

## 🧪 Development

```bash
pip install -r requirements-dev.txt
ruff check .                              # lint (rules in pyproject.toml)
mypy                                      # type check the annotated core modules
python -m unittest discover -s tests -v   # tests
```

The tests never touch the network, Telegram or the real database (`BOT_DB_FILE` points them to a temporary one). Parsers are tested against saved sample pages in `tests/fixtures/`. GitHub Actions (`.github/workflows/ci.yml`) runs the same checks on every push and pull request, plus `npm ci`, a syntax check and `npm audit` for the WhatsApp service.

---

## 🔒 Privacy
What the bot keeps, who else handles it and for how long is in [PRIVACY.md](PRIVACY.md); students read the same notice with /privacy, even before they join. Every login button comes with a warning that the university's sign-in page is opened through the bot's server.

## ⚠️ Disclaimer
This tool is **unofficial** and not affiliated with the University of Oldenburg. Please use responsibly and adhere to the university's IT usage policies.

## 📄 License
[MIT](LICENSE)

---
**Efficiency meets Automation.** 🎓✨
