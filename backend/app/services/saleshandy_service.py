import logging
from typing import Any, Dict, List, Optional, Tuple
import requests

from ..config import settings

logger = logging.getLogger("saleshandy_service")


class SaleshandyClient:
    """Client for enrolling qualified leads into a Saleshandy sequence and fetching thread details."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        sequence_id: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        self.api_key = (api_key or getattr(settings, "SALESHANDY_API_KEY", "") or "").strip()
        self.sequence_id = (sequence_id or getattr(settings, "SALESHANDY_SEQUENCE_ID", "") or "").strip()
        self.base_url = (base_url or getattr(settings, "SALESHANDY_API_BASE_URL", "https://open-api.saleshandy.com")).rstrip("/")

    def is_configured(self) -> bool:
        return bool(self.api_key and self.sequence_id)

    def _headers(self) -> Dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _get_first_step_id(self, seq_id: str) -> str:
        """Fetches the first stepId of a Saleshandy sequence."""
        if not hasattr(self, "_cached_step_ids"):
            self._cached_step_ids: Dict[str, str] = {}
        if seq_id in self._cached_step_ids:
            return self._cached_step_ids[seq_id]
        try:
            resp = requests.get(f"{self.base_url}/v1/sequences/{seq_id}", headers=self._headers(), timeout=20)
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                payload = data.get("payload") or data.get("data") or data
                steps = payload.get("steps") or []
                if steps and isinstance(steps[0], dict) and steps[0].get("id"):
                    self._cached_step_ids[seq_id] = str(steps[0]["id"])
                    return self._cached_step_ids[seq_id]
        except Exception as e:
            logger.warning(f"Could not fetch stepId for sequence {seq_id}: {e}")
        return seq_id

    def enroll_prospect(
        self,
        to_email: str,
        subject: str,
        body: str,
        first_name: str = "",
        last_name: str = "",
        company: str = "",
        conference_name: str = "",
        sequence_id: Optional[str] = None,
    ) -> Tuple[str, str]:
        """
        Enrolls a single prospect into the configured Saleshandy sequence via /v1/prospects/import-with-field-name.
        Returns (request_or_prospect_id, thread_or_sequence_id).
        """
        seq_id = (sequence_id or self.sequence_id or "").strip()
        if not self.api_key or not seq_id:
            raise RuntimeError("Saleshandy API key or Sequence ID is not configured.")

        step_id = self._get_first_step_id(seq_id)
        url = f"{self.base_url}/v1/prospects/import-with-field-name"
        payload = {
            "prospectList": [
                {
                    "First Name": first_name or "there",
                    "Last Name": last_name or "",
                    "Email": to_email,
                    "Company": company or "",
                    "Conference Name": conference_name or "",
                }
            ],
            "stepId": step_id,
            "verifyProspects": False,
            "conflictAction": "overwrite",
        }

        resp = requests.post(url, json=payload, headers=self._headers(), timeout=30)
        if resp.status_code not in (200, 201, 202):
            raise RuntimeError(f"Saleshandy API error ({resp.status_code}): {resp.text[:300]}")

        data = resp.json() if resp.content else {}
        prospect_id = ""
        if isinstance(data, dict):
            prospect_id = str(
                data.get("requestId")
                or data.get("prospectId")
                or data.get("id")
                or (data.get("payload", {}) if isinstance(data.get("payload"), dict) else {}).get("requestId")
                or f"sh_{to_email}"
            )
        thread_id = str(
            (data.get("threadId") if isinstance(data, dict) else None)
            or f"sh_seq_{seq_id}_{to_email}"
        )
        return prospect_id, thread_id

    def get_thread_messages(self, thread_id: str) -> List[Dict[str, Any]]:
        """Optional fallback to fetch thread messages from Saleshandy if omitted from webhook payload."""
        if not self.api_key or not thread_id:
            return []
        url = f"{self.base_url}/v1/threads/{thread_id}"
        try:
            resp = requests.get(url, headers=self._headers(), timeout=20)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data.get("messages") or data.get("data") or []
                if isinstance(data, list):
                    return data
        except Exception as e:
            logger.warning(f"Failed to fetch Saleshandy thread {thread_id}: {e}")
        return []
