"""Read two existing CLI trace files and a failed model-check journal. No SDK is started."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path


def replay(job_path, traces):
    from sap_business_agents_platform.workbuddy_diagnostics import native_output_diagnostic
    from sap_business_agents_platform.workbuddy_environment import WorkBuddyError
    from sap_business_agents_platform.workbuddy_model_protocol import Challenge, SCHEMA, TOOL
    from sap_business_agents_platform.workbuddy_model_probe import DataEnvelopeProbe
    def require(value):
        if not value:
            raise ValueError('replay input or assertion does not match the recorded failure')
    job = json.loads(job_path.read_bytes())
    require(job['operation']=='model_check' and job['status']=='timed_out' and job['cleanup_complete'] is True
            and job['last_progress']['terminal_result_received'] is False)
    spans = {}
    evidence = {}
    for path in traces:
        raw = path.read_bytes()
        evidence[path.name] = hashlib.sha256(raw).hexdigest()
        for line in raw.decode('utf-8').splitlines():
            span = json.loads(line).get('span', {})
            if span.get('name') in ('StructuredOutput','mcp__sapba__compatibility_echo') and span.get('status') in ('ok','error'):
                spans[span['spanId']] = span
    echoes = [s for s in spans.values() if s['name']=='mcp__sapba__compatibility_echo']
    outputs = [s for s in spans.values() if s['name']=='StructuredOutput']
    require(len(outputs)==2 and len(echoes)==1 and echoes[0]['status']=='ok')
    echo = json.loads(json.loads(echoes[0]['toolOutput'])['text'])
    challenge = Challenge()
    challenge.challenge,challenge.receipt = echo['challenge'],echo['receipt']
    require(asyncio.run(challenge.handle(TOOL,json.loads(echoes[0]['toolInput'])))==echo)
    rows = []
    for span in sorted(outputs,key=lambda s:s['startedAt']):
        wire = json.loads(span['toolInput'])
        old = native_output_diagnostic(wire,SCHEMA,operation='model_check',phase='native_candidate')
        require(span['status']=='error' and not old['schema_valid'] and old['output_sha256']==job['last_output_check']['output_sha256'])
        handler = DataEnvelopeProbe(challenge)
        feedback = handler.check(wire,origin='formatter_hook',phase='native_candidate',
                                 submission_id=hashlib.sha256(span['spanId'].encode()).hexdigest())['repair_feedback']
        require(feedback['terminal_validated'] and challenge.verify(wire['data'])['tool_calls']==1)
        try:
            handler.result({'text':json.dumps(wire),'output_format':'native_json_schema'})
        except WorkBuddyError as exc:
            require(exc.code=='workbuddy_structured_output_missing')
        else:
            raise ValueError('a tool argument was incorrectly accepted as a final result')
        rows.append({'at':span['startedAt'],'old_rejection_reproduced':True,'wire_schema_and_echo_match':True,
                     'terminal_received':False,'eligible_for_activation':False})
    return {'source_job_sha256':hashlib.sha256(job_path.read_bytes()).hexdigest(),'trace_sha256':evidence,
            'submissions':rows,'model_calls':0,'sap_calls':0}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--job',required=True,type=Path)
    p.add_argument('--trace',required=True,type=Path,action='append')
    a=p.parse_args()
    print(json.dumps(replay(a.job,a.trace),indent=2))
