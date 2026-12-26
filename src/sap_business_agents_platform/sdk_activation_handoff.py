"""One-shot, same-user Windows handoff; no resident updater or elevation.

Win32_Process.Create is used only to escape the API's taskkill /T ancestry.
Before any switch the child independently checks its SID and process ancestry.
"""
from __future__ import annotations

import json
import ntpath
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from .sdk_update import failure
from .startup_control import atomic, digest


HANDOFF_CODE = 'sdk_activation_handoff_unconfirmed'
HANDOFF_REASONS = frozenset({'launch', 'identity', 'ticket', 'timeout', 'ancestry'})


def blocked(reason):
    return failure(HANDOFF_CODE, 'waiting_maintenance', reason=reason)


def inventory(run=subprocess.run, pids=None):
    wanted=','.join(str(int(p)) for p in (pids or [os.getpid()]))
    script = ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
              "$wanted=@("+wanted+");$me=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
              "$ps=@(Get-CimInstance Win32_Process | ForEach-Object {"
              "$o=$null;if($wanted -contains $_.ProcessId){$o=Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid -ErrorAction Stop};"
              "[pscustomobject]@{pid=$_.ProcessId;parent=$_.ParentProcessId;birth=$_.CreationDate.ToUniversalTime().ToString('o');"
              "command=$_.CommandLine;image=$_.ExecutablePath;sid=$o.Sid}}); @{sid=$me;processes=$ps}|ConvertTo-Json -Depth 4 -Compress")
    result=run(['powershell.exe','-NoProfile','-Command',script],capture_output=True,encoding='utf-8',check=True,timeout=30)
    return json.loads(result.stdout)


def create_executor(command,root,run=subprocess.run):
    script=("$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
            "$v=[Console]::In.ReadToEnd()|ConvertFrom-Json;$since=[DateTime]::UtcNow;"
            "$s=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0};"
            "$c=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
            "@{CommandLine=$v.command;CurrentDirectory=$v.root;ProcessStartupInformation=$s};"
            "if($c.ReturnValue -ne 0){throw 'create'};"
            "$p=Get-CimInstance Win32_Process -Filter ('ProcessId='+$c.ProcessId);"
            "if(!$p -or $p.CreationDate.ToUniversalTime() -lt $since -or $p.CommandLine -cne $v.command){throw 'identity'};"
            "$o=Invoke-CimMethod -InputObject $p -MethodName GetOwnerSid;"
            "@{pid=$p.ProcessId;birth=$p.CreationDate.ToUniversalTime().ToString('o');sid=$o.Sid;"
            "image=$p.ExecutablePath;command=$p.CommandLine}|ConvertTo-Json -Compress")
    result=run(['powershell.exe','-NoProfile','-Command',script],input=json.dumps({'command':command,'root':str(root)}),
               capture_output=True,encoding='utf-8',check=True,timeout=30)
    created=json.loads(result.stdout)
    return created


def _base_images(env):
    # Runtime records store the resolved path. A Python distribution may
    # have launched through a junction. Never resolve paths supplied by a PID.
    base=env['base_python']
    yield base
    alias=getattr(sys,'_base_executable',None)
    if alias and not _same_image(alias,base):
        try:
            if _same_image(str(Path(alias).resolve(strict=True)),base):
                yield alias
        except (OSError,RuntimeError):
            return


def _redirected(child,parent,command,env):
    # Windows venv launchers replace argv[0], leaving one or two spaces
    # before the original flags. Match the *entire* remaining command verbatim.
    if (not env or not parent or not parent['birth'] or parent['birth']>child['birth']
            or parent['sid']!=child['sid'] or parent['command']!=command
            or not _same_image(parent.get('image'),env['python'])):
        return False
    prefix=subprocess.list2cmdline([env['python']])+' '
    if not command.startswith(prefix+'-I -B -X sapba_handoff='):
        return False
    args=command[len(prefix):]
    images=tuple(_base_images(env))
    return (any(_same_image(child.get('image'),path) for path in images)
            and any(child['command']==f'"{path}"{space}{args}' for path in images for space in (' ','  ')))


def verify_executor(rows,executor_pid,api_pid,expected_api,expected_command,*,environment=None):
    by_id={int(row['pid']):row for row in rows['processes']}
    child=by_id.get(executor_pid);api=by_id.get(api_pid)
    if (not child or not api or child is api or not rows['sid'] or not api['birth'] or not child['birth']
            or api['birth']!=expected_api['birth'] or api['sid']!=expected_api['sid'] or api['sid']!=rows['sid']
            or api['command']!=expected_api['command']
            or child['sid']!=rows['sid'] or (child['command']!=expected_command
                and not _redirected(child,by_id.get(child['parent']),expected_command,environment))):
        raise blocked('identity')
    seen=set();row=child
    while row and row['parent']:
        parent=by_id.get(int(row['parent']))
        if not parent:break
        if parent['birth']>row['birth']:break  # reused PID is not an ancestor
        if parent['pid']==api_pid or parent['pid'] in seen:
            raise failure('sdk_activation_executor_in_api_tree','waiting_maintenance',reason='ancestry')
        seen.add(parent['pid']);row=parent
    return {k:child[k] for k in ('pid','birth','sid','command')}


