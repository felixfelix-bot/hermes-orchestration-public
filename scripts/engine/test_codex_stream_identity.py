"""Distinct Responses item/call IDs must preserve parallel tool arguments."""
import json
from codex_lane import CodexStreamTranslator


def test_distinct_item_ids_route_parallel_arguments():
    translator = CodexStreamTranslator('fixture')
    chunks = []
    for i in range(2):
        chunks += translator.feed_event({'type': 'response.output_item.added', 'item': {
            'type': 'function_call', 'id': f'item{i}', 'call_id': f'call{i}',
            'name': 'read_file', 'arguments': ''}})
    for i in (1, 0):
        chunks += translator.feed_event({'type': 'response.function_call_arguments.delta',
            'item_id': f'item{i}', 'delta': json.dumps({'path': f'/fixture/{i}'})})
    arguments = {0: '', 1: ''}
    for chunk in chunks:
        obj = json.loads(chunk.decode().removeprefix('data: ').strip())
        for call in obj['choices'][0]['delta'].get('tool_calls', []):
            arguments[call['index']] += call['function'].get('arguments', '')
    assert arguments == {i: json.dumps({'path': f'/fixture/{i}'}) for i in range(2)}
