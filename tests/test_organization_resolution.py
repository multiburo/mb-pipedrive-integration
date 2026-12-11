"""
MB-732: resolving a deal's organization by mb_id.

Everything runs against `responses` (no network). Every failure case also checks that no
organization and no deal was POSTed.
"""

import json
import logging
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import responses

import mb_pipedrive_integration
from mb_pipedrive_integration import PipedriveService
from mb_pipedrive_integration.dataclasses import (
    DealData,
    OrganizationData,
    PersonData,
    PipedriveConfig,
)
from mb_pipedrive_integration.exceptions import (
    PipedriveAPIError,
    PipedriveError,
    PipedriveOrganizationLookupError,
    PipedriveValidationError,
)

H = "org_mb_hash"  # the org mb_id field hash configured in conftest.mock_config


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """_make_request backs off with time.sleep on 429/timeouts; not needed in tests."""
    monkeypatch.setattr("mb_pipedrive_integration.services.time.sleep", lambda _s: None)


@pytest.fixture
def svc(mock_service):
    return mock_service


def url(svc, path):
    return f"{svc.base_url}/{path}"


def search_items(*items):
    return {
        "success": True,
        "data": {"items": [{"result_score": 1, "item": item} for item in items]},
        "additional_data": {"pagination": {"more_items_in_collection": False}},
    }


def page(orgs, more=False, next_start=None):
    pagination = {"more_items_in_collection": more}
    if next_start is not None:
        pagination["next_start"] = next_start
    return {"success": True, "data": orgs, "additional_data": {"pagination": pagination}}


def add_search(svc, *items):
    responses.add(responses.GET, url(svc, "organizations/search"), json=search_items(*items))


def add_org(svc, org_id, mb_value, name=None):
    responses.add(
        responses.GET,
        url(svc, f"organizations/{org_id}"),
        json={
            "success": True,
            "data": {"id": org_id, "name": name or f"Org {org_id}", H: mb_value},
        },
    )


def add_sweep(svc, orgs, more=False, next_start=None):
    responses.add(responses.GET, url(svc, "organizations"), json=page(orgs, more, next_start))


def calls(method, path_suffix=None):
    found = []
    for call in responses.calls:
        if call.request.method != method:
            continue
        path = urlparse(call.request.url).path
        if path_suffix is None or path.endswith(path_suffix):
            found.append(call)
    return found


def posted(path_suffix):
    return calls("POST", path_suffix)


def body(call):
    return json.loads(call.request.body.decode("utf-8"))


# --------------------------------------------------------------------------- #
# LIB-1 tokens
# --------------------------------------------------------------------------- #
class TestMbIdTokens:
    def test_split_strip_lower(self):
        assert PipedriveService._mb_id_tokens("a, b") == {"a", "b"}
        assert PipedriveService._mb_id_tokens("  A ,B  ") == {"a", "b"}
        assert PipedriveService._mb_id_tokens("UUID-1") == {"uuid-1"}

    @pytest.mark.parametrize("value", [None, "", "   ", ",", " , ,"])
    def test_empty(self, value):
        assert PipedriveService._mb_id_tokens(value) == frozenset()

    def test_whole_token_only(self):
        assert "12" not in PipedriveService._mb_id_tokens("123")
        assert "12" not in PipedriveService._mb_id_tokens("a, 123")
        assert "b" in PipedriveService._mb_id_tokens("a, B")

    def test_truncated_last_token_does_not_match(self):
        assert "abcd" not in PipedriveService._mb_id_tokens("x, abc")

    def test_non_string_value(self):
        assert PipedriveService._mb_id_tokens(123) == {"123"}


