"""
Unit tests for the Quest Board's token sign-in (views/pmo_quest_auth.py) and its use by
the six Quest endpoints in views/backlog.py.

No database: the token lookup and the few model calls a request reaches are mocked, and
pytest-django refuses any query that slips through, so each test proves exactly which
data a request touches.
"""

import json
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.cache.backends.locmem import LocMemCache
from django.db.models import Q
from django.test import RequestFactory
from django.urls import resolve
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from plane.api.middleware.api_authentication import APIKeyAuthentication
from plane.api.rate_limit import ApiKeyRateThrottle
from plane.app.views import backlog
from plane.app.views import pmo_quest_auth as qa
from plane.app.views.pmo_member_connector import TOKEN_LABEL
from plane.authentication.session import BaseSessionAuthentication

UID = "6f1c2e0a-1111-4222-8333-944455556666"
OTHER_UID = "0b7d4f9e-2222-4333-8444-a55566667777"
ISSUE = "1a2b3c4d-5555-4666-8777-888899990000"
KEY = "plane_api_0123456789abcdef"

rf = RequestFactory()

QUEST_VIEWS = [
    backlog.MyBacklogEndpoint,
    backlog.StartFocusEndpoint,
    backlog.PauseFocusEndpoint,
    backlog.EndFocusEndpoint,
    backlog.SetTimeboxEndpoint,
    backlog.CompleteQuestEndpoint,
]


def person(uid=UID, email="kasunpck@gmail.com"):
    return SimpleNamespace(
        is_authenticated=True, is_active=True, id=uid, email=email, display_name="Kasun", user_timezone="UTC"
    )


def connector_token(user=None, key=KEY):
    return SimpleNamespace(user=user or person(), token=key, last_used=None, save=mock.Mock())


def lookup_returning(token):
    """Stands in for live_connector_tokens(): .select_related(...).filter(token=...).first()."""
    tokens = mock.Mock(name="live_connector_tokens()")
    tokens.select_related.return_value.filter.return_value.first.return_value = token
    return mock.Mock(return_value=tokens)


def keyed(request, key):
    """A DRF-style request object as an authentication class sees it."""
    return SimpleNamespace(headers={"X-Api-Key": key} if key is not None else {})


@pytest.fixture(autouse=True)
def throttle_cache():
    # A fresh in-memory cache per test in place of Redis, so token calls count from zero.
    cache = LocMemCache(f"quest-throttle-{uuid.uuid4()}", {})
    with mock.patch.object(qa.QuestKeyRateThrottle, "cache", cache):
        yield cache


@pytest.fixture(autouse=True)
def _no_active_timezone():
    # The views activate the caller's time zone; keep it from leaking between tests.
    yield
    timezone.deactivate()


@pytest.mark.unit
class TestLiveConnectorTokens:
    def test_filters_to_live_connector_tokens_of_active_people(self):
        with mock.patch.object(qa, "APIToken") as api_token:
            result = qa.live_connector_tokens()
        assert result is api_token.objects.filter.return_value
        args, kwargs = api_token.objects.filter.call_args
        assert kwargs == {"label": TOKEN_LABEL, "is_active": True, "is_service": False, "user__is_active": True}
        assert TOKEN_LABEL == "Claude connector"

    def test_unexpired_means_no_expiry_or_expiry_in_the_future(self):
        with mock.patch.object(qa, "APIToken") as api_token:
            qa.live_connector_tokens()
        (expiry,), _ = api_token.objects.filter.call_args
        assert isinstance(expiry, Q) and expiry.connector == Q.OR
        names = {child[0] for child in expiry.children}
        assert names == {"expired_at__isnull", "expired_at__gt"}
        assert dict(expiry.children)["expired_at__isnull"] is True


