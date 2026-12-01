#!/usr/bin/env bash
# Offline: every queried provider has an explicit raw file. CLI stubs deny network regressions.
set -euo pipefail
test_dir=$(cd -- "$(dirname -- "$0")" && pwd)
test_tmp=$(mktemp -d "${TMPDIR:-/tmp}/agent-usage-test.XXXXXX")
trap 'rm -rf "$test_tmp"' EXIT
mkdir "$test_tmp/bin"
for test_command in agy codex cursor-agent gh security curl; do
  printf '#!/usr/bin/env bash\nexit 99\n' >"$test_tmp/bin/$test_command"
  chmod +x "$test_tmp/bin/$test_command"
done
PATH="$test_tmp/bin:$PATH" python3 -I - "$test_dir" "$test_tmp" <<'PY'
import json,sys,subprocess,os,time
from pathlib import Path
root,tmp=map(Path,sys.argv[1:]); fixtures=root/'bridge-models-fixtures'
env=dict(os.environ,TZ='America/Puerto_Rico',AGENT_USAGE_TEST_NOW='2026-11-05T05:00:00Z')
env.pop('AGENT_USAGE_OBSERVED_AT',None)
required={'agent','bucket','window','used_pct','remaining_pct','resets_at','state','reason'}
def replay(agent,file=None,json_mode=True):
 e=dict(env)
 if file: e['AGENT_USAGE_'+agent.upper()+'_RAW']=str(file)
 r=subprocess.run(['bash',str(root/'agent-usage'),'--only',agent,*(['--json'] if json_mode else ['--status'])],env=e,capture_output=True,text=True,timeout=5)
 assert r.returncode==0,(r.stdout,r.stderr)
 return json.loads(r.stdout) if json_mode else r.stdout
def rows(agent,name): return replay(agent,fixtures/name)[agent]['windows']
def scenario(name,value):
 p=tmp/(name+'.json'); p.write_text(json.dumps(value)); return p
agy=rows('agy','agy-usage-raw.txt')
expected=json.loads((fixtures/'agy-usage.json').read_text())['agy']['windows']
assert [{k:v for k,v in r.items() if k!='observed_at'} for r in agy]==expected
assert len(agy)==5 and agy[-1]['state']=='exhausted' and agy[-1]['used_pct']==100 and agy[-1]['remaining_pct']==0
print('PASS: AGY 5 rows, arbitrary groups, inverse remaining, local reset; capture closes within 5 s')
text=replay('agy',fixtures/'agy-usage-raw.txt',False)
assert 'Bucket' in text and 'Estado' in text and 'Gemini 4 Argon' in text and '2026-11-07T15:43:28-04:00' in text
print('PASS: text shows buckets, states and all five windows')
p=tmp/'future.txt'; p.write_text((fixtures/'agy-usage-raw.txt').read_text()+'Future Group\tDaily burst window\t42%\t2026-11-06T12:00:00Z\n')
r=replay('agy',p)['agy']['windows'][-1]
assert (r['bucket'],r['window'],r['used_pct'])==('Future Group','Daily burst window',58)
print('PASS: new group/period preserved without whitelist')
p=tmp/'bad.txt'; p.write_text('Bad\tWeekly\t101%\t2026-11-06T12:00:00Z\n')
r=subprocess.run(['bash',str(root/'agent-usage'),'--only','agy','--json'],env=dict(env,AGENT_USAGE_AGY_RAW=str(p)),capture_output=True,text=True,timeout=5)
assert r.returncode==1 and json.loads(r.stdout)['agy']['windows'][0]['state']=='unknown'
print('PASS: invalid percentage fails closed as unknown')
stub=tmp/'bin'/'agy'
opened=tmp/'browser-opened.log'
opened.write_text('')
for opener in ('open','xdg-open'):
 f=tmp/'bin'/opener
 f.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$0\" >>\"$BROWSER_OPENED_LOG\"\n"); f.chmod(0o755)
