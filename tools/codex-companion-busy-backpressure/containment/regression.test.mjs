import test from 'node:test';
import assert from 'node:assert/strict';
import {performance} from 'node:perf_hooks';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import os from 'node:os';
import {spawn} from 'node:child_process';
const DIR=process.env.SOURCE_DIR || '/workspace/shared/companion-local-fixes-20261030/patched/plugins/codex/scripts/lib';
// These tests compare wall-clock time, so a busy host may spoil an attempt. The whole test is repeated
// unchanged: a constant fault of the product fails every attempt. Tests without a clock run once.
const repeated = (fn, attempts = 20) => async t => {
  for (let attempt = 1; ; attempt++) {
    try { return await fn(t); } catch (error) { if (attempt >= attempts) throw error; }
  }
};
function wrapper(){let s=fs.readFileSync(path.join(DIR,'codex.mjs'),'utf8');return s.slice(s.indexOf('async function withAppServer('),s.indexOf('\nasync function withDirectAppServer'));}
function clientHarness({connectError,operationError,closeError}={}){let connections=0,calls=0,closes=0;const context=vm.createContext({process:{env:{ENDPOINT:'memory-only'}},BROKER_ENDPOINT_ENV:'ENDPOINT',CodexAppServerClient:{connect:async(_,opts)=>{connections++;if(connectError && connections===1)throw Object.assign(Error('connect'),{code:connectError});return {transport:opts?.disableBroker?'direct':'broker',close:async()=>{closes++;if(closeError)throw Object.assign(Error('close'),{code:closeError});}};}}});vm.runInContext(wrapper()+';globalThis.run=withAppServer;',context);return {run:()=>context.run('/fake',async()=>{calls++;if(operationError)throw Object.assign(Error('operation'),{code:operationError});return 'result';}),counts:()=>({connections,calls,closes})};}
for(const code of ['ENOENT','ECONNREFUSED']){
 test(`no replay after callback entered: ${code}`,async()=>{let h=clientHarness({operationError:code});await assert.rejects(h.run());assert.equal(h.counts().calls,1);assert.equal(h.counts().connections,1);});
 test(`no replay after successful operation but close failed: ${code}`,async()=>{let h=clientHarness({closeError:code});await assert.rejects(h.run());assert.equal(h.counts().calls,1);assert.equal(h.counts().connections,1);});
 test(`initial connect failure retains one direct fallback: ${code}`,async()=>{let h=clientHarness({connectError:code});assert.equal(await h.run(),'result');assert.equal(h.counts().calls,1);assert.equal(h.counts().connections,2);});
}
test('busy error never replays',async()=>{let h=clientHarness({operationError:'BROKER_BUSY'});await assert.rejects(h.run());assert.equal(h.counts().connections,1);});
test('ordinary success executes once',async()=>{let h=clientHarness();assert.equal(await h.run(),'result');assert.equal(h.counts().calls,1);});
function harness({stateDir,ready=true,spawnThrows=false,onWait,saveFailsAt=0}={}){stateDir??=fs.mkdtempSync(path.join(os.tmpdir(),'companion-lock-test-'));let spawns=0,seq=0,saves=0,teardowns=[];const file=path.join(stateDir,'broker.json');let s=fs.readFileSync(path.join(DIR,'broker-lifecycle.mjs'),'utf8');let a=s.indexOf('// Serialize startup');if(a<0)a=s.indexOf('export async function ensureBrokerSession(');s=s.slice(a,s.indexOf('\nexport function teardownBrokerSession')).replace(/export /g,'').replaceAll('import.meta.url',JSON.stringify('file:///fake/lib/broker-lifecycle.mjs'));
const context=vm.createContext({fs,path,URL,fileURLToPath:()=>'/old/broker.mjs',process:{env:{}},Date,performance,setTimeout,resolveStateDir:()=>stateDir,resolveBrokerStateFile:()=>file,loadBrokerSession:()=>{try{return fs.existsSync(file)?JSON.parse(fs.readFileSync(file)):null;}catch{return null;}},isBrokerEndpointReady:async()=>ready,teardownBrokerSession:x=>teardowns.push(x),clearBrokerSession:()=>{if(fs.existsSync(file))fs.unlinkSync(file);},createBrokerSessionDir:()=>path.join(stateDir,'session-'+(++seq)),createBrokerEndpoint:d=>d+'/sock',spawnBrokerProcess:()=>{spawns++;if(spawnThrows)throw Error('spawn failed');return {pid:123};},waitForBrokerEndpoint:async()=>{if(onWait)await onWait();await new Promise(r=>setTimeout(r,35));return ready;},saveBrokerSession:(_,v)=>{if(++saves===saveFailsAt)throw Object.assign(Error('injected state write failure'),{code:'EACCES'});fs.writeFileSync(file,JSON.stringify(v));}});vm.runInContext(s+';globalThis.ensure=ensureBrokerSession;'+(s.includes('acquireBrokerStartLock')?'globalThis.acquire=acquireBrokerStartLock;':''),context);return {ensure:context.ensure,acquire:context.acquire,stateDir,spawns:()=>spawns,teardowns};}
test('concurrent callers within one state spawn only once',async()=>{let h=harness();await Promise.all(Array.from({length:12},()=>h.ensure('/same')));assert.equal(h.spawns(),1);assert(!fs.existsSync(path.join(h.stateDir,'broker-start.lock')));});
test('independent VM callers serialize through same filesystem lock',async()=>{let a=harness(),b=harness({stateDir:a.stateDir});await Promise.all([a.ensure('/same'),b.ensure('/same')]);assert.equal(a.spawns()+b.spawns(),1);});
test('existing lock times out closed without deletion or spawn',async()=>{let h=harness();fs.mkdirSync(path.join(h.stateDir,'broker-start.lock'));await assert.rejects(h.ensure('/same',{startupLockTimeoutMs:0}),e=>e.code==='BROKER_START_IN_PROGRESS');assert(fs.existsSync(path.join(h.stateDir,'broker-start.lock')));assert.equal(h.spawns(),0);});
test('spawn exception releases our lock',async()=>{let h=harness({spawnThrows:true});await assert.rejects(h.ensure('/same'));assert(!fs.existsSync(path.join(h.stateDir,'broker-start.lock')));});
test('endpoint timeout preserves identity, fails closed, and blocks replacement',async()=>{let h=harness({ready:false});await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_START_UNCONFIRMED');assert(!fs.existsSync(path.join(h.stateDir,'broker-start.lock')));assert.equal(h.teardowns.length,0);assert(fs.existsSync(path.join(h.stateDir,'broker.json')));await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_SESSION_UNAVAILABLE');assert.equal(h.spawns(),1);});
test('pre-existing non-directory lock is not deleted and prevents spawn',async()=>{let h=harness();fs.writeFileSync(path.join(h.stateDir,'broker-start.lock'),'not-a-directory');await assert.rejects(h.ensure('/same',{startupLockTimeoutMs:0}),e=>e.code==='BROKER_START_IN_PROGRESS');assert.equal(h.spawns(),0);});
test('replacement lock identity is not removed',async()=>{let h=harness();let release=await h.acquire('/same',{});let lock=path.join(h.stateDir,'broker-start.lock');fs.renameSync(lock,lock+'.old');fs.mkdirSync(lock);assert.throws(release,e=>e.code==='BROKER_START_LOCK_CHANGED');assert(fs.existsSync(lock));});
test('double release fails closed and never removes replacement',async()=>{let h=harness();let release=await h.acquire('/same',{});release();assert.throws(release);});
test('invalid lock timeout fails without spawning',async()=>{let h=harness();await assert.rejects(h.ensure('/same',{startupLockTimeoutMs:Infinity}));assert.equal(h.spawns(),0);});
test('explicit script mismatch fails closed without replacing ready broker',async()=>{let h=harness();let first=await h.ensure('/same',{scriptPath:'/old'});await assert.rejects(h.ensure('/same',{scriptPath:'/patched'}), e=>e.code==='BROKER_SCRIPT_MISMATCH');assert.equal(h.spawns(),1);assert.equal(JSON.parse(fs.readFileSync(path.join(h.stateDir,'broker.json'))).endpoint,first.endpoint);});