@pytest.mark.unit
class TestConnectorTokenAuthentication:
    def test_is_plane_api_key_authentication_on_the_same_header(self):
        assert issubclass(qa.ConnectorTokenAuthentication, APIKeyAuthentication)
        assert qa.ConnectorTokenAuthentication.auth_header_name == "X-Api-Key"

    def test_no_key_is_not_this_class_business(self):
        lookup = lookup_returning(connector_token())
        with mock.patch.object(qa, "live_connector_tokens", lookup):
            assert qa.ConnectorTokenAuthentication().authenticate(keyed(None, None)) is None
            assert qa.ConnectorTokenAuthentication().authenticate(keyed(None, "")) is None
        lookup.assert_not_called()

    def test_a_connector_token_signs_in_its_owner_and_is_stamped_used(self):
        token = connector_token()
        lookup = lookup_returning(token)
        with mock.patch.object(qa, "live_connector_tokens", lookup):
            user, auth = qa.ConnectorTokenAuthentication().authenticate(keyed(None, KEY))
        assert user is token.user and auth == KEY
        lookup.return_value.select_related.return_value.filter.assert_called_once_with(token=KEY)
        assert token.last_used is not None
        token.save.assert_called_once_with(update_fields=["last_used"])

    def test_any_other_token_is_refused_with_one_plain_message(self):
        # Another label, a service token, revoked, expired, an inactive owner or no such
        # key: the live-token filter finds nothing, and the answer is the same for all.
        with mock.patch.object(qa, "live_connector_tokens", lookup_returning(None)):
            with pytest.raises(AuthenticationFailed) as refused:
                qa.ConnectorTokenAuthentication().authenticate(keyed(None, "n8n-personal-token"))
        assert str(refused.value.detail) == qa.REFUSED

    def test_a_blank_key_is_refused_without_a_lookup(self):
        lookup = lookup_returning(connector_token())
        with mock.patch.object(qa, "live_connector_tokens", lookup):
            with pytest.raises(AuthenticationFailed):
                qa.ConnectorTokenAuthentication().authenticate(keyed(None, "   "))
        lookup.assert_not_called()


@pytest.mark.unit
class TestIsTokenRequest:
    def test_session_callers_have_no_auth_token(self):
        assert qa.is_token_request(SimpleNamespace(auth=None)) is False
        assert qa.is_token_request(SimpleNamespace()) is False

    def test_token_callers_do(self):
        assert qa.is_token_request(SimpleNamespace(auth=KEY)) is True


@pytest.mark.unit
class TestQuestViewsTakeTheToken:
    @pytest.mark.parametrize("view", QUEST_VIEWS)
    def test_session_first_then_connector_token(self, view):
        assert view.authentication_classes == [BaseSessionAuthentication, qa.ConnectorTokenAuthentication]

    @pytest.mark.parametrize(
        "path, view",
        [
            ("/api/my-backlog/", backlog.MyBacklogEndpoint),
            (f"/api/my-backlog/{ISSUE}/focus/", backlog.StartFocusEndpoint),
            ("/api/my-backlog/focus/pause/", backlog.PauseFocusEndpoint),
            ("/api/my-backlog/focus/end/", backlog.EndFocusEndpoint),
            (f"/api/my-backlog/{ISSUE}/timebox/", backlog.SetTimeboxEndpoint),
            (f"/api/my-backlog/{ISSUE}/complete/", backlog.CompleteQuestEndpoint),
        ],
    )
    def test_each_quest_path_reaches_a_view_that_takes_the_token(self, path, view):
        assert resolve(path).func.view_class is view
        assert qa.ConnectorTokenAuthentication in view.authentication_classes


def board(request):
    return backlog.MyBacklogEndpoint.as_view()(request)


def end_focus(request):
    return backlog.EndFocusEndpoint.as_view()(request)


