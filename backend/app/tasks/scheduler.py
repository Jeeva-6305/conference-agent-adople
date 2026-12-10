import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from .celery_app import task_scrape_and_ingest, task_publish_2_days_before, task_send_conference_reminder_emails, task_send_teams_cards
from ..config import settings

logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler()

# In-memory execution tracking for the automated hourly scraping service
scheduler_state: Dict[str, Any] = {
    "is_running": False,
    "interval_minutes": settings.SCRAPER_INTERVAL_MINUTES,
    "last_scrape_time": None,
    "next_scrape_time": None,
    "last_status": "Idle",
    "last_summary": None,
    "total_runs": 0,
    "last_error": None
}

def hourly_scrape_and_update_job():
    """
    Automated Hourly Job:
    Runs automatically once every hour (60 minutes).
    1. Scrapes conference and speaker details across verified websites.
    2. Runs AI extraction & deduplication on speakers and conferences.
    3. Updates PostgreSQL database with fresh conference & speaker records.
    4. Evaluates T-2 publication status.
    5. Updates and synchronizes the published Excel spreadsheet (both sheets).
    6. Sends separate individual email reminders for each matching conference.
    7. Posts separate Adaptive Cards to Microsoft Teams Webhook.
    """
    if not getattr(settings, "T2_WORKFLOW_ENABLED", True):
        logger.info("ℹ️ [Hourly Automation] T-2 workflow is temporarily PAUSED (T2_WORKFLOW_ENABLED=false). Skipping hourly T-2 scrape & publication.")
        return

    now = datetime.now()
    scheduler_state["last_scrape_time"] = now
    scheduler_state["last_status"] = "Running"
    logger.info(f"⏰ [Hourly Automation] Starting scheduled scraping & data update at {now.strftime('%Y-%m-%d %H:%M:%S')}...")
    
    try:
        # Step 1: Scrape websites, extract speakers, and sync database & Excel
        res = task_scrape_and_ingest()
        
        # Step 2: Also run T-2 publication check to ensure scheduled conferences reaching T-2 are promoted
        pub_res = task_publish_2_days_before()

        # Step 3: Run reminder email delivery for any pending unnotified conferences
        if getattr(settings, "EMAIL_REMINDER_ENABLED", False):
            email_res = task_send_conference_reminder_emails()
            logger.info("📧 Completed scheduled email reminder delivery.")
        else:
            logger.info("ℹ️ Email reminder delivery is disabled (EMAIL_REMINDER_ENABLED=false).")

        # Step 4: Run Microsoft Teams Webhook card dispatch
        if getattr(settings, "TEAMS_CARD_ENABLED", False):
            teams_res = task_send_teams_cards()
            logger.info("📢 Completed scheduled Teams Webhook card dispatch.")
        else:
            logger.info("ℹ️ Teams Webhook card delivery is disabled (TEAMS_CARD_ENABLED=false).")
        
        scheduler_state["total_runs"] += 1
        scheduler_state["last_status"] = "Success"
        scheduler_state["last_error"] = None


        
        # Calculate next scheduled run
        job = scheduler.get_job("hourly_scraper_job")
        if job and job.next_run_time:
            scheduler_state["next_scrape_time"] = job.next_run_time
        else:
            scheduler_state["next_scrape_time"] = datetime.now() + timedelta(minutes=settings.SCRAPER_INTERVAL_MINUTES)
            
        summary = (
            f"Successfully scraped & updated data at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}. "
            f"Target T-2 Date: {res.get('target_start_date')}. Next run at {scheduler_state['next_scrape_time'].strftime('%Y-%m-%d %H:%M:%S')}."
        )
        scheduler_state["last_summary"] = summary
        logger.info(f"⏰ [Hourly Automation] Job finished. {summary}")
        
    except Exception as e:
        scheduler_state["last_status"] = f"Error: {e}"
        scheduler_state["last_error"] = str(e)
        logger.error(f"❌ [Hourly Automation] Error during scheduled scrape: {e}", exc_info=True)


