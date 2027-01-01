function bind(){
document.querySelectorAll('.prof').forEach(p=>{if(p.bound)return;p.bound=true;const s=p.querySelector('svg'),t=p.querySelector('.tip'),l=p.querySelector('.x');
const d=JSON.parse(s.dataset.c);
s.addEventListener('pointermove',e=>{const r=s.getBoundingClientRect(),x=(e.clientX-r.left)*d.w/r.width;
if(x<d.l||x>d.r){t.style.display='none';l.style.display='none';return}
const tau=Math.pow(2,(x-d.l)/(d.r-d.l)*d.x);
// the curves are in the order of the series, and one may have a color of the reader's
const paths=s.querySelectorAll('path');
t.innerHTML='within '+tau.toFixed(2)+'× of the best<br>'+d.s.map((c,k)=>'<i style="background:'+(paths[k]?.style.stroke||c[1])+'"></i>'+c[0]+': '+(100*c[2].filter(v=>v<=tau).length/d.n).toFixed(1)+'%').join('<br>');
t.style.display='block';t.style.left=Math.max(0,Math.min(e.clientX-r.left+12,r.width-200))+'px';t.style.top='8px';
l.setAttribute('x1',x);l.setAttribute('x2',x);l.style.display='block'});
s.addEventListener('pointerleave',()=>{t.style.display='none';l.style.display='none'})});
const q=document.querySelector('#filter'),only=document.querySelector('#failed');
// a table of instances: rows kept in an array and shown CASES_PER_PAGE at a time, so that a set of
// thousands of instances (CUTEst: about 100,000 cells in a report) is not laid out at once, which
// froze the browser (Sungho); the filter, failures-only and sorting work on all of them
// the rows come in a <template> beside the table, which the browser parses without laying out
document.querySelectorAll('table.cases').forEach(tb=>{if(tb.renew)return;const body=tb.tBodies[0],tpl=tb.parentNode.querySelector('template.caserows');
const rowsOf=(t,p)=>p?[...p.content.querySelectorAll('tr')]:[...t.tBodies[0].rows];
let all=rowsOf(tb,tpl),shown=all,page=0,order=null;
let nav=tb.parentNode.nextElementSibling;if(!nav||!nav.classList.contains('casepages')){nav=document.createElement('nav');nav.className='pages casepages';nav.setAttribute('aria-label','Pages of instances');tb.parentNode.after(nav)}
const render=()=>{const pages=Math.max(1,Math.ceil(shown.length/CASES_PER_PAGE));page=Math.min(page,pages-1);
const here=shown.slice(page*CASES_PER_PAGE,(page+1)*CASES_PER_PAGE);
if(here.length!==body.rows.length||here.some((r,i)=>r!==body.rows[i]))body.replaceChildren(...here);
nav.innerHTML=pages<2?'':[...Array(pages).keys()].map(i=>'<a href="#" data-p="'+i+'"'+(i===page?' class="active" aria-current="page"':'')+'>'+(i+1)+'</a>').join(' ')+' <span class="m">'+shown.length+' instances</span>';
nav.querySelectorAll('a').forEach(a=>a.addEventListener('click',e=>{e.preventDefault();page=+a.dataset.p;render()}))};
const pick=()=>{const v=q?q.value.toLowerCase():'',f=only&&only.checked;
shown=all.filter(r=>r.cells[0].textContent.toLowerCase().includes(v)&&(!f||r.querySelector('.fail')))},show=()=>{pick();page=0;render()};
q&&q.addEventListener('input',show);only&&only.addEventListener('change',show);
// a header in the second row counts the cells spanning both rows before it
const head=tb.tHead.rows,spanned=head.length>1?[...head[0].cells].filter(c=>c.rowSpan>1).length:0;
tb.querySelectorAll('th.s').forEach(h=>{let up=true;h.addEventListener('click',()=>{const i=h.cellIndex+(h.parentNode===head[0]?0:spanned);up=!up;
const key=r=>{const v=r.cells[i].textContent,n=parseFloat(v);return isNaN(n)?v:n};
const dir=up?-1:1;order=(a,b)=>{const x=key(a),y=key(b);return dir*(x<y?-1:x>y?1:0)};all.sort(order);show()})});
// the rows of a newer copy of the page: the filter, the sorting and the page shown stay as they are
tb.renew=(t,p)=>{const old=new Map(all.map(r=>[r.cells[0].textContent,r]));
all=rowsOf(t,p).map(r=>{const o=old.get(r.cells[0].textContent);if(!o)return r;sync(o,r);return o});if(order)all.sort(order);pick();render()};
render()})
}
// the tab of the page shown
function markTab(){const here=location.pathname.split('/').pop()||'index.html';
document.querySelectorAll('.bar nav.tabs a').forEach(a=>{const on=a.getAttribute('href')===here;a.classList.toggle('active',on);on?a.setAttribute('aria-current','page'):a.removeAttribute('aria-current')})}
markTab();
// the list of runs: a search over every column, and pages of RUNS_PER_PAGE; both kept across the
// live refresh
const RUNS_PER_PAGE=10,CASES_PER_PAGE=100;let runQuery='',runPage=0;
function bindRuns(){const tb=document.querySelector('#runs'),q=document.querySelector('#runsearch'),nav=document.querySelector('#runpages');
if(!tb||!q||!nav)return;if(q.value!==runQuery)q.value=runQuery;
const show=()=>{const v=runQuery.toLowerCase(),rows=[...tb.tBodies[0].rows],hit=rows.filter(r=>r.textContent.toLowerCase().includes(v)),
pages=Math.max(1,Math.ceil(hit.length/RUNS_PER_PAGE));runPage=Math.min(runPage,pages-1);
rows.forEach(r=>r.style.display='none');hit.slice(runPage*RUNS_PER_PAGE,(runPage+1)*RUNS_PER_PAGE).forEach(r=>r.style.display='');
nav.innerHTML=pages<2?'':[...Array(pages).keys()].map(i=>'<a href="#" data-p="'+i+'"'+(i===runPage?' class="active" aria-current="page"':'')+'>'+(i+1)+'</a>').join(' ');
nav.querySelectorAll('a').forEach(a=>a.addEventListener('click',e=>{e.preventDefault();runPage=+a.dataset.p;show()}))};
if(!q.bound){q.bound=true;q.addEventListener('input',()=>{runQuery=q.value;runPage=0;bindRuns()})}show()}
bindRuns();
bind();
document.querySelectorAll('pre.log').forEach(b=>b.scrollTop=b.scrollHeight);
// While a run is going, the page is asked for again every REFRESH ms, and only what has changed in it is
// changed on the screen: the elements stay, and with them where the reader has scrolled to, the page and
// sorting of a table, what is selected, typed or open (Sungho). A finished run's page never refreshes.
const REFRESH=15000;let seen,touched=0,pressed=false;
// a change waits while the reader is scrolling or touching the page, or filling in a form
for(const k of ['scroll','wheel','touchmove'])addEventListener(k,()=>touched=Date.now(),{capture:true,passive:true});
addEventListener('pointerdown',()=>{pressed=true;touched=Date.now()},{capture:true,passive:true});
for(const k of ['pointerup','pointercancel','touchend'])addEventListener(k,()=>{pressed=false;touched=Date.now()},{capture:true,passive:true});
const busy=()=>pressed||Date.now()-touched<2500||document.activeElement?.matches?.('#live form input:not([type=hidden]),#live select,#live textarea,#live .swatch input');
// what an element is, to find the one it was in the page before: a row by its first cell
const kind=x=>x.nodeName+(x.nodeType!==1?'':'#'+x.id+'|'+(x.nodeName==='TR'?x.cells[0]?.textContent:x.nodeName==='DIV'?x.classList[0]||'':/^H\d$/.test(x.nodeName)?x.textContent:''));
// make the shown node `a` what the new page's `b` is
function sync(a,b){
if(a.nodeType!==1){if(a.data!==b.data)a.data=b.data;return}
if(a.isEqualNode(b)||a.id==='runpages'||a.nodeName==='TEXTAREA')return;
if(a.matches('time.lt')&&a.getAttribute('datetime')===b.getAttribute('datetime')||a.matches('.ago')&&a.dataset.t===b.dataset.t)return;
if(a.matches('.prof')){if(a.querySelector('svg')?.dataset.c!==b.querySelector('svg')?.dataset.c){a.replaceChildren(...b.childNodes);a.bound=false}return}
const tb=a.querySelector(':scope>table.cases'),nt=b.querySelector(':scope>table.cases');
if(tb&&nt){if(tb.renew&&tb.tHead.isEqualNode(nt.tHead))tb.renew(nt,b.querySelector('template.caserows'));else a.replaceChildren(...b.childNodes);return}
for(const t of b.attributes)if(a.getAttribute(t.name)!==t.value)a.setAttribute(t.name,t.value);
for(const t of [...a.attributes])if(!b.hasAttribute(t.name)&&t.name!=='open'&&t.name!=='style')a.removeAttribute(t.name);
const value=a.nodeName==='SELECT'?a.value:null,mine=[...a.childNodes].filter(x=>x.nodeType!==1||!x.matches('.casepages')),theirs=[...b.childNodes],left=new Map();
for(const x of theirs)left.set(kind(x),(left.get(kind(x))||0)+1);
// something put before an element of the same kind is new, not that element changed
const same=(m,i)=>m.nodeType===1&&theirs.length<200&&!m.isEqualNode(theirs[i])&&theirs.slice(i+1).some(y=>m.isEqualNode(y));
let j=0;for(const [i,x] of theirs.entries()){const k=kind(x);
if(j<mine.length&&same(mine[j],i)){left.set(k,left.get(k)-1);a.insertBefore(x,mine[j]);continue}
while(j<mine.length&&kind(mine[j])!==k&&!left.get(kind(mine[j])))mine[j++].remove();
left.set(k,left.get(k)-1);
if(j<mine.length&&kind(mine[j])===k)sync(mine[j++],x);else a.insertBefore(x,mine[j]||null)}
while(j<mine.length)mine[j++].remove();
if(value!==null&&[...a.options].some(o=>o.value===value))a.value=value}
function refresh(text){const d=new DOMParser().parseFromString(text,'text/html'),fresh=d.querySelector('#live'),live=document.querySelector('#live');if(!fresh)return;
// what is under the bar at the top of the window stays there, whatever was added above it
const bar=document.querySelector('.bar')?.getBoundingClientRect().bottom||0,marks=[];
if(scrollY>0)for(let x=document.elementFromPoint(innerWidth/2,Math.max(bar,0)+12);x&&live.contains(x)&&x!==live&&x.nodeName!=='MAIN';x=x.parentNode)marks.push([x,x.getBoundingClientRect().top]);
// a log followed at its end keeps following it
const followed=[...document.querySelectorAll('#live pre.log')].filter(x=>x.scrollHeight-x.scrollTop-x.clientHeight<4);
// the new page is compared with the shown one as it was sent, without the color controls
undress();sync(live,fresh);bind();bindRuns();markTab();localTimes();dress();
document.querySelectorAll('.casepages').forEach(x=>{if(!x.previousElementSibling?.querySelector('table.cases'))x.remove()});
followed.forEach(x=>x.scrollTop=x.scrollHeight);
const mark=marks.find(m=>m[0].isConnected);if(mark){const dy=mark[0].getBoundingClientRect().top-mark[1];if(Math.abs(dy)>=1)scrollBy({top:dy,behavior:'instant'})}
if(!d.querySelector('meta[name=live]'))clearInterval(timer)}
let timer;if(document.querySelector('meta[name=live]')){document.documentElement.style.overflowAnchor='none';
timer=setInterval(async()=>{if(document.hidden||busy())return;
let r,text;try{r=await fetch(location.href,{cache:'no-cache'});if(!r.ok)return;text=await r.text()}catch{return}
if(text===seen||busy())return;seen=text;refresh(text)},REFRESH)}
// how long ago the shown data was built, so that a live page visibly is one
setInterval(()=>document.querySelectorAll('.ago').forEach(a=>{const s=Math.max(0,Math.round((Date.now()-Date.parse(a.dataset.t))/1000));
a.textContent=s<90?s+' s ago':s<5400?Math.round(s/60)+' min ago':localTime(new Date(a.dataset.t));
// a run that says it is running but has had no new data for 15 minutes has stalled: say so
const st=document.querySelector('.state.on');if(st)st.textContent=s>900?'stalled':'running';if(st)st.classList.toggle('stalled',s>900)}),1000);

