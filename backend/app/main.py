import os
import logging
from datetime import date, timedelta
from typing import List, Optional
from fastapi import FastAPI, Depends, Query, HTTPException, BackgroundTasks, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy.orm import Session
from .config import settings
from .database import get_db, init_db, SessionLocal
from .models import Conference, Speaker, Attendee, EmailNotification, TeamsNotification
from .schemas import ConferenceResponse, SpeakerResponse, AttendeeResponse, DashboardStats
from .storage.excel_manager import ExcelManager
from .tasks.celery_app import (
    task_scrape_and_ingest,
    task_publish_2_days_before,
    cleanup_fake_and_sample_records,
    task_sync_to_google_sheets,
    task_migrate_db_to_google_sheets,
    task_send_conference_reminder_emails,
    task_send_teams_cards
)

from .tasks.scheduler import start_scheduler, stop_scheduler, get_scheduler_status
from .routers.reporting_router import router as reporting_router



logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("main")

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="24/7 AI-Powered USA Conference Discovery, Validation & 2-Day Excel Publication Engine"
)

# CORS configuration for Frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
def startup_event():
    init_db()
    try:
        from .services.reporting_service import ReportingService
        ReportingService.ensure_initialized()
    except Exception as _rpt_err:
        logger.warning(f"[Startup] Reporting table init notice: {_rpt_err}")
    start_scheduler()
    db = SessionLocal()
    try:
        cleanup_fake_and_sample_records(db)
    finally:
        db.close()

@app.on_event("shutdown")
def shutdown_event():
    stop_scheduler()

@app.get("/api/health")
def health_check(db: Session = Depends(get_db)):
    count = db.query(Conference).count()
    return {
        "status": "healthy",
        "conferences_count": count,
        "database": "PostgreSQL",
        "excel_path": settings.EXCEL_OUTPUT_PATH,
        "excel_exists": os.path.exists(settings.EXCEL_OUTPUT_PATH)
    }

@app.get("/api/stats", response_model=DashboardStats)
def get_dashboard_stats(db: Session = Depends(get_db)):
    total = db.query(Conference).count()
    published = db.query(Conference).filter(Conference.is_published_to_excel == True).count()
    
    today = date.today()
    exact_2_days = today + timedelta(days=2)
    upcoming_2_days = db.query(Conference).filter(
        Conference.is_published_to_excel == True,
        Conference.start_date == exact_2_days
    ).count()
    
    sched = get_scheduler_status()
    
    return DashboardStats(
        total_conferences=total,
        published_to_excel=published,
        upcoming_2_days=upcoming_2_days,
        sources_active=11,
        last_scrape_time=sched.get("last_scrape_time"),
        next_scrape_time=sched.get("next_scrape_time"),
        scheduler_interval=sched.get("interval_display", "Every 1 hour"),
        excel_path=settings.EXCEL_OUTPUT_PATH
    )

@app.get("/api/scheduler/status")
def get_scheduler_telemetry():
    """Live telemetry of the automated 1-hour scraping background job."""
    return get_scheduler_status()

@app.get("/api/conferences", response_model=List[ConferenceResponse])
def get_conferences(
    source: Optional[str] = Query(None, description="Filter by source (10times, luma, eventbrite, meetup, cvent, events_in_america, tsnn, tradefest, govevents, eventseye)"),
    category: Optional[str] = Query(None, description="Filter by category"),
    search: Optional[str] = Query(None, description="Search by title, speaker, or city"),
    published_only: Optional[bool] = Query(True, description="Filter only conferences adhering to strict T-2 logic (event date == today + 2 days)"),
    status: Optional[str] = Query(None, description="Filter by status (published, scheduled)"),
    db: Session = Depends(get_db)
):
    today = date.today()
    exact_t2 = today + timedelta(days=2)
    query = db.query(Conference)

    if published_only:
        query = query.filter(
            Conference.is_published_to_excel == True,
            Conference.start_date == exact_t2
        )
    else:
        query = query.filter(Conference.start_date >= today)

    if source:
        query = query.filter(Conference.source_name.ilike(f"%{source}%"))
    if category:
        query = query.filter(Conference.industry_category.ilike(f"%{category}%"))
    if status:
        query = query.filter(Conference.status == status)
    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            (Conference.conference_title.ilike(search_filter)) |
            (Conference.city.ilike(search_filter)) |
            (Conference.venue.ilike(search_filter))
        )

    results = query.order_by(Conference.start_date.asc(), Conference.created_at.desc()).all()
    unique_conferences = []
    seen_identifiers = set()

    for conf in results:
        title_norm = (conf.conference_title or "").strip().lower()
        date_str = str(conf.start_date or "")
        key = (title_norm, date_str)
        if key in seen_identifiers:
            continue
        seen_identifiers.add(key)
        unique_conferences.append(conf)

    return unique_conferences

