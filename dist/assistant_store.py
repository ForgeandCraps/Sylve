"""Local SQLite state for Sylve's user-created assistant; no API secrets."""
import json
import os
import re
import sqlite3
import threading
from pathlib import Path

class AssistantStore:
    def __init__(self, template):
        root = Path(os.environ.get('XDG_DATA_HOME', str(Path.home() / '.local' / 'share'))) / 'sylve'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / 'assistant.sqlite3'
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        self.template = template
        self.lock = threading.RLock()
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS profile(id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL, graph TEXT NOT NULL, include_notes INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS boards(id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS board_tombstones(id TEXT PRIMARY KEY);
            ''')
        try: os.chmod(self.path, 0o600)
        except OSError: pass
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db
    def boards(self):
        with self.lock, self.connect() as db:
            return [json.loads(row['payload']) for row in db.execute('SELECT payload FROM boards ORDER BY updated_at DESC, id')]
    def save_board(self, board, create_only=False):
        if not isinstance(board,dict) or not isinstance(board.get('id'),str) or not 1 <= len(board['id']) <= 160 or not isinstance(board.get('name'),str) or not 1 <= len(board['name'].strip()) <= 160:
            raise ValueError('Nom ou identifiant de composition invalide.')
        graph=board.get('graph')
        if not isinstance(graph,dict) or not isinstance(graph.get('nodes'),list) or not isinstance(graph.get('edges'),list) or not isinstance(board.get('positions',{}),dict):
            raise ValueError('Composition ou disposition invalide.')
        data=json.dumps(board,ensure_ascii=False)
        if len(data.encode('utf-8')) > 4_000_000: raise ValueError('Composition trop volumineuse.')
        with self.lock, self.connect() as db:
            if create_only:
                db.execute('INSERT OR IGNORE INTO boards(id,payload) SELECT ?,? WHERE NOT EXISTS(SELECT 1 FROM board_tombstones WHERE id=?)',(board['id'],data,board['id']))
            else:
                db.execute('DELETE FROM board_tombstones WHERE id=?',(board['id'],))
                db.execute('INSERT INTO boards(id,payload) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=CURRENT_TIMESTAMP',(board['id'],data))
    def delete_board(self, ident):
        if not isinstance(ident,str) or not ident: raise ValueError('Identifiant invalide.')
        with self.lock, self.connect() as db:
            db.execute('DELETE FROM boards WHERE id=?',(ident,))
            db.execute('INSERT OR IGNORE INTO board_tombstones(id) VALUES(?)',(ident,))
    def snapshot(self):
        with self.lock, self.connect() as db:
            p = db.execute('SELECT name,graph,include_notes FROM profile WHERE id=1').fetchone()
            rows = db.execute('SELECT id,role,text,created_at FROM messages ORDER BY id DESC LIMIT 100').fetchall()
            notes = db.execute('SELECT id,text,created_at FROM notes ORDER BY id DESC LIMIT 100').fetchall()
            return {'profile':None if p is None else {'name':p['name'],'graph':json.loads(p['graph']),'includeNotes':bool(p['include_notes'])},
                    'messages':[dict(x) for x in reversed(rows)],'notes':[dict(x) for x in reversed(notes)]}
    def context(self, query, history_limit=12, include_notes=False):
        """Construit un contexte borné depuis la mémoire locale explicitement choisie."""
        data = self.snapshot()
        history_limit = max(0, min(12, history_limit))
        messages = [m for m in data['messages'] if m['role'] in ('user','assistant')]
        history = messages[-history_limit:] if history_limit else []
        tokens = set(re.findall(r'[^\W_]{3,}', query.casefold(), flags=re.UNICODE))
        notes = []
        if include_notes:
            ranked = sorted(enumerate(data['notes']), key=lambda pair:(len(tokens.intersection(set(re.findall(r'[^\W_]{3,}', pair[1]['text'].casefold(), flags=re.UNICODE)))),pair[0]), reverse=True)
            notes = [n['text'] for _,n in ranked[:8]]
        lines = []
        if history: lines.append('Échanges récents :\n' + '\n'.join(('Personne' if m['role']=='user' else 'Assistant') + ' : ' + m['text'][:1000] for m in history))
        if notes: lines.append('Notes locales choisies :\n' + '\n'.join(notes)[:6000])
        return '\n\n'.join(lines)[:16000]
    def name(self, value):
        if not isinstance(value,str) or not 1 <= len(value.strip()) <= 60 or any(ord(x)<32 for x in value):
            raise ValueError('Choisissez un nom de 1 à 60 caractères.')
        with self.lock, self.connect() as db:
            row=db.execute('SELECT id FROM profile WHERE id=1').fetchone()
            if row: db.execute('UPDATE profile SET name=? WHERE id=1',(value.strip(),))
            else: db.execute('INSERT INTO profile(id,name,graph) VALUES(1,?,?)',(value.strip(),json.dumps(self.template,ensure_ascii=False)))
    def graph(self, value):
        if not isinstance(value,dict) or value.get('schemaVersion') not in ('1.0','1.1') or not isinstance(value.get('nodes'),list): raise ValueError('Composition invalide.')
        value.setdefault('meta',{})
        if not isinstance(value['meta'],dict):raise ValueError('Composition invalide.')
        value['meta'].setdefault('nimgraphAtelier',{})
        if not isinstance(value['meta']['nimgraphAtelier'],dict):raise ValueError('Composition invalide.')
        answer = value['meta']['nimgraphAtelier'].get('answerSlot','reponse')
        if not isinstance(answer,str) or not answer.strip() or len(answer)>150:
            raise ValueError('Choisissez une variable de réponse valide.')
        if not any(n.get('category') in ('ncLlm','llm') and ((n['config'].get('outputSlot') if isinstance(n.get('config'),dict) and 'outputSlot' in n['config'] else n.get('outputSlot')) == answer) for n in value['nodes'] if isinstance(n,dict)):
            raise ValueError('La variable de réponse doit être produite par une voix de l’assistant.')
        value['meta']['nimgraphAtelier']['answerSlot']=answer
        data=json.dumps(value,ensure_ascii=False)
        if len(data)>2_000_000: raise ValueError('Composition trop volumineuse.')
        with self.lock, self.connect() as db:
            if db.execute('UPDATE profile SET graph=? WHERE id=1',(data,)).rowcount != 1:raise ValueError('Créez d’abord votre assistant.')
    def message(self, role, value):
        if role not in ('user','assistant','simulation') or not isinstance(value,str) or not 1<=len(value.strip())<=20000:raise ValueError('Message invalide.')
        with self.lock, self.connect() as db:
            if not db.execute('SELECT id FROM profile WHERE id=1').fetchone():raise ValueError('Créez d’abord votre assistant.')
            db.execute('INSERT INTO messages(role,text) VALUES(?,?)',(role,value.strip()))
    def note(self, value):
        if not isinstance(value,str) or not 1<=len(value.strip())<=4000:raise ValueError('Note invalide.')
        with self.lock, self.connect() as db:
            if not db.execute('SELECT id FROM profile WHERE id=1').fetchone():raise ValueError('Créez d’abord votre assistant.')
            db.execute('INSERT INTO notes(text) VALUES(?)',(value.strip(),))
    def remove_note(self, ident):
        if not isinstance(ident,int) or isinstance(ident,bool) or ident<1:raise ValueError('Note inconnue.')
        with self.lock, self.connect() as db:
            if not db.execute('DELETE FROM notes WHERE id=?',(ident,)).rowcount:raise ValueError('Note inconnue.')
    def settings(self, include):
        if not isinstance(include,bool):raise ValueError('Réglage invalide.')
        with self.lock, self.connect() as db:
            if db.execute('UPDATE profile SET include_notes=? WHERE id=1',(int(include),)).rowcount!=1:raise ValueError('Créez d’abord votre assistant.')