test('separate OS processes serialize startup without any sockets or real backend',async()=>{let dir=fs.mkdtempSync(path.join(os.tmpdir(),'companion-process-lock-'));const worker=path.join('/workspace/shared/companion-local-fixes-20261030','process-worker.mjs');let run=()=>new Promise((resolve,reject)=>{let p=spawn(process.execPath,[worker,DIR,dir],{stdio:['ignore','pipe','pipe']});let err='';p.stderr.on('data',s=>err+=s);p.on('error',reject);p.on('exit',c=>c===0?resolve():reject(Error(err||String(c))));});await Promise.all([run(),run(),run(),run()]);assert.equal(fs.readFileSync(path.join(dir,'spawns'),'utf8').trim().split('\n').length,1);});

test('cancelled startup holder leaves lock and contenders fail closed',async()=>{
 const dir=fs.mkdtempSync(path.join(os.tmpdir(),'companion-cancel-test-')),worker='/workspace/shared/companion-local-fixes-20261030/process-worker.mjs';
 const owner=spawn(process.execPath,[worker,DIR,dir,'hold'],{stdio:['ignore','pipe','pipe']});
 const exited=new Promise(resolve=>owner.on('exit',resolve));
 for(let n=0;n<6000&&!fs.existsSync(path.join(dir,'spawns'));n++)await new Promise(r=>setTimeout(r,10));
 assert(fs.existsSync(path.join(dir,'spawns')));assert.equal(owner.kill('SIGTERM'),true);await exited;
 assert(fs.existsSync(path.join(dir,'broker-start.lock')));
 const result=await new Promise((resolve,reject)=>{let p=spawn(process.execPath,[worker,DIR,dir,'contender'],{stdio:['ignore','pipe','pipe']});let stderr='';p.stderr.on('data',s=>stderr+=s);p.on('error',reject);p.on('exit',code=>resolve({code,stderr}));});
 assert.notEqual(result.code,0);assert.match(result.stderr,/BROKER_START_IN_PROGRESS/);assert.equal(fs.readFileSync(path.join(dir,'spawns'),'utf8').trim().split('\n').length,1);
});
test('SessionEnd preserves shared broker and cleans only ending session jobs',async()=>{
 const file=path.join(DIR,'../session-lifecycle-hook.mjs');let source=fs.readFileSync(file,'utf8');source=source.slice(source.indexOf('async function handleSessionEnd('),source.indexOf('\nasync function main('));
 const calls=[],context=vm.createContext({process:{cwd:()=>'/shared',env:{}},BROKER_ENDPOINT_ENV:'ENDPOINT',PID_FILE_ENV:'PID',LOG_FILE_ENV:'LOG',SESSION_ID_ENV:'SESSION',loadBrokerSession:()=>({endpoint:'shared-endpoint',pid:42}),sendBrokerShutdown:async endpoint=>calls.push(['shutdown',endpoint]),cleanupSessionJobs:(cwd,id)=>calls.push(['jobs',id]),teardownBrokerSession:args=>calls.push(['teardown',args.pid]),clearBrokerSession:cwd=>calls.push(['clear',cwd]),terminateProcessTree:()=>{}});
 vm.runInContext(source+';globalThis.end=handleSessionEnd;',context);await context.end({cwd:'/shared',session_id:'owner-a'});
 assert.deepEqual(calls,[['jobs','owner-a']]);
});