@app.get("/api/conferences/{identifier}", response_model=ConferenceResponse)
def get_conference_detail(identifier: str, db: Session = Depends(get_db)):
    """Fetch complete verified details for a specific conference."""
    conf = None
    if identifier.isdigit():
        conf = db.query(Conference).filter(Conference.id == int(identifier)).first()
    if not conf:
        conf = db.query(Conference).filter(Conference.conference_id == identifier).first()
    if not conf:
        raise HTTPException(status_code=404, detail="Conference not found")
    return conf

@app.get("/api/speakers", response_model=List[SpeakerResponse])
def get_speakers(
    conference_id: Optional[str] = Query(None, description="Filter speakers by Conference ID"),
    published_only: Optional[bool] = Query(True, description="Filter speakers of verified T-2 conferences"),
    db: Session = Depends(get_db)
):
    """Fetch verified speaker profiles extracted from official sources strictly for T-2 conferences."""
    today = date.today()
    exact_t2 = today + timedelta(days=2)

    query = db.query(Speaker)
    if conference_id:
        query = query.filter(Speaker.conference_id == conference_id)
    elif published_only:
        t2_confs = db.query(Conference.conference_id).filter(
            Conference.is_published_to_excel == True,
            Conference.start_date == exact_t2
        ).all()
        t2_ids = [c[0] for c in t2_confs]
        query = query.filter(Speaker.conference_id.in_(t2_ids))
    
    results = query.order_by(Speaker.conference_name.asc(), Speaker.speaker_name.asc()).all()
    unique_speakers = []
    seen_spks = set()
    for s in results:
        key = ((s.conference_id or "").strip().lower(), (s.speaker_name or "").strip().lower())
        if key in seen_spks:
            continue
        seen_spks.add(key)
        unique_speakers.append(s)
    return unique_speakers

@app.get("/api/attendees", response_model=List[AttendeeResponse])
def get_attendees(
    conference_id: Optional[str] = Query(None, description="Filter attendees by Conference ID"),
    published_only: Optional[bool] = Query(True, description="Filter attendees of verified T-2 conferences"),
    db: Session = Depends(get_db)
):
    """Fetch attendee and participant profile details strictly for T-2 conferences."""
    today = date.today()
    exact_t2 = today + timedelta(days=2)

    query = db.query(Attendee)
    if conference_id:
        query = query.filter(Attendee.conference_id == conference_id)
    elif published_only:
        t2_confs = db.query(Conference.conference_id).filter(
            Conference.is_published_to_excel == True,
            Conference.start_date == exact_t2
        ).all()
        t2_ids = [c[0] for c in t2_confs]
        query = query.filter(Attendee.conference_id.in_(t2_ids))
    return query.order_by(Attendee.conference_name.asc()).all()

@app.post("/api/trigger/scrape")
def trigger_scrape(background_tasks: BackgroundTasks):
    """Manually triggers immediate 24/7 web scraping & AI extraction cycle."""
    background_tasks.add_task(task_scrape_and_ingest)
    return {"message": "Scrape and AI ingestion cycle triggered across all configured websites in background."}

@app.post("/api/trigger/publish")
def trigger_publish():
    """Manually triggers the 2-day Excel publication check."""
    result = task_publish_2_days_before()
    return result

