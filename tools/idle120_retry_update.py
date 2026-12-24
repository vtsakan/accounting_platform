"""Operator-only continuation using the existing1395-test image and a separate VM journal."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import idle120_update as original
import image
import preview_common as common
import preview_cr008_release as previous
from r1_gate import digest_bytes,require
from vm_material_release import ssh

ROOT=common.ROOT
MANIFEST=ROOT/'docs/implementation/evidence/IDLE120-RETRY-source.json'
OLD_CONFIG=ROOT/'private/vm-idle120.json'
CONFIG=ROOT/'private/vm-idle120-retry.json'
STAGE='accounting-idle120-retry-stage'
REPORT='docs/implementation/evidence/IDLE120-RETRY-verification.json'
TRACK='docs/implementation/state.md'
FAILED_COMMIT='b483ffa7979cca630400d0f749ef16ace20e358f'  # pragma: allowlist secret -- actual operator update
original.STAGE=STAGE


def source_gate():
    revision,context=original.source_gate()
    require(subprocess.run(['git','merge-base','--is-ancestor',FAILED_COMMIT,revision],cwd=ROOT,capture_output=True).returncode==0,
        'Retain the actual1395-test native update history')
    manifest=json.loads(MANIFEST.read_text())
    require(manifest['status']=='Prepared' and manifest['application_context_digest']==context['digest']
        and manifest['failed_native_commit']==FAILED_COMMIT,'Retry source identity differs')
    for name,expected in manifest['prepared_sha256'].items():
        p=ROOT/name
        require(p.is_file() and not p.is_symlink() and digest_bytes(p.read_bytes())==expected,'Prepared retry source differs: '+name)
    return revision,context


def configure():
    revision,context=source_gate()
    require(OLD_CONFIG.is_file() and not OLD_CONFIG.is_symlink(),'Retain the original private update configuration')
    old=json.loads(OLD_CONFIG.read_text());original.delivery_proof(old['delivery'],context)
    require(old['target']['deployment_commit']==FAILED_COMMIT and old['delivery']['image']['verification_revision']=='git:'+FAILED_COMMIT
        and old['target']['published']['image_id']==old['delivery']['image']['image_id']
        and old['target']['published']['context_digest']==context['digest']
        and old['deployment_guards_passed']==257,'Require the exact actual tested image and tool result')
    if CONFIG.exists():
        value=json.loads(CONFIG.read_text())
        require(value['original_config_sha256']==common.file_sha(OLD_CONFIG) and value['source']==old['source']
            and value['target']['published']==old['target']['published'] and value['delivery']==old['delivery'],
            'Retain the exact previous configuration and retry binding')
        return value
    raw=ssh(old['source'],'sudo -n cat /etc/accounting/idle120-state.json',json_output=False)
    failed=json.loads(raw)
    require(failed['phase']=='rolled_back_same_database' and failed['source']==old['source'] and failed['target']==old['target']
        and failed.get('public_cutover_started') is True and failed.get('idle_policy',{}).get('idle_seconds')==7200
        and 'capacity' not in failed and 'runtime' not in failed,'Require the observed rolled-back missing-capacity attempt')
    value=deepcopy(old);value['target']['deployment_commit']=revision
    value['failed_attempt_sha256']=digest_bytes(raw)
    value['original_config_sha256']=common.file_sha(OLD_CONFIG)
    value['previous_native_files']={str(p.relative_to(ROOT)):common.file_sha(p) for p in (ROOT/'docs/implementation/evidence').glob('*.json')}
    common.private_json(CONFIG,value,exclusive=True)
    return value


def remote(value,action,*args):
    gcp=value['source']['gcp']
    command=shlex.join(['sudo','-n','python3',STAGE+'/tools/idle120_retry_host.py',action,*map(str,args)])
    result=subprocess.run(['gcloud','compute','ssh',gcp['ssh_user']+'@'+gcp['vm_name'],
        '--project='+gcp['project_id'],'--zone='+gcp['zone'],'--tunnel-through-iap','--quiet','--command='+command],
        capture_output=True,env={**os.environ,'CLOUDSDK_CORE_LOG_HTTP':'false'})
    try:record=json.loads(result.stdout)
    except (ValueError,TypeError):raise RuntimeError('VM transport stopped; use the retry status before another attempt') from None
    require(isinstance(record,dict),'Unexpected VM response')
    if result.returncode or record.get('status')=='Stopped':
        allowed={'status','error','reason','program','exit_code','missing_key','at'}
        if set(record)<=allowed:print('IDLE120-RETRY-FAILURE '+json.dumps(record),flush=True)
        raise RuntimeError('Retry stopped; retain its original and retry journals and inspect status')
    return record


def github():
    source_gate();return original.github()


def deploy(value):
    original.transfer(value)
    status=remote(value,'status')
    if status['status']=='Not applied':
        plan=remote(value,'plan','--input',STAGE+'/input.json')
        require(plan['status']=='Ready' and plan['source_idle_seconds']==1800 and plan['services_restarted'] is False,
            'The read-only retry preflight did not pass')
        print(json.dumps(plan),flush=True)
    else:
        require(status['status'] in {'awaiting_public','verified'},'A retry requires status inspection or explicit rollback')
    github()
    print('[IDLE120-RETRY] Reusing the verified image; measuring capacity and retaining the same database.',flush=True)
    state=remote(value,'install','--input',STAGE+'/input.json','--bundle',STAGE+'/source.tar')
    if state['phase']!='verified':
        from demo_release import public_checks
        from vm_material_release import public_assets
        checks=public_checks(value['target']['hostname']);checks.update(public_assets(state))
        proof=ROOT/'private/idle120-retry-public.json';common.private_json(proof,checks)
        gcp=value['source']['gcp']
        original.publisher.gcloud(value['source'],'compute','scp',proof,gcp['ssh_user']+'@'+gcp['vm_name']+':'+STAGE+'/public.json',
            '--zone='+gcp['zone'],'--tunnel-through-iap')
        state=remote(value,'complete','--proof',STAGE+'/public.json')
    common.private_json(ROOT/'private/idle120-retry-state.json',state)
    require(state['phase']=='verified' and state['idle_policy']['idle_seconds']==7200,'The live120-minute policy is not verified')
    require(value['original_config_sha256']==common.file_sha(OLD_CONFIG),'The previous private configuration changed')
    report={'step':'IDLE120-RETRY','status':'Verified','verified_at':state['completed_at'],
        'application_commit':'git:'+value['target']['published']['commit'],'deployment_commit':'git:'+value['target']['deployment_commit'],
        'image':value['target']['published']['image'],'application_context_digest':value['target']['published']['context_digest'],
        'idle_minutes':120,'idle_seconds':7200,'activity_resets_idle_timer':True,'absolute_session_hours':8,
        'production_tests_previously_passed':1395,'financial_cases_previously_passed':36,'deployment_guards_previously_passed':257,
        'production_suite_rerun':False,'image_rebuilt':False,'capacity_measured':state['capacity'],
        'original_failed_journal_sha256':state['failed_attempt_sha256'],'original_failed_journal_retained':True,
        'same_current_database':True,'schema_migrations':0,'database_container_restarted':False,
        'original_rows_preserved_before_activation':True,'accounts_mfa_or_keys_reset':False,
        'runtime':state['runtime'],'public_checks':state['public_checks'],'agent_native_execution':False,
        'full_requirement_acceptances_pending':85,'browser_acceptance':'Pending operator review'}
    path=ROOT/REPORT
    if path.exists():require(json.loads(path.read_text())==report,'Retain the existing successful retry result')
    else:
        common.private_json(path,report,exclusive=True)
        track=ROOT/TRACK;before=track.read_bytes();require(b'<!-- IDLE120-RETRY -->' not in before,'Retain existing retry tracking')
        track.write_bytes(before+b'\n\n<!-- IDLE120-RETRY -->\nOperator-Verified idle120 retry: tested1395/36 image reused without rebuild; actual capacity recorded, old failed journal retained, same current42 database and65 tables. Live inactivity120 minutes; absolute8-hour limit unchanged. All85 full acceptances Pending.\n<!-- /IDLE120-RETRY -->\n')
    require(all(common.file_sha(ROOT/name)==expected for name,expected in value['previous_native_files'].items()),
        'A previous genuine report changed')
    allowed={REPORT,TRACK}
    changed=set(previous.git('diff','--name-only','HEAD').splitlines())|set(previous.git('ls-files','--others','--exclude-standard').splitlines())
    require(changed<=allowed,'Retain unrelated local changes before recording the retry')
    if changed:
        previous.git('add','--',*sorted(allowed),capture=False)
        previous.git('commit','-m','docs: record verified120-minute idle retry with measured capacity','--',*sorted(allowed),capture=False)
    github();print(json.dumps(report,indent=2),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=('source','all','status','rollback'))
    args=parser.parse_args();os.chdir(ROOT)
    try:
        if args.action in {'status','rollback'}:
            value=json.loads(CONFIG.read_text());print(json.dumps(remote(value,args.action)));return
        revision,_=source_gate()
        if args.action=='source':
            print(json.dumps({'status':'Prepared','scope':'deployment-helper-only','idle_minutes':120,'runtime_executed':False}));return
        deploy(configure())
    except (RuntimeError,OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as error:
        reason=str(error) if type(error) is RuntimeError else 'Retry stopped; private data and previous reports retained'
        parser.exit(1,'IDLE120-RETRY stopped: '+reason+'\n')


if __name__=='__main__':main()
