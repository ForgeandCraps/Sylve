"""Local provider discovery and OS keyring integration. No inference calls."""
import json
import os
import secrets
import shutil
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PRESETS = {
    'gemini': ('Google Gemini', 'https://generativelanguage.googleapis.com/v1beta'),
    'openai': ('OpenAI', 'https://api.openai.com/v1'),
    'claude': ('Claude / Anthropic', 'https://api.anthropic.com/v1'),
    'openrouter': ('OpenRouter', 'https://openrouter.ai/api/v1'),
    'mistral': ('Mistral', 'https://api.mistral.ai/v1'),
    'ollama': ('Ollama', 'http://127.0.0.1:11434'),
    'compatible': ('OpenAI compatible', ''),
}
PREFIX = ('Astre', 'Sélène', 'Althéa', 'Orion', 'Lyra', 'Nébuleuse', 'Saphir', 'Iris', 'Vesper', 'Aurore')
SUFFIX = ('des Veilleurs', 'du Jardin', 'des Étoiles', 'de l’Atelier', 'du Levant', 'des Savoirs')

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class Vault:
    def __init__(self):
        self.lock = threading.RLock()
        self.session = {}
        self.items = {}
        self.default = ''
        self.default_model = ''
        self.helper = shutil.which('secret-tool')
        config = Path(os.environ.get('XDG_CONFIG_HOME') or (Path.home() / '.config'))
        self.path = config / 'nimgraph-atelier' / 'credentials.json'
        self._load()
    def _load(self):
        try:
            if self.path.is_symlink():
                return
            d = json.loads(self.path.read_text(encoding='utf-8'))
            if d.get('version') != 1:
                return
            for i in d.get('items', []):
                if isinstance(i, dict) and i.get('id') and i.get('provider') in PRESETS and (i.get('storage') == 'keyring' or (i.get('storage') == 'none' and i.get('provider') == 'ollama')):
                    self.items[i['id']] = i
            self.default = d.get('default', '')
            self.default_model = d.get('default_model', '')
        except (OSError, ValueError, TypeError):
            pass
    def _persist(self):
        # Never put secret values in this file. Session-only entries are not persisted.
        try:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            if self.path.is_symlink() or self.path.parent.is_symlink():
                return
            persistent = ('keyring', 'none')
            d = {'version': 1, 'items': [i for i in self.items.values() if i.get('storage') in persistent], 'default': self.default if self.items.get(self.default, {}).get('storage') in persistent else '', 'default_model': self.default_model if self.items.get(self.default, {}).get('storage') in persistent else ''}
            tmp = self.path.with_name('credentials.' + secrets.token_hex(8) + '.tmp')
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(d, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            finally:
                if tmp.exists():
                    tmp.unlink()
        except OSError:
            pass
    def _keyring(self, op, ident, secret=''):
        if not self.helper:
            return None
        cmd = [self.helper, op]
        if op == 'store':
            cmd += ['--label=Nimgraph Atelier']
        cmd += ['application', 'nimgraph-atelier', 'credential', ident]
        try:
            p = subprocess.run(cmd, input=secret if op == 'store' else None, capture_output=True, text=True, timeout=5)
            return p.stdout.strip() if p.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None
    def get_secret(self, ident):
        with self.lock:
            if ident in self.session:
                return self.session[ident]
            item = self.items.get(ident)
            if item and item.get('storage') == 'none' and item.get('provider') == 'ollama':
                return ''
            if item and item.get('storage') == 'keyring':
                return self._keyring('lookup', ident)
            return None
    def info(self):
        with self.lock:
            return {'items': list(self.items.values()), 'default': self.default, 'defaultModel': self.default_model, 'presets': [{'id':k,'name':v[0],'base':v[1]} for k,v in PRESETS.items()], 'keyringAvailable': bool(self.helper)}
    def add(self, provider, key, base='', name=''):
        if provider not in PRESETS:
            raise ValueError('Fournisseur inconnu')
        if not isinstance(key, str) or len(key) > 4096 or any(c in key for c in '\n\r\x00'):
            raise ValueError('Clé incorrecte')
        if provider not in ('ollama',) and not key.strip():
            raise ValueError('Une clé est nécessaire')
        base = (base.strip() or PRESETS[provider][1]).rstrip('/')
        u = urllib.parse.urlsplit(base)
        if u.username or u.password or u.query or u.fragment or not u.hostname or not (u.scheme == 'https' or (u.scheme == 'http' and u.hostname in ('localhost','127.0.0.1','::1'))):
            raise ValueError('Adresse : HTTPS ou boucle locale HTTP requis')
        if provider != 'compatible' and base != PRESETS[provider][1]:
            raise ValueError('Adresse personnalisée réservée au profil compatible')
        ident = secrets.token_hex(12)
        name = str(name).strip()[:80] or secrets.choice(PREFIX) + ' ' + secrets.choice(SUFFIX)
        with self.lock:
            storage = 'session'
            if provider == 'ollama' and not key:
                storage = 'none'
            elif key and self.helper and self._keyring('store', ident, key) is not None:
                storage = 'keyring'
            else:
                self.session[ident] = key
            item = {'id': ident, 'name':name, 'provider':provider, 'base':base, 'storage':storage, 'models':[], 'status':'non testé'}
            self.items[ident] = item
            if not self.default:
                self.default = ident
            self._persist()
        return self.test(ident)
    def test(self, ident):
        with self.lock:
            item = self.items.get(ident)
            if not item:
                raise ValueError('Identifiant inconnu')
            item = dict(item)
        key = self.get_secret(ident)
        if key is None:
            return self._result(ident, 'Clé indisponible dans le trousseau système', [])
        provider, base = item['provider'], item['base']
        headers = {'Accept':'application/json', 'User-Agent':'Nimgraph-Atelier/1'}
        if provider == 'gemini':
            headers['x-goog-api-key'] = key
        elif provider == 'claude':
            headers['x-api-key'] = key
            headers['anthropic-version'] = '2023-06-01'
        elif provider != 'ollama':
            headers['Authorization'] = 'Bearer ' + key
        endpoint = base + ('/api/tags' if provider == 'ollama' else '/models')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        def get(url):
            with opener.open(urllib.request.Request(url, headers=headers), timeout=12) as res:
                raw = res.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError('Réponse fournisseur trop volumineuse')
                return json.loads(raw)
        try:
            if provider == 'openrouter':
                get(base + '/key') # The public catalogue alone does not validate the key.
            models, seen_cursors = [], set()
            next_url, partial = endpoint, False
            for page in range(10):
                payload = get(next_url)
                values = payload.get('models', []) if provider in ('gemini','ollama') else payload.get('data', [])
                if not isinstance(values, list):
                    raise ValueError('Réponse du fournisseur inattendue')
                for x in values[:2000]:
                    if not isinstance(x, dict):
                        continue
                    if provider == 'gemini' and 'supportedGenerationMethods' in x and 'generateContent' not in x['supportedGenerationMethods']:
                        continue
                    v = x.get('name') if provider in ('gemini','ollama') else x.get('id')
                    if isinstance(v, str) and v:
                        models.append(v.removeprefix('models/'))
                cursor, field = '', ''
                if provider == 'gemini' and payload.get('nextPageToken'):
                    cursor, field = payload['nextPageToken'], 'pageToken'
                elif provider == 'claude' and payload.get('has_more'):
                    cursor, field = payload.get('last_id', ''), 'after_id'
                elif payload.get('has_more') or payload.get('nextPageToken'):
                    partial = True
                if not field:
                    break
                if not isinstance(cursor, str) or not cursor or len(cursor) > 1024 or cursor in seen_cursors or page == 9:
                    partial = True
                    break
                seen_cursors.add(cursor)
                next_url = endpoint + '?' + urllib.parse.urlencode({field: cursor})
            suffix = ' · catalogue partiel' if partial else ''
            return self._result(ident, 'Connecté' + suffix, sorted(set(models)))
        except urllib.error.HTTPError as e:
            status = 'Authentification refusée' if e.code in (401,403) else f'Fournisseur : erreur HTTP {e.code}'
            return self._result(ident, status, [])
        except (OSError, ValueError, json.JSONDecodeError):
            return self._result(ident, 'Connexion impossible ou réponse invalide', [])
    def _result(self, ident, status, models):
        with self.lock:
            if ident in self.items:
                self.items[ident]['status'] = status
                self.items[ident]['models'] = models
                if ident == self.default and not self.default_model and status.startswith('Connecté') and models:
                    provider = self.items[ident]['provider']
                    preferences = {'openai': ('gpt-4.1-mini', 'gpt-4o-mini'), 'gemini': ('gemini-2.5-flash', 'gemini-2.0-flash'), 'claude': ('claude-haiku',), 'mistral': ('mistral-small',)}
                    candidate = next((m for prefix in preferences.get(provider, ()) for m in models if m.startswith(prefix)), '')
                    if not candidate and len(models) == 1: candidate = models[0]
                    if candidate: self.default_model = candidate
                self._persist()
                return dict(self.items[ident])
            raise ValueError('Identifiant inconnu')
    def defaults(self, ident, model):
        with self.lock:
            if ident not in self.items:
                raise ValueError('Clé inconnue')
            if not isinstance(model, str) or len(model) > 250:
                raise ValueError('Modèle invalide')
            self.default, self.default_model = ident, model
            self._persist()
    def rename(self, ident, name):
        with self.lock:
            if ident not in self.items or not isinstance(name,str) or not name.strip() or len(name)>80:
                raise ValueError('Nom ou clé invalide')
            self.items[ident]['name'] = name.strip()
            self._persist()
    def remove(self, ident):
        with self.lock:
            if ident not in self.items:
                raise ValueError('Clé inconnue')
            if self.items[ident]['storage'] == 'keyring' and self._keyring('clear', ident) is None:
                raise ValueError('Suppression impossible dans le trousseau système')
            self.session.pop(ident, None)
            del self.items[ident]
            if self.default == ident:
                self.default, self.default_model = '', ''
            self._persist()
