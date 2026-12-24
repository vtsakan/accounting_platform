"""Separate retry with a real capacity record; preserve the rolled-back attempt."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
import time

import image
import operations_common as oc
import operations_host as ops
import preview_common as common
import preview_host as host
import preview_cr012_label_runtime as runtime
import preview_cr008_scanner as scanner
from r1_gate import digest_bytes,digest_object,require
from vm_material_common import release_context
from vm_material_host import merge_hashed_assets
from vm_upgrade_host import inventory,migrations,pause_timers,wait_web

STATE=Path('/etc/accounting/idle120-retry-state.json')
HOLD=Path('/etc/accounting/idle120-retry-in-progress')
OLD_STATE=Path('/etc/accounting/cr012-label-preview-state.json')
OLD_CONTEXT='sha256:6452f9373016e8aed89c4bf810d3aeb43e3cb71f6fd39759a92918ca10891744'
MANIFEST='docs/implementation/evidence/IDLE120-source.json'
FAILED_STATE=Path('/etc/accounting/idle120-state.json')
FAILED_HOLD=Path('/etc/accounting/idle120-in-progress')
FAILED_COMMIT='b483ffa7979cca630400d0f749ef16ace20e358f'  # pragma: allowlist secret -- actual operator update


def current_idle(config):
    code='import django,json;django.setup();from django.conf import settings as s;print(json.dumps({"idle_seconds":s.AUTH_IDLE_SECONDS,"absolute_seconds":s.AUTH_ABSOLUTE_SECONDS}))'
    return runtime.compose(config,'exec','-T','web','python','-c',code,json_output=True)


def retry_preflight(value):
    require(FAILED_STATE.is_file() and not FAILED_STATE.is_symlink(),'Retain the original failed journal')
    raw=FAILED_STATE.read_bytes();failed=json.loads(raw)
    require(digest_bytes(raw)==value['failed_attempt_sha256'],'The original failed journal changed')
    require(failed['phase']=='rolled_back_same_database' and not FAILED_HOLD.exists() and not HOLD.exists(),
        'Require the recorded completed rollback with both holds clear')
    require(failed['source']==value['source'] and failed['target']['deployment_commit']==FAILED_COMMIT
        and failed['target']['published']==value['target']['published']
        and failed['source']['db_name']==failed['target']['db_name']==value['target']['db_name'],
        'The retained attempt or immutable tested image differs')
    require(failed.get('public_cutover_started') is True and failed.get('idle_policy',{}).get('idle_seconds')==7200
        and 'capacity' not in failed and 'runtime' not in failed,
        'The rollback does not match the observed missing-capacity contract; inspect it')
    require(host.load()==failed['source'] and ops.load()==failed['source_operations'],
        'The original configuration and backup binding must be restored')
    runtime.same_database_process(failed)
    require(runtime.queue_storage(value['source'])==failed['queue_storage'],'The retained durable queue differs')
    for name,expected in failed['previous_journals'].items():
        p=Path(name)
        require(p.is_file() and not p.is_symlink() and digest_bytes(p.read_bytes())==expected,
            'A preceding genuine deployment journal changed')
    runtime.source_check(value['source'])
    policy=current_idle(value['source'])
    require(policy=={'idle_seconds':1800,'absolute_seconds':28800},'The source runtime is not the restored30-minute image')
    return runtime.capacity(value['source'])


def public_failure(error):
    result={'error':type(error).__name__,'reason':'Retry stopped; inspect its recorded phase'}
    safe={
        'The original failed journal changed',
        'Require the recorded completed rollback with both holds clear',
        'The rollback does not match the observed missing-capacity contract; inspect it',
        'The original configuration and backup binding must be restored',
        'The source runtime is not the restored30-minute image',
        'Expected the retained4GiB VM with sufficient free memory; no resize was attempted',
        'Insufficient retained-disk space for the current database, clone, image, signatures and2GiB test swap',
        'A retry already exists; use status',
        'The interrupted update requires state inspection or rollback',
        'Worker or scheduler did not become healthy',
        'Two actual test-profile Gunicorn workers required',
        'Exactly one scheduler database session is required',
        'Background execution is not healthy',
        'Current rows changed during the image switch',
    }
    if type(error) is RuntimeError and str(error) in safe:result['reason']=str(error)
    if isinstance(error,common.CommandFailure):
        result.update(program=error.program,exit_code=error.exit_code)
    if type(error) is KeyError and error.args and error.args[0] in {'capacity','memory_kib','snapshot','runtime','idle_policy'}:
        result['missing_key']=error.args[0]
    for frame in reversed(traceback.extract_tb(error.__traceback__)):
        if Path(frame.filename).name in {'idle120_retry_host.py','preview_cr012_label_runtime.py','preview_common.py','preview_cr008_scanner.py'}:
            result['at']=Path(frame.filename).name+':'+str(frame.lineno);break
    return result

POLICY_PROBE='''import django,json
django.setup()
from django.conf import settings
from accounting.auth_policy import session_valid
from types import SimpleNamespace
from unittest.mock import patch
assert settings.AUTH_IDLE_SECONDS == 7200
assert settings.AUTH_ABSOLUTE_SECONDS == 28800
assert settings.AUTH_REAUTH_SECONDS == 300 and settings.AUTH_MFA_PENDING_SECONDS == 600
state=SimpleNamespace(revision=1)
with patch('accounting.auth_policy.time.time',return_value=100000.0):
    for elapsed in (1801,7199,7200,7201):
        request=SimpleNamespace(session={'s13_started':90000.0,'s13_last_activity':100000.0-elapsed,'s13_revision':1})
        assert session_valid(request,state) is (elapsed<=7200)
print(json.dumps({'idle_seconds':settings.AUTH_IDLE_SECONDS,'absolute_seconds':settings.AUTH_ABSOLUTE_SECONDS,'idle_boundary_verified':True}))
'''


def checkpoint(state,phase):
    state['phase']=phase;common.private_json(STATE,state)


def prior_unchanged(state):
    for name,expected in state['previous_journals'].items():
        path=Path(name)
        require(path.is_file() and not path.is_symlink() and digest_bytes(path.read_bytes())==expected,
            'A previous deployment journal changed; it was retained')
    runtime.same_database_process(state)


def policy_probe(config):
    return runtime.compose(config,'exec','-T','web','python','-c',POLICY_PROBE,json_output=True)


def active(state):
    require(host.load()==state['target'] and ops.load()==state['target_operations'],'Active update binding differs')
    prior_unchanged(state)
    return policy_probe(state['target'])


def hold():
    HOLD.write_text('Idle120 image switch; current database retained\n');HOLD.chmod(0o600)
    for unit in ('accounting-preview.service','accounting-backup.service','accounting-monitor.service'):
        path=Path('/etc/systemd/system')/(unit+'.d')/'idle120-retry.conf'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text('[Unit]\nConditionPathExists=!'+str(HOLD)+'\n')
    common.run(['systemctl','daemon-reload']);pause_timers();scanner.stop_timer()


def unhold():
    HOLD.unlink(missing_ok=True)
    common.run(['systemctl','start',*oc.UNITS]);scanner.start_timer()


def bind(state):
    runtime.bind(state['target'],state['target_operations'],new_boot=False)
    wrapper=Path('/usr/local/sbin/accounting-preview')
    wrapper.write_text('#!/bin/sh\nexec /usr/bin/python3 /usr/local/lib/accounting/idle120_retry_host.py "$@"\n');wrapper.chmod(0o755)


def start_jobs(config):
    runtime.compose(config,'up','--detach','--no-deps','--pull','never','worker','scheduler','caddy')
    for _ in range(90):
        if all(runtime.container(config,s)['State'].get('Health',{}).get('Status')=='healthy' for s in ('worker','scheduler')):return
        time.sleep(2)
    raise RuntimeError('Worker or scheduler did not become healthy')


def rollback(state):
    require(state['source']['db_name']==state['target']['db_name'],'Rollback must retain the current database')
    runtime.same_database_process(state)
    runtime.compose(state['target'],'stop','--timeout','90','scheduler','worker','caddy','web')
    runtime.bind(state['source'],state['source_operations'],new_boot=False)
    wrapper=Path('/usr/local/sbin/accounting-preview');wrapper.write_text(state['source_wrapper']);wrapper.chmod(0o755)
    runtime.compose(state['source'],'up','--detach','--no-deps','--pull','never','web')
    wait_web(state['source']);start_jobs(state['source']);unhold();checkpoint(state,'rolled_back_same_database')


def install(value,bundle):
    source,target=value['source'],value['target'];proof=value['delivery'];suite=proof['suite']
    require({k:v for k,v in source.items() if k not in ('published','deployment_commit')}
        =={k:v for k,v in target.items() if k not in ('published','deployment_commit')},'Only application image/deployment may change')
    require(proof['status']=='Verified' and proof['docker_execution_this_step'] is True
        and suite['tests_run']==suite['tests_passed']==1395 and len(suite['cases'])==36
        and all(c['outcome']=='passed' for c in suite['cases']) and proof['secret_scan']['unreviewed_findings']==0
        and all(suite[k]==0 for k in ('known_failures_reproduced','unexpected_failures','unexpected_errors','unexpected_successes','skips')),
        'Require the genuine1395/36 production-image proof')
    require(target['published']['image_id']==proof['image']['image_id']
        and target['published']['context_digest']==proof['image']['context']['digest']
        and target['published']['delivery_evidence']==digest_bytes((json.dumps(proof,ensure_ascii=False,indent=2)+'\n').encode())
        and target['published']['commit']==proof['image']['revision'][4:],'Target image differs from its native proof')
    if STATE.exists():
        state=json.loads(STATE.read_text())
        require(state['source']==source and state['target']==target,'Retain the existing update attempt')
        require(state['phase'] in ('awaiting_public','verified'),'The interrupted update requires state inspection or rollback')
        active(state);return state
    require(not HOLD.exists(),'An idle120 hold is active; retain its recovery path')
    old=json.loads(OLD_STATE.read_text())
    require(old['phase']=='profile_verified' and old['target']==source and source['published']['context_digest']==OLD_CONTEXT,
        'Require the installed, completed CR012-LABEL source')
    capacity=retry_preflight(value)
    old_image=host.image_check(source)
    for service in ('web','worker','scheduler'):
        host.running_image_check(source,old_image,runtime.container(source,service))
    release=host.unpack(bundle,value['bundle_sha256'],common.deployment_commit(target));previous=host.release_path(source)
    manifest=json.loads((release/MANIFEST).read_text())
    require(release_context(previous)==OLD_CONTEXT and release_context(release)==manifest['application_context_digest']
        ==proof['image']['context']['digest'],'Exact old/new source contexts required')
    for name,expected in manifest['previous_application_sha256'].items():
        require(digest_bytes((previous/name).read_bytes())==expected,'Installed source differs from the verified baseline')
        if name not in manifest['changed_application_files']:
            require((release/name).read_bytes()==(previous/name).read_bytes(),'An unrelated application input changed')
        else:require(digest_bytes((release/name).read_bytes())==manifest['prepared_sha256'][name],'Idle120 source differs')
    for name in ('compose.production.yml','compose.preview-s31.yml','compose.preview-cr008.yml',
        'compose.preview-cr008-memory.yml','infrastructure/Caddyfile','infrastructure/Caddyfile.cr008-test',
        'docker/preview-pins.json','requirements.txt','requirements-tools.txt',
        'tools/preview_host.py','tools/preview_common.py','tools/operations_host.py','tools/preview_cr012_label_runtime.py'):
        require((release/name).read_bytes()==(previous/name).read_bytes(),'Existing runtime infrastructure changed')
    expected=sorted(p.stem for p in (release/'accounting/migrations').glob('[0-9]*.py'))
    require(len(expected)==42 and migrations(source)==expected,'Retain the current42 migrations')
    with tempfile.TemporaryDirectory(prefix='idle120-registry-',dir=common.RUN) as private:
        cli=['docker','--config',private]
        common.run(cli+['login',target['published']['image'].split('/')[0],'--username','oauth2accesstoken','--password-stdin'],payload=common.access_token().encode())
        common.run(cli+['pull',target['published']['image']])
    host.image_check(target)
    static=common.HOST_DATA/'static'/target['published']['commit']
    if not static.exists():image.export_static(target['published']['image'],static)
    old_static=common.HOST_DATA/'static'/source['published']['commit']
    merge_hashed_assets(old_static,static);merge_hashed_assets(static,old_static)
    host.environment_file(target);runtime.compose(target,'config','--quiet')
    operations=ops.load();require(operations['preview']==source,'Backup source differs')
    target_ops=json.loads(json.dumps(operations));target_ops['preview']=target;oc.validate(target_ops)
    journals={str(p):digest_bytes(p.read_bytes()) for p in STATE.parent.glob('*-state.json') if p!=STATE}
    state={'source':source,'target':target,'source_operations':operations,'target_operations':target_ops,
        'previous_journals':journals,'database_process':runtime.database_identity(source),
        'runtime_secrets':runtime.runtime_secrets(),'queue_storage':runtime.queue_storage(source),
        'capacity':capacity,'failed_attempt_sha256':value['failed_attempt_sha256'],
        'source_wrapper':Path('/usr/local/sbin/accounting-preview').read_text(),
        'static_assets':runtime.journal_static_assets(target),'public_cutover_started':False}
    checkpoint(state,'preparing')
    try:
        hold();runtime.stop_writers(source);state['snapshot']=inventory(source)
        require(len(state['snapshot'])==65,'Retain all65 current public tables')
        checkpoint(state,'binding');bind(state)
        runtime.compose(target,'up','--detach','--no-deps','--pull','never','web');wait_web(target)
        state['idle_policy']=policy_probe(target)
        require(inventory(target)==state['snapshot'],'Current rows changed during the image switch')
        prior_unchanged(state);state['public_cutover_started']=True;checkpoint(state,'activating')
        start_jobs(target);scanner.start_timer();state['runtime']=runtime.runtime_check(state)
        unhold();checkpoint(state,'awaiting_public');return state
    except Exception as error:
        state['failure']=public_failure(error);state['failed_phase']=state['phase']
        checkpoint(state,'update_failed')
        try:rollback(state)
        except Exception:checkpoint(state,'recovery_required')
        raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('plan','install','state','status','complete','resume','secrets','scanner-refresh','rollback'))
    parser.add_argument('--input',type=Path);parser.add_argument('--bundle',type=Path);parser.add_argument('--proof',type=Path)
    args=parser.parse_args()
    try:
        require(os.geteuid()==0,'Use the root-operated VM helper')
        os.environ.pop('DOCKER_HOST',None);os.environ.pop('DOCKER_CONTEXT',None)
        with open('/run/accounting-preview.lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if args.action=='plan':
                require(not STATE.exists(),'A retry already exists; use status')
                capacity=retry_preflight(json.loads(args.input.read_text()))
                result={'status':'Ready','same_current_database':True,'original_failed_attempt_retained':True,
                    'source_idle_seconds':1800,'capacity':capacity,'services_restarted':False}
            elif args.action=='install':result=install(json.loads(args.input.read_text()),args.bundle)
            elif args.action=='secrets':host.refresh(host.load());result={'status':'Pinned runtime material loaded'}
            elif args.action=='state':result=json.loads(STATE.read_text())
            elif args.action=='status':
                s=json.loads(STATE.read_text()) if STATE.exists() else {}
                live=host.load();policy=current_idle(live)
                result={'status':s.get('phase','Not applied'),'hold_active':HOLD.exists(),
                    'idle_seconds':policy['idle_seconds'],'absolute_seconds':policy['absolute_seconds'],
                    'failure':s.get('failure'),'failed_phase':s.get('failed_phase')}

            else:
                s=json.loads(STATE.read_text())
                if args.action=='rollback':rollback(s);result={'status':'Rolled back on the same database'}
                elif args.action=='complete':
                    active(s);checks=json.loads(args.proof.read_text())
                    require(all(checks.get(k) is True for k in ('public_https_readiness','greek_login','same_origin_form_post',
                        'null_foreign_origin_denied','missing_csrf_denied','certificate_chain_and_hostname_verified','material_login'))
                        and checks.get('immutable_image_static_assets_verified')==12,'Public HTTPS/static verification failed')
                    s['public_checks']=checks;s['completed_at']=oc.now();checkpoint(s,'verified');result=s
                elif args.action=='scanner-refresh':
                    require(not HOLD.exists() and host.load()==s['target'],'Refresh only the active image')
                    scanner.update(s['target'],runtime.compose);scanner.wait(s['target'],runtime.container)
                    result=scanner.proof(s['target'],runtime.compose)
                else:
                    require(not HOLD.exists() and s['phase'] in ('awaiting_public','verified'),'An update hold requires operator recovery')
                    require(host.load()==s['target'],'Startup target differs');host.mounted(s['target'])
                    require((common.HOST_DATA/'postgres17/PG_VERSION').read_text().strip()=='17','Retain the existing PostgreSQL17 storage')
                    runtime.compose(s['target'],'up','--detach','--no-deps','--pull','never','db','redis','scanner','web','worker','scheduler','caddy')
                    scanner.start_timer();result={'status':'Resumed existing database; idle120 policy active'}
        print(json.dumps(result,ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'status':'Stopped',**public_failure(error)}));sys.exit(1)


if __name__=='__main__':main()
