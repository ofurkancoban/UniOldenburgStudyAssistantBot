"""Bot startup: handler registration, main loop and the WhatsApp microservice process.

Part of the unibot package (split out of the former single-file studip_bot.py).
"""

import asyncio
import contextlib
import inspect
import logging
import os
import signal
import subprocess
from typing import Any, Awaitable

import psutil
import atexit
import socket
from telegram import BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    BaseUpdateProcessor,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError


from unibot import db, state


class UserUpdateProcessor(BaseUpdateProcessor):
    """Serialize one student's wizard while other students keep working."""

    def __init__(self):
        super().__init__(4096)
        self._capacity = asyncio.Semaphore(16)
        self._owners: dict[int, tuple[asyncio.Lock, int]] = {}

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        owner = getattr(getattr(update, "effective_user", None), "id", None)
        key = owner if isinstance(owner, int) else id(update)
        lock, pending = self._owners.get(key, (asyncio.Lock(), 0))
        self._owners[key] = (lock, pending + 1)
        started = False
        try:
            async with lock, self._capacity:
                started = True
                await coroutine
        finally:
            if not started and inspect.iscoroutine(coroutine):
                coroutine.close()
            remaining = self._owners[key][1] - 1
            if remaining:
                self._owners[key] = (lock, remaining)
            else:
                self._owners.pop(key, None)


from unibot.config import (
    ALLOWED_USER_IDS,
    PROJECT_ROOT,
    TELEGRAM_TOKEN,
    WA_SERVICE_PORT,
    validate_settings,
)
from unibot.storage import close_shared_http, link_cache
from unibot.telegram_ui import TelegramSafetyLimiter, _show_typing
from unibot.auth import (
    ACTIVE,
    _authorization_gate,
    _get_login_server,
    _start_login_infra,
    acquire_instance_lock,
    close_all_sessions,
    pick_watcher_session,
    login_command,
    login_studip,
    is_user_allowed,
    lifecycle_state,
    logout_command,
    release_instance_lock,
)
from unibot.studip_api import get_studip_user_profile, list_courses
from unibot.documents import handle_file_audio_summary
from unibot.weather import handle_set_weather_location
from unibot.food_alarm import handle_food_alarm
from unibot.course_registry import handle_course_alerts
from unibot.privacy import handle_privacy, stop_command
from unibot.settings_menu import handle_settings, settings_command
from unibot import onboarding
from unibot.study_week import handle_calendar_sync, handle_study_buddy, register_calendar_feed
from unibot.mensa import (
    handle_foodpref_category,
    handle_foodpref_add,
    handle_foodpref_clear_ask,
    handle_foodpref_clear_cancel,
    handle_foodpref_clear_confirm,
    handle_foodpref_remove,
    handle_foodpref_toggle,
    handle_foodpref_unlike,
    handle_meal_feedback,
    handle_menu_photos_button,
    handle_mensa_location_button,
    handle_menu_preferences_button,
    handle_menu_recommend_button,
    menu_command,
)
from unibot.wardrobe import (
    handle_outfit_feedback,
    handle_outfit_menu,
    handle_toggle_wardrobe_feature,
    handle_wardrobe_add_item,
    handle_wardrobe_clear_ask,
    handle_wardrobe_clear_cancel,
    handle_wardrobe_clear_confirm,
    handle_wardrobe_edit,
    handle_wardrobe_menu,
    handle_wardrobe_remove,
    handle_wardrobe_set_reference,
    handle_wardrobe_suggest_now,
    wardrobe_import_command,
)
from unibot.schedule import (
    activity_command,
    handle_activity_stream,
    handle_calendar_timetable,
    handle_calendar_today,
    handle_calendar_week,
    handle_calendar_weekly,
    handle_upcoming_dashboard,
    stop_fastenroll_jobs,
    timetable_command,
)
from unibot.whatsapp import (
    forward_to_whatsapp,
    handle_forward_wa_ask,
    handle_forward_wa_cancel,
    set_wa_group_handler,
)
from unibot.monitoring import (
    check_command,
    handle_studip_message_reply_cancel,
    handle_studip_message_reply_start,
    handle_voice_message,
    show_last_announcements,
    show_last_files,
    show_last_forum_posts,
    show_last_messages,
    watch,
)
from unibot.exams import (
    documents_command,
    exams_command,
    handle_all_exam_dates,
    handle_exam_buttons,
    handle_exam_dates_list,
    handle_examopen_cancel,
    handle_examopen_mute_ask,
    handle_examopen_mute_confirm,
    handle_examopen_wa_ask,
    handle_examopen_wa_confirm,
    handle_stums_doc_download,
    handle_stums_documents_menu,
    handle_transcript_summary,
    handle_tuition_remind_later,
    handle_tuition_status,
    tuition_command,
)
from unibot.tasks import (
    handle_announcement_to_task,
    handle_summary_button,
    handle_task_buttons,
    handle_task_course_pick,
    handle_task_reminder_action,
    handle_task_suggestion_add,
)
from unibot.enrollment import (
    fastenroll_cancel_callback,
    fastenroll_cancel_command,
    fastenroll_command,
    fastenroll_list_command,
    handle_browse_courses,
    handle_browse_my_courses_for_deenroll,
    handle_course_deenroll_ask,
    handle_course_deenroll_cancel,
    handle_course_deenroll_confirm,
    handle_course_enroll_ask,
    handle_course_enroll_cancel,
    handle_course_enroll_confirm,
    handle_course_semester_pick,
    handle_deenroll_semester_pick,
    handle_default_semester_clear,
    handle_default_semester_pick,
    handle_enrollment_menu,
    handle_set_default_semester,
    handle_toggle_prev_sem_scan,
    handle_toggle_watch_prev_sem,
    restore_pending_fastenroll_jobs,
)
from unibot.morning import handle_calendar_today_voice, handle_calendar_weekly_voice
from unibot.voice import handle_photo_message, handle_voice_clarify, handle_voice_confirm, handle_voice_reject
from unibot.system import (
    admin_command,
    broadcast_command,
    handle_admin_callbacks,
    healthcheck_command,
    invite_command,
    restart_command,
    status_command,
)
from unibot.menus import (
    _send_courses_menu,
    cancel_pending_step,
    handle_change_semester,
    handle_course_noop,
    handle_course_view,
    handle_files_semester_pick,
    handle_reply_buttons,
    handle_selection,
    handle_set_user_name,
    handle_status_buttons,
    handle_status_group,
    menu_button_handler,
    removed_feature_notice,
    start,
)
from unibot.watcher import start_unified_watcher, stop_unified_watcher