real_stub=stub.read_text()
stub.write_text("#!/usr/bin/env bash\nopen https://accounts.example/login\nxdg-open https://accounts.example/login\necho 'Authentication required. Please visit the URL to log in:'\necho $$ >\"$AGY_PID_FILE\"\ntrap '' TERM\nsleep 40 & wait\n")
t0=time.time()
r=subprocess.run(['bash',str(root/'agent-usage'),'--only','agy','--json'],env=dict(env,HOME=str(tmp),BROWSER_OPENED_LOG=str(opened),AGY_PID_FILE=str(tmp/'agy.pid')),capture_output=True,text=True,timeout=30)
body=json.loads(r.stdout)['agy']['windows'][0]
try: os.kill(int((tmp/'agy.pid').read_text()),0); alive=True
except ProcessLookupError: alive=False
assert not alive,'the agy that asked for a login outlived the query'
assert r.returncode==1 and body['state']=='unknown' and body['reason']=='sesión vencida en este equipo: abre agy una vez',(r.returncode,r.stdout)
assert opened.read_text()=='',opened.read_text()
assert time.time()-t0<15
stub.write_text("#!/usr/bin/env bash\nopen https://accounts.example/login\ncat \"$AGY_FIXTURE\"\n")
r=subprocess.run(['bash',str(root/'agent-usage'),'--only','agy','--json'],env=dict(env,HOME=str(tmp),BROWSER_OPENED_LOG=str(opened),AGY_FIXTURE=str(fixtures/'agy-usage-raw.txt')),capture_output=True,text=True,timeout=30)
assert r.returncode==0 and len(json.loads(r.stdout)['agy']['windows'])==5 and opened.read_text()=='',(r.returncode,r.stdout)
stub.write_text(real_stub)
print('PASS: a live agy query never reaches the browser opener and a login prompt reports the expired session at once')
claude=rows('claude','claude-usage-synthetic.json')
assert claude[0]['state']=='unknown' and claude[0]['used_pct'] is None
assert claude[1]['state']=='available' and claude[1]['used_pct']==37 and claude[1]['remaining_pct']==63
assert claude[1]['used_dollars']==74 and claude[1]['remaining_dollars']==126
assert all(r['state']=='unknown' for r in claude[2:])
print('PASS: Claude synthetic null windows unknown, present plan measured; dollars preserved')
d=json.loads((fixtures/'claude-usage-synthetic.json').read_text()); d['seven_day']['locked_reason']='plan locked'; d['extra_usage']['spend_limit_reached']=True
a=replay('claude',scenario('locked',d))['claude']['windows']
assert a[1]['state']=='blocked' and a[1]['reason']=='plan locked' and a[-1]['state']=='blocked' and a[-1]['informational']
print('PASS: Claude locked_reason and extra spend limit blocked; extra remains informational')
codex=rows('codex','codex-ratelimits-raw.json')
assert len(codex)==2 and codex[0]['bucket']=='codex' and codex[0]['used_pct']==52 and codex[0]['remaining_pct']==48
assert codex[1]['state']=='unknown' and codex[1]['used_pct'] is None
print('PASS: Codex real primary 52/48, null secondary unknown; credits never availability')
d=json.loads((fixtures/'codex-ratelimits-raw.json').read_text())
for field,value in [('rateLimitReachedType','weekly'),('spendControlReached',True),('rateLimitReachedType','')]:
 c=json.loads(json.dumps(d)); c['rateLimitsByLimitId']['codex'][field]=value
 a=replay('codex',scenario(field+str(value),c))['codex']['windows']
 assert a[0]['state']=='blocked' and a[0]['resets_at'] and a[-1]['state']=='blocked',a
c=json.loads(json.dumps(d)); c['rateLimits']['rateLimitReachedType']='primary limit'
a=replay('codex',scenario('mainlock',c))['codex']['windows']
assert a[0]['state']=='blocked'
print('PASS: Codex non-null reached type (including empty string), main/map and spend control block until reset')
d['rateLimitsByLimitId']['other']={'primary':{'usedPercent':7,'windowDurationMins':60,'resetsAt':1794292862},'secondary':None}
a=replay('codex',scenario('limitids',{'result':d}))['codex']['windows']
assert {r['bucket'] for r in a}=={'codex','other'}
print('PASS: all limitId buckets, plain and app-server result envelope')
a=rows('cursor','cursor-usage-raw.txt')
assert [(r['bucket'],r['used_pct'],r['state']) for r in a]==[('Included',96,'exhausted'),('Auto',97,'exhausted'),('API',64,'available')]
assert replay('cursor',fixtures/'cursor-usage-raw.txt')['cursor']['paid_fallback'] is False
print('PASS: Cursor buckets independent; Auto97 exhausted/API64 available; no paid fallback')
a=rows('copilot','copilot-usage-synthetic.json')
assert a[0]['bucket']=='premium_interactions' and a[0]['used_pct']==1.6 and a[0]['resets_at'].startswith('2026-12-01')
print('PASS: Copilot synthetic premium snapshot and date reset retained')
r=replay('opencode,zai')
for agent in ('opencode','zai'):
 a=r[agent]['windows'][0]; assert a['state']=='unknown' and a['used_pct'] is None and a['reason']
