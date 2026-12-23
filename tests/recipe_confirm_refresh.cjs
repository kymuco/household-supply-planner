// Run: node tests/recipe_confirm_refresh.cjs
const fs = require("node:fs");
const assert = require("node:assert/strict");
async function run(source, mode) {
  const start = source.indexOf("function renderRecipeList()");
  const confirm = source.indexOf('    confirmButton.addEventListener("click"', start);
  const helper = source.indexOf("    async function refreshSavedRecipe(", start);
  const end = source.indexOf("    actions.append", confirm);
  const code = source.slice(helper >= 0 && helper < confirm ? helper : confirm, end);
  const button = () => ({disabled:false, hidden:false, classList:{add(){this.owner.hidden=true},remove(){this.owner.hidden=false}},addEventListener(_,fn){this.click=fn}});
  const confirmButton=button(), retryRefresh=button(), portions=button(), quoteButton=button();
  for (const b of [confirmButton,retryRefresh,portions,quoteButton]) b.classList.owner=b;
  retryRefresh.hidden=true;
  const result={}, card={isConnected:true}, recipe={recipe_id:"milk-rice"}, state={recipeQuoteRevision:1, planViewRevision:0};
  let pendingPreviewId="p1", previewRevision=1, localRevision=0, writes=0, reads=0, toasts=0, rendered=0;
  class ApiError extends Error { constructor(status){super("HTTP "+status);this.status=status;} }
  let fail=mode==="refresh409"||mode==="refreshError";
  async function request(){if(mode==="confirm409")throw new ApiError(409);if(mode==="confirmError")throw new Error("confirm failed");writes++;return {plan:{id:"p1"}};}
  async function refreshOperationalState(){reads++;if(fail)throw mode==="refresh409"?new ApiError(409):new Error("refresh offline");}
  function friendlyError(e){return e.message;}
  function renderPlan(){rendered++;}
  function showToast(){toasts++;}
  eval(code);
  await confirmButton.click();
  const success=result.textContent.startsWith("Список сохранён.");
  let ok;
  if(mode==="confirm409")ok=!success&&pendingPreviewId===null&&confirmButton.hidden&&writes===0&&reads===0;
  else if(mode==="confirmError")ok=!success&&pendingPreviewId==="p1"&&writes===0&&reads===0;
  else if(mode==="success")ok=success&&writes===1&&reads===1&&rendered===1&&toasts===1;
  else {ok=success&&writes===1&&pendingPreviewId===null&&confirmButton.hidden&&!retryRefresh.hidden&&toasts===1&&typeof retryRefresh.click==="function";if(ok){fail=false;await retryRefresh.click();ok=retryRefresh.hidden&&writes===1&&reads===2&&result.textContent.startsWith("Список сохранён.");}}
  return {mode,ok:!!ok,message:result.textContent,writes,reads};
}
(async () => {
  const source = fs.readFileSync(process.argv[2] || "src/household_supply/web/assets/app.js", "utf8");
  for (const mode of ["success","refreshError","refresh409","confirm409","confirmError"]) {
    const result = await run(source, mode);
    assert.ok(result.ok, JSON.stringify(result));
    console.log("PASS", mode);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
