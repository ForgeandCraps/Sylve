"""End-to-end qualification of the packaged local assistant with a fake provider."""
import json
import os
import socket
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIST=Path(__file__).resolve().parents[1]/'dist'

def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));return s.getsockname()[1]

class FakeProvider(BaseHTTPRequestHandler):
    seen=[]
    bodies=[]
    block_second=False
    finish_reason="stop"
    release=threading.Event()
    def log_message(self,*a):pass
    def reply(self,body):
        data=json.dumps(body).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(data)
    def do_GET(self):self.reply({'data':[{'id':'modele-test'}]})
    def do_POST(self):
        obj=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if ':generateContent' in self.path:
            FakeProvider.seen.append(('gemini','modele-test'))
            self.reply({'candidates':[{'content':{'parts':[{'text':'Bonjour, je suis ici.'}]},'finishReason':'STOP'}],'usageMetadata':{'promptTokenCount':5,'candidatesTokenCount':5,'totalTokenCount':10}})
            return
        FakeProvider.seen.append((self.headers.get('Authorization'),obj.get('model')))
        FakeProvider.bodies.append(obj)
        if FakeProvider.block_second and len(FakeProvider.seen)==2: FakeProvider.release.wait(5)
        self.reply({'id':'test','object':'chat.completion','model':'modele-test','choices':[{'index':0,'message':{'role':'assistant','content':'Bonjour, je suis ici.'},'finish_reason':FakeProvider.finish_reason}],'usage':{'prompt_tokens':5,'completion_tokens':5,'total_tokens':10}})

class AssistantTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.port=free_port();self.base=f'http://127.0.0.1:{self.port}'
        self.fake=ThreadingHTTPServer(('127.0.0.1',0),FakeProvider);threading.Thread(target=self.fake.serve_forever,daemon=True).start();FakeProvider.seen=[];FakeProvider.bodies=[];FakeProvider.block_second=False;FakeProvider.finish_reason="stop";FakeProvider.release.clear()
        self.start()
    def start(self):
        env=os.environ.copy();env['XDG_DATA_HOME']=self.tmp.name;env['PATH']='/usr/bin:/bin'
        args=['/usr/bin/python3','atelier_local.py','--port',str(self.port)]
        if getattr(self,'workspace',None): args.extend(['--workspace',self.workspace])
        self.proc=subprocess.Popen(args,cwd=DIST,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        line=self.proc.stdout.readline();self.assertIn('Atelier',line)
        self.token=json.load(urllib.request.urlopen(self.base+'/api/capabilities'))['token']
    def stop(self):
        self.proc.terminate();self.proc.wait(timeout=10);self.proc.stdout.close();self.proc.stderr.close()
    def tearDown(self):
        self.stop();self.fake.shutdown();self.fake.server_close();self.tmp.cleanup()
    def get(self,path):
        return json.load(urllib.request.urlopen(urllib.request.Request(self.base+path,headers={'X-Atelier-Token':self.token})))
    def post(self,path,value):
        req=urllib.request.Request(self.base+path,json.dumps(value).encode(),headers={'Origin':self.base,'Content-Type':'application/json','X-Atelier-Token':self.token});return json.load(urllib.request.urlopen(req))
    def test_memoire_et_csv_nim(self):
        import sqlite3
        m={'graph':'debate','mode':'live'}
        self.assertEqual(self.post('/api/native',{'op':'load',**m})['turns'],[])
        for text in ('première','seconde'):
            saved=self.post('/api/native',{'op':'append',**m,'messages':[{'name':'Vous','text':text}]})
        self.assertEqual([x['number'] for x in saved['turns']],[1,2])
        self.assertEqual(self.post('/api/native',{'op':'load','graph':'debate','mode':'mock'})['turns'],[])
        self.stop();self.start()
        self.assertEqual(self.post('/api/native',{'op':'load',**m})['turns'][1]['messages'][0]['text'],'seconde')
        created=self.post('/api/native',{'op':'import_csv','name':'personnes','csv':'nom;age\nAlice;30\nBob;40','separator':';'})
        with sqlite3.connect(created['path']) as db:
            self.assertEqual(db.execute('select * from document').fetchall(),[('Alice','30'),('Bob','40')])
        with self.assertRaises(urllib.error.HTTPError): self.post('/api/native',{'op':'import_csv','name':'personnes','csv':'x\nchanged'})
        with self.assertRaises(urllib.error.HTTPError): self.post('/api/native',{'op':'import_csv','name':'../escape','csv':'x\na'})

    def test_tableaux_et_branches(self):
        arbre=json.loads((DIST/'tableaux/arbre_decision.json').read_text())
        answers=[]
        for choice in ('alpha','beta','gamma'):
            arbre['slots']['route_choice']=choice
            result=self.post('/api/run_mock',{'graph':arbre,'prompt':'un jardin'})
            self.assertEqual(result['status'],'completed')
            self.assertEqual(len(result['utterances']),1)
            answers.append(result['utterances'][0]['text'])
        self.assertEqual(len(set(answers)),3)
        for board in ('atelier_litterature','laboratoire_idees','conseil_des_voix'):
            graph=json.loads((DIST/f'tableaux/{board}.json').read_text())
            result=self.post('/api/run_mock',{'graph':graph,'prompt':'un jardin'})
            self.assertEqual(result['status'],'completed',board)
            self.assertTrue(result['utterances'],board)

    def test_bibliotheque_avec_fournisseur_routé_fictif(self):
        self.post('/api/vault/add',{'provider':'compatible','secret':'test-a','base':f'http://127.0.0.1:{self.fake.server_port}/v1'})
        exclusions={'doc_sql_audit','parole_vive','mon_assistant'}
        for path in sorted((DIST/'tableaux').glob('*.json')):
            if path.stem in exclusions: continue
            graph=json.loads(path.read_text())
            with self.subTest(tableau=path.name):
                result=self.post('/api/run_routed',{'graph':graph,'prompt':'Un jardin partagé','budget':0.1})
                self.assertEqual(result['status'],'completed',result)
                self.assertTrue(result['utterances'],result)
        graph=json.loads((DIST/'tableaux/doc_sql_audit.json').read_text())
        result=self.post('/api/run_routed',{'graph':graph,'prompt':'Un jardin','budget':0.1})
        self.assertEqual(result['status'],'failed')
        self.assertIn('Path not found',result['stderr'])

    def test_assistant_persistence_graph_and_two_real_calls(self):
        with self.assertRaises(urllib.error.HTTPError) as e:urllib.request.urlopen(self.base+'/api/assistant')
        self.assertEqual(e.exception.code,403)
        profile=self.post('/api/assistant/profile',{'name':'Aster'})['profile'];self.assertEqual(profile['name'],'Aster')
        self.post('/api/assistant/note',{'text':'Je préfère les idées courtes.'});self.post('/api/assistant/settings',{'includeNotes':True});self.post('/api/assistant/message',{'role':'user','text':'Bonjour !'})
        g=profile['graph'];voice=next(n for n in g['nodes'] if n['id']=='assistant');reflection={'id':'reflexion','category':'ncLlm','interlocutorId':'reflexion','promptTemplate':'Réfléchis : {{prompt}}','systemPrompt':'Prends du recul.','outputSlot':'reflexion','config':{'name':'Prendre du recul'},'meta':{}}
        g['nodes'].insert(1,reflection);g['edges'][0]['to']='reflexion';g['edges'].append({'id':'reflection-link','from':'reflexion','to':'assistant','kind':'mkData','semantics':'csDirect','meta':{}});voice['promptTemplate']='{{prompt}} · {{slot:reflexion}}'
        saved=self.post('/api/assistant/graph',{'graph':g});self.assertEqual(len(saved['profile']['graph']['nodes']),4)
        bad=json.loads(json.dumps(g));bad['nodes']=[x for x in bad['nodes'] if x['id']!='assistant']
        with self.assertRaises(urllib.error.HTTPError):self.post('/api/assistant/graph',{'graph':bad})
        self.assertEqual(len(self.get('/api/assistant')['profile']['graph']['nodes']),4)
        item=self.post('/api/vault/add',{'provider':'compatible','secret':'sk-dummy-test','base':f'http://127.0.0.1:{self.fake.server_port}/v1','name':'Test'})['item'];self.post('/api/vault/default',{'id':item['id'],'model':'modele-test'})
        result=self.post('/api/run_routed',{'graph':g,'prompt':'Bonjour !','budget':0.1});self.assertEqual(result['status'],'completed');self.assertEqual(result['finalAnswer'],'Bonjour, je suis ici.');self.assertEqual(len(FakeProvider.seen),2);self.assertNotIn('sk-dummy-test',json.dumps(result))
        self.post('/api/assistant/message',{'role':'assistant','text':result['finalAnswer']});self.stop();self.start();saved=self.get('/api/assistant');self.assertEqual(saved['profile']['name'],'Aster');self.assertTrue(saved['profile']['includeNotes']);self.assertEqual(len(saved['messages']),2);self.assertEqual(len(saved['notes']),1);self.assertEqual(len(saved['profile']['graph']['nodes']),4)

    def test_composition_durable_et_suppression_sans_resurrection(self):
        graph=json.loads((DIST/'tableaux/arbre_decision.json').read_text())
        graph['nodes'].append({'id':'piece_en_cours','category':'ncLlm'})
        board={'id':'mine_test','name':'Brouillon','graph':graph,'positions':{'root/piece_en_cours':{'x':456,'y':123}}}
        self.post('/api/boards/save',{'board':board})
        self.stop();self.start()
        self.assertEqual(self.get('/api/boards')['boards'][0],board)
        self.post('/api/boards/delete',{'id':board['id']})
        self.post('/api/boards/save',{'board':board,'createOnly':True})
        self.assertEqual(self.get('/api/boards')['boards'],[])
        with self.assertRaises(urllib.error.HTTPError): self.post('/api/boards/save',{'board':{'id':'bad','name':'A'}})
        with self.assertRaises(urllib.error.HTTPError): urllib.request.urlopen(self.base+'/api/boards')

    def test_deux_connexions_differentes_dans_le_meme_graphe(self):
        graph=self.post('/api/assistant/profile',{'name':'Aster'})['profile']['graph']
        voice=next(n for n in graph['nodes'] if n['id']=='assistant')
        first={'id':'reflexion','category':'ncLlm','interlocutorId':'reflexion','promptTemplate':'{{prompt}}','outputSlot':'reflexion','config':{'name':'Réflexion'},'meta':{}}
        graph['nodes'].insert(1,first);graph['edges'][0]['to']='reflexion';graph['edges'].append({'id':'link','from':'reflexion','to':'assistant','kind':'mkData','semantics':'csDirect','meta':{}})
        base=f'http://127.0.0.1:{self.fake.server_port}/v1'
        a=self.post('/api/vault/add',{'provider':'compatible','secret':'test-a','base':base})['item']
        b=self.post('/api/vault/add',{'provider':'compatible','secret':'test-b','base':base})['item']
        first['meta']={'nimgraphAtelier':{'llm':{'credentialId':a['id'],'model':'modele-test'}}}
        voice['meta']={'nimgraphAtelier':{'llm':{'credentialId':b['id'],'model':'modele-test'}}}
        result=self.post('/api/run_routed',{'graph':graph,'prompt':'Bonjour','budget':0.1})
        self.assertEqual(result['status'],'completed')
        self.assertEqual({x[0] for x in FakeProvider.seen},{'Bearer test-a','Bearer test-b'})
        self.assertNotIn('test-a',json.dumps(result));self.assertNotIn('test-b',json.dumps(result))

    def test_debat_gemini_natif_stop(self):
        root=Path(self.tmp.name)/'gemini';root.mkdir()
        roles=root/'roles';shutil.copytree(DIST/'nimgraph/roles',roles)
        bindings=[]
        for role_id in ('intent_announcer','interceptor','speech_orator'):
            path=roles/(role_id+'.json');role=json.loads(path.read_text());role['model']='modele-test';path.write_text(json.dumps(role))
            bindings.append({'roleId':role_id,'model':'modele-test','provider':'gemini','baseUrl':f'http://127.0.0.1:{self.fake.server_port}/v1beta','keyEnv':'NIMGRAPH_PROVIDER_TEST','allowUnauthenticated':False})
        (root/'bindings.json').write_text(json.dumps({'schemaVersion':'1.0','routes':bindings}))
        env=os.environ.copy();env['NIMGRAPH_PROVIDER_TEST']='test-key';env['NO_PROXY']='127.0.0.1,localhost'
        cmd=[str(DIST/'nimgraph/bin/orch'),'run',str(DIST/'tableaux/parole_vive.json'),'--roles',str(roles),'--mode','routed','--llm-bindings',str(root/'bindings.json'),'--profile','live','--max-budget-eur','0.1','--prompt','Un jardin','--workspace',str(root),'--checkpoint',str(root/'checkpoint.json'),'--layout','stream','--no-color','--concurrency','1']
        run=subprocess.run(cmd,cwd=root,env=env,capture_output=True,text=True,timeout=45)
        self.assertEqual(run.returncode,0,run.stderr+run.stdout)
        self.assertEqual(json.loads((root/'checkpoint.json').read_text())['status'],'waiting')
        self.assertTrue(any(x[0]=='gemini' for x in FakeProvider.seen))
        self.assertNotIn('outputContract',run.stderr)

    def test_debat_accepte_fin_gemini_stop_sans_ouvrir_tout_le_contrat(self):
        graph=json.loads((DIST/'tableaux/parole_vive.json').read_text())
        self.post('/api/vault/add',{'provider':'compatible','secret':'test-a','base':f'http://127.0.0.1:{self.fake.server_port}/v1'})
        FakeProvider.finish_reason='STOP'
        ident=self.post('/api/run_start',{'action':'run_routed','graph':graph,'prompt':'Un jardin','budget':0.1,'profile':'live'})['id']
        for _ in range(250):
            data=self.get('/api/runs/'+ident)
            if data['status']!='running': break
            time.sleep(.025)
        self.assertEqual(data['status'],'waiting',data)
        self.post('/api/run_reply',{'id':ident,'reply':'Je participe'})
        for _ in range(250):
            data=self.get('/api/runs/'+ident)
            if data['status']=='finished': break
            time.sleep(.025)
        self.assertEqual(data['result']['status'],'completed',data)
        FakeProvider.finish_reason='NIMPORTE_QUOI'
        result=self.post('/api/run_routed',{'graph':graph,'prompt':'Autre jardin','budget':0.1})
        self.assertNotEqual(result['status'],'completed',result)
        self.assertIn('outputContract',result['stderr']+result['stdout'])

    def test_debat_simule_respecte_la_composition_et_la_porte_humaine(self):
        graph=json.loads((DIST/'tableaux/parole_vive.json').read_text())
        next(n for n in graph['nodes'] if n['id']=='intent_announce')['config']['promptTemplate']='MARQUEUR_PERSONNALISE : {{prompt}}'
        ident=self.post('/api/run_start',{'action':'run_mock','graph':graph,'prompt':'Un jardin','simulation':True})['id']
        for _ in range(250):
            data=self.get('/api/runs/'+ident)
            if data['status']!='running': break
            time.sleep(.025)
        self.assertEqual(data['status'],'waiting',data)
        self.assertTrue(any('MARQUEUR_PERSONNALISE' in e.get('text','') for e in data['events'] if e['type']=='speech'),data)
        self.post('/api/run_reply',{'id':ident,'reply':'pass'})
        for _ in range(250):
            data=self.get('/api/runs/'+ident)
            if data['status']=='finished': break
            time.sleep(.025)
        self.assertEqual(data['result']['status'],'completed',data)

    def test_partie_suivie_et_intervention_humaine(self):
        graph=json.loads((DIST/'tableaux/parole_vive.json').read_text())
        self.post('/api/vault/add',{'provider':'compatible','secret':'test-a','base':f'http://127.0.0.1:{self.fake.server_port}/v1'})
        ident=self.post('/api/run_start',{'action':'run_routed','graph':graph,'prompt':'Un jardin','budget':0.1,'profile':'live'})['id']
        def wait_until(states):
            for _ in range(200):
                result=self.get('/api/runs/'+ident)
                if result['status'] in states:return result
                time.sleep(.025)
            self.fail('La partie ne répond pas')
        waiting=wait_until(('waiting','finished'))
        self.assertEqual(waiting['status'],'waiting',waiting.get('result'))
        self.assertGreater(waiting['remainingBudget'],0)
        self.assertLess(waiting['remainingBudget'],0.1)
        self.assertTrue(any(x['type']=='speech' for x in waiting['events']))
        self.assertTrue(any(x['type']=='variable' for x in waiting['events']))
        self.assertTrue(any(x['type']=='transfer' and x['from']=='start' for x in waiting['events']))
        self.assertEqual(self.get('/api/runs/'+ident+'?since='+str(waiting['next']))['events'],[])
        self.post('/api/run_reply',{'id':ident,'reply':'Je participe'})
        end=wait_until(('finished','waiting'))
        self.assertEqual(end['status'],'finished',end.get('result'))
        self.assertEqual(end['result']['status'],'completed',end['result'])
        self.assertTrue(any(x['type']=='speech' for x in end['events']))
        with self.assertRaises(urllib.error.HTTPError): self.post('/api/run_reply',{'id':ident,'reply':'Encore'})

    def test_contexte_propre_a_chaque_voix(self):
        graph=self.post('/api/assistant/profile',{'name':'Aster'})['profile']['graph']
        self.post('/api/assistant/note',{'text':'Le jardin secret contient des roses bleues.'})
        self.post('/api/assistant/message',{'role':'user','text':'Ancien message personnel.'})
        voice=next(n for n in graph['nodes'] if n['id']=='assistant')
        first={'id':'reflexion','category':'ncLlm','interlocutorId':'reflexion','promptTemplate':'{{prompt}}','outputSlot':'reflexion','config':{'name':'Réflexion'},'meta':{'nimgraphAtelier':{'context':{'history':0,'notes':True}}}}
        voice['meta']={'nimgraphAtelier':{'context':{'history':2,'notes':False}}}
        graph['nodes'].insert(1,first);graph['edges'][0]['to']='reflexion';graph['edges'].append({'id':'link','from':'reflexion','to':'assistant','kind':'mkData','semantics':'csDirect','meta':{}})
        base=f'http://127.0.0.1:{self.fake.server_port}/v1'
        self.post('/api/vault/add',{'provider':'compatible','secret':'test-a','base':base})
        result=self.post('/api/run_routed',{'graph':graph,'prompt':'Parlons du jardin','budget':0.1,'assistantContext':True})
        self.assertEqual(result['status'],'completed')
        first_body=json.dumps(FakeProvider.bodies[0],ensure_ascii=False); second_body=json.dumps(FakeProvider.bodies[1],ensure_ascii=False)
        self.assertIn('roses bleues',first_body);self.assertNotIn('Ancien message personnel',first_body)
        self.assertIn('Ancien message personnel',second_body);self.assertNotIn('roses bleues',second_body)

    def test_evenements_reçus_avant_fin_du_modele_suivant(self):
        graph=self.post('/api/assistant/profile',{'name':'Aster'})['profile']['graph']
        voice=next(n for n in graph['nodes'] if n['id']=='assistant')
        first={'id':'reflexion','category':'ncLlm','interlocutorId':'reflexion','promptTemplate':'{{prompt}}','outputSlot':'reflexion','config':{'name':'Réflexion'},'meta':{}}
        graph['nodes'].insert(1,first);graph['edges'][0]['to']='reflexion';graph['edges'].append({'id':'link','from':'reflexion','to':'assistant','kind':'mkData','semantics':'csDirect','meta':{}})
        self.post('/api/vault/add',{'provider':'compatible','secret':'test-a','base':f'http://127.0.0.1:{self.fake.server_port}/v1'})
        FakeProvider.block_second=True
        try:
            ident=self.post('/api/run_start',{'action':'run_routed','graph':graph,'prompt':'Bonjour','budget':0.1})['id']
            result={}
            for _ in range(100):
                result=self.get('/api/runs/'+ident)
                if len(FakeProvider.seen)>=2 and any(e['type']=='speech' for e in result['events']):break
                time.sleep(.025)
            self.assertEqual(result.get('status'),'running',result)
            self.assertTrue(any(e['type']=='speech' for e in result['events']),result)
            self.assertNotIn('test-a',json.dumps(result))
        finally:
            FakeProvider.release.set()

    def test_suivi_graphe_imbrique(self):
        graph=json.loads((DIST/'tableaux/laboratoire_idees.json').read_text())
        ident=self.post('/api/run_start',{'action':'run_mock','graph':graph,'prompt':'Un jardin','budget':0.1})['id']
        for _ in range(200):
            data=self.get('/api/runs/'+ident)
            if data['status']=='finished':break
            time.sleep(.025)
        self.assertEqual(data['status'],'finished',data)
        self.assertNotIn('error',data['result'])
        self.assertEqual(data['result']['status'],'completed')
        self.assertGreaterEqual(sum(e['type']=='speech' for e in data['events']),4)

    def test_outil_documentaire_composable_dans_assistant(self):
        graph=self.post('/api/assistant/profile',{'name':'Aster'})['profile']['graph']
        tool={'id':'outil_1','category':'ncTool','toolName':'doc_index','toolArgs':{'path':'.'},'outputSlot':'resultat_outil_1','config':{'name':'Documents'},'meta':{}}
        graph['nodes'].insert(1,tool);graph['edges'][0]['to']='outil_1'
        graph['edges'].append({'id':'outil_vers_voix','from':'outil_1','to':'assistant','kind':'mkData','semantics':'csDirect','meta':{}})
        voice=next(n for n in graph['nodes'] if n['id']=='assistant')
        voice['promptTemplate']='{{prompt}} · {{slot:resultat_outil_1}}'
        self.post('/api/assistant/graph',{'graph':graph})
        result=self.post('/api/run_mock',{'graph':graph,'prompt':'Bonjour'})
        self.assertEqual(result['status'],'completed',result)

    def test_simulation_ne_lit_pas_le_dossier_personnel(self):
        workspace=Path(self.tmp.name)/'documents';workspace.mkdir()
        (workspace/'MARQUEUR_PERSONNEL_TEST.md').write_text('document personnel',encoding='utf-8')
        self.stop();self.workspace=str(workspace);self.start()
        graph=self.post('/api/assistant/profile',{'name':'Aster'})['profile']['graph']
        tool={'id':'lecture','category':'ncTool','toolName':'doc_index','toolArgs':{'path':'.'},'outputSlot':'document','config':{'name':'Lecture'},'meta':{}}
        graph['nodes'].insert(1,tool);graph['edges'][0]['to']='lecture'
        graph['edges'].append({'id':'lecture_voix','from':'lecture','to':'assistant','kind':'mkData','semantics':'csDirect','meta':{}})
        next(n for n in graph['nodes'] if n['id']=='assistant')['promptTemplate']='{{slot:document}}'
        normal=self.post('/api/run_mock',{'graph':graph,'prompt':'Bonjour'})
        self.assertIn('MARQUEUR_PERSONNEL_TEST',json.dumps(normal))
        ident=self.post('/api/run_start',{'action':'run_mock','graph':graph,'prompt':'Bonjour','simulation':True})['id']
        for _ in range(200):
            data=self.get('/api/runs/'+ident)
            if data['status']=='finished':break
            time.sleep(.025)
        self.assertEqual(data['status'],'finished',data)
        self.assertNotIn('MARQUEUR_PERSONNEL_TEST',json.dumps(data))
        self.assertEqual(FakeProvider.seen,[])

    def test_sortie_configuree_et_simulation_hors_ligne(self):
        graph=self.post('/api/assistant/profile',{'name':'Aster'})['profile']['graph']
        voice=next(n for n in graph['nodes'] if n['id']=='assistant')
        voice['outputSlot']='texte_final'
        graph['meta']['nimgraphAtelier']['answerSlot']='texte_final'
        end=next(n for n in graph['nodes'] if n['id']=='end')
        end['meta']={'nimgraphAtelier':{'interface':{'kind':'text','slot':'texte_final','label':'Ma réponse'}}}
        self.post('/api/assistant/graph',{'graph':graph})
        result=self.post('/api/run_mock',{'graph':graph,'prompt':'Bonjour'})
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(result['outputs'][0]['label'],'Ma réponse')
        self.assertIn('Bonjour',result['outputs'][0]['text'])
        with self.assertRaises(urllib.error.HTTPError):
            self.post('/api/run_start',{'action':'run_routed','graph':graph,'simulation':True})
        ident=self.post('/api/run_start',{'action':'run_mock','graph':graph,'prompt':'Bonjour','simulation':True})['id']
        for _ in range(200):
            data=self.get('/api/runs/'+ident)
            if data['status']=='finished':break
            time.sleep(.025)
        self.assertEqual(data['result']['status'],'completed',data)
        self.assertEqual(data['result']['outputs'][0]['slot'],'texte_final')
        self.assertTrue(any(e['type']=='transfer' and e['from']=='start' and e['to']=='assistant' for e in data['events']))

if __name__=='__main__':unittest.main()