@app.get("/api/excel/download")
def download_excel():
    excel_path = settings.EXCEL_OUTPUT_PATH
    if not os.path.exists(excel_path):
        raise HTTPException(status_code=404, detail="Excel file has not been generated yet.")
    return FileResponse(
        excel_path,
        filename="usa_conferences_published.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@app.get("/api/excel/preview")
def preview_excel(sheet: Optional[str] = Query("USA Conferences")):
    manager = ExcelManager()
    valid_sheets = [
        "USA Conferences", "Speakers", "Attendees",
        "weekly_conference", "weekly_speakers", "weekly_source_log"
    ]
    if sheet not in valid_sheets:
        sheet = "USA Conferences"
    try:
        df = manager.read_excel_as_dataframe(sheet_name=sheet)
        records = df.fillna("").to_dict(orient="records")
        return {
            "sheet": sheet,
            "sheets": valid_sheets,
            "columns": list(df.columns),
            "total_rows": len(records),
            "rows": records
        }
    except Exception as e:
        logger.error(f"Error reading Excel sheet {sheet}: {e}")
        return {
            "sheet": sheet,
            "sheets": valid_sheets,
            "columns": [],
            "total_rows": 0,
            "rows": []
        }



@app.post("/api/trigger/google-sheets-sync")
def trigger_google_sheets_sync(background_tasks: BackgroundTasks):
    """Manually trigger Google Sheets sync for all conferences and speakers."""
    logger.info("Manual Google Sheets sync triggered")
    background_tasks.add_task(task_sync_to_google_sheets)
    return {
        "status": "sync_initiated",
        "message": "Google Sheets sync started in background",
        "endpoint": "/api/trigger/google-sheets-sync"
    }


@app.post("/api/trigger/google-sheets-migrate")
def trigger_google_sheets_migrate(background_tasks: BackgroundTasks, clear_first: bool = False):
    """Migrate entire database to Google Sheets (full migration)."""
    logger.info(f"Manual Google Sheets migration triggered (clear_first={clear_first})")
    background_tasks.add_task(task_migrate_db_to_google_sheets, clear_first=clear_first)
    return {
        "status": "migration_initiated",
        "message": "Google Sheets migration started in background",
        "endpoint": "/api/trigger/google-sheets-migrate"
    }


# =========================================================================
# EMAIL NOTIFICATION ENDPOINTS
# Recipient: jeevanandham@adople.ai
# Rule: Separate individual email for each matching conference
# =========================================================================

@app.post("/api/notifications/send-reminders")
def send_reminder_emails(
    recipient: Optional[str] = Query(None, description="Recipient email (defaults to jeevanandham@adople.ai)"),
    force: bool = Query(False, description="Resend even if already notified"),
    background_tasks: BackgroundTasks = None
):
    """
    Sends a separate individual email notification for each conference matching filtering criteria.
    - Destination: jeevanandham@adople.ai
    - Each conference has its own separate email (no bundling).
    - Prevents duplicate emails across scraping cycles and application restarts.
    """
    target_recipient = recipient or settings.NOTIFICATION_RECIPIENT_EMAIL
    logger.info(f"Triggering automated separate conference reminders for recipient: {target_recipient} (force={force})")
    result = task_send_conference_reminder_emails(recipient_email=target_recipient, force=force)
    return result


@app.get("/api/notifications/history")
def get_notification_history(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db)
):
    """Returns persistent audit log of all sent conference reminder emails."""
    items = db.query(EmailNotification).order_by(EmailNotification.sent_at.desc()).limit(limit).all()
    return {
        "total_records": len(items),
        "recipient": settings.NOTIFICATION_RECIPIENT_EMAIL,
        "notifications": [item.to_dict() for item in items]
    }


@app.get("/api/notifications/preview/{conference_id}")
def preview_notification_email(
    conference_id: str,
    db: Session = Depends(get_db)
):
    """Renders live HTML preview of the conference reminder email layout."""
    from .services.email_service import ConferenceEmailService

    conf = db.query(Conference).filter(Conference.conference_id == conference_id).first()
    if not conf:
        raise HTTPException(status_code=404, detail=f"Conference '{conference_id}' not found.")

    speakers = db.query(Speaker).filter(Speaker.conference_id == conf.conference_id).all()
    attendee = db.query(Attendee).filter(Attendee.conference_id == conf.conference_id).first()

    service = ConferenceEmailService()
    html_content = service.build_html_body(conf, speakers, attendee)
    return HTMLResponse(content=html_content)


# =========================================================================
# MICROSOFT TEAMS WEBHOOK ENDPOINTS
# Power Automate Workflow Direct Integration
# Post card in a chat or channel -> Adaptive Card = triggerBody()
# =========================================================================

@app.post("/api/notifications/teams-webhook/send")
def trigger_teams_webhook(
    force: bool = Query(False, description="Resend cards even if already marked sent"),
    webhook_url: Optional[str] = Query(None, description="Custom Webhook URL override")
):
    """
    Sends Adaptive Cards for all matching published conferences to the Microsoft Teams Webhook.
    """
    logger.info(f"Triggering Teams webhook cards dispatch (force={force})...")
    result = task_send_teams_cards(force=force, webhook_url=webhook_url)
    return result