@pytest.mark.unit
class TestThroughTheViews:
    def test_no_session_and_no_key_is_401(self):
        request = rf.get("/api/my-backlog/")
        request.user = AnonymousUser()
        response = board(request)
        assert response.status_code == 401

    def test_a_refused_key_is_403_detail_which_the_connector_reads_as_lapsed(self):
        request = rf.get("/api/my-backlog/", HTTP_X_API_KEY="n8n-personal-token")
        request.user = AnonymousUser()
        with mock.patch.object(qa, "live_connector_tokens", lookup_returning(None)):
            response = board(request)
        assert response.status_code == 403
        assert response.data == {"detail": qa.REFUSED}

    def test_a_token_caller_may_not_read_another_board_even_as_admin(self):
        request = rf.get(f"/api/my-backlog/?as={OTHER_UID}", HTTP_X_API_KEY=KEY)
        request.user = AnonymousUser()
        with (
            mock.patch.object(qa, "live_connector_tokens", lookup_returning(connector_token())),
            mock.patch.object(backlog, "InstanceAdmin") as admins,
            mock.patch.object(backlog, "User") as users,
        ):
            admins.objects.filter.return_value.exists.return_value = True
            response = board(request)
        assert response.status_code == 403
        assert response.data == {"error": "not permitted"}
        admins.objects.filter.assert_not_called()
        users.objects.filter.assert_not_called()

    def test_a_session_admin_still_may(self):
        # Unchanged: the browser session is tried first and ?as= reaches the admin check.
        request = rf.get(f"/api/my-backlog/?as={OTHER_UID}")
        request.user = person()
        lookup = lookup_returning(connector_token())
        with (
            mock.patch.object(qa, "live_connector_tokens", lookup),
            mock.patch.object(backlog, "InstanceAdmin") as admins,
            mock.patch.object(backlog, "User") as users,
        ):
            admins.objects.filter.return_value.exists.return_value = True
            users.objects.filter.return_value.first.return_value = None
            response = board(request)
        assert response.status_code == 404
        assert response.data == {"error": "no such user"}
        users.objects.filter.assert_called_once_with(id=OTHER_UID)
        lookup.assert_not_called()

    def test_a_session_non_admin_is_still_refused(self):
        request = rf.get(f"/api/my-backlog/?as={OTHER_UID}")
        request.user = person()
        with mock.patch.object(backlog, "InstanceAdmin") as admins:
            admins.objects.filter.return_value.exists.return_value = False
            response = board(request)
        assert response.status_code == 403
        assert response.data == {"error": "not permitted"}

    def test_a_token_caller_acts_as_the_token_owner(self):
        owner = person()
        request = rf.post(
            "/api/my-backlog/focus/end/",
            data=json.dumps({"outcome": "stopped"}),
            content_type="application/json",
            HTTP_X_API_KEY=KEY,
        )
        request.user = AnonymousUser()
        with (
            mock.patch.object(qa, "live_connector_tokens", lookup_returning(connector_token(owner))),
            mock.patch.object(backlog, "_close_running_block", return_value=None) as close,
        ):
            response = end_focus(request)
        assert response.status_code == 400
        assert response.data == {"error": "nothing running"}
        close.assert_called_once_with(owner, backlog.FocusOutcome.STOPPED)

    def test_the_session_wins_over_a_key_sent_alongside(self):
        signed_in = person()
        request = rf.post(
            "/api/my-backlog/focus/end/",
            data=json.dumps({"outcome": "stopped"}),
            content_type="application/json",
            HTTP_X_API_KEY="n8n-personal-token",
        )
        request.user = signed_in
        lookup = lookup_returning(None)
        with (
            mock.patch.object(qa, "live_connector_tokens", lookup),
            mock.patch.object(backlog, "_close_running_block", return_value=None) as close,
        ):
            response = end_focus(request)
        assert response.status_code == 400
        close.assert_called_once_with(signed_in, backlog.FocusOutcome.STOPPED)
        lookup.assert_not_called()


@pytest.mark.unit
class TestQuestRate:
    @pytest.mark.parametrize("value", [None, "", "  ", "60", "0/minute", "-5/minute", "60/fortnight", "1e3/m", "abc"])
    def test_unset_or_malformed_falls_back_to_the_default(self, value):
        assert qa.quest_rate(value) == qa.DEFAULT_RATE == "60/minute"

    @pytest.mark.parametrize(
        "value, rate", [("120/minute", "120/minute"), (" 30/m ", "30/m"), ("1000/hour", "1000/hour")]
    )
    def test_a_well_formed_rate_is_kept(self, value, rate):
        assert qa.quest_rate(value) == rate


