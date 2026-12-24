"""
Tests for manage-providers.py — the GET /providers health surface.

The provider-health pipeline is classify → persist → **surface** → render.
`shared/test_provider_health.py` proves the first two stages; the React specs
prove the last. Nothing proved the surface stage: `handle_get_providers` built
its response dict by hand and omitted every health field, so the
ProviderHealthBanner and the Settings badges — which render exclusively from
this endpoint — could never display anything. The 2026-08-14 incident fix
shipped dark (PR #103 review, blocker 1).

These tests pin the seam: the fields `record_provider_failure` writes to the
provider row must come back out of GET /providers, absent fields must stay
*absent* (the dashboard reads the presence of `last_error` as a live failure,
so `null` is not a safe stand-in), and DynamoDB's `Decimal` must not leak into
the JSON.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterator
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from botocore.exceptions import ClientError

from shared.request_deadline import Deadline
from shared.web_search_gateway import WebSearchGatewayError
from testing.admin_authz_fixtures import caller_event, invoke
from testing.module_loader import load_handler_module
from testing.provider_response_fixtures import PERPLEXITY_MODELS_LISTING
from testing.web_search_fixtures import GATEWAY_URL, http_response, tool_reply

_ENV = {
    'CORS_ORIGIN_PARAM': '',
    'DYNAMODB_TABLE_PROVIDER_CONFIG': 'test-provider-config',
}

mock_secrets = MagicMock()
mock_table = MagicMock()
mock_dynamodb = MagicMock()
mock_dynamodb.Table.return_value = mock_table

with patch('boto3.client', side_effect=lambda *a, **k: mock_secrets), \
     patch('boto3.resource', side_effect=lambda *a, **k: mock_dynamodb), \
     patch.dict(os.environ, _ENV):
    _module = load_handler_module(os.path.dirname(__file__), 'manage-providers.py', 'manage_providers')

#: What `record_provider_failure` + `_disable_provider` leave on the row after
#: the 2026-08-14 outage reached the auto-disable threshold. `Decimal` because
#: that is what the boto3 resource layer actually returns for numbers.
CREDIT_EXHAUSTED_ROW = {
    'provider_id': 'claude',
    'enabled': False,
    'last_error': 'Your credit balance is too low to access the Anthropic API.',
    'last_error_at': '2026-08-19T10:00:00Z',
    'last_error_category': 'insufficient_credit',
    'last_success_at': '2026-08-13T22:15:00Z',
    'consecutive_failures': Decimal(3),
    'auto_disabled': True,
    'disabled_reason': 'insufficient_credit',
    'updated_at': '2026-08-19T10:00:00Z',
}


def _serve_config_rows(rows: dict[str, dict[str, Any]]) -> None:
    """Answer `get_item` per provider: a row from `rows`, or no Item at all."""
    def get_item(**kwargs: Any) -> dict[str, Any]:
        provider_id = kwargs['Key']['provider_id']
        return {'Item': rows[provider_id]} if provider_id in rows else {}

    mock_table.get_item.side_effect = get_item


def _get_providers() -> tuple[int, dict[str, Any]]:
    """Call GET /providers as a group-less authenticated user; parse the response."""
    return invoke(_module, caller_event('GET', '/api/providers', groups=None, caller='viewer@example.com'))


def _provider(body: dict[str, Any], provider_id: str) -> dict[str, Any]:
    matches = [p for p in body['providers'] if p['id'] == provider_id]
    assert matches != []
    return matches[0]


@pytest.fixture(autouse=True)
def _reset_mocks():
    """No secrets configured, no config rows, unless a test says otherwise."""
    mock_secrets.reset_mock(side_effect=True)
    mock_table.reset_mock(side_effect=True)
    mock_secrets.get_secret_value.side_effect = ClientError(
        {'Error': {'Code': 'ResourceNotFoundException'}}, 'GetSecretValue'
    )
    _serve_config_rows({})


def test_the_clients_hold_a_connection_for_every_provider_read_at_once():
    # GET /providers reads every provider in parallel; a smaller pool logs "Connection pool is full".
    assert _module._CLIENT_CONFIG.max_pool_connections == len(_module.PROVIDERS)


class TestGetProvidersSurfacesHealth:
    """The response half of the health pipeline: row fields must reach the wire."""

    def test_returns_the_health_fields_recorded_on_the_provider_row(self):
        _serve_config_rows({'claude': CREDIT_EXHAUSTED_ROW})

        _, body = _get_providers()

        claude = _provider(body, 'claude')
        expected = {
            'last_error': 'Your credit balance is too low to access the Anthropic API.',
            'last_error_at': '2026-08-19T10:00:00Z',
            'last_error_category': 'insufficient_credit',
            'last_success_at': '2026-08-13T22:15:00Z',
            'consecutive_failures': 3,
            'auto_disabled': True,
            'disabled_reason': 'insufficient_credit',
        }
        assert {field: claude.get(field) for field in expected} == expected

    def test_serialises_consecutive_failures_as_an_integer(self):
        """
        boto3 hands the counter back as `Decimal('3')`; the generic encoder
        would render it `3.0`. The dashboard types it as a count, so it must
        arrive as `3`.
        """
        _serve_config_rows({'claude': CREDIT_EXHAUSTED_ROW})

        _, body = _get_providers()

        assert _provider(body, 'claude')['consecutive_failures'] == 3
        assert isinstance(_provider(body, 'claude')['consecutive_failures'], int)

    def test_returns_only_the_base_status_shape_when_a_provider_never_recorded_health(self):
        """
        Absence, not `null`: the dashboard's `hasFailure` reads the presence of
        `last_error` as a live failure, and `describeProviderHealth` reads the
        presence of `last_success_at` as "has run". A provider with no health
        history must therefore carry none of the keys at all.
        """
        _, body = _get_providers()

        assert _provider(body, 'gemini') == {
            'auth': 'api_key',
            'id': 'gemini',
            'name': 'Google Gemini',
            'description': 'Google Search grounding',
            'model': 'gemini-3.6-flash',
            'default_model': 'gemini-3.6-flash',
            'model_configurable': True,
            'docs_url': 'https://aistudio.google.com/apikey',
            'type': 'llm',
            'asks_plain_keyword': False,
            'enabled': True,
            'configured': False,
            'masked_key': None,
            'last_updated': None,
        }

    def test_omits_health_fields_a_legacy_success_wrote_as_null(self):
        """
        `record_provider_success` used to SET `last_error = None`, which stores
        a DynamoDB NULL. Rows written by that version must not resurface the
        null through the API — JSON `null` would render a healthy provider as
        "Provider returned an unrecognised error".
        """
        _serve_config_rows({'openai': {
            'provider_id': 'openai',
            'enabled': True,
            'last_error': None,
            'last_error_category': None,
            'last_success_at': '2026-08-19T09:00:00Z',
        }})

        _, body = _get_providers()

        openai = _provider(body, 'openai')
        assert openai['last_success_at'] == '2026-08-19T09:00:00Z'
        assert 'last_error' not in openai
        assert 'last_error_category' not in openai

    def test_reports_health_to_a_caller_without_the_admin_group(self):
        """
        GET /providers is deliberately ungated: the health banner must be able
        to warn every signed-in user, not only administrators. The caller in
        `_get_providers` carries no group claim at all.
        """
        _serve_config_rows({'claude': CREDIT_EXHAUSTED_ROW})

        status, body = _get_providers()

        assert status == 200
        assert _provider(body, 'claude')['last_error_category'] == 'insufficient_credit'


def _put_provider(provider_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Call PUT /providers/{id} as an administrator; return status and parsed body."""
    return invoke(_module, caller_event('PUT', f'/api/providers/{provider_id}', body=body, path_params={'id': provider_id}))


def _only_update() -> dict[str, Any]:
    """The keyword arguments of the single `update_item` the toggle issued."""
    assert mock_table.update_item.call_count == 1
    return mock_table.update_item.call_args.kwargs


