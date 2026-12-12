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
<a href="index.html" ${benchmark || dataset || palettes?'':'aria-current="page"'}>Overview</a>
<a href="benchmark.html" ${benchmark?'aria-current="page"':''}>Benchmark</a>
<a href="dataset.html" ${dataset?'aria-current="page"':''}>Dataset</a>
<a href="palettes.html" ${palettes?'aria-current="page"':''}>Palettes</a>
<a class="github" data-link="github">GitHub ↗</a></nav>`;
$('footer').innerHTML = '<span>Pixel2Primitives · 2026</span><a data-link="paper">arXiv 2612.05044 ↗</a>';
document.querySelectorAll('[data-link]').forEach(a => {
  a.href = links[a.dataset.link];
  a.target = '_blank';
  a.rel = 'noopener';
});

const dialog = document.createElement('dialog');
dialog.setAttribute('aria-labelledby', 'viewer-title');
dialog.innerHTML = `<div class="viewer-bar"><strong id="viewer-title"></strong>
  <button class="scale">Zoom in</button><button class="close" aria-label="Close">×</button></div>
  <div class="viewport" tabindex="0"><img></div>`;
document.body.append(dialog);
const viewport = dialog.querySelector('.viewport');
const scale = dialog.querySelector('.scale');
function setZoom(expanded) {
  viewport.classList.toggle('expanded', expanded);
  scale.textContent = document.documentElement.lang === 'zh-CN'
    ? (expanded ? '适应窗口' : '放大') : (expanded ? 'Fit' : 'Zoom in');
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
      <span>${i?'PowerPoint reconstruction':'Original image'}<b aria-hidden="true">⤢</b></span>
      <img src="assets/${item.id}-${type}.webp" alt="${i?'PPTX render':'Input'} · ${item.title}">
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
  document.querySelectorAll('.enlarge').forEach(button => {
    button.onclick = () => zoom(button.querySelector('img'));
  });
  $('pre').textContent = `@article{yin2026pixel2primitives,
  title = {Pixel2Primitives: ${$('.hero h2').textContent}},
  author = {${authors.map(a=>a[0]).join(' and ')}},
  journal = {arXiv preprint arXiv:2612.05044},
  year = {2026},
  url = {https://arxiv.org/abs/2612.05044}
}`;
  $('#copy').onclick = async e => {
    const btn = e.currentTarget;
    try {
      await navigator.clipboard.writeText($('pre').textContent);
      btn.textContent = 'Copied!';
    } catch {
      const range = document.createRange();
      range.selectNodeContents($('pre'));
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      btn.textContent = 'Selected · copy manually';
    }
    setTimeout(()=>btn.textContent='Copy BibTeX',2500);
  };
}
function bench() {
  const levels = [['Easy','0–5'],['Mid','6–8'],['Hard','9–12']];
  function filter(n) {
    const [level,range] = levels[n];
    mark($('.tabs'),n);
    $('#range').textContent = 'Difficulty score ' + range + ' / 12 · Selected examples';
    $('.grid').replaceChildren();
    const items = examples.filter(x=>x.level===level.toLowerCase());
    function show(i) {
      const item = items[i];
      mark($('.grid'),i);
      $('#detail').innerHTML = `<h2>${item.title}</h2><p class="note">P2PBench #${item.id} · Difficulty ${item.score}/12</p><div class="pair"></div>`;
      pair($('.pair'),item);
    }
    items.forEach((item,i) => choice($('.grid'),item,()=>show(i)));
    show(0);
  }
  levels.forEach(([level],i)=>{
    const b = document.createElement('button');
    b.textContent=level;
    b.onclick=()=>filter(i);
    $('.tabs').append(b);
  });
  filter(0);
}
if (benchmark) bench();
else if (!dataset && !palettes) overview();
