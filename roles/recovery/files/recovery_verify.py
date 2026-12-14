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