@app.get("/api/notifications/teams-webhook/history")
def get_teams_webhook_history(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db)
):
    """Returns persistent audit log of all sent Microsoft Teams cards."""
    items = db.query(TeamsNotification).order_by(TeamsNotification.sent_at.desc()).limit(limit).all()
    return {
        "total_records": len(items),
        "webhook_url": settings.TEAMS_WEBHOOK_URL,
        "notifications": [item.to_dict() for item in items]
    }


@app.get("/api/notifications/teams-webhook/preview/{conference_id}")
def preview_teams_adaptive_card(
    conference_id: str,
    db: Session = Depends(get_db)
):
    """Returns the exact Adaptive Card JSON payload rendered for Microsoft Teams."""
    from .services.teams_service import TeamsWebhookService

    conf = db.query(Conference).filter(Conference.conference_id == conference_id).first()
    if not conf:
        raise HTTPException(status_code=404, detail=f"Conference '{conference_id}' not found.")

    speakers = db.query(Speaker).filter(Speaker.conference_id == conf.conference_id).all()
    attendee = db.query(Attendee).filter(Attendee.conference_id == conf.conference_id).first()

    service = TeamsWebhookService()
    card = service.build_adaptive_card(conf, speakers, attendee)
    return card


@app.get("/api/notifications/teams-webhook/preview-summary")
def preview_consolidated_teams_card(
    db: Session = Depends(get_db)
):
    """Returns the exact single consolidated Adaptive Card JSON payload rendered for Microsoft Teams."""
    from .services.teams_service import TeamsWebhookService

    today = date.today()
    exact_t2_date = today + timedelta(days=2)
    conferences = db.query(Conference).filter(
        Conference.is_published_to_excel == True,
        Conference.start_date == exact_t2_date
    ).all()

    service = TeamsWebhookService()
    card = service.build_consolidated_adaptive_card(conferences, db=db)
    return card


# =========================================================================
# ONEDRIVE EXCEL INTEGRATION ENDPOINTS (MICROSOFT GRAPH)
# =========================================================================

@app.get("/api/onedrive/status")
def get_onedrive_excel_status():
    """Returns read-only metadata and schema verification for the work OneDrive workbook."""
    from .services.onedrive_excel_service import OneDriveExcelService
    service = OneDriveExcelService()
    try:
        return service.test_connection()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/onedrive/sync")
def trigger_onedrive_excel_sync(db: Session = Depends(get_db)):
    """Synchronizes published T-2 conferences and their verified speakers to the OneDrive Excel workbook."""
    from .services.onedrive_excel_service import OneDriveExcelService
    today = date.today()
    exact_t2_date = today + timedelta(days=2)

    all_published = db.query(Conference).filter(
        Conference.is_published_to_excel == True,
        Conference.start_date == exact_t2_date
    ).order_by(Conference.conference_title.asc()).all()

    pub_ids = [c.conference_id for c in all_published]
    speakers = db.query(Speaker).filter(Speaker.conference_id.in_(pub_ids)).all()

    service = OneDriveExcelService()
    result = service.sync_all(conferences=all_published, speakers=speakers)
    return result


# =========================================================================
# WEEKLY CONFERENCE WORKFLOW ENDPOINTS (SUNDAY - SATURDAY)
# =========================================================================

@app.get("/api/weekly/target-range")
def get_weekly_target_range():
    """Returns the current target Sunday-Saturday week and stable run ID."""
    from .services.weekly_service import calculate_weekly_target_range
    sunday, saturday, run_id = calculate_weekly_target_range()
    return {
        "today": date.today().isoformat(),
        "target_sunday": sunday.isoformat(),
        "target_saturday": saturday.isoformat(),
        "run_id": run_id,
        "enabled": getattr(settings, "WEEKLY_AGENT_ENABLED", False)
    }


@app.get("/api/weekly/conferences")
def get_weekly_conferences(
    run_id: Optional[str] = Query(None, description="Filter by weekly run ID"),
    db: Session = Depends(get_db)
):
    """Returns verified weekly conferences scheduled for the target Sunday-Saturday week."""
    from .models import WeeklyConference
    query = db.query(WeeklyConference)
    if run_id:
        query = query.filter(WeeklyConference.weekly_run_id == run_id)
    confs = query.order_by(WeeklyConference.start_date.asc(), WeeklyConference.conference_name.asc()).all()
    return [c.to_dict() for c in confs]