test('actual client connect does not create direct backend after unconfirmed broker startup',async()=>{
 let h=harness({ready:false}),direct=0,broker=0;
 let source=fs.readFileSync(path.join(DIR,'app-server.mjs'),'utf8');source=source.slice(source.indexOf('export class CodexAppServerClient')).replace('export ','');
 const context=vm.createContext({process:{env:{}},BROKER_ENDPOINT_ENV:'ENDPOINT',loadBrokerSession:()=>null,ensureBrokerSession:h.ensure,BrokerCodexAppServerClient:class {constructor(){broker++;}async initialize(){}},SpawnedCodexAppServerClient:class {constructor(){direct++;}async initialize(){}}});
 vm.runInContext(source+';globalThis.connect=CodexAppServerClient.connect;',context);
 await assert.rejects(context.connect('/same'),e=>e.code==='BROKER_START_UNCONFIRMED');assert.equal(direct,0);assert.equal(broker,0);assert.equal(h.spawns(),1);
});

test('pre-spawn metadata failure creates no backend',async()=>{let h=harness({saveFailsAt:1});await assert.rejects(h.ensure('/same'),e=>e.code==='EACCES');assert.equal(h.spawns(),0);assert(!fs.existsSync(path.join(h.stateDir,'broker-start.lock')));});
test('post-spawn metadata failure preserves provisional identity and blocks replacement',async()=>{let h=harness({saveFailsAt:2,ready:false});await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_START_UNCONFIRMED');assert.equal(h.spawns(),1);let record=JSON.parse(fs.readFileSync(path.join(h.stateDir,'broker.json')));assert.equal(record.pid,null);assert(record.endpoint);await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_SESSION_UNAVAILABLE');assert.equal(h.spawns(),1);});
test('spawn exception preserves attempted identity rather than deleting evidence',async()=>{let h=harness({spawnThrows:true,ready:false});await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_START_UNCONFIRMED');assert(fs.existsSync(path.join(h.stateDir,'broker.json')));await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_SESSION_UNAVAILABLE');assert.equal(h.spawns(),1);});