start_in_progress: set[int] = set()  # chat_id currently running /start


# ── BEGIN FLOW (login + course list) ──────────────────────────────────────────
async def _run_begin_flow(message, user, context: ContextTypes.DEFAULT_TYPE):
    chat_id = message.chat.id
    if chat_id in start_in_progress:
        return
    start_in_progress.add(chat_id)

    temp_message = None

    try:
        # TEMPORARY MESSAGE
        temp_message = await message.reply_text("🚀 Starting Stud.IP Bot...")
        await _show_typing(message)

        # Loading animasyonu
        steps = [
            "🚀 Starting Stud.IP Bot.",
            "🚀 Starting Stud.IP Bot..",
            "🚀 Starting Stud.IP Bot...",
            "🔐 Logging in...",
            "📚 Fetching courses..."
        ]

        for step in steps:
            await temp_message.edit_text(step)
            await asyncio.sleep(0.5)

        # Actual operations
        await login_studip()
        if not is_user_allowed(user.id) or not db.private_context_is_current(user.id):
            try:
                await temp_message.delete()
            except TelegramError as ignored_error:
                logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)
            return
        courses = await list_courses()
        if not is_user_allowed(user.id) or not db.private_context_is_current(user.id):
            try:
                await temp_message.delete()
            except TelegramError as ignored_error:
                logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)
            return

        # DELETE TEMPORARY MESSAGE!
        await temp_message.delete()

        # Show course menu
        await _send_courses_menu(message, courses)

    except Exception as e:
        logging.warning("Courses menu failed", exc_info=True)
        if temp_message:
            try:
                await temp_message.delete()
            except TelegramError as ignored_error:
                logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)
        await message.reply_text(f"❌ Error: {str(e)}")

    finally:
        if chat_id in start_in_progress:
            start_in_progress.discard(chat_id)