# --------------------------------------------------------------------------- #
# LIB-2 find_organizations_by_mb_id
# --------------------------------------------------------------------------- #
class TestFindOrganizationsByMbId:
    @responses.activate
    def test_exact_value_confirmed_without_sweep(self, svc):
        add_search(svc, {"id": 10, "name": "A", "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")

        result = svc.find_organizations_by_mb_id("uuid-a")

        assert [org["id"] for org in result] == [10]
        # search query is urlencoded with the agreed parameters
        query = parse_qs(urlparse(responses.calls[0].request.url).query)
        assert query == {
            "term": ["uuid-a"],
            "fields": ["custom_fields"],
            "exact_match": ["false"],
            "limit": ["100"],
        }
        # confirmed by the GET, so no sweep
        assert not calls("GET", "/organizations")

    @responses.activate
    def test_merged_value_found_by_second_token_case_insensitive(self, svc):
        add_search(svc, {"id": 11, "custom_fields": ["uuid-x, UUID-B"]})
        add_org(svc, 11, "uuid-x, UUID-B")

        result = svc.find_organizations_by_mb_id("uuid-b")

        assert [org["id"] for org in result] == [11]

    @responses.activate
    def test_one_char_mb_id_skips_search_and_sweeps(self, svc):
        # Pipedrive rejects 1-char terms without exact_match, so they go straight to the sweep
        add_sweep(svc, [{"id": 11, H: "x, B"}])

        result = svc.find_organizations_by_mb_id("b")

        assert [org["id"] for org in result] == [11]
        assert not calls("GET", "/organizations/search")

    @responses.activate
    def test_truncated_value_does_not_match(self, svc):
        add_search(svc, {"id": 12, "custom_fields": ["x, abc"]})
        add_sweep(svc, [{"id": 12, H: "x, abc"}])

        assert svc.find_organizations_by_mb_id("abcd") == []
        # prefilter: the item's values do not hold the token, so it is never loaded
        assert not calls("GET", "/organizations/12")

    @responses.activate
    def test_search_false_positive_not_confirmed(self, svc):
        # stale index says uuid-a, the organization itself no longer has it
        add_search(svc, {"id": 13, "custom_fields": ["uuid-a"]})
        add_org(svc, 13, "other-uuid")
        add_sweep(svc, [{"id": 13, H: "other-uuid"}])

        assert svc.find_organizations_by_mb_id("uuid-a") == []

    @responses.activate
    def test_search_lagging_sweep_finds_across_pages(self, svc):
        add_search(svc)  # index has not caught up
        add_sweep(svc, [{"id": 1, H: "nope"}], more=True, next_start=100)
        add_sweep(svc, [{"id": 200, H: "zz, UUID-N"}])

        result = svc.find_organizations_by_mb_id("uuid-n")

        assert [org["id"] for org in result] == [200]
        sweep_calls = calls("GET", "/organizations")
        assert len(sweep_calls) == 2
        assert parse_qs(urlparse(sweep_calls[1].request.url).query)["start"] == ["100"]

    @responses.activate
    def test_prefilter_skips_items_without_the_token(self, svc):
        add_search(
            svc,
            {"id": 20, "custom_fields": ["unrelated", "uuid-ab"]},
            {"id": 21, "custom_fields": [{"value": "uuid-a"}]},
        )
        add_org(svc, 21, "uuid-a")

        result = svc.find_organizations_by_mb_id("uuid-a")

        assert [org["id"] for org in result] == [21]
        assert not calls("GET", "/organizations/20")

    @responses.activate
    def test_results_sorted_by_id(self, svc):
        add_search(
            svc, {"id": 50, "custom_fields": ["uuid-d"]}, {"id": 40, "custom_fields": ["x, uuid-d"]}
        )
        add_org(svc, 50, "uuid-d")
        add_org(svc, 40, "x, uuid-d")

        assert [org["id"] for org in svc.find_organizations_by_mb_id("uuid-d")] == [40, 50]

    def test_empty_mb_id_is_a_validation_error(self, svc):
        with pytest.raises(PipedriveValidationError):
            svc.find_organizations_by_mb_id("  ")


# --------------------------------------------------------------------------- #
# LIB-3 lookup failures -> PipedriveOrganizationLookupError, nothing created
# --------------------------------------------------------------------------- #
ORG = OrganizationData(name="Inmobiliaria", custom_fields={"mb_id": "uuid-a"})


def _search_success_false(svc):
    responses.add(
        responses.GET, url(svc, "organizations/search"), json={"success": False, "error": "x"}
    )


def _search_500(svc):
    responses.add(
        responses.GET, url(svc, "organizations/search"), json={"error": "boom"}, status=500
    )


def _search_429(svc):
    responses.add(
        responses.GET, url(svc, "organizations/search"), json={"error": "slow down"}, status=429
    )


def _search_timeout(svc):
    responses.add(
        responses.GET, url(svc, "organizations/search"), body=requests.exceptions.Timeout()
    )


def _search_connection_error(svc):
    responses.add(
        responses.GET, url(svc, "organizations/search"), body=requests.exceptions.ConnectionError()
    )


def _confirmation_fails(svc):
    add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
    responses.add(responses.GET, url(svc, "organizations/10"), json={"success": False})


def _sweep_page_fails(svc):
    add_search(svc)
    responses.add(responses.GET, url(svc, "organizations"), json={"success": False})


def _second_sweep_page_500(svc):
    add_search(svc)
    add_sweep(svc, [{"id": 1, H: "other"}], more=True)
    responses.add(responses.GET, url(svc, "organizations"), json={"error": "boom"}, status=500)


def _redirect(svc):
    responses.add(
        responses.GET,
        url(svc, "organizations/search"),
        status=302,
        headers={"Location": "https://elsewhere.example/v1/organizations/search"},
    )


FAILURES = [
    ("search_success_false", _search_success_false, "lookup_failed"),
    ("search_500", _search_500, "lookup_failed"),
    ("search_redirect", _redirect, "lookup_failed"),
    ("search_429_exhausted", _search_429, "network"),
    ("search_timeout", _search_timeout, "network"),
    ("search_connection_error", _search_connection_error, "network"),
    ("confirmation_get_none", _confirmation_fails, "lookup_failed"),
    ("sweep_page_none", _sweep_page_fails, "lookup_failed"),
    ("second_sweep_page_500", _second_sweep_page_500, "lookup_failed"),
]


class TestLookupFailures:
    @pytest.mark.parametrize("name,arrange,reason", FAILURES, ids=[f[0] for f in FAILURES])
    @responses.activate
    def test_get_or_create_raises_and_creates_nothing(self, svc, name, arrange, reason):
        arrange(svc)

        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.get_or_create_organization(ORG)

        assert excinfo.value.reason == reason
        assert excinfo.value.mb_id == "uuid-a"
        assert isinstance(excinfo.value, PipedriveAPIError)
        assert not posted("/organizations")

    @responses.activate
    def test_429_keeps_status_code(self, svc):
        _search_429(svc)
        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.find_organizations_by_mb_id("uuid-a")
        assert excinfo.value.status_code == 429
        assert len(calls("GET", "/organizations/search")) == 3  # _make_request's own retries

    @responses.activate
    def test_missing_org_mb_id_mapping_is_config_error(self, svc):
        svc.config.custom_fields = {"folder_number": "f"}

        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.get_or_create_organization(ORG)

        assert excinfo.value.reason == "config"
        assert len(responses.calls) == 0

    @responses.activate
    def test_no_custom_fields_at_all_is_config_error(self, svc):
        svc.config.custom_fields = None
        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.find_organizations_by_mb_id("uuid-a")
        assert excinfo.value.reason == "config"

    @pytest.mark.parametrize("name,arrange,reason", FAILURES, ids=[f[0] for f in FAILURES])
    @responses.activate
    def test_create_deal_propagates_and_posts_no_deal(self, svc, name, arrange, reason):
        responses.add(
            responses.GET, url(svc, "persons/search"), json={"success": True, "data": {"items": []}}
        )
        responses.add(
            responses.POST, url(svc, "persons"), json={"success": True, "data": {"id": 123}}
        )
        arrange(svc)
        deal = DealData(
            title="Deal",
            folder_number=1,
            folder_id="f-1",
            advisor=PersonData(name="Asesor", email="asesor@inmo.mx"),
            organization=ORG,
        )

        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.create_deal(deal)

        assert excinfo.value.reason == reason
        assert not posted("/deals")
        assert not posted("/organizations")
        assert not calls("PUT")
        # The org is resolved before any person: a retry cannot duplicate persons without email
        assert not posted("/persons")
        assert not calls("GET", "/persons/search")


# --------------------------------------------------------------------------- #
# LIB-4 get_or_create_organization
# --------------------------------------------------------------------------- #
class TestGetOrCreateOrganization:
    @pytest.mark.parametrize(
        "custom_fields", [None, {}, {"mb_id": None}, {"mb_id": "   "}, {"other": "x"}]
    )
    @responses.activate
    def test_without_mb_id_returns_none_without_requests(self, svc, custom_fields):
        assert (
            svc.get_or_create_organization(
                OrganizationData(name="Solo nombre", custom_fields=custom_fields)
            )
            is None
        )
        assert len(responses.calls) == 0

    @responses.activate
    def test_mb_id_with_comma_is_validation_error(self, svc):
        with pytest.raises(PipedriveValidationError):
            svc.get_or_create_organization(
                OrganizationData(name="X", custom_fields={"mb_id": "a, b"})
            )
        assert len(responses.calls) == 0

    @pytest.mark.parametrize(
        "mb_id", ["internal-org-uuid", "INTERNAL-ORG-UUID", "  Internal-Org-Uuid "]
    )
    @responses.activate
    def test_internal_org_returns_none_without_requests(self, svc, mb_id):
        assert (
            svc.get_or_create_organization(
                OrganizationData(name="MB", custom_fields={"mb_id": mb_id})
            )
            is None
        )
        assert len(responses.calls) == 0

    @responses.activate
    def test_single_match_is_reused(self, svc):
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")

        result = svc.get_or_create_organization(ORG)

        assert result["id"] == 10
        assert not posted("/organizations")

    @responses.activate
    def test_merged_org_is_reused(self, svc):
        add_search(svc, {"id": 11, "custom_fields": ["uuid-x, uuid-a"]})
        add_org(svc, 11, "uuid-x, uuid-a")

        assert svc.get_or_create_organization(ORG)["id"] == 11
        assert not posted("/organizations")

    @responses.activate
    def test_tie_prefers_exact_single_token_value(self, svc, caplog):
        add_search(
            svc, {"id": 40, "custom_fields": ["x, uuid-d"]}, {"id": 50, "custom_fields": ["uuid-d"]}
        )
        add_org(svc, 40, "x, uuid-d")
        add_org(svc, 50, "UUID-D")

        with caplog.at_level(logging.WARNING, logger="mb_pipedrive_integration.services"):
            result = svc.get_or_create_organization(
                OrganizationData(name="D", custom_fields={"mb_id": "uuid-d"})
            )

        assert result["id"] == 50
        assert "share mb_id=uuid-d" in caplog.text
        assert "[40, 50]" in caplog.text
        assert not posted("/organizations")

    @responses.activate
    def test_tie_without_exact_value_takes_lowest_id(self, svc, caplog):
        add_search(
            svc,
            {"id": 50, "custom_fields": ["a, uuid-d"]},
            {"id": 40, "custom_fields": ["b, uuid-d"]},
        )
        add_org(svc, 50, "a, uuid-d")
        add_org(svc, 40, "b, uuid-d")

        with caplog.at_level(logging.WARNING, logger="mb_pipedrive_integration.services"):
            result = svc.get_or_create_organization(
                OrganizationData(name="D", custom_fields={"mb_id": "uuid-d"})
            )

        assert result["id"] == 40
        assert "share mb_id" in caplog.text

    @responses.activate
    def test_tie_between_exact_values_takes_lowest_id(self, svc):
        add_search(
            svc, {"id": 50, "custom_fields": ["uuid-d"]}, {"id": 40, "custom_fields": ["uuid-d"]}
        )
        add_org(svc, 50, "uuid-d")
        add_org(svc, 40, "uuid-d")

        result = svc.get_or_create_organization(
            OrganizationData(name="D", custom_fields={"mb_id": "uuid-d"})
        )

        assert result["id"] == 40

    @responses.activate
    def test_none_found_creates_with_mb_id(self, svc):
        add_search(svc)
        add_sweep(svc, [])
        responses.add(
            responses.POST, url(svc, "organizations"), json={"success": True, "data": {"id": 77}}
        )

        result = svc.get_or_create_organization(ORG)

        assert result["id"] == 77
        assert len(posted("/organizations")) == 1
        assert body(posted("/organizations")[0]) == {"name": "Inmobiliaria", H: "uuid-a"}

    @pytest.mark.parametrize(
        "create_response",
        [
            {"json": {"error": "boom"}, "status": 500},
            {"json": {"success": False, "error": "nope"}, "status": 200},
        ],
    )
    @responses.activate
    def test_create_failure_raises_create_failed(self, svc, create_response):
        add_search(svc)
        add_sweep(svc, [])
        responses.add(responses.POST, url(svc, "organizations"), **create_response)

        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.get_or_create_organization(ORG)

        assert excinfo.value.reason == "create_failed"
        assert excinfo.value.mb_id == "uuid-a"


# --------------------------------------------------------------------------- #
# LIB-5 link_person_to_organization
# --------------------------------------------------------------------------- #
def add_person(svc, person_id, org_id):
    responses.add(
        responses.GET,
        url(svc, f"persons/{person_id}"),
        json={"success": True, "data": {"id": person_id, "name": "P", "org_id": org_id}},
    )


def add_person_put(svc, person_id, org_id):
    responses.add(
        responses.PUT,
        url(svc, f"persons/{person_id}"),
        json={"success": True, "data": {"id": person_id, "org_id": org_id}},
    )


class TestLinkPersonToOrganization:
    @pytest.mark.parametrize("current", [456, "456", {"value": 456, "name": "Org"}, {"id": 456}])
    @responses.activate
    def test_already_in_target_org(self, svc, current):
        add_person(svc, 123, current)

        assert svc.link_person_to_organization(123, 456) is True
        assert not calls("PUT")

    @responses.activate
    def test_other_org_without_overwrite_is_skipped(self, svc):
        add_person(svc, 123, {"value": 999, "name": "Z"})

        assert svc.link_person_to_organization(123, 456) is False
        assert not calls("PUT")

    @responses.activate
    def test_other_org_with_overwrite_is_moved(self, svc):
        add_person(svc, 123, 999)
        add_person_put(svc, 123, 456)

        assert svc.link_person_to_organization(123, 456, overwrite=True) is True
        assert body(calls("PUT")[0]) == {"org_id": 456}

    @pytest.mark.parametrize("current", [None, {"value": None}, ""])
    @responses.activate
    def test_person_without_org_is_linked(self, svc, current):
        add_person(svc, 123, current)
        add_person_put(svc, 123, 456)

        assert svc.link_person_to_organization(123, 456) is True
        assert len(calls("PUT")) == 1

    @pytest.mark.parametrize(
        "get_response",
        [
            {"json": {"error": "boom"}, "status": 500},
            {"json": {"success": False}, "status": 200},
            {"json": {"success": True, "data": None}, "status": 200},
        ],
    )
    @responses.activate
    def test_get_failure_does_not_put(self, svc, get_response):
        responses.add(responses.GET, url(svc, "persons/123"), **get_response)

        assert svc.link_person_to_organization(123, 456) is False
        assert not calls("PUT")

    @responses.activate
    def test_put_failure_returns_false(self, svc):
        add_person(svc, 123, None)
        responses.add(responses.PUT, url(svc, "persons/123"), json={"error": "bad"}, status=400)

        assert svc.link_person_to_organization(123, 456) is False


# --------------------------------------------------------------------------- #
# LIB-6 create_deal
# --------------------------------------------------------------------------- #
def add_person_flow(svc, person_id=123):
    responses.add(
        responses.GET, url(svc, "persons/search"), json={"success": True, "data": {"items": []}}
    )
    responses.add(
        responses.POST, url(svc, "persons"), json={"success": True, "data": {"id": person_id}}
    )


def add_deal_flow(svc):
    responses.add(responses.POST, url(svc, "deals"), json={"success": True, "data": {"id": 789}})
    responses.add(responses.POST, url(svc, "notes"), json={"success": True, "data": {"id": 1}})


def make_deal(advisor_email="asesor@inmo.mx", org=ORG):
    return DealData(
        title="Deal",
        folder_number=1,
        folder_id="f-1",
        advisor=PersonData(name="Asesor", email=advisor_email) if advisor_email else None,
        organization=org,
    )


class TestCreateDealOrganization:
    @responses.activate
    def test_existing_org_used_and_new_advisor_linked(self, svc):
        add_person_flow(svc)
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")
        add_person(svc, 123, None)
        add_person_put(svc, 123, 10)
        add_deal_flow(svc)

        assert svc.create_deal(make_deal())["id"] == 789

        deal_body = body(posted("/deals")[0])
        assert deal_body["org_id"] == 10
        assert deal_body["person_id"] == 123
        assert not posted("/organizations")
        assert body(calls("PUT", "/persons/123")[0]) == {"org_id": 10}

    @responses.activate
    def test_internal_org_goes_without_org_id(self, svc):
        add_person_flow(svc)
        add_deal_flow(svc)

        org = OrganizationData(name="MULTIBURO", custom_fields={"mb_id": "INTERNAL-ORG-UUID"})
        assert svc.create_deal(make_deal(org=org))["id"] == 789

        assert "org_id" not in body(posted("/deals")[0])
        assert not [c for c in responses.calls if "/organizations" in c.request.url]
        assert not calls("PUT")

    @responses.activate
    def test_org_without_mb_id_goes_without_org_id(self, svc):
        add_person_flow(svc)
        add_deal_flow(svc)

        org = OrganizationData(name="Solo nombre")
        assert svc.create_deal(make_deal(org=org))["id"] == 789

        assert "org_id" not in body(posted("/deals")[0])
        assert not [c for c in responses.calls if "/organizations" in c.request.url]

    @responses.activate
    def test_mb_id_with_comma_creates_deal_without_org(self, svc, caplog):
        add_person_flow(svc)
        add_deal_flow(svc)

        org = OrganizationData(name="Fusion", custom_fields={"mb_id": "a, b"})
        with caplog.at_level(logging.WARNING, logger="mb_pipedrive_integration.services"):
            assert svc.create_deal(make_deal(org=org))["id"] == 789

        assert "org_id" not in body(posted("/deals")[0])
        assert "Invalid organization" in caplog.text

    @pytest.mark.parametrize("email", ["abogado@multiburo.com.mx", "Abogado@MULTIBURO.com.mx"])
    @responses.activate
    def test_internal_advisor_is_not_linked(self, svc, email):
        add_person_flow(svc)
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")
        add_deal_flow(svc)

        assert svc.create_deal(make_deal(advisor_email=email))["id"] == 789

        assert body(posted("/deals")[0])["org_id"] == 10
        assert not calls("GET", "/persons/123")
        assert not calls("PUT")

    @responses.activate
    def test_caller_flag_keeps_an_advisor_unlinked_but_the_org_on_the_deal(self, svc):
        """Review P2: the caller knows the advisor is internal by something the library cannot see
        (an internal secondary email): the org stays on the deal, the advisor is not linked."""
        add_person_flow(svc)
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")
        add_deal_flow(svc)

        deal = make_deal(advisor_email="asesor@inmo.mx")
        deal.link_advisor_to_organization = False
        assert svc.create_deal(deal)["id"] == 789

        assert body(posted("/deals")[0])["org_id"] == 10
        assert not calls("GET", "/persons/123")
        assert not calls("PUT")

    def test_link_advisor_to_organization_defaults_to_true(self):
        assert make_deal().link_advisor_to_organization is True

    @responses.activate
    def test_advisor_in_other_org_is_not_moved(self, svc):
        add_person_flow(svc)
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")
        add_person(svc, 123, {"value": 999})
        add_deal_flow(svc)

        assert svc.create_deal(make_deal())["id"] == 789

        assert body(posted("/deals")[0])["org_id"] == 10
        assert not calls("PUT")

    @responses.activate
    def test_deal_body_has_no_owner(self, svc):
        add_person_flow(svc)
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")
        add_person(svc, 123, 10)
        add_deal_flow(svc)

        svc.create_deal(make_deal())

        deal_body = body(posted("/deals")[0])
        assert "user_id" not in deal_body
        assert "owner_id" not in deal_body

    @responses.activate
    def test_person_error_still_returns_none(self, svc):
        responses.add(responses.GET, url(svc, "persons/search"), json={"error": "boom"}, status=500)

        # No org: the organization is resolved before the persons, so this isolates the person error
        assert svc.create_deal(make_deal(org=None)) is None
        assert not posted("/deals")

    @responses.activate
    def test_person_error_after_resolving_the_org_still_returns_none(self, svc):
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")
        responses.add(responses.GET, url(svc, "persons/search"), json={"error": "boom"}, status=500)

        assert svc.create_deal(make_deal()) is None
        assert not posted("/deals")
        assert not posted("/organizations")

    @responses.activate
    def test_new_org_created_once_with_mb_id(self, svc):
        add_person_flow(svc)
        add_search(svc)
        add_sweep(svc, [])
        responses.add(
            responses.POST, url(svc, "organizations"), json={"success": True, "data": {"id": 77}}
        )
        add_person(svc, 123, None)
        add_person_put(svc, 123, 77)
        add_deal_flow(svc)

        assert svc.create_deal(make_deal())["id"] == 789

        assert len(posted("/organizations")) == 1
        assert body(posted("/deals")[0])["org_id"] == 77


# --------------------------------------------------------------------------- #
# LIB-7 backwards compatibility and config
# --------------------------------------------------------------------------- #
class TestCompatibility:
    @responses.activate
    def test_find_organization_by_mb_id_returns_none_on_error(self, svc):
        _search_500(svc)
        assert svc.find_organization_by_mb_id("uuid-a") is None

    @responses.activate
    def test_find_organization_by_mb_id_or_raise_propagates(self, svc):
        _search_500(svc)
        with pytest.raises(PipedriveOrganizationLookupError):
            svc.find_organization_by_mb_id_or_raise("uuid-a")

    @responses.activate
    def test_lookup_error_message_does_not_repeat_http_suffix(self, svc):
        _search_500(svc)
        with pytest.raises(PipedriveOrganizationLookupError) as exc_info:
            svc.find_organization_by_mb_id_or_raise("uuid-a")
        message = str(exc_info.value)
        assert exc_info.value.status_code == 500
        assert message.count("HTTP 500") == 1, message

    def test_lookup_error_appends_http_suffix_when_missing(self):
        exc = PipedriveOrganizationLookupError("lookup failed", mb_id="x", status_code=503)
        assert str(exc) == "lookup failed (HTTP 503)"

    @responses.activate
    def test_find_organization_by_mb_id_or_raise_none_when_absent(self, svc):
        add_search(svc)
        add_sweep(svc, [])
        assert svc.find_organization_by_mb_id_or_raise("uuid-a") is None

    @responses.activate
    def test_find_organization_by_mb_id_uses_tie_break(self, svc):
        add_search(
            svc, {"id": 50, "custom_fields": ["uuid-d"]}, {"id": 40, "custom_fields": ["x, uuid-d"]}
        )
        add_org(svc, 50, "uuid-d")
        add_org(svc, 40, "x, uuid-d")
        assert svc.find_organization_by_mb_id("uuid-d")["id"] == 50

    @responses.activate
    def test_find_organization_by_custom_field_returns_none_on_error(self, svc):
        responses.add(responses.GET, url(svc, "organizations"), json={"error": "boom"}, status=500)
        assert svc.find_organization_by_custom_field("mb_id", "uuid-a") is None

    @responses.activate
    def test_find_organization_by_custom_field_matches_tokens(self, svc):
        add_sweep(svc, [{"id": 1, H: "uuid-ab"}, {"id": 2, H: "uuid-x, UUID-A"}])
        assert svc.find_organization_by_custom_field("mb_id", "uuid-a")["id"] == 2

    @responses.activate
    def test_find_organization_by_name_urlencodes_term(self, svc):
        responses.add(
            responses.GET,
            url(svc, "organizations/search"),
            json=search_items({"id": 5, "name": "A & B #1"}),
        )
        assert svc.find_organization_by_name("A & B #1")["id"] == 5
        assert parse_qs(urlparse(responses.calls[0].request.url).query) == {"term": ["A & B #1"]}

    def test_lookup_error_is_an_api_error_and_exported(self):
        err = PipedriveOrganizationLookupError("x", mb_id="m", reason="network", status_code=429)
        assert isinstance(err, PipedriveAPIError)
        assert isinstance(err, PipedriveError)
        assert (err.mb_id, err.reason, err.status_code) == ("m", "network", 429)
        assert (
            mb_pipedrive_integration.PipedriveOrganizationLookupError
            is PipedriveOrganizationLookupError
        )
        assert "PipedriveOrganizationLookupError" in mb_pipedrive_integration.__all__
        assert mb_pipedrive_integration.__version__ == "1.4.0"

    def test_lookup_error_default_reason(self):
        assert PipedriveOrganizationLookupError("x").reason == "lookup_failed"

    def test_lookup_error_redacts_token(self):
        err = PipedriveOrganizationLookupError(
            "failed api_token=secret123", response_data={"x-api-token": "secret123"}
        )
        assert "secret123" not in str(err)
        assert "secret123" not in repr(err.args)
        assert err.response_data == {"x-api-token": "[REDACTED]"}


class TestConfig:
    def test_old_positional_construction_still_works(self):
        config = PipedriveConfig("d", "t", "2", "3", {"org_mb_id": "h"}, {"p": "1"})
        assert config.default_stage_id == "3"
        assert config.internal_email_domains == ()
        assert config.internal_org_mb_ids == frozenset()
        assert config.is_internal_email("a@multiburo.com.mx") is False
        assert config.is_internal_org_mb_id("x") is False

    def test_normalization(self):
        config = PipedriveConfig(
            domain="d",
            api_token="t",
            internal_email_domains=["@Multiburo.com.mx ", "", " multiburo.com", "multiburo.com"],
            internal_org_mb_ids={" UUID-I ", "", "uuid-j"},
        )
        assert config.internal_email_domains == ("multiburo.com.mx", "multiburo.com")
        assert config.internal_org_mb_ids == frozenset({"uuid-i", "uuid-j"})

    @pytest.mark.parametrize(
        "email,expected",
        [
            ("abogado@multiburo.com.mx", True),
            ("  ABOGADO@MultiBuro.com.MX ", True),
            ("a@sub.multiburo.com.mx", False),
            ("a@multiburo.com.mx.evil.com", False),
            ("a@notmultiburo.com.mx", False),
            ("a@gmail.com", False),
            ("multiburo.com.mx", False),
            ("a@", False),
            ("", False),
            (None, False),
        ],
    )
    def test_is_internal_email(self, email, expected):
        config = PipedriveConfig(
            domain="d", api_token="t", internal_email_domains=("multiburo.com.mx",)
        )
        assert config.is_internal_email(email) is expected

    @pytest.mark.parametrize(
        "mb_id,expected",
        [("UUID-I", True), (" uuid-i ", True), ("uuid", False), ("", False), (None, False)],
    )
    def test_is_internal_org_mb_id(self, mb_id, expected):
        config = PipedriveConfig(
            domain="d", api_token="t", internal_org_mb_ids=frozenset({"uuid-i"})
        )
        assert config.is_internal_org_mb_id(mb_id) is expected

    def _django(self, monkeypatch, settings):
        monkeypatch.setattr(
            PipedriveConfig, "_get_django_settings", classmethod(lambda cls: settings)
        )
        return PipedriveConfig.from_django_settings()

    def test_from_django_settings_without_new_settings(self, monkeypatch):
        config = self._django(
            monkeypatch,
            {
                "PIPEDRIVE_COMPANY_DOMAIN": "d",
                "PIPEDRIVE_API_TOKEN": "t",
                "PIPEDRIVE_CUSTOM_FIELDS": {},
                "PIPEDRIVE_PRODUCT_MAPPINGS": {},
            },
        )
        assert config.internal_email_domains == ()
        assert config.internal_org_mb_ids == frozenset()

    def test_from_django_settings_with_new_settings(self, monkeypatch):
        config = self._django(
            monkeypatch,
            {
                "PIPEDRIVE_COMPANY_DOMAIN": "d",
                "PIPEDRIVE_API_TOKEN": "t",
                "PIPEDRIVE_CUSTOM_FIELDS": {},
                "PIPEDRIVE_PRODUCT_MAPPINGS": {},
                "PIPEDRIVE_INTERNAL_EMAIL_DOMAINS": ["Multiburo.com.mx"],
                "PIPEDRIVE_INTERNAL_ORG_MB_IDS": ["UUID-I"],
            },
        )
        assert config.internal_email_domains == ("multiburo.com.mx",)
        assert config.internal_org_mb_ids == frozenset({"uuid-i"})

    def test_from_env_comma_lists(self, monkeypatch):
        monkeypatch.setenv("PIPEDRIVE_COMPANY_DOMAIN", "d")
        monkeypatch.setenv("PIPEDRIVE_API_TOKEN", "t")
        monkeypatch.setenv("PIPEDRIVE_INTERNAL_EMAIL_DOMAINS", "multiburo.com.mx, @Multiburo.com ,")
        monkeypatch.setenv("PIPEDRIVE_INTERNAL_ORG_MB_IDS", "UUID-I,uuid-j")
        config = PipedriveConfig.from_env()
        assert config.internal_email_domains == ("multiburo.com.mx", "multiburo.com")
        assert config.internal_org_mb_ids == frozenset({"uuid-i", "uuid-j"})

    def test_from_env_without_new_variables(self, monkeypatch):
        monkeypatch.setenv("PIPEDRIVE_COMPANY_DOMAIN", "d")
        monkeypatch.setenv("PIPEDRIVE_API_TOKEN", "t")
        monkeypatch.delenv("PIPEDRIVE_INTERNAL_EMAIL_DOMAINS", raising=False)
        monkeypatch.delenv("PIPEDRIVE_INTERNAL_ORG_MB_IDS", raising=False)
        config = PipedriveConfig.from_env()
        assert config.internal_email_domains == ()
        assert config.internal_org_mb_ids == frozenset()


class TestOrganizationDataMbId:
    @pytest.mark.parametrize(
        "custom_fields,expected",
        [
            (None, None),
            ({}, None),
            ({"mb_id": None}, None),
            ({"mb_id": "   "}, None),
            ({"mb_id": " uuid-a "}, "uuid-a"),
            ({"mb_id": 42}, "42"),
        ],
    )
    def test_mb_id_property(self, custom_fields, expected):
        assert OrganizationData(name="X", custom_fields=custom_fields).mb_id == expected

    def test_comma_not_validated_on_construction(self):
        assert OrganizationData(name="X", custom_fields={"mb_id": "a, b"}).mb_id == "a, b"


# --------------------------------------------------------------------------- #
# Review fixes: non-idempotent POSTs, deleted orgs, missing mapping, concurrent create
# --------------------------------------------------------------------------- #
def add_org_post(svc, org_id=77):
    responses.add(
        responses.POST,
        url(svc, "organizations"),
        json={"success": True, "data": {"id": org_id, "name": "Inmobiliaria", H: "uuid-a"}},
    )


class TestNonIdempotentPostsAreNotResent:
    @pytest.mark.parametrize(
        "error", [requests.exceptions.ReadTimeout(), requests.exceptions.ConnectionError()]
    )
    @responses.activate
    def test_org_post_timeout_is_not_resent(self, svc, error):
        add_search(svc)
        add_sweep(svc, [])
        responses.add(responses.POST, url(svc, "organizations"), body=error)
        add_org_post(svc)  # would be the "retry"; it must never be sent

        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.get_or_create_organization(ORG)

        assert excinfo.value.reason == "create_failed"
        assert len(posted("/organizations")) == 1

    @responses.activate
    def test_org_post_lost_response_found_on_next_attempt(self, svc):
        """First attempt: Pipedrive created org 77 but the response was lost. Second: it is reused."""
        add_search(svc)
        add_sweep(svc, [])
        responses.add(responses.POST, url(svc, "organizations"), body=requests.exceptions.ReadTimeout())
        with pytest.raises(PipedriveOrganizationLookupError):
            svc.get_or_create_organization(ORG)

        responses.reset()
        add_search(svc)  # index still lagging
        add_sweep(svc, [{"id": 77, H: "uuid-a"}])

        assert svc.get_or_create_organization(ORG)["id"] == 77
        assert not posted("/organizations")

    @responses.activate
    def test_org_post_connect_timeout_is_retried(self, svc):
        """A connect timeout means the request never reached Pipedrive, so resending is safe."""
        add_search(svc)
        add_sweep(svc, [])
        responses.add(
            responses.POST, url(svc, "organizations"), body=requests.exceptions.ConnectTimeout()
        )
        add_org_post(svc)

        assert svc.get_or_create_organization(ORG)["id"] == 77
        assert len(posted("/organizations")) == 2

    @responses.activate
    def test_org_post_429_is_retried(self, svc):
        add_search(svc)
        add_sweep(svc, [])
        responses.add(responses.POST, url(svc, "organizations"), json={"error": "slow"}, status=429)
        add_org_post(svc)

        assert svc.get_or_create_organization(ORG)["id"] == 77
        assert len(posted("/organizations")) == 2

    @responses.activate
    def test_deal_post_timeout_is_not_resent(self, svc):
        add_person_flow(svc)
        responses.add(responses.POST, url(svc, "deals"), body=requests.exceptions.ReadTimeout())
        add_deal_flow(svc)

        assert svc.create_deal(make_deal(org=None)) is None
        assert len(posted("/deals")) == 1

    @pytest.mark.parametrize(
        "error", [requests.exceptions.ReadTimeout(), requests.exceptions.ConnectionError()]
    )
    @pytest.mark.parametrize(
        "path, call",
        [
            ("persons", lambda svc: svc.create_person("Asesor", email="asesor@inmo.mx")),
            ("deals/789/products", lambda svc: svc.attach_product_to_deal(789, 5, item_price=100)),
            ("activities", lambda svc: svc.create_activity("Llamar", "call", deal_id=789)),
        ],
    )
    @responses.activate
    def test_every_post_is_not_resent_by_default(self, svc, path, call, error):
        """Review: a resent person, product line (changes the deal value) or activity duplicates it."""
        responses.add(responses.POST, url(svc, path), body=error)
        responses.add(responses.POST, url(svc, path), json={"success": True, "data": {"id": 1}})

        try:
            call(svc)
        except PipedriveError:
            pass

        assert len(posted(f"/{path}")) == 1

    @responses.activate
    def test_note_post_timeout_is_not_resent(self, svc):
        responses.add(responses.POST, url(svc, "notes"), body=requests.exceptions.ReadTimeout())
        responses.add(responses.POST, url(svc, "notes"), json={"success": True, "data": {"id": 1}})

        deal = make_deal()
        deal.property_address = "Calle 1, CDMX"
        deal.multiexpediente_url = "https://multiexpediente.invalid/folder/1"
        try:
            svc._add_deal_notes(789, deal)
        except PipedriveError:
            pass

        assert len(posted("/notes")) == 1

    @responses.activate
    def test_post_connect_timeout_is_still_retried(self, svc):
        """A connect timeout never reached Pipedrive: resending a POST is safe."""
        responses.add(responses.POST, url(svc, "persons"), body=requests.exceptions.ConnectTimeout())
        responses.add(responses.POST, url(svc, "persons"), json={"success": True, "data": {"id": 123}})

        assert svc.create_person("Asesor", email="asesor@inmo.mx")["id"] == 123
        assert len(posted("/persons")) == 2

    @responses.activate
    def test_put_timeout_is_still_retried(self, svc):
        responses.add(responses.PUT, url(svc, "persons/123"), body=requests.exceptions.ReadTimeout())
        add_person_put(svc, 123, 10)

        assert svc._make_request("PUT", "persons/123", {"org_id": 10})["success"] is True
        assert len(calls("PUT", "/persons/123")) == 2

    @responses.activate
    def test_get_timeout_is_still_retried(self, svc):
        responses.add(
            responses.GET, url(svc, "organizations/search"), body=requests.exceptions.ReadTimeout()
        )
        add_search(svc, {"id": 10, "custom_fields": ["uuid-a"]})
        add_org(svc, 10, "uuid-a")

        assert [org["id"] for org in svc.find_organizations_by_mb_id("uuid-a")] == [10]
        assert len(calls("GET", "/organizations/search")) == 2


class TestPurgedCandidates:
    """Review: a search candidate that answers 404/410 (purged, still in a stale index) is not a
    match; it must not block the whole mb_id."""

    @pytest.mark.parametrize("status", [404, 410])
    @responses.activate
    def test_purged_candidate_is_skipped_and_the_valid_one_used(self, svc, status):
        add_search(svc, {"id": 5, "custom_fields": ["uuid-a"]}, {"id": 7, "custom_fields": ["uuid-a"]})
        responses.add(responses.GET, url(svc, "organizations/5"), json={"success": False, "error": "gone"}, status=status)
        add_org(svc, 7, "uuid-a")

        assert [org["id"] for org in svc.find_organizations_by_mb_id("uuid-a")] == [7]
        assert not calls("GET", "/organizations")

    @responses.activate
    def test_only_candidate_purged_falls_back_to_the_sweep(self, svc):
        add_search(svc, {"id": 5, "custom_fields": ["uuid-a"]})
        responses.add(responses.GET, url(svc, "organizations/5"), json={"success": False}, status=404)
        add_sweep(svc, [{"id": 9, H: "uuid-a"}])

        assert [org["id"] for org in svc.find_organizations_by_mb_id("uuid-a")] == [9]

    @responses.activate
    def test_other_confirmation_errors_still_fail_closed(self, svc):
        add_search(svc, {"id": 5, "custom_fields": ["uuid-a"]})
        responses.add(responses.GET, url(svc, "organizations/5"), json={"error": "x"}, status=500)

        with pytest.raises(PipedriveOrganizationLookupError):
            svc.find_organizations_by_mb_id("uuid-a")


class TestDeletedOrganizations:
    @responses.activate
    def test_deleted_exact_org_loses_to_active_merged_org(self, svc):
        """CX merged org 5 ('uuid-b') into 7 ('x, uuid-b'); 5 is soft-deleted but still indexed."""
        add_search(
            svc,
            {"id": 5, "custom_fields": ["uuid-b"]},
            {"id": 7, "custom_fields": ["x, uuid-b"]},
        )
        responses.add(
            responses.GET,
            url(svc, "organizations/5"),
            json={"success": True, "data": {"id": 5, H: "uuid-b", "active_flag": False}},
        )
        responses.add(
            responses.GET,
            url(svc, "organizations/7"),
            json={"success": True, "data": {"id": 7, H: "x, uuid-b", "active_flag": True}},
        )

        result = svc.get_or_create_organization(
            OrganizationData(name="B", custom_fields={"mb_id": "uuid-b"})
        )

        assert result["id"] == 7
        assert not posted("/organizations")

    @responses.activate
    def test_only_deleted_match_falls_back_to_sweep(self, svc):
        add_search(svc, {"id": 5, "custom_fields": ["uuid-b"]})
        responses.add(
            responses.GET,
            url(svc, "organizations/5"),
            json={"success": True, "data": {"id": 5, H: "uuid-b", "active_flag": False}},
        )
        add_sweep(svc, [{"id": 7, H: "x, uuid-b"}])

        assert [org["id"] for org in svc.find_organizations_by_mb_id("uuid-b")] == [7]

    @responses.activate
    def test_sweep_skips_deleted(self, svc):
        add_search(svc)
        add_sweep(
            svc,
            [
                {"id": 5, H: "uuid-b", "active_flag": False},
                {"id": 6, H: "uuid-b", "deleted": True},
                {"id": 7, H: "x, uuid-b", "active_flag": True},
            ],
        )

        assert [org["id"] for org in svc.find_organizations_by_mb_id("uuid-b")] == [7]


class TestMissingMappingInCreateDeal:
    @responses.activate
    def test_deal_created_without_org_and_error_logged(self, svc, caplog):
        svc.config.custom_fields = {"folder_number": "f"}
        add_person_flow(svc)
        add_deal_flow(svc)

        with caplog.at_level(logging.ERROR, logger="mb_pipedrive_integration.services"):
            assert svc.create_deal(make_deal())["id"] == 789

        assert "org_id" not in body(posted("/deals")[0])
        assert not [c for c in responses.calls if "/organizations" in c.request.url]
        assert not calls("PUT")
        assert "org_mb_id" in caplog.text

    @responses.activate
    def test_other_lookup_errors_still_propagate(self, svc):
        add_person_flow(svc)
        _search_500(svc)
        with pytest.raises(PipedriveOrganizationLookupError):
            svc.create_deal(make_deal())
        assert not posted("/deals")


class TestConcurrentCreate:
    @responses.activate
    def test_created_org_yields_to_one_created_concurrently(self, svc, caplog):
        """Another worker created org 50 for the same mb_id between our lookup and our POST."""
        add_search(svc)  # first lookup: nothing
        add_sweep(svc, [])
        add_sweep(svc, [{"id": 50, H: "uuid-a"}, {"id": 77, H: "uuid-a"}])  # re-check after the POST
        add_org_post(svc, 77)

        with caplog.at_level(logging.WARNING, logger="mb_pipedrive_integration.services"):
            result = svc.get_or_create_organization(ORG)

        assert result["id"] == 50
        assert len(posted("/organizations")) == 1
        assert "using 50" in caplog.text

    @responses.activate
    def test_recheck_ignores_a_search_index_that_only_has_our_org(self, svc):
        """Review P1: the index may hold only the org this worker created (77) while the listing
        already has the other worker's (50). The re-check must not trust the index, or each worker
        keeps its own org and their deals split between the duplicates."""
        add_search(svc)  # first lookup: nothing
        add_search(svc, {"id": 77, "custom_fields": ["uuid-a"]})  # lagging index: only ours
        add_org(svc, 77, "uuid-a")
        add_sweep(svc, [])
        add_sweep(svc, [{"id": 50, H: "uuid-a"}, {"id": 77, H: "uuid-a"}])
        add_org_post(svc, 77)

        assert svc.get_or_create_organization(ORG)["id"] == 50
        assert len(calls("GET", "/organizations/search")) == 1  # only the first lookup
        assert not calls("GET", "/organizations/77")

    @responses.activate
    def test_two_workers_converge_on_the_lowest_id(self, svc):
        """Worker A created 50 and re-checked before B's POST; B created 77: both end on 50."""
        # worker A
        add_search(svc)
        add_sweep(svc, [])
        add_sweep(svc, [{"id": 50, H: "uuid-a"}])
        responses.add(
            responses.POST,
            url(svc, "organizations"),
            json={"success": True, "data": {"id": 50, "name": "Inmobiliaria", H: "uuid-a"}},
        )
        assert svc.get_or_create_organization(ORG)["id"] == 50

        # worker B: its first lookup ran before A's POST, so it also found nothing
        responses.reset()
        add_search(svc)
        add_sweep(svc, [])
        add_sweep(svc, [{"id": 50, H: "uuid-a"}, {"id": 77, H: "uuid-a"}])
        add_org_post(svc, 77)
        assert svc.get_or_create_organization(ORG)["id"] == 50

    @responses.activate
    def test_recheck_sees_only_itself(self, svc):
        add_search(svc)
        add_sweep(svc, [])
        add_org_post(svc, 77)

        assert svc.get_or_create_organization(ORG)["id"] == 77

    @pytest.mark.parametrize(
        "failure, reason",
        [({"json": {"error": "x"}, "status": 500}, "lookup_failed"), ({"json": {"error": "rate"}, "status": 429}, "network")],
    )
    @responses.activate
    def test_recheck_failure_raises_instead_of_keeping_its_own_org(self, svc, failure, reason):
        """Review: keeping its own org when the re-check fails (e.g. a 429) can leave two workers on
        different orgs. It raises a retryable lookup error instead: no deal was created."""
        add_search(svc)
        add_sweep(svc, [])
        responses.add(responses.GET, url(svc, "organizations"), **failure)
        add_org_post(svc, 77)

        with pytest.raises(PipedriveOrganizationLookupError) as excinfo:
            svc.get_or_create_organization(ORG)

        assert excinfo.value.reason == reason
        assert excinfo.value.mb_id == "uuid-a"
        assert len(posted("/organizations")) == 1

    @responses.activate
    def test_retry_after_a_failed_recheck_converges(self, svc):
        """The next attempt finds the org it created (and a concurrent one) and takes the lowest id."""
        add_search(svc)
        add_sweep(svc, [{"id": 50, H: "uuid-a"}, {"id": 77, H: "uuid-a"}])

        assert svc.get_or_create_organization(ORG)["id"] == 50
        assert not posted("/organizations")

    @responses.activate
    def test_recheck_failure_makes_create_deal_raise_without_posting_a_deal(self, svc):
        add_person_flow(svc)
        add_search(svc)
        add_sweep(svc, [])
        responses.add(responses.GET, url(svc, "organizations"), json={"error": "x"}, status=500)
        add_org_post(svc, 77)
        add_deal_flow(svc)

        with pytest.raises(PipedriveOrganizationLookupError):
            svc.create_deal(make_deal())
        assert not posted("/deals")