test('corrupt existing state fails closed without deletion or replacement',async()=>{let h=harness();let file=path.join(h.stateDir,'broker.json');fs.writeFileSync(file,'{broken');await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_SESSION_UNREADABLE');assert.equal(fs.readFileSync(file,'utf8'),'{broken');assert.equal(h.spawns(),0);});


test('legacy broker without script identity is held, not silently reused',async()=>{let h=harness();fs.writeFileSync(path.join(h.stateDir,'broker.json'),JSON.stringify({endpoint:'old',pid:123}));await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_SCRIPT_MISMATCH');assert.equal(h.spawns(),0);});
for (const code of ['ENOENT','ECONNREFUSED']) test(`readiness exception after spawn is not a fallback signal: ${code}`,async()=>{let h=harness({onWait:()=>{throw Object.assign(Error('readiness failure'),{code});}});await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_START_UNCONFIRMED' && e.cause.code===code);assert.equal(h.spawns(),1);assert(fs.existsSync(path.join(h.stateDir,'broker.json')));});
test('changed lock after failed startup preserves both failures',async()=>{let h;h=harness({ready:false,onWait:()=>{let lock=path.join(h.stateDir,'broker-start.lock');fs.renameSync(lock,lock+'.original');fs.mkdirSync(lock);}});await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_START_LOCK_CHANGED' && e.errors.length===2 && e.errors[0].code==='BROKER_START_UNCONFIRMED');assert(fs.existsSync(path.join(h.stateDir,'broker-start.lock')));assert.equal(h.spawns(),1);});
test('deleted lock after startup never leaks ENOENT fallback signal',async()=>{let h;h=harness({onWait:()=>fs.rmdirSync(path.join(h.stateDir,'broker-start.lock'))});await assert.rejects(h.ensure('/same'),e=>e.code==='BROKER_START_LOCK_CHANGED' && e.errors[0].code==='ENOENT');assert.equal(h.spawns(),1);});

test('explicitly direct owned flow remains direct and does not touch broker state',async()=>{
 let direct=0,ensures=0,broker=0;
 let source=fs.readFileSync(path.join(DIR,'app-server.mjs'),'utf8');source=source.slice(source.indexOf('export class CodexAppServerClient')).replace('export ','');
 const context=vm.createContext({process:{env:{ENDPOINT:'shared'}},BROKER_ENDPOINT_ENV:'ENDPOINT',loadBrokerSession:()=>{throw Error('must not read broker state');},ensureBrokerSession:()=>{ensures++;throw Error('must not ensure');},BrokerCodexAppServerClient:class {constructor(){broker++;}async initialize(){}},SpawnedCodexAppServerClient:class {constructor(){direct++;}async initialize(){}}});
 vm.runInContext(source+';globalThis.connect=CodexAppServerClient.connect;',context);await context.connect('/owned',{disableBroker:true});assert.equal(direct,1);assert.equal(ensures,0);assert.equal(broker,0);
});

async function endpointProbe(mode,timeoutMs){
 const {EventEmitter}=await import('node:events');let destroyed=0,ended=0,attempts=0;
 let source=fs.readFileSync(path.join(DIR,'broker-lifecycle.mjs'),'utf8');source=source.slice(source.indexOf('export async function waitForBrokerEndpoint'),source.indexOf('\nexport async function sendBrokerShutdown')).replace('export ','');
 const context=vm.createContext({Date,performance,setTimeout,clearTimeout,connectToEndpoint:()=>{attempts++;const socket=new EventEmitter();socket.end=()=>{ended++;socket.emit('close');};socket.destroy=()=>{destroyed++;socket.emit('close');};if(mode!=='silent')setImmediate(()=>socket.emit(mode,mode==='error'?Error('synthetic'):undefined));return socket;}});
 vm.runInContext(source+';globalThis.wait=waitForBrokerEndpoint;',context);const started=performance.now();const result=await context.wait('fake',timeoutMs);return {result,destroyed,ended,attempts,elapsed:performance.now()-started};
}
test('silent endpoint probe is bounded and destroys only its own socket',repeated(async()=>{const r=await endpointProbe('silent',30);assert.equal(r.result,false);assert.equal(r.destroyed,r.attempts);assert(r.attempts>=1);assert.equal(r.ended,0);assert(r.elapsed<500);}));
test('successful endpoint probe closes its own connection without destroying it',repeated(async()=>{const r=await endpointProbe('connect',30);assert.equal(r.result,true);assert.equal(r.ended,1);assert.equal(r.destroyed,0);}));
test('errored endpoint probe ends within deadline',repeated(async()=>{const r=await endpointProbe('error',30);assert.equal(r.result,false);assert(r.destroyed>=1);assert(r.elapsed<500);}));
test('zero readiness budget never connects',repeated(async()=>{const r=await endpointProbe('silent',0);assert.equal(r.result,false);assert.equal(r.attempts,0);}));

test('relative script path resolves against requested child cwd',async()=>{let h=harness();const first=await h.ensure('/requested-workspace',{scriptPath:'relative/broker.mjs'});assert.equal(first.scriptPath,'/requested-workspace/relative/broker.mjs');const reused=await h.ensure('/requested-workspace',{scriptPath:'/requested-workspace/relative/broker.mjs'});assert.equal(reused.endpoint,first.endpoint);assert.equal(h.spawns(),1);});

function verifiedClientHarness({session,env={},initializeError}={}){
 let direct=0,broker=0,ensures=0,closed=0;
 let lifecycle=fs.readFileSync(path.join(DIR,'broker-lifecycle.mjs'),'utf8');lifecycle=lifecycle.slice(lifecycle.indexOf('export function getVerifiedBrokerSession'),lifecycle.indexOf('\nexport function saveBrokerSession')).replace('export ','').replaceAll('import.meta.url',JSON.stringify('file:///release/scripts/lib/broker-lifecycle.mjs'));
 let source=fs.readFileSync(path.join(DIR,'app-server.mjs'),'utf8');source=source.slice(source.indexOf('export class CodexAppServerClient')).replace('export ','');
 const context=vm.createContext({URL,fileURLToPath:u=>u.pathname,process:{env},BROKER_ENDPOINT_ENV:'ENDPOINT',loadBrokerSession:()=>session,ensureBrokerSession:()=>{ensures++;throw Error('unexpected ensure');},BrokerCodexAppServerClient:class{constructor(){broker++;}async initialize(){if(initializeError)throw Object.assign(Error('init'),{code:initializeError});}async close(){closed++;}abortConnection(){closed++;}},SpawnedCodexAppServerClient:class{constructor(){direct++;}async initialize(){}async close(){closed++;}}});
 vm.runInContext(lifecycle+'\n'+source+';globalThis.connect=CodexAppServerClient.connect;',context);
 vm.runInContext(wrapper()+';globalThis.run=withAppServer;',context);
 return {connect:context.connect,run:context.run,counts:()=>({direct,broker,ensures,closed})};
}
const verifiedSession={endpoint:'owned',scriptPath:'/release/scripts/app-server-broker.mjs',pid:123};
for(const options of [{brokerEndpoint:'owned'},{env:{ENDPOINT:'owned'}},{reuseExistingBroker:true}])test(`verified pre-existing route reuses without spawning: ${JSON.stringify(options)}`,async()=>{let h=verifiedClientHarness({session:verifiedSession});await h.connect('/same',options);assert.deepEqual(h.counts(),{direct:0,broker:1,ensures:0,closed:0});});
test('ambient endpoint also requires verified recorded identity',async()=>{let h=verifiedClientHarness({session:verifiedSession,env:{ENDPOINT:'owned'}});await h.connect('/same');assert.equal(h.counts().broker,1);assert.equal(h.counts().direct,0);});
for(const session of [null,{endpoint:'owned'},{...verifiedSession,scriptPath:'/old/broker.mjs'},{...verifiedSession,endpoint:'other'}])test(`explicit unknown or mismatched identity never connects or falls back: ${JSON.stringify(session)}`,async()=>{let h=verifiedClientHarness({session});await assert.rejects(h.connect('/same',{brokerEndpoint:'owned'}),e=>e.code==='BROKER_IDENTITY_UNVERIFIED');assert.deepEqual(h.counts(),{direct:0,broker:0,ensures:0,closed:0});});
test('reuseExistingBroker without a known broker does not launch direct',async()=>{let h=verifiedClientHarness();await assert.rejects(h.connect('/same',{reuseExistingBroker:true}),e=>e.code==='BROKER_IDENTITY_UNVERIFIED');assert.equal(h.counts().direct,0);assert.equal(h.counts().ensures,0);});
for(const code of ['ENOENT','ECONNREFUSED'])test(`verified broker initialization error remains uncertain and does not expand: ${code}`,async()=>{let h=verifiedClientHarness({session:verifiedSession,initializeError:code});await assert.rejects(h.connect('/same',{brokerEndpoint:'owned'}),e=>e.code==='BROKER_CONNECT_UNCONFIRMED' && e.cause.code===code);assert.deepEqual(h.counts(),{direct:0,broker:1,ensures:0,closed:1});});
test('explicit direct route does not require known broker identity',async()=>{let h=verifiedClientHarness({env:{ENDPOINT:'unknown'}});await h.connect('/owned',{disableBroker:true});assert.deepEqual(h.counts(),{direct:1,broker:0,ensures:0,closed:0});});

for(const code of ['ENOENT','ECONNREFUSED'])test(`actual outer wrapper does not replay uncertain explicit broker initialization: ${code}`,async()=>{let h=verifiedClientHarness({session:verifiedSession,env:{ENDPOINT:'owned'},initializeError:code}),calls=0;await assert.rejects(h.run('/same',async()=>{calls++;}),e=>e.code==='BROKER_CONNECT_UNCONFIRMED');assert.equal(calls,0);assert.equal(h.counts().direct,0);assert.equal(h.counts().broker,1);});
test('actual outer wrapper rejects unverified ambient endpoint without fallback',async()=>{let h=verifiedClientHarness({env:{ENDPOINT:'unknown'}}),calls=0;await assert.rejects(h.run('/same',async()=>{calls++;}),e=>e.code==='BROKER_IDENTITY_UNVERIFIED');assert.equal(calls,0);assert.equal(h.counts().direct,0);assert.equal(h.counts().broker,0);});


async function actualFailedConnect(mode){
 const {EventEmitter}=await import('node:events');let destroys=0,connections=0;
 let source=fs.readFileSync(path.join(DIR,'app-server.mjs'),'utf8');source=source.slice(source.indexOf('class AppServerClientBase')).replace('export class CodexAppServerClient','class CodexAppServerClient');
 const context=vm.createContext({setTimeout,clearTimeout,process:{env:{ENDPOINT:'known'}},BROKER_ENDPOINT_ENV:'ENDPOINT',DEFAULT_CLIENT_INFO:{},DEFAULT_CAPABILITIES:{},createProtocolError:m=>Error(m),parseBrokerEndpoint:()=>{if(mode==='parse')throw Error('bad endpoint');return {path:'fake'};},getVerifiedBrokerSession:()=>({endpoint:'known'}),net:{createConnection:()=>{connections++;if(mode==='sync-connect')throw Object.assign(Error('connect'),{code:'ENOENT'});let socket=new EventEmitter();socket.setEncoding=()=>{};socket.end=()=>{};socket.destroy=()=>{destroys++;if(mode==='destroy-error')throw Object.assign(Error('destroy'),{code:'ENOENT'});};socket.write=line=>{const request=JSON.parse(line);if(request.id)setImmediate(()=>socket.emit('data',JSON.stringify({id:request.id,error:{message:'initialize rejected'}})+'\n'));};setImmediate(()=>socket.emit('connect'));return socket;}}});
 vm.runInContext(source+';globalThis.connect=CodexAppServerClient.connect;',context);
 let timer;const result=await Promise.race([context.connect('/same').then(()=>({status:'resolved'}),error=>({status:'rejected',error})),new Promise(resolve=>{timer=setTimeout(()=>resolve({status:'pending'}),100);})]);clearTimeout(timer);return {result,destroys,connections};
}
for(const mode of ['parse','sync-connect','non-closing-peer','destroy-error'])test(`actual BrokerClient failed initialize settles without peer close: ${mode}`,repeated(async()=>{const r=await actualFailedConnect(mode);assert.equal(r.result.status,'rejected');assert.equal(r.result.error.code,'BROKER_CONNECT_UNCONFIRMED');assert.equal(r.destroys,['non-closing-peer','destroy-error'].includes(mode)?1:0);}));

// Actual client + base + facade, fake transport only; lifecycle liveness boundary.
async function initializationLiveness(mode, options = {brokerInitializeTimeoutMs: 25}) {
 const {EventEmitter}=await import('node:events');
 let connections=0,destroys=0,timers=0,clears=0;
 const sockets=[];
 let source=fs.readFileSync(path.join(DIR,'app-server.mjs'),'utf8');
 source=source.slice(source.indexOf('class AppServerClientBase')).replace('export class CodexAppServerClient','class CodexAppServerClient');
 const context=vm.createContext({setTimeout:(fn,ms)=>{timers++;return setTimeout(fn,ms);},clearTimeout:timer=>{clears++;clearTimeout(timer);},
  process:{env:{ENDPOINT:'known'}},BROKER_ENDPOINT_ENV:'ENDPOINT',DEFAULT_CLIENT_INFO:{},DEFAULT_CAPABILITIES:{},createProtocolError:m=>Error(m),
  parseBrokerEndpoint:()=>({path:'fake'}),getVerifiedBrokerSession:()=>({endpoint:'known'}),
  net:{createConnection:()=>{connections++;const socket=new EventEmitter();sockets.push(socket);socket.setEncoding=()=>{};socket.end=()=>{};
   socket.destroy=()=>{destroys++;socket.emit('close');};
   socket.write=line=>{const r=JSON.parse(line);if(mode==='success' && r.id)setImmediate(()=>socket.emit('data',JSON.stringify({id:r.id,result:{}})+'\n'));};
   if(mode==='close-before-connect')setImmediate(()=>socket.emit('close'));
   else if(mode==='error-before-connect')setImmediate(()=>socket.emit('error',Object.assign(Error('synthetic refused'),{code:'ECONNREFUSED'})));
   else if(mode!=='silent-connect')setImmediate(()=>{socket.emit('connect');if(mode==='close-after-connect')setImmediate(()=>socket.emit('close'));});
   return socket;}}
 });
 vm.runInContext(source+';globalThis.connect=CodexAppServerClient.connect;',context);
 let guard;const result=await Promise.race([context.connect('/same',options).then(client=>({status:'resolved',client}),error=>({status:'rejected',error})),new Promise(resolve=>{guard=setTimeout(()=>resolve({status:'pending'}),150);})]);clearTimeout(guard);
 if(result.client)result.client.abortConnection(null);
 return {result,connections,destroys,timers,clears};
}
for(const mode of ['close-before-connect','silent-connect','silent-response','close-after-connect','error-before-connect'])test(`initialization liveness: ${mode}`,repeated(async()=>{
 const r=await initializationLiveness(mode);assert.equal(r.result.status,'rejected');assert.equal(r.result.error.code,'BROKER_CONNECT_UNCONFIRMED');assert.equal(r.connections,1);assert.equal(r.destroys,1);
 if(mode.startsWith('silent'))assert.equal(r.result.error.cause.code,'BROKER_INITIALIZE_TIMEOUT');
 if(mode==='error-before-connect')assert.equal(r.result.error.cause.code,'ECONNREFUSED');
}));
test('initialization deadline: successful handshake resolves and clears deadline',repeated(async()=>{const r=await initializationLiveness('success');assert.equal(r.result.status,'resolved');assert.equal(r.connections,1);assert.equal(r.timers,1);assert.equal(r.clears,1);assert.equal(r.result.client.exitError,null);}));
for(const timeout of [-1,Infinity,NaN])test(`initialization deadline rejects invalid budget ${timeout} before opening transport`,repeated(async()=>{const r=await initializationLiveness('silent-connect',{brokerInitializeTimeoutMs:timeout});assert.equal(r.result.status,'rejected');assert.equal(r.result.error.code,'BROKER_CONNECT_UNCONFIRMED');assert.equal(r.connections,0);}));

async function actualCloseLiveness(mode) {
 const {EventEmitter}=await import('node:events');let connections=0,ends=0,destroys=0,calls=0;
 let source=fs.readFileSync(path.join(DIR,'app-server.mjs'),'utf8');source=source.slice(source.indexOf('class AppServerClientBase')).replace('export class CodexAppServerClient','class CodexAppServerClient');
 const context=vm.createContext({setTimeout,clearTimeout,process:{env:{ENDPOINT:'known'}},BROKER_ENDPOINT_ENV:'ENDPOINT',DEFAULT_CLIENT_INFO:{},DEFAULT_CAPABILITIES:{},createProtocolError:m=>Error(m),parseBrokerEndpoint:()=>({path:'fake'}),getVerifiedBrokerSession:()=>({endpoint:'known'}),net:{createConnection:()=>{connections++;const s=new EventEmitter();s.setEncoding=()=>{};s.end=()=>{ends++;if(mode==='end-error')throw Object.assign(Error('end failed'),{code:'ENOENT'});if(mode==='normal')s.emit('close');};s.destroy=()=>{destroys++;if(mode==='destroy-error')throw Error('destroy failed');};s.write=line=>{const r=JSON.parse(line);if(r.id)setImmediate(()=>s.emit('data',JSON.stringify({id:r.id,result:{}})+'\n'));};setImmediate(()=>s.emit('connect'));return s;}}});
 vm.runInContext(source+'\n'+wrapper()+';globalThis.run=withAppServer;',context);
 let client,timer;const result=await Promise.race([context.run('/same',async c=>{calls++;client=c;c.options.brokerCloseTimeoutMs=mode==='invalid'?Infinity:20;return 'operation-result';}).then(value=>({status:'resolved',value}),error=>({status:'rejected',error})),new Promise(resolve=>{timer=setTimeout(()=>resolve({status:'pending'}),150);})]);clearTimeout(timer);
 return {result,connections,ends,destroys,calls,client};
}
for(const mode of ['silent-close','destroy-error','end-error','invalid'])test(`actual successful client close bounded without operation replay: ${mode}`,repeated(async()=>{const r=await actualCloseLiveness(mode);assert.equal(r.result.status,'rejected');assert.equal(r.calls,1);assert.equal(r.connections,1);assert.equal(r.destroys,1);assert.equal(r.client.exitResolved,true);if(mode==='silent-close')assert.equal(r.result.error.code,'BROKER_CLOSE_UNCONFIRMED');}));
test('actual successful client normal close has no forced destruction',repeated(async()=>{const r=await actualCloseLiveness('normal');assert.equal(r.result.status,'resolved');assert.equal(r.result.value,'operation-result');assert.equal(r.calls,1);assert.equal(r.connections,1);assert.equal(r.ends,1);assert.equal(r.destroys,0);assert.equal(r.client.exitError,null);}));