def weekly_scrape_job():
    """
    Automated Weekly Conference Job:
    - Collects genuine US conferences scheduled for Sunday–Saturday.
    - Scrapes in advance before Sunday (configured via WEEKLY_SCRAPE_LEAD_DAYS).
    - Performs final refresh before Sunday and daily refreshes during the target week.
    - Runs in scheduler timezone (WEEKLY_TIMEZONE, e.g. America/New_York).
    - Checks WEEKLY_AGENT_ENABLED. If False, safely skips.
    """
    if not getattr(settings, "WEEKLY_AGENT_ENABLED", False):
        logger.info("ℹ️ [Weekly Automation] Weekly conference workflow is disabled (WEEKLY_AGENT_ENABLED=false).")
        return

    logger.info("⏰ [Weekly Automation] Triggering weekly conference workflow...")
    try:
        from .celery_app import task_weekly_scrape_and_ingest
        res = task_weekly_scrape_and_ingest()
        logger.info(f"✅ [Weekly Automation] Weekly job completed: {res}")
    except Exception as e:
        logger.error(f"❌ [Weekly Automation] Error in weekly job: {e}", exc_info=True)


def weekly_speaker_reply_watcher_job():
    """
    Watches mailbox (akash@adople.ai) every 60 seconds (or configured interval)
    for replies from weekly conference speakers.
    Matches replies, analyzes sentiment, updates OneDrive tbl_weekly_speakers,
    and sends Microsoft Teams cards.
    """
    if not getattr(settings, "OUTREACH_ENABLED", True):
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.poll_replies()
    except Exception as e:
        logger.error(f"❌ [Outreach Watcher] Error in reply watcher job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def saleshandy_outreach_sender_job():
    """
    Independent Scheduled Outreach Job for Saleshandy:
    Triggered every Thursday at SALESHANDY_SEND_TIME (20:00 IST / 8:00 PM Asia/Kolkata).
    Safely skips if SALESHANDY_OUTREACH_ENABLED is False.
    """
    if not getattr(settings, "SALESHANDY_OUTREACH_ENABLED", False):
        logger.info("ℹ️ [Saleshandy Outreach Sender] SALESHANDY_OUTREACH_ENABLED is False. Skipping.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_saleshandy_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Saleshandy Outreach Sender] Error in scheduled job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def weekly_speaker_bounce_watcher_job():
    """
    Independent Bounce & NDR Watcher:
    Watches mailbox (akash@adople.ai) every 60 seconds (or configured interval)
    independently of reply detection & sentiment analysis.
    Detects bounced outreach emails and triggers at-most-once Microsoft Teams bounce cards.
    """
    if not getattr(settings, "OUTREACH_ENABLED", True):
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.poll_bounces()
    except Exception as e:
        logger.error(f"❌ [Bounce Watcher] Error in bounce watcher job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def saleshandy_outreach_sender_job():
    """
    Independent Scheduled Outreach Job for Saleshandy:
    Triggered every Thursday at SALESHANDY_SEND_TIME (20:00 IST / 8:00 PM Asia/Kolkata).
    Safely skips if SALESHANDY_OUTREACH_ENABLED is False.
    """
    if not getattr(settings, "SALESHANDY_OUTREACH_ENABLED", False):
        logger.info("ℹ️ [Saleshandy Outreach Sender] SALESHANDY_OUTREACH_ENABLED is False. Skipping.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_saleshandy_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Saleshandy Outreach Sender] Error in scheduled job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def weekly_speaker_scheduled_send_job():
    """
    Scheduled Outreach Job:
    Triggered every Thursday at OUTREACH_SEND_TIME (19:00 IST / 7:00 PM).
    Safely skips if OUTREACH_ACTIVE is False or DRY_RUN is True.
    """
    if not getattr(settings, "OUTREACH_ACTIVE", False):
        logger.info("ℹ️ [Outreach Sender] OUTREACH_ACTIVE is False. Skipping live email send pass.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Outreach Sender] Error in scheduled email send job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def saleshandy_outreach_sender_job():
    """
    Independent Scheduled Outreach Job for Saleshandy:
    Triggered every Thursday at SALESHANDY_SEND_TIME (20:00 IST / 8:00 PM Asia/Kolkata).
    Safely skips if SALESHANDY_OUTREACH_ENABLED is False.
    """
    if not getattr(settings, "SALESHANDY_OUTREACH_ENABLED", False):
        logger.info("ℹ️ [Saleshandy Outreach Sender] SALESHANDY_OUTREACH_ENABLED is False. Skipping.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_saleshandy_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Saleshandy Outreach Sender] Error in scheduled job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def weekly_non_qualified_scheduled_send_job():
    """
    Scheduled Outreach Job for Non-Qualified Leads (ICP score < 50):
    Triggered every Thursday at NON_QUALIFIED_OUTREACH_SEND_TIME (20:00 IST / 8:00 PM).
    Safely skips if NON_QUALIFIED_OUTREACH_ACTIVE is False or DRY_RUN is True.
    """
    if not getattr(settings, "NON_QUALIFIED_OUTREACH_ACTIVE", False):
        logger.info("ℹ️ [Non-Qualified Outreach Sender] NON_QUALIFIED_OUTREACH_ACTIVE is False. Skipping live email send pass.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_non_qualified_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Non-Qualified Outreach Sender] Error in scheduled email send job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def saleshandy_outreach_sender_job():
    """
    Independent Scheduled Outreach Job for Saleshandy:
    Triggered every Thursday at SALESHANDY_SEND_TIME (20:00 IST / 8:00 PM Asia/Kolkata).
    Safely skips if SALESHANDY_OUTREACH_ENABLED is False.
    """
    if not getattr(settings, "SALESHANDY_OUTREACH_ENABLED", False):
        logger.info("ℹ️ [Saleshandy Outreach Sender] SALESHANDY_OUTREACH_ENABLED is False. Skipping.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_saleshandy_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Saleshandy Outreach Sender] Error in scheduled job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def reporting_live_refresh_job():
    """
    Isolated 24/7 Automated Reporting Sync Job:
    Syncs Outlook mailbox telemetry, PostgreSQL, Excel sheets, and outreach_state.json
    every 5 minutes to keep current-week analytics and downloadable latest reports fresh
    without ever modifying or interrupting existing workflows or overwriting sealed archives.
    """
    svc = None
    try:
        from ..services.reporting_service import ReportingService
        svc = ReportingService()
        svc.ensure_weekly_archives_and_refresh(refresh_graph=True, force_export=False)
    except Exception as e:
        logger.warning(f"⚠️ [Reporting 24/7 Sync] Refresh notice: {e}")
    finally:
        if svc:
            svc.close()


def saleshandy_outreach_sender_job():
    """
    Independent Scheduled Outreach Job for Saleshandy:
    Triggered every Thursday at SALESHANDY_SEND_TIME (20:00 IST / 8:00 PM Asia/Kolkata).
    Safely skips if SALESHANDY_OUTREACH_ENABLED is False.
    """
    if not getattr(settings, "SALESHANDY_OUTREACH_ENABLED", False):
        logger.info("ℹ️ [Saleshandy Outreach Sender] SALESHANDY_OUTREACH_ENABLED is False. Skipping.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_saleshandy_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Saleshandy Outreach Sender] Error in scheduled job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def weekly_report_generation_job():
    """
    Isolated Automated Weekly Report Generation Job:
    Runs automatically every Sunday at 00:15 to seal the completed Sunday–Saturday week
    into an immutable versioned snapshot (.xlsx, .pdf, and PostgreSQL archive) without overwriting past reports.
    """
    svc = None
    try:
        from ..services.reporting_service import ReportingService
        svc = ReportingService()
        res = svc.ensure_weekly_archives_and_refresh(refresh_graph=True, force_export=False)
        logger.info(f"📊 [Weekly Report Archiver] Automated weekly report check completed: {res.get('weeks_processed')} weeks processed.")
    except Exception as e:
        logger.error(f"❌ [Weekly Report Archiver] Error in automated weekly report job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def saleshandy_outreach_sender_job():
    """
    Independent Scheduled Outreach Job for Saleshandy:
    Triggered every Thursday at SALESHANDY_SEND_TIME (20:00 IST / 8:00 PM Asia/Kolkata).
    Safely skips if SALESHANDY_OUTREACH_ENABLED is False.
    """
    if not getattr(settings, "SALESHANDY_OUTREACH_ENABLED", False):
        logger.info("ℹ️ [Saleshandy Outreach Sender] SALESHANDY_OUTREACH_ENABLED is False. Skipping.")
        return
    svc = None
    try:
        from ..services.speaker_outreach_service import SpeakerOutreachService
        svc = SpeakerOutreachService()
        svc.run_saleshandy_outreach_send_pass()
    except Exception as e:
        logger.error(f"❌ [Saleshandy Outreach Sender] Error in scheduled job: {e}", exc_info=True)
    finally:
        if svc:
            svc.close()


def start_scheduler():
    """Starts the 24/7 background scheduler to run scraping automatically every hour."""
    if not scheduler.running:
        interval_minutes = settings.SCRAPER_INTERVAL_MINUTES or 60
        logger.info(f"Starting automated background scheduler (Interval: once every {interval_minutes} minutes)...")
        
        # 1. Automated scraping across all sources once every hour (T-2)
        if getattr(settings, "T2_WORKFLOW_ENABLED", True):
            scheduler.add_job(
                hourly_scrape_and_update_job,
                trigger=IntervalTrigger(minutes=interval_minutes),
                id="hourly_scraper_job",
                name="Automated Hourly Conference & Speaker Scraping",
                replace_existing=True,
                next_run_time=datetime.now() + timedelta(minutes=interval_minutes)
            )
            
            # 2. Safety publication check running every hour at the top of the hour (:00) (T-2)
            scheduler.add_job(
                task_publish_2_days_before,
                trigger=CronTrigger(minute=0),
                id="publish_2_days_before_job",
                name="Hourly 2-Day Excel Publication Engine",
                replace_existing=True
            )
            logger.info("✅ [Scheduler] T-2 hourly scraping and publication engine scheduled.")
        else:
            logger.info("⏸️ [Scheduler] T-2 hourly scraping & publication engine are temporarily PAUSED (T2_WORKFLOW_ENABLED=false).")

        # 3. Automated Weekly Conference Scraping & OneDrive Excel Storage (Every Monday at 06:00 AM IST)
        weekly_tz = getattr(settings, "WEEKLY_TIMEZONE", "Asia/Kolkata")
        weekly_day = getattr(settings, "WEEKLY_SCRAPE_DAY", "mon")
        weekly_time_str = getattr(settings, "WEEKLY_SCRAPE_TIME", "06:00")
        try:
            whour, wmin = [int(p) for p in weekly_time_str.split(":", 1)]
        except Exception:
            whour, wmin = 6, 0
        scheduler.add_job(
            weekly_scrape_job,
            trigger=CronTrigger(day_of_week=weekly_day, hour=whour, minute=wmin, timezone=weekly_tz),
            id="weekly_conference_scraper_job",
            name=f"Weekly Conference Scraping ({weekly_day.upper()} {weekly_time_str} {weekly_tz})",
            replace_existing=True
        )

        # 4. 24/7 Continuous Email Reply & Independent Bounce Monitoring (every 60s / 1m)
        watch_interval = getattr(settings, "OUTREACH_WATCH_INTERVAL_MINUTES", 1) or 1
        scheduler.add_job(
            weekly_speaker_reply_watcher_job,
            trigger=IntervalTrigger(minutes=watch_interval),
            id="weekly_speaker_reply_watcher_job",
            name="24/7 Weekly Speaker Email Reply Watcher",
            replace_existing=True
        )
        scheduler.add_job(
            weekly_speaker_bounce_watcher_job,
            trigger=IntervalTrigger(minutes=watch_interval),
            id="weekly_speaker_bounce_watcher_job",
            name="24/7 Independent Email Bounce Watcher",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(seconds=30),
        )

        # 5. Scheduled Outreach Sender (Every Thursday at 19:00 / 7:00 PM IST)
        # Note: Will safely skip execution until OUTREACH_ACTIVE=True is set after user template approval
        # 5. Scheduled Outreach Sender for Qualified Leads (Every Thursday at 20:00 / 8:00 PM IST)
        send_time_str = getattr(settings, "OUTREACH_SEND_TIME", "20:00")
        outreach_tz = getattr(settings, "OUTREACH_TIMEZONE", "Asia/Kolkata")
        outreach_day = getattr(settings, "OUTREACH_SEND_DAY", "thu")
        try:
            shour, smin = [int(p) for p in send_time_str.split(":", 1)]
        except Exception:
            shour, smin = 20, 0
        scheduler.add_job(
            weekly_speaker_scheduled_send_job,
            trigger=CronTrigger(day_of_week=outreach_day, hour=shour, minute=smin, timezone=outreach_tz),
            id="weekly_speaker_scheduled_send_job",
            name=f"Scheduled Qualified Leads Outreach Sender ({outreach_day.upper()} {send_time_str} {outreach_tz})",
            replace_existing=True
        )

        # 6. Scheduled Outreach Sender for Non-Qualified Leads (Every Friday at 20:00 / 8:00 PM IST)
        # Note: Will safely skip execution until NON_QUALIFIED_OUTREACH_ACTIVE=True is set in .env
        nq_send_time_str = getattr(settings, "NON_QUALIFIED_OUTREACH_SEND_TIME", "20:00")
        nq_outreach_tz = getattr(settings, "OUTREACH_TIMEZONE", "Asia/Kolkata")
        nq_outreach_day = getattr(settings, "NON_QUALIFIED_OUTREACH_SEND_DAY", "fri")
        try:
            nq_hour, nq_min = [int(p) for p in nq_send_time_str.split(":", 1)]
        except Exception:
            nq_hour, nq_min = 20, 0
        scheduler.add_job(
            weekly_non_qualified_scheduled_send_job,
            trigger=CronTrigger(day_of_week=nq_outreach_day, hour=nq_hour, minute=nq_min, timezone=nq_outreach_tz),
            id="weekly_non_qualified_scheduled_send_job",
            name=f"Scheduled Non-Qualified Outreach Sender ({nq_outreach_day.upper()} {nq_send_time_str})",
            replace_existing=True
        )

        # 6b. Independent Scheduled Saleshandy Outreach Sender (Every Thursday at 20:00 / 8:00 PM Asia/Kolkata)
        sh_send_time_str = getattr(settings, "SALESHANDY_SEND_TIME", "20:00")
        sh_outreach_tz = getattr(settings, "OUTREACH_TIMEZONE", "Asia/Kolkata")
        sh_outreach_day = getattr(settings, "SALESHANDY_SEND_DAY", "thu")
        try:
            sh_hour, sh_min = [int(p) for p in sh_send_time_str.split(":", 1)]
        except Exception:
            sh_hour, sh_min = 20, 0
        scheduler.add_job(
            saleshandy_outreach_sender_job,
            trigger=CronTrigger(day_of_week=sh_outreach_day, hour=sh_hour, minute=sh_min, timezone=sh_outreach_tz),
            id="saleshandy_outreach_sender_job",
            name=f"Scheduled Saleshandy Outreach Sender ({sh_outreach_day.upper()} {sh_send_time_str} {sh_outreach_tz})",
            replace_existing=True
        )

        # 7. Isolated 24/7 Automated Reporting Refresh (every 5 minutes) & Weekly Archive Seal (every Sunday 00:15)
        try:
            scheduler.add_job(
                reporting_live_refresh_job,
                trigger=IntervalTrigger(minutes=5),
                id="reporting_live_refresh_job",
                name="24/7 Automated Reporting Telemetry Sync",
                replace_existing=True,
                next_run_time=datetime.now() + timedelta(seconds=20),
            )
            scheduler.add_job(
                weekly_report_generation_job,
                trigger=CronTrigger(day_of_week="sun", hour=0, minute=15, timezone=outreach_tz),
                id="weekly_report_generation_job",
                name=f"Automated Weekly Report Generation & Archival (SUN 00:15 {outreach_tz})",
                replace_existing=True,
            )
            logger.info("✅ [Scheduler] 24/7 Automated Reporting refresh & weekly archive jobs scheduled.")
        except Exception as _rpt_sched_err:
            logger.warning(f"⚠️ [Scheduler] Could not schedule reporting jobs: {_rpt_sched_err}")
        
        scheduler.start()
        scheduler_state["is_running"] = True
        scheduler_state["interval_minutes"] = interval_minutes
        
        job = scheduler.get_job("hourly_scraper_job")
        if job and job.next_run_time:
            scheduler_state["next_scrape_time"] = job.next_run_time
            
        logger.info(f"✅ Automated Hourly Scheduler started successfully. Next execution scheduled at: {scheduler_state.get('next_scrape_time')}")


def stop_scheduler():
    """Stops the background scheduler."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        scheduler_state["is_running"] = False
        logger.info("Background Scheduler stopped.")


def get_scheduler_status() -> Dict[str, Any]:
    """Returns the live status, last execution time, and next scheduled run of the automated scraper."""
    job = scheduler.get_job("hourly_scraper_job") if scheduler.running else None
    next_time = job.next_run_time if job else scheduler_state.get("next_scrape_time")
    
    return {
        "is_running": scheduler.running,
        "interval_minutes": settings.SCRAPER_INTERVAL_MINUTES,
        "interval_display": "Every 1 hour (60 minutes)",
        "last_scrape_time": scheduler_state.get("last_scrape_time"),
        "next_scrape_time": next_time,
        "last_status": scheduler_state.get("last_status"),
        "last_summary": scheduler_state.get("last_summary"),
        "total_runs": scheduler_state.get("total_runs"),
        "last_error": scheduler_state.get("last_error")
    }

if __name__ == "__main__":
    import time
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    print("Starting standalone hourly scraper daemon. Press Ctrl+C to stop.")
    start_scheduler()
    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        stop_scheduler()
        print("Scheduler stopped.")
