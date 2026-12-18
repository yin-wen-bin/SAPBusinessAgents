"""Offline native SDK double, speaking the real supervisor's process protocol."""
import hashlib
import json
import re
import sys

r = json.loads(sys.stdin.readline())
base = {k: r[k] for k in ('task_id', 'attempt_id')}
def emit(kind, **fields):
    print(json.dumps({'kind': kind, **base, **fields}), flush=True)

emit('hello', **{k:r[k] for k in ('protocol','operation','environment_digest','runtime_digest','deadline','terminal_contract')})
p = r['payload']
assert list(p['output_schema']['properties']) == ['data'] and r['mode'] == 'bounded'
assert 'one outer key named data' in p['prompt']
challenge = re.search(r'challenge=([0-9a-f]{32})', p['prompt'])[1]
emit('tool_call', call_id='echo', tool='compatibility_echo', arguments={'challenge':challenge})
echo = json.loads(sys.stdin.readline())['result']
inner = {**echo, 'status':'ok','optional':None,'count':1,'nested':{'kind':'echo'}}
wrapped = {'data':inner}
def check(v, phase, origin, n):
    emit('schema_check', value=v, call_id=('%032x'%n), phase=phase, origin=origin,
         submission_id=hashlib.sha256(str(n).encode()).hexdigest() if origin!='native_terminal' else None)
    return json.loads(sys.stdin.readline())

bad = check(inner,'native_candidate','formatter_hook',1)
assert not bad['schema_valid'] and bad['repair_feedback']['probe_reason']=='probe_data_outer'
assert 'one outer key named data' in bad['repair_feedback']['instruction']
assert check(wrapped,'native_candidate','formatter_hook',2)['schema_valid']
model = r['snapshot']['model']
if model != 'no-terminal':
    assert check(wrapped,'native_terminal','native_terminal',3)['schema_valid']
if model == 'spoofed-terminal':
    wrapped['data']['receipt']='other'
emit('result',result={'text':json.dumps(wrapped),'output_format':'native_json_schema','actual_model':model,
                      'model_identity_source':'assistant_message'})
