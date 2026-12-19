import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { EventEmitter } from 'node:events';
const ROOT=process.env.SOURCE_ROOT || path.join(import.meta.dirname,'patched');
const flush=()=>new Promise(r=>setImmediate(r));
async function harness(t,{release='silent'}={}) {
 let accept,notice,seq=0,connections=0;
 const calls=[],unsubs=[],creations=[],deferredMethods=new Set(),timers=new Set(),threads=new Set();
 function creationResult(method,params){const id=method==='thread/resume'?params.threadId:'thread-'+ ++seq;threads.add(id);return method==='review/start'?{reviewThreadId:id}:{thread:{id}};}
 const app={closed:false,setNotificationHandler(fn){notice=fn;},async close(){this.closed=true;},request(method,params){
  calls.push({method,params});
  if(method==='thread/unsubscribe')return new Promise((resolve,reject)=>{const item={id:params.threadId,resolve:result=>{if(['unsubscribed','notSubscribed','notLoaded'].includes(result?.status))threads.delete(params.threadId);resolve(result);},reject};unsubs.push(item);if(release==='success')item.resolve({status:'unsubscribed'});if(release==='error')reject(Error('synthetic unsubscribe failure'));});
  if(['thread/start','thread/fork','thread/resume','review/start'].includes(method)){
   if(deferredMethods.delete(method))return new Promise((resolve,reject)=>creations.push({method,params,resolve:result=>resolve(result===undefined?creationResult(method,params):result),reject}));
   return Promise.resolve(creationResult(method,params));
  }
  if(method==='turn/start')return Promise.resolve({turn:{id:'turn-1'}});
  if(method==='thread/read')return Promise.resolve({thread:{id:params.threadId}});
  return Promise.resolve({});
 }};
 let source=fs.readFileSync(path.join(ROOT,'plugins/codex/scripts/app-server-broker.mjs'),'utf8').replace(/^import .*;\n/gm,'');
 source=source.replace('  appClient.setNotificationHandler(routeNotification);','  globalThis.releaseForTest = requestThreadUnsubscribe;\n  appClient.setNotificationHandler(routeNotification);');
 const context=vm.createContext({fs,path,process:{argv:['node','broker','serve','--endpoint','unix:fixture'],cwd:()=>'/fixture',stderr:{write(){}},on(){},exit(){throw Error('unexpected exit');}},parseArgs:()=>({options:{endpoint:'unix:fixture'}}),parseBrokerEndpoint:()=>({path:'fixture',kind:'unix'}),CodexAppServerClient:{connect:async()=>{connections++;return app;}},BROKER_BUSY_RPC_CODE:-32001,net:{createServer:fn=>{accept=fn;return {listen(){},close(fn){fn();}};}},setTimeout:(fn,ms)=>{const timer=setTimeout(()=>{timers.delete(timer);fn();},ms);timers.add(timer);return timer;},clearTimeout:timer=>{timers.delete(timer);clearTimeout(timer);}});
 vm.runInContext(source,context);await flush();
 t.after(()=>{for(const timer of timers)clearTimeout(timer);});
 const clients=[];
 function client(){const socket=new EventEmitter();socket.destroyed=false;socket.setEncoding=()=>{};let id=0;const pending=new Map(),messages=[];socket.write=line=>{const m=JSON.parse(line);messages.push(m);if(pending.has(m.id)){const p=pending.get(m.id);pending.delete(m.id);m.error?p.reject(Object.assign(Error(m.error.message),m.error)):p.resolve(m.result);}};socket.end=socket.destroy=()=>{socket.destroyed=true;socket.emit('close');};accept(socket);const c={socket,messages,request(method,params={}){const n=++id;return new Promise((resolve,reject)=>{pending.set(n,{resolve,reject});socket.emit('data',JSON.stringify({id:n,method,params})+'\n');});},close(){socket.destroy();}};clients.push(c);return c;}
 return {release:context.releaseForTest,client,calls,unsubs,creations,deferNext:method=>deferredMethods.add(method),threads,connections:()=>connections,notice:m=>notice(m),settle:async()=>{await flush();await flush();}};
}
async function debt(t,options){const h=await harness(t,options),a=h.client(),b=h.client();const id=(await a.request('thread/start')).thread.id;a.close();await h.settle();return {h,b,id};}
function held(p){return assert.rejects(p,e=>e.code===-32002&&/release.*unconfirmed/i.test(e.message));}
test('hung release rejects independent admissions on repeated cycles before upstream',async t=>{const {h,b,id}=await debt(t);for(let n=0;n<10;n++)for(const [m,p]of [['thread/start',{}],['thread/fork',{threadId:id}],['thread/resume',{threadId:'other'}],['review/start',{threadId:id}],['turn/start',{threadId:'other'}],['future/resource/start',{}]])await held(b.request(m,p));assert.equal(h.calls.filter(x=>x.method==='thread/start').length,1);assert.equal(h.unsubs.length,1);assert.equal(h.connections(),1);assert.deepEqual([...h.threads],[id]);});
test('readback, interrupt and explicit cleanup remain usable during release hold',async t=>{const {h,b,id}=await debt(t);assert.equal((await b.request('thread/read',{threadId:id,includeTurns:false})).thread.id,id);await b.request('thread/list',{limit:20});await b.request('turn/interrupt',{threadId:id,turnId:'turn-1'});const cleanup=b.request('thread/unsubscribe',{threadId:'not-owned'});await h.settle();assert.equal(h.unsubs.length,2);h.unsubs[1].resolve({status:'notLoaded'});await cleanup;await held(b.request('thread/start'));});
test('only the final confirmed release reopens admission',async t=>{const h=await harness(t),a=h.client(),b=h.client();const one=(await a.request('thread/start')).thread.id;const two=(await a.request('thread/start')).thread.id;a.close();await h.settle();await held(b.request('thread/start'));h.unsubs.find(x=>x.id===one).resolve({status:'unsubscribed'});await h.settle();await held(b.request('thread/start'));h.unsubs.find(x=>x.id===two).resolve({status:'notLoaded'});await h.settle();await b.request('thread/start');assert.equal(h.calls.filter(x=>x.method==='thread/start').length,3);});
test('exhausted retries retain hold and never grow subscriptions',async t=>{const {h,b,id}=await debt(t,{release:'error'});await new Promise(r=>setTimeout(r,2800));assert.equal(h.unsubs.length,4);for(let n=0;n<5;n++)await held(b.request('thread/start'));await new Promise(r=>setTimeout(r,100));assert.equal(h.unsubs.length,4);assert.deepEqual([...h.threads],[id]);});
test('malformed acknowledgement cannot reopen admissions',async t=>{const {h,b}=await debt(t);h.unsubs[0].resolve({status:'unexpected'});await h.settle();await held(b.request('thread/start'));});
test('same socket owned continuation and other shared owner survive unrelated debt',async t=>{const h=await harness(t),a=h.client(),b=h.client(),c=h.client();const shared=(await a.request('thread/start')).thread.id;await b.request('thread/resume',{threadId:shared});const stale=(await c.request('thread/start')).thread.id;c.close();await h.settle();await held(a.request('thread/start'));await a.request('thread/resume',{threadId:shared});await a.request('turn/start',{threadId:shared});h.notice({method:'turn/completed',params:{threadId:shared,turn:{id:'turn-1'}}});a.close();await h.settle();assert.equal(h.unsubs.some(x=>x.id===shared),false);await b.request('turn/start',{threadId:shared});assert(h.threads.has(shared));assert(h.threads.has(stale));});
test('an active foreign stream keeps notifications and completion during a cleanup hold',async t=>{const h=await harness(t),a=h.client(),b=h.client(),c=h.client();const shared=(await a.request('thread/start')).thread.id;const stale=(await c.request('thread/start')).thread.id;await a.request('turn/start',{threadId:shared});c.close();await h.settle();await held(a.request('thread/fork',{threadId:shared}));assert.equal((await b.request('thread/read',{threadId:shared,includeTurns:false})).thread.id,shared);await b.request('turn/interrupt',{threadId:shared,turnId:'turn-1'});h.notice({method:'turn/completed',params:{threadId:shared,turn:{id:'turn-1',status:'completed'}}});assert.equal(a.messages.filter(x=>x.method==='turn/completed').length,1);assert.equal(b.messages.filter(x=>x.method==='turn/completed').length,0);await held(b.request('thread/start'));assert(h.threads.has(stale));});
test('successful repeated release cycles admit subsequent work without debt',async t=>{const h=await harness(t,{release:'success'});for(let n=0;n<8;n++){const a=h.client();await a.request('thread/start');a.close();await h.settle();}assert.equal(h.calls.filter(x=>x.method==='thread/start').length,8);assert.equal(h.unsubs.length,8);assert.equal(h.threads.size,0);});
test('debt arising after initial admission is checked again before forwarding',async t=>{const h=await harness(t),a=h.client(),b=h.client();const id=(await a.request('thread/start')).thread.id;const pending=b.request('thread/start');await Promise.resolve();a.close();await held(pending);assert.equal(h.calls.filter(x=>x.method==='thread/start').length,1);assert.deepEqual([...h.threads],[id]);});
test('close during explicit release is idempotent and acknowledgement reopens admission',async t=>{const h=await harness(t),a=h.client(),b=h.client();const id=(await a.request('thread/start')).thread.id;const explicit=a.request('thread/unsubscribe',{threadId:id});await h.settle();a.close();await h.settle();h.unsubs[0].resolve({status:'unsubscribed'});await h.settle();void explicit;await b.request('thread/start');assert.equal(h.unsubs.length,1);/* The owner was already removed, so close must not enqueue duplicate cleanup. */});
test('explicit failed unsubscribe restores owner but retains debt until confirmed retry',async t=>{const h=await harness(t),a=h.client(),b=h.client();const id=(await a.request('thread/start')).thread.id;const failed=a.request('thread/unsubscribe',{threadId:id});await h.settle();h.unsubs[0].reject(Error('explicit failed'));await assert.rejects(failed,/explicit failed/);await held(b.request('thread/start'));await a.request('thread/resume',{threadId:id});await a.request('turn/start',{threadId:id});h.notice({method:'turn/completed',params:{threadId:id,turn:{id:'turn-1'}}});const retry=a.request('thread/unsubscribe',{threadId:id});await h.settle();h.unsubs[1].resolve({status:'unsubscribed'});await retry;await b.request('thread/start');});
test('latest queued generation retains debt after an earlier valid acknowledgement',async t=>{const {h,b,id}=await debt(t);const latest=h.release(id);h.unsubs[0].resolve({status:'unsubscribed'});await h.settle();assert.equal(h.unsubs.length,2);await held(b.request('thread/start'));h.unsubs[1].resolve({status:'notSubscribed'});await latest;await b.request('thread/start');});
test('latest failed queued generation retains debt after an older valid response',async t=>{const {h,b,id}=await debt(t);const latest=h.release(id);h.unsubs[0].resolve({status:'unsubscribed'});await h.settle();h.unsubs[1].reject(Error('later release failed'));await latest;await h.settle();await held(b.request('thread/start'));});
test('request disconnected during admission yield is never forwarded',async t=>{const h=await harness(t),a=h.client();const pending=a.request('thread/start');await Promise.resolve();a.close();await h.settle();assert.equal(h.calls.some(x=>x.method==='thread/start'),false);void pending;});