@app.get("/api/weekly/speakers")
def get_weekly_speakers(
    conference_id: Optional[str] = Query(None, description="Filter by Conference ID"),
    run_id: Optional[str] = Query(None, description="Filter by weekly run ID"),
    db: Session = Depends(get_db)
):
    """Returns verified weekly speaker profiles."""
    from .models import WeeklySpeaker
    query = db.query(WeeklySpeaker)
    if conference_id:
        query = query.filter(WeeklySpeaker.conference_id == conference_id)
    if run_id:
        query = query.filter(WeeklySpeaker.weekly_run_id == run_id)
    spks = query.order_by(WeeklySpeaker.conference_name.asc(), WeeklySpeaker.speaker_name.asc()).all()
    return [s.to_dict() for s in spks]


@app.post("/api/trigger/weekly-scrape")
def trigger_weekly_scrape(
    force: bool = Query(True, description="Force run even if disabled"),
    target_date: Optional[str] = Query(None, description="Optional target date (YYYY-MM-DD) to target a specific week")
):
    """Executes the weekly conference scraping, validation, speaker enrichment, attendee & exhibitor collection, and append-only Excel sync workflow."""
    from .services.weekly_service import WeeklyConferenceService
    from datetime import datetime
    db = SessionLocal()
    try:
        t_date = None
        if target_date:
            try:
                t_date = datetime.strptime(target_date, "%Y-%m-%d").date()
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid target_date format. Use YYYY-MM-DD")
        svc = WeeklyConferenceService(db)
        res = svc.run_weekly_workflow(force=force, target_date=t_date)
        return res
    finally:
        db.close()


@app.post("/api/weekly/speakers/enrich")
def trigger_weekly_speaker_enrichment(
    force: bool = Query(False, description="Force re-enrichment of already processed speakers"),
    db: Session = Depends(get_db)
):
    """
    Automates missing LinkedIn profile discovery (Apollo) and professional email enrichment (Hunter.io)
    for speakers in the weekly conference workflow. Updates PostgreSQL, Local Excel, and OneDrive tbl_weekly_speakers.
    """
    from .services.speaker_enrichment_service import SpeakerEnrichmentService
    svc = SpeakerEnrichmentService(db)
    result = svc.enrich_weekly_speakers(force=force)
    return result


@app.get("/api/weekly/speakers/enrichment-status")
def get_weekly_speaker_enrichment_status(db: Session = Depends(get_db)):
    """Provides summary statistics on enriched vs pending weekly speakers."""
    from .models import WeeklySpeaker
    total = db.query(WeeklySpeaker).count()
    with_li = db.query(WeeklySpeaker).filter(WeeklySpeaker.personal_linkedin_url != "").count()
    with_email = db.query(WeeklySpeaker).filter(WeeklySpeaker.professional_email != "").count()
    needs_review = db.query(WeeklySpeaker).filter(WeeklySpeaker.verification_status == "needs_review").count()
    verified = db.query(WeeklySpeaker).filter(WeeklySpeaker.verification_status == "verified").count()
    return {
        "total_speakers": total,
        "with_linkedin_url": with_li,
        "missing_linkedin_url": total - with_li,
        "with_professional_email": with_email,
        "missing_professional_email": total - with_email,
        "status_verified": verified,
        "status_needs_review": needs_review
    }


@app.get("/api/weekly/attendees")
def get_weekly_attendees(
    conference_id: Optional[str] = Query(None, description="Filter by Conference ID"),
    run_id: Optional[str] = Query(None, description="Filter by weekly run ID"),
    db: Session = Depends(get_db)
):
    """Returns attendee records for weekly conferences."""
    from .models import WeeklyAttendee
    query = db.query(WeeklyAttendee)
    if conference_id:
        query = query.filter(WeeklyAttendee.conference_id == conference_id)
    if run_id:
        query = query.filter(WeeklyAttendee.weekly_run_id == run_id)
    atts = query.order_by(WeeklyAttendee.conference_name.asc(), WeeklyAttendee.attendee_name.asc()).all()
    return [a.to_dict() for a in atts]


@app.post("/api/trigger/weekly-attendee-collect")
def trigger_weekly_attendee_collect(
    conference_id: Optional[str] = Query(None, description="Optional single conference ID"),
    force: bool = Query(False, description="Force collection even if already collected"),
    db: Session = Depends(get_db)
):
    """
    Executes attendee collection for weekly conferences.
    Inspects conference websites, attendee pages, and registration platforms.
    Collects genuine public attendee lists where available.
    If unavailable or private, records 'Not Publicly Available'.
    Saves to PostgreSQL, local Excel ('weekly_attendees'), and OneDrive ('tbl_weekly_attendees').
    """
    from .services.weekly_attendee_service import WeeklyAttendeeService
    svc = WeeklyAttendeeService(db)
    res = svc.collect_weekly_attendees(conference_id=conference_id, force=force)
    return res


