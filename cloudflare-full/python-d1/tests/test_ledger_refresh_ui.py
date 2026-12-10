"""Exercise actual web refresh functions with deferred reads, never a real API."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node is required for frontend regression checks")
class LedgerRefreshTests(unittest.TestCase):
    def test_point_reward_local_preview_preserves_rule_ids_and_disabled_state(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const mobile=fs.readFileSync('cloudflare-full/public/mobile.js','utf8');
const source=mobile.slice(mobile.indexOf('function applyPendingActionPreview('),mobile.indexOf('async function persistPendingActionPreview('));
const ctx={currentUser:{id:'owner'},workspaceOwner:'owner',cachedBootstrap:null,ledgerRangeRows:null,
 workspace:{preferences:{pointRewardRules:[]},transactions:[]}};
vm.createContext(ctx);vm.runInContext(source,ctx);
ctx.applyPendingActionPreview({type:'pending_action',ownerId:'owner',opId:'save-points',preview:{action:'point_rewards',data:{
 rules:[{rule_id:'kept-rule',payment_account_id:2,points_account_id:5,mode:'threshold',rate_bps:0,
   step_jpy:300,points_per_step:4,timing:'after_days',days_after:8,monthly_day:0,note:'only this seller',enabled:false}],
 deleteLinkedPointRewards:false},previous:{}}},true);
const rule=ctx.workspace.preferences.pointRewardRules[0];
assert.equal(rule.rule_id,'kept-rule');assert.equal(rule.enabled,false);assert.equal(rule.note,'only this seller');
assert.equal(rule.timing,'after_days');assert.equal(rule.days_after,8);assert.equal(ctx.workspace.preferences.deleteLinkedPointRewards,false);
''';
        result = subprocess.run([shutil.which("node"), "-e", script],
                                cwd=Path(__file__).resolve().parents[3],
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refresh_races_retries_and_completed_agent_are_safe(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const mobile=fs.readFileSync('cloudflare-full/public/mobile.js','utf8');
const app=fs.readFileSync('cloudflare-full/public/app.js','utf8');
const source=mobile.slice(mobile.indexOf('function dateAtTimeZone('),mobile.indexOf('const plainAmount'))
 +mobile.slice(mobile.indexOf('async function readLedger('),mobile.indexOf('function renderMobile()'))
 +mobile.slice(mobile.indexOf('function capturePaymentRulesDraft('),mobile.indexOf('function updatePointRewardRuleFields('))
 +app.slice(app.indexOf('async function fetchBootstrap('),app.indexOf('let cloudBootstrapFailed'))
 +app.slice(app.indexOf('const requiresQueueDispatch'),app.indexOf('async function syncQueue('))
 +mobile.slice(mobile.indexOf('async function removePreparedAgentPreview('),mobile.indexOf('window.onPendingActionDispatched='))
 +mobile.slice(mobile.indexOf('async function runAction('),mobile.indexOf('function cloudProgressCopy('));
function payload(id,owner='owner',revision='fixture-revision') {return {revision,transactions:[{id}],cash:[],bootstrap:{user:{id:owner},serverDate:'2026-11-09',transactions:[{id}],accounts:[],categories:[]}};}
function deferred(){let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};}
const tick=()=>new Promise(setImmediate);
function setup(api,revisions=['fixture-revision']){
 const cache=new Map(),fields={historyStart:{value:''},historyEnd:{value:''}},calls=[],toasts=[];let revisionIndex=0;
 const ctx={currentUser:{id:'owner'},idb:{},workspace:null,workspaceOwner:'',workspaceLoading:null,
   workspaceEpoch:0,workspaceError:'',currentLanguage:'en-US',reportDate:'',cachedBootstrap:null,WORKSPACE_CACHE_FORMAT:2,chatAgent:'bookkeeping',selectedPage:'home',moreTab:'',
   paymentRulesDraft:null,paymentRulesDraftRevision:null,paymentRulesDraftDirty:false,paymentRulesConflict:false,paymentRulesDraftGeneration:0,
   pointRewardsDraft:null,pointRewardsDraftDirty:false,pointRewardsDraftRevision:null,pointRewardsConflict:false,pointRewardsDraftGeneration:0,pointRewardsActiveIndex:0,deleteLinkedPointRewardsDraft:null,
   ledgerRangeRows:null,ledgerRangeRequest:0,serverReachable:true,activeJob:'',navigator:{onLine:true},
   AbortController,URLSearchParams,setTimeout,clearTimeout,document:new Proxy({addEventListener(){}},{get:(target,key)=>target[key]||(()=>null)}),
   window:{addEventListener(){},dispatchEvent(){},removeEventListener(){},scrollTo(){},innerWidth:1000,innerHeight:800},
   api:async(...args)=>{calls.push(args[0]);if(args[0]==='/api/workspace/revision'){const revision=revisions[Math.min(revisionIndex++,revisions.length-1)];return {revision,configRevision:revision,updatedAt:'2026-11-09T00:00:00Z',serverTime:'2026-11-09T12:00:00Z'};}return api(...args)},
   cacheGet:async key=>cache.get(key),cacheSet:async(key,value)=>cache.set(key,value),
   outboxAll:async()=>[],
   sleepMobile:async()=>{},renderMobile(){ctx.renders++},renderAll:async()=>{ctx.baseRenders++},
   renderMobileTransactions(){},renderOutbox:async()=>{},syncQueue:async()=>{},resumeJob(){},renderAgent(){},updateConnection(){},
   showActionProgress(){},hideCloudProgress(){},runBackgroundCloudBackup:async()=>{},
   workspaceLoadError:error=>error.message,m:(zh,ja,en)=>en,t:x=>x,localizeServerError:x=>x,
   $:selector=>fields[selector.slice(1)],$$:()=>[],localStorage:{setItem(){},removeItem(){},getItem(){return null}},
   crypto:{randomUUID:()=> 'synthetic-operation'},showToast:(...args)=>toasts.push(args),
   deepCopy:value=>JSON.parse(JSON.stringify(value)),renders:0,baseRenders:0,
 };
 vm.createContext(ctx);vm.runInContext(source,ctx);return {ctx,cache,fields,calls,toasts};
}
(async()=>{
 // A pre-write read must not satisfy a post-write force refresh or overwrite
 // the browser cache. Coalesce additional force calls into one fresh request.
 let old=deferred(),fresh=deferred(),count=0;
 let s=setup(()=>++count===1?old.promise:fresh.promise,['old-revision','new-revision']);
 let first=s.ctx.loadWorkspace();await tick();
 let forced=s.ctx.loadWorkspace(true),forcedAgain=s.ctx.loadWorkspace(true);
 old.resolve(payload(51,'owner','old-revision'));await tick();
 assert.equal(s.calls.length,4,JSON.stringify(s.calls));assert(!s.cache.has('workspace:owner'));
 fresh.resolve(payload(63,'owner','new-revision'));await Promise.all([first,forced,forcedAgain]);
 assert.equal(s.ctx.workspace.transactions[0].id,63);
 assert.equal(s.ctx.cachedBootstrap.transactions[0].id,63);
 assert.equal(s.cache.get('workspace:owner').transactions[0].id,63);
 assert.equal(s.ctx.baseRenders,1);assert.equal(s.ctx.workspaceLoading,null);

 // Retry exactly one transient read; never retry authentication errors.
 count=0;s=setup(()=>{if(++count===1)throw Object.assign(new Error('HTTP 500'),{status:500});return payload(63)});
 await s.ctx.fetchBootstrap();assert.equal(s.calls.length,3);assert.equal(s.ctx.workspaceError,'');
 s=setup(()=>{throw Object.assign(new Error('expired'),{status:401})});
 await assert.rejects(()=>s.ctx.fetchBootstrap(),/expired/);assert.equal(s.calls.length,2);

 // Do not replace a newer in-memory view with an older offline cache after
 // both read attempts fail; report failure instead of claiming a refresh.
 s=setup(()=>{throw Object.assign(new Error('HTTP 500'),{status:500})});
 s.ctx.workspace={transactions:[{id:63}]};s.ctx.workspaceOwner='owner';
 s.cache.set('workspace:owner',{transactions:[{id:51}]});
 await assert.rejects(()=>s.ctx.fetchBootstrap(),/500/);
 assert.equal(s.calls.length,3);assert.equal(s.ctx.workspace.transactions[0].id,63);

 // An old account's delayed response cannot render/cache into a new session.
 old=deferred();s=setup(()=>old.promise);first=s.ctx.loadWorkspace(true);
 s.ctx.currentUser={id:'different-owner'};s.ctx.workspaceEpoch++;
 old.resolve(payload(63));await first;assert.equal(s.ctx.workspace,null);assert.equal(s.cache.size,0);

 // Switching the report date while a read runs requires a fresh response.
 old=deferred();count=0;s=setup(()=>++count===1?old.promise:payload(64));
 first=s.ctx.loadWorkspace(true);await tick();s.ctx.reportDate='2026-10-15';old.resolve(payload(51));await first;
 assert.equal(s.calls.length,4);assert(s.calls[3].includes('asOf=2026-10-15'));
 assert.equal(s.ctx.workspace.transactions[0].id,64);

 // A delayed pre-write date-filter response cannot overwrite the fresh list.
 old=deferred();fresh=deferred();count=0;s=setup(()=>++count===1?old.promise:fresh.promise);
 first=s.ctx.loadLedgerRange();let latest=s.ctx.loadLedgerRange();
 fresh.resolve([{id:63}]);await latest;old.resolve([{id:51}]);await first;
 assert.equal(s.ctx.ledgerRangeRows[0].id,63);

 // Successful jobs use one combined GET for all views and refresh an active
 // date filter. A failed refresh never turns a committed job into a retry.
 let posts=0;s=setup(path=>path==='/api/action'?(posts++,{id:'job',state:'done',result:{answer:'recorded'}})
   :path.startsWith('/api/transactions')?[{id:63}]:payload(63));
 s.fields.historyStart.value='2026-10-01';s.ctx.ledgerRangeRows=[{id:51}];
 let result=await s.ctx.runAction('agent',{},()=>{});
 assert.equal(posts,1);assert.equal(result.answer,'recorded');
 assert.equal(s.calls.filter(x=>x.startsWith('/api/workspace?')).length,1);
 assert(!s.calls.some(x=>x.startsWith('/api/bootstrap')));
 assert.equal(s.ctx.ledgerRangeRows[0].id,63);assert.equal(s.ctx.cachedBootstrap.transactions[0].id,63);
 posts=0;s=setup(path=>{if(path==='/api/action'){posts++;return {id:'job',state:'done',result:{answer:'recorded'}}}
   throw Object.assign(new Error('HTTP 500'),{status:500})});
 result=await s.ctx.runAction('agent',{},()=>{});
 assert.equal(result.answer,'recorded');assert.equal(posts,1);
 assert(s.toasts.some(([text,error])=>error&&text.includes('do not submit it again')));
 assert.equal(s.ctx.activeJob,'');

 // A legacy conflicted draft must not block a new cloud commit or remove a
 // real entry that was assigned the same ID as one of the draft's rows.
 const staleDraft={type:'prepared_agent',ownerId:'owner',opId:'stale',conflict:true,data:{baseRevision:'old'},
   preview:{transactions:[{id:171},{id:173}]}};
 s=setup((path,options)=>{
   if(path==='/api/action'){
     assert.equal(JSON.parse(options.body).data.commitToCloud,true);
     return {id:'job',state:'done',result:{answer:'recorded',cloudCommitted:true}};
   }
   return payload(171);
 });
 s.ctx.workspace={transactions:[{id:171},{id:173,pendingAgentOpId:'stale'}],revision:'current'};
 s.ctx.workspaceOwner='owner';
 s.ctx.persistPendingDeletePreview=async()=>{};
 s.ctx.outboxAll=async()=>[staleDraft];
 await s.ctx.window.onPreparedAgentConflict(staleDraft);
 assert.equal(s.ctx.workspace.transactions.length,1);
 assert.equal(s.ctx.workspace.transactions[0].id,171);
 result=await s.ctx.runAction('agent_prepare',{commitToCloud:true},()=>{});
 assert.equal(result.cloudCommitted,true);

 // Point calendar changes become durable local outbox items immediately; the
 // background sender may still be working without holding the form open.
 s=setup(()=>{throw new Error('point changes must not call the foreground API path')});
 const queuedPoints=[];let pointSyncStarted=0;
 s.ctx.newOperation=(type,data)=>({opId:'point-'+queuedPoints.length,type,data,ownerId:'owner',createdAt:String(queuedPoints.length)});
 s.ctx.buildPendingActionPreview=(action,data,opId)=>({action,data,opId});
 s.ctx.outboxPut=async item=>queuedPoints.push(item);
 s.ctx.renderOutbox=async()=>{};
 s.ctx.window.onLocalQueueChanged=async()=>{};
 s.ctx.syncQueue=()=>{pointSyncStarted++;return new Promise(()=>{})};
 for(const action of ['point_calendar_set','point_calendar_pending_set','point_reward_correct']){
   const result=await s.ctx.runAction(action,{accountId:8,date:'2026-11-19',amount:'22'},null,false);
   assert.equal(result.queued,true);assert.equal(queuedPoints.at(-1).action,action);
 }
 assert.equal(pointSyncStarted,3);assert.equal(s.calls.filter(path=>path==='/api/action').length,0);

 // Payment rule drafts follow cloud revisions only while clean. An edited
 // draft survives refresh and exposes a conflict when another device wins.
 s=setup(()=>({revision:'new-revision',transactions:[],cash:[],pointCalendars:{},preferences:{
   paymentRules:[{payment_method:'Cloud Card',purpose:'food',account_order:['Cloud Card']}],paymentRevision:'payment-new',
 },bootstrap:{user:{id:'owner'},serverDate:'2026-11-09',transactions:[],accounts:[],categories:[]}}),['new-revision']);
 s.ctx.selectedPage='more';s.ctx.moreTab='rules';
 s.ctx.workspace={revision:'old-revision',transactions:[],cash:[],pointCalendars:{},preferences:{paymentRules:[{payment_method:'Old Card'}],paymentRevision:'payment-old'}};s.ctx.workspaceOwner='owner';
 s.ctx.cachedBootstrap={user:{id:'owner'},serverDate:'2026-11-09',accounts:[],categories:[],transactions:[]};
 s.cache.set('workspace-meta:owner',{format:2,revision:'old-revision',configRevision:'old-revision',serverDate:'2026-11-09',language:'en-US',reportDate:''});
 s.ctx.paymentRulesDraft=[{payment_method:'Old Card'}];s.ctx.paymentRulesDraftRevision='payment-old';
 await s.ctx.loadWorkspace(true);
 assert.equal(s.ctx.paymentRulesDraft[0].payment_method,'Cloud Card');assert.equal(s.ctx.paymentRulesDraftRevision,'payment-new');
 s.ctx.paymentRulesDraft=[{payment_method:'Local Card',purpose:'edited'}];s.ctx.paymentRulesDraftDirty=true;s.ctx.paymentRulesDraftRevision='payment-new';
 s.ctx.syncPaymentRulesDraftFromWorkspace({preferences:{paymentRules:[{payment_method:'Other Device'}],paymentRevision:'payment-later'}});
 assert.equal(s.ctx.paymentRulesDraft[0].payment_method,'Local Card');assert.equal(s.ctx.paymentRulesConflict,true);

 // A matching IndexedDB revision uses one lightweight validator request and
 // skips the full D1 workspace snapshot, including on a forced refresh.
 s=setup(path=>{throw new Error('unchanged cache must not download the workspace')});
 s.ctx.workspace={revision:'fixture-revision',pointCalendars:{},transactions:[],cash:[]};s.ctx.workspaceOwner='owner';
 s.ctx.cachedBootstrap={user:{id:'owner'},serverDate:'2026-11-09',accounts:[],categories:[],transactions:[]};
 s.cache.set('workspace-meta:owner',{format:2,revision:'fixture-revision',configRevision:'fixture-revision',serverDate:'2026-11-09',language:'en-US',reportDate:''});
 await s.ctx.loadWorkspace(true);
 assert.deepEqual(s.calls,['/api/workspace/revision']);assert.equal(s.ctx.workspaceError,'');

 // A changed revision always falls through to a full snapshot refresh.
 s=setup(path=>payload(88));
 s.ctx.workspace={revision:'old-revision',transactions:[],cash:[]};s.ctx.workspaceOwner='owner';
 s.ctx.cachedBootstrap={user:{id:'owner'},serverDate:'2026-11-09',accounts:[],categories:[],transactions:[]};
 s.cache.set('workspace-meta:owner',{format:2,revision:'old-revision',configRevision:'old-revision',serverDate:'2026-11-09',language:'en-US',reportDate:''});
 await s.ctx.loadWorkspace(true);
 assert.equal(s.calls.filter(x=>x==='/api/workspace/revision').length,1);
 assert.equal(s.calls.filter(x=>x.startsWith('/api/workspace?')).length,1);
 assert.equal(s.ctx.workspace.transactions[0].id,88);

 // The regional day boundary follows the cached account region, not UTC.
 s=setup(path=>{throw new Error('same local day must keep the cached workspace')});
 s.ctx.workspace={revision:'fixture-revision',pointCalendars:{},preferences:{timeZone:'America/Los_Angeles'},transactions:[],cash:[]};s.ctx.workspaceOwner='owner';
 s.ctx.cachedBootstrap={user:{id:'owner'},timeZone:'America/Los_Angeles',serverDate:'2026-11-09',accounts:[],categories:[],transactions:[]};
 s.cache.set('workspace-meta:owner',{format:2,revision:'fixture-revision',configRevision:'fixture-revision',serverDate:'2026-11-09',language:'en-US',reportDate:''});
 s.ctx.api=async(...args)=>{s.calls.push(args[0]);if(args[0]==='/api/workspace/revision')return {revision:'fixture-revision',configRevision:'fixture-revision',serverTime:'2026-11-10T02:00:00Z'};throw new Error('same local day must keep the cached workspace')};
 await s.ctx.loadWorkspace(true);assert.deepEqual(s.calls,['/api/workspace/revision']);

 // Once that same region crosses midnight, force a full snapshot refresh.
 s=setup(path=>payload(91),['fixture-revision']);
 s.ctx.workspace={revision:'fixture-revision',preferences:{timeZone:'America/Los_Angeles'},transactions:[],cash:[]};s.ctx.workspaceOwner='owner';
 s.ctx.cachedBootstrap={user:{id:'owner'},timeZone:'America/Los_Angeles',serverDate:'2026-11-09',accounts:[],categories:[],transactions:[]};
 s.cache.set('workspace-meta:owner',{format:2,revision:'fixture-revision',configRevision:'fixture-revision',serverDate:'2026-11-09',language:'en-US',reportDate:''});
 s.ctx.api=async(...args)=>{s.calls.push(args[0]);if(args[0]==='/api/workspace/revision')return {revision:'fixture-revision',configRevision:'fixture-revision',serverTime:'2026-11-10T08:00:00Z'};return payload(91)};
 await s.ctx.loadWorkspace(true);assert.equal(s.calls.filter(x=>x.startsWith('/api/workspace?')).length,1);
 assert.equal(s.ctx.workspace.transactions[0].id,91);

 // A phone that starts from an older cached reward list adopts the fresh
 // cloud rules while the user has not edited the draft, but never overwrites
 // a draft that the user has already changed.
 s=setup(()=>({revision:'fresh-revision',transactions:[],cash:[],pointCalendars:{},preferences:{
   pointRewardRules:[{rule_id:'one'},{rule_id:'two'}],deleteLinkedPointRewards:false,
 },bootstrap:{user:{id:'owner'},serverDate:'2026-11-09',transactions:[],accounts:[],categories:[]}}),['fresh-revision']);
 s.ctx.selectedPage='more';s.ctx.moreTab='points';
 s.ctx.workspace={revision:'cached-revision',transactions:[],cash:[],pointCalendars:{},preferences:{
   pointRewardRules:[{rule_id:'old'}],deleteLinkedPointRewards:true,
 }};s.ctx.workspaceOwner='owner';
 s.ctx.cachedBootstrap={user:{id:'owner'},serverDate:'2026-11-09',accounts:[],categories:[],transactions:[]};
 s.cache.set('workspace-meta:owner',{format:2,revision:'cached-revision',configRevision:'cached-revision',serverDate:'2026-11-09',language:'en-US',reportDate:''});
 s.ctx.pointRewardsDraft=[{rule_id:'old'}];
 await s.ctx.loadWorkspace(true);
 assert.deepEqual(s.ctx.pointRewardsDraft.map(rule=>rule.rule_id),['one','two']);
 assert.equal(s.ctx.deleteLinkedPointRewardsDraft,false);
 s.ctx.pointRewardsDraft=[{rule_id:'user-edit'}];s.ctx.pointRewardsDraftDirty=true;
 s.ctx.syncPointRewardsDraftFromWorkspace({preferences:{pointRewardRules:[{rule_id:'cloud'}]}});
 assert.deepEqual(s.ctx.pointRewardsDraft.map(rule=>rule.rule_id),['user-edit']);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run([shutil.which("node"), "-e", script],
                                cwd=Path(__file__).resolve().parents[3],
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dialog_backdrop_requires_press_and_release_outside(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const app=fs.readFileSync('cloudflare-full/public/app.js','utf8');
const endMarker='window.setupDialogBackdropDismiss=setupDialogBackdropDismiss;';
const end=app.indexOf(endMarker)+endMarker.length;
const source=app.slice(app.indexOf('function setupDialogBackdropDismiss('),end);
const listeners={};let dismissCount=0;
const dialog={dataset:{},open:true,attrs:{},setAttribute:(k,v)=>dialog.attrs[k]=v,
 getBoundingClientRect:()=>({left:50,top:50,right:250,bottom:250}),
 addEventListener:(name,fn)=>{listeners[name]=fn},close:()=>{dialog.open=false;dialog.closeCount=(dialog.closeCount||0)+1}};
const ctx={window:{},document:{querySelectorAll:()=>[]}};vm.createContext(ctx);vm.runInContext(source,ctx);ctx.dialog=dialog;
vm.runInContext('setupDialogBackdropDismiss(dialog,()=>{dismissCount++})',ctx);ctx.dismissCount=0;
const event=(target,x,y)=>({pointerId:1,pointerType:'mouse',button:0,isPrimary:true,target,clientX:x,clientY:y});
const inside={};
listeners.pointerdown(event(inside,100,100));listeners.pointerup(event(dialog,350,350));
assert.equal(ctx.dismissCount,0,'dragging from inside to the backdrop must keep the dialog open');
listeners.pointerdown(event(dialog,100,100));listeners.pointerup(event(dialog,105,105));
assert.equal(ctx.dismissCount,0,'clicking blank space inside the dialog box must keep it open');
listeners.pointerdown(event(dialog,20,20));listeners.pointerup(event(dialog,22,21));
assert.equal(ctx.dismissCount,1,'a complete outside click must dismiss the dialog');
assert.equal(dialog.attrs.closedby,'closerequest','native light-dismiss must not bypass the pointer check');
const defaultListeners={};const defaultDialog={dataset:{},open:true,setAttribute(){},addEventListener:(name,fn)=>{defaultListeners[name]=fn},close(){this.open=false}};
ctx.defaultDialog=defaultDialog;vm.runInContext('setupDialogBackdropDismiss(defaultDialog)',ctx);
const outside={pointerId:2,pointerType:'mouse',button:0,isPrimary:true,target:defaultDialog,clientX:0,clientY:0};
defaultListeners.pointerdown(outside);defaultListeners.pointerup({...outside,pointerId:2});
assert.equal(defaultDialog.open,false,'a full outside click still closes ordinary dialogs');
'''
        result = subprocess.run([shutil.which("node"), "-e", script],
                                cwd=Path(__file__).resolve().parents[3],
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_point_calendar_submit_returns_after_queue_and_refreshes_after_direct_completion(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const mobile=fs.readFileSync('cloudflare-full/public/mobile.js','utf8');
const start=mobile.indexOf('async function submitPointCalendarChange('),end=mobile.indexOf('function pointRewardsPageHtml(',start);
const ctx={pointCalendarData:{key:'old'},pointCalendarErrorKey:'',loadCalls:0,calendarCalls:0,toasts:[],
 runAction:async()=>({queued:true}),loadWorkspace:async()=>{ctx.loadCalls++},currentPointCalendarKey:()=> '8|2026-11',
 loadPointCalendar:async()=>{ctx.calendarCalls++},showToast:value=>ctx.toasts.push(value),
 m:(zh,ja,en)=>en};
vm.createContext(ctx);vm.runInContext(mobile.slice(start,end),ctx);
(async()=>{
 let result=await ctx.submitPointCalendarChange('point_calendar_set',8,'2026-11-04','430');
 assert.equal(result.queued,true);assert.equal(ctx.loadCalls,0,'queued saves must not hold the dialog on a cloud refresh');
 assert.equal(ctx.calendarCalls,0);assert.equal(ctx.toasts.length,0);
 ctx.runAction=async()=>({saved:true});
 result=await ctx.submitPointCalendarChange('point_calendar_set',8,'2026-11-04','430');
 assert.equal(result.saved,true);assert.equal(ctx.loadCalls,1);assert.equal(ctx.calendarCalls,1);assert.equal(ctx.toasts.length,1);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
        result = subprocess.run([shutil.which("node"), "-e", script],
                                cwd=Path(__file__).resolve().parents[3],
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
