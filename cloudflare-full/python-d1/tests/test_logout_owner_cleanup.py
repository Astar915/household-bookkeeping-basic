"""Browser-local logout cleanup stays isolated to the signed-out owner."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node is required for IndexedDB regression checks")
class LogoutOwnerCleanupTests(unittest.TestCase):
    def test_logout_lock_and_cleanup_preserve_other_accounts_and_pending_rows(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const app=fs.readFileSync('cloudflare-full/public/app.js','utf8');
const source=app.slice(app.indexOf('const logoutLockKey'),app.indexOf('function outboxMutate('));
class FakeTransaction{
  constructor(db,names){this.db=db;this.names=Array.isArray(names)?names:[names];this.pending=0;this.aborted=false;this.finished=false;setTimeout(()=>this.finishIfIdle(),0);}
  objectStore(name){if(!this.names.includes(name))throw new Error('store not in transaction');const tx=this,values=this.db.stores.get(name);return{
    get(key){return tx.request(()=>values.get(key));},
    getAll(){return tx.request(()=>[...values.values()]);},
    getAllKeys(){return tx.request(()=>[...values.keys()]);},
    put(value,key){return tx.write(()=>values.set(key===undefined?value.opId:key,value));},
    delete(key){return tx.write(()=>values.delete(key));}
  };}
  request(read){const request={error:null};this.pending++;queueMicrotask(()=>{if(this.aborted)return;try{request.result=read();request.onsuccess?.();}catch(error){request.error=error;request.onerror?.();}this.pending--;this.finishIfIdle();});return request;}
  write(change){const request={error:null};this.pending++;queueMicrotask(()=>{if(this.aborted)return;try{change();}catch(error){request.error=error;request.onerror?.();}this.pending--;this.finishIfIdle();});return request;}
  abort(){if(this.aborted||this.finished)return;this.aborted=true;setTimeout(()=>this.onabort?.(),0);}
  finishIfIdle(){if(this.aborted||this.finished||this.pending)return;this.finished=true;queueMicrotask(()=>{if(!this.aborted)this.oncomplete?.();});}
}
class FakeDb{constructor(){this.stores=new Map([['outbox',new Map()],['cache',new Map()]]);}transaction(names){return new FakeTransaction(this,names);}}
function setup(){const db=new FakeDb(),ctx={idb:db,Date,Promise,String,Number,Error};vm.createContext(ctx);vm.runInContext(source,ctx);return {db,ctx};}
const wait=()=>new Promise(resolve=>setTimeout(resolve,5));
(async()=>{
  // Normal sign-out removes only A's cache and leaves B's offline records.
  let {db,ctx}=setup(),cache=db.stores.get('cache'),outbox=db.stores.get('outbox');
  cache.set('bootstrap:A',{user:{id:'A'}});cache.set('workspace:A',{revision:'a'});cache.set('chat:A:bookkeeping',[]);
  cache.set('bootstrap:B',{user:{id:'B'}});cache.set('workspace:B',{revision:'b'});cache.set('chat:B:bookkeeping',[]);cache.set('identity',{id:'A'});
  outbox.set('b1',{opId:'b1',ownerId:'B',type:'transaction'});
  assert.deepEqual(await ctx.acquireLogoutLock('A'),{ok:true});
  await assert.rejects(()=>ctx.outboxPut({opId:'late-a',ownerId:'A'}),/正在退出/);
  const clean=await ctx.cleanupLoggedOutOwner('A');assert.deepEqual(clean,{cleaned:true,pending:false});
  assert(!cache.has('bootstrap:A')&&!cache.has('workspace:A')&&!cache.has('chat:A:bookkeeping')&&!cache.has('identity'));
  assert(cache.has('bootstrap:B')&&cache.has('workspace:B')&&cache.has('chat:B:bookkeeping'));
  assert(outbox.has('b1')&&!outbox.has('late-a'));

  // A row created by an older open tab is detected and retained with its cache.
  ({db,ctx}=setup());cache=db.stores.get('cache');outbox=db.stores.get('outbox');
  cache.set('bootstrap:A',{user:{id:'A'}});cache.set('bootstrap:B',{user:{id:'B'}});cache.set('identity',{id:'A'});
  outbox.set('b2',{opId:'b2',ownerId:'B'});
  assert.deepEqual(await ctx.acquireLogoutLock('A'),{ok:true});
  outbox.set('a2',{opId:'a2',ownerId:'A'}); // Simulate an older tab that cannot see the lock.
  const preserved=await ctx.cleanupLoggedOutOwner('A');assert.deepEqual(preserved,{cleaned:false,pending:true});
  assert(cache.has('bootstrap:A')&&cache.get('identity').id==='A'&&outbox.has('a2'));
  assert(cache.has('bootstrap:B')&&outbox.has('b2'));

  // A pending row present before lock acquisition prevents server logout.
  ({db,ctx}=setup());outbox=db.stores.get('outbox');outbox.set('a3',{opId:'a3',ownerId:'A'});
  assert.deepEqual(await ctx.acquireLogoutLock('A'),{ok:false,reason:'pending'});
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run([shutil.which("node"), "-e", script],
                                cwd=Path(__file__).resolve().parents[3],
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