assert 'tokens locales' in r['opencode']['windows'][0]['reason']
print('PASS: --only opencode,zai and --status explain unknown without invoking stats or endpoint')
for agent,rows_ in [('agy',agy),('claude',claude),('codex',codex)]:
 for r in rows_: assert required<=r.keys() and r['agent']==agent
print('PASS: uniform row schema; used and remaining always explicit')
old=dict(env,AGENT_USAGE_TEST_NOW='2026-12-02T00:00:00Z',AGENT_USAGE_CODEX_RAW=str(fixtures/'codex-ratelimits-raw.json'))
r=subprocess.run(['bash',str(root/'agent-usage'),'--only','codex','--json'],env=old,capture_output=True,text=True,timeout=5)
a=json.loads(r.stdout)['codex']['windows'][0]
assert a['state']=='unknown' and a['used_pct'] is None and 'volver a medir' in a['reason']
print('PASS: elapsed raw snapshot becomes unknown, never free after reset')
p=tmp/'copied-codex.json'; p.write_bytes((fixtures/'codex-ratelimits-raw.json').read_bytes())
first=replay('codex',p)['codex']['windows']
assert all(r['observed_at'] is None for r in first),first
os.utime(p,(10,10))
second=replay('codex',p)['codex']['windows']
assert first==second and first[0]['state']=='available' and first[0]['used_pct']==52
print('PASS: replay without explicit observation stays null; touch/copy do not change expiry or quota')
env['AGENT_USAGE_OBSERVED_AT']='2026-11-05T04:44:00Z'
first=replay('codex',p)['codex']['windows']
os.utime(p,(20,20))
second=replay('codex',p)['codex']['windows']
assert first==second and all(r['observed_at']=='2026-11-05T00:44:00-04:00' for r in first)
assert first[0]['state']=='available' and first[0]['used_pct']==52
print('PASS: AGENT_USAGE_OBSERVED_AT gives explicit local ISO, independent of mtime')
expired_env=dict(env,AGENT_USAGE_TEST_NOW='2026-12-02T00:00:00Z',AGENT_USAGE_CODEX_RAW=str(p))
r=subprocess.run(['bash',str(root/'agent-usage'),'--only','codex','--json'],env=expired_env,capture_output=True,text=True,timeout=5)
a=json.loads(r.stdout)['codex']['windows'][0]
assert a['state']=='unknown' and a['observed_at']=='2026-11-05T00:44:00-04:00'
print('PASS: explicit observation does not override an elapsed reset')
for invalid in ('not-a-date','2026-11-05T04:44:00'):
 r=subprocess.run(['bash',str(root/'agent-usage'),'--only','codex','--json'],env=dict(env,AGENT_USAGE_CODEX_RAW=str(p),AGENT_USAGE_OBSERVED_AT=invalid),capture_output=True,text=True,timeout=5)
 assert r.returncode==1 and json.loads(r.stdout)['codex']['windows'][0]['state']=='unknown'
print('PASS: invalid or timezone-less explicit observation fails closed')
# Stored Claude token: expired here, rejected by the server, or valid. The stubs stand in for Keychain and network.
sec=tmp/'bin'/'security'; curl=tmp/'bin'/'curl'; curl_log=tmp/'curl-launch.log'
keep={n:(tmp/'bin'/n).read_text() for n in ('security','curl')}
def creds(expires_ms): sec.write_text("#!/usr/bin/env bash\nprintf '%s' '"+json.dumps({"claudeAiOauth":{"accessToken":"synthetic-token","expiresAt":expires_ms}})+"'\n")
def answer(code,body): curl.write_text("#!/usr/bin/env bash\nprintf x >>\""+str(curl_log)+"\"\nprintf '%s\\n"+str(code)+"' '"+body+"'\n")
def claude_reason():
 r=subprocess.run(['bash',str(root/'agent-usage'),'--only','claude','--json'],env=env,capture_output=True,text=True,timeout=30)
 return r.returncode,json.loads(r.stdout)['claude']['windows']