class TestToggleKeepsTheRestOfTheRow:
    """
    PUT /providers/{id} with `enabled` used to `put_item` a fresh row holding
    only `enabled`/`updated_at`, silently erasing the health record (and any
    configured model) on every toggle in Settings.
    """

    def test_never_replaces_the_provider_row(self):
        _put_provider('claude', {'enabled': False})

        assert mock_table.put_item.call_args_list == []

    def test_disabling_sets_only_the_flag_and_timestamp(self):
        _put_provider('claude', {'enabled': False})

        assert _only_update()['UpdateExpression'] == 'SET enabled = :enabled, updated_at = :ts'

    def test_disabling_targets_the_provider_row(self):
        _put_provider('claude', {'enabled': False})

        update = _only_update()
        assert update['Key'] == {'provider_id': 'claude'}
        assert update['ExpressionAttributeValues'][':enabled'] is False

    def test_stamps_the_write_with_the_current_time(self):
        with patch.object(_module, 'get_timestamp', return_value='2026-09-28T12:00:00Z'):
            _put_provider('claude', {'enabled': False})

        assert _only_update()['ExpressionAttributeValues'] == {
            ':enabled': False,
            ':ts': '2026-09-28T12:00:00Z',
        }

    def test_enabling_clears_the_auto_disable_record_and_restarts_the_streak(self):
        """
        Re-enabling is the administrator's "fixed it" decision. Keeping the
        retained streak of 3 would let the next terminal failure switch the
        provider straight back off. `validate: false` is the unproven path,
        which issues this one write and nothing else.
        """
        _put_provider('claude', {'enabled': True, 'validate': False})

        assert _only_update()['UpdateExpression'] == (
            'SET enabled = :enabled, updated_at = :ts, consecutive_failures = :zero '
            'REMOVE auto_disabled, disabled_reason, disabled_at'
        )

    def test_unproven_enabling_keeps_the_last_error_until_a_success_clears_it(self):
        _put_provider('claude', {'enabled': True, 'validate': False})

        update = _only_update()
        assert 'last_error' not in update['UpdateExpression']
        assert update['ExpressionAttributeValues'][':zero'] == 0

    def test_answers_500_when_the_write_fails(self):
        mock_table.update_item.side_effect = ClientError(
            {'Error': {'Code': 'ProvisionedThroughputExceededException'}}, 'UpdateItem'
        )

        assert _put_provider('claude', {'enabled': False}) == (500, {'error': 'Failed to save configuration'})


class ProbeTimeout(Exception):
    """Stands in for ``requests.Timeout``."""


def _update_expressions() -> list[str]:
    """The `UpdateExpression` of every `update_item` issued, in order."""
    return [call.kwargs['UpdateExpression'] for call in mock_table.update_item.call_args_list]


