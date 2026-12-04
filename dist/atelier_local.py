#!/usr/bin/env python3
"""Local-only bridge from the Atelier to an existing Nimgraph CLI."""
import argparse
import errno
import hashlib
import json
import math
import os
import platform
import stat
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from vault_local import Vault
from assistant_store import AssistantStore

BASE = Path(__file__).resolve().parent
MAX_BODY = 5 * 1024 * 1024
parser = argparse.ArgumentParser(description='Nimgraph Atelier: local CLI bridge')
# Keep both supported binaries side by side; the host architecture selects the
# matching one. An explicit --orch remains under the user's control.
ORCH_DEFAULT_NAME = 'orch-arm64' if platform.machine().lower() in ('aarch64', 'arm64') else 'orch'
BUNDLED_ORCH = BASE / 'nimgraph' / 'bin' / ORCH_DEFAULT_NAME
parser.add_argument('--orch', default=str(BUNDLED_ORCH), help='Path to nimgraph/orch executable')
parser.add_argument('--roles', default=str(BASE / 'nimgraph' / 'roles'), help='Path to Nimgraph roles directory')
parser.add_argument('--port', type=int, default=8765)
parser.add_argument('--workspace', default='', help='Optional explicit directory readable by graph tools')
parser.add_argument('--open', action='store_true', help='Open the atelier in the default browser')
args = parser.parse_args()
ORCH = Path(args.orch).expanduser().resolve()
ROLES = Path(args.roles).expanduser().resolve()
WORKSPACE = Path(args.workspace).expanduser().resolve() if args.workspace else None
if not ORCH.is_file():
    parser.error('Moteur orch introuvable : ' + str(ORCH))
# Some graphical ZIP extractors lose executable permissions. Repair only the
# bundled executable, never an executable selected by the user with --orch.
bundled_orch = BUNDLED_ORCH
if ORCH == bundled_orch.resolve() and not bundled_orch.is_symlink() and not os.access(ORCH, os.X_OK):
    try:
        ORCH.chmod(ORCH.stat().st_mode | stat.S_IXUSR)
    except OSError:
        pass
if not os.access(ORCH, os.X_OK):
    parser.error('Le moteur orch ne peut pas être exécuté. Placez le dossier dans les fichiers Linux puis vérifiez ses permissions : ' + str(ORCH))
if not ROLES.is_dir():
    parser.error('--roles must designate a directory')
if WORKSPACE is not None and not WORKSPACE.is_dir():
    parser.error('--workspace must designate a directory')
if not (1 <= args.port <= 65535):
    parser.error('--port out of range')
try:
    HELP = subprocess.run([str(ORCH), 'help', 'run'], capture_output=True, text=True, timeout=15)
except OSError as exc:
    parser.error('Impossible de lancer le moteur orch (' + str(exc) + '). Processeur Linux : ' + platform.machine() + '. Vérifiez que le moteur correspond à votre architecture et lancez l’atelier depuis le terminal Linux.')
except subprocess.TimeoutExpired:
    parser.error('Le moteur orch ne répond pas au démarrage.')
if HELP.returncode != 0:
    detail = HELP.stderr.strip()[:1200] or 'code de sortie ' + str(HELP.returncode)
    parser.error('Le moteur orch a échoué au démarrage : ' + detail + '. Processeur Linux : ' + platform.machine())
SUPPORTS_ROUTED = '--llm-bindings' in HELP.stdout and 'routed' in HELP.stdout
TOKEN = secrets.token_urlsafe(32)
SECRET_LOCK = threading.Lock()
VAULT = Vault()
ASSISTANT = AssistantStore(json.loads((BASE / 'tableaux' / 'mon_assistant.json').read_text(encoding='utf-8')))
SESSION_SECRET = os.environ.get('GEMINI_API_KEY', '').strip()
# One bounded local exercise per session. A checkpoint belongs to its run and
# is never re-executed after an uncertain failure.
DEBATE_LOCK = threading.Lock()
DEBATES = {}
RUN_LOCK = threading.RLock()
RUNS = {}

