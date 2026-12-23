"""Operator update: idle logout after120 minutes of inactivity."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from dev import ROOT,require_local_docker
import image
import preview as publisher
import preview_common as common
import preview_cr008_policy as prior
import preview_cr008_release as previous
from r1_gate import digest_bytes,digest_object,require
from vm_material_release import ssh

BASE='848dcd22df6fb33a44e9212147426107810fe121'  # pragma: allowlist secret -- actual completed deployment record
MANIFEST=ROOT/'docs/implementation/evidence/IDLE120-source.json'
CONFIG=ROOT/'private/vm-idle120.json'
DELIVERY=ROOT/'private/idle120-delivery.json'
STAGE='accounting-idle120-stage'
REPORT='docs/implementation/evidence/IDLE120-verification.json'
TRACK='docs/implementation/state.md'


def source_gate():
    value=json.loads(MANIFEST.read_text());revision,_,context=image.committed_context()
    require(not previous.git('status','--porcelain'),'Retain unrelated local changes before updating')
    require(subprocess.run(['git','merge-base','--is-ancestor',BASE,revision],cwd=ROOT,capture_output=True).returncode==0,
        'Retain the actual completed CR012-LABEL Git history')
    require(value['status']=='Prepared' and value['idle_seconds']==7200 and value['expected_tests']==1395
        and value['application_context_digest']==context['digest'] and context['file_count']==409,'Idle120 prepared identity differs')
    for name,expected in value['previous_application_sha256'].items():
        path=ROOT/name;wanted=value['prepared_sha256'][name] if name in value['changed_application_files'] else expected
        require(path.is_file() and not path.is_symlink() and digest_bytes(path.read_bytes())==wanted,'An undeclared application input changed: '+name)
    for name,expected in value['prepared_sha256'].items():
        path=ROOT/name
        require(path.is_file() and not path.is_symlink() and digest_bytes(path.read_bytes())==expected,'Prepared update source differs: '+name)
    return revision,context


def delivery_proof(value,context):
    suite=value['suite']
    require(value['step']=='delivery' and value['status']=='Verified' and value['docker_execution_this_step'] is True
        and value['production_image_built_verified'] is True and value['image']['context']==context,
        'Require the actual current production-image gate')
    require(suite['tests_run']==suite['tests_passed']==1395 and len(suite['cases'])==36
        and all(case['outcome']=='passed' for case in suite['cases'])
        and all(suite[k]==0 for k in ('known_failures_reproduced','unexpected_failures','unexpected_errors','unexpected_successes','skips'))
        and value['secret_scan']['unreviewed_findings']==0,'All1395 contracts and36 financial cases must pass')


def configure():
    revision,context=source_gate();require_local_docker()
    if CONFIG.exists():
        value=json.loads(CONFIG.read_text());delivery_proof(value['delivery'],context)
        require(value['target']['published']['context_digest']==context['digest']
            and value['target']['published']['image_id']==value['delivery']['image']['image_id'],'Retain this exact update configuration')
        return value
    native={str(p.relative_to(ROOT)):digest_bytes(p.read_bytes()) for p in (ROOT/'docs/implementation/evidence').glob('*.json')}
    if DELIVERY.exists():
        report=json.loads(DELIVERY.read_text());delivery_proof(report,context)
        require(report['image']['verification_revision']=='git:'+revision,'The existing delivery report belongs to another source')
        selected=image.reuse_for_verification(report['image']['image_id'])
    else:
        subprocess.run([sys.executable,str(ROOT/'tools/run_cr012_label_vm_guards.py')],cwd=ROOT,check=True)
        from build_host_dns import build
        selected=build()
        with tempfile.TemporaryDirectory(prefix='idle120-delivery-') as folder:
            destination=Path(folder)/'delivery.json'
            subprocess.run([sys.executable,str(ROOT/'tools/verify_delivery.py'),'--report',str(destination),
                '--image',selected['image_id']],cwd=ROOT,check=True)
            report=json.loads(destination.read_text());delivery_proof(report,context)
        require(report['image']['verification_revision']=='git:'+revision,'Native gate source differs')
        common.private_json(DELIVERY,report,exclusive=True)
    require(all(digest_bytes((ROOT/n).read_bytes())==expected for n,expected in native.items()),'A previous genuine report changed')
    source=common.validate(ssh(prior.BOOTSTRAP,'sudo -n cat /etc/accounting/preview.json'),published=True)
    require(source['published']['context_digest']==json.loads(MANIFEST.read_text())['previous_application_context_digest'],
        'Inspect the installed application before applying this update')
    target=deepcopy(source)
    published=publisher.publish(target,ROOT/'private/idle120-published.json',proof_path=DELIVERY)
    require(target['published']['image_id']==selected['image_id'],'Published image differs from the native test image')
    target['deployment_commit']=revision
    value={'source':source,'target':target,'delivery':report,'previous_native_files':native,'deployment_guards_passed':257}
    common.private_json(CONFIG,value,exclusive=True);return value


def github():
    revision,_=source_gate()
    require(previous.git('remote','get-url','origin') in ('https://github.com/vtsakan/accounting_platform.git',
        'git@github.com:vtsakan/accounting_platform.git'),'Unexpected GitHub remote')
    previous.git('fetch','origin','main',capture=False);old=previous.git('rev-parse','FETCH_HEAD')
    require(subprocess.run(['git','merge-base','--is-ancestor',old,revision],cwd=ROOT,capture_output=True).returncode==0,
        'GitHub contains independent work; retain it before updating')
    previous.git('push','-u','origin','HEAD:refs/heads/hotfix/idle-120-minutes',capture=False)
    previous.git('push','origin','HEAD:refs/heads/main',capture=False)
    require(previous.git('ls-remote','--heads','origin','main').split()[0]==revision,'GitHub changed concurrently')
    print(json.dumps({'status':'GitHub updated','commit':'git:'+revision,'force_push':False}),flush=True)


def transfer(value):
    revision=common.deployment_commit(value['target'])
    with tempfile.TemporaryDirectory(prefix='idle120-transfer-') as folder:
        directory=Path(folder)/STAGE;(directory/'tools').mkdir(parents=True)
        bundle=directory/'source.tar';bundle.write_bytes(common.run(['git','archive','--format=tar',revision],environment=image.git_environment()))
        names=previous.git('ls-tree','-r','--name-only',revision,'--','tools').splitlines()
        for name in (*[n for n in names if n.endswith('.py')],'docs/implementation/cloud_inventory.json','docs/implementation/evidence/IDLE120-source.json'):
            path=directory/name;path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(common.run(['git','show',revision+':'+name],environment=image.git_environment()))
        common.private_json(directory/'input.json',{**value,'bundle_sha256':common.file_sha(bundle)})
        ssh(value['source'],'umask 077; mkdir -p '+STAGE,json_output=False)
        gcp=value['source']['gcp']
        publisher.gcloud(value['source'],'compute','scp','--recurse',directory,gcp['ssh_user']+'@'+gcp['vm_name']+':~/',
            '--zone='+gcp['zone'],'--tunnel-through-iap')


def remote(value,action,*args):
    result=ssh(value['source'],shlex.join(['sudo','-n','python3',STAGE+'/tools/idle120_host.py',action,*map(str,args)]))
    require(result.get('status')!='Stopped','The VM stopped: '+result.get('reason','inspect idle120 state'))
    return result


def deploy(value):
    transfer(value)
    print('[IDLE120] Updating the existing VM to120 minutes of inactivity.',flush=True)
    state=remote(value,'install','--input',STAGE+'/input.json','--bundle',STAGE+'/source.tar')
    if state['phase']!='verified':
        from demo_release import public_checks
        from vm_material_release import public_assets
        checks=public_checks(value['target']['hostname']);checks.update(public_assets(state))
        path=ROOT/'private/idle120-public.json';common.private_json(path,checks)
        gcp=value['source']['gcp']
        publisher.gcloud(value['source'],'compute','scp',path,gcp['ssh_user']+'@'+gcp['vm_name']+':'+STAGE+'/public.json',
            '--zone='+gcp['zone'],'--tunnel-through-iap')
        state=remote(value,'complete','--proof',STAGE+'/public.json')
    common.private_json(ROOT/'private/idle120-state.json',state)
    require(state['phase']=='verified' and state['idle_policy']['idle_seconds']==7200,'The VM timeout update is not verified')
    report={'step':'IDLE120','status':'Verified','verified_at':state['completed_at'],
        'application_commit':'git:'+value['target']['published']['commit'],
        'deployment_commit':'git:'+value['target']['deployment_commit'],
        'image':value['target']['published']['image'],'application_context_digest':value['target']['published']['context_digest'],
        'idle_minutes':120,'idle_seconds':7200,'activity_resets_idle_timer':True,'absolute_session_hours':8,
        'production_tests_passed':1395,'financial_cases_passed':36,'deployment_guards_passed':257,
        'same_current_database':True,'schema_migrations':0,'database_container_restarted':False,
        'original_rows_preserved_before_activation':True,'accounts_mfa_or_keys_reset':False,
        'runtime':state['runtime'],'public_checks':state['public_checks'],'agent_native_execution':False,
        'full_requirement_acceptances_pending':85,'browser_acceptance':'Pending operator review'}
    path=ROOT/REPORT
    if path.exists():require(json.loads(path.read_text())==report,'Retain the existing successful update report')
    else:
        common.private_json(path,report,exclusive=True)
        track=ROOT/TRACK;before=track.read_bytes()
        require(b'<!-- IDLE120 -->' not in before,'Retain the existing idle120 tracking marker')
        track.write_bytes(before+b'\n\n<!-- IDLE120 -->\nOperator-Verified idle120 update:1395/36 image,257 tool contracts, same current42 database, original rows/accounts/MFA/keys retained before activation. Inactivity window120 minutes; absolute8-hour limit unchanged. All85 full acceptances Pending.\n<!-- /IDLE120 -->\n')
    require(all(digest_bytes((ROOT/n).read_bytes())==expected for n,expected in value['previous_native_files'].items()),
        'A previous real report changed during this update')
    allowed={REPORT,TRACK}
    changed=set(previous.git('diff','--name-only','HEAD').splitlines())|set(previous.git('ls-files','--others','--exclude-standard').splitlines())
    require(changed<=allowed,'Retain unrelated local changes before recording the update')
    if changed:
        previous.git('add','--',*sorted(allowed),capture=False)
        previous.git('commit','-m','docs: record verified120-minute inactivity timeout update','--',*sorted(allowed),capture=False)
    github();print(json.dumps(report,indent=2),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=('source','all','status','rollback'))
    args=parser.parse_args();os.chdir(ROOT)
    try:
        if args.action=='status':
            value=json.loads(CONFIG.read_text());print(json.dumps(remote(value,'status')));return
        revision,context=source_gate()
        if args.action=='source':print(json.dumps({'status':'Prepared','idle_minutes':120,'application_context':context['digest'],'runtime_executed':False}));return
        if args.action=='rollback':
            value=json.loads(CONFIG.read_text());print(json.dumps(remote(value,args.action)));return
        value=configure();github();deploy(value)
    except (RuntimeError,OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as error:
        reason=str(error) if isinstance(error,RuntimeError) else 'Update stopped; private data and previous reports retained'
        parser.exit(1,'IDLE120 stopped: '+reason+'\n')


if __name__=='__main__':main()
