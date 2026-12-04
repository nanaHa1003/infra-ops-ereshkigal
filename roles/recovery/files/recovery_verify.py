"""Evidence-based checks; no application server, timers or external notifications."""
import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing

from backup_common import BackupError, checked_path
from recovery_databases import _docker, _mysql_identifier, database_spec, pg_sql, mysql_sql, identifier


class VerificationError(BackupError):
    """A named check failed. Its identifier is safe to include in the report."""


def run_check(name, operation, *args):
    try:
        return operation(*args)
    except VerificationError:
        raise
    except Exception as error:
        raise VerificationError(name) from error


def compare_counts(actual, baseline):
    if baseline is None: return {'status':'baseline_unavailable', 'actual':actual, 'baseline':None}
    expected = baseline.get('tables', baseline)
    if any(actual.get(key) != count for key,count in expected.items()):
        raise BackupError('restored counts differ from snapshot baseline')
    return {'status':'matched', 'actual':actual, 'baseline':expected}


def media_blockers(service, target):
    if service in ('immich','aria2','wordpress','pinchflat','mealie') and not target.get('media_evidence', {}).get(service):
        return ['external_media_not_verified']
    return []


def validate_caddy(image, path):
    _docker(['run','--rm','--network','none','--read-only','--volume',str(checked_path(path))+':/etc/caddy/Caddyfile:ro,Z',image,'caddy','validate','--config','/etc/caddy/Caddyfile','--adapter','caddyfile'], timeout=120)


# CLI output is deliberately discarded. Decrypted content only exists in tmpfs.
N8N_SCRIPT = r'''
const fs=require('fs'), cp=require('child_process');
try {
 const cfg=JSON.parse(fs.readFileSync('/run/recovery/config','utf8'));
 if(!cfg.encryptionKey) process.exit(2);
 process.env.N8N_ENCRYPTION_KEY=cfg.encryptionKey;
 const p=cp.spawnSync('n8n',['export:credentials','--all','--decrypted','--output=/tmp/recovery/credentials.json'],{stdio:'ignore',env:process.env,timeout:120000});
 if(p.status!==0) process.exit(3);
 const rows=JSON.parse(fs.readFileSync('/tmp/recovery/credentials.json','utf8'));
 if(!Array.isArray(rows)||rows.some(x=>!x.id||!x.type||!x.data||typeof x.data!=='object')) process.exit(4);
 fs.unlinkSync('/tmp/recovery/credentials.json');
 process.stdout.write(JSON.stringify({count:rows.length}));
} catch(e) {process.exit(5);}
'''


def check_n8n_cli(options):
    expected = options['expected_count']
    if expected == 0: return {'status':'not_applicable','count':0}
    args = ['run','--rm','--name',options['name'],'--label','homelab.recovery.run='+options.get('run_id','fixture'), '--network',options['network'], '--read-only',
        '--security-opt','no-new-privileges', '--tmpfs','/tmp:rw,noexec,nosuid,mode=1777', '--tmpfs','/home/node/.n8n:rw,noexec,nosuid,mode=1777',
        '--volume',str(checked_path(options['config_file']))+':/run/recovery/config:ro,Z']
    env = {'DB_TYPE':'postgresdb','DB_POSTGRESDB_HOST':options['database_host'], 'DB_POSTGRESDB_DATABASE':options['database'], 'DB_POSTGRESDB_USER':options['app_user'], 'DB_POSTGRESDB_PASSWORD':options['app_password'],
        'N8N_DIAGNOSTICS_ENABLED':'false','N8N_VERSION_NOTIFICATIONS_ENABLED':'false','N8N_TEMPLATES_ENABLED':'false','N8N_RUNNERS_ENABLED':'false','N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS':'false'}
    for key in env: args += ['--env',key]
    # Directory is on tmpfs and contains no persisted exports.
    args += ['--entrypoint','sh',options['image'],'-c','mkdir -p /tmp/recovery; exec node -e "$1"','sh',N8N_SCRIPT]
    try:
        result=json.loads(_docker(args,env=env,timeout=180))
        if result != {'count':expected}: raise BackupError('credential count mismatch')
    except Exception as error: raise BackupError('n8n credential decryption failed') from error
    return {'status':'passed','count':expected}


