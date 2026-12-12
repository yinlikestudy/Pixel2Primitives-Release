const links = {
  paper: 'https://arxiv.org/html/2612.05044',
  pdf: 'https://arxiv.org/pdf/2612.05044',
  dataEngine: 'https://arxiv.org/html/2612.05044#S4',
  protocol: 'https://arxiv.org/html/2612.05044#S5',
  github: 'https://github.com/yinlikestudy/Pixel2Primitives-Release'
};
const featuredIds = ['021358','053578','017137','057696','073385'];
const $ = selector => document.querySelector(selector);
const benchmark = !!$('#bench');
const dataset = !!$('#dataset');
const palettes = !!$('#palettes');
$('header').innerHTML = `<nav>
<a class="brand" href="index.html" aria-label="Pixel2Primitives">
<svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true">
<path fill="#ff4a6d" d="M2 3h7v7H2zM12 3h7v7h-7zM2 13h7v7H2z"/>
<path fill="#8874f8" d="M12 13h7v7h-7zM2 23h7v7H2z"/>
<path d="M14 30C30 30 32 17 29 6" stroke="#5a78ff" stroke-width="3" fill="none"/>
<path fill="#5a78ff" d="M25 2h8v8h-8zM11 26h8v8h-8z"/></svg>
<span>Pixel2Primitives</span></a>
<a href="index.html" ${benchmark || dataset || palettes?'':'aria-current="page"'} data-zh="概览">Overview</a>
<a href="benchmark.html" ${benchmark?'aria-current="page"':''} data-zh="评测集">Benchmark</a>
<a href="dataset.html" ${dataset?'aria-current="page"':''} data-zh="数据集">Dataset</a>
<a href="palettes.html" ${palettes?'aria-current="page"':''} data-zh="调色板">Palettes</a>
<a class="github" data-link="github">GitHub ↗</a>
<div class="languages" role="group" aria-label="Language / 语言">
  <button lang="en" data-lang="en" aria-pressed="true">EN</button>
  <button lang="zh-CN" data-lang="zh" aria-pressed="false">中文</button>
</div></nav>`;
$('footer').innerHTML = '<span>Pixel2Primitives · 2026</span><a data-link="paper">arXiv 2612.05044 ↗</a>';
document.querySelectorAll('[data-link]').forEach(a => {
  a.href = links[a.dataset.link];
  a.target = '_blank';
  a.rel = 'noopener';
});

const dialog = document.createElement('dialog');
dialog.setAttribute('aria-labelledby', 'viewer-title');
dialog.innerHTML = `<div class="viewer-bar"><strong id="viewer-title"></strong>
  <button class="scale">Zoom in</button><button class="close" aria-label="Close" data-zh-label="关闭">×</button></div>
  <div class="viewport" tabindex="0"><img></div>`;
document.body.append(dialog);
const languageKey = 'p2p.language';
const requestedLanguage = new URLSearchParams(location.search).get('lang');
function readLanguage(store,key) {
  try {
    const value = window[store].getItem(key);
    if (value === 'zh' || value === 'en') return value;
  } catch { /* Language links still work without storage. */ }
}
const isHistoryVisit = performance.getEntriesByType('navigation')[0]?.type === 'back_forward';
const lastSelection = () => readLanguage('sessionStorage',languageKey);
let language = (isHistoryVisit && lastSelection()) ||
  (['zh','en'].includes(requestedLanguage) && requestedLanguage) ||
  readLanguage('localStorage',languageKey) || readLanguage('localStorage','p2p.paletteLanguage') ||
  (navigator.language.startsWith('zh') ? 'zh' : 'en');
const t = (en,zh) => language === 'zh' ? zh : en;

function pageLink(href) {
  const url = new URL(href,location.href);
  url.searchParams.set('lang',language);
  return url.href;
}