@app.get("/api/weekly/exhibitors")
def get_weekly_exhibitors(
    conference_id: Optional[str] = Query(None, description="Filter by Conference ID"),
    run_id: Optional[str] = Query(None, description="Filter by weekly run ID"),
    db: Session = Depends(get_db)
):
    """Returns exhibitor records for weekly conferences."""
    from .models import WeeklyExhibitor
    query = db.query(WeeklyExhibitor)
    if conference_id:
        query = query.filter(WeeklyExhibitor.conference_id == conference_id)
    if run_id:
        query = query.filter(WeeklyExhibitor.weekly_run_id == run_id)
    exhs = query.order_by(WeeklyExhibitor.conference_name.asc(), WeeklyExhibitor.company_name.asc()).all()
    return [e.to_dict() for e in exhs]


@app.post("/api/trigger/weekly-exhibitor-collect")
def trigger_weekly_exhibitor_collect(
    conference_id: Optional[str] = Query(None, description="Optional single conference ID"),
    force: bool = Query(False, description="Force collection even if already collected"),
    db: Session = Depends(get_db)
):
    """
    Executes exhibitor collection for weekly conferences.
    Inspects conference websites, exhibition pages, and exhibitor directories.
    Collects genuine participating exhibitors with booth, company website, category, description, and LinkedIn.
    If unavailable or private, records 'Not Publicly Available'.
    Saves to PostgreSQL, local Excel ('weekly_exhibitors'), and OneDrive ('weekly_exhibitors' table).
    """
    from .services.weekly_exhibitor_service import WeeklyExhibitorService
    svc = WeeklyExhibitorService(db)
    res = svc.collect_weekly_exhibitors(conference_id=conference_id, force=force)
    return res


# ==========================================
# Weekly Strategic ICP Scoring & Ranking Leaderboard
# ==========================================

@app.get("/api/weekly/latest-scoring")
def get_latest_week_scoring(
    run_id: Optional[str] = Query(None, description="Optional weekly_run_id (defaults to latest)"),
    db: Session = Depends(get_db)
):
    """
    Returns the latest week's ranked conferences and speakers with ICP strategic scores and pitch hooks.
    """
    from .models import WeeklyConference, WeeklySpeaker, WeeklyCompany
    effective_run = run_id
    if not effective_run:
        latest = db.query(WeeklyConference.weekly_run_id).filter(WeeklyConference.weekly_run_id.isnot(None)).order_by(WeeklyConference.start_date.desc().nullslast()).first()
        effective_run = latest[0] if latest else None

    if not effective_run:
        return {"status": "empty", "message": "No weekly runs found", "conferences": [], "speakers": [], "companies": []}

    confs = db.query(WeeklyConference).filter(WeeklyConference.weekly_run_id == effective_run).order_by(WeeklyConference.icp_rank.asc().nullslast()).all()
    spks = db.query(WeeklySpeaker).filter(WeeklySpeaker.weekly_run_id == effective_run).order_by(WeeklySpeaker.icp_rank.asc().nullslast()).all()
    comps = db.query(WeeklyCompany).filter(WeeklyCompany.weekly_run_id == effective_run).order_by(WeeklyCompany.icp_rank.asc().nullslast()).all()

    return {
        "status": "success",
        "weekly_run_id": effective_run,
        "total_conferences": len(confs),
        "total_speakers": len(spks),
        "total_companies": len(comps),
        "conferences": [c.to_dict() for c in confs],
        "speakers": [s.to_dict() for s in spks],
        "companies": [comp.to_dict() for comp in comps]
    }


@app.post("/api/trigger/weekly-icp-score")
def trigger_weekly_icp_score(
    run_id: Optional[str] = Query(None, description="Optional weekly_run_id (defaults to latest)"),
    db: Session = Depends(get_db)
):
    """
    Triggers ICP strategic scoring & ranking calculation across PostgreSQL,
    Local Excel, and OneDrive Live Excel (master sheets + latest_week_scoring).
    """
    from .services.icp_scoring_service import ICPScoringService
    svc = ICPScoringService(db=db)
    res = svc.score_and_publish_weekly_run(run_id=run_id)
    return res