def a_request(auth, key=None):
    return SimpleNamespace(auth=auth, headers={"X-Api-Key": key} if key else {})


@pytest.mark.unit
class TestQuestKeyRateThrottle:
    @pytest.mark.parametrize("view", QUEST_VIEWS)
    def test_every_quest_view_is_throttled_per_token(self, view):
        assert view.throttle_classes == [qa.QuestKeyRateThrottle]
        assert issubclass(qa.QuestKeyRateThrottle, ApiKeyRateThrottle)

    def test_the_session_is_not_throttled_even_with_a_key_alongside(self):
        throttle = qa.QuestKeyRateThrottle()
        cache = mock.Mock(name="cache")
        with mock.patch.object(qa.QuestKeyRateThrottle, "cache", cache):
            assert throttle.get_cache_key(a_request(None, "n8n-personal-token"), None) is None
            assert throttle.allow_request(a_request(None, "n8n-personal-token"), None) is True
        assert cache.mock_calls == []  # no cache read or write for the browser

    def test_a_token_has_its_own_bucket_apart_from_its_api_v1_budget(self):
        key = qa.QuestKeyRateThrottle().get_cache_key(a_request(KEY, KEY), None)
        assert key.startswith("quest_api_key:")
        assert KEY not in key  # a digest, never the token itself
        assert key != ApiKeyRateThrottle().get_cache_key(a_request(KEY, KEY), None)

    def test_each_token_counts_on_its_own(self):
        throttle = qa.QuestKeyRateThrottle()
        assert throttle.get_cache_key(a_request(KEY), None) != throttle.get_cache_key(a_request(KEY + "x"), None)


def end_focus_as(key=None, user=None):
    request = rf.post(
        "/api/my-backlog/focus/end/",
        data=json.dumps({"outcome": "stopped"}),
        content_type="application/json",
        **({"HTTP_X_API_KEY": key} if key else {}),
    )
    request.user = user or AnonymousUser()
    return end_focus(request)


@pytest.mark.unit
class TestThrottledThroughTheViews:
    def test_a_token_past_its_budget_gets_429_and_the_view_is_not_reached(self):
        with (
            mock.patch.object(qa.QuestKeyRateThrottle, "rate", "2/minute"),
            mock.patch.object(qa, "live_connector_tokens", lookup_returning(connector_token())),
            mock.patch.object(backlog, "_close_running_block", return_value=None) as close,
        ):
            codes = [end_focus_as(KEY).status_code for _ in range(3)]
            refused = end_focus_as(KEY)
        assert codes == [400, 400, 429]
        assert refused.status_code == 429
        assert int(refused["Retry-After"]) > 0
        assert close.call_count == 2

    def test_another_token_is_not_held_back_by_the_first(self):
        other = KEY + "-other"
        with (
            mock.patch.object(qa.QuestKeyRateThrottle, "rate", "1/minute"),
            mock.patch.object(backlog, "_close_running_block", return_value=None),
        ):
            with mock.patch.object(qa, "live_connector_tokens", lookup_returning(connector_token())):
                assert [end_focus_as(KEY).status_code for _ in range(2)] == [400, 429]
            with mock.patch.object(qa, "live_connector_tokens", lookup_returning(connector_token(key=other))):
                assert end_focus_as(other).status_code == 400

    def test_the_browser_session_is_never_throttled(self):
        with (
            mock.patch.object(qa.QuestKeyRateThrottle, "rate", "1/minute"),
            mock.patch.object(backlog, "_close_running_block", return_value=None) as close,
        ):
            codes = [end_focus_as(user=person()).status_code for _ in range(5)]
        assert codes == [400] * 5
        assert close.call_count == 5
