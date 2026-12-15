"""MB-734: fields sent only when a deal is created (DealData.custom_fields)."""
import json

import pytest
import responses

from mb_pipedrive_integration import PipedriveConfig, PipedriveService
from mb_pipedrive_integration.dataclasses import DealData

COMMISSION_FIELDS = {
    "advisor_commission_status": "125",
    "advisor_commission_paid_amount": 0,
    "advisor_commission_paid_amount_currency": "MXN",
    "payment_status": 105,
}


@pytest.fixture
def service():
    return PipedriveService(
        config=PipedriveConfig(
            domain="test-domain",
            api_token="test-token",
            custom_fields={
                "folder_number": "folder_hash",
                "folder_id": "folder_id_hash",
                "org_mb_id": "org_mb_hash",
                "advisor_commission_status": "status_hash",
                "advisor_commission_paid_amount": "amount_hash",
                "payment_status": "payment_hash",
            },
        )
    )


def _mock_deal_post(base_url):
    responses.add(responses.POST, f"{base_url}/deals", json={"success": True, "data": {"id": 789}}, status=200)
    responses.add(responses.POST, f"{base_url}/notes", json={"success": True, "data": {"id": 1}}, status=200)


def _deal_post_body():
    calls = [c for c in responses.calls if c.request.method == "POST" and c.request.url.endswith("/deals")]
    assert len(calls) == 1
    return json.loads(calls[0].request.body)


@responses.activate
def test_creation_fields_are_sent_with_their_pipedrive_keys(service):
    _mock_deal_post(service.base_url)

    service.create_deal(DealData(title="1", folder_number=1, folder_id="f-1", custom_fields=COMMISSION_FIELDS))

    body = _deal_post_body()
    assert body["status_hash"] == "125"
    assert body["amount_hash"] == 0
    assert body["amount_hash_currency"] == "MXN"
    assert body["payment_hash"] == 105


@responses.activate
def test_unmapped_names_are_skipped_without_failing_the_deal(service, caplog):
    _mock_deal_post(service.base_url)

    result = service.create_deal(
        DealData(title="1", folder_number=1, folder_id="f-1", custom_fields={"unknown": 1, "unknown_currency": "MXN"})
    )

    assert result["id"] == 789
    body = _deal_post_body()
    assert "unknown" not in body and "unknown_currency" not in body
    assert "No mapping for deal custom field 'unknown'" in caplog.text


@responses.activate
def test_core_fields_win_over_a_creation_field_with_the_same_name(service):
    _mock_deal_post(service.base_url)

    service.create_deal(DealData(title="1", folder_number=7, folder_id="f-1", custom_fields={"folder_number": 999}))

    assert _deal_post_body()["folder_hash"] == 7


@responses.activate
def test_without_creation_fields_the_post_is_unchanged(service):
    _mock_deal_post(service.base_url)

    service.create_deal(DealData(title="1", folder_number=1, folder_id="f-1"))

    body = _deal_post_body()
    assert not {"status_hash", "amount_hash", "amount_hash_currency", "payment_hash"} & body.keys()


@responses.activate
def test_later_updates_never_send_creation_fields(service):
    responses.add(responses.PUT, f"{service.base_url}/deals/789", json={"success": True, "data": {}}, status=200)

    service.update_deal_stage(789, "3")
    service.close_deal(789)

    for call in responses.calls:
        body = json.loads(call.request.body or "{}")
        assert not {"status_hash", "amount_hash", "amount_hash_currency", "payment_hash"} & body.keys()


INVALID_FIELD_400 = {"success": False, "error": "Invalid field(s) in the payload: status_hash", "code": "ERR_SCHEMA_VALIDATION_FAILED"}


def _deal_post_bodies():
    return [
        json.loads(c.request.body)
        for c in responses.calls
        if c.request.method == "POST" and c.request.url.endswith("/deals")
    ]


@responses.activate
def test_a_400_retries_once_without_the_creation_fields(service, caplog):
    responses.add(responses.POST, f"{service.base_url}/deals", json=INVALID_FIELD_400, status=400)
    _mock_deal_post(service.base_url)

    deal = service.create_deal(DealData(title="1", folder_number=1, folder_id="f-1", custom_fields=COMMISSION_FIELDS))

    assert deal == {"id": 789}
    first, second = _deal_post_bodies()
    assert first["status_hash"] == "125" and first["folder_hash"] == 1
    assert not {"status_hash", "amount_hash", "amount_hash_currency", "payment_hash"} & set(second)
    assert second["folder_hash"] == 1 and second["folder_id_hash"] == "f-1"
    assert any(r.levelname == "ERROR" and "creation-only fields" in r.message for r in caplog.records)


@responses.activate
def test_a_400_without_creation_fields_is_not_retried(service):
    responses.add(responses.POST, f"{service.base_url}/deals", json=INVALID_FIELD_400, status=400)

    assert service.create_deal(DealData(title="1", folder_number=1, folder_id="f-1")) is None
    assert len(_deal_post_bodies()) == 1


@responses.activate
def test_a_failed_retry_returns_none_without_a_third_post(service):
    responses.add(responses.POST, f"{service.base_url}/deals", json=INVALID_FIELD_400, status=400)
    responses.add(responses.POST, f"{service.base_url}/deals", json=INVALID_FIELD_400, status=400)

    deal = service.create_deal(DealData(title="1", folder_number=1, folder_id="f-1", custom_fields=COMMISSION_FIELDS))

    assert deal is None
    assert len(_deal_post_bodies()) == 2


@responses.activate
def test_a_server_error_is_not_retried_without_the_fields(service):
    responses.add(responses.POST, f"{service.base_url}/deals", json={"success": False}, status=500)

    deal = service.create_deal(DealData(title="1", folder_number=1, folder_id="f-1", custom_fields=COMMISSION_FIELDS))

    assert deal is None
    assert all("status_hash" in body for body in _deal_post_bodies())
