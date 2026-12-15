# Multiburo Pipedrive Integration

A Django-compatible Python package for seamless Pipedrive CRM integration.

## Features

- 🏷️ **Flexible tagging system** for person classification
- 🛡️ **Robust error handling** with custom exceptions
- 📊 **Comprehensive logging** for debugging and monitoring
- 🧪 **Thoroughly tested** with 95%+ test coverage

## Installation

### For Production
```bash
pip install mb-pipedrive-integration
```

### Local Development
```bash
git clone <repository-url>
cd mb-pipedrive-integration
uv sync --extra dev
uv run pre-commit install
```

## Quick Start

### 1. Configure Settings

#### Django Settings
```python
# settings.py
PIPEDRIVE_COMPANY_DOMAIN = "your-company"
PIPEDRIVE_API_TOKEN = "your-api-token"
PIPEDRIVE_DEFAULT_PIPELINE_ID = "1"
PIPEDRIVE_DEFAULT_STAGE_ID = "1"
PIPEDRIVE_CUSTOM_FIELDS = {
    "folder_number": "custom_field_hash_1",
    "folder_id": "custom_field_hash_2",
}
```

#### Environment Variables
```bash
export PIPEDRIVE_COMPANY_DOMAIN="your-company"
export PIPEDRIVE_API_TOKEN="your-api-token"
```

### 2. Basic Usage

```python
from mb_pipedrive_integration import PipedriveService, DealData, PersonData

# Initialize service
service = PipedriveService()

# Create a person
person = service.create_person(
    name="John Doe",
    email="john@example.com",
    tags=["Multiexpediente"]
)

# Create a deal
deal_data = DealData(
    title="Apartment Rental",
    folder_number=12345,
    folder_id="abc-123",
    tenant=PersonData(name="John Doe", email="john@example.com", tags=["INQUILINO"])
)

deal = service.create_deal(deal_data)
```

### 3. Django Integration with Celery

```python
# tasks.py
from celery import shared_task
from mb_pipedrive_integration import PipedriveService, DealData
from .adapters import FolderToPipedriveAdapter

@shared_task
def sync_folder_with_pipedrive(folder_id: str):
    folder = Folder.objects.get(id=folder_id)
    deal_data = FolderToPipedriveAdapter.to_deal_data(folder)
    
    service = PipedriveService()
    result = service.create_deal(deal_data)
    
    if result:
        folder.metadata['pipedrive_deal_id'] = result['id']
        folder.save()
```

## Role Mapping

The package automatically maps roles to Pipedrive tags:

| Role | Pipedrive Tag |
|------|---------------|
| `tenant` | INQUILINO |
| `advisor` | ASESOR INMOBILIARIO |
| `landlord` | PROPIETARIO |

## Error Handling

```python
from mb_pipedrive_integration.exceptions import (
    PipedriveAPIError,
    PipedriveNetworkError,
    PipedriveConfigError
)

try:
    person = service.create_person("John Doe")
except PipedriveAPIError as e:
    print(f"API Error: {e.status_code} - {e}")
except PipedriveNetworkError as e:
    print(f"Network Error: {e} (retried {e.retry_count} times)")
except PipedriveConfigError as e:
    print(f"Configuration Error: {e}")
```

## Organizations (since 1.3.0)

A deal's organization is the advisor's Multiburo organization, identified in Pipedrive by the
`mb_id` custom field (`PIPEDRIVE_CUSTOM_FIELDS["org_mb_id"]`). Organizations are never matched or
created by name.

- `mb_id` values are compared by whole comma-separated tokens, case-insensitively, so organizations
  merged by CX (`"uuid1, uuid2"`) are found by either id. A truncated last token does not match.
- `find_organizations_by_mb_id(mb_id)` searches `organizations/search`, confirms each candidate
  with `GET organizations/{id}` and, if none is confirmed, sweeps every organization. It returns
  all matches sorted by id and raises `PipedriveOrganizationLookupError` when it cannot tell.
- When several organizations share the `mb_id`, the one whose value is exactly that single id
  wins, then the lowest id. A warning is logged.
- Deleted organizations (`active_flag` false) are never used, even while the search index still
  returns them (e.g. the organization CX absorbed in a merge). A search candidate that answers
  404/410 (purged) is skipped too; the other candidates or the sweep decide.
- `PIPEDRIVE_CUSTOM_FIELDS["org_mb_id"]` is required for any of this. Without it,
  `get_or_create_organization` raises `PipedriveOrganizationLookupError(reason="config")`, and
  `create_deal` logs an error and creates the deal without an organization (retrying would never
  succeed). Make sure every environment defines it.