// A creation accepted upstream remains a capacity obligation after its socket
// disappears. These tests delay the actual upstream response, beyond admission.
const creationMethods=['thread/start','thread/fork','thread/resume','review/start'];
async function pendingCreation(t,method){
 const h=await harness(t),a=h.client(),b=h.client();
 h.deferNext(method);
 const result=a.request(method,{threadId:'existing'});void result;
 await h.settle();assert.equal(h.creations.length,1);
 return {h,a,b,pending:h.creations[0]};
}
for(const method of creationMethods)test(`detached pending ${method} holds admission through late result and final ACK`,async t=>{
 const {h,a,b,pending}=await pendingCreation(t,method);a.close();await h.settle();
 // Known provisional IDs may be released before the pending creation settles.
 for(const item of [...h.unsubs])item.resolve({status:'unsubscribed'});
 await h.settle();
 for(let n=0;n<4;n++)await held(b.request('thread/start'));
 assert.equal(h.calls.filter(x=>x.method==='thread/start').length,method==='thread/start'?1:0);
 assert.equal((await b.request('thread/read',{threadId:'existing',includeTurns:false})).thread.id,'existing');
 await b.request('turn/interrupt',{threadId:'existing',turnId:'turn-1'});
 pending.resolve();await h.settle();
 const latest=h.unsubs.at(-1);assert(latest);
 await held(b.request('thread/start'));
 latest.resolve({status:'notLoaded'});await h.settle();
 const next=await b.request('thread/start');assert(next.thread.id);assert.equal(h.connections(),1);
});
for(const method of creationMethods)test(`confirmed upstream ${method} protocol failure settles detached creation`,async t=>{
 const {h,a,b,pending}=await pendingCreation(t,method);a.close();await h.settle();
 for(const item of h.unsubs)item.resolve({status:'notSubscribed'});await h.settle();
 pending.reject(Object.assign(Error('invalid request'),{rpcCode:-32602,data:{code:-32602,message:'invalid request'}}));
 await h.settle();assert((await b.request('thread/start')).thread.id);
});
for(const disconnected of [true,false])test(`unknown creation transport failure retains hold; disconnected=${disconnected}`,async t=>{
 const h=await harness(t),a=h.client(),b=h.client();h.deferNext('thread/start');
 const outcome=a.request('thread/start').then(()=>null,error=>error);await h.settle();
 if(disconnected)a.close();h.creations[0].reject(Object.assign(Error('transport outcome unknown'),{code:'ECONNRESET'}));await h.settle();
 if(!disconnected)assert.match((await outcome).message,/transport outcome unknown/);
 for(let n=0;n<5;n++)await held(b.request('thread/start'));assert.equal(h.calls.length,1);assert.equal(h.connections(),1);
});
for(const result of [{},{thread:{id:42}}])test(`malformed creation success retains uncertainty: ${JSON.stringify(result)}`,async t=>{
 const {h,a,b,pending}=await pendingCreation(t,'thread/start');a.close();pending.resolve(result);await h.settle();
 await held(b.request('thread/start'));assert.equal(h.calls.length,1);assert.equal(h.unsubs.length,0);
});
test('socket error holds an outstanding creation even without a close event',async t=>{
 const {h,a,b,pending}=await pendingCreation(t,'thread/start');a.socket.emit('error',Error('synthetic disconnect'));await h.settle();
 await held(b.request('thread/start'));pending.resolve();await h.settle();await held(b.request('thread/start'));
 h.unsubs[0].resolve({status:'unsubscribed'});await h.settle();assert((await b.request('thread/start')).thread.id);
});
test('pending shared resume preserves the other owner and its completed result',async t=>{
 const h=await harness(t),a=h.client(),b=h.client(),c=h.client();const id=(await a.request('thread/start')).thread.id;
 await b.request('thread/resume',{threadId:id});h.deferNext('thread/resume');void a.request('thread/resume',{threadId:id});await h.settle();a.close();await h.settle();
 await held(c.request('thread/start'));await b.request('turn/start',{threadId:id});
 h.notice({method:'turn/completed',params:{threadId:id,turn:{id:'turn-1',status:'completed'}}});
 assert.equal(b.messages.filter(x=>x.method==='turn/completed').length,1);
 h.creations[0].resolve();await h.settle();assert.equal(h.unsubs.length,0);assert(h.threads.has(id));
 assert((await c.request('thread/start')).thread.id);
});
test('late fork cleanup never releases its shared parent owner',async t=>{
 const h=await harness(t),a=h.client(),b=h.client(),c=h.client();const id=(await a.request('thread/start')).thread.id;await b.request('thread/resume',{threadId:id});
 h.deferNext('thread/fork');void a.request('thread/fork',{threadId:id});await h.settle();a.close();await h.settle();await held(c.request('thread/start'));
 h.creations[0].resolve();await h.settle();assert.equal(h.unsubs.length,1);assert.notEqual(h.unsubs[0].id,id);
 await b.request('turn/start',{threadId:id});h.notice({method:'turn/completed',params:{threadId:id,turn:{id:'turn-1'}}});
 h.unsubs[0].resolve({status:'unsubscribed'});await h.settle();assert(h.threads.has(id));assert((await c.request('thread/start')).thread.id);
});
test('connected pending creation retains ordinary BROKER_BUSY behavior',async t=>{
 const {h,a,b,pending}=await pendingCreation(t,'thread/start');await assert.rejects(b.request('thread/start'),e=>e.code===-32001);
 pending.resolve();await h.settle();assert((await b.request('thread/start')).thread.id);a.close();
});
test('repeated detached creation cycles remain bounded and recover only after ACK',async t=>{
 const h=await harness(t),b=h.client();for(let n=0;n<5;n++){
  const a=h.client();h.deferNext('thread/start');void a.request('thread/start');await h.settle();a.close();await h.settle();
  await held(b.request('thread/start'));assert.equal(h.creations.length,n+1);
  h.creations[n].resolve();await h.settle();await held(b.request('thread/start'));
  h.unsubs[n].resolve({status:'unsubscribed'});await h.settle();assert.equal(h.threads.size,0);
 }
 assert.equal(h.calls.filter(x=>x.method==='thread/start').length,5);assert.equal(h.unsubs.length,5);assert.equal(h.connections(),1);
 assert((await b.request('thread/start')).thread.id);
});