def run_worker(ident, reply=None):
    with RUN_LOCK:
        job = RUNS[ident]
        request = dict(job['request'])
        action = job['action']
    request['_job'] = ident
    if reply is not None:
        request['_humanReply'] = reply
    url = f'http://127.0.0.1:{args.port}'
    try:
        raw = json.dumps(request, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(url + '/api/' + action, raw, headers={
            'Content-Type':'application/json', 'Origin':url, 'X-Atelier-Token':TOKEN})
        try:
            with urllib.request.urlopen(req, timeout=150) as response:
                result = json.load(response)
        except urllib.error.HTTPError as ex:
            result = json.load(ex)
        with RUN_LOCK:
            if job.get('streamError'):
                result['error'] = job['streamError'] + ' Le moteur a pu poursuivre ; aucune relance automatique.'
            job['result'] = result
            job['status'] = 'waiting' if not result.get('error') and result.get('status') == 'waiting' and result.get('humanNode') else 'finished'
    except Exception:
        with RUN_LOCK:
            job['result'] = {'error':'Le pont local a interrompu le suivi. Aucune relance automatique.'}
            job['status'] = 'finished'

def monitor_events(path, ident, stop, graph, secrets_to_hide):
    offset = 0
    pending = b''
    last_seq = -1
    known_events = {'run_start','run_end','step_start','step_end','activation_start','activation_end','delta_applied','conflict_resolved','envelope_sent','envelope_delivered','barrier_decision','llm_call','tool_call','accounting_reserve','accounting_settle','accounting_unknown','accounting_release_before_send','checkpoint','info','error'}
    def fail(message):
        with RUN_LOCK:
            if ident in RUNS: RUNS[ident]['streamError'] = message
    def redact(value):
        if isinstance(value, str):
            for secret in secrets_to_hide:
                if secret: value = value.replace(secret, '[REDACTED]')
            return value[:20000]
        if isinstance(value, list): return [redact(x) for x in value[:100]]
        if isinstance(value, dict): return {str(k):redact(v) for k,v in list(value.items())[:100]}
        return value
    while True:
        chunk = b''
        try:
            with open(path, 'rb') as f:
                f.seek(offset)
                chunk = f.read(500000)
                offset += len(chunk)
            pending += chunk
            lines = pending.split(b'\n')
            pending = lines.pop()
            if len(pending) > 500000:
                fail('Événement trop volumineux ; suivi incomplet.')
                return
            for line in lines:
                try: ev = json.loads(line)
                except (ValueError, UnicodeError):
                    fail('Événement illisible ; suivi incomplet.')
                    return
                if not isinstance(ev,dict) or ev.get('schemaVersion') != '1.1' or ev.get('eventType') not in known_events or not isinstance(ev.get('seq'),int) or ev['seq'] <= last_seq:
                    fail('Version ou ordre des événements invalide (' + str(ev.get('eventType') if isinstance(ev,dict) else 'objet') + ', séquence ' + str(ev.get('seq') if isinstance(ev,dict) else '?') + ' après ' + str(last_seq) + ') ; suivi incomplet.')
                    return
                last_seq = ev['seq']
                kind, payload = ev.get('eventType'), ev.get('payload') or {}
                if not isinstance(payload,dict): continue
                if kind == 'info' and payload.get('kind') == 'utterance':
                    node_id = ev.get('nodeId','')
                    context = graph
                    for part in str(ev.get('runId','')).split('/')[1:]:
                        n = next((x for x in context.get('nodes',[]) if x.get('id') == part),{})
                        context = (n.get('config') or {}).get('graph') or {}
                    node = next((x for x in context.get('nodes',[]) if x.get('id') == node_id),None)
                    if node is None and '/' not in str(ev.get('runId','')): continue
                    voice = ((node or {}).get('config') or {}).get('name') or payload.get('interlocutorId') or 'Voix'
                    entry = {'type':'speech','voice':redact(str(voice)),'text':redact(str(payload.get('text',''))),'nodeId':node_id,'actor':redact(str(payload.get('interlocutorId',''))),'path':str(ev.get('runId','')).split('/')[1:]}
                elif kind == 'delta_applied':
                    entry = {'type':'variable','name':str(payload.get('slotId',''))[:100],'value':redact(payload.get('value')),'nodeId':ev.get('nodeId','')}
                elif kind == 'envelope_sent':
                    inner = payload.get('payload') if isinstance(payload.get('payload'),dict) else {}
                    slot = inner.get('slot') if isinstance(inner.get('slot'),str) else ''
                    entry = {'type':'transfer','from':str(payload.get('fromNode',''))[:150],
                             'to':str(payload.get('toNode',''))[:150], 'name':slot[:150],
                             'kind':str(payload.get('kind',''))[:30], 'channel':str(payload.get('channelId',''))[:150],
                             'path':str(ev.get('runId','')).split('/')[1:]}
                else:
                    continue
                with RUN_LOCK:
                    if ident in RUNS:
                        if len(RUNS[ident]['events']) >= 2000:
                            RUNS[ident]['streamError'] = 'Trop d’événements pour le volet ; suivi incomplet.'
                            return
                        RUNS[ident]['events'].append(entry)
        except OSError:
            pass
        if stop.is_set() and len(chunk) == 500000:
            continue
        if stop.is_set():
            if pending: fail('Flux d’événements tronqué ; suivi incomplet.')
            break
        stop.wait(.15)
def clean_debates():
    now = time.monotonic()
    for key, entry in list(DEBATES.items()):
        if now - entry['created'] > 1800:
            entry['dir'].cleanup()
            del DEBATES[key]

def debate_step(request, continuing=False):
    with DEBATE_LOCK:
        clean_debates()
        if continuing:
            sid = request.get('session', '')
            entry = DEBATES.pop(sid, None)
            if not entry:
                raise ValueError('Cette partie a expiré ou a déjà été poursuivie.')
            reply = request.get('reply', '')
            if not isinstance(reply, str) or not reply.strip() or len(reply) > 4000:
                DEBATES[sid] = entry
                raise ValueError('Écrivez votre intervention ou choisissez de passer.')
            p = Path(entry['dir'].name)
            (p / 'human.json').write_text(json.dumps({'schemaVersion':'1.1','runId':entry['run'], 'nodeId':'human_seat','payload':reply}, ensure_ascii=False), encoding='utf-8')
            extra = ['--resume',str(p / 'checkpoint.json'),'--human-input',str(p / 'human.json')]
        else:
            if len(DEBATES) >= 20:
                raise ValueError('Trop de parties ouvertes ; réessayez plus tard.')
            topic = request.get('topic', '')
            rule = request.get('rule', 'truncate')
            if not isinstance(topic, str) or not topic.strip() or len(topic) > 4000 or rule not in ('admit','truncate','suppress'):
                raise ValueError('Sujet ou règle invalide.')
            tmp = tempfile.TemporaryDirectory(prefix='nimgraph-parole-')
            p = Path(tmp.name)
            graph = json.loads((BASE / 'tableaux' / 'parole_vive.json').read_text(encoding='utf-8'))
            cut = (25,40,65)[secrets.randbelow(3)] if request.get('chance') is True else 40
            for node in graph['nodes']:
                if node['id'] == 'emit_arbiter':
                    node['config']['rule'], node['config']['truncateAtChars'] = rule, cut
            (p / 'graph.json').write_text(json.dumps(graph, ensure_ascii=False), encoding='utf-8')
            sid, rid = secrets.token_urlsafe(24), 'atelier_' + secrets.token_hex(8)
            entry = {'dir':tmp,'run':rid,'topic':topic,'created':time.monotonic(),'rule':rule,'cut':cut}
            extra = []
        cmd = [str(ORCH),'run',str(p / 'graph.json'),'--roles',str(ROLES),'--mode','mock',
               '--profile','offline','--run-id',entry['run'],'--checkpoint',str(p / 'next.json'),
               '--store-dir',str(p / 'store'),'--workspace',str(p),'--layout','stream','--no-color',
               '--prompt',entry['topic'], *extra]
        env = os.environ.copy()
        env.pop('NIMGRAPH_KEYS',None)
        env.pop('GEMINI_API_KEY',None)
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, cwd=p, env=env)
            if result.returncode or not (p / 'next.json').exists():
                raise ValueError('Le moteur a refusé la partie : ' + (result.stderr or result.stdout)[-1200:])
            ck = json.loads((p / 'next.json').read_text(encoding='utf-8'))
            slots = ck.get('state',{}).get('slots',{})
            status = ck.get('status')
            if not continuing and status == 'waiting':
                (p / 'next.json').replace(p / 'checkpoint.json')
                DEBATES[sid] = entry
            else:
                entry['dir'].cleanup()
            return {'session':sid if status == 'waiting' and not continuing else None,
                    'status':status,'intent':slots.get('intent',''), 'speech':slots.get('speech',''),
                    'emitted':slots.get('last_act',''), 'floor':slots.get('floor_log',''),
                    'human':slots.get('interrupt_human',''), 'rule':entry['rule'],'cut':entry['cut'],
                    'output':result.stdout[:12000]}
        except Exception:
            entry['dir'].cleanup()
            raise


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(BASE), **kw)
    def log_message(self, fmt, *a):
        pass
    def reply(self, status, value):
        data = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path == '/api/capabilities':
            return self.reply(200, {'bridge': True, 'token': TOKEN, 'operations': ['validate', 'run_mock', 'run_gemini', 'debate_one_turn', 'assistant_sqlite'] + (['run_routed'] if SUPPORTS_ROUTED else [])})
        if self.path in ('/api/assistant', '/api/boards'):
            host = self.headers.get('Host','')
            origin = self.headers.get('Origin','')
            if host not in (f'127.0.0.1:{args.port}',f'localhost:{args.port}') or (origin and origin not in (f'http://127.0.0.1:{args.port}',f'http://localhost:{args.port}')) or not secrets.compare_digest(self.headers.get('X-Atelier-Token',''), TOKEN):
                return self.reply(403, {'error':'Origine ou jeton refusé'})
            return self.reply(200, ASSISTANT.snapshot() if self.path == '/api/assistant' else {'boards': ASSISTANT.boards()})
        if self.path.startswith('/api/runs/'):
            host, origin = self.headers.get('Host',''), self.headers.get('Origin','')
            if host not in (f'127.0.0.1:{args.port}',f'localhost:{args.port}') or (origin and origin not in (f'http://127.0.0.1:{args.port}',f'http://localhost:{args.port}')) or not secrets.compare_digest(self.headers.get('X-Atelier-Token',''), TOKEN):
                return self.reply(403, {'error':'Origine ou jeton refusé'})
            parsed = urllib.parse.urlsplit(self.path)
            ident = parsed.path.removeprefix('/api/runs/')
            try: since = int(urllib.parse.parse_qs(parsed.query).get('since',['0'])[0])
            except ValueError: return self.reply(400, {'error':'Position de lecture invalide.'})
            if since < 0: return self.reply(400, {'error':'Position de lecture invalide.'})
            with RUN_LOCK:
                job = RUNS.get(ident)
                if not job: return self.reply(404, {'error':'Cette partie a expiré.'})
                return self.reply(200, {'status':job['status'], 'events':job['events'][since:], 'next':len(job['events']), 'remainingBudget':job.get('remainingBudget'), 'result':job.get('result')})
        if self.path == '/api/vault':
            return self.reply(200, VAULT.info())
        if self.path == '/api/secret-status':
            with SECRET_LOCK:
                configured = bool(SESSION_SECRET)
            return self.reply(200, {'configured': configured})
        if self.path.startswith('/api/'):
            return self.reply(404, {'error': 'Unknown endpoint'})
        return super().do_GET()
    def do_POST(self):
        global SESSION_SECRET
        host = self.headers.get('Host', '')
        origin = self.headers.get('Origin', '')
        if host not in (f'127.0.0.1:{args.port}', f'localhost:{args.port}') or origin not in (f'http://127.0.0.1:{args.port}', f'http://localhost:{args.port}') or not secrets.compare_digest(self.headers.get('X-Atelier-Token', ''), TOKEN):
            return self.reply(403, {'error': 'Origine ou jeton refusé'})
        if self.path not in ('/api/validate', '/api/run_mock', '/api/run_gemini', '/api/secret', '/api/vault/add', '/api/vault/test', '/api/vault/default', '/api/vault/remove', '/api/vault/rename', '/api/canonicalize', '/api/run_routed', '/api/debate_start', '/api/debate_reply', '/api/assistant/profile', '/api/assistant/graph', '/api/assistant/message', '/api/assistant/note', '/api/assistant/remove_note', '/api/assistant/settings', '/api/boards/save', '/api/boards/delete', '/api/run_start', '/api/run_reply', '/api/native'):
            return self.reply(404, {'error': 'Opération inconnue'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size < 1 or size > MAX_BODY:
                return self.reply(413, {'error': 'Taille de la requête refusée'})
            if self.headers.get_content_type() != 'application/json':
                return self.reply(415, {'error': 'JSON requis'})
            request = json.loads(self.rfile.read(size))
            if isinstance(request,dict) and request.get('simulation') is True and self.path in ('/api/run_routed','/api/run_gemini'):
                return self.reply(400, {'error':'Une simulation ne peut pas appeler de fournisseur réel.'})
            if self.path == '/api/native':
                if not isinstance(request,dict) or request.get('op') not in ('load','append','clear','import_csv'):
                    return self.reply(400, {'error':'Opération native inconnue.'})
                native = BASE / 'native' / ('sylve-data-arm64' if platform.machine().lower() in ('aarch64','arm64') else 'sylve-data')
                if not native.is_file(): return self.reply(503, {'error':'Module de mémoire indisponible : vérifiez votre installation.'})
                try:
                    if not os.access(native, os.X_OK): native.chmod(native.stat().st_mode | stat.S_IXUSR)
                    proc = subprocess.run([str(native)],input=json.dumps(request,ensure_ascii=False),capture_output=True,text=True,timeout=30)
                    payload = json.loads(proc.stdout)
                    if proc.returncode or not payload.get('ok'): return self.reply(400, {'error':payload.get('error','Opération impossible.')})
                    return self.reply(200,payload['result'])
                except (OSError,ValueError,subprocess.TimeoutExpired):
                    return self.reply(500, {'error':'Le module de mémoire n’a pas répondu.'})
            if self.path == '/api/run_start':
                if not isinstance(request,dict) or request.get('action') not in ('run_mock','run_routed') or not isinstance(request.get('graph'),dict):
                    return self.reply(400, {'error':'Composition ou mode incorrect.'})
                if request.get('simulation') is True and (request['action'] != 'run_mock' or request.get('profile','offline') != 'offline'):
                    return self.reply(400, {'error':'La simulation doit rester en mode simulé hors ligne.'})
                with RUN_LOCK:
                    for old, job in list(RUNS.items()):
                        if job['status'] != 'running' and time.monotonic() - job['created'] > 1800:
                            job['dir'].cleanup(); del RUNS[old]
                    while len(RUNS) >= 20:
                        finished = [(key, job) for key, job in RUNS.items() if job['status'] == 'finished']
                        if not finished: break
                        old, job = min(finished, key=lambda pair:pair[1]['created'])
                        job['dir'].cleanup(); del RUNS[old]
                    if len(RUNS) >= 20: return self.reply(429, {'error':'Trop de parties ouvertes.'})
                    ident = secrets.token_urlsafe(24)
                    RUNS[ident] = {'status':'running', 'events':[], 'created':time.monotonic(),
                                   'dir':tempfile.TemporaryDirectory(prefix='sylve-partie-'),
                                   'answered':set(), 'action':request['action'], 'request':{'graph':request['graph'], 'prompt':request.get('prompt',''), 'budget':request.get('budget'), 'profile':request.get('profile','offline'), 'simulation':request.get('simulation') is True}}
                threading.Thread(target=run_worker,args=(ident,),daemon=True).start()
                return self.reply(200, {'id':ident})
            if self.path == '/api/run_reply':
                if not isinstance(request,dict) or not isinstance(request.get('reply'),str) or not 1 <= len(request['reply'].strip()) <= 4000:
                    return self.reply(400, {'error':'Écrivez une intervention de 4 000 caractères maximum.'})
                ident = request.get('id','')
                with RUN_LOCK:
                    job = RUNS.get(ident)
                    if not job or job['status'] != 'waiting': return self.reply(400, {'error':'Cette partie n’attend pas d’intervention.'})
                    job['answered'].add(job['result']['humanNode'])
                    job['status'] = 'running'
                    job['result'] = None
                threading.Thread(target=run_worker,args=(ident,request['reply'].strip()),daemon=True).start()
                return self.reply(200, {'ok':True})
            if self.path.startswith('/api/boards/'):
                if not isinstance(request, dict): return self.reply(400, {'error':'Requête incorrecte'})
                try:
                    if self.path == '/api/boards/save': ASSISTANT.save_board(request.get('board'), request.get('createOnly') is True)
                    else: ASSISTANT.delete_board(request.get('id'))
                    return self.reply(200, {'boards': ASSISTANT.boards()})
                except ValueError as ex: return self.reply(400, {'error':str(ex)})
            if self.path.startswith('/api/assistant/'):
                if not isinstance(request, dict): return self.reply(400, {'error':'Requête incorrecte'})
                try:
                    if self.path == '/api/assistant/profile': ASSISTANT.name(request.get('name'))
                    elif self.path == '/api/assistant/message': ASSISTANT.message(request.get('role'),request.get('text'))
                    elif self.path == '/api/assistant/note': ASSISTANT.note(request.get('text'))
                    elif self.path == '/api/assistant/remove_note': ASSISTANT.remove_note(request.get('id'))
                    elif self.path == '/api/assistant/settings': ASSISTANT.settings(request.get('includeNotes'))
                    elif self.path == '/api/assistant/graph':
                        graph = request.get('graph')
                        if not isinstance(graph,dict): raise ValueError('Composition invalide.')
                        with tempfile.TemporaryDirectory(prefix='sylve-check-') as td:
                            path = Path(td)/'graph.json'
                            path.write_text(json.dumps(graph,ensure_ascii=False),encoding='utf-8')
                            checked = subprocess.run([str(ORCH),'validate',str(path),'--roles',str(ROLES),'--json'],capture_output=True,text=True,timeout=30,cwd=td)
                            try: report=json.loads(checked.stdout)
                            except json.JSONDecodeError: report={}
                            if checked.returncode or report.get('valid') is not True: raise ValueError('La composition ne passe pas la validation Nimgraph. Vérifiez les liens et les pièces.')
                        ASSISTANT.graph(graph)
                    return self.reply(200, ASSISTANT.snapshot())
                except ValueError as ex: return self.reply(400, {'error':str(ex)})
            if self.path in ('/api/debate_start','/api/debate_reply'):
                if not isinstance(request, dict):
                    return self.reply(400, {'error':'Requête incorrecte'})
                try:
                    return self.reply(200, debate_step(request, self.path == '/api/debate_reply'))
                except ValueError as ex:
                    return self.reply(400, {'error':str(ex)})
            if self.path.startswith('/api/vault/'):
                if not isinstance(request, dict):
                    return self.reply(400, {'error': 'Requête incorrecte'})
                try:
                    if self.path == '/api/vault/add':
                        result = VAULT.add(request.get('provider'), request.get('secret', ''), request.get('base', ''), request.get('name', ''))
                        return self.reply(200, {'item': result})
                    if self.path == '/api/vault/test':
                        return self.reply(200, {'item': VAULT.test(request.get('id', ''))})
                    if self.path == '/api/vault/default':
                        VAULT.defaults(request.get('id', ''), request.get('model', ''))
                    if self.path == '/api/vault/rename':
                        VAULT.rename(request.get('id', ''), request.get('name', ''))
                    if self.path == '/api/vault/remove':
                        VAULT.remove(request.get('id', ''))
                    return self.reply(200, {'ok': True})
                except ValueError as ex:
                    return self.reply(400, {'error': str(ex)})
            if self.path == '/api/secret':
                value = request.get('secret') if isinstance(request, dict) else None
                if not isinstance(value, str) or len(value) > 4096 or any(c in value for c in '\n\r\x00'):
                    return self.reply(400, {'error': 'Secret invalide'})
                with SECRET_LOCK:
                    SESSION_SECRET = value.strip()
                return self.reply(200, {'configured': bool(value.strip())})
            routed = self.path == '/api/run_routed'
            live = self.path == '/api/run_gemini' or routed
            if routed and not SUPPORTS_ROUTED:
                return self.reply(400, {'error': 'Ce binaire ne prend pas encore en charge le mode multi-fournisseurs.'})
            graph = request.get('graph') if self.path in ('/api/run_mock', '/api/run_gemini', '/api/run_routed') and isinstance(request, dict) and 'graph' in request else request
            prompt = request.get('prompt', '') if isinstance(request, dict) and 'graph' in request else ''
            if not isinstance(prompt, str) or len(prompt) > 200000:
                return self.reply(400, {'error': 'Texte initial invalide'})
            budget = request.get('budget') if live and isinstance(request, dict) else None
            profile = request.get('profile','offline') if isinstance(request,dict) else 'offline'
            if profile not in ('offline','live'):
                return self.reply(400, {'error':'Profil inconnu.'})
            if profile == 'live' and not live:
                budget = request.get('budget')
            if not isinstance(graph, dict) or graph.get('schemaVersion') not in ('1.0', '1.1'):
                return self.reply(400, {'error': 'Schéma inconnu ou absent'})
            if live or profile == 'live':
                if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not math.isfinite(budget) or not 0 < budget < 10:
                    return self.reply(400, {'error': 'Budget requis, strictement entre 0 et 10 EUR'})
            if live:
                with SECRET_LOCK:
                    key = SESSION_SECRET
                default_item = VAULT.items.get(VAULT.default)
                if routed:
                    key = ''
                elif default_item and default_item.get('provider') == 'gemini':
                    key = VAULT.get_secret(VAULT.default) or ''
                elif default_item:
                    return self.reply(400, {'error': 'La CLI courante exécute uniquement Gemini : sélectionnez une clé Gemini par défaut.'})
                if not key and not routed:
                    return self.reply(400, {'error': 'Aucune clé Gemini dans la session locale'})
            with tempfile.TemporaryDirectory(prefix='nimgraph-atelier-') as td:
                graph_file = Path(td) / 'graph.json'
                env = os.environ.copy()
                # Prevent a host key-file override from silently taking precedence.
                env.pop('NIMGRAPH_KEYS', None)
                env.pop('GEMINI_API_KEY', None)
                if live and not routed:
                    env['GEMINI_API_KEY'] = key
                roles_dir = ROLES
                if live and not routed:
                    roles_dir = Path(td) / 'roles'
                    roles_dir.mkdir()
                    roles_by_id = {}
                    for source in ROLES.glob('*.json'):
                        role = json.loads(source.read_text(encoding='utf-8'))
                        if not isinstance(role, dict) or not isinstance(role.get('id'), str):
                            raise ValueError('Rôle invalide')
                        if VAULT.default_model and role.get('model', '') in ('', 'mock-model'):
                            role['model'] = VAULT.default_model
                        roles_by_id[role['id']] = role
                        (roles_dir / source.name).write_text(json.dumps(role, ensure_ascii=False), encoding='utf-8')
                    # The engine uses one LlmClient for a run. Node-specific models can
                    # be expressed through temporary role copies, but distinct keys cannot.
                    counter = [0]
                    def adapt_nodes(g):
                        for node in g.get('nodes', []):
                            meta = node.get('meta') if isinstance(node.get('meta'), dict) else {}
                            a = meta.get('nimgraphAtelier') if isinstance(meta.get('nimgraphAtelier'), dict) else {}
                            choice = a.get('llm') if isinstance(a.get('llm'), dict) else {}
                            key_id, model = choice.get('credentialId', ''), choice.get('model', '')
                            if key_id and key_id != VAULT.default:
                                raise ValueError('Ce moteur n’accepte qu’une seule clé par exécution ; sélectionnez la clé par défaut pour chaque nœud.')
                            if not isinstance(model, str) or len(model) > 250:
                                raise ValueError('Modèle du nœud invalide')
                            if model and node.get('category') in ('ncLlm', 'llm'):
                                rid = node.get('roleId', '')
                                if rid:
                                    if rid not in roles_by_id:
                                        raise ValueError('Rôle du nœud introuvable')
                                    counter[0] += 1
                                    copy = dict(roles_by_id[rid])
                                    new_id = 'atelier_role_' + str(counter[0]) + '_' + secrets.token_hex(4)
                                    while new_id in roles_by_id:
                                        new_id = 'atelier_role_' + str(counter[0]) + '_' + secrets.token_hex(4)
                                    copy['id'], copy['model'] = new_id, model
                                    roles_by_id[new_id] = copy
                                    (roles_dir / (new_id + '.json')).write_text(json.dumps(copy, ensure_ascii=False), encoding='utf-8')
                                    node['roleId'] = new_id
                                else:
                                    if 'config' not in node:
                                        node['config'] = {}
                                    if not isinstance(node['config'], dict):
                                        raise ValueError('Configuration du nœud invalide')
                                    node['config']['model'] = model
                            for box in (node.get('config'), node.get('meta')):
                                if isinstance(box, dict):
                                    for field in ('graph', 'subgraph'):
                                        if isinstance(box.get(field), dict):
                                            adapt_nodes(box[field])
                    try:
                        adapt_nodes(graph)
                    except ValueError as ex:
                        return self.reply(400, {'error': str(ex)})
                if routed:
                    roles_dir = Path(td) / 'roles'
                    roles_dir.mkdir()
                    roles_by_id, routes, counters = {}, [], [0]
                    for source in ROLES.glob('*.json'):
                        role = json.loads(source.read_text(encoding='utf-8'))
                        if not isinstance(role, dict) or not isinstance(role.get('id'), str):
                            raise ValueError('Rôle invalide')
                        roles_by_id[role['id']] = role
                        (roles_dir / source.name).write_text(json.dumps(role, ensure_ascii=False), encoding='utf-8')
                    for env_name in list(env):
                        if env_name.startswith('NIMGRAPH_PROVIDER_'):
                            env.pop(env_name, None)
                    assistant_profile = ASSISTANT.snapshot().get('profile') if request.get('assistantContext') is True else None
                    def prepare_node_routes(g, path=()):
                        for node in g.get('nodes', []):
                            node_id = node.get('id', '')
                            node_path = path + (node_id,)
                            meta = node.get('meta') if isinstance(node.get('meta'), dict) else {}
                            a = meta.get('nimgraphAtelier') if isinstance(meta.get('nimgraphAtelier'), dict) else {}
                            choice = a.get('llm') if isinstance(a.get('llm'), dict) else {}
                            if node.get('category') in ('ncLlm', 'llm'):
                                cred_id = choice.get('credentialId') or VAULT.default
                                item = VAULT.items.get(cred_id)
                                if not item:
                                    raise ValueError('Une clé ou connexion par défaut est nécessaire pour chaque nœud LLM.')
                                secret = VAULT.get_secret(cred_id)
                                if secret is None or (not secret and item['provider'] != 'ollama'):
                                    raise ValueError('La clé choisie est indisponible dans le trousseau.')
                                rid = node.get('roleId', '')
                                if rid and rid not in roles_by_id:
                                    raise ValueError('Le rôle d’un nœud est introuvable.')
                                original = roles_by_id.get(rid, {})
                                model = choice.get('model') or (original.get('model') if original.get('model') not in ('', 'mock-model', None) else '') or (VAULT.default_model if cred_id == VAULT.default else '') or (item.get('models', [''])[0] if len(item.get('models', [])) == 1 else '')
                                if not isinstance(model, str) or not model.strip() or len(model) > 250:
                                    raise ValueError('Choisissez un modèle pour la pièce « ' + str(node.get('config',{}).get('name') or node_id) + ' » ou un modèle par défaut dans Fournisseurs.')
                                counters[0] += 1
                                tag = hashlib.sha256(json.dumps(node_path, ensure_ascii=False).encode()).hexdigest()[:24]
                                new_id = 'atelier_role_' + tag
                                if new_id in roles_by_id:
                                    raise ValueError('Collision de rôle ; modifiez l’identifiant du nœud.')
                                if rid:
                                    copy = dict(original)
                                else:
                                    config = node.get('config') if isinstance(node.get('config'), dict) else {}
                                    sys_prompt = config.get('systemPrompt', node.get('systemPrompt', ''))
                                    if not isinstance(sys_prompt, str):
                                        raise ValueError('Instruction système invalide.')
                                    copy = {'schemaVersion':'1.0', 'systemPrompt':sys_prompt,
                                            'name':node_id, 'interlocutorId':node.get('interlocutorId', node_id)}
                                if assistant_profile:
                                    context_cfg = a.get('context') if isinstance(a.get('context'),dict) else {}
                                    history_count = context_cfg.get('history', 12)
                                    if not isinstance(history_count,int) or isinstance(history_count,bool) or not 0 <= history_count <= 12:
                                        raise ValueError('Nombre de messages de mémoire invalide.')
                                    include_notes = context_cfg.get('notes', assistant_profile.get('includeNotes',False))
                                    if not isinstance(include_notes,bool): raise ValueError('Réglage de mémoire invalide.')
                                    memory = ASSISTANT.context(prompt,history_count,include_notes)
                                    if memory: copy['systemPrompt'] = str(copy.get('systemPrompt','')) + '\n\nContexte local choisi pour cette voix :\n' + memory
                                copy['id'], copy['model'] = new_id, model
                                roles_by_id[new_id] = copy
                                (roles_dir / (new_id + '.json')).write_text(json.dumps(copy, ensure_ascii=False), encoding='utf-8')
                                node['roleId'] = new_id
                                env_name = 'NIMGRAPH_PROVIDER_' + str(counters[0])
                                if secret:
                                    env[env_name] = secret
                                kind = item['provider']
                                if kind not in ('gemini','openai','claude','openrouter','mistral','ollama','compatible'):
                                    raise ValueError('Fournisseur non pris en charge.')
                                route = {'roleId':new_id, 'model':model, 'provider':'gemini' if kind == 'gemini' else 'openai_compat',
                                         'baseUrl':item['base'].rstrip('/') + ('/v1' if kind == 'ollama' else ''),
                                         'keyEnv':env_name if secret else '', 'allowUnauthenticated':not bool(secret)}
                                routes.append(route)
                            for box in (node.get('config'), node.get('meta')):
                                if isinstance(box, dict):
                                    for field in ('graph','subgraph'):
                                        if isinstance(box.get(field), dict):
                                            prepare_node_routes(box[field], node_path)
                    try:
                        prepare_node_routes(graph)
                    except ValueError as ex:
                        return self.reply(400, {'error': str(ex)})
                    if not routes:
                        return self.reply(400, {'error':'Le graphe ne contient aucun nœud LLM à connecter.'})
                    bindings_file = Path(td) / 'bindings.json'
                    bindings_file.write_text(json.dumps({'schemaVersion':'1.0','routes':routes},ensure_ascii=False),encoding='utf-8')
                # Explicit, opt-in input slot: pass the topic through subgraph boundaries.
                graph_meta = graph.get('meta') if isinstance(graph.get('meta'), dict) else {}
                ui_meta = graph_meta.get('nimgraphAtelier') if isinstance(graph_meta.get('nimgraphAtelier'), dict) else {}
                prompt_slot = ui_meta.get('promptSlot')
                slots = graph.get('slots')
                if prompt and isinstance(prompt_slot, str) and isinstance(slots, dict) and prompt_slot in slots and isinstance(slots[prompt_slot], str):
                    slots[prompt_slot] = prompt
                graph_file.write_text(json.dumps(graph, ensure_ascii=False), encoding='utf-8')
                if self.path == '/api/canonicalize':
                    cmd = [str(ORCH), 'inspect', str(graph_file), '--json']
                elif self.path == '/api/validate':
                    cmd = [str(ORCH), 'validate', str(graph_file), '--roles', str(ROLES), '--json']
                else:
                    help_run = subprocess.run([str(ORCH), 'help', 'run'], capture_output=True, text=True, timeout=15, cwd=td, env=env)
                    if help_run.returncode != 0:
                        return self.reply(502, {'error': 'Impossible de lire la politique CLI : exécution refusée'})
                    workspace = td if request.get('simulation') is True else (WORKSPACE or td)
                    cmd = [str(ORCH), 'run', str(graph_file), '--roles', str(roles_dir), '--mode', 'routed' if routed else ('gemini' if live else 'mock'), '--profile', profile, '--workspace', str(workspace), '--layout', 'stream', '--no-color', '--checkpoint', str(Path(td) / 'run-checkpoint.json'), '--event-sink', str(Path(td) / 'utterances.ndjson')]
                    if live or profile == 'live':
                        cmd.extend(['--max-budget-eur', str(budget)])
                    if routed:
                        cmd.extend(['--llm-bindings', str(bindings_file)])
                    if prompt:
                        cmd.extend(['--prompt', prompt])
                    for flag in ('--allow-write', '--allow-shell'):
                        if flag in help_run.stdout:
                            cmd.append(flag + '=false')
                job_id = request.get('_job','') if isinstance(request,dict) else ''
                with RUN_LOCK:
                    job = RUNS.get(job_id) if isinstance(job_id,str) else None
                stop_monitor = None
                observer = None
                if job and self.path in ('/api/run_mock','/api/run_routed'):
                    job_dir = Path(job['dir'].name)
                    # Preserve the ordered NDJSON consumer contract until the
                    # packaged engine's concurrent event sink is repaired.
                    cmd.extend(['--concurrency','1', '--run-id','sylve_' + job_id.replace('-','_'), '--store-dir',str(job_dir/'store'), '--trace',str(Path(td)/'trace.json')])
                    if '_humanReply' in request:
                        if live or profile == 'live':
                            remaining = job.get('remainingBudget')
                            if not isinstance(remaining,(int,float)) or not math.isfinite(remaining) or remaining <= 0:
                                return self.reply(400, {'error':'Le budget restant est insuffisant ou n’a pas pu être établi ; la reprise est refusée.'})
                            cmd[cmd.index('--max-budget-eur')+1] = str(remaining)
                        old_checkpoint = json.loads((job_dir/'checkpoint.json').read_text(encoding='utf-8'))
                        ready = set(old_checkpoint.get('readyNodes',[]))
                        humans = [n.get('id') for n in graph.get('nodes',[]) if n.get('id') in ready and n.get('category') in ('human','ncHuman')]
                        if len(humans) != 1 or old_checkpoint.get('unknownEffects'):
                            return self.reply(400, {'error':'Reprise impossible : intervention ambiguë ou effet externe à vérifier.'})
                        human = job_dir/'human.json'
                        human.write_text(json.dumps({'schemaVersion':'1.1','runId':old_checkpoint['runId'],'nodeId':humans[0],'payload':request['_humanReply']},ensure_ascii=False),encoding='utf-8')
                        cmd.extend(['--resume',str(job_dir/'checkpoint.json'),'--human-input',str(human)])
                    stop_monitor = threading.Event()
                    hidden = [v for k,v in env.items() if k.startswith('NIMGRAPH_PROVIDER_') and v]
                    observer = threading.Thread(target=monitor_events,args=(Path(td)/'utterances.ndjson',job_id,stop_monitor,graph,hidden),daemon=True)
                    observer.start()
                try:
                    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120 if live else 60, cwd=td, env=env)
                finally:
                    if stop_monitor:
                        stop_monitor.set()
                        observer.join(timeout=3)
                if self.path == '/api/canonicalize':
                    if p.returncode != 0:
                        return self.reply(400, {'error': p.stderr[:3000] or 'Normalisation refusée par le moteur'})
                    doc = json.loads(p.stdout)
                    normalized = doc.get('graph') if isinstance(doc, dict) else None
                    if not isinstance(normalized, dict):
                        return self.reply(502, {'error': 'Réponse de normalisation incorrecte'})
                    return self.reply(200, {'graph': normalized})
                out, err = p.stdout[:100000], p.stderr[:100000]
                if live:
                    redact_values = [v for k, v in env.items() if k.startswith('NIMGRAPH_PROVIDER_') and v] if routed else [key]
                    for secret_value in sorted(set(redact_values), key=len, reverse=True):
                        out, err = out.replace(secret_value, '[REDACTED]'), err.replace(secret_value, '[REDACTED]')
                utterances = []
                events_path = Path(td) / 'utterances.ndjson'
                if events_path.exists():
                    for line in events_path.read_text(encoding='utf-8').splitlines():
                        ev = json.loads(line)
                        payload = ev.get('payload', {})
                        if ev.get('eventType') == 'info' and isinstance(payload, dict) and payload.get('kind') == 'utterance':
                            voice = str(payload.get('interlocutorId', 'voix'))[:100]
                            # Run IDs carry the actual nested activation path. Resolve the
                            # visible label only within that path, not by a global node ID.
                            branch = str(ev.get('runId', '')).split('/')[1:]
                            context = graph
                            for segment in branch:
                                found = next((x for x in context.get('nodes', []) if x.get('id') == segment), None)
                                box = found.get('config', {}) if isinstance(found, dict) else {}
                                child = box.get('graph') if isinstance(box, dict) else None
                                if not isinstance(child, dict):
                                    context = {}
                                    break
                                context = child
                            node = next((x for x in context.get('nodes', []) if x.get('id') == ev.get('nodeId')), None)
                            # Parent runs repeat nested info events. The nested
                            # event was already recorded with its real branch path.
                            if node is None and not branch:
                                continue
                            config = node.get('config', {}) if isinstance(node, dict) else {}
                            display = config.get('name') if isinstance(config, dict) else None
                            if isinstance(display, str) and display.strip():
                                voice = display[:100]
                            spoken = str(payload.get('text', ''))[:20000]
                            if live:
                                for secret_value in sorted(set(redact_values), key=len, reverse=True):
                                    spoken, voice = spoken.replace(secret_value, '[REDACTED]'), voice.replace(secret_value, '[REDACTED]')
                            utterances.append({'voice': voice, 'text': spoken})
                checkpoint_path = Path(td) / 'run-checkpoint.json'
                run_status = None
                final_answer = None
                outputs = []
                if checkpoint_path.exists():
                    checkpoint = json.loads(checkpoint_path.read_text(encoding='utf-8'))
                    run_status = checkpoint.get('status')
                    human_node = None
                    if job and run_status == 'waiting' and not checkpoint.get('unknownEffects'):
                        ready = set(checkpoint.get('readyNodes',[]))
                        humans = [n.get('id') for n in graph.get('nodes',[]) if n.get('id') in ready and n.get('category') in ('human','ncHuman')]
                        if len(humans) == 1 and humans[0] not in job['answered']:
                            budget_ok = True
                            if live or profile == 'live':
                                try:
                                    usage = json.loads((Path(td)/'trace.json').read_text(encoding='utf-8'))['usage']
                                    spent = usage['spentEur']
                                    if isinstance(spent,bool) or not isinstance(spent,(int,float)) or not math.isfinite(spent) or spent < 0 or usage.get('unknownHeldMicroUsd',0) != 0:
                                        raise ValueError('Comptabilité indisponible')
                                    job['remainingBudget'] = max(0.0,float(budget)-float(spent))
                                except (OSError,ValueError,TypeError,KeyError):
                                    budget_ok = False
                            if budget_ok:
                                human_node = humans[0]
                                (Path(job['dir'].name)/'checkpoint.json').write_text(json.dumps(checkpoint,ensure_ascii=False),encoding='utf-8')
                    answer_slot = ui_meta.get('answerSlot')
                    state_slots = checkpoint.get('state',{}).get('slots',{})
                    if run_status == 'completed' and isinstance(state_slots,dict):
                        for end_node in graph.get('nodes',[]):
                            if not isinstance(end_node,dict) or end_node.get('category') not in ('ncEnd','end'): continue
                            meta = end_node.get('meta') if isinstance(end_node.get('meta'),dict) else {}
                            data = meta.get('nimgraphAtelier') if isinstance(meta.get('nimgraphAtelier'),dict) else {}
                            ui = data.get('interface') if isinstance(data.get('interface'),dict) else {}
                            slot = ui.get('slot') or (answer_slot if graph.get('id') == 'mon_assistant' else None)
                            if isinstance(slot,str) and slot and isinstance(state_slots.get(slot),str):
                                value = state_slots[slot][:20000]
                                if live:
                                    for secret_value in sorted(set(redact_values), key=len, reverse=True): value=value.replace(secret_value,'[REDACTED]')
                                outputs.append({'nodeId':str(end_node.get('id',''))[:150], 'slot':slot[:150], 'label':str(ui.get('label') or 'Résultat')[:150], 'text':value})
                    if isinstance(answer_slot, str):
                        candidate = checkpoint.get('state',{}).get('slots',{}).get(answer_slot)
                        if isinstance(candidate,str):
                            final_answer = candidate[:20000]
                            if live:
                                for secret_value in sorted(set(redact_values), key=len, reverse=True):
                                    final_answer = final_answer.replace(secret_value,'[REDACTED]')
                return self.reply(200, {'exitCode': p.returncode, 'stdout': out, 'stderr': err, 'status': run_status, 'utterances': utterances, 'finalAnswer':final_answer, 'outputs':outputs, 'humanNode':human_node if checkpoint_path.exists() else None, 'operation': self.path.removeprefix('/api/')})
        except subprocess.TimeoutExpired:
            return self.reply(504, {'error': 'Délai du moteur dépassé ; une requête distante peut avoir été émise. Aucune relance automatique.'})
        except (ValueError, UnicodeError, json.JSONDecodeError):
            return self.reply(400, {'error': 'JSON incorrect'})
        except OSError as ex:
            # This handler covers executable launch and local preparation. Do
            # not return paths, prompts, credentials, or raw exception strings.
            reasons = {
                errno.ENOENT: 'Un fichier nécessaire au moteur ou à sa préparation est introuvable.',
                errno.EACCES: 'Une permission empêche le lancement ou l’accès aux fichiers nécessaires.',
                errno.ENOEXEC: 'Le programme du moteur ne correspond pas à cette architecture ou n’est pas exécutable par ce système.',
                errno.ENOSPC: 'Le stockage temporaire est plein.',
                errno.EROFS: 'Un dossier nécessaire est en lecture seule.',
                errno.ENOMEM: 'La mémoire disponible est insuffisante.',
                errno.EMFILE: 'Trop de fichiers sont ouverts.',
            }
            detail = reasons.get(ex.errno, 'Une erreur système a empêché la préparation ou le lancement.')
            code = ' (code système ' + str(ex.errno) + ')' if isinstance(ex.errno, int) else ''
            return self.reply(502, {'error': 'Le lancement du moteur a échoué : ' + detail + code})

if __name__ == '__main__':
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    print(f'Atelier : http://127.0.0.1:{args.port}', flush=True)
    if args.open:
        import webbrowser
        threading.Timer(0.7, lambda: webbrowser.open(f'http://127.0.0.1:{args.port}')).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