// Keep the English markup as the fallback. Only translate leaf text and attributes.
const translations = [];
for (const [data,attribute] of [['zh',null],['zh-label','aria-label'],['zh-alt','alt'],['zh-placeholder','placeholder']]) {
  for (const el of document.querySelectorAll('[data-'+data+']')) {
    const en = attribute ? el.getAttribute(attribute) : el.textContent;
    const zh = el.getAttribute('data-'+data);
    translations.push(() => {
      if (attribute) el.setAttribute(attribute,t(en,zh));
      else el.textContent = t(en,zh);
    });
  }
}
const localLinks = [...document.querySelectorAll('a[href]')].filter(link =>
  /^[\w-]+\.html(?:[?#]|$)/.test(link.getAttribute('href')));

function applyLanguage() {
  try { sessionStorage.setItem(languageKey,language); } catch {}
  document.documentElement.lang = t('en','zh-CN');
  for (const translate of translations) translate();
  for (const btn of document.querySelectorAll('[data-lang]')) {
    btn.setAttribute('aria-pressed',btn.dataset.lang === language);
  }
  for (const link of localLinks) link.href = pageLink(link.href);
  document.dispatchEvent(new Event('p2p:language'));
}
function setLanguage(next) {
  language = next;
  try { localStorage.setItem(languageKey,language); } catch {}
  if (location.protocol !== 'file:') history.replaceState(history.state,'',pageLink(location.href));
  applyLanguage();
}
document.querySelectorAll('[data-lang]').forEach(btn => {
  btn.onclick = () => setLanguage(btn.dataset.lang);
});
window.addEventListener('pageshow',event => {
  const previous = lastSelection();
  if (event.persisted && previous && previous !== language) setLanguage(previous);
});
if (isHistoryVisit && requestedLanguage !== language) setLanguage(language);
else applyLanguage();

const viewport = dialog.querySelector('.viewport');
const scale = dialog.querySelector('.scale');
function setZoom(expanded) {
  viewport.classList.toggle('expanded', expanded);
  scale.textContent = expanded ? t('Fit','适应窗口') : t('Zoom in','放大');
  viewport.scrollTo(0,0);
}
dialog.querySelector('.close').onclick = () => dialog.close();
scale.onclick = () => setZoom(!viewport.classList.contains('expanded'));
viewport.querySelector('img').onclick = scale.onclick;
dialog.onclick = e => { if (e.target === dialog) dialog.close(); };
function zoom(img) {
  dialog.querySelector('strong').textContent = img.alt;
  const big = dialog.querySelector('img');
  big.src = img.src;
  big.alt = img.alt;
  setZoom(false);
  dialog.showModal();
}
function pair(container, item) {
  container.innerHTML = ['source','render'].map((type,i) => `
    <button class="figure ${type}">
      <span>${i?t('PowerPoint reconstruction','PowerPoint 重建结果'):t('Original image','原图')}<b aria-hidden="true">⤢</b></span>
      <img src="assets/${item.id}-${type}.webp" alt="${i?t('PPTX render','PPTX 渲染图'):t('Input','原图')} · ${item.title}">
    </button>`).join('');
  container.querySelectorAll('button').forEach(b => b.onclick = () => zoom(b.querySelector('img')));
}
function choice(parent,item,select) {
  const b = document.createElement('button');
  b.innerHTML = `<img src="assets/${item.id}-source.webp" alt="${item.title}">`;
  b.title = item.title;
  b.onclick = select;
  parent.append(b);
  return b;
}
function mark(parent,index) {
  [...parent.children].forEach((b,i) => b.setAttribute('aria-pressed',i === index));
}
function overview() {
  const authors = [
    ['Jinhui Yin','1,7,*'],['Daozhu Dong','1,7,*'],['Yiqun Kou','2,7,*'],['Kehan HU','3,7'],['Baoxiang Du','4,7'],
    ['Xu He','1'],['Danni Yang','5,7'],['Erfei Cui','3,7'],['Guanzhou Chen','3,7'],['Yuanqi Li','1'],
    ['Yanwen Guo','1'],['Zhihang Zhong',''],['Lei Yang','6'],['Hongjie Zhang','7,†'],['Qi Zhang','5,7,†']
  ];
  $('.authors').innerHTML = authors.map(([name,id])=>`<span>${name}<sup>${id}</sup></span>`).join(' ');
  const items = featuredIds.map(id => examples.find(x => x.id === id));
  let current = 0;
  function show(i) {
    current = (i + items.length) % items.length;
    pair($('.pair'),items[current]);
    mark($('.thumbs'),current);
    $('#caption').textContent = items[current].title;
  }
  items.forEach((item,i) => choice($('.thumbs'),item,()=>show(i)));
  $('#prev').onclick = ()=>show(current-1);
  $('#next').onclick = ()=>show(current+1);
  show(0);
  document.addEventListener('p2p:language',()=>show(current));
  document.querySelectorAll('.enlarge').forEach(button => {
    button.onclick = () => zoom(button.querySelector('img'));
  });
  $('pre').textContent = `@article{yin2026pixel2primitives,
  title = {Pixel2Primitives: Geometry-Aware Reconstruction of Editable Scientific Figures},
  author = {${authors.map(a=>a[0]).join(' and ')}},
  journal = {arXiv preprint arXiv:2612.05044},
  year = {2026},
  url = {https://arxiv.org/abs/2612.05044}
}`;
  $('#copy').onclick = async e => {
    const btn = e.currentTarget;
    try {
      await navigator.clipboard.writeText($('pre').textContent);
      btn.textContent = t('Copied!','已复制');
    } catch {
      const range = document.createRange();
      range.selectNodeContents($('pre'));
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      btn.textContent = t('Selected · copy manually','已选中，请手动复制');
    }
    setTimeout(()=>btn.textContent=t('Copy BibTeX','复制 BibTeX'),2500);
  };
}
function bench() {
  const levels = [['Easy','0–5'],['Mid','6–8'],['Hard','9–12']];
  let levelIndex = 0, exampleIndex = 0;
  function filter(n,selected=0) {
    levelIndex = n;
    const [level,range] = levels[n];
    mark($('.tabs'),n);
    $('#range').textContent = t('Difficulty score ' + range + ' / 12 · Selected examples','难度评分 ' + range + ' / 12 · 精选示例');
    $('.grid').replaceChildren();
    const items = examples.filter(x=>x.level===level.toLowerCase());
    function show(i) {
      exampleIndex = i;
      const item = items[i];
      mark($('.grid'),i);
      $('#detail').innerHTML = `<h2>${item.title}</h2><p class="note">P2PBench #${item.id} · ${t('Difficulty','难度评分')} ${item.score}/12</p><div class="pair"></div>`;
      pair($('.pair'),item);
    }
    items.forEach((item,i) => choice($('.grid'),item,()=>show(i)));
    show(selected);
  }
  levels.forEach((_,i)=>{
    const b = document.createElement('button');
    b.onclick=()=>filter(i);
    $('.tabs').append(b);
  });
  function renderBenchmark() {
    levels.forEach(([level],i) => {
      $('.tabs').children[i].textContent = t(level,['简单','中等','困难'][i]);
    });
    filter(levelIndex,exampleIndex);
  }
  document.addEventListener('p2p:language',renderBenchmark);
  renderBenchmark();
}
if (benchmark) bench();
else if (!dataset && !palettes) overview();
