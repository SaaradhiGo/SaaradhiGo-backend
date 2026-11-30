"""Before each PROD release (1 Dec; called only by CI on main): back up Postgres, then apply
.github/railway/prod-runtime.json. Code services get settings saved without a deploy (the deploy step
follows); a datastore marked `restart` is redeployed only when its start command changed.
"""
import datetime as dt
import json
import sys
import time

from railway_deploy import ENVIRONMENT_ID, FAILED, gql

PROJECT = 'ce6d83ea-92d8-4be3-b59c-72c69179c7a9'
POSTGRES = '9c237998-c75c-4bae-bd52-101ba129e0e0'
#: Owner's retention (1 Dec): 7 daily + 2 weekly, so one of the plan's 10 slots stays free for the
#: release backup; older release backups go when a new one is taken.
KEEP = {'Daily Schedule': 7, 'Weekly Schedule': 2, 'release': 0}


def postgres_volume():
    v = gql('query($p:String!){ project(id:$p){ volumes{ edges{ node{ volumeInstances{ edges{ node{ id'
            ' environmentId serviceId } } } } } } } }', {'p': PROJECT})
    for e in v['project']['volumes']['edges']:
        for i in e['node']['volumeInstances']['edges']:
            n = i['node']
            if n['environmentId'] == ENVIRONMENT_ID and n['serviceId'] == POSTGRES:
                return n['id']
    raise SystemExit('PROD Postgres volume not found')


def backups(vol):
    return gql('query($v:String!){ volumeInstanceBackupList(volumeInstanceId:$v){ id name createdAt expiresAt } }',
               {'v': vol})['volumeInstanceBackupList']


def backup_before_release(sha):
    vol = postgres_volume()
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    groups = {}
    for b in sorted(backups(vol), key=lambda b: b['createdAt'], reverse=True):
        if b['expiresAt'] and b['expiresAt'] < now:
            groups.setdefault('expired', []).append(b)
        else:
            groups.setdefault(b['name'] if b['name'] in KEEP else 'release', []).append(b)
    drop = groups.get('expired', []) + [b for k, n in KEEP.items() for b in groups.get(k, [])[n:]]
    for b in drop:   # Railway runs one backup deletion at a time
        deadline = time.time() + 5 * 60
        while True:
            try:
                gql('mutation($b:String!,$v:String!){ volumeInstanceBackupDelete(volumeInstanceBackupId:$b,'
                    ' volumeInstanceId:$v){ workflowId } }', {'b': b['id'], 'v': vol})
                break
            except SystemExit as e:
                if 'in progress' not in str(e) or time.time() > deadline:
                    raise
                time.sleep(10)
        while b['id'] in {x['id'] for x in backups(vol)}:
            if time.time() > deadline:
                raise SystemExit(f"backup {b['name']} {b['createdAt'][:16]} still present after 5 minutes")
            time.sleep(10)
        print(f"backup removed: {b['name']} {b['createdAt'][:16]}", flush=True)
    name = f'release {sha[:8]}'
    gql('mutation($v:String!,$n:String){ volumeInstanceBackupCreate(volumeInstanceId:$v, name:$n){ workflowId } }', {'v': vol, 'n': name})
    deadline = time.time() + 15 * 60
    while time.time() < deadline:
        time.sleep(15)
        if any(b['name'] == name for b in backups(vol)):
            print(f'backup taken: {name}', flush=True)
            return
    raise SystemExit(f'backup {name} did not appear within 15 minutes')


def current():
    cfg = gql('query($e:String!){ environment(id:$e){ config(decryptVariables:false) } }',
              {'e': ENVIRONMENT_ID})['environment']['config']
    return cfg.get('services') or {}


def latest(service):
    e = gql('query($p:String!,$e:String!,$s:String!){ deployments(first:1, input:{projectId:$p, environmentId:$e,'
            ' serviceId:$s}){ edges{ node{ id status createdAt } } } }',
            {'p': PROJECT, 'e': ENVIRONMENT_ID, 's': service})['deployments']['edges']
    return e[0]['node'] if e else None


def commit(patch, message, skip):
    gql('mutation($e:String!,$p:EnvironmentConfig!,$m:String,$s:Boolean){ environmentPatchCommit(environmentId:$e,'
        ' patch:$p, commitMessage:$m, skipDeploys:$s) }', {'e': ENVIRONMENT_ID, 'p': patch, 'm': message, 's': skip})


def wait_new(service, before_id, name):
    deadline = time.time() + 15 * 60
    while time.time() < deadline:
        time.sleep(15)
        n = latest(service)
        if n and n['id'] != before_id:
            if n['status'] == 'SUCCESS':
                print(f'{name}: restarted, SUCCESS', flush=True)
                return
            if n['status'] in FAILED:
                raise SystemExit(f'{name}: restart ended {n["status"]}')
    raise SystemExit(f'{name}: no successful restart after 15 minutes')


def main(path):
    want = json.load(open(path, encoding='utf-8'))['services']
    have = current()
    quiet, restart = {}, []
    for sid, w in want.items():
        h = have.get(sid) or {}
        p = {}
        if 'startCommand' in w and (h.get('deploy') or {}).get('startCommand') != w['startCommand']:
            p['deploy'] = {'startCommand': w['startCommand']}
        for k, v in (w.get('variables') or {}).items():
            if ((h.get('variables') or {}).get(k) or {}).get('value') != v:
                p.setdefault('variables', {})[k] = {'value': v}
        if 'deploy' in p and w.get('restart'):
            restart.append((sid, w['name'], p))
        elif p:
            quiet[sid] = p
    if quiet:
        commit({'services': quiet}, 'CI: PROD runtime settings', True)
        print('saved without deploy:', ', '.join(want[s]['name'] for s in quiet), flush=True)
    for sid, name, p in restart:
        before = (latest(sid) or {}).get('id')
        commit({'services': {sid: p}}, f'CI: {name} start command', False)
        wait_new(sid, before, name)
    if not quiet and not restart:
        print('PROD runtime settings already applied')


if __name__ == '__main__':
    backup_before_release(sys.argv[2])
    main(sys.argv[1])
