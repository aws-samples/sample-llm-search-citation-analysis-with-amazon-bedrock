"""Meta (Muse Spark) in the search handler: the response shape its Responses API returns, and how a run uses it.

A Muse Spark answer interleaves ``reasoning``, ``web_search_call`` and ``message`` items. The early messages are
short narration ("I'll search for...") without annotations; the last message is the answer and carries the
``url_citation`` annotations. Only some ``web_search_call`` items list ``results``. All domains are fictional.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from testing.handler_fixtures import handler_fixture
from testing.search_handler_fixtures import SEARCH_HANDLER_ENV

_HERE = str(Path(__file__).resolve().parent)
search_handler = handler_fixture(_HERE, 'handler.py', 'search_handler_meta', env=SEARCH_HANDLER_ENV)

_FLEET = 'https://www.example-air.example/fleet'
_NEWS = 'https://news.example.org/2026/best-airlines'
_REVIEWS = 'https://reviews.example.net/example-air'
_FORUM = 'https://forum.example.org/threads/42'
_ANSWER = 'Example Air flies a modern fleet to Chile.'


def _message(text: str, *urls: str) -> dict[str, Any]:
    """A ``message`` item whose one ``output_text`` block cites ``urls`` with ``url_citation`` annotations."""
    annotations = [
        {'type': 'url_citation', 'url': url, 'title': 'Source', 'start_index': 0, 'end_index': len(text)}
        for url in urls
    ]
    return {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text, 'annotations': annotations}]}


def _search(*urls: str) -> dict[str, Any]:
    """A ``web_search_call`` item listing ``urls`` as its ``results`` (none listed without urls)."""
    item: dict[str, Any] = {'type': 'web_search_call', 'status': 'completed'}
    if urls:
        item['results'] = [{'type': 'text_result', 'url': url, 'title': 'Result', 'snippet': '...'} for url in urls]
    return item


def _answer(*output: Any) -> dict[str, Any]:
    """A response whose output holds ``output`` after a reasoning item (items may be malformed on purpose)."""
    return {'object': 'response', 'model': 'muse-spark-1.3', 'status': 'completed', 'output': [{'type': 'reasoning'}, *output]}


@pytest.fixture
def parse(search_handler):
    return search_handler._parse_meta_response


class TestMetaResponseText:
    def test_takes_the_answer_from_the_last_message_alone(self, parse):
        raw = _answer(_message("I'll search for Example Air."), _search(_FLEET), _message('Checking reviews.'), _message(_ANSWER, _FLEET))

        assert parse(raw).text == _ANSWER

    def test_reads_the_output_text_of_a_response_without_messages(self, parse):
        assert parse({'output': [], 'output_text': _ANSWER}).text == _ANSWER

    def test_has_no_text_when_nothing_answered(self, parse):
        assert parse({'output': [{'type': 'reasoning'}]}).text == ''


class TestMetaCitations:
    def test_cites_the_annotated_urls_once_each_in_order(self, parse):
        raw = _answer(_message(_ANSWER, _NEWS, _FLEET, _NEWS))

        assert parse(raw).citations == [_NEWS, _FLEET]

    def test_cites_the_annotations_of_every_message(self, parse):
        raw = _answer(_message('Narration.', _FORUM), _message(_ANSWER, _FLEET))

        assert parse(raw).citations == [_FORUM, _FLEET]

    @pytest.mark.parametrize(
        ('raw', 'expected'),
        [
            pytest.param(
                _answer(_search(_FLEET, _REVIEWS), _search(), _message(_ANSWER, _FLEET)),
                ([_FLEET], [_REVIEWS]),
                id='keeps the searched pages nothing cites as retrieved',
            ),
            pytest.param(
                _answer(_search(_REVIEWS), _message(f'See {_FLEET}.')),
                ([_FLEET], [_REVIEWS]),
                id='cites the urls written in the text when no annotation cites anything',
            ),
            pytest.param(
                _answer(_message('Example Air is an airline.')),
                ([], []),
                id='cites nothing for an answer that searched nothing',
            ),
        ],
    )
    def test_splits_the_cited_urls_from_the_retrieved_ones(self, parse, raw, expected):
        parsed = parse(raw)

        assert (parsed.citations, parsed.retrieved_urls) == expected

    def test_ignores_items_that_are_not_objects_and_results_without_a_url(self, parse):
        raw = _answer('stray', {'type': 'web_search_call', 'results': [{'title': 'no url'}, 'stray']}, _message(_ANSWER, _FLEET))

        assert parse(raw).retrieved_urls == []


class TestQueryMeta:
    @pytest.fixture
    def client(self, search_handler):
        client = MagicMock()
        client.responses_with_web_search.return_value = _answer(_search(_REVIEWS), _message(_ANSWER, _FLEET))
        with patch.object(search_handler, 'MetaClient', return_value=client) as client_class:
            client.client_class = client_class
            yield client

    def test_files_the_answer_its_citations_and_the_query_it_sent(self, search_handler, client):
        result = search_handler.query_meta('best airlines', 'meta-key', query_template='As a flyer, {keyword}')

        assert {name: result[name] for name in ('provider', 'query', 'response', 'citations', 'retrieved_urls', 'status')} == {
            'provider': 'meta',
            'query': 'As a flyer, best airlines',
            'response': _ANSWER,
            'citations': [_FLEET],
            'retrieved_urls': [_REVIEWS],
            'status': 'success',
        }

    def test_asks_muse_spark_by_default_with_the_slow_engine_attempts(self, search_handler, client):
        result = search_handler.query_meta('best airlines', 'meta-key')

        assert client.client_class.call_args.kwargs['model'] == 'muse-spark-1.3'
        assert client.responses_with_web_search.call_args.kwargs['max_retries'] == search_handler.SLOW_ENGINE_MAX_ATTEMPTS
        assert result['metadata']['model'] == 'muse-spark-1.3'

    def test_sends_the_market_to_the_client(self, search_handler, client):
        market = MagicMock()

        search_handler.query_meta('best airlines', 'meta-key', market=market)

        assert client.responses_with_web_search.call_args.kwargs['market'] is market

    def test_files_an_answer_without_text_as_no_answer(self, search_handler, client):
        client.responses_with_web_search.return_value = _answer(_search(_FLEET))

        assert search_handler.query_meta('best airlines', 'meta-key')['status'] == 'no_answer'

    def test_turns_a_failed_call_into_the_error_result(self, search_handler, client):
        client.responses_with_web_search.side_effect = RuntimeError('meta is down')

        result = search_handler.query_meta('best airlines', 'meta-key')

        assert (result['provider'], result['status'], result['query']) == ('meta', 'error', 'best airlines')


class TestMetaInTheRun:
    def test_runs_after_claude_with_its_own_secret(self, search_handler):
        runners = {provider_id: (secret, label) for provider_id, secret, label, _run in search_handler.PROVIDER_RUNNERS}
        ids = list(runners)

        assert (runners['meta'], ids.index('meta') - ids.index('claude')) == (('meta-key', 'Meta'), 1)

    def test_runs_on_the_model_of_its_definition_when_it_has_no_config_row(self, search_handler):
        table = MagicMock()
        table.get_item.return_value = {}

        with (
            patch.object(search_handler, 'dynamodb', MagicMock(Table=MagicMock(return_value=table))),
            patch.object(search_handler, 'query_meta') as query_meta,
        ):
            search_handler._provider_model_cache.clear()
            search_handler._run_meta_provider('best airlines', 'meta-key', None, None)

        assert query_meta.call_args.kwargs['model'] == 'muse-spark-1.3'

    @pytest.mark.parametrize(('item', 'enabled'), [(None, True), ({'provider_id': 'meta', 'last_success_at': 'x'}, True), ({'enabled': False}, False)],
                             ids=['no-row', 'health-row-only', 'switched-off'])
    def test_is_on_until_an_admin_switches_it_off(self, search_handler, item, enabled):
        table = MagicMock()
        table.get_item.return_value = {'Item': item} if item else {}

        with patch.object(search_handler, 'dynamodb', MagicMock(Table=MagicMock(return_value=table))):
            assert search_handler.is_provider_enabled('meta') is enabled

    def test_skips_meta_without_a_key(self, search_handler):
        with (
            patch.object(search_handler, 'get_api_key', return_value=None),
            patch.object(search_handler, 'is_provider_enabled', return_value=True),
            patch.object(search_handler, 'query_meta') as query_meta,
        ):
            results = search_handler.execute_all_providers('best airlines', providers=['meta'])

        assert (results, query_meta.call_count) == ([], 0)

    def test_budgets_three_attempts_of_the_meta_timeout_for_one_call(self, search_handler):
        assert search_handler.PROVIDER_CALL_WORST_CASE_SECONDS['meta'] == 3 * 120 + search_handler.RETRY_BACKOFF_SECONDS