def _anthropic_rejection(message: str) -> MagicMock:
    """Anthropic's 400 for a request it understood but will not serve."""
    return _reply(400, {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': message}})


CREDIT_EXHAUSTED_MESSAGE = 'Your credit balance is too low to access the Anthropic API.'


class TestEnablingProvesTheProvider:
    """
    PUT /providers/{id} with `enabled: true` runs one real call with the
    stored key before the flag is saved. Re-enabling used to keep the failure
    that caused the auto-disable on the Settings card, dated weeks back,
    whether or not the new credit or key had taken.
    """

    def test_refuses_to_enable_a_provider_without_a_key(self):
        status, body = _put_provider('claude', {'enabled': True})

        assert status == 400
        assert body['field'] == 'enabled'
        assert mock_table.update_item.call_args_list == []

    def test_enables_and_records_the_success_when_the_probe_answers(self, requests_stub):
        _store_key()

        status, _ = _put_provider('claude', {'enabled': True})

        assert status == 200
        expressions = _update_expressions()
        assert expressions[0].startswith('SET enabled = :enabled')
        assert expressions[1] == (
            'SET last_success_at = :ts, consecutive_failures = :zero '
            'REMOVE last_error, last_error_category'
        )

    def test_probes_an_engine_with_the_configured_models_real_answer(self, requests_stub):
        """
        Enabling an engine proves the configured model answers, not merely
        that the key authenticates.
        """
        _store_key('sk-stored-key-1234')
        _serve_config_rows({'claude': {'provider_id': 'claude', 'enabled': False, 'model': 'claude-sonnet-4-5'}})

        _put_provider('claude', {'enabled': True})

        kwargs = requests_stub.call_args.kwargs
        assert kwargs['url'] == 'https://api.anthropic.com/v1/messages'
        assert kwargs['json']['model'] == 'claude-sonnet-4-5'
        assert kwargs['timeout'] == 20

    def test_probes_a_search_provider_with_its_key_probe(self, requests_stub):
        _store_key('brave-key-1234')

        _put_provider('brave', {'enabled': True})

        assert requests_stub.call_args.kwargs['timeout'] == 5

    def test_leaves_the_provider_off_and_records_the_failure_when_the_probe_fails(self, requests_stub):
        _store_key()
        requests_stub.return_value = _anthropic_rejection(CREDIT_EXHAUSTED_MESSAGE)

        status, body = _put_provider('claude', {'enabled': True})

        assert (status, body['error']) == (400, 'Provider check failed')
        assert 'credit balance is too low' in body['details']
        expressions = _update_expressions()
        assert all('enabled = :enabled' not in expression for expression in expressions)

    def test_records_the_fresh_failure_with_its_category(self, requests_stub):
        _store_key()
        requests_stub.return_value = _anthropic_rejection(CREDIT_EXHAUSTED_MESSAGE)

        _put_provider('claude', {'enabled': True})

        failure = mock_table.update_item.call_args_list[0].kwargs
        assert failure['UpdateExpression'].startswith('SET last_error = :err, last_error_at = :ts')
        assert failure['ExpressionAttributeValues'][':cat'] == 'insufficient_credit'

    def test_disabling_never_probes(self, requests_stub):
        _store_key()

        _put_provider('claude', {'enabled': False})

        assert requests_stub.call_args_list == []


@pytest.fixture
def requests_stub() -> Iterator[MagicMock]:
    """A stand-in ``requests`` module answering every probe with a 200.

    The real library ships in the Lambda layer, not the dev venv, and
    `validate_api_key` imports it lazily — so the stub only has to be in
    `sys.modules` while the probe runs.
    """
    request = MagicMock(name='requests.request', return_value=MagicMock(status_code=200))
    stub = SimpleNamespace(request=request, Timeout=ProbeTimeout)
    with patch.dict(sys.modules, {'requests': stub}):
        yield request


class TestKeyProbeTimeouts:
    """
    Every outbound key probe is bounded. Without a timeout a stalled provider
    would hold the Lambda for its whole duration, and API Gateway would answer
    the administrator with a 504 while the probe kept running.
    """

    @pytest.mark.parametrize(('provider_id', 'timeout'), [
        ('openai', 5),
        ('gemini', 5),
        ('brave', 5),
        ('tavily', 5),
        ('exa', 5),
        ('serpapi', 5),
        ('perplexity', 5),
        ('claude', 10),
        ('firecrawl', 10),
    ])
    def test_sends_the_probe_with_the_providers_timeout(self, requests_stub, provider_id, timeout):
        _module.validate_api_key(provider_id, 'sk-test-key-1234')

        assert requests_stub.call_args.kwargs['timeout'] == timeout

    def test_covers_every_listed_provider(self):
        keyed_providers = {provider_id for provider_id in _module.PROVIDERS if not _module.uses_iam(provider_id)}
        assert set(_module._KEY_PROBES) == keyed_providers

    @pytest.mark.parametrize(('provider_id', 'method', 'url'), [
        ('claude', 'post', 'https://api.anthropic.com/v1/messages'),
        ('perplexity', 'get', 'https://api.perplexity.ai/v1/models'),
    ])
    def test_sends_the_probe_to_the_providers_endpoint(self, requests_stub, provider_id, method, url):
        _module.validate_api_key(provider_id, 'test-key-1234')

        assert (requests_stub.call_args.kwargs['method'], requests_stub.call_args.kwargs['url']) == (method, url)

    def test_reports_a_timed_out_probe_as_invalid_without_raising(self, requests_stub):
        requests_stub.side_effect = ProbeTimeout()

        assert _module.validate_api_key('claude', 'sk-test-key-1234') == {
            'valid': False,
            'error': 'Validation request timed out',
        }



# --- Model selection (2.17.0) -------------------------------------------------

def _store_key(api_key: str = 'sk-stored-key-1234') -> None:
    """Every secret read answers with ``api_key``."""
    mock_secrets.get_secret_value.side_effect = None
    mock_secrets.get_secret_value.return_value = {'SecretString': json.dumps({'api_key': api_key})}


def _reply(status: int, payload: Any = None) -> MagicMock:
    """An HTTP response carrying ``status`` and a JSON ``payload``."""
    response = MagicMock(status_code=status)
    response.json.return_value = payload
    return response


def _list_models(provider_id: str, groups: str = 'Admin') -> tuple[int, dict[str, Any]]:
    """Call GET /providers/{id}/models; return status and parsed body."""
    event = caller_event('GET', f'/api/providers/{provider_id}/models', path_params={'id': provider_id}, groups=groups)
    return invoke(_module, event)


class TestGetProvidersReportsTheModel:
    """GET /providers tells Settings which model a run will actually use."""

    def test_reports_the_configured_model_and_when_it_changed(self):
        _serve_config_rows({'openai': {
            'provider_id': 'openai', 'model': 'gpt-5.2', 'model_updated_at': '2026-09-28T10:00:00Z',
        }})

        _, body = _get_providers()

        openai = _provider(body, 'openai')
        assert {key: openai.get(key) for key in ('model', 'default_model', 'model_configurable', 'model_updated_at')} == {
            'model': 'gpt-5.2',
            'default_model': 'gpt-6-luna',
            'model_configurable': True,
            'model_updated_at': '2026-09-28T10:00:00Z',
        }

    def test_reports_a_stored_claude_model_as_configurable(self):
        _serve_config_rows({'claude': {'provider_id': 'claude', 'model': 'claude-opus-4-7'}})

        _, body = _get_providers()

        assert (_provider(body, 'claude')['model'], _provider(body, 'claude')['model_configurable']) == (
            'claude-opus-4-7', True,
        )

    def test_lists_meta_as_an_answer_engine_with_a_fixed_model(self):
        _, body = _get_providers()

        meta = _provider(body, 'meta')
        assert {key: meta.get(key) for key in ('name', 'description', 'docs_url', 'type', 'model', 'model_configurable')} == {
            'name': 'Meta',
            'description': 'Muse Spark with built-in web search',
            'docs_url': 'https://dev.meta.ai/',
            'type': 'llm',
            'model': 'muse-spark-1.3',
            'model_configurable': False,
        }

    def test_reads_a_meta_key_from_the_meta_secret(self):
        assert _module.PROVIDERS['meta']['secret_name'].endswith('meta-key')

    def test_enables_meta_with_its_key_probe(self, requests_stub):
        _store_key('meta-stored-key-1234')

        status, _ = _put_provider('meta', {'enabled': True})

        assert (status, requests_stub.call_args.kwargs['url']) == (200, 'https://api.meta.ai/v1/responses')

    def test_refuses_to_change_the_meta_model(self):
        status, body = _put_provider('meta', {'model': 'muse-spark-9'})

        assert (status, body['field']) == (400, 'model')

    def test_reports_perplexity_as_configurable_with_its_default(self):
        _, body = _get_providers()

        assert (_provider(body, 'perplexity')['model'], _provider(body, 'perplexity')['model_configurable']) == (
            'perplexity/sonar', True,
        )

    def test_keeps_the_static_label_for_a_search_provider(self):
        _, body = _get_providers()

        brave = _provider(body, 'brave')
        assert {key: brave.get(key) for key in ('model', 'default_model', 'model_configurable')} == {
            'model': 'web-search', 'default_model': None, 'model_configurable': False,
        }


class TestUpdateModel:
    """PUT /providers/{id} with `model`: prove it answers, then store it."""

    def test_stores_a_model_that_answered_the_check(self, requests_stub):
        _store_key()

        with patch.object(_module, 'get_timestamp', return_value='2026-09-28T12:00:00Z'):
            status, _ = _put_provider('gemini', {'model': 'gemini-2.5-pro'})

        assert status == 200
        assert mock_table.update_item.call_args_list[0].kwargs == {
            'Key': {'provider_id': 'gemini'},
            'UpdateExpression': 'SET model = :model, model_updated_at = :ts, updated_at = :ts',
            'ExpressionAttributeValues': {':model': 'gemini-2.5-pro', ':ts': '2026-09-28T12:00:00Z'},
        }

    def test_a_model_that_answered_the_check_records_a_success(self, requests_stub):
        """The check was a real answer with the stored key: once the model is stored, the health record says so."""
        _store_key()

        _put_provider('gemini', {'model': 'gemini-2.5-pro'})

        assert _update_expressions()[-1] == (
            'SET last_success_at = :ts, consecutive_failures = :zero '
            'REMOVE last_error, last_error_category'
        )

    def test_an_unchecked_model_records_no_success(self, requests_stub):
        _put_provider('gemini', {'model': 'gemini-2.5-pro', 'validate': False})

        assert all('last_success_at' not in expression for expression in _update_expressions())

    def test_checks_openai_with_the_exact_web_search_payload_runs_send(self, requests_stub):
        _store_key('sk-stored-key-1234')

        _put_provider('openai', {'model': 'gpt-5.2'})

        assert requests_stub.call_args.kwargs == {
            'timeout': 20,
            'method': 'post',
            'url': 'https://api.openai.com/v1/responses',
            'headers': {'Authorization': 'Bearer sk-stored-key-1234', 'Content-Type': 'application/json'},
            'json': {
                'model': 'gpt-5.2',
                'tools': [{'type': 'web_search'}],
                'tool_choice': 'required',
                'include': ['web_search_call.action.sources'],
                'input': 'Reply with the single word OK.',
            },
        }

    def test_checks_gemini_against_the_models_own_grounded_endpoint(self, requests_stub):
        _store_key('gm-stored-key-1234')

        _put_provider('gemini', {'model': 'gemini-2.5-pro'})

        kwargs = requests_stub.call_args.kwargs
        assert (kwargs['url'], kwargs['headers']['x-goog-api-key'], kwargs['json']['tools']) == (
            'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent',
            'gm-stored-key-1234',
            [{'googleSearch': {}}],
        )

    def test_checks_perplexity_with_the_agent_api_body_runs_send(self, requests_stub):
        _store_key('pplx-stored-key-1234')

        _put_provider('perplexity', {'model': 'openai/gpt-6-luna'})

        assert requests_stub.call_args.kwargs == {
            'timeout': 20,
            'method': 'post',
            'url': 'https://api.perplexity.ai/v1/agent',
            'headers': {'Authorization': 'Bearer pplx-stored-key-1234', 'Content-Type': 'application/json'},
            'json': {
                'model': 'openai/gpt-6-luna',
                'input': 'Reply with the single word OK.',
                'tools': [{'type': 'web_search'}],
                'max_output_tokens': 64,
                'instructions': 'Cite your sources inline using bracketed markers, one source per bracket, like [1][2].',
            },
        }

    def test_checks_claude_with_the_web_search_tool_runs_send(self, requests_stub):
        _store_key('claude-stored-key-1234')

        _put_provider('claude', {'model': 'claude-sonnet-4-6'})

        assert requests_stub.call_args.kwargs == {
            'timeout': 20,
            'method': 'post',
            'url': 'https://api.anthropic.com/v1/messages',
            'headers': {'x-api-key': 'claude-stored-key-1234', 'anthropic-version': '2023-06-01', 'content-type': 'application/json'},
            'json': {
                'model': 'claude-sonnet-4-6',
                'max_tokens': 64,
                'messages': [{'role': 'user', 'content': 'Reply with the single word OK.'}],
                'tools': [{'type': 'web_search_20260318', 'name': 'web_search', 'allowed_callers': ['direct']}],
            },
        }

    def test_refuses_a_claude_model_without_web_search_and_stores_nothing(self, requests_stub):
        _store_key()
        requests_stub.return_value = _anthropic_rejection('web_search is not supported on this model')

        status, body = _put_provider('claude', {'model': 'claude-3-haiku-20240307'})

        assert (status, body['details'], mock_table.update_item.call_args_list) == (
            400, 'web_search is not supported on this model', [],
        )

    def test_refuses_a_model_the_provider_rejects_and_stores_nothing(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(400, {'error': {'message': "Tool 'web_search_preview' is not supported with gpt-3.5-turbo."}})

        status, body = _put_provider('openai', {'model': 'gpt-3.5-turbo'})

        assert (status, body) == (400, {
            'error': 'Model check failed',
            'details': "Tool 'web_search_preview' is not supported with gpt-3.5-turbo.",
        })
        assert mock_table.update_item.call_args_list == []

    def test_reports_a_rejected_key_rather_than_a_bad_model(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(401, {'error': {'message': 'Incorrect API key provided'}})

        _, body = _put_provider('openai', {'model': 'gpt-5.2'})

        assert body['details'] == 'The stored API key was rejected'

    def test_reports_the_status_when_the_provider_gives_no_reason(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(500, 'not json')

        _, body = _put_provider('openai', {'model': 'gpt-5.2'})

        assert body['details'] == 'Unexpected status 500'

    @pytest.mark.parametrize('model', ['gemini-2.5-pro:streamGenerateContent', '../../v1/files', 'model id', 'x' * 101, 7])
    def test_refuses_an_id_that_is_not_a_safe_model_id(self, requests_stub, model):
        """The id is interpolated into Gemini's URL path; nothing but a plain id may get there."""
        _store_key()

        status, body = _put_provider('gemini', {'model': model})

        assert (status, body.get('field'), requests_stub.call_args_list) == (400, 'model', [])

    @pytest.mark.parametrize(('provider_id', 'model'), [
        ('openai', None), ('openai', ''), ('openai', '   '), ('openai', 'gpt-6-luna'), ('openai', 'gpt-5-nano'),
        ('perplexity', 'perplexity/sonar'), ('perplexity', 'sonar'), ('perplexity', 'sonar-pro'), ('perplexity', 'sonar-reasoning-pro'),
    ])
    def test_returns_to_the_default_by_removing_the_override(self, requests_stub, provider_id, model):
        """Blank, null, the default itself or a retired id read as the default store no id, so a future default moves this provider too."""
        _store_key()

        status, _ = _put_provider(provider_id, {'model': model})

        assert (status, _only_update()['UpdateExpression'], requests_stub.call_args_list) == (
            200, 'SET model_updated_at = :ts, updated_at = :ts REMOVE model', [],
        )

    def test_refuses_to_change_a_provider_without_a_model(self, requests_stub):
        status, body = _put_provider('brave', {'model': 'claude-opus-9'})

        assert (status, body.get('field'), mock_table.update_item.call_args_list) == (400, 'model', [])

    def test_asks_for_a_key_before_a_model_can_be_checked(self, requests_stub):
        status, body = _put_provider('openai', {'model': 'gpt-5.2'})

        assert (status, body.get('error'), requests_stub.call_args_list) == (
            400, 'Configure an API key before choosing a model', [],
        )

    def test_stores_without_the_check_when_validation_is_switched_off(self, requests_stub):
        status, _ = _put_provider('openai', {'model': 'gpt-5.2', 'validate': False})

        assert (status, _only_update()['ExpressionAttributeValues'][':model'], requests_stub.call_args_list) == (
            200, 'gpt-5.2', [],
        )

    def test_answers_500_when_the_model_cannot_be_saved(self, requests_stub):
        _store_key()
        mock_table.update_item.side_effect = ClientError({'Error': {'Code': 'InternalServerError'}}, 'UpdateItem')

        assert _put_provider('openai', {'model': 'gpt-5.2'}) == (500, {'error': 'Failed to save model'})

    def test_reports_the_model_now_in_effect(self, requests_stub):
        _store_key()
        _serve_config_rows({'openai': {'provider_id': 'openai', 'model': 'gpt-5.2'}})

        _, body = _put_provider('openai', {'model': 'gpt-5.2'})

        assert (body['model'], body['default_model']) == ('gpt-5.2', 'gpt-6-luna')


OPENAI_LISTING = {'data': [
    {'id': 'gpt-4.1', 'created': 1_700_000_000},
    {'id': 'gpt-5.2', 'created': 1_760_000_000},
    {'id': 'o4-mini', 'created': 1_740_000_000},
    {'id': 'gpt-4o-audio-preview', 'created': 1_750_000_000},
    {'id': 'gpt-4o-search-preview', 'created': 1_750_000_000},
    {'id': 'gpt-realtime', 'created': 1_750_000_000},
    {'id': 'text-embedding-3-large', 'created': 1_750_000_000},
    {'id': 'dall-e-3', 'created': 1_750_000_000},
    {'id': 'omni-moderation-latest', 'created': 1_750_000_000},
    {'id': 'gpt-5-mini'},
]}

_GEMINI_PRO = {'name': 'models/gemini-2.5-pro', 'supportedGenerationMethods': ['generateContent']}

GEMINI_LISTING = {'models': [
    {'name': 'models/gemini-3-flash-preview', 'supportedGenerationMethods': ['generateContent', 'countTokens']},
    _GEMINI_PRO,
    {'name': 'models/gemini-embedding-001', 'supportedGenerationMethods': ['embedContent']},
    {'name': 'models/gemini-2.5-flash-preview-tts', 'supportedGenerationMethods': ['generateContent']},
    {'name': 'models/gemini-2.0-flash-live-001', 'supportedGenerationMethods': ['bidiGenerateContent']},
    {'name': 'models/gemma-3-27b-it', 'supportedGenerationMethods': ['generateContent']},
    {'name': 'models/imagen-4.0-generate-001', 'supportedGenerationMethods': ['predict']},
]}

CLAUDE_LISTING = {'data': [
    {'type': 'model', 'id': 'claude-opus-4-7', 'display_name': 'Claude Opus 4.7'},
    {'type': 'model', 'id': 'claude-sonnet-4-6', 'display_name': 'Claude Sonnet 4.6'},
    {'type': 'model', 'id': 'claude-haiku-4-5-20251001', 'display_name': 'Claude Haiku 4.5'},
    {'type': 'model', 'id': 'claude-3-7-sonnet-20250219', 'display_name': 'Claude Sonnet 3.7'},
    {'type': 'model', 'id': 'claude-3-haiku-20240307', 'display_name': 'Claude Haiku 3'},
    {'type': 'model', 'id': 'not-a-claude-model'},
    {'type': 'model', 'id': 'claude-bad id'},
    'not an entry',
], 'has_more': False}


class TestListModels:
    """GET /providers/{id}/models feeds the Settings picker from the stored key."""

    def test_offers_openai_answer_models_newest_first(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, OPENAI_LISTING)

        status, body = _list_models('openai')

        assert (status, body['models']) == (200, ['gpt-5.2', 'o4-mini', 'gpt-4.1', 'gpt-5-mini'])

    def test_offers_gemini_models_that_can_generate_content(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, GEMINI_LISTING)

        _, body = _list_models('gemini')

        assert body['models'] == ['gemini-3-flash-preview', 'gemini-2.5-pro']

    def test_asks_gemini_for_the_whole_list_in_one_page(self, requests_stub):
        _store_key('gm-stored-key-1234')
        requests_stub.return_value = _reply(200, GEMINI_LISTING)

        _list_models('gemini')

        kwargs = requests_stub.call_args.kwargs
        assert (kwargs['url'], kwargs['params'], kwargs['headers']) == (
            'https://generativelanguage.googleapis.com/v1beta/models',
            {'pageSize': 1000},
            {'x-goog-api-key': 'gm-stored-key-1234'},
        )

    def test_reports_the_model_in_effect_alongside_the_list(self, requests_stub):
        _store_key()
        _serve_config_rows({'openai': {'provider_id': 'openai', 'model': 'gpt-5.2'}})
        requests_stub.return_value = _reply(200, OPENAI_LISTING)

        _, body = _list_models('openai')

        assert (body['id'], body['model'], body['default_model']) == ('openai', 'gpt-5.2', 'gpt-6-luna')

    def test_answers_502_with_the_providers_reason_when_listing_fails(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(429, {'error': {'message': 'Rate limit reached'}})

        assert _list_models('openai') == (502, {'error': 'Could not list models', 'details': 'Rate limit reached'})

    def test_answers_502_when_the_listing_is_not_json(self, requests_stub):
        _store_key()
        response = _reply(200)
        response.json.side_effect = ValueError('no json')
        requests_stub.return_value = response

        assert _list_models('gemini')[1]['details'] == 'Invalid response format'

    def test_offers_nothing_from_a_listing_without_a_model_list(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, {'object': 'list'})

        assert _list_models('openai')[1]['models'] == []

    def test_offers_claude_4_and_later_in_the_apis_order(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, CLAUDE_LISTING)

        assert _list_models('claude')[1]['models'] == ['claude-opus-4-7', 'claude-sonnet-4-6', 'claude-haiku-4-5-20251001']

    def test_asks_anthropic_for_the_whole_list_in_one_page(self, requests_stub):
        _store_key('claude-stored-key-1234')
        requests_stub.return_value = _reply(200, CLAUDE_LISTING)

        _list_models('claude')

        kwargs = requests_stub.call_args.kwargs
        assert (kwargs['method'], kwargs['url'], kwargs['params'], kwargs['headers']) == (
            'get',
            'https://api.anthropic.com/v1/models',
            {'limit': 1000},
            {'x-api-key': 'claude-stored-key-1234', 'anthropic-version': '2023-06-01', 'content-type': 'application/json'},
        )


    def test_asks_for_a_key_before_listing(self, requests_stub):
        status, body = _list_models('gemini')

        assert (status, body['error'], requests_stub.call_args_list) == (
            400, 'Configure an API key before choosing a model', [],
        )

    def test_refuses_a_provider_without_a_model(self, requests_stub):
        _store_key()

        assert _list_models('brave')[0] == 400

    def test_refuses_a_caller_outside_the_admin_group(self, requests_stub):
        _store_key()

        assert (_list_models('openai', groups='Viewer')[0], requests_stub.call_args_list) == (403, [])



class TestStoredKeys:
    """The masked key on the card and the uncached key the model check uses."""

    def test_masks_the_stored_key_on_the_provider_card(self):
        _store_key('sk-stored-key-1234')

        _, body = _get_providers()

        assert _provider(body, 'openai')['masked_key'] == 'sk-s...1234'

    @pytest.mark.parametrize('response', [{'SecretString': '{}'}, {'SecretBinary': b'binary'}])
    def test_reads_no_key_from_a_secret_without_one(self, response):
        mock_secrets.get_secret_value.side_effect = None
        mock_secrets.get_secret_value.return_value = response

        assert _module.stored_api_key('citation-analysis/openai-key') == ''

    def test_reads_no_key_quietly_when_the_secret_does_not_exist(self, caplog):
        with caplog.at_level(logging.ERROR):
            assert _module.stored_api_key('citation-analysis/openai-key') == ''

        assert caplog.records == []

    def test_logs_a_secret_read_that_failed_for_another_reason(self, caplog):
        mock_secrets.get_secret_value.side_effect = ClientError({'Error': {'Code': 'AccessDeniedException'}}, 'GetSecretValue')

        with caplog.at_level(logging.ERROR):
            assert _module.stored_api_key('citation-analysis/openai-key') == ''

        assert [record.getMessage() for record in caplog.records] == ['Error reading API key']


class TestUpdateApiKey:
    """PUT /providers/{id} with `api_key` (moved into `_apply_api_key` in 2.17.0)."""

    def test_stores_a_key_the_provider_accepted(self, requests_stub):
        requests_stub.return_value = _reply(200, {'data': []})

        status, _ = _put_provider('openai', {'api_key': '  sk-new-key-5678  '})

        assert (status, mock_secrets.put_secret_value.call_args.kwargs) == (200, {
            # The prefix comes from SECRETS_PREFIX at import, which other suites set.
            'SecretId': _module.PROVIDERS['openai']['secret_name'],
            'SecretString': json.dumps({'api_key': 'sk-new-key-5678'}),
        })
        assert _module.PROVIDERS['openai']['secret_name'].endswith('openai-key')

    def test_checks_the_key_by_default(self, requests_stub):
        _put_provider('openai', {'api_key': 'sk-new-key-5678'})

        assert requests_stub.call_args.kwargs['url'] == 'https://api.openai.com/v1/models'

    def test_refuses_a_key_the_provider_rejects(self, requests_stub):
        requests_stub.return_value = _reply(401)

        assert _put_provider('openai', {'api_key': 'sk-bad-key-5678'}) == (400, {
            'error': 'Invalid API key', 'details': 'Invalid API key',
        })

    def test_stores_without_the_check_when_validation_is_switched_off(self, requests_stub):
        _put_provider('openai', {'api_key': 'sk-new-key-5678', 'validate': False})

        assert (requests_stub.call_args_list, mock_secrets.put_secret_value.call_count) == ([], 1)

    @pytest.mark.parametrize(('length', 'status'), [(500, 200), (501, 400)])
    def test_accepts_keys_up_to_500_characters(self, requests_stub, length, status):
        assert _put_provider('openai', {'api_key': 'k' * length, 'validate': False})[0] == status

    def test_names_the_reason_a_key_is_too_long(self, requests_stub):
        assert _put_provider('openai', {'api_key': 'k' * 501})[1] == {'error': 'API key too long'}

    def test_answers_500_when_the_key_cannot_be_stored(self, requests_stub):
        requests_stub.return_value = _reply(200, {'data': []})
        mock_secrets.put_secret_value.side_effect = ClientError({'Error': {'Code': 'InternalServiceError'}}, 'PutSecretValue')

        assert _put_provider('openai', {'api_key': 'sk-new-key-5678'}) == (500, {'error': 'Failed to update API key'})

    def test_stops_before_the_model_when_the_key_is_refused(self, requests_stub):
        status, body = _put_provider('openai', {'api_key': 'k' * 501, 'model': 'gpt-5.2'})

        assert (status, body, mock_table.update_item.call_args_list) == (400, {'error': 'API key too long'}, [])

    def test_reports_the_masked_key_after_an_update(self, requests_stub):
        _store_key('sk-stored-key-1234')

        assert _put_provider('openai', {'enabled': True})[1]['masked_key'] == 'sk-s...1234'


class TestKeyProbeRequestsAndVerdicts:
    """The 1-token completion probes: what they send, and how their reply is read."""

    @pytest.mark.parametrize(('provider_id', 'request_kwargs'), [
        ('claude', {
            'url': 'https://api.anthropic.com/v1/messages',
            'headers': {'x-api-key': 'pk-1234', 'anthropic-version': '2023-06-01', 'content-type': 'application/json'},
            'json': {'model': 'claude-haiku-4-5', 'max_tokens': 1, 'messages': [{'role': 'user', 'content': 'ping'}]},
        }),
        ('meta', {
            'url': 'https://api.meta.ai/v1/responses',
            'headers': {'Authorization': 'Bearer pk-1234', 'Content-Type': 'application/json'},
            'json': {'model': 'muse-spark-1.3', 'input': 'ping', 'max_output_tokens': 16},
        }),
    ])
    def test_sends_the_cheapest_one_token_completion(self, requests_stub, provider_id, request_kwargs):
        _module.validate_api_key(provider_id, 'pk-1234')

        assert requests_stub.call_args.kwargs == {'timeout': 10, 'method': 'post', **request_kwargs}

    @pytest.mark.parametrize('provider_id', ['perplexity', 'claude', 'meta', 'firecrawl'])
    def test_names_a_refused_key_invalid(self, requests_stub, provider_id):
        requests_stub.return_value = _reply(401)

        assert _module.validate_api_key(provider_id, 'pk-1234') == {'valid': False, 'error': 'Invalid API key'}

    @pytest.mark.parametrize('provider_id', ['claude', 'meta', 'firecrawl'])
    def test_reports_the_status_of_an_unexpected_reply(self, requests_stub, provider_id):
        requests_stub.return_value = _reply(500, {'error': {'message': 'overloaded'}})

        assert _module.validate_api_key(provider_id, 'pk-1234') == {'valid': False, 'error': 'Unexpected status 500'}


class TestClaudeKeyProbeReadsTheCreditBalance:
    """
    Anthropic answers the 1-token probe with 400 for a key that authenticated
    but cannot be served. Every such 400 used to read as "key accepted", so a
    key with an exhausted credit balance was saved without a word.
    """

    def test_refuses_a_key_without_credit_with_anthropics_reason(self, requests_stub):
        requests_stub.return_value = _anthropic_rejection(CREDIT_EXHAUSTED_MESSAGE)

        assert _module.validate_api_key('claude', 'claude-test-key') == {'valid': False, 'error': CREDIT_EXHAUSTED_MESSAGE}

    def test_refuses_to_store_a_key_without_credit(self, requests_stub):
        requests_stub.return_value = _anthropic_rejection(CREDIT_EXHAUSTED_MESSAGE)

        assert _put_provider('claude', {'api_key': 'claude-test-key'}) == (400, {
            'error': 'Invalid API key', 'details': CREDIT_EXHAUSTED_MESSAGE,
        })
        assert mock_secrets.put_secret_value.call_args_list == []

    def test_still_accepts_a_key_on_an_unrelated_400(self, requests_stub):
        requests_stub.return_value = _anthropic_rejection('model: claude-haiku-4-5 is not available')

        assert _module.validate_api_key('claude', 'claude-test-key') == {
            'valid': True, 'note': 'Key accepted (model validation skipped)',
        }

    def test_names_a_key_anthropic_refuses_with_401_invalid(self, requests_stub):
        requests_stub.return_value = _reply(401, {'type': 'error', 'error': {'type': 'authentication_error', 'message': 'invalid x-api-key'}})

        assert _module.validate_api_key('claude', 'claude-test-key') == {'valid': False, 'error': 'Invalid API key'}


class TestGetProvidersReportsKeyState:
    """The `enabled` / `configured` flags on each provider card."""

    def test_reports_a_provider_switched_off_on_its_row_as_disabled(self):
        _serve_config_rows({'claude': CREDIT_EXHAUSTED_ROW})

        _, body = _get_providers()

        assert _provider(body, 'claude')['enabled'] is False

    def test_reports_a_row_that_never_recorded_the_flag_as_enabled(self):
        _serve_config_rows({'openai': {'provider_id': 'openai', 'last_success_at': '2026-08-19T09:00:00Z'}})

        _, body = _get_providers()

        assert _provider(body, 'openai')['enabled'] is True

    def test_reports_a_provider_with_a_stored_key_as_configured(self):
        _store_key()

        _, body = _get_providers()

        assert _provider(body, 'openai')['configured'] is True


class TestModelChecksAndListingsInDetail:
    """The verdicts `validate_model` / `list_models` return, beyond what the routes show."""

    def test_accepts_a_model_that_answered(self, requests_stub):
        assert _module.validate_model('openai', 'sk-test', 'gpt-5.2') == {'valid': True}

    @pytest.mark.parametrize('status', [401, 403])
    def test_blames_the_key_when_the_provider_refuses_it(self, requests_stub, status):
        requests_stub.return_value = _reply(status, {'error': {'message': 'nope'}})

        assert _module.validate_model('openai', 'sk-test', 'gpt-5.2') == {
            'valid': False, 'error': 'The stored API key was rejected',
        }

    def test_passes_on_the_providers_reason_for_an_unknown_model(self, requests_stub):
        requests_stub.return_value = _reply(404, {'error': {'message': 'models/gemini-9 is not found'}})

        assert _module.validate_model('gemini', 'gm-test', 'gemini-9') == {
            'valid': False, 'error': 'models/gemini-9 is not found',
        }

    def test_truncates_the_providers_reason_to_300_characters(self, requests_stub):
        requests_stub.return_value = _reply(400, {'error': {'message': 'x' * 400}})

        assert _module.validate_model('openai', 'sk-test', 'gpt-5.2')['error'] == 'x' * 300

    def test_falls_back_to_the_status_when_the_reason_is_not_text(self, requests_stub):
        requests_stub.return_value = _reply(400, {'error': {'message': 5}})

        assert _module.validate_model('openai', 'sk-test', 'gpt-5.2')['error'] == 'Unexpected status 400'

    def test_sends_gemini_the_json_headers(self, requests_stub):
        _module.validate_model('gemini', 'gm-test', 'gemini-2.5-pro')

        assert requests_stub.call_args.kwargs['headers'] == {'x-goog-api-key': 'gm-test', 'Content-Type': 'application/json'}

    def test_reports_a_refused_listing_as_invalid(self, requests_stub):
        requests_stub.return_value = _reply(500, 'not json')

        assert _module.list_models('openai', 'sk-test') == {'valid': False, 'error': 'Unexpected status 500'}

    def test_reports_a_listing_that_is_not_json_as_invalid(self, requests_stub):
        response = _reply(200)
        response.json.side_effect = ValueError('no json')
        requests_stub.return_value = response

        assert _module.list_models('openai', 'sk-test') == {'valid': False, 'error': 'Invalid response format'}

    def test_keeps_one_letter_o_series_ids_and_skips_a_bare_o(self, requests_stub):
        requests_stub.return_value = _reply(200, {'data': [{'id': 'o'}, {'id': 'o3', 'created': 5}, {'id': 'omni-x'}]})

        assert _module.list_models('openai', 'sk-test') == {'valid': True, 'models': ['o3']}

    def test_orders_models_without_a_date_as_the_oldest(self, requests_stub):
        requests_stub.return_value = _reply(200, {'data': [{'id': 'gpt-b'}, {'id': 'gpt-a', 'created': 0}]})

        assert _module.list_models('openai', 'sk-test')['models'] == ['gpt-a', 'gpt-b']

    @pytest.mark.parametrize('model_id', [
        'gpt-4o-audio-preview', 'gpt-realtime', 'gpt-4o-transcribe', 'gpt-4o-mini-tts',
        'gpt-image-1', 'gpt-4o-search-preview', 'gpt-3.5-turbo-instruct',
    ])
    def test_leaves_openai_models_that_cannot_answer_out_of_the_picker(self, requests_stub, model_id):
        requests_stub.return_value = _reply(200, {'data': [{'id': model_id}, {'id': 'gpt-5.2'}]})

        assert _module.list_models('openai', 'sk-test')['models'] == ['gpt-5.2']

    @pytest.mark.parametrize('entry', [
        *(pytest.param({'name': f'models/{model_id}', 'supportedGenerationMethods': ['generateContent']}, id=model_id) for model_id in (
            'gemini-embedding-exp', 'gemini-2.5-flash-preview-tts', 'gemini-2.5-flash-image',
            'gemini-live-2.5-flash', 'gemini-2.5-flash-native-audio',
        )),
        pytest.param('gemini-2.5-pro', id='entry-not-an-object'),
        pytest.param({'supportedGenerationMethods': ['generateContent']}, id='entry-without-a-name'),
    ])
    def test_leaves_gemini_entries_that_cannot_answer_out_of_the_picker(self, requests_stub, entry):
        requests_stub.return_value = _reply(200, {'models': [entry, _GEMINI_PRO]})

        assert _module.list_models('gemini', 'gm-test') == {'valid': True, 'models': ['gemini-2.5-pro']}

    def test_falls_back_to_the_status_when_an_error_body_is_not_json(self, requests_stub):
        response = _reply(502)
        response.json.side_effect = ValueError('no json')
        requests_stub.return_value = response

        assert _module.validate_model('openai', 'sk-test', 'gpt-5.2')['error'] == 'Unexpected status 502'

    @pytest.mark.parametrize(('call', 'label'), [
        (lambda: _module.validate_api_key('openai', 'sk-test'), 'API key validation for openai'),
        (lambda: _module.validate_model('gemini', 'gm-test', 'gemini-2.5-pro'), 'model check for gemini'),
        (lambda: _module.list_models('openai', 'sk-test'), 'model listing for openai'),
    ])
    def test_logs_which_outbound_call_failed(self, requests_stub, caplog, call, label):
        requests_stub.side_effect = ConnectionError('boom')

        with caplog.at_level(logging.ERROR):
            assert call() == {'valid': False, 'error': 'Validation failed'}

        assert [record.getMessage() for record in caplog.records] == [f'Error during {label}']

    def test_refuses_a_key_check_for_an_unknown_provider(self, requests_stub):
        assert _module.validate_api_key('acme', 'sk-test') == {'valid': False, 'error': 'Unknown provider'}


class TestRefusalDetails:
    """The field a refusal names, so the Settings form can point at it."""

    def test_names_the_model_field_when_no_key_is_stored(self, requests_stub):
        assert _put_provider('openai', {'model': 'gpt-5.2'})[1]['field'] == 'model'

    def test_names_the_provider_when_listing_a_provider_without_a_model(self, requests_stub):
        _store_key()

        assert _list_models('brave')[1] == {'error': 'The model of this provider cannot be changed', 'field': 'id'}

    def test_names_the_provider_when_listing_without_a_key(self, requests_stub):
        assert _list_models('gemini')[1]['field'] == 'id'

    def test_explains_why_a_search_provider_model_cannot_be_changed(self, requests_stub):
        assert _put_provider('brave', {'model': 'claude-opus-9'})[1]['error'] == 'The model of this provider cannot be changed'

    def test_explains_what_a_model_id_may_contain(self, requests_stub):
        assert _put_provider('gemini', {'model': 'bad id'})[1]['error'] == (
            'Model ids contain only letters, digits, dots, dashes and underscores (100 characters at most)'
        )

    def test_logs_a_model_that_could_not_be_saved(self, requests_stub, caplog):
        mock_table.update_item.side_effect = ClientError({'Error': {'Code': 'InternalServerError'}}, 'UpdateItem')

        with caplog.at_level(logging.ERROR):
            _put_provider('openai', {'model': None})

        assert 'Error saving provider model' in [record.getMessage() for record in caplog.records]

    def test_stamps_a_return_to_the_default(self, requests_stub):
        with patch.object(_module, 'get_timestamp', return_value='2026-09-28T12:00:00Z'):
            _put_provider('openai', {'model': None})

        assert _only_update()['ExpressionAttributeValues'] == {':ts': '2026-09-28T12:00:00Z'}

    def test_describes_openai_by_how_it_searches(self):
        _, body = _get_providers()

        assert _provider(body, 'openai')['description'] == 'Native web search via the Responses API'


# --- Provider refresh (2.37.0): Perplexity Agent API, Claude web_search_20260318 ---


class TestPerplexityAgentApiKeyProbe:
    """The key probe is the Agent API model listing: free, and 401 without a valid key."""

    def test_lists_the_models_with_the_key_as_a_bearer_token(self, requests_stub):
        _module.validate_api_key('perplexity', 'pplx-1234')

        assert requests_stub.call_args.kwargs == {
            'timeout': 5, 'method': 'get', 'url': 'https://api.perplexity.ai/v1/models',
            'headers': {'Authorization': 'Bearer pplx-1234'},
        }

    def test_accepts_a_key_the_listing_answers(self, requests_stub):
        requests_stub.return_value = _reply(200, PERPLEXITY_MODELS_LISTING)

        assert _module.validate_api_key('perplexity', 'pplx-1234') == {'valid': True}

    @pytest.mark.parametrize('status', [401, 500])
    def test_names_a_key_the_listing_refuses_invalid(self, requests_stub, status):
        requests_stub.return_value = _reply(status, {'error': {'message': 'Invalid API key provided.'}})

        assert _module.validate_api_key('perplexity', 'pplx-1234') == {'valid': False, 'error': 'Invalid API key'}


class TestPerplexityAgentApiModels:
    def test_offers_perplexitys_own_models_first_then_the_others_in_the_apis_order(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, PERPLEXITY_MODELS_LISTING)

        assert _list_models('perplexity')[1]['models'] == [
            'perplexity/kimi-k3', 'perplexity/sonar',
            'anthropic/claude-sonnet-5-5', 'google/gemini-3.6-flash', 'openai/gpt-6-luna', 'xai/grok-4.7',
        ]

    def test_asks_the_agent_api_for_its_models_with_the_stored_key(self, requests_stub):
        _store_key('pplx-stored-key-1234')
        requests_stub.return_value = _reply(200, PERPLEXITY_MODELS_LISTING)

        _list_models('perplexity')

        kwargs = requests_stub.call_args.kwargs
        assert (kwargs['method'], kwargs['url'], kwargs['headers']) == (
            'get', 'https://api.perplexity.ai/v1/models', {'Authorization': 'Bearer pplx-stored-key-1234'},
        )

    def test_leaves_ids_that_are_not_safe_out_of_the_picker(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, {'data': [
            {'id': 'perplexity/sonar'}, {'id': 'a/b/c'}, {'id': 'bad id'}, {'id': None}, 'not an entry',
        ]})

        assert _list_models('perplexity')[1]['models'] == ['perplexity/sonar']

    def test_stores_a_third_party_agent_api_model(self, requests_stub):
        _put_provider('perplexity', {'model': 'openai/gpt-6-luna', 'validate': False})

        assert _only_update()['ExpressionAttributeValues'][':model'] == 'openai/gpt-6-luna'

    def test_reports_a_saved_sonar_model_as_the_agent_api_sonar(self):
        _serve_config_rows({'perplexity': {'provider_id': 'perplexity', 'model': 'sonar-pro'}})

        _, body = _get_providers()

        assert _provider(body, 'perplexity')['model'] == 'perplexity/sonar'

    def test_proves_enabling_with_the_agent_api_sonar_for_a_saved_sonar_model(self, requests_stub):
        _store_key()
        _serve_config_rows({'perplexity': {'provider_id': 'perplexity', 'enabled': False, 'model': 'sonar-reasoning-pro'}})

        _put_provider('perplexity', {'enabled': True})

        assert (requests_stub.call_args.kwargs['url'], requests_stub.call_args.kwargs['json']['model']) == (
            'https://api.perplexity.ai/v1/agent', 'perplexity/sonar',
        )

    def test_explains_the_vendor_prefix_of_a_perplexity_model_id(self, requests_stub):
        assert _put_provider('perplexity', {'model': 'perplexity//sonar'})[1]['error'] == (
            'Model ids contain only letters, digits, dots, dashes and underscores (100 characters at most)'
            ', after a vendor prefix such as perplexity/'
        )

    @pytest.mark.parametrize('provider_id', ['openai', 'gemini', 'claude'])
    def test_refuses_a_vendor_prefixed_id_for_another_provider(self, requests_stub, provider_id):
        assert _put_provider(provider_id, {'model': 'google/gemini-3.6-flash'})[1]['field'] == 'model'


class TestClaudeModelCheckSendsDirectCallers:
    """The check asks Claude in direct mode, exactly as runs do, and only once."""

    def test_stores_the_model_after_one_direct_mode_check(self, requests_stub):
        _store_key()
        requests_stub.return_value = _reply(200, {'content': []})

        status, _ = _put_provider('claude', {'model': 'claude-haiku-4-5'})

        assert (status, [call.kwargs['json']['tools'][0]['allowed_callers'] for call in requests_stub.call_args_list]) == (
            200, [['direct']],
        )

    def test_checks_once_when_the_model_refuses_the_tool(self, requests_stub):
        _store_key()
        requests_stub.return_value = _anthropic_rejection('web_search is not supported on this model')

        _put_provider('claude', {'model': 'claude-3-haiku-20240307'})

        assert requests_stub.call_count == 1


# --- An IAM-authenticated provider: Amazon Bedrock Web Search (`agentcore`) ----------
# It has no secret: it is configured when the Web Search gateway stack is deployed,
# enabled by a real one-result search through the gateway, and it refuses an API key.


@pytest.fixture
def deployed():
    """The gateway stack deployed: the parameter holds its URL."""
    with patch.object(_module, 'gateway_url', return_value=GATEWAY_URL) as lookup:
        yield lookup


@pytest.fixture
def not_deployed():
    with patch.object(_module, 'gateway_url', return_value=None) as lookup:
        yield lookup


@pytest.fixture
def gateway_post():
    with patch.object(_module, 'post_signed', return_value=http_response(tool_reply([]))) as post:
        yield post


def _agentcore() -> dict[str, Any]:
    return _provider(_get_providers()[1], 'agentcore')


def _put(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return _put_provider('agentcore', body)


class TestListing:
    @pytest.mark.usefixtures('deployed')
    def test_describes_the_provider_as_an_iam_search_provider(self):
        provider = _agentcore()

        assert (provider['auth'], provider['type'], provider['model'], provider['model_configurable']) == (
            'iam', 'search', 'web-search', False,
        )

    @pytest.mark.usefixtures('deployed')
    def test_is_configured_without_a_key_when_the_gateway_is_deployed(self):
        provider = _agentcore()

        assert (provider['configured'], provider['masked_key']) == (True, None)

    @pytest.mark.usefixtures('not_deployed')
    def test_is_not_configured_when_the_gateway_is_not_deployed(self):
        assert _agentcore()['configured'] is False

    @pytest.mark.usefixtures('deployed')
    def test_never_reads_a_secret(self):
        _agentcore()

        assert [call for call in mock_secrets.get_secret_value.call_args_list if 'agentcore' in call.kwargs['SecretId']] == []


@pytest.mark.usefixtures('deployed')
class TestApiKey:
    def test_refuses_an_api_key(self):
        status, body = _put({'api_key': 'sk-not-needed'})

        assert (status, body['field']) == (400, 'api_key')
        mock_secrets.put_secret_value.assert_not_called()

    def test_refuses_to_validate_an_api_key(self):
        event = caller_event('POST', '/api/providers/agentcore/validate', body={'api_key': 'x'}, path_params={'id': 'agentcore'})

        status, body = invoke(_module, event)

        assert (status, body['field']) == (400, 'api_key')


class TestEnabling:
    @pytest.mark.usefixtures('deployed')
    def test_proves_the_gateway_with_a_one_result_search_and_enables(self, gateway_post):
        status, _ = _put({'enabled': True})

        assert status == 200
        assert gateway_post.call_args.args[:2] == (GATEWAY_URL, _module.search_payload('test', 1))

    @pytest.mark.usefixtures('not_deployed')
    def test_refuses_to_enable_before_the_gateway_stack_is_deployed(self, gateway_post):
        status, body = _put({'enabled': True})

        assert (status, body['field']) == (400, 'enabled')
        assert 'Deploy the Web Search gateway stack' in body['error']
        gateway_post.assert_not_called()

    @pytest.mark.usefixtures('deployed')
    def test_leaves_the_provider_off_when_the_gateway_refuses_the_search(self, gateway_post):
        gateway_post.return_value = http_response({'result': {'isError': True, 'content': [{'text': 'denied'}]}})

        status, body = _put({'enabled': True})

        assert (status, body['error'], body['details']) == (400, 'Provider check failed', 'Web Search failed: denied')

    @pytest.mark.usefixtures('deployed')
    @pytest.mark.usefixtures('deployed')
    @pytest.mark.parametrize('failure', [
        pytest.param(OSError('connection reset'), id='unreachable'),
        pytest.param(requests.exceptions.HTTPError('403 Client Error'), id='refused-caller'),
    ])
    def test_reports_a_gateway_that_cannot_be_used_without_raising(self, gateway_post, failure):
        gateway_post.side_effect = failure

        status, body = _put({'enabled': True})

        assert (status, body['details']) == (400, 'Validation failed')

    @pytest.mark.usefixtures('deployed')
    def test_disabling_never_calls_the_gateway(self, gateway_post):
        status, _ = _put({'enabled': False})

        assert status == 200
        gateway_post.assert_not_called()


class TestGatewayCheck:
    def test_accepts_a_gateway_that_answers_a_search(self, gateway_post):
        assert _module.validate_api_key('agentcore', GATEWAY_URL) == {'valid': True}

    def test_reports_a_tool_error(self, gateway_post):
        with patch.object(_module, 'parse_search_reply', side_effect=WebSearchGatewayError('Web Search failed: x')):
            assert _module.validate_api_key('agentcore', GATEWAY_URL) == {'valid': False, 'error': 'Web Search failed: x'}


class TestTimeBudget:
    """C6: every proving call fits the request's time budget, and nothing is saved until every check passed."""

    def test_stores_no_key_when_enabling_with_it_fails_its_check(self, requests_stub):
        requests_stub.side_effect = [_reply(200, {'data': []}), _reply(401)]

        status, _ = _put_provider('openai', {'api_key': 'sk-new-key-5678', 'enabled': True})

        assert (status, mock_secrets.put_secret_value.call_count) == (400, 0)

    def test_answers_503_and_writes_nothing_when_the_enable_check_runs_out_of_time(self, requests_stub):
        _store_key()
        with patch.object(_module, 'current_deadline', return_value=Deadline(0, lambda: 1.0)):
            status, body = _put_provider('openai', {'enabled': True})

        assert (status, body['error'], mock_table.update_item.call_args_list, requests_stub.call_args_list) == (
            503, 'The check ran out of time; nothing was saved', [], [],
        )

    def test_waits_only_what_the_budget_has_left_for_the_model_check(self, requests_stub):
        with patch.object(_module, 'current_deadline', return_value=Deadline(8.5, lambda: 1.0)):
            _module.validate_model('openai', 'sk-test-key-1234', 'gpt-5-mini')

        assert requests_stub.call_args.kwargs['timeout'] == 7.5

    def test_reports_a_timeout_the_budget_imposed_as_out_of_time(self, requests_stub):
        requests_stub.side_effect = ProbeTimeout()
        with patch.object(_module, 'current_deadline', return_value=Deadline(8.5, lambda: 1.0)):
            result = _module.validate_model('openai', 'sk-test-key-1234', 'gpt-5-mini')

        assert result == {'valid': False, 'error': _module.OUT_OF_TIME_MESSAGE, 'out_of_time': True}

    def test_records_no_failure_for_an_enable_check_the_budget_cut(self, requests_stub):
        _store_key()
        requests_stub.side_effect = ProbeTimeout()
        with patch.object(_module, 'current_deadline', return_value=Deadline(8.5, lambda: 1.0)):
            _put_provider('openai', {'enabled': True})

        assert mock_table.update_item.call_args_list == []

    def test_names_what_was_saved_when_a_later_write_fails(self, requests_stub):
        mock_table.update_item.side_effect = ClientError({'Error': {'Code': 'InternalServerError'}}, 'UpdateItem')

        status, body = _put_provider('openai', {'api_key': 'sk-new-key-5678', 'enabled': False, 'validate': False})

        assert (status, body) == (500, {'error': 'Failed to save configuration', 'saved': ['api_key']})


class TestGetProvidersReadsInParallel:
    def test_reads_every_providers_secret_and_row_once(self):
        _get_providers()

        assert (mock_secrets.get_secret_value.call_count, mock_table.get_item.call_count) == (
            len(_module.PROVIDERS) - 1, len(_module.PROVIDERS),
        )