// the button that copies a report's link, which anyone given it can open
document.addEventListener('click',ev=>{const b=ev.target.closest?.('.copylink');if(!b)return;
const url=new URL(b.dataset.link,location.href).href,done=()=>{const t=b.textContent;b.textContent='Copied';setTimeout(()=>b.textContent=t,1500)};
if(navigator.clipboard?.writeText)navigator.clipboard.writeText(url).then(done,()=>prompt('Copy this link',url));else prompt('Copy this link',url)});

// times are sent in UTC and shown in the reader's own time zone (Sungho)
function localTime(d){const p=n=>String(n).padStart(2,'0');return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes())}
function localTimes(){document.querySelectorAll('time.lt').forEach(t=>{const d=new Date(t.getAttribute('datetime'));if(!isNaN(d)){t.textContent=localTime(d);t.title=t.getAttribute('datetime')}})}
localTimes();

// The reader's own colors of the curves, by the column's name, so that they hold on every page, as the
// theme does. A name comes from an uploaded file: it is only compared and set as an attribute, never made
// into HTML or a style; a color is taken only as #rrggbb.
function colors(){try{return new Map(Object.entries(JSON.parse(localStorage.getItem('colors'))||{}).filter(([,c])=>/^#[0-9a-f]{6}$/i.test(c)))}catch{return new Map()}}
function keepColors(m){localStorage.setItem('colors',JSON.stringify(Object.fromEntries(m)))}
// what takes the color: a curve's stroke, or the mark of a legend entry, a dashed line or a bar
function colored(el){if(el.nodeName==='path')return[el,'stroke'];const i=el.querySelector('i');return i?[i,'background']:[el.querySelector('svg path'),'stroke']}
const plain=new Map();      // the style attribute, as sent, of what has a color of the reader's
function uncolor(){plain.forEach((style,m)=>m.setAttribute('style',style));plain.clear()}
function recolor(){uncolor();const chosen=colors();let any=false;
document.querySelectorAll('[data-col]').forEach(el=>{const c=chosen.get(el.dataset.col);if(!c)return;const[m,p]=colored(el);plain.set(m,m.getAttribute('style'));m.style[p]=c;any=true});
// a way back, in the bar, only on a page where a color is not the default
let b=document.querySelector('.resetcolors');const bar=document.querySelector('.bar .line');
if(!any){b?.remove();return}
if(b||!bar)return;b=document.createElement('button');b.type='button';b.className='resetcolors';b.textContent='Reset colors';
b.addEventListener('click',()=>{localStorage.removeItem('colors');recolor()});bar.append(b)}
// a color input's value is #rrggbb, and a computed color is rgb(r, g, b)
const hex=c=>'#'+c.match(/\d+/g).slice(0,3).map(n=>(+n).toString(16).padStart(2,'0')).join('');
// every legend entry's mark gets a color input over it, unseen, so that the mark looks as it did and is a
// control that a click or the keyboard opens
function dress(){document.querySelectorAll('.key[data-col]').forEach(k=>{if(k.querySelector('.swatch'))return;
const box=document.createElement('span'),i=document.createElement('input'),name=k.dataset.col;box.className='swatch';
i.type='color';i.title='Change the color';i.setAttribute('aria-label','Color of '+name);
const now=()=>{const[m,p]=colored(k);i.value=hex(getComputedStyle(m)[p==='stroke'?'stroke':'backgroundColor'])};
i.addEventListener('pointerdown',now);i.addEventListener('focus',now);
i.addEventListener('input',()=>{keepColors(colors().set(name,i.value));recolor()});
box.append(k.firstElementChild,i);k.prepend(box);now()});recolor()}
function undress(){uncolor();document.querySelector('.resetcolors')?.remove();
document.querySelectorAll('.swatch').forEach(x=>{x.lastElementChild.remove();x.replaceWith(...x.childNodes)})}
dress();
// a choice made in another tab, or before going back to this page
addEventListener('storage',recolor);addEventListener('pageshow',recolor);
