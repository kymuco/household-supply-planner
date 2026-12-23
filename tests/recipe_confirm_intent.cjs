// Run: node tests/recipe_confirm_intent.cjs
const fs = require("node:fs");
const assert = require("node:assert/strict");
async function runIntent(source, mode) {
  const extract = name => { const i=source.indexOf(name); return source.slice(i,source.indexOf("\n}\n",i)+3); };
  const start=source.indexOf("    async function refreshSavedRecipe(");
  const code=[extract("function renderPlan("),extract("function renderRecentPlans("),extract("async function openStoredPlan("),extract("function setView("),extract("async function refreshOperationalState()"),source.slice(start,source.indexOf("    actions.append",start))].join("\n");
  let nodes=new Map(),scrolls=0,toasts=0;
  function node(){return {children:[],classList:{add(){},remove(){},toggle(){}},append(...x){this.children.push(...x)},appendChild(x){this.children.push(x)},replaceChildren(...x){this.children=x},addEventListener(_,fn){this.click=fn},scrollIntoView(){scrolls++}}}
  function byId(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id)}
  const document={createElement:node,querySelectorAll:()=>[]},window={scrollTo(){},HSMRecipeRecommendations:{invalidate(){}}};
  const A={plan_id:"A",result:{status:"feasible",total_cost:120}},B={plan_id:"B",result:{status:"feasible",total_cost:450}};
  const state={view:"shopping",planViewRevision:0,recipeQuoteRevision:1,plans:[{plan_id:"B",created_at:"2026-12-23",status:"feasible"}]};
  const confirmButton=node(),retryRefresh=node(),portions=node(),quoteButton=node(),result=node(),card={isConnected:true},recipe={recipe_id:"milk-rice"};
  let pendingPreviewId="p",previewRevision=1,localRevision=0;
  let release,reached,releaseB;const gate=new Promise(r=>release=r),ready=new Promise(r=>reached=r),gateB=new Promise(r=>releaseB=r);
  async function request(p){if(p.endsWith("/confirm")){if(mode!=="refresh"){reached();await gate}return {plan:A}}if(p==="/plans/B"){if(mode==="pendingB")await gateB;return B}if(p==="/household/state"&&mode==="refresh"){reached();await gate}return {household:{},reports:[],events:[],plans:[A,B]}}
  const moneyText=String,addChip=(n,k,v)=>n.append([k,v]),renderShoppingActions=()=>{},buildCoverageReason=()=>[],renderFirstRun=()=>{},renderHome=()=>{},renderLearning=()=>{},renderActivity=()=>{},showToast=()=>{toasts++},friendlyError=e=>e.message;
  class ApiError extends Error{}
  const api=eval(code+"\n({renderRecentPlans,setView})");api.renderRecentPlans();
  const pending=confirmButton.click();await ready;
  let opening;
  if(mode==="section")api.setView("home");
  else if(mode!=="normal"){opening=byId("recent-plans").children[0].click();if(mode!=="pendingB")await opening;}
  const before=state.activePlan?.plan_id, beforeScroll=scrolls;
  release();await pending;
  const after=state.activePlan?.plan_id, afterScroll=scrolls;
  if(mode==="pendingB"){releaseB();await opening;}
  const expected=mode==="normal"?"A":mode==="confirm"||mode==="refresh"?"B":undefined;
  const ok=after===expected&&(mode==="normal"||afterScroll===beforeScroll)&&state.plans.some(p=>p.plan_id==="A")&&toasts===1&&(mode!=="pendingB"||state.activePlan?.plan_id==="B")&&(mode!=="section"||state.view==="home");
  return {mode,ok,before,after,beforeScroll,afterScroll,final:state.activePlan?.plan_id};
}
(async()=>{const source=fs.readFileSync(process.argv[2] || "src/household_supply/web/assets/app.js","utf8");for(const mode of ["normal","confirm","refresh","pendingB","section"]){const result=await runIntent(source,mode);assert.ok(result.ok,JSON.stringify(result));console.log("PASS",mode);}})().catch(e=>{console.error(e);process.exitCode=1;});
