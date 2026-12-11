import os
import time
import json
import logging
import urllib.request
import urllib.parse
import re
from typing import List, Dict, Any, Optional, Set, Tuple
from datetime import datetime, date

from ..config import settings
from ..models import Conference, Speaker, WeeklyConference, WeeklySpeaker

logger = logging.getLogger(__name__)


def canonicalize_url(url: Optional[str]) -> str:
    """Canonicalize URLs for reliable duplicate detection across platforms."""
    if not url:
        return ""
    u = str(url).strip().lower()
    if u.startswith("https://"):
        u = u[8:]
    elif u.startswith("http://"):
        u = u[7:]
    if u.startswith("www."):
        u = u[4:]
    u = u.split("?")[0].split("#")[0]
    return u.rstrip("/")


def normalize_title(title: Optional[str]) -> str:
    """Normalize conference or speaker title by stripping punctuation and normalizing spaces."""
    if not title:
        return ""
    t = str(title).strip().lower()
    t = re.sub(r'[\',.:;!?"\(\)\-\–—/]', ' ', t)
    return " ".join(t.split())


def _col_num_to_letter(n: int) -> str:
    """Converts 1-based column number to Excel column letters (1 -> A, 23 -> W)."""
    res = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


class OneDriveExcelService:
    """
    Microsoft Graph API Client for Work OneDrive Excel Workbook Integration:
    - Authenticates via Microsoft Graph using client credentials.
    - Resolves drive and item ID for the work OneDrive workbook.
    - Synchronizes genuine conferences into 'tbl_conferences' on 'conferences' sheet.
    - Synchronizes genuine speakers into 'tbl_speakers' on 'speakers' sheet.
    - Enforces strict idempotency and duplicate prevention.
    - Preserves all existing data; never clears tables or deletes rows.
    """

    def __init__(self):
        self.client_id = settings.SHAREPOINT_CLIENT_ID
        self.client_secret = settings.SHAREPOINT_CLIENT_SECRET
        self.tenant_id = settings.SHAREPOINT_TENANT_ID
        self.hostname = settings.CONFERENCE_ONEDRIVE_HOSTNAME
        self.user_name = settings.CONFERENCE_ONEDRIVE_USER
        self.file_name = settings.CONFERENCE_EXCEL_FILE_NAME
        self.conf_ws_name = settings.CONFERENCE_EXCEL_WORKSHEET_NAME
        self.conf_tbl_name = settings.CONFERENCE_EXCEL_TABLE_NAME
        self.spk_ws_name = settings.CONFERENCE_SPEAKERS_WORKSHEET_NAME
        self.spk_tbl_name = settings.CONFERENCE_SPEAKERS_TABLE_NAME

        # Weekly Table & Worksheet Names
        self.weekly_conf_ws_name = getattr(settings, "WEEKLY_CONFERENCE_EXCEL_WORKSHEET_NAME", "weekly_conferences")
        self.weekly_conf_tbl_name = getattr(settings, "WEEKLY_CONFERENCE_EXCEL_TABLE_NAME", "tbl_weekly_conferences")
        self.weekly_spk_ws_name = getattr(settings, "WEEKLY_SPEAKERS_EXCEL_WORKSHEET_NAME", "weekly_speakers")
        self.weekly_spk_tbl_name = getattr(settings, "WEEKLY_SPEAKERS_EXCEL_TABLE_NAME", "tbl_weekly_speakers")
        self.weekly_log_ws_name = getattr(settings, "WEEKLY_SOURCE_LOG_EXCEL_WORKSHEET_NAME", "weekly_source_run_log")
        self.weekly_log_tbl_name = getattr(settings, "WEEKLY_SOURCE_LOG_EXCEL_TABLE_NAME", "tbl_weekly_source_run_log")
        self.weekly_att_ws_name = getattr(settings, "WEEKLY_ATTENDEES_EXCEL_WORKSHEET_NAME", "weekly_attendees")
        self.weekly_att_tbl_name = getattr(settings, "WEEKLY_ATTENDEES_EXCEL_TABLE_NAME", "tbl_weekly_attendees")
        self.weekly_exh_ws_name = getattr(settings, "WEEKLY_EXHIBITOR_WORKSHEET_NAME", "weekly_exhibitors")
        self.weekly_exh_tbl_name = getattr(settings, "WEEKLY_EXHIBITOR_TABLE_NAME", "weekly_exhibitors")
        self.speakers_replies_ws_name = getattr(settings, "SPEAKER_REPLIES_WORKSHEET_NAME", "Speakers Replies")
        self.speakers_replies_tbl_name = getattr(settings, "SPEAKER_REPLIES_TABLE_NAME", "tbl_speakers_replies")
        self.qualified_leads_ws_name = getattr(settings, "QUALIFIED_LEADS_EXCEL_WORKSHEET_NAME", "Qualified Leads")
        self.qualified_leads_tbl_name = getattr(settings, "QUALIFIED_LEADS_EXCEL_TABLE_NAME", "tbl_qualified_leads")
        self.non_qualified_leads_ws_name = getattr(settings, "NON_QUALIFIED_LEADS_EXCEL_WORKSHEET_NAME", "Non -Qualified Leads")
        self.non_qualified_leads_tbl_name = getattr(settings, "NON_QUALIFIED_LEADS_EXCEL_TABLE_NAME", "tbl_non_qualified_leads")

        self.base_url = settings.MICROSOFT_GRAPH_BASE_URL.rstrip("/")

        # In-memory cached session
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0
        self._drive_id: Optional[str] = None
        self._item_id: Optional[str] = None

    def _get_access_token(self) -> str:
        """Acquires a valid Microsoft Graph OAuth2 access token with in-memory caching."""
        now = time.time()
        if self._access_token and now < (self._token_expires_at - 60):
            return self._access_token

        if not self.client_id or not self.client_secret or not self.tenant_id:
            raise ValueError("Microsoft Graph credentials (CLIENT_ID, CLIENT_SECRET, TENANT_ID) are missing from configuration.")

        token_url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
        payload = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": "https://graph.microsoft.com/.default"
        }).encode("utf-8")

        req = urllib.request.Request(token_url, data=payload, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self._access_token = data["access_token"]
                expires_in = int(data.get("expires_in", 3600))
                self._token_expires_at = now + expires_in
                logger.info("Successfully acquired Microsoft Graph access token.")
                return self._access_token
        except urllib.error.HTTPError as e:
            err_msg = e.read().decode("utf-8", errors="ignore")
            logger.error(f"Failed to authenticate with Microsoft Graph (HTTP {e.code}): {err_msg}")
            raise RuntimeError(f"Microsoft Graph authentication failed: {err_msg}")
        except Exception as e:
            logger.error(f"Error requesting Graph token: {e}")
            raise

    def _api_request(
        self,
        method: str,
        endpoint: str,
        body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Makes an authenticated HTTP request to the Microsoft Graph API with retry backoff."""
        url = endpoint if endpoint.startswith("http") else f"{self.base_url}{endpoint}"
        max_retries = 3
        backoff = 1.0

        for attempt in range(max_retries):
            token = self._get_access_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json"
            }

            data_bytes = None
            if body is not None:
                data_bytes = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"

            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    status = resp.status
                    raw = resp.read().decode("utf-8")
                    if not raw:
                        return {"status_code": status}
                    data = json.loads(raw)
                    data["_status_code"] = status
                    return data
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")
                if e.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                    logger.warning(f"Graph API {method} {url} returned HTTP {e.code}. Retrying in {backoff}s...")
                    time.sleep(backoff)
                    backoff *= 2.0
                    continue
                logger.error(f"Graph API {method} {url} error (HTTP {e.code}): {err_body}")
                return {"error": e.code, "message": err_body}
            except Exception as e:
                if attempt < max_retries - 1:
                    logger.warning(f"Graph API {method} {url} error: {e}. Retrying in {backoff}s...")
                    time.sleep(backoff)
                    backoff *= 2.0
                    continue
                logger.error(f"Graph API {method} {url} unexpected exception: {e}")
                return {"error": -1, "message": str(e)}
        return {"error": -1, "message": "Max retries exceeded"}

    def resolve_drive_id(self) -> str:
        """Resolves the user's OneDrive drive ID."""
        if self._drive_id:
            return self._drive_id

        # Derive user email / principal name from username
        # e.g., jeevanandham_adople_ai -> jeevanandham@adople.ai
        upn = self.user_name.replace("_adople_ai", "@adople.ai")
        if "@" not in upn:
            upn = f"{self.user_name}@adople.ai"

        # Try 1: User drive endpoint
        res = self._api_request("GET", f"/users/{upn}/drive")
        if "id" in res:
            self._drive_id = res["id"]
            logger.info(f"Resolved OneDrive drive ID for {upn}: {self._drive_id}")
            return self._drive_id

        # Try 2: SharePoint Personal Site drive endpoint
        site_path = f"/personal/{self.user_name}"
        res2 = self._api_request("GET", f"/sites/{self.hostname}:{site_path}:/drive")
        if "id" in res2:
            self._drive_id = res2["id"]
            logger.info(f"Resolved OneDrive site drive ID for {site_path}: {self._drive_id}")
            return self._drive_id

        raise RuntimeError(f"Unable to resolve OneDrive drive for {self.user_name}. Error: {res}")

    def resolve_item_id(self) -> str:
        """Locates the workbook by file name and caches its drive item ID."""
        if self._item_id:
            return self._item_id

        drive_id = self.resolve_drive_id()

        # 1. Search in drive root
        search_res = self._api_request("GET", f"/drives/{drive_id}/root/search(q='{self.file_name}')")
        if "value" in search_res:
            for item in search_res["value"]:
                if item.get("name") == self.file_name:
                    self._item_id = item.get("id")
                    logger.info(f"Found workbook item ID via search: {self._item_id}")
                    return self._item_id

        # 2. Check root children directly
        root_res = self._api_request("GET", f"/drives/{drive_id}/root/children")
        if "value" in root_res:
            for item in root_res["value"]:
                if item.get("name") == self.file_name:
                    self._item_id = item.get("id")
                    logger.info(f"Found workbook item ID via root children: {self._item_id}")
                    return self._item_id

        raise FileNotFoundError(f"Workbook '{self.file_name}' not found in OneDrive drive '{drive_id}'.")

    def download_workbook_bytes(self) -> bytes:
        """Downloads the current master workbook bytes directly from OneDrive via Microsoft Graph API."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        token = self._get_access_token()
        url = f"{self.base_url}/drives/{drive_id}/items/{item_id}/content"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()

    def test_connection(self) -> Dict[str, Any]:
        """
        Executes a comprehensive read-only connection test.
        Returns metadata, verified worksheets, verified tables, and column headers.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()

        # Item metadata
        item_meta = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}")

        # Worksheets
        ws_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets")
        worksheets = [w.get("name") for w in ws_res.get("value", [])]

        # Tables
        tables_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables")
        tables = [t.get("name") for t in tables_res.get("value", [])]

        # Conference Columns
        conf_cols_res = self._api_request(
            "GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.conf_tbl_name}/columns"
        )
        conf_headers = [c.get("name") for c in conf_cols_res.get("value", [])]

        # Speaker Columns
        spk_cols_res = self._api_request(
            "GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.spk_tbl_name}/columns"
        )
        spk_headers = [c.get("name") for c in spk_cols_res.get("value", [])]

        # Current row counts
        conf_rows_res = self._api_request(
            "GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.conf_tbl_name}/rows"
        )
        conf_row_count = len(conf_rows_res.get("value", []))

        spk_rows_res = self._api_request(
            "GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.spk_tbl_name}/rows"
        )
        spk_row_count = len(spk_rows_res.get("value", []))

        return {
            "status": "connected",
            "drive_id": drive_id,
            "item_id": item_id,
            "file_name": item_meta.get("name"),
            "web_url": item_meta.get("webUrl"),
            "size": item_meta.get("size"),
            "last_modified": item_meta.get("lastModifiedDateTime"),
            "worksheets": worksheets,
            "tables": tables,
            "conferences_table": {
                "name": self.conf_tbl_name,
                "columns": conf_headers,
                "existing_row_count": conf_row_count
            },
            "speakers_table": {
                "name": self.spk_tbl_name,
                "columns": spk_headers,
                "existing_row_count": spk_row_count
            }
        }

    def get_existing_conference_rows_map(self) -> Dict[str, Tuple[int, List[Any]]]:
        """Fetches existing rows map {ConferenceID: (row_index, values)} in tbl_conferences."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.conf_tbl_name}/rows")

        rows_map = {}
        if "value" in res:
            for idx, row in enumerate(res["value"]):
                values = row.get("values", [[]])[0]
                if values and len(values) > 0 and values[0]:
                    conf_id = str(values[0]).strip()
                    row_idx = row.get("index", idx)
                    rows_map[conf_id] = (row_idx, values)
        return rows_map

    def get_existing_speaker_rows_map(self) -> Dict[Tuple[str, str], Tuple[int, List[Any]]]:
        """Fetches existing rows map {(ConferenceID, SpeakerName): (row_index, values)} from tbl_speakers."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.spk_tbl_name}/rows")

        rows_map = {}
        if "value" in res:
            for idx, row in enumerate(res["value"]):
                values = row.get("values", [[]])[0]
                if values and len(values) >= 4:
                    conf_id = str(values[1] or "").strip()
                    spk_name = str(values[3] or "").strip().lower()
                    if conf_id and spk_name:
                        row_idx = row.get("index", idx)
                        rows_map[(conf_id, spk_name)] = (row_idx, values)
        return rows_map

    def sync_conferences(self, conferences: List[Conference]) -> Dict[str, Any]:
        """
        Synchronizes genuine conferences to 'tbl_conferences' in OneDrive Excel.
        Maps fields strictly to existing table columns:
        [ConferenceID, Title, Category, StartDate, EndDate, SpeakersAvailable, Column1,
         Venue, City, Country, Organizer, SourceName, OfficialURL, PublicationDate,
         VerificationStatus, CollectedAt]
        If a record already exists, updates it when new verified info is present.
        """
        if not conferences:
            return {"status": "skipped", "inserted_count": 0, "updated_count": 0, "message": "No conferences provided"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        existing_rows = self.get_existing_conference_rows_map()
        
        # Build comprehensive deduplication sets from existing historical Excel rows
        existing_ids: Set[str] = set()
        existing_titles: Set[str] = set()
        existing_canonical_urls: Set[str] = set()
        existing_title_dates: Set[Tuple[str, str]] = set()
        existing_venue_dates: Set[Tuple[str, str]] = set()

        for cid, (_, vals) in existing_rows.items():
            if cid:
                existing_ids.add(str(cid).strip().lower())
            if len(vals) > 1 and vals[1]:
                t_norm = normalize_title(vals[1])
                if t_norm:
                    existing_titles.add(t_norm)
            if len(vals) > 3 and vals[3]:
                d_str = str(vals[3]).strip()
                if len(vals) > 1 and vals[1]:
                    t_norm = normalize_title(vals[1])
                    if t_norm and d_str:
                        existing_title_dates.add((t_norm, d_str))
                if len(vals) > 7 and vals[7]:
                    v_norm = normalize_title(vals[7])
                    if v_norm and len(v_norm) > 5 and d_str:
                        existing_venue_dates.add((v_norm, d_str))
            if len(vals) > 12 and vals[12]:
                c_url = canonicalize_url(vals[12])
                if c_url and len(c_url) > 10 and not any(gen in c_url for gen in ["allevents.in", "eventbrite.com", "meetup.com", "luma.com"]):
                    existing_canonical_urls.add(c_url)

        rows_to_insert = []
        skipped_count = 0

        for conf in conferences:
            conf_id = conf.conference_id.strip() if conf.conference_id else ""
            if not conf_id:
                skipped_count += 1
                continue

            conf_id_lower = conf_id.lower()
            conf_title_norm = normalize_title(conf.conference_title)
            start_date_str = conf.start_date.isoformat() if conf.start_date else ""
            venue_norm = normalize_title(conf.venue)
            canon_official_url = canonicalize_url(conf.official_conference_url)
            canon_source_url = canonicalize_url(conf.source_url)

            # Strict duplicate checking against all reliable identifiers:
            # 1. Conference ID
            # 2. Normalized Title
            # 3. Canonical Official URL
            # 4. Title + Start Date
            # 5. Venue + Start Date
            is_duplicate = False
            match_reason = ""

            if conf_id_lower in existing_ids:
                is_duplicate = True
                match_reason = f"Conference ID '{conf_id}'"
            elif conf_title_norm and conf_title_norm in existing_titles:
                is_duplicate = True
                match_reason = f"Title '{conf.conference_title}'"
            elif canon_official_url and canon_official_url in existing_canonical_urls:
                is_duplicate = True
                match_reason = f"Canonical URL '{canon_official_url}'"
            elif (conf_title_norm, start_date_str) in existing_title_dates:
                is_duplicate = True
                match_reason = f"Title + Date ({conf_title_norm} on {start_date_str})"
            elif venue_norm and len(venue_norm) > 5 and (venue_norm, start_date_str) in existing_venue_dates:
                is_duplicate = True
                match_reason = f"Venue + Date ({venue_norm} on {start_date_str})"

            if is_duplicate:
                logger.info(f"OneDrive Excel: Retaining existing historical record for '{conf.conference_title}' ({match_reason} already present). Skipping duplicate append.")
                skipped_count += 1
                continue

            # Format fields
            end_date_str = conf.end_date.isoformat() if conf.end_date else ""
            pub_date_str = conf.publication_date.isoformat() if conf.publication_date else ""
            collected_at_str = conf.created_at.isoformat() if conf.created_at else datetime.utcnow().isoformat()

            new_row = [
                conf_id,                                       # 1. ConferenceID
                conf.conference_title or "",                  # 2. Title
                conf.industry_category or "",                 # 3. Category
                start_date_str,                               # 4. StartDate
                end_date_str,                                 # 5. EndDate
                "Yes" if (conf.speakers_available and conf.speakers_available.strip().lower() in ["yes", "true", "1"]) else "No",  # 6. SpeakersAvailable
                conf.description or "",                       # 7. Column1 (Description)
                conf.venue or "",                             # 8. Venue
                conf.city or "",                              # 9. City
                conf.country or "USA",                        # 10. Country
                conf.organizer or "",                         # 11. Organizer
                conf.source_name or "",                       # 12. SourceName
                conf.official_conference_url or "",           # 13. OfficialURL
                pub_date_str,                                 # 14. PublicationDate
                conf.status or "published",                   # 15. VerificationStatus
                collected_at_str                              # 16. CollectedAt
            ]

            rows_to_insert.append(new_row)
            existing_ids.add(conf_id_lower)
            if conf_title_norm:
                existing_titles.add(conf_title_norm)
            if canon_official_url and len(canon_official_url) > 10:
                existing_canonical_urls.add(canon_official_url)
            if conf_title_norm and start_date_str:
                existing_title_dates.add((conf_title_norm, start_date_str))
            if venue_norm and len(venue_norm) > 5 and start_date_str:
                existing_venue_dates.add((venue_norm, start_date_str))

        inserted_count = 0
        if rows_to_insert:
            logger.info(f"OneDrive Excel: Inserting {len(rows_to_insert)} genuinely new conference row(s) into '{self.conf_tbl_name}'...")
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.conf_tbl_name}/rows"
            res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
            if "error" in res:
                logger.error(f"Failed to insert conference rows into OneDrive Excel: {res}")
                return {"status": "error", "error": res, "inserted_count": 0, "skipped_count": skipped_count}
            inserted_count = len(rows_to_insert)

        logger.info(f"✅ OneDrive Excel conferences sync: {inserted_count} appended, {skipped_count} preserved/skipped.")
        return {
            "status": "success",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count
        }

    def sync_speakers(self, speakers: List[Speaker]) -> Dict[str, Any]:
        """
        Synchronizes genuine speakers to 'tbl_speakers' in OneDrive Excel using strict append-only storage.
        Maps fields strictly to existing table columns:
        [SpeakerID, ConferenceID, ConferenceTitle, SpeakerName, JobTitle, Company,
         Email , LinkedInURL, CompanyURL, SpeakerProfileURL, SourceURL, VerifiedStatus, CollectedAt]
        Preserves all historical speaker records without deletion or overwrite.
        """
        if not speakers:
            return {"status": "skipped", "inserted_count": 0, "skipped_count": 0, "message": "No speakers provided"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        existing_rows = self.get_existing_speaker_rows_map()
        
        # Build multi-tier speaker deduplication sets
        existing_keys: Set[Tuple[str, str]] = set()
        existing_title_speakers: Set[Tuple[str, str]] = set()
        existing_linkedin: Set[str] = set()

        for (cid, sname), (_, vals) in existing_rows.items():
            if cid and sname:
                existing_keys.add((str(cid).strip().lower(), str(sname).strip().lower()))
            if len(vals) > 3 and vals[3]:
                spk_n = normalize_title(vals[3])
                if len(vals) > 2 and vals[2]:
                    c_title = normalize_title(vals[2])
                    if c_title and spk_n:
                        existing_title_speakers.add((c_title, spk_n))
                if len(vals) > 6 and vals[6]:
                    li_canon = canonicalize_url(vals[6])
                    if li_canon and "linkedin.com/in/" in li_canon:
                        existing_linkedin.add(li_canon)

        rows_to_insert = []
        skipped_count = 0

        for spk in speakers:
            conf_id = (spk.conference_id or "").strip()
            name = (spk.speaker_name or "").strip()
            if not conf_id or not name:
                skipped_count += 1
                continue

            # Keep ONLY verified speaker records relevant to upcoming conferences.
            # Avoid adding unverified speaker records that are marked as 'needs_review' without email or LinkedIn.
            has_contact = bool(
                (getattr(spk, "professional_email", None) or getattr(spk, "email", None) or "").strip()
                or (getattr(spk, "personal_linkedin_url", None) or getattr(spk, "linkedin_url", None) or "").strip()
            )
            is_verified = (getattr(spk, "verification_status", None) or "").strip().lower() in ("verified", "accept_all")
            if not (has_contact or is_verified):
                skipped_count += 1
                continue

            key = (conf_id.lower(), name.lower())
            name_norm = normalize_title(name)
            title_norm = normalize_title(spk.conference_name)
            li_canon = canonicalize_url(spk.linkedin_url)

            # Check if speaker already exists under this conference ID, conference title, or LinkedIn profile
            is_spk_dup = False
            spk_reason = ""
            if key in existing_keys:
                is_spk_dup = True
                spk_reason = f"Speaker '{name}' for Conference ID '{conf_id}'"
            elif title_norm and name_norm and (title_norm, name_norm) in existing_title_speakers:
                is_spk_dup = True
                spk_reason = f"Speaker '{name}' for Conference Title '{spk.conference_name}'"
            elif li_canon and "linkedin.com/in/" in li_canon and li_canon in existing_linkedin:
                is_spk_dup = True
                spk_reason = f"Speaker LinkedIn '{li_canon}'"

            if is_spk_dup:
                logger.info(f"OneDrive Excel: Retaining existing historical speaker '{name}' ({spk_reason} already present). Skipping duplicate append.")
                skipped_count += 1
                continue

            speaker_id = f"SPK-{spk.id}" if spk.id else f"SPK-{conf_id}-{len(rows_to_insert)+1}"
            company = spk.company_name or spk.company_organization or ""
            job_title = spk.job_role_designation or ""
            
            # Personal LinkedIn URL only: must be valid personal profile, never company page or invent
            raw_li = (spk.linkedin_url or "").strip()
            linkedin = raw_li if ("linkedin.com/in/" in raw_li.lower()) else ""
            
            # Official company URL only: never event ticketing domains (e.g. allevents.in, eventbrite)
            raw_comp_url = (spk.official_company_website_url or "").strip()
            company_url = raw_comp_url if (raw_comp_url and not any(bad in raw_comp_url.lower() for bad in ["allevents.in", "eventbrite.com", "meetup.com", "lu.ma", "10times.com", "ticketmaster.com", "dice.fm"])) else ""
            
            # Ensure ConferenceTitle contains actual conference name, never speaker's name
            conf_title_str = (spk.conference_name or "").strip()
            if not conf_title_str or conf_title_str.lower() == name.lower():
                conf_title_str = f"Conference {conf_id}"
                
            profile_url = spk.source_url or ""
            source_url = spk.source_url or ""
            collected_at_str = spk.created_at.isoformat() if spk.created_at else datetime.utcnow().isoformat()

            spk_email = getattr(spk, 'professional_email', None) or getattr(spk, 'email', None) or ""
            new_row = [
                speaker_id,                  # 1. SpeakerID
                conf_id,                     # 2. ConferenceID
                conf_title_str,              # 3. ConferenceTitle
                name,                        # 4. SpeakerName
                job_title,                   # 5. JobTitle
                company,                     # 6. Company
                spk_email,                   # 7. Email 
                linkedin,                    # 8. LinkedInURL
                company_url,                 # 9. CompanyURL
                profile_url,                 # 10. SpeakerProfileURL
                source_url,                  # 11. SourceURL
                "verified",                  # 12. VerifiedStatus
                collected_at_str             # 13. CollectedAt
            ]

            rows_to_insert.append(new_row)
            existing_keys.add(key)
            if title_norm and name_norm:
                existing_title_speakers.add((title_norm, name_norm))
            if li_canon and "linkedin.com/in/" in li_canon:
                existing_linkedin.add(li_canon)

        inserted_count = 0
        if rows_to_insert:
            logger.info(f"OneDrive Excel: Inserting {len(rows_to_insert)} genuinely new speaker row(s) into '{self.spk_tbl_name}'...")
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.spk_tbl_name}/rows"
            res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
            if "error" in res:
                logger.error(f"Failed to insert speaker rows into OneDrive Excel: {res}")
                return {"status": "error", "error": res, "inserted_count": 0, "skipped_count": skipped_count}
            inserted_count = len(rows_to_insert)

        logger.info(f"✅ OneDrive Excel speakers sync: {inserted_count} appended, {skipped_count} preserved/skipped.")
        return {
            "status": "success",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count
        }

    def sync_all(
        self,
        conferences: List[Conference],
        speakers: List[Speaker]
    ) -> Dict[str, Any]:
        """
        Synchronizes both genuine conferences and speakers to OneDrive Excel using strict append-only semantics.
        Ensures successful save before considering the storage process complete.
        """
        conf_res = self.sync_conferences(conferences)
        if conf_res.get("status") == "error":
            logger.error(f"Failed to append conference rows to OneDrive Excel: {conf_res.get('error')}")
            raise RuntimeError(f"OneDrive Excel conference append failed: {conf_res.get('error')}")

        spk_res = self.sync_speakers(speakers)
        if spk_res.get("status") == "error":
            logger.error(f"Failed to append speaker rows to OneDrive Excel: {spk_res.get('error')}")
            raise RuntimeError(f"OneDrive Excel speaker append failed: {spk_res.get('error')}")

        return {
            "status": "success",
            "conferences": conf_res,
            "speakers": spk_res,
            "timestamp": datetime.utcnow().isoformat()
        }

    # =========================================================================
    # WEEKLY CONFERENCES, SPEAKERS & LOGS INTEGRATION (APPEND-ONLY)
    # =========================================================================

    def get_existing_weekly_conference_rows_map(self) -> Dict[str, Tuple[int, List[Any]]]:
        """Fetches existing rows map {ConferenceID: (row_index, values)} from tbl_weekly_conferences."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_conf_tbl_name}/rows")

        rows_map = {}
        if "value" in res:
            for idx, row in enumerate(res["value"]):
                values = row.get("values", [[]])[0]
                if values and len(values) > 0 and values[0]:
                    conf_id = str(values[0]).strip()
                    row_idx = row.get("index", idx)
                    rows_map[conf_id] = (row_idx, values)
        return rows_map

    def get_existing_weekly_speaker_rows_map(self) -> Dict[Tuple[str, str], Tuple[int, List[Any]]]:
        """Fetches existing rows map {(ConferenceID, SpeakerName): (row_index, values)} from tbl_weekly_speakers."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_spk_tbl_name}/rows")

        rows_map = {}
        if "value" in res:
            for idx, row in enumerate(res["value"]):
                values = row.get("values", [[]])[0]
                if values and len(values) >= 4:
                    conf_id = str(values[1] or "").strip()
                    spk_name = str(values[3] or "").strip().lower()
                    if conf_id and spk_name:
                        row_idx = row.get("index", idx)
                        rows_map[(conf_id, spk_name)] = (row_idx, values)
        return rows_map

    def get_existing_weekly_attendee_rows_map(self) -> Dict[Tuple[str, str], Tuple[int, List[Any]]]:
        """Fetches existing rows map {(ConferenceName, AttendeeName): (row_index, values)} from tbl_weekly_attendees."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_att_tbl_name}/rows")

        rows_map = {}
        if "value" in res:
            for idx, row in enumerate(res["value"]):
                values = row.get("values", [[]])[0]
                if values and len(values) >= 3:
                    conf_name = str(values[0] or "").strip().lower()
                    att_name = str(values[2] or "").strip().lower()
                    if conf_name and att_name:
                        row_idx = row.get("index", idx)
                        rows_map[(conf_name, att_name)] = (row_idx, values)
        return rows_map

    def get_existing_weekly_exhibitor_rows_map(self) -> Dict[Tuple[str, str], Tuple[int, List[Any]]]:
        """Fetches existing rows map {(ConferenceName, CompanyName): (row_index, values)} from weekly_exhibitors table."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_exh_tbl_name}/rows")

        rows_map = {}
        if "value" in res:
            for idx, row in enumerate(res["value"]):
                values = row.get("values", [[]])[0]
                if values and len(values) >= 3:
                    conf_name = str(values[0] or "").strip().lower()
                    comp_name = str(values[2] or "").strip().lower()
                    if conf_name and comp_name:
                        row_idx = row.get("index", idx)
                        rows_map[(conf_name, comp_name)] = (row_idx, values)
        return rows_map

    def update_weekly_speaker_row(self, row_index: int, values: List[Any]) -> Dict[str, Any]:
        """
        Updates an existing weekly speaker row in-place in 'tbl_weekly_speakers' on OneDrive.
        Preserves all row IDs, historical records, and table columns.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_spk_tbl_name}/rows/itemAt(index={row_index})"
        return self._api_request("PATCH", endpoint, body={"values": [values]})

    def update_weekly_attendee_row(self, row_index: int, values: List[Any]) -> Dict[str, Any]:
        """
        Updates an existing weekly attendee row in-place in 'tbl_weekly_attendees' on OneDrive.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_att_tbl_name}/rows/itemAt(index={row_index})"
        return self._api_request("PATCH", endpoint, body={"values": [values]})

    def update_weekly_exhibitor_row(self, row_index: int, values: List[Any]) -> Dict[str, Any]:
        """
        Updates an existing weekly exhibitor row in-place in 'weekly_exhibitors' on OneDrive.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_exh_tbl_name}/rows/itemAt(index={row_index})"
        return self._api_request("PATCH", endpoint, body={"values": [values]})

    def delete_weekly_speaker_row(self, row_index: int) -> Dict[str, Any]:
        """
        Deletes a weekly speaker row at row_index from 'tbl_weekly_speakers' on OneDrive.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_spk_tbl_name}/rows/itemAt(index={row_index})"
        return self._api_request("DELETE", endpoint)

    def update_weekly_conference_speaker_status(self, conference_id: str, new_status: str = "Yes") -> bool:
        """
        Updates the Speaker_Status (index 12) for a given weekly conference in 'tbl_weekly_conferences' on OneDrive.
        Preserves all other fields and row structure.
        """
        existing_rows = self.get_existing_weekly_conference_rows_map()
        target_key = None
        for cid in existing_rows:
            if cid.lower() == conference_id.lower():
                target_key = cid
                break
        if not target_key:
            logger.warning(f"Conference {conference_id} not found in OneDrive tbl_weekly_conferences")
            return False

        row_idx, values = existing_rows[target_key]
        if len(values) > 12:
            updated_values = list(values)
            updated_values[12] = new_status
            drive_id = self.resolve_drive_id()
            item_id = self.resolve_item_id()
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_conf_tbl_name}/rows/itemAt(index={row_idx})"
            res = self._api_request("PATCH", endpoint, body={"values": [updated_values]})
            logger.info(f"Updated OneDrive speaker status for {conference_id} to '{new_status}': {res.get('status_code', 'ok')}")
            return True
        return False

    def sync_weekly_conferences(self, conferences: List[WeeklyConference], run_id: str) -> Dict[str, Any]:
        """
        Appends genuinely new weekly conferences to 'tbl_weekly_conferences' in OneDrive Excel.
        Maps columns strictly to:
        [Conference_ID, Conference_Name, Conference_Start_Date, Conference_End_Date,
         Conference_City, Conference_State, Country, Industry, Official_Event_URL,
         Source_Name, Source_URL, Link_Status, Speaker_Status, Last_Checked_At, Weekly_Run_ID, Column1]
        Preserves all historical rows without deletion, clearing, or overwrite.
        """
        if not conferences:
            return {"status": "skipped", "inserted_count": 0, "skipped_count": 0, "message": "No weekly conferences provided"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        existing_rows = self.get_existing_weekly_conference_rows_map()

        existing_ids = {cid.lower(): cid for cid in existing_rows.keys()}
        existing_titles: Set[str] = set()
        existing_title_dates: Dict[Tuple[str, str], str] = {}
        existing_canonical_urls: Dict[str, str] = {}

        for cid, (_, vals) in existing_rows.items():
            if len(vals) > 1 and vals[1]:
                t = normalize_title(vals[1])
                if t:
                    existing_titles.add(t)
                if len(vals) > 2 and vals[2]:
                    d = str(vals[2]).strip()
                    if t and d:
                        existing_title_dates[(t, d)] = cid
            if len(vals) > 8 and vals[8]:
                canon_u = canonicalize_url(vals[8])
                if canon_u and len(canon_u) > 10:
                    existing_canonical_urls[canon_u] = cid

        rows_to_insert = []
        skipped_count = 0

        for conf in conferences:
            conf_id = (conf.conference_id or "").strip()
            conf_id_lower = conf_id.lower()
            conf_title_norm = normalize_title(conf.conference_name)
            start_date_str = conf.start_date.isoformat() if conf.start_date else ""
            canon_official_url = canonicalize_url(conf.official_event_url)

            # Deduplication check + safe metadata backfill for blank / placeholder city/state
            matched_cid = None
            if conf_id_lower and conf_id_lower in existing_ids:
                matched_cid = existing_ids[conf_id_lower]
            elif conf_title_norm and start_date_str and (conf_title_norm, start_date_str) in existing_title_dates:
                matched_cid = existing_title_dates[(conf_title_norm, start_date_str)]
            elif canon_official_url and len(canon_official_url) > 10 and canon_official_url in existing_canonical_urls:
                matched_cid = existing_canonical_urls[canon_official_url]

            if matched_cid:
                row_idx, vals = existing_rows[matched_cid]
                updated_vals = list(vals)
                changed = False
                cur_city = str(updated_vals[4] if len(updated_vals) > 4 else "").strip()
                cur_state = str(updated_vals[5] if len(updated_vals) > 5 else "").strip()
                cur_ind = str(updated_vals[7] if len(updated_vals) > 7 else "").strip()
                cur_spk = str(updated_vals[12] if len(updated_vals) > 12 else "").strip()
                if len(updated_vals) > 12:
                    if (not cur_city or cur_city.upper() == "USA") and (conf.city or "").strip():
                        updated_vals[4] = conf.city.strip()
                        changed = True
                    if not cur_state and (conf.state or "").strip():
                        updated_vals[5] = conf.state.strip()
                        changed = True
                    if not cur_ind and (conf.industry or "").strip():
                        updated_vals[7] = conf.industry.strip()
                        changed = True
                    if cur_spk.lower() != "yes" and (conf.speaker_status or "").lower() == "yes":
                        updated_vals[12] = "Yes"
                        changed = True
                if changed:
                    try:
                        ep = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_conf_tbl_name}/rows/itemAt(index={row_idx})"
                        self._api_request("PATCH", ep, body={"values": [updated_vals]})
                    except Exception:
                        pass
                logger.info(f"OneDrive Excel: Retaining existing weekly record for '{conf.conference_name}'. Skipping duplicate append.")
                skipped_count += 1
                continue

            end_date_str = conf.end_date.isoformat() if conf.end_date else ""
            last_checked_str = conf.last_checked_at.isoformat() if conf.last_checked_at else datetime.utcnow().isoformat()

            new_row = [
                conf_id,
                conf.conference_name or "",
                start_date_str,
                end_date_str,
                conf.city or "",
                conf.state or "",
                conf.country or "USA",
                conf.industry or "",
                conf.official_event_url or "",
                conf.source_name or "",
                conf.source_url or "",
                conf.link_status or "verified",
                conf.speaker_status or "No",
                last_checked_str,
                run_id or conf.weekly_run_id or "",
                ""  # Column1
            ]

            rows_to_insert.append(new_row)
            existing_ids[conf_id_lower] = conf_id
            if conf_title_norm and start_date_str:
                existing_title_dates[(conf_title_norm, start_date_str)] = conf_id
            if canon_official_url and len(canon_official_url) > 10:
                existing_canonical_urls[canon_official_url] = conf_id

        inserted_count = 0
        if rows_to_insert:
            # Dynamically determine exact table column count to prevent dimension mismatch
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_conf_tbl_name}/columns")
            expected_width = len(cols_res.get("value", [])) if (isinstance(cols_res, dict) and "value" in cols_res) else 20
            for r_idx in range(len(rows_to_insert)):
                while len(rows_to_insert[r_idx]) < expected_width:
                    rows_to_insert[r_idx].append("")
                if len(rows_to_insert[r_idx]) > expected_width:
                    rows_to_insert[r_idx] = rows_to_insert[r_idx][:expected_width]

            logger.info(f"OneDrive Excel: Inserting {len(rows_to_insert)} genuinely new weekly conference row(s) into '{self.weekly_conf_tbl_name}' (width {expected_width})...")
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_conf_tbl_name}/rows"
            res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
            if "error" in res:
                logger.error(f"Failed to insert weekly conference rows into OneDrive Excel: {res}")
                return {"status": "error", "error": res, "inserted_count": 0, "skipped_count": skipped_count}
            inserted_count = len(rows_to_insert)

        logger.info(f"✅ OneDrive Excel weekly conferences sync: {inserted_count} appended, {skipped_count} preserved/skipped.")
        return {
            "status": "success",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count
        }

    def sync_weekly_speakers(self, speakers: List[WeeklySpeaker], run_id: str) -> Dict[str, Any]:
        """
        Appends genuinely new weekly speakers to 'tbl_weekly_speakers' in OneDrive Excel.
        Maps columns strictly to:
        [Speaker_ID, Conference_ID, Conference_Name, Speaker_Name, Job_Title, Company_Name,
         Personal_LinkedIn_URL, LinkedIn_Status, Professional_Email, Email_Source_URL,
         Speaker_Source_URL, Verification_Status, Last_Checked_At, Weekly_Run_ID]
        Preserves all historical speaker records without deletion or overwrite.
        """
        if not speakers:
            return {"status": "skipped", "inserted_count": 0, "skipped_count": 0, "message": "No weekly speakers provided"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        existing_rows = self.get_existing_weekly_speaker_rows_map()

        existing_keys: Set[Tuple[str, str]] = set()
        existing_title_speakers: Set[Tuple[str, str]] = set()
        existing_linkedin: Set[str] = set()

        for (cid, sname), (_, vals) in existing_rows.items():
            if cid and sname:
                existing_keys.add((str(cid).strip().lower(), str(sname).strip().lower()))
            if len(vals) > 3 and vals[3]:
                spk_n = normalize_title(vals[3])
                if len(vals) > 2 and vals[2]:
                    c_title = normalize_title(vals[2])
                    if c_title and spk_n:
                        existing_title_speakers.add((c_title, spk_n))
                if len(vals) > 6 and vals[6]:
                    li_canon = canonicalize_url(vals[6])
                    if li_canon and "linkedin.com/in/" in li_canon:
                        existing_linkedin.add(li_canon)

        rows_to_insert = []
        skipped_count = 0

        for spk in speakers:
            conf_id = (spk.conference_id or "").strip()
            name = (spk.speaker_name or "").strip()
            if not conf_id or not name:
                skipped_count += 1
                continue

            # Keep ONLY verified speaker records relevant to upcoming conferences.
            # Avoid adding unverified speaker records that are marked as 'needs_review' without email or LinkedIn.
            has_contact = bool(
                (getattr(spk, "professional_email", None) or getattr(spk, "email", None) or "").strip()
                or (getattr(spk, "personal_linkedin_url", None) or getattr(spk, "linkedin_url", None) or "").strip()
            )
            is_verified = (getattr(spk, "verification_status", None) or "").strip().lower() in ("verified", "accept_all")
            if not (has_contact or is_verified):
                skipped_count += 1
                continue

            key = (conf_id.lower(), name.lower())
            name_norm = normalize_title(name)
            title_norm = normalize_title(spk.conference_name)
            li_canon = canonicalize_url(spk.personal_linkedin_url)

            is_spk_dup = False
            if key in existing_keys:
                is_spk_dup = True
            elif title_norm and name_norm and (title_norm, name_norm) in existing_title_speakers:
                is_spk_dup = True
            elif li_canon and "linkedin.com/in/" in li_canon and li_canon in existing_linkedin:
                is_spk_dup = True

            if is_spk_dup:
                logger.info(f"OneDrive Excel: Retaining existing weekly speaker '{name}'. Skipping duplicate append.")
                skipped_count += 1
                continue

            speaker_id = spk.speaker_id or f"SPK-{conf_id}-{len(rows_to_insert)+1}"
            last_checked_str = spk.last_checked_at.isoformat() if spk.last_checked_at else datetime.utcnow().isoformat()

            new_row = [
                speaker_id,
                conf_id,
                spk.conference_name or "",
                name,
                spk.job_title or "",
                spk.company_name or "",
                spk.personal_linkedin_url or "",
                spk.linkedin_status or "needs_review",
                spk.professional_email or "",
                spk.email_source_url or "",
                spk.speaker_source_url or "",
                spk.verification_status or "needs_review",
                last_checked_str,
                run_id or spk.weekly_run_id or ""
            ]
            # Ensure new_row matches exact table width (20 columns on OneDrive tbl_weekly_speakers)
            while len(new_row) < 20:
                new_row.append("")

            rows_to_insert.append(new_row)
            existing_keys.add(key)
            if title_norm and name_norm:
                existing_title_speakers.add((title_norm, name_norm))
            if li_canon and "linkedin.com/in/" in li_canon:
                existing_linkedin.add(li_canon)

        inserted_count = 0
        if rows_to_insert:
            # Dynamically determine exact table column count to prevent dimension mismatch
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_spk_tbl_name}/columns")
            expected_width = len(cols_res.get("value", [])) if (isinstance(cols_res, dict) and "value" in cols_res) else 26
            for r_idx in range(len(rows_to_insert)):
                while len(rows_to_insert[r_idx]) < expected_width:
                    rows_to_insert[r_idx].append("")
                if len(rows_to_insert[r_idx]) > expected_width:
                    rows_to_insert[r_idx] = rows_to_insert[r_idx][:expected_width]

            logger.info(f"OneDrive Excel: Inserting {len(rows_to_insert)} genuinely new weekly speaker row(s) into '{self.weekly_spk_tbl_name}' (width {expected_width})...")
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_spk_tbl_name}/rows"
            res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
            if "error" in res:
                logger.error(f"Failed to insert weekly speaker rows into OneDrive Excel: {res}")
                return {"status": "error", "error": res, "inserted_count": 0, "skipped_count": skipped_count}
            inserted_count = len(rows_to_insert)

        logger.info(f"✅ OneDrive Excel weekly speakers sync: {inserted_count} appended, {skipped_count} preserved/skipped.")
        return {
            "status": "success",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count
        }

    def sync_weekly_attendees(
        self,
        attendees: List[Any],
        run_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Appends genuine weekly attendee records to 'tbl_weekly_attendees' in OneDrive Excel.
        Maps columns strictly to:
        ['Conference Name', 'Conference Date', 'Attendee Name', 'Job Title', 'Company',
         'Professional Email', 'LinkedIn URL', 'Source URL', 'Collection Date']
        Prevents duplicates. Preserves all existing records.
        """
        if not attendees:
            return {"status": "skipped", "inserted_count": 0, "skipped_count": 0, "message": "No weekly attendees provided"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()

        existing_rows_map = self.get_existing_weekly_attendee_rows_map()
        existing_keys = set(existing_rows_map.keys())

        rows_to_insert = []
        skipped_count = 0

        for att in attendees:
            conf_name = (att.conference_name if hasattr(att, "conference_name") else att.get("conference_name", "") or "").strip()
            name = (att.attendee_name if hasattr(att, "attendee_name") else att.get("attendee_name", "") or "").strip()
            if not conf_name or not name:
                skipped_count += 1
                continue

            key = (conf_name.lower(), name.lower())
            if key in existing_keys:
                skipped_count += 1
                continue

            conf_date_str = ""
            if hasattr(att, "conference_date") and att.conference_date:
                conf_date_str = att.conference_date.isoformat() if hasattr(att.conference_date, "isoformat") else str(att.conference_date)
            elif isinstance(att, dict) and att.get("conference_date"):
                conf_date_str = str(att["conference_date"])

            coll_date_str = ""
            if hasattr(att, "collection_date") and att.collection_date:
                coll_date_str = att.collection_date.isoformat() if hasattr(att.collection_date, "isoformat") else str(att.collection_date)
            elif isinstance(att, dict) and att.get("collection_date"):
                coll_date_str = str(att["collection_date"])
            else:
                coll_date_str = date.today().isoformat()

            new_row = [
                conf_name,
                conf_date_str,
                name,
                (att.job_title if hasattr(att, "job_title") else att.get("job_title", "")) or "",
                (att.company_name if hasattr(att, "company_name") else att.get("company_name", "")) or "",
                (att.professional_email if hasattr(att, "professional_email") else att.get("professional_email", "")) or "",
                (att.personal_linkedin_url if hasattr(att, "personal_linkedin_url") else att.get("personal_linkedin_url", "")) or "",
                (att.source_url if hasattr(att, "source_url") else att.get("source_url", "")) or "",
                coll_date_str,
                (att.email_status if hasattr(att, "email_status") else att.get("email_status", "Not Found")) or "Not Found"
            ]
            rows_to_insert.append(new_row)
            existing_keys.add(key)

        inserted_count = 0
        if rows_to_insert:
            # Dynamically determine exact table column count to prevent dimension mismatch
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_att_tbl_name}/columns")
            expected_width = len(cols_res.get("value", [])) if (isinstance(cols_res, dict) and "value" in cols_res) else 16
            for r_idx in range(len(rows_to_insert)):
                while len(rows_to_insert[r_idx]) < expected_width:
                    rows_to_insert[r_idx].append("")
                if len(rows_to_insert[r_idx]) > expected_width:
                    rows_to_insert[r_idx] = rows_to_insert[r_idx][:expected_width]

            logger.info(f"OneDrive Excel: Inserting {len(rows_to_insert)} weekly attendee row(s) into '{self.weekly_att_tbl_name}' (width {expected_width})...")
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_att_tbl_name}/rows"
            res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
            if "error" in res:
                logger.error(f"Failed to insert weekly attendee rows into OneDrive Excel: {res}")
                return {"status": "error", "error": res, "inserted_count": 0, "skipped_count": skipped_count}
            inserted_count = len(rows_to_insert)

        logger.info(f"✅ OneDrive Excel weekly attendees sync: {inserted_count} appended, {skipped_count} skipped/duplicate.")
        return {
            "status": "success",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count
        }

    def sync_weekly_exhibitors(
        self,
        exhibitors: List[Any],
        run_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Appends genuine weekly exhibitor records to 'weekly_exhibitors' table in OneDrive Excel.
        Maps columns strictly to the 14 columns:
        ['Conference Name', 'Conference Date', 'Exhibitor Company Name', 'Company Website',
         'Exhibitor Category / Industry', 'Company Description', 'Exhibitor Booth Number',
         'Contact Person', 'Contact Person Designation', 'Professional Email',
         'LinkedIn Company URL', 'Contact Person LinkedIn URL', 'Source URL', 'Collection Date']
        Prevents duplicates using (Conference Name, Exhibitor Company Name). Preserves all existing records.
        """
        if not exhibitors:
            return {"status": "skipped", "inserted_count": 0, "skipped_count": 0, "message": "No weekly exhibitors provided"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()

        existing_rows_map = self.get_existing_weekly_exhibitor_rows_map()
        existing_keys = set(existing_rows_map.keys())

        rows_to_insert = []
        skipped_count = 0

        for exh in exhibitors:
            conf_name = (exh.conference_name if hasattr(exh, "conference_name") else exh.get("conference_name", "") or "").strip()
            comp_name = (exh.company_name if hasattr(exh, "company_name") else exh.get("company_name", "") or "").strip()
            if not conf_name or not comp_name:
                skipped_count += 1
                continue

            key = (conf_name.lower(), comp_name.lower())
            if key in existing_keys:
                skipped_count += 1
                continue

            conf_date_str = ""
            if hasattr(exh, "conference_date") and exh.conference_date:
                conf_date_str = exh.conference_date.isoformat() if hasattr(exh.conference_date, "isoformat") else str(exh.conference_date)
            elif isinstance(exh, dict) and exh.get("conference_date"):
                conf_date_str = str(exh["conference_date"])

            coll_date_str = ""
            if hasattr(exh, "collection_date") and exh.collection_date:
                coll_date_str = exh.collection_date.isoformat() if hasattr(exh.collection_date, "isoformat") else str(exh.collection_date)
            elif isinstance(exh, dict) and exh.get("collection_date"):
                coll_date_str = str(exh["collection_date"])
            else:
                coll_date_str = date.today().isoformat()

            new_row = [
                conf_name,
                conf_date_str,
                comp_name,
                (exh.company_website if hasattr(exh, "company_website") else exh.get("company_website", "")) or "",
                (exh.category_industry if hasattr(exh, "category_industry") else exh.get("category_industry", "")) or "",
                (exh.company_description if hasattr(exh, "company_description") else exh.get("company_description", "")) or "",
                (exh.booth_number if hasattr(exh, "booth_number") else exh.get("booth_number", "")) or "",
                (exh.contact_person if hasattr(exh, "contact_person") else exh.get("contact_person", "")) or "",
                (exh.contact_designation if hasattr(exh, "contact_designation") else exh.get("contact_designation", "")) or "",
                (exh.professional_email if hasattr(exh, "professional_email") else exh.get("professional_email", "")) or "",
                (exh.company_linkedin_url if hasattr(exh, "company_linkedin_url") else exh.get("company_linkedin_url", "")) or "",
                (exh.contact_person_linkedin_url if hasattr(exh, "contact_person_linkedin_url") else exh.get("contact_person_linkedin_url", "")) or "",
                (exh.source_url if hasattr(exh, "source_url") else exh.get("source_url", "")) or "",
                coll_date_str,
                (exh.email_status if hasattr(exh, "email_status") else exh.get("email_status", "Not Found")) or "Not Found"
            ]
            rows_to_insert.append(new_row)
            existing_keys.add(key)

        inserted_count = 0
        if rows_to_insert:
            # Dynamically determine exact table column count to prevent dimension mismatch
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_exh_tbl_name}/columns")
            expected_width = len(cols_res.get("value", [])) if (isinstance(cols_res, dict) and "value" in cols_res) else 21
            for r_idx in range(len(rows_to_insert)):
                while len(rows_to_insert[r_idx]) < expected_width:
                    rows_to_insert[r_idx].append("")
                if len(rows_to_insert[r_idx]) > expected_width:
                    rows_to_insert[r_idx] = rows_to_insert[r_idx][:expected_width]

            logger.info(f"OneDrive Excel: Inserting {len(rows_to_insert)} weekly exhibitor row(s) into '{self.weekly_exh_tbl_name}' (width {expected_width})...")
            endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_exh_tbl_name}/rows"
            res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
            if "error" in res:
                logger.error(f"Failed to insert weekly exhibitor rows into OneDrive Excel: {res}")
                return {"status": "error", "error": res, "inserted_count": 0, "skipped_count": skipped_count}
            inserted_count = len(rows_to_insert)

        logger.info(f"✅ OneDrive Excel weekly exhibitors sync: {inserted_count} appended, {skipped_count} skipped/duplicate.")
        return {
            "status": "success",
            "inserted_count": inserted_count,
            "skipped_count": skipped_count
        }

    def append_weekly_source_logs(self, logs: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Appends source run logs to 'tbl_weekly_source_run_log' in OneDrive Excel.
        Maps columns strictly to:
        [Run_ID, Run_Date, Source_Name, Source_Status, Pages_Checked,
         Conferences_Found, Conferences_Accepted, Speakers_Found, Error_Details, Duration_Seconds]
        """
        if not logs:
            return {"status": "skipped", "inserted_count": 0}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()

        rows_to_insert = []
        for l in logs:
            def _val(obj, key, default=""):
                if isinstance(obj, dict):
                    return obj.get(key, default)
                return getattr(obj, key, default)

            rows_to_insert.append([
                _val(l, "run_id", ""),
                str(_val(l, "run_date", "")),
                _val(l, "source_name", ""),
                _val(l, "source_status", "success"),
                int(_val(l, "pages_checked", 1) or 1),
                int(_val(l, "conferences_found", 0) or 0),
                int(_val(l, "conferences_accepted", 0) or 0),
                int(_val(l, "speakers_found", 0) or 0),
                str(_val(l, "error_details", "") or ""),
                round(float(_val(l, "duration_seconds", 0.0) or 0.0), 2)
            ])

        cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_log_tbl_name}/columns")
        expected_width = len(cols_res.get("value", [])) if (isinstance(cols_res, dict) and "value" in cols_res) else 10
        for r_idx in range(len(rows_to_insert)):
            while len(rows_to_insert[r_idx]) < expected_width:
                rows_to_insert[r_idx].append("")
            if len(rows_to_insert[r_idx]) > expected_width:
                rows_to_insert[r_idx] = rows_to_insert[r_idx][:expected_width]

        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.weekly_log_tbl_name}/rows"
        res = self._api_request("POST", endpoint, body={"values": rows_to_insert})
        if "error" in res:
            logger.error(f"Failed to insert weekly source run logs into OneDrive Excel: {res}")
            return {"status": "error", "error": res, "inserted_count": 0}

        logger.info(f"✅ OneDrive Excel weekly source run logs: {len(rows_to_insert)} row(s) appended.")
        return {"status": "success", "inserted_count": len(rows_to_insert)}

    def sync_all_weekly(
        self,
        conferences: List[WeeklyConference],
        speakers: List[WeeklySpeaker],
        logs: List[Dict[str, Any]],
        run_id: str
    ) -> Dict[str, Any]:
        """
        Synchronizes weekly conferences, speakers, and source run logs to OneDrive Excel.
        Strict append-only. Fails entire process if Excel storage encounters an error.
        """
        conf_res = self.sync_weekly_conferences(conferences, run_id=run_id)
        if conf_res.get("status") == "error":
            raise RuntimeError(f"OneDrive Excel weekly conference append failed: {conf_res.get('error')}")

        spk_res = self.sync_weekly_speakers(speakers, run_id=run_id)
        if spk_res.get("status") == "error":
            raise RuntimeError(f"OneDrive Excel weekly speaker append failed: {spk_res.get('error')}")

        log_res = self.append_weekly_source_logs(logs)
        if log_res.get("status") == "error":
            raise RuntimeError(f"OneDrive Excel weekly source log append failed: {log_res.get('error')}")

        return {
            "status": "success",
            "conferences": conf_res,
            "speakers": spk_res,
            "logs": log_res,
            "timestamp": datetime.utcnow().isoformat()
        }

    def ensure_speakers_replies_table_exists(self) -> Dict[str, Any]:
        """
        Ensures worksheet 'Speakers Replies' and table 'tbl_speakers_replies' exist in OneDrive Excel.
        If it already exists, does not recreate or clear it.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()

        # Check existing worksheets
        ws_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets")
        existing_worksheets = [w.get("name") for w in ws_res.get("value", [])]

        if self.speakers_replies_ws_name not in existing_worksheets:
            logger.info(f"Creating OneDrive worksheet '{self.speakers_replies_ws_name}'...")
            add_ws = self._api_request(
                "POST",
                f"/drives/{drive_id}/items/{item_id}/workbook/worksheets/add",
                body={"name": self.speakers_replies_ws_name}
            )
            if "error" in add_ws:
                logger.error(f"Failed to create worksheet '{self.speakers_replies_ws_name}': {add_ws}")

        # Check existing tables
        tbl_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables")
        existing_tables = [t.get("name") for t in tbl_res.get("value", [])]

        headers = [
            "spekers_id", "Conference_ID", "Conference_Name", "Speaker_Name", "Job_Title",
            "Company_Name", "Personal_LinkedIn_URL", "LinkedIn_Status", "Professional_Email",
            "Email_Source_URL", "Speaker_Source_URL", "Verification_Status", "Last_Checked_At",
            "Weekly_Run_ID", "outreach status ", "reply status", "reply sentiment ",
            "received reply", "send message", "thread id", "Reply_Received_At", "Message_ID"
        ]

        if self.speakers_replies_tbl_name not in existing_tables:
            logger.info(f"Creating OneDrive table '{self.speakers_replies_tbl_name}'...")
            range_addr = "A1:V1"
            self._api_request(
                "PATCH",
                f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{self.speakers_replies_ws_name}')/range(address='{range_addr}')",
                body={"values": [headers]}
            )
            add_tbl = self._api_request(
                "POST",
                f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{self.speakers_replies_ws_name}')/tables/add",
                body={"address": range_addr, "hasHeaders": True}
            )
            created_id = add_tbl.get("id")
            if created_id:
                self._api_request(
                    "PATCH",
                    f"/drives/{drive_id}/items/{item_id}/workbook/tables/{created_id}",
                    body={"name": self.speakers_replies_tbl_name}
                )
        else:
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.speakers_replies_tbl_name}/columns")
            existing_cols = [c.get("name") for c in cols_res.get("value", [])]
            for h in headers:
                if h not in existing_cols:
                    logger.info(f"Adding missing column '{h}' to OneDrive table '{self.speakers_replies_tbl_name}'...")
                    self._api_request(
                        "POST",
                        f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.speakers_replies_tbl_name}/columns",
                        body={"name": h}
                    )

        return {"status": "ready", "worksheet": self.speakers_replies_ws_name, "table": self.speakers_replies_tbl_name}

    def get_existing_speakers_replies_message_ids(self) -> Set[str]:
        """Fetches set of existing Outlook Message IDs stored in tbl_speakers_replies."""
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.speakers_replies_tbl_name}/rows")
        existing_msg_ids = set()
        if "value" in res:
            for row in res["value"]:
                vals = row.get("values", [[]])[0]
                if vals and len(vals) >= 22:
                    mid = str(vals[21] or "").strip()
                    if mid:
                        existing_msg_ids.add(mid)
        return existing_msg_ids

    def append_speaker_reply(self, row_values: List[Any]) -> Dict[str, Any]:
        """
        Appends a separate reply record into 'tbl_speakers_replies' in OneDrive Excel.
        Does NOT touch or modify 'Weekly Speakers' (tbl_weekly_speakers).
        """
        if not getattr(settings, "SPEAKER_REPLIES_ENABLED", True):
            return {"status": "disabled", "message": "SPEAKER_REPLIES_ENABLED is false"}

        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()

        msg_id = str(row_values[21] or "").strip() if len(row_values) > 21 else ""
        if getattr(settings, "SPEAKER_REPLIES_PREVENT_DUPLICATES", True) and msg_id:
            existing_ids = self.get_existing_speakers_replies_message_ids()
            if msg_id in existing_ids:
                logger.info(f"OneDrive tbl_speakers_replies: Message ID '{msg_id}' already exists. Skipping duplicate append.")
                return {"status": "skipped", "reason": "duplicate_message_id", "message_id": msg_id}

        cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.speakers_replies_tbl_name}/columns")
        expected_col_count = len(cols_res.get("value", [])) or 22
        padded_row = list(row_values)
        while len(padded_row) < expected_col_count:
            padded_row.append("")
        if len(padded_row) > expected_col_count:
            padded_row = padded_row[:expected_col_count]

        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.speakers_replies_tbl_name}/rows"
        res = self._api_request("POST", endpoint, body={"values": [padded_row]})
        if "error" in res:
            logger.error(f"Failed to append reply row to OneDrive tbl_speakers_replies: {res}")
            return {"status": "error", "error": res}

        logger.info(f"✅ OneDrive Excel: Successfully appended new reply row to '{self.speakers_replies_tbl_name}'.")
        return {"status": "success", "inserted": 1}

    def get_verified_data_table_info(self) -> Tuple[List[str], Dict[str, int], List[Dict[str, Any]]]:
        """
        Retrieves column names, column index map, and all row entries from 'tbl_verified_data' on OneDrive.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/tbl_verified_data/columns")
        col_names = [c["name"] for c in cols_res.get("value", [])]
        col_map = {name.lower().replace(" ", "").replace("_", "").replace("/", ""): idx for idx, name in enumerate(col_names)}

        rows_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/tbl_verified_data/rows")
        raw_rows = rows_res.get("value", [])

        parsed_rows = []
        for idx, r in enumerate(raw_rows):
            vals = r.get("values", [[]])[0]
            while len(vals) < len(col_names):
                vals.append("")
            parsed_rows.append({
                "row_index": idx,
                "values": vals
            })

        return col_names, col_map, parsed_rows

    def update_verified_data_row(self, row_index: int, values: List[Any]) -> Dict[str, Any]:
        """
        Updates a row in 'tbl_verified_data' on OneDrive in-place.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        endpoint = f"/drives/{drive_id}/items/{item_id}/workbook/tables/tbl_verified_data/rows/itemAt(index={row_index})"
        return self._api_request("PATCH", endpoint, body={"values": [values]})

    def update_verified_data_contact(
        self,
        email: str,
        updates: Dict[str, Any],
        thread_id: Optional[str] = None,
        category: Optional[str] = None
    ) -> bool:
        """
        Finds row in 'tbl_verified_data' matching email or thread_id across Speaker, Attendee,
        or Exhibitor columns, applies updates to that category's columns, and patches OneDrive in-place.
        """
        try:
            col_names, col_map, rows = self.get_verified_data_table_info()

            clean_email = (email or "").strip().lower()
            clean_thread = (thread_id or "").strip()

            target_row = None
            detected_category = category

            # Category-specific email and thread column mappings
            cat_checks = [
                ("Speaker", col_map.get("speakerprofessionalemail"), col_map.get("speakerthreadid")),
                ("Attendee", col_map.get("attendeeprofessionalemail"), col_map.get("attendeethreadid")),
                ("Exhibitor", col_map.get("exhibitorprofessionalemail"), col_map.get("exhibitorthreadid")),
                ("Speaker", col_map.get("professionalemail"), col_map.get("threadid"))  # fallback
            ]

            for r in rows:
                vals = r["values"]
                for cat, em_idx, th_idx in cat_checks:
                    if em_idx is not None and len(vals) > em_idx:
                        r_em = str(vals[em_idx] or "").strip().lower()
                        if clean_email and r_em == clean_email:
                            target_row = r
                            detected_category = detected_category or cat
                            break
                    if th_idx is not None and len(vals) > th_idx:
                        r_th = str(vals[th_idx] or "").strip()
                        if clean_thread and r_th == clean_thread:
                            target_row = r
                            detected_category = detected_category or cat
                            break
                if target_row:
                    break

            if not target_row:
                return False

            detected_category = detected_category or "Speaker"
            updated_vals = list(target_row["values"])

            for field, val in updates.items():
                f_clean = field.strip()
                # Try exact match first
                f_key = f_clean.lower().replace(" ", "").replace("_", "").replace("/", "")
                f_idx = col_map.get(f_key)

                # If not found, try prefixing with detected category
                if f_idx is None:
                    cat_field = f"{detected_category} {f_clean}"
                    f_key_cat = cat_field.lower().replace(" ", "").replace("_", "").replace("/", "")
                    f_idx = col_map.get(f_key_cat)

                # Handle variations like replay_status -> reply_status
                if f_idx is None and "replay" in f_key:
                    f_key_alt = f_key.replace("replay", "reply")
                    f_idx = col_map.get(f_key_alt) or col_map.get(f"{detected_category.lower()}{f_key_alt}")

                if f_idx is not None and f_idx < len(updated_vals):
                    updated_vals[f_idx] = val

            res = self.update_verified_data_row(target_row["row_index"], updated_vals)
            return "error" not in res
        except Exception as e:
            logger.error(f"Error updating verified data contact in OneDrive: {e}")
            return False

    def get_qualified_leads_table_info(self) -> Tuple[List[str], Dict[str, int], List[Dict[str, Any]]]:
        """
        Retrieves column names, column index map, and all row entries from 'tbl_qualified_leads' or 'Qualified Leads' on OneDrive.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        # Try reading table first
        try:
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.qualified_leads_tbl_name}/columns")
            if "error" not in cols_res and "value" in cols_res:
                col_names = [c["name"] for c in cols_res.get("value", [])]
                col_map = {name.lower().replace(" ", "").replace("_", "").replace("/", ""): idx for idx, name in enumerate(col_names)}
                rows_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.qualified_leads_tbl_name}/rows")
                raw_rows = rows_res.get("value", [])
                parsed_rows = []
                for idx, r in enumerate(raw_rows):
                    vals = r.get("values", [[]])[0]
                    while len(vals) < len(col_names):
                        vals.append("")
                    parsed_rows.append({"row_index": idx, "values": vals})
                if parsed_rows:
                    return col_names, col_map, parsed_rows
        except Exception as e:
            logger.debug(f"Note reading OneDrive table {self.qualified_leads_tbl_name}: {e}")

        # Fallback to worksheet usedRange
        try:
            ws_encoded = urllib.parse.quote(self.qualified_leads_ws_name)
            used_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{ws_encoded}')/usedRange")
            vals_matrix = used_res.get("values", [])
            if len(vals_matrix) > 1:
                col_names = [str(c) for c in vals_matrix[0]]
                col_map = {name.lower().replace(" ", "").replace("_", "").replace("/", ""): idx for idx, name in enumerate(col_names)}
                parsed_rows = []
                for idx, row in enumerate(vals_matrix[1:]):
                    while len(row) < len(col_names):
                        row.append("")
                    parsed_rows.append({"row_index": idx, "values": row})
                return col_names, col_map, parsed_rows
        except Exception as e:
            logger.debug(f"Note reading OneDrive worksheet {self.qualified_leads_ws_name}: {e}")

        return [], {}, []

    def update_qualified_leads_row(self, row_index: int, values: List[Any]) -> Dict[str, Any]:
        """
        Updates a row in 'tbl_qualified_leads' or worksheet 'Qualified Leads' on OneDrive in-place.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("PATCH", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.qualified_leads_tbl_name}/rows/itemAt(index={row_index})", body={"values": [values]})
        if "error" not in res:
            return res
        excel_row = row_index + 2
        col_letter = _col_num_to_letter(max(len(values), 1))
        ws_encoded = urllib.parse.quote(self.qualified_leads_ws_name)
        return self._api_request("PATCH", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{ws_encoded}')/range(address='A{excel_row}:{col_letter}{excel_row}')", body={"values": [values]})

    def update_qualified_leads_contact(
        self,
        email: str,
        updates: Dict[str, Any],
        thread_id: Optional[str] = None
    ) -> bool:
        """
        Updates a lead's outreach tracking fields in 'Qualified Leads' sheet / table on OneDrive.
        """
        try:
            col_names, col_map, rows = self.get_qualified_leads_table_info()
            if not rows:
                return False

            clean_email = (email or "").strip().lower()
            clean_thread = (thread_id or "").strip()

            target_row = None
            em_idx = col_map.get("professionalemail") or col_map.get("email")
            th_idx = col_map.get("threadid")

            for r in rows:
                vals = r["values"]
                if em_idx is not None and len(vals) > em_idx:
                    r_em = str(vals[em_idx] or "").strip().lower()
                    if clean_email and r_em == clean_email:
                        target_row = r
                        break
                if th_idx is not None and len(vals) > th_idx:
                    r_th = str(vals[th_idx] or "").strip()
                    if clean_thread and r_th == clean_thread:
                        target_row = r
                        break

            if not target_row:
                return False

            updated_vals = list(target_row["values"])
            for field, val in updates.items():
                f_clean = field.strip()
                f_key = f_clean.lower().replace(" ", "").replace("_", "").replace("/", "")
                f_idx = col_map.get(f_key)
                if f_idx is None and "replay" in f_key:
                    f_idx = col_map.get(f_key.replace("replay", "reply"))
                if f_idx is not None and f_idx < len(updated_vals):
                    updated_vals[f_idx] = val

            res = self.update_qualified_leads_row(target_row["row_index"], updated_vals)
            return "error" not in res
        except Exception as e:
            logger.error(f"Error updating Qualified Leads contact in OneDrive: {e}")
            return False

    def get_non_qualified_leads_table_info(self) -> Tuple[List[str], Dict[str, int], List[Dict[str, Any]]]:
        """
        Retrieves column names, column index map, and all row entries from 'tbl_non_qualified_leads' or 'Non -Qualified Leads' on OneDrive.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        try:
            cols_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.non_qualified_leads_tbl_name}/columns")
            if "error" not in cols_res and "value" in cols_res:
                col_names = [c["name"] for c in cols_res.get("value", [])]
                col_map = {name.lower().replace(" ", "").replace("_", "").replace("/", ""): idx for idx, name in enumerate(col_names)}
                rows_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.non_qualified_leads_tbl_name}/rows")
                raw_rows = rows_res.get("value", [])
                parsed_rows = []
                for idx, r in enumerate(raw_rows):
                    vals = r.get("values", [[]])[0]
                    while len(vals) < len(col_names):
                        vals.append("")
                    parsed_rows.append({"row_index": idx, "values": vals})
                if parsed_rows:
                    return col_names, col_map, parsed_rows
        except Exception as e:
            logger.debug(f"Note reading OneDrive table {self.non_qualified_leads_tbl_name}: {e}")

        for ws_candidate in [self.non_qualified_leads_ws_name, "Non -Qualified Leads", "Non-Qualified Leads", "Disqualified Leads"]:
            try:
                ws_encoded = urllib.parse.quote(ws_candidate)
                used_res = self._api_request("GET", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{ws_encoded}')/usedRange")
                vals_matrix = used_res.get("values", [])
                if len(vals_matrix) > 1:
                    col_names = [str(c) for c in vals_matrix[0]]
                    col_map = {name.lower().replace(" ", "").replace("_", "").replace("/", ""): idx for idx, name in enumerate(col_names)}
                    parsed_rows = []
                    for idx, row in enumerate(vals_matrix[1:]):
                        while len(row) < len(col_names):
                            row.append("")
                        parsed_rows.append({"row_index": idx, "values": row})
                    return col_names, col_map, parsed_rows
            except Exception:
                pass

        return [], {}, []

    def update_non_qualified_leads_row(self, row_index: int, values: List[Any]) -> Dict[str, Any]:
        """
        Updates a row in 'tbl_non_qualified_leads' or worksheet 'Non -Qualified Leads' on OneDrive in-place.
        """
        drive_id = self.resolve_drive_id()
        item_id = self.resolve_item_id()
        res = self._api_request("PATCH", f"/drives/{drive_id}/items/{item_id}/workbook/tables/{self.non_qualified_leads_tbl_name}/rows/itemAt(index={row_index})", body={"values": [values]})
        if "error" not in res:
            return res
        excel_row = row_index + 2
        col_letter = _col_num_to_letter(max(len(values), 1))
        ws_encoded = urllib.parse.quote(self.non_qualified_leads_ws_name)
        return self._api_request("PATCH", f"/drives/{drive_id}/items/{item_id}/workbook/worksheets('{ws_encoded}')/range(address='A{excel_row}:{col_letter}{excel_row}')", body={"values": [values]})

    def update_non_qualified_leads_contact(
        self,
        email: str,
        updates: Dict[str, Any],
        thread_id: Optional[str] = None
    ) -> bool:
        """
        Updates a lead's outreach tracking fields in 'Non -Qualified Leads' sheet / table on OneDrive.
        """
        try:
            col_names, col_map, rows = self.get_non_qualified_leads_table_info()
            if not rows:
                return False

            clean_email = (email or "").strip().lower()
            clean_thread = (thread_id or "").strip()

            target_row = None
            em_idx = col_map.get("professionalemail") or col_map.get("email")
            th_idx = col_map.get("threadid")

            for r in rows:
                vals = r["values"]
                if em_idx is not None and len(vals) > em_idx:
                    r_em = str(vals[em_idx] or "").strip().lower()
                    if clean_email and r_em == clean_email:
                        target_row = r
                        break
                if th_idx is not None and len(vals) > th_idx:
                    r_th = str(vals[th_idx] or "").strip()
                    if clean_thread and r_th == clean_thread:
                        target_row = r
                        break

            if not target_row:
                return False

            updated_vals = list(target_row["values"])
            for field, val in updates.items():
                f_clean = field.strip()
                f_key = f_clean.lower().replace(" ", "").replace("_", "").replace("/", "")
                f_idx = col_map.get(f_key)
                if f_idx is None and "replay" in f_key:
                    f_idx = col_map.get(f_key.replace("replay", "reply"))
                if f_idx is not None and f_idx < len(updated_vals):
                    updated_vals[f_idx] = val

            res = self.update_non_qualified_leads_row(target_row["row_index"], updated_vals)
            return "error" not in res
        except Exception as e:
            logger.error(f"Error updating Non-Qualified Leads contact in OneDrive: {e}")
            return False