@app.post("/api/weekly/sync-verified-data")
def trigger_weekly_verified_data_sync(db: Session = Depends(get_db)):
    """
    Aggregates all genuine verified contacts across Weekly Speakers, Attendees,
    and Exhibitors having verified professional emails and synchronizes them to
    the 'Verified Data' sheet in Local Excel and OneDrive Live Excel.
    """
    from .services.verified_data_service import VerifiedDataService
    svc = VerifiedDataService(db=db)
    res = svc.sync_all_verified_data()
    return res


# ==========================================
# Weekly Speaker Email Outreach & Reply Monitoring
# ==========================================

@app.get("/api/outreach/status")
def get_outreach_telemetry(db: Session = Depends(get_db)):
    """
    Returns telemetry of the Weekly Speaker Outreach and 24/7 Reply Monitoring Engine:
    - Target mailbox and credentials configured
    - Active / Inactive campaign state
    - Dry Run safety status
    - Total verified speakers eligible for outreach
    - Dispatched count, replied count, and pending
    - Next scheduled send time & watch interval
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.get_status()


@app.get("/api/outreach/non-qualified/status")
def get_non_qualified_outreach_telemetry(db: Session = Depends(get_db)):
    """
    Returns telemetry for the Non-Qualified Leads Outreach campaign (ICP score < 50):
    - Independent campaign state from .env (NON_QUALIFIED_OUTREACH_ACTIVE)
    - Dry Run safety status (NON_QUALIFIED_DRY_RUN)
    - Total non-qualified leads, pending, sent, and replied counts
    - Scheduled send time and day
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.get_non_qualified_status()


@app.post("/api/outreach/non-qualified/preview-send")
def preview_non_qualified_outreach_send(force: bool = Query(False), db: Session = Depends(get_db)):
    """
    Dry-run preview of the non-qualified outreach email campaign:
    Personalizes emails from template.txt based on category (Speaker, Attendee, Exhibitor),
    and returns sample renderings without sending live emails.
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.run_non_qualified_outreach_send_pass(force=force, dry_run_override=True)


@app.post("/api/outreach/non-qualified/send")
def trigger_non_qualified_outreach_send(force: bool = Query(False), db: Session = Depends(get_db)):
    """
    Executes the email outreach campaign targeting Non-Qualified Leads (score < 50).
    Independent workflow controlled by NON_QUALIFIED_OUTREACH_ACTIVE in .env.
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.run_non_qualified_outreach_send_pass(force=force)


@app.post("/api/outreach/sync-qualified-leads")
def sync_qualified_leads_endpoint():
    """
    Refreshes the 'Qualified Leads' worksheet in both Local Excel and SharePoint/OneDrive.
    Extracts all leads from latest weekly scoring results with ICP score > 50,
    deduplicates them, and attaches the 6 outreach tracking columns.
    """
    from .services.icp_scoring_service import build_and_sync_qualified_leads
    return build_and_sync_qualified_leads()


@app.post("/api/outreach/sync-non-qualified-leads")
def sync_non_qualified_leads_endpoint():
    """
    Refreshes the 'Non -Qualified Leads' worksheet in both Local Excel and SharePoint/OneDrive.
    Extracts all leads from latest weekly scoring results with ICP score < 50,
    deduplicates them, and attaches the 6 outreach tracking columns.
    """
    from .services.icp_scoring_service import build_and_sync_non_qualified_leads
    return build_and_sync_non_qualified_leads()


@app.post("/api/outreach/send-lead")
def send_lead_manual_endpoint(
    email: str = Query(..., description="Email address of the lead to send outreach to"),
    dry_run: bool = Query(False, description="Whether to preview without sending"),
    force: bool = Query(True, description="Force send even if disqualified or already contacted"),
    db: Session = Depends(get_db)
):
    """
    Manually triggers outreach for an individual lead (Qualified or Disqualified):
    - Selects template from template.txt based on category (Speaker, Attendee, Exhibitor).
    - Updates outreach tracking columns in Qualified Leads / Non -Qualified Leads and original weekly sheet.
    - Registers thread for reply monitoring.
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.send_manual_lead_outreach(email=email, force=force, dry_run_override=dry_run)


@app.post("/api/outreach/preview-send")
def preview_outreach_send(force: bool = Query(False), db: Session = Depends(get_db)):
    """
    Dry-run preview of the outreach email campaign:
    Personalizes emails from template.txt with speaker details,
    verifies recipients with deliverable emails, and returns sample renderings.
    Safely dispatches 0 real emails when DRY_RUN=True.
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.run_outreach_send_pass(force=force, dry_run_override=True)