- No `POST` is resent after a read timeout or a dropped connection (only after a 429 or a connect
  timeout), because Pipedrive may already have processed it: a resent person, product line (which
  changes the deal value), note or activity would be duplicated. `GET`, `PUT` and `DELETE` keep
  retrying. A lost `POST organizations` raises `reason="create_failed"`; the next attempt finds the
  organization by `mb_id`. A lost `POST deals` (or `POST persons` while building the deal) makes
  `create_deal` return `None`.

#### Known limitation: concurrent creation

There is no lock between "no organization has this `mb_id`" and `POST organizations`. Two workers
resolving the same new `mb_id` at the same time can each create one. Right after creating it,
`get_or_create_organization` re-reads the `mb_id` with the authoritative paginated sweep (never
`organizations/search`, whose index lags and can hold only one of the two) and applies the same
tie-break, so both workers end up using the same organization (the lowest id) and a warning is
logged; the extra, empty organization stays in Pipedrive for CX to merge. If that re-read fails
(e.g. a 429), it raises a retryable `PipedriveOrganizationLookupError` instead of keeping its own
organization: no deal was created and the retry converges. To avoid it altogether,
serialize calls per `mb_id` in the consumer (e.g. `cache.add(f"pd-org:{mb_id}", ...)` around
`create_deal`).

### Optional settings

```python
# Django settings (or comma-separated environment variables with the same names)
PIPEDRIVE_INTERNAL_EMAIL_DOMAINS = ["multiburo.com.mx"]  # staff/lawyers: never linked to an org
PIPEDRIVE_INTERNAL_ORG_MB_IDS = ["<uuid>", ...]          # internal orgs: never used on a deal
```

Both default to empty. Domains match exactly (after the last `@`), lower-cased and without a
leading `@`; mb_ids are lower-cased.

### Behaviour changes in 1.3.0

1. `get_or_create_organization` without an `mb_id` returns `None` (it used to create the
   organization by name). It also returns `None` for an internal `mb_id`, and raises
   `PipedriveValidationError` for an `mb_id` containing `,`.
2. `get_or_create_organization` and `create_deal` can raise `PipedriveOrganizationLookupError`
   (a subclass of `PipedriveAPIError`, with `.mb_id` and `.reason`: `lookup_failed`, `network`,
   `config` or `create_failed`). It means the organization could not be resolved with certainty:
   no organization and no deal were created, and it is safe to retry. Every other `create_deal`
   error still returns `None`.
3. `link_person_to_organization(person_id, org_id, overwrite=False)` reads the person first and no
   longer moves a person who already belongs to another organization unless `overwrite=True`.
   `create_deal` always links with `overwrite=False`, and never links an advisor whose email is in
   an internal domain or when `DealData.link_advisor_to_organization` is `False` (new, default
   `True`: for a caller that knows the advisor is internal by something the library cannot see,
   such as a secondary email). The organization still goes on the deal.

`find_organization_by_mb_id` and `find_organization_by_custom_field` keep returning `None` on
errors; `find_organization_by_mb_id_or_raise` propagates them. The deal owner is not set by the
library.

## Fields set only when a deal is created (since 1.4.0)

`DealData.custom_fields` takes extra deal fields, keyed by the logical names of
`PIPEDRIVE_CUSTOM_FIELDS`. They go only in the `POST /deals` that creates the deal and are never
sent on a later update, so a value changed by hand in Pipedrive is not overwritten. A monetary
field's currency goes as `<name>_currency`. A name without a mapping is skipped with a warning
and the deal is still created.

Pipedrive rejects the whole deal (HTTP 400) when a key does not exist in the account, so if the
`POST /deals` fails with a 400 the deal is posted once more without these fields and an error is
logged. A wrong option id is not rejected: Pipedrive leaves that field empty without an error, so
check the option ids against `GET /dealFields` before configuring them.

```python
PIPEDRIVE_CUSTOM_FIELDS = {..., "advisor_commission_status": "<field key>"}

DealData(..., custom_fields={
    "advisor_commission_status": "<option id>",
    "advisor_commission_paid_amount": 0,
    "advisor_commission_paid_amount_currency": "MXN",
})
```

## Development

### Running Tests
```bash
# All tests
uv run pytest

# With coverage
uv run pytest --cov=mb_pipedrive_integration --cov-report=term-missing

# Integration tests (requires real API credentials)
uv run pytest tests/test_integration.py --integration
```

### Code Quality
```bash
# Run all pre-commit hooks
uv run pre-commit run --all-files

# Individual tools
uv run black .
uv run flake8
uv run mypy mb_pipedrive_integration/
```

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests for new functionality
5. Ensure all tests pass
6. Run pre-commit hooks
7. Submit a pull request

## License

**MIT License**

Copyright © 2025 Multiburó

See the [LICENSE](LICENSE) file for details.

## Support

For questions or issues, please open an issue on GitHub.