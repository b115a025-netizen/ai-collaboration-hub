"""P0 rev2 + P1 recovery, stdlib only."""
import copy, hashlib, json, os, re, tempfile, threading
SHA_RE=re.compile(r'[0-9a-f]{40}')
def is_sha(v): return isinstance(v,str) and SHA_RE.fullmatch(v) is not None
def fingerprint(data): return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
def validate_snapshot(s, expected_commit=None, expected_tree=None):
    e=[]
    if not isinstance(s,dict): return ['snapshot_not_dict']
    if s.get('truncated') is not False: e.append('truncated_or_unknown')
    if not is_sha(s.get('commit')): e.append('bad_commit_sha')
    if expected_commit is not None:
        if not is_sha(expected_commit): e.append('bad_expected_commit')
        elif s.get('commit')!=expected_commit: e.append('commit_mismatch')
    if expected_tree is not None:
        if not is_sha(expected_tree): e.append('bad_expected_tree')
        elif s.get('tree')!=expected_tree: e.append('tree_mismatch')
    if 'tree' in s and not is_sha(s.get('tree')): e.append('bad_tree_sha')
    entries=s.get('entries')
    if not isinstance(entries,list) or not entries: e.append('entries_empty_or_not_list'); return e
    seen=set()
    for en in entries:
        if not isinstance(en,dict): e.append('entry_not_dict'); continue
        p,sha=en.get('path'),en.get('sha')
        if not isinstance(p,str) or not p or p.startswith('/') or p.endswith('/') or '//' in p or any(x in ('.','..') for x in p.split('/')): e.append('bad_path')
        elif p in seen: e.append('duplicate_path')
        else: seen.add(p)
        if not is_sha(sha): e.append('bad_sha')
    return e

class PersistentState:
    def __init__(self,path):
        self.path=path; self.lock=threading.Lock()
    def load(self):
        if not os.path.exists(self.path): return {'schema':1,'refs':{}}
        try:
            with open(self.path,'rb') as f: data=json.loads(f.read().decode('utf-8','strict'))
        except Exception: raise ValueError('corrupted_state')
        if not isinstance(data,dict) or data.get('schema')!=1 or not isinstance(data.get('refs'),dict): raise ValueError('corrupted_state')
        return data
    def save(self,data):
        with self.lock:
            d=os.path.dirname(os.path.abspath(self.path)); os.makedirs(d,exist_ok=True)
            fd,tmp=tempfile.mkstemp(dir=d)
            try:
                with os.fdopen(fd,'w',encoding='utf-8') as f: json.dump(data,f,sort_keys=True); f.flush(); os.fsync(f.fileno())
                os.replace(tmp,self.path)
            finally:
                if os.path.exists(tmp): os.unlink(tmp)

class Monitor:
    def __init__(self,state_path=None):
        self.store=PersistentState(state_path) if state_path else None
        self.state=self.store.load() if self.store else {'schema':1,'refs':{}}
    def _persist(self):
        if self.store: self.store.save(self.state)
    def process(self,status_code,body,timestamp,ref,expected_commit,expected_tree=None,expected_format='json'):
        if not isinstance(ref,str) or not ref: return self._fail('integrity_error','bad_ref',timestamp,str(ref))
        rs=self.state['refs'].setdefault(ref,{'last_good':None,'latched':False,'last_failure':None})
        if rs.get('latched'):
            return {'status':'integrity_error','latched':True,'duplicate_notification':True,'snapshot':copy.deepcopy(rs['last_good'])}
        # transport
        if status_code is None or status_code in (403,404,429) or not isinstance(status_code,int) or status_code!=200:
            # auth/integrity latch for 403
            latch = status_code==403
            return self._fail('access_error',f'http_{status_code}',timestamp,ref,latch=latch)
        if expected_format not in ('json',): return self._fail('parse_error','format_not_allowed',timestamp,ref)
        if isinstance(body,bytes):
            try: body=body.decode('utf-8','strict')
            except Exception: return self._fail('parse_error','bad_utf8',timestamp,ref)
        if not isinstance(body,str) or body.lstrip().startswith('#'):
            return self._fail('parse_error','not_json',timestamp,ref)
        try: parsed=json.loads(body)
        except Exception: return self._fail('parse_error','malformed_json',timestamp,ref)
        errors=validate_snapshot(parsed,expected_commit,expected_tree)
        if errors: return self._fail('integrity_error',','.join(errors),timestamp,ref,latch=True)
        recovered=rs.get('last_failure') is not None
        rs['last_failure']=None
        if rs['last_good'] is None:
            status='baseline_initialized'
        elif fingerprint(parsed)==fingerprint(rs['last_good']):
            status='unchanged'
        else: status='changed'
        rs['last_good']=copy.deepcopy(parsed); self._persist()
        return {'status':status,'recovered':recovered,'duplicate_notification':False,'snapshot':copy.deepcopy(parsed)}
    def _fail(self,status,cause,timestamp,ref,latch=False):
        rs=self.state['refs'].setdefault(ref,{'last_good':None,'latched':False,'last_failure':None})
        fp=fingerprint({'status':status,'cause':cause,'ref':ref})
        dup=rs.get('last_failure')==fp
        rs['last_failure']=fp
        if latch: rs['latched']=True
        try: self._persist()
        except Exception: pass
        return {'status':status,'cause':cause,'timestamp':timestamp,'ref':ref,'fingerprint':fp,'duplicate_notification':dup,'latched':rs.get('latched',False),'snapshot':copy.deepcopy(rs['last_good'])}
    def clear_latch(self,ref,human_cleared=False):
        if not human_cleared: raise PermissionError('human clearance required')
        if ref in self.state['refs']: self.state['refs'][ref]['latched']=False; self._persist()