@app.post("/api/outreach/send")
def trigger_outreach_send(force: bool = Query(False), db: Session = Depends(get_db)):
    """
    Executes the email outreach campaign exclusively targeting verified leads from the Verified Data sheet.
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.run_outreach_send_pass(force=force)


@app.post("/api/outreach/send-test")
def send_test_email_endpoint(
    test_email: str = Query(..., description="Your personal email address to receive the test email"),
    speaker_name: str = Query("Akash Tester", description="Test recipient name"),
    company_name: str = Query("Adople AI", description="Test company name"),
    conference_name: str = Query("AI Innovation Summit 2026", description="Test conference name"),
    category: str = Query("Speaker", description="Role category: Speaker, Attendee, or Exhibitor"),
    db: Session = Depends(get_db)
):
    """
    Sends an isolated test outreach email to your personal email address:
    - Uses approved template.txt role-specific formatting.
    - Dispatches from akash@adople.ai via Microsoft Graph API.
    - Creates an isolated test record in PostgreSQL and OneDrive Excel.
    - Registers the thread in outreach_state.json for reply monitoring.
    - Does NOT touch or send emails to any actual conference speakers.
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.send_test_outreach_email(
        recipient_email=test_email,
        speaker_name=speaker_name,
        company_name=company_name,
        conference_name=conference_name,
        category=category
    )


@app.post("/api/outreach/poll-replies")
def poll_outreach_replies(db: Session = Depends(get_db)):
    """
    Manually triggers a 60-second reply monitoring pass across akash@adople.ai:
    - Scans recent inbox messages
    - Matches replies to original speaker email threads
    - Analyzes sentiment (Positive / Neutral / Negative) using Gemini with rule fallback
    - Records conversation transcripts in OneDrive tbl_weekly_speakers
    - Dispatches Microsoft Teams Adaptive Card if EMAIL_TEAMS_CARD=true
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.poll_replies()


@app.post("/api/outreach/poll-bounces")
def poll_outreach_bounces(db: Session = Depends(get_db)):
    """
    Manually triggers an independent email bounce / NDR monitoring pass across akash@adople.ai:
    - Works independently of reply detection & Gemini sentiment analysis
    - Matches NDR / bounce notices against outreach recipients
    - Dispatches a Microsoft Teams Bounce Alert Card strictly once per bounced message
    - Updates PostgreSQL & Excel tracking statuses to 'bounced'
    """
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.poll_bounces()


@app.get("/api/outreach/saleshandy-webhook")
def verify_saleshandy_webhook():
    return {"status": "ok"}


@app.post("/api/outreach/saleshandy-webhook")
def receive_saleshandy_webhook(
    payload: Optional[dict] = None,
    x_saleshandy_secret: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """Receives Saleshandy reply webhook events and routes them through existing reply analysis + Teams card."""
    expected_secret = getattr(settings, "SALESHANDY_WEBHOOK_SECRET", "")
    if expected_secret and x_saleshandy_secret != expected_secret:
        raise HTTPException(status_code=401, detail="Invalid Saleshandy webhook secret")
    if not payload:
        return {"status": "ok", "message": "webhook_test_ok"}
    from .services.speaker_outreach_service import SpeakerOutreachService
    svc = SpeakerOutreachService(db=db)
    return svc.handle_saleshandy_webhook(payload)


@app.get("/api/outreach/template")
def get_outreach_templates():
    """
    Returns the current draft template and follow-up template.
    Allows user review and approval before scheduling.
    """
    template_path = os.path.join(os.path.dirname(__file__), "templates", "template.txt")
    followup_path = os.path.join(os.path.dirname(__file__), "templates", "followup_template.txt")
    
    t_content = ""
    f_content = ""
    if os.path.exists(template_path):
        with open(template_path, "r", encoding="utf-8") as f:
            t_content = f.read()
    if os.path.exists(followup_path):
        with open(followup_path, "r", encoding="utf-8") as f:
            f_content = f.read()
            
    return {
        "outreach_template": t_content,
        "followup_template": f_content,
        "template_path": template_path,
        "status": "pending_user_approval"
    }


# ==========================================
# Automated Weekly Outreach & Conference Reporting System (24/7 Isolated Module)
# ==========================================
app.include_router(reporting_router)

# ==========================================
# Outreach Studio UI & Automated Pipeline Router
# ==========================================
from .routers.outreach_studio_router import studio_router
app.include_router(studio_router)








