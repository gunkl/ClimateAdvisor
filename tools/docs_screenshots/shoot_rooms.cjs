// The README's Rooms screenshot: the real dashboard page, served locally with the made-up payload from
// rooms_payload.py, dark theme, 1200 px wide. Usage: node shoot_rooms.cjs <frontend dir> <payload.json> <out.png>
// Locally the preinstalled `playwright`; in CI `playwright-core` with the runner's Chrome (CA_CHROME).
let chromium;
try { ({ chromium } = require('playwright')); } catch (e) { ({ chromium } = require('playwright-core')); }
const LAUNCH = process.env.CA_CHROME ? { executablePath: process.env.CA_CHROME, args: ['--no-sandbox'] } : {};const http=require('http');const fs=require('fs');const path=require('path');
const FE=path.resolve(process.argv[2]), PAY=fs.readFileSync(process.argv[3],'utf8'), OUT=process.argv[4];
const types={'.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8','.html':'text/html; charset=utf-8','.json':'application/json; charset=utf-8'};
const status=JSON.stringify({version:'1.0.58',coordinator_healthy:true,automation_enabled:true,language:'en',unit:'fahrenheit'});
const srv=http.createServer((q,r)=>{const u=decodeURIComponent(q.url.split('?')[0]);
 if(u.startsWith('/api/climate_advisor/')){const ep=u.slice(21);
   const body= ep==='zones'?JSON.stringify({zones:[{entry_id:'E1',title:'Main floor'}]}): ep==='rooms'?PAY: ep==='status'?status:null;
   if(body){r.writeHead(200,{'content-type':'application/json'});return r.end(body);} r.writeHead(404,{'content-type':'application/json'});return r.end('{}');}
 // Serve only files inside the frontend folder (no "../" escapes from the request path).
 const f=path.resolve(FE,'.'+path.posix.normalize('/'+u.replace('/climate_advisor/frontend/','')));
 if(!f.startsWith(FE+path.sep)){r.writeHead(403);return r.end();}
 if(fs.existsSync(f)&&fs.statSync(f).isFile()){r.writeHead(200,{'content-type':types[path.extname(f)]||'application/octet-stream'});return r.end(fs.readFileSync(f));}
 r.writeHead(404);r.end();}).listen(8766,async()=>{
 const b=await chromium.launch(LAUNCH);
 const ctx=await b.newContext({viewport:{width:1200,height:1400},deviceScaleFactor:1,colorScheme:'dark',timezoneId:'America/Chicago',locale:'en-US'});
 const p=await ctx.newPage();const errs=[];p.on('pageerror',e=>errs.push(e.message));
 await p.goto('http://localhost:8766/climate_advisor/frontend/new_dashboard.html#analysis');
 await p.waitForTimeout(1500);
 await p.click('#tab-btn-analysis').catch(()=>{});
 await p.waitForSelector('#analysis-rooms:not([hidden]) .car',{timeout:15000});
 await p.waitForTimeout(800);
 const el=await p.$('#analysis-rooms');
 await el.screenshot({path:OUT});
 if(errs.length){console.error('page errors',JSON.stringify(errs));process.exitCode=1;}await b.close();srv.close();});
