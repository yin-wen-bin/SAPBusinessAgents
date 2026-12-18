"""Fixed, owned candidate worker. Never run a model without a durable scoped consent."""
import importlib.util
import json
from pathlib import Path
import sys
import sysconfig


def main(args):
    site = Path(sysconfig.get_path('purelib')).resolve()
    for name in ('openai_codex','codex_cli_bin'):
        spec=importlib.util.find_spec(name)
        if not spec or not spec.origin or not Path(spec.origin).resolve().is_relative_to(site):
            return 2
    if args==['--origins']:return 0
    if len(args)!=2 or args[0]!='--probe':return 2
    area=Path(args[1]).resolve(strict=True)
    record=json.loads(area.with_suffix('.json').read_bytes())
    target=Path(record['target']['archive']).resolve(strict=True)
    data=Path(__file__).resolve().parents[4]
    if (data.name!='.local-data' or area!=data/'sdk-update-jobs/codex'/record['operation_id']
            or target!=data/'startup-releases'/record['target']['source_digest']
            or not sys.flags.isolated or not sys.dont_write_bytecode):
        return 2
    sys.path.insert(0,str(target/'source/src'))
    from sap_business_agents_platform.codex_update_proof import child
    from sap_business_agents_platform.startup_control import atomic
    try:
        child(area)
    except Exception as exc:
        safe=getattr(exc,'code',None)
        if safe not in {'sdk_update_binding_changed','sdk_candidate_terminal_invalid','sdk_candidate_echo_invalid',
                'runtime_cleanup_incomplete','runtime_deadline_exceeded','runtime_sdk_initialization_timeout'}:
            safe='sdk_candidate_verification_timeout' if isinstance(exc,TimeoutError) else 'sdk_candidate_verification_failed'
        atomic(area/'echo-error.json',{'code':safe})
        return 1
    return 0


if __name__=='__main__':raise SystemExit(main(sys.argv[1:]))