def verify_n8n_credentials(spec, target, state):
    runtime = state['databases']['n8n']
    # The export CLI reports an error when the credential store is empty.
    count = int(pg_sql(runtime,'SELECT count(*) FROM credentials_entity;',runtime['database']))
    options = {**spec, 'image':target['image_variables']['n8n_image'], 'database_host':runtime['name'], 'name':'recovery-cli-'+state['run_id'], 'config_file':str(Path(target['storage_root'])/'n8n/data/config'), 'expected_count':count}
    name=options['name']
    if count and name not in state['owned_containers']:
        state['owned_containers'].append(name)
        from recovery_state import save_state
        save_state(state)
    result=check_n8n_cli(options)
    if name in state['owned_containers']: state['owned_containers'].remove(name)
    return result


def verify_sqlite(spec, baseline):
    with closing(sqlite3.connect(Path(spec['target_file']).as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
            raise BackupError('SQLite verification failed')
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        counts = {name: db.execute('SELECT count(*) FROM ' + identifier(name)).fetchone()[0] for name in names}
    return compare_counts(counts, baseline)


def verify_database_counts(spec, service, target, baseline, query):
    # Historical profiles may supply counts using the registry's logical table names.
    tables = target['registry'][service].get('verification', {}).get('tables', {})
    quote_table = identifier if spec['kind'] == 'postgres' else _mysql_identifier
    if service == 'wordpress':
        prefix = target.get('database_options', {}).get('wordpress', {}).get('table_prefix')
        if not isinstance(prefix, str) or not re.fullmatch(r'[a-zA-Z0-9_]+', prefix):
            raise VerificationError('wordpress_table_prefix_confirmation_required')
        tables = {name: prefix + name for name in ('posts', 'options', 'users')}
    counts = {
        key: int(query(spec, 'SELECT count(*) FROM ' + quote_table(tables.get(key, key)) + ';', spec['database']))
        for key in baseline.get('tables', baseline)
    }
    return compare_counts(counts, baseline)


def verify_service(service, model, target, state):
    spec=database_spec(service,model,target,state)
    checks={}; limitations=[]; blockers=media_blockers(service,target)
    if spec:
        source=spec['source']; baseline=source.get('verification',{}).get('baseline')
        if spec['kind']=='sqlite':
            checks['counts'] = run_check('sqlite_verification_failed', verify_sqlite, spec, baseline)
        else:
            query = pg_sql if spec['kind'] == 'postgres' else mysql_sql
            response = run_check('database_readability_failed', query, spec, 'SELECT 1;', spec['database'])
            if response != '1':
                raise VerificationError('database_readability_failed')
            checks['database_readable'] = True
            if baseline is None:
                checks['counts'] = compare_counts({}, baseline)
            else:
                checks['counts'] = run_check('database_count_verification_failed', verify_database_counts,
                                             spec, service, target, baseline, query)
            if service == 'n8n':
                checks['credential_decryption'] = run_check('n8n_credential_verification_failed',
                                                            verify_n8n_credentials, spec, target, state)
        if checks.get('counts',{}).get('status')=='baseline_unavailable': limitations.append('snapshot_count_baseline_unavailable')
    else:
        limitations.append('configuration_only_verification')
        if service=='proxy':
            run_check('caddy_config_validation_failed', validate_caddy,
                      target['image_variables']['proxy_caddy_image'], str(Path(target['stack_root'])/'proxy/Caddyfile'))
            checks['caddy_config_valid']=True
        if service=='homepage':
            import yaml
            for path in (Path(target['storage_root'])/'homepage/config').glob('*.yaml'):
                yaml.safe_load(path.read_text())
            checks['yaml_parsed']=True
    return {'service':service,'status':'limited' if limitations else 'passed','data_restored':True,'checks':checks,'counts':checks.get('counts',{}),'limitations':limitations,'activation_blockers':blockers}


def write_report(state,results,destination):
    path=checked_path(str(destination)); path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o600)
    with os.fdopen(descriptor,'w') as output:
        json.dump({'run_id':state['run_id'],'snapshot_id':state['snapshot_id'],'phase':state['phase'],'services':results},output,indent=2)
