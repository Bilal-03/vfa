const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('static/stock_dashboard.js','utf8').replace('return { load,','return { qualityNote, renderAnalyst, load,');
const api=vm.runInNewContext(source+'\nStockDashboard;', {Intl,Date,document:{addEventListener(){}}});
test('unavailable analyst data never renders a neutral rating gauge',()=>{
 const html=api.renderAnalyst({consensus:'N/A',total:0,data_quality:{last_error:'permission_denied'}},'₹',2500);
 assert.match(html,/Analyst ratings unavailable/);assert.ok(!html.includes('<svg'));assert.ok(!html.includes('Updated daily'));
});
test('retained and calculated values explain dates, periods, benchmark and source',()=>{
 const html=api.qualityNote({freshness:'stale',source:'Daily prices',observation_date:'2026-10-26',fetched_at:'2026-10-27T10:00:00Z',calculation:'120 aligned returns',benchmark:'^NSEI'});
 assert.match(html,/Last available/);assert.match(html,/2026-10-26/);assert.match(html,/120 aligned returns/);assert.match(html,/\^NSEI/);
 assert.ok(!api.qualityNote({source:'<script>alert(1)</script>'}).includes('<script>'));
});
test('financial statement dates and plan restrictions are clearly labelled',()=>{
 const stmt=api.qualityNote({freshness:'fresh',source:'Yahoo statements',observation_date:'2026-03-31',observation_kind:'financial_statement'});
 assert.match(stmt,/Fiscal period ending 2026-03-31/);
 const restricted=api.qualityNote({freshness:'unavailable',reason:'plan_restricted',source:'Twelve Data'});
 assert.match(restricted,/higher provider plan/);
});
test('desktop template no longer references undefined renderMFResults',()=>{
 const html=fs.readFileSync('templates/chat_enhanced.html','utf8');
 assert.ok(!html.includes('renderMFResults('));
 assert.match(html,/runMFSearch\(\)/);
});
test('analyst card attributes Finnhub cleanly without trailing middot',()=>{
 const html=api.renderAnalyst({
   consensus:'Buy', total:51, strong_buy:20, buy:15, hold:10, sell:4, strong_sell:2,
   _source:'Finnhub',
   data_quality:{fields:{consensus:{source:'Finnhub'}}}
 },'$',250);
 assert.match(html,/Finnhub/);
 assert.ok(!html.includes('Yahoo Finance analyst data'));
 assert.ok(!html.includes('yfinance recommendation'));
 assert.ok(!/·\s*<\/div>/.test(html));
});
test('shared glossary and template hygiene checks pass',()=>{
 const glossary=JSON.parse(fs.readFileSync('static/glossary.json','utf8'));
 assert.equal(glossary.length,76);
 const desk=fs.readFileSync('templates/chat_enhanced.html','utf8');
 const mob=fs.readFileSync('templates/chat_mobile.html','utf8');
 assert.ok(!mob.includes('100+ beginner-friendly'));
 assert.ok(!desk.includes("replace(/'/g,\"\\'\")"));
 assert.ok(!mob.includes("replace(/'/g,\"\\\\'\")"));
 assert.ok(!desk.includes('font-awesome/5.15.4'));
 assert.ok(fs.existsSync('static/stocks_master.js'));
 const dashJs=fs.readFileSync('static/stock_dashboard.js','utf8');
 assert.ok(dashJs.includes("profile.sector !== 'N/A'"));
 assert.ok(dashJs.includes('safeUrl'));
});