def _same_image(first, second):
    return bool(isinstance(first,str) and isinstance(second,str) and ntpath.isabs(first)
                and ntpath.isabs(second) and ntpath.normcase(first)==ntpath.normcase(second))


def verify_ready(rows,created,ready,api,command,env):
    # A venv redirector stays alive while its direct base-Python child runs.
    # The ready file nominates a PID; the OS, not the file, proves ownership.
    by_id={p['pid']:p for p in rows['processes']}
    claimed=ready.get('identity')
    if not isinstance(claimed,dict) or type(claimed.get('pid')) is not int or claimed['pid']<=0:
        raise blocked('identity')
    launcher=by_id.get(created['pid'])
    if (not launcher or not _same_image(launcher.get('image'),env['python'])
            or not _same_image(launcher['image'],created.get('image'))
            or any(launcher[k]!=created.get(k) for k in ('pid','birth','sid','command'))):
        raise blocked('identity')
    verify_executor(rows,created['pid'],api['pid'],api,command)
    identity=verify_executor(rows,claimed['pid'],api['pid'],api,command,environment=env)
    child=by_id[claimed['pid']]
    if (identity!=claimed or (child is not launcher and
            (child['parent']!=launcher['pid'] or child['birth']<launcher['birth']
             or not any(_same_image(child.get('image'),path) for path in _base_images(env))))):
        raise blocked('identity')
    # On Windows the *old API* may also be a venv child. Reject a sibling
    # underneath its verified redirector: stopping that tree would kill both.
    api_parent=by_id.get(by_id[api['pid']]['parent'])
    if (api_parent and _same_image(api_parent.get('image'),env['python'])
            and api_parent['birth']<=api['birth']):
        cursor=launcher
        while cursor:
            if cursor['pid']==api_parent['pid']:
                raise failure('sdk_activation_executor_in_api_tree','waiting_maintenance',reason='ancestry')
            parent=by_id.get(cursor['parent'])
            cursor=parent if parent and parent['birth']<=cursor['birth'] else None
    # Keep the accepted envelope compatible with the original frozen executor.
    return identity


def handoff(root,record,*,run=subprocess.run,clock=time.monotonic,sleep=time.sleep):
    return _handoff(root,record,os.getpid(),run=run,clock=clock,sleep=sleep)


def _handoff(root,record,api_pid,*,run=subprocess.run,clock=time.monotonic,sleep=time.sleep,before_accept=None):
    if os.name!='nt':raise failure('sdk_update_platform_unsupported','waiting_maintenance')
    root=Path(root);area=root/'.local-data/sdk-update-jobs/codex'/record['operation_id']
    attempt=uuid.uuid4().hex
    command=subprocess.list2cmdline([record['base']['environment']['python'],'-I','-B','-X','sapba_handoff='+attempt,
        str(Path(record['base']['archive'])/'source/scripts/service-startup.py'),'activate-sdk',
        '--root',str(root),'--operation',record['operation_id'],
        '--port',str(record['base']['api_port']),'--site-port',str(record['base']['site_port']),'--no-browser'])
    rows=inventory(run,pids=[api_pid]);api=next((p for p in rows['processes'] if p['pid']==api_pid),None)
    if not api or not rows['sid'] or api['sid']!=rows['sid']:raise blocked('identity')
    # Use the existing launcher's 90-second bootstrap bound. This handshake
    # precedes service mutation and is not an extension of installation/cleanup.
    until=clock()+90
    ticket={'operation_id':record['operation_id'],'attempt':attempt,'expires_at':time.time()+90,'api':api,'command':command,
            'configuration':record['configuration'],'base':record['base'],'target':record['target']}
    ticket['digest']=digest(ticket)
    atomic(area/'handoff.json',ticket)
    # JSON on stdin, not interpolated shell commands or credentials.
    try:created=create_executor(command,root,run)
    except (subprocess.SubprocessError,OSError,ValueError):raise blocked('launch') from None
    stale=False
    while clock()<until:
        path=area/'executor-ready.json'
        if path.exists():
            try:ready=json.loads(path.read_bytes())
            except (OSError,ValueError):raise blocked('ticket') from None
            if not isinstance(ready,dict):raise blocked('ticket')
            if ready.get('ticket_digest')!=ticket['digest']:
                stale=True;sleep(.1);continue
            candidate=ready.get('identity')
            if not isinstance(candidate,dict) or type(candidate.get('pid')) is not int or candidate['pid']<=0:raise blocked('identity')
            def observed():
                try:rows=inventory(run,pids=[created['pid'],candidate['pid'],api_pid])
                except (subprocess.SubprocessError,OSError,ValueError):raise blocked('identity') from None
                return verify_ready(rows,created,ready,api,command,record['base']['environment'])
            identity=observed()
            if before_accept:
                before_accept(created['pid'],identity['pid'])
                if observed()!=identity:raise blocked('identity')
            if json.loads((area/'handoff.json').read_bytes())!=ticket:raise blocked('ticket')
            if clock()>=until or time.time()>=ticket['expires_at']:raise blocked('timeout')
            atomic(area/'executor-accepted.json',{'ticket_digest':ticket['digest'],'identity':identity})
            return identity
        sleep(.1)
    # No acceptance => the gated executor exits without stopping anything.
    raise blocked('ticket' if stale else 'timeout')
