import json
import logging

from core.logging import JsonFormatter


def test_json_formatter_outputs_valid_json_with_exception():
    try:
        raise ValueError('boom')
    except ValueError:
        import sys
        record = logging.LogRecord('x', logging.ERROR, __file__, 1, 'hi %s', ('a',), sys.exc_info())
    data = json.loads(JsonFormatter().format(record))
    assert data['message'] == 'hi a'
    assert data['level'] == 'ERROR'
    assert 'ValueError' in data['exception']