import time
past=int(time.time()*1000)-60000; future=int(time.time()*1000)+3600000
expired_text='sesión vencida en este equipo: abre claude una vez'
curl_log.write_text(''); creds(past); answer(200,'{}')
rc,w=claude_reason()
assert rc==1 and w[0]['state']=='unknown' and w[0]['reason']==expired_text,(rc,w)
assert curl_log.read_text()=='', 'an expired token is never sent'
print('PASS: a locally expired Claude token is reported as an expired session without any request')
creds(future); answer(401,'{"error":"unauthorized"}')
rc,w=claude_reason()
assert rc==1 and w[0]['reason']==expired_text and curl_log.read_text()=='x',(rc,w)
print('PASS: a 401 from the usage endpoint is reported as an expired session')
answer(500,'oops')
rc,w=claude_reason()
assert rc==1 and w[0]['reason']=='consulta fallida',(rc,w)
print('PASS: any other HTTP failure stays a failed query')
answer(200,json.dumps({"seven_day":{"utilization":41,"resets_at":"2099-01-01T00:00:00Z"}}))
rc,w=claude_reason()
seven=[x for x in w if x['bucket']=='seven_day'][0]
assert rc==0 and seven['used_pct']==41 and seven['state']=='available',(rc,w)
print('PASS: a valid token and a 200 answer still produce the windows')
# Linux/Termux route: the same JSON in <config dir>/.credentials.json, used when `security` is absent (forced here
# because the macOS test host has it). Fake files and a fake curl only; the token must never reach any output.
def cred_file(d,expires_ms,mode):
 d.mkdir(exist_ok=True); f=d/'.credentials.json'
 f.write_text(json.dumps({"claudeAiOauth":{"accessToken":"synthetic-file-token","expiresAt":expires_ms}})); f.chmod(mode); return f
def file_route(agent,cfg_dir,force=True):
 e=dict(env,HOME=str(tmp))
 e.pop('CLAUDE_CONFIG_DIR',None)
 e['CLAUDE_CONFIG_DIR']=str(cfg_dir)
 if force: e['AGENT_USAGE_FORCE_FILE_CREDS']='1'
 r=subprocess.run(['bash',str(root/'agent-usage'),'--only',agent,'--json'],env=e,capture_output=True,text=True,timeout=30)
 assert 'synthetic' not in r.stdout+r.stderr,'a token reached the output'
 return r.returncode,json.loads(r.stdout)[agent]['windows']
usage_ok=json.dumps({"seven_day":{"utilization":22,"resets_at":"2099-01-01T00:00:00Z"}})
curl_log.write_text(''); creds(past); answer(200,usage_ok)  # a Keychain stub that must NOT be consulted on this route
sec.write_text("#!/usr/bin/env bash\nexit 99\n")
f=cred_file(tmp/'cfg-ok',future,0o600)
rc,w=file_route('claude',tmp/'cfg-ok')
seven=[x for x in w if x['bucket']=='seven_day'][0]
assert rc==0 and seven['used_pct']==22 and curl_log.read_text()=='x',(rc,w)
print('PASS: without security the 600 credentials file feeds the same query and windows')
curl_log.write_text(''); cred_file(tmp/'cfg-old',past,0o600)
rc,w=file_route('claude',tmp/'cfg-old')
assert rc==1 and w[0]['reason']==expired_text and curl_log.read_text()=='',(rc,w)
print('PASS: an expired token in the file reports an expired session without any request')
answer(401,'{}'); curl_log.write_text(''); cred_file(tmp/'cfg-401',future,0o600)
rc,w=file_route('claude',tmp/'cfg-401')
assert rc==1 and w[0]['reason']==expired_text and curl_log.read_text()=='x',(rc,w)
print('PASS: a 401 on the file route is an expired session')
answer(200,usage_ok); curl_log.write_text(''); cred_file(tmp/'cfg-group',future,0o640)
rc,w=file_route('claude',tmp/'cfg-group')
assert rc==1 and w[0]['reason']=='falta ~/cfg-group/.credentials.json (permisos 600)' and curl_log.read_text()=='',(rc,w)
cred_file(tmp/'cfg-other',future,0o604)
rc,w=file_route('claude',tmp/'cfg-other')
assert rc==1 and w[0]['reason'].startswith('falta ') and curl_log.read_text()=='',(rc,w)
print('PASS: a credentials file readable by group or others is refused unread, as a missing prerequisite')
rc,w=file_route('claude',tmp/'cfg-none')
assert rc==1 and w[0]['reason']=='falta ~/cfg-none/.credentials.json' and curl_log.read_text()=='',(rc,w)
print('PASS: a missing credentials file reports only its path')
# macOS route unchanged: with security present the file is never read, even a group-readable one.
for n,t in keep.items(): (tmp/'bin'/n).write_text(t)
creds(future); answer(200,usage_ok); curl_log.write_text('')
rc,w=file_route('claude',tmp/'cfg-group',force=False)
assert rc==0 and [x for x in w if x['bucket']=='seven_day'][0]['used_pct']==22 and curl_log.read_text()=='x',(rc,w)
print('PASS: with security present the Keychain stays the only source')
for n,t in keep.items(): (tmp/'bin'/n).write_text(t)
PY
