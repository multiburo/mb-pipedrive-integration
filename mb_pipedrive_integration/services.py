import logging
import time
from typing import Optional, Dict, Any, FrozenSet, List, Union
from urllib.parse import urlencode

import requests

from . import OrganizationData
from .dataclasses import PipedriveConfig, DealData, ProductData, PersonData
from .exceptions import (
    PipedriveError,
    PipedriveAPIError,
    PipedriveNetworkError,
    PipedriveConfigError,
    PipedriveOrganizationLookupError,
    PipedriveValidationError,
    redact_api_token,
)

logger = logging.getLogger(__name__)

# Page size for organization search and listing (Pipedrive's maximum for both)
ORG_PAGE_LIMIT = 100


class PipedriveService:
    """Service class to handle all Pipedrive integrations using direct API calls"""

    def __init__(self, config: Optional[PipedriveConfig] = None):
        if config:
            self.config = config
        else:
            # Try Django settings first, fallback to env
            try:
                self.config = PipedriveConfig.from_django_settings()
            except (PipedriveConfigError, RuntimeError):
                self.config = PipedriveConfig.from_env()

        self.base_url = self.config.base_url

    def _make_request(
            self,
            method: str,
            endpoint: str,
            data: Optional[dict[str, Any]] = None,
            max_retries: int = 3,
            retry_network_errors: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Make a request to Pipedrive API with retry logic and proper error handling.

        retry_network_errors=False is for non-idempotent requests: a read timeout or a dropped
        connection may happen after Pipedrive already processed the request, so resending it could
        create a duplicate (an organization, a deal, a person, a product line that changes the deal
        value, a note, an activity). Those requests only retry a 429 (which Pipedrive did not
        process) and a connect timeout (the request never left); any other timeout or connection
        error raises PipedriveNetworkError right away.

        By default (None) every POST is non-idempotent and is not resent; GET, PUT and DELETE are.
        """
        if retry_network_errors is None:
            retry_network_errors = method.upper() != "POST"
        url = f"{self.base_url}/{endpoint}"
        # Token goes in a header, never in the URL, so request errors cannot echo it.
        # Redirects are not followed: requests would resend this header to the new host
        headers = {"x-api-token": self.config.api_token}

        for attempt in range(max_retries):
            try:
                if method == "GET":
                    response = requests.get(url, headers=headers, timeout=30, allow_redirects=False)
                elif method == "POST":
                    response = requests.post(
                        url, headers=headers, json=data, timeout=30, allow_redirects=False
                    )
                elif method == "PUT":
                    response = requests.put(
                        url, headers=headers, json=data, timeout=30, allow_redirects=False
                    )
                elif method == "DELETE":
                    response = requests.delete(
                        url, headers=headers, timeout=30, allow_redirects=False
                    )
                else:
                    raise PipedriveAPIError(f"Unsupported HTTP method: {method}")

                # Handle successful responses (200-299 range)
                if 200 <= response.status_code < 300:
                    result = response.json()
                    if result.get("success"):
                        return result
                    else:
                        logger.warning(f"Pipedrive API returned success=false: {result}")
                        return None

                # Handle rate limiting
                elif response.status_code == 429:
                    if attempt < max_retries - 1:
                        wait_time = 2 ** attempt
                        logger.warning(f"Rate limited, waiting {wait_time}s before retry {attempt + 1}")
                        time.sleep(wait_time)
                        continue
                    else:
                        raise PipedriveAPIError(
                            "Rate limit exceeded after all retries",
                            status_code=429,
                            response_data=response.json() if response.content else None
                        )

                # Redirects are not followed (see above). Raise rather than return None, which
                # search callers would read as "not found" and then create a duplicate
                elif 300 <= response.status_code < 400:
                    raise PipedriveAPIError(
                        f"HTTP {response.status_code}: unexpected redirect from Pipedrive",
                        status_code=response.status_code,
                        response_data={"location": response.headers.get("Location")}
                    )

                # Handle client errors (4xx) and server errors (5xx)
                elif response.status_code >= 400:
                    error_data = None
                    try:
                        error_data = response.json()
                    except (ValueError, requests.exceptions.JSONDecodeError):
                        # Response doesn't contain valid JSON, use text instead
                        error_data = {"error": response.text[:200] if response.text else "Unknown error"}

                    raise PipedriveAPIError(
                        f"HTTP {response.status_code}: {response.reason}",
                        status_code=response.status_code,
                        response_data=error_data
                    )

                # Handle any other unexpected status (1xx)
                else:
                    logger.warning(f"Unexpected response status {response.status_code}: {response.reason}")
                    return None

            except requests.exceptions.Timeout as e:
                may_have_been_processed = not isinstance(e, requests.exceptions.ConnectTimeout)
                if not retry_network_errors and may_have_been_processed:
                    raise PipedriveNetworkError(
                        "Request timeout; not retried because the request may have been processed",
                        original_error=e,
                        retry_count=attempt + 1
                    )
                if attempt < max_retries - 1:
                    wait_time = 2 ** attempt
                    logger.warning(f"Request timeout, retrying in {wait_time}s (attempt {attempt + 1})")
                    time.sleep(wait_time)
                    continue
                else:
                    raise PipedriveNetworkError(
                        "Request timeout after all retries",
                        retry_count=max_retries
                    )

            except requests.exceptions.ConnectionError as e:
                if not retry_network_errors:
                    raise PipedriveNetworkError(
                        "Connection error; not retried because the request may have been processed",
                        original_error=e,
                        retry_count=attempt + 1
                    )
                if attempt < max_retries - 1:
                    wait_time = 2 ** attempt
                    logger.warning(f"Connection error, retrying in {wait_time}s (attempt {attempt + 1})")
                    time.sleep(wait_time)
                    continue
                else:
                    raise PipedriveNetworkError(
                        "Connection error after all retries",
                        original_error=e,
                        retry_count=max_retries
                    )

            except requests.exceptions.RequestException as e:
                logger.error(f"Unexpected request error: {redact_api_token(str(e))}")
                raise PipedriveNetworkError(
                    f"Network error: {e}",
                    original_error=e,
                    retry_count=attempt + 1
                )

        return None

    def create_person(
            self,
            name: str,
            email: Optional[str] = None,
            phone: Optional[str] = None,
            tags: Optional[Union[str, List[str]]] = None,
            custom_fields: Optional[Dict[str, any]] = None
    ) -> Optional[Dict[str, Any]]:
        """Create a person in Pipedrive with optional tags and custom fields"""
        try:
            person_data = {
                "name": name,
            }

            if email:
                person_data["email"] = email
            if phone:
                person_data["phone"] = phone

            # Add tags if provided
            if tags:
                person_data["label"] = ",".join(tags)

            person_data.update(self._map_person_custom_fields(custom_fields))

            response = self._make_request("POST", "persons", person_data)

            if response and response.get("success"):
                person = response["data"]
                logger.info(f"Person created in Pipedrive: {name} (ID: {person['id']})")
                return person
            else:
                logger.error(f"Failed to create person in Pipedrive: {response}")
                return None

        except (PipedriveAPIError, PipedriveNetworkError) as e:
            logger.error(f"Error creating person in Pipedrive: {str(e)}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error creating person in Pipedrive: {str(e)}")
            return None

    @staticmethod
    def _normalize_email(email: Optional[str]) -> str:
        return (email or "").strip().lower()

    @staticmethod
    def _phone_key(phone: Optional[str]) -> str:
        """Comparable form of a phone: digits only, last 10 (drops +52 / the mobile 1). Empty if too short to trust."""
        digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
        return digits[-10:] if len(digits) >= 10 else ""

    @staticmethod
    def _contact_values(entries: Any) -> List[str]:
        """Values of an emails/phones field; search returns plain strings or {'value': ...} depending on the endpoint."""
        values = []
        for entry in entries or []:
            value = entry.get("value") if isinstance(entry, dict) else entry
            if value:
                values.append(str(value))
        return values

    def _map_person_custom_fields(self, custom_fields: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Custom fields keyed by their configured Pipedrive field hash; unmapped ones are dropped."""
        mapped = {}
        for field_key, field_value in (custom_fields or {}).items():
            pipedrive_field_key = (self.config.custom_fields or {}).get(f"person_{field_key}")
            if pipedrive_field_key:
                mapped[pipedrive_field_key] = field_value
        return mapped

    def _search_persons(self, term: str, field: str, exact_match: bool) -> List[Dict[str, Any]]:
        query = urlencode(
            {"term": term, "fields": field, "exact_match": "true" if exact_match else "false", "limit": 20}
        )
        response = self._make_request("GET", f"persons/search?{query}")
        if response is None:
            # _make_request returns None for a 2xx with success=false; that is not "nobody matches"
            raise PipedriveAPIError("Person search returned no usable response")
        items = (response.get("data") or {}).get("items") or []
        return [entry["item"] for entry in items if entry.get("item")]

    def _search_person_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Person whose email list contains exactly this email. Raises on API/network errors."""
        wanted = self._normalize_email(email)
        if not wanted:
            return None
        for person in self._search_persons(wanted, "email", exact_match=True):
            if wanted in {self._normalize_email(v) for v in self._contact_values(person.get("emails"))}:
                return person
        return None

    def find_person_by_email_or_raise(self, email: str) -> Optional[Dict[str, Any]]:
        """
        Like find_person_by_email, but a failed lookup raises PipedriveAPIError / PipedriveNetworkError instead
        of returning None, so "no such person" can be told apart from "could not check".
        """
        return self._search_person_by_email(email)

    def find_person_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Find a person by exact (case-insensitive) email in Pipedrive"""
        try:
            return self._search_person_by_email(email)
        except (PipedriveAPIError, PipedriveNetworkError) as e:
            logger.error(f"Error finding person by email in Pipedrive: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error finding person by email in Pipedrive: {e}")
            return None

    def _merge_person_contact(
            self,
            person: Dict[str, Any],
            email: Optional[str],
            phone: Optional[str],
            custom_fields: Optional[Dict[str, any]],
    ) -> Dict[str, Any]:
        """
        Add the email/phone to an existing person's lists (never replacing them) and set custom fields.
        The name and tags are left untouched. Returns the person as it stands afterwards.
        """
        person_id = person["id"]
        mapped_fields = self._map_person_custom_fields(custom_fields)
        if not phone and not mapped_fields:
            # The match was on the email (or phone) itself, so there is nothing to add and no need to load the person
            return person
        try:
            current = (self._make_request("GET", f"persons/{person_id}") or {}).get("data")
        except (PipedriveAPIError, PipedriveNetworkError) as e:
            logger.warning(f"Could not load person {person_id} to merge contact data, leaving it as is: {e}")
            return person
        if not current:
            return person

        update_data: Dict[str, Any] = {}
        for field, new_value, key in (
                ("email", email, self._normalize_email),
                ("phone", phone, lambda v: self._phone_key(v) or str(v).strip()),
        ):
            entries = [e for e in (current.get(field) or []) if isinstance(e, dict) and e.get("value")]
            if new_value and key(new_value) not in {key(e["value"]) for e in entries}:
                entries.append({"value": new_value, "primary": not entries, "label": "work"})
                update_data[field] = entries

        update_data.update({key: value for key, value in mapped_fields.items() if current.get(key) != value})

        if not update_data:
            return current

        try:
            response = self._make_request("PUT", f"persons/{person_id}", update_data)
        except (PipedriveAPIError, PipedriveNetworkError) as e:
            logger.error(f"Failed to merge contact data into person {person_id} in Pipedrive: {e}")
            return current
        if response and response.get("success"):
            return response.get("data") or current
        logger.error(f"Failed to merge contact data into person {person_id} in Pipedrive: {response}")
        return current

    def get_or_create_person(
            self,
            name: str,
            email: Optional[str] = None,
            phone: Optional[str] = None,
            tags: Optional[Union[str, List[str]]] = None,
            custom_fields: Optional[Dict[str, any]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Get existing person or create new one with optional tags and custom fields.

        A person matches only on an exact email; a phone alone never matches, since phones are shared
        (offices, families) and recycled. Without a match a new person is
        created; an existing one is never renamed, and its emails/phones are appended to, not replaced.
        If the lookup itself fails, returns None rather than risk creating a duplicate.
        """
        try:
            person = self._search_person_by_email(email) if email else None
        except (PipedriveAPIError, PipedriveNetworkError) as e:
            logger.error(f"Error looking up person '{name}' in Pipedrive, not creating a duplicate: {e}")
            return None

        if person:
            return self._merge_person_contact(person, email, phone, custom_fields)

        return self.create_person(name, email, phone, tags, custom_fields)

    def create_organization(self, org_data: OrganizationData) -> Optional[Dict[str, Any]]:
        """Create an organization in Pipedrive"""
        try:
            organization_data = {"name": org_data.name}

            # Add custom fields if provided
            if org_data.custom_fields and self.config.custom_fields:
                for field_key, field_value in org_data.custom_fields.items():
                    # Map field key to Pipedrive custom field hash
                    pipedrive_field_key = self.config.custom_fields.get(f"org_{field_key}")
                    if pipedrive_field_key:
                        organization_data[pipedrive_field_key] = field_value

            # Not resent on a timeout: the first POST may have created it. get_or_create_organization
            # then raises create_failed and the next attempt finds it by mb_id instead
            response = self._make_request(
                "POST", "organizations", organization_data, retry_network_errors=False
            )

            if response and "data" in response:
                organization = response["data"]
                logger.info(f"Organization created in Pipedrive: {org_data.name} (ID: {organization['id']})")
                return organization
            else:
                logger.error(f"Failed to create organization in Pipedrive: {response}")
                return None

        except Exception as e:
            logger.error(f"Error creating organization in Pipedrive: {str(e)}")
            return None

    def find_organization_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        """Find an organization by name in Pipedrive (not used by any deal flow: orgs are matched by mb_id)"""
        try:
            response = self._make_request("GET", f"organizations/search?{urlencode({'term': name})}")
            if response and response.get("data", {}).get("items"):
                # Pipedrive search returns items wrapped in 'item' objects
                return response["data"]["items"][0]["item"]
            return None
        except Exception as e:
            logger.error(f"Error finding organization by name in Pipedrive: {e}")
            return None

    # ------------------------------------------------------------------ #
    # Organization lookup by mb_id (fail-closed)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _mb_id_tokens(value: Any) -> FrozenSet[str]:
        """
        Tokens of an mb_id field value: split on ',', stripped, lower-cased, blanks dropped.

        CX merges organizations by concatenating their mb_ids ("uuid1, uuid2", sometimes cut at
        255 chars), so a value matches an mb_id only when one of its tokens is exactly that
        mb_id: "12" does not match "123", "B" matches "a, b", and a truncated last token never
        matches.
        """
        if value is None:
            return frozenset()
        return frozenset(token.strip().lower() for token in str(value).split(",") if token.strip())

    @staticmethod
    def _is_active_org(org: Dict[str, Any]) -> bool:
        """
        False for an organization Pipedrive marks as deleted (active_flag false, or deleted).

        When CX merges organizations the absorbed one is soft-deleted and may keep showing up in
        the search index for a while, still holding the exact mb_id; it must never be chosen.
        """
        return org.get("active_flag", True) is not False and not org.get("deleted")

    def _org_field_hash(self, field_key: str) -> Optional[str]:
        return (self.config.custom_fields or {}).get(f"org_{field_key}")

    def _org_lookup_request(self, endpoint: str, mb_id: str) -> Dict[str, Any]:
        """GET for the organization lookup; any failure raises PipedriveOrganizationLookupError."""
        try:
            response = self._make_request("GET", endpoint)
        except PipedriveNetworkError as e:
            raise PipedriveOrganizationLookupError(
                f"Network error looking up the organization: {e}", mb_id=mb_id, reason="network"
            ) from e
        except PipedriveAPIError as e:
            raise PipedriveOrganizationLookupError(
                # e.args[0] is the bare message: str(e) already carries "(HTTP <code>)"
                f"Pipedrive error looking up the organization: {e.args[0] if e.args else e}",
                mb_id=mb_id,
                # A 429 that survived the internal retries is a transient, network-like failure
                reason="network" if e.status_code == 429 else "lookup_failed",
                status_code=e.status_code,
                response_data=e.response_data,
            ) from e
        if response is None:
            # _make_request returns None for a 2xx with success=false: that is not "not found"
            raise PipedriveOrganizationLookupError(
                "Organization lookup returned no usable response", mb_id=mb_id, reason="lookup_failed"
            )
        return response

    def _sweep_organizations(
            self, field_hash: str, wanted: str, mb_id: str, stop_at_first: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Page through every organization comparing field_hash by tokens. Authoritative (does not
        depend on the search index). Raises PipedriveOrganizationLookupError on any failed page.
        """
        matches: List[Dict[str, Any]] = []
        start = 0
        while True:
            query = urlencode({"start": start, "limit": ORG_PAGE_LIMIT})
            response = self._org_lookup_request(f"organizations?{query}", mb_id)
            organizations = response.get("data") or []
            for org in organizations:
                if (
                        isinstance(org, dict)
                        and self._is_active_org(org)
                        and wanted in self._mb_id_tokens(org.get(field_hash))
                ):
                    matches.append(org)
                    if stop_at_first:
                        return matches

            pagination = (response.get("additional_data") or {}).get("pagination") or {}
            if not organizations or not pagination.get("more_items_in_collection", False):
                return matches
            next_start = pagination.get("next_start")
            start = next_start if isinstance(next_start, int) and next_start > start else start + ORG_PAGE_LIMIT

    def find_organizations_by_mb_id(self, mb_id: str) -> List[Dict[str, Any]]:
        """
        Every organization whose mb_id field contains mb_id as a whole token, sorted by id.

        1. organizations/search on custom fields (cheap, may return false positives and may lag);
        2. each candidate whose search values contain the token is confirmed with GET organizations/{id};
        3. if none is confirmed, an authoritative paginated sweep of all organizations.

        Deleted organizations (active_flag false) are never returned.

        Fails closed: raises PipedriveOrganizationLookupError when it cannot tell (reason "config",
        "network" or "lookup_failed") and PipedriveValidationError for an empty mb_id. It never
        reports "not found" because a request failed.
        """
        term = str(mb_id if mb_id is not None else "").strip()
        wanted = term.lower()
        if not wanted:
            raise PipedriveValidationError("mb_id cannot be empty", field_name="mb_id")

        field_hash = self._org_field_hash("mb_id")
        if not field_hash:
            raise PipedriveOrganizationLookupError(
                "No mapping for custom field 'org_mb_id' in config.custom_fields; cannot look up organizations",
                mb_id=term,
                reason="config",
            )

        matches: Dict[int, Dict[str, Any]] = {}

        # Pipedrive requires a 2-character term when exact_match is false; shorter ids go straight to the sweep
        if len(term) >= 2:
            query = urlencode(
                {"term": term, "fields": "custom_fields", "exact_match": "false", "limit": ORG_PAGE_LIMIT}
            )
            response = self._org_lookup_request(f"organizations/search?{query}", term)
            items = (response.get("data") or {}).get("items") or []

            candidate_ids: List[int] = []
            for entry in items:
                item = (entry or {}).get("item") or {}
                org_id = item.get("id")
                if org_id is None or org_id in candidate_ids:
                    continue
                values = item.get("custom_fields") or []
                if not isinstance(values, list):
                    values = [values]
                if any(
                        wanted in self._mb_id_tokens(value.get("value") if isinstance(value, dict) else value)
                        for value in values
                ):
                    candidate_ids.append(org_id)

            for org_id in candidate_ids:
                try:
                    org = self._org_lookup_request(f"organizations/{org_id}", term).get("data")
                except PipedriveOrganizationLookupError as e:
                    if e.status_code not in (404, 410):
                        raise
                    # Gone for good (purged) but still in a stale index: not a match. The other
                    # candidates, or the sweep, still decide.
                    logger.info(f"Organization {org_id} matches mb_id={term} in search but no longer exists; ignoring it")
                    continue
                if not isinstance(org, dict):
                    raise PipedriveOrganizationLookupError(
                        f"Organization {org_id} could not be loaded to confirm its mb_id",
                        mb_id=term,
                        reason="lookup_failed",
                    )
                if not self._is_active_org(org):
                    logger.info(f"Organization {org_id} matches mb_id={term} but is deleted; ignoring it")
                    continue
                if wanted in self._mb_id_tokens(org.get(field_hash)):
                    matches[org["id"]] = org

        if not matches:
            for org in self._sweep_organizations(field_hash, wanted, term):
                matches[org["id"]] = org

        return [matches[org_id] for org_id in sorted(matches)]

    def _pick_organization(self, matches: List[Dict[str, Any]], mb_id: str) -> Optional[Dict[str, Any]]:
        """
        Deterministic choice among organizations sharing an mb_id token: those whose field holds
        exactly that single token first, then the lowest id. Logs a warning on a tie.
        """
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0]

        wanted = str(mb_id).strip().lower()
        field_hash = self._org_field_hash("mb_id")
        exact = [org for org in matches if field_hash and self._mb_id_tokens(org.get(field_hash)) == {wanted}]
        chosen = min(exact or matches, key=lambda org: org["id"])
        logger.warning(
            f"{len(matches)} Pipedrive organizations share mb_id={wanted} "
            f"(ids {sorted(org['id'] for org in matches)}); using {chosen['id']}"
        )
        return chosen

    def find_organization_by_custom_field(self, field_key: str, field_value: str) -> Optional[Dict[str, Any]]:
        """
        Find an organization by any custom field value, compared by whole comma-separated tokens
        (case-insensitive), so merged values like "a, b" match "b".

        Args:
            field_key: The custom field key (e.g., 'mb_id', 'external_id', 'uuid')
            field_value: The value to search for

        Returns:
            Organization dict if found, None otherwise (also on errors; use
            find_organizations_by_mb_id to tell "not found" from "could not check")
        """
        try:
            if not self.config.custom_fields:
                logger.warning("No custom fields configured")
                return None

            # Map the field key to Pipedrive's custom field hash
            pipedrive_field_key = self._org_field_hash(field_key)
            if not pipedrive_field_key:
                logger.warning(f"No mapping found for custom field 'org_{field_key}'")
                return None

            wanted = str(field_value if field_value is not None else "").strip().lower()
            if not wanted:
                return None

            found = self._sweep_organizations(pipedrive_field_key, wanted, str(field_value), stop_at_first=True)
            if found:
                org = found[0]
                logger.info(
                    f"Found organization by {field_key}={field_value}: {org.get('name')} (ID: {org.get('id')})")
                return org

            logger.info(f"No organization found with {field_key}={field_value}")
            return None

        except PipedriveError as e:
            logger.error(f"Error finding organization by {field_key}={field_value}: {e}")
            return None

    def find_organization_by_mb_id_or_raise(self, mb_id: str) -> Optional[Dict[str, Any]]:
        """
        The organization for this mb_id (deterministic tie-break), or None if there is none.
        Raises PipedriveOrganizationLookupError / PipedriveValidationError when it cannot tell.
        """
        return self._pick_organization(self.find_organizations_by_mb_id(mb_id), mb_id)

    def find_organization_by_mb_id(self, mb_id: str) -> Optional[Dict[str, Any]]:
        """Find organization by Multiburo ID; None when not found or when the lookup failed"""
        try:
            return self.find_organization_by_mb_id_or_raise(mb_id)
        except PipedriveError as e:
            logger.error(f"Error finding organization by mb_id={mb_id}: {e}")
            return None

    def get_or_create_organization(self, org_data: OrganizationData) -> Optional[Dict[str, Any]]:
        """
        The organization identified by org_data's mb_id, created only when it is confirmed absent.

        - Without mb_id: None, with no request. Organizations are never matched or created by name.
        - mb_id containing ',': PipedriveValidationError (ambiguous).
        - mb_id listed in config.internal_org_mb_ids: None (internal organizations never go on a deal).
        - One or more matches: the existing one (deterministic tie-break, see _pick_organization).
        - No match: created with that mb_id.

        Raises PipedriveOrganizationLookupError when the lookup failed or creating it failed; in
        that case nothing was created and it is safe to retry.
        """
        mb_id = org_data.mb_id
        if not mb_id:
            logger.warning(
                "Organization has no mb_id; not searching or creating it by name, the deal goes without one"
            )
            return None

        if "," in mb_id:
            raise PipedriveValidationError(
                "Organization mb_id must be a single id", field_name="mb_id", field_value=mb_id
            )

        if self.config.is_internal_org_mb_id(mb_id):
            logger.info(f"Organization mb_id={mb_id} is internal; not using it")
            return None

        matches = self.find_organizations_by_mb_id(mb_id)
        if matches:
            return self._pick_organization(matches, mb_id)

        organization = self.create_organization(org_data)
        if not organization:
            raise PipedriveOrganizationLookupError(
                "Organization not found and could not be created", mb_id=mb_id, reason="create_failed"
            )
        return self._settle_created_organization(organization, mb_id)

    def _settle_created_organization(self, created: Dict[str, Any], mb_id: str) -> Dict[str, Any]:
        """
        Look the mb_id up again right after creating its organization.

        There is no lock between "no match" and the POST, so two workers resolving the same new
        mb_id at once can each create one. Re-reading and applying the same deterministic
        tie-break makes them converge on the same organization (the lowest id) instead of each
        using its own. The extra organization stays in Pipedrive for CX to merge; a warning is
        logged. If the re-read fails it raises PipedriveOrganizationLookupError instead of
        settling on its own organization: the caller retries and the next lookup converges. No deal
        was created; the organization just created stays (empty) for CX to merge.

        The re-read is the authoritative sweep, never organizations/search: the search index lags
        (0.7-7 s in the sandbox) and can hold only one of two organizations created a moment
        apart, so each worker would confirm its own and they would not converge. A new mb_id is
        rare, so paying a full sweep here is cheap.
        """
        field_hash = self._org_field_hash("mb_id")
        wanted = str(mb_id).strip().lower()
        try:
            matches = {org["id"]: org for org in self._sweep_organizations(field_hash, wanted, str(mb_id))}
        except PipedriveOrganizationLookupError as e:
            logger.warning(
                f"Could not re-check mb_id={mb_id} after creating organization {created.get('id')}; "
                f"not using it so this worker cannot diverge from a concurrent one: {e}"
            )
            raise PipedriveOrganizationLookupError(
                f"Organization {created.get('id')} was created but mb_id={mb_id} could not be re-checked: "
                f"{e.args[0] if e.args else e}",
                mb_id=mb_id,
                reason=e.reason,
                status_code=e.status_code,
                response_data=e.response_data,
            ) from e

        matches.setdefault(created["id"], created)
        if len(matches) == 1:
            return created

        chosen = self._pick_organization([matches[org_id] for org_id in sorted(matches)], mb_id) or created
        logger.warning(
            f"Organization {created.get('id')} was created for mb_id={mb_id} while another one already "
            f"existed or was created concurrently; using {chosen['id']}"
        )
        return chosen

    def create_deal(self, deal_data: DealData) -> Optional[Dict[str, Any]]:
        """Create a deal in Pipedrive based on deal data"""
        try:
            # Organization FIRST, before any person: resolved by mb_id only. None when there is no
            # mb_id or it is internal. A PipedriveOrganizationLookupError propagates (see below)
            # before any POST persons or POST /deals, so a retry cannot duplicate the persons that
            # get_or_create_person cannot deduplicate (no email -> always created)
            organization = None
            if deal_data.organization:
                try:
                    organization = self.get_or_create_organization(deal_data.organization)
                except PipedriveValidationError as e:
                    # Bad data from the caller (e.g. several mb_ids); retrying would not help
                    logger.warning(f"Invalid organization for deal '{deal_data.title}', creating it without one: {e}")
                    organization = None
                except PipedriveOrganizationLookupError as e:
                    if e.reason != "config":
                        raise
                    # A missing org_mb_id mapping is permanent: retrying would never succeed and
                    # every deal would be lost. Create the deal without an organization instead
                    logger.error(
                        f"Organizations cannot be resolved (PIPEDRIVE_CUSTOM_FIELDS['org_mb_id'] is not "
                        f"configured); creating deal '{deal_data.title}' without one: {e}"
                    )
                    organization = None

            # Create or get persons with appropriate tags
            tenant_person = self._person_for_deal("tenant", deal_data.tenant)
            advisor_person = self._person_for_deal("advisor", deal_data.advisor)
            landlord_person = self._person_for_deal("landlord", deal_data.landlord)
            guarantor_person = self._person_for_deal("guarantor", deal_data.guarantor)

            if advisor_person and organization:
                advisor_email = deal_data.advisor.email if deal_data.advisor else None
                if self.config.is_internal_email(advisor_email) or not deal_data.link_advisor_to_organization:
                    logger.info(
                        f"Advisor person {advisor_person['id']} is internal staff; not linking them to "
                        f"organization {organization['id']}"
                    )
                else:
                    # Never moves an advisor who already belongs to another organization
                    self.link_person_to_organization(advisor_person["id"], organization["id"], overwrite=False)

            # Prepare deal data
            pipedrive_deal_data = {
                "title": deal_data.title,
                "pipeline_id": int(deal_data.pipeline_id or self.config.default_pipeline_id),
                "stage_id": int(deal_data.stage_id or self.config.default_stage_id),
                "status": "open",
            }

            # Add person and organization if available
            if advisor_person:
                pipedrive_deal_data["person_id"] = advisor_person["id"]

            if organization:
                pipedrive_deal_data["org_id"] = organization["id"]

            # Add custom fields if configured
            custom_fields = self.config.custom_fields or {}

            # Creation-only fields are merged in right before the POST (see below)
            creation_fields = self._map_deal_custom_fields(deal_data)

            if custom_fields.get("folder_number"):
                pipedrive_deal_data[custom_fields["folder_number"]] = deal_data.folder_number

            if custom_fields.get("folder_id"):
                pipedrive_deal_data[custom_fields["folder_id"]] = deal_data.folder_id

            if custom_fields.get("property_owner_person") and landlord_person:
                pipedrive_deal_data[custom_fields["property_owner_person"]] = landlord_person["id"]

            if custom_fields.get("tenant_person") and tenant_person:
                pipedrive_deal_data[custom_fields["tenant_person"]] = tenant_person["id"]

            if custom_fields.get("guarantor_person") and guarantor_person:
                pipedrive_deal_data[custom_fields["guarantor_person"]] = guarantor_person["id"]

            if custom_fields.get("multiexpediente_url") and deal_data.multiexpediente_url:
                pipedrive_deal_data[custom_fields["multiexpediente_url"]] = deal_data.multiexpediente_url

            # Create the deal
            response = self._post_deal(pipedrive_deal_data, creation_fields, deal_data.title)

            if response and response.get("success"):
                created_deal = response["data"]
                logger.info(f"Deal created in Pipedrive: {deal_data.title} (ID: {created_deal['id']})")

                # Add notes with additional information
                self._add_deal_notes(created_deal["id"], deal_data)

                return created_deal
            else:
                logger.error(f"Failed to create deal in Pipedrive: {response}")
                return None

        except PipedriveOrganizationLookupError:
            # The organization could not be resolved with certainty: no deal was created and the
            # caller should retry later, so it is not swallowed as a plain failure
            raise
        except (PipedriveAPIError, PipedriveNetworkError) as e:
            logger.error(f"Error creating deal in Pipedrive: {str(e)}")
            return None

    def _post_deal(
        self, deal_payload: Dict[str, Any], creation_fields: Dict[str, Any], title: str
    ) -> Optional[Dict[str, Any]]:
        """POST /deals with the creation-only fields, falling back to the deal without them.

        The fields in deal_payload (folder number, persons...) win over a creation-only field
        mapped to the same key. Pipedrive rejects the whole deal with a 400 when any key in the
        payload does not exist (e.g. a mistyped field key in the configuration), so on a 400 the
        deal is posted once more without the creation-only fields: a bad optional field must not
        block every new deal. A 400 means nothing was created, so the retry cannot duplicate it.
        Not resent on a timeout: the first POST may have created the deal.
        """
        try:
            return self._make_request(
                "POST", "deals", {**creation_fields, **deal_payload}, retry_network_errors=False
            )
        except PipedriveAPIError as e:
            if e.status_code != 400 or not creation_fields:
                raise
            logger.error(
                f"Pipedrive rejected deal '{title}' with the creation-only fields "
                f"{sorted(creation_fields)} ({e}: {e.response_data}); creating it without them. "
                f"Check their keys in config.custom_fields"
            )
            return self._make_request("POST", "deals", deal_payload, retry_network_errors=False)

    def _map_deal_custom_fields(self, deal_data: DealData) -> Dict[str, Any]:
        """Translate DealData.custom_fields (logical names) to Pipedrive field keys.

        "<name>_currency" follows the mapping of "<name>" (Pipedrive's "<key>_currency" for a
        monetary field). A name with no mapping in config.custom_fields is skipped with a warning
        rather than failing the deal, so a missing environment variable never blocks a deal.
        """
        mapping = self.config.custom_fields or {}
        mapped: Dict[str, Any] = {}
        for name, value in (deal_data.custom_fields or {}).items():
            key = mapping.get(name)
            if not key and name.endswith("_currency"):
                base_key = mapping.get(name[: -len("_currency")])
                key = f"{base_key}_currency" if base_key else None
            if not key:
                logger.warning(
                    f"No mapping for deal custom field '{name}' in config.custom_fields; "
                    f"deal '{deal_data.title}' is created without it"
                )
                continue
            mapped[key] = value
        return mapped

    def _person_for_deal(self, role: str, contact: Optional[PersonData]) -> Optional[Dict[str, Any]]:
        """Resolve a deal participant; raises when it cannot, so a deal is never created missing one."""
        if not contact:
            return None
        person = self.get_or_create_person(
            name=contact.name,
            email=contact.email,
            phone=contact.phone,
            tags=contact.tags,
            custom_fields=contact.custom_fields,
        )
        if not person:
            raise PipedriveAPIError(f"Could not find or create the {role} in Pipedrive; deal not created")
        return person

    def _add_deal_notes(self, deal_id: int, deal_data: DealData) -> bool:
        """Add notes to the deal with additional information"""
        try:
            notes_content = f"""
            Información del Expediente:
            - Folder Number: {deal_data.folder_number}
            - Folder ID: {deal_data.folder_id}
            """

            if deal_data.tenant:
                notes_content += f"\n- Tenant: {deal_data.tenant.name}"
                if deal_data.tenant.email:
                    notes_content += f" ({deal_data.tenant.email})"

            if deal_data.property_address:
                notes_content += f"\n- Property Address: {deal_data.property_address}"

            if deal_data.multiexpediente_url:
                notes_content += f"\n- Multiexpediente URL: {deal_data.multiexpediente_url}"

            note_data = {"content": notes_content.strip(), "deal_id": deal_id}
            response = self._make_request("POST", "notes", note_data)

            return response and response.get("success", False)

        except Exception as e:
            logger.error(f"Error adding notes to deal {deal_id}: {str(e)}")
            return False

    def update_deal_stage(self, deal_id: int, stage_id: str) -> bool:
        """Update deal stage in Pipedrive"""
        try:
            update_data = {"stage_id": int(stage_id)}
            response = self._make_request("PUT", f"deals/{deal_id}", update_data)

            if response and response.get("success"):
                logger.info(f"Deal {deal_id} stage updated to {stage_id}")
                return True
            else:
                logger.error(f"Failed to update deal {deal_id} stage: {response}")
                return False

        except Exception as e:
            logger.error(f"Error updating deal {deal_id} stage: {str(e)}")
            return False

    def close_deal(self, deal_id: int, status: str = "won") -> bool:
        """Close a deal in Pipedrive"""
        try:
            if status not in ["won", "lost"]:
                raise PipedriveAPIError(f"Invalid deal status: {status}. Must be 'won' or 'lost'")

            update_data = {"status": status}
            response = self._make_request("PUT", f"deals/{deal_id}", update_data)

            if response and response.get("success"):
                logger.info(f"Deal {deal_id} closed as {status}")
                return True
            else:
                logger.error(f"Failed to close deal {deal_id}: {response}")
                return False

        except Exception as e:
            logger.error(f"Error closing deal {deal_id}: {str(e)}")
            return False

    def find_deal_by_folder_number(self, folder_number: int) -> Optional[Dict[str, Any]]:
        """Find a deal by folder number using custom field"""
        try:
            # This would require iterating through deals and checking custom fields
            # Implementation depends on your custom field configuration
            response = self._make_request("GET", "deals")

            if response and response.get("data"):
                custom_field_key = self.config.custom_fields.get("folder_number") if self.config.custom_fields else None

                if custom_field_key:
                    for deal in response["data"]:
                        if deal.get(custom_field_key) == folder_number:
                            return deal

            return None

        except Exception as e:
            logger.error(f"Error finding deal by folder number {folder_number}: {str(e)}")
            return None

    def add_deal_tags(self, deal_id: int, tags: List[str]) -> bool:
        """Add tags to a deal in Pipedrive"""
        try:
            if not tags:
                logger.info(f"No tags provided for deal {deal_id}")
                return True

            logger.info(f"Adding {len(tags)} tags to deal {deal_id}: {tags}")

            # First, get the current deal to see existing tags
            current_deal_response = self._make_request("GET", f"deals/{deal_id}")
            if not current_deal_response or not current_deal_response.get("success"):
                logger.error(f"❌ Failed to get current deal {deal_id} for tag update")
                return False

            current_deal = current_deal_response["data"]
            existing_labels = current_deal.get("label", [])

            # Convert existing labels to list if it's a string
            if isinstance(existing_labels, str):
                existing_labels = [label.strip() for label in existing_labels.split(",") if label.strip()]
            elif existing_labels is None:
                existing_labels = []

            # Combine existing and new tags, removing duplicates
            all_tags = list(set(existing_labels + tags))

            # Update the deal with combined tags
            update_data = {
                "label": ",".join(all_tags)
            }

            response = self._make_request("PUT", f"deals/{deal_id}", update_data)
            if response and response.get("success"):
                logger.info(f"✅ Successfully added tags to deal {deal_id}")
                return True
            else:
                logger.error(f"❌ Failed to add tags to deal {deal_id}")
                return False

        except Exception as e:
            logger.error(f"❌ Error adding tags to deal {deal_id}: {e}")
            return False

    @staticmethod
    def _org_id_of(value: Any) -> Optional[int]:
        """A person's org_id as an int: Pipedrive returns an int or a dict with 'value'/'id'."""
        if isinstance(value, dict):
            value = value.get("value", value.get("id"))
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def link_person_to_organization(self, person_id: int, organization_id: int, overwrite: bool = False) -> bool:
        """
        Link a person to an organization in Pipedrive.

        The person is loaded first. Returns True when the person ends up in the organization
        (including when it already was), False when it failed or was skipped. A person who already
        belongs to another organization is only moved with overwrite=True. Never raises.
        """
        try:
            response = self._make_request("GET", f"persons/{person_id}")
            person = (response or {}).get("data")
            if not isinstance(person, dict):
                logger.error(f"❌ Could not load person {person_id}; not linking them to organization {organization_id}")
                return False

            current_org_id = self._org_id_of(person.get("org_id"))
            target_org_id = self._org_id_of(organization_id)
            if current_org_id is not None and current_org_id == target_org_id:
                logger.info(f"Person {person_id} already belongs to organization {organization_id}")
                return True

            if current_org_id is not None and not overwrite:
                logger.info(
                    f"Skip linking person {person_id} to organization {organization_id}: "
                    f"already in organization {current_org_id}"
                )
                return False

            update_data = {"org_id": organization_id}
            response = self._make_request("PUT", f"persons/{person_id}", update_data)

            if response and "data" in response:
                logger.info(f"✅ Linked person {person_id} to organization {organization_id}")
                return True

            logger.error(f"❌ Failed to link person {person_id} to organization {organization_id}")
            return False

        except Exception as e:
            logger.error(f"❌ Error linking person to organization: {e}")
            return False

    def attach_product_to_deal(
            self,
            deal_id: int,
            product_id: int,
            quantity: int = 1,
            item_price: Optional[float] = None,
            comments: Optional[str] = None,
            tax: float = 0,
            discount: float = 0,
            discount_type: str = "percentage"
    ) -> bool:
        """
        Attach a product to a deal
        If item_price is None, will fetch the product's default price
        """
        try:
            # If no price provided, get product's default price
            if item_price is None:
                item_price = self._get_product_default_price(product_id)
                if item_price is None:
                    logger.error(f"Could not determine price for product {product_id}")
                    return False

            product_data = {
                "product_id": product_id,
                "item_price": item_price,
                "quantity": quantity,
                "tax": tax,
                "discount": discount,
                "discount_type": discount_type
            }

            if comments:
                product_data["comments"] = comments

            response = self._make_request("POST", f"deals/{deal_id}/products", product_data)

            if response and "data" in response:
                logger.info(f"✅ Attached product {product_id} to deal {deal_id} at price {item_price}")
                return True
            return False

        except Exception as e:
            logger.error(f"❌ Error attaching product {product_id} to deal {deal_id}: {e}")
            return False

    def attach_multiple_products_to_deal(
            self,
            deal_id: int,
            products: List[ProductData]
    ) -> Dict[str, Any]:
        """
        Attach multiple products to a deal
        Returns summary of success/failure for each product
        """
        results = {
            "successful": [],
            "failed": [],
            "total_attempted": len(products),
            "success_count": 0,
            "failure_count": 0
        }

        for product_attachment in products:
            success = self.attach_product_to_deal(
                deal_id=deal_id,
                product_id=product_attachment.product_id,
                quantity=product_attachment.quantity,
                item_price=product_attachment.item_price,
                comments=product_attachment.comments,
                tax=product_attachment.tax,
                discount=product_attachment.discount,
                discount_type=product_attachment.discount_type
            )

            if success:
                results["successful"].append(product_attachment.product_id)
                results["success_count"] += 1
            else:
                results["failed"].append(product_attachment.product_id)
                results["failure_count"] += 1

        logger.info(
            f"📊 Batch attachment to deal {deal_id}: {results['success_count']}/{results['total_attempted']} successful")
        return results

    def _get_product_default_price(self, product_id: int) -> Optional[float]:
        """Get the default price for a product"""
        try:
            response = self._make_request("GET", f"products/{product_id}")
            if response and "data" in response:
                product_data = response["data"]
                prices = product_data.get("prices", [])
                if prices and len(prices) > 0:
                    return float(prices[0].get("price", 0))
            return None
        except Exception as e:
            logger.error(f"Error fetching product {product_id} default price: {e}")
            return None

    def update_person(self, person_id: int, person_data: PersonData) -> Optional[Dict[str, Any]]:
        """
        Update an existing person in Pipedrive

        Args:
            person_id: The Pipedrive person ID to update
            person_data: PersonData containing the updated information

        Returns:
            Updated person data from Pipedrive API, or None if failed
        """
        try:
            # Prepare update data
            update_data = {
                "name": person_data.name
            }

            if person_data.email:
                update_data["email"] = person_data.email

            if person_data.phone:
                update_data["phone"] = person_data.phone

            if person_data.tags:
                # Convert tags to comma-separated string
                if isinstance(person_data.tags, list):
                    update_data["label"] = ",".join(person_data.tags)
                else:
                    update_data["label"] = person_data.tags

            # Add custom fields if provided
            update_data.update(self._map_person_custom_fields(person_data.custom_fields))

            # Make the update request
            response = self._make_request("PUT", f"persons/{person_id}", update_data)

            if response and response.get("success"):
                logger.info(f"Successfully updated person {person_id} in Pipedrive")
                return response.get("data")
            else:
                logger.error(f"Failed to update person {person_id} in Pipedrive: {response}")
                return None

        except Exception as e:
            logger.error(f"Error updating person {person_id} in Pipedrive: {e}")
            return None

    def get_users(self) -> Optional[List[Dict[str, Any]]]:
        """
        Get all Pipedrive users

        Returns:
            List of user dicts from Pipedrive API, or None if failed
        """
        try:
            response = self._make_request("GET", "users")

            if response and response.get("success"):
                users = response.get("data", [])
                logger.info(f"Retrieved {len(users)} Pipedrive users")
                return users
            else:
                logger.error(f"Failed to get Pipedrive users: {response}")
                return None

        except Exception as e:
            logger.error(f"Error getting Pipedrive users: {str(e)}")
            return None

    def find_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """
        Find a Pipedrive user by email address

        Args:
            email: The email address to search for

        Returns:
            User dict if found, None otherwise
        """
        try:
            if not email:
                return None

            users = self.get_users()
            if not users:
                return None

            # Search for user with matching email
            email_lower = email.lower().strip()
            for user in users:
                user_email = user.get("email", "").lower().strip()
                if user_email == email_lower:
                    logger.info(f"Found Pipedrive user: {user.get('name')} (ID: {user.get('id')}) for email {email}")
                    return user

            logger.warning(f"No Pipedrive user found with email: {email}")
            return None

        except Exception as e:
            logger.error(f"Error finding user by email {email}: {str(e)}")
            return None

    def create_activity(
            self,
            subject: str,
            activity_type: str,
            due_date: Optional[str] = None,
            due_time: Optional[str] = None,
            duration: Optional[str] = None,
            deal_id: Optional[int] = None,
            person_id: Optional[int] = None,
            user_id: Optional[int] = None,
            note: Optional[str] = None,
            **kwargs
    ) -> Optional[Dict[str, Any]]:
        """
        Create an activity (task, call, meeting, etc.) in Pipedrive

        Args:
            subject: The subject/title of the activity
            activity_type: The type of activity (e.g., 'task', 'call', 'meeting')
            due_date: Due date in YYYY-MM-DD format
            due_time: Due time in HH:MM format
            duration: Duration in HH:MM format
            deal_id: ID of the deal this activity is related to
            person_id: ID of the person this activity is related to
            user_id: ID of the Pipedrive user this activity is assigned to
            note: Additional notes for the activity
            **kwargs: Additional fields to include in the activity

        Returns:
            Created activity data from Pipedrive API, or None if failed
        """
        try:
            activity_data = {
                "subject": subject,
                "type": activity_type,
            }

            if due_date:
                activity_data["due_date"] = due_date

            if due_time:
                activity_data["due_time"] = due_time

            if duration:
                activity_data["duration"] = duration

            if deal_id:
                activity_data["deal_id"] = deal_id

            if person_id:
                activity_data["person_id"] = person_id

            if user_id:
                activity_data["user_id"] = user_id

            if note:
                activity_data["note"] = note

            # Add any additional fields from kwargs
            activity_data.update(kwargs)

            response = self._make_request("POST", "activities", activity_data)

            if response and response.get("success"):
                activity = response["data"]
                logger.info(f"Activity created in Pipedrive: {subject} (ID: {activity['id']})")
                return activity
            else:
                logger.error(f"Failed to create activity in Pipedrive: {response}")
                return None

        except Exception as e:
            logger.error(f"Error creating activity in Pipedrive: {str(e)}")
            return None