def register_handlers(app) -> None:
    """Attach every command, callback and message handler to `app`.

    Kept separate from main() so the full handler table can be built and
    checked in tests without logging in or contacting Telegram."""
    # Runs before every other handler (group -1): one allowlist check for
    # all commands, buttons, messages and Mini App data, instead of
    # relying on each handler to remember its own.
    app.add_handler(TypeHandler(Update, _authorization_gate), group=-1)

    # Command & Callback handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel_pending_step))
    app.add_handler(CallbackQueryHandler(onboarding.handle_setup, pattern=r"^setup(_sem)?\|.+$"))
    app.add_handler(CallbackQueryHandler(onboarding.handle_setup_done, pattern="^setup_done$"))
    onboarding.register(app)
    app.add_handler(CommandHandler("check", check_command))
    app.add_handler(CommandHandler("exams", exams_command))
    app.add_handler(CommandHandler("exam", exams_command))
    # /progress and /trackcourses were removed: tell whoever still uses them
    app.add_handler(CommandHandler(["progress", "trackcourses"], removed_feature_notice))
    app.add_handler(CommandHandler("fastenroll", fastenroll_command))
    app.add_handler(CommandHandler("fastenroll_list", fastenroll_list_command))
    app.add_handler(CommandHandler("fastenroll_cancel", fastenroll_cancel_command))
    app.add_handler(CallbackQueryHandler(fastenroll_cancel_callback, pattern="^fastenroll_cancel\\|.*$"))
    app.add_handler(CommandHandler("watch", watch))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("settings", settings_command))
    app.add_handler(CommandHandler("stop", stop_command))
    app.add_handler(CommandHandler("healthcheck", healthcheck_command))
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("timetable", timetable_command))
    app.add_handler(CommandHandler("activity", activity_command))
    app.add_handler(CommandHandler("documents", documents_command))
    app.add_handler(CommandHandler("tuition", tuition_command))
    app.add_handler(CommandHandler("login", login_command))
    app.add_handler(CommandHandler("logout", logout_command))
    app.add_handler(CommandHandler("restart", restart_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("wardrobe_import", wardrobe_import_command))
    app.add_handler(CommandHandler("invite", invite_command))
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    
    app.add_handler(CallbackQueryHandler(handle_admin_callbacks, pattern="^admin_.*$"))
    app.add_handler(CallbackQueryHandler(show_last_messages, pattern="^show_last_messages$"))
    app.add_handler(CallbackQueryHandler(handle_studip_message_reply_start, pattern=r"^msg_reply\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_studip_message_reply_cancel, pattern=r"^msg_reply_cancel$"))
    app.add_handler(CallbackQueryHandler(handle_file_audio_summary, pattern=r"^file_audio_sum\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_stums_documents_menu, pattern=r"^stums_docs_menu$"))
    app.add_handler(CallbackQueryHandler(handle_stums_doc_download, pattern=r"^stums_doc\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_tuition_status, pattern=r"^tuition_status$"))
    app.add_handler(CallbackQueryHandler(handle_tuition_remind_later, pattern=r"^tuition_remind_later(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_forward_wa_ask, pattern="^forward_wa$"))
    app.add_handler(CallbackQueryHandler(forward_to_whatsapp, pattern="^forward_wa_confirm$"))
    app.add_handler(CallbackQueryHandler(handle_forward_wa_cancel, pattern="^forward_wa_cancel$"))
    app.add_handler(CallbackQueryHandler(show_last_announcements, pattern="^show_last_announcements$"))
    app.add_handler(CallbackQueryHandler(show_last_files, pattern="^show_last_files$"))
    app.add_handler(CallbackQueryHandler(show_last_forum_posts, pattern="^show_last_forum_posts$"))
    app.add_handler(CallbackQueryHandler(handle_status_buttons, pattern="^(studip_login|studip_logout|start_watchers|stop_watchers|request_wa_qr|force_wa_qr|detect_wa_groups|wa_test_message|fastenroll_menu|fastenroll_new|fastenroll_list_inline|wa_menu|mensa_food)$"))
    app.add_handler(CallbackQueryHandler(handle_exam_buttons, pattern="^(exam_menu|exam_noop|exam_cancel|exam_ask\\|.*|exam_do\\|.*)$"))
    app.add_handler(CallbackQueryHandler(handle_examopen_wa_ask, pattern="^examopen_wa_ask\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_examopen_wa_confirm, pattern="^examopen_wa_confirm\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_examopen_mute_ask, pattern="^examopen_mute_ask\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_examopen_mute_confirm, pattern="^examopen_mute_confirm\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_examopen_cancel, pattern="^examopen_cancel$"))
    app.add_handler(CallbackQueryHandler(set_wa_group_handler, pattern=r"^set_wa_group\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_today, pattern="^calendar_today$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_today_voice, pattern="^calendar_today_voice$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_weekly, pattern="^calendar_weekly$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_timetable, pattern="^calendar_timetable$"))
    app.add_handler(CallbackQueryHandler(handle_activity_stream, pattern=r"^activity_stream(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_exam_dates_list, pattern="^exam_dates_list$"))
    app.add_handler(CallbackQueryHandler(handle_all_exam_dates, pattern="^exam_dates_all$"))
    app.add_handler(CallbackQueryHandler(handle_transcript_summary, pattern="^transcript_summary$"))
    app.add_handler(CallbackQueryHandler(handle_upcoming_dashboard, pattern="^upcoming_dashboard$"))
    app.add_handler(CallbackQueryHandler(handle_task_buttons, pattern="^(task_add|task_list|task_by_course|task_done\\|.*|task_delete\\|.*)$"))
    app.add_handler(CallbackQueryHandler(handle_voice_confirm, pattern="^voice_confirm$"))
    app.add_handler(CallbackQueryHandler(handle_voice_reject, pattern="^voice_reject$"))
    app.add_handler(CallbackQueryHandler(handle_voice_clarify, pattern="^voice_clarify\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_task_course_pick, pattern="^(task_course\\|.*|task_course_skip)$"))
    app.add_handler(CallbackQueryHandler(handle_task_suggestion_add, pattern=r"^tasksug_add\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_announcement_to_task, pattern=r"^ann_to_task\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_summary_button, pattern=r"^summary\|[af]\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_task_reminder_action, pattern=r"^(task_reminder_done|task_reminder_snooze)\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_view, pattern="^course_view\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_browse_courses, pattern="^browse_courses$"))
    app.add_handler(CallbackQueryHandler(handle_course_noop, pattern="^course_noop$"))
    app.add_handler(CallbackQueryHandler(handle_course_semester_pick, pattern="^course_sem\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_toggle_prev_sem_scan, pattern=r"^toggle_prev_sem_scan\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_enroll_ask, pattern="^course_enroll_ask\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_enroll_confirm, pattern="^course_enroll_confirm\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_enroll_cancel, pattern="^course_enroll_cancel$"))
    app.add_handler(CallbackQueryHandler(handle_browse_my_courses_for_deenroll, pattern="^browse_my_courses_deenroll$"))
    app.add_handler(CallbackQueryHandler(handle_deenroll_semester_pick, pattern="^deenroll_sem\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_files_semester_pick, pattern="^files_sem\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_enrollment_menu, pattern="^enrollment_menu$"))
    app.add_handler(CallbackQueryHandler(handle_set_default_semester, pattern="^set_default_semester$"))
    app.add_handler(CallbackQueryHandler(handle_set_user_name, pattern="^set_user_name$"))
    app.add_handler(CallbackQueryHandler(handle_set_weather_location, pattern="^set_weather_location$"))
    app.add_handler(CallbackQueryHandler(handle_default_semester_pick, pattern="^default_sem\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_default_semester_clear, pattern="^default_sem_clear$"))
    app.add_handler(CallbackQueryHandler(handle_toggle_watch_prev_sem, pattern="^toggle_watch_prev_sem$"))
    app.add_handler(CallbackQueryHandler(handle_change_semester, pattern="^change_sem\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_deenroll_ask, pattern="^course_deenroll_ask\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_deenroll_confirm, pattern="^course_deenroll_confirm\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_course_deenroll_cancel, pattern="^course_deenroll_cancel$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_week, pattern=r"^calendar_week\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_weekly_voice, pattern="^calendar_weekly_voice\\|.*$"))
    app.add_handler(CallbackQueryHandler(menu_button_handler, pattern=r"^menu_nav\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_mensa_location_button, pattern=r"^mensa_loc\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_menu_preferences_button, pattern="^menu_prefs$"))
    app.add_handler(CallbackQueryHandler(handle_menu_recommend_button, pattern=r"^menu_recommend(\|\d+)?$"))
    app.add_handler(CallbackQueryHandler(handle_menu_photos_button, pattern=r"^menu_photos\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_food_alarm, pattern=r"^food_alarm(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_category, pattern=r"^foodpref_cat\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_toggle, pattern=r"^foodpref_toggle\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_remove, pattern="^foodpref_remove\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_add, pattern=r"^foodpref_add\|(like|avoid)$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_unlike, pattern=r"^foodpref_unlike\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_meal_feedback, pattern=r"^meal_fb\|(like|another)$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_clear_ask, pattern="^foodpref_clear_ask$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_clear_confirm, pattern="^foodpref_clear_confirm$"))
    app.add_handler(CallbackQueryHandler(handle_foodpref_clear_cancel, pattern="^foodpref_clear_cancel$"))
    app.add_handler(CallbackQueryHandler(handle_toggle_wardrobe_feature, pattern="^toggle_wardrobe_feature$"))
    app.add_handler(CallbackQueryHandler(handle_outfit_menu, pattern="^(outfit_menu|outfit_menu_toggle|outfit_menu_evening|outfit_menu_midday)$"))
    app.add_handler(CallbackQueryHandler(handle_status_group, pattern=r"^(status_group|status_group_toggle)\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_calendar_sync, pattern=r"^cal_sync(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_study_buddy, pattern=r"^buddy(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_course_alerts, pattern=r"^calert(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_privacy, pattern=r"^privacy(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(handle_settings, pattern=r"^settings(\|.*)?$"))
    app.add_handler(CallbackQueryHandler(removed_feature_notice, pattern=r"^sp_"))  # buttons in old messages
    app.add_handler(CallbackQueryHandler(handle_wardrobe_menu, pattern="^wardrobe_menu$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_add_item, pattern="^wardrobe_add_item$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_suggest_now, pattern="^wardrobe_suggest_now$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_set_reference, pattern="^wardrobe_set_reference$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_remove, pattern="^wardrobe_remove\\|.*$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_clear_ask, pattern="^wardrobe_clear_ask$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_clear_confirm, pattern="^wardrobe_clear_confirm$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_clear_cancel, pattern="^wardrobe_clear_cancel$"))
    app.add_handler(CallbackQueryHandler(handle_wardrobe_edit, pattern=r"^(wardrobe_edit_list|wardrobe_edit_done|wardrobe_laundry|wardrobe_wash_all|wardrobe_gaps|wardrobe_history|wardrobe_edit\|[^|]+|wardrobe_wash\|[^|]+|wardrobe_set\|[^|]+\|[^|]+\|[^|]+)$"))
    app.add_handler(CallbackQueryHandler(handle_outfit_feedback, pattern=r"^outfit_fb\|(like|another)$"))
    app.add_handler(CallbackQueryHandler(handle_selection))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_reply_buttons))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice_message))
    # An image sent "as a file" arrives as a document: the wardrobe takes it too.
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, handle_photo_message))

    app.add_error_handler(_handle_error)


HANDLER_ERROR_TEXT = "⚠️ Something went wrong. Please try again in a moment."


async def _handle_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every exception a handler doesn't catch ends here: harmless Telegram
    replies are dropped, the rest is logged and the student is told, instead
    of the tap or message silently doing nothing."""
    error = context.error
    if isinstance(error, BadRequest) and "not modified" in str(error).lower():
        return  # the same view was rendered again (a double tap)
    if isinstance(error, Forbidden):
        logging.info("Telegram refused a reply (the student blocked the bot): %s", error)
        return
    if isinstance(error, NetworkError):  # includes TimedOut; PTB retries on its own
        logging.warning("Telegram network error in a handler: %s", error)
        return
    logging.error("Unhandled error in a handler", exc_info=error)
    if not isinstance(update, Update):
        return
    try:
        if update.callback_query:
            await update.callback_query.answer(HANDLER_ERROR_TEXT, show_alert=False)
        elif update.effective_message and update.effective_chat and update.effective_chat.type == "private":
            await update.effective_message.reply_text(HANDLER_ERROR_TEXT)
    except TelegramError:
        pass  # e.g. the callback was already answered


# ── MAIN ──────────────────────────────────────────────────────────────────────



async def main():
    logging.info("Telegram bot running (100% browser-less Stud.IP automation)...")

    if not acquire_instance_lock():
        logging.error("❌ Another bot instance is already running. Exiting.")
        return

    # Never let a second bot process clean up the active process's WhatsApp
    # service before it discovers that the single-instance lock is occupied.
    start_whatsapp_microservice()
    atexit.register(stop_whatsapp_microservice)

    try:
        from unibot.diagnostics import record_start
        record_start()  # the daily digest tells deploys from crashes by this
    except Exception as exc:
        logging.warning("Could not log this start: %s", exc)

    try:
        from unibot import db as _db
        from unibot.exams import drop_retired_exam_file_data
        drop_retired_exam_file_data([u["telegram_id"] for u in _db.get_all_users()])
    except Exception as exc:
        logging.warning("Could not drop retired exam file data: %s", exc)

    app = None
    watcher_start_task = None
    whatsapp_supervisor_task = None
    try:
        # Bootstrap admin users and migrate existing credentials to DB vault
        try:
            from unibot.config import ADMIN_USER_IDS
            from unibot import db
            db.bootstrap_admins(ADMIN_USER_IDS)
            db.retire_imported_files()
            # Logins live per user in the DB vault. The single-user era files
            # cannot be attributed to one account reliably (they were also
            # written by sessions bound to nobody), so they are retired instead
            # of being copied into an admin's vault.
            for legacy in ("studip_cookies.json", "studip_oauth_tokens.json"):
                if os.path.exists(legacy):
                    os.replace(legacy, legacy + ".retired")
                    logging.info("Retired the shared %s; each user signs in with their own login", legacy)
        except Exception as exc:
            logging.debug("Credentials DB bootstrap skipped: %s", exc)
        try:
            from unibot.storage import purge_removed_feature_data
            purged = purge_removed_feature_data()
            if purged:
                logging.info("Deleted %s stored entries of removed features (course index, study progress)", purged)
        except Exception:
            logging.warning("Could not delete the data of removed features", exc_info=True)

        state.global_session = pick_watcher_session()
        watcher_uid = getattr(state.global_session, "user_id", None)
        watcher_session_active = (
            watcher_uid is None
            or (is_user_allowed(watcher_uid) and lifecycle_state(watcher_uid) == ACTIVE)
        )

        logging.info("🔐 Checking Stud.IP session...")
        if watcher_session_active:
            try:
                logged_in = await state.global_session.login()
            except Exception as exc:
                # The Telegram bot and /login Mini App must still start when the
                # university is temporarily unreachable at process startup.
                logging.warning("⚠️ Stud.IP session check failed at startup: %s", exc)
                logged_in = False
        else:
            logging.info("Skipping Stud.IP startup check for an inactive or blocked watcher account")
            logged_in = False
        if not logged_in:
            logging.warning("⚠️ Not logged in to Stud.IP yet. Starting bot so you can sign in via /login.")

        # validate_settings() requires the token; every API call is spaced and survives flood waits
        app = (ApplicationBuilder().token(TELEGRAM_TOKEN or "")
               .concurrent_updates(UserUpdateProcessor()).rate_limiter(TelegramSafetyLimiter()).build())
        register_handlers(app)

        # Explicitly initialize and start the application
        await app.initialize()
        await app.start()

        # Clear command list so Telegram's popup menu button does not show a command list
        try:
            await app.bot.delete_my_commands(scope=BotCommandScopeDefault())
            await app.bot.delete_my_commands(scope=BotCommandScopeAllPrivateChats())
            for uid in ALLOWED_USER_IDS or []:
                try:
                    await app.bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=uid))
                except TelegramError as ignored_error:
                    logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)
            logging.info("🧹 Telegram bot commands and menu list cleared successfully")
        except Exception as exc:
            logging.warning("Could not clear Telegram bot commands: %s", exc)

        # Login page (+ optional Cloudflare tunnel + menu button)
        try:
            register_calendar_feed(_get_login_server())  # GET /cal/<token>.ics
            await _start_login_infra(app)
        except Exception as exc:
            logging.error("⚠️ Login infrastructure failed to start: %s", exc)

        # Pre-fetch Stud.IP profile to sync user name
        if watcher_session_active:
            try:
                await get_studip_user_profile()
            except Exception as exc:
                logging.debug("Initial Stud.IP profile sync skipped: %s", exc)

        logging.info("🚀 Starting unified watcher...")
        # Run watcher in background task
        watcher_start_task = state.spawn(start_unified_watcher(app), name="start_unified_watcher")

        await restore_pending_fastenroll_jobs(app)

        logging.info("🤖 Starting Telegram bot polling...")
        await app.updater.start_polling(drop_pending_updates=False)
        logging.info("✅ Telegram polling started successfully")

        logging.info("💬 Bot is now online and listening for messages.")

        # Run until the process is stopped
        stop_event = asyncio.Event()
        whatsapp_supervisor_task = state.spawn(
            _supervise_whatsapp_microservice(stop_event), name="whatsapp_service_supervisor"
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError) as ignored_error:
                logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)

        try:
            await stop_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            logging.info("🛑 Stop signal received.")

    except Exception as e:
        logging.error("❌ Fatal error in main: %s", e, exc_info=True)
        raise
    finally:
        logging.info("🧹 Cleaning up...")
        if watcher_start_task is not None and not watcher_start_task.done():
            watcher_start_task.cancel()
            try:
                await watcher_start_task
            except asyncio.CancelledError:
                pass
        if whatsapp_supervisor_task is not None and not whatsapp_supervisor_task.done():
            whatsapp_supervisor_task.cancel()
            try:
                await whatsapp_supervisor_task
            except asyncio.CancelledError:
                pass
        try:
            await stop_unified_watcher()
        except Exception:
            logging.error("Error stopping watcher tasks", exc_info=True)
        morning_tasks = list(state._morning_delivery_tasks.values())
        for task in morning_tasks:
            if not task.done():
                task.cancel()
        if morning_tasks:
            await asyncio.gather(*morning_tasks, return_exceptions=True)
        try:
            await stop_fastenroll_jobs()
        except Exception:
            logging.error("Error stopping fast-enroll jobs", exc_info=True)
        if app:
            if app.updater and app.updater.running:
                try:
                    await app.updater.stop()
                except Exception:
                    logging.error("Error stopping Telegram updater", exc_info=True)
            if app.running:
                try:
                    await app.stop()
                except Exception:
                    logging.error("Error stopping Telegram application", exc_info=True)

        if app:
            try:
                await app.shutdown()
            except Exception as se:
                logging.error("Error shutting down Telegram application: %s", se)

        stop_whatsapp_microservice()
            
        if state.quick_tunnel:
            try:
                await state.quick_tunnel.stop()
            except Exception:
                logging.debug("Quick tunnel stop failed", exc_info=True)
        if state.login_server:
            try:
                await state.login_server.stop()
            except Exception:
                logging.debug("Login server stop failed", exc_info=True)

        try:
            # write out a debounced link_cache change that hasn't fired yet
            link_cache.flush()
        except Exception:
            logging.error("Error flushing link cache", exc_info=True)
        try:
            await close_shared_http()
        except Exception:
            logging.error("Error closing shared HTTP session", exc_info=True)
        try:
            await close_all_sessions()
        except Exception:
            logging.error("Error closing Stud.IP sessions", exc_info=True)
        finally:
            release_instance_lock()
        logging.info("✅ Bot shutdown complete")

def _is_our_whatsapp_service(proc, wa_dir: str) -> bool:
    """A `node server.js` started in our whatsapp_service folder, never
    some other process that took over a recycled PID or the port."""
    try:
        cmdline = proc.cmdline()
        cwd = proc.cwd()
    except (psutil.Error, OSError):  # gone, not ours to read, or its cwd was removed
        return False
    return (bool(cmdline) and os.path.basename(cmdline[0]).startswith("node")
            and any(os.path.basename(arg) == "server.js" for arg in cmdline[1:])
            and os.path.realpath(cwd) == os.path.realpath(wa_dir))


def _stop_process(proc) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except psutil.TimeoutExpired:
        proc.kill()
    except psutil.NoSuchProcess:
        pass


def _cleanup_stale_whatsapp_service(wa_dir: str):
    """Stop a stale or orphaned WhatsApp service of ours before startup (the
    same on Linux and macOS, no fuser/lsof). Whatever else holds the port is
    left alone and only reported."""
    lock_file = os.path.join(wa_dir, "whatsapp_service.lock")
    stale = []
    if os.path.exists(lock_file):
        try:
            with open(lock_file, "r") as f:
                old_pid = int(f.read().strip())
            if old_pid != os.getpid() and psutil.pid_exists(old_pid):
                proc = psutil.Process(old_pid)
                if _is_our_whatsapp_service(proc, wa_dir):
                    stale.append(proc)
        except Exception as e:
            logging.debug("Error reading WhatsApp lock file: %s", e)
        with contextlib.suppress(OSError):
            os.remove(lock_file)
    # an orphan whose lock file is gone (e.g. after a crash)
    for proc in psutil.process_iter():
        if proc.pid != os.getpid() and proc.pid not in {p.pid for p in stale} and _is_our_whatsapp_service(proc, wa_dir):
            stale.append(proc)
    for proc in stale:
        _stop_process(proc)
        logging.info("Cleaned up stale WhatsApp service process (PID %s)", proc.pid)

    port = WA_SERVICE_PORT
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                logging.warning("Port %s is still taken by a process that is not our WhatsApp service; "
                                "it was left running", port)
    except Exception as e:
        logging.debug("Port check skipped: %s", e)


def start_whatsapp_microservice():
    wa_service_dir = os.path.join(PROJECT_ROOT, "whatsapp_service")
    if not os.path.exists(wa_service_dir):
        return
    _cleanup_stale_whatsapp_service(wa_service_dir)
    logging.info("Starting WhatsApp microservice...")
    kwargs: dict[str, Any] = {}
    if os.name != 'nt':
        kwargs['preexec_fn'] = os.setsid
    try:
        state.wa_process = subprocess.Popen(["node", "server.js"], cwd=wa_service_dir, **kwargs)
    except Exception as exc:
        logging.error("Failed to start WhatsApp microservice: %s", exc)


async def _supervise_whatsapp_microservice(stop_event: asyncio.Event) -> None:
    """Restart the WhatsApp child if it exits or cannot be started.

    The Telegram bot is the process supervisor, so a Node crash must not leave
    WhatsApp offline until an administrator manually restarts the whole bot.
    Backoff caps repeated failures caused by a persistent configuration or
    port problem.
    """
    retry_delay = 5
    loop = asyncio.get_running_loop()
    process_started_at = loop.time()
    while not stop_event.is_set():
        process = state.wa_process
        if process is not None and process.poll() is None:
            if loop.time() - process_started_at >= 60:
                retry_delay = 5
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            continue

        if process is not None:
            logging.error("WhatsApp microservice exited with status %s", process.returncode)
            if loop.time() - process_started_at < 60:
                retry_delay = min(retry_delay * 2, 60)
            else:
                retry_delay = 5
            state.wa_process = None

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=retry_delay)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            return

        logging.warning("Restarting WhatsApp microservice after %s seconds", retry_delay)
        start_whatsapp_microservice()
        process = state.wa_process
        if process is not None and process.poll() is None:
            process_started_at = loop.time()
        else:
            process_started_at = loop.time()
            retry_delay = min(retry_delay * 2, 60)


def stop_whatsapp_microservice():
    if state.wa_process is None:
        return
    logging.info("Stopping WhatsApp microservice...")
    try:
        if os.name != 'nt':
            try:
                pgid = os.getpgid(state.wa_process.pid)
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
        else:
            state.wa_process.terminate()

        try:
            state.wa_process.wait(timeout=5)
        except (subprocess.TimeoutExpired, Exception):
            if os.name != 'nt':
                try:
                    pgid = os.getpgid(state.wa_process.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            else:
                state.wa_process.kill()
    except Exception as e:
        logging.warning("Error stopping WhatsApp microservice: %s", e)
    finally:
        state.wa_process = None
def run() -> None:
    """Process entry point (was the __main__ block of studip_bot.py)."""

    for warning in validate_settings():
        logging.warning("⚠️ Config: %s", warning)

    asyncio.run(main())
