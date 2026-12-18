"""Owned pip gate. The parent attaches the Job Object before sending a command."""
import json
from pathlib import Path
import re
import subprocess
import sys


def codex_command(command, helper):
    # No generic python -c / script execution. Bind both the operation directory
    # and the executable to the active release and the recorded base interpreter.
    helper = Path(helper).resolve()
    source = helper.parents[1]
    if source.name != 'source' or source.parent.parent.name != 'startup-releases':
        return False
    data = source.parent.parent.parent
    if data.name != '.local-data' or command[1:3] != ['-I','-B']:
        return False
    create = len(command)==6 and command[3:5]==['-m','venv']
    origin = len(command)==5 and command[4]=='--origins'
    probe = len(command)==6 and command[4]=='--probe'
    if not create and not ((origin or probe) and Path(command[3]).resolve()==helper.with_name('verify-codex-update.py')):
        return False
    env = Path(command[-1]) if create else Path(command[0]).parent.parent
    if not re.fullmatch(r'update_[a-f0-9]{32}',env.name) or env!=data/'api-environments'/env.name or env!=env.resolve():
        return False
    area=data/'sdk-update-jobs/codex'/env.name
    if area!=area.resolve():return False
    record=json.loads(area.with_suffix('.json').read_bytes())
    if record.get('operation_id')!=env.name or Path(record['base']['archive']).resolve()!=source.parent:
        return False
    if create:
        return not env.exists() and Path(command[0])==Path(record['base']['environment']['python'])
    if Path(command[0])!=env/'Scripts/python.exe':return False
    if origin:return True
    return (Path(command[-1])==area and record.get('verification_attempt',{}).get('status')=='dispatched'
            and record.get('target',{}).get('environment',{}).get('python')==command[0])


def main():
    command = json.loads(sys.stdin.buffer.readline(65536))
    if (not isinstance(command, list) or len(command) < 4
            or any(not isinstance(v, str) for v in command) or not Path(command[0]).is_absolute()):
        return 2
    pip = command[1:3] == ['-m', 'pip']
    candidate = (len(command)==8 and command[1:3]==['-I','-B']
                 and Path(command[3]).resolve()==Path(__file__).with_name('prepare-workbuddy-package.py').resolve()
                 and command[4]=='--request' and Path(command[5]).is_absolute()
                 and command[6]=='--request-sha256' and len(command[7])==64)
    checker = (len(command)==6 and command[1:3]==['-I','-B']
               and Path(command[3]).resolve()==Path(__file__).with_name('verify-workbuddy-update-infrastructure.py').resolve()
               and command[4]=='--output' and Path(command[5]).is_absolute())
    if not (pip or candidate or checker or codex_command(command,__file__)):return 2
    return subprocess.run(command, stdin=subprocess.DEVNULL, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())
